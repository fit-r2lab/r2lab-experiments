import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from r2lab_experiments import ci, reservation
from r2lab_experiments.reservation import Plan

# 10:27 UTC = 11:27 in Paris (POS calendar): windows 10:20-12:20 UTC, 11:20-13:20 Paris
NOW = datetime(2026, 12, 8, 10, 27, 5, tzinfo=UTC)
LOCAL_NOW = datetime(2026, 12, 8, 11, 27, 5)


def entry(nodes, owner, start, end, entry_id=7):
    return {"id": entry_id, "nodes": nodes, "owner": owner, "start_date": start, "end_date": end}


def lease(slice_name, t_from, t_until, lease_id=1):
    return {"id": lease_id, "slice_name": slice_name, "t_from": t_from, "t_until": t_until}


def test_window_is_at_most_two_hours():
    assert reservation._window(LOCAL_NOW, 120) == (datetime(2026, 12, 8, 11, 20), datetime(2026, 12, 8, 13, 20))
    for minutes in (5, 121):
        with pytest.raises(ValueError, match="from 10 to 120 minutes"):
            reservation._window(LOCAL_NOW, minutes)


def test_pos_plan():
    ours = entry(["sopnode-f3"], "turletti", "2026-12-08 11:00:00", "2026-12-08 11:40:00")
    # ours now: kept as it is, not extended, and given back by release
    assert reservation.pos_plan([ours], "sopnode-f3", "turletti", LOCAL_NOW, 120) == Plan(
        "sopnode-f3", keep=True, end=datetime(2026, 12, 8, 11, 40), reservation_id=7
    )
    # free (ours ended, other later): reserved for the whole window
    ended = entry(["sopnode-f4"], "turletti", "2026-12-08 09:00:00", "2026-12-08 11:20:00")
    later = entry(["sopnode-f4"], "alice", "2026-12-08 13:20:00", "2026-12-08 14:00:00")
    assert reservation.pos_plan([ended, later], "sopnode-f4", "turletti", LOCAL_NOW, 120) == Plan(
        "sopnode-f4", keep=False, end=datetime(2026, 12, 8, 13, 20)
    )
    with pytest.raises(ci.TestbedBusy, match="sopnode-f4 reserved by alice from 13:00 to 14:00"):
        reservation.pos_plan(
            [entry(["sopnode-f4"], "alice", "2026-12-08 13:00:00", "2026-12-08 14:00:00")],
            "sopnode-f4",
            "turletti",
            LOCAL_NOW,
            120,
        )


def test_r2lab_plan():
    ours = lease("diana_sopnode", "2026-12-08T10:00:00+00:00", "2026-12-08T11:00:00+00:00")
    assert reservation.r2lab_plan([ours], "diana_sopnode", NOW, 120) == Plan(
        "R2Lab", keep=True, end=datetime(2026, 12, 8, 11, 0, tzinfo=UTC), reservation_id=1
    )
    assert reservation.r2lab_plan([], "diana_sopnode", NOW, 60) == Plan(
        "R2Lab", keep=False, end=datetime(2026, 12, 8, 11, 20, tzinfo=UTC)
    )
    other = lease("alice", "2026-12-08T11:00:00+00:00", "2026-12-08T12:00:00+00:00")
    with pytest.raises(ci.TestbedBusy, match="R2Lab leased to alice from 12:00 to 13:00 \\("):
        reservation.r2lab_plan([other], "diana_sopnode", NOW, 120)
    later = lease("diana_sopnode", "2026-12-08T11:00:00+00:00", "2026-12-08T12:00:00+00:00")
    with pytest.raises(ci.TestbedBusy, match=r"leased to diana_sopnode from 12:00 to 13:00 \(lease 1\): run again"):
        reservation.r2lab_plan([later], "diana_sopnode", NOW, 120)


def prov(nodes=("sopnode-f3",), r2lab=True):
    def item(provisioner):
        return SimpleNamespace(provisioner=provisioner)

    return SimpleNamespace(
        deployment_model=SimpleNamespace(
            nodes={"node1": item("bi"), **{node: item("pos") for node in nodes}},
            rus={"benetel1": item("r2lab" if r2lab else "bi")},
            ues={},
            provisioners={
                "pos": SimpleNamespace(params=SimpleNamespace(testbed="sophia", timezone="Europe/Paris")),
                "r2lab": SimpleNamespace(params=SimpleNamespace(r2lab_slice="diana_sopnode")),
            },
        )
    )


def run(monkeypatch, model, entries=(), leases=(), refuse=False, calls=None):
    """Run reserve at NOW against fake POS and R2Lab APIs; returns the plans and the actions."""
    calls = [] if calls is None else calls
    monkeypatch.setattr(ci, "pos_calendar", lambda testbed: list(entries))
    monkeypatch.setattr(ci, "_r2lab_login", lambda params: ("https://r2labapi.inria.fr", "T"))
    monkeypatch.setattr(ci, "_request", lambda method, url, body=None, token=None: list(leases))

    def create_pos_entry(nodes, start, end):
        calls.append(("pos", tuple(nodes), f"{start:%H:%M}", f"{end:%H:%M}"))
        return 21

    def create_r2lab_lease(api, token, body):
        calls.append(("r2lab", body["t_from"], body["t_until"]))
        if refuse:
            raise ci.TestbedBusy("R2Lab not reserved: 409")
        return 14400

    monkeypatch.setattr(ci, "create_pos_entry", create_pos_entry)
    monkeypatch.setattr(ci, "create_r2lab_lease", create_r2lab_lease)
    monkeypatch.setattr(ci, "delete_pos_entry", lambda nodes, entry_id: calls.append(("delete", entry_id)))
    plans = asyncio.run(reservation.reserve(model, "turletti", 120, now=NOW))
    return plans, calls


def test_reserve_free_resources(monkeypatch):
    _, calls = run(monkeypatch, prov(("sopnode-f3", "sopnode-f4")))
    assert calls == [
        ("pos", ("sopnode-f3", "sopnode-f4"), "11:20", "13:20"),
        ("r2lab", "2026-12-08T10:20:00+0000", "2026-12-08T12:20:00+0000"),
    ]


def test_reserve_keeps_our_reservations(monkeypatch):
    ours = entry(["sopnode-f3"], "turletti", "2026-12-08 11:00:00", "2026-12-08 12:00:00")
    our_lease = lease("diana_sopnode", "2026-12-08T10:00:00+00:00", "2026-12-08T11:00:00+00:00")
    plans, calls = run(monkeypatch, prov(), entries=[ours], leases=[our_lease])
    assert calls == []
    assert all(plan.keep for plan in plans)


def test_reserve_without_r2lab(monkeypatch):
    _, calls = run(monkeypatch, prov(r2lab=False))
    assert calls == [("pos", ("sopnode-f3",), "11:20", "13:20")]


def test_reserve_busy_reserves_nothing(monkeypatch):
    other = lease("alice", "2026-12-08T11:00:00+00:00", "2026-12-08T12:00:00+00:00")
    with pytest.raises(ci.TestbedBusy, match="alice"):
        run(monkeypatch, prov(), leases=[other])


def test_reserve_deletes_the_pos_entry_when_r2lab_is_refused(monkeypatch):
    calls = []
    with pytest.raises(ci.TestbedBusy, match="409"):
        run(monkeypatch, prov(), refuse=True, calls=calls)
    assert calls[0][0] == "pos" and calls[-1] == ("delete", 21)


def test_release_deletes_what_reserve_made_or_kept(monkeypatch):
    calls = []
    monkeypatch.setattr(ci, "_slices_pos", lambda *args: calls.append(("use", args[-1])))
    monkeypatch.setattr(
        ci, "delete_pos_entry", lambda nodes, entry_id: calls.append(("delete", tuple(nodes), entry_id))
    )
    monkeypatch.setattr(ci, "delete_r2lab_lease", lambda params, lease_id: calls.append(("end", lease_id)) or "T")
    end = datetime(2026, 12, 8, 13, 20)
    plans = [
        Plan("sopnode-f3", keep=False, end=end, reservation_id=21),
        Plan("sopnode-f4", keep=False, end=end, reservation_id=21),
        Plan("sopnode-f1", keep=True, end=end, reservation_id=7),
        Plan("R2Lab", keep=True, end=end, reservation_id=14417),
    ]
    assert asyncio.run(reservation.release(prov(), plans)) == {}
    assert calls == [
        ("use", "sophia"),
        ("delete", ("sopnode-f3", "sopnode-f4"), 21),
        ("delete", ("sopnode-f1",), 7),
        ("end", 14417),
    ]
    # released: nothing is deleted twice
    calls.clear()
    assert asyncio.run(reservation.release(prov(), plans)) == {}
    assert calls == []


def test_release_reports_failures_and_tries_again(monkeypatch):
    def refuse(nodes, entry_id):
        raise RuntimeError("POS down")

    monkeypatch.setattr(ci, "_slices_pos", lambda *args: "")
    monkeypatch.setattr(ci, "delete_pos_entry", refuse)
    monkeypatch.setattr(ci, "delete_r2lab_lease", lambda params, lease_id: "T")
    plans = [
        Plan("sopnode-f3", keep=False, end=NOW, reservation_id=21),
        Plan("R2Lab", keep=False, end=NOW, reservation_id=3),
    ]
    failed = asyncio.run(reservation.release(prov(), plans))
    assert list(failed) == ["POS entry 21"]
    assert plans[0].reservation_id == 21 and plans[1].reservation_id is None


def test_reserve_records_its_reservations(monkeypatch):
    ours = entry(["sopnode-f4"], "turletti", "2026-12-08 11:00:00", "2026-12-08 12:00:00")
    plans, _ = run(monkeypatch, prov(("sopnode-f3", "sopnode-f4")), entries=[ours])
    assert [(plan.resource, plan.reservation_id) for plan in plans] == [
        ("sopnode-f3", 21),
        ("sopnode-f4", 7),
        ("R2Lab", 14400),
    ]


def test_clock_prints_local_times():
    # R2Lab: UTC (Paris is UTC+1 in December, UTC+2 in July); POS: local time already
    assert reservation._clock(datetime(2026, 12, 18, 18, 20, tzinfo=UTC)) == "19:20"
    assert reservation._clock("2026-07-01T18:20:00Z") == "20:20"
    assert reservation._clock(datetime(2026, 12, 18, 19, 20)) == "19:20"
    assert reservation._clock("T") == "T"
