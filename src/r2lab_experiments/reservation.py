"""
Reservation of the shared resources of a notebook: R2Lab and the POS servers (sopnode) of its deployment model.

R2Lab and the sopnode servers are shared, exclusive and scarce: a reservation lasts ``MAX_MINUTES`` at most.
``reserve`` reads the R2Lab leases and the POS calendar, checks every resource before reserving any, then:

- keeps a resource reserved by us now as it is (not extended): the notebook goes on until that reservation ends;
- reserves a free resource from now for ``minutes`` (R2Lab leases and POS entries start on 10-minute steps);
- reserves nothing when a resource is reserved by someone else, or by us from later, within that period
  (``TestbedBusy``).

``release`` deletes the reservations of the plans, those made by ``reserve`` and those it kept, at the end of the
experiment.

The deployment model keeps ``attempt_reservation: false``: the reserve role of IFRAN creates a POS entry without
reading the calendar, and powers the whole of R2Lab off after its lease.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from r2lab_experiments import ci
from r2lab_experiments.ci import POS_DATE, TestbedBusy

MAX_MINUTES = 120
# R2Lab leases are in UTC, POS calendar entries in local time: both are printed in local time
LOCAL_TIMEZONE = ZoneInfo("Europe/Paris")


@dataclass
class Plan:
    """What ``reserve`` does with a resource: keep our reservation until ``end``, or reserve it until ``end``."""

    resource: str
    keep: bool
    end: datetime
    # POS calendar entry or R2Lab lease, made or kept by ``reserve``; None once released
    reservation_id: int | None = None


def _clock(value: datetime | str | None) -> str:
    """Local time (HH:MM) of a UTC time of R2Lab or a local time of POS; other values as they are."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        return f"{value.astimezone(LOCAL_TIMEZONE) if value.tzinfo else value:%H:%M}"
    return str(value)


def _window(now: datetime, minutes: int) -> tuple[datetime, datetime]:
    """Reservation period on 10-minute steps, ``minutes`` long at most, starting at the step of ``now``."""
    if not 10 <= minutes <= MAX_MINUTES:  # noqa: PLR2004
        raise ValueError(f"A reservation lasts from 10 to {MAX_MINUTES} minutes, not {minutes}")
    start = ci._floor(now)
    return start, ci._floor(start + timedelta(minutes=minutes))


def pos_plan(entries: list[dict], node: str, owner: str, now: datetime, minutes: int) -> Plan:
    """Plan for ``node``, from the POS calendar ``entries`` (local times of the testbed, like ``now``)."""
    start, end = _window(now, minutes)
    periods = [
        (entry, datetime.strptime(entry["start_date"], POS_DATE), datetime.strptime(entry["end_date"], POS_DATE))
        for entry in entries
        if node in entry["nodes"]
    ]
    for entry, entry_start, entry_end in periods:
        if entry["owner"] == owner and entry_start <= now < entry_end:
            return Plan(node, keep=True, end=entry_end, reservation_id=entry["id"])
    for entry, entry_start, entry_end in periods:
        if entry_start < end and entry_end > start:
            raise TestbedBusy(
                f"{node} reserved by {entry['owner']} from {entry_start:%H:%M} to {entry_end:%H:%M}"
                f" (entry {entry['id']})"
            )
    return Plan(node, keep=False, end=end)


def r2lab_plan(leases: list[dict], r2lab_slice: str, now: datetime, minutes: int) -> Plan:
    """Plan for R2Lab, from its ``leases`` (UTC, like ``now``)."""
    start, end = _window(now, minutes)
    periods = [
        (lease, datetime.fromisoformat(lease["t_from"]), datetime.fromisoformat(lease["t_until"])) for lease in leases
    ]
    for lease, t_from, t_until in periods:
        if lease["slice_name"] == r2lab_slice and t_from <= now < t_until:
            return Plan("R2Lab", keep=True, end=t_until, reservation_id=lease["id"])
    for lease, t_from, t_until in periods:
        if t_from < end and t_until > start:
            # Our own lease starting later in the period: R2Lab refuses an overlapping lease (409)
            hint = ": run again once it has started" if lease["slice_name"] == r2lab_slice else ""
            raise TestbedBusy(
                f"R2Lab leased to {lease['slice_name']} from {_clock(t_from)} to {_clock(t_until)}"
                f" (lease {lease['id']}){hint}"
            )
    return Plan("R2Lab", keep=False, end=end)


async def reserve(  # noqa: C901
    prov: Any, owner: str, minutes: int = MAX_MINUTES, now: datetime | None = None
) -> list[Plan]:
    """
    Reserve R2Lab and the POS nodes of ``prov``'s deployment model that are not reserved by us, or nothing.

    ``owner`` is the SLICES account of our POS calendar entries, R2Lab is ours through the ``r2lab_slice`` of the
    R2Lab provisioner. Raises ``TestbedBusy`` when a resource is reserved by someone else within the period.
    """
    now = now or datetime.now(UTC)
    model = prov.deployment_model
    nodes = [name for name, node in model.nodes.items() if node.provisioner == "pos"]
    uses_r2lab = any(item.provisioner == "r2lab" for item in [*model.rus.values(), *model.ues.values()])
    plans = []
    local_now, r2lab, api, token = now, None, "", ""
    # check everything before reserving anything
    if nodes:
        pos = model.provisioners["pos"].params
        entries = await asyncio.to_thread(ci.pos_calendar, pos.testbed)
        local_now = now.astimezone(ZoneInfo(pos.timezone)).replace(tzinfo=None)
        plans += [pos_plan(entries, node, owner, local_now, minutes) for node in nodes]
    if uses_r2lab:
        r2lab = model.provisioners["r2lab"].params
        api, token = await asyncio.to_thread(ci._r2lab_login, r2lab)
        leases = await asyncio.to_thread(ci._request, "GET", f"{api}/leases", None, token)
        plans.append(r2lab_plan(leases, r2lab.r2lab_slice, now, minutes))
    for plan in plans:
        if plan.keep:
            print(f"{plan.resource}: reserved by us until {_clock(plan.end)} ({plan.reservation_id}), kept")
    # POS first (one entry for the free nodes), R2Lab last: the POS entry is deleted when R2Lab is refused
    free_nodes = [plan.resource for plan in plans if not plan.keep and plan.resource != "R2Lab"]
    entry_id = None
    try:
        if free_nodes:
            start, end = _window(local_now, minutes)
            entry_id = await asyncio.to_thread(ci.create_pos_entry, free_nodes, start, end)
            print(f"POS: entry {entry_id} for {', '.join(free_nodes)} from {start:%H:%M} to {end:%H:%M}")
            for plan in plans:
                if plan.resource in free_nodes:
                    plan.reservation_id = entry_id
        if r2lab is not None and any(plan.resource == "R2Lab" and not plan.keep for plan in plans):
            start, end = _window(now, minutes)
            body = {
                "resource_id": 1,  # R2Lab
                "slice_name": r2lab.r2lab_slice,
                "t_from": start.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "t_until": end.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
            lease_id = await asyncio.to_thread(ci.create_r2lab_lease, api, token, body)
            print(f"R2Lab: lease {lease_id} of {r2lab.r2lab_slice} from {_clock(start)} to {_clock(end)}")
            plans[-1].reservation_id = lease_id
    except BaseException:
        if entry_id is not None:
            await asyncio.to_thread(ci.delete_pos_entry, free_nodes, entry_id)
            print(f"POS: entry {entry_id} deleted")
        raise
    return plans


async def release(prov: Any, plans: list[Plan]) -> dict[str, Exception]:
    """
    Delete the reservations of ``plans``, made or kept by ``reserve``, after the nodes are freed and the RUs and UEs
    powered off.

    A running R2Lab lease ends at the start of the current 10-minute step. Returns what failed; a released plan has no
    ``reservation_id`` any more, so that a next call only tries the others again.
    """
    model = prov.deployment_model
    failed: dict[str, Exception] = {}
    entries: dict[int, list[Plan]] = {}
    for plan in plans:
        if plan.resource != "R2Lab" and plan.reservation_id is not None:
            entries.setdefault(plan.reservation_id, []).append(plan)
    if entries:
        await asyncio.to_thread(ci._slices_pos, "testbed", "use", model.provisioners["pos"].params.testbed)
    for entry_id, entry_plans in entries.items():
        nodes = [plan.resource for plan in entry_plans]
        try:
            await asyncio.to_thread(ci.delete_pos_entry, nodes, entry_id)
            print(f"POS: entry {entry_id} of {', '.join(nodes)} deleted")
            for plan in entry_plans:
                plan.reservation_id = None
        except Exception as exc:  # noqa: BLE001 - delete the others
            failed[f"POS entry {entry_id}"] = exc
    for plan in plans:
        if plan.resource == "R2Lab" and plan.reservation_id is not None:
            try:
                t_until = await asyncio.to_thread(
                    ci.delete_r2lab_lease, model.provisioners["r2lab"].params, plan.reservation_id
                )
                print(f"R2Lab: lease {plan.reservation_id} ended at {_clock(t_until)}")
                plan.reservation_id = None
            except Exception as exc:  # noqa: BLE001 - report it
                failed[f"R2Lab lease {plan.reservation_id}"] = exc
    return failed
