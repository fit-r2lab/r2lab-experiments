"""
OAI gNB on the USRP B210 of an R2Lab miniPC (pc01, pc02), which IFRAN deploys but cannot prepare.

pc01 and pc02 (UM690: AMD Ryzen 9 6900HX, 32 GB) hold a B210 on USB 3. The B210 is a USB device: the gNB pod must run
on the miniPC that holds it, which joins the Kubernetes cluster of the notebook as its RAN node. The R2Lab radio API
knows no B210 and IFRAN has no provisioner for the miniPCs: the deployment model declares the miniPC as an already
provisioned node, reached through the R2Lab gateway (as the R2Lab provisioner of IFRAN does for the UEs), and the B210
as an already provisioned RU without provisioner, as in IFRAN's ``examples/b210/oai-ran``. This module does what IFRAN
does not:

- ``prepare_b210_node`` restarts the miniPC and its B210 (two PDU outlets) with ``rhubarbe pdu`` (R2Lab gateway),
  waits for SSH and for the B210 on the USB bus, then checks that the CPU has AVX2 (OAI's minimum on x86_64), that
  the OS is Debian-based (IFRAN's Kubernetes role uses apt), and whether a Kubernetes node of a previous run is left
  on its disk (the miniPCs are not reimaged: the notebook removes it with IFRAN's ``remove`` action);
- ``check_b210_node_reach`` checks, before Kubernetes, that the miniPC and the Kubernetes control plane reach each
  other on the addresses that kubeadm will use, and that the miniPC reaches the package and image registries;
- ``B210_CELLS``: the cells of the OAI B210 band n78 configurations (targets/PROJECTS/GENERIC-NR-5GC/CONF of
  openairinterface5g: ``gnb.sa.band78.fr1.24PRB.usrpb210.conf`` and ``gnb.sa.band78.fr1.106PRB.usrpb210.conf``), as
  IFRAN metamodel and advanced configuration: IFRAN derives the same carrier and initial BWPs from them.
"""

import asyncio
import re
import time
from typing import Any

from r2lab_experiments.interference import GATEWAY, SSH_OPTIONS, _run, gateway_command, node_ssh_command

__all__ = [
    "B210_CELLS",
    "B210_NODES",
    "B210_USRPS",
    "B210_USB_ID",
    "check_b210_node_reach",
    "default_source_address",
    "node_command",
    "power_b210_node",
    "prepare_b210_node",
    "set_performance_governor",
    "usb_devices",
    "wait_b210",
    "wait_ssh",
]

# R2Lab miniPCs with a B210, and the PDU outlet of the B210 of each one: the B210 has its own outlet, which the power
# of the miniPC does not switch. 2026-12-21: with usrp01 (relay-01@outlet-3) off, no B210 on the USB bus of pc01;
# once usrp01 was on, the B210 showed on pc01. pc02 with usrp02: by their names, not checked yet.
B210_NODES = ("pc01", "pc02")
B210_USRPS = {"pc01": "usrp01", "pc02": "usrp02"}
# USB vendor:product of the Ettus B200/B210 (lsusb: "Ettus Research LLC USRP B210")
B210_USB_ID = "2500:0020"

# Cells of the OAI B210 band n78 configurations. "radio": radioConfiguration of the IFRAN metamodel (TDD pattern of
# both files: 5 ms, 7 DL slots, 6 DL symbols, 2 UL slots, 4 UL symbols); "advanced": advanced_config of the gNB, the
# values that IFRAN 0.0.7 does not derive (its defaults: CORESET0 11, 15 preambles per SSB). IFRAN derives from
# "radio" the number of RBs (24, 106 at 30 kHz: TS 38.104) and the initial BWPs of the files (6325, 28875).
B210_CELLS: dict[str, dict[str, Any]] = {
    # gnb.sa.band78.fr1.106PRB.usrpb210.conf (also IFRAN's examples/b210/oai-ran): 38.16 MHz
    "40MHz": {
        "radio": {
            "nrBand": 78,
            "channelBandwidthMhz": 40,
            "pointAFrequencyArfcn": 640008,
            "ssbArfcn": 641280,
            "prachConfigurationIndex": 98,
        },
        "advanced": {
            "initialDLBWPcontrolResourceSetZero": 12,
            "ssb_perRACH_OccasionAndCB_PreamblesPerSSB": 14,
        },
    },
    # gnb.sa.band78.fr1.24PRB.usrpb210.conf: 8.64 MHz
    "10MHz": {
        "radio": {
            "nrBand": 78,
            "channelBandwidthMhz": 10,
            "pointAFrequencyArfcn": 640032,
            "ssbArfcn": 640320,
            "prachConfigurationIndex": 98,
        },
        "advanced": {
            "initialDLBWPcontrolResourceSetZero": 2,
            "ssb_perRACH_OccasionAndCB_PreamblesPerSSB": 14,
        },
    },
}

# One line per USB device of the node, from sysfs (lsusb may be missing): "vendor:product speed name"
USB_DEVICES = (
    "for d in /sys/bus/usb/devices/*; do [ -f $d/idVendor ] && "
    'echo "$(cat $d/idVendor):$(cat $d/idProduct) $(cat $d/speed) $(cat $d/product 2>/dev/null)"; done; true'
)
OS_RELEASE = ". /etc/os-release && echo $ID $VERSION_ID; echo like: $ID_LIKE"
# CPU model on the first line, then the AVX flags of the CPU
CPU_INFO = "grep -m1 'model name' /proc/cpuinfo; grep -m1 -ow -E 'avx2|avx512f' /proc/cpuinfo | sort -u; true"
# Version of the Python that Ansible runs on the node (ansible_python_interpreter of IFRAN: /usr/bin/python3)
PYTHON_VERSION = "/usr/bin/python3 -c 'import sys; print(*sys.version_info[:2])' || true"
# Kubelet configuration written by kubeadm join and removed by kubeadm reset (IFRAN's k8s remove role)
KUBERNETES_LEFTOVER = "test -e /etc/kubernetes/kubelet.conf && echo leftover || echo clean"
# Source address of the default route: the address that kubeadm advertises (control plane) or that the kubelet
# registers (node)
DEFAULT_SOURCE = "ip -4 route get 1.1.1.1"
# Hosts that IFRAN's Kubernetes role and the pods need from the node: apt, Kubernetes packages, images
REGISTRIES = ("archive.ubuntu.com", "pkgs.k8s.io", "registry-1.docker.io")
# CPU frequency governor of every core set to performance, as IFRAN's examples/b210 does with cpufrequtils (from
# https://kb.ettus.com/USRP_Host_Performance_Tuning_Tips_and_Tricks), through sysfs: no package to install. Prints the
# governors afterwards; nothing when the kernel has no cpufreq driver.
PERFORMANCE_GOVERNOR = (
    "for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do [ -w $g ] && echo performance > $g; done; "
    "cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor 2>/dev/null | sort | uniq -c; true"
)


def node_command(slice_name: str, node: str, command: str, *, user: str = "root") -> list[str]:
    """SSH command running ``command`` as ``user`` on an R2Lab node (pc01...), through the gateway."""
    proxy = f"ssh {' '.join(SSH_OPTIONS)} -W %h:%p {slice_name}@{GATEWAY}"
    return ["ssh", *SSH_OPTIONS, "-o", f"ProxyCommand={proxy}", f"{user}@{node}", command]


def usb_devices(output: str) -> list[dict[str, str]]:
    """USB devices of ``USB_DEVICES`` output: id (vendor:product), speed (Mbit/s), name."""
    devices = []
    for line in output.splitlines():
        device_id, speed, *name = [*line.split(maxsplit=2), "", ""][:3]
        if speed and re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", device_id):
            devices.append({"id": device_id, "speed": speed, "name": name[0]})
    return devices


def default_source_address(route: str) -> str:
    """Source address in the output of ``ip -4 route get``."""
    match = re.search(r"\bsrc (\d+\.\d+\.\d+\.\d+)", route)
    if not match:
        raise RuntimeError(f"No source address in: {route.strip()}")
    return match.group(1)


async def _rhubarbe(slice_name: str, command: str) -> str:
    """Output of a rhubarbe command on the R2Lab gateway, whatever its exit code."""
    try:
        return await _run(gateway_command(slice_name, command), 120)
    except RuntimeError as exc:
        return str(exc).split("\n", 1)[-1]


async def power_b210_node(slice_name: str, node: str, *, on: bool, checks: int = 6, period: float = 5) -> str:
    """
    Power a miniPC or its B210 (``usrp01``...) on or off (``rhubarbe pdu``, through the R2Lab gateway), then check its
    state with ``rhubarbe pdu status`` (``relay-01@outlet-3 (usrp01): ON``), up to ``checks`` times ``period`` seconds
    apart. The exit code and the output of the power command tell nothing: on 2026-12-21, ``rhubarbe pdu off usrp01``
    exited with code 1 and printed nothing, ``rhubarbe pdu off pc01`` on pc01 already off exited with code 1 and
    printed ``relay-01@outlet-1 (pc01) already OFF``. Raises when the state is not reached.
    """
    if node not in (*B210_NODES, *B210_USRPS.values()):
        raise ValueError(f"node must be one of {[*B210_NODES, *B210_USRPS.values()]}")
    state = "ON" if on else "OFF"
    output = await _rhubarbe(slice_name, f"rhubarbe pdu {state.lower()} {node}")
    status = ""
    for check in range(checks):
        if check:
            await asyncio.sleep(period)
        status = await _rhubarbe(slice_name, f"rhubarbe pdu status {node}")
        if re.search(rf"\({node}\): {state}\b", status):
            return output + status
    raise RuntimeError(f"{node}: not {state} after rhubarbe pdu {state.lower()}\n{output}{status}")


async def wait_ssh(slice_name: str, node: str, *, user: str = "root", timeout: float = 600, period: float = 15) -> str:
    """Wait until the node answers SSH after its power on; returns its uptime."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return await _run(node_command(slice_name, node, "uptime", user=user), 60)
        except RuntimeError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(period)


async def wait_b210(
    slice_name: str, node: str, *, user: str = "root", timeout: float = 180, period: float = 5
) -> dict[str, str]:
    """
    Wait until the B210 is on the USB bus of the node; returns it. Before UHD loads its firmware, the B210 shows as
    ``2500:0020 480 WestBridge`` (USB 2, Cypress boot loader); after, as ``2500:0020 5000`` on a USB 3 bus (lsusb on
    pc01, 2026-12-21). Raises with the devices of the bus after ``timeout`` seconds.
    """
    deadline = time.monotonic() + timeout
    while True:
        usb = usb_devices(await _run(node_command(slice_name, node, USB_DEVICES, user=user), 60))
        if b210 := [device for device in usb if device["id"] == B210_USB_ID]:
            return b210[0]
        if time.monotonic() > deadline:
            raise RuntimeError(f"{node}: no B210 ({B210_USB_ID}) on the USB bus after {timeout} s: {usb}")
        await asyncio.sleep(period)


async def prepare_b210_node(
    slice_name: str, node: str, *, user: str = "root", off_seconds: float = 20, quiet: bool = True
) -> dict[str, Any]:
    """
    Restart the miniPC and its B210, then check the node.

    Both are powered off (a node left on keeps the processes of a previous run, such as a gNB still transmitting), the
    miniPC is powered on and answers SSH, then the B210 is powered on and the node waits for it on its USB bus (the
    B210 has its own PDU outlet, ``B210_USRPS``). Raises when the CPU has no AVX2, when the OS is not Debian-based or
    when the B210 does not show on the USB bus. Returns the CPU model, the OS, the B210 seen on the bus and whether a
    Kubernetes node of a previous run is left (``kubernetes_leftover``), which kubeadm join would refuse. Also raises
    when the Python of the node is older than the installed ansible-core accepts on its targets.
    """
    usrp = B210_USRPS[node]
    output = await power_b210_node(slice_name, usrp, on=False)
    output += await power_b210_node(slice_name, node, on=False)
    await asyncio.sleep(off_seconds)
    output += await power_b210_node(slice_name, node, on=True)
    output += await wait_ssh(slice_name, node, user=user)
    output += await power_b210_node(slice_name, usrp, on=True)
    if not quiet:
        print(f"{node}, {usrp}: power off, on\n{output}")

    async def run(command: str) -> str:
        return (await _run(node_command(slice_name, node, command, user=user), 60)).strip()

    cpu = await run(CPU_INFO)
    os_release = await run(OS_RELEASE)
    python = await run(PYTHON_VERSION)
    leftover = await run(KUBERNETES_LEFTOVER)
    # OAI needs AVX2 on x86_64 (doc/system_requirements.md), and its images are built with -march=native of the
    # build host: a CPU without AVX2 stops the gNB with "Illegal instruction"
    if "avx2" not in cpu.split():
        raise RuntimeError(f"{node}: CPU without AVX2 ({cpu.splitlines()[0]}): OAI needs AVX2")
    if not re.search(r"\b(debian|ubuntu)\b", os_release):
        raise RuntimeError(f"{node}: OS not Debian-based ({os_release}): IFRAN installs Kubernetes with apt")
    # The modules of the installed ansible-core refuse an older Python on the node, and IFRAN's roles hide it
    # (2026-12-21: ansible-core 2.21.4 needs 3.9, pc01 had Ubuntu 20.04 and Python 3.8.10: the k8s remove role
    # failed on "object of type 'dict' has no attribute 'rc'")
    from ansible.module_utils.basic import _PY_MIN

    version = tuple(int(part) for part in python.split()) if re.fullmatch(r"\d+ \d+", python) else None
    if version is None or version < _PY_MIN:
        found = ".".join(map(str, version)) if version else f"none ({python!r})"
        raise RuntimeError(
            f"{node}: Python {found} for Ansible, ansible-core needs {'.'.join(map(str, _PY_MIN))} or newer on the "
            f"node ({os_release.splitlines()[0]}): IFRAN's roles cannot run there"
        )
    return {
        "node": node,
        "cpu": cpu.splitlines()[0],
        "os": os_release,
        "python": ".".join(map(str, version)),
        "b210": await wait_b210(slice_name, node, user=user),
        "kubernetes_leftover": leftover == "leftover",
    }


async def set_performance_governor(slice_name: str, node: str, *, user: str = "root") -> str:
    """Set the performance CPU governor on the node; returns the governors of its cores (count per governor)."""
    return await _run(node_command(slice_name, node, PERFORMANCE_GOVERNOR, user=user), 60)


async def check_b210_node_reach(
    manager: Any, slice_name: str, node: str, *, user: str = "root", control_node: str | None = None
) -> dict[str, Any]:
    """
    Check, before Kubernetes, what the miniPC needs to be a node of the cluster of the notebook's VMs.

    The control plane (``control_node``, default the ``master_node`` of the deployment model) and the miniPC must
    reach each other on the source addresses of their default routes, which kubeadm advertises and the kubelet
    registers, and the miniPC must reach the apt, Kubernetes and image registries. Raises with what failed: the R2Lab
    nodes are behind the R2Lab gateway, and the VMs may not reach them. Returns the addresses and results.
    """
    control_node = control_node or manager.deployment_model.params.k8s.master_node
    control_ssh = node_ssh_command(manager, control_node)

    def on_node(command: str) -> list[str]:
        return node_command(slice_name, node, command, user=user)

    node_route, control_route = await asyncio.gather(
        _run(on_node(DEFAULT_SOURCE), 60), _run([*control_ssh, DEFAULT_SOURCE], 60)
    )
    node_ip, control_ip = default_source_address(node_route), default_source_address(control_route)

    def ping(address: str) -> str:
        # exit 0 even when nothing answers: the output tells
        return f"ping -c 3 -W 2 {address} || true"

    def tcp(host: str) -> str:
        return f"timeout 10 bash -c '</dev/tcp/{host}/443' && echo {host} ok || echo {host} unreachable"

    node_to_control, control_to_node, registries = await asyncio.gather(
        _run(on_node(ping(control_ip)), 60),
        _run([*control_ssh, ping(node_ip)], 60),
        _run(on_node("; ".join(tcp(host) for host in REGISTRIES)), 120),
    )
    result = {
        "node": f"{node} {node_ip}",
        "control_plane": f"{control_node} {control_ip}",
        "node_to_control": " 0% packet loss" in node_to_control,
        "control_to_node": " 0% packet loss" in control_to_node,
        "registries": {host: f"{host} ok" in registries for host in REGISTRIES},
    }
    failed = [name for name in ("node_to_control", "control_to_node") if not result[name]]
    failed += [host for host, reached in result["registries"].items() if not reached]
    if failed:
        raise RuntimeError(
            f"{node} cannot be a node of the cluster of {control_node}: {failed} failed\n{result}\n"
            f"--- {node} -> {control_ip}\n{node_to_control}\n--- {control_node} -> {node_ip}\n{control_to_node}"
        )
    return result
