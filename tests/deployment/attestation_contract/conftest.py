"""Fixtures for the attestation tests: launch directories, a docker fake and a pod engine."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import certifi
import httpcore  # noqa: F401
import pytest

from narwhal.deployment.attestation_contract import pod_engine
from narwhal.deployment.attestation_contract.pod_engine import PodEngine
from narwhal.engines.pod_identity import PodIdentity
from narwhal.files import digest

CID = "c" * 64
IMAGE_ID = "sha256:" + "d" * 64
STARTED = "2026-01-02T03:04:05.500000Z"
# STARTED in seconds since the epoch.
STARTED_S = 1767323045.5
ENV = "UCX_TLS=tcp\n"
POD_UID = "0f0e0d0c-0b0a-0908-0706-050403020100"
CONFIG = {
    "architectures": ["TestForCausalLM"],
    "num_attention_heads": 8,
    "num_key_value_heads": 2,
    "hidden_size": 512,
    "num_hidden_layers": 4,
}


@pytest.fixture(autouse=True)
def one_trusted_certificate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CA bundle with one certificate, set as SSL_CERT_FILE."""
    bundle = Path(certifi.where()).read_text()
    end = "-----END CERTIFICATE-----\n"
    (tmp_path / "ca.pem").write_text(bundle[: bundle.index(end) + len(end)])
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))


@pytest.fixture
def launch(tmp_path: Path) -> Callable[..., Path]:
    """Function that writes a checked launch directory of a container engine with an API key."""

    def write(
        name: str = "run", checked: dict | None = None, env: str = ENV, **plan: object
    ) -> Path:
        run = tmp_path / name
        model = tmp_path / "model"
        model.mkdir(exist_ok=True)
        (model / "config.json").write_text(json.dumps(CONFIG))
        run.mkdir()
        (run / "container.env").write_text(env)
        (run / "credentials").mkdir()
        (run / "credentials/VLLM_API_KEY").write_text("engine-key")
        document = {
            "role": "engine-1",
            "image": "engine:1",
            "revision": "rev-1",
            "model_dir": str(model),
            "model_config_sha256": digest(model / "config.json"),
            "endpoint": "http://127.0.0.1:8001/",
            "env_sha256": digest(run / "container.env"),
            "args": ["--served-model-name", "served", "--port", "8001"],
            **plan,
        }
        (run / "launch.json").write_text(json.dumps(document))
        record = {"plan_sha256": digest(run / "launch.json"), "image_id": IMAGE_ID}
        (run / "checked.json").write_text(json.dumps({**record, **(checked or {})}))
        (run / "container.id").write_text(CID + "\n")
        start = {"container_id": CID, "started_at": STARTED}
        (run / "container-start.json").write_text(json.dumps(start))
        return run

    return write


@pytest.fixture
def docker(fp) -> Callable[..., None]:
    """Function that registers the docker inspect output of the engine container."""

    def answer(running: bool = True, image: str = IMAGE_ID, started: str = STARTED) -> None:
        state = {"Running": running, "StartedAt": started}
        found = {"Id": CID, "Image": image, "State": state}
        inspect = ["docker", "inspect", "--format"]
        fp.register([*inspect, "{{json .}}", CID], stdout=json.dumps(found), occurrences=9)
        brief = f"{str(running).lower()} {started}"
        fp.register([*inspect, fp.any(min=1, max=1), CID], stdout=brief, occurrences=9)

    return answer


@pytest.fixture
def engine() -> PodEngine:
    """Pod engine with a fixed identity and an allocated HCA."""
    identity = PodIdentity(
        namespace="serving",
        pod="engine-1-0",
        pod_uid=POD_UID,
        node="node-a",
        pod_ip="10.1.0.7",
        container="engine",
        runtime="containerd",
        container_id=CID,
        image="engine:1",
        image_id=IMAGE_ID,
        started_at=STARTED,
        restart_count=0,
        pid=41,
        start_ticks=900,
        process_start_time_seconds=STARTED_S,
    )
    return PodEngine(identity, {"ucx_net_devices": "mlx5_0:1"})


@pytest.fixture
def pod_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Empty pod root in the test directory."""
    root = tmp_path / "pod"
    root.mkdir()
    monkeypatch.setattr(pod_engine, "POD_ROOT", root)
    return root
