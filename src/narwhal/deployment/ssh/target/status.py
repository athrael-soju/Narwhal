"""The deployment status a run publishes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ... import remote
from ...pipeline import deployment_status
from ...pipeline.commands import RemoteError, RemoteTimeout
from ...pipeline.deploy_graph import (
    DEPLOY_GRAPH,
    ROUTER,
    TRIAL_STAGE,
)
from ...pipeline.run_record import PASSED, key
from ...provision import images
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


class Status:
    """The deployment status a run publishes."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def publish_status(self) -> list[str]:
        """Write the run's status beside its record and upload it to every router host.

        Best effort: return a warning for each host that the upload missed.
        """
        from ...pipeline import run_record

        try:
            record = run_record.read(self.deployment.directory)
        except (OSError, ValueError):
            return []
        local = self.deployment.directory / deployment_status.LOCAL_NAME
        try:
            previous = ssh_target.read_json(local) if local.is_file() else None
            last = TRIAL_STAGE if record.get("until") == TRIAL_STAGE else ssh_target.LAST_STAGE
            status = deployment_status.build(
                record,
                self.deployment.directory,
                DEPLOY_GRAPH.order(),
                last,
                self.deployment.env.get("NARWHAL_FLEET_NAME", ""),
                "ssh",
                previous,
            )
        except (OSError, ValueError, LookupError, TypeError) as error:
            return [f"the deployment status could not be built: {error}"]
        staged = local.with_name(local.name + ".tmp")
        staged.unlink(missing_ok=True)
        ssh_target.write_json(staged, status)
        staged.replace(local)
        try:
            remote_dir = images.remote_dir(record["run_id"])
            rolled = all(
                record["stages"].get(key("roles", host.id), {}).get("status") == PASSED
                for host in self.deployment.hosts()
            )
        except (OSError, ValueError, KeyError):
            return []
        if not rolled:
            return []
        warnings = []
        ssh = self.deployment.live_ssh()
        for router in ssh_target.Topology(self.deployment).instances(ROUTER):
            host = self.deployment.host(router)
            try:
                remote.replace(
                    ssh,
                    host,
                    "deployment-status",
                    local,
                    f"{remote_dir}/{deployment_status.HOST_PATH}",
                )
            except (RemoteError, RemoteTimeout, OSError, ValueError) as error:
                warnings.append(f"{host.id}: the deployment status was not uploaded: {error}")
        return warnings

    def recorded_entry(self, stage: str, instance: str) -> dict[str, Any]:
        """Return the run record's entry for `stage` and `instance`."""
        from ...pipeline import run_record

        entry: dict[str, Any] = run_record.read(self.deployment.directory)["stages"][
            key(stage, instance)
        ]
        return entry
