"""Run a fleet with `narwhal deploy --target local` and check that it serves a request."""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

DESCRIPTION = (
    "Run the local end-to-end check. make local-e2e runs this command. It writes a fleet file "
    "for the default llama.cpp template on CPUs, runs every stage, reads the fleet's status, "
    "sends one request through the router and removes the fleet. Print one JSON line for each "
    "step and stop at the first step that fails. The fleet is removed whether the check passes "
    "or fails."
)

TARGET = ("--target", "local")
INIT = ("deploy", "init", *TARGET, "--accelerator", "none")
PLAN = ("deploy", "plan", *TARGET)
RUN = ("deploy", "run", *TARGET)
STATUS = ("deploy", "status", *TARGET, "--format", "json")
ASK = ("dev", "ask", "--format", "json", "Name one colour.")
DOWN = ("deploy", "down", *TARGET, "--delete")
HOLDS = ("holds", "restarted and checked")
STEP_SECONDS = 240

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]


class Failure(RuntimeError):
    """A step of the check that failed."""


def narwhal(arguments: Sequence[str], directory: Path) -> subprocess.CompletedProcess[str]:
    """Run a narwhal command of this interpreter's environment in a directory."""
    command = [
        sys.executable,
        "-c",
        "from narwhal.command import main; raise SystemExit(main())",
        *arguments,
    ]
    try:
        return subprocess.run(
            command,
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
            timeout=STEP_SECONDS,
        )
    except subprocess.TimeoutExpired as expired:
        output = f"no result within {STEP_SECONDS} seconds"
        return subprocess.CompletedProcess(expired.cmd, 124, "", output)


def step(run: Runner, directory: Path, name: str, arguments: Sequence[str]) -> str:
    """Run one command, report it, and return its standard output."""
    started = time.monotonic()
    result = run(arguments, directory)
    seconds = round(time.monotonic() - started, 1)
    passed = result.returncode == 0
    report: dict[str, Any] = {"step": name, "passed": passed, "seconds": seconds}
    if not passed:
        report["exit_status"] = result.returncode
        report["output"] = (result.stderr or result.stdout)[-2000:]
    print(json.dumps(report), flush=True)
    if not passed:
        raise Failure(f"{name} exited {result.returncode}")
    return result.stdout


def status_problems(document: dict[str, Any]) -> list[str]:
    """Problems that a status result reports, with each live check that does not hold."""
    data = document.get("data") or {}
    problems = [str(problem) for problem in data.get("problems") or []]
    problems += [
        f"{check.get('key')}: {check.get('state')}"
        for check in data.get("live") or []
        if check.get("state") not in HOLDS
    ]
    if not data.get("live"):
        problems.append("status reports no live check")
    return problems


def ask_problems(document: dict[str, Any]) -> list[str]:
    """Problems of an ask result: no output tokens, or no prefill or decode engine named."""
    data = document.get("data") or {}
    problems = []
    if not isinstance(data.get("output_tokens"), int) or data["output_tokens"] < 1:
        problems.append("the reply holds no output token")
    engines = data.get("engines") or {}
    problems += [
        f"no {role} engine served the request"
        for role in ("prefill", "decode")
        if not engines.get(role)
    ]
    return problems


def checked(name: str, output: str, problems: Callable[[dict[str, Any]], list[str]]) -> None:
    """Fail when the JSON result of a step has problems."""
    try:
        document = json.loads(output)
    except ValueError:
        document = None
    if isinstance(document, dict):
        found = problems(document)
    else:
        found = ["the command printed no JSON result"]
    if found:
        print(json.dumps({"step": name, "passed": False, "problems": found}), flush=True)
        raise Failure(f"{name}: {'; '.join(found)}")


def check(directory: Path, run: Runner = narwhal) -> int:
    """Run the check in a directory and return its exit status."""
    started = time.monotonic()
    failure = None
    try:
        step(run, directory, "init", INIT)
        step(run, directory, "plan", PLAN)
        step(run, directory, "run", RUN)
        checked("status", step(run, directory, "status", STATUS), status_problems)
        checked("request", step(run, directory, "request", ASK), ask_problems)
    except Failure as error:
        failure = str(error)
    finally:
        # Runs on an interrupt too: the engines outlive this process and hold the fleet's ports.
        try:
            step(run, directory, "down", DOWN)
        except Failure as error:
            failure = failure or str(error)
    summary: dict[str, Any] = {
        "passed": failure is None,
        "elapsed_s": round(time.monotonic() - started, 1),
    }
    if failure is not None:
        summary["error"] = failure
    print(json.dumps(summary), flush=True)
    return 0 if failure is None else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the local end-to-end check from the command line."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--work",
        type=Path,
        help="directory to run the fleet in, kept afterwards (default: a temporary directory)",
    )
    args = parser.parse_args(argv)
    # A CI runner ends a job with SIGTERM; the check then removes the fleet as on an interrupt.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if args.work is not None:
        args.work.mkdir(parents=True, exist_ok=True)
        return check(args.work)
    with tempfile.TemporaryDirectory(prefix="narwhal-local-e2e-") as directory:
        return check(Path(directory))


if __name__ == "__main__":
    raise SystemExit(main())
