"""Tests for the progress views and printed summaries of the deploy commands."""

from __future__ import annotations

import io
import re
from dataclasses import replace

import pytest
from rich.console import Console

from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.pipeline import progress
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.pipeline.runner.contract import Decision, StageFailed
from narwhal.dev.graph import LAUNCHED_GRAPH

STAGES = list(DEPLOY_GRAPH.stages.values())

pytestmark = pytest.mark.usefixtures("rich_loaded")


@pytest.fixture
def screen():
    """Console of 120 by 60 characters that writes to a string."""
    return Console(file=io.StringIO(), width=120, height=60, color_system=None)


def shown(console):
    """Text printed on a console so far."""
    return console.file.getvalue()


def view(console, **options):
    """Run view that redraws only on request."""
    return progress.View(console, refresh_per_second=0, **options)


DEPLOY_GATES = {
    1: ("Discover", ["access", "model", "discover"]),
    2: ("Install", ["images", "roles"]),
    3: (
        "Validate engines",
        [
            "engine-inspect",
            "engine-prepare",
            "engine-check",
            "engine-start",
            "engine-probe",
            "cache-capture",
            "cache-groups",
        ],
    ),
    4: ("Qualify fabric", ["transfer-measure", "fabric-budget", "fabric-edge"]),
    5: (
        "Attest",
        ["fleet-inventory", "attest-capture", "sidecar-start", "sidecar-verify", "finalize-fleet"],
    ),
    6: ("Profile and preflight", ["profile", "calibrate", "fleet-limits", "preflight"]),
    7: (
        "Serve and measure",
        ["witness-start", "router-start", "load-balancer", "monitoring", "trial"],
    ),
}


def test_gate_names_the_gate_of_every_deploy_stage():
    found = {name: progress.gate(stage) for name, stage in DEPLOY_GRAPH.stages.items()}

    assert found == {
        name: (number, title) for number, (title, names) in DEPLOY_GATES.items() for name in names
    }


def test_gate_does_not_depend_on_the_recovery_page():
    stage = replace(DEPLOY_GRAPH.stages["engine-check"], page="troubleshooting/index.md")

    assert progress.gate(stage) == (3, "Validate engines")


@pytest.mark.parametrize(
    ("graph", "name", "gate"),
    [
        (KUBERNETES_GRAPH, "install", (0, "")),
        (KUBERNETES_GRAPH, "cache-capture", (3, "Validate engines")),
        (LAUNCHED_GRAPH, "package", (0, "")),
        (LAUNCHED_GRAPH, "profile", (6, "Profile and preflight")),
    ],
)
def test_gate_of_a_stage_outside_the_deploy_graph(graph, name, gate):
    assert progress.gate(graph.stages[name]) == gate


@pytest.mark.parametrize(
    ("seconds", "text"), [(-5, "0:00"), (65, "1:05"), (3600, "1:00:00"), (3661.9, "1:01:01")]
)
def test_clock_shows_minutes_and_seconds_then_hours(seconds, text):
    assert progress.clock(seconds) == text


@pytest.mark.parametrize(
    ("reasons", "shown_reasons"),
    [
        (["process[h1] is gone", "process[h1] changed"], ["process[h1] is gone"]),
        (["runs after start[h1] if process[h1] changes"], ["after start[h1]"]),
        (["slo changed", "slo changed"], ["slo changed"]),
    ],
)
def test_brief_shortens_the_reasons_a_stage_runs(reasons, shown_reasons):
    assert progress.brief(reasons) == shown_reasons


def test_generic_replaces_the_instance_in_a_reason():
    assert progress.generic("sidecar_identity[engine-2] is gone", "engine-2") == (
        "sidecar_identity[*] is gone"
    )


def test_reporter_prints_a_line_as_each_attempt_starts_and_passes(make_runner, inputs):
    lines = []

    make_runner(observer=progress.Reporter(lines.append)).run(inputs, until="fetch")

    assert lines == ["fetch: attempt 1", "fetch: passed"]


def test_view_counts_every_stage_settled_after_a_run(make_runner, inputs, screen):
    shown_view = view(screen)

    with shown_view.shown():
        make_runner(observer=shown_view).run(inputs)

    assert shown_view.progress() == (4.0, 4, 4)


def test_view_counts_a_running_stage_by_its_settled_instances(screen, fleet, make_runner, inputs):
    shown_view = view(screen)
    seen = []
    fleet.hooks["start[h2]"] = lambda context: seen.append(shown_view.progress())

    make_runner(observer=shown_view).run(inputs)

    assert seen == [(1.5, 1, 4)]


def test_view_summary_names_each_gate_and_the_panel(make_runner, inputs, screen):
    shown_view = view(screen)
    make_runner(observer=shown_view).run(inputs)

    shown_view.succeeded(
        "Fleet serves", [("Router", "http://r1:8000")], ["narwhal deploy status  # check it"]
    )

    text = shown(screen)
    for line in ("1 Fetch plan", "2 Serve", "3 Report", "Fleet serves", "http://r1:8000"):
        assert line in text
    assert "narwhal deploy status" in text


def test_view_summary_of_a_failed_run_opens_the_stopped_gate(make_runner, fleet, inputs, screen):
    shown_view = view(screen)
    fleet.failures["check[h1]"] = RuntimeError("boom")
    with pytest.raises(StageFailed):
        make_runner(observer=shown_view).run(inputs)

    shown_view.failed(
        progress.Failure(
            "check[h1]", "failed", "boom", "h1.log", "stages/check", "serve.md", ("check[h2]",)
        )
    )

    text = shown(screen)
    assert "check[h1] failed" in text
    assert "Also failed: check[h2]" in text
    assert "Recovery serve.md" in text
    assert "check" in text.split("2 Serve")[1]


def test_view_summary_of_an_interrupted_run_gives_the_resume_command(screen):
    shown_view = view(screen)
    shown_view.notes.append("one router")

    shown_view.interrupted("Interrupted", "narwhal deploy run")

    assert "Resume   narwhal deploy run" in shown(screen)
    assert "Note: one router" in shown(screen)


def test_view_keeps_lines_that_differ_in_numbers_once_with_a_count(screen):
    shown_view = view(screen, hidden=("(debug)",))

    for line in ("engine-1 ready in 4s", "engine-2 ready in 5s", "detail (debug)", ""):
        shown_view.note(line)
    shown_view.interrupted("Interrupted", "")

    assert shown_view.findings == [["engine-1 ready in 4s", "engine-# ready in #s", 1]]
    assert "(and 1 more like it)" in shown(screen)


def test_view_take_removes_the_findings_a_pattern_matches(screen):
    shown_view = view(screen)
    shown_view.note("router overhead 3 ms")
    shown_view.note("other line")

    found = shown_view.take(re.compile(r"router overhead (\d+)"))

    assert [match[1] for match in found] == ["3"]
    assert [finding[0] for finding in shown_view.findings] == ["other line"]


def test_live_frame_heads_the_view_with_the_fleet_and_router(make_runner, inputs, screen):
    heading = progress.Heading(
        fleet="first-fleet", release="release 1.0", chips=("2 hosts",), address="http://r1:8000"
    )
    shown_view = view(screen, heading=heading, animated=True, concurrency=2)
    shown_view.activity("node-1: wait for health")
    make_runner(observer=shown_view, concurrency=2).run(inputs)
    shown_view.stage("start", ["h1", "h2"])
    shown_view.started("start", "h1", 2)

    screen.print(shown_view.frame())

    text = shown(screen)
    for part in ("first-fleet", "release 1.0", "2 hosts", "node-1: wait for health"):
        assert part in text
    assert "not started" in text


def test_live_frame_names_the_router_address_once_serving_settles(screen):
    heading = progress.Heading(fleet="f", address="http://r1:8000", serving="fetch")
    shown_view = view(screen, heading=heading, animated=True)
    shown_view.begin(STAGES[:1], {"run_id": "a" * 32, "stages": {}}, {"access": ["h1"]})
    shown_view.decided(Decision("access[h1]", False, ()))

    screen.print(shown_view.frame())

    assert "run aaaaaaaa" in shown(screen)


def test_live_frame_shows_the_wait_for_another_gates_stage(screen):
    shown_view = view(screen)
    shown_view.begin(STAGES[:4], {"run_id": "", "stages": {}}, {})
    shown_view.stage("access", ["h1"])
    shown_view.decided(Decision("access[h1]", False, ()))
    shown_view.stage("images", ["h1"])
    shown_view.decided(Decision("images[h1]", True, ("release changed",)))

    screen.print(shown_view.table())

    assert "waits for images" in shown(screen)


def test_view_marks_a_retry_with_its_attempt(screen):
    shown_view = view(screen)
    shown_view.begin(STAGES[:1], {"stages": {}}, {})
    shown_view.stage("access", ["h1"])
    shown_view.decided(Decision("access[h1]", True, ("attempt 2 failed",)))
    shown_view.started("access", "h1", 3)

    screen.print(shown_view.table())

    assert "h1 retry 3" in shown(screen)


def test_view_estimates_a_stage_from_its_earlier_attempts(screen):
    clock = [100.0]
    shown_view = view(screen, now=lambda: clock[0])
    earlier = {"stage": "access", "status": "passed", "started_at": 0.0, "ended_at": 75.0}
    shown_view.begin(STAGES[:1], {"stages": {"access[h1]": earlier}}, {})
    shown_view.stage("access", ["h1"])
    shown_view.decided(Decision("access[h1]", True, ("no attempt yet",)))
    shown_view.started("access", "h1", 1)
    clock[0] += 10

    screen.print(shown_view.table())

    assert "0:10 of ~1:15" in shown(screen)


def plan_rows(*decisions):
    """Plan rows of the given decisions."""
    return [
        {
            "stage": d.key,
            "runs": d.ran,
            "reasons": list(d.reasons),
            "unobserved": list(d.unobserved),
        }
        for d in decisions
    ]


def test_print_plan_states_what_each_stage_does_under_its_gate(screen):
    rows = plan_rows(
        Decision("access[h1]", False, ()),
        Decision("images[h1]", True, ("release changed",)),
        Decision("engine-start[e1]", False, (), ("engine_identity[e1]",)),
    )
    rows.append({"stage": "profile", "runs": False, "reasons": [], "reuse": {"reused": True}})

    progress.print_plan(screen, STAGES, rows)

    text = shown(screen)
    assert "1 Discover" in text
    assert "runs: release changed" in text
    assert "run checks engine_identity[*], which plan cannot" in text
    assert "reuses" in text


def test_print_status_shows_passed_gates_in_one_line_and_names_trouble(screen):
    rows = [
        {"stage": "access[h1]", "status": "passed", "attempt": 1},
        {"stage": "access[h2]", "status": "passed", "attempt": 2},
        {"stage": "profile", "status": "passed", "attempt": 1, "reused_from": "b" * 32},
        {
            "stage": "preflight[r1]",
            "status": "failed",
            "attempt": 2,
            "evidence": "stages/preflight/r1/attempt-2",
            "failure": "budget exceeded",
            "recovery": "https://docs/preflight",
        },
    ]

    progress.print_status(screen, STAGES, rows)

    text = shown(screen)
    assert "passed: 1 stage, 2 instances, up to attempt 2" in text
    assert "preflight[r1]: failed, attempt 2" in text
    assert "Recovery  https://docs/preflight" in text


@pytest.mark.parametrize(
    ("states", "line"),
    [(["holds", "holds"], "2 of 2 live checks hold"), (["holds", "gone"], "1 of 2 live checks")],
)
def test_print_live_counts_the_checks_that_hold(screen, states, line):
    live = [{"key": f"process[h{n}]", "state": state} for n, state in enumerate(states)]

    progress.print_live(screen, live, ("holds",))

    assert line in shown(screen)


def test_checking_finish_marks_each_check_by_what_it_found(screen):
    checking = progress.Checking(screen)
    checking.planned(["process[h1]", "process[h2]"])
    checking.checked("process[h1]")
    checking.command("node-1", "status: read the router")

    with checking.shown():
        pass
    checking.finish(
        [{"key": "process[h1]", "state": "holds"}, {"key": "process[h2]", "state": "gone"}],
        ("holds",),
    )

    assert checking.kinds == {"process": {"h1": "passed", "h2": "stopped"}}
    assert "process[h2]: gone" in shown(screen)


@pytest.mark.parametrize(
    ("processes", "line"),
    [
        (
            [
                {"host": "n1", "name": "engine-1", "stopped": True},
                {"host": "n1", "name": "engine-2", "stopped": True},
                {"host": "n1", "name": "router", "stopped": True},
                {"host": "n1", "name": "haproxy", "stopped": False},
            ],
            "n1: stopped 2 engines and the router; found stopped: HAProxy",
        ),
        (
            [{"host": "n2", "name": "monitoring", "stopped": True, "removed_exited": ["c1"]}],
            "n2: stopped monitoring; removed 1 exited container",
        ),
        (
            [
                {
                    "host": "n3",
                    "name": "sidecar-1",
                    "stopped": False,
                    "removed_unrecorded": ["a", "b"],
                }
            ],
            "n3: found stopped: the sidecar; removed 2 running containers of a start the run "
            "never recorded",
        ),
    ],
)
def test_stopped_lines_summarize_what_down_stopped_on_each_host(processes, line):
    assert progress.stopped_lines(processes) == [line]


def test_stopping_counts_each_process_it_stops(screen):
    stopping = progress.Stopping(screen)

    with stopping.shown():
        stopping.stopped("router", "n1")
        stopping.stopped("engine-1", "n1")

    assert stopping.count == 2


def test_working_without_a_console_yields_a_function_that_shows_nothing(screen):
    with progress.working(None, "hashing") as update:
        update("still hashing")
    with progress.working(screen, "hashing") as update:
        update("still hashing")


def test_terminal_is_none_for_json_and_outside_a_terminal():
    assert progress.terminal(json=True) is None
    assert progress.terminal(json=False) is None


def test_print_written_names_the_file_and_its_warnings(screen):
    progress.print_written(screen, "fleet.yaml", [("Hosts", "n1")], ["a note"], ["public address"])

    text = shown(screen)
    assert "Wrote fleet.yaml" in text
    assert "Warning  public address" in text


def test_checked_names_the_hosts_that_passed_the_host_checks():
    assert progress.checked(["n1", "n2"]).startswith("checked n1, n2:")
