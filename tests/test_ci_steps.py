import asyncio
import io
import json

import pytest

from r2lab_experiments import ci_steps

# The run of 2026-12-28 with 2026.w52: qhat02 does not attach (output of Ansible, shortened)
UE_ERROR = (
    "Ansible role failed after 5 attempts. Last error:\n"
    'fatal: [localhost]: FAILED! => {"json": {"error": "stdout=\\"--attach-packet-service\\\\n\\" '
    'stderr=\'error: operation failed: Transaction timed out\\\\n\' code=1 cmd=\'sh\'"}, "msg": "Status code was 422"}'
)
UE_ERROR_QUOTED = (
    'fatal: [localhost]: FAILED! => {"json": {"error": "stdout=\\"x\\" stderr=\\"error: operation failed: Transaction '
    'timed out\\\\nerror: couldn\'t close device\\\\n\\" code=1 cmd=\'sh\'"}, "msg": "Status code was 422"}'
)
RU_ERROR = (
    "Ansible playbook failed after 1 attempts. Last error:\nTask: Unknown task\n"
    'fatal: [benetel2]: UNREACHABLE! => {"changed": false, "msg": "Failed to connect to the host via ssh"}\n'
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (UE_ERROR, "error: operation failed: Transaction timed out"),
        (UE_ERROR_QUOTED, "error: operation failed: Transaction timed out"),
        (RU_ERROR, "benetel2: Failed to connect to the host via ssh"),
        ("\n\x1b[31mhandover scenario failed\x1b[0m\nmore", "handover scenario failed"),
    ],
)
def test_short_error(text, expected):
    assert ci_steps.short_error(text) == expected


def test_step_records_the_failure_and_goes_on(capsys):
    failures = {}
    with ci_steps.step("connection of qhat02", failures):
        raise RuntimeError("UE 'qhat02' connect action failed.") from RuntimeError(UE_ERROR)
    with ci_steps.step("iperf", failures):
        pass
    assert failures == {"connection of qhat02": "error: operation failed: Transaction timed out"}
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith(ci_steps.STEP_MARK)]
    assert lines == [
        ">>> connection of qhat02",
        ">>> connection of qhat02: FAILED: error: operation failed: Transaction timed out",
        ">>> iperf",
        ">>> iperf: ok (0 s)",
    ]


def test_save_logs(tmp_path, capsys):
    class Manager:
        async def get_logs(self, components, flatten, quiet, retries):
            assert not flatten and quiet and retries == 1
            if components == ["du02"]:
                raise RuntimeError("not installed")
            return {components[0]: {"nf": "a\nb", "metrics": "c"}}

    asyncio.run(ci_steps.save_logs(Manager(), ["du01", "du02"], "handover", tmp_path / "logs"))
    files = {path.name: path.read_text() for path in (tmp_path / "logs").iterdir()}
    assert files == {"handover-du01-nf.log": "a\nb\n", "handover-du01-metrics.log": "c\n"}
    assert "no log of du02: not installed" in capsys.readouterr().out


def _notebook(directory, error=None):
    outputs = [{"output_type": "stream", "name": "stdout", "text": ["first\n", "last\n"]}]
    if error:
        outputs.append({"output_type": "error", "ename": "RuntimeError", "evalue": error, "traceback": []})
    run = {"duration": 12.4, "status": "failed" if error else "completed"}
    cells = [
        {"cell_type": "markdown", "metadata": {}, "source": ["## 2. Setup\n", "\n", "text"]},
        {
            "cell_type": "code",
            "metadata": {"papermill": run},
            "source": ["import asyncio\n", "\n", "# comment\n", "await setup()"],
            "outputs": outputs,
        },
        {"cell_type": "code", "metadata": {"papermill": {"status": "pending"}}, "source": ["x"], "outputs": []},
    ]
    path = directory / "ci-oai-2026.w52.ipynb"
    path.write_text(json.dumps({"cells": cells}))
    return path


def test_progress(tmp_path, monkeypatch, capsys):
    text = "Executing Cell 1---\nExecuting Cell 2---\nansible output\n>>> iperf: ok (3 s)\nEnding Cell 2---\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    ci_steps.main(["progress", str(_notebook(tmp_path)), str(tmp_path / "ci-output.log")])
    assert [line[9:] for line in capsys.readouterr().out.splitlines()] == [
        "[2/3] 2. Setup | await setup()",
        "    >>> iperf: ok (3 s)",
    ]
    assert (tmp_path / "ci-output.log").read_text() == text


def test_report_of_a_setup_failure(tmp_path, monkeypatch, capsys):
    _notebook(tmp_path, error=RU_ERROR)
    (tmp_path / ci_steps.STATUS_FILE).write_text('{"status": "reserved"}')
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    ci_steps.main(["report", str(tmp_path)])
    assert capsys.readouterr().out == "::error::2. Setup: benetel2: Failed to connect to the host via ssh\n"
    page = (tmp_path / "summary.md").read_text()
    assert "| 2. Setup | `await setup()` | 12 s | **failed** |" in page
    assert "| 2. Setup | `x` |  | not run |" in page
    assert "first\nlast" in page


def test_report_of_failed_steps(tmp_path, capsys):
    _notebook(tmp_path)
    (tmp_path / ci_steps.STATUS_FILE).write_text('{"status": "failed", "failures": {"connection of qhat02": "100%"}}')
    page = ci_steps.report(tmp_path)
    assert capsys.readouterr().out == "::error::connection of qhat02: 100%25\n"
    assert page.startswith("### CI test: failed\n\n- connection of qhat02: 100%\n")


def test_report_shows_the_throughput(tmp_path):
    (tmp_path / ci_steps.STATUS_FILE).write_text('{"status": "passed", "iperf_mbps": {"qhat01 uplink": 30.2}}')
    assert "| iperf | Mbit/s |\n|---|---|\n| qhat01 uplink | 30.2 |\n\n" in ci_steps.report(tmp_path)
