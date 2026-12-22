"""
UDP receive buffers of the VMs of a deployment.

The GTP-U sockets of the UPF and of the CU-UP (OAI sets only their send buffer, srsRAN/OCUDU neither) receive the
user plane with the default receive buffer of the node, ``net.core.rmem_default``: usually 208 KiB, too small for the
bursts of a downlink TCP flow. On 2026-12-13 (``oai-benetel-debug-perf``, CU-UP on a VM), every TCP retransmission of
an iperf test was a GTP-U packet dropped by the full receive buffer of the CU-UP (``Udp.RcvbufErrors``), and 128 MiB
raised the downlink from 46 to 138 Mbit/s. The DU servers already have 128 MiB (``fhi72`` playbook,
sysctl-fhi72.conf), the VMs of BI and a sopnode server of the user plane do not: ``raise_udp_receive_buffers`` sets the
same value on them, before the core and the RAN create their sockets. These nodes are destroyed or reprovisioned at the
end of the experiment: no need to keep the value after a reboot.
"""

from typing import Any

# as net.core.rmem_default and rmem_max of ansible/roles/fhi72/sysctl/templates/sysctl-fhi72.conf.j2
UDP_RECEIVE_BUFFER = 134217728


async def raise_udp_receive_buffers(
    manager: Any, size: int = UDP_RECEIVE_BUFFER, extra_nodes: list[str] | None = None
) -> list[str]:
    """
    Set net.core.rmem_max and rmem_default to ``size`` on the VMs (BI nodes) of ``manager``'s deployment and on
    ``extra_nodes`` (e.g. a sopnode server of the CU-UP or the UPF, which the fhi72 playbook of the DUs does not set).
    """
    from ifran.deployment import ProvisioningManagement  # noqa: PLC0415 - heavy import, only when used

    nodes = ProvisioningManagement(preceding=manager)
    vms = [name for name, node in nodes.deployment_model.nodes.items() if node.provisioner == "bi"]
    vms += [name for name in extra_nodes or [] if name not in vms]
    if vms:
        await nodes.run_node_command(
            command=["sysctl", "-w", f"net.core.rmem_max={size}", f"net.core.rmem_default={size}"],
            nodes=vms,
            become=True,
            quiet=True,
        )
        print(f"UDP receive buffers of {', '.join(vms)}: {size // 2**20} MiB")
    return vms
