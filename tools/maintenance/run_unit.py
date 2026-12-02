"""Run the unit suite in parallel processes, each a shard of the test modules.

unittest discovery lists the modules and counts their tests. The modules are split into
shards of about equal weight, by the seconds `unit_weights.py` records for each. Each shard
runs in its own `python -m unittest` process. The run fails when a shard fails. It also
fails when the shards ran fewer tests than discovery counted, as when a shard's process dies
part way.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import unit_weights

ROOT = Path(__file__).resolve().parents[2]
WEIGHTS_FILE = Path(unit_weights.__file__)
MAX_JOBS = 4
UNITTEST = (sys.executable, "-m", "unittest")
WEIGH_FLOOR_S = 1.0

# Lists each discovered module and its test count as JSON, in discovery order. A module that
# does not import counts its one failed test, so its shard reports the import error.
DISCOVER = """
import json, sys, unittest
from unittest import loader

def tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from tests(item)
        else:
            yield item

counts = {}
start, top = sys.argv[1:3]
for test in tests(unittest.TestLoader().discover(start, top_level_dir=top)):
    if isinstance(test, loader._FailedTest):
        module = test._testMethodName
    else:
        module = type(test).__module__
    counts[module] = counts.get(module, 0) + 1
print(json.dumps(list(counts.items())))
"""

RAN = re.compile(r"^Ran (\d+) tests? in ([0-9.]+)s$")
STATUS = re.compile(r"^(OK|FAILED)(?: \((.*)\))?$")
ORDER = ("failures", "errors", "skipped", "expected failures", "unexpected successes")
DURATION = re.compile(r"^([0-9.]+)s\s+\S+ \(([\w.]+)\.\w+\.\w+\)")


@dataclass
class Shard:
    modules: list[str]
    heaviest: str = ""
    weight: float = 0.0
    expected: int = 0


@dataclass
class Summary:
    """What one `unittest` process reported at its end."""

    ran: int | None = None
    seconds: float = 0.0
    status: str | None = None
    counts: Counter[str] = field(default_factory=Counter)

    @property
    def ok(self) -> bool:
        return self.status == "OK"


def plural(count: int, word: str = "test", words: str = "") -> str:
    return f"{count} {word if count == 1 else words or word + 's'}"


def default_jobs() -> int:
    try:
        cpus = len(os.sched_getaffinity(0))
    except AttributeError:
        cpus = os.cpu_count() or 1
    return max(1, min(cpus, MAX_JOBS))


def discover(start: str, top: Path) -> list[tuple[str, int]]:
    """Each test module that discovery finds under `start`, with its test count."""
    found = subprocess.run(
        [sys.executable, "-c", DISCOVER, start, "."],
        cwd=top,
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode:
        raise SystemExit(f"test discovery failed:\n{found.stdout}{found.stderr}")
    return [(module, count) for module, count in json.loads(found.stdout)]


def plan(
    modules: list[tuple[str, int]],
    jobs: int,
    weights: dict[str, float],
    default: float,
) -> list[Shard]:
    """Split `modules` into at most `jobs` shards, heaviest module first."""
    order = {module: index for index, (module, _) in enumerate(modules)}
    counts = dict(modules)
    shards = [Shard([]) for _ in range(max(1, min(jobs, len(modules))))]
    for module in sorted(order, key=lambda m: (-weights.get(m, default), order[m])):
        lightest = min(shards, key=lambda shard: shard.weight)
        lightest.modules.append(module)
        lightest.heaviest = lightest.heaviest or module
        lightest.weight += weights.get(module, default)
        lightest.expected += counts[module]
    for shard in shards:
        shard.modules.sort(key=order.__getitem__)
    return [shard for shard in shards if shard.modules]


def summarize(output: str) -> Summary:
    """Return the test count, time and outcome at the end of a `unittest` run's output."""
    summary = Summary()
    for line in output.splitlines():
        if ran := RAN.match(line):
            summary.ran, summary.seconds = int(ran[1]), float(ran[2])
        elif summary.ran is not None and (status := STATUS.match(line)):
            summary.status = status[1]
            for part in (status[2] or "").split(","):
                if "=" in part:
                    name, value = part.split("=", 1)
                    summary.counts[name.strip()] += int(value)
    return summary


def status_line(ok: bool, counts: Counter[str]) -> str:
    """Return unittest's last line, with its counts in unittest's order."""
    known = [name for name in ORDER if counts[name]]
    names = known + sorted(name for name in counts if name not in ORDER and counts[name])
    detail = ", ".join(f"{name}={counts[name]}" for name in names)
    return ("OK" if ok else "FAILED") + (f" ({detail})" if detail else "")


def failures(output: str) -> str:
    """Return the failure and error reports of a run, or its last lines when it has none."""
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("=" * 70)), None)
    if start is None:
        return "\n".join(lines[-80:])
    end = next((i for i in range(len(lines) - 1, start, -1) if RAN.match(lines[i])), len(lines))
    if end < len(lines) and lines[end - 1].startswith("-" * 70):
        end -= 1
    return "\n".join(lines[start:end]).rstrip()


def weigh(outputs: list[str]) -> dict[str, float]:
    """Each module's seconds, summed from the `--durations 0` lines of `outputs`."""
    seconds: dict[str, float] = {}
    for output in outputs:
        for line in output.splitlines():
            if found := DURATION.match(line):
                seconds[found[2]] = seconds.get(found[2], 0.0) + float(found[1])
    return {module: round(value, 1) for module, value in seconds.items() if value >= WEIGH_FLOOR_S}


def write_weights(path: Path, weights: dict[str, float]) -> None:
    text = path.read_text()
    head = text[: text.index("WEIGHTS = {")]
    rows = sorted(weights.items(), key=lambda row: (-row[1], row[0]))
    path.write_text(head + "WEIGHTS = {\n" + "".join(f'    "{m}": {s},\n' for m, s in rows) + "}\n")


def run(
    shards: list[Shard], top: Path, logs: Path, extra: list[str], runner: Sequence[str] = UNITTEST
) -> list[tuple[int, str]]:
    """Run each shard in its own `runner` process and return each one's exit status and output."""
    processes = []
    try:
        for index, shard in enumerate(shards):
            log = (logs / f"shard-{index + 1}.log").open("w")
            processes.append(
                (
                    subprocess.Popen(
                        [*runner, *extra, *shard.modules],
                        cwd=top,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    ),
                    log,
                )
            )
        for process, _ in processes:
            process.wait()
    finally:
        for process, log in processes:
            if process.poll() is None:
                process.terminate()
                process.wait()
            log.close()
    return [
        (process.returncode, (logs / f"shard-{index + 1}.log").read_text(errors="replace"))
        for index, (process, _) in enumerate(processes)
    ]


def check(
    shards: list[Shard], results: list[tuple[int, str]], expected: int, started: float
) -> bool:
    """Print each shard's outcome and the run's totals, and return whether every shard passed."""
    ok = True
    total: Counter[str] = Counter()
    ran = 0
    for index, (shard, (code, output)) in enumerate(zip(shards, results, strict=True)):
        summary = summarize(output)
        ran += summary.ran or 0
        total.update(summary.counts)
        problems = []
        if summary.ran is None or summary.status is None:
            problems.append("its process ended without a test summary")
        elif summary.ran < shard.expected:
            problems.append(f"it ran {summary.ran} of the {shard.expected} tests discovery found")
        if code and summary.ok:
            problems.append(f"its process exited {code} after its tests passed")
        shard_ok = summary.ok and not problems
        ok = ok and shard_ok
        first = shard.heaviest + (
            f" and {plural(len(shard.modules) - 1, 'more module')}"
            if len(shard.modules) > 1
            else ""
        )
        print(
            f"shard {index + 1}/{len(shards)}: {plural(summary.ran or 0)} in "
            f"{summary.seconds:.1f}s, {status_line(shard_ok, summary.counts)}: {first}"
        )
        for problem in problems:
            print(f"  shard {index + 1} failed: {problem}")
        if not shard_ok:
            print(failures(output))
    if ran < expected:
        ok = False
        print(f"The shards ran {ran} tests; discovery found {expected}.")
    print("-" * 70)
    print(f"Ran {plural(ran)} in {time.monotonic() - started:.3f}s")
    print()
    print(status_line(ok, total))
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--jobs",
        type=int,
        default=default_jobs(),
        help="processes to run at once (default: the CPU count, at most 4)",
    )
    parser.add_argument("--start", default="tests", help="directory to discover tests in")
    parser.add_argument("--top", type=Path, default=ROOT, help="top-level directory of the tests")
    parser.add_argument(
        "--weigh",
        action="store_true",
        help=f"also time each test and rewrite {WEIGHTS_FILE.name}. Use --jobs 1 for "
        "the seconds of one process",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")

    started = time.monotonic()
    modules = discover(args.start, args.top)
    shards = plan(modules, args.jobs, unit_weights.WEIGHTS, unit_weights.DEFAULT_WEIGHT)
    expected = sum(count for _, count in modules)
    print(
        f"Running {plural(expected)} from {plural(len(modules), 'module')} in "
        f"{plural(len(shards), 'process', 'processes')}",
        flush=True,
    )
    with tempfile.TemporaryDirectory(prefix="narwhal-unit-") as logs:
        try:
            results = run(shards, args.top, Path(logs), ["--durations", "0"] if args.weigh else [])
        except KeyboardInterrupt:
            print("Interrupted; the shards were stopped.")
            return 130

    ok = check(shards, results, expected, started)
    if args.weigh:
        write_weights(WEIGHTS_FILE, weigh([output for _, output in results]))
        print(f"Wrote {WEIGHTS_FILE}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
