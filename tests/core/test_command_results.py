import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib import metadata
from pathlib import Path
from unittest.mock import AsyncMock, patch

from narwhal import command as dev
from narwhal import command_results as results
from narwhal.config import FleetConfig
from narwhal.contracts import COMMAND_RESULT, ContractVersionError, manifest, validate_document
from narwhal.deployment.launch_engine import cli as engine_cli
from narwhal.deployment.pipeline import stages
from narwhal.dev import target as local_target
from narwhal.diagnostics.check import cli as check_cli
from narwhal.diagnostics.check import preflight
from narwhal.profiling.probe import cli as profile_cli
from tests.deployment.fixtures import launcher_inputs
from tests.fixtures import ROOT


def call(command, arguments):
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = command([*arguments, "--format", "json"])
    document = json.loads(stdout.getvalue())
    validate_document(document, COMMAND_RESULT)
    assert code == document["exit_code"]
    return document, stderr.getvalue()


class CommandResultTests(unittest.TestCase):
    def test_schema_is_advertised_and_future_versions_are_rejected(self):
        document, stderr = call(check_cli.main, ["--print-contract-versions"])
        self.assertEqual(document["status"], "success")
        self.assertEqual(document["operation"], "print-contract-versions")
        self.assertEqual(document["data"], manifest())
        self.assertIn("command_result", document["data"]["contracts"])
        self.assertIn("narwhal.contract-manifest", stderr)
        with self.assertRaises(ContractVersionError):
            validate_document({**document, "schema_version": 100}, COMMAND_RESULT)

    def test_each_parser_failure_produces_one_result(self):
        for command, arguments in (
            (check_cli.main, ["--unknown-option"]),
            (profile_cli.main, []),
            (engine_cli.main, ["start"]),
            (dev.main, ["dev", "ask", "--unknown-option"]),
        ):
            with self.subTest(command=command.__module__):
                document, stderr = call(command, arguments)
                self.assertEqual(document["status"], "invalid_input")
                self.assertEqual(document["exit_code"], 2)
                self.assertEqual(document["errors"][0]["code"], "invalid_arguments")
                self.assertIn("usage:", stderr)
                self.assertEqual(document["errors"][0]["stage"], "arguments")
                self.assertTrue(document["errors"][0]["field"].startswith("--"))
                self.assertNotEqual(
                    document["errors"][0]["message"], "Command arguments failed validation"
                )
                self.assertNotIn("Traceback", stderr)

    def test_missing_inputs_keep_their_code_and_operation(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = str(Path(folder) / "missing")
            for command, arguments in (
                (check_cli.main, ["--fleet", missing]),
                (profile_cli.main, ["--fleet", missing]),
                (engine_cli.main, ["check", "--run", missing]),
                (dev.main, ["dev", "ask", "--run", missing, "hello"]),
            ):
                with self.subTest(command=command.__module__):
                    document, stderr = call(command, arguments)
                    self.assertEqual(document["status"], "invalid_input")
                    self.assertEqual(document["errors"][0]["code"], "input_missing")
                    self.assertNotIn("Traceback", stderr)

    def test_local_status_of_a_degraded_fleet_exits_3(self):
        payload = {"status": "degraded", "problems": ["e0 process identity expired"]}
        with patch.object(
            local_target, "status", side_effect=lambda _: {**payload, "record": None, "checks": ()}
        ):
            document, _ = call(dev.main, ["deploy", "status", "--target", "local"])
            self.assertEqual(document["status"], "degraded")
            self.assertEqual(document["exit_code"], 3)
            self.assertEqual(document["data"]["problems"], payload["problems"])
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(dev.main(["deploy", "status", "--target", "local"]), 3)
            self.assertIn("e0 process identity expired", stdout.getvalue())

    def local_run(self, error):
        with (
            patch.object(local_target, "load", return_value=object()),
            patch.object(local_target, "run", side_effect=error),
        ):
            return call(dev.main, ["deploy", "run", "--target", "local"])

    def test_local_run_with_a_missing_runtime_package_is_invalid_input(self):
        document, stderr = self.local_run(metadata.PackageNotFoundError("vllm"))
        self.assertEqual(document["status"], "invalid_input")
        self.assertEqual(document["exit_code"], 2)
        self.assertEqual(document["errors"][0]["code"], "runtime_package_missing")
        self.assertIn("runtime package missing", stderr)

    def test_an_interrupted_local_run_names_how_to_resume(self):
        document, stderr = self.local_run(KeyboardInterrupt())
        self.assertEqual(document["status"], "interrupted")
        self.assertEqual(document["exit_code"], 130)
        stderr = io.StringIO()
        with (
            patch.object(local_target, "load", return_value=object()),
            patch.object(local_target, "run", side_effect=KeyboardInterrupt()),
            redirect_stderr(stderr),
        ):
            self.assertEqual(dev.main(["deploy", "run", "--target", "local"]), 130)
        self.assertIn("run narwhal deploy run --target local to resume", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_local_run_timeout_retains_stage_context(self):
        context = {
            "budget_seconds": 0.1,
            "elapsed_seconds": 0.12,
            "evidence": "retained.stage.json",
            "recovery": "inspect retained evidence",
        }
        error = stages.StageTimeout("preflight", context)
        error.run_stage = "verify"
        document, _ = self.local_run(error)
        self.assertEqual(document["exit_code"], 4)
        self.assertEqual(document["errors"][0]["code"], "stage_timeout")
        self.assertEqual(document["errors"][0]["stage"], "verify")
        self.assertEqual(document["errors"][0]["context"], {"helper": "preflight", **context})

    def test_engine_preparation_reports_created_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, environment = launcher_inputs(root)
            run = root / "launch"
            with patch.dict(os.environ, environment):
                document, stderr = call(engine_cli.main, ["prepare", "--out", str(run)])
            self.assertEqual(document["status"], "success")
            self.assertEqual(document["operation"], "prepare")
            plan = next(row for row in document["artifacts"] if row["kind"] == "launch")
            self.assertEqual(plan["state"], "created")
            self.assertTrue(Path(plan["path"]).is_file())
            self.assertIn("Prepared", stderr)

    def test_partial_profile_failure_reports_created_artifact_and_error(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
            cfg.profiles_path = Path(folder) / "profiles.json"

            async def fail(cfg, *args, **kwargs):
                cfg.profiles_path.write_text('{"partial": true}')
                print("e0 measured; e1 failed")
                raise RuntimeError("e1 stream ended early")

            with (
                patch.object(profile_cli.FleetConfig, "load", return_value=cfg),
                patch.object(profile_cli, "run", side_effect=fail),
            ):
                document, stderr = call(
                    profile_cli.main, ["--fleet", str(ROOT / "tests/data/fleet.json")]
                )
            self.assertEqual(document["status"], "error")
            self.assertEqual(document["exit_code"], 4)
            self.assertEqual(document["errors"][0]["code"], "operation_failed")
            states = {row["kind"]: row["state"] for row in document["artifacts"]}
            self.assertEqual(states, {"profiles": "created", "profile_samples": "missing"})
            self.assertIn("e1 failed", stderr)

    def test_preflight_failed_and_skipped_gates_have_distinct_statuses(self):
        cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
        for failed in (False, True):

            def profile_gate(cfg, report, failed=failed):
                if failed:
                    report.fail("profile mismatch")
                return object()

            with (
                patch.object(check_cli.FleetConfig, "load", return_value=cfg),
                patch.object(preflight, "gate_reach", AsyncMock(return_value={"e0", "e1"})),
                patch.object(preflight, "gate_contract", AsyncMock(return_value=set())),
                patch.object(preflight, "gate_profile", side_effect=profile_gate),
                patch.object(preflight, "gate_profile_generation", AsyncMock(return_value=set())),
                patch.object(preflight, "gate_model", AsyncMock(return_value=set())),
                patch.object(preflight, "gate_pace", AsyncMock(return_value=set())),
                patch.object(preflight, "gate_tokenize", AsyncMock()),
                patch.object(preflight, "gate_slo"),
            ):
                document, _ = call(
                    check_cli.main, ["--fleet", str(ROOT / "tests/data/fleet.json"), "--no-kv"]
                )
            self.assertEqual(document["status"], "failed_gate" if failed else "degraded")
            self.assertEqual(document["exit_code"], 1 if failed else 3)
            self.assertEqual(bool(document["data"]["failed"]), failed)
            self.assertTrue(document["data"]["skipped"])

    def test_credentials_are_redacted_from_results_and_diagnostics(self):
        secret = 'test-secret-"quoted"'

        def operation(argv):
            print(f"Failed: {secret}")
            results.set_data({"endpoint": "https://user:pass@example.org?token=querysecret"})
            raise RuntimeError("authorization Bearer bearer-secret; " + secret)

        with patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": secret}):
            document, stderr = call(lambda argv: results.invoke("test", argv, operation), [])
        rendered = json.dumps(document) + stderr
        for value in (secret, "user:pass", "querysecret", "bearer-secret"):
            self.assertNotIn(value, rendered)
        self.assertIn("REDACTED", rendered)

    def test_results_redact_every_credential_form(self):
        environment = {
            "SITE_PASSWD": "passwd-value",
            "SITE_AUTHORIZATION": "authorization-value",
            "ENGINE_SECRET_FILE": "referenced-value",
        }

        def operation(argv):
            results.set_data(
                {
                    "engineKey": "field-value",
                    "secret_env": "ENGINE_SECRET_FILE",
                    "argv": ["serve", "--api-key", "argument-value"],
                    "header": "Authorization: Basic basic-value",
                    "url": "https://example.org/x?credential=query-value",
                    "line": "NARWHAL_ENGINE_API_KEY='assigned-value' started",
                    "credentials": ["list-value"],
                    "token": 87654321,
                    "headers": [["Authorization", "Basic header-value"]],
                    "call": "connect(api_key='call-value')",
                }
            )
            return 0

        with patch.dict(os.environ, environment):
            document, _ = call(lambda argv: results.invoke("test", argv, operation), [])
        rendered = json.dumps(document)
        for value in (
            "passwd-value",
            "authorization-value",
            "referenced-value",
            "field-value",
            "argument-value",
            "basic-value",
            "query-value",
            "assigned-value",
            "list-value",
            "87654321",
            "header-value",
            "call-value",
        ):
            self.assertNotIn(value, rendered)
        self.assertEqual(document["data"]["secret_env"], "ENGINE_SECRET_FILE")
        self.assertEqual(document["data"]["argv"][:2], ["serve", "--api-key"])
        self.assertEqual(document["data"]["call"], "connect(api_key='[REDACTED]')")

    def test_results_keep_values_that_only_resemble_credentials(self):
        data = {
            "chars_per_token": 3.8,
            "max_tokens": 16,
            "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
            "devices": "0,1",
            "argv": ["serve", "--max-num-batched-tokens=8192", "--max_tokens=1"],
            "note": "a basic check passed with tokens=12/16 and chars_per_token=3.8",
            "enabled_token": True,
            "api_key": None,
        }

        def operation(argv):
            results.set_data(data)
            return 0

        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "0"}):
            document, _ = call(lambda argv: results.invoke("test", argv, operation), [])
        self.assertEqual(document["data"], data)

    def test_an_assigned_credential_is_redacted_whole_however_it_is_quoted(self):
        lines = {
            "DB_PASSWORD=pa'ss\"word1 next=1": "DB_PASSWORD=[REDACTED] next=1",
            "DB_PASSWORD='pa'ss next=1": "DB_PASSWORD=[REDACTED] next=1",
            'DB_PASSWORD="pa\\"ss" next=1': 'DB_PASSWORD="[REDACTED]" next=1',
        }

        def operation(argv):
            results.set_data({"lines": list(lines)})
            return 0

        document, _ = call(lambda argv: results.invoke("test", argv, operation), [])
        self.assertEqual(document["data"]["lines"], list(lines.values()))

    def test_redaction_preserves_wire_identifiers_and_nested_contracts(self):
        from narwhal.contracts import EFFECTIVE_CONFIG, versioned

        def operation(argv):
            results.set_data(
                versioned(
                    EFFECTIVE_CONFIG,
                    {
                        "scope": "fleet_file",
                        "source_sha256": "a" * 64,
                        "diagnostic": "credential a",
                        "credential": "a",
                    },
                )
            )
            results.record_error(
                "stage_cancelled", "credential a", stage="stage a", engine="a", field="a"
            )
            results.set_status("interrupted")
            return 130

        with patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": "a"}):
            document, _ = call(lambda argv: results.invoke("narwhal", argv, operation), [])
            inspection, _ = call(
                dev.main, ["config", "inspect", "--fleet", str(ROOT / "tests/data/fleet.json")]
            )
        self.assertEqual(document["command"], "narwhal")
        self.assertEqual(document["status"], "interrupted")
        self.assertEqual(document["operation"], "run")
        validate_document(document["data"], EFFECTIVE_CONFIG)
        self.assertEqual(document["data"]["source_sha256"], "a" * 64)
        self.assertEqual(document["data"]["scope"], "fleet_file")
        self.assertEqual(document["data"]["credential"], "[REDACTED]")
        self.assertEqual(document["data"]["diagnostic"], "credential [REDACTED]")
        self.assertEqual(document["errors"][0]["code"], "stage_cancelled")
        self.assertEqual(document["errors"][0]["stage"], "stage a")
        self.assertEqual(document["errors"][0]["engine"], "a")
        self.assertEqual(document["errors"][0]["field"], "a")
        validate_document(inspection["data"], EFFECTIVE_CONFIG)
        self.assertEqual(inspection["command"], "narwhal")
        self.assertEqual(inspection["operation"], "config inspect")
        self.assertEqual(inspection["status"], "success")

    def test_custom_credential_environment_names_are_redacted(self):
        cfg = FleetConfig.load(ROOT / "tests/data/fleet.json")
        cfg.engine_api_key_env = "FLEET_AUTH"
        with (
            patch.dict(os.environ, {"FLEET_AUTH": "custom-credential"}),
            patch.object(profile_cli.FleetConfig, "load", return_value=cfg),
            patch.object(
                profile_cli, "run", AsyncMock(side_effect=RuntimeError("custom-credential"))
            ),
        ):
            document, stderr = call(
                profile_cli.main, ["--fleet", str(ROOT / "tests/data/fleet.json")]
            )
        self.assertNotIn("custom-credential", json.dumps(document) + stderr)

    def test_inherited_subprocess_stdout_becomes_redacted_diagnostics(self):
        def operation(argv):
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('child diagnostic synthetic-secret'); "
                    "print('child stderr synthetic-secret', file=sys.stderr)",
                ],
                check=True,
            )
            return 0

        with patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": "synthetic-secret"}):
            document, stderr = call(lambda argv: results.invoke("test", argv, operation), [])
        self.assertEqual(document["status"], "success")
        self.assertIn("child diagnostic [REDACTED]", stderr)
        self.assertIn("child stderr [REDACTED]", stderr)

    def test_typed_stage_failure_preserves_recovery_context(self):
        class StageTimeout(ValueError):
            def __init__(self, message):
                super().__init__(message)
                self.stage = "check-runtime"
                self.context = {"budget_seconds": 0.1, "survivors": [], "recovery": "retry check"}

        def operation(argv):
            raise StageTimeout("runtime check deadline elapsed")

        document, _ = call(lambda argv: results.invoke("test", argv, operation), [])
        self.assertEqual(document["exit_code"], 4)
        error = document["errors"][0]
        self.assertEqual(error["code"], "stage_timeout")
        self.assertEqual(error["stage"], "check-runtime")
        self.assertEqual(error["context"]["budget_seconds"], 0.1)

    def test_json_help_completes_one_result_and_preserves_readable_help(self):
        document, stderr = call(profile_cli.main, ["--help"])
        self.assertEqual(document["status"], "success")
        self.assertIn("--format", stderr)
