"""A fake SSH client that answers discovery's host inspection, and the observations it reports."""

import json
from pathlib import Path

from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN


def observation(runtime="rocm", address="10.0.0.1"):
    return {
        "hostname": "synthetic-host",
        "image_id": "sha256:" + "a" * 64,
        "model_sha256": "b" * 64,
        "model_tree_sha256": "c" * 64,
        "model_dtype": "bfloat16",
        "max_model_len": 32768,
        "packages": {"vllm": "0.29.0+test", "nixl-rocm": "1.0.0", "torch": "2.12.0"},
        "runtime": runtime,
        "gpus": [
            {"id": str(i), "name": "test GPU", "device": f"/dev/dri/renderD{128 + i}"}
            for i in range(8)
        ],
        "common_devices": ["/dev/kfd"],
        "image_environment": {"VLLM_ROCM_USE_AITER": "1"},
        "interfaces": [{"ifname": "fabric0", "addr_info": [{"local": address, "scope": "global"}]}],
    }


def topology_observation(host_id, hcas=()):
    """Return what the topology probe finds on a synthetic host."""
    observed = observation(address="10.0.0." + host_id.split("-")[-1])
    return {
        "hostname": "synthetic-host",
        "runtime": observed["runtime"],
        "gpus": observed["gpus"],
        "gpu_error": None,
        "interfaces": observed["interfaces"],
        "routes": [{"dst": "default", "dev": "fabric0"}],
        "hcas": list(hcas),
        "model": None,
    }


def environment(root):
    env = {
        "NARWHAL_HOSTS": str(root / "config/hosts.local.json"),
        "NARWHAL_LAUNCH_CONFIG": str(root / "config/engine-launch.local.json"),
        "NARWHAL_FLEET": str(root / "config/fleet.json"),
        "NARWHAL_SSH_KNOWN_HOSTS": str(root / "known_hosts"),
        ROUTER_TOKEN_ENV: CONTROL_TOKEN,
        "NARWHAL_ENGINE_IMAGE": "sha256:" + "a" * 64,
        "NARWHAL_ENGINE_MODEL_NAME": "synthetic-model",
        "NARWHAL_MODEL_DIR": "/models/synthetic-model",
        "NARWHAL_RUN_DIR": "/deployment-runs",
        "NARWHAL_FABRIC_INTERFACE": "fabric0",
        "NARWHAL_ENGINE_PORT": "8000",
        "NARWHAL_ATTEST_PORT": "8010",
        "NARWHAL_KV_SIDE_CHANNEL_PORT": "5557",
        "NARWHAL_UCX_TCP_PORT_RANGE": "20000-21000",
        "NARWHAL_MODEL_TREE_SHA256": "c" * 64,
    }
    if root.is_dir():
        Path(env["NARWHAL_SSH_KNOWN_HOSTS"]).write_text(KNOWN_HOSTS)
    for node in (1, 2):
        env.update(
            {
                f"NARWHAL_NODE_{node}_SSH": f"test@host{node}.invalid",
                f"NARWHAL_NODE_{node}_SSH_PASSWORD": "private-test-password",
            }
        )
    return env


class FakeInspectionSSH:
    def __init__(self, env, logs):
        self.calls = []
        assert Path(env["NARWHAL_SSH_KNOWN_HOSTS"]).read_text() == KNOWN_HOSTS

    def run(self, host, stage, operation, script, payload=None, reason=None):
        assert STAGES[operation] == stage
        self.calls.append((host.id, operation))
        if operation == "inspect GPUs, interfaces and HCAs":
            return json.dumps(topology_observation(host.id))
        if payload:
            if operation == "hash checkpoint files":
                return json.dumps(
                    {
                        "model_tree_sha256": "c" * 64,
                        "files": [{"path": "config.json", "size": 12, "sha256": "d" * 64}],
                        "file_count": 1,
                        "bytes_verified": 12,
                    }
                )
            return json.dumps(observation(address="10.0.0." + host.id.split("-")[-1]))
        return "synthetic-host"


KNOWN_HOSTS = "host1.invalid ssh-ed25519 synthetic-public-key\n"


STAGES = {
    "management access": "access",
    "inspect GPUs, interfaces and HCAs": "discover",
    "inspect GPU and image": "discover",
    "hash checkpoint files": "discover",
}
