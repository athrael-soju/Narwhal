"""Kubernetes API server and etcd for tests, with a client that runs Jobs in place of a kubelet."""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from narwhal.runtime.kubernetes_api import (
    CUSTOM_RESOURCE_DEFINITION,
    JOB,
    POD,
    ApiClient,
    Connection,
    Kind,
    ServiceAccountToken,
    cluster_ssl_context,
)

ENVTEST_ENV = "NARWHAL_ENVTEST_DIR"
# Where `make envtest` installs the binaries.
DEFAULT_ENVTEST = Path(__file__).resolve().parents[3] / "local/bin"
READY_TIMEOUT_S = 60.0


def binaries() -> Path | None:
    """Directory that holds kube-apiserver and etcd, or None when they are missing."""
    directory = Path(os.environ.get(ENVTEST_ENV) or DEFAULT_ENVTEST)
    found = all((directory / name).is_file() for name in ("kube-apiserver", "etcd"))
    return directory if found else None


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _service_account_keys(directory: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private, public = directory / "sa.key", directory / "sa.pub"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return private, public


JobRunner = Callable[[dict[str, Any]], tuple[str, str]]


class JobClient(ApiClient):
    """API client that completes each Job it creates, as the job controller and kubelet would.

    `run_job` maps a created Job to its condition (`Complete` or `Failed`) and its pod's log.
    """

    def __init__(self, server: ApiServer, connection: Connection, run_job: JobRunner) -> None:
        super().__init__(connection, field_manager="narwhal-test")
        self.server = server
        self.run_job = run_job
        self.logs: dict[str, bytes] = {}

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object, and end a Job with the outcome of the runner."""
        created = super().create(kind, obj)
        if kind is JOB:
            condition, log = self.run_job(created)
            self._end(created, condition, log)
        return created

    def log(self, pod: str, **_: Any) -> bytes:
        """Log of a pod of a Job this client ended."""
        return self.logs[pod]

    def _end(self, job: dict[str, Any], condition: str, log: str) -> None:
        name, uid = job["metadata"]["name"], job["metadata"]["uid"]
        succeeded = condition == "Complete"
        template = job["spec"]["template"]["spec"]
        pod = super().create(
            POD,
            {
                "metadata": {
                    "name": f"{name}-pod",
                    "labels": {
                        "batch.kubernetes.io/controller-uid": uid,
                        "batch.kubernetes.io/job-name": name,
                    },
                    "ownerReferences": [
                        {
                            "apiVersion": "batch/v1",
                            "kind": "Job",
                            "name": name,
                            "uid": uid,
                            "controller": True,
                        }
                    ],
                },
                "spec": {**template, "nodeName": "test-node"},
            },
        )
        self.logs[pod["metadata"]["name"]] = log.encode()
        code = 0 if succeeded else 1
        ended = {"terminated": {"exitCode": code, "reason": "Completed" if succeeded else "Error"}}
        statuses = [
            {
                "name": c["name"],
                "image": c["image"],
                "imageID": "",
                "ready": False,
                "restartCount": 0,
                "state": ended,
            }
            for c in template["containers"]
        ]
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        pod["status"] = {
            "phase": "Succeeded" if succeeded else "Failed",
            "containerStatuses": statuses,
        }
        done = "SuccessCriteriaMet" if succeeded else "FailureTarget"
        conditions = [
            {"type": done, "status": "True", "lastTransitionTime": now},
            {"type": condition, "status": "True", "lastTransitionTime": now},
        ]
        job["status"] = {
            "startTime": now,
            "conditions": conditions,
            "succeeded" if succeeded else "failed": 1,
            **({"completionTime": now} if succeeded else {}),
            "uncountedTerminatedPods": {},
        }
        with self.server.http() as http:
            for path, body in (
                (f"/api/v1/namespaces/{self.namespace}/pods/{pod['metadata']['name']}/status", pod),
                (f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{name}/status", job),
            ):
                reply = http.put(path, json=body)
                if not reply.is_success:
                    raise RuntimeError(f"{path}: {reply.status_code} {reply.text}")


@dataclass
class ApiServer:
    """Running API server with an admin token, and the CA that signs its serving certificate."""

    url: str
    token_file: Path
    ca: Path

    def http(self) -> httpx.Client:
        """Client of the API server as the admin user."""
        return httpx.Client(
            base_url=self.url,
            verify=cluster_ssl_context(self.ca),
            headers={"Authorization": f"Bearer {self.token_file.read_text().strip()}"},
        )

    def namespace(self) -> str:
        """Create a namespace of its own for one test and return its name."""
        name = f"t-{uuid.uuid4().hex[:12]}"
        with self.http() as http:
            http.post("/api/v1/namespaces", json={"metadata": {"name": name}}).raise_for_status()
        return name

    def client(self, namespace: str) -> ApiClient:
        """Narwhal API client of the admin user in a namespace."""
        connection = Connection(
            self.url, namespace, cluster_ssl_context(self.ca), ServiceAccountToken(self.token_file)
        )
        return ApiClient(connection, field_manager="narwhal-test")

    def job_client(self, namespace: str, run_job: JobRunner) -> JobClient:
        """Client like `client` that ends each Job it creates with the outcome of `run_job`."""
        connection = Connection(
            self.url, namespace, cluster_ssl_context(self.ca), ServiceAccountToken(self.token_file)
        )
        return JobClient(self, connection, run_job)


def wait_until(done: Callable[[], bool], what: str) -> None:
    """Poll until `done` returns True, and fail after READY_TIMEOUT_S."""
    deadline = time.monotonic() + READY_TIMEOUT_S
    while not done():
        if time.monotonic() > deadline:
            raise RuntimeError(f"timed out waiting until {what}")
        # The API server and etcd are real processes on the wall clock.
        time.sleep(0.1)  # noqa: TID251


def install_crd(server: ApiServer, definition: Mapping[str, Any]) -> None:
    """Create a CustomResourceDefinition and wait until the API server serves its resource."""
    client = server.client("default")
    try:
        client.create(CUSTOM_RESOURCE_DEFINITION, definition)
        name = definition["metadata"]["name"]

        def established() -> bool:
            found = client.get(CUSTOM_RESOURCE_DEFINITION, name) or {}
            conditions = (found.get("status") or {}).get("conditions") or []
            return any(c["type"] == "Established" and c["status"] == "True" for c in conditions)

        wait_until(established, f"{name} is established")
    finally:
        client.close()


@contextlib.contextmanager
def api_server(directory: Path, work: Path) -> Iterator[ApiServer]:
    """Start etcd and kube-apiserver in a work directory, and stop both on exit."""
    etcd_port, peer_port, api_port = _free_port(), _free_port(), _free_port()
    token = secrets.token_hex(16)
    token_file = work / "token"
    token_file.write_text(token)
    (work / "tokens.csv").write_text(f'{token},admin,admin,"system:masters"\n')
    private, public = _service_account_keys(work)
    certs = work / "certs"
    processes: list[subprocess.Popen[bytes]] = []
    log = (work / "apiserver.log").open("wb")
    try:
        processes.append(
            subprocess.Popen(
                [
                    str(directory / "etcd"),
                    "--data-dir",
                    str(work / "etcd"),
                    "--listen-client-urls",
                    f"http://127.0.0.1:{etcd_port}",
                    "--advertise-client-urls",
                    f"http://127.0.0.1:{etcd_port}",
                    "--listen-peer-urls",
                    f"http://127.0.0.1:{peer_port}",
                    "--unsafe-no-fsync",
                    "--log-level",
                    "error",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        )
        processes.append(
            subprocess.Popen(
                [
                    str(directory / "kube-apiserver"),
                    "--etcd-servers",
                    f"http://127.0.0.1:{etcd_port}",
                    "--cert-dir",
                    str(certs),
                    "--bind-address",
                    "127.0.0.1",
                    "--advertise-address",
                    "127.0.0.1",
                    "--secure-port",
                    str(api_port),
                    "--service-cluster-ip-range",
                    "10.0.0.0/24",
                    "--token-auth-file",
                    str(work / "tokens.csv"),
                    "--authorization-mode",
                    "RBAC",
                    "--service-account-issuer",
                    "https://kubernetes.default.svc",
                    "--service-account-key-file",
                    str(public),
                    "--service-account-signing-key-file",
                    str(private),
                    "--disable-admission-plugins",
                    "ServiceAccount",
                    # A loopback advertise address needs no kubernetes Service endpoints.
                    "--endpoint-reconciler-type",
                    "none",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        )
        url = f"https://127.0.0.1:{api_port}"
        server = ApiServer(url, token_file, certs / "apiserver.crt")

        def ready() -> bool:
            for name, process in zip(("etcd", "kube-apiserver"), processes, strict=False):
                if process.poll() is not None:
                    raise RuntimeError(f"{name} exited; see {work / 'apiserver.log'}")
            if not server.ca.is_file():
                return False
            with contextlib.suppress(httpx.HTTPError), server.http() as http:
                return http.get("/readyz").status_code == 200
            return False

        wait_until(ready, f"the API server is ready; see {work / 'apiserver.log'}")
        yield server
    finally:
        for process in reversed(processes):
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)
            if process.poll() is None:
                process.kill()
                process.wait()
        log.close()
        shutil.rmtree(work / "etcd", ignore_errors=True)
