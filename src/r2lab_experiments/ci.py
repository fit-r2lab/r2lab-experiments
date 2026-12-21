"""
Test of a duranta-images build on the testbed, run by the CI of duranta-images (notebooks/ci-oai).

``reserve_testbed`` reserves R2Lab with its API and the POS servers of the test with the ``slices pos`` CLI (the
deployment model keeps ``attempt_reservation: false``, so that ``provision`` does not reserve a second time). It first
reads the R2Lab leases and the POS calendar, and reserves nothing when a resource is taken by someone else:
``TestbedBusy`` is raised and the status file tells the CI to postpone the test, not to report a failure. A running
reservation of ours is kept, or extended when it ends too early. The POS servers are reserved before R2Lab, since
their calendar entries can be deleted: when R2Lab is then refused (taken in between), they are deleted.

The R2Lab lease is not taken with IFRAN (``reserve_rus``): its role then powers the whole testbed off, which takes
minutes. ``provision_testbed`` does this power-off while the nodes are provisioned, then provisions the RUs and UEs.

``release`` powers off the RUs and UEs, frees the POS servers and destroys the VMs. ``release_saved`` does it from
the models the notebook saved, then deletes the reservations made by ``reserve_testbed`` (POS calendar entries and
R2Lab lease, recorded in the reservations file; a running reservation of ours that was kept is left). The notebook
runs it last, and the CI runs it again (``python -m r2lab_experiments.ci release <directory>``), since papermill stops
at the first failing cell. A complete release is recorded in the released file: the second call then does nothing,
instead of powering off RUs and UEs whose R2Lab lease it has just given back (HTTP 403, a passed test reported as
failed).
"""

import asyncio
import hashlib
import json
import math
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Written by the notebook, read by the CI: "busy" (test postponed), "reserved", "passed"
STATUS_FILE = "ci-status.json"
# Models saved after provisioning, read by ``release`` in the CI
METAMODEL_FILE = "ci_metamodel.yaml"
DEPLOYMENT_MODEL_FILE = "ci_deployment_model.yaml"
# Reservations made by reserve_testbed (POS calendar entries, R2Lab lease), deleted by release_saved, which keeps
# them there as a trace of the test (when each one was given back)
RESERVATIONS_FILE = "ci-reservations.json"
# Written by release_saved once everything of the saved models is released: digest of the deployment model file
RELEASED_FILE = "ci-released.json"
# R2Lab leases and POS calendar entries start and end on multiples of 10 minutes
LEASE_STEP = timedelta(minutes=10)
# Dates of the POS calendar (local time of the testbed, the timezone of the POS provisioner)
POS_DATE = "%Y-%m-%d %H:%M:%S"


class TestbedBusy(Exception):
    """R2Lab or every candidate POS server is reserved by someone else."""


def write_status(directory: Path, status: str, **details: Any) -> None:
    """Write the status of the test for the CI."""
    (directory / STATUS_FILE).write_text(json.dumps({"status": status, **details}, indent=2) + "\n")


def _request(method: str, url: str, body: Any = None, token: str | None = None, timeout: float = 30) -> Any:
    """HTTP request with a JSON body; returns the decoded JSON answer (its text if it is not JSON)."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310 - https URLs of the config
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        text = response.read().decode()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _r2lab_params(prov: Any) -> Any:
    """Parameters of the R2Lab provisioner of the deployment model."""
    return prov.deployment_model.provisioners["r2lab"].params


def _floor(time: datetime) -> datetime:
    return time - (time - time.replace(hour=0, minute=0, second=0, microsecond=0)) % LEASE_STEP


def _ceil(time: datetime) -> datetime:
    floor = _floor(time)
    return floor if floor == time else floor + LEASE_STEP


def _r2lab_login(params: Any) -> tuple[str, str]:
    """URL of the R2Lab API and a token of its account."""
    api = str(params.reservation_params.r2lab_api_url).rstrip("/")
    credentials = {"email": params.reservation_params.email, "password": params.reservation_params.password}
    return api, _request("POST", f"{api}/auth/login", credentials)["access_token"]


def r2lab_lease_body(leases: list[dict], params: Any, now: datetime) -> dict | None:
    """
    Body of the lease to create for ``params.reservation_period`` minutes from now, None when a lease of ours covers
    them.

    A running lease of ``params.r2lab_slice`` that ends too early is extended by the new lease. Raises ``TestbedBusy``
    when a lease of another slice overlaps the period.
    """
    start, end = _floor(now), _ceil(now + timedelta(minutes=params.reservation_period))
    for lease in leases:
        if lease["slice_name"] == params.r2lab_slice:
            t_from, t_until = datetime.fromisoformat(lease["t_from"]), datetime.fromisoformat(lease["t_until"])
            if t_from <= now < t_until:
                start = t_until
    for lease in leases:
        t_from, t_until = datetime.fromisoformat(lease["t_from"]), datetime.fromisoformat(lease["t_until"])
        if lease["slice_name"] != params.r2lab_slice and t_from < end and t_until > _floor(now):
            raise TestbedBusy(
                f"R2Lab leased to {lease['slice_name']} from {t_from:%H:%M} to {t_until:%H:%M} UTC"
                f" (lease {lease['id']})"
            )
    if start >= end:
        return None
    return {
        "resource_id": 1,  # R2Lab
        "slice_name": params.r2lab_slice,
        "t_from": start.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "t_until": end.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def create_r2lab_lease(api: str, token: str, body: dict) -> int | None:
    """Create the lease; ``TestbedBusy`` when R2Lab refuses it (409: taken in between). Returns its id."""
    try:
        lease = _request("POST", f"{api}/leases", body, token=token)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTPStatus.CONFLICT:
            raise TestbedBusy(f"R2Lab not reserved: {exc.read().decode(errors='replace')}") from exc
        raise
    return lease.get("id") if isinstance(lease, dict) else None


def delete_r2lab_lease(params: Any, lease_id: int) -> str | None:
    """
    Delete a lease of R2Lab; returns its end afterwards (``t_until``).

    A running lease is not removed: R2Lab ends it at the start of the current 10-minute step, and keeps it.
    """
    api, token = _r2lab_login(params)
    lease = _request("DELETE", f"{api}/leases/{lease_id}", token=token)
    return lease.get("t_until") if isinstance(lease, dict) else None


def _slices_pos(*args: str) -> str:
    """Output of a ``slices pos`` command."""
    return subprocess.run(["slices", "pos", *args], check=True, capture_output=True, text=True).stdout  # noqa: S603, S607


def pos_calendar(testbed: str) -> list[dict]:
    """Entries of the POS calendar of ``testbed``: id, nodes, owner, start_date, end_date."""
    _slices_pos("testbed", "use", testbed)
    output = _slices_pos("calendar", "list", "--json")
    # the CLI may print other lines (notices) before the JSON list
    return json.loads(output[output.index("[") :])


def pos_start(entries: list[dict], node: str, owner: str, start: datetime, end: datetime) -> datetime | None:
    """
    Start of the calendar entry to create for ``node`` from ``start`` to ``end``, None when one of ours covers them.

    A running entry of ``owner`` that ends too early is extended by the new entry. Raises ``TestbedBusy`` when another
    entry overlaps the period.
    """
    periods = [
        (entry, datetime.strptime(entry["start_date"], POS_DATE), datetime.strptime(entry["end_date"], POS_DATE))
        for entry in entries
        if node in entry["nodes"]
    ]
    for entry, entry_start, entry_end in periods:
        if entry["owner"] == owner and entry_start <= start < entry_end:
            start = entry_end
    for entry, entry_start, entry_end in periods:
        if entry_start < end and entry_end > start:
            raise TestbedBusy(
                f"{node} reserved by {entry['owner']} from {entry_start:%H:%M} to {entry_end:%H:%M}"
                f" (entry {entry['id']})"
            )
    return start if start < end else None


def create_pos_entry(nodes: list[str], start: datetime, end: datetime) -> int:
    """Create a calendar entry for ``nodes``; ``TestbedBusy`` when POS refuses it (taken in between). Returns its id."""
    minutes = math.ceil((end - start).total_seconds() / 60)
    try:
        output = _slices_pos(
            "calendar", "create", "--duration", str(minutes), "--start", f"{start:%Y-%m-%d_%H:%M}", *nodes
        )
    except subprocess.CalledProcessError as exc:
        raise TestbedBusy(f"{', '.join(nodes)} not reserved: {exc.stderr or exc.stdout}") from exc
    # the id is the last line printed
    return int(output.split()[-1])


def delete_pos_entry(nodes: list[str], entry_id: int) -> None:
    """Delete a calendar entry."""
    _slices_pos("calendar", "delete", *nodes, "--id", str(entry_id))


def power_off_r2lab(params: Any) -> None:
    """Power the whole of R2Lab off with the radio API (what the reserve role of IFRAN does after the lease)."""
    base_url = str(params.base_url).rstrip("/")
    token = params.token
    if not token:
        token_params = params.token_params
        token = _request("POST", f"{base_url}/token/{token_params.infra}", token_params.input_body)["access_token"]
    # takes minutes: same timeout as IFRAN
    _request("POST", f"{base_url}/power/r2lab-all/power_off", token=token, timeout=300)


async def reserve_testbed(  # noqa: PLR0917
    build_prov: Callable[[str], Any],
    candidates: list[str],
    nodes: list[str],
    pos_owner: str,
    directory: Path | None = None,
    now: datetime | None = None,
) -> tuple[Any, str]:
    """
    Reserve R2Lab, the POS servers ``nodes`` and the first free server of ``candidates``, or nothing.

    ``build_prov(candidate)`` returns the ProvisioningManagement of the deployment model with this candidate; the
    period and the accounts are those of its provisioners (``pos_owner``: SLICES account of our POS calendar entries).
    Returns it with the candidate reserved. Raises ``TestbedBusy`` when R2Lab, ``nodes`` or every candidate is taken.
    The reservations made are recorded in ``directory`` (``RESERVATIONS_FILE``) for ``release_saved``.
    """
    now = now or datetime.now(UTC)
    r2lab = _r2lab_params(build_prov(candidates[0]))
    pos = build_prov(candidates[0]).deployment_model.provisioners["pos"].params
    # check everything before reserving anything
    api, token = await asyncio.to_thread(_r2lab_login, r2lab)
    leases = await asyncio.to_thread(_request, "GET", f"{api}/leases", None, token)
    lease = r2lab_lease_body(leases, r2lab, now)
    entries = await asyncio.to_thread(pos_calendar, pos.testbed)
    local_now = now.astimezone(ZoneInfo(pos.timezone)).replace(tzinfo=None)
    start, end = _floor(local_now), _ceil(local_now + timedelta(minutes=pos.reservation_period))
    starts = {node: pos_start(entries, node, pos_owner, start, end) for node in nodes}
    refused = {}
    for candidate in candidates:
        try:
            starts[candidate] = pos_start(entries, candidate, pos_owner, start, end)
        except TestbedBusy as exc:
            refused[candidate] = str(exc)
            continue
        break
    else:
        raise TestbedBusy(f"no free server among {candidates}: {refused}")
    # POS first (one entry per start date), R2Lab last: the POS entries are deleted when R2Lab is refused
    created = []
    try:
        for entry_start in sorted({value for value in starts.values() if value is not None}):
            entry_nodes = [node for node, value in starts.items() if value == entry_start]
            entry_id = await asyncio.to_thread(create_pos_entry, entry_nodes, entry_start, end)
            created.append((entry_nodes, entry_id, entry_start))
            print(f"POS: entry {entry_id} for {', '.join(entry_nodes)} from {entry_start:%H:%M} to {end:%H:%M}")
        lease_id = None
        if lease is None:
            print(f"R2Lab: running lease of {r2lab.r2lab_slice} kept")
        else:
            lease_id = await asyncio.to_thread(create_r2lab_lease, api, token, lease)
            print(f"R2Lab: lease {lease_id} of {r2lab.r2lab_slice} from {lease['t_from']} to {lease['t_until']}")
    except BaseException:
        for entry_nodes, entry_id, _ in created:
            try:
                await asyncio.to_thread(delete_pos_entry, entry_nodes, entry_id)
            except Exception as exc:  # noqa: BLE001 - delete the others, then raise the first error
                print(f"POS: entry {entry_id} of {', '.join(entry_nodes)} not deleted: {exc}")
        raise
    if directory is not None:
        record = {
            "pos_testbed": pos.testbed,
            "pos_timezone": pos.timezone,
            "pos_entries": [
                {
                    "nodes": entry_nodes,
                    "id": entry_id,
                    "start": f"{entry_start:{POS_DATE}}",
                    "end": f"{end:{POS_DATE}}",
                    "deleted_at": None,
                }
                for entry_nodes, entry_id, entry_start in created
            ],
            "r2lab_lease": None
            if lease is None
            else {"id": lease_id, "t_from": lease["t_from"], "t_until": lease["t_until"], "ended_at": None},
        }
        (directory / RESERVATIONS_FILE).write_text(json.dumps(record, indent=2) + "\n")
    return build_prov(candidate), candidate


async def provision_testbed(prov: Any) -> None:
    """
    Provision the nodes while R2Lab is powered off, then the RUs and UEs.

    The RUs and UEs wait for the power-off, which would turn them off again. Both first steps are awaited to the end,
    even when one fails, so that the saved models are complete.
    """
    results = await asyncio.gather(
        asyncio.to_thread(power_off_r2lab, _r2lab_params(prov)),
        prov.provision_nodes(),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    model = prov.deployment_model
    await prov.provision(resources=[*model.rus, *model.ues])


# Run on a POS server before it is freed: freeing it neither reboots it nor stops its pods, and a DU left running keeps
# sending to its RU, which then rejects or delays the fronthaul of the next run (2026-12-21: the OAI DUs of the CI run
# of the 20th still running on sopnode-f3 and sopnode-f4). The kubelet first, or it would restart the containers.
STOP_PODS = (
    "systemctl stop kubelet && ctr -n k8s.io tasks ls | awk '$3 == \"RUNNING\" {print $1}'"
    " | xargs -r -n1 ctr -n k8s.io tasks kill -s SIGKILL"
)


async def release(prov: Any, vm_nodes: list[str]) -> dict[str, Exception]:
    """
    Power off the RUs and UEs, stop the pods of the POS servers and free them, destroy the VMs of ``prov``.

    Returns what failed. Everything is attempted, even after a failure. POS servers and VMs one at a time: destroyed
    in parallel, the "slices project use" calls of IFRAN race on the cache of the slices CLI (~/.slices/cache).
    """
    failed: dict[str, Exception] = {}
    for kind, power_off in (("RUs", prov.unprovision_rus), ("UEs", prov.unprovision_ues)):
        try:
            await power_off(quiet=True)
        except Exception as exc:  # noqa: BLE001 - go on with the rest
            failed[kind] = exc
    nodes = prov.deployment_model.nodes
    pos = [name for name, node in nodes.items() if node.provisioner == "pos"]
    for name in [*pos, *vm_nodes]:
        if not nodes[name].is_provisioned:
            continue
        if name in pos:
            try:
                await prov.run_node_command(command=["sh", "-c", STOP_PODS], nodes=[name], become=True, quiet=True)
            except Exception as exc:  # noqa: BLE001 - free the server anyway, and report it
                failed[f"{name} pods"] = exc
        try:
            await prov.unprovision_nodes(nodes=[name], quiet=True)
        except Exception as exc:  # noqa: BLE001 - report every node
            failed[name] = exc
    return failed


async def release_saved(directory: Path) -> dict[str, Exception] | None:
    """
    Release the resources of the models saved in ``directory`` by the notebook; returns what failed (``release``).

    None when no model was saved: nothing was provisioned. Needs no variable of the notebook, so it works after a
    failure at any cell, in the notebook (cleanup cell) as in the CI.
    """
    from ifran.deployment import ProvisioningManagement
    from ifran.models.deployment import DeploymentModel
    from metamodel_3gpp.models.metamodel import MetaModel

    model_file = directory / DEPLOYMENT_MODEL_FILE
    if not model_file.is_file():
        return None
    digest = hashlib.sha256(model_file.read_bytes()).hexdigest()
    released = directory / RELEASED_FILE
    if released.is_file() and json.loads(released.read_text()).get("deployment_model") == digest:
        print(f"{model_file}: already released")
        return {}
    prov = ProvisioningManagement(
        metamodel=MetaModel.from_yaml((directory / METAMODEL_FILE).read_text()),
        deployment_model=DeploymentModel.from_yaml(model_file.read_text()),
    )
    vm_nodes = [name for name, node in prov.deployment_model.nodes.items() if node.provisioner == "bi"]
    failed = await release(prov, vm_nodes)
    failed |= await release_reservations(directory, _r2lab_params(prov))
    if not failed:
        released_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        released.write_text(json.dumps({"deployment_model": digest, "released_at": released_at}, indent=2) + "\n")
    return failed


async def release_reservations(directory: Path, r2lab: Any) -> dict[str, Exception]:
    """
    Delete the reservations recorded in ``directory`` by ``reserve_testbed``, last: the nodes are freed first.

    Returns what failed. The file is kept as a trace: each reservation given back gets the time of its deletion
    (``deleted_at``, local time of the testbed for POS; ``ended_at`` and its new end ``t_until`` for R2Lab); the others
    are tried again by a next call.
    """
    path = directory / RESERVATIONS_FILE
    if not path.is_file():
        return {}
    record = json.loads(path.read_text())
    failed: dict[str, Exception] = {}
    for entry in record["pos_entries"]:
        if entry["deleted_at"] is not None:
            continue
        try:
            await asyncio.to_thread(_slices_pos, "testbed", "use", record["pos_testbed"])
            await asyncio.to_thread(delete_pos_entry, entry["nodes"], entry["id"])
            entry["deleted_at"] = f"{datetime.now(ZoneInfo(record['pos_timezone'])):{POS_DATE}}"
            print(f"POS: entry {entry['id']} of {', '.join(entry['nodes'])} deleted")
        except Exception as exc:  # noqa: BLE001 - delete the others
            failed[f"POS entry {entry['id']}"] = exc
    lease = record["r2lab_lease"]
    if lease is not None and lease["ended_at"] is None:
        try:
            lease["t_until"] = await asyncio.to_thread(delete_r2lab_lease, r2lab, lease["id"]) or lease["t_until"]
            lease["ended_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            print(f"R2Lab: lease {lease['id']} ended at {lease['t_until']}")
        except Exception as exc:  # noqa: BLE001 - report it
            failed[f"R2Lab lease {lease['id']}"] = exc
    path.write_text(json.dumps(record, indent=2) + "\n")
    return failed


def _release_saved(directory: Path) -> int:
    """CI cleanup step: ``release_saved``, exit status 1 when something was not released."""
    failed = asyncio.run(release_saved(directory))
    if failed is None:
        print(f"{directory / DEPLOYMENT_MODEL_FILE}: not found, nothing was provisioned")
        return 0
    for name, exc in failed.items():
        print(f"{name}: not released: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "release":  # noqa: PLR2004
        raise SystemExit(f"usage: python -m {__spec__.name} release <notebook directory>")
    raise SystemExit(_release_saved(Path(sys.argv[2])))
