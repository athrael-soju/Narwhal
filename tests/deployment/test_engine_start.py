"""Starting a launched engine, shared or alone, and recovering a start the run never recorded."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from narwhal.deployment.launch_engine import start as launch_start
from narwhal.deployment.launch_engine.runtime import digest
from narwhal.deployment.launch_engine.start import (
    start_shared,
    validate_shared_gpu,
    validate_shared_runs,
)
from tests.deployment.fixtures import (
    patched_docker,
)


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


class HostDocker:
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
    NAME = "narwhal-engine-1-0123456789ab"
    LEFT = "a" * 64

    def setUp(self):
        self.run = Path(tempfile.mkdtemp())
        self.plan = {"role": "engine-1", "name": self.NAME}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def started(self) -> None:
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
