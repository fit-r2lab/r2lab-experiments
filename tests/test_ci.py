import asyncio
import io
import json
import urllib.error
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from r2lab_experiments import ci


class FakeProv:
    """ProvisioningManagement stand-in: records the reservations, refuses those of ``busy``."""

    def __init__(self, candidate, calls, busy=()):
        self.candidate = candidate
        self.calls = calls
        self.busy = set(busy)

    async def reserve_nodes(self, nodes, **kwargs):
        self.calls.append(("nodes", tuple(nodes), kwargs["force"]))
        if self.busy & set(nodes):
            raise RuntimeError("calendar event refused")


def reserve(monkeypatch, busy=()):
    calls = []

    def lease_r2lab(params):
        calls.append(("r2lab", params))
        if "r2lab" in busy:
            raise ci.TestbedBusy("R2Lab not reserved: 409")
        return "leased"

    monkeypatch.setattr(ci, "lease_r2lab", lease_r2lab)
    monkeypatch.setattr(ci, "_r2lab_params", lambda prov: prov.candidate)
    result = asyncio.run(
        ci.reserve_testbed(
            lambda candidate: FakeProv(candidate, calls, busy),
            ["sopnode-f1", "sopnode-f2"],
            ["sopnode-f3", "sopnode-f4"],
        )
    )
    return result, calls


def test_reserve_testbed_takes_the_first_free_candidate(monkeypatch):
    (prov, node), calls = reserve(monkeypatch, busy={"sopnode-f1"})
    assert node == "sopnode-f2" and prov.candidate == "sopnode-f2"
    assert calls == [
        ("r2lab", "sopnode-f1"),
        ("nodes", ("sopnode-f3", "sopnode-f4"), True),
        ("nodes", ("sopnode-f1",), True),
        ("nodes", ("sopnode-f2",), True),
    ]


@pytest.mark.parametrize(
    ("busy", "message"),
    [
        ({"r2lab"}, "R2Lab not reserved"),
        ({"sopnode-f4"}, "sopnode-f3, sopnode-f4 not reserved"),
        ({"sopnode-f1", "sopnode-f2"}, "no free server among"),
    ],
)
def test_reserve_testbed_busy(monkeypatch, busy, message):
    with pytest.raises(ci.TestbedBusy, match=message):
        reserve(monkeypatch, busy=busy)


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


def lease(slice_name, t_from, t_until):
    return {"id": 1, "slice_name": slice_name, "t_from": t_from, "t_until": t_until}


def test_lease_r2lab_new_lease_covers_the_whole_period(monkeypatch):
    calls = fake_api(monkeypatch, [lease("other", "2026-12-08T08:00:00Z", "2026-12-08T10:00:00Z")])
    assert ci.lease_r2lab(R2LAB, now=NOW) == "lease 2 of inria_gitlabrunner from 10:20 to 11:30 UTC"
    assert calls[-1] == (
        "POST",
        ["r2labapi.inria.fr", "leases"],
        {
            "resource_id": 1,
            "slice_name": "inria_gitlabrunner",
            "t_from": "2026-12-08T10:20:00+0000",
            "t_until": "2026-12-08T11:30:00+0000",
        },
        "T",
    )


def test_lease_r2lab_keeps_a_running_lease_of_the_slice(monkeypatch):
    calls = fake_api(monkeypatch, [lease("inria_gitlabrunner", "2026-12-08T10:00:00Z", "2026-12-08T12:00:00Z")])
    assert ci.lease_r2lab(R2LAB, now=NOW) == "lease 1 of inria_gitlabrunner kept (until 12:00 UTC)"
    assert [method for method, *_ in calls] == ["POST", "GET"]


def test_lease_r2lab_extends_a_running_lease_ending_too_early(monkeypatch):
    calls = fake_api(monkeypatch, [lease("inria_gitlabrunner", "2026-12-08T10:00:00Z", "2026-12-08T11:00:00Z")])
    assert ci.lease_r2lab(R2LAB, now=NOW).endswith("from 11:00 to 11:30 UTC")
    assert calls[-1][2]["t_from"] == "2026-12-08T11:00:00+0000"


def test_lease_r2lab_refused(monkeypatch):
    fake_api(monkeypatch, refuse=True)
    with pytest.raises(ci.TestbedBusy, match="R2Lab not reserved: Overlaps with lease 1"):
        ci.lease_r2lab(R2LAB, now=NOW)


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

    prov = SimpleNamespace(
        unprovision_rus=unprovision_rus,
        unprovision_ues=unprovision_ues,
        unprovision_nodes=unprovision_nodes,
        deployment_model=SimpleNamespace(nodes=nodes),
    )
    failed = asyncio.run(ci.release(prov, ["node1", "node2"]))
    assert calls == ["rus", "ues", "sopnode-f3", "node1", "node2"]
    assert set(failed) == {"RUs", "node1"}


def test_release_saved_without_models(tmp_path, capsys):
    assert ci._release_saved(tmp_path) == 0
    assert "nothing was provisioned" in capsys.readouterr().out
