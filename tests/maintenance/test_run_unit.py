"""The parallel unit-suite runner: how it splits modules into shards, reads each shard's summary,
and fails a run whose shard fails or runs fewer tests than discovery found."""

import contextlib
import io
import tempfile
import textwrap
import unittest
from pathlib import Path

from tools.maintenance import run_unit

PASSING = """
import unittest

class Passing(unittest.TestCase):
    def test_one(self):
        pass

    def test_two(self):
        pass

    @unittest.skip("not here")
    def test_skipped(self):
        pass
"""

FAILING = """
import unittest

class Failing(unittest.TestCase):
    def test_wrong(self):
        self.assertEqual(1, 2, "the planted failure")
"""

# Its process ends in the middle of the run, as a crash would end it, without a summary.
ENDING = """
import os
import unittest

class Ending(unittest.TestCase):
    def test_first(self):
        pass

    def test_ends_the_process(self):
        os._exit(0)
"""


class PlanTests(unittest.TestCase):
    MODULES = (("a", 1), ("b", 2), ("c", 3), ("d", 4), ("e", 5))

    def test_each_module_runs_once_and_the_heaviest_get_shards_of_their_own(self):
        weights = {"a": 10.0, "b": 1.0, "c": 9.0, "d": 1.0}
        shards = run_unit.plan(list(self.MODULES), 3, weights, default=0.5)
        self.assertEqual(sorted(m for shard in shards for m in shard.modules), list("abcde"))
        self.assertEqual([shard.modules for shard in shards], [["a"], ["c"], ["b", "d", "e"]])
        self.assertEqual([shard.weight for shard in shards], [10.0, 9.0, 2.5])
        self.assertEqual([shard.heaviest for shard in shards], ["a", "c", "b"])
        self.assertEqual([shard.expected for shard in shards], [1, 3, 11])

    def test_an_unlisted_module_weighs_the_default_and_still_runs(self):
        shards = run_unit.plan(list(self.MODULES), 2, {"a": 3.0}, default=1.0)
        # Once the shards weigh the same, the next module goes to the first.
        self.assertEqual([shard.modules for shard in shards], [["a", "e"], ["b", "c", "d"]])
        self.assertEqual(sum(shard.expected for shard in shards), 15)

    def test_a_shard_keeps_discovery_order_and_jobs_beyond_the_modules_add_none(self):
        [single] = run_unit.plan(list(self.MODULES), 1, {"e": 5.0, "a": 1.0}, default=0.1)
        self.assertEqual(single.modules, list("abcde"))
        self.assertEqual(len(run_unit.plan(list(self.MODULES), 8, {}, default=1.0)), 5)

    def test_the_default_job_count_is_at_most_four(self):
        self.assertTrue(1 <= run_unit.default_jobs() <= run_unit.MAX_JOBS)


class SummaryTests(unittest.TestCase):
    def test_a_passing_and_a_failing_summary(self):
        passed = run_unit.summarize(
            "...s\n" + "-" * 70 + "\nRan 4 tests in 0.512s\n\nOK (skipped=1)\n"
        )
        self.assertEqual((passed.ran, passed.seconds, passed.ok), (4, 0.512, True))
        self.assertEqual(dict(passed.counts), {"skipped": 1})
        failed = run_unit.summarize("Ran 1 test in 0.001s\n\nFAILED (failures=2, errors=1)\n")
        self.assertEqual((failed.ran, failed.status), (1, "FAILED"))
        self.assertEqual(dict(failed.counts), {"failures": 2, "errors": 1})

    def test_output_without_a_summary_has_none(self):
        summary = run_unit.summarize("..OK\nTraceback (most recent call last):\n")
        self.assertIsNone(summary.ran)
        self.assertFalse(summary.ok)


class RunTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name)
        (self.top / "planted").mkdir()
        (self.top / "planted/__init__.py").write_text("")

    def plant(self, **modules):
        for name, text in modules.items():
            (self.top / "planted" / f"test_{name}.py").write_text(textwrap.dedent(text))

    def run_unit(self, jobs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run_unit.main(
                ["--jobs", str(jobs), "--start", "planted", "--top", str(self.top)]
            )
        return code, output.getvalue()

    def test_passing_shards_report_each_summary_and_the_combined_count(self):
        self.plant(first=PASSING, second=PASSING)
        code, output = self.run_unit(2)
        self.assertEqual(code, 0, output)
        self.assertIn("Running 6 tests from 2 modules in 2 processes", output)
        self.assertEqual(output.count(": 3 tests in"), 2, output)
        self.assertIn("Ran 6 tests in", output)
        self.assertTrue(output.endswith("\nOK (skipped=2)\n"), output)

    def test_one_failing_shard_fails_the_run_and_shows_its_failure(self):
        self.plant(first=PASSING, wrong=FAILING)
        code, output = self.run_unit(2)
        self.assertEqual(code, 1, output)
        self.assertIn("FAILED (failures=1): planted.test_wrong", output)
        self.assertIn("the planted failure", output)
        self.assertTrue(output.endswith("\nFAILED (failures=1, skipped=1)\n"), output)

    def test_a_shard_that_ends_without_its_tests_fails_the_count(self):
        self.plant(first=PASSING, ending=ENDING)
        code, output = self.run_unit(1)
        self.assertEqual(code, 1, output)
        self.assertIn("its process ended without a test summary", output)
        self.assertIn("The shards ran 0 tests; discovery found 5.", output)
        self.assertTrue(output.endswith("\nFAILED\n"), output)


class WeighTests(unittest.TestCase):
    def test_weights_sum_each_modules_durations_and_drop_the_quick_ones(self):
        output = (
            "1.500s     test_a (tests.x.test_slow.Case.test_a)\n"
            "0.700s     test_b (tests.x.test_slow.Other.test_b)\n"
            "0.300s     test_c (tests.x.test_quick.Case.test_c)\n"
        )
        weights = run_unit.weigh([output])
        self.assertEqual(weights, {"tests.x.test_slow": 2.2})
        with tempfile.TemporaryDirectory() as folder:
            table = Path(folder) / "unit_weights.py"
            table.write_text(run_unit.WEIGHTS_FILE.read_text())
            run_unit.write_weights(table, weights)
            written: dict = {}
            exec(table.read_text(), written)
        self.assertEqual(written["WEIGHTS"], weights)
        self.assertEqual(written["DEFAULT_WEIGHT"], run_unit.unit_weights.DEFAULT_WEIGHT)
