"""Tests for the runtime check verdict, the cache binding and the check context."""

from __future__ import annotations

import json

import pytest

from narwhal.backends.vllm import probe_reader
from narwhal.deployment.launch_engine import kubernetes
from narwhal.deployment.launch_engine.check import (
    check_context,
    launcher_probe,
    require_cache_binding,
)
from narwhal.deployment.launch_engine.plan import load
from narwhal.deployment.launch_engine.verdict import verdict
from narwhal.files import digest

from .conftest import PROBE_OUTPUT

PLAN = {"connector": {"kv_connector_extra_config": {}}, "cuda_ipc_peers": False, "kv_events": None}


def test_verdict_returns_the_evidence_and_notes_of_a_passing_probe():
    judged = verdict(probe_reader, PLAN, {}, PROBE_OUTPUT)

    assert judged == {
        "evidence": {
            "engine_version": "0.11.0",
            "prefix_caching": True,
            "kv_events": None,
            "ucx_version": "1.19.0",
            "peer_release": True,
        },
        "notes": [],
    }


CACHE_SETTINGS = 'NARWHAL_CACHE_SETTINGS={"prefix_caching": true, "kv_events": null}'
EVENTS = {"endpoint": "ipc://a", "replay_endpoint": "ipc://b"}


@pytest.mark.parametrize(
    ("old", "new", "plan", "cause"),
    [
        ('"0.11.0", "ucx', '" ", "ucx', PLAN, "invalid API version"),
        ('"prefix_caching": true', '"prefix_caching": 1', PLAN, "one resolved cache setting"),
        ('"kv_events": null', f'"kv_events": {json.dumps(EVENTS)}', PLAN, "endpoints differ"),
        ("", "", {**PLAN, "kv_events": EVENTS}, "endpoints differ"),
    ],
    ids=["version", "prefix-caching", "unplanned-events", "missing-events"],
)
def test_verdict_refuses_a_probe_output_that_differs_from_the_plan(old, new, plan, cause):
    output = PROBE_OUTPUT.replace(old, new) if old else PROBE_OUTPUT

    with pytest.raises(ValueError, match=cause):
        verdict(probe_reader, plan, {}, output)


@pytest.fixture
def capture_plan(prepared):
    """Prepared launch directory and its plan."""
    run = prepared()
    return run, load(run)


def capture_record(run, plan):
    """Cache capture record bound to a plan."""
    return {
        "image": plan["image"],
        "expected_packages": plan["expected_packages"],
        "revision": plan["revision"],
        "model_config_sha256": plan["model_config_sha256"],
        "launch_config_sha256": plan["launch_sha256"],
        "plan_sha256": digest(run / "launch.json"),
        "launcher_sha256": plan["launcher_sha256"],
        "cache_capture_sha256": plan["cache_capture_sha256"],
    }


def test_require_cache_binding_accepts_a_capture_of_the_checked_plan(capture_plan):
    run, plan = capture_plan

    require_cache_binding(capture_record(run, plan), run, plan)


@pytest.mark.parametrize("field", ["image", "revision", "plan_sha256", "cache_capture_sha256"])
def test_require_cache_binding_refuses_a_capture_of_another_plan(capture_plan, field):
    run, plan = capture_plan
    record = {**capture_record(run, plan), field: "other"}

    with pytest.raises(ValueError, match="differs from the checked serving plan"):
        require_cache_binding(record, run, plan)


@pytest.mark.parametrize(
    ("backend", "launcher"), [("container", "/narwhal-hooks/launch_engine.py"), ("native", None)]
)
def test_launcher_probe_runs_the_launcher_check_on_the_serving_arguments(
    prepared, backend, launcher
):
    run = prepared(backend=backend)
    plan = load(run)

    probe = launcher_probe(check_context(run, plan, "check.log", {}))

    assert probe[0] == (launcher or str(run / "hook/launch_engine.py"))
    assert probe[1] == "_check"
    assert json.loads(probe[2]) == plan["expected_packages"]
    assert json.loads(probe[3]) == plan["args"][3:]


def test_check_context_takes_the_tokenizer_of_the_launch_record(prepared, model_dir):
    (model_dir / "config.json").chmod(0o644)
    run = prepared(record_settings={"runtime.tokenizer": "/tokenizer"})

    context = check_context(run, load(run), "check.log", {})

    assert (context.tokenizer, context.trust_remote_code) == ("/tokenizer", False)
    assert context.failure("probe failed").args[0].endswith(str(run / "check.log"))


@pytest.mark.parametrize(
    ("settings", "line"),
    [
        ('{"prefix_caching": false, "kv_events": null}', "Prefix caching is off"),
        ('{"prefix_caching": true, "kv_events": null}', "cache-event publication is disabled"),
    ],
    ids=["off", "on"],
)
def test_check_prints_the_cache_setting_the_engine_resolved(
    prepared_kubernetes, pod_steps, capsys, settings, line
):
    run = prepared_kubernetes()
    state = pod_steps(
        run, PROBE_OUTPUT.replace(CACHE_SETTINGS, f"NARWHAL_CACHE_SETTINGS={settings}")
    )

    kubernetes.check(run, load(run), state)

    assert line in capsys.readouterr().out
