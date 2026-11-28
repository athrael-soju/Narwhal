"""The test-run guard fails a test that leaves a process running, and stops that process."""

import subprocess
import sys
import tempfile
import time
import unittest
from multiprocessing import resource_tracker
from pathlib import Path
from unittest.mock import patch

from tests import process_guard

SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


def alive(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state not in {"Z", "X"}


@unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
class ProcessGuardTests(unittest.TestCase):
    def outcome(self, body):
        """Run `body` as a test of its own and return its result and the PIDs it recorded."""
        pids = []

        class Inner(unittest.TestCase):
            def runTest(self):
                body(pids)

        result = unittest.TestResult()
        with patch.object(process_guard, "GRACE_SECONDS", 0.5):
            Inner().run(result)
        return result, pids

    def test_a_test_that_leaves_its_child_running_fails_and_the_child_is_killed(self):
        result, pids = self.outcome(lambda pids: pids.append(subprocess.Popen(SLEEP).pid))
        self.assertEqual(len(result.failures), 1, result.failures)
        self.assertIn(f"{pids[0]}: {' '.join(SLEEP)}", result.failures[0][1])
        self.assertFalse(alive(pids[0]))

    def test_an_orphan_whose_parent_exited_is_found_by_the_run_mark(self):
        def body(pids):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "pid"
                script = (
                    "import subprocess, sys; "
                    f"p = subprocess.Popen({SLEEP!r}, start_new_session=True); "
                    f"open({str(path)!r}, 'w').write(str(p.pid))"
                )
                subprocess.run([sys.executable, "-c", script], check=True, timeout=30)
                pids.append(int(path.read_text()))

        result, pids = self.outcome(body)
        self.assertEqual(len(result.failures), 1, result.failures)
        self.assertIn(str(pids[0]), result.failures[0][1])
        deadline = time.monotonic() + 5
        while alive(pids[0]) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(alive(pids[0]))

    def test_the_multiprocessing_resource_tracker_is_left_to_the_run(self):
        tracker = resource_tracker.ResourceTracker()
        self.addCleanup(tracker._stop)

        def body(pids):
            tracker.ensure_running()
            pids.append(tracker._pid)

        with patch.object(resource_tracker, "_resource_tracker", tracker):
            result, pids = self.outcome(body)
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertTrue(alive(pids[0]))

    def test_a_test_that_stops_its_children_passes(self):
        def body(pids):
            child = subprocess.Popen(SLEEP)
            child.kill()
            child.wait(timeout=5)

        result, _ = self.outcome(body)
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)


if __name__ == "__main__":
    unittest.main()
