"""iperf_client: NADOR's client unchanged within the deadline, iperf3 interrupted on the UE past it."""

import asyncio
import json

from r2lab_experiments import traffic
from r2lab_experiments.traffic import iperf_client


class FakeIperf:
    """Iperf of NADOR 1.1.1: client() returns once iperf3 exits on the UE; _run() runs a command there."""

    def __init__(self, seconds: float, *, ignores_int: bool = False, answers: bool = True):
        self.seconds, self.ignores_int, self.answers = seconds, ignores_int, answers
        self.commands: list[list[str]] = []
        self.exited = asyncio.Event()

    async def _run(self, command, clients):
        self.commands.append(command)
        if not self.answers:
            await asyncio.Event().wait()
        if command[1] == "-KILL" or (command[1] == "-INT" and not self.ignores_int):
            self.exited.set()
        return {clients[0]: ""}

    async def client(self, client, direction, duration, port):
        try:
            await asyncio.wait_for(self.exited.wait(), self.seconds)
        except TimeoutError:
            return {"intervals": [1] * duration}
        return {"intervals": [1] * 2, "error": "interrupt - the client has terminated"}


def run(iperf, **kwargs):
    return asyncio.run(iperf_client(iperf, "qhat01", "uplink", 1, 5202, **kwargs))


def test_ends_in_time():
    iperf = FakeIperf(0.05)
    assert run(iperf, margin=1) == {"intervals": [1]}
    assert iperf.commands == []


def test_interrupted_past_the_deadline():
    iperf = FakeIperf(3600)
    report = run(iperf, margin=0.1)
    assert iperf.commands == [["pkill", "-INT", "-f", r"nador-iperf-5202\.json"]]
    assert report["intervals"] == [1, 1]
    assert report["deadline_s"] == 1.1
    assert report["error"].startswith("iperf3 still running 1.1 s after its start, interrupted (interrupt")


def test_killed_when_sigint_is_not_enough(monkeypatch):
    monkeypatch.setattr(traffic, "IPERF_INTERRUPT_S", 0.1)
    iperf = FakeIperf(3600, ignores_int=True)
    report = run(iperf, margin=0.1)
    assert [command[1] for command in iperf.commands] == ["-INT", "-KILL"]
    assert "error" in report


def test_ue_no_longer_answers(monkeypatch):
    monkeypatch.setattr(traffic, "IPERF_INTERRUPT_S", 0.1)
    monkeypatch.setattr(traffic, "_signal", lambda *args: asyncio.sleep(0))
    iperf = FakeIperf(3600)
    report = run(iperf, margin=0.1)
    assert report == {"error": "iperf3 still running 1.1 s after its start, interrupted", "deadline_s": 1.1}


class FakeUeIperf:
    """Iperf of NADOR 1.1.1 seen from iperf_client with omit or UDP: only _run is used, on the UE."""

    server_ip, interface, ue_ips = "10.0.0.1", "wwan0", {"qhat01": "11.1.1.3"}

    def __init__(self, report: str = '{"end": {}}'):
        self.report = report
        self.commands: list[list[str]] = []

    async def _run(self, command, clients):
        self.commands.append(command)
        return {clients[0]: self.report if command[0] == "cat" else ""}

    async def client(self, *args):
        raise AssertionError("NADOR's client is not used with omit or UDP")


def test_iperf3_command_as_nador_plus_omit_and_udp():
    iperf = FakeUeIperf()
    assert traffic.iperf3_command(iperf, "qhat01", "uplink", 30, 5202) == [
        *("iperf3", "-c", "10.0.0.1", "-B", "11.1.1.3", "--bind-dev", "wwan0"),
        *("-p", "5202", "-t", "30", "--connect-timeout", "10000"),
        *("-J", "--get-server-output", "--logfile", traffic._report_path(5202)),
    ]
    command = traffic.iperf3_command(iperf, "qhat01", "downlink", 30, 5202, omit=3, udp_bitrate="200M")
    assert command[13:21] == ["--omit", "3", "-u", "-b", "200M", "-l", "1372", "-J"]
    assert command[-1] == "-R"


def test_omit_and_udp_run_the_command_on_the_ue():
    iperf = FakeUeIperf('{"end": {"sum": {"lost_packets": 2}}}')
    report = asyncio.run(iperf_client(iperf, "qhat01", "downlink", 1, 5203, omit=2, udp_bitrate="10M"))
    assert report == {"end": {"sum": {"lost_packets": 2}}}
    assert iperf.commands[0] == ["rm", "-f", traffic._report_path(5203)]
    assert iperf.commands[1][:2] == ["iperf3", "-c"] and "--omit" in iperf.commands[1]
    assert iperf.commands[2] == ["cat", traffic._report_path(5203)]


def test_no_report_left_by_iperf3():
    iperf = FakeUeIperf("not json")
    report = asyncio.run(iperf_client(iperf, "qhat01", "uplink", 1, 5204, omit=1))
    assert report["error"].startswith("iperf3 left no report")


def test_omit_extends_the_deadline(monkeypatch):
    monkeypatch.setattr(traffic, "IPERF_INTERRUPT_S", 0.1)

    class Slow(FakeUeIperf):
        async def _run(self, command, clients):
            if command[0] == "iperf3":
                await asyncio.sleep(3600)
            return await super()._run(command, clients)

    report = asyncio.run(iperf_client(Slow(), "qhat01", "uplink", 1, 5202, margin=0.1, omit=2))
    assert report["deadline_s"] == 3.1


UDP_REPORT = {
    "start": {"test_start": {"protocol": "UDP", "target_bitrate": 200000000}},
    "end": {
        "sum": {"bits_per_second": 1, "lost_packets": 0, "packets": 1, "jitter_ms": 0},
        "sum_received": {"bits_per_second": 199.5e6, "lost_packets": 40, "packets": 4000, "jitter_ms": 0.07},
    },
}


def test_udp_received_reads_the_receiver_side():
    assert traffic.udp_received(UDP_REPORT) == {"mbps": 199.5, "lost": 40, "packets": 4000, "jitter_ms": 0.07}
    old = {"end": {"sum": UDP_REPORT["end"]["sum_received"]}}  # iperf3 without sum_received
    assert traffic.udp_received(old)["lost"] == 40
    assert traffic.udp_received({"end": {"sum_received": {"bits_per_second": 1}}}) is None  # TCP
    assert traffic.udp_received({"error": "x"}) is None


def test_udp_summary(tmp_path):
    (tmp_path / "ue1_downlink_udp.json").write_text(json.dumps(UDP_REPORT))
    (tmp_path / "ue1_downlink.json").write_text(json.dumps({"start": {"test_start": {"protocol": "TCP"}}}))
    (tmp_path / "scenario.json").write_text("[]")
    # other files of a run: a "start" that is a time, a test_start that is not a dict
    (tmp_path / "timeline_summary.json").write_text(json.dumps({"start": 1797261963.2, "end": 1797262040.9}))
    (tmp_path / "odd.json").write_text(json.dumps({"start": {"test_start": 3}}))
    assert traffic.udp_summary(tmp_path) == (
        "ue1_downlink_udp  target 200 Mbps  received   199.5 Mbps  lost 40/4000 (1.00 %)  jitter 0.07 ms"
    )
    assert traffic.udp_summary(tmp_path / "missing").startswith("No UDP iperf report")


def test_iperf_serve_without_idle_timeout(monkeypatch):
    """The iperf3 of Ubuntu 22.04 has no --idle-timeout (2026-12-21, pc01): the server is started without it."""
    import ifran.utils.ansible

    commands = []

    async def run_ansible_command(command, **kwargs):
        commands.append((command, kwargs.get("retries")))
        if command[0] == "pkill":
            raise RuntimeError("Ansible playbook failed after 1 attempts")  # no server left on the port
        return ""

    class FakeIperf:
        server, server_ip, _inventory, _runner = "pc01", "192.168.3.91", "pc01 ansible_host=pc01", "runner"
        served = []

        async def serve(self, port):
            self.served.append(port)

    monkeypatch.setattr(ifran.utils.ansible, "run_ansible_command", run_ansible_command)
    iperf = FakeIperf()
    asyncio.run(traffic.iperf_serve(iperf, 5202))
    assert iperf.served == [5202] and commands == []  # NADOR's server, unchanged
    asyncio.run(traffic.iperf_serve(iperf, 5203, idle_timeout=False))
    assert commands == [
        (["pkill", "-f", "iperf3 -s .*-p 5203 "], 1),
        (["iperf3", "-s", "-D", "-1", "-B", "192.168.3.91", "-p", "5203", "-J"], None),
    ]
