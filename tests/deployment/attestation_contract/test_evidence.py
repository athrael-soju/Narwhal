"""Tests for the checked plan, the live engine identity and the model dimension evidence."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from narwhal.deployment.attestation_contract import evidence
from narwhal.deployment.attestation_contract.document import AttestationContext
from narwhal.files import digest

from .conftest import CID, CONFIG, IMAGE_ID, POD_UID, STARTED_S


def test_checked_plan_returns_the_plan_its_check_belongs_to(launch):
    run = launch()

    plan, checked, plan_hash = evidence.checked_plan(run)

    assert (plan["role"], checked["image_id"]) == ("engine-1", IMAGE_ID)
    assert plan_hash == digest(run / "launch.json")


@pytest.mark.parametrize(
    ("plan", "checked", "named"),
    [
        pytest.param({}, {"plan_sha256": "sha256:other"}, "another serving plan", id="other-plan"),
        pytest.param({}, {"image_id": "engine:1"}, "immutable image ID", id="tag"),
        pytest.param(
            {"backend": "native", "python_executable": "/usr/bin/python3"},
            {"backend": "native"},
            "Native",
            id="native",
        ),
        pytest.param(
            {"backend": "kubernetes"}, {"backend": "kubernetes"}, "no engine pod", id="pod"
        ),
    ],
)
def test_checked_plan_refuses_a_check_of_another_launch(launch, plan, checked, named):
    run = launch(checked=checked, **plan)

    with pytest.raises(ValueError, match=named):
        evidence.checked_plan(run)


def test_checked_plan_accepts_a_pod_check(launch):
    run = launch(checked={"backend": "kubernetes", "pod_uid": POD_UID}, backend="kubernetes")

    assert evidence.checked_plan(run)[1]["pod_uid"] == POD_UID


def test_read_json_refuses_a_document_other_than_an_object(tmp_path):
    (tmp_path / "list.json").write_text("[]")

    with pytest.raises(ValueError, match=r"list\.json"):
        evidence.read_json(tmp_path / "list.json")


def test_live_identity_returns_the_running_checked_container(launch, docker):
    docker()
    run = launch()

    assert evidence.live_identity(run, *evidence.checked_plan(run)[:2]) == CID


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        pytest.param({"image": "sha256:" + "e" * 64}, "checked image", id="image"),
        pytest.param({"running": False}, "not running", id="stopped"),
        pytest.param({"started": "2026-01-02T05:00:00Z"}, "started again", id="restarted"),
    ],
)
def test_live_container_refuses_a_container_that_changed(launch, docker, answer, named):
    docker(**answer)
    run = launch()

    with pytest.raises(ValueError, match=named):
        evidence.live_container(run, evidence.checked_plan(run)[1])


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda run: (run / "container.id").write_text("abc"), "ID is invalid"),
        (lambda run: (run / "container-start.json").unlink(), "container-start.json is missing"),
    ],
    ids=["bad-id", "no-start-record"],
)
def test_live_container_needs_the_recorded_container(launch, docker, change, named):
    docker()
    run = launch()
    change(run)

    with pytest.raises(ValueError, match=named):
        evidence.live_container(run, evidence.checked_plan(run)[1])


@pytest.mark.parametrize(
    ("reported", "passes"),
    [(STARTED_S + 1.5, True), (STARTED_S - 3, False)],
    ids=["within-tolerance", "other-process"],
)
def test_require_process_start_matches_the_container_start(launch, reported, passes):
    run = launch()
    plan = evidence.read_json(run / "launch.json")

    if passes:
        evidence.require_process_start(run, plan, CID, reported)
    else:
        with pytest.raises(ValueError, match="serves another process"):
            evidence.require_process_start(run, plan, CID, reported)


def test_require_process_start_matches_the_native_and_pod_records(launch, engine):
    run = launch(backend="native")
    (run / "native-start.json").write_text(json.dumps({"process_start_time_seconds": 12.0}))
    plan = evidence.read_json(run / "launch.json")

    evidence.require_process_start(run, plan, {"pid": 4}, 12.0)
    evidence.require_process_start(run, {}, engine, STARTED_S)
    with pytest.raises(ValueError, match="native launch record"):
        evidence.require_process_start(run, plan, {"pid": 4}, 13.0)


@pytest.mark.parametrize(
    ("identity", "binding", "image"),
    [
        pytest.param(CID, {"image_id": IMAGE_ID, "container_id": CID}, IMAGE_ID, id="container"),
        pytest.param({"pid": 4}, {"process": {"pid": 4}}, "", id="native"),
    ],
)
def test_live_binding_and_image_follow_the_engine_kind(identity, binding, image):
    plan = {"backend": "native"} if isinstance(identity, dict) else {}

    assert evidence.live_binding(plan, {"image_id": IMAGE_ID}, identity) == binding
    assert evidence.engine_image({"image_id": IMAGE_ID}, identity) == image


def test_a_pod_engine_binds_its_own_image_and_environment(launch, engine):
    run = launch()
    (run / "container.env").write_text("HOST=$(NARWHAL_POD_IP):9000\n")

    assert evidence.live_binding({}, {}, engine) == {"image_id": IMAGE_ID, "container_id": CID}
    assert evidence.engine_image({}, engine) == IMAGE_ID
    assert evidence.engine_environment(run, {}, engine) == {
        "HOST": "10.1.0.7:9000",
        "UCX_NET_DEVICES": "mlx5_0:1",
    }


@pytest.mark.parametrize(
    ("output", "named"),
    [
        ("noise\n", "received 0"),
        ("TAG {}\nTAG {}\n", "received 2"),
        ("TAG {nope\n", "invalid JSON"),
        ("TAG [1]\n", "JSON object"),
    ],
    ids=["none", "two", "invalid", "list"],
)
def test_parse_tagged_capture_needs_one_object(output, named):
    with pytest.raises(ValueError, match=named):
        evidence.parse_tagged_capture(output, "TAG ", "server")


def test_parse_tagged_capture_reads_the_tagged_line():
    assert evidence.parse_tagged_capture('log\nTAG {"a": 1}\n', "TAG ", "server") == {"a": 1}


def test_require_binding_names_the_field_that_differs():
    with pytest.raises(ValueError, match="Server evidence image_id differs"):
        evidence.require_binding({"image_id": "a"}, "Server evidence", image_id="b")


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        pytest.param(CONFIG, {"kv_heads": 2, "head_size": 64, "hidden_layers": 4}, id="derived"),
        pytest.param(
            {"architectures": ["M"], "text_config": {**CONFIG, "head_dim": 128}},
            {"kv_heads": 2, "head_size": 128, "hidden_layers": 4},
            id="text-config",
        ),
    ],
)
def test_model_contract_reads_the_attention_shape(config, expected):
    assert evidence.model_contract(config)["contract"] == expected


@pytest.mark.parametrize(
    "config",
    [
        {**CONFIG, "num_hidden_layers": 0},
        {**CONFIG, "num_attention_heads": 0},
        {**CONFIG, "architectures": []},
    ],
    ids=["layers", "heads", "architecture"],
)
def test_model_contract_refuses_an_incomplete_config(config):
    with pytest.raises(ValueError, match="model config"):
        evidence.model_contract(config)


def test_config_model_dimensions_writes_the_record_once_and_keeps_it(launch, tmp_path):
    run = launch()
    plan = evidence.read_json(run / "launch.json")

    path = evidence.config_model_dimensions(run, plan, run)
    again = evidence.config_model_dimensions(run, plan, run)

    record = evidence.read_json(path)
    assert again == path
    assert (record["model_architecture"], record["plan_sha256"]) == (
        "TestForCausalLM",
        digest(run / "launch.json"),
    )


def test_config_model_dimensions_refuses_a_changed_config(launch, tmp_path):
    run = launch()
    plan = evidence.read_json(run / "launch.json")
    (tmp_path / "model/config.json").write_text("{}")

    with pytest.raises(ValueError, match="changed after launch preparation"):
        evidence.config_model_dimensions(run, plan, run)


def test_config_model_dimensions_refuses_a_retained_record_that_differs(launch):
    run = launch()
    plan = evidence.read_json(run / "launch.json")
    (run / "model-dimensions.json").write_text("{}")

    with pytest.raises(ValueError, match="retained capture"):
        evidence.config_model_dimensions(run, plan, run)


def test_require_prior_dimensions_compares_the_live_contract(launch):
    run = launch()
    plan = evidence.read_json(run / "launch.json")
    path = evidence.config_model_dimensions(run, plan, run)
    contract = evidence.read_json(path)["contract"]
    plan_hash = digest(run / "launch.json")

    evidence.require_prior_dimensions(run, plan, plan_hash, contract)
    with pytest.raises(ValueError, match="differ from the retained"):
        evidence.require_prior_dimensions(run, plan, plan_hash, {**contract, "kv_heads": 9})


def test_capture_server_binds_the_server_fields_to_the_live_container(launch, docker):
    docker()
    run = launch()
    seen = []

    def read(client, base, checked):
        seen.append((base, client.headers["Authorization"]))
        return {"version": "1.0"}

    path = evidence.capture_server(run, run, read)

    record = evidence.read_json(path)
    assert seen == [("http://127.0.0.1:8001", "Bearer engine-key")]
    assert (record["server"], record["container_id"]) == ({"version": "1.0"}, CID)
    assert record["process_start_time_seconds"] == STARTED_S
    with pytest.raises(ValueError, match="already exists"):
        evidence.capture_server(run, run, read)


def test_recorded_server_needs_the_capture_of_the_live_engine(launch, docker):
    docker()
    run = launch()
    evidence.capture_server(run, run, lambda client, base, checked: {"version": "1.0"})
    plan, checked, plan_hash = evidence.checked_plan(run)
    context = AttestationContext(run, run, plan, checked, plan_hash, CID, {})

    assert evidence.recorded_server(context)[1] == {"version": "1.0"}
    with pytest.raises(ValueError, match="container_id differs"):
        evidence.recorded_server(replace(context, identity="f" * 64))
