import asyncio
import io
import json
import random
import re
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.backends import EngineBackend
from narwhal.config import EngineSpec, FleetConfig
from narwhal.config.model import SharedDeviceAllocation
from narwhal.diagnostics.check import cli as check_cli
from narwhal.engines.client import FIRST_OUTPUT_DETAIL, EngineError
from narwhal.engines.stream import parse_event
from narwhal.engines.validation import validation_pairs
from narwhal.observability.tools import ToolActivity
from narwhal.profiling import calibration
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.probe import calibrate
from narwhal.profiling.probe.fleet import device_key
from narwhal.types import Role
from tests.fixtures import ROOT, DescriptorHandoffs, calibration_document
from tests.wire import FakeRendezvous, engine_clients

TOKEN = 'data: {"choices":[{"text":"x","token_ids":[1]}]}'


def engines(count, shared=()):
    """Return unpinned engines. The engines named in `shared` use one device."""
    allocation = SharedDeviceAllocation("g0", "GPU-0", 0.5, 0.4)
    return [
        EngineSpec(
            f"n{index}",
            f"http://n{index}.invalid",
            shared_device=allocation if f"n{index}" in shared else None,
        )
        for index in range(count)
    ]


class RecordingClient(DescriptorHandoffs):
    def __init__(
        self,
        delay=lambda leg, src, dst: 0.001,
        fail=lambda src, dst: None,
        fail_prefill=lambda src: None,
    ):
        self.delay = delay
        self.fail = fail
        self.fail_prefill = fail_prefill
        self.slots = {}
        self.flight = {"prefill": Counter(), "decode": Counter()}
        self.calls = []
        self.violations = []

    def __call__(self, **kwargs):
        return self

    def _enter(self, leg, src, dst, target):
        slot = self.slots[src if leg == "prefill" else dst]
        self.flight[leg][slot] += 1
        prefills = self.flight["prefill"].total()
        decodes = self.flight["decode"].total()
        self.calls.append((leg, src, dst, target, prefills, decodes))
        if self.flight[leg][slot] > 1:
            self.violations.append(f"{slot} runs two {leg} calls")
        if prefills and decodes:
            self.violations.append("prefill and decode overlap")
        return slot

    async def prefill(self, url, endpoint, body, headers):
        slot = self._enter("prefill", url, None, int(body["prompt"]))
        try:
            await asyncio.sleep(self.delay("prefill", url, None))
            if (error := self.fail_prefill(url)) is not None:
                raise error
        finally:
            self.flight["prefill"][slot] -= 1
        return SimpleNamespace(url=url)

    async def decode(
        self, url, endpoint, body, headers, handoff, first_token_timeout_s=None, rendezvous=None
    ):
        slot = self._enter("decode", handoff.url, url, int(body["prompt"]))
        try:
            await asyncio.sleep(self.delay("decode", handoff.url, url))
            if (error := self.fail(handoff.url, url)) is not None:
                raise error
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]
        finally:
            self.flight["decode"][slot] -= 1

    async def aclose(self):
        pass


class CalibrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
        self.cfg.engines = [self.cfg.engines[0], self.cfg.engines[3]]
        self.cfg.first_token_timeout_s = 0.01

    def test_candidate_uses_maximum_and_nearest_rank_p99(self):
        p99, maximum, candidate = calibration.candidate_deadline([1.0] * 98 + [5.0] * 2)
        self.assertEqual((p99, maximum, candidate), (5.0, 5.0, 6.5))

    def _complete_document(self):
        return calibration_document(
            self.cfg,
            {spec.iid: "old" for spec in self.cfg.engines},
            {spec.iid: 100.0 for spec in self.cfg.engines},
            seconds=3.75,
        )

    def _four_engines(self):
        fleet = FleetConfig.load(ROOT / "tests/data/fleet.json")
        self.cfg.engines = [spec for spec in fleet.engines if spec.iid in {"e0", "e1", "e3", "e4"}]

    def _round_numbers(self):
        pairs = validation_pairs(self.cfg.engines, mesh=True)
        slots = {spec.iid: device_key(spec) for spec in self.cfg.engines}
        rounds = calibrate.calibration_rounds(pairs, slots)
        return {pair: number for number, members in enumerate(rounds, 1) for pair in members}

    def _canonical(self, input_tokens, samples):
        pairs = validation_pairs(self.cfg.engines, mesh=True)
        return [
            (src, dst, target)
            for source in sorted({src for src, _ in pairs})
            for target in input_tokens
            for src, dst in pairs
            if src == source
        ], [
            (src, dst, target, attempt)
            for source in sorted({src for src, _ in pairs})
            for target in input_tokens
            for src, dst in pairs
            if src == source
            for attempt in range(1, samples + 1)
        ]

    def test_validation_requires_deadline_above_measured_candidate(self):
        document = self._complete_document()
        self.assertIn("is not above", " ".join(calibration.evidence_problems(self.cfg, document)))
        self.cfg.first_token_timeout_s = 5.1
        self.assertEqual(calibration.evidence_problems(self.cfg, document), [])

    def test_validation_names_the_timeout_fix(self):
        problems = calibration.evidence_problems(self.cfg, self._complete_document())
        self.assertEqual(
            problems,
            [
                "engine.first_token_timeout_s 0.01s is not above measured calibration candidate "
                "5s; raise engine.first_token_timeout_s"
            ],
        )

    def test_validation_accepts_engines_and_pairs_the_fleet_no_longer_uses(self):
        self._four_engines()
        self.cfg.first_token_timeout_s = 5.1
        document = self._complete_document()
        specs = {spec.iid: spec for spec in self.cfg.engines}
        fleets = {
            "engine removed": [specs["e0"], specs["e1"], specs["e3"]],
            "prefill pin": [replace(specs["e0"], pin=True), specs["e1"], specs["e3"], specs["e4"]],
            "decode pin": [specs["e0"], specs["e1"], replace(specs["e3"], pin=True), specs["e4"]],
        }
        for name, engines in fleets.items():
            with self.subTest(name):
                self.cfg.engines = engines
                self.assertEqual(calibration.evidence_problems(self.cfg, document), [])

    def test_validation_rejects_evidence_that_misses_the_current_fleet(self):
        self._four_engines()
        self.cfg.first_token_timeout_s = 5.1
        full = list(self.cfg.engines)
        specs = {spec.iid: spec for spec in full}
        pinned = [replace(specs["e0"], pin=True), specs["e1"], specs["e3"], specs["e4"]]

        def without_group(document):
            key = ("e0", "e3", 8)
            for name in ("groups", "attempts"):
                document[name] = [
                    row for row in document[name] if calibration.group_key(row) != key
                ]

        cases = {
            "missing engine": (full[:3], full, None, "has no samples for e4"),
            "missing pair": (pinned, full, None, "does not cover every directed pair"),
            "missing input length": (full, full, without_group, "does not cover every directed"),
            "moved engine": (
                full,
                [*full[:3], replace(full[3], url="http://moved.invalid")],
                None,
                "engine addresses differ from the fleet for e4",
            ),
        }
        for name, (measured, current, edit, problem) in cases.items():
            with self.subTest(name):
                self.cfg.engines = measured
                document = self._complete_document()
                if edit:
                    edit(document)
                self.cfg.engines = current
                self.assertIn(problem, " ".join(calibration.evidence_problems(self.cfg, document)))

    async def test_saved_superset_evidence_rejects_a_changed_generation(self):
        self._four_engines()
        self.cfg.first_token_timeout_s = 5.1
        path = Path(self.folder.name) / "calibration.json"
        path.write_text(json.dumps(self._complete_document()))
        self.cfg.first_token_calibration_path = path
        self.cfg.engines = self.cfg.engines[:3]
        for digest, status in (("old", "measured"), ("new", "rejected")):
            evidence = {
                spec.iid: GenerationEvidence(digest if spec.iid == "e0" else "old", {}, 100.0)
                for spec in self.cfg.engines
            }
            with (
                self.subTest(digest=digest),
                patch.object(
                    calibration,
                    "read_generation",
                    new=AsyncMock(
                        side_effect=lambda cfg, spec, known=evidence, **kwargs: known[spec.iid]
                    ),
                ),
            ):
                check = await calibration.verify_calibration(self.cfg)
                self.assertEqual(check.status, status)
        self.assertEqual(check.problems, ("e0 process differs from first-token calibration",))

    async def test_a_usable_calibration_reports_its_longest_input(self):
        self.cfg.first_token_timeout_s = 5.1
        path = Path(self.folder.name) / "calibration.json"
        self.cfg.engines = self.cfg.engines[:3]
        document = calibration_document(
            self.cfg,
            {spec.iid: "old" for spec in self.cfg.engines},
            {spec.iid: 100.0 for spec in self.cfg.engines},
            seconds=3.75,
            input_tokens=(8, 64, 16),
        )
        path.write_text(json.dumps(document))
        self.cfg.first_token_calibration_path = path
        evidence = GenerationEvidence("old", {}, 100.0)
        with patch.object(calibration, "read_generation", new=AsyncMock(return_value=evidence)):
            check = await calibration.verify_calibration(self.cfg)
        self.assertEqual(check.status, "measured", check.problems)
        # The longest length, neither the first listed nor the last.
        self.assertEqual(check.longest_input_tokens, 64)

    async def test_unreadable_generation_names_the_sidecar_fix(self):
        self.cfg.first_token_timeout_s = 5.1
        path = Path(self.folder.name) / "calibration.json"
        path.write_text(json.dumps(self._complete_document()))
        self.cfg.first_token_calibration_path = path
        error = httpx.HTTPStatusError(
            "503", request=httpx.Request("GET", "http://e0"), response=httpx.Response(503)
        )
        with patch.object(calibration, "read_generation", new=AsyncMock(side_effect=error)):
            check = await calibration.verify_calibration(self.cfg)
        self.assertEqual(check.status, "rejected")
        for problem in check.problems:
            self.assertIn("restart its attestation sidecar if it answers HTTP 503", problem)
            self.assertNotIn("recalibrate", problem)

    def test_validation_recomputes_candidate_from_raw_timings(self):
        self.cfg.first_token_timeout_s = 5.1
        document = self._complete_document()
        document["attempts"][0]["first_token_seconds"] = 9.0
        self.assertIn(
            "incorrect maximum_seconds", " ".join(calibration.evidence_problems(self.cfg, document))
        )

    def test_validation_rejects_duplicated_or_invalid_attempt_indices(self):
        self.cfg.first_token_timeout_s = 5.1
        for index in (1, 0, 101, None, True):
            with self.subTest(index=index):
                document = self._complete_document()
                document["attempts"][1]["attempt"] = index
                self.assertIn(
                    "lacks distinct attempt indices",
                    " ".join(calibration.evidence_problems(self.cfg, document)),
                )

    def test_validation_rejects_missing_or_failed_generation_checks(self):
        self.cfg.first_token_timeout_s = 5.1
        for field in ("changed_generations", "generation_errors"):
            for value in (None, ["e0"], "", False):
                with self.subTest(field=field, value=value):
                    document = self._complete_document()
                    document[field] = value
                    self.assertIn(
                        f"{field} must be an empty list",
                        " ".join(calibration.evidence_problems(self.cfg, document)),
                    )

    def test_validation_requires_process_starts_duration_and_rounds(self):
        self.cfg.first_token_timeout_s = 5.1
        edits = {
            "no process starts": lambda document: document.pop("process_starts"),
            "process starts not an object": lambda document: document.update(process_starts=[1]),
            "engine without a start": lambda document: document["process_starts"].pop("e3"),
            "unknown engine start": lambda document: document["process_starts"].update(e9=1.0),
            "zero start": lambda document: document["process_starts"].update(e3=0.0),
            "boolean start": lambda document: document["process_starts"].update(e3=True),
            "no duration": lambda document: document.pop("duration_s"),
            "negative duration": lambda document: document.update(duration_s=-1.0),
            "no round": lambda document: document["attempts"][5].pop("round"),
            "zero round": lambda document: document["attempts"][5].update(round=0),
            "text round": lambda document: document["attempts"][5].update(round="1"),
            "boolean round": lambda document: document["attempts"][5].update(round=True),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                document = self._complete_document()
                edit(document)
                problems = calibration.evidence_problems(self.cfg, document)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("recalibrate with narwhal-check --calibrate-first-token", problems[0])

    def test_validation_requires_a_capture_time(self):
        self.cfg.first_token_timeout_s = 5.1
        for value in (None, 0, "1000", True):
            with self.subTest(value=value):
                document = self._complete_document()
                document["captured_at_unix"] = value
                self.assertEqual(
                    calibration.evidence_problems(self.cfg, document),
                    ["first-token calibration has no valid capture time"],
                )

    async def test_saved_evidence_rejects_a_changed_engine_generation(self):
        self.cfg.first_token_timeout_s = 5.1
        path = Path(self.folder.name) / "calibration.json"
        self.cfg.first_token_calibration_path = path
        path.write_text(json.dumps(self._complete_document()))
        with patch.object(
            calibration,
            "read_generation",
            new=AsyncMock(return_value=GenerationEvidence("new", {}, 100.0)),
        ):
            check = await calibration.verify_calibration(self.cfg)
        self.assertEqual(check.status, "rejected")
        self.assertEqual(check.engines, {})
        self.assertEqual(len(check.problems), len(self.cfg.engines))
        self.assertTrue(all("process differs" in problem for problem in check.problems))

    async def test_unset_or_unreadable_calibration_has_no_engine_labels(self):
        check = await calibration.verify_calibration(self.cfg)
        self.assertEqual((check.status, check.problems), ("uncalibrated", ()))
        path = Path(self.folder.name) / "missing.json"
        self.cfg.first_token_calibration_path = path
        check = await calibration.verify_calibration(self.cfg)
        self.assertEqual((check.status, check.path, check.engines), ("rejected", path, {}))
        self.assertIn("is unreadable", check.problems[0])

    def test_tracked_process_starts_relabel_engines(self):
        check = calibration.CalibrationCheck(
            "measured",
            engines={"e0": "measured", "e3": "measured"},
            process_starts={"e0": 100.0, "e3": 100.0},
        )
        relaunched = check.at_starts({"e3": 101.0})
        self.assertEqual(relaunched.status, "reused")
        self.assertEqual(relaunched.engines, {"e0": "measured", "e3": "reused"})
        self.assertEqual(check.at_starts({"e0": 100.0, "e3": 100.0}), check)
        uncalibrated = calibration.CalibrationCheck("uncalibrated")
        self.assertIs(uncalibrated.at_starts({"e3": 101.0}), uncalibrated)

    async def _run_with_decode(
        self,
        decode,
        *,
        prefill=None,
        sizing_error=None,
        observation_timeout_s=1.0,
        generations=None,
        samples=2,
    ):
        class FakeClient(DescriptorHandoffs):
            def __init__(self, **kwargs):
                self.decode = decode

            async def prefill(self, *args):
                return object() if prefill is None else await prefill(*args)

            async def aclose(self):
                pass

        output = Path(self.folder.name) / "calibration.json"
        with (
            patch.object(calibrate, "EngineClient", FakeClient),
            patch.object(
                calibrate,
                "read_generation",
                new=AsyncMock(
                    return_value=GenerationEvidence("g", {}, 100.0),
                    side_effect=generations,
                ),
            ),
            patch.object(calibrate, "engine_context_limit", new=AsyncMock(return_value=1000)),
            patch.object(
                calibrate,
                "make_prompt",
                new=AsyncMock(return_value=("hello", 8), side_effect=sizing_error),
            ),
        ):
            code = await calibrate.calibrate(
                self.cfg,
                input_tokens=(8,),
                samples_per_group=samples,
                observation_timeout_s=observation_timeout_s,
                out=output,
            )
        return code, json.loads(output.read_text())

    async def test_a_concurrent_handoff_times_its_first_token_from_the_end_of_prefill(self):
        self.cfg.first_token_timeout_s = 0.3

        class ConcurrentClient(DescriptorHandoffs):
            kv = FakeRendezvous()

            def __init__(self, **kwargs):
                pass

            async def run_prefill(self, url, endpoint, body, headers, rendezvous):
                await asyncio.sleep(0.6)

            async def decode(self, url, endpoint, body, headers, handoff, **kwargs):
                await kwargs["prefill"]
                yield [parse_event(TOKEN)]
                yield [parse_event("data: [DONE]")]

            async def aclose(self):
                pass

        output = Path(self.folder.name) / "concurrent.json"
        with (
            patch.object(calibrate, "EngineClient", ConcurrentClient),
            patch.object(
                calibrate,
                "read_generation",
                new=AsyncMock(return_value=GenerationEvidence("g", {}, 100.0)),
            ),
            patch.object(calibrate, "engine_context_limit", new=AsyncMock(return_value=1000)),
            patch.object(calibrate, "make_prompt", new=AsyncMock(return_value=("hello", 8))),
            patch.object(calibrate, "attested_launches", new=AsyncMock(return_value={})),
        ):
            await calibrate.calibrate(
                self.cfg,
                input_tokens=(8,),
                samples_per_group=1,
                observation_timeout_s=5.0,
                out=output,
            )
        timings = [row["first_token_seconds"] for row in json.loads(output.read_text())["attempts"]]
        self.assertTrue(timings)
        # Prefill took 0.6 s, which a timing from the decode leg's start would include.
        self.assertTrue(all(0 <= seconds < 0.3 for seconds in timings), timings)

    async def _run_recorded(
        self,
        client,
        *,
        samples,
        input_tokens=(8,),
        observation_timeout_s=1.0,
        name="recorded.json",
        base=None,
        digests=(),
        activity=None,
        **options,
    ):
        output = Path(self.folder.name) / name
        client.slots = {spec.url: device_key(spec) for spec in self.cfg.engines}
        digests = dict(digests)
        with (
            patch.object(calibrate, "EngineClient", client),
            patch.object(
                calibrate,
                "read_generation",
                new=AsyncMock(
                    side_effect=lambda cfg, spec, **kwargs: GenerationEvidence(
                        digests.get(spec.iid, "g"), {}, 100.0
                    )
                ),
            ),
            patch.object(calibrate, "engine_context_limit", new=AsyncMock(return_value=1000)),
            patch.object(
                calibrate,
                "make_prompt",
                new=AsyncMock(
                    side_effect=lambda client, url, model, target, *args, **kwargs: (
                        str(target),
                        target,
                    )
                ),
            ),
        ):
            code = await calibrate.calibrate(
                self.cfg,
                input_tokens=input_tokens,
                samples_per_group=samples,
                observation_timeout_s=observation_timeout_s,
                out=output,
                base=base,
                activity=activity,
                **options,
            )
        return code, json.loads(output.read_text())

    async def _run_switching(self, restore):
        async def decode(*args, **kwargs):
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]

        switcher = SimpleNamespace(engine_held=True, place=AsyncMock())
        roles = {spec.url: (Role.PREFILL, None) for spec in self.cfg.engines}
        with (
            patch.object(EngineBackend, "role_switcher", return_value=switcher),
            patch.object(calibrate, "attested_launches", new=AsyncMock(return_value={})),
            patch.object(calibrate, "current_roles", new=AsyncMock(return_value=roles)),
            patch.object(calibrate, "restore_roles", new=restore),
        ):
            code, document = await self._run_with_decode(decode, samples=100)
        restore.assert_awaited_once()
        self.assertIs(restore.call_args.args[0], switcher)
        self.assertEqual(restore.call_args.args[2], roles)
        return code, document

    async def test_calibration_restores_the_roles_engines_served(self):
        code, document = await self._run_switching(AsyncMock())
        self.assertEqual((code, document["status"]), (0, "complete"))

    async def test_a_failed_role_restore_fails_calibration(self):
        restore = AsyncMock(side_effect=httpx.ConnectError("down"))
        with redirect_stdout(io.StringIO()) as output:
            code, document = await self._run_switching(restore)
        self.assertEqual((code, document["status"]), (1, "complete"))
        self.assertIn("role restore failed: ConnectError: down", output.getvalue())

    async def test_written_calibration_validates_and_labels_engines(self):
        async def decode(*args, **kwargs):
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]

        code, document = await self._run_with_decode(decode, samples=100)
        self.assertEqual((code, document["status"]), (0, "complete"))
        self.assertEqual(document["process_starts"], {"e0": 100.0, "e3": 100.0})
        self.assertGreaterEqual(document["duration_s"], 0)
        self.cfg.first_token_timeout_s = document["candidate_deadline_s"] + 0.5
        self.assertEqual(calibration.evidence_problems(self.cfg, document), [])
        self.cfg.first_token_calibration_path = Path(self.folder.name) / "calibration.json"
        for start, status in ((100.0, "measured"), (101.0, "reused")):
            with (
                self.subTest(start=start),
                patch.object(
                    calibration,
                    "read_generation",
                    new=AsyncMock(return_value=GenerationEvidence("g", {}, start)),
                ),
            ):
                check = await calibration.verify_calibration(self.cfg)
                self.assertEqual((check.status, check.problems), (status, ()))
                self.assertEqual(check.engines, {"e0": status, "e3": status})
                self.assertEqual(check.candidate_deadline_s, document["candidate_deadline_s"])
                self.assertEqual(check.captured_at_unix, document["captured_at_unix"])

    async def test_first_sweep_runs_each_pair_alone_in_canonical_order(self):
        self._four_engines()
        iids = {spec.url: spec.iid for spec in self.cfg.engines}
        client = RecordingClient()
        _, document = await self._run_recorded(client, samples=3, input_tokens=(8, 16))
        groups, _ = self._canonical((8, 16), 3)
        first = client.calls[: 2 * len(groups)]
        self.assertTrue(all(prefills + decodes == 1 for *_, prefills, decodes in first))
        self.assertEqual(
            [
                (iids[src], iids[dst], target)
                for leg, src, dst, target, *_ in first
                if leg == "decode"
            ],
            groups,
        )
        number = self._round_numbers()
        for row in document["attempts"]:
            pair = (row["producer"], row["consumer"])
            self.assertEqual(row["round"], None if row["attempt"] == 1 else number[pair])

    async def test_activity_reports_every_measured_engine_and_each_step(self):
        self._four_engines()
        activity = ToolActivity("calibration")
        _, document = await self._run_recorded(
            RecordingClient(), samples=3, input_tokens=(8, 16), activity=activity
        )
        steps = {
            (row["producer"], row["consumer"], row["target_input_tokens"])
            if row["round"] is None
            else (row["attempt"], row["target_input_tokens"], row["round"])
            for row in document["attempts"]
        }
        text = activity.render()
        for spec in self.cfg.engines:
            self.assertIn(
                f'narwhal_tool_engine_in_use{{operation="calibration",iid="{spec.iid}"}} 1', text
            )
        self.assertIn(f'narwhal_tool_steps_total{{operation="calibration"}} {len(steps)}', text)
        self.assertIn(f'narwhal_tool_steps_completed{{operation="calibration"}} {len(steps)}', text)

    async def test_steps_never_overlap_prefill_and_decode(self):
        self._four_engines()
        client = RecordingClient()
        code, document = await self._run_recorded(client, samples=3, input_tokens=(8, 16))
        self.assertEqual(code, 1)
        self.assertTrue(all(row["status"] == "completed" for row in document["attempts"]))
        self.assertEqual(client.violations, [])
        self.assertEqual(max(prefills for *_, prefills, _ in client.calls), 4)
        self.assertEqual(max(decodes for *_, decodes in client.calls), 4)

    async def test_engines_on_one_device_never_share_a_step_leg(self):
        self._four_engines()
        allocation = SharedDeviceAllocation("g0", "GPU-0", 0.5, 0.4)
        engines = self.cfg.engines
        engines[:2] = [replace(spec, shared_device=allocation) for spec in engines[:2]]
        client = RecordingClient()
        _, document = await self._run_recorded(client, samples=2)
        self.assertEqual(client.violations, [])
        number = self._round_numbers()
        rounds = [row for row in document["attempts"] if row["round"] is not None]
        self.assertEqual({row["round"] for row in rounds}, set(range(1, 7)))
        for row in rounds:
            self.assertEqual(row["round"], number[(row["producer"], row["consumer"])])

    async def test_run_prints_schedule_and_duration(self):
        self._four_engines()
        groups, _ = self._canonical((8, 16), 2)
        printed = io.StringIO()
        with redirect_stdout(printed):
            _, document = await self._run_recorded(
                RecordingClient(delay=lambda *args: 0.005), samples=2, input_tokens=(8, 16)
            )
        lines = printed.getvalue().splitlines()
        self.assertEqual(
            lines[0],
            "calibration groups: 24; concurrent rounds per input length: 3; "
            "sweep 1 runs each group alone",
        )
        self.assertRegex(lines[-1], r"^duration \d+s$")
        self.assertGreaterEqual(document["duration_s"], 2 * len(groups) * 0.005)

    async def test_rows_keep_canonical_order_under_shuffled_completion(self):
        self._four_engines()
        timing = random.Random(7)
        client = RecordingClient(delay=lambda *args: timing.uniform(0, 0.004))
        _, document = await self._run_recorded(client, samples=4, input_tokens=(8, 16))
        groups, attempts = self._canonical((8, 16), 4)
        self.assertEqual(
            [
                (row["producer"], row["consumer"], row["target_input_tokens"])
                for row in document["groups"]
            ],
            groups,
        )
        self.assertEqual(
            [
                (row["producer"], row["consumer"], row["target_input_tokens"], row["attempt"])
                for row in document["attempts"]
            ],
            attempts,
        )

    async def test_a_failed_attempt_leaves_concurrent_samples_intact(self):
        self._four_engines()
        urls = {spec.iid: spec.url for spec in self.cfg.engines}

        def fail(src, dst):
            if (src, dst) == (urls["e0"], urls["e1"]):
                return EngineError("decode", dst, 502, "transfer failed")
            return None

        code, document = await self._run_recorded(RecordingClient(fail=fail), samples=3)
        self.assertEqual((code, document["status"]), (1, "incomplete"))
        for group in document["groups"]:
            failed = (group["producer"], group["consumer"]) == ("e0", "e1")
            self.assertEqual((group["completed"], group["failed"]), (0, 3) if failed else (3, 0))
        failures = [row for row in document["attempts"] if row["status"] != "completed"]
        self.assertEqual(len(failures), 3)
        self.assertTrue(all(row["status"] == "failed_transfer" for row in failures))

    async def test_a_failed_prefill_leaves_concurrent_samples_intact(self):
        self._four_engines()
        urls = {spec.iid: spec.url for spec in self.cfg.engines}
        iids = {url: iid for iid, url in urls.items()}

        def fail_prefill(src):
            if src == urls["e0"]:
                return EngineError("prefill", src, 502, "prefill failed")
            return None

        client = RecordingClient(fail_prefill=fail_prefill)
        code, document = await self._run_recorded(client, samples=3)
        self.assertEqual((code, document["status"]), (1, "incomplete"))
        self.assertEqual(client.violations, [])
        self.assertNotIn("e0", {iids[src] for leg, src, *_ in client.calls if leg == "decode"})
        for row in document["attempts"]:
            failed = row["producer"] == "e0"
            self.assertEqual(row["status"], "failed_prefill" if failed else "completed")

    async def test_attempt_budget_excludes_barrier_wait(self):
        self.cfg.request_timeout_s = 0.3
        slow = self.cfg.engines[0].url
        client = RecordingClient(
            delay=lambda leg, src, dst: 0.05 if leg == "decode" else 0.28 if src == slow else 0
        )
        _, document = await self._run_recorded(client, samples=2, observation_timeout_s=0.25)
        statuses = {
            (row["producer"], row["attempt"]): row["status"] for row in document["attempts"]
        }
        self.assertEqual(
            statuses,
            {
                ("e0", 1): "request_expired",
                ("e0", 2): "request_expired",
                ("e3", 1): "completed",
                ("e3", 2): "completed",
            },
        )

    async def test_an_unexpected_error_cancels_the_step_and_writes_no_artifact(self):
        failing, waiting = (spec.url for spec in self.cfg.engines)
        calls = []
        cancelled = []

        async def prefill(url, *args):
            calls.append(url)
            if len(calls) <= 2:
                return object()
            if url == failing:
                await asyncio.sleep(0.01)
                raise KeyError("unexpected")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(url)
                raise

        async def decode(*args, **kwargs):
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]

        async with asyncio.timeout(2):
            with self.assertRaises(KeyError):
                await self._run_with_decode(decode, prefill=prefill)
        self.assertEqual(cancelled, [waiting])
        self.assertFalse((Path(self.folder.name) / "calibration.json").exists())

    async def test_an_unexpected_decode_error_cancels_the_step_and_writes_no_artifact(self):
        failing, waiting = (spec.url for spec in self.cfg.engines)
        calls = []
        cancelled = []

        async def decode(url, *args, **kwargs):
            calls.append(url)
            if len(calls) > 2 and url == failing:
                await asyncio.sleep(0.01)
                raise KeyError("unexpected")
            if len(calls) > 2:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.append(url)
                    raise
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]

        async with asyncio.timeout(2):
            with self.assertRaises(KeyError):
                await self._run_with_decode(decode)
        self.assertEqual(cancelled, [waiting])
        self.assertFalse((Path(self.folder.name) / "calibration.json").exists())

    async def test_slow_working_handoff_is_measured_past_serving_default(self):
        bodies = []

        async def decode(url, endpoint, body, *args, **kwargs):
            bodies.append(body)
            await asyncio.sleep(0.03)
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]

        code, document = await self._run_with_decode(decode)
        self.assertEqual(code, 1)  # Fewer than 100 samples cannot qualify a fleet.
        self.assertTrue(all(row["status"] == "completed" for row in document["attempts"]))
        self.assertTrue(
            all(
                row["first_token_seconds"] > self.cfg.first_token_timeout_s
                for row in document["attempts"]
            )
        )
        self.assertGreater(document["candidate_deadline_s"], 0.5)
        # An immediate end of text cannot fail calibration.
        self.assertTrue(all(body["ignore_eos"] and body["min_tokens"] >= 1 for body in bodies))

    async def test_a_relaunch_during_calibration_marks_the_generation_changed(self):
        async def decode(*args, **kwargs):
            yield [parse_event(TOKEN)]
            yield [parse_event("data: [DONE]")]

        starts = {"e0": (100.0, 101.0), "e3": (200.0, 201.0)}
        before = [
            GenerationEvidence("launch", {}, starts[spec.iid][0], f"{spec.iid}-1")
            for spec in self.cfg.engines
        ]
        after = [
            GenerationEvidence("launch", {}, starts[spec.iid][1], f"{spec.iid}-2")
            for spec in self.cfg.engines
        ]
        code, document = await self._run_with_decode(decode, generations=before + after)
        self.assertEqual(code, 1)
        self.assertEqual(document["generations"], {spec.iid: "launch" for spec in self.cfg.engines})
        self.assertEqual(document["process_starts"], {"e0": 100.0, "e3": 200.0})
        self.assertEqual(document["changed_generations"], [spec.iid for spec in self.cfg.engines])

    async def test_stalled_handoff_is_kept_out_of_timing_samples(self):
        async def decode(*args, **kwargs):
            raise EngineError("decode", "http://decode", 504, FIRST_OUTPUT_DETAIL)
            yield []

        code, document = await self._run_with_decode(decode)
        self.assertEqual(code, 1)
        self.assertIsNone(document["candidate_deadline_s"])
        self.assertTrue(all(row["status"] == "observation_expired" for row in document["attempts"]))

    async def test_stall_after_first_token_obeys_total_request_bound(self):
        self.cfg.request_timeout_s = 0.05
        self.cfg.decode_read_timeout_s = 0

        async def decode(*args, **kwargs):
            yield [parse_event(TOKEN)]
            await asyncio.Event().wait()

        async with asyncio.timeout(2):
            code, document = await self._run_with_decode(decode, observation_timeout_s=0.04)
        self.assertEqual(code, 1)
        self.assertIsNone(document["candidate_deadline_s"])
        self.assertTrue(all(row["status"] == "request_expired" for row in document["attempts"]))
        self.assertTrue(all("first_token_seconds" in row for row in document["attempts"]))

    async def test_tokenizer_failure_is_retained_in_incomplete_evidence(self):
        decode = AsyncMock()
        code, document = await self._run_with_decode(
            decode, sizing_error=RuntimeError("tokenize returned HTTP 503")
        )
        self.assertEqual(code, 1)
        self.assertIsNone(document["candidate_deadline_s"])
        self.assertTrue(all(row["status"] == "failed_sizing" for row in document["attempts"]))
        self.assertTrue(all("HTTP 503" in row["error"] for row in document["attempts"]))
        decode.assert_not_called()

    async def test_calibration_reserves_available_output_at_context_boundary(self):
        self.cfg.engines[1] = replace(self.cfg.engines[1], pin=True)
        requests = []

        def handle(request):
            body = json.loads(request.content)
            requests.append(body)
            self.assertLessEqual(int(body["prompt"]) + body["max_tokens"], 1024)
            if not body["stream"]:
                self.assertEqual(body["max_tokens"], 1)
                return httpx.Response(
                    200,
                    json={
                        "kv_transfer_params": {
                            "remote_engine_id": str(request.url.host),
                            "remote_block_ids": [0],
                        }
                    },
                )
            self.assertIn("remote_engine_id", body["kv_transfer_params"])
            return httpx.Response(
                200, text='data: {"choices":[{"text":"x","token_ids":[1]}]}\n\ndata: [DONE]\n\n'
            )

        async def make_prompt(client, url, model, target, dialect, **kwargs):
            return str(target), target

        output = Path(self.folder.name) / "boundary.json"
        with (
            engine_clients(calibrate, handle),
            patch.object(
                calibrate,
                "read_generation",
                new=AsyncMock(return_value=GenerationEvidence("g", {}, 100.0)),
            ),
            patch.object(
                calibrate,
                "engine_context_limit",
                new=AsyncMock(
                    side_effect=lambda client, url, *args, **kwargs: (
                        1028 if url == self.cfg.engines[0].url else 1024
                    )
                ),
            ),
            patch.object(calibrate, "make_prompt", new=make_prompt),
        ):
            code = await calibrate.calibrate(
                self.cfg,
                input_tokens=(128, 1021, 1022),
                samples_per_group=1,
                observation_timeout_s=1.0,
                out=output,
            )
            with self.assertRaisesRegex(
                ValueError, "e3: requested 1023 input tokens plus 2 output tokens"
            ):
                await calibrate.calibrate(
                    self.cfg,
                    input_tokens=(1023,),
                    samples_per_group=1,
                    observation_timeout_s=1.0,
                    out=Path(self.folder.name) / "oversized.json",
                )
        self.assertEqual(code, 1)  # Boundary behavior does not establish 100-sample qualification.
        document = json.loads(output.read_text())
        self.assertTrue(all(row["status"] == "completed" for row in document["attempts"]))
        expected = {128: 4, 1021: 3, 1022: 2}
        for row in document["attempts"]:
            self.assertEqual(row["requested_output_tokens"], expected[row["target_input_tokens"]])
        for body in requests:
            if body["stream"]:
                self.assertEqual(body["max_tokens"], expected[int(body["prompt"])])

    def _decoded(self, client):
        iids = {spec.url: spec.iid for spec in self.cfg.engines}
        return {
            (iids[src], iids[dst], target)
            for leg, src, dst, target, *_ in client.calls
            if leg == "decode"
        }

    async def _base(self, client):
        code, document = await self._run_recorded(client, samples=100, name="base.json")
        return code, document, Path(self.folder.name) / "base.json"

    async def test_measures_only_failed_groups(self):
        self._four_engines()
        urls = {spec.iid: spec.url for spec in self.cfg.engines}
        failures = iter([EngineError("decode", urls["e1"], 502, "transfer failed")])

        def fail(src, dst):
            return next(failures, None) if (src, dst) == (urls["e0"], urls["e1"]) else None

        code, base, path = await self._base(RecordingClient(fail=fail))
        self.assertEqual((code, base["status"]), (1, "incomplete"))
        client = RecordingClient()
        activity = ToolActivity("calibration")
        code, document = await self._run_recorded(
            client, samples=100, name="remeasured.json", base=path, activity=activity
        )
        self.assertEqual((code, document["status"]), (0, "complete"))
        self.assertEqual(self._decoded(client), {("e0", "e1", 8)})
        engines = re.findall(
            r'narwhal_tool_engine_in_use\{operation="calibration",iid="(\w+)"\}', activity.render()
        )
        self.assertEqual(engines, ["e0", "e1"])
        self.assertEqual(document["calibration_base"], str(path))
        kept = [
            row for row in base["attempts"] if (row["producer"], row["consumer"]) != ("e0", "e1")
        ]
        self.assertEqual(
            [
                row
                for row in document["attempts"]
                if (row["producer"], row["consumer"]) != ("e0", "e1")
            ],
            kept,
        )
        for group in document["groups"]:
            remeasured = (group["producer"], group["consumer"]) == ("e0", "e1")
            self.assertEqual(
                group["captured_at_unix"],
                document["captured_at_unix"] if remeasured else base["captured_at_unix"],
            )
        self.assertEqual(
            document["candidate_deadline_s"],
            max(group["candidate_deadline_s"] for group in document["groups"]),
        )
        self.cfg.first_token_timeout_s = document["candidate_deadline_s"] + 0.5
        self.assertEqual(calibration.evidence_problems(self.cfg, document), [])

    async def test_measures_only_groups_the_base_lacks(self):
        self._four_engines()
        engines = list(self.cfg.engines)
        self.cfg.engines = engines[:3]
        _, _, path = await self._base(RecordingClient())
        self.cfg.engines = engines
        client = RecordingClient()
        code, document = await self._run_recorded(
            client, samples=100, name="remeasured.json", base=path
        )
        self.assertEqual((code, document["status"]), (0, "complete"))
        self.assertEqual(
            self._decoded(client),
            {
                (src, dst, 8)
                for src, dst in validation_pairs(engines, mesh=True)
                if "e4" in (src, dst)
            },
        )

    async def test_measures_every_group_of_a_relaunched_engine(self):
        self._four_engines()
        _, _, path = await self._base(RecordingClient())
        client = RecordingClient()
        code, _ = await self._run_recorded(
            client, samples=100, name="remeasured.json", base=path, digests={"e4": "relaunched"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self._decoded(client),
            {
                (src, dst, 8)
                for src, dst in validation_pairs(self.cfg.engines, mesh=True)
                if "e4" in (src, dst)
            },
        )

    async def test_pairs_with_measures_one_engines_groups_and_a_later_run_completes(self):
        self._four_engines()
        engines = list(self.cfg.engines)
        self.cfg.engines = engines[:3]
        _, _, path = await self._base(RecordingClient())
        self.cfg.engines = engines
        new = {
            (src, dst, 8) for src, dst in validation_pairs(engines, mesh=True) if "e4" in (src, dst)
        }
        client = RecordingClient()
        with redirect_stdout(io.StringIO()) as printed:
            code, partial = await self._run_recorded(
                client, samples=100, name="partial.json", base=path, pairs_with="e1"
            )
        self.assertEqual((code, partial["status"]), (1, "incomplete"))
        with_e1 = {group for group in new if "e1" in group[:2]}
        self.assertEqual(self._decoded(client), with_e1)
        self.assertEqual({tuple(group) for group in partial["unmeasured_groups"]}, new - with_e1)
        self.assertIn("pass this artifact as --calibration-base", printed.getvalue())
        client = RecordingClient()
        code, document = await self._run_recorded(
            client, samples=100, name="rest.json", base=Path(self.folder.name) / "partial.json"
        )
        self.assertEqual((code, document["status"]), (0, "complete"))
        self.assertEqual(self._decoded(client), new - with_e1)
        self.assertEqual(document["unmeasured_groups"], [])
        self.cfg.first_token_timeout_s = document["candidate_deadline_s"] + 0.5
        self.assertEqual(calibration.evidence_problems(self.cfg, document), [])

    async def test_pairs_with_refuses_an_engine_outside_the_fleet(self):
        with self.assertRaisesRegex(ValueError, "--pairs-with names e9"):
            await self._run_recorded(RecordingClient(), samples=100, pairs_with="e9")

    async def test_router_url_refuses_engines_the_router_has_not_drained(self):
        self._four_engines()
        engines = list(self.cfg.engines)
        self.cfg.engines = engines[:3]
        _, _, path = await self._base(RecordingClient())
        self.cfg.engines = engines
        refuse = AsyncMock(side_effect=RuntimeError("refusing to measure engines"))
        client = RecordingClient()
        with (
            patch.object(calibrate, "refuse_undrained", new=refuse),
            self.assertRaisesRegex(RuntimeError, "refusing to measure"),
        ):
            await self._run_recorded(
                client,
                samples=100,
                name="refused.json",
                base=path,
                pairs_with="e1",
                router_url="http://router",
            )
        args = refuse.call_args
        self.assertEqual(args.args[0], "http://router")
        self.assertEqual([spec.iid for spec in args.args[1]], ["e1", "e4"])
        self.assertEqual(args.kwargs["action"], "measure")
        self.assertEqual(client.calls, [])
        self.assertFalse((Path(self.folder.name) / "refused.json").exists())

    def test_reuses_a_version_1_base_at_its_capture_time(self):
        self._four_engines()
        generations = {spec.iid: "g" for spec in self.cfg.engines}
        base = calibration_document(self.cfg, generations, dict.fromkeys(generations, 100.0))
        groups, _ = self._canonical((8,), 100)
        kept = calibrate.reusable_groups(self.cfg, base, groups, (8,), 100, generations)
        self.assertEqual(set(kept), set(groups))
        self.assertTrue(all(at == base["captured_at_unix"] for _, at in kept.values()))

    def test_does_not_reuse_engines_the_base_marks_changed_or_unread(self):
        self._four_engines()
        generations = {spec.iid: "g" for spec in self.cfg.engines}
        groups, _ = self._canonical((8,), 100)
        for field, value in (
            ("changed_generations", ["e1"]),
            ("generation_errors", ["e1: ConnectError: down"]),
        ):
            with self.subTest(field):
                base = calibration_document(
                    self.cfg, generations, dict.fromkeys(generations, 100.0)
                )
                base[field] = value
                kept = calibrate.reusable_groups(self.cfg, base, groups, (8,), 100, generations)
                self.assertEqual(set(kept), {group for group in groups if "e1" not in group[:2]})

    async def test_refuses_a_base_from_a_different_run(self):
        self._four_engines()
        _, base, path = await self._base(RecordingClient())
        edits = {
            "model": "other-model",
            "contract_fingerprint": "other",
            "input_tokens": [16],
            "samples_per_group": 101,
        }
        for name, value in edits.items():
            with self.subTest(name):
                path.write_text(json.dumps({**base, name: value}))
                with self.assertRaisesRegex(ValueError, f"calibration base {name} differs"):
                    await self._run_recorded(
                        RecordingClient(), samples=100, name=f"{name}.json", base=path
                    )


class CalibrationCliTests(unittest.TestCase):
    def test_calibration_base_reaches_calibration(self):
        calibrate = AsyncMock(return_value=0)
        with (
            patch.object(check_cli.FleetConfig, "load"),
            patch.object(check_cli, "calibrate", new=calibrate),
        ):
            code = check_cli.main(
                [
                    "--fleet",
                    "fleet.json",
                    "--calibrate-first-token",
                    "--input-tokens",
                    "8",
                    "--observation-timeout-s",
                    "10",
                    "--calibration-out",
                    "runs/new.json",
                    "--calibration-base",
                    "runs/base.json",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(calibrate.call_args.kwargs["base"], Path("runs/base.json"))

    def test_pairs_with_and_router_url_reach_calibration(self):
        calibrate = AsyncMock(return_value=0)
        with (
            patch.object(check_cli.FleetConfig, "load"),
            patch.object(check_cli, "calibrate", new=calibrate),
        ):
            code = check_cli.main(
                [
                    "--fleet",
                    "fleet.json",
                    "--calibrate-first-token",
                    "--input-tokens",
                    "8",
                    "--observation-timeout-s",
                    "10",
                    "--calibration-out",
                    "runs/new.json",
                    "--pairs-with",
                    "e1",
                    "--router-url",
                    "http://router:8000",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(calibrate.call_args.kwargs["pairs_with"], "e1")
        self.assertEqual(calibrate.call_args.kwargs["router_url"], "http://router:8000")

    def test_calibration_base_requires_calibration(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            check_cli.main(["--fleet", "fleet.json", "--calibration-base", "runs/base.json"])
        self.assertEqual(raised.exception.code, 2)
        for option in (["--pairs-with", "e1"], ["--router-url", "http://router"]):
            with (
                self.subTest(option=option[0]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as raised,
            ):
                check_cli.main(["--fleet", "fleet.json", *option])
            self.assertEqual(raised.exception.code, 2)


class CalibrationRoundTests(unittest.TestCase):
    @staticmethod
    def _rounds(specs):
        pairs = validation_pairs(specs, mesh=True)
        slots = {spec.iid: device_key(spec) for spec in specs}
        return pairs, slots, calibrate.calibration_rounds(pairs, slots)

    def _assert_rounds(self, pairs, slots, rounds):
        flat = [pair for members in rounds for pair in members]
        self.assertEqual(sorted(flat), sorted(pairs))
        self.assertEqual(len(flat), len(set(flat)))
        for members in rounds:
            producers = [slots[src] for src, _ in members]
            consumers = [slots[dst] for _, dst in members]
            self.assertEqual(len(producers), len(set(producers)))
            self.assertEqual(len(consumers), len(set(consumers)))
            self.assertEqual(members, [pair for pair in pairs if pair in members])

    def test_rounds_cover_every_pair_once_per_slot_role(self):
        for count in range(2, 11):
            with self.subTest(count=count):
                pairs, slots, rounds = self._rounds(engines(count))
                self._assert_rounds(pairs, slots, rounds)
                self.assertEqual(len(rounds), count - 1)

    def test_rounds_treat_a_shared_device_as_one_slot(self):
        pairs, slots, rounds = self._rounds(engines(8, shared={"n0", "n1"}))
        self._assert_rounds(pairs, slots, rounds)
        self.assertEqual(len(rounds), 14)
        for members in rounds:
            self.assertLessEqual(len({"n0", "n1"} & {src for src, _ in members}), 1)
            self.assertLessEqual(len({"n0", "n1"} & {dst for _, dst in members}), 1)

    def test_rounds_for_pinned_roles_match_the_busiest_engine(self):
        specs = [
            EngineSpec(f"p{index}", f"http://p{index}.invalid", Role.PREFILL, pin=True)
            for index in range(4)
        ] + [
            EngineSpec(f"d{index}", f"http://d{index}.invalid", Role.DECODE, pin=True)
            for index in range(2)
        ]
        pairs, slots, rounds = self._rounds(specs)
        self._assert_rounds(pairs, slots, rounds)
        self.assertEqual([len(members) for members in rounds], [2, 2, 2, 2])

    def test_rounds_match_the_busiest_slot_in_mixed_fleets(self):
        choices = random.Random(7)
        groups = [None, None, *(SharedDeviceAllocation(name, name, 0.5, 0.4) for name in "ab")]
        for case in range(300):
            specs = [
                EngineSpec(
                    f"n{index}",
                    f"http://n{index}.invalid",
                    choices.choice(list(Role)),
                    pin=choices.random() < 0.3,
                    shared_device=choices.choice(groups),
                )
                for index in range(choices.randint(2, 9))
            ]
            pairs, slots, rounds = self._rounds(specs)
            with self.subTest(case=case):
                self._assert_rounds(pairs, slots, rounds)
                load = Counter(("out", slots[src]) for src, _ in pairs)
                load.update(("in", slots[dst]) for _, dst in pairs)
                self.assertEqual(len(rounds), max(load.values(), default=0))

    def test_rounds_are_deterministic(self):
        pairs, slots, rounds = self._rounds(engines(8, shared={"n2", "n5"}))
        self.assertEqual(calibrate.calibration_rounds(list(pairs), dict(slots)), rounds)


class DeadlineValidationTests(unittest.TestCase):
    def test_rejects_phase_deadlines_that_cannot_take_effect(self):
        cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
        cfg.request_timeout_s = 1.0
        cfg.prefill_timeout_s = 120.0
        cfg.first_token_timeout_s = 2.5
        with self.assertRaisesRegex(ValueError, "request expires before this phase limit"):
            cfg.validate()

    def test_rejects_fractional_graceful_drain(self):
        cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
        cfg.graceful_timeout_s = 0.5
        with self.assertRaisesRegex(ValueError, "must be whole seconds"):
            cfg.validate()

    def test_calibration_path_round_trips_through_fleet_json(self):
        cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
        cfg.first_token_calibration_path = Path("runs/first-token.json")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fleet.json"
            cfg.save(path)
            loaded = FleetConfig.load(path)
        self.assertEqual(loaded.first_token_calibration_path, cfg.first_token_calibration_path)


class RouterImportTests(unittest.TestCase):
    def test_the_router_checks_calibration_without_loading_the_probes(self):
        script = (
            "import sys\n"
            "import narwhal.cli, narwhal.serving.app\n"
            "print(sorted(m for m in sys.modules if m.startswith('narwhal.profiling.probe')))"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True
        )
        self.assertEqual(result.stdout.strip(), "[]")
