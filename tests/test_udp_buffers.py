import asyncio
import sys
from types import ModuleType, SimpleNamespace

from r2lab_experiments import udp_buffers


def test_raise_udp_receive_buffers_on_the_vms_only(monkeypatch):
    calls = []

    class Nodes:
        def __init__(self, preceding):
            self.deployment_model = preceding.deployment_model

        async def run_node_command(self, **kwargs):
            calls.append(kwargs)
            return ""

    deployment = sys.modules.get("ifran.deployment") or ModuleType("ifran.deployment")
    monkeypatch.setattr(deployment, "ProvisioningManagement", Nodes, raising=False)
    monkeypatch.setitem(sys.modules, "ifran.deployment", deployment)
    nodes = {
        "node1": SimpleNamespace(provisioner="bi"),
        "node10": SimpleNamespace(provisioner="bi"),
        "sopnode-f3": SimpleNamespace(provisioner="pos"),
    }
    manager = SimpleNamespace(deployment_model=SimpleNamespace(nodes=nodes))
    assert asyncio.run(udp_buffers.raise_udp_receive_buffers(manager)) == ["node1", "node10"]
    assert calls == [
        {
            "command": ["sysctl", "-w", "net.core.rmem_max=134217728", "net.core.rmem_default=134217728"],
            "nodes": ["node1", "node10"],
            "become": True,
            "quiet": True,
        }
    ]


def test_raise_udp_receive_buffers_on_extra_nodes(monkeypatch):
    calls = []

    class Nodes:
        def __init__(self, preceding):
            self.deployment_model = preceding.deployment_model

        async def run_node_command(self, **kwargs):
            calls.append(kwargs)
            return ""

    deployment = sys.modules.get("ifran.deployment") or ModuleType("ifran.deployment")
    monkeypatch.setattr(deployment, "ProvisioningManagement", Nodes, raising=False)
    monkeypatch.setitem(sys.modules, "ifran.deployment", deployment)
    nodes = {
        "node2": SimpleNamespace(provisioner="bi"),
        "sopnode-f3": SimpleNamespace(provisioner="pos"),
        "sopnode-f4": SimpleNamespace(provisioner="pos"),
    }
    manager = SimpleNamespace(deployment_model=SimpleNamespace(nodes=nodes))
    result = asyncio.run(udp_buffers.raise_udp_receive_buffers(manager, extra_nodes=["sopnode-f4", "node2"]))
    assert result == ["node2", "sopnode-f4"]
    assert calls[0]["nodes"] == ["node2", "sopnode-f4"]
