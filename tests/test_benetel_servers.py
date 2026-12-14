from r2lab_experiments.fhi72 import BENETEL_SERVERS, BENETEL_VLANS, Fhi72NodeParams


def test_sopnode_f3_as_before():
    # the O-RAN 7.2 settings of sopnode-f3 that the Benetel notebooks wrote out before BENETEL_SERVERS
    before = Fhi72NodeParams.model_validate(
        {
            "fronthaul_interface": "ens15f1np1",
            "vfs": [
                {"resource_name": "ruvfiou", "plane": "U", "mac": "00:11:22:33:44:66", "vlan": 801},
                {"resource_name": "ruvfioc", "plane": "C", "mac": "00:11:22:33:44:67", "vlan": 801},
            ],
            "reserved_cpus": "0-5",
            "irq_pattern": "ice-|ens15f[0-3]np[0-3]",
            "ptp": {"interface": "ens15f2np2"},
        }
    )
    assert BENETEL_SERVERS["sopnode-f3"].node_params(BENETEL_VLANS["benetel1"]) == before


def test_epyc_servers_have_amd_boot_parameters():
    for name in ("sopnode-f1", "sopnode-f2"):
        params = BENETEL_SERVERS[name].boot_params.split()
        assert {"numa=off", "amd_iommu=on", "iommu=pt", "isolcpus=managed_irq,6-31", "hugepages=40"} <= set(params)
        assert not [param for param in params if param.startswith("intel")]
        node = BENETEL_SERVERS[name].node_params(802)
        assert node.fronthaul_interface == "ens2f1np1"
        assert node.ptp.interface == "ens2f0np0"
        assert {vf.vlan for vf in node.vfs} == {802}
