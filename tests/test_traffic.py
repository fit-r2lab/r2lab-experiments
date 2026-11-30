"""iperf_client: NADOR's client unchanged within the deadline, iperf3 interrupted on the UE past it."""

import asyncio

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
