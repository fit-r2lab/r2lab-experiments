"""
Test of a duranta-images build on the testbed, run by the CI of duranta-images (notebooks/ci-oai).

``reserve_testbed`` reserves R2Lab and the POS servers of the test for one hour with IFRAN (``reserve_*`` with
``force=True``: the deployment model keeps ``attempt_reservation: false``, so that ``provision`` does not reserve a
second time). A refused reservation means that someone else holds the testbed: ``TestbedBusy`` is raised and the
status file tells the CI to postpone the test, not to report a failure. IFRAN cannot release a reservation: the ones
made before a refusal stay until they expire.

``release`` powers off the RUs and UEs, frees the POS servers and destroys the VMs. The notebook runs it last, and
the CI runs it again from the models the notebook saved (``python -m r2lab_experiments.ci release <directory>``),
since papermill stops at the first failing cell.
"""

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Written by the notebook, read by the CI: "busy" (test postponed), "reserved", "passed"
STATUS_FILE = "ci-status.json"
# Models saved after provisioning, read by ``release`` in the CI
METAMODEL_FILE = "ci_metamodel.yaml"
DEPLOYMENT_MODEL_FILE = "ci_deployment_model.yaml"


class TestbedBusy(Exception):
    """R2Lab or every candidate POS server is reserved by someone else."""


def write_status(directory: Path, status: str, **details: Any) -> None:
    """Write the status of the test for the CI."""
    (directory / STATUS_FILE).write_text(json.dumps({"status": status, **details}, indent=2) + "\n")


async def reserve_testbed(
    build_prov: Callable[[str], Any],
    candidates: list[str],
    nodes: list[str],
) -> tuple[Any, str]:
    """
    Reserve R2Lab, the POS servers ``nodes``, then the first free server of ``candidates``.

    ``build_prov(candidate)`` returns the ProvisioningManagement of the deployment model with this candidate. Returns
    it with the candidate reserved. Raises ``TestbedBusy`` when R2Lab, ``nodes`` or every candidate is reserved.
    """
    prov = build_prov(candidates[0])
    # one lease for R2Lab (all its RUs, and the UEs with them), then one calendar event for the fixed servers
    try:
        await prov.reserve_rus(force=True, retries=1, quiet=True)
    except RuntimeError as exc:
        raise TestbedBusy(f"R2Lab not reserved: {exc}") from exc
    try:
        await prov.reserve_nodes(nodes=nodes, force=True, retries=1, quiet=True)
    except RuntimeError as exc:
        raise TestbedBusy(f"{', '.join(nodes)} not reserved: {exc}") from exc
    refused = {}
    for candidate in candidates:
        prov = build_prov(candidate)
        try:
            await prov.reserve_nodes(nodes=[candidate], force=True, retries=1, quiet=True)
        except RuntimeError as exc:
            refused[candidate] = str(exc)
            continue
        return prov, candidate
    raise TestbedBusy(f"no free server among {candidates}: {refused}")


async def release(prov: Any, vm_nodes: list[str]) -> dict[str, Exception]:
    """
    Power off the RUs and UEs, free the POS servers and destroy the VMs of ``prov``. Returns what failed.

    Everything is attempted, even after a failure. POS servers and VMs one at a time: destroyed in parallel, the
    "slices project use" calls of IFRAN race on the cache of the slices CLI (~/.slices/cache).
    """
    failed: dict[str, Exception] = {}
    for kind, power_off in (("RUs", prov.unprovision_rus), ("UEs", prov.unprovision_ues)):
        try:
            await power_off(quiet=True)
        except Exception as exc:  # noqa: BLE001 - go on with the rest
            failed[kind] = exc
    nodes = prov.deployment_model.nodes
    pos = [name for name, node in nodes.items() if node.provisioner == "pos"]
    for name in [*pos, *vm_nodes]:
        if not nodes[name].is_provisioned:
            continue
        try:
            await prov.unprovision_nodes(nodes=[name], quiet=True)
        except Exception as exc:  # noqa: BLE001 - report every node
            failed[name] = exc
    return failed


def _release_saved(directory: Path) -> int:
    """Release the resources of the models saved in directory by the notebook (CI cleanup step)."""
    from ifran.deployment import ProvisioningManagement
    from ifran.models.deployment import DeploymentModel
    from metamodel_3gpp.models.metamodel import MetaModel

    model_file = directory / DEPLOYMENT_MODEL_FILE
    if not model_file.is_file():
        print(f"{model_file}: not found, nothing was provisioned")
        return 0
    prov = ProvisioningManagement(
        metamodel=MetaModel.from_yaml((directory / METAMODEL_FILE).read_text()),
        deployment_model=DeploymentModel.from_yaml(model_file.read_text()),
    )
    vm_nodes = [name for name, node in prov.deployment_model.nodes.items() if node.provisioner == "bi"]
    failed = asyncio.run(release(prov, vm_nodes))
    for name, exc in failed.items():
        print(f"{name}: not released: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "release":
        raise SystemExit(f"usage: python -m {__spec__.name} release <notebook directory>")
    raise SystemExit(_release_saved(Path(sys.argv[2])))
