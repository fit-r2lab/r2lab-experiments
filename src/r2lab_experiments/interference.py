"""
Controlled radio interference in R2Lab, as in the 5g_ansible interference scenario: a USRP emits noise in the band of
the cell, and an R2Lab fit node can show the spectrum. The USRP is either an N300 or an N320 of R2Lab, driven by a
SophiaNode server (wide noise: tens of MHz), or the USRP of a fit node (B210 or B205mini, narrower noise).

Temporary: IFRAN does not drive these USRPs (its R2Lab provisioner only powers RUs and UEs), so they are driven here
over SSH, with the commands of 5g_ansible (``roles/scenarios/interference``, ``roles/r2lab/rru``):

- ``rhubarbe`` on the R2Lab gateway (``faraday.inria.fr``) powers the N300/N320 on and off (``pdu``), loads the
  ``gnuradio`` image on a fit node and powers its USRP on and off;
- ``uhd_siggen`` (GNU Radio) emits the interference, on the server for an N300/N320 (UHD 4.7 and GNU Radio built by
  the ``uhd_gnuradio`` role of this repository, as 5g_ansible does) or on the fit node: Gaussian or uniform noise, a
  sine tone, a constant carrier, two tones or a sweep, centered on ``freq`` and ``rate`` wide;
- ``uhd_rx_cfile`` on a second fit node captures samples for a spectrum snapshot (power spectral density computed on
  that node with numpy), or ``uhd_fft`` shows the live spectrum in a VNC session (5g_ansible ``watch`` role).

The analysis helpers read the artifacts of a NADOR ``ExperimentRun`` (timeline, Prometheus export, CSI cut per
section) and post the interference windows as Grafana annotations.
"""

import asyncio
import base64
import calendar
import csv
import gzip
import json
import math
import re
import shlex
import time
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "CSI_INT16_LIMIT",
    "FIT_USRPS",
    "N3XX_UHD_DEFAULT",
    "OAI_UHD_4_11_TAG",
    "N3XX_USRPS",
    "UHD_ENVIRONMENT",
    "WAVEFORMS",
    "FrequencyPlan",
    "LiveSpectrum",
    "NoiseGenerator",
    "annotate_grafana",
    "csi_rb_power",
    "fit_command",
    "gateway_command",
    "grafana_dashboards",
    "iperf_intervals",
    "n3xx_select_script",
    "n3xx_uhd_for_oai",
    "node_ssh_command",
    "power_n3xx",
    "power_off_fit_node",
    "prepare_fit_node",
    "prometheus_section_means",
    "restart_n3xx",
    "section_windows",
    "select_n3xx_uhd",
    "spectrum_snapshot",
    "ue_sections",
    "wait_n3xx_rfnoc",
    "wait_usrp",
]

GATEWAY = "faraday.inria.fr"
# Fit nodes with a USRP used by the 5g_ansible interference scenario (deploy.sh get_fit_info)
FIT_USRPS = {"b210": 2, "b205mini": 8}
# UHD device arguments of the R2Lab N300 and N320: only their fixed management address (RJ45, 192.168.3.0/24). The
# data go through an SFP+ port (192.168.235.0/24, DHCP on VLAN 3010), whose address the device advertises at
# discovery: addr set to the management address sends the CHDR traffic to the RJ45 ("Connection refused")
N3XX_USRPS = {
    "n300": "product=n300,serial=31D98C7,mgmt_addr=192.168.3.151",
    "n320": "product=n320,serial=31B3A77,mgmt_addr=192.168.3.152,master_clock_rate=245.76e6",
}
# UHD 4.7 and GNU Radio built in /usr/local by the uhd_gnuradio role: GNU Radio must use this libuhd, not a system one
# (5g_ansible), and its Python modules, which the Debian layout puts in /usr/local/lib/python3/dist-packages
UHD_ENVIRONMENT = (
    "LD_LIBRARY_PATH=/usr/local/lib LD_PRELOAD=/usr/local/lib/libuhd.so.4.7.0 PATH=/usr/local/bin:$PATH "
    "PYTHONPATH=$(ls -d /usr/local/lib/python3*/dist-packages 2>/dev/null | paste -sd:)"
)
# UHD versions of the R2Lab N3xx, one on each of their two boot partitions (A/B): 4.7.0.0, the R2Lab default (UHD of
# the servers driving them, UHD_ENVIRONMENT), and 4.11.0.0. The host UHD and the MPM of the N3xx must be compatible,
# otherwise UHD fails to connect ("Unknown error during attempt to establish RPC connection", "RPC version mismatch"):
# UHD 4.5 to 4.9 share the MPM compat number 5.3 (an MPM 4.7 serves them), 4.10 and 4.11 each have their own.
# Temporary, until R2Lab selects the UHD version itself (power API, rhubarbe off: pending PR): each notebook selects
# the version it needs before using an N3xx (n3xx_select_script, select_n3xx_uhd), and sets the default back in its
# cleanup when it changed it (oai-n3xx), for the users that do not go through these notebooks.
N3XX_UHD_DEFAULT = "4.7.0.0"
# First Duranta tag whose OAI images use UHD 4.11.0.0 (docker/Dockerfile.base.*: UHD_VERSION; 4.8.0.0 before)
OAI_UHD_4_11_TAG = "2026.w49"
# Shell script selecting the boot partition of an N3xx that holds a UHD version, run on a host that reaches its
# management address (ssh as root, no password on the N3xx), see n3xx_select_script
N3XX_SELECT = r"""
D=@ADDR@; V=@VER@
ssh_n3xx() {
    ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5 \
        root@$D "$@" </dev/null
}
# Runs on the N3xx (BusyBox), r = running partition (kernel root=): "running <ver> on p<r>" if it runs <ver> (boot
# partition set back to r if needed); otherwise selects the other partition, then reboots (@REBOOT@ = 1) or leaves it
# for the next power on ("next boot: ...")
REMOTE='r=$(sed -n "s/.*root=\/dev\/mmcblk0p\([23]\).*/\1/p" /proc/cmdline); o=$((5 - r))
e=$(fw_printenv mender_boot_part | cut -d= -f2)
pick() { fw_setenv mender_boot_part $1 && fw_setenv mender_boot_part_hex $1 && fw_setenv upgrade_available 0; }
f=usr/lib/python3*/site-packages/usrp_mpm/periph_manager/__init__.py
v() { sed -n "s/^__version__ = \"\(.*\)\"/\1/p" $1/$f; }
if [ "$(v "")" = "'$V'" ]; then [ "$e" = "$r" ] || pick $r; echo "running '$V' on p$r"; exit 0; fi
mkdir -p /mnt/other && mount -o ro /dev/mmcblk0p$o /mnt/other && ov=$(v /mnt/other)
umount /mnt/other 2>/dev/null
[ "$ov" = "'$V'" ] || { echo "ERROR: '$V' on neither partition (p$r: $(v ""), p$o: $ov)"; exit 1; }
pick $o
# reboot in the background: a reboot in the foreground can drop the ssh session before it returns (exit 255)
if [ @REBOOT@ = 1 ]; then echo "switching p$r -> p$o"; (sleep 2; reboot) >/dev/null 2>&1 </dev/null &
else echo "next boot: p$o ('$V')"; fi'
# The N3xx may still be booting (restarted through its PDU outlet): wait up to 2 minutes for its ssh
for i in $(seq 1 24); do ssh_n3xx true 2>/dev/null && break; sleep 5; done
out=$(ssh_n3xx "$REMOTE") || case "$out" in *switching*) ;; *) echo "$out"; exit 1 ;; esac
echo "$out"
case "$out" in running*|"next boot"*) exit 0 ;; esac
# Rebooting: wait until MPM is ready on the new partition (about 2 min), then check the version again
sleep 30
for i in $(seq 1 60); do
    ssh_n3xx 'journalctl -u usrp-hwd -b --no-pager | grep -q "RPC server ready"' 2>/dev/null && break
    sleep 5
done
out=$(ssh_n3xx "$REMOTE") || { echo "$out"; exit 1; }
echo "$out"
case "$out" in running*) exit 0 ;; *) echo "ERROR: still not running $V after reboot"; exit 1 ;; esac
"""
# uhd_siggen waveform options (GNU Radio gr-uhd/apps/uhd_siggen_base.py)
WAVEFORMS = ("gaussian", "uniform", "sine", "const", "2tone", "sweep")
# Line printed by uhd_siggen once its flow graph runs, i.e. once the USRP emits
SIGGEN_READY = "Press Enter to quit"
SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=20",
    # the fit nodes are reimaged by rhubarbe load: their host keys change at every load
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR",
)  # fmt: skip


def fit_name(fit_number: int) -> str:
    """Host name of a fit node on the R2Lab gateway (fit02 for 2)."""
    return f"fit{int(fit_number):02d}"


def gateway_command(slice_name: str, command: str) -> list[str]:
    """SSH command running ``command`` on the R2Lab gateway as the slice user (rhubarbe needs the slice lease)."""
    return ["ssh", *SSH_OPTIONS, f"{slice_name}@{GATEWAY}", command]


# B2xx firmware and FPGA images of the UHD of the gnuradio image (/usr/local), downloaded when missing
FIT_UHD_IMAGES = (
    "test -e /usr/local/share/uhd/images/usrp_b200_fw.hex || /usr/local/lib/uhd/utils/uhd_images_downloader.py -t b2xx"
)


def fit_command(slice_name: str, fit_number: int, command: str | None, *, forwards: Iterable[str] = ()) -> list[str]:
    """
    SSH command running ``command`` as root on a fit node, through the gateway. Without command, the connection only
    carries the ``forwards`` (``-L`` specs).
    """
    proxy = f"ssh {' '.join(SSH_OPTIONS)} -W %h:%p {slice_name}@{GATEWAY}"
    args = ["ssh", *SSH_OPTIONS, "-o", f"ProxyCommand={proxy}"]
    for forward in forwards:
        args += ["-L", forward]
    if command is None:
        args.append("-N")
    return [*args, f"root@{fit_name(fit_number)}", *([] if command is None else [command])]


async def _run(args: list[str], timeout: float) -> str:
    """Run a local command, return its output (stdout and stderr), raise on failure or timeout."""
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise RuntimeError(f"timeout after {timeout} s: {shlex.join(args)}") from None
    text = output.decode(errors="replace")
    if process.returncode:
        raise RuntimeError(f"exit code {process.returncode}: {shlex.join(args)}\n{text}")
    return text


async def prepare_fit_node(slice_name: str, fit_number: int, *, image: str = "gnuradio", quiet: bool = True) -> str:
    """
    Load the GNU Radio image on a fit node and power its USRP on (5g_ansible scenarios/interference/setup).

    The USRP is powered off before the load, the image load takes several minutes (huge image), and the USRP gets
    20 seconds to start once powered on. The image has UHD in /usr/local but not always the B2xx firmware and FPGA
    images, without which ``uhd_find_devices`` finds no USRP: they are downloaded when missing (as the 5g_ansible
    interference recovery does). Returns the USRP seen by ``uhd_find_devices`` on the node.
    """
    steps = [
        (f"rhubarbe usrpoff {fit_number}", 120),
        (f"rhubarbe load -t 600 -i {shlex.quote(image)} {fit_number}", 900),
        (f"rhubarbe wait -t 60 {fit_number}", 120),
        (f"rhubarbe usrpon {fit_number}", 120),
    ]
    for command, timeout in steps:
        output = await _run(gateway_command(slice_name, command), timeout)
        if not quiet:
            print(f"{fit_name(fit_number)}: {command}\n{output}")
    output = await _run(fit_command(slice_name, fit_number, FIT_UHD_IMAGES), 600)
    if not quiet:
        print(f"{fit_name(fit_number)}: {FIT_UHD_IMAGES}\n{output}")
    await asyncio.sleep(20)  # USRP start, as in 5g_ansible
    return await _run(fit_command(slice_name, fit_number, "uhd_find_devices"), 120)


def node_ssh_command(manager, node: str) -> list[str]:
    """SSH command prefix (without the remote command) to a node of an IFRAN deployment model, with its jump hosts."""
    from ifran.models.provisioning import SSHInfo
    from ifran.utils.utils import deep_merge

    model = manager.deployment_model
    ssh = SSHInfo.model_validate(
        deep_merge(
            model.params.ssh.model_dump(mode="json", exclude_unset=True),
            model.nodes[node].ssh_info.model_dump(mode="json", exclude_unset=True),
        )
    )
    args = ["ssh", "-o", "BatchMode=yes", *shlex.split(ssh.get_common_args() or "")]
    if ssh.private_key_file:
        args += ["-i", str(Path(ssh.private_key_file).expanduser())]
    return [*args, "-p", str(ssh.port), f"{ssh.user}@{ssh.hostname or node}"]


def node_inventory(manager, node: str, group: str = "noise_nodes") -> str:
    """
    Ansible INI inventory of one node of an IFRAN deployment model, for MiscellaneousManagement.run_playbook.

    IFRAN puts in its inventory only the nodes with a role (one group per role): a node without role, such as the
    noise server, is not in it, and a playbook on it matches no host and succeeds without doing anything.
    """
    from ifran.utils.ansible import get_ansible_inventory_line

    model = manager.deployment_model
    line = get_ansible_inventory_line(resource_name=node, resource_data=model.nodes[node], ssh_params=model.params.ssh)
    return f"[{group}]\n{line}\n"


async def power_n3xx(slice_name: str, usrp: str, *, on: bool) -> str:
    """
    Power an R2Lab N300/N320 on or off (its PDU outlet, through the R2Lab gateway). ``rhubarbe pdu off`` exits with
    code 1 after it turned the outlet off: the state it prints (``(n320): OFF``) tells the outcome, not the exit code.
    """
    if usrp not in N3XX_USRPS:
        raise ValueError(f"usrp must be one of {list(N3XX_USRPS)}")
    state = "ON" if on else "OFF"
    try:
        return await _run(gateway_command(slice_name, f"rhubarbe pdu {state.lower()} {usrp}"), 120)
    except RuntimeError as exc:
        if f"({usrp}): {state}" in str(exc):
            return str(exc).split("\n", 1)[-1]
        raise


async def restart_n3xx(slice_name: str, usrp: str, *, off_seconds: float = 20) -> str:
    """
    Power an R2Lab N300/N320 off, then on: a device left on by a previous run keeps the state of that run, and a
    power on alone does nothing to a device already on.
    """
    output = await power_n3xx(slice_name, usrp, on=False)
    await asyncio.sleep(off_seconds)
    return output + await power_n3xx(slice_name, usrp, on=True)


async def wait_usrp(ssh: list[str], usrp_args: str, *, timeout: float = 600, period: float = 15) -> str:
    """Wait until ``uhd_find_devices`` (UHD 4.7) finds the USRP from the host of ``ssh``; return its output."""
    command = f"{UHD_ENVIRONMENT} uhd_find_devices --args {shlex.quote(usrp_args)}"
    deadline = time.monotonic() + timeout
    while True:
        try:
            return await _run([*ssh, command], 120)
        except RuntimeError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(period)


async def wait_n3xx_rfnoc(
    ssh: list[str], usrp: str, *, timeout: float = 180, rounds: int = 4, pause: float = 60
) -> str:
    """
    Wait until the N300/N320 creates its RFNoC graph from the host of ``ssh``, as ``uhd_siggen`` does, and return the
    ``uhd_usrp_probe`` output.

    The device answers ``uhd_find_devices`` before its data links are up: right after it starts, the RFNoC graph
    fails ("Connection refused", "Timed out getting recv buff for management transaction").
    The probe is tried again for ``rounds`` rounds, ``pause`` seconds apart.
    """
    errors = []
    for round_ in range(1, rounds + 1):
        try:
            return await _run(
                [*ssh, f"{UHD_ENVIRONMENT} uhd_usrp_probe --args {shlex.quote(N3XX_USRPS[usrp])}"], timeout
            )
        except RuntimeError as exc:
            errors.append(f"round {round_}: {str(exc)[-600:]}")
        if round_ < rounds:
            await asyncio.sleep(pause)
    raise RuntimeError(f"{usrp}: no RFNoC graph in {rounds} rounds\n" + "\n".join(errors[-2:]))


def n3xx_select_script(address: str, version: str, *, reboot: bool = True) -> str:
    """
    Shell script (``sh -c``) selecting the boot partition of the N3xx at ``address`` (management address) that holds
    UHD ``version``. Nothing to do when the N3xx already runs it; otherwise the other partition is selected and the N3xx
    rebooted (about 2 minutes, the script waits for its MPM) or, with ``reboot=False``, left for its next power on.
    It prints ``running <version> on p<N>`` or ``next boot: p<N> (<version>)`` and fails when no partition holds
    ``version``.
    """
    return N3XX_SELECT.replace("@ADDR@", address).replace("@VER@", version).replace("@REBOOT@", "1" if reboot else "0")


def n3xx_uhd_for_oai(tag: str) -> str:
    """UHD version that an N3xx must run for the OAI images of Duranta ``tag`` (``2026.w49``): 4.11.0.0 or 4.7.0.0."""
    week = re.fullmatch(r"(\d{4})\.w(\d{2})", tag)
    if week is None:
        raise ValueError(f"Duranta tag YYYY.wNN expected, not {tag!r}")
    first = re.fullmatch(r"(\d{4})\.w(\d{2})", OAI_UHD_4_11_TAG)
    newer = tuple(map(int, week.groups())) >= tuple(map(int, first.groups()))  # type: ignore[union-attr]
    return "4.11.0.0" if newer else N3XX_UHD_DEFAULT


async def select_n3xx_uhd(ssh: list[str], usrp: str, version: str = N3XX_UHD_DEFAULT, *, timeout: float = 600) -> str:
    """
    Make the N300/N320 ``usrp`` run UHD ``version`` (by default the UHD of the servers driving it), from the host of
    ``ssh``: its boot partition is switched and the device rebooted when it runs another version. Returns the output
    of the script (``running <version> on p<N>``).
    """
    if usrp not in N3XX_USRPS:
        raise ValueError(f"usrp must be one of {list(N3XX_USRPS)}")
    address = re.search(r"mgmt_addr=([0-9.]+)", N3XX_USRPS[usrp])[1]  # type: ignore[index]
    output = await _run([*ssh, n3xx_select_script(address, version)], timeout)
    if f"running {version}" not in output:
        raise RuntimeError(f"{usrp} does not run UHD {version}:\n{output}")
    return output


async def power_off_fit_node(slice_name: str, fit_number: int) -> str:
    """Power the USRP and the fit node off."""
    output = await _run(gateway_command(slice_name, f"rhubarbe usrpoff {fit_number}"), 120)
    return output + await _run(gateway_command(slice_name, f"rhubarbe off {fit_number}"), 120)


@dataclass
class NoiseGenerator:
    """
    Interference emitted by a USRP with ``uhd_siggen``: the USRP of fit node ``fit_number`` by default, or, with
    ``ssh`` (an SSH command prefix such as ``node_ssh_command``), the USRP of ``usrp_args`` driven by that host.

    ``start()`` returns once the USRP emits (``uhd_siggen`` prints its prompt once its flow graph runs) and ``stop()``
    answers the prompt, which stops the flow graph: the emission window is known to the second. ``safety_s`` bounds
    the emission on the node itself (``timeout``), should this notebook stop before ``stop()``.
    """

    slice_name: str
    fit_number: int
    freq: float  # center frequency, Hz
    rate: float  # sample rate, Hz: the width of the noise
    gain: float  # TX gain, dB (UHD keeps it within the range of the USRP)
    waveform: str = "gaussian"
    amplitude: float = 0.15  # baseband amplitude, 0 to 1 (uhd_siggen default)
    waveform_freq: float = 0.0  # tone offset from freq (sine, 2tone, sweep), Hz
    waveform2_freq: float = 0.0  # second tone (2tone) or sweep rate (sweep), Hz
    usrp_args: str = ""
    ssh: list[str] = field(default_factory=list)  # host running uhd_siggen (default: the fit node)
    environment: str = ""  # variables set before uhd_siggen (UHD_ENVIRONMENT on a server)
    verbose: bool = True  # uhd_siggen -v: prints the sample rate, gain and frequency actually set
    safety_s: int = 1800
    output: list[str] = field(default_factory=list)
    _process: asyncio.subprocess.Process | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Check the waveform."""
        if self.waveform not in WAVEFORMS:
            raise ValueError(f"waveform must be one of {WAVEFORMS}")

    def command(self) -> str:
        """Command run on the fit node."""
        siggen = [
            "uhd_siggen", f"--{self.waveform}",
            "-f", f"{self.freq:.0f}", "-s", f"{self.rate:.0f}", "-g", f"{self.gain:g}", "-m", f"{self.amplitude:g}",
        ]  # fmt: skip
        if self.waveform_freq:
            siggen += ["-x", f"{self.waveform_freq:.0f}"]
        if self.waveform2_freq:
            siggen += ["-y", f"{self.waveform2_freq:.0f}"]
        if self.usrp_args:
            siggen += ["--args", self.usrp_args]
        if self.verbose:
            siggen.append("-v")
        # unbuffered output: the ready line must come at once; SIGINT at the end of the safety delay
        environment = f"{self.environment} " if self.environment else ""
        return f"{environment}PYTHONUNBUFFERED=1 timeout -s INT {int(self.safety_s)} {shlex.join(siggen)}"

    def remote(self) -> list[str]:
        """Local command that runs ``command()`` on the host of the USRP."""
        if self.ssh:
            return [*self.ssh, self.command()]
        return fit_command(self.slice_name, self.fit_number, self.command())

    @property
    def emitting(self) -> bool:
        """True while uhd_siggen runs."""
        return self._process is not None and self._process.returncode is None

    async def start(self, timeout: float = 90) -> float:
        """Start the emission; return its start time (epoch) once the USRP emits."""
        if self.emitting:
            raise RuntimeError("the noise generator already emits")
        self.output = []
        self._process = await asyncio.create_subprocess_exec(
            *self.remote(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            await asyncio.wait_for(self._wait_ready(), timeout)
        except BaseException:
            await self._kill()
            raise
        return time.time()

    async def _wait_ready(self) -> None:
        assert self._process is not None
        assert self._process.stdout is not None
        buffer = b""
        while True:
            chunk = await self._process.stdout.read(1024)
            if not chunk:
                await self._process.wait()
                raise RuntimeError("uhd_siggen stopped before emitting:\n" + buffer.decode(errors="replace"))
            buffer += chunk
            if SIGGEN_READY.encode() in buffer:
                self.output = buffer.decode(errors="replace").splitlines()
                return

    async def stop(self, timeout: float = 30) -> float:
        """Stop the emission (Enter at the uhd_siggen prompt); return the stop time (epoch)."""
        if self._process is None:
            return time.time()
        process, self._process = self._process, None
        stopped = time.time()
        if process.returncode is None and process.stdin is not None:
            try:
                process.stdin.write(b"\n")
                await process.stdin.drain()
                process.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
        try:
            rest, _ = await asyncio.wait_for(process.communicate(), timeout)
            self.output += rest.decode(errors="replace").splitlines()
        except TimeoutError:
            process.kill()
            await process.wait()
        return stopped

    async def _kill(self) -> None:
        if self._process is not None and self._process.returncode is None:
            self._process.kill()
            await self._process.wait()
        self._process = None


# Run on the fit node: power spectral density (Welch average, Hann window) of a complex64 capture, as JSON
PSD_SCRIPT = """
import json, sys
import numpy as np
path, rate, freq, nfft = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
x = np.fromfile(path, dtype=np.complex64)
x = x[len(x) // 10:]  # skip the start of the capture (gain and DC offset settling)
n = len(x) // nfft
segments = x[: n * nfft].reshape(n, nfft) * np.hanning(nfft)
psd = np.fft.fftshift((np.abs(np.fft.fft(segments, axis=1)) ** 2).mean(axis=0)) / (nfft * rate)
f = freq + np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))
print(json.dumps({"freq_hz": f.tolist(), "psd_db": (10 * np.log10(psd + 1e-20)).tolist(), "segments": n}))
"""


async def spectrum_snapshot(
    slice_name: str,
    fit_number: int,
    *,
    freq: float,
    rate: float,
    gain: float,
    seconds: float = 0.5,
    nfft: int = 1024,
    usrp_args: str = "",
) -> dict[str, Any]:
    """
    Spectrum around ``freq`` seen by the USRP of a fit node: ``uhd_rx_cfile`` captures ``seconds`` of samples, and
    numpy computes the power spectral density on the node (relative dB: the USRP is not calibrated).
    """
    capture = "/tmp/r2lab-spectrum.cfile"  # noqa: S108 - on the fit node
    rx = ["uhd_rx_cfile", "-f", f"{freq:.0f}", "-r", f"{rate:.0f}", "-g", f"{gain:g}", "-N", f"{int(rate * seconds)}"]
    if usrp_args:
        rx += ["--args", usrp_args]
    command = (
        f"{shlex.join([*rx, capture])} > /tmp/r2lab-spectrum.log 2>&1 || {{ cat /tmp/r2lab-spectrum.log; exit 1; }}; "
        f"python3 -c {shlex.quote(PSD_SCRIPT)} {capture} {rate:.0f} {freq:.0f} {int(nfft)}; rm -f {capture}"
    )
    output = await _run(fit_command(slice_name, fit_number, command), 180)
    result = json.loads(output.strip().splitlines()[-1])
    result.update({"time": time.time(), "fit": fit_name(fit_number), "gain_db": gain})
    return result


@dataclass
class LiveSpectrum:
    """
    Live spectrum (``uhd_fft``) of a fit node in a VNC session, as the 5g_ansible ``watch`` role does, with an SSH
    tunnel from this machine: open ``vnc://localhost:<local_port>`` with the password ``password``.
    """

    slice_name: str
    fit_number: int
    freq: float
    rate: float
    gain: float = 30
    local_port: int = 5901
    password: str = "1234567890"  # noqa: S105 - VNC through an SSH tunnel to localhost
    tunnel: asyncio.subprocess.Process | None = field(default=None, repr=False)

    def setup_commands(self) -> list[str]:
        """Commands run on the fit node: install VNC and Xfce, start VNC and uhd_fft in it."""
        fft = shlex.join(["uhd_fft", "-f", f"{self.freq:.0f}", "-s", f"{self.rate:.0f}", "-g", f"{self.gain:g}"])
        xstartup = (
            "#!/bin/bash\nunset SESSION_MANAGER\nunset DBUS_SESSION_BUS_ADDRESS\n"
            "export XDG_RUNTIME_DIR=/tmp/runtime-root\nmkdir -p $XDG_RUNTIME_DIR\nchmod 700 $XDG_RUNTIME_DIR\n"
            "exec dbus-launch --exit-with-session startxfce4\n"
        )
        return [
            "DEBIAN_FRONTEND=noninteractive apt-get update -q",
            (
                "DEBIAN_FRONTEND=noninteractive apt-get install -y -q tigervnc-standalone-server "
                "tigervnc-xorg-extension tigervnc-viewer xfce4 xfce4-goodies xterm dbus-x11"
            ),
            (
                f"mkdir -p /root/.vnc && echo {shlex.quote(self.password)} | vncpasswd -f > /root/.vnc/passwd "
                "&& chmod 600 /root/.vnc/passwd"
            ),
            f"printf %s {shlex.quote(xstartup)} > /root/.vnc/xstartup && chmod +x /root/.vnc/xstartup",
            "tigervncserver -kill :1 >/dev/null 2>&1; tigervncserver :1 -geometry 1920x1080 -depth 24 -localhost yes",
            f"nohup env DISPLAY=:1 xterm -e {shlex.quote(fft + '; bash')} >/dev/null 2>&1 &",
        ]

    async def start(self) -> str:
        """Install and start VNC and uhd_fft on the fit node (minutes: apt), then open the tunnel."""
        for command in self.setup_commands():
            await _run(fit_command(self.slice_name, self.fit_number, command), 1200)
        forward = f"127.0.0.1:{self.local_port}:127.0.0.1:5901"
        self.tunnel = await asyncio.create_subprocess_exec(
            *fit_command(self.slice_name, self.fit_number, None, forwards=[forward]), stdin=asyncio.subprocess.DEVNULL
        )
        return f"vnc://localhost:{self.local_port}"

    async def stop(self) -> None:
        """Close the tunnel and stop the VNC session."""
        if self.tunnel is not None and self.tunnel.returncode is None:
            self.tunnel.terminate()
            await self.tunnel.wait()
        self.tunnel = None
        await _run(fit_command(self.slice_name, self.fit_number, "tigervncserver -kill :1 || true"), 60)


def emission_bands(waveform: str, freq: float, rate: float, waveform_freq: float = 0.0) -> list[tuple[float, float]]:
    """
    Frequencies (low, high), in Hz, where ``uhd_siggen`` puts its energy (GNU Radio ``uhd_siggen_base.py``): the
    noises (``gaussian``, ``uniform``) cover the sample rate around ``freq``; ``sine`` is one tone at
    ``freq + waveform_freq``, ``const`` one at ``freq``, ``2tone`` two at ``freq ± waveform_freq`` (second tone by
    default at ``-waveform_freq``); ``sweep`` covers ``freq ± waveform_freq / 2``. A tone has low = high.
    """
    if waveform in ("gaussian", "uniform"):
        return [(freq - rate / 2, freq + rate / 2)]
    if waveform == "sweep":
        return [(freq - abs(waveform_freq) / 2, freq + abs(waveform_freq) / 2)]
    if waveform == "const":
        return [(freq, freq)]
    if waveform == "sine":
        return [(freq + waveform_freq, freq + waveform_freq)]
    if waveform == "2tone":
        return [(freq + waveform_freq, freq + waveform_freq), (freq - waveform_freq, freq - waveform_freq)]
    raise ValueError(f"unknown uhd_siggen waveform {waveform!r}")


@dataclass(frozen=True)
class FrequencyPlan:
    """Carrier of the cell and the resource block (RB) grid, to place the interference and read the CSI per RB."""

    point_a_arfcn: int
    n_rb: int
    scs_khz: int = 30
    ssb_arfcn: int | None = None

    @staticmethod
    def arfcn_to_hz(arfcn: int) -> float:
        """NR-ARFCN to frequency (3GPP TS 38.104, 3 to 24.25 GHz: 15 kHz raster from 3000 MHz)."""
        if not 600000 <= arfcn < 2016667:  # noqa: PLR2004
            raise ValueError("only NR-ARFCN between 600000 and 2016666 (3 to 24.25 GHz) are supported")
        return 3000e6 + 15e3 * (arfcn - 600000)

    @property
    def low_hz(self) -> float:
        """Lower edge of RB 0 (point A, no offset to carrier)."""
        return self.arfcn_to_hz(self.point_a_arfcn)

    @property
    def rb_hz(self) -> float:
        """Width of an RB."""
        return 12 * self.scs_khz * 1e3

    @property
    def high_hz(self) -> float:
        """Upper edge of the last RB."""
        return self.low_hz + self.n_rb * self.rb_hz

    @property
    def center_hz(self) -> float:
        """Center of the carrier."""
        return (self.low_hz + self.high_hz) / 2

    def band_rbs(self, bands: Iterable[tuple[float, float]]) -> list[int]:
        """RBs of the carrier that the bands (low, high Hz; a tone has low = high) overlap."""
        rbs: set[int] = set()
        for low, high in bands:
            found = self.rbs((low + high) / 2, high - low)
            if found:
                rbs.update(range(found[0], found[1] + 1))
        return sorted(rbs)

    def rb_range_hz(self, first: int, last: int) -> tuple[float, float]:
        """Lower edge of RB first and upper edge of RB last."""
        return self.low_hz + first * self.rb_hz, self.low_hz + (last + 1) * self.rb_hz

    @property
    def ssb_hz(self) -> float | None:
        """SSB center (20 RB wide)."""
        return None if self.ssb_arfcn is None else self.arfcn_to_hz(self.ssb_arfcn)

    def rbs(self, center_hz: float, width_hz: float) -> tuple[int, int] | None:
        """First and last RB of the carrier overlapped by a band, or None outside the carrier."""
        low, high = center_hz - width_hz / 2, center_hz + width_hz / 2
        first = max(0, int((low - self.low_hz) // self.rb_hz))
        last = min(self.n_rb - 1, int((high - self.low_hz) // self.rb_hz))
        return None if high <= self.low_hz or low >= self.high_hz or first > last else (first, last)

    def describe(self, center_hz: float, width_hz: float) -> str:
        """Where a band falls with respect to the carrier and its SSB."""
        text = (
            f"carrier {self.low_hz / 1e6:.2f}-{self.high_hz / 1e6:.2f} MHz"
            f" ({self.n_rb} RB of {self.rb_hz / 1e3:.0f} kHz), "
            f"interference {(center_hz - width_hz / 2) / 1e6:.2f}-{(center_hz + width_hz / 2) / 1e6:.2f} MHz: "
        )
        rbs = self.rbs(center_hz, width_hz)
        if rbs is None:
            return text + "outside the carrier"
        text += f"RB {rbs[0]} to {rbs[1]}"
        if self.ssb_hz is not None:
            ssb_low, ssb_high = self.ssb_hz - 10 * self.rb_hz, self.ssb_hz + 10 * self.rb_hz
            hit = center_hz - width_hz / 2 < ssb_high and center_hz + width_hz / 2 > ssb_low
            text += ", covers the SSB" if hit else ", away from the SSB"
        return text


# --- Analysis of the artifacts of an ExperimentRun ---


def section_windows(run_directory: str | Path) -> dict[str, tuple[float, float]]:
    """Start and end (epoch) of each section of a run, from its timeline."""
    summary = json.loads((Path(run_directory) / "timeline_summary.json").read_text())
    return {
        w["name"]: (float(w["start_epoch"]), float(w["end_epoch"]))
        for w in summary.get("windows", [])
        if w.get("level") == "section"
    }


def run_settings(run_directory: str | Path) -> dict[str, Any]:
    """
    Settings of an interference run, read from its files, for its analysis whatever the notebook ran since:
    ``SCENARIO``, ``DIRECTIONS`` and ``CLIENT`` (``scenario.json``), ``INTERFERENCE_SETTINGS`` and ``EMISSION_BANDS``
    (``interference.json``), ``windows`` (emission windows, ``interference_windows.json``) and ``spectra``
    (``spectra.json``). A file the run does not have leaves its names out.
    """
    directory = Path(run_directory)

    def read(name: str) -> Any:
        return json.loads((directory / name).read_text()) if (directory / name).exists() else None

    settings: dict[str, Any] = {}
    if (scenario := read("scenario.json")) is not None:
        settings["SCENARIO"] = scenario
        settings["DIRECTIONS"] = list(dict.fromkeys(test["direction"] for test in scenario))
        settings["CLIENT"] = scenario[0]["client"] if scenario else None
    if (interference := read("interference.json")) is not None:
        settings["INTERFERENCE_SETTINGS"] = {k: v for k, v in interference.items() if k != "command"}
        if "emission_bands_hz" in interference:
            settings["EMISSION_BANDS"] = [tuple(band) for band in interference["emission_bands_hz"]]
    if (windows := read("interference_windows.json")) is not None:
        settings["windows"] = windows
    if (spectra := read("spectra.json")) is not None:
        settings["spectra"] = spectra
    return settings


def _series_name(query: str, metric: dict[str, str]) -> str:
    """Name of an exported Prometheus series: query, metric name and its rnti/ue_name/imsi labels when present."""
    label = ",".join(f"{k}={metric[k]}" for k in ("rnti", "ue_name", "imsi") if metric.get(k))
    return f"{query}:{metric.get('__name__', '')}" + (f"{{{label}}}" if label else "")


# Series derived from the srsRAN/OCUDU metrics, under the names of the OAI ones: the notebooks select both by the
# same words ("ul_goodput", "ul_bler"...).
DERIVED_QUERY = "derived"


def _prometheus_points(run_directory: str | Path) -> Iterable[tuple[str, dict[str, str], float, float]]:
    """
    Points of the exported Prometheus series: (query name, metric labels, epoch, value), and the points derived from
    the srsRAN/OCUDU metrics, of query ``derived``.

    - ``ue_ul_goodput_mbps``/``ue_dl_goodput_mbps``: ``ue_ul_brate``/``ue_dl_brate`` (bit/s) in Mbit/s;
    - ``ue_ul_bler``/``ue_dl_bler``: ``nof_nok / (nof_ok + nof_nok)`` of the same UE and time, when it transmitted.
    """
    transmissions: dict[tuple[str, str, float], dict[str, float]] = {}
    labels_of: dict[str, dict[str, str]] = {}
    with (Path(run_directory) / "prometheus_timeseries.csv").open(newline="") as fp:
        for row in csv.DictReader(fp):
            metric = json.loads(row.get("metric_json") or "{}")
            try:
                t, value = float(row["timestamp"]), float(row["value"])
            except ValueError:
                continue
            yield row["query_name"], metric, t, value
            name = metric.get("__name__", "")
            match = re.fullmatch(r"ue_(ul|dl)_(brate|nof_ok|nof_nok)", name)
            if not match:
                continue
            link, kind = match.groups()
            labels = {k: v for k, v in metric.items() if k != "__name__"}
            if kind == "brate":
                yield DERIVED_QUERY, {**labels, "__name__": f"ue_{link}_goodput_mbps"}, t, value / 1e6
                continue
            key = json.dumps(labels, sort_keys=True)
            labels_of[key] = labels
            transmissions.setdefault((link, key, t), {})[kind] = value
    for (link, key, t), counts in sorted(transmissions.items()):
        ok, nok = counts.get("nof_ok"), counts.get("nof_nok")
        if ok is not None and nok is not None and ok + nok > 0:
            yield DERIVED_QUERY, {**labels_of[key], "__name__": f"ue_{link}_bler"}, t, nok / (ok + nok)


def prometheus_section_means(
    run_directory: str | Path, query_names: Iterable[str] | None = None, *, metric_filter: str = ""
) -> dict[str, dict[str, float]]:
    """
    Mean of each exported Prometheus series per section: {series: {section: mean}}. A series is named after its
    query, its metric name and its ``rnti``/``ue_name``/``imsi`` labels when present. ``metric_filter`` keeps the
    series whose name contains one of its comma-separated words.
    """
    windows = section_windows(run_directory)
    names = set(query_names) if query_names is not None else None
    words = [w.strip().lower() for w in metric_filter.split(",") if w.strip()]
    sums: dict[str, dict[str, list[float]]] = {}
    for query, metric, t, value in _prometheus_points(run_directory):
        if names is not None and query not in names:
            continue
        series = _series_name(query, metric)
        if words and not any(w in series.lower() for w in words):
            continue
        for section, (start, end) in windows.items():
            if start <= t <= end:
                sums.setdefault(series, {}).setdefault(section, []).append(value)
    return {s: {sec: sum(v) / len(v) for sec, v in per.items() if v} for s, per in sorted(sums.items())}


def i0_contrast(
    run_directory: str | Path, emission_rbs: Iterable[int], *, edge_rbs: int = 0, query: str = "ran_i0_noise_offset_db"
) -> dict[str, float]:
    """
    Per section, mean I0 of the emitted RBs minus that of the RBs away from them (dB), from the I0 of each PRB that
    the gNB exports (``prb_index`` label). OAI exports the I0 of each PRB minus its mean over the carrier, not its
    level: the mean of these offsets changes with the share of the carrier the emission covers, and can fall while the
    noise rises. Their contrast between the emitted RBs and the others shows the emission. RBs within edge_rbs of the
    emission are left out; empty without such series, or when the emission covers the whole carrier.
    """
    emitted = set(emission_rbs)
    windows = section_windows(run_directory)
    sums: dict[str, dict[bool, list[float]]] = {}
    for name, metric, t, value in _prometheus_points(run_directory):
        if name != query or "prb_index" not in metric:
            continue
        prb = int(metric["prb_index"])
        inside = prb in emitted
        if not inside and any(abs(prb - rb) <= edge_rbs for rb in emitted):
            continue
        for section, (start, end) in windows.items():
            if start <= t <= end:
                sums.setdefault(section, {True: [], False: []})[inside].append(value)
    return {
        section: sum(v[True]) / len(v[True]) - sum(v[False]) / len(v[False])
        for section, v in sums.items()
        if v[True] and v[False]
    }


# OAI gNB log lines: the uplink statistics of each UE (about every 1.3 s), its power headroom, the UL failures and the
# random accesses. ANSI colours removed first.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_OAI_ULSCH = re.compile(
    r"UE ([0-9a-f]{4}): ulsch_rounds .*?ulsch_DTX (\d+), BLER ([\d.]+) MCS \(\d+\) (\d+) .*?NPRB (\d+)\s+SNR ([-\d.]+)"
    r".*?RSSI ([-\d.]+)"
)
# newer OAI versions add "PCI <n> CellID <n>" after the RNTI
_OAI_PH = re.compile(r"UE RNTI ([0-9a-f]{4}) .*?(in-sync|out-of-sync) PH (-?\d+) dB PCMAX (-?\d+) dBm")
_OAI_UL_FAILURE = re.compile(r"UE ([0-9a-f]{4}): Detected UL Failure on PUSCH")
_OAI_RANDOM_ACCESS = re.compile(r"TC-RNTI ([0-9a-f]{4}): initiating RA procedure")


def gnb_ul_stats(run_directory: str | Path) -> dict[str, list[dict[str, Any]]]:
    """
    Uplink statistics of the OAI gNB per UE, from the logs of a run (``logs/loki.jsonl``), with their time (epoch).

    - ``ulsch``: per statistics line, RNTI, ``bler``, ``mcs``, ``nprb`` (PRBs of the last allocation), ``snr`` (PUSCH
      SNR, dB), ``rssi`` (received power on the allocation, dBFS) and ``dtx`` (PUSCH DTX so far);
    - ``ph``: per UE line, RNTI, ``ph`` (power headroom, dB), ``pcmax`` (dBm) and ``in_sync``;
    - ``events``: ``ul_failure`` (the gNB stops scheduling the UE: it attaches again with another RNTI), once per UE
      and failure, and ``random_access`` (a UE starts attaching, with its new RNTI).

    Empty lists without logs or for another RAN.
    """
    stats: dict[str, list[dict[str, Any]]] = {"ulsch": [], "ph": [], "events": []}
    path = Path(run_directory) / "logs" / "loki.jsonl"
    if not path.exists():
        return stats
    failed: dict[str, float] = {}
    with path.open() as fp:
        for line in fp:
            try:
                entry = json.loads(line)
                t = int(entry["timestamp_ns"]) / 1e9
                text = _ANSI.sub("", entry.get("line", ""))
            except (ValueError, KeyError, TypeError):
                continue
            if match := _OAI_ULSCH.search(text):
                rnti, dtx, bler, mcs, nprb, snr, rssi = match.groups()
                stats["ulsch"].append(
                    {
                        "t": t,
                        "rnti": rnti,
                        "bler": float(bler),
                        "mcs": int(mcs),
                        "nprb": int(nprb),
                        "snr": float(snr),
                        "rssi": float(rssi),
                        "dtx": int(dtx),
                    }
                )
            elif match := _OAI_PH.search(text):
                rnti, sync, ph, pcmax = match.groups()
                stats["ph"].append(
                    {"t": t, "rnti": rnti, "ph": int(ph), "pcmax": int(pcmax), "in_sync": sync == "in-sync"}
                )
            elif match := _OAI_UL_FAILURE.search(text):
                rnti = match.group(1)
                if t - failed.get(rnti, -math.inf) > 5:  # noqa: PLR2004 - the gNB repeats it at each further DTX
                    stats["events"].append({"t": t, "kind": "ul_failure", "rnti": rnti})
                failed[rnti] = t
            elif match := _OAI_RANDOM_ACCESS.search(text):
                stats["events"].append({"t": t, "kind": "random_access", "rnti": match.group(1)})
    for rows in stats.values():
        rows.sort(key=lambda row: row["t"])
    return stats


def select_series(names: Iterable[str], pattern: str, rnti: str | None = None) -> list[str]:
    """
    Series whose name contains pattern (case ignored), for one UE: the series of that RNTI, and the series without
    RNTI label (cell series, such as the I0). Without rnti (iperf UE unknown), only the cell series: the series of
    several UEs are never mixed.
    """
    found = []
    for name in names:
        if pattern.lower() not in name.lower():
            continue
        if "rnti=" in name and not (rnti and re.search(rf"rnti={re.escape(rnti)}[,}}]", name)):
            continue
        found.append(name)
    return sorted(found)


def ue_sections(means: dict[str, dict[str, float]], rnti: str, direction: str) -> list[str]:
    """
    Kinds of the sections of a transfer (``baseline``, ``interference``, ``recovery``) where the UE of this RNTI has
    series, from ``prometheus_section_means``. A UE that attaches again gets a new RNTI: a section missing here
    is not of the same UE.
    """
    kinds = set()
    for name, per_section in means.items():
        if re.search(rf"rnti={re.escape(rnti)}[,}}]", name):
            kinds |= {s.split("_", 1)[1] for s in per_section if s.startswith(f"{direction}_")}
    return [kind for kind in ("baseline", "interference", "recovery") if kind in kinds]


def prometheus_series(
    run_directory: str | Path, pattern: str, rnti: str | None = None
) -> dict[str, tuple[list[float], list[float]]]:
    """Time series of the exported Prometheus series selected as in ``select_series``: {series: (epochs, values)}."""
    points: dict[str, list[tuple[float, float]]] = {}
    for query, metric, t, value in _prometheus_points(run_directory):
        name = _series_name(query, metric)
        if select_series([name], pattern, rnti):
            points.setdefault(name, []).append((t, value))
    series = {}
    for name, values in sorted(points.items()):
        values.sort()
        series[name] = ([t for t, _ in values], [v for _, v in values])
    return series


def section_throughput(report: dict[str, Any], windows: dict[str, tuple[float, float]]) -> dict[str, float]:
    """Mean iperf throughput (Mbit/s) in each section, from the per-second intervals of an iperf3 report."""
    times, mbps = iperf_intervals(report)
    means = {}
    for section, (start, end) in windows.items():
        values = [v for t, v in zip(times, mbps, strict=True) if start < t <= end]
        if values:
            means[section] = sum(values) / len(values)
    return means


def hit_summary(hits: list[tuple[int, int]], emission_rbs: Iterable[int], *, edge_rbs: int = 0) -> dict[str, Any]:
    """
    RBs hit (ranges of ``impacted_rbs``) against the RBs of the emission: how many of the emitted RBs are hit, and how
    many RBs are hit out of the emission (another cause, or energy of the generator out of its band). The RBs within
    edge_rbs of the emission are counted apart: the smoothing and the noise estimate (neighbour RBs) spread the
    effect of the emission over them.
    """
    emitted = set(emission_rbs)
    hit = {rb for first, last in hits for rb in range(first, last + 1)}
    edges = {rb + offset for rb in emitted for offset in range(-edge_rbs, edge_rbs + 1)} - emitted
    return {
        "emitted_rbs": len(emitted),
        "hit_in_emission": len(hit & emitted),
        "hit_at_emission_edges": len(hit & edges),
        "hit_out_of_emission": len(hit - emitted - edges),
        "fraction_of_emission_hit": len(hit & emitted) / len(emitted) if emitted else None,
        "ranges": [list(r) for r in hits],
    }


def load_impacts(results_directory: str | Path) -> list[dict[str, Any]]:
    """The ``impact.json`` summaries of the runs of a results directory (saved by the analysis), oldest first."""
    impacts = []
    for path in sorted(Path(results_directory).glob("*/impact.json")):
        impact = json.loads(path.read_text())
        impact["run"] = path.parent.name
        impacts.append(impact)
    return impacts


def iperf_intervals(report: dict[str, Any]) -> tuple[list[float], list[float]]:
    """Per-second throughput of an iperf3 report: (epoch of each interval end on the UE clock, Mbit/s)."""
    start = float(report.get("start", {}).get("timestamp", {}).get("timesecs", 0))
    times, mbps = [], []
    for interval in report.get("intervals", []):
        s = interval.get("sum", {})
        if "end" in s and "bits_per_second" in s:
            times.append(start + float(s["end"]))
            mbps.append(float(s["bits_per_second"]) / 1e6)
    return times, mbps


def csi_rb_power(path: str | Path) -> tuple[list[int], list[float], int]:
    """
    Mean power per RB of a CSI v3.1 file (``csi_per_rb.csv`` or its ``.gz`` cut): mean of ``real² + imag²`` over all
    rows of the RB (SRS occasions, UEs, receive antennas, ports), in dB. Returns (RBs, dB, rows read).
    """
    opener = gzip.open if str(path).endswith(".gz") else open
    totals: dict[int, list[float]] = {}
    rows = 0
    rb = real = imag = None
    with opener(path, "rt") as fp:
        for line in fp:
            if line.startswith("#"):
                continue
            fields = line.rstrip("\n").split(",")
            if rb is None:  # column header
                columns = [c.strip() for c in fields]
                rb, real, imag = columns.index("rb"), columns.index("real"), columns.index("imag")
                continue
            try:
                index, power = int(fields[rb]), float(fields[real]) ** 2 + float(fields[imag]) ** 2
            except (ValueError, IndexError):
                continue
            total = totals.setdefault(index, [0.0, 0])
            total[0] += power
            total[1] += 1
            rows += 1
    rbs = sorted(totals)
    return rbs, [10 * math.log10(totals[i][0] / totals[i][1] + 1e-20) for i in rbs], rows


def traffic_rnti(means: dict[str, dict[str, float]], direction: str) -> str | None:
    """
    RNTI (hexadecimal, without 0x) of the UE with the highest MAC goodput in the ``<direction>_baseline`` section,
    from ``prometheus_section_means``: the iperf UE, among the UEs of the room attached without traffic (OCUDU: the
    goodput derived from ``ue_<link>_brate``). None when no series has a per-RNTI goodput.
    """
    word = "ul_goodput" if direction == "uplink" else "dl_goodput"
    best = None
    for series, per_section in means.items():
        value = per_section.get(f"{direction}_baseline")
        if word in series and "rnti=" in series and value is not None and (best is None or value > best[0]):
            best = (value, series.split("rnti=", 1)[1].split(",", 1)[0].rstrip("}"))
    return best[1] if best else None


def csi_rb_stats(
    path: str | Path,
    rnti: str | None = None,
    *,
    window: tuple[float, float] | None = None,
    burst_db: float | None = None,
) -> tuple[list[int], list[float], list[float], int]:
    """
    Per RB of a CSI v3.1 file (``csi_per_rb.csv`` or its ``.gz`` cut), over the rows of one UE (``rnti``, hexadecimal
    with or without 0x) or of all UEs: mean power ``real² + imag²`` in dB, and standard deviation in dB of the power
    of the rows (SRS occasions, receive antennas, ports). Rows of zero power, such as an RB without SRS, are left out.
    With ``window`` (start, end epoch), only the SRS occasions dated inside it (see ``csi_occasions``). With
    ``burst_db``, the occasions whose mean power exceeds the median of their receive antenna by more than burst_db
    are left out, as in ``csi_rb_signal_noise``. Returns (RBs, mean dB, standard deviation dB, rows used).
    """
    want = None if rnti is None else int(rnti, 16)
    occasions = []  # (antenna, mean power, estimates)
    for when, key, estimates in csi_occasions(path, want):
        if window is not None and when is not None and not window[0] <= when <= window[1]:
            continue
        if estimates:
            occasions.append((key[3], sum(abs(v) ** 2 for v in estimates.values()) / len(estimates), estimates))
    if burst_db is not None:
        occasions = _without_bursts(occasions, burst_db)
    stats: dict[int, list[float]] = {}  # rb: [sum of powers, count, mean of dB, M2 of dB]
    rows = 0
    for _, _, estimates in occasions:
        for index, value in estimates.items():
            power = abs(value) ** 2
            stat = stats.setdefault(index, [0.0, 0, 0.0, 0.0])
            db = 10 * math.log10(power)
            stat[0] += power
            stat[1] += 1
            delta = db - stat[2]  # Welford: running mean and variance of the dB values
            stat[2] += delta / stat[1]
            stat[3] += delta * (db - stat[2])
            rows += 1
    rbs = sorted(stats)
    mean_db = [10 * math.log10(stats[i][0] / stats[i][1]) for i in rbs]
    std_db = [math.sqrt(stats[i][3] / stats[i][1]) for i in rbs]
    return rbs, mean_db, std_db, rows


# A CSI file is written in batches (flush_period_s of its header), each preceded by "# TIMESTAMP: <UTC>", the time of
# its flush, that is of its end. The cuts per section are whole batches: a cut overlaps its neighbours by up to a batch.
CSI_FRAME_S = 0.01  # NR radio frame
CSI_FRAMES = 1024  # SFN range


def csi_occasions(  # noqa: C901
    path: str | Path, want: int | None = None
) -> Iterable[tuple[float | None, tuple, dict[int, complex]]]:
    """
    SRS occasions of a CSI v3.1 file (``csi_per_rb.csv`` or its ``.gz`` cut), of the UE ``want`` (RNTI as an int) or
    of all UEs: (time, (frame, slot, rnti, antenna, port), {rb: estimate}), RBs of zero estimate left out. The time
    (epoch) of an occasion is the end of its batch (its TIMESTAMP, to the second: + 0.5 s) minus the frames that follow
    it in the batch, so within about 0.5 s, whatever the length of the batch as long as two successive occasions are
    less than half the SFN range (5.12 s) apart; None in a file without TIMESTAMP.
    """
    columns = None
    batch: list[tuple[tuple, dict[int, complex]]] = []
    batch_end = None

    def dated(batch, batch_end):
        if batch_end is None:
            for key, estimates in batch:
                yield None, key, estimates
            return
        frames, offset, previous = [], 0, None
        for key, _ in batch:  # frames wrap every CSI_FRAMES within a batch of a few seconds
            frame = int(key[0])
            if previous is not None and frame < previous - CSI_FRAMES // 2:
                offset += CSI_FRAMES
            previous = frame
            frames.append(frame + offset)
        for (key, estimates), frame in zip(batch, frames, strict=True):
            yield batch_end + 0.5 - (frames[-1] - frame) * CSI_FRAME_S, key, estimates

    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt") as fp:
        for line in fp:
            if line.startswith("# TIMESTAMP:"):
                yield from dated(batch, batch_end)
                batch = []
                try:
                    batch_end = calendar.timegm(time.strptime(line.split(":", 1)[1].strip(), "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    batch_end = None
                continue
            if line.startswith("#"):
                continue
            fields = line.rstrip("\n").split(",")
            if columns is None:  # column header
                names = [c.strip() for c in fields]
                columns = [names.index(n) for n in ("frame", "slot", "rnti", "ant_rx", "port_tx", "rb", "real", "imag")]
                continue
            try:
                frame, slot, ue, antenna, port, rb, real, imag = (fields[i] for i in columns)
                if want is not None and int(ue, 16) != want:
                    continue
                value = complex(float(real), float(imag))
                key = (int(frame), int(slot), ue, int(antenna), int(port))
                index = int(rb)
            except (ValueError, IndexError):
                continue
            if not batch or batch[-1][0] != key:  # the rows of an occasion are contiguous in the file
                batch.append((key, {}))
            if value:
                batch[-1][1][index] = value
    yield from dated(batch, batch_end)


# SRS occasions this far above the median power of their receive antenna: bursts of UE power, left out
CSI_BURST_DB = 10.0


def _without_bursts(occasions: list[tuple], burst_db: float) -> list[tuple]:
    """Occasions (antenna, mean power, ...) whose power does not exceed the median of their antenna by burst_db."""
    limit = {}
    for antenna in {o[0] for o in occasions}:
        powers = sorted(o[1] for o in occasions if o[0] == antenna and o[1] > 0)
        if powers:
            limit[antenna] = powers[len(powers) // 2] * 10 ** (burst_db / 10)
    return [o for o in occasions if o[1] <= limit.get(o[0], math.inf)]


def csi_section_windows(csi_directory: str | Path, *, margin_s: float = 1.0) -> dict[str, tuple[float, float]]:
    """
    Start and end (epoch) of each section of the CSI of a component (``csi_windows.json`` of its directory), narrowed
    at both ends by margin_s, for the uncertainty of the time of the occasions, but by a quarter of the section at most
    (short sections). Empty without the file.
    """
    path = Path(csi_directory) / "csi_windows.json"
    if not path.exists():
        return {}
    windows = json.loads(path.read_text()).get("windows", [])
    result = {}
    for w in windows:
        if w.get("level") == "section" and w.get("start_epoch") and w.get("end_epoch"):
            start, end = float(w["start_epoch"]), float(w["end_epoch"])
            margin = min(margin_s, (end - start) / 4)
            result[w["name"]] = (start + margin, end - margin)
    return result


# Largest magnitude of the real and imaginary parts of an int16 channel estimate (OAI saturates them there)
CSI_INT16_LIMIT = 32767


def csi_rb_signal_noise(
    path: str | Path,
    rnti: str,
    *,
    stats: dict[str, int] | None = None,
    window: tuple[float, float] | None = None,
    burst_db: float | None = None,
) -> tuple[list[int], list[float], list[float], int]:
    """
    Signal and noise power per RB of the SRS channel estimates of a CSI v3.1 file (``csi_per_rb.csv`` or its ``.gz``
    cut), for one UE (``rnti``, hexadecimal with or without 0x), in dB of the units of the estimates.

    For each SRS occasion, receive antenna and port, the estimate of an RB is ``Ĥ = H + W``: the channel, scaled by
    the power of the UE, plus the noise of the receiver. The channel changes little from one RB to the next, the noise
    is independent: the second difference ``e = Ĥ[rb] - (Ĥ[rb-1] + Ĥ[rb+1]) / 2`` is mostly noise, of power 1.5 times
    the noise power N. A timing offset of the UE turns the phase of the estimate linearly across the RBs: this phase
    is removed from each occasion first, so that the second difference does not count it as noise. Per RB: noise
    ``N = E|e|² / 1.5`` and signal ``E|Ĥ|² - N``. The signal follows the power of the UE (power control), the noise
    follows what the receiver gets besides the UE (thermal noise, interference). RBs without estimate, the edges, and
    the RBs where the noise exceeds the estimate are left out. Returns (RBs, signal dB, noise dB, estimates used).

    With ``window`` (start, end epoch), only the occasions dated inside it (``csi_occasions``): a cut per section
    holds whole batches, which overlap the neighbour sections. With ``burst_db``, the occasions whose power exceeds
    the median of their receive antenna by more than burst_db are left out: rare bursts of UE power, near the int16
    limit, whose noise term would weigh on the mean of a whole section.

    With ``stats`` (a dict), also counts the values of the occasions used (``values``), those within 3 dB of the
    int16 limit of the estimates (``near_limit``: magnitude |Ĥ| at least 32767 / √2), those at the limit
    (``at_limit``: one part at ±32767 or -32768) and the largest part (``largest``), keeps the mean signal and noise
    power of each occasion used with its receive antenna (``occasions``: (antenna, power, noise)), for
    ``noise_signal_slope``, and counts the occasions left out (``outside_window``, ``bursts``) and those without
    time (``undated``).
    """
    want = int(rnti, 16)
    near = CSI_INT16_LIMIT**2 / 2  # |Ĥ|² of a magnitude 3 dB below the int16 limit
    kept = []  # per occasion: antenna, mean power, mean noise, {rb: (power, noise)}, limit counts
    outside_window = undated = 0
    for when, key, h in csi_occasions(path, want):
        if when is None:
            undated += 1
        elif window is not None and not window[0] <= when <= window[1]:
            outside_window += 1
            continue
        parts = [max(abs(value.real), abs(value.imag)) for value in h.values()]
        counts = (
            len(h),
            sum(abs(value) ** 2 >= near for value in h.values()),
            sum(part >= CSI_INT16_LIMIT for part in parts),
            max(parts, default=0),
        )
        turn = sum((h[rb + 1] * h[rb].conjugate() for rb in h if rb + 1 in h), 0j)
        if turn:  # linear phase across the RBs (timing offset): removed
            step = turn / abs(turn)
            h = {rb: value * step ** (-rb) for rb, value in h.items()}  # noqa: PLW2901
        terms = {
            rb: (abs(value) ** 2, abs(value - (h[rb - 1] + h[rb + 1]) / 2) ** 2 / 1.5)
            for rb, value in h.items()
            if rb - 1 in h and rb + 1 in h
        }
        power = sum(p for p, _ in terms.values()) / len(terms) if terms else 0.0
        noise = sum(n for _, n in terms.values()) / len(terms) if terms else 0.0
        kept.append((key[3], power, noise, terms, counts))
    bursts = 0
    if burst_db is not None:
        before = len(kept)
        kept = _without_bursts(kept, burst_db)
        bursts = before - len(kept)
    power: dict[int, float] = {}
    noise: dict[int, float] = {}
    count: dict[int, int] = {}
    used = 0
    for _, _, _, terms, _ in kept:
        for rb, (p, n) in terms.items():
            power[rb] = power.get(rb, 0.0) + p
            noise[rb] = noise.get(rb, 0.0) + n
            count[rb] = count.get(rb, 0) + 1
            used += 1
    if stats is not None:
        stats.update(
            values=sum(k[4][0] for k in kept),
            near_limit=sum(k[4][1] for k in kept),
            at_limit=sum(k[4][2] for k in kept),
            largest=int(max((k[4][3] for k in kept), default=0)),
            occasions=[(antenna, p, n) for antenna, p, n, terms, _ in kept if terms and n],
            outside_window=outside_window,
            bursts=bursts,
            undated=undated,
        )
    rbs = sorted(rb for rb in power if 0 < noise[rb] < power[rb])
    signal_db = [10 * math.log10((power[rb] - noise[rb]) / count[rb]) for rb in rbs]
    noise_db = [10 * math.log10(noise[rb] / count[rb]) for rb in rbs]
    return rbs, signal_db, noise_db, used


def noise_signal_slope(occasions: list[tuple[int, float, float]], *, min_spread_db: float = 1.0) -> float | None:
    """
    How the noise term of the estimates follows their power from one SRS occasion to the next (``occasions`` of the
    ``stats`` of ``csi_rb_signal_noise``): slope of the noise (dB) against the power (dB), per receive antenna,
    median over the antennas. Near 0, the noise does not depend on the signal: the noise of the receiver. Near 1, it
    is proportional to the signal (precision of the estimate). Above 1, it grows faster than the signal: the
    estimates are clipped. None when the power of the occasions varies by less than min_spread_db.
    """
    slopes = []
    for antenna in sorted({a for a, _, _ in occasions}):
        points = [(10 * math.log10(p), 10 * math.log10(n)) for a, p, n in occasions if a == antenna and p > 0 and n > 0]
        if len(points) < 20:  # noqa: PLR2004
            continue
        mean_x = sum(x for x, _ in points) / len(points)
        mean_y = sum(y for _, y in points) / len(points)
        var_x = sum((x - mean_x) ** 2 for x, _ in points) / len(points)
        if math.sqrt(var_x) < min_spread_db:
            continue
        slopes.append(sum((x - mean_x) * (y - mean_y) for x, y in points) / len(points) / var_x)
    return sorted(slopes)[len(slopes) // 2] if slopes else None


def csi_rb_snr(path: str | Path, rnti: str) -> tuple[list[int], list[float], int]:
    """SNR per RB (dB) of the SRS channel estimates of one UE: signal minus noise of ``csi_rb_signal_noise``."""
    rbs, signal_db, noise_db, used = csi_rb_signal_noise(path, rnti)
    return rbs, [s - n for s, n in zip(signal_db, noise_db, strict=True)], used


def snr_change(
    baseline: dict[int, float], interference: dict[int, float], recovery: dict[int, float], *, smooth_rbs: int = 5
) -> dict[int, float]:
    """
    SNR change (dB) of each RB in the interference section, compared with the lowest of the baseline and the
    recovery: compared with both, a drift of the channel between the sections is not taken for the noise. The change
    is averaged over smooth_rbs neighbour RBs, as the SNR of a single RB fluctuates by 1 to 2 dB.
    """
    rbs = sorted(set(baseline) & set(interference) & set(recovery))
    return _smooth({rb: interference[rb] - min(baseline[rb], recovery[rb]) for rb in rbs}, smooth_rbs)


def _smooth(values: dict[int, float], smooth_rbs: int) -> dict[int, float]:
    """Average of each RB over the smooth_rbs RBs around it (those present)."""
    half = smooth_rbs // 2
    smoothed = {}
    for rb in values:
        around = [values[i] for i in range(rb - half, rb + half + 1) if i in values]
        smoothed[rb] = sum(around) / len(around)
    return smoothed


def noise_rise(
    baseline: dict[int, float], interference: dict[int, float], recovery: dict[int, float], *, smooth_rbs: int = 5
) -> dict[int, float]:
    """
    Noise rise (dB) of each RB in the interference section, compared with the highest of the baseline and the
    recovery (noise per RB of ``csi_rb_signal_noise``), averaged over smooth_rbs neighbour RBs: compared with both, a
    drift between the sections is not taken for the emission.
    """
    rbs = sorted(set(baseline) & set(interference) & set(recovery))
    return _smooth({rb: interference[rb] - max(baseline[rb], recovery[rb]) for rb in rbs}, smooth_rbs)


def signal_following_noise(
    signal: dict[int, float],
    noise: dict[int, float],
    reference_signal: dict[int, float],
    reference_noise: dict[int, float],
    rbs: Iterable[int],
    *,
    min_signal_change_db: float = 1.0,
) -> float | None:
    """
    Share k of the noise term that follows the signal (per RB, dB, of ``csi_rb_signal_noise``): besides the noise of
    the receiver, the noise term holds a part proportional to the signal (EVM of the UE transmitter, curvature of the
    channel across the RBs). Between a reference section and another, on RBs free of emission (``rbs``), the noise of
    the receiver cancels: N - N_ref = k (S - S_ref) in linear power, fitted by least squares. None when the median
    signal change is below min_signal_change_db (the UE power did not move: nothing to fit) or when k is not positive.
    The fit assumes that the rise of the noise on these RBs comes from the UE: an extra noise that does not depend on
    the signal (leakage of the emission) can fit as well when the signal changes by about as much on every RB, so the
    result tells how much of the rise the UE power can explain, not that it does.
    """

    def linear(db: float) -> float:
        return 10 ** (db / 10)

    pairs = [
        (linear(signal[rb]) - linear(reference_signal[rb]), linear(noise[rb]) - linear(reference_noise[rb]))
        for rb in rbs
        if rb in signal and rb in noise and rb in reference_signal and rb in reference_noise
    ]
    changes = sorted(signal[rb] - reference_signal[rb] for rb in rbs if rb in signal and rb in reference_signal)
    if not pairs or abs(changes[len(changes) // 2]) < min_signal_change_db:
        return None
    k = sum(ds * dn for ds, dn in pairs) / sum(ds * ds for ds, _ in pairs)
    return k if k > 0 else None


def remove_signal_following(
    noise: dict[int, float], signal: dict[int, float], reference_signal: dict[int, float], k: float
) -> dict[int, float]:
    """
    Noise per RB (dB) without the change of its part that follows the signal (k of ``signal_following_noise``):
    N - k (S - S_ref) in linear power, at least a hundredth of N.
    """

    def linear(db: float) -> float:
        return 10 ** (db / 10)

    return {
        rb: 10 * math.log10(max(linear(n) - k * (linear(signal[rb]) - linear(reference_signal[rb])), linear(n) / 100))
        for rb, n in noise.items()
        if rb in signal and rb in reference_signal
    }


def band_means(values: dict[int, float], emission_rbs: Iterable[int], *, edge_rbs: int = 0) -> dict[str, float | None]:
    """
    Mean of a quantity per RB in the RBs of the emission (``in``) and out of it (``out``), the edge_rbs RBs on each
    side of each limit of the emission left out of both. None when there is no such RB.
    """
    emitted = set(emission_rbs)
    near = {rb + d for rb in emitted for d in range(-edge_rbs, edge_rbs + 1)}
    edges = near - emitted | {
        rb for rb in emitted if any(rb + d not in emitted for d in range(-edge_rbs, edge_rbs + 1))
    }
    groups = {"in": [], "out": []}
    for rb, value in values.items():
        if rb not in edges:
            groups["in" if rb in emitted else "out"].append(value)
    return {k: sum(v) / len(v) if v else None for k, v in groups.items()}


def unreliable_rbs(snr: dict[str, dict[int, float]], *, min_snr_db: float = 3.0) -> set[int]:
    """
    RBs whose SRS estimate cannot be read: an SNR (dB, per RB) below min_snr_db in one of the sections without
    emission (``baseline``, ``recovery``) of ``snr`` ({section kind: {RB: SNR}}). There the noise term holds more
    than the noise (a channel that varies fast between RBs, other transmissions on these RBs), in every section:
    its changes do not tell the emission.
    """
    return {rb for kind in ("baseline", "recovery") for rb, value in snr.get(kind, {}).items() if value < min_snr_db}


def snr_fluctuation_db(baseline: dict[int, float], recovery: dict[int, float], *, smooth_rbs: int = 5) -> float:
    """
    Fluctuation (dB) of a quantity per RB (SNR, noise) between two sections without emission, the baseline and the
    recovery, averaged over smooth_rbs RBs as in ``snr_change``: the standard deviation of their difference, its mean
    (a drift of the channel or of the UE power) removed. Below about three times this value, a change is not told
    from chance.
    """
    rbs = sorted(set(baseline) & set(recovery))
    values = list(_smooth({rb: baseline[rb] - recovery[rb] for rb in rbs}, smooth_rbs).values())
    if len(values) < 2:  # noqa: PLR2004
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def impacted_rbs(change: dict[int, float], *, margin_db: float = 2.0, max_gap: int = 2) -> list[tuple[int, int]]:
    """
    Ranges (first, last) of the RBs whose SNR change (``snr_change``) is below -margin_db; ranges separated by at
    most max_gap RBs are merged.
    """
    ranges: list[tuple[int, int]] = []
    for rb in sorted(rb for rb, value in change.items() if value < -margin_db):
        if ranges and rb - ranges[-1][1] <= max_gap + 1:
            ranges[-1] = (ranges[-1][0], rb)
        else:
            ranges.append((rb, rb))
    return ranges


def _grafana(url: str, path: str, body: dict | None = None, auth=("admin", "admin")) -> Any:
    """Call the Grafana HTTP API (basic authentication)."""
    token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    request = urllib.request.Request(  # noqa: S310 - Grafana URL of the config
        url.rstrip("/") + path, data=None if body is None else json.dumps(body).encode(), headers=headers
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        return json.loads(response.read() or b"null")


def grafana_dashboards(url: str, auth=("admin", "admin")) -> dict[str, str]:
    """Dashboards of a Grafana: {title: uid}."""
    return {d["title"]: d["uid"] for d in _grafana(url, "/api/search?type=dash-db", auth=auth)}


def annotate_grafana(
    url: str, start: float, end: float, text: str, *, tags: Iterable[str] = ("interference",), auth=("admin", "admin")
) -> list[str]:
    """Add a region annotation (start to end, epoch) to every Grafana dashboard; return the dashboard titles."""
    annotated = []
    for title, uid in grafana_dashboards(url, auth).items():
        _grafana(
            url,
            "/api/annotations",
            {
                "dashboardUID": uid,
                "time": int(start * 1000),
                "timeEnd": int(end * 1000),
                "tags": list(tags),
                "text": text,
            },
            auth,
        )
        annotated.append(title)
    return annotated
