"""Offline tests of r2lab_experiments.b210: no miniPC, no VM, rhubarbe and SSH replaced by fakes."""

import asyncio

import pytest

from r2lab_experiments import b210
from r2lab_experiments.b210 import B210_CELLS, node_command, usb_devices

USB = """1d6b:0002 480 EHCI Host Controller
2500:0020 5000 B210
046d:c31c 1.5 USB Keyboard
"""
RYZEN = "model name\t: AMD Ryzen 9 6900HX with Radeon Graphics\navx2\n"
SANDY_BRIDGE = "model name\t: Intel(R) Core(TM) i7-2600 CPU @ 3.40GHz\n"
UBUNTU = "ubuntu 24.04\nlike: debian\n"


def test_usb_devices_and_ssh():
    devices = usb_devices(USB + "not a device line\n2500:0020\n")
    assert [d["id"] for d in devices] == ["1d6b:0002", "2500:0020", "046d:c31c"]
    assert devices[1] == {"id": "2500:0020", "speed": "5000", "name": "B210"}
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
    monkeypatch, *, cpu=RYZEN, os_release=UBUNTU, python="3 12", usb=(USB,), leftover="", docker="", ssh_failures=0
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
            b210.DOCKER_LEFTOVER: docker,
        }.get(command, "")

    async def sleep(_):
        return None

    monkeypatch.setattr(b210, "_run", run)
    monkeypatch.setattr(b210.asyncio, "sleep", sleep)
    return calls


def test_prepare_b210_node(monkeypatch):
    # the B210 shows after its power on, first in its boot loader (WestBridge, USB 2)
    calls = fake_node(
        monkeypatch, ssh_failures=2, leftover="/etc/kubernetes\n/usr/bin/kubeadm\n", usb=(NO_B210, NO_B210, WESTBRIDGE)
    )
    found = asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    assert found["cpu"].endswith("Ryzen 9 6900HX with Radeon Graphics") and found["python"] == "3.12"
    assert found["b210"] == {"id": "2500:0020", "speed": "480", "name": "WestBridge"}
    assert found["kubernetes_leftover"] == ["/etc/kubernetes", "/usr/bin/kubeadm"]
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


def test_prepare_node_without_b210(monkeypatch):
    # the other miniPC, a worker for the monitoring: its B210 powered off and left off, not waited for on USB
    calls = fake_node(monkeypatch, usb=(NO_B210,))
    found = asyncio.run(b210.prepare_b210_node("slice", "pc01", b210=False))
    assert found["b210"] is None and found["kubernetes_leftover"] == []
    assert [call for call in calls if call.startswith("rhubarbe pdu") and "status" not in call] == [
        "rhubarbe pdu off usrp01",
        "rhubarbe pdu off pc01",
        "rhubarbe pdu on pc01",
    ]
    assert b210.USB_DEVICES not in calls


def test_prepare_node_removes_docker(monkeypatch):
    # 2026-12-21: pc02 kept the Docker of its demo-oai.py setup: purged, with its images, before the leftovers are
    # looked for (the /var/lib/containerd of containerd.io is one, for IFRAN's remove action)
    calls = fake_node(monkeypatch, docker="containerd.io\ndocker-ce\n/var/lib/docker\n")
    found = asyncio.run(b210.prepare_b210_node("slice", "pc01"))
    assert found["docker_removed"] == ["containerd.io", "docker-ce", "/var/lib/docker"]
    purge = b210.docker_purge_command(["containerd.io", "docker-ce"])
    assert purge.endswith("purge -y containerd.io docker-ce && rm -rf /var/lib/docker /etc/docker")
    assert "autoremove" not in purge
    assert calls.index(b210.DOCKER_LEFTOVER) < calls.index(purge) < calls.index(b210.KUBERNETES_LEFTOVER)
    # 2026-12-22: Docker purged by hand on pc02, its images left: only them deleted
    calls = fake_node(monkeypatch, docker="/var/lib/docker\n")
    assert asyncio.run(b210.prepare_b210_node("slice", "pc01"))["docker_removed"] == ["/var/lib/docker"]
    assert "rm -rf /var/lib/docker /etc/docker" in calls
    # the other miniPC (monitoring, b210=False) too
    calls = fake_node(monkeypatch, docker="docker-ce\n")
    found = asyncio.run(b210.prepare_b210_node("slice", "pc01", b210=False))
    assert found["docker_removed"] == ["docker-ce"] and b210.docker_purge_command(["docker-ce"]) in calls
    # no Docker: nothing run
    calls = fake_node(monkeypatch)
    assert asyncio.run(b210.prepare_b210_node("slice", "pc01"))["docker_removed"] == []
    assert not any("rm -rf" in call for call in calls)


def test_load_fit_node(monkeypatch):
    # the monitoring node: fit01 reimaged with Ubuntu 26.04, then checked as the miniPCs (no AVX2: no OAI there)
    calls = fake_node(monkeypatch, cpu=SANDY_BRIDGE, os_release="ubuntu 26.04\nlike: debian\n", python="3 14")
    found = asyncio.run(b210.load_fit_node("slice", "fit01"))
    assert found["python"] == "3.14" and found["image"] == "ubuntu-26" and "i7-2600" in found["cpu"]
    assert calls[:3] == ["rhubarbe load -t 600 -i ubuntu-26 1", "rhubarbe wait -t 60 1", "uptime"]
    fake_node(monkeypatch, python="3 8")
    with pytest.raises(RuntimeError, match=r"fit02: Python 3\.8 for Ansible"):
        asyncio.run(b210.load_fit_node("slice", "fit02"))
    with pytest.raises(ValueError, match="not a fit node"):
        asyncio.run(b210.load_fit_node("slice", "pc02"))
    calls = fake_node(monkeypatch)
    asyncio.run(b210.power_off_fit_node("slice", "fit12"))
    assert calls == ["rhubarbe off 12"]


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
    # a clean node (after IFRAN's remove action): nothing left
    fake_node(monkeypatch)
    assert asyncio.run(b210.prepare_b210_node("slice", "pc01"))["kubernetes_leftover"] == []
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


def test_pin_calico_to_node_ip(monkeypatch):
    def fake(detections, addresses):
        calls = []
        answers = iter(detections)

        async def run(args, timeout):
            command = args[-1]
            calls.append(command)
            if command == b210.CALICO_DETECTION:
                return next(answers)
            return addresses if command == b210.NODE_ADDRESSES else ""

        async def sleep(_):
            return None

        monkeypatch.setattr(b210, "_run", run)
        monkeypatch.setattr(b210.asyncio, "sleep", sleep)
        return calls

    # the operator applies the patch after a while; then each node has the same kubelet and Calico addresses
    calls = fake(
        ["first-found", "kubernetes-internal-ip"],
        "pc01 192.168.3.91 192.168.3.91/24\nfit01 192.168.3.1 192.168.3.1/24\n",
    )
    found = asyncio.run(b210.pin_calico_to_node_ip("slice", "pc01"))
    assert found == {"pc01": ("192.168.3.91", "192.168.3.91"), "fit01": ("192.168.3.1", "192.168.3.1")}
    assert calls == [
        b210.CALICO_NODE_IP,
        b210.CALICO_DETECTION,
        b210.CALICO_DETECTION,
        b210.CALICO_ROLLOUT,
        b210.NODE_ADDRESSES,
    ]
    # the default of the operator (firstFound) removed: two methods leave it Degraded, on first-found
    assert '"nodeAddressAutodetectionV4":{"firstFound":null,"kubernetes":"NodeInternalIP"}' in b210.CALICO_NODE_IP
    # fit01 left on another interface by Calico
    fake(["kubernetes-internal-ip"], "pc01 192.168.3.91 192.168.3.91/24\nfit01 192.168.3.1 192.168.2.1/24\n")
    with pytest.raises(RuntimeError, match=r"'fit01': \('192\.168\.3\.1', '192\.168\.2\.1'\)"):
        asyncio.run(b210.pin_calico_to_node_ip("slice", "pc01"))
    fake(["first-found"] * 100, "")
    with pytest.raises(RuntimeError, match="calico-node not reconfigured"):
        asyncio.run(b210.pin_calico_to_node_ip("slice", "pc01", timeout=0))


def test_remove_run_files(monkeypatch):
    calls = []

    async def run(args, timeout):
        calls.append(args)
        return "4.0K\t/root/helm-charts\n52M\t/var/log/pods\n"

    monkeypatch.setattr(b210, "_run", run)
    assert "/var/log/pods" in asyncio.run(b210.remove_run_files("slice", "pc01"))
    assert calls[-1][-2:] == ["root@pc01", b210.REMOVE_RUN_FILES]
    assert "rm -rf ~/helm-charts /var/lib/nador /var/log/pods;" in b210.REMOVE_RUN_FILES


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
