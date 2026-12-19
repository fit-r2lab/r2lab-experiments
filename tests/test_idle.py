import asyncio

import pytest

from r2lab_experiments import idle


class FakeProcess:
    def __init__(self):
        self.returncode = None

    async def wait(self):
        self.returncode = 0
        return 0

    def kill(self):
        self.returncode = -9


def fake(monkeypatch, count="4"):
    calls = []
    monkeypatch.setattr(idle, "node_ssh_command", lambda manager, node: ["ssh", node])

    async def run(args, timeout):
        calls.append(tuple(args))
        command = args[-1]
        if command.startswith("ps "):
            return f"{count}\n"
        return "4\n" if command == "nproc" else ""

    async def spawn(*args, **kwargs):
        calls.append(("spawn", *args))
        return FakeProcess()

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(idle, "_run", run)
    monkeypatch.setattr(idle.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(idle.asyncio, "sleep", no_sleep)
    return calls


def test_keep_awake_command():
    command = idle.keep_awake_command(140)
    assert "timeout 140 taskset -c $cpu chrt -i 0 sh -c 'while :; do :; done # r2lab-keep-awake' &" in command
    assert command.endswith("; wait")


def test_keep_awake_starts_checks_and_stops(monkeypatch):
    calls = fake(monkeypatch)

    async def test():
        async with idle.keep_awake(None, ["node10"], 140):
            calls.append("inside")

    asyncio.run(test())
    assert calls[0] == ("spawn", "ssh", "node10", idle.keep_awake_command(140))
    assert calls.index("inside") > 1
    assert calls[-1] == ("ssh", "node10", f"pkill -f '{idle.LOOP_PATTERN}' || true")


def test_keep_awake_stops_the_loops_when_some_are_missing(monkeypatch):
    calls = fake(monkeypatch, count="1")

    async def test():
        async with idle.keep_awake(None, ["node2"], 140):
            pass

    with pytest.raises(RuntimeError, match="node2: 1 busy loop"):
        asyncio.run(test())
    assert calls[-1] == ("ssh", "node2", f"pkill -f '{idle.LOOP_PATTERN}' || true")


def test_keep_awake_without_nodes(monkeypatch):
    calls = fake(monkeypatch)

    async def test():
        async with idle.keep_awake(None, [], 140):
            pass

    asyncio.run(test())
    assert calls == []


def test_report_values():
    report = {"end": {"sum_received": {"bits_per_second": 287.4e6}, "sum_sent": {"retransmits": 12}}}
    assert idle.received_mbps(report) == pytest.approx(287.4)
    assert idle.retransmits(report) == 12
    assert idle.received_mbps({"error": "x"}) is None


def test_loop_pattern_matches_the_loops_only():
    import re

    assert re.search(idle.LOOP_PATTERN, f"sh -c {idle.LOOP}")
    assert not re.search(idle.LOOP_PATTERN, f"bash -c pkill -f '{idle.LOOP_PATTERN}' || true")


SNMP = """Ip: Forwarding DefaultTTL InReceives InDiscards ReasmFails
Ip: 1 64 1000 2 3
Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors
Udp: 500 0 7 400 7
"""


def test_parse_snmp_and_drops():
    counters = idle.parse_snmp("du01:\n" + SNMP)
    assert counters["Udp.RcvbufErrors"] == 7 and counters["Ip.ReasmFails"] == 3
    after = {**counters, "Udp.RcvbufErrors": 50, "Udp.InErrors": 50}
    assert idle.drops(counters, after) == {"Udp.InErrors": 43, "Udp.RcvbufErrors": 43}
    assert idle.drops(counters, counters) == {}


def test_component_snmp_per_container():
    class Manager:
        async def run_command(self, command, components, flatten, quiet):
            assert command == ["cat", "/proc/net/snmp"] and not flatten
            return {"cuup": SNMP, "du01": {"gnb": SNMP, "metrics-parser": SNMP}}

    counters = asyncio.run(idle.component_snmp(Manager(), ["cuup", "du01"]))
    assert counters["cuup"]["Udp.InDatagrams"] == 500 and counters["du01"]["Ip.InDiscards"] == 2


def test_rlc_rejected():
    log = "[RLC]   12 SDU rejected, SDU buffer full\n[MAC] x\n[RLC]   3 SDU rejected, SDU buffer full\n"
    assert idle.rlc_rejected(log) == 15
    assert idle.rlc_rejected("") == 0
