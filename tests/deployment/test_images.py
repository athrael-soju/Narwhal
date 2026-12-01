"""Tests for the `images` stage and the deploy commands that need no stage.

The stage pulls and checks each host's release images and copies its role files. Host steps run
in containers of the host image.
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import shlex
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import images, release_manifest, remote
from narwhal.deployment.cli import forward_ports
from narwhal.deployment.hosts import HOST_CAUSE, Host, RemoteError, SignalStop
from narwhal.deployment.launch_engine.backend import launcher
from narwhal.deployment.role_env import ENGINE_FIELDS, helpers
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN
from tests.deployment.fixtures import cuda_engine, launch_document, runtime
from tests.deployment.fleet_files import main
from tools.maintenance.check_publication import private_path

# The fleet hardware that matches the launch records of `launch_document`.
SYNTHETIC_HARDWARE = {
    "accelerator": "synthetic-gpu",
    "accelerators_per_engine": 2,
    "tensor_parallel": 2,
}
REVISION = "d" * 64
PLATFORM = "linux/amd64"
IMAGE_ID = "sha256:" + "e" * 64


def image(name: str, fill: str) -> release_manifest.Image:
    digest = "sha256:" + fill * 64
    config = "sha256:" + hashlib.sha256(digest.encode()).hexdigest()
    return release_manifest.Image(
        f"registry.example.invalid/{name}@{digest}",
        digest,
        {PLATFORM: release_manifest.Platform("sha256:" + "9" * 64, config)},
    )


def manifest() -> release_manifest.Manifest:
    built = {
        release_manifest.NARWHAL: image("narwhal", "1"),
        release_manifest.HOST: image("h", "2"),
    }
    upstream = {
        name: release_manifest.Image(
            reference,
            reference.rsplit("@", 1)[1],
            {PLATFORM: release_manifest.Platform("sha256:" + "9" * 64, "sha256:" + "8" * 64)},
        )
        for name, reference in release_manifest.UPSTREAM.items()
    }
    return release_manifest.Manifest("1.2.3", {**built, **upstream})


def host_shell(root: Path, script: str, *, payload: bytes = b"", env=None) -> tuple[int, str, str]:
    """Run a host script in `root` as the SSH user's login shell would.

    `root/bin` comes first on the path, so its stand-ins replace the host's commands.
    """
    environment = {
        **os.environ,
        "HOME": str(root),
        "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
        **(env or {}),
    }
    done = subprocess.run(
        ["sh", "-c", script], cwd=root, env=environment, input=payload, capture_output=True
    )
    return done.returncode, done.stdout.decode(), done.stderr.decode()


def stand_in(root: Path, name: str, body: str) -> None:
    (root / "bin").mkdir(exist_ok=True)
    path = root / "bin" / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o700)


def causes(stderr: str) -> list[str]:
    return [line.removeprefix(HOST_CAUSE) for line in stderr.splitlines() if HOST_CAUSE in line]


class RoleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.hosts = [
            Host("node-1", "NODE_1_SSH", "NODE_1_PASSWORD", ("router", "engine-1")),
            Host("node-2", "NODE_2_SSH", None, ("engine-2",)),
        ]
        self.env = {
            "NODE_1_SSH": "operator@one.example.invalid",
            "NODE_1_PASSWORD": "synthetic-management-secret",
            "NODE_2_SSH": "operator@two.example.invalid",
            ROUTER_TOKEN_ENV: CONTROL_TOKEN,
            **{f"NARWHAL_{field}": "synthetic-value" for field in ENGINE_FIELDS},
        }

    def write_roles(self, backend=None, hardware=SYNTHETIC_HARDWARE):
        fleet = self.root / "fleet.json"
        document = {
            "hardware": hardware,
            "engines": [
                {"iid": "n1", "url": "http://one.invalid"},
                {"iid": "n2", "url": "http://two.invalid"},
            ],
        }
        if backend:
            document["engine"] = {"backend": backend}
        fleet.write_text(json.dumps(document))
        self.env["NARWHAL_FLEET"] = str(fleet)
        launch = self.root / "launch.json"
        records = launch_document()
        serving = runtime()
        serving["max_sequences"] = 8
        records["engines"]["engine-1"]["runtime"] = serving
        records["engines"]["engine-2"] = records["engines"]["engine-1"]
        launch.write_text(json.dumps(records))
        self.env["NARWHAL_LAUNCH_CONFIG"] = str(launch)
        run = self.root / "roles"
        images.write_roles(self.hosts, self.env, run, REVISION)
        return run

    def test_colocated_cuda_engines_see_peer_gpus_after_their_own(self):
        self.hosts = [
            Host("node-1", "NODE_1_SSH", "NODE_1_PASSWORD", ("router", "engine-1", "engine-2"))
        ]
        engine = cuda_engine(launch_document()["engines"]["engine-1"])
        engine["runtime"] = runtime()
        engine["runtime"]["max_sequences"] = 8
        second = cuda_engine(json.loads(json.dumps(engine)), gpu="1")
        fleet = self.root / "fleet.json"
        hardware = {**SYNTHETIC_HARDWARE, "accelerators_per_engine": 1, "tensor_parallel": 1}
        engines = [{"iid": "n1", "url": "http://one.invalid"}, {"iid": "n2", "url": "x"}]
        fleet.write_text(json.dumps({"hardware": hardware, "engines": engines}))
        launch = self.root / "launch.json"
        launch.write_text(
            json.dumps(
                {
                    "schema": "narwhal.engine-launch",
                    "schema_version": 1,
                    "engines": {"engine-1": engine, "engine-2": second},
                }
            )
        )
        self.env.update(NARWHAL_FLEET=str(fleet), NARWHAL_LAUNCH_CONFIG=str(launch))
        images.write_roles(self.hosts, self.env, self.root / "roles", REVISION)
        visible = {
            role: json.loads(
                (self.root / "roles/node-1" / f"engine-launch.{role}.json").read_text()
            )["environment"]["CUDA_VISIBLE_DEVICES"]
            for role in ("engine-1", "engine-2")
        }
        self.assertEqual(visible, {"engine-1": "0,1", "engine-2": "1,0"})

    def test_fleet_hardware_that_differs_from_a_launch_record_is_refused(self):
        launch = launch_document()["engines"]["engine-1"]
        images.check_hardware({"hardware": SYNTHETIC_HARDWARE}, {"engine-1": launch})
        for field, value in (
            ("accelerator", "other-gpu"),
            ("accelerators_per_engine", 1),
            ("tensor_parallel", 1),
        ):
            with self.subTest(field=field):
                fleet = {"hardware": {**SYNTHETIC_HARDWARE, field: value}}
                with self.assertRaisesRegex(
                    ValueError, rf"^engine-1: the fleet's hardware\.{field} is {value!r}, but"
                ):
                    images.check_hardware(fleet, {"engine-1": launch})
        with self.assertRaisesRegex(ValueError, "hardware.accelerator is None"):
            images.check_hardware({}, {"engine-1": launch})
        with self.assertRaisesRegex(ValueError, r"engine-1: the fleet's hardware\.accelerator is"):
            self.write_roles(hardware={**SYNTHETIC_HARDWARE, "accelerator": "other-gpu"})
        self.assertFalse((self.root / "roles").exists())

    def test_profiling_limits_read_each_backend_sequence_limit(self):
        fleet = {"engines": [{"iid": "n1"}, {"iid": "n2"}]}
        vllm = {"runtime": {**runtime(), "max_sequences": 12}}
        sglang = {"runtime": {"backend": "sglang", "extra_args": []}}
        limits = images.profiling_limits({"engine-1": vllm, "engine-2": sglang}, fleet)
        self.assertEqual(limits["engines"], {"n1": 12, "n2": 256})
        sglang["runtime"] = {"backend": "sglang", "max_sequences": 24, "extra_args": []}
        limits = images.profiling_limits({"engine-1": vllm, "engine-2": sglang}, fleet)
        self.assertEqual(limits["engines"], {"n1": 12, "n2": 24})
        del vllm["runtime"]["max_sequences"]
        with self.assertRaisesRegex(ValueError, "^engine-1: runtime.max_sequences is required$"):
            images.profiling_limits({"engine-1": vllm, "engine-2": sglang}, fleet)

    def test_the_roles_name_a_missing_fleet_input(self):
        with self.assertRaisesRegex(
            ValueError, "^Set NARWHAL_FLEET to the fleet file that discovery wrote$"
        ):
            images.write_roles(self.hosts, self.env, self.root / "roles", REVISION)
        self.assertFalse((self.root / "roles").exists())

    def test_only_the_router_role_file_holds_the_control_token(self):
        run = self.write_roles()
        token = CONTROL_TOKEN.encode()
        held = sorted(
            str(path.relative_to(run))
            for path in run.rglob("*")
            if path.is_file() and token in path.read_bytes()
        )
        self.assertEqual(held, ["node-1/.env.router"])
        self.assertEqual((run / "node-1/.env.router").stat().st_mode & 0o777, 0o600)

    def test_every_role_records_the_release_manifest_as_its_revision(self):
        run = self.write_roles()
        for path in run.glob("node-*/.env.*"):
            self.assertIn(f"export NARWHAL_DEPLOYMENT_REVISION={REVISION}\n", path.read_text())

    def test_each_backend_delivers_its_helper_snapshots_with_their_sha256(self):
        self.assertEqual(
            [helper.name for helper in helpers(launcher("sglang"))], ["transfer_measure.py"]
        )
        run = self.write_roles()
        (helper,) = helpers(launcher(None))
        self.assertEqual(images.helper_names(self.env), [helper.name])
        snapshot = (run / "node-2" / helper.name).read_bytes()
        self.assertEqual(snapshot, helper.source.read_bytes())
        sha256 = hashlib.sha256(snapshot).hexdigest()
        self.assertIn(f"{helper.sha256_env}={sha256}", (run / "node-2/.env.engine-2").read_text())
        self.assertFalse((run / "node-2/fleet.local.json").exists())

    def test_the_copy_places_each_role_file_checked_by_its_sha256(self):
        run = self.write_roles()
        names = images.helper_names(self.env)
        host = self.hosts[0]
        files = images.role_files(host, names)
        remote_dir = images.remote_dir("a" * 32)
        payload = images.archive(run / host.id, files)
        expected = {
            name: hashlib.sha256((run / host.id / name).read_bytes()).hexdigest() for name in files
        }
        home = self.root / "home"
        home.mkdir()
        code, _, stderr = host_shell(
            home, images.copy_script(remote_dir, expected), payload=payload
        )
        self.assertEqual(code, 0, stderr)
        deployment = home / remote_dir
        for name in files:
            placed = deployment / images.target(name)
            self.assertEqual(placed.read_bytes(), (run / host.id / name).read_bytes(), name)
            self.assertEqual(placed.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            (deployment / "runs/deployment/fleet.json").read_bytes(),
            Path(self.env["NARWHAL_FLEET"]).read_bytes(),
        )
        # The engine's role file names the helper by the path it was copied to.
        hook = subprocess.run(
            [
                "bash",
                "-c",
                '. ./runs/deployment/.env.engine-1 && test "$(sha256sum '
                '"$NARWHAL_CACHE_CAPTURE_HOOK" | cut -d" " -f1)" = '
                '"$NARWHAL_CACHE_CAPTURE_HOOK_SHA256"',
            ],
            cwd=deployment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)
        # A file that changed in transit replaces nothing.
        changed = dict(expected, **{".env.router": "0" * 64})
        (deployment / "runs/deployment/.env.router").write_text("kept")
        code, _, stderr = host_shell(home, images.copy_script(remote_dir, changed), payload=payload)
        self.assertEqual(code, 4)
        self.assertEqual(causes(stderr), [".env.router arrived with another SHA-256"])
        self.assertEqual((deployment / "runs/deployment/.env.router").read_text(), "kept")

    def test_the_deployment_directory_derives_from_the_run_id(self):
        self.assertEqual(images.remote_dir("a" * 32), "Narwhal-deploy/" + "a" * 32)
        for run_id in ("", "../" + "a" * 29, "A" * 32):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                images.remote_dir(run_id)


class ImageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.release = manifest()

    def test_each_host_pulls_the_images_it_runs(self):
        router = Host("node-1", "A", None, ("router", "engine-1", "load-balancer"))
        engine = Host("node-2", "B", None, ("engine-2",))
        haproxy = self.release.reference("haproxy")
        self.assertEqual(set(images.wanted(engine, {}, self.release)), {release_manifest.HOST})
        self.assertEqual(
            set(images.wanted(router, {"NARWHAL_HAPROXY_IMAGE": haproxy}, self.release)),
            {release_manifest.HOST, "haproxy", *images.MONITORING},
        )
        # The load balancer's host runs the release's HAProxy when the fleet names none.
        self.assertIn("haproxy", images.wanted(router, {}, self.release))

    def test_no_image_a_host_runs_bypasses_the_manifest(self):
        router = Host("node-1", "A", None, ("router", "engine-1", "load-balancer"))
        own = {"NARWHAL_HAPROXY_IMAGE": "haproxy@sha256:" + "f" * 64}
        with self.assertRaisesRegex(ValueError, "SSH hosts run the release's HAProxy"):
            images.wanted(router, own, self.release)
        # A release whose monitoring images are not the ones this Narwhal's Compose file runs.
        other = dict(self.release.images)
        other["grafana"] = image("grafana", "7")
        changed = release_manifest.Manifest("1.2.3", other)
        with self.assertRaisesRegex(ValueError, "release 1.2.3 pins grafana registry"):
            images.wanted(router, {}, changed)

    def test_an_engine_host_pulls_the_release_s_tested_engine_image_the_fleet_runs(self):
        tested = image("vllm", "5")
        release = release_manifest.Manifest("1.2.3", self.release.images, engines={"vllm": tested})
        engine = Host("node-2", "B", None, ("engine-2",))
        config = tested.platforms[PLATFORM].image_id
        for named in (tested.reference, tested.digest, config):
            with self.subTest(named=named):
                found = images.wanted(engine, {"NARWHAL_ENGINE_IMAGE": named}, release)
                self.assertEqual(found[images.engine_name("vllm")], tested)
        # The fleet's own engine image is the operator's, which engine-check checks by ID.
        own = {"NARWHAL_ENGINE_IMAGE": IMAGE_ID}
        self.assertEqual(set(images.wanted(engine, own, release)), {release_manifest.HOST})
        # Another backend's tested image is not the fleet's.
        sglang = {"NARWHAL_ENGINE_IMAGE": tested.reference, "NARWHAL_ENGINE_BACKEND": "sglang"}
        self.assertEqual(set(images.wanted(engine, sglang, release)), {release_manifest.HOST})

    def docker(self, present: dict[str, str], *, version: str = "linux/amd64") -> Path:
        """Return a stand-in `docker` that holds `present` (image IDs by reference).

        It logs each pull.
        """
        pulls = self.root / "pulls"
        store = self.root / "store"
        store.mkdir(exist_ok=True)
        for reference, image_id in present.items():
            (store / hashlib.sha256(reference.encode()).hexdigest()).write_text(image_id)
        stand_in(
            self.root,
            "docker",
            f"""set -eu
key() {{ printf '%s' "$1" | sha256sum | cut -d' ' -f1; }}
case "$1" in
  version) printf '%s\\n' {shlex.quote(version)} ;;
  image) file={store}/$(key "$5"); test -f "$file"; cat "$file"; echo ;;
  pull) printf '%s\\n' "$3" >> {pulls}
    printf '%s' "${{3##*@}}" > {store}/$(key "$3") ;;
  *) exit 2 ;;
esac""",
        )
        return pulls

    def test_a_host_pulls_only_the_images_it_lacks(self):
        wanted = images.wanted(Host("node-2", "B", None, ("engine-2",)), {}, self.release)
        host_image = self.release.images[release_manifest.HOST]
        pulls = self.docker({})
        code, out, stderr = host_shell(self.root, images.pull_script(wanted))
        self.assertEqual(code, 0, stderr)
        platform, found = images.found_images(out)
        self.assertEqual((platform, found), (PLATFORM, {release_manifest.HOST: host_image.digest}))
        self.assertEqual(pulls.read_text().split(), [host_image.reference])
        code, out, _ = host_shell(self.root, images.pull_script(wanted))
        self.assertEqual((code, len(pulls.read_text().split())), (0, 1))

    def test_a_read_without_pull_names_only_the_images_the_host_holds(self):
        wanted = images.wanted(Host("node-2", "B", None, ("engine-2",)), {}, self.release)
        host_image = self.release.images[release_manifest.HOST]
        pulls = self.docker({})
        code, out, stderr = host_shell(self.root, images.pull_script(wanted, pull=False))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(images.found_images(out), (PLATFORM, {}))
        self.assertFalse(pulls.exists())
        self.docker({host_image.reference: host_image.digest})
        code, out, _ = host_shell(self.root, images.pull_script(wanted, pull=False))
        found = images.found_images(out)
        self.assertEqual((code, found), (0, (PLATFORM, {release_manifest.HOST: host_image.digest})))
        self.assertFalse(pulls.exists())

    def test_a_user_without_the_docker_daemon_is_named(self):
        stand_in(
            self.root, "docker", "echo 'permission denied while trying to connect' >&2; exit 1"
        )
        stand_in(self.root, "id", "echo deploy")
        code, _, stderr = host_shell(self.root, images.pull_script({}))
        self.assertEqual(code, 4)
        self.assertEqual(
            causes(stderr),
            [
                "deploy cannot reach the Docker daemon: permission denied while trying to "
                "connect; add the user to the docker group"
            ],
        )

    def test_an_image_id_the_manifest_does_not_record_is_refused(self):
        host = Host("node-2", "B", None, ("engine-2",))
        wanted = images.wanted(host, {}, self.release)
        host_image = wanted[release_manifest.HOST]
        # The containerd store reports the digest, the classic store the config digest.
        for image_id in (host_image.digest, host_image.platforms[PLATFORM].image_id):
            images.check(host, PLATFORM, {release_manifest.HOST: image_id}, wanted)
        with self.assertRaisesRegex(
            ValueError, f"^node-2: narwhal-host .* has image ID {IMAGE_ID}"
        ):
            images.check(host, PLATFORM, {release_manifest.HOST: IMAGE_ID}, wanted)
        # The config digest of another platform is another image.
        config = host_image.platforms[PLATFORM].image_id
        with self.assertRaisesRegex(ValueError, "on linux/arm64, which the release manifest"):
            images.check(host, "linux/arm64", {release_manifest.HOST: config}, wanted)
        with self.assertRaisesRegex(ValueError, "the host reported no image ID"):
            images.check(host, PLATFORM, {}, wanted)


class ContainerTests(unittest.TestCase):
    """A host script in the host image: the `docker run` options it builds on the host."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.socket = self.root / "docker.sock"
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(self.socket))
        self.addCleanup(server.close)
        patcher = patch.object(remote, "DOCKER_SOCKET", str(self.socket))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.argv = self.root / "argv"
        # The stand-in Docker records its arguments one per line and runs the step's script.
        stand_in(
            self.root,
            "docker",
            f"""printf '%s\\n' "$@" >> {self.argv}
test "$1" = run || exit 0
while test "$1" != sh; do shift; done
shift
exec sh "$@\"""",
        )

    def run_in(self, container: remote.Container, script: str) -> tuple[int, list[str], str]:
        code, out, stderr = host_shell(self.root, remote.in_image(container, script))
        words = self.argv.read_text().splitlines() if self.argv.exists() else []
        return code, words, out + stderr

    def test_a_step_sees_the_same_paths_as_the_host(self):
        model = self.root / "models/synthetic"
        model.mkdir(parents=True)
        container = remote.Container(
            IMAGE_ID,
            "Narwhal-deploy/" + "a" * 32,
            paths=(str(model), "/missing/run"),
            events=True,
        )
        code, words, output = self.run_in(container, "echo ran; exit 3")
        self.assertEqual(code, 3, output)
        self.assertIn("ran", output)
        root = f"{self.root}/Narwhal-deploy/{'a' * 32}"
        run = words[: words.index(IMAGE_ID)]
        uid = os.getuid()
        for option in (
            ["--pull", "never"],
            ["--network", "host"],
            ["--userns", "host"],
            ["--user", f"{uid}:{os.getgid()}"],
            ["-v", "/dev:/dev:ro"],
            ["-v", f"{self.socket}:{self.socket}"],
            ["-v", f"{root}:{root}"],
            ["-v", f"{model}:{model}:ro"],
            ["-v", f"/tmp/narwhal-{uid}:/tmp/narwhal-{uid}"],
            ["-w", str(self.root)],
        ):
            self.assertTrue(any(run[i : i + 2] == option for i in range(len(run))), (option, run))
        # A path the host lacks is left for the step to name.
        self.assertNotIn("/missing/run:/missing/run:ro", run)
        self.assertNotIn("--gpus", run)
        self.assertNotIn("--privileged", run)
        # `docker run --rm` removes the container of a step that ends.
        self.assertNotIn("rm", words[words.index(IMAGE_ID) :])

    def test_a_stopped_step_removes_its_container(self):
        # A time limit's SIGTERM stops the host script, whose `docker run` client would leave
        # the container running.
        script = remote.in_image(remote.Container(IMAGE_ID, "Narwhal-deploy/x"), "sleep 2")
        environment = {**os.environ, "HOME": str(self.root)}
        environment["PATH"] = f"{self.root / 'bin'}:{environment['PATH']}"
        step = subprocess.Popen(["sh", "-c", script], cwd=self.root, env=environment)
        deadline = time.monotonic() + 10
        while not self.argv.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        step.send_signal(signal.SIGTERM)
        self.assertEqual(step.wait(timeout=10), 143)
        words = self.argv.read_text().splitlines()
        name = words[words.index("--name") + 1]
        self.assertEqual(words[-3:], ["rm", "--force", name])

    def test_a_second_signal_during_the_stop_still_removes_the_container(self):
        # An interrupt's stop signals the command's process group, and `timeout` passes the
        # signal on to the group, which can land while `docker rm` runs.
        stand_in(
            self.root,
            "docker",
            f"""test "$1" = rm && sleep 1
printf '%s\\n' "$@" >> {self.argv}
test "$1" = run || exit 0
while test "$1" != sh; do shift; done
shift
exec sh "$@\"""",
        )
        script = remote.in_image(remote.Container(IMAGE_ID, "Narwhal-deploy/x"), "sleep 5")
        environment = {**os.environ, "HOME": str(self.root)}
        environment["PATH"] = f"{self.root / 'bin'}:{environment['PATH']}"
        step = subprocess.Popen(
            ["sh", "-c", script], cwd=self.root, env=environment, start_new_session=True
        )
        deadline = time.monotonic() + 10
        while not self.argv.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        os.killpg(step.pid, signal.SIGTERM)
        time.sleep(0.3)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(step.pid, signal.SIGTERM)
        self.assertEqual(step.wait(timeout=10), 143)
        words = self.argv.read_text().splitlines()
        name = words[words.index("--name") + 1]
        self.assertEqual(words[-3:], ["rm", "--force", name])

    def test_accelerators_rdma_and_the_process_namespace_are_opted_into(self):
        container = remote.Container(
            IMAGE_ID, "Narwhal-deploy/" + "a" * 32, gpus="cuda", rdma=True, pid_host=True
        )
        code, words, output = self.run_in(container, "true")
        self.assertEqual(code, 0, output)
        run = " ".join(words[: words.index(IMAGE_ID)])
        for option in ("--gpus all", "--cap-add IPC_LOCK --ulimit memlock=-1", "--pid host"):
            self.assertIn(option, run)

    def test_a_host_without_the_docker_socket_is_named(self):
        self.socket.unlink()
        self.socket.write_text("")
        code, _, output = self.run_in(remote.Container(IMAGE_ID, "Narwhal-deploy/x"), "true")
        self.assertEqual(code, 4)
        self.assertIn("is not a socket; the host steps run in the narwhal-host image", output)
        self.assertFalse(self.argv.exists())

    def test_a_container_takes_only_image_ids_and_plain_absolute_paths(self):
        for options in (
            {"image": "narwhal-host:latest"},
            {"paths": ("relative",)},
            {"writable": ("/a:/b",)},
            {"gpus": "tpu"},
        ):
            values = {"image": IMAGE_ID, "remote_dir": "Narwhal-deploy/x", **options}
            with self.subTest(options=options), self.assertRaises(ValueError):
                remote.Container(**values)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.hosts = [
            Host("node-1", "NODE_1_SSH", None, ("router", "engine-1")),
            Host("node-2", "NODE_2_SSH", None, ("engine-2",)),
        ]

    def test_tunnel_selects_shared_router_host_and_checks_local_ports(self):
        with (
            patch("narwhal.deployment.cli.load_hosts", return_value=self.hosts),
            patch("narwhal.deployment.cli.SSH") as ssh,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                main(["deploy", "tunnel", "--forward", "18000:8000", "--forward", "19090:9090"]),
                0,
            )
            ssh.return_value.tunnel.assert_called_once_with(
                self.hosts[0],
                ["127.0.0.1:18000:127.0.0.1:8000", "127.0.0.1:19090:127.0.0.1:9090"],
            )
            ssh.return_value.tunnel.reset_mock()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    main(
                        ["deploy", "tunnel", "--forward", "18000:8000", "--forward", "18000:9090"]
                    ),
                    2,
                )
            ssh.return_value.tunnel.assert_not_called()
            self.assertEqual(
                main(["deploy", "tunnel", "--remote-address", "::1", "--forward", "18000:8000"]),
                0,
            )
            self.assertEqual(
                ssh.return_value.tunnel.call_args.args[1], ["127.0.0.1:18000:[::1]:8000"]
            )
            for stop, code in (
                (KeyboardInterrupt(), 130),
                (SignalStop(signal.SIGTERM), 143),
                (SignalStop(signal.SIGHUP), 129),
            ):
                ssh.return_value.tunnel.side_effect = stop
                self.assertEqual(main(["deploy", "tunnel", "--forward", "18000:8000"]), code)

    def test_interactive_actions_refuse_a_command_result(self):
        with (
            patch("narwhal.deployment.cli.load_hosts", return_value=self.hosts),
            patch("narwhal.deployment.cli.SSH") as ssh,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = main(["deploy", "shell", "--role", "engine-2", "--format", "json"])
        self.assertEqual(code, 2)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["operation"], "deploy shell")
        self.assertEqual(result["errors"][0]["code"], "invalid_input")
        ssh.return_value.shell.assert_not_called()

    def test_access_reports_each_host_and_a_remote_failure_names_it(self):
        with (
            patch("narwhal.deployment.cli.load_hosts", return_value=self.hosts),
            patch("narwhal.deployment.cli.SSH") as ssh,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(main(["deploy", "access"]), 0)
            self.assertEqual(
                [call.args[:3] for call in ssh.return_value.run.call_args_list],
                [(host, "access", "management access") for host in self.hosts],
            )
            self.assertIn("node-1: router, engine-1; host key matched", stdout.getvalue())
            ssh.return_value.run.side_effect = RemoteError(
                "node-2", "access", "management access", Path("runs/access-x/node-2.log")
            )
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main(["deploy", "access"]), 1)
            self.assertIn(
                "narwhal: deploy access: node-2: blocked at management access", stderr.getvalue()
            )
        with (
            patch("narwhal.deployment.cli.load_hosts", return_value=self.hosts),
            patch("narwhal.deployment.cli.SSH") as ssh,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            ssh.return_value.run.side_effect = RemoteError(
                "node-2", "access", "management access", Path("runs/access-x/node-2.log")
            )
            self.assertEqual(main(["deploy", "access", "--format", "json"]), 4)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["errors"][0]["stage"], "access")
        self.assertEqual(result["errors"][0]["context"]["host"], "node-2")

    def test_tunnel_ports_reject_ambiguous_or_invalid_forward_specs(self):
        self.assertEqual(forward_ports("18000:8000"), (18000, 8000))
        for value in (
            "0:8000",
            "18000:65536",
            "*:8000",
            "18000:host:8000",
            "-L:8000",
            "18000:8000\n",
        ):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                forward_ports(value)

    def test_private_host_inventory_is_excluded_from_publication(self):
        self.assertTrue(private_path("config/ssh.known_hosts"))
        self.assertTrue(private_path("config/deployment.env"))
        self.assertTrue(private_path("config/hosts.local.json"))
        self.assertTrue(private_path("config/fleet.yaml"))
        self.assertTrue(private_path("config/fleet.secrets"))
        self.assertTrue(private_path("config/fleet-secrets.yaml"))
        self.assertTrue(private_path("config/helm/fleet-secrets.yaml"))
        self.assertFalse(private_path("config/fleet.example.yaml"))
        self.assertFalse(private_path("config/fleet-secrets.example.yaml"))
        self.assertFalse(private_path("config/hosts.example.json"))
        self.assertTrue(private_path("config/engine-launch.local.json"))
        self.assertFalse(private_path("config/engine-launch.example.json"))


if __name__ == "__main__":
    unittest.main()
