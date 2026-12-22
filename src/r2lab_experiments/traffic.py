"""
iperf3 tests with a deadline, a warm-up left out of the results, and UDP.

NADOR's ``Iperf.client`` waits for iperf3 to exit. When the UE loses its PDU session during a test (radio link
failure, release by the gNB), the iperf3 client keeps waiting on its control connection for the server results
(``--get-server-output``): TCP retransmits with exponential backoff and the test never ends. ``iperf_client`` runs
NADOR's client unchanged and, past ``duration + margin`` seconds, interrupts iperf3 on the UE: iperf3 then writes
its report with the intervals measured so far, and NADOR returns it as usual.

With ``omit`` or ``udp_bitrate``, ``iperf_client`` runs the command of NADOR's client with iperf3 options that NADOR
does not pass: ``--omit`` leaves out the first seconds of the test (the link adaptation of the gNB starts from a low
MCS after a pause: OAI raises it by one step per 100 ms at most), ``-u -b`` sends UDP at a set bitrate, whose
report counts the lost datagrams (``udp_received``, ``udp_summary``).

``iperf_serve`` starts the server as NADOR's ``Iperf.serve`` does, or, with ``idle_timeout=False``, without its
``--idle-timeout`` option, which the iperf3 of Ubuntu 22.04 rejects (2026-12-21, on pc01: "unrecognized option
'--idle-timeout'"). Such a server waits for its client without limit: a server left on the port by a test whose
client never connected is stopped first.
"""

import asyncio
import json
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

# Margin past the test duration: connection setup (--connect-timeout 10 s) and result exchange.
IPERF_MARGIN_S = 60
# Wait for iperf3 to write its report after SIGINT, before SIGKILL.
IPERF_INTERRUPT_S = 20
# UDP datagram payload: IP packets of 1400 bytes, the MTU of wwan0 on the qhats, so that nothing is fragmented
UDP_LENGTH = 1372


def _report_pattern(port: int) -> str:
    # NADOR 1.1.1 passes --logfile /tmp/nador-iperf-<port>.json: unique to the test running on that port
    return f"nador-iperf-{port}\\.json"


def _report_path(port: int) -> str:
    return f"/tmp/nador-iperf-{port}.json"  # noqa: S108 - on the UE, as NADOR 1.1.1 names it


def iperf3_command(
    iperf: Any,
    client: str,
    direction: Literal["uplink", "downlink"],
    duration: int,
    port: int,
    *,
    omit: int = 0,
    udp_bitrate: str | None = None,
    udp_length: int = UDP_LENGTH,
) -> list[str]:
    """iperf3 command of NADOR 1.1.1's ``Iperf.client`` on the UE, plus ``--omit`` and UDP (``-u -b -l``)."""
    if direction not in ("uplink", "downlink"):
        raise ValueError("direction must be 'uplink' or 'downlink'")
    return [
        *("iperf3", "-c", iperf.server_ip, "-B", iperf.ue_ips[client], "--bind-dev", iperf.interface),
        *("-p", str(port), "-t", str(duration), "--connect-timeout", "10000"),
        *(("--omit", str(omit)) if omit else ()),
        *(("-u", "-b", udp_bitrate, "-l", str(udp_length)) if udp_bitrate else ()),
        *("-J", "--get-server-output", "--logfile", _report_path(port)),
        *(["-R"] if direction == "downlink" else []),
    ]


async def _client(iperf: Any, client: str, port: int, command: list[str]) -> dict[str, Any]:
    # as NADOR 1.1.1's Iperf.client: the report goes to a file, read back whether iperf3 failed or not
    await iperf._run(["rm", "-f", _report_path(port)], [client])
    with suppress(RuntimeError):  # a failed test: its report says why
        await iperf._run(command, [client])
    try:
        return json.loads((await iperf._run(["cat", _report_path(port)], [client]))[client])
    except (RuntimeError, json.JSONDecodeError) as exc:
        return {"error": f"iperf3 left no report: {exc}"}


async def _signal(iperf: Any, client: str, signal: str, port: int) -> None:
    # Iperf._run (NADOR 1.1.1) runs an argument list on the UE, over SSH or in its container
    with suppress(RuntimeError):  # pkill exits 1 when iperf3 has already exited
        await iperf._run(["pkill", f"-{signal}", "-f", _report_pattern(port)], [client])


async def iperf_serve(iperf: Any, port: int, *, idle_timeout: bool = True) -> None:
    """``iperf.serve(port)``; with ``idle_timeout=False``, the same one-shot server without ``--idle-timeout``."""
    if idle_timeout:
        await iperf.serve(port)
        return
    from ifran.utils.ansible import run_ansible_command

    args = {"hosts": iperf.server, "inventory": iperf._inventory, "runner_path": iperf._runner, "quiet": True}
    # pkill exits 1 when no server is left on the port: not an error, and not worth the retries
    with suppress(RuntimeError):
        await run_ansible_command(command=["pkill", "-f", f"iperf3 -s .*-p {port} "], retries=1, **args)
    await run_ansible_command(
        command=["iperf3", "-s", "-D", "-1", "-B", iperf.server_ip, "-p", str(port), "-J"], **args
    )


async def iperf_client(
    iperf: Any,
    client: str,
    direction: Literal["uplink", "downlink"],
    duration: int,
    port: int,
    *,
    margin: float = IPERF_MARGIN_S,
    omit: int = 0,
    udp_bitrate: str | None = None,
    udp_length: int = UDP_LENGTH,
) -> dict[str, Any]:
    """``iperf.client`` that returns at most ``margin`` seconds after the end of the test.

    ``omit``: seconds run before the ``duration`` measured, left out of the report's results. ``udp_bitrate``: UDP
    at that bitrate (iperf3 ``-b``, such as ``"200M"``) instead of TCP, datagrams of ``udp_length`` bytes.

    A test interrupted at the deadline returns iperf3's report (intervals up to the interruption) with an ``error``
    key and ``deadline_s``, the deadline that was reached.
    """
    deadline = duration + omit + margin
    if omit or udp_bitrate:
        command = iperf3_command(
            iperf, client, direction, duration, port, omit=omit, udp_bitrate=udp_bitrate, udp_length=udp_length
        )
        transfer = asyncio.ensure_future(_client(iperf, client, port, command))
    else:
        transfer = asyncio.ensure_future(iperf.client(client, direction, duration, port))
    done, _ = await asyncio.wait({transfer}, timeout=deadline)
    if done:
        return transfer.result()
    await _signal(iperf, client, "INT", port)
    done, _ = await asyncio.wait({transfer}, timeout=IPERF_INTERRUPT_S)
    if not done:
        await _signal(iperf, client, "KILL", port)
        done, _ = await asyncio.wait({transfer}, timeout=IPERF_INTERRUPT_S)
    if not done:  # the UE no longer answers either: no report to read
        transfer.cancel()
        report = {}
    else:
        report = transfer.result()
    reason = f"iperf3 still running {deadline:g} s after its start, interrupted"
    report["error"] = f"{reason} ({report['error']})" if report.get("error") else reason
    report["deadline_s"] = deadline
    return report


def udp_received(report: dict[str, Any]) -> dict[str, float] | None:
    """Receiver side of a UDP iperf3 report: Mbit/s, lost and expected datagrams, jitter (ms); None without it."""
    end = report.get("end", {})
    side = end.get("sum_received") or end.get("sum")
    if not side or "lost_packets" not in side:
        return None
    return {
        "mbps": side["bits_per_second"] / 1e6,
        "lost": side["lost_packets"],
        "packets": side["packets"],
        "jitter_ms": side["jitter_ms"],
    }


def udp_summary(output_directory: Path) -> str:
    """One line per UDP iperf3 report of a run: target bitrate, received throughput, lost datagrams, jitter."""
    lines = []
    for path in sorted(Path(output_directory).glob("*.json")):
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        # other JSON files of the run (choices, timeline, metadata...) are skipped, whatever their structure
        start = report.get("start") if isinstance(report, dict) else None
        test_start = start.get("test_start") if isinstance(start, dict) else None
        if not isinstance(test_start, dict) or test_start.get("protocol") != "UDP":
            continue
        received = udp_received(report)
        target = test_start.get("target_bitrate", 0) / 1e6
        if received is None:
            lines.append(f"{path.stem}  target {target:.0f} Mbps  no result ({report.get('error', 'no receiver')})")
            continue
        lost = 100 * received["lost"] / max(received["packets"], 1)
        lines.append(
            f"{path.stem}  target {target:.0f} Mbps  received {received['mbps']:7.1f} Mbps  "
            f"lost {received['lost']}/{received['packets']} ({lost:.2f} %)  jitter {received['jitter_ms']:.2f} ms"
        )
    return "\n".join(lines) or f"No UDP iperf report in {output_directory}"
