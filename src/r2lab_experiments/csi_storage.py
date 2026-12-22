"""
CSI storage of the radio nodes whose data disk is an LVM volume: sopnode-f4.

A radio node boots a live image (root in RAM), so ``nador.csi.prepare_csi_storage`` mounts a partition of its data
disk on the CSI directory. sopnode-f3 has such a partition (``sdb2``). The disk of sopnode-f4 (hardware RAID, 5.8 TB)
is the LVM volume group ``pve`` of its Proxmox installation, whose VMs must stay untouched: the CSI file goes to the
thin volume ``pve/csi``, created once in the thin pool ``pve/data`` (2026-12-16)::

    apt install -y lvm2 thin-provisioning-tools
    lvcreate -V 1T -T pve/data -n csi
    mkfs.ext4 -L csi /dev/pve/csi

The live image has no LVM tools: ``activate_csi_volumes`` installs them (until the next boot) and activates the volume,
then gives its device to ``prepare_csi_storage`` (``mapper/pve-csi``), which mounts it without formatting it.
"""

from typing import Any

# Thin LVM volume of the CSI file, per radio node (VG/LV)
CSI_VOLUMES = {"sopnode-f4": "pve/csi"}
# lvm2 for the volume group, thin-provisioning-tools to activate a thin pool (thin_check)
LVM_PACKAGES = ("lvm2", "thin-provisioning-tools")


def csi_volume_device(volume: str) -> str:
    """Device of the LVM ``volume`` (``VG/LV``) under /dev, as ``prepare_csi_storage`` takes it: ``mapper/VG-LV``."""
    group, name = volume.split("/")
    return f"mapper/{group.replace('-', '--')}-{name.replace('-', '--')}"


async def activate_csi_volumes(manager: Any, volumes: dict[str, str]) -> dict[str, str]:
    """
    Install the LVM tools on the nodes of ``volumes`` (node -> ``VG/LV``) and activate their volume; returns the
    device of each volume, as the ``storage`` of ``prepare_csi_storage``.
    """
    from ifran.deployment import ProvisioningManagement  # noqa: PLC0415 - heavy import, only when used

    if not volumes:
        return {}
    nodes = ProvisioningManagement(preceding=manager)
    targets = sorted(volumes)
    await nodes.run_node_command(command=["apt-get", "update", "-qq"], nodes=targets, become=True, quiet=True)
    await nodes.run_node_command(
        command=["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq", *LVM_PACKAGES],
        nodes=targets,
        become=True,
        quiet=True,
    )
    devices = {}
    for node, volume in sorted(volumes.items()):
        await nodes.run_node_command(command=["lvchange", "-ay", volume], nodes=[node], become=True, quiet=True)
        state = await nodes.run_node_command(
            command=["lvs", "--noheadings", "-o", "lv_path,lv_size,lv_attr", volume],
            nodes=[node],
            become=True,
            quiet=True,
        )
        print(f"{node}: {' '.join(str(state).split())}")
        devices[node] = csi_volume_device(volume)
    return devices
