"""
Test of a duranta-images build on the testbed, run by the CI of duranta-images (notebooks/ci-oai).

``reserve_testbed`` reserves R2Lab with its API, then the POS servers of the test with IFRAN (``reserve_nodes`` with
``force=True``: the deployment model keeps ``attempt_reservation: false``, so that ``provision`` does not reserve a
second time). A lease of the slice that is already running is kept. A refused reservation means that someone else
holds the testbed: ``TestbedBusy`` is raised and the status file tells the CI to postpone the test, not to report a
failure. A reservation cannot be released: the ones made before a refusal stay until they expire.

The R2Lab lease is not taken with IFRAN (``reserve_rus``): its role then powers the whole testbed off, which takes
minutes. ``provision_testbed`` does this power-off while the nodes are provisioned, then provisions the RUs and UEs.

``release`` powers off the RUs and UEs, frees the POS servers and destroys the VMs. The notebook runs it last, and
the CI runs it again from the models the notebook saved (``python -m r2lab_experiments.ci release <directory>``),
since papermill stops at the first failing cell.
"""

import asyncio
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Written by the notebook, read by the CI: "busy" (test postponed), "reserved", "passed"
STATUS_FILE = "ci-status.json"
# Models saved after provisioning, read by ``release`` in the CI
METAMODEL_FILE = "ci_metamodel.yaml"
DEPLOYMENT_MODEL_FILE = "ci_deployment_model.yaml"
# R2Lab leases start and end on multiples of 10 minutes
LEASE_STEP = timedelta(minutes=10)


class TestbedBusy(Exception):
    """R2Lab or every candidate POS server is reserved by someone else."""


def write_status(directory: Path, status: str, **details: Any) -> None:
    """Write the status of the test for the CI."""
    (directory / STATUS_FILE).write_text(json.dumps({"status": status, **details}, indent=2) + "\n")


def _request(method: str, url: str, body: Any = None, token: str | None = None, timeout: float = 30) -> Any:
    """HTTP request with a JSON body; returns the decoded JSON answer (its text if it is not JSON)."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _r2lab_params(prov: Any) -> Any:
    """Parameters of the R2Lab provisioner of the deployment model."""
    return prov.deployment_model.provisioners["r2lab"].params


def _floor(time: datetime) -> datetime:
    return time - (time - datetime.min.replace(tzinfo=UTC)) % LEASE_STEP


def _ceil(time: datetime) -> datetime:
    floor = _floor(time)
    return floor if floor == time else floor + LEASE_STEP


def lease_r2lab(params: Any, now: datetime | None = None) -> str:
    """
    Lease R2Lab for ``params.reservation_period`` minutes from now to ``params.r2lab_slice``. Returns what was done.

    A running lease of the slice is kept, and extended by a second lease when it ends too early. Raises
    ``TestbedBusy`` when R2Lab refuses the lease (409: another slice holds R2Lab).
    """
    api = str(params.reservation_params.r2lab_api_url).rstrip("/")
    credentials = {"email": params.reservation_params.email, "password": params.reservation_params.password}
    token = _request("POST", f"{api}/auth/login", credentials)["access_token"]
    now = now or datetime.now(UTC)
    start, end = _floor(now), _ceil(now + timedelta(minutes=params.reservation_period))
    for lease in _request("GET", f"{api}/leases", token=token):
        if lease["slice_name"] != params.r2lab_slice:
            continue
        t_from, t_until = datetime.fromisoformat(lease["t_from"]), datetime.fromisoformat(lease["t_until"])
        if t_from <= now < t_until:
            if t_until >= end:
                return f"lease {lease['id']} of {params.r2lab_slice} kept (until {t_until:%H:%M} UTC)"
            start = t_until
    body = {
        "resource_id": 1,  # R2Lab
        "slice_name": params.r2lab_slice,
        "t_from": start.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "t_until": end.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    try:
        lease = _request("POST", f"{api}/leases", body, token=token)
    except urllib.error.HTTPError as exc:
        if exc.code == 409:
            raise TestbedBusy(f"R2Lab not reserved: {exc.read().decode(errors='replace')}") from exc
        raise
    lease_id = lease.get("id") if isinstance(lease, dict) else None
    return f"lease {lease_id} of {params.r2lab_slice} from {start:%H:%M} to {end:%H:%M} UTC"


def power_off_r2lab(params: Any) -> None:
    """Power the whole of R2Lab off with the radio API (what the reserve role of IFRAN does after the lease)."""
    base_url = str(params.base_url).rstrip("/")
    token = params.token
    if not token:
        token_params = params.token_params
        token = _request("POST", f"{base_url}/token/{token_params.infra}", token_params.input_body)["access_token"]
    # takes minutes: same timeout as IFRAN
    _request("POST", f"{base_url}/power/r2lab-all/power_off", token=token, timeout=300)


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
    print(await asyncio.to_thread(lease_r2lab, _r2lab_params(prov)))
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


async def provision_testbed(prov: Any) -> None:
    """
    Provision the nodes while R2Lab is powered off, then the RUs and UEs.

    The RUs and UEs wait for the power-off, which would turn them off again. Both first steps are awaited to the end,
    even when one fails, so that the saved models are complete.
    """
    results = await asyncio.gather(
        asyncio.to_thread(power_off_r2lab, _r2lab_params(prov)),
        prov.provision_nodes(),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    model = prov.deployment_model
    await prov.provision(resources=[*model.rus, *model.ues])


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
