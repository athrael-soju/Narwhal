"""Fixtures for the object and workstation tests: fleet settings, fake kubectl and session."""

from __future__ import annotations

import contextlib
import copy
import importlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from narwhal import provenance
from narwhal.backends import names
from narwhal.deployment import credential_files as credential_files_module
from narwhal.deployment.kubernetes import cli, export, objects
from narwhal.deployment.launch_engine.backend import launcher
from narwhal.deployment.pipeline import run_record

UID = "0f0e0d0c-0b0a-4908-8706-050403020100"
NAMESPACE = "narwhal"
NARWHAL_IMAGE = "registry/narwhal@sha256:" + "1" * 64
HOST_IMAGE = "registry/narwhal-host@sha256:" + "2" * 64
HAPROXY_IMAGE = "registry/haproxy@sha256:" + "3" * 64
ENGINE_IMAGE = "registry/engine@sha256:" + "4" * 64
MODEL_VOLUME = {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}}
FLEET_PATH = "narwhalfleets.narwhal-inference.com"

Document = dict[str, Any]


@pytest.fixture(scope="session", autouse=True)
def warm() -> None:
    """Compute the source digest and import the deploy CLI once for the session."""
    provenance.source_digest()
    importlib.import_module("narwhal.deployment.cli")


@pytest.fixture
def owner() -> objects.Owner:
    """Owner of the test fleet."""
    return objects.Owner("fleet", UID, NAMESPACE)


@pytest.fixture
def fleet(owner: objects.Owner) -> objects.Fleet:
    """Fleet settings with every image, both credentials, an RDMA resource and a model volume."""
    return objects.Fleet(
        owner,
        NARWHAL_IMAGE,
        "narwhal-state",
        haproxy_image=HAPROXY_IMAGE,
        fabric_image=HOST_IMAGE,
        api_key=objects.ApiKey("NARWHAL_ENGINE_KEY", "narwhal-engine-key", "key"),
        control_token=objects.ApiKey("NARWHAL_ROUTER_TOKEN", "narwhal-router-token", "token"),
        engine_account="narwhal-engine",
        rdma_resource="rdma/hca",
        model_volume=MODEL_VOLUME,
    )


def credential_files(spec: Document) -> dict[str, dict[str, str]]:
    """Secret name and key behind each credential file of a pod spec, by its variable."""
    return {
        item["path"]: {"name": source["secret"]["name"], "key": item["key"]}
        for volume in spec["volumes"]
        for source in (volume.get("projected") or {}).get("sources", [])
        if "secret" in source
        for item in source["secret"]["items"]
    }


# The control token, engine key and attestation key, and the API key of each engine backend.
CREDENTIAL_VARIABLES = frozenset(
    {
        "NARWHAL_ROUTER_TOKEN",
        "NARWHAL_ENGINE_KEY",
        "NARWHAL_ATTESTATION_KEY",
        *(launcher(name).api_key_env for name in names() if name != "llamacpp"),
    }
)


def secret_variables(spec: Document) -> list[str]:
    """Environment entries of a pod spec that read a Secret or hold a credential variable."""
    found = []
    for container in [*spec.get("initContainers", []), *spec["containers"]]:
        found += [
            f"envFrom {source['secretRef'].get('name')}"
            for source in container.get("envFrom", [])
            if "secretRef" in source
        ]
        found += [
            item["name"]
            for item in container.get("env", [])
            if "secretKeyRef" in (item.get("valueFrom") or {})
            or item["name"] in CREDENTIAL_VARIABLES
        ]
    return found


@pytest.fixture
def engine_values() -> Document:
    """StatefulSet values of two prepared engines whose API key Secret is mounted as a file."""
    key = [("NARWHAL_ENGINE_KEY", "narwhal-engine-key", "key")]
    return {
        "count": 2,
        "image": ENGINE_IMAGE,
        "gpuResource": "nvidia.com/gpu",
        "gpus": 2,
        "rdmaResource": "rdma/hca",
        "modelVolume": copy.deepcopy(MODEL_VOLUME),
        "serviceName": "engines",
        "namespace": NAMESPACE,
        "sidecarImage": NARWHAL_IMAGE,
        "configMaps": [
            {"metadata": {"name": "narwhal-hooks-1"}, "immutable": True, "data": {"a": "1"}}
        ],
        "podTemplate": {
            "serviceAccountName": "narwhal-engine",
            "initContainers": [{"name": "checkpoint", "image": None, "env": []}],
            "containers": [
                {
                    "name": "engine",
                    "image": None,
                    "resources": None,
                    "env": [],
                    "volumeMounts": [credential_files_module.mount("engine-credentials")],
                },
                {"name": "attestation", "image": NARWHAL_IMAGE, "env": []},
            ],
            "volumes": [
                {"name": "model"},
                {"name": "narwhal-spec", "projected": None},
                credential_files_module.secret_volume("engine-credentials", key),
            ],
        },
    }


@pytest.fixture
def fleet_document() -> Document:
    """NarwhalFleet document with only a model name and a model volume."""
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": NAMESPACE},
        "spec": {
            "engines": {
                "model": {"name": "served-model"},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
            }
        },
    }


def stored(document: Document, **status: Any) -> Document:
    """Document as stored by the API server, with a UID, generation 1 and a status."""
    found = copy.deepcopy(document)
    found["metadata"].update(uid=UID, generation=1)
    found["status"] = {"observedGeneration": 1, **status}
    return found


def condition(kind: str, status: str = "True", reason: str = "", message: str = "") -> Document:
    """Status condition whose reason defaults to its type."""
    return {"type": kind, "status": status, "reason": reason or kind, "message": message}


def write_record(directory: Path, version: str = "1") -> None:
    """Write a Kubernetes run record with no stages, of a pass by the given Narwhal version."""
    run_record.write(
        directory,
        {
            "run_id": "a" * 32,
            "target": "kubernetes",
            "narwhal_version": version,
            "revision": "r",
            "graph_sha256": "sha256:" + "0" * 64,
            "created_at": 0,
            "updated_at": 0,
            "lock": None,
            "stale_locks": [],
            "inputs": {},
            "until": None,
            "stages": {},
        },
    )


class Kubectl:
    """Fake kubectl that serves a fleet, pods and logs and records applies, patches and deletes."""

    def __init__(self, fp: Any) -> None:
        self.fleet: Document | None = None
        self.pods: dict[str, Document] = {}
        self.logs: dict[str, bytes] = {}
        self.applied: list[Document] = []
        self.patched: list[dict[str, str]] = []
        self.deleted: list[str] = []
        self.answer = lambda annotations: None
        self.refusal = ""
        apply = ["kubectl", "apply", "--namespace", NAMESPACE, "--server-side"]
        apply.append("--field-manager=narwhal-cli")
        fp.keep_last_process(True)
        for dry in (True, False):
            fp.register(
                [*apply, *(["--dry-run=server"] if dry else []), fp.any()],
                callback=self._refuse,
                stdin_callable=lambda data, dry=dry: self._apply(data, dry=dry),
            )
        fp.register(["kubectl", fp.any()], callback=self._run, stdin_callable=self._input)

    def _refuse(self, process: Any) -> None:
        if self.refusal:
            process.returncode = 1

    def _apply(self, data: bytes, *, dry: bool) -> dict[str, bytes]:
        if self.refusal:
            return {"stdout": b" ", "stderr": self.refusal.encode()}
        document = json.loads(data)
        self.applied.append(document)
        live = stored(document) if self.fleet is None else copy.deepcopy(self.fleet)
        live["spec"] = document["spec"]
        if not dry:
            self.fleet = live
        return {"stdout": json.dumps(live).encode(), "stderr": b" "}

    def _input(self, data: bytes) -> dict[str, bytes]:
        return {"stdout": b"deleted", "stderr": b" "}

    def _run(self, process: Any) -> None:
        argv = [str(part) for part in process.args]
        verb, rest = argv[1], argv[argv.index("--namespace") + 2 :]
        output: Any = None
        if verb == "get":
            output = self.fleet if rest[0] == FLEET_PATH else self.pods.get(rest[1])
        elif verb == "patch":
            annotations = json.loads(rest[rest.index("--patch") + 1])["metadata"]["annotations"]
            self.patched.append(annotations)
            assert self.fleet is not None
            self.fleet["metadata"].setdefault("annotations", {}).update(annotations)
            self.answer(annotations)
            output = self.fleet
        elif verb == "logs":
            process.stdout.write(self.logs[rest[0].removeprefix("pod/")])
        elif verb == "delete":
            self.deleted.append(rest[1])
        if output is not None:
            process.stdout.write(json.dumps(output).encode())


@pytest.fixture
def kubectl(fp: Any) -> Kubectl:
    """Fake kubectl registered with the fake subprocess."""
    return Kubectl(fp)


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    """Empty private run directory."""
    path = tmp_path / "run"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def env(fleet_document: Document) -> dict[str, str]:
    """Run environment derived from the fleet document."""
    return cli.fleet_env(fleet_document, {}, cli.permissive([fleet_document]))


@pytest.fixture
def placed(env: dict[str, str]) -> dict[str, str]:
    """Environment with two engines on named nodes, with their URLs and ports."""
    engines = {}
    for n, node in ((1, "gpu-a"), (2, "gpu-b")):
        url = f"http://engine-{n}.engines.{NAMESPACE}.svc"
        engines[f"NARWHAL_NODE_{n}_KUBERNETES_NODE"] = node
        engines[f"NARWHAL_NODE_{n}_URL"] = f"{url}:8000"
        engines[f"NARWHAL_NODE_{n}_ATTESTATION_URL"] = f"{url}:8010/v1/attestation"
    ports = {"ENGINE_PORT": "8000", "ATTEST_PORT": "8010", "KV_SIDE_CHANNEL_PORT": "5600"}
    engines.update({f"NARWHAL_{name}": value for name, value in ports.items()})
    engines["NARWHAL_UCX_TCP_PORT_RANGE"] = "20000-20100"
    return {**env, **engines}


def export_log(root: Path, attempts: list[str], after: str = "", budget: int = 8 << 20) -> str:
    """Output of the export script run over a directory."""
    variables = {
        "NARWHAL_EXPORT_ATTEMPTS": json.dumps(attempts),
        "NARWHAL_EXPORT_AFTER": after,
        "NARWHAL_EXPORT_CAPPED": "0",
        "NARWHAL_EXPORT_BYTES": str(budget),
    }
    printed = io.StringIO()
    with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(printed):
        for name, value in variables.items():
            patch.setenv(name, value)
        patch.setattr(sys, "argv", ["export", str(root)])
        exec(export.SCRIPT, {"__name__": "__main__"})
    return printed.getvalue()


@pytest.fixture
def session(run_dir: Path, kubectl: Kubectl) -> cli.Session:
    """Session on the run directory with a fake clock and collected announcements."""
    slept: list[float] = []
    lines: list[str] = []
    env = {"NARWHAL_KUBERNETES_NAMESPACE": NAMESPACE}
    found = cli.Session(run_dir, env, announce=lines.append, logs=run_dir.parent / "logs")
    found.sleep = slept.append
    found.clock = lambda: sum(slept)
    found.lines = lines  # type: ignore[attr-defined]
    return found
