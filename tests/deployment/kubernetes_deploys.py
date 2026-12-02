"""A Kubernetes deployment run against the fake cluster, and what its tests share."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import cli as deploy_cli
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.ssh import commands as ssh_commands
from tests.deployment import fleet_files
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    DEPLOYMENT,
    JOB,
    NAMESPACE,
    NODES,
    SERVICE,
    STATEFUL_SET,
    Rig,
)

ENGINES = tuple(NODES)


EDGES = ("gpu-a-to-gpu-b", "gpu-b-to-gpu-a")


JOBS = [
    "key-check",
    *("discovery", "fabric-probe") * 2,
    *("prepare",) * 2,
    *("engine-check",) * 2,
    *("pod-evidence",) * 2,
    *("pod-evidence",) * 2,
    *("sidecar-verify",) * 2,
    "finalize-fleet",
    "profile",
    "calibrate",
    "state",
    "preflight",
    "router-check",
]


CALL = re.compile(r'exec python -m narwhal\.deployment\.host_http (\S+) "\$base" ?(.*)')


def call(entry: dict) -> tuple[str, str]:
    found = CALL.search(entry["command"][-1])
    assert found is not None, entry["command"]
    return found[1], found[2]


DERIVED = (JOB, CONFIG_MAP, SERVICE, STATEFUL_SET, DEPLOYMENT)


class Crash(BaseException):
    """The controller's process ends: what a lost Lease's `os._exit` leaves behind."""


class KubernetesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.rig = Rig(self.root)
        self.run = self.root / "run"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.rig.patched())
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        stack.enter_context(patch.dict(deploy_cli.CLUSTER_COMMANDS, deploy_cli.STAGE_COMMANDS))
        stack.enter_context(patch.dict(ssh_commands.TARGETS, kubernetes=kubernetes_target))

    def deploy(self, action: str, *args: str) -> tuple[int, dict]:
        out = io.StringIO()
        argv = ["deploy", action, "--run", str(self.run), "--target", "kubernetes", *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fleet_files.controller_main([*argv, "--format", "json"])
        return code, json.loads(out.getvalue())

    def record(self) -> dict:
        return json.loads((self.run / "run.json").read_text())

    def entries(self, kind: str) -> list[dict]:
        return [job["entry"] for job in self.rig.jobs.values() if job["entry"]["kind"] == kind]

    def derived(self) -> list[dict]:
        owner = objects.Owner.of(self.rig.fleet)
        found = [obj for kind in DERIVED for obj in self.rig.store.live(kind, NAMESPACE)]
        return [obj for obj in found if objects.controlled(owner, obj)]

    def deployment(self) -> kubernetes_target.KubernetesDeployment:
        deployment = kubernetes_target.KubernetesDeployment(self.run, self.rig.env)
        deployment.announce = lambda line: None
        return deployment

    def crash_when(self, kind: str) -> None:
        saved = {}

        def crash() -> None:
            running = [
                job
                for job in self.rig.live_jobs()
                if job["metadata"]["labels"][fleet_resource.GATE_LABEL] == kind
                and (job.get("status") or {}).get("active")
            ]
            if running and not saved:
                saved["record"] = (self.run / "run.json").read_bytes()
                raise Crash

        self.rig.on_tick = crash
        self.addCleanup(self._restore, saved)
        self._saved = saved

    def _restore(self, saved: dict) -> None:
        self.rig.on_tick = None

    def crashed(self) -> None:
        with self.assertRaises(Crash):
            self.deploy("run")
        self.left_behind(self._saved["record"])
        self.rig.on_tick = None

    def left_behind(self, data: bytes) -> None:
        record = json.loads(data)
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        record["lock"]["owner"]["pid"] = ended.pid
        (self.run / "run.json").write_text(json.dumps(record))


def _ready(pod: dict) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in (pod.get("status") or {}).get("conditions") or []
    )


def tool(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}")
    path.chmod(0o755)


def deletions(rig: Rig) -> list[tuple[str, str, str | None]]:
    return [(d.kind, d.name, d.propagation) for d in rig.store.deletes]


def kubernetes_node_kind():
    from tests.deployment.kubernetes_cluster import NODE

    return NODE
