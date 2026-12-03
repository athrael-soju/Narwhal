"""Fixtures for the pipeline tests: a four-stage graph, a fake fleet and runners."""

from __future__ import annotations

import io
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from narwhal.deployment.pipeline import progress, run_record
from narwhal.deployment.pipeline.graph import (
    INPUT,
    LIVE,
    PRODUCT,
    Fact,
    Gate,
    Rerun,
    Scope,
    Stage,
    StageGraph,
)
from narwhal.deployment.pipeline.run_record import key
from narwhal.deployment.pipeline.runner.context import StageContext
from narwhal.deployment.pipeline.runner.contract import Input, Outcome, StaticTopology
from narwhal.deployment.pipeline.runner.runner import Runner

HOSTS = ("h1", "h2")

SCOPES = (
    Scope("W", "workstation", "Once per run", single=True),
    Scope("H", "host", "Once for each host"),
)

FETCH_PLAN = Gate(1, "Fetch plan")
SERVE = Gate(2, "Serve")
REPORT = Gate(3, "Report")

STAGES = (
    Stage("fetch", "W", "Fetching", "fetch.md#fetching", produces=("plan",), gate=FETCH_PLAN),
    Stage(
        "start",
        "H",
        "Starting",
        "serve.md#starting",
        ("fetch",),
        ("process", "layout"),
        concurrent=True,
        gate=SERVE,
    ),
    Stage("check", "H", "Checking", "serve.md#checking", ("start",), gate=SERVE),
    Stage(
        "report",
        "W",
        "Reporting",
        "report.md#reporting",
        ("check",),
        reusable=True,
        gate=REPORT,
    ),
)

FACTS = (
    Fact("config", INPUT, "W", "Config", "the config digest", (Rerun("fetch"),)),
    Fact("tuning", INPUT, "W", "Tuning", "the tuning digest", (Rerun("report"),)),
    Fact("plan", PRODUCT, "W", "Plan", "the plan", (Rerun("start"),)),
    Fact(
        "process",
        LIVE,
        "H",
        "Process restarted",
        "the process identity",
        (Rerun("check"), Rerun("report")),
    ),
    Fact("layout", PRODUCT, "H", "Layout", "the cache layout", (Rerun("start", every=True),)),
)

GRAPH = StageGraph(SCOPES, (), STAGES, FACTS)


class Fleet:
    """Fake fleet whose stage actions record their calls and write one file each."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.plan = "v1"
        self.generation = 1
        self.processes: dict[str, Any] = {}
        self.layouts: dict[str, str] = {}
        self.failures: dict[str, BaseException] = {}
        self.hooks: dict[str, Callable[[StageContext], None]] = {}

    def actions(self) -> dict[str, Callable[[StageContext], Outcome]]:
        """The same recording action for every stage of the graph."""
        return dict.fromkeys(GRAPH.stages, self.act)

    def act(self, context: StageContext) -> Outcome:
        """Record the call, then fail or return the products of the stage."""
        name = key(context.stage, context.instance)
        self.calls.append(name)
        if hook := self.hooks.get(name):
            hook(context)
        if failure := self.failures.get(name):
            raise failure
        (context.directory / f"{context.stage}.txt").write_text(f"{name} {self.plan}")
        if context.stage == "fetch":
            return Outcome({"plan": self.plan})
        if context.stage == "start":
            identity = {"host": context.instance, "generation": self.generation}
            self.processes[context.instance] = identity
            layout = self.layouts.get(context.instance, "L1")
            products = {"process": identity, "layout": layout}
            return Outcome(products, ({"name": "server", **identity},))
        return Outcome()

    def probe(self, instance: str, recorded: Any) -> Any:
        """Process identity that the fleet now holds for a host."""
        found = self.processes.get(instance)
        if isinstance(found, BaseException):
            raise found
        return found


MEMORY = Path("/dev/shm")


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Temporary directory, in shared memory when the host has it."""
    if not MEMORY.is_dir():
        yield tmp_path_factory.mktemp("run")
        return
    with tempfile.TemporaryDirectory(dir=MEMORY) as directory:
        yield Path(directory)


@pytest.fixture
def fleet() -> Fleet:
    """Fake fleet with no calls yet."""
    return Fleet()


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    """Path of a run directory that does not exist yet."""
    return tmp_path / "run"


@pytest.fixture
def inputs() -> dict[str, Input]:
    """Inputs for the two input facts of the graph."""
    return {"config": Input.value({"model": "m"}, "fleet.yaml"), "tuning": Input.value(1, "flag")}


@pytest.fixture
def make_runner(fleet: Fleet, run_dir: Path) -> Callable[..., Runner]:
    """Factory of runners over the test graph and the fake fleet."""

    def make(**options: Any) -> Runner:
        settings: dict[str, Any] = {
            "target": "ssh",
            "revision": "rev-1",
            "actions": fleet.actions(),
            "topology": StaticTopology({"H": HOSTS}),
            "probes": {"process": fleet.probe},
        }
        settings.update(options)
        directory = settings.pop("directory", run_dir)
        return Runner(GRAPH, directory, **settings)

    return make


@pytest.fixture
def edit_record(run_dir: Path) -> Callable[[Callable[[dict[str, Any]], None]], None]:
    """Function that applies a change to the run record on disk."""

    def edit(change: Callable[[dict[str, Any]], None]) -> None:
        record = run_record.read(run_dir)
        change(record)
        run_record.write(run_dir, record)

    return edit


@pytest.fixture(scope="session")
def rich_loaded() -> None:
    """Rich rendering code loaded once for the session."""
    console = Console(file=io.StringIO(), width=120, color_system=None)
    view = progress.View(console, refresh_per_second=0, heading=progress.Heading(), animated=True)
    view.begin(list(GRAPH.stages.values()), {"stages": {}}, {})
    console.print(view.frame())
    with progress.working(console, "loading"):
        pass
