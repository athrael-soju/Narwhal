from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

from narwhal.deployment.pipeline import stages
from narwhal.deployment.pipeline.graph import INPUT, Fact, Rerun, Scope, Stage, StageGraph
from narwhal.deployment.pipeline.runner.context import StageContext
from narwhal.deployment.pipeline.runner.contract import Input, Outcome, StaticTopology
from narwhal.deployment.pipeline.runner.runner import Runner

GRAPH = StageGraph(
    scopes=(Scope("W", "run", "Once per run", single=True), Scope("E", "engine", "Each engine")),
    relations=(),
    stages=(
        Stage("first", "W", "First", "first.md#first"),
        Stage("second", "E", "Second", "second.md#second", ("first",)),
        Stage("third", "W", "Third", "third.md#third", ("second",)),
    ),
    facts=(Fact("setting", INPUT, "W", "Setting", "The setting", (Rerun("second"),)),),
)
TOPOLOGY = StaticTopology({"E": ("engine-1", "engine-2")})
INPUTS = {"setting": Input.value(1, "test")}


def write(context: StageContext) -> Outcome:
    (context.directory / "out.json").write_text(json.dumps({"instance": context.instance}))
    return Outcome()


def runner(directory: Path, **actions) -> Runner:
    return Runner(
        GRAPH,
        directory,
        target="dev",
        revision="test",
        actions={"first": write, "second": write, "third": write, **actions},
        topology=TOPOLOGY,
        probes={},
    )


def hold(directory: Path) -> None:

    def second(context: StageContext) -> Outcome:
        (directory.parent / "held").touch()
        time.sleep(60)
        return Outcome()

    runner(directory, second=second).run(INPUTS)


def crash(directory: Path) -> None:

    def second(context: StageContext) -> Outcome:
        def kill() -> None:
            # Die once the first evidence also names the helper, not only the stage worker.
            while True:
                for evidence in context.directory.glob("*.stage.json"):
                    if len(json.loads(evidence.read_text()).get("processes", {})) >= 2:
                        os.kill(os.getpid(), signal.SIGKILL)
                time.sleep(0.02)

        threading.Thread(target=kill, daemon=True).start()
        stages.run(["sleep", "60"], stage="helper", log=context.directory / "helper.log")
        return Outcome()

    runner(directory, second=second).run(INPUTS)


def ran(result) -> set[str]:
    """Return the keys of the stages a run result ran."""
    return {decision.key for decision in result.decisions if decision.ran}


if __name__ == "__main__":
    {"hold": hold, "crash": crash}[sys.argv[1]](Path(sys.argv[2]))
