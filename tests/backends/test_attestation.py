"""Tests for the attestation captures and contract evidence of each backend."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx
import pytest

from narwhal.backends import load
from narwhal.backends.vllm.attestation import pod_check_connectors, resolved_connectors
from narwhal.deployment.attestation_contract.capture import CaptureContext
from narwhal.deployment.attestation_contract.document import AttestationContext

STARTUP_LOG = Path(__file__).parents[1] / "data" / "vllm-0.30.0-nixl-startup.log"
PLAN_HASH = "11" * 32
IMAGE_ID = "sha256:" + "22" * 32
CONTAINER = "33" * 32
PROCESS = {"pid": 4242, "start_ticks": 7}
CONNECTOR = {"kv_connector": "NixlConnector", "kv_role": "kv_both", "kv_connector_extra_config": {}}
VLLM_ARGS = ["--tensor-parallel-size", "2", "--dtype", "bfloat16", "--kv-cache-dtype", "auto"]
VLLM_FILES = {
    "layout": "run/cache-layout.json",
    "start": "run/native-start.json",
    "registration": "attempt/cache-registration.json",
    "nixl": "attempt/nixl-connector-version.json",
    "transfer": "attempt/transfer-mode.json",
    "handshake": "attempt/handshake-policy.json",
    "version": "attempt/version.json",
}


def launcher(name):
    """Launcher of a backend."""
    return load(name).engine_launcher()


def served(name, runtime):
    """Launch record of a validated runtime on two GPUs, its serving arguments and connector."""
    launcher(name).validate_runtime(runtime)
    record = {"runtime": runtime, "tensor_parallel_size": 2}
    address = {"model": "/model", "served_name": "m", "host": "0.0.0.0", "port": 8000}
    args, connector = launcher(name).serve(record, **address, kv_events=None, evict_peers=False)
    return record, args, connector


def layout_rank(rank, kind="FullAttentionSpec"):
    """Cache layout of one rank with a single layer kind."""
    return {"rank": rank, "kv_cache_layout": "LBHNC", "layers": [{"kind": kind}]}


INPUTS = {"model_config_sha256": "m", "launch_config_sha256": "l"}
PULL = "v.NixlPullConnector"


def vllm_records():
    """Capture records of a vLLM engine bound to the test plan."""
    bound = {"plan_sha256": PLAN_HASH, "image": "engine:1"}
    process = {"plan_sha256": PLAN_HASH, "process": PROCESS}
    return {
        "layout": {**bound, **INPUTS, "ranks": [layout_rank(0), layout_rank(1)]},
        "start": {"process_start_time_seconds": 1700000000.0},
        "registration": {**bound, "kv_cache_layout": "LBHNC", "cross_layers_blocks": False},
        "nixl": {**process, "nixl_connector_version": 2},
        "transfer": {**process, "transfer_mode": "pull", "resolved_connector": PULL},
        "handshake": {**bound, "enforce_handshake_compat": True, "connector_config": CONNECTOR},
        "version": {"version": "0.30.0"},
    }


@pytest.fixture
def vllm_attempt(tmp_path):
    """Function that writes the vLLM captures and returns their attestation context."""

    def write(changes=None, args=(), launch=VLLM_ARGS):
        records = vllm_records()
        for name, fields in (changes or {}).items():
            records[name].update(fields)
        for name, record in records.items():
            path = tmp_path / VLLM_FILES[name]
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(record))
        attempt = tmp_path / "attempt"
        (attempt / "metrics.txt").write_text("process_start_time_seconds 1700000000.0\n")
        shutil.copy(STARTUP_LOG, attempt / "startup.log")
        plan = {
            "backend": "native",
            "image": "engine:1",
            "model_config_sha256": "m",
            "launch_sha256": "l",
            "connector": CONNECTOR,
            "args": [*launch, *args],
        }
        checked = {"ucx_version": "1.22.0", "peer_release": True}
        return AttestationContext(tmp_path / "run", attempt, plan, checked, PLAN_HASH, PROCESS, {})

    return write


def test_vllm_evidence_records_the_contract_from_the_live_captures(vllm_attempt):
    evidence = launcher("vllm").attestation_evidence(vllm_attempt())

    assert (evidence.engine_version, evidence.process_start) == ("0.30.0", 1700000000.0)
    assert evidence.contract == {
        "connector_version": 2,
        "model_dtype": "bfloat16",
        "attention_backend": "FLASHINFER",
        "kv_cache_dtype": "auto",
        "cross_layers_blocks": False,
        "hybrid_kv_cache_manager": False,
        "connector": "NixlConnector",
        "kv_role": "kv_both",
        "transfer_mode": "pull",
        "speculative_config": "disabled",
        "enforce_handshake_compat": True,
    }
    assert evidence.launch == {"ucx_version": "1.22.0", "peer_release": True}
    assert evidence.sources["attention_backend"].name == "startup.log"


@pytest.mark.parametrize("dtype", ["fp8", "fp8_e4m3"])
def test_vllm_evidence_attests_launch_kv_cache_dtype(vllm_attempt, runtime, dtype):
    _, args, _ = served("vllm", runtime("vllm", kv_cache_dtype=dtype))

    evidence = launcher("vllm").attestation_evidence(vllm_attempt(launch=args))

    assert args[args.index("--kv-cache-dtype") + 1] == dtype
    assert evidence.contract["kv_cache_dtype"] == dtype


def test_vllm_evidence_records_a_hybrid_cache_and_a_speculative_configuration(vllm_attempt):
    layers = [{"kind": "A"}, {"kind": "B"}]
    ranks = [{"rank": r, "kv_cache_layout": "LBHNC", "layers": layers} for r in (0, 1)]
    context = vllm_attempt({"layout": {"ranks": ranks}}, args=["--speculative-config", "{}"])

    contract = launcher("vllm").attestation_evidence(context).contract

    assert (contract["hybrid_kv_cache_manager"], contract["speculative_config"]) == (True, "{}")


@pytest.mark.parametrize(
    ("record", "fields", "problem"),
    [
        ("registration", {"image": "x"}, "Cache registration image"),
        ("layout", {"launch_config_sha256": "x"}, "Live cache layout launch_config_sha256"),
        ("nixl", {"process": {}}, "NIXL protocol process"),
        ("transfer", {"plan_sha256": "x"}, "Transfer mode plan_sha256"),
        ("handshake", {"enforce_handshake_compat": False}, "Handshake policy enforce"),
        ("handshake", {"connector_config": {}}, "another connector configuration"),
        ("start", {"process_start_time_seconds": 1.0}, "process start"),
        ("layout", {"ranks": [layout_rank(0)]}, "lacks a TP rank"),
        ("layout", {"ranks": [layout_rank(0), layout_rank(1, "MambaSpec")]}, "Cache kinds"),
        ("registration", {"kv_cache_layout": "HND"}, "registration differs"),
        ("transfer", {"transfer_mode": "both"}, "pull or push"),
    ],
)
def test_vllm_evidence_rejects_captures_that_differ_from_the_live_engine(
    vllm_attempt, record, fields, problem
):
    with pytest.raises(ValueError, match=problem):
        launcher("vllm").attestation_evidence(vllm_attempt({record: fields}))


@pytest.mark.parametrize("args", [["--dtype", "float16"], ["--kv-cache-dtype"]])
def test_vllm_evidence_requires_one_value_for_each_contract_flag(vllm_attempt, args):
    with pytest.raises(ValueError, match=f"one {args[0]} argument"):
        launcher("vllm").attestation_evidence(vllm_attempt(args=args))


@pytest.mark.parametrize(
    ("log", "backend"),
    [
        ("Overriding with TRITON_ATTN out of potential backends\n", "TRITON_ATTN"),
        ("Using AttentionBackendEnum.FLASH_ATTN backend\n", "FLASH_ATTN"),
    ],
)
def test_vllm_evidence_reads_each_logged_form_of_the_attention_backend(vllm_attempt, log, backend):
    context = vllm_attempt()
    context.startup_log.write_text(log)

    assert launcher("vllm").attestation_evidence(context).contract["attention_backend"] == backend


def test_vllm_evidence_requires_a_resolved_attention_backend(vllm_attempt):
    context = vllm_attempt()
    context.startup_log.write_text("INFO no backend here\n")

    with pytest.raises(ValueError, match="no resolved attention backend"):
        launcher("vllm").attestation_evidence(context)


def captures(name, tmp_path, backend):
    """Attestation captures of a backend by name."""
    context = CaptureContext(tmp_path / "run", tmp_path / "attempt", {"backend": backend})
    return {capture.name: capture for capture in launcher(name).attestation_captures(context)}


@pytest.mark.parametrize(
    ("backend", "first"), [("kubernetes", "cache-layout"), ("native", "http-identity")]
)
def test_vllm_captures_run_in_order_with_the_pod_layout_first(tmp_path, backend, first):
    names = list(captures("vllm", tmp_path, backend))

    assert names[0] == first
    assert names[-5:] == [
        "connector-version",
        "cache-registration",
        "transfer-mode",
        "startup-connector",
        "handshake-policy",
    ]


def test_startup_connector_capture_accepts_the_connector_the_engine_created(vllm_attempt, tmp_path):
    vllm_attempt()

    captures("vllm", tmp_path, "native")["startup-connector"].action()


def test_startup_connector_capture_rejects_another_created_connector(vllm_attempt, tmp_path):
    vllm_attempt({"transfer": {"resolved_connector": "v.NixlPushConnector"}})

    with pytest.raises(ValueError, match="creating NixlPullConnector, not the resolved NixlPush"):
        captures("vllm", tmp_path, "native")["startup-connector"].action()


def test_startup_connector_capture_requires_a_complete_engine_log(vllm_attempt, tmp_path):
    vllm_attempt().startup_log.write_text("INFO NIXL is available\n")

    with pytest.raises(ValueError, match="no connector the engine created"):
        captures("vllm", tmp_path, "native")["startup-connector"].action()


def test_resolved_connectors_reads_only_check_attempts_of_the_plan():
    lines = [
        {"check_attempt": "a", "plan_sha256": "other"},
        {"connector": "x.NixlPushConnector"},
        {"check_attempt": "b", "plan_sha256": PLAN_HASH},
        [1],
        {"connector": "x.NixlPullConnector"},
    ]
    log = "\n".join(["not json", *map(json.dumps, lines)])

    assert resolved_connectors(log, PLAN_HASH) == {"x.NixlPullConnector"}


def test_pod_check_connectors_reads_the_pods_successful_checks_of_the_plan(tmp_path):
    pod = tmp_path / "pods" / "uid-1"
    pod.mkdir(parents=True)
    stdout = "noise\n" + json.dumps({"connector": "x.NixlPullConnector"})
    for number, (plan_hash, code) in enumerate([(PLAN_HASH, 0), (PLAN_HASH, 1), ("x", 0)]):
        record = {"plan_sha256": plan_hash, "returncode": code, "stdout": stdout}
        (pod / f"runtime-check-{number}.json").write_text(json.dumps(record))

    resolved, sources = pod_check_connectors(tmp_path, {"pod_uid": "uid-1"}, PLAN_HASH)

    assert resolved == {"x.NixlPullConnector"}
    assert list(sources) == [str((pod / "runtime-check-0.json").resolve())]


def engine_http(routes):
    """HTTP client that answers engine paths from a table."""
    return httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=routes[r.url.path]))
    )


SGLANG_INFO = {
    "version": "0.5.23",
    "dtype": "bfloat16",
    "kv_cache_dtype": "auto",
    "attention_backend": "triton",
    "decode_attention_backend": "flashinfer",
    "prefill_attention_backend": "flashinfer",
    "page_size": 1,
    "disaggregation_transfer_backend": "mooncake",
    "speculative_algorithm": None,
    "max_running_requests": 8,
}


def server_fields(name, routes, version):
    """Server fields that a backend reads from a live engine."""
    with engine_http(routes) as client:
        return launcher(name).attestation.server_fields(
            client, "http://e0", {"engine_version": version}
        )


def test_sglang_server_fields_keep_the_evidence_fields_and_drop_credentials():
    routes = {"/server_info": {**SGLANG_INFO, "api_key": "k", "extra": 1}}

    assert server_fields("sglang", routes, "0.5.23") == SGLANG_INFO


def test_trtllm_server_fields_join_the_version_and_server_info():
    routes = {"/version": {"version": "1.4.0"}, "/server_info": {"tokens_per_block": 32, "x": 1}}

    assert server_fields("trtllm", routes, "1.4.0") == {
        "version": "1.4.0",
        "tokens_per_block": 32,
        "max_batch_size": None,
        "kv_cache_hash_algo": None,
    }


@pytest.mark.parametrize(
    ("name", "routes", "problem"),
    [
        ("sglang", {"/server_info": {**SGLANG_INFO, "version": "0.5.22"}}, "HTTP version"),
        ("sglang", {"/server_info": {**SGLANG_INFO, "dtype": "api_key=k"}}, "credentials"),
        ("sglang", {"/server_info": ["x"]}, "no object"),
        ("trtllm", {"/version": {"version": "1.3"}, "/server_info": {}}, "HTTP version"),
        ("trtllm", {"/version": {"version": "0.5.23"}, "/server_info": []}, "no object"),
    ],
)
def test_server_fields_reject_an_unexpected_engine(name, routes, problem):
    with pytest.raises(ValueError, match=problem):
        server_fields(name, routes, "0.5.23")


@pytest.mark.parametrize("name", ["sglang", "trtllm"])
def test_launcher_backends_capture_one_server_record(tmp_path, name):
    assert list(captures(name, tmp_path, "native")) == ["server-info"]


def container_context(tmp_path, server, plan):
    """Attestation context of a container engine with its server record."""
    run, attempt = tmp_path / "run", tmp_path / "attempt"
    for directory in (run, attempt):
        directory.mkdir(exist_ok=True)
    binding = {"plan_sha256": PLAN_HASH, "image_id": IMAGE_ID, "container_id": CONTAINER}
    (attempt / "server-info.json").write_text(json.dumps({**binding, "server": server}))
    checked = {"image_id": IMAGE_ID}
    return AttestationContext(run, attempt, plan, checked, PLAN_HASH, CONTAINER, {})


@pytest.fixture
def sglang_context(tmp_path):
    """Function that writes the SGLang captures and returns their attestation context."""

    def write(
        server=SGLANG_INFO, log="max_running_requests=8\n", chosen=None, requested="8", page="1"
    ):
        transfer = {
            "transfer_backend": "mooncake",
            "role_switch": True,
            "decode_cuda_graph_memory_gb": 2,
            **({} if chosen is None else {"max_running_requests_set": chosen}),
        }
        args = ["--page-size", page, "--decode-attention-backend", "flashinfer"]
        args += ["--prefill-attention-backend", "flashinfer"]
        cap = [] if requested is None else ["--max-running-requests", requested]
        plan = {"connector": transfer, "args": [*args, *cap]}
        context = container_context(tmp_path, server, plan)
        (context.attempt / "startup.log").write_text(log)
        env = "NARWHAL_SGLANG_BOOTSTRAP_HOST=10.0.0.1\nNARWHAL_SGLANG_BOOTSTRAP_PORT=8998\n"
        (context.run / "container.env").write_text(env)
        return context

    return write


def test_sglang_evidence_records_the_server_contract_and_bootstrap(sglang_context):
    evidence = launcher("sglang").attestation_evidence(sglang_context())

    contract = evidence.contract
    assert evidence.engine_version == "0.5.23"
    assert (contract["model_dtype"], contract["attention_backend"]) == ("bfloat16", "triton")
    assert (contract["connector"], contract["speculative_config"]) == ("mooncake", "disabled")
    assert evidence.launch == {
        "bootstrap": {"bootstrap_host": "10.0.0.1", "bootstrap_port": 8998},
        "role_switch": True,
        "decode_cuda_graph_memory_gb": 2,
        "max_running_requests": 8,
    }


@pytest.mark.parametrize(
    ("change", "served"),
    [
        ({"chosen": False, "log": "max_running_requests=6\n"}, 6),
        ({"chosen": False, "log": "max_running_requests=6\nmax_running_requests=5\n"}, 5),
        ({"chosen": False}, 8),
        ({"chosen": True, "log": ""}, 8),
        ({"log": ""}, 8),
        ({"chosen": False, "log": "max_running_requests=9\n"}, 8),
        ({"requested": None, "log": "max_running_requests=6\nmax_running_requests=5\n"}, 5),
    ],
    ids=[
        "default-lowered",
        "default-lowest",
        "default-kept",
        "chosen-unlogged",
        "older-plan",
        "default-capped",
        "unflagged",
    ],
)
def test_sglang_evidence_records_the_served_request_limit(sglang_context, change, served):
    evidence = launcher("sglang").attestation_evidence(sglang_context(**change))

    assert evidence.launch["max_running_requests"] == served


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"server": {**SGLANG_INFO, "page_size": 16}}, "page size"),
        ({"page": "64"}, "page size"),
        (
            {"server": {**SGLANG_INFO, "disaggregation_transfer_backend": "nixl"}},
            "transfer backend",
        ),
        ({"server": {**SGLANG_INFO, "decode_attention_backend": "triton"}}, "decode attention"),
        ({"server": {**SGLANG_INFO, "prefill_attention_backend": "triton"}}, "prefill attention"),
        ({"server": {**SGLANG_INFO, "prefill_attention_backend": None}}, "prefill attention"),
        ({"log": "max_running_requests=6\n"}, "serves at most 6"),
        ({"chosen": True, "log": "max_running_requests=6\n"}, "serves at most 6"),
        (
            {"chosen": True, "log": "max_running_requests=8\nmax_running_requests=6\n"},
            "serves at most 6",
        ),
    ],
)
def test_sglang_evidence_rejects_a_live_engine_that_differs_from_the_plan(
    sglang_context, change, problem
):
    with pytest.raises(ValueError, match=problem):
        launcher("sglang").attestation_evidence(sglang_context(**change))


def test_sglang_evidence_accepts_the_planned_page_size(sglang_context):
    context = sglang_context(page="64", server={**SGLANG_INFO, "page_size": 64})

    assert launcher("sglang").attestation_evidence(context).engine_version == "0.5.23"


def test_sglang_evidence_leaves_out_an_unflagged_and_unlogged_limit(sglang_context):
    evidence = launcher("sglang").attestation_evidence(sglang_context(requested=None, log=""))

    assert "max_running_requests" not in evidence.launch


def test_sglang_evidence_needs_the_logged_limit_when_unset(sglang_context):
    with pytest.raises(ValueError, match="didn't log a max_running_requests line"):
        launcher("sglang").attestation_evidence(sglang_context(chosen=False, log=""))


TRTLLM_CONFIG = {
    "dtype": "bfloat16",
    "cache_transceiver_config": {"backend": "UCX"},
    "kv_cache_config": {"tokens_per_block": 32},
}
TRTLLM_SERVER = {"version": "1.4.0", "tokens_per_block": 32, "max_batch_size": 64}


def trtllm_context(tmp_path, server=TRTLLM_SERVER, config=TRTLLM_CONFIG, batch="64"):
    """Attestation context of a TensorRT-LLM engine with its configuration file."""
    plan = {
        "config_files": {"engine.json": json.dumps(config)},
        "args": ["--max_batch_size", batch, "--kv_cache_dtype", "auto"],
        "connector": {"transfer_backend": "UCX"},
    }
    return container_context(tmp_path, server, plan)


def test_trtllm_evidence_records_the_configuration_contract(tmp_path):
    config = {**TRTLLM_CONFIG, "speculative_config": {"b": 1, "a": 2}}

    evidence = launcher("trtllm").attestation_evidence(trtllm_context(tmp_path, config=config))

    contract = evidence.contract
    assert evidence.engine_version == "1.4.0"
    assert (contract["model_dtype"], contract["kv_cache_dtype"]) == ("bfloat16", "auto")
    assert (contract["connector"], contract["speculative_config"]) == ("UCX", '{"a": 2, "b": 1}')


def test_trtllm_evidence_attests_launch_kv_cache_dtype(tmp_path, runtime):
    record, args, transfer = served("trtllm", runtime("trtllm", kv_cache_dtype="fp8"))
    files, _ = launcher("trtllm").config_files(record, "/hook")
    plan = {"config_files": files, "args": args, "connector": transfer}

    evidence = launcher("trtllm").attestation_evidence(
        container_context(tmp_path, TRTLLM_SERVER, plan)
    )

    assert args[args.index("--kv_cache_dtype") + 1] == "fp8"
    assert evidence.contract["kv_cache_dtype"] == "fp8"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"server": {**TRTLLM_SERVER, "tokens_per_block": 64}}, "block size"),
        ({"batch": "32"}, "batch limit"),
        ({"config": {**TRTLLM_CONFIG, "cache_transceiver_config": {"backend": "NIXL"}}}, "backend"),
    ],
)
def test_trtllm_evidence_rejects_a_live_engine_that_differs_from_the_plan(
    tmp_path, change, problem
):
    with pytest.raises(ValueError, match=problem):
        launcher("trtllm").attestation_evidence(trtllm_context(tmp_path, **change))
