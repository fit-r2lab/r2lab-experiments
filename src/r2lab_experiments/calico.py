"""
Calico node addresses of a cluster that mixes sopnode servers (POS) and VMs (BI).

Calico of IFRAN 0.0.7 (its Installation sets no nodeAddressAutodetectionV4) takes the first address found on each node
for its VXLAN tunnels. On a sopnode server, it can be the address of an R2Lab VLAN that the VMs do not reach: on
2027-01-02 (``ocudu-n3xx``), sopnode-f1 tunnelled from 192.168.236.107 (``r2lab_aw2s``), no pod traffic passed between
the server and the VMs, and the N2 connection of the gNB to the AMF timed out. ``pin_calico_to_master`` makes Calico
take on each node the source address of its route to the master node (``canReach``), as the ``can_reach_master`` value
of the ``calico_node_address`` parameter of IFRAN (ifran-project/ifran#46) will do. Temporary: call it after IFRAN's
Kubernetes deployment until then.
"""

import asyncio
import json
import time
from typing import Any

KUBECTL = ["kubectl", "--kubeconfig", "/etc/kubernetes/admin.conf"]
# Per node: its name, its kubelet address (InternalIP) and the address that Calico took (annotation of calico-node)
NODE_ADDRESSES = [
    *KUBECTL,
    "get",
    "nodes",
    "-o",
    (
        'jsonpath={range .items[*]}{.metadata.name} {.status.addresses[?(@.type=="InternalIP")].address} '
        '{.metadata.annotations.projectcalico\\.org/IPv4Address}{"\\n"}{end}'
    ),
]
CALICO_DETECTION = [
    *KUBECTL,
    "-n",
    "calico-system",
    "get",
    "daemonset",
    "calico-node",
    "-o",
    'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="IP_AUTODETECTION_METHOD")].value}',
]
CALICO_ROLLOUT = [*KUBECTL, "-n", "calico-system", "rollout", "status", "daemonset/calico-node", "--timeout=300s"]
CALICO_STATUS = [*KUBECTL, "get", "tigerastatus", "calico", "--no-headers"]


def calico_can_reach(address: str) -> list[str]:
    """
    Patch of the Calico Installation: ``canReach`` ``address``. The operator wrote its default (firstFound: true) in the
    Installation, and refuses two methods (2026-12-22: "no more than one node address autodetection method can be
    specified per-family", Degraded): the patch removes the other methods (null).
    """
    detection = {"firstFound": None, "kubernetes": None, "canReach": address}
    patch = json.dumps({"spec": {"calicoNetwork": {"nodeAddressAutodetectionV4": detection}}}, separators=(",", ":"))
    return [*KUBECTL, "patch", "installation", "default", "--type=merge", "-p", patch]


def reachability(addresses: list[str]) -> list[str]:
    """Command that pings each address and prints ``ok <address>`` or ``unreachable <address>``."""
    script = 'for a in "$@"; do if ping -c 2 -W 2 "$a" >/dev/null; then echo ok "$a"; else echo unreachable "$a"; fi; '
    script += "done"
    return ["sh", "-c", script, "ping", *addresses]


async def pin_calico_to_master(manager: Any, *, timeout: float = 300, period: float = 5) -> dict[str, tuple[str, str]]:
    """
    Make Calico take on each node the source address of its route to the master node of ``manager``'s deployment, run
    on the master node after IFRAN's Kubernetes deployment. Waits until the Calico operator has applied it
    (``IP_AUTODETECTION_METHOD`` of calico-node) and calico-node runs again on every node, then checks that the master
    node reaches the Calico address of every other node. Returns the kubelet and Calico addresses per node; raises
    otherwise.
    """
    from ifran.deployment import ProvisioningManagement  # noqa: PLC0415 - heavy import, only when used

    nodes = ProvisioningManagement(preceding=manager)
    master = nodes.deployment_model.params.k8s.master_node

    async def run(command: list[str]) -> str:
        outputs = await nodes.run_node_command(command=command, nodes=[master], become=True, quiet=True, flatten=False)
        return outputs[master].strip()

    async def addresses() -> dict[str, tuple[str, str]]:
        found = {}
        for line in (await run(NODE_ADDRESSES)).splitlines():
            name, internal, *calico = line.split()
            found[name] = (internal, calico[0].split("/")[0] if calico else "")
        return found

    master_address = (await addresses())[master][0]
    await run(calico_can_reach(master_address))
    deadline = time.monotonic() + timeout
    while master_address not in (method := await run(CALICO_DETECTION)):
        if time.monotonic() > deadline:
            status = await run(CALICO_STATUS)
            raise RuntimeError(f"calico-node not reconfigured after {timeout} s: {method!r}; tigerastatus: {status}")
        await asyncio.sleep(period)
    await run(CALICO_ROLLOUT)
    found = await addresses()
    others = {name: pair[1] for name, pair in found.items() if name != master}
    missing = [name for name, address in others.items() if not address]
    report = (await run(reachability([address for address in others.values() if address]))).splitlines()
    unreachable = [line.split()[1] for line in report if line.startswith("unreachable ")]
    if missing or unreachable:
        raise RuntimeError(
            f"Calico addresses not reachable from {master}: without address {missing}, unreachable {unreachable}; "
            f"kubelet and Calico addresses: {found}"
        )
    return found
