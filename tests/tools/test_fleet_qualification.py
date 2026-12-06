"""Tests for the fleet qualification command."""

from __future__ import annotations

import copy
import json
import signal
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
NO_RUN = {"data": {}, "errors": [{"message": "runs/x holds no run record; run narwhal deploy run"}]}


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
        self.trial_age = 0.0
        member = {"state": "active", "accepts_new": True}
        self.answers: dict[str, tuple[int, dict[str, Any]]] = {
            "before": (2, NO_RUN),
            "status": (
                0,
                {
                    "data": {
                        "run": str(run),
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
        self.alerts = [{"state": "firing", "labels": {"alertname": "NarwhalWatchdog"}}]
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
            "trial": {"directory": "trial", "started_at": time.time() - self.trial_age},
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
            expressions = [query["expr"] for query in body["queries"]]
            self.expressions += expressions
            frame = {"data": {"values": [[1], [None if expressions == ["empty"] else 1]]}}
            error = {"error": "bad query"} if expressions == ["broken"] else {}
            return {"results": {"A": {"frames": [frame], **error}}}
        return {
            "api/v1/targets": {"data": {"activeTargets": self.targets}},
            "api/v1/rules": {"data": {"groups": [{"rules": self.rules}]}},
            "api/v1/alerts": {"data": {"alerts": self.alerts}},
            "api/datasources": self.sources,
            "api/dashboards/uid/narwhal-router": {
                "dashboard": {
                    "panels": self.panels,
                    "templating": {"list": [{"type": "query", "name": "fleet"}]},
                }
            },
        }[path]


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    """Fake of a healthy fleet that is not deployed yet."""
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

    assert fleet.calls == ["before", "plan", "run", "status", "fleet", "down"]
    assert found.result["subject"]["backend"] == "vllm"
    assert found.result["rates"][0]["ttft_s"]["p50"] == 0.4


@pytest.mark.parametrize(
    ("before", "problem"),
    [
        ((0, {"data": {"live": live("holds")}}), "already runs"),
        ((3, {"data": {"live": live("unknown")}}), "already runs"),
        ((1, {"errors": [{"message": "no route to host"}]}), "no route to host"),
    ],
    ids=["running", "unknown", "no-status"],
)
def test_a_fleet_that_may_run_is_left_alone(fleet, before, problem):
    fleet.answers["before"] = before
    found = qualification(fleet)

    assert not found.run()

    assert fleet.calls == ["before"]
    assert problem in " ".join(problems(found)["not-running"])


def test_a_stopped_fleet_is_deployed_again(fleet):
    fleet.answers["before"] = (3, {"data": {"live": live("gone")}})

    assert qualification(fleet).run()


def test_a_refused_plan_starts_and_stops_nothing(fleet):
    fleet.answers["plan"] = (2, {"errors": [{"message": "unknown setting"}]})
    found = qualification(fleet)

    assert not found.run()

    assert fleet.calls == ["before", "plan"]
    assert problems(found) == {"plan": ["exit status 2", "unknown setting"]}


def test_a_failed_deployment_is_stopped_without_further_checks(fleet):
    fleet.answers["run"] = (1, {"errors": [{"message": "engine-start failed"}]})
    found = qualification(fleet)

    assert not found.run()

    assert fleet.calls == ["before", "plan", "run", "down"]
    assert problems(found) == {"run": ["exit status 1", "engine-start failed"]}


def test_an_interrupted_deployment_is_stopped(fleet):
    fleet.interrupt = "run"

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
        (lambda fleet: fleet.alerts.clear(), "NarwhalWatchdog does not fire"),
        (
            lambda fleet: fleet.alerts.append(
                {"state": "firing", "labels": {"alertname": "NarwhalHostDown"}}
            ),
            "alert NarwhalHostDown fires",
        ),
        (lambda fleet: fleet.sources.clear(), "Grafana has no Prometheus data source"),
        (lambda fleet: fleet.panels.clear(), "dashboard narwhal-router has no panel with a query"),
        (
            lambda fleet: fleet.panels.append({"title": "Latency", "targets": [{"expr": "empty"}]}),
            "panel Latency has no data",
        ),
        (
            lambda fleet: fleet.panels.append(
                {"title": "Latency", "targets": [{"expr": "broken"}]}
            ),
            "panel Latency: bad query",
        ),
    ],
    ids=["missing", "rule", "watchdog", "alert", "source", "dashboard", "empty", "query"],
)
def test_a_monitoring_problem_fails_the_qualification(fleet, change, problem):
    change(fleet)
    found = qualification(fleet)

    assert not found.run()
    assert problems(found) == {"monitoring": [problem]}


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
        ("fleet", lambda data: data["membership"]["engines"].pop(), "1 engines in the membership"),
        (
            "fleet",
            lambda data: data["membership"]["engines"][0].update(accepts_new=False),
            "engine n1 takes no requests",
        ),
        ("fleet", lambda data: data["routers"][0].update(ready=False), "no router is ready"),
        ("fleet", lambda data: data["routers"].append({}), "router 2 did not answer"),
    ],
    ids=["live", "stage", "unrecorded", "membership", "refusing", "not-ready", "unanswered"],
)
def test_a_status_problem_fails_the_qualification(fleet, name, change, problem):
    change(fleet.answers[name][1]["data"])
    found = qualification(fleet)

    assert not found.run()
    assert list(problems(found)) == [name]
    assert problem in problems(found)[name][0]


def test_a_trial_result_of_an_earlier_deployment_fails(fleet):
    fleet.trial_age = 60
    found = qualification(fleet)

    assert not found.run()
    assert problems(found) == {"trial": ["the trial result is from an earlier deployment"]}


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
    """Arguments of a command whose signal handler is restored after the test."""
    monkeypatch.setattr(signal, "signal", lambda *_: None)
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
