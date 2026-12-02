import importlib
import sys

import pytest

from r2lab_experiments import outputs


@pytest.fixture
def restored():
    """The tests wrap sys.stdout (and plt.show): restored after each test."""
    stdout = sys.stdout
    plt = sys.modules.get("matplotlib.pyplot")
    show = plt.show if plt else None
    yield
    sys.stdout = stdout
    if plt:
        plt.show = show


def test_record_outputs(tmp_path, restored):
    """Text printed after the call lands in <run>/notebook/outputs.txt; another run starts its own file."""
    first, second = tmp_path / "run1", tmp_path / "run2"
    assert outputs.record_outputs(first) == first / "notebook"
    print("throughput 31.5 Mbit/s")
    assert outputs.record_outputs(first) == first / "notebook"  # same run: nothing changes
    outputs.record_outputs(second)
    print("second run")
    sys.stdout.flush()
    text = (first / "notebook" / "outputs.txt").read_text()
    assert "throughput 31.5 Mbit/s" in text and "second run" not in text
    assert text.count("===== recording") == 1
    assert "second run" in (second / "notebook" / "outputs.txt").read_text()
    outputs.stop_outputs()
    print("settings of the next test")
    assert "settings of the next test" not in (second / "notebook" / "outputs.txt").read_text()


def test_record_outputs_survives_a_reload(tmp_path, restored):
    """The recorder in place is kept when the module is loaded again (importlib.reload in the notebooks)."""
    outputs.record_outputs(tmp_path / "run")
    recorder = sys.stdout
    importlib.reload(outputs)
    outputs.record_outputs(tmp_path / "run")
    assert sys.stdout is recorder


def test_record_outputs_saves_the_figures(tmp_path, restored):
    """Each figure shown is saved, named after its title."""
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.show = lambda *args, **kwargs: None  # a fresh plt.show, as in a new kernel
    outputs.record_outputs(tmp_path / "run")
    _, ax = plt.subplots()
    ax.set_title("uplink transfer: SNR per RB")
    plt.show()
    plt.close("all")
    (figure,) = (tmp_path / "run" / "notebook" / "figures").iterdir()
    assert figure.name.endswith("-001-uplink-transfer-snr-per-rb.png")
