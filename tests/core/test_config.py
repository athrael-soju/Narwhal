import copy
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import MISSING, fields, replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from narwhal.config import EngineContract, EngineSpec, FleetConfig
from narwhal.config.serialization import document
from narwhal.diagnostics.check import cli as check_cli
from narwhal.scheduling.control import SLO
from narwhal.serving.policy import ServingPolicy
from tests.fixtures import ROOT


class ConfigTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "fleet.json"
        self.raw = json.loads((ROOT / "tests/data/fleet.json").read_text())

    def load(self, raw):
        self.path.write_text(json.dumps(raw))
        return FleetConfig.load(self.path)

    def changed(self, path, value):
        raw = copy.deepcopy(self.raw)
        target = raw
        for key in path[:-1]:
            target = target[key] if isinstance(target, list) else target.setdefault(key, {})
        target[path[-1]] = value
        return raw

    def test_loader_defaults_are_the_dataclass_defaults(self):
        minimal = {
            "schema": self.raw["schema"],
            "schema_version": self.raw["schema_version"],
            "model": "test-model",
            "engines": [{"iid": "e0", "url": "http://engine-0.invalid:8000"}],
            "slo": {"ttft_s": 1.0, "tpot_s": 0.1},
        }
        expected = FleetConfig(
            model="test-model",
            engines=[EngineSpec("e0", "http://engine-0.invalid:8000")],
            slo=SLO(ttft_s=1.0, tpot_s=0.1),
        )
        loaded = self.load(minimal)
        expected.validate(str(self.path))
        self.assertEqual(loaded, expected)
        required = {"engine_version": "1.0.0", "image_digest": "sha256:" + "0" * 64}
        contract = self.load({**minimal, "engine_contract": required}).engine_contract
        assert contract is not None
        for field in fields(EngineContract):
            if field.name not in (*required, "connector", "enforce_handshake_compat"):
                with self.subTest(field=field.name):
                    self.assertIsNot(field.default, MISSING)
                    self.assertEqual(getattr(contract, field.name), field.default)

    def test_save_load_preserves_effective_configuration(self):
        for source in ("tests/data/fleet.json", "config/fleet.example.json"):
            with self.subTest(source=source):
                cfg = FleetConfig.load(ROOT / source)
                cfg.serving = ServingPolicy(max_attempts=3)
                cfg.save(self.path)
                restored = FleetConfig.load(self.path)
                self.assertEqual(restored, cfg)
                self.assertEqual(json.loads(self.path.read_text()), document(cfg))
                self.assertGreater(restored.control_connections, 0)

    def test_early_decode_recovery_loads_off_by_default(self):
        self.assertFalse(self.load(self.raw).reactive_decode_recovery)
        cfg = self.load(self.changed(("controller", "reactive", "decode_recovery"), True))
        self.assertTrue(cfg.reactive_decode_recovery)
        cfg.save(self.path)
        self.assertTrue(
            json.loads(self.path.read_text())["controller"]["reactive"]["decode_recovery"]
        )
        self.assertEqual(FleetConfig.load(self.path), cfg)

    def test_router_overhead_defaults_to_zero_and_round_trips(self):
        self.assertEqual(self.load(self.raw).slo.router_overhead_s, 0.0)
        self.assertNotIn("router_overhead_s", document(self.load(self.raw))["slo"])
        cfg = self.load(self.changed(("slo", "router_overhead_s"), 0.05))
        self.assertEqual(cfg.slo.router_overhead_s, 0.05)
        cfg.save(self.path)
        self.assertEqual(FleetConfig.load(self.path), cfg)
        with self.assertRaisesRegex(ValueError, "slo.router_overhead_s"):
            replace(cfg, slo=replace(cfg.slo, router_overhead_s=-1)).validate()

    def test_slo_origin_defaults_to_configured_and_a_derived_one_round_trips(self):
        self.assertEqual(self.load(self.raw).slo.origin, "configured")
        self.assertNotIn("origin", document(self.load(self.raw))["slo"])
        cfg = self.load(self.changed(("slo", "origin"), "derived"))
        self.assertEqual(cfg.slo.origin, "derived")
        self.assertEqual(document(cfg)["slo"]["origin"], "derived")
        cfg.save(self.path)
        self.assertEqual(FleetConfig.load(self.path), cfg)
        with self.assertRaisesRegex(ValueError, "slo.origin must be 'configured' or 'derived'"):
            self.load(self.changed(("slo", "origin"), "guessed"))

    def test_packaged_example_matches_the_canonical_document(self):
        packaged = ROOT / "src/narwhal/fleet.example.json"
        canonical = ROOT / "config/fleet.example.json"
        if (ROOT / ".git").exists() and not (ROOT / "PKG-INFO").exists():
            self.assertTrue(packaged.is_symlink())
            self.assertEqual(packaged.resolve(), canonical.resolve())
        self.assertEqual(packaged.read_bytes(), canonical.read_bytes())

    def test_endpoint_environment_references_resolve_before_serialization(self):
        raw = self.changed(("engines", 0, "url"), "${TEST_ENGINE_URL}")
        raw["engines"][0]["attestation_url"] = "${TEST_ATTESTATION_URL}"
        with patch.dict(
            os.environ,
            {
                "TEST_ENGINE_URL": "http://[::1]:8002/",
                "TEST_ATTESTATION_URL": "http://[::1]:8010/v1/attestation",
            },
            clear=True,
        ):
            cfg = self.load(raw)
        self.assertEqual(cfg.engines[0].url, "http://[::1]:8002")
        self.assertEqual(cfg.engines[0].attestation_url, "http://[::1]:8010/v1/attestation")
        self.assertEqual(cfg.engines[1].url, self.raw["engines"][1]["url"])
        cfg.save(self.path)
        self.assertNotIn("${", self.path.read_text())
        self.assertEqual(FleetConfig.load(self.path), cfg)

    def test_endpoint_environment_errors_are_aggregated(self):
        raw = self.changed(("engines", 0, "url"), "${TEST_ENGINE_URL}")
        raw["engines"][0]["attestation_url"] = "${TEST_ATTESTATION_URL}"
        for env in ({}, {"TEST_ENGINE_URL": "", "TEST_ATTESTATION_URL": "  "}):
            with (
                self.subTest(env=env),
                patch.dict(os.environ, env, clear=True),
                self.assertRaises(ValueError) as caught,
            ):
                self.load(raw)
            message = str(caught.exception)
            for expected in (
                "engines[0].url",
                "engines[0].attestation_url",
                "TEST_ENGINE_URL",
                "TEST_ATTESTATION_URL",
                "unset or empty",
            ):
                self.assertIn(expected, message)

    def test_endpoint_references_reject_shell_expressions_and_nested_references(self):
        for value in ("http://${TEST_HOST}:8000", "${TEST_URL:-http://fallback:8000}", "${}"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "whole-value"):
                self.load(self.changed(("engines", 0, "url"), value))
        with (
            patch.dict(os.environ, {"TEST_URL": "${OTHER_URL}"}),
            self.assertRaisesRegex(ValueError, "contains another reference"),
        ):
            self.load(self.changed(("engines", 0, "url"), "${TEST_URL}"))

    def test_environment_expansion_is_limited_to_endpoint_fields(self):
        raw = self.changed(("model",), "${TEST_MODEL}")
        raw["engine"]["engine_api_key_env"] = "TEST_ENGINE_KEY"
        with patch.dict(os.environ, {"TEST_MODEL": "expanded", "TEST_ENGINE_KEY": "secret"}):
            cfg = self.load(raw)
        self.assertEqual(cfg.model, "${TEST_MODEL}")
        self.assertEqual(cfg.engine_api_key_env, "TEST_ENGINE_KEY")

    def test_missing_required_and_unknown_fields_are_aggregated(self):
        raw = {**self.raw, "surprise": 1}
        del raw["model"]
        del raw["slo"]
        with self.assertRaises(ValueError) as caught:
            self.load(raw)
        for field in ("surprise", "model", "slo"):
            self.assertIn(field, str(caught.exception))

    def test_exact_json_types_and_finite_numbers(self):
        for path, value in (
            (("model",), 1),
            (("controller", "advisory"), 1),
            (("controller", "reactive", "decode_recovery"), 1),
            (("serving", "max_connections"), True),
            (("controller", "monitor_interval_s"), "1"),
            (("controller", "monitor_interval_s"), float("nan")),
            (("controller", "monitor_interval_s"), float("inf")),
            (("engine", "decode_read_timeout_s"), -0.5),
            (("engines",), {}),
            (("slo",), []),
            (("controller", "thresholds"), []),
            (("hardware",), []),
            (("engine_contract",), []),
            (("profiles",), []),
            (("profiles", "path"), 1),
            (("recovery", "state_path"), 1),
            (("engines", 0, "iid"), 1),
            (("engines", 0, "url"), 1),
            (("engines", 0, "role"), 1),
            (("engines", 0, "attestation_url"), 1),
            (("engine_contract", "engine_version"), 1),
        ):
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                self.load(self.changed(path, value))

    def test_nested_unknown_fields_and_invalid_engine_rows(self):
        for path in (
            ("controller",),
            ("controller", "thresholds"),
            ("controller", "reactive"),
            ("serving",),
            ("engine",),
            ("recovery",),
            ("recovery", "health"),
            ("profiles",),
            ("hardware",),
            ("engine_contract",),
        ):
            raw = copy.deepcopy(self.raw)
            target = raw
            for key in path:
                target = target.setdefault(key, {})
            target["surprise"] = 1
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "surprise"):
                self.load(raw)
        for engine in (None, {}, {"iid": "x", "url": "http://x", "pin": 1}):
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                self.load({**self.raw, "engines": [engine]})

    def test_positive_limits_reject_zero(self):
        cfg = self.load(self.raw)
        fields = (
            "monitor_interval_s",
            "tokenize_timeout_s",
            "pool_timeout_s",
            "connect_timeout_s",
            "health_timeout_s",
            "request_timeout_s",
            "prefill_timeout_s",
            "chars_per_token",
            "first_token_timeout_s",
            "monitor_failure_limit",
            "eject_after",
            "readmit_every",
            "liveness_misses",
            "max_connections",
            "flip_history",
            "reactive_window_s",
            "reactive_utilization",
            "reactive_demand_floor",
            "reactive_step_s",
            "reactive_confirmations",
            "reactive_min_arrivals",
            "reactive_evidence_min_arrivals",
            "health_min_samples",
            "health_probation_windows",
            "health_evict_windows",
            "health_recovery_windows",
        )
        for field in fields:
            label = field.replace("reactive_", "reactive.")
            if field != "health_timeout_s":
                label = label.replace("health_", "health.")
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, re.escape(label)):
                replace(cfg, **{field: 0}).validate()

    def test_decode_read_timeout_zero_disables(self):
        self.load(self.changed(("engine", "decode_read_timeout_s"), 0))
        cfg = self.load(self.raw)
        replace(cfg, decode_read_timeout_s=0.0).validate()

    def test_cross_field_constraints_name_the_conflict(self):
        cfg = self.load(self.raw)
        for changes, message in (
            ({"reactive_evidence_span_s": 121}, "evidence_span_s"),
            ({"reactive_evidence_max_span_s": 121}, "evidence_max_span_s"),
            ({"reactive_utilization": 1.1}, "utilization"),
            ({"reactive_decode_correction_alpha": 0}, "decode_correction_alpha"),
            (
                {"reactive_decode_correction_min": 2, "reactive_decode_correction_max": 1},
                "decode_correction_max",
            ),
            ({"health_min_samples": 1000}, "nominal"),
            ({"health_evict_windows": 1, "health_probation_windows": 2}, "evict_windows"),
            ({"min_prefill": 6}, "permits zero decode"),
            ({"min_prefill": 5, "min_decode": 2}, "exceeds the fleet size"),
            ({"engine_restart_policy": "whole_wave", "liveness_every": 0}, "liveness_every"),
            ({"engine_restart_policy": "whole_wave", "engine_contract": None}, "engine_contract"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                replace(cfg, **changes).validate()

    def test_engine_credentials_resolve_at_use_and_select_auth_posture(self):
        cfg = self.load(self.raw)
        cfg.engine_api_key_env = "NARWHAL_TEST_ENGINE_KEY"
        with patch.dict("os.environ", {"NARWHAL_TEST_ENGINE_KEY": "synthetic-key"}):
            self.assertEqual(cfg.engine_auth_mode(), "engine-credential")
            cfg.save(self.path)
            self.assertNotIn("synthetic-key", self.path.read_text())
        cfg.engine_api_key_env = ""
        self.assertEqual(cfg.engine_auth_mode(), "boundary")

    def test_optional_limits_reject_negative_values(self):
        cfg = self.load(self.raw)
        for name in (
            "control_connections",
            "admission_margin",
            "failure_quarantine_s",
            "graceful_timeout_s",
            "reactive_demand_rise_tolerance",
            "health_probation_penalty_s",
            "health_relative_band",
        ):
            label = name.replace("reactive_", "reactive.").replace("health_", "health.")
            with self.subTest(name=name):
                replace(cfg, **{name: 0}).validate()
                with self.assertRaisesRegex(ValueError, re.escape(label)):
                    replace(cfg, **{name: -1}).validate()
        for name in ("shrink", "cooldown_s", "dwell_s", "flip_resident_guard"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                replace(cfg, thresholds=replace(cfg.thresholds, **{name: -1})).validate()

    def test_policy_boundaries_preserve_hysteresis_and_evidence(self):
        cfg = self.load(self.raw)
        for changes, message in (
            ({"thresholds": replace(cfg.thresholds, panic_ratio=0.5)}, "panic_ratio"),
            ({"thresholds": replace(cfg.thresholds, shrink=2)}, "shrink"),
            ({"reactive_movement_margin": 1}, "movement_margin"),
            ({"reactive_movement_margin": -1}, "movement_margin"),
            ({"reactive_decode_correction_min": 0}, "decode_correction_min"),
            ({"reactive_decode_correction_min_samples": 0}, "decode_correction_min_samples"),
            ({"health_drift_band": 1}, "drift_band"),
            ({"health_window_s": 0}, "window_s"),
            ({"admission": "unknown"}, "admission"),
            ({"advisory": 1}, "advisory"),
            ({"reactive_decode_recovery": 1}, "decode_recovery"),
            ({"engine_restart_policy": "unknown"}, "engine_restart_policy"),
            ({"connector": "unknown"}, "connector"),
            ({"dialect": "unknown"}, "dialect"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                replace(cfg, **changes).validate()

    def test_role_floors_require_positive_integers_and_allow_one_engine(self):
        cfg = self.load(self.raw)
        for field in ("min_prefill", "min_decode"):
            for value in (True, "1", 0):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, field),
                ):
                    replace(cfg, **{field: value}).validate()
        replace(cfg, engines=cfg.engines[:1], min_prefill=1, min_decode=1).validate()

    def test_engine_contract_rejects_unknown_field_names(self):
        raw = copy.deepcopy(self.raw)
        raw["engine_contract"]["vllm_version"] = raw["engine_contract"].pop("engine_version")
        with self.assertRaisesRegex(ValueError, "vllm_version"):
            self.load(raw)

    def test_engine_and_hardware_contracts_reject_unsafe_bindings(self):
        cfg = self.load(self.raw)
        for name, value in (
            ("engine_version", ""),
            ("connector", ""),
            ("enforce_handshake_compat", False),
            ("image_digest", "latest"),
            ("connector_version", -1),
            ("kv_heads", -1),
            ("head_size", -1),
            ("hidden_layers", -1),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                replace(
                    cfg, engine_contract=replace(cfg.engine_contract, **{name: value})
                ).validate()
        for changes, message in (
            ({"accelerator": ""}, "accelerator"),
            ({"accelerators_per_engine": 0}, "accelerators_per_engine"),
            ({"tensor_parallel": 0}, "tensor_parallel"),
            ({"tensor_parallel": 99}, "tensor_parallel"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                replace(cfg, hardware=replace(cfg.hardware, **changes)).validate()
        raw = copy.deepcopy(self.raw)
        raw["hardware"]["accelerator"] = 1
        with self.assertRaisesRegex(ValueError, "accelerator"):
            self.load(raw)
        for field in ("cross_layers_blocks", "hybrid_kv_cache_manager"):
            raw = copy.deepcopy(self.raw)
            raw["engine_contract"][field] = 1
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                self.load(raw)

    def test_profile_validation_requires_usable_limits(self):
        cfg = self.load(self.raw)
        for name in ("max_decode_fit_mape", "max_decode_cv_mape"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                replace(
                    cfg,
                    profile_validation=replace(cfg.profile_validation, **{name: 0}),
                ).validate()
        with self.assertRaisesRegex(ValueError, "exceeds controller.reactive.movement_margin"):
            replace(
                cfg,
                profile_validation=replace(cfg.profile_validation, max_decode_fit_mape=0.99),
            ).validate()

    def test_serving_retries_a_failed_attempt_once_by_default(self):
        serving = self.load(self.raw).serving
        self.assertEqual((serving.max_attempts, serving.queue_capacity), (2, 0))
        self.assertEqual(serving.retry_policy().max_attempts, 2)

    def test_serving_policy_rejects_mistyped_and_contradictory_limits(self):
        policy = ServingPolicy()
        for changes, message in (
            ({"queue_capacity": True}, "queue_capacity"),
            ({"retry_budget": -1}, "retry_budget"),
            ({"max_attempts": 4}, "max_attempts"),
            ({"max_request_bytes": 0}, "max_request_bytes"),
            ({"max_response_bytes": True}, "max_response_bytes"),
            ({"queue_timeout_s": float("inf")}, "queue_timeout_s"),
            ({"retry_replenish": "1"}, "retry_replenish"),
            ({"queue_capacity": 1}, "queue_capacity requires"),
            ({"retry_base_s": 0}, "retry delays"),
            ({"retry_cap_s": 0.01}, "retry delays"),
            ({"retry_replenish": 1.01}, "retry_replenish"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                replace(policy, **changes).validate()
        replace(policy, max_attempts=3, queue_capacity=1, queue_timeout_s=1).validate()
        with self.assertRaisesRegex(ValueError, "unknown serving key 'handoff_timeout_s'"):
            self.load({**self.raw, "serving": {"handoff_timeout_s": 5}})
        with self.assertRaisesRegex(ValueError, "max_attempts"):
            self.load({**self.raw, "serving": {"max_attempts": 4}})
        with self.assertRaisesRegex(ValueError, "max_attempts"):
            replace(self.load(self.raw), serving=replace(policy, max_attempts=4)).validate()

    def test_prefill_on_decode_is_off_by_default_and_needs_router_chosen_roles(self):
        self.assertIs(self.load(self.raw).serving.prefill_on_decode, False)
        cfg = self.load({**self.raw, "serving": {"prefill_on_decode": True}})
        self.assertIs(cfg.serving.prefill_on_decode, True)
        self.assertIs(document(cfg)["serving"]["prefill_on_decode"], True)
        cfg.save(self.path)
        self.assertEqual(FleetConfig.load(self.path), cfg)
        with self.assertRaisesRegex(ValueError, "serving.prefill_on_decode must be a boolean"):
            self.load({**self.raw, "serving": {"prefill_on_decode": 1}})
        sglang = replace(
            cfg, backend="sglang", dialect="sglang", connector="mooncake", engine_contract=None
        )
        with self.assertRaisesRegex(ValueError, "prefill_on_decode needs engines that serve"):
            sglang.validate()
        replace(sglang, serving=ServingPolicy()).validate()

    def test_check_cli_uses_native_fleet_config(self):
        with patch.object(check_cli, "run", new=AsyncMock(return_value=0)) as run:
            self.assertEqual(check_cli.main(["--fleet", str(ROOT / "tests/data/fleet.json")]), 0)
        self.assertEqual(run.await_args.args[0].model, "test-model")

        for option in ("--preset", "--from-fleet-json", "--write"):
            with (
                self.subTest(option=option),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as caught,
            ):
                check_cli.main([option, "fixture"])
            self.assertEqual(caught.exception.code, 2)
