"""
CPU idle states (C-states) of the nodes that forward the user plane, and a test of their effect on the throughput.

The user plane of a TDD cell (period 2.5 ms) comes in bursts: between two bursts, the CPUs of the UPF, CU-UP or iperf
server nodes can enter a deep idle state, and waking up from it takes up to hundreds of microseconds. The sopnode
servers of the RAN avoid it (``processor.max_cstate=1 idle=poll`` boot parameters, ``performance`` governor), the VMs
do not: their idle vCPU halts, and the host decides of its own idle state.

``keep_awake`` keeps the CPUs of nodes out of their idle states during a test, without changing their configuration:
on each CPU, a busy loop of the SCHED_IDLE class, which only runs when the CPU has nothing else to do (the network
functions keep the CPU whenever they need it). Each loop also stops by itself after ``seconds``. A throughput that
changes with ``keep_awake`` on a node shows that the idle states of that node limit it.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any

from r2lab_experiments.interference import _run, node_ssh_command

# cpuidle driver and states, cpufreq governor of a node (sysfs, readable without privileges)
IDLE_REPORT = r"""
d=/sys/devices/system/cpu
echo "CPUs: $(nproc)"
echo "cpuidle driver: $(cat $d/cpuidle/current_driver 2>/dev/null || echo none)"
echo "cpuidle governor: $(cat $d/cpuidle/current_governor_ro $d/cpuidle/current_governor 2>/dev/null | head -n 1)"
for s in $d/cpu0/cpuidle/state*; do
  [ -d "$s" ] && echo "  state $(cat $s/name): exit latency $(cat $s/latency) us"
done
echo "cpufreq governor: $(cat $d/cpu0/cpufreq/scaling_governor 2>/dev/null || echo none)"
"""

# marker of the busy loops of keep_awake, to count and stop them
LOOP = "while :; do :; done # r2lab-keep-awake"
# pkill pattern of LOOP: [o] keeps it from matching the remote shell that runs pkill (its command line holds the
# pattern), which pkill would kill with the SSH session
LOOP_PATTERN = "while :; do :; d[o]ne # r2lab-keep-awake"


def keep_awake_command(seconds: int) -> str:
    """Remote command of keep_awake: one SCHED_IDLE busy loop per CPU, each stopped after ``seconds``."""
    return (
        f"for cpu in $(seq 0 $(($(nproc) - 1))); do "
        f"timeout {seconds} taskset -c $cpu chrt -i 0 sh -c '{LOOP}' & done; wait"
    )


async def idle_report(manager: Any, node: str) -> str:
    """``cpuidle`` driver, governor and states, and ``cpufreq`` governor of ``node``."""
    return await _run([*node_ssh_command(manager, node), IDLE_REPORT], 60)


@asynccontextmanager
async def keep_awake(manager: Any, nodes: Iterable[str], seconds: int) -> AsyncIterator[None]:
    """Keep the CPUs of ``nodes`` out of their idle states inside the ``async with`` block (``seconds`` at most)."""
    nodes = list(nodes)
    processes = {
        node: await asyncio.create_subprocess_exec(
            *node_ssh_command(manager, node),
            keep_awake_command(seconds),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        for node in nodes
    }
    try:
        await asyncio.sleep(2)
        for node in nodes:
            # the busy loops are the SCHED_IDLE (IDL) processes with the marker
            count = await _run(
                [*node_ssh_command(manager, node), "ps -eo cls=,args= | grep -c '^ *IDL .*r2lab-keep-awake' || true"],
                60,
            )
            cpus = await _run([*node_ssh_command(manager, node), "nproc"], 60)
            if count.split() != cpus.split():
                raise RuntimeError(f"{node}: {count.strip()} busy loop(s) for {cpus.strip()} CPU(s)")
            print(f"{node}: {cpus.strip()} CPUs kept awake")
        yield
    finally:
        for node in nodes:
            await _run([*node_ssh_command(manager, node), f"pkill -f '{LOOP_PATTERN}' || true"], 60)
        for process in processes.values():
            try:
                await asyncio.wait_for(process.wait(), 30)
            except TimeoutError:
                process.kill()
                await process.wait()


def received_mbps(report: dict) -> float | None:
    """Throughput received in an iperf3 TCP report (Mbit/s), None without result."""
    bits = report.get("end", {}).get("sum_received", {}).get("bits_per_second")
    return None if bits is None else bits / 1e6


def retransmits(report: dict) -> int | None:
    """TCP retransmissions of the sender in an iperf3 report."""
    return report.get("end", {}).get("sum_sent", {}).get("retransmits")


# counters of /proc/net/snmp that count packets dropped on reception (in the network namespace that reads them)
DROP_COUNTERS = ("Udp.InErrors", "Udp.RcvbufErrors", "Ip.InDiscards", "Ip.ReasmFails")
# DU log line of an RLC AM entity whose transmission buffer is full (nr_rlc_entity_am.c)
RLC_REJECTED = re.compile(r"(\d+) SDU rejected, SDU buffer full")


def parse_snmp(text: str) -> dict[str, int]:
    """Counters of a /proc/net/snmp text ("Udp:" names line, then "Udp:" values line), as {"Udp.RcvbufErrors": n}."""
    counters: dict[str, int] = {}
    rows = [line.split() for line in text.splitlines()]
    for names, values in zip(rows, rows[1:], strict=False):
        if not names or names[0] != (values[:1] or [None])[0] or not names[0].endswith(":"):
            continue
        if not all(value.lstrip("-").isdigit() for value in values[1:]):
            continue
        for name, value in zip(names[1:], values[1:], strict=False):
            counters[f"{names[0][:-1]}.{name}"] = int(value)
    return counters


def drops(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    """Increase of the DROP_COUNTERS between two parse_snmp results (those that increased)."""
    return {
        name: after[name] - before.get(name, 0) for name in DROP_COUNTERS if after.get(name, 0) > before.get(name, 0)
    }


async def node_snmp(manager: Any, node: str) -> dict[str, int]:
    """/proc/net/snmp counters of a node (host network namespace), over SSH."""
    return parse_snmp(await _run([*node_ssh_command(manager, node), "cat /proc/net/snmp"], 60))


async def component_snmp(manager: Any, components: list[str]) -> dict[str, dict[str, int]]:
    """/proc/net/snmp counters of Helm components (network namespace of their pod), with kubectl exec."""
    outputs = await manager.run_command(
        command=["cat", "/proc/net/snmp"], components=components, flatten=False, quiet=True
    )
    result = {}
    for component in components:
        output = outputs.get(component, "")
        if isinstance(output, dict):  # per container: they share the network namespace of the pod
            output = next(iter(output.values()), "")
        result[component] = parse_snmp(str(output))
    return result


def rlc_rejected(log: str) -> int:
    """SDUs rejected by full RLC transmission buffers in a DU log."""
    return sum(int(number) for number in RLC_REJECTED.findall(log))
