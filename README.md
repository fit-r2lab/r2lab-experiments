# R2Lab experiments with NADOR and IFRAN

Notebooks that deploy a 5G network on [R2Lab](https://r2lab.inria.fr) and the SophiaNode servers with
[IFRAN](https://github.com/ifran-project/ifran), monitor it with [NADOR](https://github.com/ifran-project/nador)
(metrics, logs, CSI) and run experiments on it: iperf traffic, F1 handovers between two DUs, controlled radio
interference.

NADOR is used as published (`nador==1.1.1`), without changes. What the notebooks need and neither tool provides yet
is in the `r2lab_experiments` package of this repository, and goes away once IFRAN has it.

[5g_ansible](https://github.com/sopnode/5g_ansible), another project for the same testbed, deploys and monitors 5G
networks with Ansible alone. The notebooks do not need it: they take from it the tuning of the RAN nodes, radio
configurations and the interference scenario, and name it where they do.

## Notebooks

Names follow `<RAN>-<radio>[-<scenario>]`. To begin, `emulation` needs no radio, then `oai-benetel` is the simplest
deployment on R2Lab.

### One gNB

One gNB, and iperf tests of its UEs.

| Notebook | RAN | Radio units |
|---|---|---|
| `notebooks/oai-benetel` | OAI gNB, O-RAN 7.2 | Benetel RAN550 (benetel1) |
| `notebooks/ocudu-benetel` | OCUDU gNB, O-RAN 7.2 | benetel1 |
| `notebooks/oai-aw2s` | OAI gNB | AW2S Jaguar |
| `notebooks/oai-n3xx` | OAI gNB on a sopnode server (`RAN_NODE`), CSI | USRP N320 or N300 (`N3XX_USRP`, 10 Gbit/s SFP+) |
| `notebooks/ocudu-n3xx` | OCUDU gNB on a sopnode server (`RAN_NODE`), optional monitoring (`MONITORING`) and CSI (`CSI`) | USRP N320 or N300 (`N3XX_USRP`) |
| `notebooks/oai-b210` | OAI gNB, core and Kubernetes on one R2Lab miniPC (pc01 or pc02), official OAI image, optional monitoring (no CSI) on a fit node | USRP B210 (USB 3) |

### Handover between two DUs

A split RAN whose UE is handed over from one DU to the other over F1.

| Notebook | RAN | Radio units | Handover |
|---|---|---|---|
| `notebooks/oai-benetel-2du` | OAI CU-CP, CU-UP, 2 DUs, O-RAN 7.2 | benetel1, benetel2 | F1, du01 ↔ du02 |
| `notebooks/ocudu-benetel-2du` | OCUDU CU-CP, CU-UP, 2 DUs, O-RAN 7.2 | benetel1, benetel2 | F1, du01 ↔ du02 |
| `notebooks/oai-aw2s-2du` | OAI CU-CP, CU-UP, 2 DUs | AW2S Jaguar, Panther | F1, du01 ↔ du02: fails, the AW2S RUs cannot be synchronized |

### Radio interference

The network of the notebook of the same name without `-interference`, then the interference scenario described below.

| Notebook | RAN | Radio units |
|---|---|---|
| `notebooks/oai-benetel-interference` | OAI gNB, O-RAN 7.2 | benetel1 |
| `notebooks/ocudu-benetel-interference` | OCUDU gNB, O-RAN 7.2 | benetel1 |
| `notebooks/oai-aw2s-interference` | OAI gNB | AW2S Jaguar |

### Without radio

Simulated UEs on VMs only: no R2Lab reservation.

| Notebook | Network |
|---|---|
| `notebooks/emulation` | Emulated on VMs: OAI gNB (RF simulator), OCUDU gNB (ZeroMQ) or UERANSIM; Open5GS, OAI or free5gc core |

### Maintenance

To look for a loss of throughput, and to test new OAI images.

| Notebook | RAN | Radio units |
|---|---|---|
| `notebooks/oai-benetel-debug-perf` | OAI CU-CP, CU-UP, DU, O-RAN 7.2; to find where the user-plane throughput is lost (drop counters, CPU idle states of the VMs, user plane on a VM or a sopnode server) | benetel1 |
| `notebooks/ci-oai` | CI test of a duranta-images build: OAI gNB, then OAI CU-CP, CU-UP, 2 DUs, O-RAN 7.2; F1 handover du01 → du02 | AW2S Jaguar, then benetel1, benetel2 |

### What they have in common

Each notebook with monitoring (optional in `oai-b210` and `ocudu-n3xx`) has its monitoring profile (`monitoring.yaml`), the Prometheus
queries of its experiments (`queries.json`) and, for the Benetel ones, the netplan of the RAN nodes (`netplan.yaml`).

Every notebook deploys the network in the same numbered stages, each one an IFRAN lifecycle manager or an Ansible
playbook of this repository: provisioning of the nodes, RUs and UEs; Kubernetes; core (and RIC) with the RAN node
setup (`fhi72` for Benetel, `tuning` for AW2S and the N3xx); RAN; monitoring and UE
connection. Stages that do not depend on each other run at the same time (`asyncio.gather`): the RU and UE configuration during Kubernetes, the RAN node
setup during the core deployment. The "How the deployment runs" cell of each notebook gives its stages.

The `-interference` notebooks deploy the same network as their base notebook, then run the interference scenario of
5g_ansible: during an iperf transfer of one UE, a USRP emits noise in the band of the cell, between a baseline and a
recovery section, and a fit node can show the spectrum. The noise generator is the R2Lab N320 or N300, driven by a
POS server that the notebook adds to the deployment (`NOISE_SERVER`, another server than that of the gNB: by default
`sopnode-f1` with Benetel, `sopnode-f2` with AW2S) for noise of tens of MHz, or the USRP of a fit
node (B210 on fit02, B205mini on fit08) for narrower noise. The notebooks explain the
configuration (USRP, frequency, width, gain, waveform), and analyze the run whatever the settings: impact summary of
the iperf UE (throughput, MCS, BLER, CQI, power headroom, I0 in and out of the emission, per section), time series
around the emission, the uplink seen by the OAI gNB (received power, SNR, MCS, power headroom, UL failures, from its
log), Grafana annotations, RAN metrics per section, signal and noise per resource block from the CSI (RBs hit against
the RBs emitted, UE power), spectrum of the whole carrier, and the comparison of the runs of `results/` with their
settings.

The guides of `docs/guide/` explain what the notebooks measure and check, and the notebooks link to them: the CSI
([CSI guide](docs/guide/csi.md)) and the F1 handover ([procedure](docs/guide/handover-procedure.rst), how
[OAI](docs/guide/handover-oai.rst) and [OCUDU](docs/guide/handover-ocudu.rst) implement and log it, the
[handover report](docs/guide/handover.md) of NADOR and [how the notebooks trigger it](docs/guide/handover-trigger.rst)).

## Installation

Python 3.12 or later (not a conda Python on macOS), in a virtual environment at the root of this repository, which
is also the notebook kernel (select `.venv` in VS Code or Jupyter):

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[dev,notebooks]"
```

The first cell of each notebook installs this repository (with `nador==1.1.1`) and then IFRAN 0.0.7 from PyPI for
every notebook (UE configure, kubelet parameters, miscellaneous data in the rendered files), over the `ifran==0.0.6`
that NADOR 1.1.1 requires. Restart the kernel after it.

Next to the notebooks or at the root of this repository, a `.env` file (never committed) holds the R2Lab credentials
and the SLICES account, owner of the reservations in the POS calendar:

```
R2LAB_SLICE=<your R2Lab slice>
R2LAB_EMAIL=<your R2Lab email>
R2LAB_PASSWORD=<your R2Lab password>
SLICES_USER=<your SLICES account>
```

The SLICES CLI must be logged in (`slices auth login`). R2Lab and the POS nodes are shared resources with exclusive
use, reserved for 2 hours at most: before provisioning, each notebook reserves those of its deployment model
(`r2lab_experiments.reservation`), keeps those already reserved by you as they are, and stops, reserving nothing, when
one is reserved by someone else. Only the RAN nodes are servers
(POS: `sopnode-f1`/`f2` for AW2S; by default `sopnode-f3`/`f4` for Benetel and `sopnode-f1` for the N3xx, or any of
the four where the parameters cell has `RAN_NODE` or `DU_NODES`), with the noise server of the interference notebooks
and the user-plane server of `oai-benetel-debug-perf`; the Kubernetes control plane, the core, the CUs, the
RIC and the monitoring run on VMs (BI), destroyed by the last cell of each notebook, which also powers off the RUs and
the UEs, frees the POS nodes and, by default, gives back the R2Lab and POS reservations of the notebook, made or kept.
`oai-b210` is the exception: the whole network runs on the R2Lab miniPC of the B210 (pc01 or pc02), which neither the
VMs nor the SophiaNode servers reach (R2Lab control network, behind the R2Lab gateway); its optional monitoring runs on
a fit node reimaged at each run (fit01 by default), a worker of the cluster, without CSI (too little disk on the
miniPCs): the other miniPC stays free for its B210.

## What `r2lab_experiments` provides, until IFRAN has it

- `OAI_CHARTS`: the OAI charts of IFRAN's former `fhi72` branch with the NADOR monitoring additions (metrics-parser
  sidecar reading the 2026.w46 UE header, CSI file on a hostPath, CSI flush thread out of the L1 thread pool). On an
  O-RAN 7.2 node, their values set the radio `fhi72`, the SR-IOV VFs and the 1G hugepages from `miscellaneous`. With
  an N300/N320, they give UHD its management address (`mgmt_addr`) and the pod a route to it on the USRP VLAN.
- `OCUDU_CHARTS`: the OCUDU gNB and DU charts with the O-RAN 7.2 fronthaul (SR-IOV VF, 1G hugepages, VF and CPU
  placeholders replaced at start), and their templates: CSI logger SRS, and with `ru_ofh` no `ru_sdr` section, a
  DPDK `hal` section and the SSB power (-28 dBm). With an N300/N320, they give the pod a route to its management
  address on the USRP VLAN.
- Two adjustments around `configure_ran_monitoring` of NADOR 1.1.1, which knows no CSI image for the O-RAN 7.2 OAI
  image (`name_oai_fhi72_csi_images`, before it) and renders the OCUDU radios that log CSI with its own templates
  (`use_ocudu_fhi72_files`, after it).
- `r2lab_experiments.handover.run_handover`: sends the handover command to the CU-CP (OAI: `ci trigger_f1_ho` on its
  telnet server, port 9091, whole answer read before closing; OCUDU: `trigger_handover` on its remote control
  server), then reports it with NADOR's `HandoverWatch` and pings from the UE.

- `r2lab_experiments.interference`: the USRPs of the interference scenario, which IFRAN does not drive (`rhubarbe`
  on the R2Lab gateway for the N320/N300 power, also used by `oai-n3xx` and `ocudu-n3xx`, and the fit nodes,
  `uhd_siggen` noise generator on the noise server or
  the fit node, `uhd_rx_cfile` spectrum snapshots or `uhd_fft` in VNC), and the analysis of the run artifacts
  (sections, Prometheus means and time series, iperf throughput per section, emission bands of each waveform, signal
  and noise per RB from the CSI and RBs hit, uplink statistics of the OAI gNB from its logs, run summaries, Grafana
  annotations).

- `r2lab_experiments.b210`: the R2Lab miniPCs with a USRP B210 (pc01, pc02), on which the `oai-b210` notebook runs
  the whole network, and that IFRAN cannot prepare (no provisioner, no B210 in the R2Lab radio API): restart of the
  miniPC and its B210 (`rhubarbe pdu`, two outlets; or without its B210, for a miniPC worker without radio), loading of
  the fit node of the optional monitoring (`rhubarbe load`) and Calico set to the kubelet address of each node (the
  fit nodes have several interfaces up), checks of the node (AVX2, Debian-based OS, Python accepted by ansible-core, B210 on the USB
  bus, what IFRAN's Kubernetes roles left of a previous run on its disk), removal of the Docker of the former
  demo-oai.py setup with its images and of the files of a run that IFRAN's remove action leaves (rendered charts,
  pod logs), and the cells of the OAI B210
  band n78 configurations (24 and 106 PRB) as IFRAN metamodel and advanced configuration.

- `r2lab_experiments.outputs.record_outputs`: saves with each run what the notebook prints and the figures it shows
  from the run on (`<run directory>/notebook/outputs.txt` and `figures/`); `stop_outputs` stops it before a new test.

- `r2lab_experiments.ue.connect_ues`: connects the COTS UEs and waits for the PDU session of each one in the log of
  the Open5GS SMF, then disconnects and connects again a UE without session. The R2Lab radio API accepts a connect
  sent before the UE registered (cell just on the air): it sets an address on `wwan0`, but the modem never requests
  the session, and IFRAN marks the UE connected, so that a second connect is skipped.

- `ansible/`: the Ansible collections of the notebooks (`requirements.yaml`) and their playbooks, run with
  `MiscellaneousManagement.run_playbook` and the `miscellaneous` entries of `r2lab_experiments.fhi72`:
  - `fhi72`: O-RAN 7.2 setup of the `du_nodes` (NIC, VFs, IRQs, CPUs, sysctl, SR-IOV device plugin, PTP), roles of
    Ziyad Mabrouk's benetel_example (963744a), with the linuxptp build always run;
  - `benetel`: Benetel RU configuration over SSH, through the RAN node of each RU (jumphost), with raw commands (the
    RUs have no Python), then reboot and wait for the radio initialization: playbook and roles of the IFRAN Benetel
    example (ifran-project/ifran#29, 3cedf64). Then, once per experiment, check that no DU left running elsewhere
    sends to the RU (`idle` role, fronthaul counters of the RU);
  - `tuning`: R2Lab netplan, NIC and CPU tuning of the AW2S and N3xx servers, from 5g_ansible; the Benetel notebooks
    use its netplan role only;
  - `usrp_noise`: noise server of the interference notebooks, R2Lab netplan then UHD 4.7 and GNU Radio built from
    source (`uhd_gnuradio` role, from the 5g_ansible `setup/uhd-gnuradio` role).

## Documentation

Read the Docs builds this README, the guides and the notebooks as pages (`.readthedocs.yaml`). The guides are taken
from the documentation of the NADOR release in use by `docs/nador_guides.py` (run it again when the NADOR requirement
changes). To build the pages locally, from the root of the repository:

```bash
.venv/bin/python -m pip install -r docs/requirements.txt
PATH=.venv/bin:$PATH sh docs/convert.sh
.venv/bin/python -m sphinx -W -b html docs docs/_build/html
```

## Running again without deploying again

A deployment takes long; once the network runs, the notebooks run their test again without it. In each notebook,
**Execute Cell and Below** from one of these cells (the execution stops by itself before the end of the experiment,
whose cells release the nodes):

| To | Cell | Notebooks |
|---|---|---|
| run the test again, with other settings | `retest` (before the iperf test): change the settings in the cells after it | iperf and 2-DU notebooks, except `oai-b210` |
| run the interference scenario again, with other settings | `intf-retest` (section 6): `RETEST = {"NOISE_GAIN": 46}`, `{"PRESET": "data"}`, `{"INTERFERENCE": False}` (reference run)... | `-interference` |
| analyse a run again, the last one or another one of `results/` | the first cell of the analysis (section 8): set `output_directory` to the run; its settings are read from its files | `-interference` |
| try another OAI image | `ran-redeploy` (section 4): `OAI_TAG = "<tag>"`; the RAN is uninstalled, deployed again with this tag, the monitoring follows, the UEs attach again | OAI with Benetel RUs |

These cells load the code of this repository again: after a `git pull` or a `git apply`, revert the notebook to its
version on disk (VS Code: **File: Revert File**, without saving it before), then run from one of them; the kernel
keeps the deployment. In `oai-n3xx` and `ocudu-n3xx`, the cell `n3xx-switch` changes the USRP of the gNB (`SWITCH_TO`). The USRPs of the
interference, the noise server, the carrier and the gNB configuration of the deployment model need
a new deployment (Run All): each IFRAN manager copies the model of the stage before it when it is created.

## Results

Each run writes its directory under `notebooks/<name>/results/` (`iperf-<time>` or `interference-<time>`; also
`idle-<time>` in `oai-benetel-debug-perf`), which is not committed:

- the artifacts of NADOR: sections and timeline (`timeline_summary.json`), Prometheus export, Loki logs
  (`logs/loki.jsonl`), CSI cut per section (`csi/<component>/by_window/section/`), metadata of the run;
- the iperf report of each test (`<test name>.json`) and the scenario (`scenario.json`);
- for the interference runs, their settings (`interference.json`), emission windows, spectra and impact summary
  (`impact.json`), which the comparison of runs reads;
- what the notebook prints and the figures it shows from the run on: `notebook/outputs.txt` (with a line per cell) and
  `notebook/figures/` (one PNG per figure, named after its title). An analysis run again on the same run adds to them.

To look at a run again: in the interference notebooks, set `output_directory` in the first cell of the analysis; in
the other notebooks, in the summary cell after the test.
