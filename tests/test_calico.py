import asyncio
import json
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from r2lab_experiments import calico

ADDRESSES = (
    "node1 10.123.232.197 10.123.232.197/16\n"
    "node10 10.123.44.171 10.123.44.171/16\n"
    "sopnode-f1 172.28.2.76 192.168.236.107/24\n"
)
PINNED = ADDRESSES.replace("192.168.236.107/24", "172.28.2.76/26")


def fake(monkeypatch, detections, addresses, reached="ok"):
    calls = []
    detections = iter(detections)
    addresses = iter(addresses)

    class Nodes:
        def __init__(self, preceding):
            self.deployment_model = preceding.deployment_model

        async def run_node_command(self, command, **kwargs):
            calls.append((command, kwargs))
            if command == calico.NODE_ADDRESSES:
                output = next(addresses)
            elif command == calico.CALICO_DETECTION:
                output = next(detections)
            elif command[0] == "sh":
                output = "".join(f"{reached} {address}\n" for address in command[4:])
            elif command == calico.CALICO_STATUS:
                output = "calico False False True 1m Invalid Installation"
            else:
                output = ""
            return {"node1": f"{output}\n"}

    async def sleep(_):
        return None

    deployment = sys.modules.get("ifran.deployment") or ModuleType("ifran.deployment")
    monkeypatch.setattr(deployment, "ProvisioningManagement", Nodes, raising=False)
    monkeypatch.setitem(sys.modules, "ifran.deployment", deployment)
    monkeypatch.setattr(calico.asyncio, "sleep", sleep)
    params = SimpleNamespace(k8s=SimpleNamespace(master_node="node1"))
    return SimpleNamespace(deployment_model=SimpleNamespace(params=params)), calls


def test_pin_calico_to_master(monkeypatch):
    manager, calls = fake(monkeypatch, ["first-found", "can-reach=10.123.232.197"], [ADDRESSES, PINNED])
    found = asyncio.run(calico.pin_calico_to_master(manager))
    assert found["sopnode-f1"] == ("172.28.2.76", "172.28.2.76")
    assert [command for command, _ in calls] == [
        calico.NODE_ADDRESSES,
        calico.calico_can_reach("10.123.232.197"),
        calico.CALICO_DETECTION,
        calico.CALICO_DETECTION,
        calico.CALICO_ROLLOUT,
        calico.NODE_ADDRESSES,
        calico.reachability(["10.123.44.171", "172.28.2.76"]),
    ]
    # on the master node, as root (admin.conf), one output per node
    assert all(kwargs == {"nodes": ["node1"], "become": True, "quiet": True, "flatten": False} for _, kwargs in calls)
    # only canReach left: the operator refuses two methods
    patch = json.loads(calico.calico_can_reach("10.123.232.197")[-1])
    assert patch["spec"]["calicoNetwork"]["nodeAddressAutodetectionV4"] == {
        "firstFound": None,
        "kubernetes": None,
        "canReach": "10.123.232.197",
    }


def test_pin_calico_to_master_unreachable(monkeypatch):
    manager, _ = fake(monkeypatch, ["can-reach=10.123.232.197"], [ADDRESSES, ADDRESSES], reached="unreachable")
    with pytest.raises(RuntimeError, match=r"unreachable \['10\.123\.44\.171', '192\.168\.236\.107'\]"):
        asyncio.run(calico.pin_calico_to_master(manager))


def test_pin_calico_to_master_not_reconfigured(monkeypatch):
    manager, _ = fake(monkeypatch, ["first-found"] * 100, [ADDRESSES])
    with pytest.raises(RuntimeError, match="calico-node not reconfigured .* Invalid Installation"):
        asyncio.run(calico.pin_calico_to_master(manager, timeout=0))


def test_reachability_script():
    # the command that run_node_command gives to ansible.builtin.command (argv), without the ping of real addresses
    command = calico.reachability(["127.0.0.1", "192.0.2.1"])
    script = command[2].replace("ping -c 2 -W 2", "test 127.0.0.1 =")
    output = subprocess.run([*command[:2], script, *command[3:]], capture_output=True, text=True, check=True).stdout
    assert output == "ok 127.0.0.1\nunreachable 192.0.2.1\n"


def test_commands_are_not_templated_by_ansible():
    # run_node_command gives the argv to Ansible, which would template "{{", "{%" and "{#"
    commands = [calico.NODE_ADDRESSES, calico.CALICO_DETECTION, calico.CALICO_ROLLOUT, calico.CALICO_STATUS]
    commands += [calico.calico_can_reach("10.123.232.197"), calico.reachability(["172.28.2.76"])]
    assert not [arg for command in commands for arg in command if any(m in arg for m in ("{{", "{%", "{#"))]
