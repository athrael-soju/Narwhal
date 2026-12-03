"""Tests for the cache layout and inspection captures of vLLM and TensorRT-LLM."""

from __future__ import annotations

import hashlib
import json

import pytest

from narwhal.backends import load
from narwhal.backends.vllm.inspections import inspections
from narwhal.backends.vllm.runtime import LAUNCHER
from narwhal.deployment.attestation_contract.capture import CaptureContext

LAUNCHER_SHA = hashlib.sha256(LAUNCHER.read_bytes()).hexdigest()
CONNECTOR = {"kv_connector": "NixlConnector", "kv_role": "kv_both"}
BINDING = {
    "image": "engine:1",
    "expected_packages": {"vllm": "0.30.0"},
    "revision": "r1",
    "model_config_sha256": "m",
    "launcher_sha256": LAUNCHER_SHA,
    "cache_capture_sha256": "c",
}
PLAN = {
    **BINDING,
    "name": "engine-1",
    "launch_sha256": "l",
    "connector": CONNECTOR,
    "args": ["--tensor-parallel-size", "2", "--kv-transfer-config", json.dumps(CONNECTOR)],
}


def launcher(name):
    """Launcher of a backend."""
    return load(name).engine_launcher()


def capture(run, plan, name):
    """Action of a named vLLM attestation capture."""
    context = CaptureContext(run, run.parent / "attempt", plan)
    return next(c for c in launcher("vllm").attestation_captures(context) if c.name == name).action


def layout(run, *ranks, **fields):
    """Write a cache layout record with a layout name for each rank."""
    record = {
        "image": "engine:1",
        "model_config_sha256": "m",
        "launch_config_sha256": "l",
        "ranks": [{"rank": rank, "kv_cache_layout": name} for rank, name in ranks],
        **fields,
    }
    (run / "cache-layout.json").write_text(json.dumps(record))
    return run / "cache-layout.json"


@pytest.mark.parametrize("ranks", [[(0, "HND"), (1, "NHD")], [(0, None)]], ids=["two", "none"])
def test_cache_layout_requires_one_layout_across_tp_ranks(tmp_path, ranks):
    with pytest.raises(ValueError, match="one resolved KV cache layout"):
        launcher("vllm").cache_layout(layout(tmp_path, *ranks))


def test_cache_layout_reads_the_layout_every_rank_holds(tmp_path):
    assert launcher("vllm").cache_layout(layout(tmp_path, (0, "HND"), (1, "HND"))) == "HND"


def test_cache_layout_requires_a_captured_record(tmp_path):
    with pytest.raises(ValueError, match="no live KV cache layout"):
        launcher("vllm").cache_layout(tmp_path / "cache-layout.json")


@pytest.mark.parametrize(
    ("step", "existing", "problem"),
    [
        pytest.param("model_dimensions", "model-dimensions.json", "dimensions exist", id="dims"),
        pytest.param("measure_cache", "container.id", "container or sizing record", id="measure"),
        pytest.param("capture_cache", "cache-layout.pending.json", "capture exists", id="capture"),
    ],
)  # fmt: skip
def test_vllm_capture_steps_refuse_to_overwrite_an_earlier_capture(
    launch_dir, step, existing, problem
):
    run, plan = launch_dir(PLAN)
    (run / existing).write_text("{}")

    with pytest.raises(ValueError, match=problem):
        getattr(launcher("vllm"), step)(run, plan)


@pytest.mark.parametrize("step", ["model_dimensions", "measure_cache"])
def test_vllm_capture_steps_require_the_checked_launcher(launch_dir, step):
    run, plan = launch_dir({**PLAN, "launcher_sha256": "old"})

    with pytest.raises(ValueError, match="launcher changed"):
        getattr(launcher("vllm"), step)(run, plan)


@pytest.mark.parametrize(
    ("checked", "problem"),
    [
        pytest.param({"plan_sha256": "other"}, "changed after its runtime check", id="other-plan"),
        pytest.param({"backend": "kubernetes"}, "backend differs", id="other-backend"),
    ],
)
def test_vllm_capture_steps_require_a_runtime_check_of_this_plan(launch_dir, checked, problem):
    run, plan = launch_dir(PLAN)
    (run / "checked.json").write_text(
        json.dumps({**json.loads((run / "checked.json").read_text()), **checked})
    )

    with pytest.raises(ValueError, match=problem):
        launcher("vllm").capture_cache(run, plan)


@pytest.mark.parametrize(
    ("fields", "ranks", "problem"),
    [
        pytest.param({"image": "x"}, [(0, "HND"), (1, "HND")], "from this image", id="image"),
        pytest.param({}, [(0, "HND"), (2, "HND")], "every TP rank", id="ranks"),
    ],
)  # fmt: skip
def test_cache_registration_capture_requires_a_layout_of_this_launch(
    launch_dir, fields, ranks, problem
):
    run, plan = launch_dir(PLAN)
    layout(run, *ranks, **fields)

    with pytest.raises(ValueError, match=problem):
        capture(run, plan, "cache-registration")()


@pytest.mark.parametrize("name", ["cache-registration", "handshake-policy"])
def test_inspection_captures_refuse_to_overwrite_an_earlier_capture(launch_dir, name):
    run, plan = launch_dir(PLAN)
    (run.parent / "attempt").mkdir()
    (run.parent / "attempt" / f"{name}.json").write_text("{}")

    with pytest.raises(ValueError, match="capture exists"):
        capture(run, plan, name)()


def test_handshake_capture_requires_the_serving_arguments_to_match_the_plan(launch_dir):
    run, plan = launch_dir({**PLAN, "connector": {"kv_connector": "Other"}})

    with pytest.raises(ValueError, match="recorded connector configuration"):
        capture(run, plan, "handshake-policy")()


def test_inspections_pass_valid_scripts_and_the_plans_connector():
    argv = inspections(PLAN, "h")

    assert set(argv) == {
        "connector-version",
        "model-dimensions",
        "cache-registration",
        "handshake-policy",
    }
    for arguments in argv.values():
        compile(arguments[1], "inspection", "exec")
    assert argv["model-dimensions"][2] == "h"
    assert json.loads(argv["handshake-policy"][2]) == CONNECTOR


@pytest.fixture
def trtllm_run(launch_dir):
    """Run directory of a checked native TensorRT-LLM launch with two ranks."""
    plan = {
        **BINDING,
        "backend": "native",
        "launch_sha256": "l",
        "python_executable": "/py",
        "args": ["--tensor_parallel_size", "2"],
    }
    checked = {"python_executable": "/py", "expected_packages": BINDING["expected_packages"]}
    return launch_dir(plan, backend="native", **checked)


def write_rank(run, rank, **fields):
    """Write the cache layout record of one rank."""
    record = {
        **BINDING,
        "launch_config_sha256": "l",
        "plan_sha256": hashlib.sha256((run / "launch.json").read_bytes()).hexdigest(),
        "sizing": "runtime_padded_page_upper_bound",
        "ranks": [{"rank": rank, "layers": [{"layer": "attention"}]}],
        **fields,
    }
    (run / f"cache-layout.rank{rank}.json").write_text(json.dumps(record))


def test_trtllm_capture_cache_merges_each_native_ranks_layout(trtllm_run):
    run, plan = trtllm_run
    write_rank(run, 0)
    write_rank(run, 1)

    launcher("trtllm").capture_cache(run, plan)

    merged = json.loads((run / "cache-layout.json").read_text())
    assert [rank["rank"] for rank in merged["ranks"]] == [0, 1]
    assert merged["image"] == "engine:1"


@pytest.mark.parametrize(
    ("second", "problem"),
    [
        pytest.param({"unsupported": "draft"}, "could not size its cache: draft", id="unsized"),
        pytest.param({"sizing": "other"}, "different cache sizing", id="sizing"),
        pytest.param({"ranks": [{"rank": 0}]}, "that rank alone", id="other-rank"),
        pytest.param({"image": "other"}, "differs from the checked serving plan", id="binding"),
    ],
)  # fmt: skip
def test_trtllm_capture_cache_rejects_a_rank_record_that_differs(trtllm_run, second, problem):
    run, plan = trtllm_run
    write_rank(run, 0)
    write_rank(run, 1, **second)

    with pytest.raises(ValueError, match=problem):
        launcher("trtllm").capture_cache(run, plan)


def test_trtllm_capture_cache_requires_every_rank_to_record_its_layout(trtllm_run):
    run, plan = trtllm_run
    write_rank(run, 0)

    with pytest.raises(ValueError, match="rank 1 has not recorded"):
        launcher("trtllm").capture_cache(run, plan)


def test_trtllm_capture_cache_refuses_to_overwrite_a_capture(trtllm_run):
    run, plan = trtllm_run
    (run / "cache-layout.json").write_text("{}")

    with pytest.raises(ValueError, match="capture exists"):
        launcher("trtllm").capture_cache(run, plan)
