"""Tests for the fleet qualification command."""

from __future__ import annotations

import copy
import json
import signal
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tools.maintenance import fleet_qualification as qualify

IDENTITIES = (
    "engine_identity[engine-1]",
    "engine_identity[engine-2]",
    "sidecar_identity[engine-1]",
    "sidecar_identity[engine-2]",
    "router_identity",
    "witness_identity",
)
JOBS = ("engines", "engines", "sidecars", "sidecars", "narwhal-router", "narwhal-witness")
TRIAL = {"schema": "narwhal.capacity-trial", "rates_rps": [2]}


def live(state: str) -> list[dict[str, str]]:
    """Live checks of the deployed processes in one state."""
    return [{"key": key, "state": state} for key in IDENTITIES]


def write(path: Path, document: Any) -> None:
    """Write a JSON file and its directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


class Fleet:
    """Fake narwhal command with a run directory, Prometheus and Grafana."""

    def __init__(self, run: Path) -> None:
        self.run = run
        self.calls: list[str] = []
        self.interrupt: str | None = None
        self.median = 0.4
        member = {"state": "active", "accepts_new": True}
        self.answers: dict[str, tuple[int, dict[str, Any]]] = {
            "status": (
                0,
                {
                    "data": {
                        "live": live("holds"),
                        "stages": [{"stage": "trial", "status": "passed"}],
                        "unrecorded": [],
                    }
                },
            ),
            "fleet": (
                0,
                {
                    "data": {
                        "membership": {
                            "engines": [{"engine": "n1", **member}, {"engine": "n2", **member}]
                        },
                        "routers": [{"answered": True, "ready": True}],
                    }
                },
            ),
        }
        self.targets = [
            {"health": "up", "labels": {"job": job, "instance": f"t{number}"}}
            for number, job in enumerate(JOBS)
        ]
        self.rules = [{"name": "NarwhalEngineDown", "health": "ok"}]
        self.alerts = [{"metric": {"alertname": "NarwhalWatchdog"}}]
        self.sources = [{"type": "prometheus", "uid": "prom"}]
        self.panels: list[dict[str, Any]] = [
            {"title": "Text"},
            {"title": "Row", "panels": [{"title": "Requests", "targets": [{"expr": "up"}]}]},
            {"title": "Fabric edges", "targets": [{"expr": "empty"}]},
        ]
        self.expressions: list[str] = []

    def __call__(self, name: str, arguments: Sequence[str]) -> tuple[int, dict[str, Any]]:
        """Respond to one command by its name."""
        self.calls.append(name)
        if name == self.interrupt:
            raise KeyboardInterrupt
        if name == "run":
            self.record()
        return self.answers.get(name, (0, {}))

    def record(self) -> None:
        """Write the run record and the evidence that a deployment leaves."""
        stages = {
            "discover": {"directory": "discover"},
            "trial": {"directory": "trial", "started_at": time.time()},
        }
        write(self.run / "run.json", {"narwhal_version": "1.2.3", "stages": stages})
        write(
            self.run / "discover/config/fleet.json",
            {"engine": {"backend": "vllm"}, "engines": [{}, {}]},
        )
        for number in (1, 2):
            gpu = {"uuid": f"GPU-{number}", "name": "fixture"}
            write(
                self.run / f"discover/discovery/engine-{number}.json",
                {"gpus": [gpu], "model_tree_sha256": "m"},
            )
            write(self.run / f"discover/discovery/engine-{number}-inputs.json", {})
        write(self.run / "trial/trial.json", TRIAL)
        latency = {"p50": self.median, "p95": 1.0, "p99": 1.0}
        row = {"rate_rps": 2, "attainment": 1.0, "ttft_s": latency, "tpot_s": latency}
        write(self.run / "trial/trial-result.json", {"passed": True, "rates": [row]})

    @contextmanager
    def tunnel(self) -> Iterator[tuple[str, str]]:
        """Yield the URLs of the fake services."""
        yield "http://prometheus", "http://grafana"

    def get(self, url: str, body: Any) -> Any:
        """Respond as Prometheus or Grafana."""
        path = url.split("/", 3)[3].split("?")[0]
        if path == "api/ds/query":
            results = {}
            for query in body["queries"]:
                self.expressions.append(query["expr"])
                empty = query["expr"].startswith("empty")
                frame = {"data": {"values": [[1], [None if empty else 1]]}}
                error = {"error": "bad query"} if query["expr"] == "broken" else {}
                results[query["refId"]] = {"frames": [frame], **error}
            return {"results": results}
        return {
            "api/v1/targets": {"data": {"activeTargets": self.targets}},
            "api/v1/rules": {"data": {"groups": [{"rules": self.rules}]}},
            "api/v1/query": {"data": {"result": self.alerts}},
            "api/datasources": self.sources,
            "api/dashboards/uid/narwhal-router": {
                "dashboard": {
                    "panels": self.panels,
                    "templating": {"list": [{"type": "query", "name": "fleet"}]},
                }
            },
        }[path]


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    """Fake of a healthy fleet that is not deployed yet."""
    monkeypatch.setattr(qualify, "SETTLE_SECONDS", 0)
    return Fleet(tmp_path / "run")


def qualification(fleet: Fleet, **options: Any) -> qualify.Qualification:
    """Qualification of a fake fleet."""
    return qualify.Qualification(fleet, Path("trial.json"), get=fleet.get, **options)  # type: ignore[arg-type]


def problems(found: qualify.Qualification) -> dict[str, list[str]]:
    """Problems of each check that failed."""
    return {row["check"]: row["problems"] for row in found.checks if not row["passed"]}


def test_a_healthy_fleet_passes_every_check_and_is_stopped(fleet):
    found = qualification(fleet)

    assert found.run(), problems(found)

    assert fleet.calls == ["plan", "run", "status", "fleet", "down"]
    assert found.result["subject"]["backend"] == "vllm"
    assert found.result["rates"][0]["ttft_s"]["p50"] == 0.4


def test_a_refused_plan_starts_and_stops_nothing(fleet):
    fleet.answers["plan"] = (2, {"errors": [{"message": "unknown setting"}]})
    found = qualification(fleet)

    assert not found.run()

    assert fleet.calls == ["plan"]
    assert problems(found) == {"plan": ["exit status 2", "unknown setting"]}


def test_a_failed_deployment_is_stopped_without_further_checks(fleet):
    fleet.answers["run"] = (1, {"errors": [{"message": "engine-start failed"}]})
    found = qualification(fleet)

    assert not found.run()

    assert fleet.calls == ["plan", "run", "down"]
    assert problems(found) == {"run": ["exit status 1", "engine-start failed"]}


def test_a_run_that_leaves_no_record_has_nothing_to_stop(fleet, monkeypatch):
    monkeypatch.setattr(fleet, "record", lambda: None)
    fleet.answers["run"] = (2, {})

    assert not qualification(fleet).run()
    assert fleet.calls == ["plan", "run"]


def test_an_interrupted_deployment_is_stopped(fleet):
    fleet.interrupt = "status"

    with pytest.raises(KeyboardInterrupt):
        qualification(fleet).run()

    assert fleet.calls[-1] == "down"


def test_a_failed_teardown_fails_the_qualification(fleet):
    fleet.answers["down"] = (1, {})
    found = qualification(fleet)

    assert not found.run()
    assert list(problems(found)) == ["down"]


def test_a_target_that_is_down_fails_monitoring_and_the_other_checks_still_run(fleet):
    fleet.targets[2]["health"] = "down"
    found = qualification(fleet)

    assert not found.run()

    assert problems(found) == {"monitoring": ["target sidecars t2 is down"]}
    assert [row["check"] for row in found.checks][-2:] == ["trial", "down"]


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda fleet: fleet.targets.pop(0), "1 targets in job engines, 2 deployed"),
        (lambda fleet: fleet.rules[0].update(health="err"), "rule NarwhalEngineDown is err"),
        (lambda fleet: fleet.alerts.clear(), "NarwhalWatchdog did not fire"),
        (
            lambda fleet: fleet.alerts.append({"metric": {"alertname": "NarwhalHostDown"}}),
            "alert NarwhalHostDown fired",
        ),
        (lambda fleet: fleet.sources.clear(), "Grafana has no Prometheus data source"),
        (lambda fleet: fleet.panels.clear(), "dashboard narwhal-router has no panel with a query"),
        (
            lambda fleet: fleet.panels.append(
                {"title": "Latency", "targets": [{"expr": "slo"}, {"refId": "B", "expr": "empty"}]}
            ),
            "panel Latency query B returned no data",
        ),
        (
            lambda fleet: fleet.panels.append(
                {"title": "Latency", "targets": [{"expr": "broken"}]}
            ),
            "panel Latency query A: bad query",
        ),
    ],
    ids=["missing", "rule", "watchdog", "alert", "source", "dashboard", "empty", "query"],
)
def test_a_monitoring_problem_fails_the_qualification(fleet, change, problem):
    change(fleet)
    found = qualification(fleet)

    assert not found.run()
    assert problems(found) == {"monitoring": [problem]}


def test_a_panel_gets_time_to_show_its_data(fleet, monkeypatch):
    late = {"title": "Deployment age", "targets": [{"expr": "empty"}]}
    fleet.panels.append(late)
    monkeypatch.setattr(qualify, "SETTLE_SECONDS", 60)
    monkeypatch.setattr(
        qualify.time, "sleep", lambda seconds: late.update(targets=[{"expr": "age"}])
    )

    assert qualification(fleet).run()


def test_a_panel_query_gets_every_value_of_a_dashboard_variable(fleet):
    expression = 'up{a=~"$fleet",b=~"${fleet:regex}",c="$fleets"}'
    fleet.panels.append({"title": "Variables", "targets": [{"expr": expression}]})

    assert qualification(fleet).run()
    assert 'up{a=~".*",b=~".*",c="$fleets"}' in fleet.expressions


@pytest.mark.parametrize(
    ("name", "change", "problem"),
    [
        ("status", lambda data: data["live"][0].update(state="gone"), "engine_identity[engine-1]"),
        ("status", lambda data: data["stages"][0].update(status="failed"), "trial: failed"),
        ("status", lambda data: data["unrecorded"].append({}), "1 containers"),
        ("status", lambda data: data.update(unrecorded=None), "the search for containers"),
        ("fleet", lambda data: data["membership"]["engines"].pop(), "1 engines in the membership"),
        (
            "fleet",
            lambda data: data["membership"]["engines"][0].update(accepts_new=False),
            "engine n1 takes no requests",
        ),
        ("fleet", lambda data: data["routers"][0].update(ready=False), "no router is ready"),
        ("fleet", lambda data: data["routers"].append({}), "router 2 did not answer"),
    ],
    ids=[
        "live",
        "stage",
        "unrecorded",
        "not-searched",
        "membership",
        "refusing",
        "not-ready",
        "unanswered",
    ],
)
def test_a_status_problem_fails_the_qualification(fleet, name, change, problem):
    change(fleet.answers[name][1]["data"])
    found = qualification(fleet)

    assert not found.run()
    assert list(problems(found)) == [name]
    assert problem in problems(found)[name][0]


@pytest.mark.parametrize(
    ("median", "passed"), [(0.43, True), (0.45, False)], ids=["within", "slower"]
)
def test_medians_are_held_to_the_baseline(fleet, median, passed):
    first = qualification(fleet)
    assert first.run()
    fleet.median = median

    found = qualification(fleet, baseline=copy.deepcopy(first.result))

    assert found.run() is passed
    assert len(problems(found).get("baseline", [])) == (0 if passed else 2)


def test_every_query_that_may_be_empty_is_on_the_dashboard():
    path = qualify.ROOT / "src/narwhal/observability/stack/grafana-narwhal.json"
    found: dict[str, set[str]] = {}
    for element in json.loads(path.read_text())["spec"]["elements"].values():
        rows = element["spec"].get("data", {}).get("spec", {}).get("queries", [])
        found.setdefault(element["spec"]["title"], set()).update(
            row["spec"]["refId"] for row in rows
        )

    for title, queries in qualify.MAY_BE_EMPTY.items():
        assert set(queries) <= found[title], title


# A GPU query that returns no data, as on a fleet whose Prometheus scrapes no DCGM exporter.
GPU_PANEL = {"title": "GPU busy", "targets": [{"expr": 'empty{job="gpus"}'}]}


@pytest.mark.parametrize(
    ("gpus", "passed", "found"),
    [
        (False, True, {}),
        (True, False, {"monitoring": ["panel GPU busy query A returned no data"]}),
    ],
    ids=["without-exporter", "with-exporter"],
)
def test_gpu_queries_must_return_data_only_for_a_fleet_with_a_gpu_exporter(
    fleet, gpus, passed, found
):
    fleet.panels.append(GPU_PANEL)
    qualified = qualification(fleet, gpus=gpus)

    assert qualified.run() is passed
    assert problems(qualified) == found


def test_every_dcgm_query_on_the_dashboard_reads_the_gpu_job():
    path = qualify.ROOT / "src/narwhal/observability/stack/grafana-narwhal.json"
    expressions = [
        row["spec"]["query"]["spec"]["expr"]
        for element in json.loads(path.read_text())["spec"]["elements"].values()
        for row in element["spec"].get("data", {}).get("spec", {}).get("queries", [])
        if "DCGM_" in json.dumps(row)
    ]

    assert expressions
    assert all(qualify.GPU_JOB in expression for expression in expressions)


@pytest.mark.parametrize(
    ("monitoring", "gpus"),
    [({}, False), ({"gpuExporterPort": 9400}, True)],
    ids=["without-exporter", "with-exporter"],
)
def test_the_command_holds_gpu_queries_to_the_fleet_file(
    files, tmp_path, monkeypatch, monitoring, gpus
):
    write(tmp_path / "fleet.yaml", {"spec": {"ssh": {"monitoring": monitoring}}})
    seen = []
    monkeypatch.setattr(qualify.Qualification, "run", lambda self: seen.append(self.gpus) or True)

    assert qualify.main(files) == 0
    assert seen == [gpus]


def test_a_baseline_of_other_hardware_fails(fleet):
    first = qualification(fleet)
    assert first.run()
    baseline = copy.deepcopy(first.result)
    baseline["subject"]["hardware"] = "sha256:other"
    found = qualification(fleet, baseline=baseline)

    assert not found.run()
    assert problems(found) == {"baseline": ["the baseline has another hardware"]}


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Arguments of a command that leaves the signal handlers alone."""
    monkeypatch.setattr(qualify, "handle", lambda handler: None)
    for name in ("fleet.yaml", "trial.json"):
        (tmp_path / name).write_text("{}")
    return [
        *("--fleet", str(tmp_path / "fleet.yaml")),
        *("--trial", str(tmp_path / "trial.json")),
        *("--out", str(tmp_path / "out")),
    ]


@pytest.mark.parametrize("passed", [True, False])
def test_the_command_writes_a_versioned_result(files, tmp_path, monkeypatch, passed):
    monkeypatch.setattr(qualify.Qualification, "run", lambda self: passed)

    assert qualify.main(files) == (0 if passed else 1)

    result = json.loads((tmp_path / "out/result.json").read_text())
    assert (result["schema"], result["schema_version"]) == ("narwhal.fleet-qualification", 1)
    assert result["passed"] is passed


@pytest.mark.parametrize(
    "document",
    [{}, {"schema": qualify.SCHEMA, "schema_version": 1, "passed": False}],
    ids=["other-document", "failed-result"],
)
def test_an_unusable_baseline_is_refused_before_the_deployment(files, tmp_path, document):
    write(tmp_path / "baseline.json", document)

    with pytest.raises(SystemExit, match="2"):
        qualify.main([*files, "--baseline", str(tmp_path / "baseline.json")])

    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("value", ["nan", "inf", "0.9"])
def test_a_ratio_that_holds_nothing_to_the_baseline_is_refused(files, value):
    with pytest.raises(SystemExit, match="2"):
        qualify.main([*files, "--max-ratio", value])


def test_a_fleet_with_its_own_monitoring_address_is_refused(files, tmp_path, capsys):
    monitoring = {"grafanaBindAddress": "0.0.0.0"}
    write(tmp_path / "fleet.yaml", {"spec": {"ssh": {"monitoring": monitoring}}})

    with pytest.raises(SystemExit, match="2"):
        qualify.main(files)

    assert "remove spec.ssh.monitoring.grafanaBindAddress" in capsys.readouterr().err


@pytest.fixture
def handlers() -> Iterator[None]:
    """Signal handlers of the test process, restored after the test."""
    before = {signum: signal.getsignal(signum) for signum in qualify.SIGNALS}
    for signum in qualify.SIGNALS:
        signal.signal(signum, signal.SIG_DFL)
    yield
    for signum, handler in before.items():
        signal.signal(signum, handler)


@pytest.mark.usefixtures("handlers")
@pytest.mark.parametrize("signum", qualify.SIGNALS)
def test_the_first_signal_interrupts_and_later_ones_are_held(signum):
    qualify.handle(qualify.interrupt)

    with pytest.raises(KeyboardInterrupt):
        signal.raise_signal(signum)

    for later in qualify.SIGNALS:
        signal.raise_signal(later)


@pytest.mark.usefixtures("handlers")
def test_a_signal_ignored_at_the_start_stays_ignored():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    qualify.handle(qualify.interrupt)

    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN


# Stands in for a command that its qualification interrupts once the command can clean up.
CHILD = """
import os, signal, time
def stop(signum, frame):
    print('{"cleaned": true}', flush=True)
    raise SystemExit(130)
signal.signal(signal.SIGTERM, stop)
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(4)
"""


@pytest.mark.usefixtures("handlers")
def test_an_interrupted_command_finishes_its_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(qualify, "COMMAND", [sys.executable, "-c", CHILD])
    narwhal = qualify.Narwhal(tmp_path / "fleet.yaml", tmp_path)
    qualify.handle(qualify.interrupt)

    with pytest.raises(KeyboardInterrupt):
        narwhal("run", ["deploy", "run"])

    assert json.loads((tmp_path / "run.json").read_text()) == {"cleaned": True}


@pytest.mark.usefixtures("handlers")
def test_a_signal_while_a_command_starts_still_stops_the_command(tmp_path, monkeypatch):
    started = []
    start = qualify.Narwhal.start

    def interrupted(self, *arguments):
        signal.raise_signal(signal.SIGINT)
        started.append(start(self, *arguments))
        return started[0]

    monkeypatch.setattr(qualify, "COMMAND", [sys.executable, "-c", "import time; time.sleep(4)"])
    monkeypatch.setattr(qualify.Narwhal, "start", interrupted)
    qualify.handle(qualify.interrupt)

    with pytest.raises(KeyboardInterrupt):
        qualify.Narwhal(tmp_path / "fleet.yaml", tmp_path)("run", ["deploy", "run"])

    assert started[0].returncode == -signal.SIGTERM
