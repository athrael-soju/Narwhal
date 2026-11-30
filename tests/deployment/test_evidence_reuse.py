"""Reusing a reusable stage's evidence from an earlier run directory: `--reuse-from`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from narwhal.contracts import ContractVersionError
from narwhal.deployment import cli as deploy_cli
from narwhal.deployment import deploy, kubernetes_cli, reuse, run_record
from narwhal.deployment.attestation_contract.document import planned_launch
from narwhal.deployment.deploy_graph import CAPABILITIES, DEPLOY_GRAPH
from narwhal.deployment.discovery import build_records, derive_hosts
from narwhal.deployment.engine_launch import selected_launch
from narwhal.deployment.graph import INPUT, LIVE, PRODUCT, Fact, Rerun, Scope, Stage, StageGraph
from narwhal.deployment.kubernetes_graph import KUBERNETES_GRAPH
from narwhal.deployment.launch_engine.plan import load, prepare
from narwhal.deployment.runner import (
    Adoptable,
    Input,
    Outcome,
    Runner,
    Spent,
    StageContext,
    StageFailed,
    StaticTopology,
)
from narwhal.engines.attestation import launch_digest
from tests.deployment.fixtures import launcher_inputs
from tests.deployment.test_discovery import environment, observation

ENGINES = ("engine-1", "engine-2")
EDGES = ("e1-to-e2", "e2-to-e1")


def _stage(name: str, scope: str, after: tuple[str, ...] = (), **options: Any) -> Stage:
    return Stage(name, scope, name.title(), f"{name}.md#{name}", after, **options)


def graph(*, per_run: bool = False) -> StageGraph:
    """Return a graph shaped like the deployment's around profiling and calibration."""
    onward = (Rerun("discover", onward=True),)
    inputs = [
        Fact(name, INPUT, "W", name, name, onward)
        for name in ("discovery", "destinations", "revision")
    ]
    if per_run:
        inputs.append(Fact("cluster", INPUT, "W", "Fleet", "uid", onward, per_run=True))
    return StageGraph(
        scopes=(
            Scope("W", "run", "Once per run", single=True),
            Scope("E", "engine", "Each engine"),
            Scope("X", "edge", "Each edge"),
        ),
        relations=(),
        stages=(
            _stage("discover", "W"),
            _stage("attest", "E", ("discover",), produces=("binding", "engine_contract")),
            _stage("fabric", "X", ("discover",), produces=("link",)),
            _stage("profile", "W", ("attest",), reusable=True),
            _stage("calibrate", "W", ("profile", "fabric"), reusable=True),
            _stage("limits", "W", ("calibrate",)),
        ),
        facts=(
            *inputs,
            Fact("profiling", INPUT, "W", "p", "p", (Rerun("profile"), Rerun("limits"))),
            Fact("calibration", INPUT, "W", "c", "c", (Rerun("calibrate"), Rerun("limits"))),
            Fact("slo", INPUT, "W", "s", "s", (Rerun("limits"),)),
            *(
                Fact(name, PRODUCT, "E", name, name, tuple(map(Rerun, STAGES)))
                for name in ("binding", "engine_contract")
            ),
            Fact("link", LIVE, "X", "l", "l", (Rerun("fabric"), Rerun("calibrate"))),
        ),
    )


STAGES = ("profile", "calibrate", "limits")


class Rig:
    """A deployment whose inputs, hardware, launches and routes a test changes between runs."""

    def __init__(self, root: Path, *, per_run: bool = False) -> None:
        self.root = root
        self.graph = graph(per_run=per_run)
        self.values: dict[str, Any] = {
            "discovery": {"NARWHAL_MODEL_TREE_SHA256": "1" * 64, "NARWHAL_ENGINE_IMAGE": "a"},
            "destinations": {"node-1": ["engine-1"], "node-2": ["engine-2"]},
            "revision": "wheel-1",
            "profiling": {"lens": "128"},
            "calibration": {"tokens": "64"},
            "slo": {"ttft_s": 4},
        }
        if per_run:
            self.values["cluster"] = "uid-1"
        self.gpus = {role: [{"id": "0", "name": "GPU", "uuid": f"GPU-{role}"}] for role in ENGINES}
        self.drivers: dict[str, dict[str, Any] | None] = {
            role: {
                "gpu_driver": "100.1",
                "compute_driver": "cuda 1.0",
                "hca_firmware": {"hca0": "1.0.0"},
            }
            for role in ENGINES
        }
        self.binding = {role: f"launch-{role}" for role in ENGINES}
        self.contract = {"engine": "contract"}
        self.links = {edge: {"transport": "rdma", "route": edge} for edge in EDGES}
        self.calls: dict[str, int] = {}
        # Each placed copy: the stage, its attempt and the paths of its files.
        self.placed: list[tuple[str, int, set[str]]] = []
        self.place_error: Exception | None = None

    def place(self, context: StageContext, files: Sequence[reuse.Evidence]) -> None:
        if self.place_error is not None:
            raise self.place_error
        self.placed.append((context.stage, context.attempt, {item.path for item in files}))

    def inputs(self) -> dict[str, Input]:
        return {name: Input.value(value, "test") for name, value in self.values.items()}

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    def discover(self, context: StageContext) -> Outcome:
        self._count("discover")
        folder = context.directory / "discovery"
        folder.mkdir()
        (folder / "manifest.json").write_text(json.dumps({"roles": list(ENGINES)}))
        for role in ENGINES:
            interface = {
                "ifname": "ib0",
                "link_type": "infiniband",
                "address": f"00:{role}",
                "mtu": 4092,
                "addr_info": [
                    {"family": "inet", "local": "10.0.0.1", "prefixlen": 24, "valid_life_time": 7}
                ],
            }
            observed = {
                "hostname": f"host-{role}",
                "runtime": "cuda",
                "gpus": self.gpus[role],
                "common_devices": ["/dev/nvidiactl"],
                "interfaces": [interface],
            }
            if self.drivers[role] is not None:
                observed["drivers"] = self.drivers[role]
            (folder / f"{role}.json").write_text(json.dumps(observed))
        return Outcome()

    def attest(self, context: StageContext) -> Outcome:
        self._count("attest")
        return Outcome(
            {"binding": self.binding[context.instance], "engine_contract": self.contract}
        )

    def fabric(self, context: StageContext) -> Outcome:
        self._count("fabric")
        return Outcome({"link": self.links[context.instance]})

    def profile(self, context: StageContext) -> Outcome:
        self._count("profile")
        host = context.directory / "host"
        host.mkdir()
        (host / "profiles.json").write_text(json.dumps({"measured": self.binding}))
        os.chmod(host / "profiles.json", 0o644)
        (context.directory / "fleet.json").write_text("{}")
        return Outcome()

    def calibrate(self, context: StageContext) -> Outcome:
        self._count("calibrate")
        (context.directory / "first-token-calibration.json").write_text('{"candidate": 1.5}')
        return Outcome()

    def limits(self, context: StageContext) -> Outcome:
        self._count("limits")
        profiles = context.outputs("profile") / "host" / "profiles.json"
        calibration = context.outputs("calibrate") / "first-token-calibration.json"
        (context.directory / "fleet.json").write_text(
            json.dumps({"profiles": profiles.read_text(), "calibration": calibration.read_text()})
        )
        return Outcome()

    def runner(self, directory: Path) -> Runner:
        names = ("discover", "attest", "fabric", "profile", "calibrate", "limits")
        return Runner(
            self.graph,
            directory,
            target="ssh",
            revision="test",
            actions={name: getattr(self, name) for name in names},
            topology=StaticTopology({"E": ENGINES, "X": EDGES}),
            probes={"link": lambda instance, recorded: self.links[instance]},
            fingerprint=deploy.host_fingerprints,
            place=self.place,
        )

    def run(self, name: str, *, reuse_from: str | None = None) -> Any:
        source = self.root / reuse_from if reuse_from else None
        return self.runner(self.root / name).run(self.inputs(), reuse_from=source)

    def plan(self, name: str, *, reuse_from: str) -> Any:
        return self.runner(self.root / name).plan(self.inputs(), reuse_from=self.root / reuse_from)


def decisions(result: Any) -> dict[str, Any]:
    return {decision.key: decision for decision in result.decisions}


def tree(directory: Path) -> dict[str, tuple[int, int, bytes]]:
    """Every path under `directory` with its mode, modification time and file bytes."""
    found = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        data = path.read_bytes() if stat.S_ISREG(info.st_mode) else b""
        found[str(path.relative_to(directory))] = (info.st_mode, info.st_mtime_ns, data)
    return found


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.rig = Rig(self.root)
        self.rig.run("first")
        self.rig.calls.clear()

    def assert_reruns(self, stages: set[str], mismatch: str) -> None:
        """Assert that a run reusing the first's evidence reruns exactly `stages`.

        Only profile and calibrate can rerun. Each rerun stage names `mismatch` among its
        differences.
        """
        result = self.rig.run("second", reuse_from="first")
        found = decisions(result)
        record = run_record.read(self.root / "second")
        for stage in ("profile", "calibrate"):
            check = found[stage].reuse
            assert check is not None
            if stage in stages:
                self.assertTrue(found[stage].ran, stage)
                self.assertEqual(self.rig.calls.get(stage), 1, stage)
                self.assertIsNone(record["stages"][stage]["reused"], stage)
                self.assertTrue(
                    any(mismatch in text for text in check.mismatches), check.mismatches
                )
            else:
                self.assertFalse(found[stage].ran, stage)
                self.assertNotIn(stage, self.rig.calls)
                self.assertIsNotNone(record["stages"][stage]["reused"], stage)

    def test_a_new_run_reuses_profile_and_calibrate_when_every_input_matches(self):
        result = self.rig.run("second", reuse_from="first")
        found = decisions(result)
        self.assertEqual(
            {name for name, decision in found.items() if not decision.ran}, {*STAGES[:2]}
        )
        self.assertEqual(self.rig.calls.get("profile"), None)
        self.assertEqual(self.rig.calls.get("calibrate"), None)
        # Everything that proves the live fleet ran again, and the limits read the copies.
        for name in ("discover", "attest", "fabric", "limits"):
            self.assertGreaterEqual(self.rig.calls[name], 1, name)
        source = run_record.read(self.root / "first")
        record = run_record.read(self.root / "second")
        salt = run_record.find_salt(self.root / "second")
        assert salt is not None
        for stage in ("profile", "calibrate"):
            entry = record["stages"][stage]
            self.assertEqual(entry["status"], run_record.PASSED)
            reused = entry["reused"]
            self.assertEqual(reused["run_id"], source["run_id"])
            self.assertEqual(reused["run"], str((self.root / "first").resolve()))
            self.assertEqual(reused["measured_at"], source["stages"][stage]["ended_at"])
            self.assertEqual(entry["reasons"], ["no attempt yet"])
            # Inputs and fingerprints are keyed under this run's salt. Products are not.
            self.assertEqual(
                reused["digests"]["discovery"],
                run_record.keyed(salt, self.rig.inputs()["discovery"].digest),
            )
            self.assertEqual(reused["digests"]["binding[engine-1]"].split(":")[0], "sha256")
            self.assertTrue(
                reused["digests"]["host_fingerprint[engine-2]"].startswith("hmac-sha256:")
            )
            # Copied, not linked, and recorded under this run's salt.
            for theirs, ours in zip(
                source["stages"][stage]["outputs"], entry["outputs"], strict=True
            ):
                old, new = self.root / "first" / theirs["path"], self.root / "second" / ours["path"]
                self.assertEqual(old.read_bytes(), new.read_bytes())
                self.assertEqual(ours["mode"], theirs["mode"])
                self.assertNotEqual(old.stat().st_ino, new.stat().st_ino)
                self.assertNotEqual(ours["hmac_sha256"], theirs["hmac_sha256"])
        self.assertIn("link[e1-to-e2]", record["stages"]["calibrate"]["reused"]["digests"])
        self.assertEqual(
            oct(
                stat.S_IMODE(
                    (self.root / "second/stages/profile/attempt-1/host/profiles.json")
                    .stat()
                    .st_mode
                )
            ),
            "0o644",
        )
        limits = json.loads((self.root / "second/stages/limits/attempt-1/fleet.json").read_text())
        self.assertIn("launch-engine-1", limits["profiles"])
        # The copies hold, so the next run of the second directory skips both.
        self.rig.calls.clear()
        again = self.rig.run("second", reuse_from="first")
        self.assertEqual([d.key for d in again.decisions if d.ran or d.reuse], [])

    def test_a_pass_restarted_after_the_copy_still_reports_the_reuse(self):
        # A spent launch restarts the pass after profile and calibrate were copied. The new pass
        # finds both holding, and the run says it reused them.
        limits, spent = self.rig.limits, []

        def spends_once(context: StageContext) -> Outcome:
            if not spent:
                spent.append(context.attempt)
                raise Spent("link", "e1-to-e2", "it already started a transfer")
            return limits(context)

        self.rig.limits = spends_once
        result = self.rig.run("second", reuse_from="first")
        self.assertEqual(spent, [1])
        found = decisions(result)
        for stage in ("profile", "calibrate"):
            self.assertFalse(found[stage].ran, stage)
            self.assertTrue(found[stage].reuse is not None and found[stage].reuse.reusable, stage)
        self.assertTrue(found["limits"].ran)

    def test_a_cluster_run_names_the_evidence_its_fleet_reused(self):
        # On Kubernetes the workstation follows the controller's run and reads its mirrored
        # record, which says which stages copied an earlier run's evidence.
        self.rig.run("second", reuse_from="first")
        first = run_record.read(self.root / "first")["run_id"]
        out = io.StringIO()
        data = {"fleet": {"stage": "limits", "engines": "2/2"}}
        followed = kubernetes_cli.Followed("ready", None)
        with contextlib.redirect_stdout(out):
            code = deploy_cli._followed(followed, data, self.root / "second", 60.0)
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertIn(f"profile: reuses run {first}'s evidence", lines)
        self.assertIn(f"calibrate: reuses run {first}'s evidence", lines)
        self.assertEqual(data["reused"], {"profile": first, "calibrate": first})

    def test_a_changed_host_fingerprint_reruns_both(self):
        self.rig.gpus["engine-2"] = [{"id": "0", "name": "GPU", "uuid": "GPU-replaced"}]
        self.assert_reruns({"profile", "calibrate"}, "host_fingerprint[engine-2] differs")

    def test_a_driver_or_firmware_upgrade_reruns_both_and_names_the_field(self):
        changes = {
            "gpu_driver": "100.2",
            "compute_driver": "cuda 1.1",
            "hca_firmware": {"hca0": "1.0.1"},
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                drivers = self.rig.drivers["engine-2"]
                assert drivers is not None
                self.rig.drivers["engine-2"] = {**drivers, field: value}
                self.assert_reruns({"profile", "calibrate"}, f"engine-2] differs in {field}")
                self.rig.drivers["engine-2"] = drivers
                shutil.rmtree(self.root / "second")
                self.rig.calls.clear()

    def test_a_record_that_holds_no_driver_versions_blocks_reuse(self):
        # A run whose discovery read no drivers cannot show that they are unchanged.
        shutil.rmtree(self.root / "first")
        self.rig.drivers["engine-1"] = None
        self.rig.run("first")
        self.rig.drivers["engine-1"] = Rig(self.root).drivers["engine-1"]
        self.rig.calls.clear()
        self.assert_reruns(
            {"profile", "calibrate"},
            "host_fingerprint[engine-1] differs in compute_driver, gpu_driver, hca_firmware",
        )

    def test_a_changed_model_tree_reruns_both(self):
        self.rig.values["discovery"]["NARWHAL_MODEL_TREE_SHA256"] = "2" * 64
        self.assert_reruns({"profile", "calibrate"}, "discovery differs")

    def test_a_changed_engine_image_reruns_both(self):
        self.rig.values["discovery"]["NARWHAL_ENGINE_IMAGE"] = "b"
        self.rig.contract = {"engine": "contract", "image_digest": "b"}
        self.assert_reruns({"profile", "calibrate"}, "engine_contract[engine-1] differs")

    def test_changed_launch_settings_rerun_both(self):
        self.rig.binding["engine-1"] = "launch-engine-1-with-other-args"
        self.assert_reruns({"profile", "calibrate"}, "binding[engine-1] differs")

    def test_a_changed_transport_reruns_calibrate(self):
        self.rig.links["e2-to-e1"] = {"transport": "tcp", "route": "e2-to-e1"}
        self.assert_reruns({"calibrate"}, "link[e2-to-e1] differs")

    def test_a_changed_fleet_layout_reruns_both(self):
        self.rig.values["destinations"] = {"node-1": ["engine-1", "engine-2"]}
        self.assert_reruns({"profile", "calibrate"}, "destinations differs")

    def test_a_changed_release_reruns_both(self):
        self.rig.values["revision"] = "wheel-2"
        self.assert_reruns({"profile", "calibrate"}, "revision differs")

    def test_changed_profiling_inputs_rerun_profile(self):
        self.rig.values["profiling"] = {"lens": "256"}
        self.assert_reruns({"profile"}, "profiling differs")

    def test_changed_calibration_inputs_rerun_calibrate(self):
        self.rig.values["calibration"] = {"tokens": "128"}
        self.assert_reruns({"calibrate"}, "calibration differs")

    def test_a_changed_slo_reuses_both_and_reruns_the_limits(self):
        # The SLO feeds only the limits, which every new run directory runs.
        self.rig.values["slo"] = {"ttft_s": 9}
        self.assert_reruns(set(), "")
        self.assertEqual(self.rig.calls["limits"], 1)

    def test_an_interrupted_copy_is_copied_again_and_never_cleared_as_partial_output(self):
        self.rig.run("second", reuse_from="first")
        second = self.root / "second"
        copied = tree(second / "stages/profile/attempt-1")
        # The runner ended while it copied, leaving the attempt running, with no Job.
        record = run_record.read(second)
        record["stages"]["profile"].update(
            status=run_record.RUNNING, ended_at=None, outputs=[], products={}, reused=None
        )
        run_record.write(second, record)
        resumed = []
        measure = self.rig.profile

        def profile(context: StageContext) -> Outcome:
            # As a Kubernetes action does, a resumed attempt clears its directory first.
            if context.resumed:
                resumed.append(context.attempt)
                for path in context.directory.iterdir():
                    shutil.rmtree(path) if path.is_dir() else path.unlink()
            return measure(context)

        self.rig.profile = Adoptable(profile, lambda previous: True)  # type: ignore[method-assign]
        self.rig.calls.clear()
        found = decisions(self.rig.run("second", reuse_from="first"))
        self.assertEqual(resumed, [])
        self.assertNotIn("profile", self.rig.calls)
        entry = run_record.read(second)["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), (run_record.PASSED, 2))
        self.assertIsNotNone(entry["reused"])
        check = found["profile"].reuse
        assert check is not None and check.reusable
        self.assertEqual(tree(second / "stages/profile/attempt-1"), copied)

    def test_the_target_places_each_copy_where_its_later_stages_read_it(self):
        self.rig.run("second", reuse_from="first")
        # The first run, which measured both stages, placed nothing.
        self.assertEqual(
            self.rig.placed,
            [
                ("profile", 1, {"fleet.json", "host/profiles.json"}),
                ("calibrate", 1, {"first-token-calibration.json"}),
            ],
        )

    def test_a_copy_the_target_could_not_place_fails_and_is_copied_again(self):
        self.rig.place_error = OSError("the state volume is full")
        with self.assertRaises(StageFailed):
            self.rig.run("second", reuse_from="first")
        entry = run_record.read(self.root / "second")["stages"]["profile"]
        self.assertEqual(entry["status"], run_record.FAILED)
        self.assertIn("the state volume is full", entry["failure"]["message"])
        self.rig.place_error = None
        self.rig.run("second", reuse_from="first")
        entry = run_record.read(self.root / "second")["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), (run_record.PASSED, 2))
        self.assertIsNotNone(entry["reused"])
        self.assertEqual(self.rig.placed[0][:2], ("profile", 2))
        self.assertNotIn("profile", self.rig.calls)

    def test_a_copy_never_writes_outside_its_new_directory(self):
        target = self.root / "copy"
        with self.assertRaises(reuse.Unverified):
            reuse.write(target, [reuse.Evidence("../escaped", b"x", 0o600)])
        self.assertFalse(target.exists())
        reuse.write(target, [reuse.Evidence("a/b.json", b"x", 0o640)])
        self.assertEqual(stat.S_IMODE((target / "a/b.json").stat().st_mode), 0o640)
        # A directory that exists already, as one a copy that ended part way left, is refused.
        with self.assertRaises(FileExistsError):
            reuse.write(target, [])

    def test_a_source_file_that_changed_reruns_its_stage(self):
        record = run_record.read(self.root / "first")
        path = self.root / "first" / record["stages"]["profile"]["outputs"][0]["path"]
        path.write_text("edited")
        self.assert_reruns({"profile"}, "changed")

    def test_a_source_stage_that_did_not_pass_reruns(self):
        record = run_record.read(self.root / "first")
        record["stages"]["calibrate"].update(
            status=run_record.INVALIDATED, invalidation="output of profile changed"
        )
        run_record.write(self.root / "first", record)
        self.assert_reruns({"calibrate"}, "is invalidated in run")

    def test_the_source_is_only_read(self):
        before = tree(self.root / "first")
        self.rig.run("second", reuse_from="first")
        self.rig.plan("third", reuse_from="first")
        self.assertEqual(tree(self.root / "first"), before)
        self.assertFalse((self.root / "third").exists())

    def test_a_source_other_users_may_enter_or_this_run_itself_is_refused(self):
        os.chmod(self.root / "first", 0o755)
        with self.assertRaisesRegex(ValueError, "chmod 700"):
            self.rig.run("second", reuse_from="first")
        os.chmod(self.root / "first", 0o700)
        with self.assertRaisesRegex(ValueError, "run directory itself"):
            self.rig.run("first", reuse_from="first")
        with self.assertRaisesRegex(ValueError, "not a run directory"):
            self.rig.run("second", reuse_from="missing")
        (self.root / "empty").mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "no run record"):
            self.rig.run("second", reuse_from="empty")
        self.assertFalse((self.root / "second").exists())

    def test_plan_names_what_it_would_reuse_and_what_blocks_it(self):
        found = decisions(self.rig.plan("second", reuse_from="first"))
        check = found["profile"].reuse
        assert check is not None
        # A new run directory decides the attestations and fingerprints only as it runs.
        self.assertEqual(check.mismatches, ())
        self.assertIn("binding[engine-1]", check.pending)
        self.assertIn("the host fingerprints, which discover records", check.pending)
        self.assertTrue(found["profile"].ran)

        self.rig.run("second", reuse_from="first")
        self.rig.values["profiling"] = {"lens": "512"}
        found = decisions(self.rig.plan("second", reuse_from="first"))
        check = found["profile"].reuse
        assert check is not None
        self.assertEqual(check.mismatches, ("profiling differs",))
        self.assertTrue(found["profile"].ran)
        self.assertIsNone(found["calibrate"].reuse)

    def test_plan_names_the_driver_that_blocks_reuse(self):
        self.rig.drivers["engine-1"] = {
            "gpu_driver": "100.2",
            "compute_driver": "cuda 1.0",
            "hca_firmware": {"hca0": "1.0.0"},
        }
        self.rig.run("second", reuse_from="first")
        record = run_record.read(self.root / "second")
        record["stages"]["profile"].update(status=run_record.INVALIDATED, invalidation="test")
        run_record.write(self.root / "second", record)
        found = decisions(self.rig.plan("second", reuse_from="first"))
        check = found["profile"].reuse
        assert check is not None
        self.assertEqual(check.mismatches, ("host_fingerprint[engine-1] differs in gpu_driver",))
        self.assertTrue(found["profile"].ran)

    def test_plan_reuses_once_every_fact_is_decided(self):
        self.rig.run("second", reuse_from="first")
        record = run_record.read(self.root / "second")
        record["stages"]["profile"].update(status=run_record.INVALIDATED, invalidation="test")
        run_record.write(self.root / "second", record)
        found = decisions(self.rig.plan("second", reuse_from="first"))
        check = found["profile"].reuse
        assert check is not None
        self.assertTrue(check.reusable)
        self.assertFalse(found["profile"].ran)


class StructureTests(unittest.TestCase):
    def test_only_profile_and_calibrate_are_reusable(self):
        for graph_ in (DEPLOY_GRAPH, KUBERNETES_GRAPH):
            reusable = {name for name, stage in graph_.stages.items() if stage.reusable}
            self.assertEqual(reusable, {"profile", "calibrate"})
        for graph_ in (DEPLOY_GRAPH, KUBERNETES_GRAPH):
            # Fetching the model writes to the live hosts or volume, so it runs in every run.
            for name in ("model", "fabric-budget", "fabric-edge", "attest-capture", "preflight"):
                self.assertFalse(graph_.stages[name].reusable, name)
        # The witness holds the router pair's lease on a live host, so every run starts it.
        self.assertFalse(DEPLOY_GRAPH.stages["witness-start"].reusable)

    def test_fabric_and_attestation_run_in_every_new_run(self):
        with tempfile.TemporaryDirectory() as folder:
            rig = Rig(Path(folder))
            rig.run("first")
            rig.calls.clear()
            rig.run("second", reuse_from="first")
            self.assertEqual(rig.calls["attest"], len(ENGINES))
            self.assertEqual(rig.calls["fabric"], len(EDGES))

    def test_a_reusable_stage_that_produces_a_live_fact_is_refused(self):
        with self.assertRaisesRegex(ValueError, "reusable and produces live fact"):
            StageGraph(
                (Scope("W", "run", "Once", single=True),),
                (),
                (Stage("fabric", "W", "F", "f.md#f", produces=("link",), reusable=True),),
                (Fact("link", LIVE, "W", "l", "l", (Rerun("fabric"),)),),
            )
        with self.assertRaisesRegex(ValueError, "only an input"):
            StageGraph(
                (Scope("W", "run", "Once", single=True),),
                (),
                (Stage("fabric", "W", "F", "f.md#f", produces=("link",)),),
                (Fact("link", LIVE, "W", "l", "l", (Rerun("fabric"),), per_run=True),),
            )

    def test_the_stage_table_shows_which_stages_reuse(self):
        table = DEPLOY_GRAPH.markdown(CAPABILITIES)
        self.assertIn("| Stage | Runs | After | Reusable | Concurrent | Gate section |", table)
        self.assertRegex(table, r"\| `profile` \|[^\n]*\| Yes \|")
        self.assertRegex(table, r"\| `fabric-edge` \|[^\n]*\| No \|")

    def test_an_input_that_names_the_run_does_not_block_reuse(self):
        with tempfile.TemporaryDirectory() as folder:
            rig = Rig(Path(folder), per_run=True)
            rig.run("first")
            rig.values["cluster"] = "uid-2"
            rig.calls.clear()
            rig.run("second", reuse_from="first")
            self.assertNotIn("profile", rig.calls)
            self.assertEqual(rig.calls["discover"], 1)
        self.assertTrue(KUBERNETES_GRAPH.facts["cluster"].per_run)


def prepared_launch(root: Path, run: str, **settings: str) -> tuple[str, str]:
    """Discover engine-1 into run directory `run`, prepare its launch, and return its identity.

    It does what `discover` and `engine-prepare` do in each new run. The return value is the
    container name and attested binding.
    """
    env = {**environment(Path("/synthetic")), **settings}
    observations = {}
    for node in (1, 2):
        observed = observation(runtime="cuda", address=f"10.0.0.{node}")
        observed.update(
            packages={"vllm": "0.29.0+test", "nixl": "1.0.0", "torch": "2.12.0"},
            gpus=[
                {"id": str(i), "name": "test GPU", "uuid": f"GPU-{i}", "device": f"/dev/nvidia{i}"}
                for i in range(8)
            ],
            common_devices=["/dev/nvidiactl"],
        )
        observations[f"engine-{node}"] = observed
    inspection = Path("/state/runs") / run / "stages/discover/attempt-1/inspection"
    _, launches, _, _ = build_records(derive_hosts(env), env, observations, inspection)
    record = selected_launch(launches, "engine-1", {"NARWHAL_FABRIC_INTERFACE": "fabric0"})
    folder = root / run
    folder.mkdir(parents=True)
    _, launch_env = launcher_inputs(folder)
    source = folder / "engine-launch.engine-1.json"
    source.write_text(json.dumps(record, indent=2))
    with contextlib.redirect_stdout(io.StringIO()):
        prepare(folder / "launch", {**launch_env, "NARWHAL_ENGINE_LAUNCH_CONFIG": str(source)})
    plan = load(folder / "launch")
    contract = {"engine_version": "0.29.0+test", "image_digest": "sha256:" + "a" * 64}
    return plan["name"], launch_digest(contract, planned_launch(plan, contract["image_digest"]))


class PreparedLaunchTests(unittest.TestCase):
    """Reuse decided on the bindings two real discover and prepare passes attest."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "runs").mkdir(mode=0o700)
        self.rig = Rig(self.root / "runs")
        self.first = prepared_launch(self.root / "launches", "uid-1")
        self.rig.binding["engine-1"] = self.first[1]
        self.rig.run("first")
        self.rig.calls.clear()

    def test_preparing_an_unchanged_fleet_again_reuses_its_evidence(self):
        name, binding = prepared_launch(self.root / "launches", "uid-2")
        # Each prepare names its own container, and both attest one launch.
        self.assertNotEqual(name, self.first[0])
        self.rig.binding["engine-1"] = binding
        found = decisions(self.rig.run("second", reuse_from="first"))
        for stage in ("profile", "calibrate"):
            self.assertFalse(found[stage].ran, stage)
            self.assertNotIn(stage, self.rig.calls)

    def test_a_changed_launch_setting_refuses_reuse(self):
        _, binding = prepared_launch(self.root / "launches", "uid-2", NARWHAL_MAX_SEQUENCES="16")
        self.assertNotEqual(binding, self.first[1])
        self.rig.binding["engine-1"] = binding
        found = decisions(self.rig.run("second", reuse_from="first"))
        record = run_record.read(self.root / "runs/second")
        for stage in ("profile", "calibrate"):
            self.assertTrue(found[stage].ran, stage)
            # The record says why reuse failed, for `status` and the fleet's condition.
            self.assertIn(
                f"reuse of run {record_id(self.root / 'runs/first')} blocked: "
                "binding[engine-1] differs",
                record["stages"][stage]["reasons"],
            )


def record_id(directory: Path) -> str:
    return str(run_record.read(directory)["run_id"])


class RecordTests(unittest.TestCase):
    def test_a_malformed_reused_field_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            rig = Rig(Path(folder))
            rig.run("first")
            rig.run("second", reuse_from="first")
            directory = Path(folder) / "second"
            record = run_record.read(directory)
            for change in (
                {"run_id": "not-hex"},
                {"attempt": 0},
                {"digests": {"discovery": "plain"}},
                {"extra": 1},
            ):
                changed = json.loads(json.dumps(record))
                changed["stages"]["profile"]["reused"].update(change)
                with (
                    self.subTest(change=change),
                    self.assertRaisesRegex(ContractVersionError, "reused"),
                ):
                    run_record.validate(changed, directory / "run.json")
            changed = json.loads(json.dumps(record))
            changed["stages"]["profile"].update(
                status=run_record.FAILED,
                failure={"message": "m", "recovery": "r", "context": {}},
            )
            with self.assertRaisesRegex(ContractVersionError, "reused"):
                run_record.validate(changed, directory / "run.json")


if __name__ == "__main__":
    unittest.main()
