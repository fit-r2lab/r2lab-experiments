"""Offline tests of r2lab_experiments.b210: no miniPC, no VM, rhubarbe and SSH replaced by fakes."""

import asyncio

import pytest

from r2lab_experiments import b210
from r2lab_experiments.b210 import B210_CELLS, default_source_address, node_command, usb_devices

USB = """1d6b:0002 480 EHCI Host Controller
2500:0020 5000 B210
046d:c31c 1.5 USB Keyboard
"""
RYZEN = "model name\t: AMD Ryzen 9 6900HX with Radeon Graphics\navx2\n"
SANDY_BRIDGE = "model name\t: Intel(R) Core(TM) i7-2600 CPU @ 3.40GHz\n"
UBUNTU = "ubuntu 24.04\nlike: debian\n"
NODE_ROUTE = "1.1.1.1 via 192.168.3.100 dev eth0 src 192.168.3.71 uid 0\n    cache\n"
VM_ROUTE = "1.1.1.1 via 10.0.0.1 dev ens3 src 10.0.0.12 uid 0\n    cache\n"
PING_OK = "3 packets transmitted, 3 received, 0% packet loss, time 2003ms\n"
PING_LOST = "3 packets transmitted, 0 received, 100% packet loss, time 2040ms\n"


def test_usb_devices_address_and_ssh():
    devices = usb_devices(USB + "not a device line\n2500:0020\n")
    assert [d["id"] for d in devices] == ["1d6b:0002", "2500:0020", "046d:c31c"]
    assert devices[1] == {"id": "2500:0020", "speed": "5000", "name": "B210"}
    assert default_source_address(NODE_ROUTE) == "192.168.3.71"
    with pytest.raises(RuntimeError, match="No source address"):
        default_source_address("unreachable")
    command = node_command("slice", "pc01", "uptime")
    assert command[-2:] == ["root@pc01", "uptime"]
    assert any("slice@faraday.inria.fr" in arg for arg in command)


NO_B210 = "0e8d:0608 480 Wireless_Device\n1d6b:0002 480 xHCI Host Controller\n"
WESTBRIDGE = "2500:0020 480 WestBridge\n" + NO_B210


def fake_pdu(states, command):
    """
    The rhubarbe pdu commands as seen on 2026-12-21: a power command exits with code 1, printing nothing (usrp01 on) or
    "already OFF" (pc01 off); status prints "relay-01@outlet-3 (usrp01): ON".
    """
    action, device = command.split()[2:]
    if action == "status":
        return f"relay-01@outlet-3 ({device}): {states.get(device, 'OFF')}\n"
    state = action.upper()
    already = f"relay-01@outlet-1 ({device}) already {state}\n" if states.get(device, "OFF") == state else ""
    states[device] = state
    raise RuntimeError(f"exit code 1: {command}\n{already}")


def fake_node(
    monkeypatch, *, cpu=RYZEN, os_release=UBUNTU, python="3 12", usb=(USB,), leftover="clean", ssh_failures=0
):
    """``usb``: what the USB bus shows at each look, the last one repeated."""
    calls = []
    states = {"usrp01": "ON", "pc01": "OFF"}  # as found on 2026-12-21

    async def run(args, timeout):
        command = args[-1]
        calls.append(command)
        if command.startswith("rhubarbe pdu"):
            return fake_pdu(states, command)
        if command == "uptime" and calls.count("uptime") <= ssh_failures:
            raise RuntimeError("exit code 255: ssh: connect to host pc01 port 22: No route to host")
        if command == b210.USB_DEVICES:
            return usb[min(calls.count(command), len(usb)) - 1]
        return {
            b210.CPU_INFO: cpu,
            b210.OS_RELEASE: os_release,
            b210.PYTHON_VERSION: python,
            b210.KUBERNETES_LEFTOVER: leftover,
        }.get(command, "")

    async def sleep(_):
        return None

    monkeypatch.setattr(b210, "_run", run)
    monkeypatch.setattr(b210.asyncio, "sleep", sleep)
    return calls


def test_prepare_b210_node(monkeypatch):
    # the B210 shows after its power on, first in its boot loader (WestBridge, USB 2)
    calls = fake_node(monkeypatch, ssh_failures=2, leftover="leftover\n", usb=(NO_B210, NO_B210, WESTBRIDGE))
    found = asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    assert found["cpu"].endswith("Ryzen 9 6900HX with Radeon Graphics") and found["python"] == "3.12"
    assert found["b210"] == {"id": "2500:0020", "speed": "480", "name": "WestBridge"} and found["kubernetes_leftover"]
    # both outlets off, the miniPC on until SSH answers, then the B210 on and waited for; each state checked
    assert calls[:11] == [
        "rhubarbe pdu off usrp01",
        "rhubarbe pdu status usrp01",
        "rhubarbe pdu off pc01",
        "rhubarbe pdu status pc01",
        "rhubarbe pdu on pc01",
        "rhubarbe pdu status pc01",
        "uptime",
        "uptime",
        "uptime",
        "rhubarbe pdu on usrp01",
        "rhubarbe pdu status usrp01",
    ]
    assert calls.count(b210.USB_DEVICES) == 3


def test_prepare_b210_node_checks(monkeypatch):
    # 2026-12-21: usrp01 off, the bus of pc01 shows no B210
    fake_node(monkeypatch, usb=(NO_B210,))
    with pytest.raises(RuntimeError, match=r"no B210 \(2500:0020\) on the USB bus after 0 s"):
        asyncio.run(b210.wait_b210("slice", "pc01", timeout=0))
    fake_node(monkeypatch, os_release="fedora 41\nlike: \n")
    with pytest.raises(RuntimeError, match="not Debian-based"):
        asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    # pc01 on 2026-12-21: Ubuntu 20.04, Python 3.8.10, refused by ansible-core 2.21
    fake_node(monkeypatch, os_release="ubuntu 20.04\nlike: debian\n", python="3 8")
    with pytest.raises(RuntimeError, match=r"pc01: Python 3\.8 for Ansible, ansible-core needs 3\.\d+ or newer"):
        asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    fake_node(monkeypatch, python="")
    with pytest.raises(RuntimeError, match=r"Python none \(''\)"):
        asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    # a CPU without AVX2 (the i7-2600 of the standard fit nodes) would stop the gNB with "Illegal instruction"
    fake_node(monkeypatch, cpu=SANDY_BRIDGE)
    with pytest.raises(RuntimeError, match="without AVX2"):
        asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    with pytest.raises(ValueError, match="node must be one of"):
        asyncio.run(b210.power_b210_node("slice", "pc03", on=True))
    assert b210.B210_USRPS == {"pc01": "usrp01", "pc02": "usrp02"}


@pytest.mark.parametrize("on", [False, True])
def test_power_checks_the_state(monkeypatch, on):
    """The power command exits with code 1 whatever happened (2026-12-21): the status decides."""
    states = {"usrp01": "OFF" if on else "ON"}

    async def run(args, timeout):
        return fake_pdu(states, args[-1])

    async def sleep(_):
        return None

    monkeypatch.setattr(b210, "_run", run)
    monkeypatch.setattr(b210.asyncio, "sleep", sleep)
    state = "ON" if on else "OFF"
    assert asyncio.run(b210.power_b210_node("slice", "usrp01", on=on)) == f"relay-01@outlet-3 (usrp01): {state}\n"
    # already in that state: "already ..." then the status
    assert "already" in asyncio.run(b210.power_b210_node("slice", "usrp01", on=on))


def test_power_fails_when_the_state_is_not_reached(monkeypatch):
    calls = []

    async def run(args, timeout):
        calls.append(args[-1])
        if "status" in args[-1]:
            return "relay-01@outlet-3 (usrp02): ON\n"
        raise RuntimeError(f"exit code 1: {args[-1]}\nNot booked")

    async def sleep(_):
        return None

    monkeypatch.setattr(b210, "_run", run)
    monkeypatch.setattr(b210.asyncio, "sleep", sleep)
    with pytest.raises(RuntimeError, match=r"usrp02: not OFF after rhubarbe pdu off\nNot booked"):
        asyncio.run(b210.power_b210_node("slice", "usrp02", on=False, checks=3))
    assert calls.count("rhubarbe pdu status usrp02") == 3


class FakeManager:
    class deployment_model:  # noqa: N801 - stands for the attribute
        class params:  # noqa: N801
            class k8s:  # noqa: N801
                master_node = "node1"


def fake_reach(monkeypatch, *, control_to_node, registries):
    async def run(args, timeout):
        command = args[-1]
        on_node = "root@pc01" in args
        if command == b210.DEFAULT_SOURCE:
            return NODE_ROUTE if on_node else VM_ROUTE
        if command.startswith("ping"):
            return PING_OK if on_node else control_to_node
        return registries

    monkeypatch.setattr(b210, "_run", run)
    monkeypatch.setattr(b210, "node_ssh_command", lambda manager, node: ["ssh", f"root@{node}"])


def test_check_b210_node_reach(monkeypatch):
    fake_reach(
        monkeypatch,
        control_to_node=PING_OK,
        registries="archive.ubuntu.com ok\npkgs.k8s.io ok\nregistry-1.docker.io ok\n",
    )
    result = asyncio.run(b210.check_b210_node_reach(FakeManager(), "slice", "pc01"))
    assert result["node"] == "pc01 192.168.3.71" and result["control_plane"] == "node1 10.0.0.12"
    assert result["node_to_control"] and result["control_to_node"] and all(result["registries"].values())


def test_check_b210_node_reach_reports_what_failed(monkeypatch):
    fake_reach(
        monkeypatch,
        control_to_node=PING_LOST,
        registries="archive.ubuntu.com ok\npkgs.k8s.io unreachable\nregistry-1.docker.io ok\n",
    )
    with pytest.raises(RuntimeError, match=r"\['control_to_node', 'pkgs.k8s.io'\] failed"):
        asyncio.run(b210.check_b210_node_reach(FakeManager(), "slice", "pc01"))


def test_performance_governor(monkeypatch):
    calls = []

    async def run(args, timeout):
        calls.append(args)
        return "     16 performance"

    monkeypatch.setattr(b210, "_run", run)
    assert asyncio.run(b210.set_performance_governor("slice", "pc02")) == "     16 performance"
    assert calls[-1][-2:] == ["root@pc02", b210.PERFORMANCE_GOVERNOR]


@pytest.mark.parametrize(("cell", "rbs", "bwp"), [("10MHz", 24, 6325), ("40MHz", 106, 28875)])
def test_cells_give_the_carrier_of_the_oai_files(cell, rbs, bwp):
    # IFRAN 0.0.7 derives the carrier and the initial BWPs of the OAI B210 files from the cell
    from ifran.models.deployment import DeploymentModel
    from ifran.models.provisioning import MergedRU
    from ifran.utils.radio import derive_oai_ran_config
    from metamodel_3gpp.models.metamodel import MetaModel

    tdd = {
        "periodicityMilliseconds": 5,
        "nrofDownlinkSlots": 7,
        "nrofDownlinkSymbols": 6,
        "nrofUplinkSlots": 2,
        "nrofUplinkSymbols": 4,
    }
    radio = {**B210_CELLS[cell]["radio"], "tddConfiguration": tdd}
    metamodel = MetaModel.model_validate(
        {
            "rus": {"b210": {"type": "real", "numberOfTxPorts": 1, "numberOfRxPorts": 1}},
            "ran": {"components": {"gnb": {"type": "gnb", "config": {"radioConfiguration": radio, "ru": "b210"}}}},
        }
    )
    gnb_deployment = {"type": "gnb", "node_name": "pc01", "advanced_config": B210_CELLS[cell]["advanced"]}
    deployment = DeploymentModel.model_validate(
        {
            "rus": {"b210": {"vendor": "usrp", "model": "b210", "is_provisioned": True, "provisioner": None}},
            "ran": {"implementation": "oai", "components": {"gnb": gnb_deployment}},
        }
    )
    gnb = metamodel.ran.components["gnb"]
    gnb.config.ru = MergedRU.model_validate(
        {**metamodel.rus["b210"].model_dump(), **deployment.rus["b210"].model_dump()}
    )
    derived = derive_oai_ran_config(gnb, deployment.ran.components["gnb"])
    assert derived["bandwidth_rb"] == rbs
    assert derived["bwp_location_and_bandwidth"] == bwp
    assert derived["oai_tdd_periodicity"] == 6  # dl_UL_TransmissionPeriodicity of the OAI files
    assert derived["radio"] == "b2xx"
    assert derived["additional_flags"] == "-E --continuous-tx"
    assert gnb.config.radioConfiguration.prachConfigurationIndex == 98
