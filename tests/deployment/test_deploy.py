"""`narwhal deploy plan|run|status|down` over the whole graph, against stubbed hosts and engines."""

import contextlib
import dataclasses
import hashlib
import io
import itertools
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import ANY, patch

import yaml

from narwhal.deployment import (
    deploy,
    discovery,
    feasibility,
    hosts,
    images,
    listen_ports,
    release_manifest,
    remote,
    run_record,
    supervision,
)
from narwhal.deployment.launch_engine.runtime import digest
from narwhal.dev import cli
from narwhal.observability.stack.start import cli as stack_cli
from narwhal.profiling.calibration import MIN_SAMPLES_PER_GROUP
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN
from tests.deployment import deploy_hosts, fleet_files, test_release_manifest
from tests.deployment.deploy_hosts import Fleet

ENGINES = ("engine-1", "engine-2")
# The real manifest check, which the stubbed hosts replace with the fleet's own manifest.
RESOLVE = release_manifest.resolve
# The real step runner, which the stubbed hosts replace.
RUN_STEP = remote.run
EDGES = ("node-1-to-node-2", "node-2-to-node-1")
# The primary router's host, then the standby's.
ROUTERS = ("node-1", "node-2")
UNITS = 5


def assert_stack_accepts(test: unittest.TestCase, command: str) -> None:
    """Start the monitoring stack from the stage's command line, up to its containers.

    The stack's own option parser and target contract read the arguments, with only the
    listener variables the stage sets in the environment, as on the router host.
    """
    words = shlex.split(command)
    module = words.index("narwhal.observability.stack.start.cli")
    listeners = dict(word.split("=", 1) for word in words[1 : words.index("python")])
    stderr = io.StringIO()
    with (
        patch.dict(os.environ, listeners, clear=True),
        patch.object(stack_cli, "compose_problem", return_value=None),
        patch.object(stack_cli, "start") as start,
        contextlib.redirect_stderr(stderr),
    ):
        code = stack_cli.main(words[module + 1 :])
    test.assertEqual(code, 0, stderr.getvalue())
    start.assert_called_once()


HOSTS = ("node-1", "node-2")
# The topology probe `discover` runs on each engine host, and `plan` before it.
PROBE = "inspect GPUs, interfaces and HCAs"


def every_stage() -> set[str]:
    keys = {"discover", "cache-groups", "profile", "calibrate", "fleet-limits"}
    keys |= {"witness-start", "load-balancer", "monitoring"}
    keys |= {f"access[{host}]" for host in ("node-1", "node-2")}
    keys |= {f"images[{host}]" for host in ("node-1", "node-2")}
    keys |= {f"roles[{host}]" for host in ("node-1", "node-2")}
    for stage in (
        "engine-inspect",
        "engine-prepare",
        "engine-check",
        "engine-start",
        "engine-probe",
        "cache-capture",
        "attest-capture",
        "sidecar-start",
        "sidecar-verify",
    ):
        keys |= {f"{stage}[{engine}]" for engine in ENGINES}
    keys |= {"fabric-budget[engine-1]"} | {f"fabric-edge[{edge}]" for edge in EDGES}
    for stage in ("fleet-inventory", "finalize-fleet", "preflight", "router-start"):
        keys |= {f"{stage}[{host}]" for host in ROUTERS}
    return keys


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.fleet = Fleet(self.root)
        self.run = self.fleet.run_directory
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.fleet.patched())
        self.env = dict(self.fleet.env)
        stack.enter_context(patch.dict(os.environ, self.env, clear=True))
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def deploy(self, action: str, *args: str) -> tuple[int, dict]:
        out = io.StringIO()
        self.stderr = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.stderr):
            code = fleet_files.main(
                ["deploy", action, "--run", str(self.run), *args, "--format", "json"]
            )
        return code, json.loads(out.getvalue())

    def ran(self, result: dict) -> set[str]:
        return set(result["data"]["ran"])

    def test_a_fleet_file_sets_up_no_fleet_control(self):
        # A converted .env leaves out the fleet control service's inputs.
        control = {
            "NARWHAL_CONTROL_METRICS_URL": "http://127.0.0.1:8020",
            "NARWHAL_CONTROL_TOKEN": "synthetic-fleet-control-token",
        }
        with patch.dict(os.environ, control):
            code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        command = self.fleet.monitoring_command
        self.assertNotIn("NARWHAL_CONTROL_METRICS_URL", command)
        assert_stack_accepts(self, command)

    def test_the_monitoring_stage_sets_every_setting_over_the_role_file(self):
        # The stage sets each setting from the run's inputs, its default when unset, over the
        # router role file its step sources.
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        words = shlex.split(self.fleet.monitoring_command)
        listeners = dict(word.split("=", 1) for word in words[1 : words.index("python")])
        self.assertEqual(listeners["NARWHAL_GRAFANA_BIND_ADDRESS"], "127.0.0.1")
        self.assertEqual(listeners["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"], "127.0.0.1:9090")
        self.assertEqual(listeners["NARWHAL_ALERTMANAGER_URL"], "")
        self.assertIn("NARWHAL_FLEET_NAME", listeners)
        # `make observe`'s targets origin, in the role file, does not reach the stage.
        self.assertEqual(listeners["NARWHAL_TARGETS_URL"], "")
        assert_stack_accepts(self, self.fleet.monitoring_command)

    def test_a_changed_role_setting_copies_the_role_files_again_and_keeps_the_fleet(self):
        # The router role files hold these settings for a shell or a stack started by hand on
        # the host, so each change reruns `roles` on every host, beside the stages that read it.
        self.deploy("run")
        roles = {f"roles[{host}]" for host in HOSTS}
        starts = self.fleet.calls["start router"]
        first = deploy.recorded_roles(self.run)
        os.environ["NARWHAL_TARGETS_URL"] = "http://192.0.2.9:8080"
        code, result = self.deploy("run")
        self.assertEqual((code, self.ran(result)), (0, roles), result)
        second = deploy.recorded_roles(self.run)
        self.assertNotEqual(first, second)
        os.environ["NARWHAL_ALERTMANAGER_URL"] = "http://192.0.2.9:9093"
        code, result = self.deploy("run")
        self.assertEqual((code, self.ran(result)), (0, roles | {"monitoring"}), result)
        self.assertNotEqual(second, deploy.recorded_roles(self.run))
        self.assertEqual(self.fleet.calls["start router"], starts)
        code, result = self.deploy("run")
        self.assertEqual((code, self.ran(result)), (0, set()), result)

    def test_every_image_a_host_runs_is_the_release_manifest_s(self):
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        release = self.fleet.release
        # Each host pulled what it lacked of the images it runs, by the manifest's references.
        self.assertEqual(
            sorted(self.fleet.pulled),
            sorted(
                [
                    ("node-1", name)
                    for name in ("haproxy", "narwhal-host", *deploy.images.MONITORING)
                ]
                + [("node-2", "narwhal-host")]
            ),
        )
        for host in ("node-1", "node-2"):
            attempt = self.run / run_record.read(self.run)["stages"][f"images[{host}]"]["directory"]
            found = json.loads((attempt / deploy.images.EVIDENCE).read_text())
            for name, image_id in found["images"].items():
                self.assertTrue(release.images[name].matches(image_id, found["platform"]), name)
        # Every step, supervised process and fabric sample ran in the host image the manifest
        # pins, by its ID.
        host_image = release.images["narwhal-host"].digest
        ran = {c.image for c in self.fleet.containers_run}
        ran |= {c.image for c in self.fleet.unit_containers.values()}
        self.assertEqual(ran, {host_image})
        self.assertTrue(self.fleet.unit_containers)
        # HAProxy runs by the ID the images stage checked, never pulled by its reference.
        command = self.fleet.steps["start HAProxy"].command
        self.assertIn("--pull never --user", command)
        self.assertIn(release.images["haproxy"].digest, command)
        self.assertNotIn(release.reference("haproxy"), command)

    def test_an_image_removed_from_a_host_is_pulled_again(self):
        self.assertEqual(self.deploy("run")[0], 0)
        reference = self.fleet.release.reference("narwhal-host")
        del self.fleet.present["node-2"][reference]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("images[node-2]", self.ran(result))
        self.assertNotIn("images[node-1]", self.ran(result))
        self.assertEqual(self.fleet.pulled.count(("node-2", "narwhal-host")), 2)

    def test_an_image_whose_id_the_manifest_does_not_record_stops_the_run(self):
        reference = self.fleet.release.reference("narwhal-host")
        self.fleet.foreign[reference] = "sha256:" + "0" * 64
        code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (4, "images[node-1]"), result)
        message = result["errors"][0]["message"]
        self.assertIn(f"narwhal-host {reference} has image ID sha256:{'0' * 64}", message)
        self.assertNotIn("engine-inspect[engine-1]", run_record.read(self.run)["stages"])

    def test_a_fleet_without_slo_targets_takes_those_fleet_limits_derives(self):
        del os.environ["NARWHAL_TTFT_S"], os.environ["NARWHAL_TPOT_S"]
        calls: list[dict] = []
        basis = {"first_token_budget_s": 1.5, "decode_engine": "engine-2", "token_interval_s": 0.04}
        derived = feasibility.Targets(3.0, 0.08, 0.05, feasibility.DERIVED, basis)

        def slo_targets(fleet: dict, **arguments: Any) -> feasibility.Targets:
            # The deadline is set before the targets are derived from it.
            calls.append({"deadline": fleet["engine"]["first_token_timeout_s"], **arguments})
            return derived

        with patch.object(feasibility, "slo_targets", slo_targets):
            code, _ = self.deploy("run")
        self.assertEqual(code, 0, self.stderr.getvalue())
        (call,) = calls
        self.assertEqual((call["ttft_s"], call["tpot_s"]), (None, None))
        self.assertEqual(call["deadline"], 1.75)
        self.assertEqual(call["calibration"], {"candidate_deadline_s": 1.5})
        self.assertEqual(call["profiles"].name, "profiles.json")
        attempt = self.run / "stages/fleet-limits/attempt-1"
        slo = json.loads((attempt / "fleet.json").read_text())["slo"]
        self.assertEqual(slo, derived.fleet())
        self.assertEqual(slo["origin"], "derived")
        evidence = json.loads((attempt / feasibility.SLO_EVIDENCE).read_text())
        self.assertEqual(evidence, json.loads(json.dumps(derived.evidence())))

    def test_run_reaches_a_ready_router_and_a_rerun_repeats_nothing(self):
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual(self.ran(result), every_stage())
        for name in ("sidecar-1", "sidecar-2"):
            self.assertEqual(self.fleet.calls[f"start {name}"], 1)
        self.assertEqual(self.fleet.calls["start router"], 2)
        self.assertEqual(len(self.fleet.units), UNITS)
        self.assertTrue(self.fleet.monitoring_up)
        command = self.fleet.monitoring_command
        for origin in ("http://10.0.0.1:8200", "http://10.0.0.2:8200"):
            self.assertIn(f"--sidecar-url {origin}", command)
        self.assertIn("NARWHAL_FLEET_NAME=fleet-a", command)
        self.assertIn("--targets-url http://10.0.0.1:8080", command)
        # The stage records the containers of its own fleet's Compose project, not another
        # fleet's stack on the same host.
        self.assertIn(
            "label=com.docker.compose.project=narwhal-observability-fleet-a",
            self.fleet.monitoring_listing,
        )
        assert_stack_accepts(self, command)
        self.assertIn("load-balancer", self.fleet.containers)
        fleet = json.loads((self.run / "stages/fleet-limits/attempt-1/fleet.json").read_text())
        self.assertEqual(
            fleet["slo"],
            {"ttft_s": 4.0, "tpot_s": 0.1, "router_overhead_s": 0.05, "origin": "configured"},
        )
        self.assertEqual(fleet["engine"]["first_token_timeout_s"], 1.75)
        self.assertTrue(
            fleet["engine"]["first_token_calibration_path"].endswith(
                "stages/fleet-limits/attempt-1/first-token-calibration.json"
            )
        )
        self.assertEqual(fleet["engine_contract"], {"engine": "contract"})
        uploaded = {
            target: json.loads(data)
            for target, data in self.fleet.uploads.items()
            if target.endswith("runs/deployment/deployment-status.json")
        }
        # One upload for each of the two router hosts.
        self.assertEqual(self.fleet.calls["upload deployment-status"], 2)
        (status,) = {json.dumps(document, sort_keys=True) for document in uploaded.values()}
        status = json.loads(status)
        self.assertEqual(status["schema"], "narwhal.deployment-status")
        self.assertEqual({stage["state"] for stage in status["stages"]}, {"passed"})
        self.assertIsNotNone(status["last_passed_at"])
        self.assertEqual(
            status["fabric"][0], {"edge": EDGES[0], "measured_gbps": 90.0, "budget_gbps": 1.0}
        )

        code, result = self.deploy("run")
        self.assertEqual((code, self.ran(result)), (0, set()))
        self.assertEqual(self.fleet.calls["images[node-1]"], 1)

    def reuse(self) -> tuple[int, dict]:
        """Stop the fleet, then deploy into a second run directory that reuses its evidence."""
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        first = self.run
        self.run = self.fleet.run_directory = self.root / "second"
        return self.deploy("run", "--reuse-from", str(first))

    def test_a_new_run_directory_reuses_the_profiles_and_calibration(self):
        self.deploy("run")
        first = run_record.read(self.run)
        code, result = self.reuse()
        self.assertEqual(code, 0, result)
        ran = self.ran(result)
        self.assertEqual(every_stage() - ran, {"profile", "calibrate"})
        self.assertEqual((self.fleet.calls["profile"], self.fleet.calls["calibrate"]), (1, 1))
        for stage in ("profile", "calibrate"):
            row = result["data"]["reuse"][stage]
            self.assertEqual((row["run_id"], row["reused"]), (first["run_id"], True))
        record = run_record.read(self.run)
        reused = record["stages"]["profile"]["reused"]
        self.assertEqual(reused["run_id"], first["run_id"])
        self.assertIn("host_fingerprint[engine-1]", reused["digests"])
        # The routers load the fleet limits of this run, built from the copied evidence.
        limits = self.run / record["stages"]["fleet-limits"]["directory"]
        profiles = self.run / record["stages"]["profile"]["directory"] / "host/profiles.json"
        self.assertEqual((limits / "profiles.json").read_bytes(), profiles.read_bytes())
        argv = self.fleet.argv["router"]
        self.assertTrue(
            argv[argv.index("--fleet") + 1].endswith(
                f"{record['stages']['fleet-limits']['directory']}/fleet.json"
            )
        )
        status = json.loads((self.run / "deployment-status.json").read_text())
        rows = {row["stage"]: row for row in status["stages"]}
        self.assertEqual(rows["profile"]["reused_from"], first["run_id"])
        self.assertEqual(rows["profile"]["state"], "passed")
        self.assertNotIn("reused_from", rows["fleet-limits"])
        self.assertEqual(status["profiled_at"], first["stages"]["profile"]["ended_at"])
        code, shown = self.deploy("status")
        self.assertEqual(code, 0, shown)
        listed = {row["stage"]: row for row in shown["data"]["stages"]}
        self.assertEqual(listed["calibrate"]["reused_from"], first["run_id"])
        self.assertNotIn("reused_from", listed["preflight[node-1]"])

    def test_new_hardware_reruns_the_profiles_and_calibration(self):
        self.deploy("run")
        self.fleet.gpus["engine-2"] = [{"id": "0", "name": "GPU", "uuid": "GPU-new"}]
        code, result = self.reuse()
        self.assertEqual(code, 0, result)
        self.assertTrue({"profile", "calibrate"} <= self.ran(result))
        row = result["data"]["reuse"]["profile"]
        self.assertEqual(row["mismatches"], ["host_fingerprint[engine-2] differs in gpus"])
        self.assertIsNone(run_record.read(self.run)["stages"]["profile"]["reused"])

    def test_plan_says_which_evidence_it_would_reuse_and_from_which_run(self):
        self.deploy("run")
        first = run_record.read(self.run)["run_id"]
        second = self.root / "second"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fleet_files.main(
                ["deploy", "plan", "--run", str(second), "--reuse-from", str(self.run)]
            )
        self.assertEqual(code, 0)
        line = next(row for row in out.getvalue().splitlines() if row.startswith("profile:"))
        self.assertIn(f"reuses run {first}'s evidence if", line)
        self.assertIn("binding[engine-1]", line)
        os.environ["NARWHAL_PROFILE_WARMUP_REQUESTS"] = "3"
        first_run, self.run = self.run, second
        code, result = self.deploy("plan", "--reuse-from", str(first_run))
        self.assertEqual(code, 0, result)
        rows = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertEqual(rows["profile"]["reuse"]["mismatches"], ["profiling differs"])
        self.assertEqual(rows["calibrate"]["reuse"]["mismatches"], [])
        self.assertFalse(second.exists())

    def test_run_tells_the_operator_about_a_stale_lock(self):
        self.deploy("run")
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        record = run_record.read(self.run)
        owner = {**run_record.owner(), "pid": ended.pid}
        record["lock"] = {"owner": owner, "acquired_at": time.time()}
        run_record.write(self.run, record)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["stale_lock"]["pid"], ended.pid)
        self.assertIn(
            f"narwhal: deploy run: this run found a stale lock of pid {ended.pid} of",
            self.stderr.getvalue(),
        )
        code, result = self.deploy("run")
        self.assertNotIn("stale_lock", result["data"])
        self.assertNotIn("stale lock", self.stderr.getvalue())

    def test_a_stopped_engine_is_prepared_again_and_readmitted_to_the_running_router(self):
        self.deploy("run")
        del self.fleet.containers["engine-2"]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.ran(result),
            {
                "engine-prepare[engine-2]",
                "engine-check[engine-2]",
                "engine-start[engine-2]",
                "engine-probe[engine-2]",
                "cache-capture[engine-2]",
                "attest-capture[engine-2]",
                "sidecar-start[engine-2]",
                "sidecar-verify[engine-2]",
                *(
                    f"{stage}[{host}]"
                    for stage in ("finalize-fleet", "preflight", "router-start")
                    for host in ROUTERS
                ),
            },
        )
        # Each host's instance readmits to the router that holds the lease, with the control token
        # from its role file rather than its command line. The second finds it serving.
        self.assertEqual(self.fleet.readmitted, [["n2"], ["n2"]])
        first, second = self.fleet.readmissions
        self.assertIn(". ./runs/deployment/.env.router && ", first)
        self.assertIn(". ./runs/deployment/.env.standby-router && ", second)
        for script in (first, second):
            self.assertIn("http://10.0.0.1:8000", script)
            self.assertNotIn(CONTROL_TOKEN, script)
        self.assertEqual(self.fleet.calls["start router"], 2)
        # The readmission measured the overhead on the router that controls the fleet again.
        self.assertEqual(self.fleet.calls["measure the router overhead"], 4)
        self.assertTrue(all("http://10.0.0.1:8000" in s for s in self.fleet.measured))
        # Each measurement warms the router up, then judges the median of five rounds.
        self.assertTrue(all("--rounds 5 --warmup 16" in s for s in self.fleet.measured))
        self.assertEqual(self.fleet.calls["start sidecar-2"], 2)

    def test_the_standbys_instance_readmits_through_the_router_that_controls_the_fleet(self):
        # node-2's router took the lease over. node-1's instance runs first, and its check
        # needs the restarted engines serving, as a held whole wave is not until readmitted.
        self.deploy("run")
        self.fleet.active_router = "node-2"
        del self.fleet.containers["engine-2"]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        first, second = self.fleet.readmissions
        self.assertIn(". ./runs/deployment/.env.router && ", first)
        self.assertTrue(all("http://10.0.0.2:8000" in s for s in (first, second)))
        self.assertEqual(self.fleet.readmitted, [["n2"], ["n2"]])
        self.assertIn("router-start: readmitting n2 through 10.0.0.2:8000", self.stderr.getvalue())

    def test_an_engine_restart_with_the_same_cache_geometry_keeps_the_groups_and_fabric(self):
        self.deploy("run")
        del self.fleet.containers["engine-2"]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = self.ran(result)
        self.assertIn("cache-capture[engine-2]", ran)
        # The fresh launch directory changed only the layout's plan digest.
        self.assertFalse({"cache-groups", "fabric-budget[engine-1]", *EDGES} & ran, ran)
        self.assertFalse(any(stage.startswith("fabric-edge") for stage in ran), ran)
        # A changed geometry still reruns them.
        del self.fleet.containers["engine-2"]
        self.fleet.kv_layout = "NHD"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertLessEqual({"cache-groups", "fabric-budget[engine-1]"}, self.ran(result))

    def test_an_engine_container_restarted_in_place_is_removed_before_the_new_start(self):
        # Docker restarted the recorded container: same ID, new start. It holds the engine's port
        # and GPUs, so the new start removes it first.
        self.deploy("run")
        cid, _ = self.fleet.containers["engine-2"]
        self.fleet.containers["engine-2"] = (cid, "2026-01-01T01:00:00Z")
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("engine-start[engine-2]", self.ran(result))
        self.assertIn(cid, self.fleet.removed)
        self.assertNotEqual(self.fleet.containers["engine-2"][0], cid)

    def test_an_engine_start_on_a_used_launch_directory_prepares_a_fresh_one_first(self):
        self.deploy("run")
        old = self.fleet.containers["engine-1"]
        # A changed check output reruns engine-start while engine-prepare holds.
        entry = run_record.read(self.run)["stages"]["engine-check[engine-1]"]
        (self.run / entry["directory"] / "checked.json").write_text('{"plan": "changed"}')
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = self.ran(result)
        self.assertLessEqual(
            {"engine-prepare[engine-1]", "engine-check[engine-1]", "engine-start[engine-1]"},
            ran,
        )
        self.assertEqual(self.fleet.calls["engine-prepare[engine-1]"], 2)
        self.assertEqual(self.fleet.calls["engine-start[engine-1]"], 2)
        self.assertEqual(self.fleet.calls["removed unrecorded"], 0)
        self.assertNotEqual(self.fleet.containers["engine-1"], old)
        record = run_record.read(self.run)["stages"]
        self.assertEqual(record["engine-start[engine-1]"]["attempt"], 3)
        self.assertEqual(record["engine-prepare[engine-1]"]["attempt"], 2)
        code, result = self.deploy("run")
        self.assertEqual((code, self.ran(result)), (0, set()))

    def resume_an_interrupted_start(self, point: str, *, exited: bool = False) -> None:
        """Interrupt the start of a freshly prepared engine at `point`, then run again.

        The next run resumes at that start, from the same checked launch directory. With `exited`,
        the container the interrupted start left exits before the next run.
        """
        self.deploy("run")
        # The engine stopped, so the next run prepares and checks a fresh launch directory.
        del self.fleet.containers["engine-1"]
        self.fleet.interrupt_start["engine-1"] = point
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        stages = run_record.read(self.run)["stages"]
        self.assertEqual(stages["engine-start[engine-1]"]["status"], "cancelled")
        checked = {
            name: (stages[name]["attempt"], self.fleet.calls[name])
            for name in ("engine-prepare[engine-1]", "engine-check[engine-1]")
        }
        self.assertEqual(checked["engine-prepare[engine-1]"], (2, 2))
        launch = self.fleet.launch_of("engine-1", run_record.read(self.run))
        left = self.fleet.used.get(launch) or self.fleet.strays.get(launch)
        self.assertEqual(left is None, point == "before create")
        if exited:
            del self.fleet.containers["engine-1"]
            self.fleet.exited[left] = "engine-1"

        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = result["data"]["ran"]
        self.assertEqual(ran[0], "engine-start[engine-1]", ran)
        self.assertFalse({"engine-prepare[engine-1]", "engine-check[engine-1]"} & set(ran), ran)
        stages = run_record.read(self.run)["stages"]
        self.assertEqual(
            {name: (stages[name]["attempt"], self.fleet.calls[name]) for name in checked},
            checked,
        )
        self.assertEqual(stages["engine-start[engine-1]"]["attempt"], 3)
        # The interrupted start left nothing behind: one container per engine, started from
        # the launch directory that was checked.
        self.assertEqual((self.fleet.strays, self.fleet.exited), ({}, {}))
        self.assertEqual(set(self.fleet.containers), {"engine-1", "engine-2", "load-balancer"})
        self.assertEqual(self.fleet.started_from["engine-1"], launch)
        if left is not None:
            self.assertIn(left, self.fleet.removed)
            self.assertNotEqual(self.fleet.containers["engine-1"][0], left)
        code, result = self.deploy("run")
        self.assertEqual((code, self.ran(result)), (0, set()))

    def test_a_start_interrupted_before_its_container_resumes_at_engine_start(self):
        self.resume_an_interrupted_start("before create")

    def test_a_start_interrupted_before_it_records_its_container_resumes_at_engine_start(self):
        self.resume_an_interrupted_start("created")

    def test_a_start_interrupted_after_it_records_its_container_resumes_at_engine_start(self):
        self.resume_an_interrupted_start("recorded")

    def test_a_start_whose_unrecorded_container_exited_resumes_at_engine_start(self):
        self.resume_an_interrupted_start("recorded", exited=True)

    def test_an_interrupted_first_start_resumes_without_preparing_again(self):
        self.fleet.interrupt_start["engine-1"] = "recorded"
        # One start at a time, so engine-1's is the only one the interruption leaves.
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        [left] = self.fleet.used.values()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["ran"][0], "engine-start[engine-1]")
        self.assertEqual(self.fleet.calls["engine-prepare[engine-1]"], 1)
        self.assertEqual(self.fleet.calls["engine-check[engine-1]"], 1)
        self.assertIn(left, self.fleet.removed)
        self.assertEqual(set(self.fleet.containers), {"engine-1", "engine-2", "load-balancer"})

    def test_an_unrecorded_start_whose_engine_gave_evidence_spends_its_launch(self):
        # A capture run by hand from the interrupted start's engine names that engine, so the
        # run removes it and prepares a fresh launch directory instead of starting again.
        self.deploy("run")
        del self.fleet.containers["engine-1"]
        self.fleet.interrupt_start["engine-1"] = "recorded"
        self.deploy("run")
        launch = self.fleet.launch_of("engine-1", run_record.read(self.run))
        left = self.fleet.used[launch]
        self.fleet.evidence[launch] = ["cache-layout.json"]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("engine-prepare[engine-1]", self.ran(result))
        self.assertEqual(self.fleet.calls["engine-prepare[engine-1]"], 3)
        self.assertEqual(self.fleet.calls["removed unrecorded"], 1)
        self.assertIn(left, self.fleet.removed)
        self.assertNotEqual(self.fleet.started_from["engine-1"], launch)
        self.assertEqual(set(self.fleet.containers), {"engine-1", "engine-2", "load-balancer"})

    def test_a_discovery_change_frees_the_engine_ports_before_inspecting_again(self):
        self.deploy("run")
        os.environ["NARWHAL_MODEL_DIR"] = "/models/other"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        pulled = {f"{stage}[{host}]" for stage in ("access", "images") for host in HOSTS}
        self.assertEqual(self.ran(result), every_stage() - pulled)
        self.assertEqual(len(self.fleet.units), UNITS)
        self.assertEqual(set(self.fleet.containers), {"engine-1", "engine-2", "load-balancer"})

    def test_discovery_inspects_each_host_in_the_host_image_with_its_accelerators(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        shell = self.fleet.discover_shell(hosts.SSH(dict(os.environ), self.root / "logs"))
        self.assertIsInstance(shell, remote.ImageShell)
        node = deploy.Deployment(self.run, dict(os.environ)).host("node-1")
        container = shell.containers(node)
        self.assertEqual(container.gpus, "auto")
        self.assertEqual(container.image, deploy_hosts.manifest().images["narwhal-host"].digest)

    def test_the_subcommands_run_alone_read_the_role_files_of_the_roles_stage(self):
        self.deploy("run", "--until", "discover")
        with self.assertRaisesRegex(ValueError, "no roles stage passed there"):
            deploy.recorded_roles(self.run)
        self.deploy("run")
        stages = run_record.read(self.run)["stages"]
        rolled = self.run / stages["roles[node-1]"]["directory"] / deploy.images.ROLES
        self.assertEqual(deploy.recorded_roles(self.run), rolled)
        self.assertTrue((rolled / "node-1").is_dir())

    def test_model_staging_writes_beside_each_model_directory_and_reads_nothing_else(self):
        self.deploy("run")
        deployment = deploy.Deployment(self.run, dict(os.environ))
        node = deployment.host("node-1")
        model = discovery.value(deployment.env, 1, "MODEL_DIR")
        stages = run_record.read(self.run)["stages"]
        imaged = self.run / stages["images[node-1]"]["directory"]
        staging = deployment.container(imaged, "Narwhal-deploy/x", node, staging=True)
        reading = deployment.container(imaged, "Narwhal-deploy/x", node)
        self.assertNotIn(model, staging.paths)
        self.assertIn(os.path.dirname(model.rstrip("/")), staging.writable)
        self.assertIn(model, reading.paths)
        self.assertEqual(reading.writable, ())

    def units(self) -> list[str]:
        """Each supervised container of the fake fleet, as its host and its name."""
        return sorted(u.split(":")[0] + ":" + u.rsplit("-", 1)[-1] for u in self.fleet.units)

    def test_a_witness_moved_to_another_host_stops_on_the_first(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("node-1:witness", self.units())
        # spec.ssh.lease.witnessHost moves the witness from node-1 to node-2.
        os.environ["NARWHAL_WITNESS_SSH"] = "deploy@h2"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("node-2:witness", self.units())
        self.assertNotIn("node-1:witness", self.units())
        code, result = self.deploy("down")
        self.assertEqual((code, self.units()), (0, []))

    def test_plan_names_the_run_a_fleet_ran_under_its_earlier_name(self):
        # The default run directory follows spec.ssh.monitoring.fleetName.
        self.run = self.fleet.run_directory = self.root / ".narwhal/runs/fleet-a"
        self.run.parent.mkdir(mode=0o700, parents=True)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        run_id = run_record.read(self.run)["run_id"]
        os.environ["NARWHAL_FLEET_NAME"] = "fleet-b"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fleet_files.main(["deploy", "plan", "--format", "json"])
        result = json.loads(out.getvalue())
        renamed = self.root / ".narwhal/runs/fleet-b"
        self.assertEqual(result["data"]["run"], str(renamed))
        self.assertIn(
            f"{self.run} holds run {run_id} on these engine hosts. {renamed} holds no run yet, "
            "as after a change of spec.ssh.monitoring.fleetName. The containers of that run can "
            f"hold the fleet's ports. Give --run {self.run} to continue that run, or stop it "
            f"first with narwhal deploy down --run {self.run}",
            result["data"]["notes"],
        )
        # Other hosts are another fleet's.
        os.environ["NARWHAL_NODE_2_SSH"] = "deploy@h9"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            fleet_files.main(["deploy", "plan", "--format", "json"])
        notes = json.loads(out.getvalue())["data"]["notes"]
        self.assertFalse([note for note in notes if str(self.run) in note], notes)

    def test_plan_names_a_witness_left_on_a_host_the_fleet_no_longer_names(self):
        os.environ["NARWHAL_WITNESS_SSH"] = "deploy@h3"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("witness:witness", self.units())
        run_id = run_record.read(self.run)["run_id"]
        # The fleet file drops the witness's host, so the witness moves to the balancer's host.
        del os.environ["NARWHAL_WITNESS_SSH"]
        note = (
            "the witness that the run started on witness may still run there, and the fleet file "
            f"no longer names that host; run `docker stop narwhal-{run_id}-witness && docker rm "
            f"narwhal-{run_id}-witness` on it to stop the process"
        )
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertIn(note, result["data"]["notes"])
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn(f"witness-start: {note}", self.stderr.getvalue())
        # No step reaches that host, so the witness it holds stays until stopped there.
        self.assertIn("witness:witness", self.units())
        self.assertIn("node-1:witness", self.units())

    def test_a_standby_moved_to_another_host_leaves_the_pair_s_lease(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            [u for u in self.units() if u.endswith(":router")], ["node-1:router", "node-2:router"]
        )
        os.environ["NARWHAL_STANDBY_ROUTER_SSH"] = "deploy@h3"
        os.environ["NARWHAL_STANDBY_ROUTER_URL"] = "http://10.0.0.3:8000"
        with patch.dict(deploy_hosts._ROUTER_HOSTS, {"10.0.0.3:8000": "standby-router"}):
            code, result = self.deploy("run")
            self.assertEqual(code, 0, result)
            # The router node-2 ran no longer stands by on the lease.
            self.assertEqual(
                [u for u in self.units() if u.endswith(":router")],
                ["node-1:router", "standby-router:router"],
            )
            # The run drops each stage of node-2's router from its record, so status and later
            # runs no longer see it.
            stages = run_record.read(self.run)["stages"]
            self.assertEqual(
                [name for name in stages if name.endswith("[node-2]")],
                ["access[node-2]", "images[node-2]", "roles[node-2]"],
            )
            code, result = self.deploy("status")
            self.assertEqual(code, 0, result["data"]["live"])
            self.assertNotIn("router_identity[node-2]", [r["key"] for r in result["data"]["live"]])
            code, result = self.deploy("down")
            self.assertEqual(code, 0, result)
            self.assertNotIn(
                ("router", "node-2"), [(p["name"], p["host"]) for p in result["data"]["processes"]]
            )

    def test_a_router_pair_the_fleet_drops_stops_with_its_load_balancer_and_witness(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        balancer = self.fleet.containers["load-balancer"][0]
        for name in (
            "NARWHAL_STANDBY_ROUTER_SSH",
            "NARWHAL_STANDBY_ROUTER_URL",
            "NARWHAL_LOAD_BALANCER_URL",
            "NARWHAL_WITNESS_URL",
        ):
            del os.environ[name]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.units(), ["node-1:1", "node-1:router", "node-2:2"])
        self.assertIn(balancer, self.fleet.removed)
        stages = run_record.read(self.run)["stages"]
        self.assertEqual(
            [name for name in stages if name.startswith(("router-start", "witness", "load"))],
            ["router-start[node-1]"],
        )
        code, result = self.deploy("status")
        self.assertEqual(code, 0, result)

    def test_a_load_balancer_moved_to_another_host_stops_on_the_first(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.balancer_of[0], "node-1")
        first = self.fleet.containers["load-balancer"][0]
        os.environ["NARWHAL_LOAD_BALANCER_SSH"] = "deploy@h2"
        os.environ["NARWHAL_LOAD_BALANCER_URL"] = "http://10.0.0.2:8080"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.balancer_of[0], "node-2")
        # The first host's HAProxy was removed by its recorded container, not left on its port.
        self.assertIn(first, self.fleet.removed)

    def test_a_host_named_like_an_engine_role_keeps_its_own_facts(self):
        # A host's facts take its ID as their instance; a host may be named engine-b.
        deployment = deploy.Deployment(self.run, dict(os.environ))
        named = [
            hosts.Host("engine-b", "NARWHAL_NODE_1_SSH", None, ("router", "engine-1")),
            hosts.Host("engine-2", "NARWHAL_NODE_2_SSH", None, ("engine-3",)),
        ]
        seen = []

        def probe(instance, recorded):
            seen.append(instance)
            return recorded

        with patch.object(deploy.Deployment, "hosts", lambda self: named):
            host_fact = deployment._hosted(probe)
            engine_fact = deployment._hosted(probe, role=True)
            for instance in ("engine-b", "engine-2"):
                recorded = {"host": instance}
                self.assertIs(host_fact(instance, recorded), recorded)
            # An engine's fact holds on the host that runs the role, and is gone elsewhere.
            self.assertIsNotNone(engine_fact("engine-1", {"host": "engine-b"}))
            self.assertIsNone(engine_fact("engine-1", {"host": "engine-2"}))
            self.assertIsNone(engine_fact("engine-3", {"host": "node-9"}))
        self.assertEqual(seen, ["engine-b", "engine-2", "engine-1"])

    def test_adding_a_router_pair_reruns_only_the_stages_that_read_the_routers(self):
        pair = {name: os.environ.pop(name) for name in PAIR_INPUTS}
        self.assertEqual(self.deploy("run")[0], 0)
        engine_stages = {"cache-groups", "fabric-budget[engine-1]", "profile", "calibrate"}
        engine_stages |= {f"fabric-edge[{edge}]" for edge in EDGES}
        engine_stages |= {name for name in every_stage() if "[engine-" in name}
        os.environ.update(pair)
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual(self.ran(result) & engine_stages, set())
        self.assertLessEqual(
            {"discover", "roles[node-1]", "fleet-limits", "router-start[node-2]", "load-balancer"},
            self.ran(result),
        )
        # An engine that moves to another host reruns the engine stages.
        os.environ["NARWHAL_NODE_2_SSH"] = os.environ["NARWHAL_NODE_1_SSH"]
        os.environ.update(SECOND_ENGINE_PORTS)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertLessEqual(
            {f"{stage}[engine-2]" for stage in ("engine-inspect", "engine-start")}, self.ran(result)
        )

    def test_an_engine_moved_to_another_host_rediscovers_before_the_role_files(self):
        # The stages read the inventory that discover wrote, not one derived again.
        with patch.object(deploy, "load_hosts", hosts.load_hosts):
            self.deploy("run")
            os.environ["NARWHAL_NODE_2_SSH"] = os.environ["NARWHAL_NODE_1_SSH"]
            # On one host, engine 2 takes ports of its own.
            os.environ.update(SECOND_ENGINE_PORTS)
            code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertLessEqual({"images[node-1]", "discover", "roles[node-1]"}, self.ran(result))
        self.assertEqual(self.fleet.calls["discover"], 2)
        discovered = self.run / run_record.read(self.run)["stages"]["discover"]["directory"]
        inventory = json.loads((discovered / "config/hosts.local.json").read_text())
        roles = {host["id"]: host["roles"] for host in inventory["hosts"]}
        self.assertEqual(roles["node-1"][:2], ["engine-1", "engine-2"])

    def test_status_records_a_restarted_sidecar_once_its_verification_passes(self):
        self.deploy("run")
        self.fleet.restart_unit("sidecar-2")
        code, result = self.deploy("status")
        self.assertEqual(code, 0, result)
        live = {check["key"]: check["state"] for check in result["data"]["live"]}
        self.assertEqual(live["sidecar_identity[engine-2]"], "restarted and checked")
        self.assertEqual(live["router_identity[node-1]"], "holds")
        self.assertEqual(len(self.fleet.verified), 1)
        # The fleet sets its targets, so the routers' fleet holds them as configured.
        slo = result["data"]["slo"]
        self.assertEqual(slo["origin"], "configured")
        self.assertEqual(slo["ttft_s"], float(os.environ["NARWHAL_TTFT_S"]))
        entry = run_record.read(self.run)["stages"]["sidecar-start[engine-2]"]
        self.assertEqual(entry["products"]["sidecar_identity"]["restarts"], 1)

        code, result = self.deploy("run")
        self.assertEqual(
            self.ran(result),
            {"sidecar-verify[engine-2]", "finalize-fleet[node-1]", "finalize-fleet[node-2]"},
        )
        self.assertEqual(self.fleet.calls["start sidecar-2"], 1)

    def test_status_fails_while_the_last_run_stopped_at_a_failed_stage(self):
        self.fleet.fail_stage = "monitoring"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        code, result = self.deploy("status")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [error] = result["errors"]
        self.assertEqual(error["stage"], "monitoring")
        self.assertIn("stubbed failure", error["message"])
        self.assertIn("recovery", error["context"])
        live = {check["key"]: check["state"] for check in result["data"]["live"]}
        self.assertEqual(set(live.values()), {"holds"})
        self.fleet.fail_stage = None
        self.assertEqual(self.deploy("run")[0], 0)
        code, result = self.deploy("status")
        self.assertEqual((code, result["status"]), (0, "success"), result)

    def test_status_reports_a_stopped_router_as_stopped_not_as_a_failed_restart(self):
        self.deploy("run")
        unit = next(n for n in self.fleet.units if n.startswith("node-1:") and n.endswith("router"))
        del self.fleet.units[unit]
        code, result = self.deploy("status")
        self.assertEqual(code, 3, result)
        live = {check["key"]: check["state"] for check in result["data"]["live"]}
        self.assertEqual(live["router_identity[node-1]"], "gone")
        self.assertIn(f"router-start: {deploy.GONE}", self.stderr.getvalue())
        self.assertNotIn("the restarted", self.stderr.getvalue())

    def test_a_checked_restart_moves_the_process_record_down_stops(self):
        self.deploy("run")
        self.fleet.restart_unit("sidecar-2")
        self.deploy("status")
        entry = run_record.read(self.run)["stages"]["sidecar-start[engine-2]"]
        (process,) = entry["processes"]
        self.assertEqual(process, {"name": "sidecar-2", **entry["products"]["sidecar_identity"]})

    def test_a_restart_that_fails_its_check_reruns_its_stage(self):
        self.deploy("run")
        self.fleet.restart_unit("sidecar-2")
        self.fleet.fail_verify = True
        code, result = self.deploy("status")
        self.assertEqual(code, 3, result)
        live = {check["key"]: check["state"] for check in result["data"]["live"]}
        self.assertEqual(live["sidecar_identity[engine-2]"], "gone")
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("sidecar-start[engine-2]", self.ran(result))
        self.assertEqual(self.fleet.calls["start sidecar-2"], 2)

    def test_plan_reads_a_restarted_unit_without_running_its_check(self):
        self.deploy("run")
        self.fleet.restart_unit("sidecar-2")
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.verified, [])
        estimate, *notes = result["data"]["notes"]
        # The fake host holds no config.json, so plan names the option that gives one.
        self.assertRegex(
            estimate,
            r"^no first-token budget estimate: node-1 holds no \S+/config\.json yet, which the "
            r"model stage stages; give --model with a copy of config\.json to estimate now$",
        )
        self.assertEqual(
            notes,
            [
                deploy.survival(self.env),
                "sidecar_identity[engine-2] restarted; run checks it first and reruns "
                "sidecar-start[engine-2] if the check fails",
            ],
        )
        planned = {row["stage"] for row in result["data"]["stages"] if row["runs"]}
        self.assertEqual(
            planned,
            {"sidecar-verify[engine-2]", "finalize-fleet[node-1]", "finalize-fleet[node-2]"},
        )

    def test_every_run_subcommand_reports_a_held_run_alike(self):
        self.deploy("run")
        self.fleet.restart_unit("sidecar-2")
        with run_record.locked(self.run):
            for action in ("run", "down"):
                with self.subTest(action=action):
                    code, result = self.deploy(action)
                    self.assertEqual((code, result["status"]), (4, "error"))
                    self.assertEqual(result["errors"][0]["code"], "operation_failed")
            code, result = self.deploy("status")
        self.assertEqual(code, 3, result)
        self.assertTrue(result["data"]["locked"])
        live = {check["key"]: check["state"] for check in result["data"]["live"]}
        self.assertEqual(live["sidecar_identity[engine-2]"], "restarted, not checked")
        self.assertEqual(self.fleet.verified, [])
        self.assertEqual(len(self.fleet.units), UNITS)

    def test_a_changed_slo_rewrites_the_limits_and_restarts_the_router(self):
        self.deploy("run")
        os.environ["NARWHAL_TTFT_S"] = "5"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), SLO_RERUN)
        self.assertEqual(self.fleet.calls["start router"], 4)
        self.assertEqual(len(self.fleet.units), UNITS)
        # Each start reads the lease first. The primary's rerun finds its own router holding
        # the lease, stops it and reads the lease again.
        self.assertEqual(self.fleet.calls["read the pair's lease"], 5)

    def test_a_changed_router_pair_setting_restarts_each_router_on_it(self):
        changes = (
            ("NARWHAL_WITNESS_SSH", "deploy@h2", "--lease-url"),
            ("NARWHAL_STANDBY_ROUTER_URL", "http://10.0.0.2:8002", "--port"),
        )
        self.deploy("run")
        for name, value, option in changes:
            with self.subTest(name=name):
                starts = self.fleet.calls["start router"]
                os.environ[name] = value
                code, result = self.deploy("run")
                self.assertEqual((code, result["status"]), (0, "success"), result)
                self.assertLessEqual(
                    {f"router-start[{host}]" for host in ROUTERS}, self.ran(result)
                )
                # Both routers start again, the primary first, each draining the old one.
                self.assertEqual(self.fleet.calls["start router"], starts + 2)
                argv = {host: self.fleet.argv[f"{host}:router"] for host in ROUTERS}
                expected = "http://10.0.0.2:8470" if option == "--lease-url" else "8002"
                restarted = ROUTERS if option == "--lease-url" else ("node-2",)
                for host in restarted:
                    self.assertEqual(argv[host][argv[host].index(option) + 1], expected)
                self.assertEqual(
                    argv["node-1"][argv["node-1"].index("--standby-of") + 1],
                    os.environ["NARWHAL_STANDBY_ROUTER_URL"],
                )
                # The next run finds both routers on the run's settings and keeps them.
                code, result = self.deploy("run")
                self.assertEqual((code, self.ran(result)), (0, set()))
        # A setting no router takes keeps them.
        starts = self.fleet.calls["start router"]
        os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = "127.0.0.2"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.calls["start router"], starts)

    def test_a_changed_lease_stops_the_standby_before_the_primary_starts(self):
        changes = (
            ("NARWHAL_WITNESS_SSH", "deploy@h2"),
            ("NARWHAL_STANDBY_ROUTER_URL", "http://10.0.0.2:8002"),
        )
        self.deploy("run")
        for name, value in changes:
            with self.subTest(name=name):
                before = len(self.fleet.router_starts)
                os.environ[name] = value
                code, result = self.deploy("run")
                self.assertEqual(code, 0, result)
                starts = self.fleet.router_starts[before:]
                if name == "NARWHAL_WITNESS_SSH":
                    # A standby on the old witness could take its lease beside the new primary.
                    self.assertEqual(starts, [("node-1", ()), ("node-2", ("node-1",))])
                else:
                    # On the same lease, the standby keeps watching while the primary restarts.
                    self.assertEqual(starts, [("node-1", ("node-2",)), ("node-2", ("node-1",))])

    def test_docker_lets_a_stopping_router_finish_its_streams(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        # The router's default 30 s graceful timeout and the 10 s stop grace. The sidecars drain
        # nothing and keep the grace alone.
        self.assertEqual(self.fleet.stop_timeouts["router"], 40)
        self.assertEqual(self.fleet.stop_timeouts["sidecar-1"], supervision.STOP_GRACE_SECONDS)
        # The fleet file the routers load sets the timeout, so the container follows it.
        limits = run_record.read(self.run)["stages"]["fleet-limits"]["directory"]
        fleet = self.run / limits / "fleet.json"
        document = json.loads(fleet.read_text())
        self.assertEqual(deploy.Deployment._router_stop_timeout(fleet), 40)
        document.setdefault("serving", {})["graceful_timeout_s"] = 90.0
        fleet.write_text(json.dumps(document))
        self.assertEqual(deploy.Deployment._router_stop_timeout(fleet), 100)

    def test_a_changed_profiling_sweep_reaches_the_fleet_the_routers_load(self):
        self.deploy("run")
        os.environ["NARWHAL_PROFILE_WARMUP_REQUESTS"] = "3"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), {"profile"} | SLO_RERUN)
        stages = run_record.read(self.run)["stages"]
        profiled = self.run / stages["profile"]["directory"] / "host" / "profiles.json"
        limits = stages["fleet-limits"]["directory"]
        self.assertEqual(stages["fleet-limits"]["attempt"], 2)
        self.assertEqual((self.run / limits / "profiles.json").read_bytes(), profiled.read_bytes())
        # The restarted routers load the fleet file of the new fleet-limits attempt.
        argv = self.fleet.argv["router"]
        self.assertTrue(argv[argv.index("--fleet") + 1].endswith(f"{limits}/fleet.json"), argv)

    def test_a_lost_primary_rejoins_the_standby_that_took_over(self):
        self.deploy("run")
        del self.fleet.units[
            next(n for n in self.fleet.units if n.startswith("node-1:") and n.endswith("-router"))
        ]
        self.fleet.active_router = "node-2"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), {"router-start[node-1]"})
        # The standby holds a live lease, which stays. The primary rejoins as its standby, and the
        # rejoin measures the overhead on the standby that controls the fleet.
        self.assertEqual(self.fleet.calls["start router"], 3)
        self.assertIn("http://10.0.0.2:8000", self.fleet.measured[-1])
        start = self.run / "stages/router-start/node-1/attempt-2/router.json"
        lease = json.loads(start.read_text())["lease"]
        self.assertEqual((lease["holder"], lease["live"]), ("node-2:token", True))

    def test_a_cold_start_waits_out_a_lease_a_standby_could_still_take_over(self):
        # The pair stopped 10 s ago: the witness still records its expired lease, and the
        # primary claims it only once no standby's handoff can take it over.
        self.fleet.lease_expired_ago = 10.0
        waits = []

        def pause(seconds):
            waits.append(seconds)
            self.fleet.lease_expired_ago += seconds

        with patch.object(deploy, "_pause", pause):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(waits, [21.0])
        start = self.run / "stages/router-start/node-1/attempt-1/router.json"
        self.assertEqual(json.loads(start.read_text())["lease"]["expires_at"], 969.0)

    def test_a_rerun_after_a_failed_overhead_check_stops_its_own_lease_holder_first(self):
        # The first attempt's router claimed the lease, then failed its overhead check and kept
        # running. Its replacement must not shadow it. The stage stops it, waits until no standby
        # could take its lease over, and starts the primary to claim it.
        self.fleet.overhead_problem = "overhead 0.068s exceeds 0.05s"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertEqual(self.fleet.lease_holder(), "node-1")
        self.fleet.overhead_problem = None
        # Stopping the router releases its lease, which leaves it expired at that moment.
        self.fleet.lease_expired_ago = 0.0
        waits = []

        def pause(seconds):
            waits.append(seconds)
            self.fleet.lease_expired_ago += seconds

        with patch.object(deploy, "_pause", pause):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(waits, [31.0])
        self.assertIn("router of the earlier attempt holds the lease", self.stderr.getvalue())
        start = self.run / "stages/router-start/node-1/attempt-2/router.json"
        lease = json.loads(start.read_text())["lease"]
        self.assertEqual((lease["holder"], lease["live"]), ("node-1:old", False))

    def test_a_cold_start_after_a_long_stop_starts_the_primary_at_once(self):
        self.fleet.lease_expired_ago = 3600.0
        with patch.object(deploy, "_pause", lambda seconds: self.fail("waited")):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)

    def test_an_interrupt_during_router_start_records_it_cancelled(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        entry = run_record.read(self.run)["stages"]["router-start[node-1]"]
        self.assertEqual(entry["status"], "cancelled")
        self.assertIn("router-start[node-1] cancelled", self.stderr.getvalue())
        # The routers' dashboards show the cancelled stage, not the run before it.
        self.assertEqual(self.fleet.calls["upload deployment-status"], 2)
        status = json.loads((self.run / "deployment-status.json").read_text())
        self.assertIn(
            {"stage": "router-start", "instance": "node-1", "state": "cancelled"},
            status["stages"],
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("router-start[node-1]", self.ran(result))

    def test_a_second_interrupt_during_the_status_upload_still_ends_the_run_cancelled(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        with patch.object(deploy.remote, "replace", side_effect=KeyboardInterrupt):
            code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (130, "interrupted"), result)
        self.assertIn("interrupted again; the deployment status was not", self.stderr.getvalue())

    def test_router_overhead_above_its_input_fails_router_start(self):
        self.fleet.overhead_problem = "router overhead 0.0900s exceeds NARWHAL_ROUTER_OVERHEAD_S"
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(result["errors"][0]["stage"], "router-start[node-1]")
        self.assertIn("router overhead 0.0900s", result["errors"][0]["message"])

    def test_a_failed_stage_names_its_recovery_and_the_next_run_resumes_there(self):
        self.fleet.fail_stage = "engine-check"
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        error = result["errors"][0]
        self.assertEqual(error["stage"], "engine-check[engine-1]")
        # Both router hosts passed their images stage, so each receives the failed run's
        # status.
        self.assertEqual(self.fleet.calls["upload deployment-status"], 2)
        status = json.loads((self.run / "deployment-status.json").read_text())
        self.assertIn(
            {"stage": "engine-check", "instance": "engine-1", "state": "failed"}, status["stages"]
        )
        self.assertIsNone(status["last_passed_at"])
        self.assertEqual(
            error["context"]["recovery"],
            "https://athrael-soju.github.io/Narwhal/deploy/03-Validate-Engines/"
            "#preparing-checking-and-starting-each-engine",
        )
        self.fleet.fail_stage = None
        code, result = self.deploy("run")
        self.assertEqual(code, 0)
        self.assertNotIn("engine-prepare[engine-1]", self.ran(result))
        self.assertIn("engine-check[engine-1]", self.ran(result))
        self.assertEqual(self.fleet.calls["engine-prepare[engine-1]"], 1)

    def stop_a_rerun_at(self, stopped: str, target: Any, at: str) -> dict:
        """Run the fleet, then rerun it for a new engine image until `target.at` fails.

        Return the plan made after it.
        """
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        # A new engine image reruns discover and every stage after it.
        os.environ["NARWHAL_ENGINE_IMAGE"] = "sha256:" + "d" * 64
        with patch.object(target, at, side_effect=ValueError("stubbed failure")):
            code, result = self.deploy("run")
        self.assertEqual(result["errors"][0]["stage"], stopped)
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        rows = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertTrue(rows[stopped]["runs"])
        return rows

    def test_plan_after_a_rerun_that_stopped_at_discover_runs_from_there(self):
        rows = self.stop_a_rerun_at("discover", deploy.discovery, "discover")
        self.assertTrue(rows["router-start[node-1]"]["runs"])

    def test_plan_after_a_rerun_that_stopped_at_roles_runs_from_there(self):
        rows = self.stop_a_rerun_at("roles[node-1]", deploy.images, "copy")
        self.assertTrue(rows["router-start[node-1]"]["runs"])

    def test_every_engine_that_fails_a_concurrent_stage_is_reported(self):
        # Both engines check at once, so both fail. The first in instance order is the error.
        self.fleet.fail_stage = "engine-check"
        code, result = self.deploy("run")
        self.assertEqual(code, 1)
        self.assertEqual(result["data"]["failed_stage"], "engine-check[engine-1]")
        self.assertEqual(result["data"]["also_failed"], ["engine-check[engine-2]"])
        self.assertIn("Also failed: engine-check[engine-2]", self.stderr.getvalue())
        # One at a time, the first failure stops the stage before the second engine checks.
        self.run = self.root / "serial"
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 1)
        self.assertEqual(result["data"]["failed_stage"], "engine-check[engine-1]")
        self.assertNotIn("also_failed", result["data"])
        self.assertNotIn("engine-check[engine-2]", run_record.read(self.run)["stages"])

    def test_the_default_concurrency_is_eight(self):
        self.assertEqual(deploy.CONCURRENCY, 8)
        runner = deploy.Deployment(self.run, self.env).runner()
        self.assertEqual(runner.concurrency, 8)

    def test_concurrency_must_be_a_positive_whole_number_on_ssh_hosts(self):
        for value in ("0", "-1", "two", "1.5"):
            with self.subTest(value=value):
                code, result = self.deploy("run", "--concurrency", value)
                self.assertEqual(code, 2, result)
        code, result = self.deploy(
            "run", "--concurrency", "2", "--target", "kubernetes", "--fleet", os.devnull
        )
        self.assertEqual(code, 2, result)
        self.assertIn("--concurrency applies on SSH hosts only", result["errors"][0]["message"])

    def test_a_host_step_that_fails_without_a_verdict_is_an_operational_error(self):
        self.fleet.fail_stage = "engine-inspect"
        self.fleet.fail_status = 4
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertEqual(result["errors"][0]["code"], "operation_failed")
        self.assertEqual(result["data"]["failed_stage"], "engine-inspect[engine-1]")

    def test_a_shell_utility_that_fails_in_a_host_step_is_an_operational_error(self):
        # The steps' own commands, run by the real step script on a host whose files are
        # missing, with every Narwhal command passing and Docker failing.
        self.deploy("run")
        host = self.root / "host"
        (host / "runs/deployment").mkdir(parents=True)
        tools = self.root / "tools"
        tools.mkdir()
        for name, body in (("python", "exit 0"), ("docker", "exit 1")):
            (tools / name).write_text(f"#!/bin/sh\n{body}\n")
            (tools / name).chmod(0o755)

        class Shell:
            def run(self, host_, stage, operation, script):
                done = subprocess.run(
                    ["bash", "-c", script],
                    cwd=host,
                    env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(host)},
                    capture_output=True,
                    text=True,
                )
                return done.stdout

            def log(self, host_):
                return host / "log"

        for operation in (
            "read the published attestation",
            "verify the sidecar against the live engine",
            "finalize the fleet contract",
            "start HAProxy",
        ):
            with self.subTest(operation=operation):
                step = self.fleet.steps[operation]
                role = step.role
                (host / f"runs/deployment/.env.{role}").write_text("")
                step = dataclasses.replace(step, remote_dir=str(host), workdir=None)
                with self.assertRaises(remote.StepFailed) as caught:
                    RUN_STEP(Shell(), step, Path(tempfile.mkdtemp()))
                # Exit 4 is an operational error. Only a Narwhal command's 1 rejects a gate.
                self.assertEqual(caught.exception.context["exit_status"], 4)

    def signed_release(self, status: int) -> Path:
        """Pin the fleet to a manifest beside its bundle, and put a cosign exiting `status` first.

        The real manifest check runs. Return the manifest file.
        """
        data = test_release_manifest.encode(test_release_manifest.document())
        manifest = self.root / "release" / release_manifest.FILE_NAME
        manifest.parent.mkdir()
        manifest.write_bytes(data)
        manifest.with_name(release_manifest.BUNDLE_NAME).write_text("{}")
        cosign = test_release_manifest.fake_cosign(
            self.root / "bin", status, "Error: none of the expected identities matched\n"
        )
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        pin = {
            "NARWHAL_RELEASE_MANIFEST_SHA256": release_manifest.sha256(data),
            "PATH": str(cosign),
        }
        stack.enter_context(patch.dict(os.environ, pin))
        stack.enter_context(patch.object(release_manifest, "resolve", RESOLVE))
        return manifest

    def test_plan_refuses_a_manifest_cosign_refuses_before_any_host(self):
        manifest = self.signed_release(1)
        code, result = self.deploy("plan", "--release-manifest", str(manifest))
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        [error] = result["errors"]
        self.assertTrue(
            error["message"].startswith(
                "spec.release: cosign refused the release manifest's signature: Error: none of "
                "the expected identities matched. Download the manifest and its bundle"
            ),
            error,
        )
        self.assertEqual(len(test_release_manifest.cosign_calls(self.root / "bin")), 1)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(self.run.exists())

    def test_plan_without_cosign_refuses_and_names_the_install_page(self):
        manifest = self.signed_release(0)
        (self.root / "bin" / "cosign").unlink()
        code, result = self.deploy("plan", "--release-manifest", str(manifest))
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        [error] = result["errors"]
        self.assertIn("cosign is not on PATH", error["message"])
        self.assertIn(release_manifest.SIGNATURE_PAGE, error["message"])
        self.assertEqual(sum(self.fleet.calls.values()), 0)

    def test_plan_and_run_check_the_signature_unless_skipped_with_a_note_each_time(self):
        manifest = self.root / release_manifest.FILE_NAME
        manifest.write_bytes(self.fleet.release.encode())
        signed: list[bool] = []

        def resolve(document: dict, **options: Any) -> release_manifest.Manifest:
            signed.append(options["signed"])
            return self.fleet.release

        out = io.StringIO()
        skip = ["--release-manifest", str(manifest), "--skip-signature-check"]
        with patch.object(release_manifest, "resolve", resolve):
            for action, options in (("plan", []), ("plan", skip), ("plan", skip), ("run", skip)):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = fleet_files.main(["deploy", action, "--run", str(self.run), *options])
                self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(signed, [True, False, False, False])
        note = (
            f"Note: --skip-signature-check: the release manifest {manifest} deploys without a "
            "check of its signature, as a manifest built locally"
        )
        self.assertEqual(out.getvalue().count(note), 3, out.getvalue())

    def test_the_signature_check_is_skipped_only_for_a_manifest_file_on_ssh_hosts(self):
        code, result = self.deploy("plan", "--skip-signature-check")
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        self.assertEqual(
            result["errors"][0]["message"],
            "--skip-signature-check needs --release-manifest FILE: only a manifest built "
            "locally has no release signature, and the GitHub release's manifest has one",
        )
        code, result = self.deploy(
            "plan", "--target", "kubernetes", "--fleet", os.devnull, "--release-manifest",
            "m.json", "--skip-signature-check",
        )  # fmt: skip
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        self.assertIn(
            "--skip-signature-check applies on SSH hosts only", result["errors"][0]["message"]
        )

    def test_plan_names_every_missing_input_before_any_host(self):
        path, _ = fleet_files.write(os.environ, self.root / "fleet-file")
        document = yaml.safe_load(path.read_text())
        del document["spec"]["slo"]["ttftS"]
        document["spec"]["profiling"]["prefillLens"] = [256, "x"]
        path.write_text(yaml.safe_dump(document))
        code, result = self.deploy("plan", "--fleet", str(path))
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        # A fleet sets both targets or leaves both to fleet-limits.
        self.assertIn("set both spec.slo.ttftS and spec.slo.tpotS, or neither", messages)
        self.assertIn("spec.profiling.prefillLens[1] must be an integer", messages)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(self.run.exists())

    def test_plan_names_the_field_of_each_input_the_stages_refuse(self):
        os.environ["NARWHAL_TTFT_S"] = "0"
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("set spec.slo.ttftS to a positive number", messages)

    def test_plan_refuses_a_grafana_bind_address_that_carries_a_port(self):
        # Grafana always listens on port 3000. `plan` refuses a port here, before the monitoring
        # stage at the end of the run.
        for address in ("127.0.0.1:13000", "[::1]:13000", "grafana.example:3000"):
            with self.subTest(address=address):
                os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = address
                code, result = self.deploy("plan")
                self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
                [message] = [error["message"] for error in result["errors"]]
                self.assertEqual(
                    message,
                    f"spec.ssh.monitoring.grafanaBindAddress {address!r} carries a port; give "
                    "the address alone, since Grafana always listens on port 3000",
                )
                self.assertEqual(sum(self.fleet.calls.values()), 0)
                self.assertFalse(self.run.exists())
        for address in ("192.0.2.10", "0.0.0.0", "::", "[::1]", "localhost"):
            with self.subTest(address=address):
                os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = address
                code, result = self.deploy("plan")
                self.assertEqual(code, 0, result)

    def test_plan_refuses_a_prometheus_listen_address_without_a_port(self):
        os.environ["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"] = "127.0.0.1"
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "spec.ssh.monitoring.prometheusListenAddress: Prometheus listener requires "
                "address:port, got '127.0.0.1'"
            ],
        )

    def test_plan_decides_each_stage_without_running_one(self):
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        stages = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertEqual(stages["access[node-1]"]["reasons"], ["no attempt yet"])
        self.assertEqual(stages["discover"]["reasons"], ["no attempt yet"])
        self.assertEqual(stages["fabric-budget"]["reasons"], ["runs after cache-groups"])
        self.assertIn("router-start[node-1]", stages)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(self.run.exists())

        self.deploy("run")
        os.environ["NARWHAL_TTFT_S"] = "5"
        code, result = self.deploy("plan")
        stages = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertFalse(stages["calibrate"]["runs"])
        self.assertEqual(stages["fleet-limits"]["reasons"], ["slo changed"])
        self.assertEqual(stages["preflight[node-1]"]["reasons"], ["slo changed"])
        self.assertEqual({name for name, row in stages.items() if row["runs"]}, SLO_RERUN)
        self.assertEqual(
            run_record.read(self.run)["inputs"]["slo"]["digest"],
            run_record.keyed(
                run_record.find_salt(self.run), deploy.inputs({**self.env})["slo"].digest
            ),
        )

    def test_plan_names_a_host_that_cannot_run_supervised_containers(self):
        with patch.object(deploy.supervision, "check_docker_host", lambda runner: ["no docker"]):
            code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        self.assertIn("node-1: no docker", [error["message"] for error in result["errors"]])

    def test_plan_names_a_monitoring_image_this_build_does_not_run(self):
        manifest = self.fleet.release
        other = dataclasses.replace(
            manifest.images["prometheus"], reference="prom/prometheus@sha256:" + "d" * 64
        )
        self.fleet.release = deploy.release_manifest.Manifest(
            manifest.version, {**manifest.images, "prometheus": other}
        )
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        [message] = [error["message"] for error in result["errors"]]
        self.assertIn("node-1: release", message)
        self.assertIn("pins prometheus", message)

    def test_plan_names_what_holds_a_port_the_fleet_listens_on(self):
        # An older monitoring stack holds Grafana's and Prometheus's ports on the primary router's
        # host. `plan` names what holds them, before the monitoring stage.
        self.fleet.listening["node-1"] = (
            "LISTEN 0 4096 127.0.0.1:9090 0.0.0.0:*\nLISTEN 0 4096 *:3000 *:*\n"
        )
        self.fleet.host_network["node-1"] = [
            {
                "Id": "a" * 64,
                "Name": "/observability-prometheus-1",
                "Config": {"Image": "prom/prometheus", "Cmd": ["--web.listen-address=:9090"]},
            },
            {
                "Id": "b" * 64,
                "Name": "/observability-grafana-1",
                "Config": {"Image": "grafana/grafana:12.0.0"},
            },
        ]
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        messages = [error["message"] for error in result["errors"]]
        self.assertEqual(len(messages), 2, messages)
        self.assertTrue(
            messages[0].startswith(
                "node-1: port 9090, where Prometheus will listen, is held by container "
                "observability-prometheus-1 (prom/prometheus)"
            ),
            messages,
        )
        self.assertTrue(
            messages[1].startswith(
                "node-1: port 3000, where Grafana will listen, is held by container "
                "observability-grafana-1 (grafana/grafana:12.0.0)"
            ),
            messages,
        )
        self.assertFalse(self.run.exists())

    def test_plan_names_a_ucx_tcp_range_outgoing_connections_take_ports_from(self):
        self.fleet.host_files["node-2"] = {"ephemeral": b"20000\t60999\n", "reserved": b"\n"}
        # Engines on two hosts take ucx_rdma where every host has an HCA: no TCP listener.
        self.assertEqual(self.deploy("plan")[0], 0)
        os.environ["NARWHAL_TRANSFER_TRANSPORT"] = "ucx_tcp"
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-2: engine-2's UCX TCP port range 20000-20099 shares 20000-20099 with the "
                "host's net.ipv4.ip_local_port_range, from which outgoing connections take their "
                "source ports and hold them in TIME-WAIT; set "
                "spec.engines.nodes[1].ports.ucxTcpPortRange to a range outside it, or reserve "
                "the range with net.ipv4.ip_local_reserved_ports"
            ],
        )
        self.fleet.host_files["node-2"]["reserved"] = b"20000-20099\n"
        self.assertEqual(self.deploy("plan")[0], 0)

    def test_plan_names_a_router_host_whose_clock_the_witness_would_refuse(self):
        # The witness runs on node-1, the load balancer's host, and the standby on node-2.
        now = time.time()
        later = f"{now + 120:.9f}\n".encode()
        self.fleet.host_files["node-1"] = {"clock": f"{now:.9f}\n".encode()}
        self.fleet.host_files["node-2"] = {"clock": later}
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [error] = result["errors"]
        self.assertRegex(
            error["message"],
            r"^node-2: this host's clock runs at least 1[0-2][0-9]\.[0-9]s ahead of the clock of "
            r"node-1, where the witness runs, which refuses a request signed more than 30s from "
            r"its own clock; synchronise the hosts' clocks, as with NTP$",
        )
        self.fleet.host_files["node-1"] = {"clock": later}
        self.assertEqual(self.deploy("plan")[0], 0)

    def test_plan_names_an_address_a_host_does_not_hold(self):
        # A router at an address of another host fails in `plan`, before router-start, profiling and
        # calibration.
        self.fleet.host_files["node-1"] = {
            "addresses": b"1: lo    inet 127.0.0.1/8 scope host lo\n"
            b"2: eth0    inet 192.0.2.1/24 scope global eth0\n"
        }
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-1: the router will listen on 10.0.0.1, an address this host does not "
                "hold; it holds 127.0.0.1, 192.0.2.1, so set spec.ssh.router.url to one of them",
                "node-1: the load balancer will listen on 10.0.0.1, an address this host does "
                "not hold; it holds 127.0.0.1, 192.0.2.1, so set spec.ssh.loadBalancer.url to "
                "one of them",
            ],
        )
        self.assertEqual(result["data"]["hosts"], {"node-1": [ANY, ANY]})
        self.assertFalse(self.run.exists())

    def test_plan_names_a_listen_name_a_host_cannot_resolve(self):
        os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = "grafana.example"
        self.fleet.host_files["node-1"] = {
            "addresses": b"2: eth0    inet 10.0.0.1/24 scope global eth0\n",
            "name.0": b"",
            "name.0.status": b"2\n",
        }
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertIn("getent ahosts grafana.example", self.fleet.host_scripts["node-1"])
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-1: Grafana will listen on grafana.example, a name this host cannot "
                "resolve; it holds 10.0.0.1, so set spec.ssh.monitoring.grafanaBindAddress to "
                "one of them, or to 0.0.0.0 for every address, or add the name to the host's "
                "/etc/hosts"
            ],
        )

    def test_plan_names_what_holds_the_fabric_test_port(self):
        # `plan` names the holder of the port. Otherwise fabric-edge finds it held only after every
        # engine has started.
        self.fleet.listening["node-2"] = (
            'LISTEN 0 128 0.0.0.0:5201 0.0.0.0:* users:(("iperf3",pid=41,fd=3))\n'
        )
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-2: port 5201, where fabric qualification's test listener will listen, is "
                "held by process iperf3 (PID 41); stop it, or give fabric qualification's test "
                "listener another port, with spec.fabric.testPort"
            ],
        )

    def test_plan_names_a_checkpoint_and_an_engine_image_a_host_lacks(self):
        # `plan` names both. Otherwise discover refuses them, minutes into a run, after access and
        # images.
        self.fleet.host_files["node-2"] = {"directory.0": b"absent\n", "image.0": b"1\n"}
        self.fleet.host_files["node-1"] = {"directory.0": b"present\n", "image.0": b"0\n"}
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        image = self.env["NARWHAL_ENGINE_IMAGE"]
        self.assertIn("[ ! -d /models/checkpoint ]", self.fleet.host_scripts["node-2"])
        self.assertIn(f"docker image inspect {image}", self.fleet.host_scripts["node-2"])
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-2: the model directory /models/checkpoint, which engine-2 serves, does "
                "not exist on this host, and the fleet names no model source to stage it "
                "from; stage the checkpoint there, or set spec.engines.model.fetch.source",
                f"node-2: the engine image {image}, which engine-2 runs, is not on this host, "
                "and the release does not pull it; pull or load it there, or set "
                "spec.engines.image to an image the host holds",
            ],
        )

    def test_plan_leaves_a_checkpoint_the_model_stage_brings(self):
        os.environ["NARWHAL_MODEL_SOURCE"] = "host:/srv/checkpoint"
        self.fleet.host_files["node-2"] = {"directory.0": b"absent\n", "image.0": b"0\n"}
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertNotIn("/models/checkpoint", self.fleet.host_scripts["node-2"])

    def held_host_image(self) -> None:
        """Each host holds the release's host image, as after `init` or an `images` stage."""
        release = self.fleet.release
        name = deploy.release_manifest.HOST
        for host in HOSTS:
            self.fleet.present[host] = {release.reference(name): release.images[name].digest}

    def test_plan_inspects_the_engine_hosts_as_discover_will(self):
        # Without the host image, plan says what it left unchecked.
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.calls[PROBE], 0)
        self.assertIn(
            "plan did not check that Docker passes each engine host's GPUs to a container, or "
            "the layout discover derives: node-1 does not hold the release's host image yet, "
            "which init and the images stage pull",
            result["data"]["notes"],
        )
        # With it, each engine host is inspected in the image, and nothing is pulled.
        self.held_host_image()
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.calls[PROBE], 2)
        self.assertFalse(any("did not check" in note for note in result["data"]["notes"]))
        self.assertEqual(self.fleet.pulled, [])
        self.assertFalse(self.run.exists())

    def test_plan_names_a_host_whose_inspection_fails(self):
        # `plan` names a host whose Docker passes no GPU to a container. Otherwise discover fails
        # it, after access and images.
        self.held_host_image()
        self.fleet.uninspectable = {"node-2"}
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [message] = [error["message"] for error in result["errors"]]
        self.assertTrue(
            message.startswith(
                "node-2: plan could not inspect this host in the release's host image, as "
                "discover does: blocked at inspect GPUs, interfaces and HCAs: could not select "
                "device driver with capabilities: [[gpu]]; inspect "
            ),
            message,
        )
        self.assertTrue(
            message.endswith(
                "; when Docker cannot pass the host's GPUs to a container, install or "
                "configure the NVIDIA Container Toolkit"
            ),
            message,
        )

    def test_plan_names_what_discover_would_refuse(self):
        self.held_host_image()
        self.fleet.inspected["node-1"] = deploy_hosts.inspection(0, "198.51.100.1", "fabric0")
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            ["discover would refuse this fleet: node-1: GPU inspection found no GPU: no GPU"],
        )

    def test_plan_leaves_the_inspection_of_a_host_whose_docker_gives_no_answer(self):
        self.held_host_image()
        with patch.object(deploy.supervision, "check_docker_host", lambda runner: ["no docker"]):
            code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        self.assertEqual(self.fleet.calls[PROBE], 0)

    def test_plan_accepts_ports_the_run_s_own_containers_hold(self):
        self.deploy("run")
        own = listen_ports.recorded_in(self.run)
        self.assertIn("monitoring", own["node-1"])
        for host in ("node-1", "node-2"):
            self.fleet.running[host] = [{"ID": cid} for ids in own[host].values() for cid in ids]
        # Every port the fleet listens on is held, by the containers the run recorded.
        self.fleet.listening["node-1"] = "".join(
            f"LISTEN 0 4096 0.0.0.0:{port} 0.0.0.0:*\n"
            for port in (8000, 8001, 5601, 9001, 8080, 8470, 9090, 3000, 8081)
        )
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        # The load balancer's recorded container stopped, and another process took its port.
        self.fleet.running["node-1"] = [
            c for c in self.fleet.running["node-1"] if c["ID"] not in own["node-1"]["load-balancer"]
        ]
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [error] = result["errors"]
        self.assertTrue(
            error["message"].startswith("node-1: port 8080, where the load balancer will listen"),
            error,
        )

    def docker_shows(self) -> Any:
        """Answer the port check as Docker and `ss` show what the stubbed hosts run.

        Each running container holds the ports of its process. A supervised container runs as
        `narwhal-<run ID>-<name>` with the run label. An engine container carries its launch
        directory's ownership token, which the host's `docker-owner.json` gives. The monitoring
        stack's containers carry their Compose working directory and publish their ports.
        """
        real = listen_ports.inspect_host

        def token(launch: str) -> str:
            return hashlib.sha256(launch.encode()).hexdigest()[:32]

        def inspect(ssh: Any, host: Any, ports: Any, own: Any, asks: Any = None) -> Any:
            run_id = run_record.read(self.run)["run_id"]
            fleet = self.fleet
            held: dict[str, dict[str, str]] = {}
            for unit, (cid, _, _) in fleet.units.items():
                where, name = unit.split(":", 1)
                if where == host.id and unit not in fleet.units_exited:
                    process = name.removeprefix(f"narwhal-{run_id}-")
                    held[process] = {"ID": cid, "Names": name, "Labels": f"io.narwhal.run={run_id}"}
            if "load-balancer" in fleet.containers and fleet.balancer_of[0] == host.id:
                held["load-balancer"] = {
                    "ID": fleet.containers["load-balancer"][0] * 2,
                    "Names": f"narwhal-{run_id}-load-balancer",
                    "Labels": f"io.narwhal.run={run_id}",
                }
            files = fleet.host_files.setdefault(host.id, {})
            for role in (r for r in host.roles if r.startswith("engine-")):
                launches = [
                    launch for launch in [*fleet.used, *fleet.strays] if f"/{role}/" in launch
                ]
                files[f"launch.{role}"] = "".join(
                    json.dumps({"label": token(launch)}) + "\n" for launch in launches
                ).encode()
                running = [
                    (launch, cid)
                    for launch, cid in [*fleet.used.items(), *fleet.strays.items()]
                    if f"/{role}/" in launch
                    and (
                        cid in fleet.strays.values() or fleet.containers.get(role, ("",))[0] == cid
                    )
                ]
                for launch, cid in running:
                    held[role] = {
                        "ID": cid * 2,
                        "Names": f"narwhal-{role}-{cid[:12]}",
                        "Labels": f"io.narwhal.launch={token(launch)}",
                    }
            listening, cgroups = [], []
            stack: list[dict[str, str]] = []
            if fleet.monitoring_up and fleet.monitoring_of[0] == host.id:
                directory = (
                    f"/home/deploy/Narwhal-deploy/{fleet.monitoring_of[1]}/runs/observability"
                )
                monitoring = [port for port in ports if port.process == "monitoring"]
                for (cid, service), port in zip(deploy_hosts._STACK, monitoring, strict=True):
                    stack.append(
                        {
                            "ID": cid,
                            "Names": f"narwhal-{service}-1",
                            "Labels": f"com.docker.compose.project.working_dir={directory}",
                            "Ports": f"127.0.0.1:{port.number}->{port.number}/tcp",
                        }
                    )
                    users = 'users:(("docker-proxy",pid=77,fd=4))'
                    listening.append(f"LISTEN 0 4096 127.0.0.1:{port.number} 0.0.0.0:* {users}\n")
            for pid, port in enumerate(ports, start=4000):
                if port.process in held:
                    users = f'users:(("narwhal",pid={pid},fd=3))'
                    listening.append(f"LISTEN 0 4096 0.0.0.0:{port.number} 0.0.0.0:* {users}\n")
                    cgroups.append(
                        f"{pid} 0::/system.slice/docker-{held[port.process]['ID']}.scope \n"
                    )
            fleet.listening[host.id] = "".join(listening)
            fleet.running[host.id] = [*held.values(), *stack]
            files["cgroups"] = "".join(cgroups).encode()
            checked = real(ssh, host, ports, own, asks)
            for role in getattr(asks, "launches", ()):
                self.assertIn(
                    f"/stages/engine-prepare/{role}/attempt-*/launch/docker-owner.json",
                    fleet.host_scripts[host.id],
                )
            return checked

        return patch.object(listen_ports, "inspect_host", inspect)

    def rerun_past_what_it_left(self) -> None:
        """Plan and run again while the hosts show the containers the stopped run left.

        `plan` and `run` take each of them for the run's own, and the run resumes.
        """
        with self.docker_shows():
            code, result = self.deploy("plan")
            self.assertEqual(code, 0, result)
            code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)

    def fail_once(self, stage: str, operation: str, error: BaseException) -> Any:
        """Raise `error` from the first host command `operation` of `stage`."""
        real = deploy_hosts._SSH.run
        pending = [error]

        def run(ssh: Any, host: Any, at: str, called: str, *args: Any, **kwargs: Any) -> Any:
            if pending and (at, called) == (stage, operation):
                raise pending.pop()
            return real(ssh, host, at, called, *args, **kwargs)

        return patch.object(deploy_hosts._SSH, "run", run)

    def test_a_rerun_takes_the_router_whose_start_failed_its_gate_for_its_own(self):
        self.fleet.overhead_problem = "median router overhead 0.2000s exceeds 0.05s"
        code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (1, "router-start[node-1]"))
        self.fleet.overhead_problem = None
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_witness_whose_lease_read_failed_for_its_own(self):
        self.fleet.witness_unreachable = {"node-2"}
        code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (1, "witness-start"), result)
        self.fleet.witness_unreachable = set()
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_load_balancer_whose_check_failed_for_its_own(self):
        failure = hosts.RemoteError("node-1", "load-balancer", "check the router", "log", ": 503")
        with self.fail_once("load-balancer", "check the router", failure):
            code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (4, "load-balancer"), result)
        self.assertIn("load-balancer", self.fleet.containers)
        self.rerun_past_what_it_left()

    def rerun_past_an_interrupted_engine_start(self, point: str) -> None:
        self.fleet.interrupt_start["engine-1"] = point
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        self.assertTrue(self.fleet.strays or self.fleet.used)
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_engine_an_unrecorded_start_created_for_its_own(self):
        self.rerun_past_an_interrupted_engine_start("created")

    def test_a_rerun_takes_the_engine_an_interrupted_start_left_for_its_own(self):
        self.rerun_past_an_interrupted_engine_start("recorded")

    def test_a_rerun_takes_the_sidecar_an_interrupted_start_left_for_its_own(self):
        real = deploy_hosts._Units.start

        def start(units: Any, spec: Any, **kwargs: Any) -> Any:
            started = real(units, spec, **kwargs)
            if spec.name == "sidecar-1" and not self.fleet.calls["interrupted sidecar"]:
                self.fleet.calls["interrupted sidecar"] += 1
                raise KeyboardInterrupt
            return started

        with patch.object(deploy_hosts._Units, "start", start):
            code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(any(unit.endswith("-sidecar-1") for unit in self.fleet.units))
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_monitoring_stack_an_interrupted_start_left_for_its_own(self):
        self.fleet.interrupt_at = "read the monitoring containers"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_router_an_interrupted_start_left_for_its_own(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(any(unit.endswith("-router") for unit in self.fleet.units))
        self.rerun_past_what_it_left()

    def test_down_stops_what_the_run_started(self):
        self.deploy("run")
        code, result = self.deploy("down")
        self.assertEqual(code, 0)
        names = {(p["name"], p["stopped"]) for p in result["data"]["processes"]}
        self.assertEqual(
            names,
            {
                ("monitoring", True),
                ("load-balancer", True),
                ("witness", True),
                ("router", True),
                ("sidecar-1", True),
                ("sidecar-2", True),
                ("engine-1", True),
                ("engine-2", True),
            },
        )
        self.assertEqual(self.fleet.units, {})
        self.assertEqual(set(self.fleet.containers), set())
        self.assertFalse(self.fleet.monitoring_up)

    def test_down_removes_the_runs_exited_engine_containers(self):
        self.deploy("run")
        # The recorded engine-2 container exited, and an earlier attempt left another.
        recorded, _ = self.fleet.containers.pop("engine-2")
        self.fleet.exited = {recorded: "engine-2", "e" * 64: "engine-2"}
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        engine = next(p for p in result["data"]["processes"] if p["name"] == "engine-2")
        self.assertFalse(engine["stopped"])
        self.assertEqual(engine["removed_exited"], ["e" * 64])
        self.assertEqual(self.fleet.exited, {})
        self.assertIn(recorded, self.fleet.removed)

    def test_down_removes_every_monitoring_container_when_one_has_exited(self):
        self.deploy("run")
        self.fleet.monitoring_exited = {"g1"}
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        [monitoring] = [p for p in result["data"]["processes"] if p["name"] == "monitoring"]
        self.assertTrue(monitoring["stopped"])
        self.assertEqual(monitoring["removed"], ["grafana", "prometheus", "renderer"])
        self.assertFalse(self.fleet.monitoring_up)

    def down_after_an_interrupted_start(self, point: str) -> dict:
        """Interrupt the first start of engine-1 at `point`, run `down`, and return its entry."""
        self.fleet.interrupt_start["engine-1"] = point
        # One start at a time, so engine-1's is the only one the interruption leaves.
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        [left] = [*self.fleet.used.values(), *self.fleet.strays.values()]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertIn(left, self.fleet.removed)
        self.assertNotIn("engine-1", self.fleet.containers)
        self.assertEqual(self.fleet.strays, {})
        [engine] = [p for p in result["data"]["processes"] if p["name"] == "engine-1"]
        return {**engine, "left": left}

    def test_down_stops_the_running_container_of_a_start_it_never_recorded(self):
        engine = self.down_after_an_interrupted_start("recorded")
        self.assertEqual(engine["removed_unrecorded"], [engine["left"]])
        self.assertTrue(engine["stopped"])

    def test_down_removes_a_container_an_interrupted_start_created(self):
        engine = self.down_after_an_interrupted_start("created")
        self.assertEqual(engine["removed_exited"], [engine["left"]])
        self.assertFalse(engine["stopped"])

    def test_down_finds_the_runs_containers_by_their_launch_label_on_the_host(self):
        # The host script itself, against a Docker that holds a running container whose ID no
        # file names, an exited one that container.id names, and another launch's container.
        root = Path(tempfile.mkdtemp())
        state = root / "docker"
        state.mkdir()
        stub = root / "bin/docker"
        stub.parent.mkdir()
        stub.write_text(
            "#!/bin/sh\n"
            f"cd {shlex.quote(str(state))}\n"
            'case "$1" in\n'
            'ps) label=${5#label=io.narwhal.launch=}; grep -l "^$label " * 2> /dev/null;;\n'
            'inspect) test -f "$4" && cut -d" " -f2 "$4";;\n'
            'rm) rm "$3";;\n'
            "esac\n"
        )
        stub.chmod(0o755)
        run_id = "r" * 8
        unrecorded, exited, other = "a" * 64, "b" * 64, "c" * 64
        (state / unrecorded).write_text("1" * 32 + " true\n")
        (state / exited).write_text("1" * 32 + " false\n")
        (state / other).write_text("2" * 32 + " true\n")
        stage = root / f"remote/runs/deploy/{run_id}/stages/engine-prepare/engine-1"
        for attempt, files in (
            (1, {"container.id": exited + "\n"}),
            (2, {"docker-owner.json": json.dumps({"label": "1" * 32})}),
        ):
            launch = stage / f"attempt-{attempt}/launch"
            launch.mkdir(parents=True)
            for name, data in files.items():
                (launch / name).write_text(data)

        class Shell:
            def run(self, host, stage, operation, script):
                env = {"PATH": f"{stub.parent}:/usr/bin:/bin"}
                done = subprocess.run(
                    ["sh", "-c", script], env=env, capture_output=True, text=True, check=True
                )
                return done.stdout

        left = deploy.Deployment._remove_launched(
            Shell(), None, str(root / "remote"), {"run_id": run_id}, "engine-1"
        )
        self.assertEqual(sorted(left), [(False, exited), (True, unrecorded)])
        self.assertEqual(sorted(path.name for path in state.iterdir()), [other])

    def process(self, result: dict, name: str, host: str = "node-1") -> dict:
        [process] = [
            p for p in result["data"]["processes"] if (p["name"], p["host"]) == (name, host)
        ]
        return process

    def test_down_removes_the_container_a_later_start_left_unrecorded(self):
        # A later start replaced the recorded container and was interrupted before the run
        # recorded it, so the record names a container that is gone.
        for name in ("router", "witness", "sidecar-1"):
            with self.subTest(name=name):
                self.deploy("run")
                unit = next(
                    unit
                    for unit in self.fleet.units
                    if unit.startswith("node-1:") and unit.endswith(f"-{name}")
                )
                _, invocation, restarts = self.fleet.units[unit]
                self.fleet.units[unit] = ("a-later-start", invocation, restarts)
                code, result = self.deploy("down")
                self.assertEqual(code, 0, result)
                process = self.process(result, name)
                self.assertTrue(process["stopped"])
                self.assertEqual(process["removed_unrecorded"], ["a-later-start"])
                self.assertEqual(self.fleet.units, {})

    def test_down_removes_the_router_an_interrupted_first_start_left(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertEqual(
            run_record.read(self.run)["stages"]["router-start[node-1]"]["processes"], []
        )
        [router] = [unit for unit in self.fleet.units if unit.endswith("-router")]
        container = self.fleet.units[router][0]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "router"),
            {
                "name": "router",
                "host": "node-1",
                "stopped": True,
                "removed_unrecorded": [container],
            },
        )
        self.assertEqual(self.fleet.units, {})

    def test_down_says_which_containers_no_record_named(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        self.deploy("run")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fleet_files.main(["deploy", "down", "--run", str(self.run)])
        self.assertEqual(code, 0)
        self.assertIn(
            "router on node-1: stopped; removed 1 running container of a start the run never "
            "recorded",
            out.getvalue().splitlines(),
        )

    def test_status_lists_each_container_the_run_never_recorded(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        self.deploy("run")
        run_id = run_record.read(self.run)["run_id"]
        _, result = self.deploy("status")
        self.assertEqual(
            result["data"]["unrecorded"],
            [
                {
                    "host": "node-1",
                    "name": "router",
                    "container": f"narwhal-{run_id}-router",
                    "running": True,
                }
            ],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fleet_files.main(["deploy", "status", "--run", str(self.run)])
        self.assertIn(
            f"narwhal-{run_id}-router on node-1, the router: running, from a start the run never "
            "recorded; the next narwhal deploy run or down removes it",
            out.getvalue().splitlines(),
        )
        # Status removes nothing.
        self.assertTrue(any(unit.endswith("-router") for unit in self.fleet.units))

    def test_status_lists_the_engine_container_of_a_start_the_run_never_recorded(self):
        self.fleet.interrupt_start["engine-1"] = "recorded"
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        [left] = self.fleet.used.values()
        code, result = self.deploy("status")
        self.assertEqual(
            result["data"]["unrecorded"],
            [{"host": "node-1", "name": "engine-1", "container": left[:12], "running": True}],
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        code, result = self.deploy("status")
        self.assertEqual((code, result["data"]["unrecorded"]), (0, []), result)

    def test_down_removes_the_router_whose_start_failed_its_gate(self):
        # The router runs by the time the stage measures its overhead, and a failed stage
        # records no process.
        self.fleet.overhead_problem = "median router overhead 0.2000s exceeds 0.05s"
        code, result = self.deploy("run")
        self.assertEqual(
            (code, result["data"]["failed_stage"]), (1, "router-start[node-1]"), result
        )
        self.assertTrue(any(unit.endswith("-router") for unit in self.fleet.units))
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.process(result, "router")["stopped"])
        self.assertEqual(self.fleet.units, {})

    def test_down_removes_an_exited_container_the_run_never_recorded(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        self.deploy("run")
        [router] = [unit for unit in self.fleet.units if unit.endswith("-router")]
        self.fleet.units_exited = {router}
        container = self.fleet.units[router][0]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "router"),
            {"name": "router", "host": "node-1", "stopped": False, "removed_exited": [container]},
        )
        self.assertEqual(self.fleet.units, {})

    def test_down_removes_the_load_balancer_an_interrupted_start_left(self):
        self.fleet.interrupt_at = f"wait for {self.env['NARWHAL_LOAD_BALANCER_URL']}/ready"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertIn(
            f"--label io.narwhal.run={run_record.read(self.run)['run_id']} ",
            self.fleet.steps["start HAProxy"].command,
        )
        container, _ = self.fleet.containers["load-balancer"]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        balancer = self.process(result, "load-balancer")
        self.assertTrue(balancer["stopped"])
        self.assertEqual(balancer["removed_unrecorded"], [container])
        self.assertNotIn("load-balancer", self.fleet.containers)

    def test_down_removes_the_load_balancer_that_restarted(self):
        # Docker's restart policy and `docker restart` keep the container and move its start.
        self.deploy("run")
        container, _ = self.fleet.containers["load-balancer"]
        self.fleet.containers["load-balancer"] = (container, "2026-01-01T01:00:00Z")
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.process(result, "load-balancer")["stopped"])
        self.assertNotIn("load-balancer", self.fleet.containers)
        self.assertIn(container, self.fleet.removed)

    def test_down_removes_the_load_balancer_that_exited(self):
        self.deploy("run")
        container, _ = self.fleet.containers.pop("load-balancer")
        self.fleet.exited[container] = "load-balancer"
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertFalse(self.process(result, "load-balancer")["stopped"])
        self.assertNotIn(container, self.fleet.exited)

    def test_down_removes_the_monitoring_stack_an_interrupted_start_left(self):
        self.fleet.interrupt_at = "read the monitoring containers"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.assertEqual(run_record.read(self.run)["stages"]["monitoring"]["products"], {})
        self.fleet.monitoring_exited = {"g1"}
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "monitoring"),
            {
                "name": "monitoring",
                "host": "node-1",
                "stopped": True,
                "removed_unrecorded": ["p1", "r1"],
                "removed_exited": ["g1"],
            },
        )
        self.assertFalse(self.fleet.monitoring_up)

    def test_down_leaves_a_monitoring_stack_started_by_hand_before_the_run_reached_it(self):
        code, result = self.deploy("run", "--until", "load-balancer")
        self.assertEqual(code, 0, result)
        self.fleet.monitoring_up = True
        self.fleet.monitoring_of = ("node-1", run_record.read(self.run)["run_id"])
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.assertNotIn("monitoring", {p["name"] for p in result["data"]["processes"]})

    def test_down_leaves_another_runs_containers_on_the_same_host(self):
        self.deploy("run")
        other = "f" * 32
        theirs = {
            f"node-1:narwhal-{other}-router": ("their-router", "start", 0),
            f"node-1:narwhal-{other}-sidecar-1": ("their-sidecar", "start", 0),
        }
        self.fleet.units.update(theirs)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.units, theirs)
        # Their HAProxy runs under their run's name.
        self.fleet.containers["load-balancer"] = ("their-haproxy", "start")
        self.fleet.balancer_of = ("node-1", other)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        # A second `down` finds nothing left of this run.
        for process in result["data"]["processes"]:
            self.assertEqual(set(process), {"name", "host", "stopped"}, process)
            self.assertFalse(process["stopped"], process)
        self.assertEqual(self.fleet.units, theirs)
        self.assertIn("load-balancer", self.fleet.containers)

    def test_down_leaves_the_monitoring_stack_of_another_runs_deployment_directory(self):
        # This run's monitoring start was interrupted, so nothing is recorded. The stack on the host
        # runs from another run's deployment directory.
        self.fleet.interrupt_at = "read the monitoring containers"
        self.deploy("run")
        self.fleet.monitoring_of = ("node-1", "f" * 32)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.assertNotIn("monitoring", {p["name"] for p in result["data"]["processes"]})

    def test_the_search_matches_only_this_runs_containers(self):
        # What `docker ps` may print for a host that several fleets and other projects share.
        run_id, other = "1" * 32, "2" * 32
        home = "/home/deploy/Narwhal-deploy"
        listed = "\n".join(
            [
                f"run narwhal-{run_id}-router running c1",
                f"run narwhal-{run_id}-sidecar-2 exited c2",
                f"run narwhal-{run_id}-load-balancer restarting c3",
                # The label is this run's and the name is not: nothing the run started.
                f"run narwhal-{other}-router running c4",
                "run web running c5",
                f"run narwhal-{run_id}- running c6",
                f"stack prometheus running c7 {home}/{run_id}/runs/observability",
                f"stack grafana exited c8 {home}/{run_id}/runs/observability/",
                f"stack prometheus running c9 {home}/{other}/runs/observability",
                "stack web running c10 /srv/site",
                "stack running c11",
            ]
        )
        scripts = []

        class Shell:
            def run(self, host, stage, operation, script):
                scripts.append(script)
                return listed if "working_dir" in script else listed.split("\nstack")[0]

        deployment = deploy.Deployment.__new__(deploy.Deployment)
        host = hosts.Host("node-1", "NARWHAL_NODE_1_SSH", None, ("router",))
        found = deployment.unrecorded(Shell(), host, run_id, stack=True)
        self.assertEqual(
            found,
            [
                ("run", "router", True, "c1"),
                ("run", "sidecar-2", False, "c2"),
                ("run", "load-balancer", True, "c3"),
                ("stack", "prometheus", True, "c7"),
                ("stack", "grafana", False, "c8"),
            ],
        )
        self.assertEqual(
            deployment.unrecorded(Shell(), host, run_id, stack=False),
            [found[0], found[1], found[2]],
        )
        self.assertIn(f"--filter label=io.narwhal.run={run_id} ", scripts[0])
        self.assertIn("--filter label=com.docker.compose.project.working_dir ", scripts[0])
        self.assertNotIn("compose", scripts[1])

    def test_down_stops_what_a_renamed_host_holds(self):
        # The record names node-2, which the fleet file calls worker-b.
        self.deploy("run")
        hosts = deploy.discovery.derive_hosts

        def renamed(env):
            return [
                dataclasses.replace(host, id="worker-b") if host.id == "node-2" else host
                for host in hosts(env)
            ]

        with patch.object(deploy.discovery, "derive_hosts", renamed):
            code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.units, {})
        self.assertEqual(self.fleet.containers, {})
        self.assertFalse(self.fleet.monitoring_up)
        there = {p["name"]: p for p in result["data"]["processes"]}
        self.assertTrue(all(process["stopped"] for process in there.values()), there)
        self.assertEqual({p["host"] for p in there.values()} - {"node-1", "worker-b"}, set())
        self.assertFalse(any("host_left" in p for p in result["data"]["processes"]))

    def test_down_reports_a_replaced_container_under_its_hosts_new_name(self):
        self.deploy("run")
        standby = next(
            unit
            for unit in self.fleet.units
            if unit.startswith("node-2:") and unit.endswith("-router")
        )
        del self.fleet.units[standby]
        # The machine is worker-b, and a later start replaced its router.
        self.fleet.units[standby.replace("node-2:", "worker-b:")] = ("a-later-start", "start", 0)
        hosts = deploy.discovery.derive_hosts

        def renamed(env):
            return [
                dataclasses.replace(host, id="worker-b") if host.id == "node-2" else host
                for host in hosts(env)
            ]

        with patch.object(deploy.discovery, "derive_hosts", renamed):
            code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "router", "worker-b"),
            {
                "name": "router",
                "host": "worker-b",
                "stopped": True,
                "removed_unrecorded": ["a-later-start"],
            },
        )
        self.assertFalse(any("host_left" in p for p in result["data"]["processes"]))
        self.assertFalse(any(unit.endswith("-router") for unit in self.fleet.units))

    def test_down_names_a_process_whose_host_left_the_fleet_and_stops_the_rest(self):
        self.deploy("run")
        standby = next(
            unit
            for unit in self.fleet.units
            if unit.startswith("node-2:") and unit.endswith("-router")
        )
        del self.fleet.units[standby]
        hosts = deploy.discovery.derive_hosts
        with patch.object(
            deploy.discovery,
            "derive_hosts",
            lambda env: [host for host in hosts(env) if host.id != "node-2"],
        ):
            code, result = self.deploy("down")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                again = fleet_files.main(["deploy", "down", "--run", str(self.run)])
        self.assertEqual((code, again), (0, 0), result)
        self.assertEqual(
            self.process(result, "router", "node-2"),
            {"name": "router", "host": "node-2", "stopped": False, "host_left": True},
        )
        self.assertTrue(self.process(result, "router")["stopped"])
        self.assertTrue(self.process(result, "witness")["stopped"])
        self.assertIn(
            "router on node-2: not found on the fleet's hosts; the fleet file no longer names "
            "node-2",
            out.getvalue().splitlines(),
        )

    def keyed_run(self, key: str) -> dict:
        os.environ["NARWHAL_ENGINE_KEY"] = key
        code, result = self.deploy("run", "--until", "roles")
        self.assertEqual(code, 0, result)
        return result

    def test_the_run_record_digests_of_the_engine_key_need_the_run_salt(self):
        key = "3" * 64
        self.keyed_run(key)
        text = (self.run / "run.json").read_text()
        record = run_record.read(self.run)
        # No file an attempt wrote, such as a role environment, appears by its SHA-256.
        written = [
            self.run / output["path"]
            for entry in record["stages"].values()
            for output in entry["outputs"]
        ]
        self.assertTrue(written)
        for path in written:
            self.assertNotIn(digest(path), text)
        env = dict(os.environ)
        guesses = {
            guess: deploy.inputs({**env, "NARWHAL_ENGINE_KEY": guess})["discovery"].digest
            for guess in (("1" * 64), ("2" * 64), key, ("4" * 64))
        }
        # Offline, no guess matches a digest the record holds, the right one included.
        self.assertEqual([g for g, d in guesses.items() if d.split(":")[1] in text], [])
        # With the run's salt, only the right guess matches the discovery input.
        salt = run_record.find_salt(self.run)
        recorded = record["inputs"]["discovery"]["digest"]
        self.assertEqual(
            [g for g, d in guesses.items() if run_record.keyed(salt, d) == recorded], [key]
        )
        for value in record["inputs"].values():
            self.assertRegex(value["digest"], "^hmac-sha256:[0-9a-f]{64}$")
        for entry in record["stages"].values():
            for output in entry["outputs"]:
                self.assertEqual(set(output), {"path", "hmac_sha256", "size", "mode"})
        info = (self.run / run_record.SALT).stat()
        self.assertEqual((info.st_mode & 0o777, info.st_size), (0o600, 32))

    def test_plan_refuses_a_missing_or_short_control_token(self):
        for token, problem in (
            (None, "set routerToken in the secrets file to the router control token"),
            ("", "set routerToken in the secrets file to the router control token"),
            ("a" * 63, "must hold at least 32 random bytes"),
            ("A" * 42, "must hold at least 32 random bytes"),
            ("a b" * 30, "must hold at least 32 random bytes"),
        ):
            with self.subTest(token=token):
                os.environ.pop(ROUTER_TOKEN_ENV, None)
                if token is not None:
                    os.environ[ROUTER_TOKEN_ENV] = token
                code, result = self.deploy("plan")
                self.assertEqual(code, 2, result)
                messages = [error["message"] for error in result["errors"]]
                self.assertTrue(any(problem in m for m in messages), messages)
        self.assertFalse(self.run.exists())
        os.environ[ROUTER_TOKEN_ENV] = "A_-" * 15
        self.assertEqual(self.deploy("plan")[0], 0)

    def test_plan_refuses_a_control_token_equal_to_the_engine_key(self):
        os.environ["NARWHAL_ENGINE_KEY"] = os.environ[ROUTER_TOKEN_ENV]
        code, result = self.deploy("plan")
        self.assertEqual(code, 2, result)
        messages = [error["message"] for error in result["errors"]]
        self.assertTrue(any("equals the engine API key" in m for m in messages), messages)
        self.assertFalse(self.run.exists())

    def test_plan_refuses_an_environment_that_still_sets_deployment_variables(self):
        path, _ = fleet_files.write(os.environ, self.root / "fleet-file")
        os.environ["NARWHAL_DEPLOYMENT_REVISION"] = "b" * 40
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(
                ["deploy", "plan", "--run", str(self.run), "--fleet", str(path), "--format", "json"]
            )
        result = json.loads(out.getvalue())
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("NARWHAL_TTFT_S is retired: set spec.slo.ttftS", messages)
        self.assertTrue(
            any(
                m.startswith("NARWHAL_DEPLOYMENT_REVISION is retired")
                and "spec.release.manifestSha256" in m
                for m in messages
            ),
            messages,
        )
        self.assertFalse(self.run.exists())

    def test_plan_refuses_an_env_file_and_names_each_replacement(self):
        env_file = self.root / ".env"
        env_file.write_text("".join(f"{k}='{v}'\n" for k, v in sorted(self.env.items())))
        code, result = self.deploy("plan", "--fleet", str(env_file))
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("is an .env file", messages[0])
        self.assertIn(
            "NARWHAL_NODE_2_SSH is retired: set spec.ssh.hosts[].destination, of the host "
            "spec.engines.nodes[1].node names",
            messages,
        )
        self.assertIn(
            "NARWHAL_STANDBY_ROUTER_URL is retired: set spec.ssh.standby.url",
            messages,
        )
        self.assertFalse(self.run.exists())

    def test_no_run_file_or_log_holds_the_control_token(self):
        self.assertEqual(self.deploy("run")[0], 0)
        token = CONTROL_TOKEN.encode()
        plain = hashlib.sha256(token).hexdigest().encode()
        for path in self.run.rglob("*"):
            if not path.is_file():
                continue
            with self.subTest(path=str(path.relative_to(self.run))):
                if images.ROLES in path.relative_to(self.run).parts[:-2]:
                    # The role files carry the token to the routers' and witness's hosts, so
                    # they stay private to this user.
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    continue
                self.assertNotIn(token, path.read_bytes())
                self.assertNotIn(plain, path.read_bytes())
        self.assertNotIn(CONTROL_TOKEN, self.stderr.getvalue())
        for value in run_record.read(self.run)["inputs"].values():
            self.assertRegex(value["digest"], "^hmac-sha256:[0-9a-f]{64}$")

    def test_a_changed_control_token_reruns_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        os.environ[ROUTER_TOKEN_ENV] = "d4" * 32
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertTrue(
            {"discover", "roles[node-1]", *(f"router-start[{host}]" for host in ROUTERS)}
            <= self.ran(result)
        )
        self.assertEqual(self.ran(self.deploy("run")[1]), set())

    def test_a_changed_engine_key_reruns_the_stages_its_input_feeds(self):
        self.keyed_run("1" * 64)
        salt = (self.run / run_record.SALT).read_bytes()
        self.assertEqual(self.ran(self.keyed_run("1" * 64)), set())
        self.assertTrue({"discover", "roles[node-1]"} <= self.ran(self.keyed_run("2" * 64)))
        # The salt is made once.
        self.assertEqual((self.run / run_record.SALT).read_bytes(), salt)

    def test_a_record_of_an_earlier_version_is_refused_with_the_way_on(self):
        self.keyed_run("1" * 64)
        document = json.loads((self.run / "run.json").read_text())
        self.assertEqual(document["schema_version"], 7)
        for version in (2, 6):
            with self.subTest(version=version):
                # As a runner of that version wrote it, with the package and install stages.
                (self.run / "run.json").write_text(
                    json.dumps({**document, "schema_version": version})
                )
                os.environ["NARWHAL_ENGINE_KEY"] = "1" * 64
                code, result = self.deploy("run", "--until", "images")
                self.assertEqual(code, 2, result)
                message = result["errors"][0]["message"]
                self.assertIn(f"is a version {version} run record", message)
                self.assertIn("start a new run directory", message)

    def test_a_salt_other_users_can_read_is_refused(self):
        self.keyed_run("1" * 64)
        (self.run / run_record.SALT).chmod(0o644)
        os.environ["NARWHAL_ENGINE_KEY"] = "1" * 64
        code, result = self.deploy("run", "--until", "images")
        self.assertEqual(code, 2, result)
        self.assertIn("run.salt must be a regular file", result["errors"][0]["message"])

    def test_status_and_down_refuse_a_run_directory_other_users_may_enter(self):
        self.deploy("run")
        units = dict(self.fleet.units)
        self.run.chmod(0o750)
        for action in ("status", "down"):
            code, result = self.deploy(action)
            self.assertEqual(code, 2, result)
            self.assertIn("lets other users in", result["errors"][0]["message"])
        self.assertEqual(self.fleet.units, units)
        self.run.chmod(0o700)
        record = self.run / "run.json"
        moved = self.run / "elsewhere.json"
        record.rename(moved)
        record.symlink_to(moved)
        for action in ("status", "down"):
            code, result = self.deploy(action)
            self.assertEqual(code, 2, result)
            self.assertIn("must be a regular file", result["errors"][0]["message"])
        self.assertEqual(self.fleet.units, units)


SLO_RERUN = {"fleet-limits"} | {
    f"{stage}[{host}]" for stage in ("preflight", "router-start") for host in ROUTERS
}


WITNESS_URL = "http://10.0.0.1:8470"


def witness_pair(env: dict[str, str]) -> dict[str, str]:
    """Return `env` with the pair electing through a witness on the load balancer's host, node-1.

    Every pair does.
    """
    return {**env, "NARWHAL_WITNESS_URL": WITNESS_URL}


class WitnessPairTests(unittest.TestCase):
    """A router pair that elects its primary through `narwhal-witness`, with no shared storage."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.fleet = Fleet(self.root)
        self.fleet.env = witness_pair(self.fleet.env)
        self.run = self.fleet.run_directory
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.fleet.patched())
        stack.enter_context(patch.dict(os.environ, self.fleet.env, clear=True))
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    deploy = DeployTests.deploy
    ran = DeployTests.ran

    def test_run_starts_the_witness_and_both_routers_on_it_instead_of_a_lease_file(self):
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual(self.ran(result), every_stage())
        argv = self.fleet.argv["witness"]
        self.assertEqual(argv[0], "narwhal-witness")
        root = f"/home/deploy/Narwhal-deploy/{run_record.read(self.run)['run_id']}"
        # The state lives in the deployment directory, outside every run.
        self.assertEqual(argv[argv.index("--state") + 1], f"{root}/witness/lease.json")
        self.assertEqual(argv[argv.index("--host") + 1 :], ["10.0.0.1", "--port", "8470"])
        router = self.fleet.argv["router"]
        self.assertEqual(router[router.index("--lease-url") + 1], WITNESS_URL)
        self.assertNotIn("--lease-path", router)
        self.assertNotIn("--lease-witness", router)
        # Both router hosts read the lease through the witness before either router starts.
        self.assertEqual(self.fleet.calls["read the witness lease"], 2)
        self.assertEqual(self.fleet.calls["claim the probe lease"], 0)
        self.assertIn(f"--witness-url {WITNESS_URL}", self.fleet.monitoring_command)
        assert_stack_accepts(self, self.fleet.monitoring_command)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), set())

    def test_a_router_host_that_cannot_reach_the_witness_stops_the_run(self):
        self.fleet.witness_unreachable = {"node-2"}
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        error = result["errors"][0]
        self.assertEqual(error["stage"], "witness-start")
        self.assertIn("node-2 cannot read the lease at http://10.0.0.1:8470", error["message"])
        self.assertEqual(self.fleet.calls["start router"], 0)

    def test_the_primary_waits_out_a_witness_that_started_without_its_state(self):
        # The witness reads half its 30 s hold left. Each stage says that is the remainder.
        self.fleet.witness_hold = 15.0
        waits = []
        with patch.object(deploy, "_pause", waits.append):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(waits, [15.0])
        said = self.stderr.getvalue()
        self.assertIn(
            "the lease is at epoch 0, and the witness, started without its state file, grants "
            "no lease for another 15s of its 30s hold",
            said,
        )
        self.assertIn(
            "router-start: the witness, started without its state file, grants no lease for "
            "another 15s of its 30s hold; node-1's router starts then",
            said,
        )

    def test_a_restarted_witness_reruns_only_its_own_stage(self):
        self.deploy("run")
        self.fleet.restart_unit("witness")
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), set())
        self.fleet.units.pop(next(n for n in self.fleet.units if n.endswith("-witness")))
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), {"witness-start"})

    def test_a_witness_replaced_for_a_real_change_stops_and_starts_in_one_command(self):
        self.deploy("run")
        starts = self.fleet.calls["start router"]
        # Another start took the container's name, so the recorded witness is gone and its stage
        # starts its own again.
        unit = next(n for n in self.fleet.units if n.endswith("-witness"))
        _, invocation, restarts = self.fleet.units[unit]
        self.fleet.units[unit] = (uuid.uuid4().hex, invocation, restarts)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), {"witness-start"})
        # The old witness stopped in the command that started the new one, not on its own.
        self.assertEqual(self.fleet.calls["replace witness"], 1)
        self.assertEqual(self.fleet.calls[f"stop {unit}"], 0)
        # The primary's router kept its unit throughout.
        self.assertEqual(self.fleet.calls["start router"], starts)

    def test_a_changed_witness_url_restarts_both_routers_on_it(self):
        self.deploy("run")
        starts = self.fleet.calls["start router"]
        # The witness on the load balancer's host listens at the load balancer's address.
        os.environ["NARWHAL_LOAD_BALANCER_URL"] = "http://10.0.0.3:8080"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertNotIn("discover", self.ran(result))
        self.assertEqual(self.fleet.calls["start router"], starts + 2)
        for host in ROUTERS:
            argv = self.fleet.argv[f"{host}:router"]
            self.assertEqual(argv[argv.index("--lease-url") + 1], "http://10.0.0.3:8470")

    def test_a_witness_read_aimed_at_another_address_fails_the_run(self):
        # The stubbed hosts answer a read only at the address the witness listens at.
        build = deploy._host_http

        def misdirected(remote_dir: str, *args: str, role: str | None = None) -> str:
            if args[:1] == ("witness",):
                args = ("witness", "http://10.0.0.9:8470")
            return build(remote_dir, *args, role=role)

        with patch.object(deploy, "_host_http", misdirected):
            code, result = self.deploy("run")
        self.assertNotEqual(code, 0, result)
        self.assertIn("http://10.0.0.9:8470", json.dumps(result))

    def test_down_stops_the_witness_after_the_routers(self):
        self.deploy("run")
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        stopped = [(p["name"], p["stopped"]) for p in result["data"]["processes"]]
        self.assertIn(("witness", True), stopped)
        names = [name for name, _ in stopped]
        self.assertLess(names.index("router"), names.index("witness"))
        self.assertFalse(any(name.endswith("-witness") for name in self.fleet.units))

    def stops(self) -> Any:
        """Record when each stop of `down` starts and ends, by the kind of process it stops."""
        events: list[tuple[str, str]] = []
        run, terminate = deploy_hosts._SSH.run, deploy_hosts._Units._terminate
        kinds = {
            "remove the monitoring containers": "monitoring",
            "remove the HAProxy container": "load-balancer",
            "list the run's containers": "unrecorded",
        }

        def kind_of(operation: str) -> str:
            if operation.startswith("remove the run's engine-"):
                return "launched"
            if operation.startswith("remove the engine-"):
                return "engine"
            return kinds.get(operation, "")

        def recorded(kind: str, call: Any) -> Any:
            events.append(("start", kind))
            try:
                return call()
            finally:
                events.append(("end", kind))

        def ssh_run(ssh: Any, host: Any, stage: str, operation: str, *args: Any, **kw: Any) -> Any:
            kind = kind_of(operation) if stage == "down" else ""
            if not kind:
                return run(ssh, host, stage, operation, *args, **kw)
            return recorded(kind, lambda: run(ssh, host, stage, operation, *args, **kw))

        def units_terminate(units: Any, container: Any) -> None:
            kind = container.container.split("-")[2]
            recorded(kind, lambda: terminate(units, container))

        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(deploy_hosts._SSH, "run", ssh_run))
        stack.enter_context(patch.object(deploy_hosts._Units, "_terminate", units_terminate))
        return stack, events

    def test_down_stops_each_kind_after_the_kinds_before_it(self):
        self.deploy("run")
        stack, events = self.stops()
        with stack:
            code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        order = (
            "monitoring",
            "load-balancer",
            "router",
            "witness",
            "sidecar",
            "unrecorded",
            "engine",
            "launched",
        )
        self.assertEqual({kind for _, kind in events}, set(order))
        for earlier, later in itertools.pairwise(order):
            last_end = max(i for i, event in enumerate(events) if event == ("end", earlier))
            first_start = min(i for i, event in enumerate(events) if event == ("start", later))
            self.assertLess(last_end, first_start, (earlier, later, events))

    def test_down_stops_the_processes_of_one_kind_at_once(self):
        self.deploy("run")
        # Each stop of a sidecar or an engine, and each host's search, waits until another of
        # its kind is under way. One stop at a time, the first waits out the barrier and fails.
        together = {kind: threading.Barrier(2, timeout=20) for kind in ("sidecar", "engine")}
        hosts = deploy.discovery.derive_hosts(self.fleet.env)
        together["unrecorded"] = threading.Barrier(len(hosts), timeout=20)
        run, terminate = deploy_hosts._SSH.run, deploy_hosts._Units._terminate

        def ssh_run(ssh: Any, host: Any, stage: str, operation: str, *args: Any, **kw: Any) -> Any:
            if re.fullmatch(r"remove the engine-\d+ container", operation):
                together["engine"].wait()
            if operation == "list the run's containers":
                together["unrecorded"].wait()
            return run(ssh, host, stage, operation, *args, **kw)

        def units_terminate(units: Any, container: Any) -> None:
            if "-sidecar-" in container.container:
                together["sidecar"].wait()
            terminate(units, container)

        with (
            patch.object(deploy_hosts._SSH, "run", ssh_run),
            patch.object(deploy_hosts._Units, "_terminate", units_terminate),
        ):
            code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(all(p["stopped"] for p in result["data"]["processes"]), result)
        self.assertEqual(
            [p["name"] for p in result["data"]["processes"]],
            [
                "monitoring",
                "load-balancer",
                "router",
                "router",
                "witness",
                "sidecar-1",
                "sidecar-2",
                "engine-1",
                "engine-2",
            ],
        )
        # With --concurrency 1, the stops of one kind go one after another.
        self.deploy("run")
        stack, events = self.stops()
        with stack:
            code, result = self.deploy("down", "--concurrency", "1")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            events,
            [event for _, kind in events[::2] for event in (("start", kind), ("end", kind))],
        )

    def test_down_stops_at_the_kind_whose_host_does_not_answer(self):
        self.deploy("run")
        run = deploy_hosts._SSH.run
        tried: list[str] = []

        def ssh_run(ssh: Any, host: Any, stage: str, operation: str, *args: Any, **kw: Any) -> Any:
            if stage == "down" and host.id == "node-2":
                tried.append(operation)
                raise deploy.RemoteError(host.id, stage, operation, ssh.log(host), ": timed out")
            return run(ssh, host, stage, operation, *args, **kw)

        with patch.object(deploy_hosts._SSH, "run", ssh_run):
            code, result = self.deploy("down")
        self.assertNotEqual(code, 0, result)
        self.assertIn("node-2", json.dumps(result["errors"]))
        # The search of the hosts for unrecorded containers stopped at node-2, after the
        # supervised processes. No engine was stopped.
        self.assertEqual(tried, ["list the run's containers"])
        self.assertEqual(self.fleet.units, {})
        self.assertLessEqual({"engine-1", "engine-2"}, set(self.fleet.containers))

    def test_plan_says_which_host_loss_the_layout_survives(self):
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertIn(
            "The router pair elects its primary through narwhal-witness. It keeps serving "
            "through the loss of node-2 (standby router), and stops when node-1 (primary "
            "router, load balancer, witness) is lost. Put spec.ssh.loadBalancer.host on a third "
            "host to survive the loss of either router host. A witness that starts without its "
            "state file grants no lease for 30s, so a first start of the pair serves up to 30s "
            "after witness-start",
            result["data"]["notes"],
        )

    def test_witness_inputs_are_checked_before_any_host_is_touched(self):
        # The fleet spec derives these variables from spec.ssh.lease. The problems name it.
        for change, problem in (
            ({"NARWHAL_WITNESS_URL": ""}, "give spec.ssh.lease.witnessHost a destination"),
            ({"NARWHAL_WITNESS_URL": "http://127.0.0.1:8470"}, "a loopback address"),
        ):
            with self.subTest(change=change):
                with self.assertRaises(deploy.InputError) as raised:
                    deploy.pair({**self.fleet.env, **change})
                self.assertTrue(
                    any(problem in p for p in raised.exception.problems), raised.exception
                )


class LayoutTests(unittest.TestCase):
    """What `plan` says each router layout survives."""

    def test_each_layout_names_the_host_losses_it_survives(self):
        env = Fleet(Path(tempfile.mkdtemp())).env
        third = {"NARWHAL_LOAD_BALANCER_SSH": "deploy@h3"}
        cases = (
            (
                env,
                "through narwhal-witness. It keeps serving through the loss of node-2 (standby "
                "router), and stops when node-1 (primary router, load balancer, witness) is "
                "lost. Put spec.ssh.loadBalancer.host on a third host",
            ),
            (
                {**witness_pair(env), **third},
                "through narwhal-witness. It keeps serving through the loss of node-1 (primary "
                "router) or node-2 (standby router), and stops when load-balancer (load "
                "balancer, witness) is lost. A witness",
            ),
            (
                {**witness_pair(env), **third, "NARWHAL_WITNESS_SSH": "deploy@h2"},
                "It keeps serving through the loss of node-1 (primary router), and stops when "
                "node-2 (standby router, witness) or load-balancer (load balancer) is lost. Put "
                "spec.ssh.lease.witnessHost on a third host",
            ),
            (one_host(env), "no router failover"),
        )
        for layout, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(expected, deploy.survival(layout))


PAIR_INPUTS = (
    "NARWHAL_STANDBY_ROUTER_SSH",
    "NARWHAL_STANDBY_ROUTER_URL",
    "NARWHAL_LOAD_BALANCER_URL",
    "NARWHAL_WITNESS_URL",
    "NARWHAL_HAPROXY_IMAGE",
)


# Engine 2's own ports where it shares a host with engine 1, which holds the fleet's.
SECOND_ENGINE_PORTS = {
    "NARWHAL_NODE_2_ENGINE_PORT": "8002",
    "NARWHAL_NODE_2_ATTEST_PORT": "9002",
    "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "5602",
    "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "20100-20199",
}


def one_host(env: dict[str, str]) -> dict[str, str]:
    """`env` with both engines and the only router on node 1's host, and no standby."""
    single = {name: value for name, value in env.items() if name not in PAIR_INPUTS}
    return {**single, **SECOND_ENGINE_PORTS, "NARWHAL_NODE_2_SSH": single["NARWHAL_NODE_1_SSH"]}


class SingleRouterTests(unittest.TestCase):
    """A fleet on one SSH host.

    It has its engines and one router, with no standby, lease or load balancer.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.fleet = Fleet(self.root)
        self.fleet.env = one_host(self.fleet.env)
        self.run = self.fleet.run_directory
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.fleet.patched())
        stack.enter_context(patch.dict(os.environ, self.fleet.env, clear=True))
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def deploy(self, action: str, *args: str) -> tuple[int, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fleet_files.main(["deploy", action, "--run", str(self.run), *args])
        return code, out.getvalue(), err.getvalue()

    def test_the_inventory_puts_the_engines_and_the_router_on_one_host(self):
        [host] = discovery.derive_hosts(self.fleet.env)
        self.assertEqual(host.roles, ("engine-1", "engine-2", "router"))
        self.assertIn("router", deploy.inputs(self.fleet.env))

    def test_plan_says_once_that_the_fleet_has_no_router_failover(self):
        code, out, _ = self.deploy("plan")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("no router failover"), 1, out)
        self.assertNotIn("witness-start", out)
        self.assertNotIn("load-balancer", out)
        code, result = self.json("plan")
        self.assertIn(deploy.SINGLE_ROUTER, result["data"]["notes"])

    def test_run_starts_one_router_without_a_lease_and_monitors_it(self):
        code, out, err = self.deploy("run")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("no router failover"), 1, out)
        self.assertNotIn("witness-start", out)
        self.assertNotIn("load-balancer", out)
        self.assertIn("router-start[node-1]: passed", out)
        self.assertEqual(self.fleet.calls["start router"], 1)
        argv = self.fleet.argv["router"]
        for flag in ("--lease-path", "--lease-witness", "--standby-of", "--first-start-primary"):
            self.assertNotIn(flag, argv)
        self.assertNotIn("load-balancer", self.fleet.containers)
        command = self.fleet.monitoring_command
        self.assertEqual(command.count("--router-url"), 1, command)
        self.assertNotIn("--targets-url", command)
        assert_stack_accepts(self, command)
        self.assertTrue(all("http://10.0.0.1:8000" in s for s in self.fleet.measured))
        # A rerun finds the router running and repeats nothing.
        code, out, err = self.deploy("run")
        self.assertEqual(code, 0, err)
        self.assertIn("0 stage instances ran", out)

    def json(self, action: str) -> tuple[int, dict]:
        code, out, _ = self.deploy(action, "--format", "json")
        return code, json.loads(out)


class InputTests(unittest.TestCase):
    def setUp(self):
        self.env = Fleet(Path(tempfile.mkdtemp())).env

    def test_a_weak_engine_key_is_refused_and_a_generated_one_passes(self):
        # A copy of the run directory holds a keyed digest of the key beside the key's salt.
        for weak in ("hunter2-secret", "s3cret", "a" * 63, "sk-" + "x" * 30):
            with self.subTest(weak=weak), self.assertRaises(deploy.InputError) as refused:
                deploy.inputs({**self.env, "NARWHAL_ENGINE_KEY": weak})
            problems = refused.exception.problems
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("NARWHAL_ENGINE_KEY must hold at least 32 random bytes", problems[0])
            self.assertIn("narwhal deploy init --engine-key", problems[0])
            self.assertNotIn(weak, problems[0])
        # What init --engine-key writes, a base64url key of that length, and no key at all.
        for strong in (secrets.token_hex(32), secrets.token_urlsafe(32), ""):
            deploy.inputs({**self.env, "NARWHAL_ENGINE_KEY": strong})

    def refused(self, **values: str) -> list[str]:
        """Return the problems `inputs` names in the fleet with `values` changed."""
        with self.assertRaises(deploy.InputError) as caught:
            deploy.inputs({**self.env, **values})
        return list(caught.exception.problems)

    def test_an_engine_url_or_address_discover_would_refuse_is_named_with_its_form(self):
        for url in ("http://192.0.2.10:8001/", "http://192.0.2.10", "https://192.0.2.10:8001"):
            with self.subTest(url=url):
                self.assertEqual(
                    self.refused(NARWHAL_NODE_1_URL=url),
                    [
                        f"engine-1: NARWHAL_NODE_1_URL {url!r} must be http://HOST:PORT, with no "
                        "path, such as http://192.0.2.10:8001"
                    ],
                )
        [problem] = self.refused(NARWHAL_NODE_2_ATTESTATION_URL="http://192.0.2.10:9002")
        self.assertIn("must be http://HOST:PORT/v1/attestation", problem)
        for address in ("node-one", "[2001:db8::10]", "192.0.2.10:8001"):
            with self.subTest(address=address):
                self.assertEqual(
                    self.refused(NARWHAL_NODE_1_IP=address),
                    [
                        f"engine-1: NARWHAL_NODE_1_IP {address!r} must be an IP address of the "
                        "engine's fabric interface, such as 192.0.2.10 or 2001:db8::10, without "
                        "brackets or a port"
                    ],
                )
        deploy.inputs(
            {
                **self.env,
                "NARWHAL_NODE_1_URL": "http://192.0.2.10:8001",
                "NARWHAL_NODE_1_ATTESTATION_URL": "http://192.0.2.10:9001/v1/attestation",
                "NARWHAL_NODE_1_IP": "2001:db8::10",
            }
        )

    def test_a_router_pair_refuses_a_wildcard_origin(self):
        for name in ("NARWHAL_ROUTER_URL", "NARWHAL_STANDBY_ROUTER_URL"):
            for host in ("0.0.0.0", "[::]"):
                with self.subTest(name=name, host=host):
                    [problem] = self.refused(**{name: f"http://{host}:8000"})
                    self.assertTrue(problem.startswith(f"set {name} to an address"), problem)
                    self.assertIn(f"not the wildcard address {host.strip('[]')}", problem)
        [problem] = self.refused(NARWHAL_WITNESS_URL="http://0.0.0.0:8470")
        self.assertIn("a wildcard address that names no host", problem)

    def test_an_unknown_engine_backend_is_named_with_the_known_ones(self):
        [problem] = self.refused(NARWHAL_ENGINE_BACKEND="nonesuch")
        self.assertRegex(
            problem,
            r"^NARWHAL_ENGINE_BACKEND: unknown engine backend 'nonesuch': known ones are .*vllm",
        )

    def changed(self, **values: str) -> set[str]:
        before = deploy.inputs(self.env)
        after = deploy.inputs({**self.env, **values})
        return {name for name in before if before[name].digest != after[name].digest}

    def test_each_input_reruns_only_its_own_fact(self):
        self.assertEqual(self.changed(NARWHAL_TTFT_S="5"), {"slo"})
        self.assertEqual(self.changed(NARWHAL_ROUTER_OVERHEAD_S="0.1"), {"slo"})
        self.assertEqual(self.changed(NARWHAL_FIRST_TOKEN_MARGIN_S="1"), {"deadline_margin"})
        self.assertEqual(self.changed(NARWHAL_PROFILE_WARMUP_REQUESTS="4"), {"profiling"})
        self.assertEqual(self.changed(NARWHAL_CALIBRATION_SAMPLES="200"), {"calibration"})
        self.assertEqual(self.changed(NARWHAL_FABRIC_BURST="3"), {"fabric_workload"})
        self.assertEqual(self.changed(NARWHAL_FABRIC_TEST_PORT="5202"), {"fabric_test"})
        self.assertEqual(self.changed(NARWHAL_RDMA_GID_INDEX="3"), {"fabric_test"})
        # A setting the router role files hold also changes `role_settings`, which reruns `roles`.
        # tests.deployment.test_role_inputs covers each of them.
        self.assertEqual(
            self.changed(NARWHAL_ROUTER_URL="http://10.0.0.1:9000"), {"router", "role_settings"}
        )
        self.assertEqual(self.changed(NARWHAL_WITNESS_URL="http://10.0.0.2:8470"), {"router"})
        self.assertEqual(
            self.changed(NARWHAL_GRAFANA_BIND_ADDRESS="127.0.0.1"), {"monitoring", "role_settings"}
        )
        self.assertEqual(
            self.changed(NARWHAL_TARGETS_URL="http://192.0.2.9:8080"), {"role_settings"}
        )
        self.assertEqual(self.changed(NARWHAL_LOAD_BALANCER_SSH="deploy@h2"), {"router_hosts"})
        self.assertEqual(self.changed(NARWHAL_STANDBY_ROUTER_SSH="deploy@h3"), {"router_hosts"})
        # Node 2 runs engine 2 and the standby router.
        self.assertEqual(
            self.changed(NARWHAL_NODE_2_SSH="deploy@h3"), {"destinations", "router_hosts"}
        )
        self.assertEqual(self.changed(NARWHAL_MODEL_DIR="/models/other"), {"discovery"})
        self.assertEqual(self.changed(NARWHAL_STAGE_TIMEOUT_SECONDS="60"), set())

    def test_secrets_enter_only_as_digests(self):
        inputs = deploy.inputs({**self.env, "NARWHAL_ENGINE_KEY": ("5" * 64)})
        self.assertNotIn(("5" * 64), json.dumps({k: vars(v) for k, v in inputs.items()}))
        self.assertNotIn(CONTROL_TOKEN, json.dumps({k: vars(v) for k, v in inputs.items()}))
        self.assertEqual(self.changed(NARWHAL_ROUTER_TOKEN="d4" * 32), {"discovery"})

    def test_every_malformed_input_is_named(self):
        env = {
            **self.env,
            "NARWHAL_ROUTER_URL": "router:8000",
            "NARWHAL_FIRST_TOKEN_MARGIN_S": "0",
            "NARWHAL_CALIBRATION_SAMPLES": "99",
            "NARWHAL_FLEET_NAME": "Fleet A",
            "NARWHAL_ALERTMANAGER_URL": "alertmanager:9093",
        }
        del env["NARWHAL_CALIBRATION_INPUT_TOKENS"]
        with self.assertRaises(deploy.InputError) as caught:
            deploy.inputs(env)
        self.assertEqual(
            set(caught.exception.problems),
            {
                "set NARWHAL_FIRST_TOKEN_MARGIN_S to a positive number",
                "set NARWHAL_CALIBRATION_INPUT_TOKENS to comma-separated positive integers",
                "set NARWHAL_ROUTER_URL to the router's http://HOST:PORT",
                "set NARWHAL_FLEET_NAME to the fleet's name, lowercase letters, digits, '.', '_' "
                "or '-', which labels every series",
                "NARWHAL_ALERTMANAGER_URL 'alertmanager:9093' needs http(s)://HOST:PORT",
                f"set NARWHAL_CALIBRATION_SAMPLES to an integer of at least "
                f"{MIN_SAMPLES_PER_GROUP}",
            },
        )


if __name__ == "__main__":
    unittest.main()
