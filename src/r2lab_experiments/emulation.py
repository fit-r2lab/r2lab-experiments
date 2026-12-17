"""
Emulated RAN on VMs (notebooks/emulation): choices of the notebook, monitoring profile, ping and churn scenarios.

The notebook deploys one of the three cores of IFRAN (OAI, Open5GS, free5gc) and one of its three emulated RANs: an
OAI gNB with OAI NR UEs over the RF simulator, an OCUDU gNB with one srsUE over ZeroMQ, or UERANSIM (gNB and UEs).
The scenarios are those of 5g_ansible (roles/scenarios): iperf (each UE in turn, or all at once), ping (each UE in
turn, then all at once) and, with UERANSIM, the churn of the UEs (removed and deployed again, attach time measured).
``remove_network`` removes the core, the RAN, the monitoring and the UEs, to deploy them again on the same VMs.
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
# Channel of the OAI RF simulator: AWGN with the parameters of oai5g-rru (rru/gnb-config-rfsim.yaml), which
# 5g_ansible deploys, or ideal (no channel model)
CHANNELS = ("awgn", "ideal")
# Links of the AWGN channel: uplink (the gNB applies it, as in oai5g-rru), downlink (the UEs apply it) or both
CHANNEL_LINKS = ("uplink", "downlink", "both")
# Namespaces of Kubernetes itself, never cleared by remove_network
SYSTEM_NAMESPACES = ("default", "kube-node-lease", "kube-public", "kube-system")
RFSIM_PLOSS_DB = 0
RFSIM_NOISE_POWER_DB = -30


def check_choices(  # noqa: PLR0917
    core: str, ran: str, nb_ues: int, scenario: str, csi: bool, channel: str = "awgn", links: str = "uplink"
) -> bool:
    """
    Check the choices of the notebook; returns whether CSI is logged.

    OCUDU over ZeroMQ links its gNB to one srsUE only (several need a GNU Radio broker). UERANSIM has no physical
    layer: no RAN KPIs nor CSI, the churn scenario is for it only. The channel is that of the OAI RF simulator.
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
    if scenario == "iperf_simultaneous" and nb_ues < 2:  # noqa: PLR2004
        raise ValueError("iperf_simultaneous needs NB_UES >= 2")
    if channel not in CHANNELS:
        raise ValueError(f"CHANNEL must be one of {CHANNELS}, not {channel!r}")
    if links not in CHANNEL_LINKS:
        raise ValueError(f"CHANNEL_LINKS must be one of {CHANNEL_LINKS}, not {links!r}")
    return csi and ran != "ueransim"


def ue_names(nb_ues: int) -> list[str]:
    """Names of the simulated UEs: ue1, ue2, ..."""
    return [f"ue{index}" for index in range(1, nb_ues + 1)]


def supi(index: int) -> str:
    """SUPI (IMSI) of UE ``index`` (1, 2, ...): 001010000000101, 001010000000102, ... (PLMN 00101)."""
    return f"00101{100 + index:010d}"


def _awgn_model(name: str, ploss_db: float, noise_power_db: float) -> dict[str, Any]:
    """AWGN model of the OAI channel simulator; ploss, noise, forget factor and delay spread are doubles."""
    return {
        "model_name": name,
        "type": "AWGN",
        "ploss_dB": float(ploss_db),
        "noise_power_dB": float(noise_power_db),
        "forgetfact": 0.0,
        "offset": 0,
        "ds_tdl": 0.0,
    }


def rfsim_channel(
    nb_ues: int, ploss_db: float = RFSIM_PLOSS_DB, noise_power_db: float = RFSIM_NOISE_POWER_DB
) -> dict[str, Any]:
    """
    Advanced configuration of an OAI gNB for an AWGN channel on the uplink, as in oai5g-rru.

    The ``chanmod`` option of the gNB (server) applies the model ``rfsimu_channel_ue<n>`` to what it receives from its
    n-th connected UE (n from 0), hence one model per UE. IFRAN takes the rfsimulator section as a mapping, which
    crashes OAI (segmentation fault): the OAI configuration template of r2lab-experiments renders it as a list.
    """
    models = [_awgn_model(f"rfsimu_channel_ue{index}", ploss_db, noise_power_db) for index in range(nb_ues)]
    return {
        "rfsimulator": {"serveraddr": "server", "serverport": 4043, "options": ["chanmod"], "modelname": "AWGN"},
        "channelmod": {"max_chan": 10, "modellist": "modellist_rfsimu_1", "modellist_rfsimu_1": models},
    }


def ue_rfsim_channel(ploss_db: float = RFSIM_PLOSS_DB, noise_power_db: float = RFSIM_NOISE_POWER_DB) -> dict[str, Any]:
    """
    Advanced configuration of an OAI NR UE for an AWGN channel on the downlink.

    The ``chanmod`` option of a UE (client) applies the model ``rfsimu_channel_enB0`` to what it receives from the
    gNB. The rfsimulator section of the UE configuration of IFRAN has no options: ``chanmod`` is set on the command
    line, after the default options of IFRAN for the RF simulator (``-E --rfsim``), which this value replaces.
    """
    return {
        "useAdditionalOptions": "-E --rfsim --rfsimulator.[0].options chanmod",
        "channelmod": {
            "max_chan": 10,
            "modellist": "modellist_rfsimu_1",
            "modellist_rfsimu_1": [_awgn_model("rfsimu_channel_enB0", ploss_db, noise_power_db)],
        },
    }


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
    """``ping`` of ``count`` packets of ``size`` data bytes from ``interface``, 0.2 s apart."""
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


async def run_ping(  # noqa: PLR0917
    ue: Any, clients: list[str], target: str, interface: str, count: int, size: int
) -> dict:
    """``ping`` from ``clients`` at once (one call: IFRAN runs the UE commands in parallel); parsed result per UE."""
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


def network_namespaces(*steps: Any) -> list[str]:
    """Kubernetes namespaces of the core, RAN, UE and monitoring components of ``steps`` (IFRAN or NADOR managers)."""
    namespaces = set()
    for step in steps:
        model = step.deployment_model
        components = [*model.core.components.values(), *model.ran.components.values(), *model.ues.values()]
        monitoring = getattr(model, "monitoring", None)
        if monitoring is not None:
            components += monitoring.components.values()
            namespaces.add(monitoring.namespace)
        namespaces |= {component.namespace for component in components if getattr(component, "namespace", None)}
    return sorted(namespaces - set(SYSTEM_NAMESPACES))


def cleanup_command(namespaces: list[str], timeout: int = 300) -> list[str]:
    """
    Command of the control node that clears ``namespaces`` of the Helm releases left after a removal, then waits for
    their pods to be deleted.

    A release whose uninstall was interrupted keeps no deployed revision, and Helm then refuses to install it again
    ("has no deployed releases", 2026-12-14, ``monitoring-controller``): each release is uninstalled whatever its
    state, or its Helm records (secrets) are deleted if the uninstall fails.
    """
    script = (
        "export KUBECONFIG=/etc/kubernetes/admin.conf; "
        f"for ns in {' '.join(shlex.quote(namespace) for namespace in namespaces)}; do "
        'for release in $(helm list -n "$ns" -a -q); do '
        'echo "$ns/$release: $(helm status -n "$ns" "$release" 2>/dev/null | sed -n "s/^STATUS: //p")"; '
        f'helm uninstall -n "$ns" "$release" --wait --timeout {timeout}s >/dev/null '
        '|| kubectl delete secret -n "$ns" -l owner=helm,name="$release"; '
        "done; "
        f'kubectl wait --for=delete pod --all -n "$ns" --timeout={timeout}s >/dev/null 2>&1 || true; '
        'echo "$ns: $(helm list -n "$ns" -a -q | wc -l) release(s), $(kubectl get pods -n "$ns" --no-headers '
        '2>/dev/null | wc -l) pod(s) left"; '
        "done"
    )
    return ["bash", "-c", script]


async def remove_network(*steps: Any, timeout: int = 300) -> tuple[list[str], str]:
    """
    Remove the network deployed by ``steps`` (the last deployed first: UEs, monitoring, RAN, core), keeping the VMs
    and Kubernetes; returns the errors of the removals and what the cleanup of the control node printed.

    A failed removal does not stop the others: the cleanup of their namespaces (``cleanup_command``) removes what is
    left, so that the core, the RAN, the monitoring and the UEs can be deployed again on the same VMs.
    """
    from ifran.deployment import ProvisioningManagement  # noqa: PLC0415 - heavy import, only when used

    namespaces = network_namespaces(*steps)
    errors = []
    for step in steps:
        try:
            await step.remove(quiet=True)
        except Exception as exc:  # noqa: BLE001 - the cleanup removes what is left
            errors.append(f"{type(step).__name__}: {str(exc)[-300:]}")
    nodes = ProvisioningManagement(preceding=steps[-1])
    output = await nodes.run_node_command(
        command=cleanup_command(namespaces, timeout),
        nodes=[nodes.deployment_model.params.k8s.master_node],
        become=True,
        quiet=True,
    )
    return errors, output
