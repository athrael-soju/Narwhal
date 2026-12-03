"""Measurement stages on SSH hosts: cache, fabric, inventory, attestation, profile, limits."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from narwhal.files import digest as file_digest
from narwhal.files import write_private

from ... import remote
from ...attestation_contract.capture import PUBLISHED
from ...capacity import cache_groups, fabric
from ...pipeline import target_stages
from ...pipeline.deploy_graph import (
    ROUTER,
)
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...spec.inputs import (
    node_number,
    settings,
)
from ...spec.role_env import read_environment
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


_PUBLISHED_ATTEMPT = (
    "import sys; from pathlib import Path; "
    "from narwhal.deployment.attestation_contract.capture import published_attempt; "
    "print(published_attempt(Path(sys.argv[1])))"
)


class Measurement:
    """Measurement stages on SSH hosts: cache, fabric, inventory, attestation, profile, limits."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def cache_capture(self, context: StageContext) -> Outcome:
        """Capture the live cache layout and record its geometry: the `cache-capture` stage."""
        role = context.instance
        launch = self.deployment.launch(context, role)
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "capture the live cache layout",
            f"narwhal-engine capture-cache --run {shlex.quote(launch)}",
            returns={"cache-layout.json": f"{launch}/cache-layout.json"},
            workdir=False,
        )
        layout = context.directory / "cache-layout.json"
        return Outcome({"cache_geometry": cache_groups.geometry_digest(layout)})

    def transfer_measure(self, context: StageContext) -> Outcome:
        """Measure one engine's KV handoff to its peer: the `transfer-measure` stage."""
        env, remote_dir, package = self.deployment.package_of(context)
        hosts = ssh_target.load_hosts(Path(env["NARWHAL_HOSTS"]), env)
        location = {"remote_dir": remote_dir}
        engines, peers, prompt = fabric.measure_handoffs(hosts, location, package, env)
        role = context.instance
        digest = fabric.measure_transfer(
            engines[role],
            engines[peers[role]],
            self.deployment.image_ssh(context, env),
            remote_dir,
            prompt,
            context.directory / "transfer",
        )
        return Outcome({"handoff_geometry": digest})

    def cache_groups(self, context: StageContext) -> None:
        """Group the engines by captured cache layouts and transfers: the `cache-groups` stage."""
        env, _, package = self.deployment.package_of(context)
        layouts, transfers = cache_groups.captured(
            context, env.get("NARWHAL_ENGINE_BACKEND"), self.deployment.engines()
        )
        cache_groups.derive(
            Path(env["NARWHAL_LAUNCH_CONFIG"]), layouts, transfers, package, context.directory
        )

    def _fabric_of(self, context: StageContext) -> tuple[fabric.Fabric, dict[str, str]]:
        env, remote_dir, package = self.deployment.package_of(context)
        groups = context.outputs("cache-groups") / cache_groups.EVIDENCE
        return self.deployment.fabric_plan(env, remote_dir, package, groups), env

    def fabric_budget(self, context: StageContext) -> None:
        """Measure one cache group's fabric budget: the `fabric-budget` stage."""
        plan, env = self._fabric_of(context)
        group = next(group for group in plan.groups if group.name == context.instance)
        shell = self.deployment.image_ssh(context, env)
        fabric.group_budget(plan, shell, group, context.directory / "budget")

    def fabric_edge(self, context: StageContext) -> Outcome:
        """Measure one fabric edge: the `fabric-edge` stage."""
        plan, env = self._fabric_of(context)
        shell = self.deployment.image_ssh(context, env, rdma=True)
        return Outcome(fabric.edge_stage(plan, shell, context, self.deployment.directory))

    def fleet_inventory(self, context: StageContext) -> None:
        """Check that the router's fleet names every engine and resolves each of its URLs."""
        env, remote_dir, package = self.deployment.package_of(context)
        host = self.deployment.host(context.instance)
        fleet_path = package / host.id / "fleet.local.json"
        fleet = ssh_target.read_json(fleet_path)
        router = read_environment(
            package / host.id / f".env.{self.deployment.router_role(host.id)}"
        )
        problems = []
        engines = {f"n{node_number(role)}" for role in self.deployment.engines()}
        listed = {engine["iid"] for engine in fleet["engines"]}
        if listed != engines:
            problems.append(
                f"the fleet lists engines {sorted(listed)}, and the launch records "
                f"{sorted(engines)}"
            )
        for engine in fleet["engines"]:
            for field in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", engine.get(field, ""))
                if reference and not router.get(reference[1]):
                    problems.append(
                        f"{engine['iid']} {field} {reference[1]} is unset in .env.router"
                    )
        installed = (
            ssh_target.SSH(env, context.directory / "logs")
            .run(
                host,
                context.stage,
                "read the installed fleet",
                f"cd {shlex.quote(remote_dir)} && sha256sum runs/deployment/fleet.json",
            )
            .split()[0]
        )
        if installed != file_digest(fleet_path):
            problems.append(
                "runs/deployment/fleet.json on the router host differs from the one the images "
                "stage copied; restore it, or run images again"
            )
        if problems:
            raise ValueError("; ".join(problems))
        ssh_target.write_json(
            context.directory / "inventory.json",
            {
                "engines": sorted(listed),
                "model": fleet["model"],
                "roles": {engine["iid"]: engine.get("role") for engine in fleet["engines"]},
                "fleet_sha256": installed,
            },
        )

    def attest_capture(self, context: StageContext) -> Outcome:
        """Capture the engine's attestation and copy it back: the `attest-capture` stage."""
        role = context.instance
        launch = self.deployment.launch(context, role)
        quoted = shlex.quote(launch)
        argument = ""
        if (layout := cache_groups.representative_layout(context, role)) is not None:
            argument = f" --representative-layout {shlex.quote(layout)}"
        cli = "python -m narwhal.deployment.attestation_contract.cli"
        command = f"{{ test -e {quoted}/{PUBLISHED} || {cli} capture --run {quoted}{argument}; }}"
        published = f'"$(python -c {shlex.quote(_PUBLISHED_ATTEMPT)} {quoted})"'
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "capture the attestation",
            command,
            returns={PUBLISHED: f"{launch}/{PUBLISHED}"},
            workdir=False,
        )
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "read the published attestation",
            ssh_target.or_fail(
                f"cp -R {published} {shlex.quote(self.deployment.remote(context))}/attestation",
                f"cannot copy the published attestation of {launch}",
            ),
            returns={"attestation/": f"{self.deployment.remote(context)}/attestation"},
        )
        return target_stages.attestation_outcome(
            context.directory / "attestation" / "engine-attestation.json", role
        )

    def finalize_fleet(self, context: StageContext) -> None:
        """Finalize the fleet contract on the router host: the `finalize-fleet` stage."""
        work = shlex.quote(self.deployment.remote(context))
        self.deployment.routers.router_step(
            context,
            "finalize the fleet contract",
            "{ "
            + ssh_target.or_fail(
                f"install -m 600 runs/deployment/fleet.json {work}/fleet.json",
                "cannot copy runs/deployment/fleet.json into the attempt directory",
            )
            + " && python -m narwhal.deployment.attestation_contract.cli finalize-fleet "
            f"--fleet {work}/fleet.json; }}",
        )

    def profile(self, context: StageContext) -> None:
        """Profile the fleet's engines from the router host: the `profile` stage."""
        values = settings(self.deployment.env)
        work = self.deployment.remote(context)
        fleet = target_stages.profile_fleet(
            context.outputs("finalize-fleet", self.deployment.primary()) / "host" / "fleet.json",
            work,
        )
        draft = context.directory / "fleet.json"
        ssh_target.write_json(draft, fleet)
        env, _, _ = self.deployment.package_of(context)
        args = target_stages.profile_args(
            values,
            f"{work}/fleet.json",
            "runs/deployment/profiling-limits.json",
            env.get("NARWHAL_ENGINE_BACKEND"),
        )
        self.deployment.routers.router_step(
            context,
            "profile the idle engines",
            shlex.join(args),
            {"fleet.json": draft},
            self.deployment.primary(),
        )

    def calibrate(self, context: StageContext) -> None:
        """Calibrate the first-token deadline on the primary router host: the `calibrate` stage."""
        values = settings(self.deployment.env)
        source = context.outputs("profile") / "host" / "fleet.json"
        work = self.deployment.remote(context)
        upload = {"fleet.json": source}
        earlier = target_stages.calibration_base(context, values, source)
        if earlier is not None:
            upload["calibration-base.json"] = earlier / "host" / "first-token-calibration.json"
        self.deployment.routers.router_step(
            context,
            "calibrate the first-token deadline",
            shlex.join(
                target_stages.calibrate_args(
                    values,
                    f"{work}/fleet.json",
                    f"{work}/first-token-calibration.json",
                    None if earlier is None else f"{work}/calibration-base.json",
                )
            ),
            upload,
            self.deployment.primary(),
        )

    def fleet_limits(self, context: StageContext) -> None:
        """Write the SLO targets, deadline and calibration into every router's fleet file.

        A fleet that sets no SLO targets gets preflight's figures, kept in `SLO_EVIDENCE`.
        """
        values = settings(self.deployment.env)
        env, remote_dir, _ = self.deployment.package_of(context)
        routers = ssh_target.Topology(self.deployment).instances(ROUTER)
        profiled = context.outputs("profile") / "host"
        calibrated = context.outputs("calibrate") / "host"
        work = self.deployment.remote(context)
        fleet, candidate, targets = target_stages.limits_fleet(
            context, values, self.deployment.env, work, f"{work}/router-state.json"
        )
        engine = fleet["engine"]
        ssh_target.write_json(context.directory / "fleet.json", fleet)
        folders = {"first-token-calibration.json": calibrated}
        copies = {
            name: folders.get(name, profiled) / name for name in target_stages.LIMITS_FILES[1:]
        }
        for name, source in copies.items():
            write_private(context.directory / name, source.read_bytes())
        ssh = self.deployment.ssh(context, env)
        for router in routers:
            host = self.deployment.host(router)
            for name in ("fleet.json", *copies):
                remote.upload(
                    ssh,
                    host,
                    context.stage,
                    context.directory / name,
                    f"{remote_dir}/{work}/{name}",
                )
        self.deployment.announce(
            f"fleet-limits: first-token deadline {engine['first_token_timeout_s']}s from the "
            f"calibrated candidate {candidate}s; {targets.text()}"
        )

    def limits_path(self, context: StageContext) -> str:
        """Return the host path of the fleet file that fleet-limits wrote."""
        relative = context.outputs("fleet-limits").relative_to(context.run_directory)
        return f"runs/deploy/{context.run_id}/{relative}/fleet.json"
