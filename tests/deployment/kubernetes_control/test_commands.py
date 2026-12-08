"""Tests for the plan of a Kubernetes fleet on the workstation."""

from __future__ import annotations

from narwhal.deployment.capacity import feasibility
from narwhal.deployment.kubernetes import commands
from narwhal.deployment.spec.topology import GPUS_PER_ENGINE


def test_the_estimate_uses_a_changed_gpu_count_instead_of_the_recorded_gpus(tmp_path, monkeypatch):
    recorded = {
        "NARWHAL_NODE_1_KUBERNETES_NODE": "a",
        "NARWHAL_NODE_1_GPU_IDS": "GPU-1",
        "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp",
    }
    monkeypatch.setattr(commands.placement, "recorded_topology", lambda directory: recorded)
    env = {"NARWHAL_CALIBRATION_INPUT_TOKENS": "1000", GPUS_PER_ENGINE: "8"}

    priced, _ = commands._recorded_env(tmp_path, env)

    assert feasibility.settings(priced).gpus == 8
