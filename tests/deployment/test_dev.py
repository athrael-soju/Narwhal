import contextlib
import ctypes
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from narwhal.backends.sglang import dev as sglang_dev
from narwhal.backends.sglang import plan as sglang_plan
from narwhal.backends.vllm import dev as vllm_dev
from narwhal.config import FleetConfig
from narwhal.deployment import run_record, stages, supervision
from narwhal.deployment.launch_engine.plan import option
from narwhal.deployment.supervision import ProcessGroup
from narwhal.dev import launch, lifecycle, template
from narwhal.dev.cli import main
from narwhal.profiling.probe.sweep import Sweep, bounded_sweep

from .fixtures import process_group_with_worker


def synthetic_identity(pid=1):
    return {"pid": pid, "boot_id": "synthetic-boot", "start_ticks": 0}


def launch_directory(run, number, attempt=1):
    """Engine `number`'s launch directory in an up run, as its prepare attempt writes it."""
    engine = f"engine-{number}"
    return run / "launch" / "stages" / "engine-prepare" / engine / f"attempt-{attempt}" / engine


def stubbed_launch(stack, command):
    """Run up's stages without engines: `command` stands in for every helper command."""

    def helper(root, module, args, log, default_timeout=300):
        if log.startswith("native-start"):
            runs = [Path(args[i + 1]) for i, arg in enumerate(args) if arg == "--run"]
            for number, engine_run in enumerate(runs, 1):
                lifecycle.write(engine_run / "native-process.json", synthetic_identity(number))

    command.side_effect = helper
    document = type(
        "Document", (), {"contract": type("Contract", (), {"fields": dict}), "launch": {}}
    )
    for patched in (
        patch.object(vllm_dev, "check_plugin"),
        patch.object(lifecycle, "_check_free_ports"),
        patch.object(launch, "_check_free_ports"),
        patch.object(lifecycle, "memory_samples", return_value=contextlib.nullcontext()),
        patch.object(launch, "finalize_fleet"),
        patch.object(launch, "published_attempt"),
        patch.object(launch.AttestationDocument, "load", return_value=document),
        patch.object(launch.SUPERVISOR, "start", return_value=ProcessGroup(1, "synthetic-boot", 0)),
        patch.object(launch, "_wait"),
        patch.object(lifecycle, "_run", command),
    ):
        stack.enter_context(patched)


class DevTests(unittest.TestCase):
    def test_removed_plugin_reports_runtime_package_and_instance(self):
        self.initialize()
        spec = lifecycle.read(self.root / "template.json")
        spec["runtime"]["gguf_plugin_python_sha256"] = "a" * 64
        lifecycle.write(self.root / "template.json", spec)
        with (
            patch.object(
                template.metadata,
                "distribution",
                side_effect=metadata.PackageNotFoundError("vllm-gguf-plugin"),
            ),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(["dev", "up", "--instance", str(self.root)]), 2)
        self.assertEqual(stdout.getvalue(), "")
        for text in ("narwhal: dev up", str(self.root), "vllm-gguf-plugin"):
            self.assertIn(text, stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.root = self.parent / "instance"
        self.model = self.parent / "model"
        self.model.mkdir()
        (self.model / "config.json").write_text("{}")
        self.gguf = self.model / "synthetic.gguf"
        self.gguf.write_bytes(b"synthetic")
        self.spec = template.reference()
        self.spec["model"].update(
            filename=self.gguf.name,
            sha256=hashlib.sha256(b"synthetic").hexdigest(),
            tokenizer_sha256={},
        )
        self.spec["runtime"].pop("gguf_plugin_python_sha256", None)

    def initialize(self, **overrides):
        return self.initialize_with(
            self.spec,
            gpu_name=self.spec["gpu"]["product"],
            memory={"total_mib": 32607, "used_mib": 2000},
            model_path=self.gguf,
            **overrides,
        )

    def initialize_with(self, spec, *, gpu_name, memory, model_path, dev=vllm_dev, **overrides):
        with (
            patch.object(
                template, "_gpu_rows", return_value=[{"name": gpu_name, "uuid": "GPU-test"}]
            ),
            patch.object(template, "gpu_memory", return_value=memory),
            patch.object(template, "_check_packages"),
            patch.object(dev, "check_imports"),
            patch.object(template, "_address", return_value="127.0.0.1"),
            patch.object(template, "_check_free_ports"),
        ):
            return template.materialize(
                self.root,
                model_dir=self.model,
                model_path=model_path,
                fabric_interface="lo",
                template=spec,
                **overrides,
            )

    def test_four_roles_and_unique_loopback_ports(self):
        self.initialize()
        fleet = lifecycle.read(self.root / "fleet.json")
        self.assertEqual(
            [e["role"] for e in fleet["engines"]], ["prefill", "prefill", "decode", "decode"]
        )
        self.assertTrue(all(e["url"].startswith("http://127.0.0.1:") for e in fleet["engines"]))
        _, ports = template._port_layout(self.spec, 4)
        self.assertEqual(len(ports), 13)

    def test_default_template_accepts_an_eight_gib_cuda_gpu(self):
        self.spec = template.default_template()
        self.spec["model"].update(
            filename=self.gguf.name,
            sha256=hashlib.sha256(b"synthetic").hexdigest(),
            tokenizer_sha256={},
        )
        self.spec["runtime"].pop("gguf_plugin_python_sha256", None)
        self.assertEqual(self.spec["allocation"]["engine_count"], 2)
        self.assertNotIn("product", self.spec["gpu"])
        self.assertNotIn("minimum_total_mib", self.spec["gpu"])
        self.assertEqual(self.spec["runtime"]["model_dtype"], "float16")
        profile = self.spec["profile"]
        sweep = Sweep(
            prefill_lens=tuple(profile["prefill_lens"]),
            decode_input_lens=tuple(profile["decode_input_lens"]),
            decode_concurrency=tuple(profile["decode_concurrency"]),
            decode_tokens=profile["decode_tokens"],
            cached_prefix_lens=tuple(profile["cached_prefix_lens"]),
            cached_suffix_lens=tuple(profile["cached_suffix_lens"]),
        )
        runtime = self.spec["runtime"]
        self.assertEqual(
            bounded_sweep(sweep, runtime["max_model_len"], runtime["max_num_seqs"]), sweep
        )
        self.initialize_with(
            self.spec,
            gpu_name="NVIDIA Test GPU",
            memory={"total_mib": 8192, "used_mib": 0},
            model_path=self.gguf,
        )
        fleet = lifecycle.read(self.root / "fleet.json")
        self.assertEqual([engine["role"] for engine in fleet["engines"]], ["prefill", "decode"])
        self.assertEqual(fleet["hardware"]["accelerator"], "NVIDIA Test GPU")

    def small_spec(self):
        spec = template.default_template()
        spec["model"].update(
            filename=self.gguf.name,
            sha256=hashlib.sha256(b"synthetic").hexdigest(),
            tokenizer_sha256={},
        )
        spec["runtime"].pop("gguf_plugin_python_sha256", None)
        return spec

    def small(self, total_mib, used_mib=0, **overrides):
        self.initialize_with(
            self.small_spec(),
            gpu_name="NVIDIA Test GPU",
            memory={"total_mib": total_mib, "used_mib": used_mib},
            model_path=self.gguf,
            **overrides,
        )
        launch = lifecycle.read(self.root / "engine-launch.json")
        return launch["engines"]["engine-1"]["shared_device"]

    def test_the_small_templates_ask_every_gpu_for_the_same_memory(self):
        # An SGLang engine takes its CUDA graphs and runtime beside the pool its fraction sizes.
        for name, allowed in (("small-cuda-v1.json", 7168), ("small-cuda-sglang-v1.json", 9728)):
            self.assertEqual(
                template._read_template(name)["allocation"],
                {"engine_count": 2, "engine_memory_mib": 2867, "device_memory_mib": allowed},
            )
        # On a GPU of 8,192 MiB the vLLM template's MiB values are fractions 0.35 and 0.875.
        shared = self.small(8192)
        self.assertEqual(
            (shared["gpu_memory_utilization"], shared["device_allowance"]), (0.35, 0.875)
        )
        shutil.rmtree(self.root)
        # A GPU of 32 GiB with 8 GiB in use holds the same two budgets.
        shared = self.small(32607, used_mib=8000)
        self.assertEqual(
            (shared["gpu_memory_utilization"], shared["device_allowance"]), (0.088, 0.2199)
        )
        self.assertGreaterEqual(0.088 * 32607, 2867)
        saved = lifecycle.read(self.root / "template.json")["allocation"]
        self.assertEqual(
            saved,
            {
                "engine_count": 2,
                "engine_memory_mib": 2867,
                "device_memory_mib": 7168,
                "gpu_memory_utilization": 0.088,
                "device_allowance": 0.2199,
            },
        )
        fleet = lifecycle.read(self.root / "fleet.json")
        self.assertEqual(fleet["engines"][0]["shared_device"]["gpu_memory_utilization"], 0.088)

    def test_a_gpu_must_hold_the_memory_the_template_states(self):
        with self.assertRaisesRegex(ValueError, "6000 MiB free, 7682 MiB required"):
            self.small(32607, used_mib=26607)
        with self.assertRaisesRegex(
            ValueError, "GPU VRAM of 6144 MiB is below the 7168 MiB the engines are allowed"
        ):
            self.small(6144)
        with self.assertRaisesRegex(
            ValueError, "3 engines of 2867 MiB exceed the 7168 MiB the engines are allowed"
        ):
            self.small(32607, engine_count=3)
        self.assertFalse(self.root.exists())
        with self.assertRaisesRegex(ValueError, "GPU VRAM of 8192 MiB is below the 9728 MiB"):
            self.initialize_with(
                self.sglang_spec(),
                gpu_name="NVIDIA Test GPU",
                memory={"total_mib": 8192, "used_mib": 0},
                model_path=self.model,
                dev=sglang_dev,
            )

    def test_the_allowance_covers_the_engines_rounded_fractions(self):
        # Two fractions of 0.0880 need 0.1760, more than 5734 MiB of this GPU rounds to.
        shared = self.small(32607, engine_memory_mib=2867, device_memory_mib=5734)
        self.assertEqual(
            (shared["gpu_memory_utilization"], shared["device_allowance"]), (0.088, 0.176)
        )

    def test_init_options_size_the_engines_in_mib_or_as_fractions(self):
        shared = self.small(32607, engine_memory_mib=4096, device_memory_mib=10000)
        self.assertEqual(
            (shared["gpu_memory_utilization"], shared["device_allowance"]), (0.1257, 0.3067)
        )
        # A repeated init with the same values reuses the instance, and another value conflicts.
        self.small(32607, engine_memory_mib=4096, device_memory_mib=10000)
        with self.assertRaisesRegex(ValueError, "conflicts with --engine-memory-mib"):
            self.small(32607, engine_memory_mib=2048, device_memory_mib=10000)
        shutil.rmtree(self.root)
        shared = self.small(32607, gpu_memory_utilization=0.2, device_allowance=0.5)
        self.assertEqual((shared["gpu_memory_utilization"], shared["device_allowance"]), (0.2, 0.5))
        self.assertNotIn(
            "engine_memory_mib", lifecycle.read(self.root / "template.json")["allocation"]
        )
        # The same command a second time reuses the instance, and the other kind conflicts.
        self.small(32607, gpu_memory_utilization=0.2, device_allowance=0.5)
        with self.assertRaisesRegex(ValueError, "conflicts with .*--engine-memory-mib"):
            self.small(32607, engine_memory_mib=2867, device_memory_mib=7168)
        shutil.rmtree(self.root)
        for overrides, message in (
            ({"gpu_memory_utilization": 0.2}, "needs both --gpu-memory-utilization and"),
            (
                {"engine_memory_mib": 2000, "device_allowance": 0.5},
                "by fractions of the GPU or in MiB",
            ),
            ({"engine_memory_mib": 0}, "allocation.engine_memory_mib must be a positive integer"),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, message):
                self.small(32607, **overrides)

    def test_the_reference_template_takes_the_mib_pair_in_place_of_its_fractions(self):
        self.initialize(engine_memory_mib=3000, device_memory_mib=14000)
        shared = lifecycle.read(self.root / "engine-launch.json")["engines"]["engine-1"]
        self.assertEqual(shared["shared_device"]["gpu_memory_utilization"], 0.0921)
        self.initialize(engine_memory_mib=3000, device_memory_mib=14000)
        shutil.rmtree(self.root)
        with self.assertRaisesRegex(ValueError, "needs both --engine-memory-mib and"):
            self.initialize(engine_memory_mib=3000)

    def test_a_template_sets_the_engine_ready_window(self):
        spec = self.sglang_spec()
        for value in (0, 1.5, "900"):
            spec["runtime"]["ready_seconds"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ready_seconds"):
                self.initialize_sglang(spec)

    def test_the_trtllm_template_plans_a_valid_shared_runtime(self):
        from narwhal.deployment.launch_engine.backend import launcher

        spec = template._read_template("small-cuda-trtllm-v1.json")
        self.assertEqual(
            spec["model"], template._read_template("small-cuda-sglang-v1.json")["model"]
        )
        # TensorRT-LLM compiles kernels on its first start.
        self.assertEqual(spec["runtime"]["ready_seconds"], 900)
        engine = launcher("trtllm")
        runtime = engine.dev_runtime(spec["runtime"], self.model, 0.0625)
        engine.validate_runtime(runtime)
        self.assertEqual(runtime["memory_reserve_mib"], 3072)
        self.assertEqual(runtime["extra_args"], ["--free_gpu_memory_fraction", "0.0625"])

    def sglang_spec(self):
        spec = template._read_template("small-cuda-sglang-v1.json")
        (self.model / "model.safetensors").write_bytes(b"weights")
        spec["model"].update(
            files_sha256={
                "config.json": hashlib.sha256(b"{}").hexdigest(),
                "model.safetensors": hashlib.sha256(b"weights").hexdigest(),
            },
            tokenizer_sha256={},
        )
        return spec

    def initialize_sglang(self, spec):
        return self.initialize_with(
            spec,
            gpu_name="NVIDIA Test GPU",
            memory={"total_mib": 12288, "used_mib": 0},
            model_path=self.model,
            dev=sglang_dev,
        )

    def test_sglang_template_writes_an_sglang_fleet_with_paired_profiles(self):
        spec = self.sglang_spec()
        self.initialize_sglang(spec)
        fleet = FleetConfig.load(self.root / "fleet.json")
        self.assertEqual((fleet.backend, fleet.connector), ("sglang", "mooncake"))
        allocation = lifecycle.read(self.root / "engine-launch.json")
        runtime = allocation["engines"]["engine-1"]["runtime"]
        self.assertEqual(runtime["backend"], "sglang")
        self.assertIn("--mem-fraction-static", runtime["extra_args"])
        self.assertEqual(runtime["extra_args"][-2:], ["--decode-attention-backend", "flashinfer"])
        # The profile's decode cohorts fit the engine's request cap.
        self.assertEqual(runtime["max_sequences"], spec["runtime"]["max_num_seqs"])
        self.assertLessEqual(max(spec["profile"]["decode_concurrency"]), runtime["max_sequences"])
        self.assertEqual(lifecycle.instance(self.root)["model_path"], str(self.model))
        run = self.root / "run-profiles"
        run.mkdir()
        (run / "profiles-1p1d.json").write_text("{}")
        with patch.object(lifecycle, "_run") as command:
            launch._profiles(run, lifecycle.read(self.root / "fleet.json"), spec)
        args = command.call_args.args[2]
        self.assertNotIn("--colocated", args)
        self.assertFalse(any(arg.startswith("--neighbour-") for arg in args))

    def requested_caps(self):
        launch = lifecycle.read(self.root / "engine-launch.json")
        caps = []
        for record in launch["engines"].values():
            args, _ = sglang_plan.serve_args(
                record, model="/model", served_name="m", host="127.0.0.1", port=1, kv_events=None
            )
            cap = record["runtime"].get("max_sequences")
            caps.append((cap, option(args, "--max-running-requests")))
        return caps

    def test_sglang_template_sets_the_engine_request_cap(self):
        spec = self.sglang_spec()
        spec["runtime"]["max_num_seqs"] = 6
        self.initialize_sglang(spec)
        self.assertEqual(self.requested_caps(), [(6, "6"), (6, "6")])

    def test_sglang_template_without_a_request_cap_requests_the_launch_default(self):
        spec = self.sglang_spec()
        spec["runtime"].pop("max_num_seqs", None)
        self.initialize_sglang(spec)
        self.assertEqual(self.requested_caps(), [(None, "256"), (None, "256")])

    def test_sglang_template_rejects_an_invalid_request_cap(self):
        for value in (0, 257, "8", 8.0, True):
            spec = self.sglang_spec()
            spec["runtime"]["max_num_seqs"] = value
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "runtime.max_sequences must be from 1 to 256"),
            ):
                self.initialize_sglang(spec)
            self.assertFalse(self.root.exists())

    def test_sglang_template_rejects_a_changed_checkpoint(self):
        spec = self.sglang_spec()
        (self.model / "model.safetensors").write_bytes(b"other weights")
        with self.assertRaisesRegex(ValueError, "model file model.safetensors differs"):
            self.initialize_sglang(spec)
        self.initialize_sglang(self.sglang_spec())
        (self.model / "model.safetensors").write_bytes(b"other weights")
        with self.assertRaisesRegex(ValueError, "model file model.safetensors changed"):
            lifecycle.up(self.root)

    def test_native_import_checks_report_failures_and_engine_tracebacks(self):
        stderr = "warning\n" * 120 + "Traceback (most recent call last):\n"
        for module, label, traceback_fails in (
            (vllm_dev, "vLLM/NIXL connector", True),
            (sglang_dev, "SGLang", False),
        ):
            with self.subTest(label):
                failure = subprocess.CalledProcessError(1, [], stderr=stderr)
                with (
                    patch.object(subprocess, "run", side_effect=failure) as run,
                    self.assertRaises(ValueError) as caught,
                ):
                    module.check_imports()
                run.assert_called_once_with(
                    [sys.executable, "-c", module.IMPORT_CHECK],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=True,
                )
                self.assertEqual(
                    str(caught.exception), f"native {label} import failed: {stderr[-800:]}"
                )
                for error in (subprocess.TimeoutExpired([], 60), OSError("no interpreter")):
                    with (
                        patch.object(subprocess, "run", side_effect=error),
                        self.assertRaises(ValueError) as caught,
                    ):
                        module.check_imports()
                    self.assertEqual(
                        str(caught.exception), f"native {label} import failed: {error}"
                    )
                completed = subprocess.CompletedProcess([], 0, "", stderr)
                with patch.object(subprocess, "run", return_value=completed):
                    if traceback_fails:
                        with self.assertRaises(ValueError) as caught:
                            module.check_imports()
                        self.assertEqual(
                            str(caught.exception),
                            f"native {label} import reported: {stderr[-800:]}",
                        )
                    else:
                        module.check_imports()

    def test_measured_reference_requires_its_gpu_product(self):
        with (
            patch.object(
                template,
                "_gpu_rows",
                return_value=[{"name": "NVIDIA Test GPU", "uuid": "GPU-test"}],
            ),
            self.assertRaisesRegex(ValueError, "template requires NVIDIA GeForce RTX 5090"),
        ):
            template.materialize(
                self.root,
                model_dir=self.model,
                model_path=self.gguf,
                fabric_interface="lo",
                template=self.spec,
            )

    def test_init_records_the_engine_credential_reference(self):
        with patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": "synthetic-key"}):
            self.initialize()
            fleet_path = self.root / "fleet.json"
            fleet = FleetConfig.load(fleet_path)
            self.assertEqual(fleet.engine_api_key_env, "NARWHAL_ENGINE_API_KEY")
            self.assertEqual(fleet.engine_headers(), {"authorization": "Bearer synthetic-key"})
            self.assertNotIn("synthetic-key", fleet_path.read_text())

    def test_up_uses_the_same_credential_for_engines_and_fleet_clients(self):
        with patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": ""}):
            self.initialize()

        class Prepared(Exception):
            pass

        for key_env in ("NARWHAL_ENGINE_API_KEY", "CUSTOM_ENGINE_KEY"):
            with self.subTest(key_env=key_env):
                fleet = lifecycle.read(self.root / "fleet.json")
                if key_env == "CUSTOM_ENGINE_KEY":
                    fleet["engine"]["engine_api_key_env"] = key_env
                    lifecycle.write(self.root / "fleet.json", fleet)

                def inspect_preparation(
                    root, module, args, log, default_timeout=300, key_env=key_env
                ):
                    if log != "native-start-shared":
                        return
                    runs = [Path(args[i + 1]) for i, arg in enumerate(args) if arg == "--run"]
                    # The changed fleet file reruns the package stage when the up resumes.
                    package = sorted((root.parents[1] / "package").glob("attempt-*"))[-1]
                    cfg = FleetConfig.load(package / "fleet.json")
                    self.assertEqual(cfg.engine_api_key_env, key_env)
                    for engine_run in runs:
                        values = dict(
                            line.split("=", 1)
                            for line in (engine_run / "engine.env").read_text().splitlines()
                        )
                        self.assertEqual(
                            cfg.engine_headers(),
                            {"authorization": f"Bearer {values['VLLM_API_KEY']}"},
                        )
                    raise Prepared()

                with (
                    patch.dict(
                        os.environ,
                        {
                            "NARWHAL_ENGINE_API_KEY": "synthetic-default-key",
                            "CUSTOM_ENGINE_KEY": "synthetic-custom-key",
                        },
                    ),
                    patch.object(vllm_dev, "check_plugin"),
                    patch.object(lifecycle, "_check_free_ports"),
                    patch.object(
                        lifecycle, "memory_samples", return_value=contextlib.nullcontext()
                    ),
                    patch.object(lifecycle, "_run", side_effect=inspect_preparation),
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(Prepared),
                ):
                    lifecycle.up(self.root)

    def test_four_engine_profiles_cover_both_adjacent_splits(self):
        self.initialize()
        fleet = lifecycle.read(self.root / "fleet.json")
        run = self.root / "run-profiles"
        run.mkdir()
        with patch.object(lifecycle, "_run") as command:
            launch._profiles(run, fleet, self.spec)
        measured = {
            tuple(e["role"] for e in lifecycle.read(path)["engines"])
            for path in run.glob("profile-*.fleet.json")
        }
        self.assertEqual(
            measured,
            {
                ("prefill", "decode", "decode", "decode"),
                ("prefill", "prefill", "decode", "decode"),
                ("prefill", "prefill", "prefill", "decode"),
            },
        )
        merge_args = command.call_args.args[2]
        merged = [merge_args[i + 1] for i, arg in enumerate(merge_args) if arg == "--merge"]
        self.assertEqual(set(merged), {str(run / f"profiles-{p}p{4 - p}d.json") for p in (1, 2, 3)})

    def test_paired_four_engine_profiles_measure_one_split(self):
        self.initialize()
        fleet = lifecycle.read(self.root / "fleet.json")
        spec = json.loads(json.dumps(self.spec))
        for key in [key for key in spec["profile"] if key.startswith("neighbour_")]:
            spec["profile"].pop(key)
        run = self.root / "run-profiles"
        run.mkdir()
        (run / "profiles-2p2d.json").write_text('{"profiles": []}')
        with patch.object(lifecycle, "_run") as command:
            launch._profiles(run, fleet, spec)
        self.assertEqual([call.args[3] for call in command.call_args_list], ["profile-2p2d"])
        self.assertNotIn("--colocated", command.call_args.args[2])
        self.assertEqual((run / "profiles.json").read_text(), '{"profiles": []}')

    def test_up_keeps_profile_progress_on_stderr_and_json_on_stdout(self):
        self.initialize()
        command = MagicMock()
        with (
            contextlib.ExitStack() as stack,
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as progress,
        ):
            stubbed_launch(stack, command)
            self.assertEqual(main(["dev", "up", "--instance", str(self.root)]), 0)

        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "launched")
        self.assertEqual(Path(result["run"]).parent, self.root)
        self.assertEqual(result["router"], lifecycle.instance(self.root)["router_url"])
        self.assertEqual(
            progress.getvalue().splitlines(),
            [
                f"Prepared engine-{number}; review launch.json and run the native runtime check."
                for number in (1, 2, 3, 4)
            ]
            + [f"profiling {prefill} prefill / {4 - prefill} decode" for prefill in (1, 2, 3)],
        )
        self.assertEqual(
            [call.args[3] for call in command.call_args_list],
            [f"engine-{number}" for number in (1, 2, 3, 4)]
            + ["native-start-shared"]
            + [f"attest-{number}" for number in (1, 2, 3, 4)]
            + ["profile-1p3d", "profile-2p2d", "profile-3p1d", "profile-merge"],
        )
        run = Path(result["run"])
        self.assertEqual(
            [
                call.args[1:3]
                for call in command.call_args_list
                if call.args[3].startswith("attest")
            ],
            [
                (
                    "narwhal.deployment.attestation_contract.cli",
                    ["capture", "--run", str(launch_directory(run, number))],
                )
                for number in (1, 2, 3, 4)
            ],
        )
        budgets = {call.args[3]: call.kwargs for call in command.call_args_list}
        self.assertEqual(budgets["native-start-shared"], {"default_timeout": 720})
        start = next(
            c.args[2] for c in command.call_args_list if c.args[3] == "native-start-shared"
        )
        self.assertEqual(start[start.index("--ready-seconds") + 1], "180")
        self.assertEqual(budgets["engine-1"], {})

    def test_an_interrupted_up_resumes_at_the_stage_it_left(self):
        self.initialize()
        command = MagicMock()

        def interrupted(root, module, args, log, default_timeout=300):
            if log == "profile-2p2d":
                raise KeyboardInterrupt()
            helper(root, module, args, log, default_timeout)

        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            stubbed_launch(stack, command)
            helper = command.side_effect
            command.side_effect = interrupted
            with self.assertRaises(KeyboardInterrupt):
                lifecycle.up(self.root)
            state = lifecycle.read(self.root / "lifecycle.json")
            self.assertEqual(state["phase"], "failed")
            # The sidecars and the router were never stopped; the engines' records stay.
            self.assertEqual(
                [record["name"] for record in state["processes"]],
                [f"sidecar-{number}" for number in (1, 2, 3, 4)],
            )
            record = run_record.read(Path(state["run"]) / launch.RECORD)
            self.assertEqual(record["stages"]["profile"]["status"], "cancelled")
            self.assertEqual(record["stages"]["engine-start"]["status"], "passed")
            # The recorded processes still run, so only the stages from profile on run again.
            running = supervision.Observation("running", "running")
            stack.enter_context(patch.object(launch.SUPERVISOR, "check", return_value=running))
            command.reset_mock()
            command.side_effect = helper
            progress = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.assertEqual(lifecycle.up(self.root)["run"], state["run"])
        self.assertEqual(
            [call.args[3] for call in command.call_args_list],
            ["profile-1p3d", "profile-2p2d", "profile-3p1d", "profile-merge"],
        )
        self.assertEqual(progress.getvalue().splitlines()[0], f"resuming {state['run']} at profile")
        record = run_record.read(Path(state["run"]) / launch.RECORD)
        self.assertEqual(record["stages"]["profile"]["attempt"], 2)
        self.assertEqual(record["stages"]["engine-start"]["attempt"], 1)
        self.assertEqual(lifecycle.read(self.root / "lifecycle.json")["phase"], "launched")

    def test_reference_sweep_fits_engine_context_and_concurrency(self):
        profile = self.spec["profile"]
        sweep = Sweep(
            prefill_lens=tuple(profile["prefill_lens"]),
            decode_input_lens=tuple(profile["decode_input_lens"]),
            decode_concurrency=tuple(profile["decode_concurrency"]),
            decode_tokens=profile["decode_tokens"],
            cached_prefix_lens=tuple(profile["cached_prefix_lens"]),
            cached_suffix_lens=tuple(profile["cached_suffix_lens"]),
        )
        runtime = self.spec["runtime"]
        bounded = bounded_sweep(sweep, runtime["max_model_len"], runtime["max_num_seqs"])
        self.assertEqual(replace(bounded, decode_concurrency=sweep.decode_concurrency), sweep)
        self.assertEqual(
            bounded.decode_concurrency, (*sweep.decode_concurrency, runtime["max_num_seqs"])
        )

    def test_repeated_init_preserves_the_existing_instance(self):
        self.initialize()
        path = self.root / "fleet.json"
        path.write_text("operator edit")
        with patch.object(template, "_gpu_rows", side_effect=AssertionError("should preserve")):
            template.materialize(
                self.root,
                model_dir=self.model,
                model_path=self.gguf,
                fabric_interface="lo",
                template=self.spec,
            )
        self.assertEqual(path.read_text(), "operator edit")

    def test_an_instance_missing_a_port_field_needs_a_fresh_init(self):
        self.initialize()
        path = self.root / "instance.json"
        record = json.loads(path.read_text())
        record["ports"]["earlier_first"] = record["ports"].pop("side_channel_first")
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "has no ports.side_channel_first"):
            template.materialize(self.root, template=self.spec)

    def test_cli_reuse_reports_all_conflicts_and_preserves_operator_edits(self):
        self.initialize()
        (self.root / "fleet.json").write_text("operator fleet edit")
        (self.root / "notes.txt").write_text("operator notes")
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as errors,
            patch.object(template, "_gpu_rows", side_effect=AssertionError("reuse is local")),
        ):
            result = main(
                [
                    "dev",
                    "init",
                    "--instance",
                    str(self.root),
                    "--engine-count",
                    "2",
                    "--port-base",
                    "19000",
                ]
            )
        self.assertEqual(result, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("--engine-count", errors.getvalue())
        self.assertIn("--port-base", errors.getvalue())
        self.assertIn("narwhal dev init --instance <new-directory>", errors.getvalue())
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)

    def test_cli_reuse_checks_every_explicit_setting(self):
        self.initialize()
        changed = lifecycle.read(self.root / "template.json")
        changed["runtime"]["max_model_len"] += 1
        template_path = self.parent / "changed-template.json"
        template_path.write_text(json.dumps(changed))
        for flag, value, detail in (
            ("--model", str(self.parent / "other.gguf"), "--model"),
            ("--model-dir", str(self.parent / "other-model"), "--model-dir"),
            ("--gpu", "GPU-other", "--gpu"),
            ("--interface", "eth0", "--interface"),
            ("--gpu-memory-utilization", "0.11", "--gpu-memory-utilization"),
            ("--device-allowance", "0.6", "--device-allowance"),
            ("--template", str(template_path), "--template runtime.max_model_len"),
        ):
            with (
                self.subTest(flag=flag),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(
                    main(["dev", "init", "--instance", str(self.root), flag, value]), 2
                )
                self.assertIn(detail, errors.getvalue())
                self.assertEqual(output.getvalue(), "")

    def test_cli_matching_and_omitted_settings_reuse_custom_instance(self):
        self.initialize(engine_count=2, port_base=19000, device_allowance=0.4)
        (self.root / "fleet.json").write_text("operator fleet edit")
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        matching = [
            "--model",
            str(self.gguf),
            "--model-dir",
            str(self.model),
            "--interface",
            "lo",
            "--gpu",
            "GPU-test",
            "--engine-count",
            "2",
            "--port-base",
            "19000",
            "--gpu-memory-utilization",
            "0.1",
            "--device-allowance",
            "0.4",
            "--template",
            str(self.root / "template.json"),
        ]
        for flags in ([], matching, matching):
            with (
                self.subTest(flags=flags),
                patch.object(
                    template, "default_template", side_effect=AssertionError("use saved settings")
                ),
                patch.object(template, "_gpu_rows", side_effect=AssertionError("reuse is local")),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(main(["dev", "init", "--instance", str(self.root), *flags]), 0)
            self.assertEqual(
                json.loads(output.getvalue()), {"status": "reused", "instance": str(self.root)}
            )
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)

    def test_materialize_rejects_conflicting_explicit_settings(self):
        self.initialize()
        with self.assertRaisesRegex(ValueError, "--engine-count"):
            template.materialize(self.root, engine_count=2)
        self.spec["allocation"]["engine_count"] = 2
        with self.assertRaisesRegex(ValueError, "--template allocation.engine_count"):
            self.initialize()

    def test_init_help_explains_reuse_and_configuration_changes(self):
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            self.assertRaises(SystemExit) as exit,
        ):
            main(["dev", "init", "--help"])
        self.assertEqual(exit.exception.code, 0)
        help_text = " ".join(output.getvalue().split())
        self.assertIn("report reused", help_text)
        self.assertIn("Reuse preserves operator edits", help_text)
        self.assertIn("select a fresh directory with --instance", help_text)

    def test_invalid_memory_and_overlapping_ports_reject_init(self):
        self.spec["allocation"]["device_allowance"] = 0.3
        with self.assertRaisesRegex(ValueError, "budgets exceed"):
            self.initialize()
        self.spec["allocation"]["device_allowance"] = 0.5
        self.spec["ports"]["side_channel_first"] = self.spec["ports"]["engine_first"]
        with self.assertRaisesRegex(ValueError, "collide"):
            self.initialize()
        self.assertFalse(self.root.exists())

    def test_decimal_memory_totals_accept_exact_allowance(self):
        for count, allowance in ((3, 0.3), (6, 0.6), (4, 0.4)):
            with self.subTest(count=count, allowance=allowance):
                self.root = self.parent / f"instance-{count}"
                self.spec["allocation"].update(
                    engine_count=count,
                    gpu_memory_utilization=0.1,
                    device_allowance=allowance,
                )
                self.initialize()
                fleet = FleetConfig.load(self.root / "fleet.json")
                self.assertEqual(len(fleet.engines), count)
                self.assertEqual(
                    lifecycle.read(self.root / "template.json")["allocation"],
                    self.spec["allocation"],
                )

    def test_decimal_memory_totals_reject_strict_overage_and_nonfinite_values(self):
        for fraction, allowance in (
            (0.10000000000000002, 0.3),
            (0.1, 0.29999999999999993),
            (float("nan"), 0.3),
            (0.1, float("nan")),
            (float("inf"), 0.3),
            (0.1, float("inf")),
        ):
            with self.subTest(fraction=fraction, allowance=allowance):
                self.spec["allocation"].update(
                    engine_count=3,
                    gpu_memory_utilization=fraction,
                    device_allowance=allowance,
                )
                with self.assertRaisesRegex(ValueError, "budgets exceed"):
                    self.initialize()
                self.assertFalse(self.root.exists())

    def test_model_replacement_after_init_rejects_up(self):
        self.initialize()
        self.gguf.write_bytes(b"replacement model")
        with self.assertRaisesRegex(ValueError, "model file synthetic.gguf changed"):
            lifecycle.up(self.root)
        self.assertFalse((self.root / "lifecycle.json").exists())

    def test_interpreter_aliases_share_an_environment_but_other_venvs_do_not(self):
        self.initialize()
        config = lifecycle.read(self.root / "instance.json")
        aliases = self.parent / "venv" / "bin"
        aliases.mkdir(parents=True)
        for name in ("python", "python3"):
            (aliases / name).symlink_to(sys.executable)
        config["python_executable"] = str(aliases / "python3")
        lifecycle.write(self.root / "instance.json", config)
        with patch.object(lifecycle.sys, "executable", str(aliases / "python")):
            self.assertEqual(lifecycle.instance(self.root), config)
        other = self.parent / "other" / "bin"
        other.mkdir(parents=True)
        (other / "python").symlink_to(sys.executable)
        with (
            patch.object(lifecycle.sys, "executable", str(other / "python")),
            self.assertRaisesRegex(ValueError, "Python environment"),
        ):
            lifecycle.instance(self.root)

    def test_occupied_port_rejects_up_before_process_creation(self):
        self.initialize()
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            spec = lifecycle.read(self.root / "template.json")
            spec["ports"]["router"] = occupied.getsockname()[1]
            lifecycle.write(self.root / "template.json", spec)
            with patch.object(launch, "run") as launched:
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    lifecycle.up(self.root)
                launched.assert_not_called()
        self.assertFalse((self.root / "lifecycle.json").exists())

    def test_port_closed_by_its_server_stays_available(self):
        with socket.socket() as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            with socket.create_connection(("127.0.0.1", port)) as client:
                accepted, _ = server.accept()
                accepted.close()
                client.recv(1)
        with socket.socket() as probe, self.assertRaises(OSError):
            probe.bind(("127.0.0.1", port))
        template._check_free_ports({port}, "127.0.0.1")

    def child(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
        )

        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)

        self.addCleanup(cleanup)
        return process

    def test_down_stops_an_engine_that_a_failed_start_recorded(self):
        self.initialize()
        process = self.child()
        identity = lifecycle.native_engine.process_identity(process.pid)

        def failed_start(root, module, args, log, default_timeout=300):
            if log.startswith("native-start"):
                engine = Path(args[args.index("--run") + 1])
                lifecycle.write(engine / "native-process.json", identity)
                raise lifecycle.LifecycleOperationError("engine-2 model load failed")

        command = MagicMock()
        with (
            contextlib.ExitStack() as stack,
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaisesRegex(lifecycle.LifecycleOperationError, "engine-2 model load failed"),
        ):
            stubbed_launch(stack, command)
            command.side_effect = failed_start
            lifecycle.up(self.root)
        # A failed up keeps what its stages recorded, so the next up can resume.
        self.assertEqual(lifecycle.read(self.root / "lifecycle.json")["phase"], "failed")
        self.assertIsNone(process.poll())
        self.assertEqual(lifecycle.down(self.root)["status"], "stopped")
        process.wait(timeout=5)
        self.assertIsNotNone(process.returncode)

    def test_stale_pid_record_cannot_stop_a_reused_process(self):
        self.initialize()
        process = self.child()
        identity = lifecycle.native_engine.process_identity(process.pid)
        identity["start_ticks"] += 1
        run = self.root / "run-test"
        run.mkdir()
        lifecycle.write(
            self.root / "lifecycle.json",
            {
                "phase": "launched",
                "run": str(run),
                "processes": [{"name": "router", "identity": identity}],
            },
        )
        self.assertEqual(lifecycle.down(self.root)["status"], "stopped")
        self.assertIsNone(process.poll())

    def test_up_refuses_an_exported_router_token_before_any_stage(self):
        self.initialize()
        command = MagicMock()
        with (
            contextlib.ExitStack() as stack,
            patch.dict(os.environ, {"NARWHAL_ROUTER_TOKEN": "short"}),
            self.assertRaisesRegex(ValueError, "NARWHAL_ROUTER_TOKEN must hold"),
        ):
            stubbed_launch(stack, command)
            lifecycle.up(self.root)
        command.assert_not_called()
        self.assertFalse((self.root / "lifecycle.json").exists())

    def test_status_and_down_find_an_engine_that_0_13_0_recorded(self):
        # 0.13.0 recorded each engine only in run/engine-<n>/native-process.json.
        self.initialize()
        process = self.child()
        run = self.root / "run-0130"
        (run / "engine-1").mkdir(parents=True)
        lifecycle.write(
            run / "engine-1" / "native-process.json",
            lifecycle.native_engine.process_identity(process.pid),
        )
        lifecycle.write(
            self.root / "lifecycle.json", {"phase": "launched", "run": str(run), "processes": []}
        )
        self.assertIn("engine-1", lifecycle.status(self.root)["processes"])
        self.assertEqual(lifecycle.down(self.root)["status"], "stopped")
        process.wait(timeout=5)
        self.assertIsNotNone(process.returncode)

    def test_down_waits_for_workers_after_the_leader_exits(self):
        self.initialize()
        with process_group_with_worker() as (leader, _):
            identity = lifecycle.native_engine.process_identity(leader.pid)
            run = self.root / "run-test"
            run.mkdir()
            lifecycle.write(
                self.root / "lifecycle.json",
                {
                    "phase": "launched",
                    "run": str(run),
                    "processes": [{"name": "router", "identity": identity}],
                },
            )
            terminate = lifecycle.native_engine.terminate
            with patch.object(
                lifecycle.native_engine,
                "terminate",
                side_effect=lambda owned, grace: terminate(owned, grace_seconds=0.05),
            ):
                self.assertEqual(lifecycle.down(self.root)["status"], "stopped")
            self.assertEqual(lifecycle.native_engine.group_members(identity), {})
            self.assertEqual(lifecycle.read(run / "teardown.json")["stopped"], ["router"])

    def test_exited_leader_keeps_surviving_workers_visible_in_status_and_down(self):
        self.initialize()
        with process_group_with_worker() as (leader, worker):
            identity = lifecycle.native_engine.process_identity(leader.pid)
            leader.terminate()
            leader.wait(timeout=5)
            run = self.root / "run-test"
            run.mkdir()
            (run / "fleet.json").write_bytes((self.root / "fleet.json").read_bytes())
            lifecycle.write(
                self.root / "lifecycle.json",
                {
                    "phase": "stopped",
                    "run": str(run),
                    "processes": [{"name": "router", "identity": identity}],
                },
            )
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
            with patch.object(
                lifecycle.httpx, "Client", return_value=httpx.Client(transport=transport)
            ):
                result = lifecycle.status(self.root)
            self.assertEqual(result["status"], "degraded")
            self.assertEqual(result["surviving_processes"], {"router": [worker]})
            with self.assertRaisesRegex(ValueError, "require operator inspection"):
                lifecycle.down(self.root)
            state = lifecycle.read(self.root / "lifecycle.json")
            self.assertEqual(state["phase"], "degraded")
            self.assertIn(str(worker), state["errors"][0])
            self.assertIn(worker, lifecycle.native_engine.group_members(identity))

    def test_saved_ready_state_requires_current_kv_evidence(self):
        self.initialize()
        run = self.root / "run-test"
        run.mkdir()
        (run / "fleet.json").write_bytes((self.root / "fleet.json").read_bytes())
        state = {
            "phase": "ready",
            "run": str(run),
            "verification": str(run / "verify-test"),
            "processes": [
                {"name": f"p{i}", "identity": synthetic_identity(i + 1)} for i in range(9)
            ],
        }
        lifecycle.write(self.root / "lifecycle.json", state)
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        with (
            patch.object(lifecycle.native_engine, "owns_process", return_value=True),
            patch.object(lifecycle.httpx, "Client", return_value=httpx.Client(transport=transport)),
            patch.object(
                lifecycle, "verify_directed_kv_evidence", return_value=["consumer process changed"]
            ),
        ):
            result = lifecycle.status(self.root)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("consumer process changed", result["problems"])

    def timeout_helper(self, path, stage):
        return stages.run(
            [
                sys.executable,
                "-c",
                "import time; print('retained output',flush=True); time.sleep(30)",
            ],
            stage=stage,
            log=path / (stage + ".log"),
            timeout=0.1,
        )

    def test_startup_timeout_retains_failure_and_allows_status_down(self):
        self.initialize()

        def start(root, module, args, log, default_timeout=300):
            if log == "native-start-shared":
                self.timeout_helper(root, log)

        command = MagicMock()
        with (
            contextlib.ExitStack() as stack,
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(stages.StageTimeout),
        ):
            stubbed_launch(stack, command)
            command.side_effect = start
            lifecycle.up(self.root)
        state = lifecycle.read(self.root / "lifecycle.json")
        self.assertEqual(state["failure"]["stage"], "native-start-shared")
        self.assertTrue(Path(state["failure"]["context"]["evidence"]).exists())
        self.assertEqual(lifecycle.status(self.root)["status"], "stopped")
        self.assertEqual(lifecycle.down(self.root)["status"], "stopped")

    def test_verification_timeout_retains_attempt_and_degraded_status(self):
        self.initialize()
        run = self.root / "run-test"
        run.mkdir()
        (run / "fleet.json").write_bytes((self.root / "fleet.json").read_bytes())
        lifecycle.write(
            self.root / "lifecycle.json",
            {
                "run": str(run),
                "phase": "ready",
                "processes": [],
                "verification": "old-evidence",
            },
        )

        def preflight(path, module, args, stage):
            self.timeout_helper(path, stage)

        with (
            patch.object(lifecycle, "_run", side_effect=preflight),
            patch.object(lifecycle, "memory_samples", return_value=contextlib.nullcontext()),
            self.assertRaises(stages.StageTimeout),
        ):
            lifecycle.verify(self.root)
        state = lifecycle.read(self.root / "lifecycle.json")
        self.assertEqual(state["phase"], "degraded")
        self.assertNotIn("verification", state)
        self.assertTrue(Path(state["failed_verification"]).exists())
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        with patch.object(
            lifecycle.httpx, "Client", return_value=httpx.Client(transport=transport)
        ):
            result = lifecycle.status(self.root)
        self.assertEqual(result["status"], "degraded")
        self.assertTrue(any("preflight exhausted" in problem for problem in result["problems"]))
        self.assertEqual(lifecycle.down(self.root)["status"], "stopped")

    def launched_instance(self):
        self.initialize()
        run = self.root / "run-test"
        run.mkdir()
        (run / "fleet.json").write_bytes((self.root / "fleet.json").read_bytes())
        lifecycle.write(
            self.root / "lifecycle.json",
            {
                "phase": "launched",
                "run": str(run),
                "processes": [
                    {"name": f"p{i}", "identity": synthetic_identity(i + 1)} for i in range(9)
                ],
            },
        )
        return run

    def test_failed_canary_survives_status_until_successful_verification(self):
        run = self.launched_instance()
        answer = "4"
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"choices": [{"message": {"content": answer}}]}
            )
        )
        client = httpx.Client
        with (
            patch.object(lifecycle.native_engine, "owns_process", return_value=True),
            patch.object(lifecycle, "memory_samples", return_value=contextlib.nullcontext()),
            patch.object(lifecycle, "_run") as preflight,
            patch.object(
                lifecycle.httpx, "Client", side_effect=lambda **kwargs: client(transport=transport)
            ),
            patch.object(lifecycle, "verify_directed_kv_evidence", return_value=[]),
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(
                    main(["dev", "verify", "--instance", str(self.root), "--format", "json"]), 4
                )
            self.assertEqual(json.loads(output.getvalue())["status"], "error")
            self.assertEqual(main(["dev", "verify", "--instance", str(self.root)]), 1)
            state = lifecycle.read(self.root / "lifecycle.json")
            self.assertEqual(state["phase"], "degraded")
            failure = state["verification_failure"]
            self.assertIn("routed arithmetic canary expected 5", errors.getvalue())
            self.assertIn("routed arithmetic canary expected 5", failure["reason"])
            evidence = Path(failure["evidence"])
            self.assertEqual(evidence.parent, run)
            self.assertEqual(lifecycle.read(evidence / "failure.json"), failure)
            self.assertEqual(
                lifecycle.read(evidence / "completion.json")["choices"][0]["message"]["content"],
                "4",
            )
            for _ in range(2):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(main(["dev", "status", "--instance", str(self.root)]), 1)
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], "degraded")
                self.assertEqual(result["verification_failure"], failure)
                self.assertEqual(result["problems"], [f"verification failed: {failure['reason']}"])

            def inspect_retry(*args):
                result = lifecycle.status(self.root)
                self.assertEqual(result["status"], "degraded")
                self.assertEqual(result["verification_failure"], failure)

            preflight.side_effect = inspect_retry
            answer = "5"
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["dev", "verify", "--instance", str(self.root)]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result["status"], "ready")
            self.assertEqual(result["problems"], [])
            self.assertNotIn("verification_failure", result)
            state = lifecycle.read(self.root / "lifecycle.json")
            self.assertEqual(state["phase"], "ready")
            self.assertNotIn("verification_failure", state)
            self.assertNotEqual(state["verification"], str(evidence))
            self.assertEqual(lifecycle.read(evidence / "failure.json"), failure)

    def test_verification_reads_engine_metrics_from_the_backend_route(self):
        run = self.launched_instance()
        fleet = lifecycle.read(run / "fleet.json")
        fleet["engine"]["backend"] = "trtllm"
        (run / "fleet.json").write_text(json.dumps(fleet))
        paths = []

        def reply(request):
            paths.append((request.url.port, request.url.path))
            return httpx.Response(200, json={"choices": [{"message": {"content": "5"}}]})

        client = httpx.Client
        with (
            patch.object(lifecycle.native_engine, "owns_process", return_value=True),
            patch.object(lifecycle, "memory_samples", return_value=contextlib.nullcontext()),
            patch.object(lifecycle, "_run"),
            patch.object(
                lifecycle.httpx,
                "Client",
                side_effect=lambda **kwargs: client(transport=httpx.MockTransport(reply)),
            ),
            patch.object(lifecycle, "verify_directed_kv_evidence", return_value=[]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["dev", "verify", "--instance", str(self.root)]), 0)
        engines = {httpx.URL(e["url"]).port for e in fleet["engines"]}
        self.assertEqual(
            {path for port, path in paths if port in engines and "metrics" in path},
            {"/prometheus/metrics"},
        )
        router = httpx.URL(lifecycle.read(self.root / "instance.json")["router_url"]).port
        self.assertIn((router, "/metrics"), paths)

    def test_subprocess_failure_retains_diagnostic_after_progress(self):
        run = self.launched_instance()
        profile = run / "profiles.json"
        profile.write_text("{")
        (self.parent / "preflight_failure.py").write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "print('profile')\n"
            "try:\n"
            "    json.loads(Path(sys.argv[1]).read_text())\n"
            "except ValueError as error:\n"
            "    print(f'narwhal-check: profile {sys.argv[1]}: {error}', file=sys.stderr)\n"
            "    sys.exit(2)\n"
        )
        invoke = lifecycle._run

        def preflight(root, module, args, log):
            invoke(root, "preflight_failure", [str(profile)], log)

        with (
            patch.dict(os.environ, {"PYTHONPATH": str(self.parent), "PYTHONUNBUFFERED": ""}),
            patch.object(lifecycle, "memory_samples", return_value=contextlib.nullcontext()),
            patch.object(lifecycle, "_run", side_effect=preflight),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(["dev", "verify", "--instance", str(self.root)]), 1)
        self.assertEqual(stdout.getvalue(), "")
        state = lifecycle.read(self.root / "lifecycle.json")
        self.assertEqual(state["phase"], "degraded")
        failure = state["verification_failure"]
        evidence = Path(failure["evidence"])
        log = evidence / "preflight.log"
        lines = log.read_text().splitlines()
        stage = lifecycle.read(next(evidence.glob("preflight.log.*.stage.json")))
        self.assertEqual(Path(stage["stdout"]).read_text().splitlines(), ["profile"])
        self.assertIn("Expecting property name enclosed in double quotes", lines[-1])
        for detail in ("preflight exited 2", str(profile), lines[-1], str(log)):
            self.assertIn(detail, failure["reason"])
            self.assertIn(detail, stderr.getvalue())
        self.assertEqual(lifecycle.read(evidence / "failure.json"), failure)

    def test_completed_teardown_resolves_failed_verification(self):
        run = self.launched_instance()
        state = lifecycle.read(self.root / "lifecycle.json")
        failure = {"reason": "failed qualification", "evidence": str(run / "verify-test")}
        state.update(phase="degraded", verification_failure=failure)
        lifecycle.write(self.root / "lifecycle.json", state)
        with (
            patch.object(lifecycle.native_engine, "group_members", return_value={1: {}}),
            patch.object(lifecycle.native_engine, "terminate", side_effect=ValueError("owned")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(["dev", "down", "--instance", str(self.root)]), 1)
        state = lifecycle.read(self.root / "lifecycle.json")
        self.assertEqual(state["phase"], "degraded")
        self.assertEqual(state["verification_failure"], failure)
        with (
            patch.object(lifecycle.native_engine, "group_members", return_value={}),
            patch.object(lifecycle.native_engine, "owns_process", return_value=False),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(main(["dev", "down", "--instance", str(self.root)]), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "stopped")
        self.assertNotIn("verification_failure", lifecycle.read(self.root / "lifecycle.json"))

    def test_new_instance_status_and_down_are_stopped(self):
        self.initialize()
        for operation in (lifecycle.status, lifecycle.down, lifecycle.down):
            self.assertEqual(operation(self.root)["status"], "stopped")
        self.assertEqual(main(["dev", "status", "--instance", str(self.root)]), 0)

    def test_malformed_lifecycle_reports_its_path_and_field_before_operating(self):
        self.initialize()
        path = self.root / "lifecycle.json"
        for document, field in (
            ({}, "run"),
            ({"run": [], "phase": "launched", "processes": []}, "run"),
            ({"run": str(self.root), "phase": "launched", "processes": {}}, "processes"),
            (
                {"run": str(self.root), "phase": "ready", "processes": [], "verification": 123},
                "verification",
            ),
            (
                {"run": str(self.root), "phase": "degraded", "processes": [], "failure": []},
                "failure",
            ),
            (
                {
                    "run": str(self.root),
                    "phase": "degraded",
                    "processes": [],
                    "failed_verification": 123,
                },
                "failed_verification",
            ),
        ):
            lifecycle.write(path, document)
            original = path.read_bytes()
            for action in ("up", "verify", "status", "down"):
                with (
                    self.subTest(document=document, action=action),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertEqual(main(["dev", action, "--instance", str(self.root)]), 2)
                self.assertEqual(stdout.getvalue(), "")
                for text in (f"narwhal: dev {action}", str(path), field):
                    self.assertIn(text, stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertEqual(path.read_bytes(), original)

    def test_malformed_completion_retains_failure_and_degraded_status(self):
        run = self.launched_instance()
        client = httpx.Client
        for result in ({}, [], {"choices": []}, {"choices": [{"message": {"content": None}}]}):
            transport = httpx.MockTransport(
                lambda request, body=result: httpx.Response(200, json=body)
            )
            with (
                self.subTest(result=result),
                patch.object(lifecycle.native_engine, "owns_process", return_value=True),
                patch.object(lifecycle, "memory_samples", return_value=contextlib.nullcontext()),
                patch.object(lifecycle, "_run"),
                patch.object(
                    lifecycle.httpx,
                    "Client",
                    side_effect=lambda transport=transport, **kwargs: client(transport=transport),
                ),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(main(["dev", "verify", "--instance", str(self.root)]), 1)
                self.assertEqual(stdout.getvalue(), "")
                state = lifecycle.read(self.root / "lifecycle.json")
                self.assertEqual(state["phase"], "degraded")
                failure = state["verification_failure"]
                evidence = Path(failure["evidence"])
                self.assertEqual(evidence.parent, run)
                self.assertEqual(json.loads((evidence / "completion.json").read_text()), result)
                self.assertEqual(lifecycle.read(evidence / "failure.json"), failure)
                self.assertIn("choices[0].message.content", failure["reason"])
                self.assertIn(str(evidence / "completion.json"), stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                with contextlib.redirect_stdout(io.StringIO()) as status:
                    self.assertEqual(main(["dev", "status", "--instance", str(self.root)]), 1)
                current = json.loads(status.getvalue())
                self.assertEqual(current["status"], "degraded")
                self.assertEqual(current["verification_failure"], failure)

    def test_unexpected_lifecycle_code_error_propagates(self):
        self.initialize()
        with (
            patch.object(lifecycle, "status", side_effect=RuntimeError("implementation")),
            self.assertRaisesRegex(RuntimeError, "implementation"),
        ):
            main(["dev", "status", "--instance", str(self.root)])

    def test_malformed_saved_template_retains_the_input_error_diagnostic(self):
        self.initialize()
        lifecycle.write(self.root / "template.json", {})
        with (
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(["dev", "up", "--instance", str(self.root)]), 2)
        self.assertEqual(stdout.getvalue(), "")
        for text in ("narwhal: dev up", str(self.root), "runtime"):
            self.assertIn(text, stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_malformed_process_identities_fail_before_native_inspection(self):
        run = self.launched_instance()
        state_path = self.root / "lifecycle.json"
        state = lifecycle.read(state_path)
        engine = launch_directory(run, 1)
        engine.mkdir(parents=True)
        identity_path = engine / "native-process.json"
        invalid = [({}, "pid")]
        invalid.extend(
            ({**synthetic_identity(), field: value}, field)
            for field, values in (
                ("pid", (0, -1, True, "1")),
                ("boot_id", ("", " ", 123)),
                ("start_ticks", (-1, False, "0")),
            )
            for value in values
        )
        for location in ("lifecycle", "engine"):
            for identity, field in invalid:
                lifecycle.write(state_path, state)
                identity_path.unlink(missing_ok=True)
                if location == "lifecycle":
                    changed = {**state, "processes": [{"name": "router", "identity": identity}]}
                    lifecycle.write(state_path, changed)
                    path = state_path
                    context = f"processes[0].identity.{field}"
                else:
                    lifecycle.write(identity_path, identity)
                    path = identity_path
                    context = f"identity.{field}"
                original = path.read_bytes()
                for action in ("status", "down"):
                    with (
                        self.subTest(location=location, identity=identity, action=action),
                        patch.object(lifecycle.native_engine, "owns_process") as owns,
                        patch.object(lifecycle.native_engine, "group_members") as groups,
                        patch.object(lifecycle.native_engine, "terminate") as terminate,
                        contextlib.redirect_stdout(io.StringIO()) as stdout,
                        contextlib.redirect_stderr(io.StringIO()) as stderr,
                    ):
                        self.assertEqual(main(["dev", action, "--instance", str(self.root)]), 2)
                    self.assertEqual(stdout.getvalue(), "")
                    for text in (f"narwhal: dev {action}", str(path), context):
                        self.assertIn(text, stderr.getvalue())
                    self.assertNotIn("Traceback", stderr.getvalue())
                    self.assertEqual(path.read_bytes(), original)
                    owns.assert_not_called()
                    groups.assert_not_called()
                    terminate.assert_not_called()

    def test_lifecycle_lock_rejects_overlapping_mutations(self):
        self.initialize()
        with lifecycle.locked(self.root), self.assertRaisesRegex(ValueError, "another lifecycle"):
            lifecycle.down(self.root)

    def test_tokenizer_mismatch_rejects_before_gpu_access(self):
        self.spec["model"]["tokenizer_sha256"] = {"config.json": "0" * 64}
        with self.assertRaisesRegex(ValueError, "tokenizer file config.json"):
            self.initialize()


class FabricAddressTests(unittest.TestCase):
    def test_reads_the_loopback_address_without_an_ip_command(self):
        with patch.object(template.subprocess, "run", side_effect=AssertionError("ran a command")):
            self.assertEqual(template._address("lo"), "127.0.0.1")

    def test_counts_labelled_aliases_and_skips_other_interfaces(self):
        entries = [
            (b"fabric0", "192.0.2.1"),
            (b"fabric0:1", "192.0.2.2"),
            (b"fabric01", "192.0.2.3"),
            (b"lo", "127.0.0.1"),
        ]
        nodes = [template._Ifaddrs() for _ in entries]
        addresses = []
        for index, (label, address) in enumerate(entries):
            raw = (ctypes.c_ubyte * 16)()
            ctypes.c_ushort.from_buffer(raw).value = socket.AF_INET
            raw[4:8] = socket.inet_aton(address)
            addresses.append(raw)
            nodes[index].ifa_name = label
            nodes[index].ifa_addr = ctypes.addressof(raw)
            if index + 1 < len(nodes):
                nodes[index].ifa_next = ctypes.pointer(nodes[index + 1])

        class Libc:
            def getifaddrs(self, out):
                ctypes.cast(out, ctypes.POINTER(ctypes.POINTER(template._Ifaddrs)))[0] = (
                    ctypes.pointer(nodes[0])
                )
                return 0

            def freeifaddrs(self, head):
                self.freed = True

        libc = Libc()
        with patch.object(template.ctypes, "CDLL", return_value=libc):
            self.assertEqual(template._ipv4_addresses("fabric0"), ["192.0.2.1", "192.0.2.2"])
        self.assertTrue(libc.freed)

    def test_refuses_an_interface_name_with_other_characters(self):
        with self.assertRaisesRegex(ValueError, "Linux network interface name"):
            template._address("eth0; true")

    def test_refuses_a_missing_interface(self):
        with self.assertRaisesRegex(ValueError, "is unavailable"):
            template._address("narwhal-missing0")

    def test_refuses_an_interface_without_exactly_one_ipv4_address(self):
        for found in ([], ["192.0.2.1", "192.0.2.2"]):
            with (
                self.subTest(found=found),
                patch.object(socket, "if_nametoindex", return_value=1),
                patch.object(template, "_ipv4_addresses", return_value=found),
                self.assertRaisesRegex(ValueError, "one IPv4 address"),
            ):
                template._address("fabric0")
