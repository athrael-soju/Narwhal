import contextlib
import io
import itertools
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

from narwhal.deployment import remote
from narwhal.deployment.capacity import feasibility
from narwhal.deployment.pipeline import commands, run_record, supervision
from narwhal.deployment.provision import discovery
from narwhal.deployment.spec import hosts
from narwhal.deployment.spec import inputs as deploy_inputs
from narwhal.deployment.ssh import inputs as ssh_inputs
from narwhal.deployment.ssh.target import deployment as deploy
from narwhal.deployment.ssh.target import routers, supervised
from narwhal.observability.stack.start import cli as stack_cli
from narwhal.profiling.calibration import MIN_SAMPLES_PER_GROUP
from tests import CONTROL_TOKEN
from tests.deployment import deploy_hosts, fleet_files
from tests.deployment.deploy_hosts import (
    HOSTS,
    PAIR_INPUTS,
    ROUTERS,
    SECOND_ENGINE_PORTS,
    SLO_RERUN,
    DeployCase,
    Fleet,
    one_host,
)

ENGINES = ("engine-1", "engine-2")
EDGES = ("node-1-to-node-2", "node-2-to-node-1")
UNITS = 5


def assert_stack_accepts(test: unittest.TestCase, command: str) -> None:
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


class DeployTests(DeployCase):
    def test_a_fleet_file_sets_up_no_fleet_control(self):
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
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        words = shlex.split(self.fleet.monitoring_command)
        listeners = dict(word.split("=", 1) for word in words[1 : words.index("python")])
        self.assertEqual(listeners["NARWHAL_GRAFANA_BIND_ADDRESS"], "127.0.0.1")
        self.assertEqual(listeners["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"], "127.0.0.1:9090")
        self.assertEqual(listeners["NARWHAL_ALERTMANAGER_URL"], "")
        self.assertIn("NARWHAL_FLEET_NAME", listeners)
        self.assertEqual(listeners["NARWHAL_TARGETS_URL"], "")
        assert_stack_accepts(self, self.fleet.monitoring_command)

    def test_a_changed_role_setting_copies_the_role_files_again_and_keeps_the_fleet(self):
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
        host_image = release.images["narwhal-host"].digest
        ran = {c.image for c in self.fleet.containers_run}
        ran |= {c.image for c in self.fleet.unit_containers.values()}
        self.assertEqual(ran, {host_image})
        self.assertTrue(self.fleet.unit_containers)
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
        self.assertEqual(self.fleet.readmitted, [["n2"], ["n2"]])
        first, second = self.fleet.readmissions
        self.assertIn(". ./runs/deployment/.env.router && ", first)
        self.assertIn(". ./runs/deployment/.env.standby-router && ", second)
        for script in (first, second):
            self.assertIn("http://10.0.0.1:8000", script)
            self.assertNotIn(CONTROL_TOKEN, script)
        self.assertEqual(self.fleet.calls["start router"], 2)
        self.assertEqual(self.fleet.calls["measure the router overhead"], 4)
        self.assertTrue(all("http://10.0.0.1:8000" in s for s in self.fleet.measured))
        self.assertTrue(all("--rounds 5 --warmup 16" in s for s in self.fleet.measured))
        self.assertEqual(self.fleet.calls["start sidecar-2"], 2)

    def test_the_standbys_instance_readmits_through_the_router_that_controls_the_fleet(self):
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
        self.assertFalse({"cache-groups", "fabric-budget[engine-1]", *EDGES} & ran, ran)
        self.assertFalse(any(stage.startswith("fabric-edge") for stage in ran), ran)
        del self.fleet.containers["engine-2"]
        self.fleet.kv_layout = "NHD"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertLessEqual({"cache-groups", "fabric-budget[engine-1]"}, self.ran(result))

    def test_an_engine_container_restarted_in_place_is_removed_before_the_new_start(self):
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
        self.deploy("run")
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
        return sorted(u.split(":")[0] + ":" + u.rsplit("-", 1)[-1] for u in self.fleet.units)

    def test_a_witness_moved_to_another_host_stops_on_the_first(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("node-1:witness", self.units())
        os.environ["NARWHAL_WITNESS_SSH"] = "deploy@h2"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("node-2:witness", self.units())
        self.assertNotIn("node-1:witness", self.units())
        code, result = self.deploy("down")
        self.assertEqual((code, self.units()), (0, []))

    def test_plan_names_the_run_a_fleet_ran_under_its_earlier_name(self):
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
            self.assertEqual(
                [u for u in self.units() if u.endswith(":router")],
                ["node-1:router", "standby-router:router"],
            )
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
        self.assertIn(first, self.fleet.removed)

    def test_a_host_named_like_an_engine_role_keeps_its_own_facts(self):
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
        os.environ["NARWHAL_NODE_2_SSH"] = os.environ["NARWHAL_NODE_1_SSH"]
        os.environ.update(SECOND_ENGINE_PORTS)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertLessEqual(
            {f"{stage}[engine-2]" for stage in ("engine-inspect", "engine-start")}, self.ran(result)
        )

    def test_an_engine_moved_to_another_host_rediscovers_before_the_role_files(self):
        with patch.object(deploy, "load_hosts", hosts.load_hosts):
            self.deploy("run")
            os.environ["NARWHAL_NODE_2_SSH"] = os.environ["NARWHAL_NODE_1_SSH"]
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
        self.assertIn(f"router-start: {routers.GONE}", self.stderr.getvalue())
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

    def test_plan_estimates_from_the_config_json_engine_1_s_host_holds(self):
        self.fleet.model_config = {
            "hidden_size": 2048,
            "num_hidden_layers": 24,
            "num_attention_heads": 16,
            "num_key_value_heads": 4,
            "intermediate_size": 5632,
            "vocab_size": 32000,
            "max_position_embeddings": 32768,
            "torch_dtype": "bfloat16",
        }
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["estimate"]["verdict"], "fits")
        self.assertFalse(
            [note for note in result["data"]["notes"] if "no first-token budget" in note]
        )

    def test_plan_reads_a_restarted_unit_without_running_its_check(self):
        self.deploy("run")
        self.fleet.restart_unit("sidecar-2")
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.verified, [])
        estimate, *notes = result["data"]["notes"]
        self.assertRegex(
            estimate,
            r"^no first-token budget estimate: node-1 holds no \S+/config\.json yet, which the "
            r"model stage stages; give --model with a copy of config\.json to estimate now$",
        )
        self.assertEqual(
            notes,
            [
                ssh_inputs.survival(self.env),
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
                code, result = self.deploy("run")
                self.assertEqual((code, self.ran(result)), (0, set()))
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
                    self.assertEqual(starts, [("node-1", ()), ("node-2", ("node-1",))])
                else:
                    self.assertEqual(starts, [("node-1", ("node-2",)), ("node-2", ("node-1",))])

    def test_docker_lets_a_stopping_router_finish_its_streams(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        # Router default graceful timeout 30 s plus stop grace 10 s; sidecars keep the grace alone.
        self.assertEqual(self.fleet.stop_timeouts["router"], 40)
        self.assertEqual(self.fleet.stop_timeouts["sidecar-1"], supervision.STOP_GRACE_SECONDS)
        limits = run_record.read(self.run)["stages"]["fleet-limits"]["directory"]
        fleet = self.run / limits / "fleet.json"
        document = json.loads(fleet.read_text())
        self.assertEqual(routers.Routers._router_stop_timeout(fleet), 40)
        document.setdefault("serving", {})["graceful_timeout_s"] = 90.0
        fleet.write_text(json.dumps(document))
        self.assertEqual(routers.Routers._router_stop_timeout(fleet), 100)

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
        self.assertEqual(self.fleet.calls["start router"], 3)
        self.assertIn("http://10.0.0.2:8000", self.fleet.measured[-1])
        start = self.run / "stages/router-start/node-1/attempt-2/router.json"
        lease = json.loads(start.read_text())["lease"]
        self.assertEqual((lease["holder"], lease["live"]), ("node-2:token", True))

    def test_a_cold_start_waits_out_a_lease_a_standby_could_still_take_over(self):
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
        self.fleet.overhead_problem = "overhead 0.068s exceeds 0.05s"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertEqual(self.fleet.lease_holder(), "node-1")
        self.fleet.overhead_problem = None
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

    def test_the_lease_names_the_router_of_a_host_id_with_a_colon(self):
        host = hosts.Host("node-1:8000", "NODE_1_SSH", None, ("router",))
        holds = supervised.Supervised.holds
        self.assertTrue(holds({"holder": "node-1:8000:4f2a"}, host))
        self.assertFalse(holds({"holder": "node-1:4f2a"}, host))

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
        """Rerun for a new engine image until `target.at` fails; return the plan after."""
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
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


WITNESS_URL = "http://10.0.0.1:8470"


def witness_pair(env: dict[str, str]) -> dict[str, str]:
    return {**env, "NARWHAL_WITNESS_URL": WITNESS_URL}


class WitnessPairTests(unittest.TestCase):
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
        self.assertEqual(argv[argv.index("--state") + 1], f"{root}/witness/lease.json")
        self.assertEqual(argv[argv.index("--host") + 1 :], ["10.0.0.1", "--port", "8470"])
        router = self.fleet.argv["router"]
        self.assertEqual(router[router.index("--lease-url") + 1], WITNESS_URL)
        self.assertNotIn("--lease-path", router)
        self.assertNotIn("--lease-witness", router)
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
        unit = next(n for n in self.fleet.units if n.endswith("-witness"))
        _, invocation, restarts = self.fleet.units[unit]
        self.fleet.units[unit] = (uuid.uuid4().hex, invocation, restarts)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.ran(result), {"witness-start"})
        self.assertEqual(self.fleet.calls["replace witness"], 1)
        self.assertEqual(self.fleet.calls[f"stop {unit}"], 0)
        self.assertEqual(self.fleet.calls["start router"], starts)

    def test_a_changed_witness_url_restarts_both_routers_on_it(self):
        self.deploy("run")
        starts = self.fleet.calls["start router"]
        os.environ["NARWHAL_LOAD_BALANCER_URL"] = "http://10.0.0.3:8080"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertNotIn("discover", self.ran(result))
        self.assertEqual(self.fleet.calls["start router"], starts + 2)
        for host in ROUTERS:
            argv = self.fleet.argv[f"{host}:router"]
            self.assertEqual(argv[argv.index("--lease-url") + 1], "http://10.0.0.3:8470")

    def test_a_witness_read_aimed_at_another_address_fails_the_run(self):
        build = deploy.host_http

        def misdirected(remote_dir: str, *args: str, role: str | None = None) -> str:
            if args[:1] == ("witness",):
                args = ("witness", "http://10.0.0.9:8470")
            return build(remote_dir, *args, role=role)

        with patch.object(deploy, "host_http", misdirected):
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
                raise commands.RemoteError(host.id, stage, operation, ssh.log(host), ": timed out")
            return run(ssh, host, stage, operation, *args, **kw)

        with patch.object(deploy_hosts._SSH, "run", ssh_run):
            code, result = self.deploy("down")
        self.assertNotEqual(code, 0, result)
        self.assertIn("node-2", json.dumps(result["errors"]))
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
        for change, problem in (
            ({"NARWHAL_WITNESS_URL": ""}, "give spec.ssh.lease.witnessHost a destination"),
            ({"NARWHAL_WITNESS_URL": "http://127.0.0.1:8470"}, "a loopback address"),
        ):
            with self.subTest(change=change):
                with self.assertRaises(deploy_inputs.InputError) as raised:
                    deploy.pair({**self.fleet.env, **change})
                self.assertTrue(
                    any(problem in p for p in raised.exception.problems), raised.exception
                )


class LayoutTests(unittest.TestCase):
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
                self.assertIn(expected, ssh_inputs.survival(layout))


class SingleRouterTests(unittest.TestCase):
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
        self.assertIn(ssh_inputs.SINGLE_ROUTER, result["data"]["notes"])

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
        for weak in ("hunter2-secret", "s3cret", "a" * 63, "sk-" + "x" * 30):
            with self.subTest(weak=weak), self.assertRaises(deploy_inputs.InputError) as refused:
                deploy.inputs({**self.env, "NARWHAL_ENGINE_KEY": weak})
            problems = refused.exception.problems
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("NARWHAL_ENGINE_KEY must hold at least 32 random bytes", problems[0])
            self.assertIn("narwhal deploy init --engine-key", problems[0])
            self.assertNotIn(weak, problems[0])
        for strong in (secrets.token_hex(32), secrets.token_urlsafe(32), ""):
            deploy.inputs({**self.env, "NARWHAL_ENGINE_KEY": strong})

    def refused(self, **values: str) -> list[str]:
        with self.assertRaises(deploy_inputs.InputError) as caught:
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
        with self.assertRaises(deploy_inputs.InputError) as caught:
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
