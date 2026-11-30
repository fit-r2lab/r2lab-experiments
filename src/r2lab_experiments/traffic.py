"""
iperf3 tests with a deadline.

NADOR's ``Iperf.client`` waits for iperf3 to exit. When the UE loses its PDU session during a test (radio link
failure, release by the gNB), the iperf3 client keeps waiting on its control connection for the server results
(``--get-server-output``): TCP retransmits with exponential backoff and the test never ends. ``iperf_client`` runs
NADOR's client unchanged and, past ``duration + margin`` seconds, interrupts iperf3 on the UE: iperf3 then writes
its report with the intervals measured so far, and NADOR returns it as usual.
"""

import asyncio
from contextlib import suppress
from typing import Any, Literal

# Margin past the test duration: connection setup (--connect-timeout 10 s) and result exchange.
IPERF_MARGIN_S = 60
# Wait for iperf3 to write its report after SIGINT, before SIGKILL.
IPERF_INTERRUPT_S = 20


def _report_pattern(port: int) -> str:
    # NADOR 1.1.1 passes --logfile /tmp/nador-iperf-<port>.json: unique to the test running on that port
    return f"nador-iperf-{port}\\.json"


async def _signal(iperf: Any, client: str, signal: str, port: int) -> None:
    # Iperf._run (NADOR 1.1.1) runs an argument list on the UE, over SSH or in its container
    with suppress(RuntimeError):  # pkill exits 1 when iperf3 has already exited
        await iperf._run(["pkill", f"-{signal}", "-f", _report_pattern(port)], [client])


async def iperf_client(
    iperf: Any,
    client: str,
    direction: Literal["uplink", "downlink"],
    duration: int,
    port: int,
    *,
    margin: float = IPERF_MARGIN_S,
) -> dict[str, Any]:
    """``iperf.client`` that returns at most ``margin`` seconds after the end of the test.

    A test interrupted at the deadline returns iperf3's report (intervals up to the interruption) with an ``error``
    key and ``deadline_s``, the deadline that was reached.
    """
    deadline = duration + margin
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
