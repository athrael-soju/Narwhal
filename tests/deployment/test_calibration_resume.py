import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from narwhal.deployment.pipeline import target_stages

VALUES = SimpleNamespace(input_tokens="256,4096", samples=100, observation_timeout_s=20.0)


class CalibrationResumeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.stage = Path(folder.name) / "stages" / "calibrate"
        self.fleet = Path(folder.name) / "fleet.json"
        self.fleet.write_text('{"model": "m"}\n')

    def attempt(self, number, *, fleet=None, **artifact):
        host = self.stage / f"attempt-{number}" / "host"
        host.mkdir(parents=True)
        (host / "fleet.json").write_text(fleet or self.fleet.read_text())
        document = {
            "status": "incomplete",
            "input_tokens": [256, 4096],
            "samples_per_group": 100,
            **artifact,
        }
        (host / "first-token-calibration.json").write_text(json.dumps(document))
        return host.parent

    def base(self, attempt):
        context = SimpleNamespace(directory=self.stage / f"attempt-{attempt}", attempt=attempt)
        return target_stages.calibration_base(context, VALUES, self.fleet)

    def test_a_rerun_extends_the_latest_incomplete_calibration_of_the_same_fleet(self):
        self.attempt(1)
        latest = self.attempt(2)
        self.assertEqual(self.base(3), latest)
        args = target_stages.calibrate_args(VALUES, "f.json", "out.json", "base.json")
        self.assertEqual(args[-2:], ["--calibration-base", "base.json"])

    def test_a_first_attempt_measures_every_group(self):
        self.assertIsNone(self.base(1))
        self.assertNotIn("--calibration-base", target_stages.calibrate_args(VALUES, "f", "o"))

    def test_a_changed_fleet_or_setting_or_a_complete_artifact_starts_afresh(self):
        for changes in (
            {"fleet": '{"model": "other"}\n'},
            {"input_tokens": [256]},
            {"samples_per_group": 10},
            {"status": "complete"},
        ):
            with self.subTest(changes=changes):
                self.setUp()
                self.attempt(1, **changes)
                self.assertIsNone(self.base(2))

    def test_a_latest_attempt_without_an_artifact_is_skipped(self):
        earlier = self.attempt(1)
        (self.stage / "attempt-2" / "host").mkdir(parents=True)
        self.assertEqual(self.base(3), earlier)


if __name__ == "__main__":
    unittest.main()
