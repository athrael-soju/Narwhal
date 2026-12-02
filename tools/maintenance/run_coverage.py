"""Measure unit-test coverage over the unit shards and write reports to a run directory."""

import argparse
import json
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

import coverage

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import run_unit, unit_weights

ROOT = Path(__file__).resolve().parents[2]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the unit shards under coverage and retain the combined reports."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="new artifact directory")
    parser.add_argument(
        "--jobs",
        type=int,
        default=run_unit.default_jobs(),
        help="shard processes to run at once (default: the CPU count, at most 4)",
    )
    args = parser.parse_args(argv)
    if args.out is None:
        parent = ROOT / "runs/coverage"
        parent.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    else:
        output = args.out.resolve()
        output.mkdir(parents=True, exist_ok=False)
    print(f"Coverage artifacts: {output}", flush=True)

    data_file = output / ".coverage"
    runner = [
        sys.executable,
        "-m",
        "coverage",
        "run",
        "--branch",
        "--parallel-mode",
        "--source=src/narwhal,tools",
        "--data-file",
        str(data_file),
        "-m",
        "unittest",
    ]
    started = time.monotonic()
    modules = run_unit.discover("tests", ROOT)
    shards = run_unit.plan(modules, args.jobs, unit_weights.WEIGHTS, unit_weights.DEFAULT_WEIGHT)
    logs = output / "unit"
    logs.mkdir()
    results = run_unit.run(shards, ROOT, logs, [], runner)
    ok = run_unit.check(shards, results, sum(count for _, count in modules), started)
    (output / "command.json").write_text(
        json.dumps(
            {
                "command": runner,
                "shards": [shard.modules for shard in shards],
                "returncodes": [code for code, _ in results],
                "elapsed_s": time.monotonic() - started,
            },
            indent=2,
        )
        + "\n"
    )
    if not ok:
        return 1

    measured = coverage.Coverage(data_file=str(data_file))
    measured.combine()
    measured.save()
    measured.json_report(outfile=str(output / "coverage.json"))
    measured.xml_report(outfile=str(output / "coverage.xml"))
    measured.html_report(directory=str(output / "html"))
    with (output / "summary.txt").open("w") as summary:
        measured.report(file=summary)
    measured.report(include=["*/src/narwhal/*"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
