"""A workstation that runs narwhal deploy against a fake Kubernetes API."""

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2

from narwhal.deployment.kubernetes import (
    cli as kubernetes_cli,
)
from narwhal.deployment.kubernetes import (
    export as kubernetes_export,
)
from narwhal.deployment.kubernetes import inputs as kubernetes_inputs
from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.kubernetes.target.deployment import FLEET
from narwhal.deployment.spec import fleet_env
from narwhal.deployment.spec.fleet_env import VolumePolicy
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.spec.fleet_resource.identity import CLI_MANAGER
from narwhal.runtime.kubernetes_api import ApiClient, Connection, Kind
from tests.deployment import fleet_files
from tests.deployment.controllers import ControllerTest, Exited
from tests.deployment.kubernetes_cluster import (
    NAMESPACE,
    SERVER,
    STATE_CLAIM,
    Exit,
    StoreTransport,
    Wait,
    _rbac,
)


class ApiWorkstation(ApiCluster):
    """The workstation's verbs over the API client, as `KubectlWorkstation` sends them."""

    def apply_fleet(self, fleet: dict, *, dry_run: bool) -> dict:
        return self.client.apply(FLEET, fleet, force=False, dry_run=dry_run)

    def annotate(self, kind: Kind, name: str, annotations: dict) -> dict:
        return self.client.patch(
            kind, name, {"metadata": {"annotations": dict(annotations)}}, patch_type="merge"
        )


def workstation_env(fleet: dict) -> dict[str, str]:
    """Return the variables a workstation sets for `fleet`, as `spec_env` gives them."""
    env = fleet_env.spec_env(fleet, state_claim=STATE_CLAIM, policy=VolumePolicy())
    for name in WORKSTATION_ONLY:
        env.pop(name, None)
    return env


class WorkstationTest(ControllerTest):
    def setUp(self):
        super().setUp()
        self.fleet_template = copy.deepcopy(self.rig.fleet)
        self.fleet_template["metadata"] = {"name": fleet_resource.NAME, "namespace": NAMESPACE}
        self.fleet_template.pop("status", None)
        self.store.remove(self.fleet_kind, NAMESPACE, fleet_resource.NAME)
        self.env = {**workstation_env(self.fleet_template)}
        self.env.pop("NARWHAL_KUBERNETES_API_KEY_SECRET", None)
        secret = self.fleet_template["spec"]["engines"]["apiKeySecret"]
        self.env["NARWHAL_KUBERNETES_API_KEY_SECRET"] = f"{secret['name']}/{secret['key']}"
        self.run_dir = self.root / "workstation" / "run"
        self.requests: list[tuple[str, str, str]] = []
        transport = StoreTransport(self._workstation)
        self.ws = ApiWorkstation(
            ApiClient(
                Connection(SERVER, NAMESPACE),
                field_manager=CLI_MANAGER,
                transport=transport,
                sleep=lambda seconds: None,
            )
        )
        self.controllers = [self.leader()]
        self.store.kubelet = self.kubelet
        self.exports: list[dict[str, Any]] = []
        self.outcomes: dict[str, Exit] = {}
        self.tamper = None
        self.on_wait = None
        self.ws_tamper = None
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(kubernetes_cli, "connect", lambda env, logs: self.ws))
        stack.enter_context(patch.object(kubernetes_cli, "_sleep", self.wait))
        stack.enter_context(patch.object(kubernetes_cli, "_clock", self.store.clock))
        stack.enter_context(patch.dict(os.environ, self.env, clear=True))

    def _workstation(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(_rbac(request))
        response = self.rig._handle(request)
        if self.ws_tamper is not None and request.url.path.endswith("/log"):
            response.read()
            return httpx2.Response(response.status_code, content=self.ws_tamper(response.content))
        return response

    def wait(self, seconds: float) -> None:
        self.store.clock.advance(seconds)
        if self.on_wait is not None:
            self.on_wait()
        else:
            with contextlib.suppress(Exited):
                self.work(self.controllers[0])
        self.store.settle()

    def kubelet(self, pod: dict) -> Any:
        labels = pod["metadata"].get("labels") or {}
        if labels.get(fleet_resource.GATE_LABEL) != kubernetes_export.EXPORT:
            return self.rig.kubelet(pod)
        uid = pod["metadata"]["uid"]
        if uid not in self.outcomes:
            self.outcomes[uid] = self.export_pod(pod)
        return self.outcomes[uid]

    def export_pod(self, pod: dict) -> Any:
        """Run the export Job's program on a root that holds only what its mounts name."""
        [container] = pod["spec"]["containers"]
        root = Path(tempfile.mkdtemp(dir=self.root))
        for mount in container["volumeMounts"]:
            self.assertIs(mount["readOnly"], True)
            source = self.state / mount["subPath"]
            if not source.exists():
                return Wait("CreateContainerConfigError", "failed to create subPath directory")
            relative = Path(mount["mountPath"]).relative_to(kubernetes_export.MOUNT)
            if source.is_dir():
                shutil.copytree(source, root / relative, symlinks=True)
            else:
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, root / relative)
        command = container["command"]
        self.assertEqual(command[:4], ["python3", "-I", "-B", "-c"])
        self.assertEqual(command[5], kubernetes_export.MOUNT)
        env = {item["name"]: item["value"] for item in container["env"]}
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", command[4], str(root)],
            env={"PATH": os.environ.get("PATH", "/usr/bin")} | env,
            capture_output=True,
            text=True,
            check=False,
        )
        log = result.stdout
        if self.tamper is not None:
            log = self.tamper(log)
        self.exports.append({"pod": copy.deepcopy(pod), "log": log})
        return Exit(result.returncode, log=log)

    def deploy(self, action: str, *args: str) -> tuple[int, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["deploy", action, "--run", str(self.run_dir), "--target", "kubernetes", *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fleet_files.main([*argv, "--format", "json"])
        return code, json.loads(out.getvalue()), err.getvalue()

    def live(self) -> dict | None:
        found = list(self.store.live(self.fleet_kind, NAMESPACE))
        return found[0] if found else None

    def mirrored(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.run_dir).as_posix(): path.read_bytes()
            for path in self.run_dir.rglob("*")
            if path.is_file()
        }

    def controller_files(self) -> dict[str, bytes]:
        directory = self.directory()
        return {
            path.relative_to(directory).as_posix(): path.read_bytes()
            for path in directory.rglob("*")
            if path.is_file()
        }

    def exported(self, index: int = -1) -> set[str]:
        """Return the files one export Job's log carried."""
        files = kubernetes_jobs.gate_files(self.exports[index]["log"])
        return set(files)


WORKSTATION_ONLY = (
    kubernetes_target.FLEET_UID,
    kubernetes_target.ENGINE_ACCOUNT,
    kubernetes_inputs.SIDECAR_USER,
)
