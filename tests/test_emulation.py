import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import jinja2
import pytest
import yaml

from r2lab_experiments import emulation

BASE = yaml.safe_load((Path(__file__).parents[1] / "notebooks" / "emulation" / "monitoring.yaml").read_text())


@pytest.mark.parametrize(
    ("core", "ran", "nb_ues", "scenario", "message"),
    [
        ("magma", "oai", 3, "iperf", "CORE must be one of"),
        ("oai", "srsran", 3, "iperf", "RAN must be one of"),
        ("oai", "oai", 3, "nuttcp", "SCENARIO must be one of"),
        ("oai", "ocudu", 2, "iperf", "one srsUE per gNB"),
        ("oai", "oai", 3, "churn", "for UERANSIM only"),
        ("oai", "oai", 1, "iperf_simultaneous", "NB_UES >= 2"),
    ],
)
def test_check_choices_refuses(core, ran, nb_ues, scenario, message):
    with pytest.raises(ValueError, match=message):
        emulation.check_choices(core, ran, nb_ues, scenario, True)


def test_check_choices_csi():
    assert emulation.check_choices("free5gc", "oai", 3, "ping", True)
    assert not emulation.check_choices("open5gs", "ueransim", 10, "churn", True)
    assert not emulation.check_choices("oai", "ocudu", 1, "iperf", False)


def test_supi_and_names():
    assert emulation.ue_names(2) == ["ue1", "ue2"]
    assert [emulation.supi(i) for i in (1, 12)] == ["001010000000101", "001010000000112"]


def ports(profile, category):
    return [target.get("metrics_port") for target in profile["targets"] if target["category"] == category]


def test_monitoring_profile():
    reference = emulation.monitoring_profile(BASE, "open5gs", "oai", True)
    assert reference == BASE and reference is not BASE
    oai_core = emulation.monitoring_profile(BASE, "oai", "ocudu", False)
    assert set(ports(oai_core, "core")) == {None} and ports(oai_core, "ran") == [None]
    assert oai_core["metrics"]["ran"]["csi"] is False and oai_core["metrics"]["ran"]["ran_kpis"]
    ueransim = emulation.monitoring_profile(BASE, "open5gs", "ueransim", True)
    assert ueransim["metrics"]["ran"]["ran_kpis"] is False and ueransim["metrics"]["ran"]["csi"] is False
    assert set(ports(ueransim, "core")) == {9090}
    # the base profile is left unchanged
    assert BASE["metrics"]["ran"]["csi"] and ports(BASE, "ran") == [9090]


def test_monitoring_profiles_are_valid(tmp_path):
    from nador import MonitoringDeployment

    for core in emulation.CORES:
        for ran in emulation.RANS:
            path = tmp_path / f"monitoring-{core}-{ran}.yaml"
            path.write_text(yaml.safe_dump(emulation.monitoring_profile(BASE, core, ran, True), sort_keys=False))
            profile = MonitoringDeployment.from_yaml_file(path)
            assert (profile.metrics.ran_kpis is None) == (ran == "ueransim")


def test_commands_are_single_arguments():
    # IFRAN joins a container command with spaces: the script must be one quoted argument
    command = emulation.wait_ip_command("uesimtun0", 60)
    assert command[:2] == ["sh", "-c"] and len(command) == 3 and command[2].startswith("'")
    assert emulation.ping_command("10.0.0.4", "oaitun_ue1", 10, 992) == [
        *("ping", "-n", "-c", "10", "-i", "0.2", "-s", "992", "-I", "oaitun_ue1", "10.0.0.4")
    ]


PING = """PING 10.0.0.4 (10.0.0.4) from 12.1.1.2 oaitun_ue1: 56(84) bytes of data.
64 bytes from 10.0.0.4: icmp_seq=1 ttl=63 time=12.3 ms

--- 10.0.0.4 ping statistics ---
10 packets transmitted, 9 received, 10% packet loss, time 1803ms
rtt min/avg/max/mdev = 9.871/14.226/21.004/3.120 ms
"""
BUSYBOX = """--- 10.0.0.4 ping statistics ---
5 packets transmitted, 5 packets received, 0% packet loss
round-trip min/avg/max = 8.1/9.2/10.4 ms
"""


def test_parse_ping():
    assert emulation.parse_ping(PING) == {
        "transmitted": 10,
        "received": 9,
        "loss_percent": 10.0,
        "rtt_min_ms": 9.871,
        "rtt_avg_ms": 14.226,
        "rtt_max_ms": 21.004,
        "rtt_mdev_ms": 3.12,
    }
    assert emulation.parse_ping(BUSYBOX)["rtt_avg_ms"] == 9.2
    assert emulation.parse_ping("ping: oaitun_ue1: No such device")["error"].startswith("ping:")


class FakeUE:
    def __init__(self, outputs=None, fail=()):
        self.calls = []
        self.outputs = outputs or {}
        self.fail = set(fail)

    async def run_command(self, command, components, **kwargs):
        self.calls.append(("run", command[0], tuple(components)))
        if "run" in self.fail:
            raise RuntimeError("non-zero return code")
        return {name: self.outputs.get(name, "") for name in components}

    async def remove(self, components, **kwargs):
        self.calls.append(("remove", tuple(components)))

    async def deploy(self, components, **kwargs):
        self.calls.append(("deploy", tuple(components)))


def test_run_ping():
    ue = FakeUE({"ue1": PING, "ue2": BUSYBOX})
    result = asyncio.run(emulation.run_ping(ue, ["ue1", "ue2"], "10.0.0.4", "oaitun_ue1", 10, 56))
    assert result["ue1"]["received"] == 9 and result["ue2"]["received"] == 5
    assert ue.calls == [("run", "ping", ("ue1", "ue2"))]
    failed = asyncio.run(emulation.run_ping(FakeUE(fail={"run"}), ["ue1"], "10.0.0.4", "oaitun_ue1", 10, 56))
    assert "non-zero" in failed["ue1"]["error"]


def test_churn_cycle():
    ue = FakeUE()
    result = asyncio.run(emulation.churn_cycle(ue, ["ue1", "ue2"], "uesimtun0", 60))
    assert [call[0] for call in ue.calls] == ["remove", "deploy", "run"]
    assert result["error"] is None and result["attach_s"] >= result["deploy_s"] >= 0
    assert asyncio.run(emulation.churn_cycle(FakeUE(fail={"run"}), ["ue1"], "uesimtun0", 60))["error"]


def test_rfsim_channel():
    config = emulation.rfsim_channel(3)
    assert config["rfsimulator"]["options"] == ["chanmod"]
    assert config["rfsimulator"]["serveraddr"] == "server"
    models = config["channelmod"]["modellist_rfsimu_1"]
    assert config["channelmod"]["modellist"] == "modellist_rfsimu_1"
    assert [model["model_name"] for model in models] == [
        "rfsimu_channel_ue0",
        "rfsimu_channel_ue1",
        "rfsimu_channel_ue2",
    ]
    assert {(model["type"], model["ploss_dB"], model["noise_power_dB"]) for model in models} == {("AWGN", 0.0, -30.0)}
    # doubles of OAI: written as floats (libconfig does not convert an integer to a double)
    assert all(isinstance(model[key], float) for model in models for key in ("ploss_dB", "noise_power_dB", "ds_tdl"))
    assert (
        emulation.rfsim_channel(1, ploss_db=10, noise_power_db=-20)["channelmod"]["modellist_rfsimu_1"][0][
            "noise_power_dB"
        ]
        == -20
    )


def test_check_choices_channel():
    with pytest.raises(ValueError, match="CHANNEL"):
        emulation.check_choices("oai", "oai", 3, "iperf", True, "rayleigh")


def test_ue_rfsim_channel():
    from ifran.utils.utils import serialize_libconfig

    config = emulation.ue_rfsim_channel(noise_power_db=-20)
    assert config["useAdditionalOptions"] == "-E --rfsim --rfsimulator.[0].options chanmod"
    (model,) = config["channelmod"]["modellist_rfsimu_1"]
    assert (model["model_name"], model["noise_power_dB"]) == ("rfsimu_channel_enB0", -20.0)
    # libconfig block of the UE configuration, as IFRAN writes it
    text = serialize_libconfig(config["channelmod"])
    assert 'model_name = "rfsimu_channel_enB0"' in text and "noise_power_dB = -20.0" in text
    assert text.startswith('{ max_chan = 10; modellist = "modellist_rfsimu_1"; modellist_rfsimu_1 = ( {')


def test_check_choices_links():
    with pytest.raises(ValueError, match="CHANNEL_LINKS"):
        emulation.check_choices("oai", "oai", 3, "iperf", True, "awgn", "sidelink")


def _step(name, calls, *, core=(), ran=(), ues=(), monitoring=None, fail=False):
    def components(namespaces):
        return {f"c{i}": SimpleNamespace(namespace=namespace) for i, namespace in enumerate(namespaces)}

    model = SimpleNamespace(
        core=SimpleNamespace(components=components(core)),
        ran=SimpleNamespace(components=components(ran)),
        ues=components(ues),
        params=SimpleNamespace(k8s=SimpleNamespace(master_node="node1")),
    )
    if monitoring is not None:
        model.monitoring = SimpleNamespace(namespace=monitoring, components=components([monitoring]))

    class Step:
        deployment_model = model

        async def remove(self, **kwargs):
            calls.append((name, kwargs))
            if fail:
                raise RuntimeError(f"{name} failed")

    return Step()


def test_network_namespaces():
    calls = []
    core = _step("core", calls, core=["free5gc-core", None], ran=["ocudu-ran"], ues=["srsue-ue"])
    monitoring = _step("monitoring", calls, core=["free5gc-core", "kube-system"], monitoring="monitoring")
    assert emulation.network_namespaces(monitoring, core) == ["free5gc-core", "monitoring", "ocudu-ran", "srsue-ue"]


def test_cleanup_command():
    command = emulation.cleanup_command(["free5gc-core", "monitoring"], timeout=60)
    assert command[:2] == ["bash", "-c"]
    assert subprocess.run([shutil.which("bash"), "-n", "-c", command[2]], check=False).returncode == 0
    assert "for ns in free5gc-core monitoring; do" in command[2]
    assert "--timeout 60s" in command[2]
    assert '|| kubectl delete secret -n "$ns" -l owner=helm,name="$release"' in command[2]


def test_remove_network_goes_on_after_a_failure(monkeypatch):
    calls, commands = [], []

    class Nodes:
        def __init__(self, preceding):
            self.deployment_model = preceding.deployment_model

        async def run_node_command(self, **kwargs):
            commands.append(kwargs)
            return "monitoring: 0 release(s), 0 pod(s) left"

    deployment = sys.modules.get("ifran.deployment") or ModuleType("ifran.deployment")
    monkeypatch.setattr(deployment, "ProvisioningManagement", Nodes, raising=False)
    monkeypatch.setitem(sys.modules, "ifran.deployment", deployment)
    steps = [
        _step("ue", calls, ues=["srsue-ue"]),
        _step("monitoring", calls, monitoring="monitoring", fail=True),
        _step("core", calls, core=["free5gc-core"]),
    ]
    errors, output = asyncio.run(emulation.remove_network(*steps, timeout=60))
    assert [name for name, _ in calls] == ["ue", "monitoring", "core"]
    assert all(kwargs == {"quiet": True} for _, kwargs in calls)
    assert errors == ["Step: monitoring failed"]
    assert output == "monitoring: 0 release(s), 0 pod(s) left"
    assert commands == [
        {
            "command": emulation.cleanup_command(["free5gc-core", "monitoring", "srsue-ue"], 60),
            "nodes": ["node1"],
            "become": True,
            "quiet": True,
        }
    ]


def _render_oai_config(tmp_path, advanced_config, extra_env_vars=None, derived_radio_config=None):
    # Upstream IFRAN template stub: the rfsimulator and channelmod sections as IFRAN renders them
    upstream = tmp_path / "ran" / "oai" / "oai-gnb"
    upstream.mkdir(parents=True)
    (upstream / "config.yaml.j2").write_text(
        "gNBs:\n  -\n    min_rxtxtime: 6\n"
        "rfsimulator:\n{% if component.advanced_config.rfsimulator %}\n"
        "{{ component.advanced_config.rfsimulator | to_nice_yaml(indent=2) | indent(2, True) }}\n"
        "{% else %}\n  - serveraddr: server\n    serverport: 4043\n{% endif %}\n"
        "{% if component.advanced_config.channelmod %}\nchannelmod:\n"
        "{{ component.advanced_config.channelmod | to_nice_yaml(indent=2) | indent(2, True) }}\n{% endif %}\n"
        "MACRLCs:\n  - num_cc: 1\n"
        "{% for key in ['dl_bler_target_lower', 'dl_bler_target_upper', 'ul_bler_target_lower', 'ul_bler_target_upper'] %}\n"
        "{% if component.advanced_config.get(key) is not none %}\n"
        "    {{ key }}: {{ component.advanced_config[key] }}\n{% endif %}\n{% endfor %}\n"
        "log_config:\n  global_log_level: info\n"
        # RU section of the upstream template: sdr_addrs from the radio derivation of IFRAN
        "RUs:\n  - local_rf: yes\n"
        "{% if component.derived_radio_config is defined and component.derived_radio_config.sdr_addrs %}\n"
        "    sdr_addrs: {{ component.derived_radio_config.sdr_addrs }}\n{% endif %}\n"
    )
    filters = pytest.importorskip("ansible.plugins.filter.core").FilterModule().filters()
    tests = pytest.importorskip("ansible.plugins.test.core").TestModule().tests()
    assets = Path(emulation.__file__).parent / "assets"
    environment = jinja2.Environment(  # noqa: S701 - YAML, as Ansible renders it
        loader=jinja2.FileSystemLoader([str(assets), str(tmp_path)]), trim_blocks=True, undefined=jinja2.StrictUndefined
    )
    environment.filters.update(filters)
    environment.tests.update(tests)
    component = {"type": "gnb", "advanced_config": advanced_config, "extra_env_vars": extra_env_vars or {}}
    if derived_radio_config is not None:
        component["derived_radio_config"] = derived_radio_config
    return yaml.safe_load(environment.get_template("ran/oai/config.yaml.j2").render(component=component))


def _render_oai_values(tmp_path, radio):
    # Upstream IFRAN template stub: the multus part as IFRAN renders it for the interface on the USRP VLAN
    upstream = tmp_path / "ran" / "oai" / "oai-gnb"
    upstream.mkdir(parents=True)
    (upstream / "values.yaml.j2").write_text(
        "multus:\n  enabled: true\n  interfaces:\n"
        '    - name: "usrp"\n      hostInterface: "r2lab_usrp"\n      ipAdd: "192.168.235.120"\n'
        '      netmask: "24"\n      enabled: true\n      type: macvlan\n'
    )
    filters = pytest.importorskip("ansible.plugins.filter.core").FilterModule().filters()
    assets = Path(emulation.__file__).parent / "assets"
    environment = jinja2.Environment(  # noqa: S701 - YAML, as Ansible renders it
        loader=jinja2.FileSystemLoader([str(assets), str(tmp_path)]), trim_blocks=True, undefined=jinja2.StrictUndefined
    )
    environment.filters.update(filters)
    component = {
        "type": "gnb",
        "node_name": "sopnode-f1",
        "extra_env_vars": {},
        "derived_radio_config": {"radio": radio},
    }
    return yaml.safe_load(environment.get_template("ran/oai/values.yaml.j2").render(component=component))


def test_oai_values_route_the_n3xx_management_subnet_on_the_usrp_vlan(tmp_path):
    """The N3xx answers the UHD discovery from its SFP+ address: the pod reaches 192.168.3.0/24 without NAT."""
    (interface,) = _render_oai_values(tmp_path, "n3xx")["multus"]["interfaces"]
    assert interface["routes"] == [{"dst": "192.168.3.0/24"}]
    assert interface["hostInterface"] == "r2lab_usrp"


def test_oai_values_no_route_for_other_radios(tmp_path):
    (interface,) = _render_oai_values(tmp_path, "x3xx")["multus"]["interfaces"]
    assert "routes" not in interface


def test_oai_config_renders_rfsimulator_as_a_list(tmp_path):
    channel = emulation.rfsim_channel(2)
    config = _render_oai_config(tmp_path, channel)
    assert config["rfsimulator"] == [channel["rfsimulator"]]
    assert config["channelmod"] == channel["channelmod"]
    assert "do_SRS" not in config["gNBs"][0]


def test_oai_config_keeps_the_default_rfsimulator_list(tmp_path):
    config = _render_oai_config(tmp_path, {"rfsimulator": None, "channelmod": None})
    assert config["rfsimulator"] == [{"serveraddr": "server", "serverport": 4043}]


def test_oai_config_adds_the_bler_target_of_oai_w52(tmp_path):
    """OAI 2026.w52 reads dl/ul_bler_target, the older versions the two thresholds: both are written."""
    thresholds = {
        "dl_bler_target_lower": 0.15,
        "dl_bler_target_upper": 0.35,
        "ul_bler_target_lower": 0.05,
        "ul_bler_target_upper": 0.15,
    }
    config = _render_oai_config(tmp_path, {"rfsimulator": None, "channelmod": None, **thresholds})
    expected = {"num_cc": 1, **thresholds, "dl_bler_target": 0.25, "ul_bler_target": 0.1}
    assert config["MACRLCs"] == [expected]


def test_oai_config_without_bler_thresholds_keeps_the_oai_default(tmp_path):
    config = _render_oai_config(tmp_path, {"rfsimulator": None, "channelmod": None})
    assert config["MACRLCs"] == [{"num_cc": 1}]


def test_oai_config_gives_the_n3xx_only_its_management_address(tmp_path):
    """addr=<management address> sends the CHDR traffic to the RJ45 of the N3xx: mgmt_addr alone (2026-12-22)."""
    derived = {"radio": "n3xx", "sdr_addrs": "addr=192.168.3.152,clock_source=internal,time_source=internal"}
    config = _render_oai_config(tmp_path, {"rfsimulator": None, "channelmod": None}, derived_radio_config=derived)
    assert config["RUs"][0]["sdr_addrs"] == "mgmt_addr=192.168.3.152,clock_source=internal,time_source=internal"


def test_oai_config_keeps_the_address_of_other_radios(tmp_path):
    derived = {"radio": "x3xx", "sdr_addrs": "addr=192.168.40.2,clock_source=internal,time_source=internal"}
    config = _render_oai_config(tmp_path, {"rfsimulator": None, "channelmod": None}, derived_radio_config=derived)
    assert config["RUs"][0]["sdr_addrs"] == derived["sdr_addrs"]


def test_oai_config_n3xx_without_address_fails(tmp_path):
    """An N3xx RU without address (IFRAN derives no sdr_addrs): the prepare step fails."""
    with pytest.raises(jinja2.UndefinedError, match="n3xx_sdr_addrs"):
        _render_oai_config(
            tmp_path,
            {"rfsimulator": None, "channelmod": None},
            derived_radio_config={"radio": "n3xx", "sdr_addrs": None},
        )


def test_oai_config_with_csi_and_rfsimulator(tmp_path):
    channel = emulation.rfsim_channel(1)
    config = _render_oai_config(tmp_path, channel, {"CSI_LOGGING_ENABLED": "1"})
    assert config["gNBs"][0]["do_SRS"] == "periodic"
    assert config["gNBs"][0]["do_CSIRS"] == 1
    assert config["rfsimulator"] == [channel["rfsimulator"]]
