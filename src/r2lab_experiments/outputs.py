"""
Save what a notebook shows into the directory of its run: the text it prints and the matplotlib figures it shows.

``record_outputs(run_directory)`` starts, or goes on with, a recording into ``<run_directory>/notebook``:

- ``outputs.txt``: everything printed from then on (standard output), with a line per executed cell (its number and
  first line of code) and a line per recording session;
- ``figures/<session>-<number>-<title>.png``: each figure shown with ``plt.show()`` (session: UTC time of the call).

The recording follows the kernel, not a cell: it goes on in the cells after the call, until ``record_outputs`` is
called with another run directory or ``stop_outputs`` is called. Calling it again with the same directory changes
nothing, so a cell can call it each time it runs. A reload of this module keeps the recording in place.
"""

import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

_ATTRIBUTE = "r2lab_recorder"  # attribute of the wrapped sys.stdout and plt.show that holds the recorder


class OutputRecorder:
    """Copies the standard output into a file and saves the figures shown, in the current run directory."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream  # standard output of the kernel, still written to
        self.directory: Path | None = None
        self.file: TextIO | None = None
        self.session = ""
        self.figures = 0

    def start(self, run_directory: str | Path) -> Path:
        """Record into ``<run_directory>/notebook``; nothing changes if it already does."""
        directory = Path(run_directory) / "notebook"
        if directory == self.directory and self.file is not None:
            return directory
        if self.file is not None:
            self.file.close()
        (directory / "figures").mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.figures = len(list((directory / "figures").glob("*.png")))  # numbering goes on over the sessions
        self.session = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
        self.file = (directory / "outputs.txt").open("a", encoding="utf-8")
        self.file.write(f"\n===== recording {self.session}\n")
        self.file.flush()
        return directory

    # File-like interface of sys.stdout
    def write(self, text: str) -> int:
        """Write ``text`` to the kernel stream and, when recording, to ``outputs.txt``."""
        if self.file is not None:
            self.file.write(text)
        return self.stream.write(text)

    def writelines(self, lines: Any) -> None:
        """Write each of ``lines``."""
        for line in lines:
            self.write(line)

    def stop(self) -> None:
        """Record nothing more until the next start."""
        if self.file is not None:
            self.file.close()
        self.directory, self.file = None, None

    def flush(self) -> None:
        """Flush ``outputs.txt`` and the kernel stream."""
        if self.file is not None:
            self.file.flush()
        self.stream.flush()

    def __getattr__(self, name: str) -> Any:
        """Other attributes (encoding, isatty, fileno...): those of the kernel stream."""
        return getattr(self.stream, name)

    def cell(self, code: str) -> None:
        """A line in the text file for each executed cell: its first line of code."""
        if self.file is not None:
            first = next((line.strip() for line in code.splitlines() if line.strip()), "")
            self.file.write(f"\n--- cell: {first[:100]}\n")
            self.file.flush()

    def save_figures(self, plt: Any) -> None:
        """Save the open figures, named after their title."""
        if self.directory is None:
            return
        for number in plt.get_fignums():
            figure = plt.figure(number)
            title = figure._suptitle.get_text() if figure._suptitle else ""
            if not title and figure.axes:
                title = figure.axes[0].get_title()
            self.figures += 1
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "figure"
            figure.savefig(
                self.directory / "figures" / f"{self.session}-{self.figures:03d}-{slug}.png",
                dpi=120,
                bbox_inches="tight",
            )


def _recorder() -> OutputRecorder:
    """The recorder in place (kept across reloads of this module), or a new one wrapping sys.stdout."""
    recorder = getattr(sys.stdout, _ATTRIBUTE, None)
    if recorder is None:
        recorder = OutputRecorder(sys.stdout)
        recorder.r2lab_recorder = recorder
        sys.stdout = recorder
    return recorder


def _install_hooks(recorder: OutputRecorder) -> None:
    """Save the figures at each plt.show(), and mark each executed cell (IPython only)."""
    try:
        import matplotlib.pyplot as plt
    except ImportError:  # no figure to save
        plt = None
    if plt is not None and getattr(plt.show, _ATTRIBUTE, None) is None:
        original = plt.show

        def show(*args: Any, **kwargs: Any) -> Any:
            recorder.save_figures(plt)
            return original(*args, **kwargs)

        setattr(show, _ATTRIBUTE, recorder)
        plt.show = show
    try:
        from IPython import get_ipython
    except ImportError:
        return
    shell = get_ipython()
    if shell is not None and not getattr(shell, _ATTRIBUTE, False):
        shell.events.register("pre_run_cell", lambda info: recorder.cell(info.raw_cell or ""))
        setattr(shell, _ATTRIBUTE, True)


def record_outputs(run_directory: str | Path) -> Path:
    """Save what the notebook prints and shows from now on into ``<run_directory>/notebook``; returns that directory."""
    recorder = _recorder()
    _install_hooks(recorder)
    return recorder.start(run_directory)


def stop_outputs() -> None:
    """Stop the recording: what follows (the settings of a new test) is not saved with the previous run."""
    recorder = getattr(sys.stdout, _ATTRIBUTE, None)
    if recorder is not None:
        recorder.stop()
