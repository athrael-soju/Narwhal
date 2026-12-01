import contextlib
import hashlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from narwhal.backends.vllm.captures import handshake_policy
from narwhal.backends.vllm.dev import gguf_plugin_digests
from narwhal.backends.vllm.identity import VllmIdentity
from narwhal.backends.vllm.plan import ENGINE_TTL_S
from narwhal.backends.vllm.probe_reader import releases_peers
from narwhal.deployment import discovery, kubernetes_target, native_engine
from narwhal.deployment.attestation_contract.document import planned_launch
from narwhal.deployment.launch_engine import docker as launch_docker
from narwhal.deployment.launch_engine import plan as launch_plan
from narwhal.deployment.launch_engine import start as launch_start
from narwhal.deployment.launch_engine.check import check
from narwhal.deployment.launch_engine.checkpoint import checkpoint_status, inspect_checkpoint
from narwhal.deployment.launch_engine.plan import (
    build,
    check_model_files,
    ipc_cache_off,
    load,
    prepare,
    validate_runtime,
)
from narwhal.deployment.launch_engine.runtime import digest, regular_file_digest
from narwhal.deployment.launch_engine.start import (
    start_shared,
    validate_shared_gpu,
    validate_shared_runs,
)
from narwhal.engines.attestation import launch_digest
from tests.deployment.fixtures import (
    cuda_engine,
    engine_config_modules,
    launcher_inputs,
    patched_docker,
    runtime,
    vllm_check_output,
)

# A synthetic engine key that a test engine prints in its output.
ENGINE_KEY = "synthetic-engine-key-" + "5" * 43


class EngineLauncherTests(unittest.TestCase):
    def test_native_backend_uses_existing_engine_plan_without_an_image(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            env.pop("NARWHAL_ENGINE_IMAGE")
            env["NARWHAL_MODEL_REVISION"] = "a" * 40
            env["NARWHAL_NODE_1_ATTESTATION_URL"] = "http://192.0.2.12:8010/v1/attestation"
            run = root / "launch"
            prepare(run, env, backend="native")
            plan = load(run)
            self.assertEqual(plan["backend"], "native")
            self.assertEqual(plan["attestation_url"], env["NARWHAL_NODE_1_ATTESTATION_URL"])
            model_arg = plan["args"][plan["args"].index("--model") + 1]
            self.assertEqual(model_arg, env["NARWHAL_MODEL_DIR"])
            self.assertEqual(plan["connector"]["kv_connector"], "NixlConnector")
            self.assertFalse(plan["common"])
            output = vllm_check_output(plan, packages=plan["expected_packages"])
            with (
                patched_docker() as docker,
                patch("narwhal.deployment.stages.run") as invoke,
            ):
                invoke.return_value = subprocess.CompletedProcess([], 0, output, "")
                check(run, plan)
                docker.assert_not_called()
                self.assertEqual(invoke.call_args.args[0][0], sys.executable)
            text = (run / "checked.json").read_text()
            checked = json.loads(text)
            # write_once compares bytes, so a re-check needs this exact serialization.
            self.assertEqual(text, json.dumps(checked))
            self.assertEqual(
                list(checked),
                [
                    "plan_sha256",
                    "engine_version",
                    "prefix_caching",
                    "kv_events",
                    "ucx_version",
                    "peer_release",
                    "backend",
                    "python_executable",
                    "expected_packages",
                ],
            )
            self.assertEqual(checked["backend"], "native")
            self.assertNotIn("image_id", checked)

    def test_native_check_rejects_model_file_changed_after_preparation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            model = root / "model" / "weights.gguf"
            model.write_bytes(b"first")
            env["NARWHAL_MODEL_PATH"] = str(model)
            record = json.loads(Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).read_text())
            record["runtime"]["expected_packages"]["vllm-gguf-plugin"] = "0.0.5"
            Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
            env.pop("NARWHAL_ENGINE_IMAGE")
            env["NARWHAL_MODEL_REVISION"] = "a" * 40
            run = root / "launch"
            prepare(run, env, backend="native")
            model.write_bytes(b"changed")
            with patch("narwhal.deployment.stages.run") as invoke:
                with self.assertRaisesRegex(ValueError, "^model files changed"):
                    check(run, load(run))
                invoke.assert_not_called()

    def test_prepare_records_the_model_tree_and_checks_its_pin(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            (root / "model/model.safetensors").write_bytes(b"weights")
            tree = inspect_checkpoint(root / "model")["model_tree_sha256"]
            with self.assertRaisesRegex(ValueError, "differ from NARWHAL_MODEL_TREE_SHA256"):
                prepare(root / "refused", {**env, "NARWHAL_MODEL_TREE_SHA256": "0" * 64})
            self.assertFalse((root / "refused").exists())
            prepare(root / "launch", {**env, "NARWHAL_MODEL_TREE_SHA256": tree})
            plan = load(root / "launch")
            self.assertEqual(plan["model_tree_sha256"], tree)
            self.assertEqual(plan["model_status_sha256"], checkpoint_status(root / "model"))

    def test_two_prepares_of_one_record_attest_one_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            (root / "model/model.safetensors").write_bytes(b"weights")
            prepare(root / "first", env)
            time.sleep(0.05)
            prepare(root / "second", env)
            first, second = load(root / "first"), load(root / "second")
            # Each prepare names its own container and paths.
            self.assertNotEqual(first, second)
            contract = {"engine_version": "1.0.0"}
            image = "sha256:" + "a" * 64
            self.assertEqual(
                launch_digest(contract, planned_launch(first, image)),
                launch_digest(contract, planned_launch(second, image)),
            )

    def test_a_launch_plan_keys_its_digest_of_the_credential_environment(self):
        for backend in ("container", "native"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                if backend == "native":
                    env.pop("NARWHAL_ENGINE_IMAGE")
                    env["NARWHAL_MODEL_REVISION"] = "a" * 40
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env, backend=backend)
                plan = load(run)
                environment = run / launch_plan.env_file_name(plan)
                text = environment.read_text()
                self.assertIn("=engine-only-secret\n", text)
                salt = run / launch_plan.ENV_SALT
                self.assertEqual(salt.stat().st_mode & 0o777, 0o600)
                self.assertEqual(len(salt.read_bytes()), 32)
                self.assertRegex(plan["env_sha256"], "^hmac-sha256:[0-9a-f]{64}$")
                # Rebuilding the environment from a guessed key matches no digest in either
                # copy of the plan, the right guess included.
                for copy in (run / "launch.json", run / "hook/launch.json"):
                    for guess in ("engine-secret", "engine-only-secret", "changeme"):
                        guessed = text.replace("engine-only-secret", guess).encode()
                        self.assertNotIn(hashlib.sha256(guessed).hexdigest(), copy.read_text())
                environment.write_text(text.replace("engine-only-secret", "rotated"))
                with self.assertRaisesRegex(ValueError, "engine environment changed"):
                    load(run)

    def test_a_plan_from_an_earlier_version_keeps_its_unkeyed_environment_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = json.loads((run / "launch.json").read_text())
            plan["env_sha256"] = digest(run / "container.env")
            (run / "launch.json").write_text(json.dumps(plan))
            (run / launch_plan.ENV_SALT).unlink()
            self.assertEqual(load(run)["env_sha256"], plan["env_sha256"])
            (run / "container.env").write_text("CHANGED=1\n")
            with self.assertRaisesRegex(ValueError, "engine environment changed"):
                load(run)

    def test_check_refuses_a_status_change_that_keeps_the_content(self):
        for change in ("chmod", "hard link"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                weights = root / "model/model.safetensors"
                weights.write_bytes(b"weights")
                run = root / "launch"
                prepare(run, env)
                # Step past the file system's timestamp granularity.
                time.sleep(0.05)
                if change == "chmod":
                    weights.chmod(0o600)
                else:
                    os.link(weights, root / "linked.safetensors")
                with (
                    patched_docker() as docker,
                    self.assertRaisesRegex(ValueError, "^model files changed"),
                ):
                    check(run, load(run))
                docker.assert_not_called()

    def test_start_and_native_starts_refuse_model_files_changed_after_the_check(self):
        for native in (False, True):
            with self.subTest(native=native), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                if native:
                    env.pop("NARWHAL_ENGINE_IMAGE")
                    env["NARWHAL_MODEL_REVISION"] = "a" * 40
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env, backend="native" if native else "container")
                plan = load(run)
                output = vllm_check_output(plan, packages=plan["expected_packages"])
                image = json.dumps([{"Id": env.get("NARWHAL_ENGINE_IMAGE")}])
                with (
                    patched_docker(side_effect=[image, output]) as docker,
                    patch("narwhal.deployment.stages.run") as invoke,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    invoke.return_value = subprocess.CompletedProcess([], 0, output, "")
                    check(run, plan)
                    (root / "model/model.safetensors").write_bytes(b"weights")
                    with self.assertRaisesRegex(ValueError, "^model files changed"):
                        if native:
                            native_engine._checked_plan(run, plan)
                        else:
                            launch_start._create_container(run, plan)
                    self.assertFalse((run / "container.id").exists())
                    self.assertLessEqual(docker.call_count, 2)
                if native:
                    # start-native refuses the plan before it reads the GPU or starts a process.
                    with (
                        patch.object(native_engine, "own_gpu", return_value="GPU-1"),
                        patch.object(native_engine, "_memory_fraction", return_value=0.5),
                        patch.object(native_engine, "_ports_free"),
                        patch.object(native_engine, "gpu_memory") as memory,
                        patch.object(native_engine.subprocess, "Popen") as popen,
                        self.assertRaisesRegex(ValueError, "^model files changed"),
                    ):
                        native_engine.start_each([run], ready_seconds=30)
                    memory.assert_not_called()
                    popen.assert_not_called()
                    self.assertFalse((run / "native-start.json").exists())

    def test_a_container_model_dir_link_out_of_the_mount_is_refused_and_native_follows_it(self):
        for native in (False, True):
            with self.subTest(native=native), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                blob = root / "blobs/weights"
                blob.parent.mkdir()
                blob.write_bytes(b"weights")
                (root / "model/model.safetensors").symlink_to(blob)
                if native:
                    env.pop("NARWHAL_ENGINE_IMAGE")
                    env["NARWHAL_MODEL_REVISION"] = "a" * 40
                    with contextlib.redirect_stdout(io.StringIO()):
                        prepare(root / "launch", env, backend="native")
                    tree = inspect_checkpoint(root / "model", contained=False)
                    self.assertEqual(
                        load(root / "launch")["model_tree_sha256"], tree["model_tree_sha256"]
                    )
                    continue
                # The container mounts only the model directory, so it cannot load the link.
                with self.assertRaisesRegex(ValueError, "resolves outside the model directory"):
                    prepare(root / "launch", env)
                self.assertFalse((root / "launch").exists())

    def test_check_refuses_a_container_model_file_replaced_by_a_link_out_of_the_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            weights = root / "model/model.safetensors"
            weights.write_bytes(b"weights")
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            elsewhere = root / "elsewhere.safetensors"
            elsewhere.write_bytes(b"weights")
            weights.unlink()
            weights.symlink_to(elsewhere)
            with (
                patched_docker() as docker,
                self.assertRaisesRegex(ValueError, "resolves outside the model directory"),
            ):
                check(run, load(run))
            docker.assert_not_called()

    def test_a_container_link_that_climbs_out_of_the_mount_and_back_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            (root / "model/real").write_bytes(b"weights")
            loop = root / "model/loop"
            # On the host, ../model/real names model/real. Under /model it names /model/real.
            loop.symlink_to("../model/real")
            message = "outside the model directory as a mount sees it: loop"
            with self.assertRaisesRegex(ValueError, message):
                prepare(root / "launch", env)
            self.assertFalse((root / "launch").exists())
            loop.unlink()
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            loop.symlink_to("../model/real")
            with patched_docker() as docker, self.assertRaisesRegex(ValueError, message):
                check(run, load(run))
            docker.assert_not_called()
            native = dict(env, NARWHAL_MODEL_REVISION="a" * 40)
            native.pop("NARWHAL_ENGINE_IMAGE")
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(root / "native", native, backend="native")

    def test_check_refuses_a_fifo_swapped_in_after_preparation_without_blocking(self):
        def container(root, env):
            weights = root / "model/model.safetensors"
            weights.write_bytes(b"weights")
            return env, "container", weights, "not a regular file: model.safetensors"

        def native(root, env):
            # The model file sits in a snapshot outside the model directory, as on narwhal dev.
            snapshot = root / "snapshot"
            snapshot.mkdir()
            weights = snapshot / "weights.gguf"
            weights.write_bytes(b"gguf")
            record = json.loads(Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).read_text())
            record["runtime"]["expected_packages"]["vllm-gguf-plugin"] = "0.0.5"
            Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
            env.pop("NARWHAL_ENGINE_IMAGE")
            env.update(NARWHAL_MODEL_PATH=str(weights), NARWHAL_MODEL_REVISION="a" * 40)
            return env, "native", weights, "native model file changed after launch preparation"

        for layout in (container, native):
            with self.subTest(layout.__name__), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                env, backend, weights, message = layout(root, launcher_inputs(root)[1])
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env, backend=backend)
                weights.unlink()
                os.mkfifo(weights)
                outcome = {}

                def refuse(run=run, outcome=outcome):
                    try:
                        check(run, load(run))
                    except ValueError as error:
                        outcome["error"] = str(error)

                with patched_docker() as docker, patch("narwhal.deployment.stages.run") as invoke:
                    worker = threading.Thread(target=refuse, daemon=True)
                    worker.start()
                    worker.join(10)
                    # Opening the FIFO for reading would block until a writer opened it.
                    self.assertFalse(worker.is_alive(), "check blocked on the FIFO")
                docker.assert_not_called()
                invoke.assert_not_called()
                self.assertRegex(outcome.get("error", ""), message)

    def test_check_refuses_model_files_replaced_after_preparation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            weights = root / "model/model.safetensors"
            weights.write_bytes(b"weights")
            run = root / "launch"
            prepare(run, env)
            plan = load(run)
            # Other weights of the same size, under the same name.
            replacement = root / "replacement"
            replacement.write_bytes(b"WEIGHTS")
            replacement.replace(weights)
            with (
                patched_docker() as docker,
                self.assertRaisesRegex(ValueError, "^model files changed after launch preparation"),
            ):
                check(run, plan)
            docker.assert_not_called()
            with self.assertRaisesRegex(ValueError, "holds no model file digests"):
                check(run, {k: v for k, v in plan.items() if k != "model_status_sha256"})

    def test_a_native_model_file_outside_the_model_dir_joins_the_tree(self):
        trees = []
        for content in (b"first", b"second"):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                snapshot = root / "snapshot"
                snapshot.mkdir()
                (snapshot / "weights.gguf").write_bytes(content)
                env.pop("NARWHAL_ENGINE_IMAGE")
                env["NARWHAL_MODEL_PATH"] = str(snapshot / "weights.gguf")
                env["NARWHAL_MODEL_REVISION"] = "a" * 40
                record = json.loads(Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).read_text())
                record["runtime"]["expected_packages"]["vllm-gguf-plugin"] = "0.0.5"
                Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
                directory = inspect_checkpoint(root / "model")["model_tree_sha256"]
                # The pin names the model directory's digest, as discovery computes it.
                env["NARWHAL_MODEL_TREE_SHA256"] = directory
                prepare(root / "launch", env, backend="native")
                trees.append(load(root / "launch")["model_tree_sha256"])
        self.assertNotEqual(trees[0], trees[1])
        self.assertNotIn(directory, trees)

    def test_a_native_model_path_outside_the_model_dir_must_be_a_regular_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            model = root / "plan"
            model.mkdir()
            (model / "config.json").write_text("{}")
            fifo = root / "weights.gguf"
            os.mkfifo(fifo)
            plan = {"backend": "native", "model_dir": str(model), "model_path": str(fifo)}
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                launch_plan.model_files(plan)

    def test_native_gguf_keeps_snapshot_path_for_sidecar_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            blobs = root / "blobs"
            blobs.mkdir()
            weights = blobs / "weights"
            weights.write_bytes(b"gguf")
            snapshot = root / "snapshot"
            snapshot.mkdir()
            model = snapshot / "weights.gguf"
            model.symlink_to(weights)
            (snapshot / "mmproj-F16.gguf").write_bytes(b"projector")
            env["NARWHAL_MODEL_PATH"] = str(model)
            env["NARWHAL_MODEL_REVISION"] = "a" * 40
            record = json.loads(Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).read_text())
            record["runtime"]["expected_packages"]["vllm-gguf-plugin"] = "0.0.5"
            Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
            plan, _ = build(record, env, root / "launch", backend="native")
            self.assertEqual(plan["model_path"], str(model))
            self.assertEqual(plan["args"][plan["args"].index("--model") + 1], str(model))

    def test_prepare_reads_a_model_file_once(self):
        def container(root):
            _, env, model = self.gguf_inputs(root)
            return env, model, "container"

        def native_snapshot(root):
            # A Hugging Face snapshot links each file to a blob outside the model directory.
            _, env, weights = self.gguf_inputs(root)
            blob = root / "blobs/weights"
            blob.parent.mkdir()
            weights.rename(blob)
            snapshot = root / "snapshot"
            snapshot.mkdir()
            (snapshot / "weights.gguf").symlink_to(blob)
            # The model directory is a tokenizer snapshot with the same layout.
            config = root / "model/config.json"
            config.rename(blob.parent / "config")
            config.symlink_to(Path("../blobs/config"))
            env.pop("NARWHAL_ENGINE_IMAGE")
            env["NARWHAL_MODEL_PATH"] = str(snapshot / "weights.gguf")
            env["NARWHAL_MODEL_REVISION"] = "a" * 40
            return env, blob, "native"

        opened: list[Path] = []
        real_os_open, real_io_open = os.open, io.open

        def os_open(path, *args, **kwargs):
            opened.append(Path(path).resolve())
            return real_os_open(path, *args, **kwargs)

        def io_open(path, *args, **kwargs):
            if not isinstance(path, int):
                opened.append(Path(path).resolve())
            return real_io_open(path, *args, **kwargs)

        for layout in (container, native_snapshot):
            with self.subTest(layout.__name__), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                env, weights, backend = layout(root)
                opened.clear()
                with (
                    patch("os.open", os_open),
                    patch("io.open", io_open),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    prepare(root / "launch", env, backend=backend)
                self.assertEqual(opened.count(weights), 1)
                plan = load(root / "launch")
                self.assertEqual(plan["model_sha256"], env["NARWHAL_MODEL_SHA256"])
                check_model_files(plan)

    def gguf_inputs(
        self, root: Path, pins: dict[str, str] | None = None
    ) -> tuple[dict, dict[str, str], Path]:
        record, env = launcher_inputs(root)
        model = root / "model" / "weights.gguf"
        model.write_bytes(b"gguf")
        record["runtime"]["expected_packages"]["vllm-gguf-plugin"] = "0.0.5"
        record["runtime"].update(pins or {})
        Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
        env.update(
            NARWHAL_MODEL_PATH=str(model),
            NARWHAL_MODEL_SHA256=hashlib.sha256(b"gguf").hexdigest(),
        )
        return record, env, model

    def test_container_gguf_launch_serves_the_pinned_file_from_the_model_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env, model = self.gguf_inputs(root)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            self.assertEqual(plan["args"][plan["args"].index("--model") + 1], "/model/weights.gguf")
            self.assertIn(
                f"type=bind,src={(root / 'model').resolve()},dst=/model,readonly", plan["common"]
            )
            self.assertEqual(plan["model_path"], str(model))
            self.assertEqual(plan["model_sha256"], env["NARWHAL_MODEL_SHA256"])

    def test_runtime_check_compares_the_image_plugin_with_the_pinned_digests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plugin = root / "site-packages" / "vllm_gguf_plugin"
            (plugin / "ops").mkdir(parents=True)
            (plugin / "__init__.py").write_text("qualified = True\n")
            (plugin / "ops" / "kernels.py").write_text("pass\n")
            (plugin / "_C_gguf.abi3.so").write_bytes(b"extension")
            pins = gguf_plugin_digests(plugin)
            _, env, _ = self.gguf_inputs(root, pins)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            self.assertEqual(plan["runtime_pins"], pins)
            modules = {
                "vllm.config": ModuleType("vllm.config"),
                "vllm.distributed.kv_transfer.kv_connector.factory": ModuleType("factory"),
                "vllm.version": ModuleType("vllm.version"),
                "transformers": ModuleType("transformers"),
                **engine_config_modules(),
            }
            modules["vllm.config"].KVTransferConfig = Mock()
            connector = type("NixlConnector", (), {"__module__": "nixl"})
            factory = Mock(**{"get_connector_class.return_value": connector})
            modules[
                "vllm.distributed.kv_transfer.kv_connector.factory"
            ].KVConnectorFactory = factory
            modules["vllm.version"].__version__ = "0.29.0"
            modules["transformers"].AutoTokenizer = Mock()
            distribution = Mock(**{"locate_file.return_value": plugin})

            def execute_check(command, directory, log):
                if command[0] == "image":
                    return json.dumps([{"Id": plan["image"]}])
                index = command.index("-c")
                with (
                    patch.dict(sys.modules, modules),
                    patch.object(sys, "argv", ["-c", *command[index + 2 :]]),
                    patch("importlib.metadata.version", plan["expected_packages"].__getitem__),
                    patch("importlib.metadata.distribution", return_value=distribution),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    exec(command[index + 1], {})
                return output.getvalue()

            # Wheel sources in place of the qualified revision fail the check.
            (plugin / "ops" / "kernels.py").write_text("wheel = True\n")
            with (
                patched_docker(side_effect=execute_check),
                self.assertRaisesRegex(AssertionError, "GGUF plugin files differ"),
            ):
                check(run, plan)
            self.assertFalse((run / "checked.json").exists())
            (plugin / "ops" / "kernels.py").write_text("pass\n")
            with (
                patched_docker(side_effect=execute_check),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                check(run, plan)
            self.assertTrue((run / "checked.json").exists())

    def test_runtime_check_requires_the_plugin_record_for_pinned_digests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pins = {"gguf_plugin_python_sha256": "5" * 64, "gguf_plugin_extension_sha256": "6" * 64}
            _, env, _ = self.gguf_inputs(root, pins)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            image = json.dumps([{"Id": env["NARWHAL_ENGINE_IMAGE"]}])
            for plugin in (None, {**pins, "gguf_plugin_python_sha256": "7" * 64}):
                with (
                    self.subTest(plugin=plugin),
                    patched_docker(side_effect=[image, vllm_check_output(plan, plugin=plugin)]),
                    self.assertRaisesRegex(ValueError, "GGUF plugin files differ"),
                ):
                    check(run, plan)

    def test_gguf_plugin_digests_come_in_pairs(self):
        for pins in (
            {"gguf_plugin_python_sha256": "5" * 64},
            {"gguf_plugin_python_sha256": "5" * 64, "gguf_plugin_extension_sha256": "short"},
        ):
            with self.subTest(pins=pins), self.assertRaisesRegex(ValueError, "must both be"):
                validate_runtime({**runtime(), **pins})

    def test_container_checkpoint_launch_names_no_model_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            self.assertEqual(plan["args"][plan["args"].index("--model") + 1], "/model")
            self.assertNotIn("model_path", plan)
            self.assertNotIn("model_sha256", plan)

    def test_container_gguf_preparation_requires_a_pinned_file_in_the_model_directory(self):
        def unpinned(root, env, model):
            del env["NARWHAL_MODEL_SHA256"]

        def mismatched(root, env, model):
            env["NARWHAL_MODEL_SHA256"] = "0" * 64

        def outside(root, env, model):
            other = root / "weights.gguf"
            other.write_bytes(b"gguf")
            env["NARWHAL_MODEL_PATH"] = str(other)

        def linked(root, env, model):
            target = root / "blob"
            model.rename(target)
            model.symlink_to(target)

        def missing(root, env, model):
            model.unlink()

        def parent_segment(root, env, model):
            other = root / "weights.gguf"
            other.write_bytes(b"gguf")
            env["NARWHAL_MODEL_PATH"] = str(root / "model" / ".." / "weights.gguf")

        def not_gguf(root, env, model):
            other = root / "model" / "weights.bin"
            model.rename(other)
            env["NARWHAL_MODEL_PATH"] = str(other)

        def plugin_unpinned(root, env, model):
            source = Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"])
            record = json.loads(source.read_text())
            del record["runtime"]["expected_packages"]["vllm-gguf-plugin"]
            source.write_text(json.dumps(record))

        for change, message in (
            (unpinned, "set NARWHAL_MODEL_SHA256"),
            (mismatched, "differs from NARWHAL_MODEL_SHA256"),
            (outside, "NARWHAL_MODEL_PATH must name a file in NARWHAL_MODEL_DIR"),
            (linked, "not a symbolic link"),
            (missing, "NARWHAL_MODEL_PATH must name a file in NARWHAL_MODEL_DIR"),
            (parent_segment, "NARWHAL_MODEL_PATH must name a file in NARWHAL_MODEL_DIR"),
            (not_gguf, "vLLM launches take a model directory or a .gguf model file"),
            (plugin_unpinned, "requires a pinned vllm-gguf-plugin"),
        ):
            with self.subTest(change.__name__), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env, model = self.gguf_inputs(root)
                change(root, env, model)
                run = root / "launch"
                with self.assertRaisesRegex(ValueError, message):
                    prepare(run, env)
                self.assertFalse(run.exists())

    def test_container_gguf_path_may_pass_through_a_subdirectory_segment(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env, _ = self.gguf_inputs(root)
            (root / "model" / "sub").mkdir()
            env["NARWHAL_MODEL_PATH"] = str(root / "model" / "sub" / ".." / "weights.gguf")
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            self.assertEqual(plan["args"][plan["args"].index("--model") + 1], "/model/weights.gguf")
            self.assertEqual(plan["model_path"], str(root / "model" / "weights.gguf"))

    def test_native_model_directory_refuses_a_model_file_pin(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            env.pop("NARWHAL_ENGINE_IMAGE")
            env.update(NARWHAL_MODEL_REVISION="a" * 40, NARWHAL_MODEL_SHA256="9" * 64)
            with self.assertRaisesRegex(ValueError, "NARWHAL_MODEL_SHA256 pins a model file"):
                prepare(root / "launch", env, backend="native")

    def test_start_waits_for_health_only_when_given_ready_seconds(self):
        plan = {"role": "engine-1"}
        for ready, waits in ((None, []), (30, [30])):
            run = Path(tempfile.mkdtemp())
            waited = Mock()
            with (
                self.subTest(ready=ready),
                patch.object(launch_start, "_create_container", return_value="cid"),
                patch.object(launch_start, "docker", return_value="2026-01-01T00:00:00Z"),
                patch.object(launch_start, "record_container_start"),
                patch.object(launch_start, "wait_ready", waited),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                launch_start.start(run, plan, ready)
            self.assertEqual([call.args[3] for call in waited.call_args_list], waits)

    def wait_ready(self, states, metrics_start):
        """Run `wait_ready` against a container whose inspections return `states` in turn.

        The endpoint's /metrics names `metrics_start` as its process start.
        """
        plan = {"role": "engine-1", "endpoint": "http://127.0.0.1:8001"}
        inspected = iter(states)
        clock = iter(range(1000))

        def docker(command, run, log, **kwargs):
            return json.dumps(next(inspected))

        def urlopen(request, timeout):
            url = request if isinstance(request, str) else request.full_url
            response = MagicMock()
            response.__enter__.return_value.status = 200
            body = f"process_start_time_seconds {metrics_start}\n".encode()
            response.__enter__.return_value.read.return_value = body
            self.assertTrue(url.endswith(("/health", "/metrics")), url)
            return response

        with (
            patch.object(launch_start, "docker", side_effect=docker),
            patch.object(
                launch_start,
                "container_output",
                return_value="OSError: [Errno 98] Address already in use",
            ),
            patch.object(launch_start, "urlopen", side_effect=urlopen),
            patch.object(launch_start, "launch_headers", return_value=None, create=True),
            patch.object(
                launch_start, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=Mock())
            ),
        ):
            launch_start.wait_ready(Path("/unused"), plan, "cid", 5)

    def test_an_exited_engine_names_its_own_exception_last(self):
        # vLLM's worker error, then the API server's wrapper and a shutdown warning.
        logs = "\n".join(
            [
                "(Worker pid=7) narwhal: GPU 0 has 19.9 GiB free of 160.5 GiB requested; waiting",
                "(Worker pid=7) ERROR 11-30 14:52:20 [multiproc_executor.py:944] ValueError: Free "
                "memory on device cuda:0 (18.66/178.35 GiB) on startup is less than desired",
                "(APIServer pid=6) RuntimeError: Engine core initialization failed. See root cause "
                "above. Failed core proc(s): {}",
                "/usr/lib/python3.12/multiprocessing/resource_tracker.py:254: UserWarning: "
                "resource_tracker: There appear to be 1 leaked shared_memory objects",
                "  warnings.warn('resource_tracker: There appear to be %d '",
            ]
        )
        self.assertEqual(
            launch_start.exit_cause(logs),
            "ValueError: Free memory on device cuda:0 (18.66/178.35 GiB) on startup is less "
            "than desired",
        )
        self.assertEqual(launch_start.exit_cause("engine stopped\n"), "")

    def test_start_accepts_health_only_from_the_containers_own_process(self):
        running = {"Running": True, "StartedAt": "2026-01-01T00:10:00Z"}
        # 2026-01-01T00:10:00Z, the container's start.
        self.wait_ready([running] * 2, 1767226200.4)
        # An engine left from an earlier start answers on the port with its own process start.
        with self.assertRaisesRegex(ValueError, "another process holds the engine port"):
            self.wait_ready([running] * 20, 1767225000.0)
        # The container exits after the old process answered: its exit is the failure.
        exited = {"Running": False, "ExitCode": 1}
        with self.assertRaisesRegex(ValueError, "container exited 1: OSError: .Errno 98"):
            self.wait_ready([running, exited], 1767226200.4)

    def container_output(self, stdout, status=0):
        """Read `docker logs` of a launch whose environment holds the engine key.

        The command prints `stdout` and exits with `status`. Return the text and the command.
        """
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "container.env").write_text(f"VLLM_API_KEY={ENGINE_KEY}\n")
            result = subprocess.CompletedProcess([], status, stdout=stdout.encode())
            with patch.object(launch_docker.subprocess, "run", return_value=result) as docker:
                text = launch_docker.container_output(
                    run, {"engine": "vllm", "backend": "container"}, "cid", "--tail", "200"
                )
        return text, docker.call_args.args[0]

    def test_container_output_redacts_the_engine_key(self):
        text, command = self.container_output(f"vllm serve --api-key {ENGINE_KEY}\nready\n")
        self.assertEqual(text, "vllm serve --api-key [REDACTED]\nready\n")
        self.assertEqual(command, ["docker", "logs", "--tail", "200", "cid"])

    def test_a_failed_container_output_read_names_its_last_line_redacted(self):
        with self.assertRaisesRegex(ValueError, r"^docker logs exited 1: key \[REDACTED\]$"):
            self.container_output(f"key {ENGINE_KEY}\n", status=1)

    def test_an_exited_engine_fails_its_start_with_its_output_redacted(self):
        plan = {"role": "engine-1", "endpoint": "http://127.0.0.1:8001"}
        exited = json.dumps({"Running": False, "ExitCode": 1})
        with (
            patch.object(launch_start, "docker", return_value=exited),
            patch.object(
                launch_docker.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, stdout=f"ValueError: bad key {ENGINE_KEY}\n".encode()
                ),
            ),
            patch.dict(os.environ, {launch_plan.API_KEY_ENV: ENGINE_KEY}),
            self.assertRaises(ValueError) as failed,
        ):
            launch_start.wait_ready(Path("/unused"), plan, "cid", 5)
        self.assertNotIn(ENGINE_KEY, str(failed.exception))
        self.assertIn("ValueError: bad key [REDACTED]", str(failed.exception))

    def test_logs_prints_the_recorded_containers_output_redacted(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "container.env").write_text(f"VLLM_API_KEY={ENGINE_KEY}\n")
            (run / "container.id").write_text("c" * 64 + "\n")
            result = subprocess.CompletedProcess([], 0, stdout=f"--api-key {ENGINE_KEY}\n".encode())
            with (
                patch.object(launch_docker.subprocess, "run", return_value=result) as docker,
                contextlib.redirect_stdout(io.StringIO()) as printed,
            ):
                launch_start.print_output(run, {"engine": "vllm", "backend": "container"})
        self.assertEqual(printed.getvalue(), "--api-key [REDACTED]\n")
        self.assertEqual(docker.call_args.args[0], ["docker", "logs", "--tail", "200", "c" * 64])

    def test_container_check_and_start_refuse_a_symlink_swapped_in_after_preparation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env, model = self.gguf_inputs(root)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            image = json.dumps([{"Id": env["NARWHAL_ENGINE_IMAGE"]}])
            with (
                patched_docker(side_effect=[image, vllm_check_output(plan)]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                check(run, plan)
            # The identical bytes now live outside the directory the container mounts.
            outside = root / "outside.gguf"
            model.rename(outside)
            model.symlink_to(outside)
            self.assertEqual(digest(model), plan["model_sha256"])
            with patched_docker() as docker:
                with self.assertRaisesRegex(ValueError, "model file changed after launch"):
                    check(run, plan)
                with self.assertRaisesRegex(ValueError, "model file changed; prepare a fresh"):
                    launch_start.start(run, plan)
                docker.assert_not_called()
            self.assertFalse((run / "container.id").exists())

    def test_container_check_and_start_refuse_a_model_file_changed_after_preparation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env, model = self.gguf_inputs(root)
            run = root / "launch"
            with contextlib.redirect_stdout(io.StringIO()):
                prepare(run, env)
            plan = load(run)
            image = json.dumps([{"Id": env["NARWHAL_ENGINE_IMAGE"]}])
            with (
                patched_docker(side_effect=[image, vllm_check_output(plan)]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                check(run, plan)
            model.write_bytes(b"changed")
            with patched_docker() as docker:
                with self.assertRaisesRegex(ValueError, "^model files changed after launch"):
                    check(run, plan)
                with self.assertRaisesRegex(ValueError, "^model files changed after launch"):
                    launch_start.start(run, plan)
                docker.assert_not_called()
            self.assertFalse((run / "container.id").exists())

    def test_linear_convolution_layers_hold_a_conv_state(self):
        from narwhal.deployment.launch_engine.plan import model_conv_state_layers

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config.json").write_text(
                json.dumps(
                    {
                        "text_config": {
                            "linear_conv_kernel_dim": 4,
                            "layer_types": ["linear_attention", "full_attention"],
                        }
                    }
                )
            )
            self.assertTrue(model_conv_state_layers(root))

    def test_plan_supplies_model_devices_ports_and_connector_without_access_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            record, env = launcher_inputs(Path(folder))
            plan, values = build(record, env, Path(folder) / "launch")
            self.assertIn("vllm.entrypoints.openai.api_server", plan["args"])
            self.assertEqual(plan["connector"]["kv_role"], "kv_both")
            self.assertEqual(plan["connector"]["kv_connector_extra_config"]["backends"], ["UCX"])
            self.assertIs(
                plan["connector"]["kv_connector_extra_config"]["enforce_handshake_compat"], True
            )
            self.assertEqual(values["VLLM_NIXL_SIDE_CHANNEL_HOST"], env["NARWHAL_NODE_1_IP"])
            self.assertEqual(values["UCX_TLS"], "tcp,sm,self,rocm")
            self.assertEqual(values["ROCR_VISIBLE_DEVICES"], "0,1")
            self.assertNotIn("--no-enable-prefix-caching", plan["args"])
            self.assertEqual(values["VLLM_API_KEY"], "engine-only-secret")
            self.assertNotIn("management-only-secret", json.dumps([plan, values]))
            self.assertNotIn("engine-only-secret", json.dumps(plan))

    def test_runtime_backend_selects_the_engine_launcher(self):
        with tempfile.TemporaryDirectory() as folder:
            record, env = launcher_inputs(Path(folder))
            self.assertNotIn("engine", build(record, env, Path(folder) / "default")[0])
            record["runtime"]["backend"] = "vllm"
            plan, _ = build(record, env, Path(folder) / "named")
            self.assertEqual(plan["engine"], "vllm")
            record["runtime"]["backend"] = "missing"
            with self.assertRaisesRegex(ValueError, "unknown engine backend 'missing'"):
                build(record, env, Path(folder) / "missing")

    def test_colocated_cuda_engines_share_the_host_pid_namespace(self):
        for visible, shared, gpu_tls, cache in (
            ("0,1,2", True, "cuda", None),
            ("0,1,2", True, "cuda", "n"),
            ("0", False, "cuda", "n"),
            ("0,1,2", True, "cuda_copy", "n"),
        ):
            with (
                self.subTest(visible=visible, gpu_tls=gpu_tls, cache=cache),
                tempfile.TemporaryDirectory() as folder,
            ):
                record, env = launcher_inputs(Path(folder))
                cuda_engine(record, visible=visible)
                record["transfer"]["gpu_tls"] = gpu_tls
                if cache is not None:
                    record["runtime"]["environment"]["UCX_CUDA_IPC_CACHE"] = cache
                plan, values = build(record, env, Path(folder) / "launch")
                pid = (
                    plan["common"][plan["common"].index("--pid") + 1]
                    if "--pid" in plan["common"]
                    else None
                )
                # Only CUDA IPC needs the engines of one host in one PID namespace.
                ipc = shared and gpu_tls == "cuda"
                self.assertEqual(pid, "host" if ipc else None)
                # CUDA IPC peers with the IPC cache off evict a stopped engine after the TTL.
                extra = plan["connector"]["kv_connector_extra_config"]
                self.assertIs(plan["cuda_ipc_peers"], ipc)
                self.assertEqual(
                    extra.get("engine_ttl"), ENGINE_TTL_S if ipc and cache == "n" else None
                )
                self.assertEqual(values.get("UCX_CUDA_IPC_CACHE"), cache)
                transfer_config = json.loads(
                    plan["args"][plan["args"].index("--kv-transfer-config") + 1]
                )
                self.assertEqual(transfer_config, plan["connector"])

    def test_engine_configuration_files_reach_the_hook_and_the_plan(self):
        files = {"engine.yaml": "kv_transfer_timeout_ms: 30000\n"}

        def config_files(self, record, directory):
            return files, ["--config", f"{directory}/engine.yaml"]

        launcher = type(launch_plan.launcher())
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(launcher, "config_files", config_files),
        ):
            _, env = launcher_inputs(Path(folder))
            run = Path(folder) / "plan"
            prepare(run, env)
            plan = load(run)
            self.assertEqual(plan["args"][-2:], ["--config", "/narwhal-hooks/engine.yaml"])
            self.assertEqual(plan["config_files"], files)
            hooked = run / "hook/engine.yaml"
            self.assertEqual(hooked.read_text(), files["engine.yaml"])
            self.assertEqual(hooked.stat().st_mode & 0o777, 0o644)
            self.assertIsNone(launch_plan.config_files_changed(run, plan))
            hooked.chmod(0o600)
            hooked.write_text("kv_transfer_timeout_ms: 1\n")
            self.assertEqual(launch_plan.config_files_changed(run, plan), "engine.yaml")
        for name in ("launch.json", "../engine.yaml", ".hidden", "a/b"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:

                def named(self, record, directory, name=name):
                    return {name: "x"}, []

                record, env = launcher_inputs(Path(folder))
                with (
                    patch.object(launcher, "config_files", named),
                    self.assertRaisesRegex(
                        ValueError,
                        "must start with an ASCII letter or digit, contain only ASCII "
                        "letters, digits, '.', '_' or '-', and differ from launch.json, "
                        "launch_engine.py or sitecustomize.py",
                    ),
                ):
                    build(record, env, Path(folder) / "launch")

    def test_a_launch_without_configuration_files_records_none(self):
        with tempfile.TemporaryDirectory() as folder:
            record, env = launcher_inputs(Path(folder))
            plan, _ = build(record, env, Path(folder) / "launch")
            self.assertNotIn("config_files", plan)

    def test_the_connector_sets_the_producer_kv_lease(self):
        for lease in (None, 6, 45):
            with self.subTest(lease=lease), tempfile.TemporaryDirectory() as folder:
                record, env = launcher_inputs(Path(folder))
                if lease is not None:
                    record["runtime"]["kv_lease_s"] = lease
                plan, _ = build(record, env, Path(folder) / "launch")
                transfer_config = json.loads(
                    plan["args"][plan["args"].index("--kv-transfer-config") + 1]
                )
                extra = transfer_config["kv_connector_extra_config"]
                self.assertEqual(extra["kv_lease_duration"], lease or 30)
                # The attested launch arguments record the lease the router reads.
                self.assertEqual(
                    VllmIdentity().kv_lease({"launch": {"args": plan["args"]}}), lease or 30
                )
        for lease in (5, 0, 30.0, "30", True):
            spec = runtime()
            spec["kv_lease_s"] = lease
            with self.subTest(lease=lease), self.assertRaisesRegex(ValueError, "kv_lease_s"):
                validate_runtime(spec)

    def test_extra_options_cannot_override_ports_credentials_or_connector(self):
        for options in (["--port", "99"], ["--api-key", "secret"], ["--kv-transfer-config", "{}"]):
            spec = runtime()
            spec["extra_args"] = options
            with self.assertRaises(ValueError):
                validate_runtime(spec)
        spec = runtime()
        spec["environment"]["VLLM_NIXL_SKIP_COMPATIBILITY_CHECK"] = "1"
        with self.assertRaises(ValueError):
            validate_runtime(spec)

    def test_default_launch_keeps_prefix_caching_and_publishes_events_on_run_sockets(self):
        for backend in ("container", "native"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                env["NARWHAL_MODEL_REVISION"] = "a" * 40
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env, backend=backend)
                plan = load(run)
                socket_dir = launch_plan.KV_EVENTS_ROOT / f"narwhal-{os.getuid()}" / plan["name"]
                engine_dir = "/narwhal-kv-events" if backend == "container" else str(socket_dir)
                self.assertEqual(
                    plan["kv_events"],
                    {
                        "socket_dir": str(socket_dir),
                        "endpoint": f"ipc://{engine_dir}/events.sock",
                        "replay_endpoint": f"ipc://{engine_dir}/replay.sock",
                    },
                )
                events = json.loads(plan["args"][plan["args"].index("--kv-events-config") + 1])
                self.assertEqual(
                    events,
                    {
                        "enable_kv_cache_events": True,
                        "publisher": "zmq",
                        "endpoint": plan["kv_events"]["endpoint"],
                        "replay_endpoint": plan["kv_events"]["replay_endpoint"],
                    },
                )
                self.assertNotIn("--no-enable-prefix-caching", plan["args"])
                for directory in (socket_dir, socket_dir.parent):
                    self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
                mount = f"type=bind,src={socket_dir},dst=/narwhal-kv-events"
                self.assertEqual(mount in plan["common"], backend == "container")
                # A host restart clears /tmp. check and start recreate the directory.
                socket_dir.rmdir()
                launch_plan.kv_events_directory(plan)
                self.assertTrue(socket_dir.is_dir())
                if backend == "container":
                    # Runtime scripts mount the directory before the engine starts.
                    socket_dir.rmdir()
                    with patch.object(launch_docker, "docker", return_value="") as docker:
                        launch_docker.run_runtime_script(run, plan, "pass", [], "script.log")
                    docker.assert_called_once()
                    self.assertTrue(socket_dir.is_dir())
                socket_dir.chmod(0o755)
                with self.assertRaisesRegex(ValueError, "private to the launching user"):
                    launch_plan.kv_events_directory(plan)
                socket_dir.chmod(0o700)

    def test_sidecar_connects_to_the_socket_names_the_launcher_binds(self):
        from narwhal.engines.attestation import EVENTS_SOCKET, REPLAY_SOCKET

        self.assertEqual(
            launch_plan.KV_EVENTS_SOCKETS,
            {"endpoint": EVENTS_SOCKET, "replay_endpoint": REPLAY_SOCKET},
        )

    def test_backend_settings_disable_cache_event_publication(self):
        for fields, published in (({"prefix_caching": False}, 0), ({"kv_events": False}, 1)):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                record, env = launcher_inputs(root)
                record["runtime"].update(fields)
                Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env)
                plan = load(run)
                self.assertIsNone(plan["kv_events"])
                self.assertEqual(plan["args"].count("--kv-events-config"), published)
                self.assertNotIn("/narwhal-kv-events", json.dumps(plan["common"]))

    def test_cache_event_options_cannot_select_endpoints_or_conflict(self):
        cases = {
            "kv_events": ["--kv-events-config", '{"enable_kv_cache_events": false}'],
            "prefix_caching": ["--enable-prefix-caching"],
        }
        for name, options in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                record, env = launcher_inputs(Path(folder))
                record["runtime"]["extra_args"] += options
                with self.assertRaisesRegex(
                    ValueError, f"extra_args sets {options[0]}, which runtime.{name} sets"
                ):
                    validate_runtime(record["runtime"])
        with tempfile.TemporaryDirectory() as folder:
            record, env = launcher_inputs(Path(folder))
            with (
                patch.object(launch_plan, "KV_EVENTS_ROOT", Path(folder) / ("d" * 80)),
                self.assertRaisesRegex(ValueError, "exceeds 107 bytes"),
            ):
                build(record, env, Path(folder) / "launch")

    def test_image_check_records_resolved_cache_settings(self):
        for case in ("published", "caching_off", "endpoint_differs"):
            with self.subTest(case), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, env = launcher_inputs(root)
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env)
                plan = load(run)
                resolved = plan
                if case == "endpoint_differs":
                    resolved = {"kv_events": {**plan["kv_events"], "endpoint": "tcp://*:5557"}}
                output = vllm_check_output(resolved, prefix_caching=case != "caching_off")
                image = json.dumps([{"Id": env["NARWHAL_ENGINE_IMAGE"]}])
                with (
                    patched_docker(side_effect=[image, output]),
                    contextlib.redirect_stdout(io.StringIO()) as printed,
                ):
                    if case == "endpoint_differs":
                        with self.assertRaisesRegex(ValueError, "endpoints differ"):
                            check(run, plan)
                        self.assertFalse((run / "checked.json").exists())
                        continue
                    check(run, plan)
                text = (run / "checked.json").read_text()
                checked = json.loads(text)
                self.assertEqual(text, json.dumps(checked))
                self.assertEqual(
                    list(checked),
                    [
                        "plan_sha256",
                        "engine_version",
                        "prefix_caching",
                        "kv_events",
                        "ucx_version",
                        "peer_release",
                        "image_id",
                    ],
                )
                self.assertEqual(checked["prefix_caching"], case == "published")
                self.assertEqual(
                    checked["kv_events"],
                    {key: plan["kv_events"][key] for key in ("endpoint", "replay_endpoint")},
                )
                self.assertIn(
                    "publishes no cache events" if case == "caching_off" else "cache events",
                    printed.getvalue(),
                )

    def test_image_check_records_peer_release_for_cuda_ipc_peers(self):
        for ipc, ucx, cache, released in (
            (True, "1.22.0", None, False),
            (True, "1.22.0", "n", True),
            (True, "1.21.0", "n", False),
            (True, "1.22.0", "y", False),
            (True, None, "n", False),
            (False, None, None, True),
        ):
            with (
                self.subTest(ipc=ipc, ucx=ucx, cache=cache),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                record, env = launcher_inputs(root)
                if ipc:
                    cuda_engine(record, visible="0,1")
                if cache is not None:
                    record["runtime"]["environment"]["UCX_CUDA_IPC_CACHE"] = cache
                Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
                run = root / "launch"
                with contextlib.redirect_stdout(io.StringIO()):
                    prepare(run, env)
                plan = load(run)
                values = (run / "container.env").read_text().splitlines()
                self.assertEqual(
                    [line for line in values if line.startswith("UCX_CUDA_IPC_CACHE=")],
                    [f"UCX_CUDA_IPC_CACHE={cache}"] if cache else [],
                )
                output = vllm_check_output(plan, ucx=ucx)
                image = json.dumps([{"Id": env["NARWHAL_ENGINE_IMAGE"]}])
                with (
                    patched_docker(side_effect=[image, output]),
                    contextlib.redirect_stdout(io.StringIO()) as printed,
                ):
                    check(run, plan)
                checked = json.loads((run / "checked.json").read_text())
                self.assertEqual(checked["ucx_version"], ucx)
                self.assertIs(checked["peer_release"], released)
                self.assertEqual("whole-wave restart" not in printed.getvalue(), released)
                self.assertEqual("per transfer" in printed.getvalue(), ipc and released)
        self.assertFalse(releases_peers("1.21.9", True))
        self.assertTrue(releases_peers("1.22.0", True))
        self.assertTrue(releases_peers("2.0", True))
        self.assertFalse(releases_peers("1.22.0", False))
        self.assertFalse(releases_peers("unknown", True))
        self.assertFalse(ipc_cache_off(None))
        for value, disabled in (("no", True), ("N", True), ("0", True), ("y", False), ("1", False)):
            self.assertIs(ipc_cache_off(value), disabled)

    def test_the_shared_budget_and_transports_are_bound_to_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            record, env = launcher_inputs(Path(folder))
            record["gpu_visibility_env"] = "CUDA_VISIBLE_DEVICES"
            record["gpu_ids"] = ["GPU-0"]
            record["tensor_parallel_size"] = 1
            record["environment"] = {"CUDA_VISIBLE_DEVICES": "GPU-0", "UCX_NET_DEVICES": "fabric0"}
            record["transfer"]["gpu_tls"] = "cuda"
            record["shared_device"] = {
                "group": "node-1:GPU-0",
                "gpu_uuid": "GPU-0",
                "device_allowance": 0.9,
                "gpu_memory_utilization": 0.4,
            }
            record["runtime"]["extra_args"].extend(["--gpu-memory-utilization", "0.4"])
            plan, _ = build(record, env, Path(folder) / "launch")
            self.assertEqual(plan["shared_device"], record["shared_device"])
            # Engines on one GPU need distinct host PIDs for UCX CUDA IPC.
            self.assertEqual(plan["common"][plan["common"].index("--pid") + 1], "host")
            self.assertEqual(plan["ucx_tls"], "tcp,sm,self,cuda")
            self.assertEqual(plan["attestation_port"], 8010)
            self.assertEqual(plan["side_channel_port"], 5600)
            self.assertIn("0.4", plan["args"])
            record["runtime"]["extra_args"][-1] = "0.5"
            with self.assertRaisesRegex(ValueError, "differs from shared GPU budget"):
                build(record, env, Path(folder) / "launch")
            record["runtime"]["extra_args"][-1] = "0.4"
            record["transfer"]["gpu_tls"] = "cuda_copy"
            plan, values = build(record, env, Path(folder) / "launch")
            self.assertEqual(plan["ucx_tls"], "tcp,sm,self,cuda_copy")
            self.assertEqual(values["UCX_TLS"], plan["ucx_tls"])

    def test_image_check_rejects_convolutional_layout_before_model_load(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            (root / "model/config.json").write_text(
                json.dumps(
                    {
                        "text_config": {
                            "linear_attn_config": {
                                "kda_layers": [1, 2],
                                "short_conv_kernel_size": 4,
                            }
                        }
                    }
                )
            )
            env["NARWHAL_MODEL_CONFIG_SHA256"] = digest(root / "model/config.json")
            run = root / "launch"
            prepare(run, env)
            with patched_docker() as mocked:
                with self.assertRaisesRegex(ValueError, "requires VLLM_SSM_CONV_STATE_LAYOUT=DS"):
                    check(run, load(run))
                mocked.assert_not_called()

    def test_handshake_policy_captures_installed_default_and_rejects_disabled_values(self):
        for explicit, default, passed in (
            (None, True, True),
            (True, True, True),
            (False, True, False),
            ("true", True, False),
            (None, False, False),
        ):
            with (
                self.subTest(explicit=explicit, default=default),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                _, env = launcher_inputs(root)
                run = root / "launch"
                prepare(run, env)
                plan = load(run)
                extra = plan["connector"]["kv_connector_extra_config"]
                if explicit is None:
                    extra.pop("enforce_handshake_compat")
                else:
                    extra["enforce_handshake_compat"] = explicit
                index = plan["args"].index("--kv-transfer-config") + 1
                plan["args"][index] = json.dumps(plan["connector"])
                (run / "launch.json").write_text(json.dumps(plan))
                (run / "checked.json").write_text(
                    json.dumps({"plan_sha256": digest(run / "launch.json")})
                )
                config_module = ModuleType("vllm.config")

                class Config:
                    def __init__(self, **values):
                        self.kv_connector_extra_config = values.get("kv_connector_extra_config", {})

                    def get_from_extra_config(self, key, default):
                        return self.kv_connector_extra_config.get(key, default)

                config_module.KVTransferConfig = Config
                worker_module = ModuleType(
                    "vllm.distributed.kv_transfer.kv_connector.v1.nixl.base_worker"
                )
                worker_module.NixlBaseConnectorWorker = type("Worker", (), {})
                source = (
                    "def __init__(self):\n    self.enforce_compat_hash = "
                    "self.kv_transfer_config.get_from_extra_config("
                    f"'enforce_handshake_compat', {default!r})\n"
                )
                modules = {
                    config_module.__name__: config_module,
                    worker_module.__name__: worker_module,
                }

                def execute(command, directory, log, modules=modules, source=source):
                    index = command.index("-c")
                    with (
                        patch.dict(sys.modules, modules),
                        patch.object(sys, "argv", ["-c", command[index + 2]]),
                        patch("inspect.getsource", return_value=source),
                        contextlib.redirect_stdout(io.StringIO()) as output,
                    ):
                        exec(command[index + 1], {})
                    return output.getvalue()

                with patched_docker(side_effect=execute) as docker:
                    if passed:
                        handshake_policy(run, plan, run)
                        capture = run / "handshake-policy.json"
                        record = json.loads(capture.read_text())
                        self.assertIs(record["enforce_handshake_compat"], True)
                        self.assertEqual(record["configured"], explicit is not None)
                        self.assertIs(record["installed_default"], default)
                        self.assertEqual(
                            record["source_sha256"], hashlib.sha256(source.encode()).hexdigest()
                        )
                        self.assertEqual(capture.stat().st_mode & 0o777, 0o600)
                        with self.assertRaisesRegex(ValueError, "capture exists"):
                            handshake_policy(run, plan, run)
                    else:
                        with self.assertRaisesRegex(ValueError, "boolean true"):
                            handshake_policy(run, plan, run)
                        self.assertFalse((run / "handshake-policy.json").exists())
                    self.assertEqual(docker.call_count, 1)

    def test_image_check_executes_registered_connector_import_and_propagates_failure(self):
        module_name = "vllm.distributed.kv_transfer.kv_connector.v1.nixl"
        connector_module = ModuleType(module_name)
        connector_module.NixlConnector = type("NixlConnector", (), {"__module__": module_name})
        config_module = ModuleType("vllm.config")
        config_module.KVTransferConfig = Mock()
        factory_module = ModuleType("vllm.distributed.kv_transfer.kv_connector.factory")
        factory_module.KVConnectorFactory = Mock()
        version_module = ModuleType("vllm.version")
        version_module.__version__ = "0.29.0"
        transformers_module = ModuleType("transformers")
        transformers_module.AutoTokenizer = Mock()
        resolver = factory_module.KVConnectorFactory.get_connector_class
        modules = {
            module_name: connector_module,
            config_module.__name__: config_module,
            factory_module.__name__: factory_module,
            version_module.__name__: version_module,
            transformers_module.__name__: transformers_module,
            **engine_config_modules(),
        }
        for missing_dependency in (False, True):
            with (
                self.subTest(missing_dependency=missing_dependency),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                _, env = launcher_inputs(root)
                run = root / "launch"
                prepare(run, env)
                plan = load(run)
                plan["expected_packages"]["vllm"] = "0.29.0+rocm100"
                (run / "launch.json").write_text(json.dumps(plan))
                resolver.reset_mock()
                resolver.side_effect = (
                    ModuleNotFoundError("connector dependency unavailable")
                    if missing_dependency
                    else lambda config: importlib.import_module(module_name).NixlConnector
                )

                def execute_check(command, directory, log, plan=plan):
                    if command[0] == "image":
                        return json.dumps([{"Id": plan["image"]}])
                    index = command.index("-c")
                    with (
                        patch.dict(sys.modules, modules),
                        patch.object(sys, "argv", ["-c", *command[index + 2 :]]),
                        patch("importlib.metadata.version", plan["expected_packages"].__getitem__),
                        contextlib.redirect_stdout(io.StringIO()) as output,
                    ):
                        exec(command[index + 1], {})
                    return output.getvalue()

                with patched_docker(side_effect=execute_check):
                    if missing_dependency:
                        with self.assertRaises(ModuleNotFoundError):
                            check(run, plan)
                    else:
                        check(run, plan)
                        marker = json.loads((run / "checked.json").read_text())
                        self.assertEqual(marker["engine_version"], "0.29.0")
                        self.assertIs(marker["prefix_caching"], True)
                        self.assertEqual(
                            marker["kv_events"]["endpoint"], plan["kv_events"]["endpoint"]
                        )
                        self.assertEqual(plan["expected_packages"]["vllm"], "0.29.0+rocm100")
                self.assertEqual((run / "checked.json").exists(), not missing_dependency)
                config_module.KVTransferConfig.assert_called_with(**plan["connector"])
                resolver.assert_called_once_with(config_module.KVTransferConfig.return_value)
                if not missing_dependency:
                    transformers_module.AutoTokenizer.from_pretrained.assert_called_once_with(
                        "/model", trust_remote_code=False, local_files_only=True
                    )
                    transformers_module.AutoTokenizer.from_pretrained.reset_mock()

    def test_image_check_rejects_distribution_build_suffix_mismatch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, env = launcher_inputs(root)
            run = root / "launch"
            prepare(run, env)
            plan = load(run)
            plan["expected_packages"]["vllm"] = "0.29.0+rocm100"

            def execute_check(command, directory, log):
                if command[0] == "image":
                    return json.dumps([{"Id": plan["image"]}])
                index = command.index("-c")
                with (
                    patch.object(sys, "argv", ["-c", *command[index + 2 :]]),
                    patch(
                        "importlib.metadata.version",
                        {"vllm": "0.29.0+other", "nixl": "1.0.0"}.__getitem__,
                    ),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    exec(command[index + 1], {})

            with (
                patched_docker(side_effect=execute_check),
                self.assertRaisesRegex(AssertionError, "image package versions differ"),
            ):
                check(run, plan)
            self.assertFalse((run / "checked.json").exists())


class SharedEngineStartTests(unittest.TestCase):
    def fixture(self, root: Path, count: int = 2):
        selected = []
        for number in range(1, count + 1):
            run = root / f"engine-{number}"
            run.mkdir()
            (run / "launch.json").write_text("{}")
            (run / "checked.json").write_text(json.dumps({"image_id": "sha256:test"}))
            (run / "container.env").write_text("CUDA_VISIBLE_DEVICES=GPU-test\n")
            selected.append(
                (
                    run,
                    {
                        "role": f"engine-{number}",
                        "endpoint": f"http://127.0.0.1:{8000 + number}",
                        "attestation_port": 8100 + number,
                        "side_channel_port": 5600 + number,
                        "args": ["--gpu-memory-utilization", "0.2"],
                        "ucx_tls": "tcp,sm,self,cuda_copy",
                        "shared_device": {
                            "group": "kimchi:GPU-test",
                            "gpu_uuid": "GPU-test",
                            "device_allowance": 0.9,
                            "gpu_memory_utilization": 0.2,
                        },
                    },
                )
            )
        return selected

    def test_shared_start_rejects_visibility_on_another_gpu_for_both_backends(self):
        for backend in ("container", "native"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                selected = self.fixture(Path(folder))
                for run, plan in selected:
                    if backend == "native":
                        plan.update(backend="native", python_executable=sys.executable)
                        (run / "engine.env").write_text("CUDA_VISIBLE_DEVICES=GPU-test\n")
                        (run / "checked.json").write_text(
                            json.dumps(
                                {
                                    "backend": "native",
                                    "python_executable": sys.executable,
                                    "plan_sha256": digest(run / "launch.json"),
                                }
                            )
                        )
                env_file = "engine.env" if backend == "native" else "container.env"
                (selected[1][0] / env_file).write_text("CUDA_VISIBLE_DEVICES=GPU-another\n")
                plans = dict(selected)
                with (
                    patch(
                        "narwhal.deployment.launch_engine.start.load", side_effect=plans.__getitem__
                    ),
                    patch("narwhal.deployment.launch_engine.start.require_checked"),
                    patch("narwhal.deployment.launch_engine.start.run_runtime_script") as inspect,
                    self.assertRaisesRegex(ValueError, "engine-2:.*differs from shared GPU"),
                ):
                    validate_shared_runs([run for run, _ in selected], backend=backend)
                inspect.assert_not_called()

    def test_native_cuda_ordinal_resolves_through_recorded_runtime_environment(self):
        expected = "GPU-11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            runtime = root / "runtime"
            runtime.mkdir()
            (runtime / "torch.py").write_text(
                "import os\n"
                "from types import SimpleNamespace\n"
                "assert os.environ['NARWHAL_CAPTURE_CACHE'] == '0'\n"
                "assert os.environ['CUDA_DEVICE_ORDER'] == 'FASTEST_FIRST'\n"
                "def properties(index):\n"
                "    assert index == 0\n"
                "    value = '11' if os.environ['CUDA_VISIBLE_DEVICES'] == '1' else '22'\n"
                "    uuid = SimpleNamespace(bytes=bytes.fromhex(value * 16))\n"
                "    return SimpleNamespace(uuid=uuid)\n"
                "cuda = SimpleNamespace(device_count=lambda: 1, get_device_properties=properties)\n"
            )
            selected = self.fixture(root)
            for run, plan in selected:
                plan.update(backend="native", python_executable=sys.executable)
                plan["shared_device"]["gpu_uuid"] = expected
                (run / "checked.json").write_text(
                    json.dumps(
                        {
                            "backend": "native",
                            "python_executable": sys.executable,
                            "plan_sha256": digest(run / "launch.json"),
                        }
                    )
                )
                (run / "engine.env").write_text(f"CUDA_VISIBLE_DEVICES=1\nPYTHONPATH={runtime}\n")
            plans = dict(selected)
            with (
                patch("narwhal.deployment.launch_engine.start.load", side_effect=plans.__getitem__),
                patch.dict(os.environ, {"CUDA_DEVICE_ORDER": "FASTEST_FIRST"}),
            ):
                self.assertEqual(
                    validate_shared_runs([run for run, _ in selected], backend="native"), selected
                )
                (selected[1][0] / "engine.env").write_text(
                    f"CUDA_VISIBLE_DEVICES=0\nPYTHONPATH={runtime}\n"
                )
                with self.assertRaisesRegex(ValueError, "engine-2:.*resolved to.*GPU-2222"):
                    validate_shared_runs([run for run, _ in selected], backend="native")

    def test_container_cuda_selection_queries_the_serving_image(self):
        expected = "GPU-11111111-1111-1111-1111-111111111111"
        for selection in ("1", "GPU-1111"):
            with self.subTest(selection=selection), tempfile.TemporaryDirectory() as folder:
                run, plan = self.fixture(Path(folder))[0]
                plan.update(common=["--env-file", str(run / "container.env")], image="sha256:test")
                plan["shared_device"]["gpu_uuid"] = expected
                (run / "container.env").write_text(f"CUDA_VISIBLE_DEVICES={selection}\n")
                cuda = Mock()
                cuda.device_count.return_value = 1
                cuda.get_device_properties.return_value.uuid.bytes = bytes.fromhex("11" * 16)
                torch = ModuleType("torch")
                torch.cuda = cuda

                def inspect(command, directory, log, run=run, torch=torch):
                    index = command.index("-c")
                    self.assertEqual(command[:2], ["run", "--rm"])
                    self.assertIn(str(run / "container.env"), command)
                    self.assertEqual(command[index - 1], "sha256:test")
                    with (
                        patch.dict(sys.modules, {"torch": torch}),
                        contextlib.redirect_stdout(io.StringIO()) as output,
                    ):
                        exec(command[index + 1], {})
                    return output.getvalue()

                with patched_docker(side_effect=inspect):
                    validate_shared_gpu(run, plan)
                    cuda.get_device_properties.assert_called_once_with(0)
                    cuda.device_count.return_value = 2
                    with self.assertRaisesRegex(ValueError, "exactly one visible CUDA device"):
                        validate_shared_gpu(run, plan)

    def test_preflight_checks_ports_and_total_budget_before_start(self):
        with tempfile.TemporaryDirectory() as folder:
            selected = self.fixture(Path(folder), 4)
            plans = dict(selected)
            with (
                patch("narwhal.deployment.launch_engine.start.load", side_effect=plans.__getitem__),
                patch("narwhal.deployment.launch_engine.start.require_checked"),
            ):
                self.assertEqual(validate_shared_runs([run for run, _ in selected]), selected)
                selected[3][1]["side_channel_port"] = 8001
                with self.assertRaisesRegex(ValueError, "collides"):
                    validate_shared_runs([run for run, _ in selected])
                selected[3][1]["side_channel_port"] = 5604
                selected[3][1]["shared_device"]["gpu_memory_utilization"] = 0.4
                with self.assertRaisesRegex(ValueError, "above allowance"):
                    validate_shared_runs([run for run, _ in selected])

    def test_eight_shared_launches_fit_allowance(self):
        with tempfile.TemporaryDirectory() as folder:
            selected = self.fixture(Path(folder), 8)
            for _, plan in selected:
                plan["shared_device"]["gpu_memory_utilization"] = 0.1
            plans = dict(selected)
            with (
                patch("narwhal.deployment.launch_engine.start.load", side_effect=plans.__getitem__),
                patch("narwhal.deployment.launch_engine.start.require_checked"),
            ):
                self.assertEqual(validate_shared_runs([run for run, _ in selected]), selected)

    def test_sequential_start_records_live_process_and_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            selected = self.fixture(Path(folder))
            events = []
            readings = iter((1000, 6100, 6100, 11200))

            def memory(uuid):
                self.assertEqual(uuid, "GPU-test")
                return {"used_mib": next(readings), "total_mib": 30000}

            def start_container(run, plan):
                events.append(("start", plan["role"]))
                return "c" * 64

            def ready(run, plan, cid, seconds):
                events.append(("ready", plan["role"]))
                self.assertEqual(cid, "c" * 64)

            def inspect(command, run, log):
                if command[0] == "start":
                    return "started"
                if command[2] == "{{json .State}}":
                    return json.dumps(
                        {"Running": True, "Pid": 1234, "StartedAt": "2026-01-01T00:00:00Z"}
                    )
                if command[2] == "{{json .Config.Cmd}}":
                    return json.dumps(dict(selected)[run]["args"])
                return "sha256:test"

            with (
                patch(
                    "narwhal.deployment.launch_engine.start.validate_shared_runs",
                    return_value=selected,
                ),
                patch("narwhal.deployment.launch_engine.start.gpu_memory", side_effect=memory),
                patch(
                    "narwhal.deployment.launch_engine.start._create_container",
                    side_effect=start_container,
                ),
                patch("narwhal.deployment.launch_engine.start.wait_ready", side_effect=ready),
                patched_docker(side_effect=inspect),
            ):
                start_shared([run for run, _ in selected], 30)
            self.assertEqual(
                events,
                [
                    ("start", "engine-1"),
                    ("ready", "engine-1"),
                    ("start", "engine-2"),
                    ("ready", "engine-2"),
                ],
            )
            for run, plan in selected:
                record = json.loads((run / "shared-start.json").read_text())
                self.assertEqual(record["status"], "running")
                self.assertEqual(record["process_id"], 1234)
                self.assertEqual(record["image_id"], "sha256:test")
                self.assertEqual(record["engine_args"], plan["args"])
                self.assertEqual(record["budget_mib"], 6000)
                self.assertEqual(
                    json.loads((run / "container-start.json").read_text()),
                    {
                        "container_id": (run / "container.id").read_text().strip(),
                        "started_at": "2026-01-01T00:00:00Z",
                    },
                )

    def test_pressure_failure_preserves_original_cause_if_sensor_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            selected = self.fixture(Path(folder))
            readings = iter((1000, 6100, 29000))
            started = []

            def memory(uuid):
                try:
                    used = next(readings)
                except StopIteration as error:
                    raise ValueError("sensor offline") from error
                return {"used_mib": used, "total_mib": 30000}

            def start_container(run, plan):
                started.append(plan["role"])
                return "c" * 64

            def inspect(command, run, log):
                if command[0] in {"start", "rm"}:
                    return "done"
                if command[2] == "{{json .State}}":
                    return json.dumps(
                        {"Running": True, "Pid": 1234, "StartedAt": "2026-01-01T00:00:00Z"}
                    )
                if command[2] == "{{json .Config.Cmd}}":
                    return json.dumps(dict(selected)[run]["args"])
                return "sha256:test"

            with (
                patch(
                    "narwhal.deployment.launch_engine.start.validate_shared_runs",
                    return_value=selected,
                ),
                patch("narwhal.deployment.launch_engine.start.gpu_memory", side_effect=memory),
                patch(
                    "narwhal.deployment.launch_engine.start._create_container",
                    side_effect=start_container,
                ),
                patch("narwhal.deployment.launch_engine.start.wait_ready"),
                patched_docker(side_effect=inspect),
                self.assertRaisesRegex(ValueError, "engine-2:.*29000/30000.*free GPU memory"),
            ):
                start_shared([run for run, _ in selected], 30)
            self.assertEqual(started, ["engine-1"])
            failure = json.loads((selected[1][0] / "shared-start.json").read_text())
            self.assertEqual(failure["status"], "failed")
            self.assertIn("free GPU memory", failure["error"])
            self.assertEqual(failure["gpu_before"]["used_mib"], 29000)
            self.assertEqual(failure["gpu_after_error"], "sensor offline")

    def test_docker_log_reader_keeps_stderr(self):
        from narwhal.deployment.launch_engine.docker import docker

        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                "narwhal.deployment.stages.run",
                return_value=subprocess.CompletedProcess([], 0, "", "CUDA IPC failed\n"),
            ),
        ):
            self.assertEqual(
                docker(["logs", "container"], Path(folder), "launch.log", include_stderr=True),
                "CUDA IPC failed",
            )


class RegularFileDigestTests(unittest.TestCase):
    def test_refuses_a_fifo_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "weights.gguf"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                regular_file_digest(fifo)

    def test_hashes_a_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "weights.gguf"
            path.write_bytes(b"gguf")
            self.assertEqual(regular_file_digest(path), hashlib.sha256(b"gguf").hexdigest())


class HostDocker:
    """The host's Docker containers, by ID with their name and launch label, behind `docker`."""

    def __init__(self, run: Path, containers: dict[str, str], *, survives: bool = False):
        self.run = run
        self.containers = dict(containers)
        self.survives = survives
        self.commands: list[list[str]] = []

    def __call__(self, command, run, log, **kwargs):
        self.commands.append(command)
        if command[:3] == ["ps", "-aq", "--no-trunc"]:
            filters = dict(value.split("=", 1) for value in command[4::2])
            owner = json.loads((self.run / "docker-owner.json").read_text())["label"]
            wanted = {"name": None, "label": f"io.narwhal.launch={owner}"}
            return "\n".join(
                cid
                for cid, name in self.containers.items()
                if "name" not in filters or filters == {**wanted, "name": f"^/{name}$"}
            )
        if command[:2] == ["rm", "--force"]:
            if not self.survives:
                for cid in command[2:]:
                    self.containers.pop(cid)
            return ""
        if command[0] == "create":
            cid = "c" * 64
            self.containers[cid] = "narwhal-engine-1-0123456789ab"
            return cid
        if command[0] == "inspect":
            return "2026-01-01T00:00:00Z"
        return ""


class UnrecordedStartTests(unittest.TestCase):
    """`start --replace-unrecorded` takes back a start that no deployment run recorded."""

    NAME = "narwhal-engine-1-0123456789ab"
    LEFT = "a" * 64

    def setUp(self):
        self.run = Path(tempfile.mkdtemp())
        self.plan = {"role": "engine-1", "name": self.NAME}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def started(self) -> None:
        """Return the records an interrupted start wrote before it was stopped."""
        (self.run / "container.id").write_text(self.LEFT + "\n")
        record = {"container_id": self.LEFT, "started_at": "2026-01-01T00:00:00Z"}
        (self.run / "container-start.json").write_text(json.dumps(record))

    def release(self, docker: HostDocker) -> None:
        with patch.object(launch_start, "docker", docker):
            launch_start.release_unrecorded(self.run, self.plan)

    def test_a_recorded_container_goes_and_its_start_records_are_kept_aside(self):
        self.started()
        docker = HostDocker(self.run, {self.LEFT: self.NAME, "b" * 64: "other"})
        self.release(docker)
        self.assertEqual(docker.containers, {"b" * 64: "other"})
        self.assertFalse((self.run / "container.id").exists())
        self.assertFalse((self.run / "container-start.json").exists())
        kept = self.run / "released-starts" / self.LEFT
        self.assertEqual((kept / "container.id").read_text(), self.LEFT + "\n")
        self.assertTrue((kept / "container-start.json").is_file())

    def test_a_container_created_before_container_id_goes_by_the_plans_name(self):
        created = "d" * 64
        docker = HostDocker(self.run, {created: self.NAME, "b" * 64: "other"})
        self.release(docker)
        self.assertEqual(docker.containers, {"b" * 64: "other"})
        self.assertFalse((self.run / "released-starts").exists())

    def test_a_start_that_created_nothing_releases_nothing(self):
        docker = HostDocker(self.run, {"b" * 64: "other"})
        self.release(docker)
        self.assertEqual(docker.containers, {"b" * 64: "other"})
        self.assertFalse([c for c in docker.commands if c[0] == "rm"])

    def test_evidence_of_the_engine_keeps_its_start(self):
        for name in launch_start.USED_RECORDS:
            with self.subTest(record=name):
                self.run = Path(tempfile.mkdtemp())
                self.started()
                (self.run / name).write_text("{}")
                docker = HostDocker(self.run, {self.LEFT: self.NAME})
                with self.assertRaisesRegex(ValueError, f"{name} holds evidence"):
                    self.release(docker)
                self.assertEqual(docker.commands, [])
                self.assertEqual((self.run / "container.id").read_text(), self.LEFT + "\n")

    def test_the_used_records_are_the_files_the_captures_write(self):
        from narwhal.deployment.attestation_contract import capture

        self.assertIn(capture.ATTEMPTS, launch_start.USED_RECORDS)
        self.assertIn(capture.PUBLISHED, launch_start.USED_RECORDS)

    def test_a_container_that_survives_its_removal_keeps_the_start_records(self):
        self.started()
        docker = HostDocker(self.run, {self.LEFT: self.NAME}, survives=True)
        with self.assertRaisesRegex(ValueError, f"container {self.LEFT} survived"):
            self.release(docker)
        self.assertTrue((self.run / "container.id").exists())

    def test_unreadable_start_records_are_left_for_inspection(self):
        (self.run / "container.id").write_text("not-an-id\n")
        with self.assertRaisesRegex(ValueError, "does not hold a container ID"):
            self.release(HostDocker(self.run, {}))
        (self.run / "container.id").unlink()
        (self.run / "container-start.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "names no container.id"):
            self.release(HostDocker(self.run, {}))

    def start(self, docker: HostDocker, **options) -> None:
        def create(run, plan):
            if (run / "container.id").exists():
                raise ValueError("launch already has a container")
            return docker(["create"], run, "launch.log")

        with (
            patch.object(launch_start, "docker", docker),
            patch.object(launch_start, "require_checked"),
            patch.object(launch_start, "_create_container", side_effect=create),
        ):
            launch_start.start(self.run, self.plan, **options)

    def test_start_replaces_an_unrecorded_start_only_when_asked(self):
        self.started()
        docker = HostDocker(self.run, {self.LEFT: self.NAME})
        with self.assertRaisesRegex(ValueError, "launch already has a container"):
            self.start(docker)
        self.start(docker, replace_unrecorded=True)
        self.assertEqual(list(docker.containers), ["c" * 64])
        self.assertEqual((self.run / "container.id").read_text(), "c" * 64 + "\n")
        record = json.loads((self.run / "container-start.json").read_text())
        self.assertEqual(record["container_id"], "c" * 64)

    def test_the_command_line_passes_replace_unrecorded_to_start(self):
        from narwhal.deployment.launch_engine import cli as engine_cli

        (self.run / "launch.json").write_text(json.dumps(self.plan))
        for argv, replace in (([], False), (["--replace-unrecorded"], True)):
            with (
                self.subTest(argv=argv),
                patch.object(engine_cli, "start") as start,
                patch.object(engine_cli, "load", return_value=self.plan),
            ):
                code = engine_cli.main(["start", "--run", str(self.run), *argv])
            self.assertEqual(code, 0)
            self.assertEqual(start.call_args.kwargs, {"replace_unrecorded": replace})


class ModelDtypeTests(unittest.TestCase):
    """`plan` and `init` judge a checkpoint's dtype as `discover` does."""

    CONFIGS = (
        {},
        {"torch_dtype": None},
        {"torch_dtype": "bfloat16"},
        {"torch_dtype": "float16"},
        {"torch_dtype": "float32"},
        {"torch_dtype": "float64"},
        {"torch_dtype": "half"},
        {"torch_dtype": "int8"},
        {"dtype": "float32", "torch_dtype": "bfloat16"},
        {"text_config": {"dtype": "float32"}, "torch_dtype": "bfloat16"},
        {"text_config": {}, "torch_dtype": "float32"},
        {"text_config": {"dtype": None}, "torch_dtype": "float32"},
    )

    def test_every_dtype_discover_refuses_is_unloadable_and_no_other(self):
        def unset(name: str, default: str) -> str:
            return default

        for config in self.CONFIGS:
            with self.subTest(config=config):
                observed = {
                    "model_dtype": launch_plan.checkpoint_dtype(config),
                    "image_environment": {},
                }
                found = launch_plan.unloadable_dtype(config)
                try:
                    launch_plan.discovered_settings(observed, unset, [])
                except ValueError as error:
                    self.assertEqual(str(error), launch_plan.MODEL_DTYPE_ADVICE)
                    self.assertIsNotNone(found)
                else:
                    self.assertIsNone(found)
                # The default init writes for such a dtype passes.
                named = {"MODEL_DTYPE": launch_plan.DEFAULT_MODEL_DTYPE}
                dtype, *_ = launch_plan.discovered_settings(observed, named.get, [])
                self.assertEqual(dtype, launch_plan.DEFAULT_MODEL_DTYPE)

    def test_discovery_reads_the_dtype_with_the_same_function(self):
        source = "def checkpoint_dtype(model: dict) -> object:"
        for probe in (discovery.PROBE, kubernetes_target.POD_PROBE):
            self.assertIn(source, probe)
            self.assertIn('"model_dtype": checkpoint_dtype(model),', probe)
