from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from narwhal.deployment import progress
from narwhal.deployment.deploy_graph import (
    DEPLOY_GRAPH,
    EDGE,
    ENGINE,
    MODEL_FETCH,
    ROUTER_PAIR,
    TRANSFER_MEASUREMENT,
    WORKSTATION,
)
from narwhal.deployment.runner import Decision, Observer, Runner, StageFailed
from narwhal.deployment.ssh import target as deploy
from tests.deployment import fleet_files, runner_harness
from tests.deployment.deploy_hosts import Fleet
from tests.deployment.test_deploy import one_host

ENGINES = tuple(f"engine-{number}" for number in range(1, 9))
ABSENT = (MODEL_FETCH, ROUTER_PAIR, TRANSFER_MEASUREMENT)
STAGES = list(DEPLOY_GRAPH.stages.values())[:-1]  # up to `monitoring`, as `run` goes


class Clock:
    def __init__(self) -> None:
        self.at = 100.0

    def __call__(self) -> float:
        return self.at


def recording(width: int = 80, encoding: str = "utf-8") -> Console:
    file = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
    return Console(
        file=file,
        force_terminal=True,
        width=width,
        record=True,
        highlight=False,
        markup=False,
        color_system=None,
        legacy_windows=False,
    )


def instances(stage) -> tuple[str, ...]:
    if stage.capability in ABSENT or stage.scope == EDGE:
        return ()
    if stage.scope == WORKSTATION:
        return ("",)
    return (
        ENGINES if stage.scope == ENGINE else ("engine-1",) if stage.scope == "G" else ("node-1",)
    )


def known() -> dict[str, tuple[str, ...]]:
    return {stage.name: instances(stage) for stage in STAGES if stage.scope not in ("G", EDGE)}


def key(stage: str, instance: str) -> str:
    return f"{stage}[{instance}]" if instance else stage


class Replay:
    def __init__(self, width: int = 80, encoding: str = "utf-8", record: dict | None = None):
        self.clock = Clock()
        self.console = recording(width, encoding)
        self.view = progress.View(
            self.console,
            title="narwhal deploy run  eight",
            concurrency=8,
            hidden=(deploy.GONE,),
            now=self.clock,
            refresh_per_second=0,
        )
        self.view.begin(STAGES, record or {"run_id": "7539debc852644ac", "stages": {}}, known())

    def run(self, stage, reasons=("no attempt yet",), *, only=None, fail=(), status="failed"):
        found = instances(stage)
        self.view.stage(stage.name, found)
        ran = [instance for instance in found if only is None or instance in only]
        for instance in found:
            name = key(stage.name, instance)
            why = tuple(reason.format(instance=instance) for reason in reasons)
            self.view.decided(Decision(name, instance in ran, why if instance in ran else ()))
        for instance in ran:
            self.view.started(stage.name, instance, 1)
        for instance in ran:
            self.clock.at += 1
            if instance in fail:
                self.view.ended(stage.name, instance, status)
            else:
                self.view.passed(stage.name, instance)

    def hold(self, stage) -> None:
        self.run(stage, only=())

    def frame(self) -> str:
        self.console.print(self.view.frame())
        return self.console.export_text()

    def drawn(self) -> str:
        return self.console.export_text()


def stage(name: str):
    return DEPLOY_GRAPH.stages[name]


class ViewTests(unittest.TestCase):
    def assert_fits(self, text: str, width: int) -> None:
        for line in text.splitlines():
            self.assertLessEqual(len(line), width, line)

    def test_a_first_run_shows_each_gate_on_a_line_and_the_running_gate_s_stages(self):
        replay = Replay()
        for found in STAGES:
            if found.name == "engine-start":
                break
            replay.run(found)
        start = stage("engine-start")
        replay.view.stage(start.name, ENGINES)
        for engine in ENGINES:
            replay.view.decided(Decision(key(start.name, engine), True, ("no attempt yet",)))
            replay.view.started(start.name, engine, 1)
        for engine in ENGINES[:5]:
            replay.clock.at += 1
            replay.view.passed(start.name, engine)
        frame = replay.frame()
        self.assert_fits(frame, 80)
        lines = [line.rstrip() for line in frame.splitlines()]
        self.assertRegex(lines[0], r"^narwhal deploy run  eight  run 7539debc  0:\d\d$")
        self.assertRegex(lines[1], r"^✓ 1 Discover +ran 2 stages +0:02$")
        self.assertRegex(lines[2], r"^✓ 2 Install +ran 2 stages +0:02$")
        self.assertRegex(lines[3], r"^● 3 Validate engines +3 of 7 stages +0:29$")
        self.assertRegex(lines[4], r"^  ✓ engine-inspect +8/8 +0:08$")
        self.assertRegex(lines[7], r"^  ● engine-start +5/8 engine-6, engine-7, engine-8 +0:05$")
        self.assertRegex(lines[8], r"^  · engine-probe +0/8$")
        self.assertRegex(lines[11], r"^· 4 Qualify fabric$")
        self.assertEqual(len(lines), 15)
        self.assertNotIn("attempt", frame)

    def test_a_gate_between_its_stages_waits_while_another_gate_runs(self):
        replay = Replay()
        replay.run(stage("access"))
        images = stage("images")
        replay.view.stage(images.name, ("node-1",))
        replay.view.decided(Decision(key(images.name, "node-1"), True, ("no attempt yet",)))
        replay.view.started(images.name, "node-1", 1)
        lines = [line.rstrip() for line in replay.frame().splitlines()]
        self.assertRegex(lines[1], r"^· 1 Discover +1 of 2 stages, waits for images +0:01$")
        self.assertRegex(lines[2], r"^● 2 Install +0 of 2 stages +0:00$")
        self.assertRegex(lines[3], r"^  ● images +node-1 +0:00$")
        self.assertEqual(sum(line.startswith("● ") for line in lines), 1, lines)
        replay.clock.at += 1
        replay.view.passed(images.name, "node-1")
        replay.run(stage("model"))
        discover = stage("discover")
        replay.view.stage(discover.name, ("",))
        replay.view.decided(Decision(discover.name, True, ("no attempt yet",)))
        replay.view.started(discover.name, "", 1)
        lines = [line.rstrip() for line in replay.frame().splitlines()]
        self.assertRegex(lines[1], r"^● 1 Discover +1 of 2 stages +0:01$")
        self.assertRegex(lines[2], r"^  ✓ access +0:01$")
        self.assertRegex(lines[3], r"^  ● discover +0:00$")
        self.assertRegex(lines[4], r"^· 2 Install +1 of 2 stages, waits for discover +0:01$")
        self.assertEqual(sum(line.startswith("● ") for line in lines), 1, lines)
        replay.clock.at += 1
        replay.view.passed(discover.name, "")
        replay.run(stage("roles"))
        replay.run(stage("engine-inspect"))
        lines = [line.rstrip() for line in replay.frame().splitlines()]
        self.assertRegex(lines[2], r"^✓ 2 Install +ran 2 stages +0:02$")
        self.assertRegex(lines[3], r"^● 3 Validate engines +1 of 7 stages +0:08$")

    def test_a_gate_counts_the_stages_that_run_and_those_it_cannot_know_yet_as_up_to(self):
        replay = Replay()
        for found in STAGES:
            if found.name == "transfer-measure":
                break
            replay.run(found)
        frame = replay.frame()
        self.assertRegex(frame, r"(?m)^● 3 Validate engines +6 of 7 stages +0:\d\d$")
        self.assertNotIn("transfer-measure", frame)
        for name in ("transfer-measure", "cache-groups", "fabric-budget"):
            replay.run(stage(name))
        self.assertRegex(replay.frame(), r"(?m)^● 4 Qualify fabric +1 of up to 2 stages +0:01$")
        replay.run(stage("fabric-edge"))
        self.assertRegex(replay.frame(), r"(?m)^✓ 4 Qualify fabric +ran 1 stage +0:01$")

    def test_a_finished_run_leaves_seven_gate_lines_its_findings_and_where_the_fleet_answers(self):
        replay = Replay()
        for found in STAGES:
            replay.run(found)
        for engine in ENGINES:
            replay.view.note(f"images: {engine} holds narwhal-host of release 1.2.3")
        replay.view.note("router-start: median router overhead 0.0012s over 5 rounds, within 0.05s")
        replay.view.note("monitoring: Grafana ready at http://127.0.0.1:3000 (2a22, grafana)")
        ready = replay.view.take(re.compile(r"monitoring: (\w+) ready at (\S+)"))
        self.assertEqual(
            [(found[1], found[2]) for found in ready], [("Grafana", "http://127.0.0.1:3000")]
        )
        replay.view.succeeded(
            "eight is serving",
            [("Router", "http://192.0.2.10:8000"), ("Grafana", ready[0][2])],
            ["narwhal deploy status", "narwhal fleet status"],
        )
        drawn = replay.drawn()
        self.assert_fits(drawn, 80)
        lines = [line.rstrip() for line in drawn.splitlines()]
        self.assertRegex(lines[2], r"^✓ 3 Validate engines +ran 7 stages, 49 instances +0:49$")
        self.assertTrue(all(line.startswith("✓ ") for line in lines[:7]), lines[:7])
        self.assertEqual(
            lines[7], "images: engine-1 holds narwhal-host of release 1.2.3 (and 7 more like it)"
        )
        self.assertIn("router-start: median router overhead 0.0012s", lines[8])
        self.assertIn("─ eight is serving ─", lines[9])
        self.assertIn("│ Router   http://192.0.2.10:8000 │", lines)
        self.assertEqual(lines[-2:], ["Next  narwhal deploy status", "      narwhal fleet status"])
        self.assertEqual(len(lines), 15)

    def test_a_run_after_down_holds_most_gates_and_says_why_a_stage_runs_again(self):
        earlier = {
            key("sidecar-start", engine): {
                "stage": "sidecar-start",
                "status": "passed",
                "started_at": 10.0,
                "ended_at": 30.0,
            }
            for engine in ENGINES
        }
        replay = Replay(record={"run_id": "7539debc852644ac", "stages": earlier})
        for found in STAGES:
            if found.name == "sidecar-start":
                break
            replay.hold(found)
        replay.view.note(f"sidecar-start: {deploy.GONE}")
        sidecars = stage("sidecar-start")
        replay.view.stage(sidecars.name, ENGINES)
        for engine in ENGINES:
            reasons = (f"sidecar_identity[{engine}] is gone", f"sidecar_identity[{engine}] changed")
            replay.view.decided(Decision(key(sidecars.name, engine), True, reasons))
        frame = replay.frame()
        self.assertRegex(frame, r"(?m)^✓ 1 Discover +holds *$")
        self.assertRegex(frame, r"(?m)^✓ 3 Validate engines +holds *$")
        self.assertRegex(frame, r"(?m)^  · sidecar-start +0/8 sidecar_identity\[\*\] is gone *$")
        self.assertNotIn(deploy.GONE, frame)
        self.assertNotIn("no container", frame)
        for engine in ENGINES:
            replay.view.started(sidecars.name, engine, 2)
        frame = replay.frame()
        # Eight at once, twenty seconds each in the attempts the record holds.
        self.assertRegex(
            frame, r"(?m)^  ● sidecar-start +0/8 engine-1, engine-2, engine-3 \+5 +0:00 of ~0:20$"
        )

    def test_a_failed_run_opens_its_gate_and_names_the_cause_the_paths_and_the_command(self):
        replay = Replay()
        for found in STAGES:
            if found.name == "engine-start":
                break
            replay.hold(found)
        replay.run(stage("engine-start"), fail=("engine-4", "engine-6"))
        log = (
            "/srv/fleet/.narwhal/runs/eight/stages/engine-start/engine-4/attempt-2/logs/node-1.log"
        )
        replay.view.failed(
            progress.Failure(
                "engine-start[engine-4]",
                "failed",
                "node-1: blocked at remove the earlier engine container",
                log,
                log.removesuffix("/logs/node-1.log"),
                "https://example.org/deploy/03-Validate-Engines/#preparing",
                ("engine-start[engine-6]",),
                "narwhal deploy run --release-manifest manifest.json",
            )
        )
        drawn = replay.drawn()
        lines = [line.rstrip() for line in drawn.splitlines()]
        self.assertRegex(drawn, r"(?m)^✗ 3 Validate engines +3 of 7 stages +0:08$")
        self.assertRegex(drawn, r"(?m)^  ✗ engine-start +6/8 failed: engine-4, engine-6 +0:08$")
        self.assertIn("─ engine-start[engine-4] failed ─", drawn)
        self.assertIn("│ node-1: blocked at remove the earlier engine container │", lines)
        self.assertIn("│ Also failed: engine-start[engine-6]", drawn)
        self.assertIn(f"Log      {log}", lines)
        self.assertIn(f"Evidence {log.removesuffix('/logs/node-1.log')}", lines)
        self.assertIn("Recovery https://example.org/deploy/03-Validate-Engines/#preparing", lines)
        self.assertEqual(lines[-1], "Resume   narwhal deploy run --release-manifest manifest.json")

    def test_an_interrupted_run_shows_the_cancelled_stage_and_the_command_that_resumes(self):
        replay = Replay()
        for found in STAGES:
            if found.name == "engine-start":
                break
            replay.hold(found)
        replay.run(stage("engine-start"), fail=ENGINES[4:], status="cancelled")
        replay.view.interrupted(
            "Interrupted: engine-start[engine-5] was cancelled", "narwhal deploy run"
        )
        drawn = replay.drawn()
        self.assertRegex(
            drawn, r"(?m)^  ✗ engine-start +4/8 cancelled: engine-5, engine-6, engine-7 \+1"
        )
        lines = [line.rstrip() for line in drawn.splitlines()]
        self.assertEqual(
            lines[-2:],
            ["Interrupted: engine-start[engine-5] was cancelled", "Resume   narwhal deploy run"],
        )

    def test_an_instance_that_runs_again_after_a_failure_names_its_attempt(self):
        replay = Replay()
        start = stage("engine-start")
        replay.view.stage(start.name, ENGINES)
        for engine in ENGINES:
            ran = engine == "engine-4"
            reasons = ("attempt 2 failed",) if ran else ()
            replay.view.decided(Decision(key(start.name, engine), ran, reasons))
        replay.view.started(start.name, "engine-4", 3)
        self.assertRegex(replay.frame(), r"(?m)^  ● engine-start +7/8 engine-4 retry 3 *0:00$")

    def test_a_wide_terminal_keeps_each_gate_on_one_line(self):
        replay = Replay(width=140)
        for found in STAGES:
            replay.run(found)
        frame = replay.frame()
        self.assertEqual(len([line for line in frame.splitlines() if line.strip()]), 8)
        self.assert_fits(frame, 140)

    def test_a_terminal_without_unicode_gets_ascii_marks_and_boxes(self):
        replay = Replay(encoding="latin-1")
        for found in STAGES:
            if found.name == "engine-start":
                break
            replay.run(found)
        replay.run(stage("engine-start"), fail=("engine-4",))
        replay.view.failed(
            progress.Failure("engine-start[engine-4]", "failed", "cause", "", "", "")
        )
        drawn = replay.drawn()
        self.assertTrue(drawn.isascii(), drawn)
        self.assertRegex(drawn, r"(?m)^\+ 1 Discover")
        self.assertRegex(drawn, r"(?m)^  x engine-start +7/8 failed: engine-4")
        self.assertIn("+- engine-start[engine-4] failed -", drawn)

    def animated(self, width: int = 110, height: int = 44) -> tuple[Console, progress.View]:
        console = Console(
            file=io.StringIO(), force_terminal=True, width=width, height=height, record=True,
            highlight=False, markup=False, color_system=None,
        )  # fmt: skip
        heading = progress.Heading(
            fleet="fleet-a",
            release="release 1.2.3",
            hosts="node-1",
            chips=["2 engines", "ucx_tcp"],
            lines=["served-model · context 8192"],
            address="http://192.0.2.10:8000",
        )
        view = progress.View(
            console, now=lambda: 30.0, refresh_per_second=0, animated=True, heading=heading
        )
        view.began = 0.0
        view.begin(STAGES, {"run_id": "0123456789abcdef"}, known())
        return console, view

    def test_an_animated_view_is_headed_by_the_logo_the_fleet_and_one_bar(self):
        console, view = self.animated()
        stages = {stage.name: stage for stage in STAGES}
        for name in ("access", "discover", "images", "roles"):
            view.stage(name, instances(stages[name]))
            for instance in instances(stages[name]):
                view.started(name, instance, 1)
                view.passed(name, instance)
        view.stage("engine-inspect", ENGINES)
        view.started("engine-inspect", ENGINES[0], 1)
        view.passed("engine-inspect", ENGINES[0])
        view.started("engine-inspect", ENGINES[1], 1)
        view.command("node-1", "engine-inspect: inspect GPU devices")
        console.print(view.frame())
        out = console.export_text()
        self.assertRegex(out, r"(?m)^⠙⢦⣄ +Narwhal  deploy  fleet-a  run 01234567")
        self.assertRegex(out, r"release 1\.2\.3  ·  node-1")
        self.assertIn(" 2 engines   ucx_tcp ", out)
        self.assertRegex(out, r"router  not started")
        self.assertRegex(out, r"━+.* 4 of up to 24 stages  0:30")
        waiting = "▁" * (len(ENGINES) - 2)
        self.assertRegex(out, rf"engine-inspect +▇[▄▅]{waiting} 1/{len(ENGINES)} +{ENGINES[1]}")
        self.assertIn("▸ node-1: inspect GPU devices (engine-inspect)", out)

    def test_the_logo_is_the_largest_with_which_the_view_fits_under_the_command_line(self):
        for height, mark in ((30, "⠙⢦⣄"), (29, "⠑⢦⡄"), (25, None)):
            console, view = self.animated(width=100, height=height)
            console.print(view.frame())
            out = console.export_text()
            self.assertEqual("⠙⢦⣄" in out, mark == "⠙⢦⣄")
            self.assertEqual("⠑⢦⡄" in out, mark == "⠑⢦⡄")
            self.assertIn("Narwhal  deploy  fleet-a", out)
            self.assertLess(len(out.splitlines()), height)

    def test_what_a_stage_prints_shows_as_the_latest_line_and_not_above_the_view(self):
        _, view = self.animated()
        streams = (sys.stdout, sys.stderr)
        with view.shown():
            print("engine-1: checkpoint files hashed")
            print("narwhal: deploy run: warning: a warning", file=sys.stderr)
        self.assertEqual((sys.stdout, sys.stderr), streams)
        self.assertEqual(view.latest, "engine-1: checkpoint files hashed")
        self.assertIn("narwhal: deploy run: warning: a warning", [f[0] for f in view.findings])

    def test_an_animated_view_keeps_one_height_from_the_first_stage_to_the_last(self):
        console, view = self.animated()
        heights = []

        def drawn() -> str:
            with console.capture() as captured:
                console.print(view.frame())
            heights.append(len(captured.get().splitlines()))
            return captured.get()

        view.command("node-1", "access: read the release's host image")
        for found in STAGES:
            view.stage(found.name, instances(found))
            for instance in instances(found):
                view.started(found.name, instance, 1)
                drawn()
                view.passed(found.name, instance)
            view.note(f"{found.name}: a line the stage reported")
            open_gate = drawn()
        self.assertEqual(len(set(heights)), 1, heights)
        self.assertIn("monitoring: a line the stage reported", open_gate)

    def test_findings_take_the_lines_the_open_gate_leaves_free(self):
        console, view = self.animated()

        def drawn() -> str:
            with console.capture() as captured:
                console.print(view.frame())
            return captured.get()

        for found in STAGES:
            view.stage(found.name, instances(found))
            for instance in instances(found):
                view.started(found.name, instance, 1)
                if found.name == "engine-inspect":
                    view.note("images: node-1 holds the release's images")
                    self.assertNotIn("images: node-1", drawn())
                if found.name == "attest-capture":
                    self.assertIn("images: node-1 holds the release's images", drawn())
                    return
                view.passed(found.name, instance)

    def test_notes_print_under_the_summary_and_not_above_the_view(self):
        console, view = self.animated()
        view.notes = ["spec.ssh.standby is unset, so the fleet runs one router"]
        with console.capture() as captured:
            console.print(view.frame())
        self.assertNotIn("Note:", captured.get())
        view.succeeded(
            "fleet-a is serving", [("Router", "http://192.0.2.10:8000")], ["narwhal fleet status"]
        )
        lines = console.export_text().splitlines()
        self.assertEqual(lines[-1], "Note: spec.ssh.standby is unset, so the fleet runs one router")
        self.assertTrue(lines[-2].startswith("Next  narwhal fleet status"))

    def test_the_host_checks_head_the_view(self):
        console = Console(
            file=io.StringIO(), force_terminal=True, width=110, height=44, record=True,
            highlight=False, markup=False, color_system=None,
        )  # fmt: skip
        heading = progress.Heading(fleet="fleet-a", lines=[progress.checked(["node-1", "node-2"])])
        view = progress.View(console, refresh_per_second=0, animated=True, heading=heading)
        view.begin(STAGES, {"run_id": "0123456789abcdef"}, known())
        console.print(view.frame())
        self.assertIn(
            "checked node-1, node-2: Docker answers, and the fleet's ports are free",
            console.export_text(),
        )

    def test_status_shows_each_kind_of_check_as_it_answers(self):
        console = recording(100)
        checking = progress.Checking(console)
        checking.planned(
            ["engine_identity[engine-1]", "engine_identity[engine-2]", "router_identity"]
        )
        checking.checked("engine_identity[engine-1]")
        checking.command("node-1", "status: check the engine container")
        console.print(checking.frame())
        live = console.export_text(clear=True)
        self.assertIn("Checking what the run started", live)
        self.assertRegex(live, r"engine identity +▇[▄▅] 1/2")
        self.assertIn("▸ node-1: check the engine container", live)
        checking.finish(
            [
                {"key": "engine_identity[engine-1]", "state": "holds"},
                {"key": "engine_identity[engine-2]", "state": "gone", "detail": "no container"},
                {"key": "router_identity", "state": "holds"},
            ],
            ("holds",),
        )
        found = console.export_text()
        self.assertRegex(found, r"(?m)^✗ engine identity +▇▇ 1/2")
        self.assertIn("2 of 3 live checks hold", found)
        self.assertIn("engine_identity[engine-2]: gone: no container", found)

    def test_the_live_view_is_erased_and_the_summary_stays(self):
        replay = Replay()
        with replay.view.shown():
            for found in STAGES:
                replay.run(found)
        replay.console.export_text()
        replay.view.succeeded("eight is serving", [("Router", "http://192.0.2.10:8000")])
        self.assertEqual(len(replay.drawn().splitlines()), 10)


class Heard(Observer):
    def __init__(self) -> None:
        self.events: list[str] = []

    def begin(self, stages, record, instances) -> None:
        self.events.append("begin " + " ".join(stage.name for stage in stages))
        for name, found in instances.items():
            self.events.append(f"known {name} {','.join(found)}".rstrip())

    def stage(self, name, instances) -> None:
        self.events.append(f"stage {name} {','.join(instances)}".rstrip())

    def decided(self, decision) -> None:
        self.events.append(f"{'runs' if decision.ran else 'holds'} {decision.key}")

    def started(self, stage, instance, attempt) -> None:
        self.events.append(f"started {key(stage, instance)} {attempt}")

    def passed(self, stage, instance) -> None:
        self.events.append(f"passed {key(stage, instance)}")

    def ended(self, stage, instance, status) -> None:
        self.events.append(f"{status} {key(stage, instance)}")


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp()) / "run"

    def run_with(self, **actions) -> list[str]:
        heard = Heard()
        runner = Runner(
            runner_harness.GRAPH,
            self.directory,
            target="dev",
            revision="test",
            actions=dict.fromkeys(("first", "second", "third"), runner_harness.write) | actions,
            topology=runner_harness.TOPOLOGY,
            probes={},
            observer=heard,
        )
        with contextlib.suppress(StageFailed):
            runner.run(runner_harness.INPUTS)
        return heard.events

    def test_a_pass_reports_each_stage_decision_and_attempt_in_order(self):
        def fails(context):
            raise RuntimeError("stopped here")

        self.assertEqual(
            self.run_with(third=fails),
            [
                "begin first second third",
                "known first",
                "known second engine-1,engine-2",
                "known third",
                "stage first",
                "runs first",
                "started first 1",
                "passed first",
                "stage second engine-1,engine-2",
                "runs second[engine-1]",
                "started second[engine-1] 1",
                "passed second[engine-1]",
                "runs second[engine-2]",
                "started second[engine-2] 1",
                "passed second[engine-2]",
                "stage third",
                "runs third",
                "started third 1",
                "failed third",
            ],
        )
        self.assertEqual(
            self.run_with(),
            [
                "begin first second third",
                "known first",
                "known second engine-1,engine-2",
                "known third",
                "stage first",
                "holds first",
                "stage second engine-1,engine-2",
                "holds second[engine-1]",
                "holds second[engine-2]",
                "stage third",
                "runs third",
                "started third 2",
                "passed third",
            ],
        )


class ReporterTests(unittest.TestCase):
    def test_the_plain_reporter_prints_one_line_as_an_attempt_starts_and_one_as_it_passes(self):
        lines: list[str] = []
        reporter = progress.Reporter(lines.append)
        reporter.begin(STAGES, {"run_id": "0" * 32, "stages": {}}, known())
        reporter.stage("engine-start", ENGINES[:1])
        reporter.decided(Decision("engine-start[engine-1]", True, ("no attempt yet",)))
        reporter.started("engine-start", "engine-1", 2)
        reporter.passed("engine-start", "engine-1")
        reporter.started("monitoring", "", 1)
        reporter.ended("monitoring", "", "failed")
        reporter.stopped("router", "node-1")
        self.assertEqual(
            lines,
            [
                "engine-start[engine-1]: attempt 2",
                "engine-start[engine-1]: passed",
                "monitoring: attempt 1",
            ],
        )

    def test_no_terminal_view_with_json_output_or_without_a_terminal(self):
        self.assertIsNone(progress.terminal(True))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(progress.terminal(False))

    def test_down_s_lines_count_each_host_s_processes_by_kind(self):
        processes = [
            {"name": "monitoring", "host": "node-1", "stopped": True},
            {"name": "router", "host": "node-1", "stopped": True},
            *({"name": f"sidecar-{n}", "host": "node-1", "stopped": True} for n in range(1, 9)),
            *({"name": f"engine-{n}", "host": "node-1", "stopped": True} for n in range(1, 8)),
            {"name": "engine-8", "host": "node-1", "stopped": False, "removed_exited": ["a", "b"]},
            {"name": "standby-router", "host": "node-2", "stopped": False},
        ]
        self.assertEqual(
            progress.stopped_lines(processes),
            [
                "node-1: stopped monitoring, the router, 8 sidecars and 7 engines; "
                "found stopped: the engine; removed 2 exited containers",
                "node-2: found stopped: the standby-router",
            ],
        )

    def test_down_s_status_line_counts_stops_that_arrive_from_several_threads(self):
        stopping = progress.Stopping(Console(file=io.StringIO()))
        shown: list[str] = []
        first_updating, second_done = threading.Event(), threading.Event()

        class Status:
            def update(self, text: object) -> None:
                # The first line waits until the second stop has had the time to report.
                if not first_updating.is_set():
                    first_updating.set()
                    second_done.wait(1)
                shown.append(str(text))

        stopping._status = Status()  # type: ignore[assignment]

        def second() -> None:
            stopping.stopped("engine-2", "node-2")
            second_done.set()

        first = threading.Thread(target=stopping.stopped, args=("engine-1", "node-1"))
        first.start()
        first_updating.wait(5)
        late = threading.Thread(target=second)
        late.start()
        first.join(5)
        late.join(5)
        self.assertEqual(stopping.count, 2)
        self.assertEqual(
            shown,
            [
                "Stopping what the run started: 1 done, last engine-1 on node-1",
                "Stopping what the run started: 2 done, last engine-2 on node-2",
            ],
        )


PLAIN_RUN = """\
Note: spec.ssh.standby is unset, so the fleet runs one router with no standby, lease or load \
balancer: it has no router failover
engine-prepare[engine-1]: attempt 2
engine-prepare[engine-1]: passed
engine-prepare[engine-2]: attempt 2
engine-prepare[engine-2]: passed
engine-check[engine-1]: attempt 2
engine-check[engine-1]: passed
engine-check[engine-2]: attempt 2
engine-check[engine-2]: passed
engine-start[engine-1]: attempt 2
engine-start[engine-1]: passed
engine-start[engine-2]: attempt 2
engine-start[engine-2]: passed
engine-probe[engine-1]: attempt 2
engine-probe[engine-1]: passed
engine-probe[engine-2]: attempt 2
engine-probe[engine-2]: passed
cache-capture[engine-1]: attempt 2
cache-capture[engine-1]: passed
cache-capture[engine-2]: attempt 2
cache-capture[engine-2]: passed
attest-capture[engine-1]: attempt 2
attest-capture[engine-1]: passed
attest-capture[engine-2]: attempt 2
attest-capture[engine-2]: passed
sidecar-start: a container it started is gone
sidecar-start[engine-1]: attempt 2
sidecar-start[engine-1]: passed
sidecar-start[engine-2]: attempt 2
sidecar-start[engine-2]: passed
sidecar-verify[engine-1]: attempt 2
sidecar-verify[engine-1]: passed
sidecar-verify[engine-2]: attempt 2
sidecar-verify[engine-2]: passed
finalize-fleet[node-1]: attempt 2
finalize-fleet[node-1]: passed
preflight[node-1]: attempt 2
preflight[node-1]: passed
router-start: a container it started is gone
router-start[node-1]: attempt 2
router-start: median router overhead 0.0100s over 5 rounds of 64 requests (0.0100s, 0.0100s, \
0.0100s, 0.0100s, 0.0100s), within 0.05s
router-start[node-1]: passed
monitoring: attempt 2
monitoring: prometheus ready at http://127.0.0.1:9090 (abc, prom/prometheus)
monitoring: passed
Run <run> reached monitoring; 20 stage instances ran.
"""


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.fleet = Fleet(self.root)
        self.fleet.env = one_host(self.fleet.env)
        self.run_directory = self.fleet.run_directory
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.fleet.patched())
        stack.enter_context(patch.dict(os.environ, self.fleet.env, clear=True))
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def deploy(self, action: str, console: Console | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            patch.object(progress, "terminal", lambda json: None if json else console),
        ):
            code = fleet_files.main(["deploy", action, "--run", str(self.run_directory)])
        drawn = console.export_text() if console is not None else ""
        return code, out.getvalue() + drawn, err.getvalue()

    def test_outside_a_terminal_run_prints_the_lines_it_always_did(self):
        self.assertEqual(self.deploy("run")[0], 0)
        code, out, _ = self.deploy("down")
        self.assertEqual(
            out.splitlines(),
            [
                "monitoring on node-1: stopped",
                "router on node-1: stopped",
                "sidecar-1 on node-1: stopped",
                "sidecar-2 on node-1: stopped",
                "engine-1 on node-1: stopped",
                "engine-2 on node-1: stopped",
            ],
        )
        code, out, err = self.deploy("run")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(re.sub(r"[0-9a-f]{32}", "<run>", out), PLAIN_RUN)

    def test_in_a_terminal_run_ends_with_the_gates_and_where_the_fleet_answers(self):
        code, out, err = self.deploy("run", recording(100))
        self.assertEqual((code, err), (0, ""))
        self.assertNotRegex(out, r"attempt \d|: passed")
        self.assertRegex(out, r"(?m)^✓ 3 Validate engines +ran 7 stages, 13 instances +\d+:\d\d$")
        self.assertRegex(out, r"(?m)^│ +⠙⢦⣄ +fleet-a is serving")
        self.assertRegex(out, r"Router +http://10\.0\.0\.1:8000")
        self.assertRegex(out, r"Prometheus +http://127\.0\.0\.1:9090")
        self.assertRegex(out, r"Ran +32 stage instances in \d+:\d\d; 0 held")
        self.assertRegex(out, r"(?m)^Next  narwhal deploy status .*--run ")

    def test_a_run_tells_its_view_the_instances_the_fleet_file_decides(self):
        told: dict = {}
        begin = progress.View.begin

        def heard(view, stages, record, instances):
            told.update(instances)
            begin(view, stages, record, instances)

        with patch.object(progress.View, "begin", heard):
            self.assertEqual(self.deploy("run", recording(100))[0], 0)
        self.assertEqual(told["engine-start"], ("engine-1", "engine-2"))
        self.assertEqual(told["router-start"], ("node-1",))
        for name in ("model", "witness-start", "load-balancer", "transfer-measure"):
            self.assertEqual(told[name], (), name)
        self.assertNotIn("fabric-budget", told)
        self.assertNotIn("fabric-edge", told)

    def test_in_a_terminal_down_prints_one_line_for_the_host(self):
        self.deploy("run")
        code, out, _ = self.deploy("down", recording())
        self.assertEqual(code, 0)
        self.assertIn("node-1: stopped monitoring, the router, 2 sidecars and 2 engines", out)
        self.assertNotIn("sidecar-1 on node-1", out)

    def test_in_a_terminal_a_run_after_down_holds_what_holds_and_calls_no_container_missing(self):
        self.deploy("run")
        self.deploy("down")
        code, out, _ = self.deploy("plan", recording(100))
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^✓ 1 Discover *$")
        self.assertRegex(out, r"(?m)^  ✓ access +holds *$")
        self.assertRegex(out, r"(?m)^  ● engine-prepare +2/2 runs: launch\[\*\] is gone *$")
        self.assertRegex(out, r"(?m)^  ● engine-check +2/2 runs: after engine-prepare\[\*\] *$")
        self.assertRegex(
            out, r"(?m)^  ● sidecar-start +2/2 runs: sidecar_identity\[\*\] is gone *$"
        )
        code, out, _ = self.deploy("run", recording(100))
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^✓ 1 Discover +holds *$")
        self.assertRegex(out, r"(?m)^✓ 5 Attest +ran 4 stages, 7 instances, 1 held +\d+:\d\d$")
        self.assertRegex(out, r"Ran +20 stage instances in \d+:\d\d; 12 held")
        self.assertNotIn("no container", out)
        self.assertNotIn(deploy.GONE, out)

    def test_in_a_terminal_a_failed_run_and_its_status_name_the_stage_and_its_evidence(self):
        self.deploy("run")
        self.deploy("down")
        self.fleet.fail_stage = "sidecar-verify"
        code, out, err = self.deploy("run", recording(100))
        self.assertEqual(code, 1)
        evidence = self.run_directory / "stages/sidecar-verify/engine-1/attempt-2"
        self.assertRegex(out, r"(?m)^✗ 5 Attest +3 of 5 stages")
        self.assertRegex(out, r"(?m)^  ✗ sidecar-verify +0/2 failed: engine-1, engine-2")
        self.assertIn("─ sidecar-verify[engine-1] failed ─", out)
        self.assertIn("│ Also failed: sidecar-verify[engine-2]", out)
        self.assertIn(f"\nEvidence {evidence}\n", out)
        self.assertRegex(out, r"(?m)^Recovery https://\S+/deploy/05-Attest/#verifying-the-sidecar$")
        self.assertRegex(out, r"(?m)^Resume   narwhal deploy run$")
        self.assertIn("narwhal: deploy run: sidecar-verify[engine-1] failed: ", err)
        self.assertIn(f"Evidence: {evidence}", err)
        code, out, _ = self.deploy("status", recording(100))
        self.assertEqual(code, 1)
        self.assertRegex(out, r"(?m)^✓ 3 Validate engines +passed: 7 stages, 13 instances")
        self.assertNotRegex(out, r"(?m)^  ✓ engine-start")
        self.assertRegex(out, r"(?m)^✗ 5 Attest *$")
        self.assertRegex(out, r"(?m)^  ✗ sidecar-verify +0/2 engine-1 failed, engine-2 failed")
        self.assertIn(f"\n  Evidence  {evidence}\n", out)
        self.assertRegex(out, r"(?m)^\d of 9 live checks hold$")
        self.assertRegex(out, r"(?m)^  router_identity\[node-1\]: gone$")


if __name__ == "__main__":
    unittest.main()
