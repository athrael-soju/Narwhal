import contextlib
import copy
import hashlib
import io
import json
import os
import socket
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from narwhal.backends import load
from narwhal.command import main
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.spec.inputs import InputError
from narwhal.dev import direct, downloads, launch, lifecycle, target
from narwhal.dev.cli import RETIRED
from narwhal.dev.template import _read_template
from tests.dev.instances import MODEL_BYTES, Simulated, free_port_base
from tests.fixtures import ROOT
from tools.maintenance import fleet_fixtures

INSTALLED = "direct-ernie45-03b-v1.json"


def run_cli(*argv):
    with (
        contextlib.redirect_stdout(io.StringIO()) as output,
        contextlib.redirect_stderr(io.StringIO()) as errors,
    ):
        code = main(["--format", "json", *argv])
    text = output.getvalue().strip().splitlines()
    document = json.loads(text[-1]) if text else {}
    document["stderr"] = errors.getvalue()
    return code, document


def fleet_document(local, **spec):
    return {
        "apiVersion": fleet_resource.API_VERSION,
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {"local": local, **spec},
    }


class LocalFleet(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.model = self.folder / "model.gguf"
        self.model.write_bytes(MODEL_BYTES)
        spec = copy.deepcopy(_read_template("direct-qwen35-08b-v1.json"))
        spec["model"]["sha256"] = hashlib.sha256(MODEL_BYTES).hexdigest()
        self.template = self.folder / "simulated-template.json"
        self.template.write_text(json.dumps(spec))
        self.run_dir = self.folder / "run"
        self.run_dir.mkdir(mode=0o700)
        backend = replace(load("llamacpp"), direct=Simulated)
        for patched in (
            patch.object(direct, "load_backend", return_value=backend),
            patch.object(direct, "_available_mib", return_value=64000),
        ):
            patched.start()
            self.addCleanup(patched.stop)

    def write(self, local=None, **spec):
        local = {
            "template": "../simulated-template.json",
            "engineBinary": sys.executable,
            "model": str(self.model),
            "engineCount": 2,
            "portBase": free_port_base(2),
            **(local or {}),
        }
        path = self.run_dir / target.FLEET_FILE
        path.write_text(yaml.safe_dump(fleet_document(local, **spec)))
        return path

    def stop(self):
        state = self.run_dir / "lifecycle.json"
        if state.is_file() and json.loads(state.read_text())["phase"] != "stopped":
            lifecycle.down(self.run_dir)

    def deploy(self, action, *extra):
        return run_cli("deploy", action, "--target", "local", "--run", str(self.run_dir), *extra)


class FleetFileTests(LocalFleet):
    def test_a_fleet_file_needs_only_the_template(self):
        path = self.run_dir / target.FLEET_FILE
        path.write_text(yaml.safe_dump(fleet_document({"template": INSTALLED})))
        fleet = target.load(path)
        self.assertTrue(fleet.direct)
        self.assertEqual(fleet.template, _read_template(INSTALLED))
        data = (Path(target.__file__).parent / INSTALLED).read_bytes()
        self.assertEqual(fleet.template_sha256, hashlib.sha256(data).hexdigest())

    def test_fields_of_other_targets_are_refused_with_their_local_replacement(self):
        launched_only = {"template": INSTALLED, "gpus": ["GPU-a"], "interface": "lo"}
        for document, message in (
            (
                fleet_document({"template": INSTALLED}, ssh={}),
                "spec.ssh does not apply to the local target; set spec.local",
            ),
            (fleet_document({"template": INSTALLED}, engines={}), "set spec.local.model"),
            (fleet_document({"template": INSTALLED}, timeouts={}), "spec.timeouts does not apply"),
            (fleet_document({"template": "missing"}), "no installed template is named missing"),
            (
                fleet_document({"template": INSTALLED, "templateSha256": "0" * 64}),
                "spec.local.templateSha256: the template .* now has SHA-256",
            ),
            (fleet_document(launched_only), "spec.local.gpus: the template .* starts its engines"),
            (
                fleet_document({"template": INSTALLED}, profiling={"warmupRequests": 1}),
                "spec.profiling: engines that start directly take nominal profiles",
            ),
            (
                fleet_document({"template": INSTALLED, "engineCount": 9}),
                "spec.local.engineCount must lie from 2 to 8",
            ),
            (
                fleet_document({"template": INSTALLED, "memory": {"engineMiB": 1}}),
                "set engineMiB and deviceMiB",
            ),
            (
                {**fleet_document({"template": INSTALLED}), "metadata": {"name": "x"}},
                "set metadata.name to fleet",
            ),
        ):
            path = self.run_dir / target.FLEET_FILE
            path.write_text(yaml.safe_dump(document))
            with self.subTest(message=message), self.assertRaises(InputError) as raised:
                target.load(path)
            self.assertRegex("\n".join(raised.exception.problems), message)

    def test_a_missing_fleet_file_names_init(self):
        code, result = self.deploy("plan")
        self.assertEqual(code, 2)
        self.assertIn("narwhal deploy init --target local", result["errors"][0]["message"])

    def test_other_targets_options_are_refused(self):
        for extra in (
            ["--until", "profile"],
            ["--namespace", "x"],
            ["--timeout", "5"],
            ["--reuse-from", "runs/earlier"],
            ["--concurrency", "2"],
        ):
            with self.subTest(extra=extra):
                code, result = self.deploy("run" if extra[0] != "--namespace" else "status", *extra)
                self.assertEqual(code, 2)
                self.assertIn("does not apply to --target local", result["errors"][0]["message"])
        code, result = run_cli("deploy", "run", "--fleet", "f.yaml", "--alongside", "--run", "r")
        self.assertEqual(code, 2)
        self.assertIn("--alongside", result["errors"][0]["message"])


class InitTests(LocalFleet):
    def fake_downloads(self):
        binary = self.folder / "llama-server"
        binary.write_text("")
        model = self.folder / "ERNIE.gguf"
        calls = []

        def engine(spec, accelerator, assets, get):
            calls.append(("engine", accelerator, assets))
            return "none", binary, ["llama-b12365-bin-ubuntu-x64.tar.gz"]

        def model_file(spec, assets, get):
            calls.append(("model", assets))
            return model, [spec["model"]["filename"]]

        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(downloads, "direct_engine", side_effect=engine))
        stack.enter_context(patch.object(downloads, "direct_model", side_effect=model_file))
        self.addCleanup(stack.close)
        return calls

    def test_init_writes_the_template_by_name_and_sha256_and_downloads_its_files(self):
        calls = self.fake_downloads()
        code, result = run_cli(
            "deploy",
            "init",
            "--target",
            "local",
            "--run",
            str(self.run_dir),
            "--engine-count",
            "2",
            "--accelerator",
            "none",
        )
        self.assertEqual(code, 0, result)
        path = self.run_dir / target.FLEET_FILE
        written = yaml.safe_load(path.read_text())
        data = (Path(target.__file__).parent / INSTALLED).read_bytes()
        self.assertEqual(
            written["spec"],
            {
                "local": {
                    "template": INSTALLED,
                    "templateSha256": hashlib.sha256(data).hexdigest(),
                    "engineCount": 2,
                    "accelerator": "none",
                }
            },
        )
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            result["data"]["downloaded"],
            ["llama-b12365-bin-ubuntu-x64.tar.gz", "ERNIE-4.5-0.3B-PT-Q4_K_M.gguf"],
        )
        assets = self.run_dir / "assets"
        self.assertEqual(calls, [("engine", "none", assets), ("model", assets)])
        code, result = run_cli(
            "deploy",
            "init",
            "--target",
            "local",
            "--run",
            str(self.run_dir),
            "--engine-count",
            "2",
            "--accelerator",
            "none",
        )
        self.assertEqual((code, result["data"]["status"]), (0, "reused"))
        code, result = run_cli(
            "deploy",
            "init",
            "--target",
            "local",
            "--run",
            str(self.run_dir),
            "--engine-count",
            "3",
        )
        self.assertEqual(code, 2)
        self.assertIn("differs in accelerator, engineCount", result["errors"][0]["message"])
        self.assertEqual(yaml.safe_load(path.read_text()), written)

    def test_init_writes_a_template_file_from_the_command_line_by_absolute_path(self):
        self.fake_downloads()
        previous = Path.cwd()
        os.chdir(self.folder)
        self.addCleanup(os.chdir, previous)
        code, result = run_cli(
            "deploy",
            "init",
            "--target",
            "local",
            "--run",
            "run",
            "--template",
            "./simulated-template.json",
        )
        self.assertEqual(code, 0, result)
        written = yaml.safe_load((self.run_dir / target.FLEET_FILE).read_text())
        self.assertEqual(written["spec"]["local"]["template"], str(self.template))

    def test_a_refused_init_writes_nothing_and_the_corrected_init_succeeds(self):
        calls = self.fake_downloads()
        fresh = self.run_dir / "fresh"
        for option, value, message in (
            ("--engine-count", "1", "spec.local.engineCount must lie from 2 to 8"),
            ("--port-base", "99999", "spec.local.portBase must lie from 1 to 65535"),
            ("--accelerator", "bogus", "spec.local.accelerator: the template .* pins no bogus"),
        ):
            with self.subTest(option=option):
                code, result = run_cli(
                    "deploy", "init", "--target", "local", "--run", str(fresh), option, value
                )
                self.assertEqual(code, 2, result)
                self.assertRegex(result["errors"][0]["message"], message)
                self.assertFalse(fresh.exists())
        self.assertEqual(calls, [])
        code, result = run_cli("deploy", "init", "--target", "local", "--run", str(fresh))
        self.assertEqual((code, result["data"]["status"]), (0, "written"), result)

    def test_init_refuses_the_options_of_the_other_targets(self):
        code, result = run_cli(
            "deploy", "init", "--target", "local", "--run", str(self.run_dir), "--jump", "j"
        )
        self.assertEqual(code, 2)
        self.assertIn("--jump does not apply to --target local", result["errors"][0]["message"])
        code, result = run_cli("deploy", "init", "--target", "ssh", "--template", INSTALLED)
        self.assertEqual(code, 2)
        self.assertIn("--template applies to --target local only", result["errors"][0]["message"])

    def test_an_input_refusal_names_the_subcommand_on_stderr(self):
        _, result = run_cli(
            "deploy", "init", "--target", "local", "--run", str(self.run_dir), "--jump", "j"
        )
        self.assertIn("narwhal: deploy init: --jump does not apply", result["stderr"])
        _, result = run_cli("deploy", "init", "--target", "ssh", "--template", INSTALLED)
        self.assertIn("narwhal: deploy init: --template applies to", result["stderr"])


class LocalRunTests(LocalFleet):
    def test_plan_run_status_and_down_run_the_fleet_on_the_dev_stages(self):
        self.write(slo={"ttftS": "4.5", "tpotS": "0.25"}, serving={"admission": "predictive"})
        self.addCleanup(self.stop)
        order = ("package", "engine-start", "profile", "router-start", "verify")
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["instance"], "written")
        self.assertEqual([row["stage"] for row in result["data"]["stages"]], list(order))
        self.assertTrue(all(row["runs"] for row in result["data"]["stages"]))
        self.assertFalse((self.run_dir / "instance.json").exists(), "plan writes nothing")

        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["status"], "ready")
        self.assertEqual(result["data"]["instance"], "written")
        run = Path(result["data"]["run"])
        record = run_record.read(run / launch.RECORD)
        self.assertEqual(list(record["stages"]), list(order))
        self.assertTrue(all(s["status"] == "passed" for s in record["stages"].values()))
        verified = Path(record["stages"]["verify"]["products"]["verification"]["evidence"])
        self.assertTrue((verified / "routed.json").is_file())
        router = json.loads((run / "fleet.json").read_text())
        self.assertEqual(router["slo"], {"ttft_s": 4.5, "tpot_s": 0.25})
        self.assertEqual(router["serving"]["admission"], "predictive")

        code, result = self.deploy("status")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["state"], "ready")
        self.assertEqual([row["stage"] for row in result["data"]["stages"]], list(order))
        self.assertTrue(all(row["state"] == "holds" for row in result["data"]["live"]))

        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["instance"], "reused")
        self.assertFalse(any(row["runs"] for row in result["data"]["stages"]))
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["run"], str(run))
        again = run_record.read(run / launch.RECORD)
        self.assertEqual(
            {name: entry["attempt"] for name, entry in again["stages"].items()},
            dict.fromkeys(order, 1),
        )

        with patch.object(launch._Launch, "verification_holds", return_value=None):
            code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        runs = [row["stage"] for row in result["data"]["stages"] if row["runs"]]
        self.assertEqual(runs, ["verify"])

        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["status"], "stopped")
        self.assertIn("router", result["data"]["stopped"])
        code, result = self.deploy("status")
        self.assertEqual((code, result["data"]["state"]), (0, "stopped"))

    def test_a_failed_verify_is_a_failed_gate_and_the_next_run_resumes_there(self):
        self.write()
        self.addCleanup(self.stop)
        with patch.object(launch._Launch, "verify", side_effect=ValueError("no text came back")):
            code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed_gate")
        self.assertEqual(result["data"]["failed_stage"], "verify")
        self.assertEqual(result["errors"][0]["stage"], "verify")
        code, result = self.deploy("status")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["data"]["state"], "degraded")
        self.assertIn("no text came back", result["data"]["problems"])
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("at verify", result["stderr"])
        record = run_record.read(Path(result["data"]["run"]) / launch.RECORD)
        self.assertEqual(record["stages"]["verify"]["attempt"], 2)
        self.assertEqual(record["stages"]["router-start"]["attempt"], 1)

    def test_a_changed_fleet_file_waits_for_down_then_reruns_from_package(self):
        self.write()
        self.addCleanup(self.stop)
        self.assertEqual(self.deploy("run")[0], 0)
        document = yaml.safe_load((self.run_dir / target.FLEET_FILE).read_text())
        document["spec"]["slo"] = {"ttftS": "9", "tpotS": "1"}
        (self.run_dir / target.FLEET_FILE).write_text(yaml.safe_dump(document))
        code, result = self.deploy("plan")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["data"]["instance"], "rewritten")
        self.assertIn("stop it with narwhal deploy down", result["errors"][0]["message"])
        code, result = self.deploy("run")
        self.assertEqual(code, 2, result)
        self.assertEqual(self.deploy("down")[0], 0)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["instance"], "rewritten")
        router = json.loads((Path(result["data"]["run"]) / "fleet.json").read_text())
        self.assertEqual(router["slo"]["ttft_s"], 9.0)

    def test_run_names_the_fleet_that_is_up_before_it_checks_the_ports_that_fleet_holds(self):
        path = self.write()
        port = yaml.safe_load(path.read_text())["spec"]["local"]["portBase"]
        other = self.folder / "other"
        with (
            socket.create_server(("127.0.0.1", port)),
            patch.object(lifecycle, "_started_elsewhere", return_value=[other]),
        ):
            code, result = self.deploy("run")
        self.assertEqual(code, 2, result)
        self.assertIn(f"a fleet is already up in {other}", result["errors"][0]["message"])
        self.assertFalse((self.run_dir / "instance.json").exists())

    def test_down_delete_removes_the_run_directory(self):
        self.write()
        self.addCleanup(self.stop)
        self.assertEqual(self.deploy("run")[0], 0)
        code, result = self.deploy("down", "--delete")
        self.assertEqual((code, result["data"]["status"]), (0, "removed"), result)
        self.assertFalse(self.run_dir.exists())

    def test_down_delete_removes_a_run_directory_that_init_wrote(self):
        self.write()
        (self.run_dir / "assets").mkdir()
        (self.run_dir / "assets" / "model.gguf").write_bytes(MODEL_BYTES)
        code, result = self.deploy("down", "--delete")
        self.assertEqual((code, result["data"]["status"]), (0, "removed"), result)
        self.assertFalse(self.run_dir.exists())

    def foreign_config(self, document):
        config = self.folder / "config"
        config.mkdir()
        (config / target.FLEET_FILE).write_text(yaml.safe_dump(document))
        (config / "fleet-secrets.yaml").write_text("routerToken: secret\n")
        (config / "ssh.known_hosts").write_text("h1 ssh-ed25519 AAAA\n")
        return config, sorted(path.name for path in config.iterdir())

    def test_down_delete_refuses_a_directory_with_another_targets_fleet_file(self):
        ssh = fleet_fixtures.fleet()
        ssh["spec"]["ssh"] = fleet_fixtures.ssh_section()
        for name, document, field in (
            ("ssh", ssh, "spec.ssh"),
            ("kubernetes", fleet_fixtures.fleet(), "spec.images"),
        ):
            with self.subTest(target=name):
                config, held = self.foreign_config(document)
                code, result = run_cli(
                    "deploy", "down", "--target", "local", "--run", str(config), "--delete"
                )
                self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
                message = result["errors"][0]["message"]
                self.assertIn(f"it sets {field}, which the local target does not use", message)
                self.assertIn("was not deleted", message)
                self.assertEqual(sorted(path.name for path in config.iterdir()), held)
                for path in config.iterdir():
                    path.unlink()
                config.rmdir()

    def test_down_delete_refuses_a_run_directory_holding_files_init_did_not_write(self):
        self.write()
        (self.run_dir / "fleet-secrets.yaml").write_text("routerToken: secret\n")
        (self.run_dir / "notes").mkdir()
        code, result = self.deploy("down", "--delete")
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        self.assertIn(
            "holds fleet-secrets.yaml, notes, "
            "which narwhal deploy init --target local did not write",
            result["errors"][0]["message"],
        )
        self.assertEqual(
            sorted(path.name for path in self.run_dir.iterdir()),
            ["fleet-secrets.yaml", target.FLEET_FILE, "notes"],
        )

    def test_down_delete_removes_a_run_directory_whose_first_run_failed_before_preparing(self):
        self.write()
        with lifecycle.locked(self.run_dir):
            pass
        code, result = self.deploy("down", "--delete")
        self.assertEqual(code, 0, result)
        self.assertFalse(self.run_dir.exists())

    def test_down_delete_refuses_a_lock_that_is_no_regular_file(self):
        self.write()
        (self.run_dir / "lifecycle.lock").mkdir()
        code, result = self.deploy("down", "--delete")
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        self.assertIn("holds lifecycle.lock, which", result["errors"][0]["message"])
        self.assertTrue((self.run_dir / "lifecycle.lock").is_dir())

    def test_down_delete_refuses_a_prepared_directory_with_another_targets_fleet_file(self):
        ssh = fleet_fixtures.fleet()
        ssh["spec"]["ssh"] = fleet_fixtures.ssh_section()
        (self.run_dir / target.FLEET_FILE).write_text(yaml.safe_dump(ssh))
        (self.run_dir / "instance.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "it sets spec.ssh"):
            target.down(self.run_dir, delete=True)
        self.assertTrue((self.run_dir / "instance.json").is_file())


class RouterFieldsTests(unittest.TestCase):
    def test_a_fleet_without_slo_targets_keeps_the_templates_and_sets_its_overhead(self):
        router = json.loads((ROOT / "tests/data/fleet.json").read_text())
        fleet = SimpleNamespace(spec={"slo": {"routerOverheadS": "0.2"}})
        found = target._router_fields(fleet, router)  # type: ignore[arg-type]
        self.assertEqual(
            found["slo"],
            {**router["slo"], "router_overhead_s": 0.2},
        )
        fleet = SimpleNamespace(spec={"slo": {"ttftS": "4.5", "tpotS": "0.25"}})
        found = target._router_fields(fleet, router)  # type: ignore[arg-type]
        self.assertEqual(found["slo"], {"ttft_s": 4.5, "tpot_s": 0.25})


class RetiredDevCommandTests(unittest.TestCase):
    def test_each_retired_command_names_its_replacement_and_exits_2(self):
        for action, replacement in RETIRED.items():
            with self.subTest(action=action):
                code, result = run_cli("dev", action, "--instance", "runs/mine")
                self.assertEqual(code, 2)
                self.assertEqual(result["status"], "invalid_input")
                message = result["errors"][0]["message"]
                self.assertIn(f"narwhal dev {action} is retired; run {replacement}", message)
                self.assertIn("--run runs/mine", message)
        code, result = run_cli("dev", "down", "--remove")
        self.assertIn("narwhal deploy down --target local --delete", result["errors"][0]["message"])

    def test_the_kept_commands_refuse_instance_for_run(self):
        code, result = run_cli("dev", "ask", "--instance", "runs/mine", "hello")
        self.assertEqual(code, 2)
        self.assertIn("--run runs/mine", result["errors"][0]["message"])


if __name__ == "__main__":
    unittest.main()
