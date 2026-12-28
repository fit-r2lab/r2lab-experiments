"""Offline tests of r2lab_experiments.interference: no fit node, a local script stands in for uhd_siggen."""

import asyncio
import calendar
import gzip
import json
import math
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from r2lab_experiments import interference
from r2lab_experiments.interference import (
    FrequencyPlan,
    NoiseGenerator,
    annotate_grafana,
    csi_rb_power,
    fit_command,
    iperf_intervals,
    prometheus_section_means,
    section_windows,
)

BENETEL = FrequencyPlan(point_a_arfcn=626772, n_rb=273, ssb_arfcn=630048)
AW2S = FrequencyPlan(point_a_arfcn=626748, n_rb=133, ssb_arfcn=627360)


def test_frequency_plan_benetel():
    assert BENETEL.low_hz == pytest.approx(3401.58e6)
    assert BENETEL.center_hz == pytest.approx(3450.72e6)
    assert BENETEL.ssb_hz == pytest.approx(3450.72e6)
    assert BENETEL.rbs(3475e6, 15e6) == (183, 224)
    assert "away from the SSB" in BENETEL.describe(3475e6, 15e6)
    assert "covers the SSB" in BENETEL.describe(3450.72e6, 15e6)
    assert BENETEL.rbs(3530e6, 15e6) is None
    assert "outside the carrier" in BENETEL.describe(3530e6, 15e6)


def test_frequency_plan_aw2s_5g_ansible_default():
    assert AW2S.low_hz == pytest.approx(3401.22e6)
    assert AW2S.high_hz == pytest.approx(3449.10e6)
    assert AW2S.rbs(3411.22e6, 15e6) == (6, 48)
    assert "covers the SSB" in AW2S.describe(3411.22e6, 15e6)


def test_fit_command_goes_through_the_gateway():
    args = fit_command("myslice", 2, "uhd_find_devices")
    assert args[-2:] == ["root@fit02", "uhd_find_devices"]
    assert any("myslice@faraday.inria.fr" in a for a in args)
    tunnel = fit_command("myslice", 8, None, forwards=["127.0.0.1:5901:127.0.0.1:5901"])
    assert tunnel[-2:] == ["-N", "root@fit08"]
    assert "-L" in tunnel


def test_noise_command():
    noise = NoiseGenerator("s", 2, freq=3475e6, rate=15e6, gain=89, waveform="sine", waveform_freq=1e6)
    command = noise.command()
    assert command.startswith("PYTHONUNBUFFERED=1 timeout -s INT 1800 uhd_siggen --sine")
    assert "-f 3475000000 -s 15000000 -g 89 -m 0.15 -x 1000000" in command
    with pytest.raises(ValueError, match="waveform must be one of"):
        NoiseGenerator("s", 2, freq=1, rate=1, gain=1, waveform="square")


FAKE_SIGGEN = """
import sys, time
print("[UHD-SIGGEN] UHD Signal Generator")
time.sleep(0.3)
line = input("[UHD-SIGGEN] Press Enter to quit:\\n")
print("stopped")
"""


def test_noise_start_stop_with_a_fake_siggen(monkeypatch, tmp_path):
    script = tmp_path / "siggen.py"
    script.write_text(FAKE_SIGGEN)
    monkeypatch.setattr(interference, "fit_command", lambda *a, **k: [sys.executable, str(script)])

    async def scenario():
        noise = NoiseGenerator("s", 2, freq=3475e6, rate=15e6, gain=89)
        start = await noise.start(timeout=10)
        assert noise.emitting
        await asyncio.sleep(0.2)
        stop = await noise.stop(timeout=10)
        assert not noise.emitting
        return start, stop, noise.output

    start, stop, output = asyncio.run(scenario())
    assert stop >= start
    assert "stopped" in output


def test_noise_start_fails_when_siggen_exits(monkeypatch, tmp_path):
    script = tmp_path / "siggen.py"
    script.write_text("print('No devices found')\n")
    monkeypatch.setattr(interference, "fit_command", lambda *a, **k: [sys.executable, str(script)])
    noise = NoiseGenerator("s", 2, freq=3475e6, rate=15e6, gain=89)
    with pytest.raises(RuntimeError, match="No devices found"):
        asyncio.run(noise.start(timeout=10))


def test_psd_script_finds_a_tone(tmp_path):
    np = pytest.importorskip("numpy")  # numpy runs on the fit node, not a dependency here

    rate, freq, nfft = 1e6, 3.4e9, 256
    n = np.arange(200_000)
    x = (np.exp(2j * np.pi * 100e3 * n / rate) + 0.01 * np.random.default_rng(0).standard_normal(len(n))).astype(
        np.complex64
    )
    path = tmp_path / "capture.cfile"
    x.tofile(path)
    out = subprocess.run(
        [sys.executable, "-c", interference.PSD_SCRIPT, str(path), str(rate), str(freq), str(nfft)],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(out.stdout)
    peak = result["freq_hz"][int(np.argmax(result["psd_db"]))]
    assert abs(peak - (freq + 100e3)) < 2 * rate / nfft


def test_csi_rb_power(tmp_path):
    path = tmp_path / "csi_per_rb.csv.gz"
    with gzip.open(path, "wt") as fp:
        fp.write(
            '# {"format": "csi_v3.1"}\nframe,slot,rnti,ant_rx,port_tx,rb,real,imag\n# TIMESTAMP: 2026-11-27T10:00:05Z\n'
        )
        fp.write("1,8,4660,0,0,0,1,0\n1,8,4660,1,0,0,0,1\n1,8,4660,0,0,1,10,0\n")
    rbs, db, rows = csi_rb_power(path)
    assert rbs == [0, 1] and rows == 3
    assert db[0] == pytest.approx(0.0) and db[1] == pytest.approx(20.0)


def write_run(tmp_path):
    (tmp_path / "timeline_summary.json").write_text(
        json.dumps(
            {
                "windows": [
                    {"level": "campaign", "name": "run", "start_epoch": 0, "end_epoch": 100},
                    {"level": "section", "name": "ul_baseline", "start_epoch": 10, "end_epoch": 20},
                    {"level": "section", "name": "ul_interference", "start_epoch": 30, "end_epoch": 40},
                ]
            }
        )
    )
    rows = ["query_name,query,timestamp,value,metric_json"]
    for t, v in [(12, 10), (15, 20), (32, 1), (35, 3), (50, 99)]:
        metric = json.dumps({"__name__": "oai_gnb_mac_ul_mcs", "rnti": "4660"}).replace('"', '""')
        rows.append(f'ul_mcs,q,{t},{v},"{metric}"')
    (tmp_path / "prometheus_timeseries.csv").write_text("\n".join(rows) + "\n")


def test_sections_and_prometheus_means(tmp_path):
    write_run(tmp_path)
    assert section_windows(tmp_path) == {"ul_baseline": (10.0, 20.0), "ul_interference": (30.0, 40.0)}
    means = prometheus_section_means(tmp_path)
    assert means == {"ul_mcs:oai_gnb_mac_ul_mcs{rnti=4660}": {"ul_baseline": 15.0, "ul_interference": 2.0}}
    assert prometheus_section_means(tmp_path, metric_filter="bler") == {}


def test_srsran_goodput_and_bler(tmp_path):
    """OCUDU (srsRAN metrics): goodput and BLER derived under the OAI names, so that the same words select them."""
    write_run(tmp_path)
    rows = []
    for name, query, t, v in [
        ("ue_ul_brate", "srsran_ul_bitrate_raw", 12, 40e6),
        ("ue_ul_brate", "srsran_ul_bitrate_raw", 32, 20e6),
        ("ue_ul_nof_ok", "srsran_ul_transmissions_ok_raw", 12, 90),
        ("ue_ul_nof_nok", "srsran_ul_transmissions_nok_raw", 12, 10),
        ("ue_ul_nof_ok", "srsran_ul_transmissions_ok_raw", 32, 0),
        ("ue_ul_nof_nok", "srsran_ul_transmissions_nok_raw", 32, 0),  # no transmission: no BLER point
        ("ue_ul_nof_ok", "srsran_ul_transmissions_ok_raw", 35, 50),
        ("ue_ul_nof_nok", "srsran_ul_transmissions_nok_raw", 35, 50),
    ]:
        metric = json.dumps({"__name__": name, "rnti": "17927", "pci": "1"}).replace('"', '""')
        rows.append(f'{query},q,{t},{v},"{metric}"')
    with (tmp_path / "prometheus_timeseries.csv").open("a") as fp:
        fp.write("\n".join(rows) + "\n")
    means = prometheus_section_means(tmp_path, metric_filter="goodput,bler")
    assert means == {
        "derived:ue_ul_bler{rnti=17927}": {"ul_baseline": 0.1, "ul_interference": 0.5},
        "derived:ue_ul_goodput_mbps{rnti=17927}": {"ul_baseline": 40.0, "ul_interference": 20.0},
    }
    assert (
        interference.traffic_rnti(
            {k: {f"uplink_{s[3:]}": v for s, v in per.items()} for k, per in means.items()},
            "uplink",
        )
        == "17927"
    )
    series = interference.prometheus_series(tmp_path, "ul_bler", "17927")
    assert series == {"derived:ue_ul_bler{rnti=17927}": ([12.0, 35.0], [0.1, 0.5])}


def test_iperf_intervals():
    report = {
        "start": {"timestamp": {"timesecs": 1000}},
        "intervals": [{"sum": {"end": 1.0, "bits_per_second": 5e6}}, {"sum": {"end": 2.0, "bits_per_second": 7e6}}],
    }
    assert iperf_intervals(report) == ([1001.0, 1002.0], [5.0, 7.0])


def test_annotate_grafana():
    posted = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = json.dumps([{"uid": "a1", "title": "OAI"}, {"uid": "b2", "title": "Logs"}]).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            posted.append(
                (self.headers["Authorization"], json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"id": 1}')

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        titles = annotate_grafana(f"http://127.0.0.1:{server.server_port}", 10.5, 20.25, "noise")
    finally:
        server.shutdown()
    assert titles == ["OAI", "Logs"]
    assert posted[0][0].startswith("Basic ")
    assert posted[0][1] == {
        "dashboardUID": "a1", "time": 10500, "timeEnd": 20250, "tags": ["interference"], "text": "noise"
    }  # fmt: skip


def test_noise_on_a_server_runs_through_its_ssh(monkeypatch, tmp_path):
    noise = NoiseGenerator(
        "s",
        0,
        freq=3477.5e6,
        rate=40e6,
        gain=60,
        usrp_args=interference.N3XX_USRPS["n320"],
        ssh=["ssh", "root@sopnode-f1"],
        environment=interference.UHD_ENVIRONMENT,
    )
    remote = noise.remote()
    assert remote[:2] == ["ssh", "root@sopnode-f1"]
    assert remote[2].startswith("LD_LIBRARY_PATH=/usr/local/lib LD_PRELOAD=/usr/local/lib/libuhd.so.4.7.0")
    assert "--args product=n320,serial=31B3A77" in remote[2] and remote[2].endswith(" -v")


def test_power_n3xx_off_exits_1(monkeypatch):
    """``rhubarbe pdu off`` exits with code 1 once the outlet is off (2026-11-29): the printed state decides."""
    output = "Doing a soft TURN OFF on device n320\npdu2 chain-0@outlet-2 (n320): OFF\n"

    async def fake_run(args, timeout):
        raise RuntimeError(f"exit code 1: {args[-1]}\n{output}")

    monkeypatch.setattr(interference, "_run", fake_run)
    assert asyncio.run(interference.power_n3xx("s", "n320", on=False)) == output
    with pytest.raises(RuntimeError, match="exit code 1"):
        asyncio.run(interference.power_n3xx("s", "n320", on=True))


def test_power_n3xx_and_wait_usrp(monkeypatch):
    calls = []

    async def fake_run(args, timeout):
        calls.append(args[-1])
        if "uhd_find_devices" in args[-1] and len(calls) < 3:
            raise RuntimeError("No UHD Devices Found")
        return "ok"

    monkeypatch.setattr(interference, "_run", fake_run)
    asyncio.run(interference.power_n3xx("s", "n320", on=True))
    assert calls == ["rhubarbe pdu on n320"]
    with pytest.raises(ValueError, match="usrp must be one of"):
        asyncio.run(interference.power_n3xx("s", "x310", on=True))
    assert asyncio.run(interference.wait_usrp(["ssh", "h"], "addr=192.168.3.152", period=0)) == "ok"
    assert calls[-1].endswith("uhd_find_devices --args addr=192.168.3.152")


def test_prepare_fit_node_downloads_missing_uhd_images(monkeypatch):
    commands = []

    async def run(args, timeout):
        commands.append(args[-1])
        return "found" if args[-1] == "uhd_find_devices" else ""

    async def sleep(_):
        return None

    monkeypatch.setattr(interference, "_run", run)
    monkeypatch.setattr(interference.asyncio, "sleep", sleep)
    assert asyncio.run(interference.prepare_fit_node("slice", 2)) == "found"
    assert commands == [
        "rhubarbe usrpoff 2",
        "rhubarbe load -t 600 -i gnuradio 2",
        "rhubarbe wait -t 60 2",
        "rhubarbe usrpon 2",
        interference.FIT_UHD_IMAGES,
        "uhd_find_devices",
    ]


def test_node_inventory_lists_a_node_without_role():
    from types import SimpleNamespace

    from ifran.models.provisioning import SSHInfo

    node = SimpleNamespace(name="sopnode-f1", ssh_info=SSHInfo(hostname="172.28.2.76", user="root"))
    manager = SimpleNamespace(
        deployment_model=SimpleNamespace(nodes={"sopnode-f1": node}, params=SimpleNamespace(ssh=SSHInfo()))
    )
    inventory = interference.node_inventory(manager, "sopnode-f1")
    assert inventory.startswith("[noise_nodes]\nsopnode-f1 ansible_host=172.28.2.76 ")
    assert "ansible_user=root" in inventory


CSI_HEADER = (
    '# { "granularity": "rb", "format_version": "3.1", "columns": [ "frame", "slot", "rnti", "ant_rx", "port_tx", '
    '"rb", "real", "imag" ] }\nframe,slot,rnti,ant_rx,port_tx,rb,real,imag\n# TIMESTAMP: 2026-11-28 20:01:18\n'
)


def test_csi_rb_stats_per_ue_without_empty_rbs(tmp_path):
    rows = [
        "164,4,0xc6f9,0,0,0,100,0",  # iperf UE, RB 0: 40 dB
        "164,4,0xc6f9,1,0,0,100,0",
        "164,4,0xc6f9,0,0,1,1000,0",  # RB 1: 60 and 40 dB
        "164,4,0xc6f9,1,0,1,100,0",
        "164,4,0xc6f9,0,0,2,0,0",  # RB 2 without SRS: left out, not -200 dB
        "164,4,0x224b,0,0,0,10,0",  # another UE
    ]
    path = tmp_path / "csi_per_rb.csv.gz"
    with gzip.open(path, "wt") as fp:
        fp.write(CSI_HEADER + "\n".join(rows) + "\n")
    rbs, mean_db, std_db, used = interference.csi_rb_stats(path, "c6f9")
    assert rbs == [0, 1] and used == 4
    assert mean_db[0] == pytest.approx(40) and std_db[0] == pytest.approx(0)
    assert mean_db[1] == pytest.approx(10 * math.log10((1e6 + 1e4) / 2)) and std_db[1] == pytest.approx(10)
    assert interference.csi_rb_stats(path, "0x224b")[3] == 1
    assert interference.csi_rb_stats(path)[3] == 5  # all UEs


def test_traffic_rnti():
    means = {
        "ran_ul_goodput_mbps:oai_gnb_mac_ul_goodput_mbps{rnti=224b}": {"uplink_baseline": 0.21},
        "ran_ul_goodput_mbps:oai_gnb_mac_ul_goodput_mbps{rnti=c6f9}": {"uplink_baseline": 129.69},
        "ran_dl_goodput_mbps:oai_gnb_mac_dl_goodput_mbps{rnti=c6f9}": {"downlink_baseline": 203.65},
        "ran_dl_goodput_mbps:oai_gnb_mac_dl_goodput_mbps{rnti=5ba7}": {"downlink_baseline": 0.0},
        "ran_cqi:oai_gnb_mac_cqi{rnti=9ca3}": {"uplink_baseline": 500.0},
    }
    assert interference.traffic_rnti(means, "uplink") == "c6f9"
    assert interference.traffic_rnti(means, "downlink") == "c6f9"
    assert (
        interference.traffic_rnti({"slice_throughput_bps:slice_throughput": {"uplink_baseline": 1.0}}, "uplink") is None
    )


def _csi_file(path, snr_db_per_rb, *, occasions=200, gains=(1.0,), rnti="0xc6f9", other=None, seed=3):
    """CSI cut of a smooth channel (slow phase rotation across RBs) with complex noise of a given SNR per RB."""
    import random

    rng = random.Random(seed)
    lines = [CSI_HEADER.rstrip("\n")]
    for occasion in range(occasions):
        gain = gains[occasion % len(gains)]
        for ue in [rnti] + ([other] if other else []):
            for antenna in range(2):
                for rb, snr_db in enumerate(snr_db_per_rb):
                    h = 1000 * gain * complex(math.cos(0.02 * rb + antenna), math.sin(0.02 * rb + antenna))
                    sigma = abs(h) / math.sqrt(2 * 10 ** (snr_db / 10))
                    value = h + complex(rng.gauss(0, sigma), rng.gauss(0, sigma))
                    lines.append(f"{occasion},0,{ue},{antenna},0,{rb},{value.real:.1f},{value.imag:.1f}")
    with gzip.open(path, "wt") as fp:
        fp.write("\n".join(lines) + "\n")


def test_csi_rb_snr_recovers_the_snr_of_each_rb(tmp_path):
    profile = [15.0] * 20 + [5.0] * 20 + [15.0] * 20
    path = tmp_path / "csi.csv.gz"
    _csi_file(path, profile, other="0x224b")
    rbs, snr, used = interference.csi_rb_snr(path, "c6f9")
    assert rbs == list(range(1, 59))  # edges left out
    assert used == 200 * 2 * 58
    by_rb = dict(zip(rbs, snr, strict=True))
    assert all(abs(by_rb[rb] - 15) < 1 for rb in range(2, 18))
    assert all(abs(by_rb[rb] - 5) < 1 for rb in range(22, 38))  # E|Ĥ|² minus the noise: no bias at low SNR


def _csi_receiver(path, *, ue_gain_db=0.0, noise_db_per_rb=None, delay_ns=0.0, occasions=200, n_rb=40, seed=5):
    """CSI cut as the receiver sees it: the channel scaled by the UE power, a timing offset (linear phase across the
    RBs), plus a receiver noise independent of the UE (its power per RB in dB, 0 dB by default).
    """
    import random

    rng = random.Random(seed)
    lines = [CSI_HEADER.rstrip("\n")]
    amplitude = 10 * 10 ** (ue_gain_db / 20)  # signal 20 dB above a 0 dB noise
    for occasion in range(occasions):
        for rb in range(n_rb):
            phase = 0.3 * math.sin(0.05 * rb) - 2 * math.pi * delay_ns * 1e-9 * 360e3 * rb
            sigma = math.sqrt(10 ** ((noise_db_per_rb or {}).get(rb, 0.0) / 10) / 2)
            value = amplitude * complex(math.cos(phase), math.sin(phase)) + complex(
                rng.gauss(0, sigma), rng.gauss(0, sigma)
            )
            lines.append(f"{occasion},0,0xc6f9,0,0,{rb},{value.real:.4f},{value.imag:.4f}")
    with gzip.open(path, "wt") as fp:
        fp.write("\n".join(lines) + "\n")


def _band(path, rbs):
    got, signal_db, noise_db, _ = interference.csi_rb_signal_noise(path, "c6f9")
    pick = [i for i, rb in enumerate(got) if rb in rbs]
    return sum(signal_db[i] for i in pick) / len(pick), sum(noise_db[i] for i in pick) / len(pick)


def test_signal_follows_the_ue_power_noise_follows_the_receiver(tmp_path):
    """UE power +3 dB (power control) and noise +10 dB on RBs 20-39 (emission): each shows in its own term."""
    base, during = tmp_path / "base.csv.gz", tmp_path / "during.csv.gz"
    _csi_receiver(base)
    _csi_receiver(during, ue_gain_db=3.0, noise_db_per_rb=dict.fromkeys(range(20, 40), 10.0))
    out_base, out_during = _band(base, range(2, 18)), _band(during, range(2, 18))
    in_base, in_during = _band(base, range(23, 38)), _band(during, range(23, 38))
    assert out_during[0] - out_base[0] == pytest.approx(3, abs=0.3)  # signal: the UE power, everywhere
    assert in_during[0] - in_base[0] == pytest.approx(3, abs=0.6)
    assert out_during[1] - out_base[1] == pytest.approx(0, abs=0.3)  # noise: only where emitted
    assert in_during[1] - in_base[1] == pytest.approx(10, abs=0.5)
    snr_out = (out_during[0] - out_during[1]) - (out_base[0] - out_base[1])
    assert snr_out == pytest.approx(3, abs=0.4)  # the SNR out of the emission rises with the UE power


def test_timing_offset_is_not_noise(tmp_path):
    """A timing offset turns the phase linearly across the RBs: removed before the second difference."""
    still, late = tmp_path / "still.csv.gz", tmp_path / "late.csv.gz"
    _csi_receiver(still)
    _csi_receiver(late, delay_ns=400)  # 52° per RB
    assert _band(late, range(2, 38))[1] == pytest.approx(_band(still, range(2, 38))[1], abs=0.3)


def test_csi_rb_snr_ignores_a_scale_of_the_estimates(tmp_path):
    flat, scaled = tmp_path / "flat.csv.gz", tmp_path / "scaled.csv.gz"
    _csi_file(flat, [10.0] * 30)
    _csi_file(scaled, [10.0] * 30, gains=(1.0, 3.0, 0.3))  # signal and noise scaled together (estimate normalization)
    flat_snr, scaled_snr = interference.csi_rb_snr(flat, "c6f9")[1], interference.csi_rb_snr(scaled, "c6f9")[1]
    assert sum(flat_snr) / len(flat_snr) == pytest.approx(10, abs=0.3)
    assert scaled_snr == pytest.approx(flat_snr, abs=1)


def test_unreliable_rbs():
    """RBs of low SNR in a section without emission: left out, whatever the interference section shows."""
    snr = {
        "baseline": {1: 18.0, 2: -12.0, 3: 17.0},
        "interference": {1: 8.0, 2: 9.0, 3: 2.0},
        "recovery": {1: 17.0, 2: 15.0, 3: 1.0},
    }
    assert interference.unreliable_rbs(snr) == {2, 3}
    assert interference.unreliable_rbs(snr, min_snr_db=-20) == set()


def test_csi_values_near_the_int16_limit(tmp_path):
    """Values within 3 dB of the int16 limit are counted: their noise term is clipping, not noise."""
    lines = [CSI_HEADER.rstrip("\n")]
    for occasion in range(4):
        for rb in range(10):
            value = (20000, 15000) if occasion == 0 and rb < 5 else (15000, 1000)  # 5 values of 40 near the limit
            lines.append(f"{occasion},0,0xc6f9,0,0,{rb},{value[0]},{value[1]}")
    path = tmp_path / "csi.csv.gz"
    with gzip.open(path, "wt") as fp:
        fp.write("\n".join(lines) + "\n")
    stats = {}
    interference.csi_rb_signal_noise(path, "c6f9", stats=stats)
    assert {k: stats[k] for k in ("values", "near_limit", "at_limit", "largest")} == {
        "values": 40,
        "near_limit": 5,
        "at_limit": 0,
        "largest": 20000,
    }
    assert {a for a, _, _ in stats["occasions"]} == {0}  # occasions without noise term (flat estimates) left out


def test_noise_signal_slope():
    """Receiver noise: flat against the power of the occasions. Clipping: grows faster than the power."""
    powers = [10 ** (db / 10) for db in range(70, 90)]  # occasions over 20 dB of UE power
    thermal = [(antenna, p, 1e5) for antenna in range(2) for p in powers]
    clipped = [(antenna, p, 1e5 * (p / powers[0]) ** 2) for antenna in range(2) for p in powers]
    assert interference.noise_signal_slope(thermal) == pytest.approx(0)
    assert interference.noise_signal_slope(clipped) == pytest.approx(2)
    assert interference.noise_signal_slope([(0, 1e8, 1e5)] * 30) is None  # no power spread: no slope


def test_noise_rise_and_band_means():
    baseline = dict.fromkeys(range(20), 0.0)
    recovery = dict.fromkeys(range(20), 1.0)
    during = dict.fromkeys(range(20), 1.0) | dict.fromkeys(range(8, 12), 9.0)
    rise = interference.noise_rise(baseline, during, recovery, smooth_rbs=1)
    assert rise[0] == 0 and rise[9] == pytest.approx(8)  # against the highest reference
    means = interference.band_means(rise, range(8, 12))
    assert means == {"in": pytest.approx(8), "out": pytest.approx(0)}
    edged = interference.band_means({rb: float(rb) for rb in range(20)}, range(8, 12), edge_rbs=1)
    # RBs 7, 8 and 11, 12 are edges: in = 9, 10; out = 0-6, 13-19
    assert edged["in"] == pytest.approx(9.5) and edged["out"] == pytest.approx(
        (sum(range(7)) + sum(range(13, 20))) / 14
    )


def test_snr_change_against_both_references():
    baseline = dict.fromkeys(range(10), 12.0)
    recovery = dict.fromkeys(range(10), 14.0)
    interference_snr = dict.fromkeys(range(10), 11.0) | {3: 8.0, 4: 7.0}
    # compared with the lowest reference (baseline): RB 0 is 1 dB down, not 3 dB as against the recovery
    raw = interference.snr_change(baseline, interference_snr, recovery, smooth_rbs=1)
    assert raw[0] == pytest.approx(-1) and raw[4] == pytest.approx(-5)
    assert interference.snr_change(baseline, interference_snr, recovery, smooth_rbs=3)[4] == pytest.approx(
        (-4 - 5 - 1) / 3
    )


def test_impacted_rbs_merges_small_gaps():
    change = dict.fromkeys(range(30), 0.0) | dict.fromkeys((2, 3, 4, 6, 7, 20, 21), -3.0)
    assert interference.impacted_rbs(change) == [(2, 7), (20, 21)]
    assert interference.impacted_rbs(change, max_gap=0) == [(2, 4), (6, 7), (20, 21)]
    assert interference.impacted_rbs(change, margin_db=3.5) == []


def test_rb_range_hz():
    plan = interference.FrequencyPlan(point_a_arfcn=626772, n_rb=273)
    low, high = plan.rb_range_hz(6, 9)
    assert low / 1e6 == pytest.approx(3401.58 + 6 * 0.36) and high - low == pytest.approx(4 * 360e3)


def test_emission_bands_follow_uhd_siggen():
    f, r = 3450e6, 40e6
    assert interference.emission_bands("gaussian", f, r) == [(3430e6, 3470e6)]
    assert interference.emission_bands("uniform", f, r) == [(3430e6, 3470e6)]
    assert interference.emission_bands("sine", f, r, 1e6) == [(3451e6, 3451e6)]
    assert interference.emission_bands("const", f, r, 1e6) == [(f, f)]
    assert interference.emission_bands("2tone", f, r, 2e6) == [(3452e6, 3452e6), (3448e6, 3448e6)]
    assert interference.emission_bands("sweep", f, r, 10e6) == [(3445e6, 3455e6)]
    with pytest.raises(ValueError, match="unknown uhd_siggen waveform"):
        interference.emission_bands("square", f, r)


def test_band_rbs_of_noise_and_tones():
    plan = interference.FrequencyPlan(point_a_arfcn=626772, n_rb=273)
    noise = plan.band_rbs(interference.emission_bands("gaussian", 3477.5e6, 40.96e6))
    assert (noise[0], noise[-1]) == plan.rbs(3477.5e6, 40.96e6) and len(noise) == noise[-1] - noise[0] + 1
    tones = plan.band_rbs(interference.emission_bands("2tone", 3450.72e6, 1e6, 3.6e6))
    assert len(tones) == 2 and tones[1] - tones[0] == 20  # 7.2 MHz apart: 20 RBs of 360 kHz
    assert plan.band_rbs(interference.emission_bands("gaussian", 3530e6, 15e6)) == []  # outside the carrier


def test_select_series_for_one_ue():
    names = [
        "ran_ul_mcs:oai_gnb_mac_ul_mcs{rnti=c6f9}",
        "ran_ul_mcs:oai_gnb_mac_ul_mcs{rnti=224b}",
        "ran_i0_noise_offset_db:oai_gnb_l1_i0_noise_offset_db",
    ]
    assert interference.select_series(names, "UL_MCS", "c6f9") == ["ran_ul_mcs:oai_gnb_mac_ul_mcs{rnti=c6f9}"]
    assert interference.select_series(names, "ul_mcs") == []  # iperf UE unknown: UEs are never mixed
    assert interference.select_series(names, "i0_noise") == [names[2]]
    assert interference.select_series(names, "i0_noise", "c6f9") == [names[2]]  # a cell series is kept
    # an RNTI that begins another one (decimal labels of srsRAN) selects its own series only
    decimal = ["derived:ue_ul_bler{rnti=1792}", "derived:ue_ul_bler{rnti=17927}"]
    assert interference.select_series(decimal, "ul_bler", "1792") == [decimal[0]]


def test_ue_sections():
    """The iperf UE attached again during the emission: its RNTI has no series in the following sections."""
    means = {
        "ran_ul_mcs:oai_gnb_mac_ul_mcs{rnti=c6f9}": {"uplink_baseline": 13.0, "uplink_interference": 9.0},
        "ran_ul_mcs:oai_gnb_mac_ul_mcs{rnti=d001}": {"uplink_interference": 4.0, "uplink_recovery": 12.0},
        "ran_i0_noise_offset_db:oai_gnb_l1_i0_noise_offset_db": {"uplink_recovery": -12.0},
        "ran_dl_mcs:oai_gnb_mac_dl_mcs{rnti=c6f9}": {"downlink_recovery": 20.0},
    }
    assert interference.ue_sections(means, "c6f9", "uplink") == ["baseline", "interference"]
    assert interference.ue_sections(means, "c6f", "uplink") == []


def test_prometheus_series_and_section_throughput(tmp_path):
    with (tmp_path / "prometheus_timeseries.csv").open("w") as fp:
        fp.write("query_name,metric_json,timestamp,value\n")
        for t, v in ((20, 5.0), (10, 9.0)):
            metric = json.dumps({"__name__": "oai_gnb_mac_ul_mcs", "rnti": "c6f9"}).replace('"', '""')
            fp.write(f'ran_ul_mcs,"{metric}",{t},{v}\n')
    series = interference.prometheus_series(tmp_path, "ul_mcs", "c6f9")
    assert series == {"ran_ul_mcs:oai_gnb_mac_ul_mcs{rnti=c6f9}": ([10.0, 20.0], [9.0, 5.0])}
    report = {
        "start": {"timestamp": {"timesecs": 100}},
        "intervals": [{"sum": {"end": e, "bits_per_second": 1e6 * e}} for e in range(1, 7)],
    }
    assert interference.section_throughput(report, {"a": (100, 103), "b": (103, 106), "c": (200, 210)}) == {
        "a": 2.0,
        "b": 5.0,
    }


def test_hit_summary_and_load_impacts(tmp_path):
    summary = interference.hit_summary([(5, 9), (20, 24)], range(20, 30))
    assert summary["hit_in_emission"] == 5 and summary["hit_out_of_emission"] == 5
    edges = interference.hit_summary([(5, 9), (18, 31)], range(20, 30), edge_rbs=2)
    assert (edges["hit_in_emission"], edges["hit_at_emission_edges"], edges["hit_out_of_emission"]) == (10, 4, 5)
    assert summary["fraction_of_emission_hit"] == 0.5 and summary["ranges"] == [[5, 9], [20, 24]]
    assert interference.hit_summary([], [])["fraction_of_emission_hit"] is None
    for run, gain in (("interference-b", 70), ("interference-a", 60)):
        (tmp_path / run).mkdir()
        (tmp_path / run / "impact.json").write_text(json.dumps({"parameters": {"gain": gain}}))
    assert [(i["run"], i["parameters"]["gain"]) for i in interference.load_impacts(tmp_path)] == [
        ("interference-a", 60),
        ("interference-b", 70),
    ]


def test_snr_fluctuation_ignores_the_drift():
    baseline = {rb: 12.0 + (0.5 if rb % 2 else -0.5) for rb in range(40)}
    recovery = dict.fromkeys(range(40), 14.0)  # 2 dB of drift: removed
    assert interference.snr_fluctuation_db(baseline, recovery, smooth_rbs=1) == pytest.approx(0.506, abs=0.01)
    assert interference.snr_fluctuation_db(baseline, recovery, smooth_rbs=5) < 0.15  # the averaging lowers it
    assert interference.snr_fluctuation_db({1: 1.0}, {1: 2.0}) == 0.0


def test_wait_n3xx_rfnoc_fails_after_its_rounds(monkeypatch):
    calls = []

    async def run(args, timeout):
        calls.append(args)
        raise RuntimeError("Connection refused")

    async def sleep(seconds):
        calls.append(seconds)

    monkeypatch.setattr(interference, "_run", run)
    monkeypatch.setattr(interference.asyncio, "sleep", sleep)
    with pytest.raises(RuntimeError, match="no RFNoC graph in 3 rounds"):
        asyncio.run(interference.wait_n3xx_rfnoc(["ssh", "x"], "n300", rounds=3, pause=60))
    assert [c for c in calls if c == 60] == [60, 60] and len(calls) == 3 + 2


def test_wait_n3xx_rfnoc_waits_for_the_data_links(monkeypatch):
    """Right after the device starts, the RFNoC graph fails; it works a round later (2026-11-29, aw2s notebook)."""
    probes = []

    async def run(args, timeout):
        probes.append(args[-1])
        if len(probes) < 2:
            raise RuntimeError("Timed out getting recv buff for management transaction")
        return "probe ok"

    async def sleep(seconds):
        pass

    monkeypatch.setattr(interference, "_run", run)
    monkeypatch.setattr(interference.asyncio, "sleep", sleep)
    assert asyncio.run(interference.wait_n3xx_rfnoc(["ssh", "x"], "n320")) == "probe ok"
    assert len(probes) == 2 and all(
        "serial=31B3A77,mgmt_addr=192.168.3.152," in p and ",addr=" not in p for p in probes
    )


def test_restart_n3xx(monkeypatch):
    commands = []

    async def run(args, timeout):
        commands.append(args[-1])
        return f"{args[-1]}\n"

    async def sleep(seconds):
        commands.append(seconds)

    monkeypatch.setattr(interference, "_run", run)
    monkeypatch.setattr(interference.asyncio, "sleep", sleep)
    asyncio.run(interference.restart_n3xx("s", "n320", off_seconds=20))
    assert [c if isinstance(c, int) else c.split()[-3:] for c in commands] == [
        ["pdu", "off", "n320"],
        20,
        ["pdu", "on", "n320"],
    ]


def test_csi_occasions_dated_from_the_batch_timestamp(tmp_path):
    """Each batch ends at its TIMESTAMP: an occasion is dated by the frames that follow it, across the SFN wrap."""
    lines = [CSI_HEADER.rstrip("\n"), "# TIMESTAMP: 2026-11-30 11:51:26"]
    lines.extend(f"{frame},14,0xc6f9,0,0,0,10,10" for frame in (1020, 1022, 2, 4))
    path = tmp_path / "csi.csv"
    path.write_text("\n".join(lines) + "\n")
    end = calendar.timegm((2026, 11, 30, 11, 51, 26, 0, 0, 0)) + 0.5
    times = [when for when, _, _ in interference.csi_occasions(path)]
    assert times == pytest.approx([end - 0.08, end - 0.06, end - 0.02, end])


def test_csi_window_and_bursts_left_out(tmp_path):
    """Occasions of a neighbour section (dated outside the window) and UE power bursts do not count."""
    lines = [CSI_HEADER.rstrip("\n")]
    start = calendar.timegm((2026, 11, 30, 12, 0, 0, 0, 0, 0))
    for batch in range(
        4
    ):  # 4 batches of 1 s (100 frames), ending at start + batch; the last one belongs to the next section
        lines.append("# TIMESTAMP: " + time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(start + batch)))
        for frame in range(100):
            noisy = batch == 3
            burst = batch == 1 and frame == 50
            for rb in range(20):
                amplitude = 10000 if burst else 100
                noise = (50 if noisy else 1000 if burst else 1) * (1 if rb % 2 else -1)
                lines.append(f"{batch * 100 + frame},14,0xc6f9,0,0,{rb},{amplitude + noise},0")
    path = tmp_path / "csi.csv.gz"
    with gzip.open(path, "wt") as fp:
        fp.write("\n".join(lines) + "\n")
    window = (start - 1, start + 2.5)
    stats = {}
    _, _, noise_db, _ = interference.csi_rb_signal_noise(path, "c6f9", stats=stats, window=window, burst_db=10)
    assert (stats["outside_window"], stats["bursts"], len(stats["occasions"])) == (100, 1, 299)
    assert max(noise_db) == pytest.approx(10 * math.log10(4 / 1.5 * 1), abs=0.1)  # second difference of ±1: 4
    _, _, all_db, _ = interference.csi_rb_signal_noise(path, "c6f9")
    assert max(all_db) > max(noise_db) + 20  # without them, the noisy batch and the burst dominate


def test_signal_following_noise():
    """A noise term at signal - 35 dB: fitted from the UE power change, None when the UE power does not move."""
    rbs = range(60)
    signal = {rb: 60 + 8 * math.sin(rb / 7) for rb in rbs}  # frequency selective channel
    thermal = dict.fromkeys(rbs, 32.0)
    k = 10 ** (-35 / 10)

    def noise_of(s):
        return {rb: 10 * math.log10(10 ** (thermal[rb] / 10) + k * 10 ** (s[rb] / 10)) for rb in rbs}

    louder = {rb: value + 7 for rb, value in signal.items()}  # power control: UE +7 dB
    fitted = interference.signal_following_noise(louder, noise_of(louder), signal, noise_of(signal), rbs)
    assert 10 * math.log10(fitted) == pytest.approx(-35, abs=0.01)
    rest = interference.remove_signal_following(noise_of(louder), louder, signal, fitted)
    assert all(abs(rest[rb] - noise_of(signal)[rb]) < 0.01 for rb in rbs)
    assert interference.signal_following_noise(signal, noise_of(signal), signal, noise_of(signal), rbs) is None


def test_csi_section_windows_margin(tmp_path):
    """Sections narrowed by the margin, by a quarter of a short section at most."""
    windows = [
        {"name": "uplink_baseline", "level": "section", "start_epoch": 100.0, "end_epoch": 140.0},
        {"name": "uplink_interference", "level": "section", "start_epoch": 141.0, "end_epoch": 143.0},
        {"name": "interference", "level": "campaign", "start_epoch": 90.0, "end_epoch": 200.0},
    ]
    (tmp_path / "csi_windows.json").write_text(json.dumps({"windows": windows}))
    assert interference.csi_section_windows(tmp_path) == {
        "uplink_baseline": (101.0, 139.0),
        "uplink_interference": (141.5, 142.5),
    }
    assert interference.csi_section_windows(tmp_path / "missing") == {}


def test_csi_rb_stats_bursts_left_out(tmp_path):
    """A burst occasion 40 dB above the others does not raise the mean |H|²."""
    lines = [CSI_HEADER.rstrip("\n")]
    for frame in range(50):
        amplitude = 10000 if frame == 7 else 100
        lines += [f"{frame},14,0xc6f9,0,0,{rb},{amplitude},0" for rb in range(4)]
    path = tmp_path / "csi.csv"
    path.write_text("\n".join(lines) + "\n")
    _, mean_db, _, rows = interference.csi_rb_stats(path, "c6f9", burst_db=10)
    assert rows == 49 * 4 and mean_db == pytest.approx([40.0] * 4)
    assert interference.csi_rb_stats(path, "c6f9")[1][0] > 52


def test_i0_contrast(tmp_path):
    """The exported I0 is an offset from its mean over the carrier: the contrast in / out of the emission shows it."""
    windows = [
        {"name": "uplink_baseline", "level": "section", "start_epoch": 0, "end_epoch": 10},
        {"name": "uplink_interference", "level": "section", "start_epoch": 20, "end_epoch": 30},
    ]
    (tmp_path / "timeline_summary.json").write_text(json.dumps({"windows": windows}))
    rows = ["query_name,query,timestamp,value,metric_json"]
    for t, rise in ((5, 0.0), (25, 10.0)):
        levels = {prb: (rise if 40 <= prb < 90 else 0.0) for prb in range(100)}
        mean = sum(levels.values()) / len(levels)
        for prb, level in levels.items():
            metric = json.dumps({"__name__": "oai_gnb_l1_i0_noise_offset_db", "prb_index": str(prb)}).replace('"', '""')
            rows.append(f'ran_i0_noise_offset_db,q,{t},{level - mean},"{metric}"')
    (tmp_path / "prometheus_timeseries.csv").write_text("\n".join(rows) + "\n")
    contrast = interference.i0_contrast(tmp_path, range(40, 90), edge_rbs=2)
    assert contrast == pytest.approx({"uplink_baseline": 0.0, "uplink_interference": 10.0})


def test_gnb_ul_stats(tmp_path):
    """OAI gNB log lines (as Loki exports them, with ANSI colours): statistics, power headroom, failures, accesses."""
    lines = [
        (
            1.0,
            (
                "UE 302a: ulsch_rounds 107525/8068/1006/992, ulsch_errors 964, ulsch_DTX 170, BLER 0.10058 MCS (1) 19 "
                "(Qm 6 deltaMCS 0) NPRB 133 SNR 29.7 (+0.7) RSSI -29.3 CCE fail 0"
            ),
        ),
        (1.1, "UE RNTI 302a CU-UE-ID 1 in-sync PH 40 dB PCMAX 21 dBm"),
        (1.2, "UE RNTI c9d4 PCI 0 CellID 1 CU-UE-ID 2 in-sync PH 21 dB PCMAX 21 dBm, average RSRP -88 (32 meas)"),
        (
            2.0,
            "\x1b[0m\x1b[93m[NR_MAC]  883.13 UE 302a: Detected UL Failure on PUSCH after 10 PUSCH DTX, stopping scheduling",
        ),
        (
            2.1,
            "\x1b[0m\x1b[93m[NR_MAC]  883.18 UE 302a: Detected UL Failure on PUSCH after 11 PUSCH DTX, stopping scheduling",
        ),
        (
            2.3,
            "\x1b[0m\x1b[32m[NR_MAC] 911.19 UE RA-RNTI 010b TC-RNTI 5e33: initiating RA procedure for RAPID 39 with TA 4 units",
        ),
        (3.0, "UE 302a: dlsch_rounds 255111/5270/176, dlsch_errors 0"),
    ]
    (tmp_path / "logs").mkdir()
    with (tmp_path / "logs" / "loki.jsonl").open("w") as fp:
        for t, line in lines:
            fp.write(json.dumps({"timestamp_ns": str(int(t * 1e9)), "labels": {"app": "oai-gnb"}, "line": line}) + "\n")
    stats = interference.gnb_ul_stats(tmp_path)
    assert stats["ulsch"] == [
        {"t": 1.0, "rnti": "302a", "bler": 0.10058, "mcs": 19, "nprb": 133, "snr": 29.7, "rssi": -29.3, "dtx": 170}
    ]
    assert [(r["rnti"], r["ph"], r["pcmax"], r["in_sync"]) for r in stats["ph"]] == [
        ("302a", 40, 21, True),
        ("c9d4", 21, 21, True),
    ]
    assert [(e["kind"], e["rnti"]) for e in stats["events"]] == [("ul_failure", "302a"), ("random_access", "5e33")]
    assert interference.gnb_ul_stats(tmp_path / "missing") == {"ulsch": [], "ph": [], "events": []}


def test_run_settings(tmp_path):
    """The settings of a run come from its files, whatever the notebook ran since."""
    scenario = [
        {"name": "qhat01_uplink", "client": "qhat01", "direction": "uplink", "duration": 160},
        {"name": "qhat01_downlink", "client": "qhat01", "direction": "downlink", "duration": 160},
    ]
    (tmp_path / "scenario.json").write_text(json.dumps(scenario))
    settings = {"interference": True, "waveform": "gaussian", "emission_bands_hz": [[3416.64e6, 3447.36e6]]}
    (tmp_path / "interference.json").write_text(json.dumps(settings | {"command": "uhd_siggen ..."}))
    got = interference.run_settings(tmp_path)
    assert got["DIRECTIONS"] == ["uplink", "downlink"] and got["CLIENT"] == "qhat01"
    assert got["EMISSION_BANDS"] == [(3416.64e6, 3447.36e6)]
    assert "command" not in got["INTERFERENCE_SETTINGS"]
    assert "windows" not in got and "spectra" not in got  # files the run does not have


# A fake N3xx for n3xx_select_script: two rootfs trees (p2 = 4.7.0.0, p3 = 4.11.0.0), the running partition (kernel
# root=) and the U-Boot boot partition kept apart, the device commands as scripts and an ssh that runs the remote
# command locally on these trees; a reboot boots the U-Boot partition and drops the ssh session (exit 255).
FAKE_SSH = r"""#!/bin/bash
T=@T@
while [[ $1 == -o ]]; do shift 2; done
shift
[ "$(cat $T/down)" -gt 0 ] && { echo $(($(cat $T/down) - 1)) > $T/down; echo "No route to host" >&2; exit 255; }
c="$*"
pat='$1/$f'; rep='${1:-'"$T/p$(cat $T/running)"'}/$f'
c=${c//"$pat"/$rep}
c=${c//\/mnt\/other/$T/mnt}
echo "root=/dev/mmcblk0p$(cat $T/running) rw rootwait" > $T/cmdline
c=${c//\/proc\/cmdline/$T/cmdline}
rm -f $T/dropped
PATH=$T/dev:$PATH sh -c "$c"; rc=$?
/bin/sleep 0.3
[ -f $T/dropped ] && exit 255
exit $rc
"""
FAKE_DEVICE = {
    "fw_printenv": 'echo "mender_boot_part=$(cat @T@/env)"',
    "fw_setenv": '[ "$1" = mender_boot_part ] && echo "$2" > @T@/env; true',
    "mount": "n=${3#/dev/mmcblk0p}; rm -rf @T@/mnt; cp -r @T@/p$n @T@/mnt",
    "umount": "true",
    "reboot": "cp @T@/env @T@/running; touch @T@/dropped",
    "journalctl": 'echo "RPC server ready!"',
    "sleep": "true",
}


@pytest.fixture
def fake_n3xx(tmp_path, monkeypatch):
    for part, python, version in ((2, "python3.10", "4.7.0.0"), (3, "python3.12", "4.11.0.0")):
        mpm = tmp_path / f"p{part}/usr/lib/{python}/site-packages/usrp_mpm/periph_manager"
        mpm.mkdir(parents=True)
        (mpm / "__init__.py").write_text(f'# MPM\n__version__ = "{version}"\n')
    for name, value in {"running": "2", "env": "2", "down": "0"}.items():
        (tmp_path / name).write_text(value)
    for directory, scripts in (("bin", {"ssh": FAKE_SSH}), ("dev", FAKE_DEVICE)):
        (tmp_path / directory).mkdir()
        for name, body in scripts.items():
            script = tmp_path / directory / name
            text = body if body.startswith("#!") else f"#!/bin/sh\n{body}\n"
            script.write_text(text.replace("@T@", str(tmp_path)))
            script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{tmp_path / 'dev'}:/usr/bin:/bin")
    return tmp_path


def select(fake, version, reboot=True):
    result = subprocess.run(
        ["/bin/sh", "-c", interference.n3xx_select_script("192.168.3.152", version, reboot=reboot)],
        capture_output=True,
        text=True,
        check=False,
    )
    state = {name: (fake / name).read_text().strip() for name in ("running", "env")}
    return result.returncode, result.stdout, state


def test_n3xx_select_script(fake_n3xx):
    assert select(fake_n3xx, "4.7.0.0") == (0, "running 4.7.0.0 on p2\n", {"running": "2", "env": "2"})
    code, out, state = select(fake_n3xx, "4.11.0.0")  # switch, reboot dropping the ssh session
    assert (code, state) == (0, {"running": "3", "env": "3"})
    assert out.splitlines() == ["switching p2 -> p3", "running 4.11.0.0 on p3"]
    # cleanup: default for the next power on, no reboot; selected again in the same session
    assert select(fake_n3xx, "4.7.0.0", reboot=False) == (0, "next boot: p2 (4.7.0.0)\n", {"running": "3", "env": "2"})
    assert select(fake_n3xx, "4.11.0.0") == (0, "running 4.11.0.0 on p3\n", {"running": "3", "env": "3"})
    code, out, state = select(fake_n3xx, "4.9.0.0")
    assert (code, state) == (1, {"running": "3", "env": "3"})
    assert "4.9.0.0 on neither partition (p3: 4.11.0.0, p2: 4.7.0.0)" in out


def test_n3xx_select_script_waits_for_a_booting_device(fake_n3xx):
    (fake_n3xx / "down").write_text("3")
    code, out, state = select(fake_n3xx, "4.11.0.0")
    assert (code, state) == (0, {"running": "3", "env": "3"})
    assert out.splitlines()[-1] == "running 4.11.0.0 on p3"


def test_select_n3xx_uhd(monkeypatch):
    calls = []

    async def fake_run(args, timeout):
        calls.append(args)
        return output

    monkeypatch.setattr(interference, "_run", fake_run)
    output = "running 4.7.0.0 on p2\n"
    assert asyncio.run(interference.select_n3xx_uhd(["ssh", "noise"], "n320")) == output
    assert calls[0][:2] == ["ssh", "noise"]
    assert "D=192.168.3.152; V=4.7.0.0" in calls[0][2]
    output = "next boot: p2 (4.7.0.0)\n"
    with pytest.raises(RuntimeError, match="n300 does not run UHD 4.11.0.0"):
        asyncio.run(interference.select_n3xx_uhd(["ssh", "noise"], "n300", "4.11.0.0"))
    with pytest.raises(ValueError, match="usrp must be one of"):
        asyncio.run(interference.select_n3xx_uhd(["ssh", "noise"], "b210"))


def test_n3xx_uhd_for_oai():
    assert interference.n3xx_uhd_for_oai("2026.w49") == "4.11.0.0"
    assert interference.n3xx_uhd_for_oai("2027.w01") == "4.11.0.0"
    assert interference.n3xx_uhd_for_oai("2026.w48") == "4.7.0.0"
    assert interference.n3xx_uhd_for_oai("2025.w52") == "4.7.0.0"
    with pytest.raises(ValueError, match="YYYY.wNN"):
        interference.n3xx_uhd_for_oai("develop")
