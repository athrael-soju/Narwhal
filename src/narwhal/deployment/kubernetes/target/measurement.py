"""Measurement stages of the Kubernetes target, from cache capture to the fleet limits."""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from narwhal.files import digest as file_digest
from narwhal.files import write_private

from ...capacity import cache_groups, fabric
from ...launch_engine.backend import (
    CacheRegistration,
    engine_backend,
    launcher,
    plan_launcher,
)
from ...launch_engine.evidence import write_json
from ...pipeline import target_stages
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...spec.inputs import settings
from ...spec.role_env import (
    HELPER_DIRECTORY,
    helpers,
    read_environment,
)
from .. import jobs, placement
from ..inputs import (
    STATE,
)
from . import job_shell

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


ROUTER_HOME = "/narwhal-router"


class Measurement:
    """Stages that measure the engines and the fabric and derive the fleet limits."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment
        self._fabric: tuple[str, fabric.Fabric] | None = None

    def cache_capture(self, context: StageContext) -> Outcome:
        """Capture the cache layout published by an engine and return its geometry digest."""
        role = context.instance
        self.deployment.engine_stages.published(context, role, "published")
        source = context.directory / "published" / "cache-layout.json"
        if not source.is_file():
            raise ValueError(f"{role}: the sidecar's attestation holds no cache-layout.json")
        write_private(context.directory / "cache-layout.json", source.read_bytes())
        layout = context.directory / "cache-layout.json"
        return Outcome({"cache_geometry": cache_groups.geometry_digest(layout)})

    def transfer_measure(self, context: StageContext) -> Outcome:
        """Measure a KV handoff from an engine to its peer and return the geometry digest."""
        env = self.deployment.stage_env()
        package = self.deployment.package()
        engines, peers, prompt = fabric.measure_handoffs(
            self.deployment.nodes.hosts(), {"remote_dir": jobs.REMOTE_DIR}, package, env
        )
        role = context.instance
        engine = engines[role]
        node = engine.host.id
        files = {
            f"runs/deployment/.env.{role}": self.deployment.engine_stages.job_env(
                read_environment(package / node / f".env.{role}"), credential=True
            ),
            f"config/engine-launch.{role}.json": (
                package / node / f"engine-launch.{role}.json"
            ).read_bytes(),
        }
        backend = launcher(self.deployment.env.get("NARWHAL_ENGINE_BACKEND"))
        for helper in helpers(backend):
            files[f"{HELPER_DIRECTORY}/{helper.name}"] = (package / node / helper.name).read_bytes()
        shell = job_shell.JobShell(self.deployment, context, kind="transfer-measure", files=files)
        digest = fabric.measure_transfer(
            engine,
            engines[peers[role]],
            shell,
            jobs.REMOTE_DIR,
            prompt,
            context.directory / "transfer",
        )
        return Outcome({"handoff_geometry": digest})

    def cache_groups(self, context: StageContext) -> None:
        """Group the engines by their captured cache layouts and transfers."""
        layouts, transfers = cache_groups.captured(
            context, self.deployment.env.get("NARWHAL_ENGINE_BACKEND"), self.deployment.engines()
        )
        cache_groups.derive(
            self.deployment.recorded("discover") / "config" / "engine-launch.json",
            layouts,
            transfers,
            self.deployment.package(),
            context.directory,
        )

    def fabric_plan(self) -> fabric.Fabric:
        """Fabric test plan for the current cache groups."""
        groups = self.deployment.recorded("cache-groups") / cache_groups.EVIDENCE
        cache = file_digest(groups)
        if self._fabric is None or self._fabric[0] != cache:
            env = self.deployment.stage_env()
            plan = fabric.load(
                self.deployment.nodes.hosts(),
                {"remote_dir": "/tmp"},
                self.deployment.package(),
                env,
                groups,
            )
            self._fabric = (cache, plan)
        return self._fabric[1]

    def fabric_budget(self, context: StageContext) -> None:
        """Write the fabric budget of a cache group."""
        plan = self.fabric_plan()
        group = next(group for group in plan.groups if group.name == context.instance)
        launch = plan.engines[group.name].launch.read_bytes()
        model = job_shell.model_config(self.deployment, group.name)
        fabric.write_budget(plan, group, model, launch, context.directory / "budget")

    def fabric_edge(self, context: StageContext) -> Outcome:
        """Measure one directed fabric edge with Jobs on its two nodes."""
        plan = self.fabric_plan()
        return Outcome(
            fabric.edge_stage(
                plan,
                job_shell.JobShell(self.deployment, context),
                context,
                self.deployment.directory,
            )
        )

    def attest_capture(self, context: StageContext) -> Outcome:
        """Capture the attestation of an engine and check its cache layout against its group."""
        role = context.instance
        self.deployment.engine_stages.published(context, role, "attestation")
        self._representative_check(context, role)
        return target_stages.attestation_outcome(
            context.directory / "attestation" / "engine-attestation.json", role
        )

    def _representative_check(self, context: StageContext, role: str) -> None:
        expected = cache_groups.representative_layout(context, role)
        if expected is None:
            return
        plan = placement.read_json(
            self.deployment.recorded("engine-prepare", role) / "launch" / "launch.json"
        )
        engine = plan_launcher(plan)
        if not isinstance(engine, CacheRegistration):
            raise ValueError(
                f"{role}: {engine_backend(plan.get('engine')).label} engines register no cache "
                "layout to match a representative's"
            )
        source = context.directory / "attestation" / "cache-layout.json"
        layout = engine.cache_layout(source)
        if layout != expected:
            raise jobs.GateFailed(
                self.deployment.node(role),
                f"{role} attestation",
                1,
                f"Resolved layout {layout} differs from the representative's {expected}",
                source,
            )

    def finalize_fleet(self, context: StageContext) -> None:
        """Finalize the fleet file on the state volume in a Job."""
        work = self.deployment.state_dir(context)
        fleet = (self.deployment.package() / "fleet.json").read_bytes()
        self.deployment.gates.narwhal_gate(
            context,
            "finalize-fleet",
            f"mkdir -p {work}\ninstall -m 600 /tmp/narwhal-in/fleet.json {work}/fleet.json\n"
            "python -m narwhal.deployment.attestation_contract.cli finalize-fleet "
            f"--fleet {work}/fleet.json\n",
            {"host/": work},
            {"fleet.json": fleet},
            state={jobs.on_state(work): True},
        )

    def profile(self, context: StageContext) -> None:
        """Profile the engines in a Job that writes to the state volume."""
        values = settings(self.deployment.env)
        work = self.deployment.state_dir(context)
        fleet = target_stages.profile_fleet(
            context.outputs("finalize-fleet") / "host" / "fleet.json", work, self.deployment.env
        )
        args = target_stages.profile_args(
            values,
            f"{work}/fleet.json",
            f"{work}/profiling-limits.json",
            self.deployment.env.get("NARWHAL_ENGINE_BACKEND"),
        )
        self.deployment.gates.narwhal_gate(
            context,
            "profile",
            f"mkdir -p {work}\ncp /tmp/narwhal-in/fleet.json /tmp/narwhal-in/profiling-limits.json "
            f"{work}/\n{jobs.fresh(work, 'profiles.json', 'profiles.samples.json')}"
            f"{shlex.join(args)}\n",
            {"host/": work},
            {
                "fleet.json": (json.dumps(fleet, indent=2) + "\n").encode(),
                "profiling-limits.json": (
                    self.deployment.package() / "profiling-limits.json"
                ).read_bytes(),
            },
            state={jobs.on_state(work): True},
        )

    def calibrate(self, context: StageContext) -> None:
        """Calibrate the first-token time in a Job that writes to the state volume."""
        values = settings(self.deployment.env)
        work = self.deployment.state_dir(context)
        source = context.outputs("profile") / "host" / "fleet.json"
        earlier = target_stages.calibration_base(context, values, source)
        args = target_stages.calibrate_args(
            values,
            f"{work}/fleet.json",
            f"{work}/first-token-calibration.json",
            None
            if earlier is None
            else f"{self._state_of(context, earlier)}/first-token-calibration.json",
        )
        self.deployment.gates.narwhal_gate(
            context,
            "calibrate",
            f"mkdir -p {work}\ncp /tmp/narwhal-in/fleet.json {work}/\n"
            f"{jobs.fresh(work, 'first-token-calibration.json')}{shlex.join(args)}\n",
            {"host/": work},
            {"fleet.json": source.read_bytes()},
            state={jobs.on_state(work): True},
        )

    def fleet_limits(self, context: StageContext) -> None:
        """Write the limits into the fleet file and copy it and the profiles to the state volume."""
        values = settings(self.deployment.env)
        profiled = context.outputs("profile") / "host"
        calibrated = context.outputs("calibrate") / "host"
        work = self.deployment.state_dir(context)
        fleet, candidate, _ = target_stages.limits_fleet(
            context, values, self.deployment.env, work, f"{ROUTER_HOME}/router-state.json"
        )
        engine = fleet["engine"]
        write_json(context.directory / "fleet.json", fleet)
        files = {"fleet.json": (context.directory / "fleet.json").read_bytes()}
        folders = {"first-token-calibration.json": calibrated}
        for name in target_stages.LIMITS_FILES[1:]:
            files[name] = (folders.get(name, profiled) / name).read_bytes()
            write_private(context.directory / name, files[name])
        sources = {
            name: f"{self._state_of(context, folders.get(name, profiled).parent)}/{name}"
            for name in target_stages.LIMITS_FILES[1:]
        }
        pins = "".join(
            f"{hashlib.sha256(files[name]).hexdigest()}  {work}/{name}\n" for name in sorted(files)
        )
        copies = " ".join(f"{work}/{name}" for name in sorted(files))
        script = (
            f"mkdir -p {work}\ncp /tmp/narwhal-in/fleet.json {work}/\n"
            + "".join(f"cp {source} {work}/{name}\n" for name, source in sources.items())
            + f"sha256sum --check --strict --quiet <<'EOF'\n{pins}EOF\nchmod 644 {copies}\n"
        )
        self.deployment.gates.narwhal_gate(
            context,
            "state",
            script,
            {"state/fleet.json": f"{work}/fleet.json"},
            {"fleet.json": files["fleet.json"]},
            state={
                jobs.on_state(work): True,
                **{jobs.on_state(source.rpartition("/")[0]): False for source in sources.values()},
            },
        )
        self.deployment.announce(
            f"fleet-limits: first-token deadline {engine['first_token_timeout_s']}s from the "
            f"calibrated candidate {candidate}s"
        )

    def _state_of(self, context: StageContext, directory: Path) -> str:
        relative = directory.relative_to(context.run_directory).as_posix()
        return f"{STATE}/deploy/{context.run_id}/{relative}"

    def limits_file(self, context: StageContext) -> str:
        """Path of the fleet file written by fleet-limits, relative to the state volume."""
        relative = context.outputs("fleet-limits").relative_to(context.run_directory).as_posix()
        return f"deploy/{context.run_id}/{relative}/fleet.json"
