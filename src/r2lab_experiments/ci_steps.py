"""
Steps, logs and report of the CI test of a duranta-images build (notebooks/ci-oai).

In the notebook, ``step`` runs one step of a scenario: a failure is recorded and the test goes on, so that one UE that
does not connect hides neither the other results nor the errors to look at, reported at the end. ``save_logs`` writes
the logs of the pods, which are gone after the test, to ``LOGS_DIRECTORY``.

In the CI, ``progress`` follows papermill (``papermill --log-output --no-progress-bar ... 2>&1 | python -m
r2lab_experiments.ci_steps progress <executed notebook> <log file>``): it prints one line per cell and per step, and
writes the whole output to the log file. ``report <notebook directory>`` then prints the failures as errors of the
workflow and writes the summary page of the run (duration and state of each cell, end of the output of a failed cell).
"""

import json
import os
import re
import sys
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from r2lab_experiments.ci import STATUS_FILE

# Start of the lines printed by ``step``, followed by ``progress``
STEP_MARK = ">>> "
# Logs of the pods, next to the notebook: <scenario>-<component>-<container>.log
LOGS_DIRECTORY = "ci-logs"
# Lines of a failed cell shown in the summary page
TAIL_LINES = 60
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def short_error(text: str) -> str:
    """The useful part of an error, on one line: stderr of the UE or message of the failed Ansible task, if any."""
    text = ANSI.sub("", text)
    # Python writes stderr between double quotes, escaped in the JSON of Ansible, when it holds a single quote
    if found := re.findall(r"""stderr=(\\*["'])(.+?)\1 code=""", text):
        return re.split(r"\\+n", found[-1][1])[0]
    if found := re.findall(r'^fatal: \[([^\]]+)\].*?"msg": "(.+?)(?<!\\)"', text, re.MULTILINE):
        return ": ".join(found[-1])[:300]
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:300]


def _error_of(exc: BaseException) -> str:
    # IFRAN wraps the output of Ansible in the cause of its exception ("UE 'qhat02' connect action failed.")
    chain: list[BaseException] = [exc]
    while cause := chain[-1].__cause__:
        chain.append(cause)
    texts = [str(error) for error in chain]
    ansible = next((text for text in texts if "stderr=" in text or "fatal: [" in text), None)
    return short_error(ansible or texts[0]) or type(exc).__name__


@contextmanager
def step(name: str, failures: dict[str, str]) -> Iterator[None]:
    """Run a step of the test: its failure is printed and recorded in ``failures`` (step -> error), not raised."""
    print(f"{STEP_MARK}{name}", flush=True)
    start = time.monotonic()
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - recorded, reported at the end of the test
        failures[name] = _error_of(exc)
        print("".join(traceback.format_exception(exc))[-4000:])
        print(f"{STEP_MARK}{name}: FAILED: {failures[name]}", flush=True)
    else:
        print(f"{STEP_MARK}{name}: ok ({time.monotonic() - start:.0f} s)", flush=True)


def _write_logs(directory: Path, prefix: str, logs: dict[str, str]) -> None:
    directory.mkdir(exist_ok=True)
    for container, text in logs.items():
        path = directory / f"{prefix}-{container}.log"
        path.write_text(f"{text}\n")
        print(f"{path}: {len(str(text).splitlines())} lines")


async def save_logs(manager: Any, components: list[str], scenario: str, directory: Path = Path(LOGS_DIRECTORY)) -> None:
    """Write the logs of each container of the components; logs that cannot be read are not a failure of the test."""
    for component in components:
        try:
            logs = await manager.get_logs(components=[component], flatten=False, quiet=True, retries=1)
            _write_logs(directory, f"{scenario}-{component}", logs[component])
        except Exception as exc:  # noqa: BLE001 - component not deployed, for instance
            print(f"no log of {component}: {_error_of(exc)}")


def _cells(notebook: Path) -> list[tuple[str, str, dict]]:
    """(section, first statement, cell) of each cell of a notebook."""
    section, cells = "", []
    for cell in json.loads(notebook.read_text())["cells"]:
        lines = [line.strip() for line in "".join(cell["source"]).splitlines()]
        if cell["cell_type"] == "markdown" and lines and lines[0].startswith("#"):
            section = lines[0].lstrip("# ")
        code = [line for line in lines if line and not re.match(r"#|import |from .* import|\)$|[A-Za-z_]+,$", line)]
        cells.append((section, (code or lines or [""])[0][:80], cell))
    return cells


def progress(notebook: Path, log: Path) -> None:
    """Copy the output of papermill (stdin) to ``log``, printing only the cells and the steps."""
    cells: list[tuple[str, str, dict]] = []
    with log.open("w") as output:
        for line in sys.stdin:
            output.write(line)
            output.flush()
            now = f"{datetime.now(UTC):%H:%M:%S}"
            if found := re.match(r"Executing Cell (\d+)-", line):
                # the executed notebook, saved before its first cell runs: papermill added the parameters to it
                if not cells and notebook.is_file():
                    cells = _cells(notebook)
                number = int(found[1])
                if number <= len(cells) and cells[number - 1][2]["cell_type"] == "code":
                    section, code, _ = cells[number - 1]
                    print(f"{now} [{number}/{len(cells)}] {section} | {code}", flush=True)
            elif line.startswith(STEP_MARK):
                print(f"{now}     {line.rstrip()}", flush=True)


def _annotation(message: str) -> str:
    return "::error::" + message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def report(directory: Path) -> str:
    """Print the failures of the test as errors of the workflow; returns its summary page (Markdown)."""
    status_file = directory / STATUS_FILE
    status = json.loads(status_file.read_text()) if status_file.is_file() else {}
    errors = [f"{name}: {error}" for name, error in status.get("failures", {}).items()]
    rows, details = [], []
    for notebook in sorted(directory.glob("ci-oai-*.ipynb")):
        for section, code, cell in _cells(notebook):
            if cell["cell_type"] != "code":
                continue
            run = cell["metadata"].get("papermill", {})
            error = next((o for o in cell["outputs"] if o["output_type"] == "error"), None)
            state = "**failed**" if error else {"completed": "ok"}.get(run.get("status"), "not run")
            duration = f"{run['duration']:.0f} s" if run.get("duration") is not None else ""
            rows.append(f"| {section} | `{code.replace('|', '/').replace('`', '')}` | {duration} | {state} |")
            # the last cell only repeats the failed steps
            if error and not errors:
                errors.append(f"{section}: {short_error(error['evalue'])}")
                text = "".join("".join(o["text"]) for o in cell["outputs"] if o["output_type"] == "stream")
                tail = "\n".join(ANSI.sub("", text).splitlines()[-TAIL_LINES:])
                details = ["", f"<details><summary>End of the output: {section}</summary>", "", "~~~", tail, "~~~"]
                details.append("</details>")
    for message in errors:
        print(_annotation(message))
    lines = [f"### CI test: {status.get('status', 'no status')}", "", *(f"- {message}" for message in errors), ""]
    if throughput := status.get("iperf_mbps"):
        lines += ["| iperf | Mbit/s |", "|---|---|", *(f"| {name} | {mbps} |" for name, mbps in throughput.items()), ""]
    lines += ["| Section | Cell | Duration | State |", "|---|---|---|---|", *rows, *details]
    return "\n".join(lines) + "\n"


def main(arguments: list[str]) -> None:
    """Command line of the CI: see the docstring of the module."""
    match arguments:
        case ["progress", notebook, log]:
            progress(Path(notebook), Path(log))
        case ["report", directory]:
            page = report(Path(directory))
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with Path(summary).open("a") as output:
                    output.write(page)
            else:
                print(page)
        case _:
            raise SystemExit(
                "usage: python -m r2lab_experiments.ci_steps progress <notebook> <log> | report <directory>"
            )


if __name__ == "__main__":
    main(sys.argv[1:])
