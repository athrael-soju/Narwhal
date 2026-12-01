import contextlib
import copy
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.backends import load
from narwhal.backends.llamacpp.dev import PROBE_OUTPUT_TOKENS, LlamacppDirect
from narwhal.deployment import direct_start, native_engine, run_record
from narwhal.deployment.direct_start import DirectEngine, DirectStart, NominalFigures, measure
from narwhal.dev import direct, launch, lifecycle, template
from narwhal.dev.template import _check_free_ports, _read_template
from narwhal.profiling.store import ProfileStore

ROOT = Path(__file__).resolve().parents[2]
MODEL_BYTES = b"simulated model file"
VERSION = "version: 1.0.0-dev (build 12365, commit ae93877c8)\nbuilt with a compiler\n"


class Simulated(DirectStart):
    """Starts the simulated engine in place of an engine binary."""

    # The port of an engine that exits at once.
    crash: int | None = None

    def check(self, binary, runtime):
        return "simulated-1"

    def environment(self, binary):
        return {"PYTHONPATH": str(ROOT)}

    def command(self, binary, engine):
        if self.crash == engine.port:
            return [str(binary), "-c", "raise SystemExit(3)"]
        return [
            str(binary),
            "-m",
            "tools.measurement.simulated_engine",
            "--backend",
            "llamacpp",
            "--iid",
            f"engine-{engine.port}",
            "--port",
            str(engine.port),
            "--token-interval",
            "0.001",
            "--prefill-seconds",
            "0",
            "--state-dir",
            str(engine.shared_dir),
        ]

    def probe(self, served_name):
        return "/v1/completions", {"model": served_name, "prompt": "probe", "max_tokens": 1}

    def figures(self, reply, runtime):
        return NominalFigures(0.0001, 0.002, runtime["context_tokens"] * runtime["slots"], 2)


def free_port_base(count: int) -> int:
    for _ in range(50):
        # Below the ports the kernel hands to outgoing connections.
        base = random.randrange(20000, 32000)
        try:
            _check_free_ports(set(range(base, base + count + 2)), "127.0.0.1")
        except ValueError:
            continue
        return base
    raise AssertionError("no free port range")


class DirectInstance(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.model = self.folder / "model.gguf"
        self.model.write_bytes(MODEL_BYTES)
        self.spec = copy.deepcopy(_read_template("direct-qwen35-08b-v1.json"))
        self.spec["model"]["sha256"] = hashlib.sha256(MODEL_BYTES).hexdigest()
        self.root = self.folder / "instance"
        backend = replace(load("llamacpp"), direct=Simulated)
        for patched in (
            patch.object(direct, "load_backend", return_value=backend),
            patch.object(direct, "_available_mib", return_value=64000),
        ):
            patched.start()
            self.addCleanup(patched.stop)

    def init(self, **changes):
        settings = {
            "template": self.spec,
            "engine_binary": Path(sys.executable),
            "model_path": self.model,
            "engine_count": 2,
            "port_base": free_port_base(2),
            **changes,
        }
        return template.materialize(self.root, **settings)


class DirectInitTests(DirectInstance):
    def test_init_writes_an_instance_whose_engines_start_directly(self):
        self.init(engine_count=4, port_base=(base := free_port_base(4)))
        instance = lifecycle.instance(self.root)
        self.assertEqual(
            {name: instance[name] for name in ("start", "backend", "engine_count", "accelerated")},
            {"start": "direct", "backend": "llamacpp", "engine_count": 4, "accelerated": True},
        )
        self.assertEqual(instance["ports"], {"router": base, "engine_first": base + 1})
        self.assertEqual(instance["engine_version"], "simulated-1")
        fleet = json.loads((self.root / "fleet.json").read_text())
        self.assertEqual(
            [(e["url"], e["role"]) for e in fleet["engines"]],
            [
                (f"http://127.0.0.1:{base + 1 + i}", "prefill" if i < 2 else "decode")
                for i in range(4)
            ],
        )
        self.assertTrue(all("attestation_url" not in e for e in fleet["engines"]))
        self.assertEqual(fleet["engine"]["backend"], "llamacpp")
        self.assertEqual(fleet["serving"], {"admission": "open"})

    def test_init_checks_the_engine_binary_the_model_file_and_host_memory(self):
        for changes, message in (
            ({"engine_binary": None}, "requires an engine binary and a model file"),
            ({"engine_binary": self.model}, "engine binary must name an executable file"),
            ({"model_path": self.folder / "absent.gguf"}, "model path must name a copy of"),
            ({"model_path": Path(__file__)}, "SHA-256 differs from the pinned model revision"),
            ({"engine_count": 9}, "requires 2 to 8 engines"),
            ({"gpu_uuid": "GPU-1"}, "starts its engines directly takes no GPU"),
            ({"engine_memory_mib": 4096}, "starts its engines directly takes no memory in MiB"),
        ):
            with self.subTest(changes=list(changes)), self.assertRaisesRegex(ValueError, message):
                self.init(**changes)
        self.spec["runtime"]["slots"] = 0
        with self.assertRaisesRegex(ValueError, "runtime.slots must be a positive integer"):
            self.init()
        self.spec["runtime"]["slots"] = 2
        with (
            patch.object(direct, "_available_mib", return_value=100),
            self.assertRaisesRegex(ValueError, "100 MiB available, 1400 MiB required"),
        ):
            self.init(accelerated=False)
        self.assertFalse(self.root.exists())
        with patch.object(direct, "_available_mib", return_value=100):
            self.init()

    def test_a_template_that_launches_engines_takes_no_direct_setting(self):
        with self.assertRaisesRegex(ValueError, "takes no engine binary or accelerator"):
            template.materialize(self.root, engine_binary=Path(sys.executable))

    def test_an_instance_is_written_once(self):
        self.init()
        with self.assertRaisesRegex(ValueError, "already holds an instance"):
            template.materialize(self.root, template=template.default_template())


class DirectLifecycleTests(DirectInstance):
    def test_up_keeps_only_the_last_run_beside_the_new_one(self):
        self.init()
        runs = []
        for _ in range(3):
            runs.append(Path(lifecycle.up(self.root)["run"]))
            self.stop()
        self.assertEqual(
            sorted(self.root.glob("run-*")), sorted(runs[1:]), "the first run was removed"
        )

    def test_remove_stops_the_fleet_and_deletes_the_instance(self):
        self.init()
        lifecycle.up(self.root)
        self.addCleanup(lambda: self.root.exists() and self.stop())
        self.assertEqual(lifecycle.remove(self.root)["status"], "removed")
        self.assertFalse(self.root.exists())

    def test_up_starts_one_fleet_at_a_time_unless_told_otherwise(self):
        self.init()
        other = self.folder / "other"
        other.mkdir()
        leader = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
        )
        self.addCleanup(leader.wait)
        self.addCleanup(leader.kill)
        alive = {"name": "engine-1", "identity": native_engine.process_identity(leader.pid)}
        launched = {"phase": "launched", "processes": [alive]}
        (other / "lifecycle.json").write_text(json.dumps(launched))
        lifecycle._started_elsewhere(other, record=True)
        with self.assertRaisesRegex(ValueError, f"a fleet is already up in {other}"):
            lifecycle.up(self.root)
        self.assertFalse((self.root / "lifecycle.json").exists())
        self.assertEqual(lifecycle.up(self.root, alongside=True)["status"], "ready")
        self.stop()
        # A fleet whose processes ended holds nothing, though its record says launched.
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        dead = {"name": "engine-1", "identity": {"pid": ended.pid}}
        (other / "lifecycle.json").write_text(json.dumps({**launched, "processes": [dead]}))
        self.assertFalse(lifecycle._fleet_up(other))
        # A recorded PID that another process took after a reboot holds nothing either.
        reused = {"name": "engine-1", "identity": {**alive["identity"], "boot_id": "other-boot"}}
        (other / "lifecycle.json").write_text(json.dumps({**launched, "processes": [reused]}))
        self.assertFalse(lifecycle._fleet_up(other))
        # An instance whose lock is held is starting or changing.
        with lifecycle.locked(other):
            self.assertTrue(lifecycle._fleet_up(other))
        (other / "lifecycle.json").write_text(json.dumps({"phase": "stopped", "processes": []}))
        self.assertEqual(lifecycle.up(self.root)["status"], "ready")
        self.stop()
        self.assertEqual(lifecycle._started_elsewhere(other, record=False), [])

    def test_up_verifies_the_fleet_and_status_and_down_follow_it(self):
        self.init()
        started = lifecycle.up(self.root)
        self.addCleanup(self.stop)
        self.assertEqual(started["status"], "ready")
        run = Path(started["run"])
        store = ProfileStore(Path(json.loads((run / "fleet.json").read_text())["profiles"]["path"]))
        profiles = [store.get(iid) for iid in ("n1", "n2")]
        self.assertTrue(all(profile.nominal for profile in profiles))
        self.assertEqual(
            (profiles[0].ttft_b, profiles[0].tpot_intercept, profiles[0].decode_max_requests),
            (0.0001, 0.002, 2),
        )
        # The verify stage kept the routed reply in its attempt directory.
        evidence = Path(launch.verification(run))
        self.assertEqual(evidence, run / "launch/stages/verify/attempt-1")
        self.assertTrue(json.loads((evidence / "routed.json").read_text())["reply"].strip())
        status = lifecycle.status(self.root)
        self.assertEqual((status["status"], status["problems"]), ("ready", []))
        self.assertEqual(sorted(status["processes"]), ["engine-1", "engine-2", "router"])
        # A run on a fleet that is up checks it again and skips what still holds.
        again = lifecycle.up(self.root)
        self.assertEqual((again["status"], again["run"]), ("ready", started["run"]))
        record = run_record.read(run / launch.RECORD)
        self.assertEqual(record["stages"]["verify"]["attempt"], 1)
        self.assertEqual(lifecycle.down(self.root)["status"], "stopped")
        instance = lifecycle.instance(self.root)
        ports = instance["ports"]
        _check_free_ports({ports["router"], ports["engine_first"]}, "127.0.0.1")

    def stop(self):
        if json.loads((self.root / "lifecycle.json").read_text())["phase"] != "stopped":
            lifecycle.down(self.root)

    def test_up_hands_an_exported_engine_key_to_the_engines_and_the_fleet_clients(self):
        class Keyed(Simulated):
            key_variable = "SIMULATED_ENGINE_KEY"

        key = "synthetic-engine-key-" + "0" * 43
        backend = replace(load("llamacpp"), direct=Keyed)
        with (
            patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": key}),
            patch.object(direct, "load_backend", return_value=backend),
            patch.object(launch.SUPERVISOR, "start", wraps=launch.SUPERVISOR.start) as start,
            patch.object(launch, "measure", wraps=launch.measure) as measured,
        ):
            self.init()
            run = Path(lifecycle.up(self.root)["run"])
            self.addCleanup(self.stop)
        engines = [c.args[0] for c in start.call_args_list if c.args[0].name.startswith("engine")]
        self.assertEqual([spec.name for spec in engines], ["engine-1", "engine-2"])
        self.assertTrue(all(spec.environment["SIMULATED_ENGINE_KEY"] == key for spec in engines))
        self.assertEqual(measured.call_args.args[3], {"authorization": f"Bearer {key}"})
        for fleet in (self.root / "fleet.json", run / "fleet.json"):
            self.assertEqual(
                json.loads(fleet.read_text())["engine"]["engine_api_key_env"],
                "NARWHAL_ENGINE_API_KEY",
            )
        self.assertNotIn(key, "".join(p.read_text() for p in run.rglob("*.json")))

    def test_a_keyed_fleet_names_engines_that_refuse_an_unkeyed_metrics_scrape(self):
        keyed = {
            "engine": {"backend": "llamacpp", "engine_api_key_env": "NARWHAL_ENGINE_API_KEY"},
            "engines": [{"iid": "n1", "url": "http://192.0.2.10:18101"}],
        }
        path = load("llamacpp").metrics.path
        for fleet, status, notice in (
            (keyed, 401, True),
            (keyed, 200, False),
            ({**keyed, "engine": {"backend": "llamacpp"}}, 401, False),
        ):
            seen: list[httpx.Request] = []

            def answer(request, status=status, seen=seen):
                seen.append(request)
                return httpx.Response(status)

            with (
                self.subTest(status=status, keyed="engine_api_key_env" in fleet["engine"]),
                httpx.Client(transport=httpx.MockTransport(answer)) as client,
                contextlib.redirect_stderr(io.StringIO()) as printed,
            ):
                launch._report_closed_metrics(client, fleet)
            lines = printed.getvalue().splitlines()
            if notice:
                self.assertEqual(len(lines), 1)
                self.assertIn(f"answer {path} with HTTP 401", lines[0])
                self.assertEqual(str(seen[0].url), "http://192.0.2.10:18101" + path)
                self.assertNotIn("authorization", seen[0].headers)
            else:
                self.assertEqual(lines, [])

    def test_up_refuses_an_exported_engine_key_for_engines_that_take_none(self):
        with patch.dict(os.environ, {"NARWHAL_ENGINE_API_KEY": "synthetic-engine-key"}):
            self.init()
            with self.assertRaisesRegex(
                ValueError, "take no API key: unset NARWHAL_ENGINE_API_KEY"
            ):
                lifecycle.up(self.root)
        self.assertEqual(lifecycle.status(self.root)["status"], "stopped")

    def test_every_engine_is_measured_while_all_of_them_serve(self):
        together = threading.Barrier(4, timeout=5)
        lock = threading.Lock()
        served: dict[str, int] = {}

        class Loaded(Simulated):
            def probe_requests(self, runtime):
                return 2

            def figures(self, reply, runtime):
                return NominalFigures(reply["factor"] * 0.001, reply["factor"] * 0.01, 8192, 2)

        def handle(request: httpx.Request) -> httpx.Response:
            # Every request of the fleet is in flight before any of them returns.
            together.wait()
            host = request.url.host
            with lock:
                served[host] = served.get(host, 0) + 1
                nth = served[host]
            # The first engine's replies report 1 and 3, the second engine's 10 and 30.
            return httpx.Response(200, json={"factor": (1 if host == "e1" else 10) * (2 * nth - 1)})

        fleet = {"model": "m", "engines": [{"iid": f"n{i}", "url": f"http://e{i}"} for i in (1, 2)]}
        client = httpx.Client(transport=httpx.MockTransport(handle))
        with patch.object(direct_start.httpx, "Client", return_value=client) as built:
            figures = measure(Loaded(), fleet, self.spec["runtime"])
        self.assertEqual(built.call_args.kwargs["limits"].max_connections, 4)
        self.assertEqual(served, {"e1": 2, "e2": 2})
        self.assertAlmostEqual(figures["n1"].prefill_token_s, 0.002)
        self.assertAlmostEqual(figures["n1"].token_interval_s, 0.02)
        self.assertAlmostEqual(figures["n2"].prefill_token_s, 0.02)
        self.assertAlmostEqual(figures["n2"].token_interval_s, 0.2)
        self.assertEqual(LlamacppDirect().probe_requests({"slots": 3}), 3)

    def test_a_failed_measurement_raises_without_waiting_for_the_others(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.host == "e1":
                return httpx.Response(503, text="loading")
            release.wait(5)
            return httpx.Response(200, json={})

        fleet = {"model": "m", "engines": [{"iid": f"n{i}", "url": f"http://e{i}"} for i in (1, 2)]}
        client = httpx.Client(transport=httpx.MockTransport(handle))
        started = time.monotonic()
        with (
            patch.object(direct_start.httpx, "Client", return_value=client),
            self.assertRaises(httpx.HTTPStatusError),
        ):
            measure(Simulated(), fleet, self.spec["runtime"])
        self.assertLess(time.monotonic() - started, 2)

        class Idle(Simulated):
            def probe_requests(self, runtime):
                return 0

        with self.assertRaisesRegex(ValueError, "at least one request"):
            measure(Idle(), fleet, self.spec["runtime"])

    def test_an_engine_that_exits_fails_up_and_stops_the_engine_that_started(self):
        self.init()
        first = lifecycle.instance(self.root)["ports"]["engine_first"]
        with (
            patch.object(Simulated, "crash", first + 1),
            self.assertRaisesRegex(ValueError, "process exited before .* became healthy"),
        ):
            lifecycle.up(self.root)
        state = json.loads((self.root / "lifecycle.json").read_text())
        # The failed stage stopped the engine it started, so the run holds nothing to resume.
        self.assertEqual(state["phase"], "failed")
        self.assertIn("became healthy", state["failure"]["message"])
        self.assertEqual(state["processes"], [])
        _check_free_ports({first}, "127.0.0.1")
        self.assertEqual(lifecycle.status(self.root)["status"], "stopped")

    def test_up_tells_the_operator_about_a_stale_lock(self):
        self.init()
        with (
            patch("narwhal.dev.launch.measure", side_effect=ValueError("measurement failed")),
            self.assertRaisesRegex(ValueError, "measurement failed"),
        ):
            lifecycle.up(self.root)
        self.addCleanup(self.stop)
        state = json.loads((self.root / "lifecycle.json").read_text())
        directory = Path(state["run"]) / "launch"
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        record = run_record.read(directory)
        owner = {**run_record.owner(), "pid": ended.pid}
        record["lock"] = {"owner": owner, "acquired_at": time.time()}
        run_record.write(directory, record)
        with contextlib.redirect_stderr(io.StringIO()) as progress:
            lifecycle.up(self.root)
        self.assertIn(
            f"narwhal: deploy run: this run found a stale lock of pid {ended.pid} of",
            progress.getvalue(),
        )

    def test_a_failed_up_resumes_at_the_stage_that_failed(self):
        self.init()
        with (
            patch("narwhal.dev.launch.measure", side_effect=ValueError("measurement failed")),
            self.assertRaisesRegex(ValueError, "measurement failed"),
        ):
            lifecycle.up(self.root)
        self.addCleanup(self.stop)
        state = json.loads((self.root / "lifecycle.json").read_text())
        self.assertEqual(state["phase"], "failed")
        engines = {record["name"]: record["identity"] for record in state["processes"]}
        self.assertEqual(sorted(engines), ["engine-1", "engine-2"])
        self.assertTrue(all(map(native_engine.owns_process, engines.values())))
        self.assertEqual(lifecycle.status(self.root)["status"], "degraded")
        # The engines keep logging and saving KV slots while the run waits. Neither restarts them.
        attempt = Path(state["run"]) / "launch/stages/engine-start/attempt-1"
        for name in engines:
            with (attempt / f"{name}.log").open("a") as log:
                log.write("served a request\n")
        (attempt / "slot-files" / "slot-0.bin").write_bytes(b"kv")
        with contextlib.redirect_stderr(io.StringIO()) as progress:
            launched = lifecycle.up(self.root)
        self.assertEqual(Path(launched["run"]), Path(state["run"]))
        resumed_at = [line for line in progress.getvalue().splitlines() if "resuming" in line]
        self.assertEqual(resumed_at, [f"resuming {state['run']} at profile"])
        state = json.loads((self.root / "lifecycle.json").read_text())
        self.assertEqual(state["phase"], "ready")
        resumed = {record["name"]: record["identity"] for record in state["processes"]}
        self.assertEqual({name: resumed[name] for name in engines}, engines)
        self.assertEqual(lifecycle.status(self.root)["status"], "ready")
        # A stopped run starts afresh.
        lifecycle.down(self.root)
        self.assertNotEqual(lifecycle.up(self.root)["run"], launched["run"])

    def test_a_failed_verification_and_a_dead_engine_degrade_the_instance(self):
        self.init()
        with (
            patch.object(launch, "DIRECT_VERIFY_BODY", {"prompt": "x", "max_tokens": 0}),
            self.assertRaises(httpx.HTTPStatusError) as failed,
        ):
            lifecycle.up(self.root)
        self.addCleanup(self.stop)
        self.assertEqual(failed.exception.run_stage, "verify")
        state = json.loads((self.root / "lifecycle.json").read_text())
        self.assertEqual((state["phase"], state["failure"]["stage"]), ("failed", "verify"))
        status = lifecycle.status(self.root)
        self.assertEqual(status["status"], "degraded")
        self.assertIn(state["failure"]["message"], status["problems"])
        # The engines and the router kept running, so the next run resumes at verify.
        with contextlib.redirect_stderr(io.StringIO()) as progress:
            self.assertEqual(lifecycle.up(self.root)["status"], "ready")
        self.assertIn(f"resuming {state['run']} at verify", progress.getvalue())
        self.assertEqual(lifecycle.status(self.root)["status"], "ready")
        state = json.loads((self.root / "lifecycle.json").read_text())
        native_engine.terminate(state["processes"][0]["identity"])
        status = lifecycle.status(self.root)
        self.assertEqual(status["status"], "degraded")
        self.assertIn("engine-1 process identity expired", status["problems"])

    def test_a_changed_engine_binary_or_model_file_stops_up(self):
        self.init()
        with (
            patch.object(Simulated, "check", return_value="simulated-2"),
            self.assertRaisesRegex(ValueError, "engine binary changed after the instance was"),
        ):
            lifecycle.up(self.root)
        self.model.write_bytes(b"another file")
        with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
            lifecycle.up(self.root)


class LlamacppDirectTests(unittest.TestCase):
    def setUp(self):
        self.start = LlamacppDirect()
        self.runtime = {"build": 12365, "context_tokens": 4096, "slots": 2, "extra_args": ["-v"]}
        self.binary = Path("/opt/engine/bin/server")

    def engine(self, **changes) -> DirectEngine:
        settings = {
            "model": Path("/models/m.gguf"),
            "served_name": "m",
            "host": "127.0.0.1",
            "port": 18101,
            "runtime": self.runtime,
            "shared_dir": Path("/run/state"),
            "accelerated": True,
            "threads": 4,
        }
        return DirectEngine(**{**settings, **changes})

    def test_the_command_serves_the_slots_from_one_shared_state_directory(self):
        command = self.start.command(self.binary, self.engine())
        options = dict(zip(command[1::2], command[2::2], strict=False))
        self.assertEqual(command[0], str(self.binary))
        self.assertEqual(
            {name: options[name] for name in ("--ctx-size", "--parallel", "--slot-save-path")},
            {"--ctx-size": "8192", "--parallel": "2", "--slot-save-path": "/run/state"},
        )
        self.assertEqual((options["--alias"], options["--port"]), ("m", "18101"))
        self.assertEqual(command[-1], "-v")
        self.assertEqual((options["--n-gpu-layers"], options["--cache-ram"]), ("all", "0"))
        cpu = self.start.command(self.binary, self.engine(accelerated=False))
        self.assertEqual(cpu[cpu.index("--n-gpu-layers") + 1], "0")

    def test_the_binary_must_be_the_pinned_build(self):
        def reply(stderr: str, code: int = 0):
            return patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], code, "", stderr)
            )

        with reply(VERSION) as run:
            self.assertEqual(self.start.check(self.binary, self.runtime), "b12365-ae93877c8")
        self.assertIn(str(self.binary.parent), run.call_args.kwargs["env"]["LD_LIBRARY_PATH"])
        with (
            reply(VERSION),
            self.assertRaisesRegex(ValueError, "requires llama.cpp build 1; found"),
        ):
            self.start.check(self.binary, {**self.runtime, "build": 1})
        for stderr, code in (("usage", 0), (VERSION, 1)):
            with reply(stderr, code), self.assertRaisesRegex(ValueError, "reported no llama.cpp"):
                self.start.check(self.binary, self.runtime)
        with (
            reply("error while loading shared libraries: libx.so"),
            self.assertRaisesRegex(
                ValueError, "no llama.cpp build: error while loading shared libraries: libx.so"
            ),
        ):
            self.start.check(self.binary, self.runtime)
        with (
            patch.object(subprocess, "run", side_effect=OSError("exec format error")),
            self.assertRaisesRegex(ValueError, "--version failed: exec format error"),
        ):
            self.start.check(self.binary, self.runtime)

    def test_the_figures_come_from_the_probe_reply_timings(self):
        endpoint, body = self.start.probe("m")
        self.assertEqual((endpoint, body["max_tokens"]), ("/v1/completions", PROBE_OUTPUT_TOKENS))
        self.assertEqual((body["cache_prompt"], body["ignore_eos"]), (False, True))
        timings = {"prompt_per_token_ms": 5.0, "predicted_per_token_ms": 12.5}
        self.assertEqual(
            self.start.figures({"timings": timings}, self.runtime),
            NominalFigures(0.005, 0.0125, 8192, 2),
        )
        for reply in ({}, {"timings": {**timings, "prompt_per_token_ms": 0}}, {"timings": []}):
            with self.assertRaisesRegex(ValueError, "no positive timings"):
                self.start.figures(reply, self.runtime)


class CpuQuotaTests(unittest.TestCase):
    """Engine threads follow the CPUs a container's quota allows, not the host's."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cgroups = self.root / "cgroup"
        self.membership = self.root / "membership"

    def write(self, relative: str, text: str) -> None:
        path = self.cgroups / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def quota(self):
        return direct._cgroup_quota(self.cgroups, self.membership)

    def test_v2_takes_the_tightest_limit_along_the_cgroup_path(self):
        self.membership.write_text("0::/pod/app\n")
        self.write("cpu.max", "max 100000\n")
        self.write("pod/cpu.max", "400000 100000\n")
        self.write("pod/app/cpu.max", "250000 100000\n")
        self.assertEqual(self.quota(), 2.5)
        with patch.object(direct.os, "sched_getaffinity", return_value=set(range(16))):
            self.assertEqual(direct.usable_cpus(self.cgroups, self.membership), 3)
            self.assertEqual(direct._threads(4, 3), 1)

    def test_v2_without_a_limit_or_files_leaves_the_affinity(self):
        self.membership.write_text("0::/\n")
        self.assertIsNone(self.quota())
        self.write("cpu.max", "max 100000\n")
        self.assertIsNone(self.quota())
        with patch.object(direct.os, "sched_getaffinity", return_value=set(range(6))):
            self.assertEqual(direct.usable_cpus(self.cgroups, self.membership), 6)

    def test_v1_reads_the_cfs_quota_and_ignores_an_unlimited_one(self):
        self.membership.write_text("12:memory:/docker/x\n4:cpu,cpuacct:/docker/x\n")
        self.write("cpu,cpuacct/cpu.cfs_quota_us", "150000\n")
        self.write("cpu,cpuacct/cpu.cfs_period_us", "100000\n")
        self.assertEqual(self.quota(), 1.5)
        self.write("cpu,cpuacct/cpu.cfs_quota_us", "-1\n")
        self.assertIsNone(self.quota())

    def test_an_unreadable_membership_or_a_quota_below_one_cpu(self):
        self.assertIsNone(self.quota())
        self.membership.write_text("0::/\n")
        self.write("cpu.max", "50000 100000\n")
        with patch.object(direct.os, "sched_getaffinity", return_value=set(range(8))):
            self.assertEqual(direct.usable_cpus(self.cgroups, self.membership), 1)
        self.assertEqual(direct._threads(4, 1), 1)
        self.assertEqual(direct._threads(4, 17), 4)
        self.assertEqual(direct._threads(2, 64), direct.MAX_THREADS)
