"""
Emulated RAN on VMs (notebooks/emulation): choices of the notebook, monitoring profile, ping and churn scenarios.

The notebook deploys one of the three cores of IFRAN (OAI, Open5GS, free5gc) and one of its three emulated RANs: an
OAI gNB with OAI NR UEs over the RF simulator, an OCUDU gNB with one srsUE over ZeroMQ, or UERANSIM (gNB and UEs).
The scenarios are those of 5g_ansible (roles/scenarios): iperf (each UE in turn, or all at once), ping (each UE in
turn, then all at once) and, with UERANSIM, the churn of the UEs (removed and deployed again, attach time measured).
"""

import copy
import re
import shlex
import time
from typing import Any

CORES = ("open5gs", "oai", "free5gc")
RANS = ("oai", "ocudu", "ueransim")
SCENARIOS = ("iperf", "iperf_simultaneous", "ping", "churn")
# UE implementation of IFRAN and tunnel interface of each emulated RAN
UE_IMPLEMENTATIONS = {"oai": "oai", "ocudu": "srsue", "ueransim": "ueransim"}
UE_INTERFACES = {"oai": "oaitun_ue1", "ocudu": "tun_srsue", "ueransim": "uesimtun0"}
# Core network functions that export Prometheus metrics on the port of the monitoring targets
CORES_WITH_METRICS = ("open5gs",)
# ping sizes of 5g_ansible (roles/scenarios/ping/clients): 64 bytes and 1000 bytes (992 bytes of data)
PING_SIZES = (56, 992)


def check_choices(core: str, ran: str, nb_ues: int, scenario: str, csi: bool) -> bool:
    """
    Check the choices of the notebook; returns whether CSI is logged.

    OCUDU over ZeroMQ links its gNB to one srsUE only (several need a GNU Radio broker). UERANSIM has no physical
    layer: no RAN KPIs nor CSI, the churn scenario is for it only.
    """
    if core not in CORES:
        raise ValueError(f"CORE must be one of {CORES}, not {core!r}")
    if ran not in RANS:
        raise ValueError(f"RAN must be one of {RANS}, not {ran!r}")
    if scenario not in SCENARIOS:
        raise ValueError(f"SCENARIO must be one of {SCENARIOS}, not {scenario!r}")
    if nb_ues < 1:
        raise ValueError("NB_UES must be at least 1")
    if ran == "ocudu" and nb_ues != 1:
        raise ValueError("OCUDU over ZeroMQ: one srsUE per gNB, set NB_UES = 1")
    if scenario == "churn" and ran != "ueransim":
        raise ValueError("The churn scenario is for UERANSIM only")
    if scenario == "iperf_simultaneous" and nb_ues < 2:
        raise ValueError("iperf_simultaneous needs NB_UES >= 2")
    return csi and ran != "ueransim"


def ue_names(nb_ues: int) -> list[str]:
    """Names of the simulated UEs: ue1, ue2, ..."""
    return [f"ue{index}" for index in range(1, nb_ues + 1)]


def supi(index: int) -> str:
    """SUPI (IMSI) of UE ``index`` (1, 2, ...): 001010000000101, 001010000000102, ... (PLMN 00101)."""
    return f"00101{100 + index:010d}"


def monitoring_profile(base: dict, core: str, ran: str, csi: bool) -> dict:
    """
    Monitoring profile of a core and a RAN, from ``base`` (the profile of an Open5GS core and an OAI gNB).

    Only Open5GS network functions export Prometheus metrics: the other cores keep their targets without metrics
    port. The gNB exports metrics only with OAI (statistics parser). UERANSIM has neither RAN KPIs nor CSI.
    """
    profile = copy.deepcopy(base)
    ran_metrics = profile["metrics"]["ran"]
    if ran == "ueransim":
        ran_metrics["ran_kpis"] = False
    if ran == "ueransim" or not csi:
        ran_metrics["csi"] = False
    for target in profile["targets"]:
        if (target["category"] == "core" and core not in CORES_WITH_METRICS) or (
            target["category"] == "ran" and ran != "oai"
        ):
            target.pop("metrics_port", None)
    return profile


def wait_ip_command(interface: str, timeout: int) -> list[str]:
    """Command that waits up to ``timeout`` seconds for an IPv4 address on ``interface`` (fails without one)."""
    script = (
        f"for attempt in $(seq 1 {timeout}); do "
        f"if ip -4 -o addr show dev {interface} 2>/dev/null | grep -q ' inet '; then exit 0; fi; sleep 1; done; "
        f"echo 'no IPv4 address on {interface} after {timeout} s' >&2; exit 1"
    )
    # IFRAN runs a container command as one space-joined string: the script is one quoted argument
    return ["sh", "-c", shlex.quote(script)]


# ping is missing in some UE images: installed with the package manager of the image
INSTALL_PING = [
    "sh",
    "-c",
    shlex.quote(
        "command -v ping >/dev/null || (apt-get update -qq && apt-get install -y -qq iputils-ping) "
        "|| apk add --no-cache iputils"
    ),
]


def ping_command(target: str, interface: str, count: int, size: int) -> list[str]:
    """ping of ``count`` packets of ``size`` data bytes from ``interface``, 0.2 s apart."""
    return ["ping", "-n", "-c", str(count), "-i", "0.2", "-s", str(size), "-I", interface, target]


def parse_ping(output: str) -> dict[str, Any]:
    """Packets and round-trip times (ms) of a ping output; ``error`` when its summary is missing."""
    packets = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", output)
    if packets is None:
        return {"error": output.strip()[-300:] or "no output"}
    transmitted, received = int(packets[1]), int(packets[2])
    result: dict[str, Any] = {
        "transmitted": transmitted,
        "received": received,
        "loss_percent": 100 * (transmitted - received) / transmitted if transmitted else None,
    }
    rtt = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)(?:/([\d.]+))? ms", output)
    if rtt is not None:
        result |= {"rtt_min_ms": float(rtt[1]), "rtt_avg_ms": float(rtt[2]), "rtt_max_ms": float(rtt[3])}
        if rtt[4] is not None:
            result["rtt_mdev_ms"] = float(rtt[4])
    return result


async def run_ping(ue: Any, clients: list[str], target: str, interface: str, count: int, size: int) -> dict:
    """ping from ``clients`` at once (one call: IFRAN runs the UE commands in parallel); parsed result per UE."""
    try:
        outputs = await ue.run_command(
            command=ping_command(target, interface, count, size), components=clients, quiet=True, flatten=False
        )
    except RuntimeError as exc:  # ping exits non-zero when packets are lost: no output from IFRAN
        return {client: {"error": str(exc)[-300:]} for client in clients}
    return {client: parse_ping(outputs.get(client, "")) for client in clients}


async def churn_cycle(ue: Any, clients: list[str], interface: str, timeout: int) -> dict[str, Any]:
    """
    Remove the UEs, deploy them again and wait for their address; returns the times (s) of each step.

    ``attach_s`` is measured from the start of the deployment (pods scheduled, registration, PDU session) to the
    address of the last UE.
    """
    start = time.monotonic()
    await ue.remove(components=clients, quiet=True)
    removed = time.monotonic()
    await ue.deploy(components=clients, quiet=True)
    deployed = time.monotonic()
    error = None
    try:
        await ue.run_command(command=wait_ip_command(interface, timeout), components=clients, quiet=True)
    except RuntimeError as exc:
        error = str(exc)[-300:]
    attached = time.monotonic()
    return {
        "remove_s": round(removed - start, 3),
        "deploy_s": round(deployed - removed, 3),
        "attach_s": round(attached - removed, 3),
        "error": error,
    }
