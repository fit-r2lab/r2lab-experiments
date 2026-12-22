import asyncio
import hashlib
import io
import json
import urllib.error
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from r2lab_experiments import ci

R2LAB = SimpleNamespace(
    r2lab_slice="inria_gitlabrunner",
    reservation_period=60,
    reservation_params=SimpleNamespace(r2lab_api_url="https://r2labapi.inria.fr", email="e", password="p"),
    base_url="https://bi.theblueprintfactory.org/devices/api/v1",
    token=None,
    token_params=SimpleNamespace(infra="r2lab", input_body={"email": "e", "password": "p", "slice": "s"}),
)
NOW = datetime(2026, 12, 8, 10, 27, 5, tzinfo=UTC)


def fake_api(monkeypatch, leases=(), refuse=False):
    """Fake R2Lab and radio APIs: records the requests, answers 409 to a new lease when ``refuse``."""
    calls = []

    def request(method, url, body=None, token=None, timeout=30):
        calls.append((method, url.rsplit("/", 2)[-2:], body, token))
        if url.endswith("/auth/login") or "/token/" in url:
            return {"access_token": "T"}
        if method == "GET":
            return list(leases)
        if refuse:
            raise urllib.error.HTTPError(url, 409, "Conflict", {}, io.BytesIO(b"Overlaps with lease 1"))
        return {"id": 2}

    monkeypatch.setattr(ci, "_request", request)
    return calls


def lease(slice_name, t_from, t_until, lease_id=1):
    return {"id": lease_id, "slice_name": slice_name, "t_from": t_from, "t_until": t_until}


def test_r2lab_lease_body_covers_the_whole_period():
    body = ci.r2lab_lease_body([lease("other", "2026-12-08T08:00:00Z", "2026-12-08T10:00:00Z")], R2LAB, NOW)
    assert body == {
        "resource_id": 1,
        "slice_name": "inria_gitlabrunner",
        "t_from": "2026-12-08T10:20:00+0000",
        "t_until": "2026-12-08T11:30:00+0000",
    }


def test_r2lab_lease_body_keeps_or_extends_a_running_lease_of_the_slice():
    covering = lease("inria_gitlabrunner", "2026-12-08T10:00:00Z", "2026-12-08T12:00:00Z")
    assert ci.r2lab_lease_body([covering], R2LAB, NOW) is None
    short = lease("inria_gitlabrunner", "2026-12-08T10:00:00Z", "2026-12-08T11:00:00Z")
    assert ci.r2lab_lease_body([short], R2LAB, NOW)["t_from"] == "2026-12-08T11:00:00+0000"


@pytest.mark.parametrize(
    ("t_from", "t_until"),
    [("2026-12-08T09:00:00Z", "2026-12-08T10:30:00Z"), ("2026-12-08T11:20:00Z", "2026-12-08T13:00:00Z")],
)
def test_r2lab_lease_body_busy(t_from, t_until):
    with pytest.raises(ci.TestbedBusy, match="R2Lab leased to diana_sopnode"):
        ci.r2lab_lease_body([lease("diana_sopnode", t_from, t_until)], R2LAB, NOW)


def test_r2lab_lease_body_ignores_a_lease_ended_in_the_current_step():
    ended = lease("diana_sopnode", "2026-12-08T09:00:00Z", "2026-12-08T10:20:00Z")
    assert ci.r2lab_lease_body([ended], R2LAB, NOW)["t_from"] == "2026-12-08T10:20:00+0000"


def test_create_r2lab_lease_refused(monkeypatch):
    fake_api(monkeypatch, refuse=True)
    with pytest.raises(ci.TestbedBusy, match="R2Lab not reserved: Overlaps with lease 1"):
        ci.create_r2lab_lease("https://r2labapi.inria.fr", "T", {"slice_name": "s"})


START, END = datetime(2026, 12, 8, 11, 27), datetime(2026, 12, 8, 12, 27)


def entry(nodes, owner, start, end, entry_id=7):
    return {"id": entry_id, "nodes": nodes, "owner": owner, "start_date": start, "end_date": end}


def test_pos_start():
    entries = [
        entry(["sopnode-f3", "sopnode-f4"], "turletti", "2026-12-08 11:00:00", "2026-12-08 13:00:00"),
        entry(["sopnode-f1"], "turletti", "2026-12-08 11:00:00", "2026-12-08 12:00:00"),
        entry(["sopnode-f2"], "turletti", "2026-12-08 09:00:00", "2026-12-08 10:00:00"),
    ]
    assert ci.pos_start(entries, "sopnode-f3", "turletti", START, END) is None
    assert ci.pos_start(entries, "sopnode-f1", "turletti", START, END) == datetime(2026, 12, 8, 12, 0)
    assert ci.pos_start(entries, "sopnode-f2", "turletti", START, END) == START
    with pytest.raises(ci.TestbedBusy, match="sopnode-f2 reserved by alice from 12:00 to 13:00"):
        ci.pos_start(
            [entry(["sopnode-f2"], "alice", "2026-12-08 12:00:00", "2026-12-08 13:00:00")],
            "sopnode-f2",
            "turletti",
            START,
            END,
        )


POS = SimpleNamespace(testbed="sophia", timezone="Europe/Paris", reservation_period=60)


def reserve(monkeypatch, entries=(), leases=(), refuse=(), calls=None, directory=None):
    """
    Run reserve_testbed at NOW (11:27 in Paris: window 11:20-12:30) against fake APIs; returns the result and
    actions.
    """
    calls = [] if calls is None else calls
    prov = SimpleNamespace(deployment_model=SimpleNamespace(provisioners={"pos": SimpleNamespace(params=POS)}))
    monkeypatch.setattr(ci, "_r2lab_params", lambda prov: R2LAB)
    monkeypatch.setattr(ci, "_r2lab_login", lambda params: ("https://r2labapi.inria.fr", "T"))
    monkeypatch.setattr(ci, "_request", lambda method, url, body=None, token=None: list(leases))
    monkeypatch.setattr(ci, "pos_calendar", lambda testbed: list(entries))

    def create_pos_entry(nodes, start, end):
        calls.append(("pos", tuple(nodes), f"{start:%H:%M}", f"{end:%H:%M}"))
        if "pos" in refuse:
            raise ci.TestbedBusy("POS refused")
        return len(calls)

    def create_r2lab_lease(api, token, body):
        calls.append(("r2lab", body["t_from"]))
        if "r2lab" in refuse:
            raise ci.TestbedBusy("R2Lab not reserved: 409")
        return 14400

    monkeypatch.setattr(ci, "create_pos_entry", create_pos_entry)
    monkeypatch.setattr(ci, "create_r2lab_lease", create_r2lab_lease)
    monkeypatch.setattr(ci, "delete_pos_entry", lambda nodes, entry_id: calls.append(("delete", entry_id)))
    result = asyncio.run(
        ci.reserve_testbed(
            lambda candidate: SimpleNamespace(candidate=candidate, **vars(prov)),
            ["sopnode-f1", "sopnode-f2"],
            ["sopnode-f3", "sopnode-f4"],
            "turletti",
            directory=directory,
            now=NOW,
        )
    )
    return result, calls


def test_reserve_testbed_takes_the_first_free_candidate(monkeypatch):
    taken = entry(["sopnode-f1"], "alice", "2026-12-08 11:00:00", "2026-12-08 12:00:00")
    (prov, node), calls = reserve(monkeypatch, entries=[taken])
    assert node == "sopnode-f2" and prov.candidate == "sopnode-f2"
    # POS dates in Paris time (NOW is 10:27 UTC)
    assert calls == [
        ("pos", ("sopnode-f3", "sopnode-f4", "sopnode-f2"), "11:20", "12:30"),
        ("r2lab", "2026-12-08T10:20:00+0000"),
    ]


def test_reserve_testbed_extends_our_reservations(monkeypatch):
    ours = entry(["sopnode-f3", "sopnode-f4", "sopnode-f1"], "turletti", "2026-12-08 11:00:00", "2026-12-08 12:00:00")
    running = lease("inria_gitlabrunner", "2026-12-08T10:00:00Z", "2026-12-08T12:00:00Z")
    (_, node), calls = reserve(monkeypatch, entries=[ours], leases=[running])
    assert node == "sopnode-f1"
    assert calls == [("pos", ("sopnode-f3", "sopnode-f4", "sopnode-f1"), "12:00", "12:30")]


@pytest.mark.parametrize(
    ("entries", "leases", "message"),
    [
        ([], [lease("diana_sopnode", "2026-12-08T10:00:00Z", "2026-12-08T11:00:00Z")], "R2Lab leased to diana_sopnode"),
        ([entry(["sopnode-f4"], "alice", "2026-12-08 12:00:00", "2026-12-08 13:00:00")], [], "sopnode-f4 reserved by"),
        (
            [entry(["sopnode-f1", "sopnode-f2"], "alice", "2026-12-08 11:00:00", "2026-12-08 13:00:00")],
            [],
            "no free server among",
        ),
    ],
)
def test_reserve_testbed_busy_reserves_nothing(monkeypatch, entries, leases, message):
    calls = []
    with pytest.raises(ci.TestbedBusy, match=message):
        reserve(monkeypatch, entries=entries, leases=leases, calls=calls)
    assert calls == []


def test_reserve_testbed_deletes_the_pos_entries_when_r2lab_is_refused(monkeypatch):
    calls = []
    with pytest.raises(ci.TestbedBusy, match="R2Lab not reserved"):
        reserve(monkeypatch, refuse={"r2lab"}, calls=calls)
    assert calls == [
        ("pos", ("sopnode-f3", "sopnode-f4", "sopnode-f1"), "11:20", "12:30"),
        ("r2lab", "2026-12-08T10:20:00+0000"),
        ("delete", 1),
    ]


def test_power_off_r2lab(monkeypatch):
    calls = fake_api(monkeypatch)
    ci.power_off_r2lab(R2LAB)
    assert calls == [
        ("POST", ["token", "r2lab"], {"email": "e", "password": "p", "slice": "s"}, None),
        ("POST", ["r2lab-all", "power_off"], None, "T"),
    ]


def test_provision_testbed_waits_for_the_power_off(monkeypatch):
    calls = []

    def power_off(params):
        calls.append("power_off")
        raise RuntimeError("radio API down")

    async def provision_nodes():
        await asyncio.sleep(0.01)
        calls.append("nodes")

    async def provision(resources):
        calls.append(resources)

    monkeypatch.setattr(ci, "power_off_r2lab", power_off)
    monkeypatch.setattr(ci, "_r2lab_params", lambda prov: None)
    prov = SimpleNamespace(
        provision_nodes=provision_nodes,
        provision=provision,
        deployment_model=SimpleNamespace(rus={"jaguar": 0}, ues={"qhat01": 0}),
    )
    with pytest.raises(RuntimeError, match="radio API down"):
        asyncio.run(ci.provision_testbed(prov))
    assert calls == ["power_off", "nodes"]

    monkeypatch.setattr(ci, "power_off_r2lab", lambda params: calls.append("power_off"))
    calls.clear()
    asyncio.run(ci.provision_testbed(prov))
    assert calls[-1] == ["jaguar", "qhat01"] and set(calls[:2]) == {"power_off", "nodes"}


def test_write_status(tmp_path):
    ci.write_status(tmp_path, "busy", reason="R2Lab not reserved")
    assert json.loads((tmp_path / ci.STATUS_FILE).read_text()) == {"status": "busy", "reason": "R2Lab not reserved"}


def test_release_attempts_everything_and_reports_failures():
    calls = []
    nodes = {
        "sopnode-f3": SimpleNamespace(provisioner="pos", is_provisioned=True),
        "sopnode-f1": SimpleNamespace(provisioner="pos", is_provisioned=False),
        "node1": SimpleNamespace(provisioner="bi", is_provisioned=True),
        "node2": SimpleNamespace(provisioner="bi", is_provisioned=True),
    }

    async def unprovision_rus(**kwargs):
        calls.append("rus")
        raise RuntimeError("radio API down")

    async def unprovision_ues(**kwargs):
        calls.append("ues")

    async def unprovision_nodes(nodes, **kwargs):
        calls.append(nodes[0])
        if nodes[0] == "node1":
            raise RuntimeError("slices error")

    async def run_node_command(command, nodes, **kwargs):
        calls.append(f"stop {nodes[0]}")
        assert command == ["sh", "-c", ci.STOP_PODS] and kwargs["become"]

    prov = SimpleNamespace(
        unprovision_rus=unprovision_rus,
        unprovision_ues=unprovision_ues,
        unprovision_nodes=unprovision_nodes,
        run_node_command=run_node_command,
        deployment_model=SimpleNamespace(nodes=nodes),
    )
    failed = asyncio.run(ci.release(prov, ["node1", "node2"]))
    # the pods of a POS server are stopped before it is freed, the VMs need nothing
    assert calls == ["rus", "ues", "stop sopnode-f3", "sopnode-f3", "node1", "node2"]
    assert set(failed) == {"RUs", "node1"}


def test_release_frees_a_server_whose_pods_could_not_be_stopped():
    calls = []
    nodes = {"sopnode-f3": SimpleNamespace(provisioner="pos", is_provisioned=True)}

    async def nothing(**kwargs):
        pass

    async def unprovision_nodes(nodes, **kwargs):
        calls.append(nodes[0])

    async def run_node_command(command, nodes, **kwargs):
        raise RuntimeError("unreachable")

    prov = SimpleNamespace(
        unprovision_rus=nothing,
        unprovision_ues=nothing,
        unprovision_nodes=unprovision_nodes,
        run_node_command=run_node_command,
        deployment_model=SimpleNamespace(nodes=nodes),
    )
    assert set(asyncio.run(ci.release(prov, []))) == {"sopnode-f3 pods"}
    assert calls == ["sopnode-f3"]


def test_release_saved_without_models_releases_nothing(tmp_path):
    assert asyncio.run(ci.release_saved(tmp_path)) is None


def test_release_saved_without_models(tmp_path, capsys):
    assert ci._release_saved(tmp_path) == 0
    assert "nothing was provisioned" in capsys.readouterr().out


def test_release_saved_twice_releases_once(tmp_path, capsys):
    # the notebook released everything: the release step of the CI must not power off again (R2Lab lease given back)
    model = tmp_path / ci.DEPLOYMENT_MODEL_FILE
    model.write_text("nodes: {}\n")
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    (tmp_path / ci.RELEASED_FILE).write_text(json.dumps({"deployment_model": digest, "released_at": "x"}))
    assert ci._release_saved(tmp_path) == 0
    assert "already released" in capsys.readouterr().out


def test_release_saved_of_another_run_releases_again(tmp_path):
    # released file of a former run in the same directory (by hand): the models of this run are released
    (tmp_path / ci.DEPLOYMENT_MODEL_FILE).write_text("nodes: {}\n")
    (tmp_path / ci.RELEASED_FILE).write_text(json.dumps({"deployment_model": "former", "released_at": "x"}))
    with pytest.raises(FileNotFoundError):  # goes on to the models: the metamodel file of this test is missing
        asyncio.run(ci.release_saved(tmp_path))


def test_reserve_testbed_records_its_reservations(monkeypatch, tmp_path):
    reserve(monkeypatch, directory=tmp_path)
    assert json.loads((tmp_path / ci.RESERVATIONS_FILE).read_text()) == {
        "pos_testbed": "sophia",
        "pos_timezone": "Europe/Paris",
        "pos_entries": [
            {
                "nodes": ["sopnode-f3", "sopnode-f4", "sopnode-f1"],
                "id": 1,
                "start": "2026-12-08 11:20:00",
                "end": "2026-12-08 12:30:00",
                "deleted_at": None,
            }
        ],
        "r2lab_lease": {
            "id": 14400,
            "t_from": "2026-12-08T10:20:00+0000",
            "t_until": "2026-12-08T11:30:00+0000",
            "ended_at": None,
        },
    }


def test_release_reservations_keeps_a_trace(monkeypatch, tmp_path):
    record = {
        "pos_testbed": "sophia",
        "pos_timezone": "Europe/Paris",
        "pos_entries": [
            {"nodes": ["sopnode-f3"], "id": 7, "start": "s", "end": "e", "deleted_at": None},
            {"nodes": ["sopnode-f1"], "id": 8, "start": "s", "end": "e", "deleted_at": None},
        ],
        "r2lab_lease": {"id": 14400, "t_from": "f", "t_until": "u", "ended_at": None},
    }
    path = tmp_path / ci.RESERVATIONS_FILE
    path.write_text(json.dumps(record))
    calls = []

    def delete_pos_entry(nodes, entry_id):
        calls.append(("pos", entry_id))
        if entry_id == 8:
            raise RuntimeError("POS down")

    def delete_r2lab_lease(params, lease_id):
        calls.append(("r2lab", lease_id))
        # end of the lease after the deletion, as R2Lab returns it
        return "new end"

    monkeypatch.setattr(ci, "_slices_pos", lambda *args: None)
    monkeypatch.setattr(ci, "delete_pos_entry", delete_pos_entry)
    monkeypatch.setattr(ci, "delete_r2lab_lease", delete_r2lab_lease)
    assert set(asyncio.run(ci.release_reservations(tmp_path, R2LAB))) == {"POS entry 8"}
    trace = json.loads(path.read_text())
    assert trace["pos_entries"][0]["deleted_at"] is not None and trace["pos_entries"][1]["deleted_at"] is None
    assert trace["r2lab_lease"]["t_until"] == "new end" and trace["r2lab_lease"]["ended_at"]
    # a next call deletes what is left only
    calls.clear()
    monkeypatch.setattr(ci, "delete_pos_entry", lambda nodes, entry_id: calls.append(("pos", entry_id)))
    assert asyncio.run(ci.release_reservations(tmp_path, R2LAB)) == {}
    assert calls == [("pos", 8)]
    assert all(entry["deleted_at"] for entry in json.loads(path.read_text())["pos_entries"])
