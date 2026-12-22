import asyncio
import sys
from types import ModuleType, SimpleNamespace

from r2lab_experiments import csi_storage


def test_csi_volume_device():
    assert csi_storage.csi_volume_device("pve/csi") == "mapper/pve-csi"
    assert csi_storage.csi_volume_device("my-vg/csi-data") == "mapper/my--vg-csi--data"


def test_activate_csi_volumes(monkeypatch):
    commands = []

    class Nodes:
        def __init__(self, preceding):
            self.deployment_model = preceding.deployment_model

        async def run_node_command(self, command, nodes, become, quiet):
            commands.append((command, nodes, become))
            return "  /dev/pve/csi 1.00t Vwi-a-tz--\n" if command[0] == "lvs" else ""

    deployment = sys.modules.get("ifran.deployment") or ModuleType("ifran.deployment")
    monkeypatch.setattr(deployment, "ProvisioningManagement", Nodes, raising=False)
    monkeypatch.setitem(sys.modules, "ifran.deployment", deployment)
    manager = SimpleNamespace(deployment_model=None)
    devices = asyncio.run(csi_storage.activate_csi_volumes(manager, {"sopnode-f4": "pve/csi"}))
    assert devices == {"sopnode-f4": "mapper/pve-csi"}
    assert [command for command, _, _ in commands] == [
        ["apt-get", "update", "-qq"],
        ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq", "lvm2", "thin-provisioning-tools"],
        ["lvchange", "-ay", "pve/csi"],
        ["lvs", "--noheadings", "-o", "lv_path,lv_size,lv_attr", "pve/csi"],
    ]
    assert all(nodes == ["sopnode-f4"] and become for _, nodes, become in commands)
    assert asyncio.run(csi_storage.activate_csi_volumes(manager, {})) == {}
