import asyncio
import json
from types import SimpleNamespace

import pytest

from r2lab_experiments import ci


class FakeProv:
    """ProvisioningManagement stand-in: records the reservations, refuses those of ``busy``."""

    def __init__(self, candidate, calls, busy=()):
        self.candidate = candidate
        self.calls = calls
        self.busy = set(busy)

    async def reserve_rus(self, **kwargs):
        self.calls.append(("rus", self.candidate, kwargs["force"]))
        if "r2lab" in self.busy:
            raise RuntimeError("lease refused")

    async def reserve_nodes(self, nodes, **kwargs):
        self.calls.append(("nodes", tuple(nodes), kwargs["force"]))
        if self.busy & set(nodes):
            raise RuntimeError("calendar event refused")


def reserve(busy=()):
    calls = []
    result = asyncio.run(
        ci.reserve_testbed(
            lambda candidate: FakeProv(candidate, calls, busy),
            ["sopnode-f1", "sopnode-f2"],
            ["sopnode-f3", "sopnode-f4"],
        )
    )
    return result, calls


def test_reserve_testbed_takes_the_first_free_candidate():
    (prov, node), calls = reserve(busy={"sopnode-f1"})
    assert node == "sopnode-f2" and prov.candidate == "sopnode-f2"
    assert calls == [
        ("rus", "sopnode-f1", True),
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
def test_reserve_testbed_busy(busy, message):
    with pytest.raises(ci.TestbedBusy, match=message):
        reserve(busy=busy)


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
