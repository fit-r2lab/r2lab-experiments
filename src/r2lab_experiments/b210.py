"""
OAI gNB on the USRP B210 of an R2Lab miniPC (pc01, pc02), which IFRAN deploys but cannot prepare.

pc01 and pc02 (UM690: AMD Ryzen 9 6900HX, 32 GB) hold a B210 on USB 3. The B210 is a USB device: the gNB pod must run
on the miniPC that holds it. The miniPCs are on the R2Lab control network (192.168.3.0/24, behind the R2Lab gateway),
which neither the BI VMs nor the SophiaNode servers reach (2026-12-21: no route from the VMs; from sopnode-f3, the
R2Lab USRP VLAN reaches the N3xx but not pc01, whose ARP fails), and IFRAN 0.0.7 lets Kubernetes use the address of
the default route of each node: the notebook runs the whole network on the miniPC, a one-node cluster (control plane,
core and gNB), as IFRAN's ``examples/b210/oai-ran`` does. The R2Lab radio API knows no B210 and IFRAN has no
provisioner for the miniPCs: the deployment model declares the miniPC as an already provisioned node, reached through
the R2Lab gateway (as the R2Lab provisioner of IFRAN does for the UEs), and the B210 as an already provisioned RU
without provisioner. This module does what IFRAN does not:

- ``prepare_b210_node`` restarts the miniPC and its B210 (or only the miniPC, its B210 left off, for a miniPC worker
  without radio) (two PDU outlets) with ``rhubarbe pdu`` (R2Lab gateway),
  waits for SSH and for the B210 on the USB bus, then checks that the CPU has AVX2 (OAI's minimum on x86_64), that
  the OS is Debian-based (IFRAN's Kubernetes role uses apt) with a Python that ansible-core accepts, purges the Docker
  of the former demo-oai.py setup, and finds what IFRAN's Kubernetes roles left of a previous run on its disk, cleanup
  cell run or not (the miniPCs are not reimaged: the notebook removes it with IFRAN's ``remove`` action);
- ``load_fit_node`` loads an Ubuntu image on a fit node of R2Lab, a worker without radio (the monitoring node), so
  that the miniPCs stay free for their B210;
- ``B210_CELLS``: the cells of the OAI B210 band n78 configurations (targets/PROJECTS/GENERIC-NR-5GC/CONF of
  openairinterface5g: ``gnb.sa.band78.fr1.24PRB.usrpb210.conf`` and ``gnb.sa.band78.fr1.106PRB.usrpb210.conf``), as
  IFRAN metamodel and advanced configuration: IFRAN derives the same carrier and initial BWPs from them.
"""

import asyncio
import re
import shlex
import time
from typing import Any

from r2lab_experiments.interference import GATEWAY, SSH_OPTIONS, _run, gateway_command

__all__ = [
    "B210_CELLS",
    "B210_NODES",
    "B210_USRPS",
    "B210_USB_ID",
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
# What IFRAN's k8s prepare, create and join roles leave on the node, and its remove role deletes: printed when found.
# Any of them means a previous run whose cleanup cell did not run, or a stage that failed halfway (a kubeadm init that
# left its manifests, a prepare without create), which the next deployment would trip over.
KUBERNETES_LEFTOVER = (
    "for p in /etc/kubernetes /var/lib/kubelet /etc/containerd /var/lib/containerd /etc/cni "
    "/etc/apt/sources.list.d/kubernetes.sources /etc/apt/sources.list.d/kubernetes.list; "
    "do [ -e $p ] && echo $p; done; command -v kubeadm; true"
)
# Docker of the former demo-oai.py (SLICES) setup of the miniPCs: IFRAN installs the containerd of Ubuntu, which
# conflicts with containerd.io of Docker, and its remove role stops containerd and deletes /var/lib/containerd. The
# installed packages are printed, then /var/lib/docker when it is left (images of Docker, kept by apt purge).
DOCKER_PACKAGE_NAMES = (
    "docker-ce",
    "docker-ce-cli",
    "docker-ce-rootless-extras",
    "docker-buildx-plugin",
    "docker-compose-plugin",
    "containerd.io",
)
DOCKER_LEFTOVER = (
    f"dpkg-query -W -f='${{Package}} ${{Status}}\\n' {' '.join(DOCKER_PACKAGE_NAMES)} 2>/dev/null | "
    "awk '/install ok installed/ {print $1}'; [ -e /var/lib/docker ] && echo /var/lib/docker; true"
)


def docker_purge_command(packages: list[str]) -> str:
    """
    Purge the Docker packages found on the node and delete what apt keeps (/var/lib/docker: images and containers;
    /etc/docker), without apt-get autoremove, which would remove more than Docker (on pc02, 2026-12-22: the 5.15
    kernel left by Ubuntu 20.04). /var/lib/containerd, that containerd.io also used, is a Kubernetes leftover that
    IFRAN's remove action deletes. Waits for the dpkg lock of a node that has just booted (unattended upgrades).
    """
    purge = (
        f"DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 purge -y {' '.join(packages)} && "
        if packages
        else ""
    )
    return f"{purge}rm -rf /var/lib/docker /etc/docker"


# CPU frequency governor of every core set to performance, as IFRAN's examples/b210 does with cpufrequtils (from
# https://kb.ettus.com/USRP_Host_Performance_Tuning_Tips_and_Tricks), through sysfs: no package to install. Prints the
# governors afterwards; nothing when the kernel has no cpufreq driver.
# Files of a run that IFRAN's remove action leaves on the node: the charts rendered by IFRAN (~/helm-charts, on the
# control-plane node) and NADOR (/var/lib/nador), and the pod logs (/var/log/pods, kept by kubeadm reset, which grow
# from run to run). Their size is printed, then they are deleted.
RUN_FILES = ("~/helm-charts", "/var/lib/nador", "/var/log/pods")
REMOVE_RUN_FILES = f"du -sh {' '.join(RUN_FILES)} 2>/dev/null; rm -rf {' '.join(RUN_FILES)}; true"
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


def check_os_python(node: str, os_release: str, python: str) -> str:
    """
    Raise when the OS of the node (``OS_RELEASE``) is not Debian-based (IFRAN installs Kubernetes with apt) or when its
    Python (``PYTHON_VERSION``) is older than the installed ansible-core accepts on its targets; returns its version.
    """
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
    return ".".join(map(str, version))


async def prepare_b210_node(
    slice_name: str, node: str, *, user: str = "root", off_seconds: float = 20, b210: bool = True, quiet: bool = True
) -> dict[str, Any]:
    """
    Restart the miniPC and its B210, then check the node.

    With ``b210=False`` (a miniPC used as a worker without radio), its B210 is left
    powered off and not waited for (``b210`` is None in the result): the rest is the same.

    Both are powered off (a node left on keeps the processes of a previous run, such as a gNB still transmitting), the
    miniPC is powered on and answers SSH, then the B210 is powered on and the node waits for it on its USB bus (the
    B210 has its own PDU outlet, ``B210_USRPS``). Raises when the CPU has no AVX2, when the OS is not Debian-based or
    when the B210 does not show on the USB bus. Returns the CPU model, the OS, the B210 seen on the bus and what IFRAN's
    Kubernetes roles left of a previous run (``kubernetes_leftover``: paths and kubeadm, empty on a clean node), which
    IFRAN's remove action must delete before the deployment: the cleanup cell of the previous run may not have run.
    Also raises when the Python of the node is older than the installed ansible-core accepts on its targets. Docker,
    left by the former demo-oai.py setup of the miniPCs, is purged with its images (``docker_removed``: its packages
    and /var/lib/docker, empty when there was none), before the leftovers are looked for.
    """
    usrp = B210_USRPS[node]
    output = await power_b210_node(slice_name, usrp, on=False)
    output += await power_b210_node(slice_name, node, on=False)
    await asyncio.sleep(off_seconds)
    output += await power_b210_node(slice_name, node, on=True)
    output += await wait_ssh(slice_name, node, user=user)
    if b210:
        output += await power_b210_node(slice_name, usrp, on=True)
    if not quiet:
        print(f"{node}, {usrp}: power off, {'on' if b210 else f'on ({usrp} left off)'}\n{output}")

    async def run(command: str) -> str:
        return (await _run(node_command(slice_name, node, command, user=user), 60)).strip()

    cpu = await run(CPU_INFO)
    os_release = await run(OS_RELEASE)
    python = await run(PYTHON_VERSION)
    # OAI needs AVX2 on x86_64 (doc/system_requirements.md), and its images are built with -march=native of the
    # build host: a CPU without AVX2 stops the gNB with "Illegal instruction"
    if "avx2" not in cpu.split():
        raise RuntimeError(f"{node}: CPU without AVX2 ({cpu.splitlines()[0]}): OAI needs AVX2")
    version = check_os_python(node, os_release, python)
    # 2026-12-21: pc02 still had the Docker of its former demo-oai.py (SLICES) setup: purged, its images deleted
    docker = (await run(DOCKER_LEFTOVER)).split()
    if docker:
        packages = [name for name in docker if name in DOCKER_PACKAGE_NAMES]
        purged = await _run(node_command(slice_name, node, docker_purge_command(packages), user=user), 900)
        if not quiet:
            print(f"{node}: Docker removed ({' '.join(docker)})\n{purged}")
    # after the Docker removal: the /var/lib/containerd of containerd.io is left to IFRAN's remove action
    leftover = await run(KUBERNETES_LEFTOVER)
    return {
        "node": node,
        "cpu": cpu.splitlines()[0],
        "os": os_release,
        "python": version,
        "b210": await wait_b210(slice_name, node, user=user) if b210 else None,
        "docker_removed": docker,
        "kubernetes_leftover": leftover.split(),
    }


async def load_fit_node(
    slice_name: str, node: str, *, image: str = "ubuntu-26", user: str = "root", quiet: bool = True
) -> dict[str, Any]:
    """
    Load ``image`` on a fit node of R2Lab (``fit01``...), for a worker without radio such as the monitoring node: the
    miniPCs stay free for their B210. The fit node is reimaged at each run (``rhubarbe load``, then ``rhubarbe wait``,
    through the R2Lab gateway): nothing of a previous run is left there. Its OS and its Python are checked as on the
    miniPCs (no AVX2 needed: no OAI there). Returns its CPU model, OS and Python. ``image``: Ubuntu without Docker
    (ubuntu-26, Ubuntu 26.04). fit01 on 2026-12-22: 8 CPUs, 7 GB of memory, 197 GB of disk, default route on the
    control network (192.168.3.1), as the miniPCs.
    """
    if not re.fullmatch(r"fit\d\d", node):
        raise ValueError(f"{node}: not a fit node (fit01, fit02...)")
    number = int(node[3:])
    for command, timeout in (
        (f"rhubarbe load -t 600 -i {shlex.quote(image)} {number}", 900),
        (f"rhubarbe wait -t 60 {number}", 120),
    ):
        output = await _run(gateway_command(slice_name, command), timeout)
        if not quiet:
            print(f"{node}: {command}\n{output}")
    await wait_ssh(slice_name, node, user=user)

    async def run(command: str) -> str:
        return (await _run(node_command(slice_name, node, command, user=user), 60)).strip()

    cpu = await run(CPU_INFO)
    os_release = await run(OS_RELEASE)
    version = check_os_python(node, os_release, await run(PYTHON_VERSION))
    return {"node": node, "image": image, "cpu": cpu.splitlines()[0], "os": os_release, "python": version}


async def power_off_fit_node(slice_name: str, node: str) -> str:
    """Power a fit node off (``rhubarbe off``, through the R2Lab gateway)."""
    return await _run(gateway_command(slice_name, f"rhubarbe off {int(node[3:])}"), 120)


# Calico of IFRAN 0.0.7 (its Installation sets no nodeAddressAutodetectionV4) takes the first address found on each node
# for its VXLAN tunnels; fit01 has several interfaces up (2026-12-22). The kubelet address (InternalIP), that of the
# default route on the R2Lab control network, is the one that the nodes reach each other on. The operator wrote its
# default (firstFound: true) in the Installation, and refuses two methods (2026-12-22: "no more than one node address
# autodetection method can be specified per-family", Degraded, first-found kept): the patch removes it (null).
KUBECONFIG = "--kubeconfig /etc/kubernetes/admin.conf"
CALICO_NODE_IP = (
    f"kubectl {KUBECONFIG} patch installation default --type merge -p "
    """'{"spec":{"calicoNetwork":{"nodeAddressAutodetectionV4":{"firstFound":null,"kubernetes":"NodeInternalIP"}}}}'"""
)
CALICO_DETECTION = (
    f"kubectl {KUBECONFIG} -n calico-system get daemonset calico-node -o jsonpath="
    """'{.spec.template.spec.containers[0].env[?(@.name=="IP_AUTODETECTION_METHOD")].value}'"""
)
CALICO_ROLLOUT = f"kubectl {KUBECONFIG} -n calico-system rollout status daemonset/calico-node --timeout=300s"
# Per node: its name, its kubelet address (InternalIP) and the address that Calico took (annotation of calico-node)
NODE_ADDRESSES = (
    f"kubectl {KUBECONFIG} get nodes -o jsonpath="
    """'{range .items[*]}{.metadata.name} {.status.addresses[?(@.type=="InternalIP")].address} """
    """{.metadata.annotations.projectcalico\\.org/IPv4Address}{"\\n"}{end}'"""
)
R2LAB_CONTROL_NETWORK = "192.168.3."


async def pin_calico_to_node_ip(
    slice_name: str, master: str, *, user: str = "root", timeout: float = 180, period: float = 5
) -> dict[str, tuple[str, str]]:
    """
    Make Calico use the kubelet address (InternalIP) of each node, run on the control-plane node after IFRAN's
    Kubernetes deployment, when the cluster has several nodes (the B210 miniPC and the fit node of the monitoring).
    Waits until the Calico operator has applied it (``IP_AUTODETECTION_METHOD`` of calico-node) and calico-node runs
    again on every node, then checks that the kubelet address and the Calico address of each node are the same, on the
    R2Lab control network. Returns them per node; raises otherwise.
    """

    async def run(command: str, seconds: float = 60) -> str:
        return (await _run(node_command(slice_name, master, command, user=user), seconds)).strip()

    await run(CALICO_NODE_IP)
    deadline = time.monotonic() + timeout
    while (method := await run(CALICO_DETECTION)) != "kubernetes-internal-ip":
        if time.monotonic() > deadline:
            raise RuntimeError(f"calico-node not reconfigured after {timeout} s: IP_AUTODETECTION_METHOD={method!r}")
        await asyncio.sleep(period)
    await run(CALICO_ROLLOUT, 360)
    addresses = {}
    for line in (await run(NODE_ADDRESSES)).splitlines():
        name, internal, *calico = line.split()
        addresses[name] = (internal, calico[0].split("/")[0] if calico else "")
    wrong = {
        name: pair
        for name, pair in addresses.items()
        if pair[0] != pair[1] or not pair[0].startswith(R2LAB_CONTROL_NETWORK)
    }
    if wrong or not addresses:
        raise RuntimeError(
            f"nodes whose kubelet and Calico addresses differ or are off {R2LAB_CONTROL_NETWORK}0/24: "
            f"{wrong or addresses}"
        )
    return addresses


async def remove_run_files(slice_name: str, node: str, *, user: str = "root") -> str:
    """
    Delete the files of a run that IFRAN's remove action leaves (``RUN_FILES``); returns their sizes before. Call it
    once Kubernetes is removed from the node: the kubelet writes the pod logs.
    """
    return await _run(node_command(slice_name, node, REMOVE_RUN_FILES, user=user), 120)


async def set_performance_governor(slice_name: str, node: str, *, user: str = "root") -> str:
    """Set the performance CPU governor on the node; returns the governors of its cores (count per governor)."""
    return await _run(node_command(slice_name, node, PERFORMANCE_GOVERNOR, user=user), 60)
