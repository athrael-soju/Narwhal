"""Tests for the local target: fleet file checks, init, fetch, prepare, plan and down."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
import yaml

from narwhal.deployment.spec.inputs import InputError
from narwhal.dev import target

from .conftest import DEAD, sha256, write_json

LOCAL = {
    "apiVersion": "narwhal-inference.com/v1alpha1",
    "kind": "NarwhalFleet",
    "metadata": {"name": "fleet"},
    "spec": {"local": {"template": "direct-qwen35-08b-v1.json"}},
}


def test_check_accepts_a_fleet_file_that_names_only_its_template():
    assert target.check(LOCAL) == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"kind": "Fleet"}, "set kind"),
        ({"apiVersion": "v1"}, "set apiVersion"),
        ({"metadata": {"name": "other"}}, "set metadata.name"),
        ({"status": {}}, "holds no status"),
        ({"spec": {}}, "set spec.local.template"),
        ({"spec": {"local": {"template": "t.json", "engineCount": 9}}}, "spec.local.engineCount"),
        ({"spec": {"local": {"template": "t.json", "mystery": 1}}}, "spec.local.mystery"),
        ({"spec": {"local": {"template": "t.json"}, "ssh": {}}}, "spec.ssh .*; set spec.local"),
        ({"spec": {"local": {"template": "t.json"}, "haproxy": {}}}, "spec.haproxy"),
        (
            {"spec": {"local": {"template": "t.json", "memory": {"engineMiB": 1}}}},
            "spec.local.memory",
        ),
        (
            {
                "spec": {
                    "local": {
                        "template": "t.json",
                        "memory": {"engineMiB": 1, "deviceMiB": 2, "engineFraction": "0.1"},
                    }
                }
            },
            "spec.local.memory",
        ),
    ],
    ids=[
        "kind",
        "api-version",
        "name",
        "status",
        "no-local",
        "engine-count",
        "unknown-field",
        "ssh-names-replacement",
        "other-target-field",
        "half-a-memory-pair",
        "both-memory-units",
    ],
)
def test_check_names_each_problem_by_field(change, problem):
    document = {**copy.deepcopy(LOCAL), **change}

    assert any(re.search(problem, found) for found in target.check(document))


def test_load_refuses_a_missing_fleet_file_naming_init(tmp_path):
    with pytest.raises(InputError, match="deploy init --target local"):
        target.load(tmp_path / "fleet.yaml")


@pytest.mark.parametrize(
    ("local", "spec", "field"),
    [
        ({"template": "no-such-template"}, {}, "spec.local.template: no installed template"),
        ({"templateSha256": "0" * 64}, {}, "spec.local.templateSha256"),
        ({"gpus": ["GPU-1"]}, {}, "spec.local.gpus"),
        ({"accelerator": "tpu"}, {}, "spec.local.accelerator"),
        ({}, {"profiling": {"warmupRequests": 1}}, "spec.profiling"),
    ],
    ids=["unknown-template", "changed-template", "launched-field", "unpinned-build", "profiling"],
)
def test_load_refuses_a_field_the_template_does_not_take(tmp_path, fleet_file, local, spec, field):
    path = fleet_file(tmp_path / "run", spec=spec, **local)
    if "template" in local:
        document = yaml.safe_load(path.read_text())
        document["spec"]["local"]["template"] = local["template"]
        path.write_text(yaml.safe_dump(document))

    with pytest.raises(InputError, match=field):
        target.load(path)


def test_load_refuses_a_direct_only_field_for_a_template_that_launches_its_engines(
    tmp_path, fleet_file
):
    launched = target.installed()["small-cuda-v1.json"]
    path = fleet_file(tmp_path / "run", template=launched, engineBinary="bin/server")

    with pytest.raises(InputError, match=re.escape("spec.local.engineBinary")):
        target.load(path)


def test_load_refuses_a_file_that_is_no_dev_template(tmp_path, fleet_file):
    with pytest.raises(InputError, match=re.escape("no narwhal.dev-template version 1")):
        target.load(fleet_file(tmp_path / "run", template={"schema": "other"}))


def test_fleet_settings_resolve_paths_against_the_fleet_files_directory(tmp_path, fleet_file):
    fleet = target.load(fleet_file(tmp_path / "run", model="models/m.gguf"))

    assert fleet.settings()["local"]["model"] == str(tmp_path / "run" / "models" / "m.gguf")


def test_fleet_digest_follows_the_router_settings(tmp_path, fleet_file):
    plain = target.load(fleet_file(tmp_path / "a"))
    tuned = target.load(fleet_file(tmp_path / "b", spec={"serving": {"maxAttempts": 2}}))

    assert plain.digest() != tuned.digest()


def test_template_for_model_finds_a_direct_template_ignoring_case():
    assert target.template_for_model("QWEN3.5-0.8B") == "direct-qwen35-08b-v1.json"


def test_template_for_model_names_the_models_it_can_serve():
    with pytest.raises(ValueError, match=re.escape("qwen3.5-0.8b")):
        target.template_for_model("gpt-2")


def test_the_default_template_is_one_of_the_installed_templates():
    assert target.installed()[target.default_template()]["setup_default"] is True


def test_fleet_text_is_a_fleet_file_that_load_reads(tmp_path, direct_template):
    template = write_json(tmp_path / "t.json", direct_template)
    path = tmp_path / target.FLEET_FILE
    path.write_text(target.fleet_text({"template": str(template), "engineCount": 3}))

    assert target.load(path).local["engineCount"] == 3


def test_init_writes_the_fleet_file_and_downloads_what_the_template_pins(
    tmp_path, direct_template, get
):
    template = write_json(tmp_path / "t.json", direct_template)
    root = tmp_path / "run"

    written = target.init(root, template_name=str(template), local={"portBase": 30000}, get=get)

    local = yaml.safe_load((root / target.FLEET_FILE).read_text())["spec"]["local"]
    assert written["status"] == "written"
    assert written["downloaded"] == ["engine.tar.gz", "tiny.gguf"]
    assert local == {
        "template": str(template),
        "templateSha256": sha256(template.read_bytes()),
        "portBase": 30000,
    }


def test_init_keeps_an_identical_fleet_file_and_downloads_nothing_again(
    tmp_path, direct_template, get
):
    template = str(write_json(tmp_path / "t.json", direct_template))
    target.init(tmp_path / "run", template_name=template, get=get)

    again = target.init(tmp_path / "run", template_name=template, get=get)

    assert (again["status"], again["downloaded"]) == ("reused", [])
    assert len(get.urls) == 2


def test_init_refuses_a_fleet_file_that_differs_naming_each_field(tmp_path, direct_template, get):
    template = str(write_json(tmp_path / "t.json", direct_template))
    target.init(tmp_path / "run", template_name=template, get=get)

    with pytest.raises(ValueError, match="differs in engineCount, portBase"):
        target.init(
            tmp_path / "run",
            template_name=template,
            local={"engineCount": 3, "portBase": 30000},
            get=get,
        )


def test_init_writes_nothing_when_it_refuses_a_field(tmp_path, get):
    with pytest.raises(InputError, match=re.escape("spec.local.engineCount")):
        target.init(tmp_path / "run", local={"engineCount": 1}, get=get)

    assert not (tmp_path / "run").exists()
    assert get.urls == []


def test_fetch_takes_the_engine_and_model_the_fleet_file_names(tmp_path, fleet_file, get):
    root = tmp_path / "run"
    fleet = target.load(fleet_file(root, engineBinary="bin/server", model="/models/m.gguf"))

    found = target.fetch(fleet, root, get)

    assert found["downloaded"] == []
    assert found["sources"]["engine_binary"] == root / "bin" / "server"
    assert found["sources"]["model_path"] == Path("/models/m.gguf")


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        ({"gpus": ["GPU-a"]}, {"gpu_uuid": "GPU-a", "gpu_uuids": None}),
        ({"gpus": ["GPU-a", "GPU-b"]}, {"gpu_uuid": None, "gpu_uuids": ["GPU-a", "GPU-b"]}),
        (
            {"memory": {"engineFraction": "0.25", "deviceFraction": "0.5"}},
            {"gpu_memory_utilization": 0.25, "device_allowance": 0.5},
        ),
        ({"memory": {"engineMiB": 100, "deviceMiB": 300}}, {"engine_memory_mib": 100}),
    ],
    ids=["shared-gpu", "gpu-per-engine", "fractions", "mib"],
)
def test_fetch_passes_launched_engine_settings_to_the_instance(
    tmp_path, fleet_file, get, local, expected
):
    root = tmp_path / "run"
    template = target.installed()["small-cuda-v1.json"]
    fleet = target.load(
        fleet_file(root, template=template, model="m.gguf", tokenizerDir="tok", **local)
    )

    sources = target.fetch(fleet, root, get)["sources"]

    assert {name: sources[name] for name in expected} == expected
    assert sources["model_dir"] == root / "tok"


def test_fetch_downloads_the_pinned_model_and_tokenizer_files_the_cache_lacks(
    tmp_path, fleet_file, get, model_bytes
):
    root = tmp_path / "run"
    template = copy.deepcopy(target.installed()["small-cuda-sglang-v1.json"])
    template["model"]["files_sha256"] = {"model.safetensors": sha256(model_bytes)}
    template["model"]["tokenizer_sha256"] = {"tokenizer.json": sha256(model_bytes)}

    found = target.fetch(target.load(fleet_file(root, template=template)), root, get)

    assert found["downloaded"] == ["tokenizer.json", "model.safetensors"]
    assert (found["sources"]["model_path"] / "model.safetensors").read_bytes() == model_bytes


@pytest.mark.parametrize("name", ["reference-v1.json", "small-cuda-v1.json"])
def test_the_vllm_templates_pin_the_processor_files_of_qwen35(name):
    # vLLM loads the image processor of the multimodal Qwen3.5 even with --language-model-only.
    pinned = target.installed()[name]["model"]["tokenizer_sha256"]

    assert {"preprocessor_config.json", "video_preprocessor_config.json"} <= pinned.keys()


@pytest.mark.parametrize("name", ["reference-v1.json", "small-cuda-v1.json"])
def test_fetch_downloads_the_projector_beside_the_gguf_file(
    tmp_path, fleet_file, get, model_bytes, name
):
    root = tmp_path / "run"
    template = copy.deepcopy(target.installed()[name])
    template["model"].update(sha256=sha256(model_bytes), mm_proj_sha256=sha256(model_bytes))
    fleet = target.load(fleet_file(root, template=template, tokenizerDir="tok"))

    found = target.fetch(fleet, root, get)

    # The vLLM GGUF plugin looks for *mmproj*.gguf beside the GGUF file that --model names.
    model = found["sources"]["model_path"]
    assert found["downloaded"] == ["Qwen3.5-0.8B-Q4_K_M.gguf", "mmproj-F16.gguf"]
    assert list(model.parent.glob("*mmproj*.gguf")) == [model.parent / "mmproj-F16.gguf"]


def test_fetch_checks_the_projector_against_its_pinned_sha256(
    tmp_path, fleet_file, get, model_bytes
):
    root = tmp_path / "run"
    template = copy.deepcopy(target.installed()["small-cuda-v1.json"])
    template["model"]["sha256"] = sha256(model_bytes)
    fleet = target.load(fleet_file(root, template=template, tokenizerDir="tok"))
    pinned = "56e4c6cfe73b0c82e3e82bc518d7591997e61d81f723fc41a586f4fa69ea2453"

    with pytest.raises(ValueError, match=f"mmproj-F16.gguf SHA-256 [0-9a-f]+ differs .* {pinned}"):
        target.fetch(fleet, root, get)

    assert get.urls[-1] == (
        "https://huggingface.co/unsloth/Qwen3.5-0.8B-GGUF/resolve/"
        "e524882462b3f2a9fe83be967c654c4322abb2f6/mmproj-F16.gguf"
    )


def test_prepare_writes_the_instance_from_the_fleet_file(tmp_path, prepared):
    fleet, found = prepared()

    assert found == {"instance": "written", "downloaded": []}
    assert target.prepared(fleet, tmp_path / "run")


def test_prepare_reuses_an_instance_written_from_the_same_settings(prepared):
    prepared()

    assert prepared()[1]["instance"] == "reused"


def test_prepare_rewrites_the_instance_after_the_fleet_file_changes(tmp_path, prepared):
    prepared()

    _, found = prepared(engineCount=3)

    assert found["instance"] == "rewritten"
    assert json.loads((tmp_path / "run" / "instance.json").read_text())["engine_count"] == 3


def test_prepare_applies_the_fleet_files_slo_to_the_routers_fleet_file(tmp_path, prepared):
    prepared(spec={"slo": {"ttftS": "2", "tpotS": "0.1", "routerOverheadS": "0.01"}})

    slo = json.loads((tmp_path / "run" / "fleet.json").read_text())["slo"]
    assert slo == {"ttft_s": 2.0, "tpot_s": 0.1, "router_overhead_s": 0.01}


def test_prepare_restores_the_earlier_instance_when_the_router_settings_fail(tmp_path, prepared):
    prepared()
    before = (tmp_path / "run" / "instance.json").read_text()

    with pytest.raises(InputError, match=re.escape("spec.slo, spec.controller")):
        prepared(spec={"controller": {"minPrefill": 9}}, engineCount=3)

    assert (tmp_path / "run" / "instance.json").read_text() == before


def test_plan_writes_a_new_instance_and_runs_every_stage(tmp_path, fleet_file):
    fleet = target.load(fleet_file(tmp_path / "run"))

    planned = target.plan(fleet, tmp_path / "run")

    assert (planned.instance, planned.problems) == ("written", ())
    assert planned.stages == ("package", "engine-start", "profile", "router-start", "verify")


def test_plan_reuses_the_instance_of_a_stopped_fleet(tmp_path, prepared):
    fleet, _ = prepared()

    planned = target.plan(fleet, tmp_path / "run")

    assert (planned.instance, planned.result) == ("reused", None)


def test_plan_and_prepare_refuse_new_settings_while_the_fleet_is_up(tmp_path, prepared):
    fleet, _ = prepared()
    root = tmp_path / "run"
    processes = [{"name": "router", "identity": DEAD}]
    write_json(
        root / "lifecycle.json",
        {"run": str(root / "run-1"), "phase": "ready", "processes": processes},
    )
    document = yaml.safe_load((root / target.FLEET_FILE).read_text())
    document["spec"]["local"]["engineCount"] = 3
    (root / target.FLEET_FILE).write_text(yaml.safe_dump(document))
    changed = target.load(root / target.FLEET_FILE)

    planned = target.plan(changed, root)

    assert planned.instance == "rewritten"
    assert "deploy down --target local" in planned.problems[0]
    with pytest.raises(ValueError, match="deploy down --target local"):
        target.prepare(changed, root)
    assert target.plan(fleet, root).instance == "reused"


def test_status_of_a_directory_without_an_instance_is_stopped(tmp_path):
    assert target.status(tmp_path)["status"] == "stopped"


def test_down_stops_the_recorded_processes_and_keeps_the_instance(tmp_path, prepared):
    prepared()
    root = tmp_path / "run"
    run = root / "run-1"
    run.mkdir()
    processes = [{"name": "router", "identity": DEAD}]
    write_json(root / "lifecycle.json", {"run": str(run), "phase": "ready", "processes": processes})

    found = target.down(root)

    assert (found["status"], found["stopped"]) == ("stopped", [])
    assert json.loads((root / "lifecycle.json").read_text())["phase"] == "stopped"
    assert json.loads((run / "teardown.json").read_text())["errors"] == []
    assert (root / "instance.json").is_file()


def test_down_with_delete_removes_a_prepared_run_directory(tmp_path, prepared):
    prepared()

    assert target.down(tmp_path / "run", delete=True)["status"] == "removed"
    assert not (tmp_path / "run").exists()


def test_down_with_delete_removes_a_directory_that_init_wrote(tmp_path, direct_template, get):
    template = str(write_json(tmp_path / "t.json", direct_template))
    target.init(tmp_path / "run", template_name=template, get=get)

    assert target.down(tmp_path / "run", delete=True)["status"] == "removed"
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize(
    ("entry", "fleet", "named"),
    [
        ("notes.txt", None, "notes.txt"),
        (None, {"apiVersion": "x", "spec": {"ssh": {}}}, "spec.ssh"),
        (None, {"apiVersion": "x", "spec": {}}, "no spec.local"),
        (None, {"apiVersion": "x"}, "holds no spec"),
        (
            None,
            {"apiVersion": "x", "spec": {"local": {"template": "t.json", "x": 1}}},
            "spec.local.x",
        ),
    ],
    ids=["foreign-file", "other-target", "no-local", "no-spec", "invalid-local"],
)
def test_down_with_delete_refuses_a_directory_that_is_no_local_run_directory(
    tmp_path, entry, fleet, named
):
    root = tmp_path / "run"
    write_json(root / target.FLEET_FILE, fleet or LOCAL)
    if entry:
        (root / entry).write_text("")

    with pytest.raises(target.NotDeletable, match=named):
        target.down(root, delete=True)

    assert (root / target.FLEET_FILE).is_file()


def test_down_with_delete_refuses_a_fleet_file_that_is_a_symlink(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    (root / target.FLEET_FILE).symlink_to(write_json(tmp_path / "elsewhere.yaml", LOCAL))

    with pytest.raises(target.NotDeletable, match="not a regular file"):
        target.down(root, delete=True)


def test_down_without_an_instance_reports_the_fleet_stopped(tmp_path):
    assert target.down(tmp_path)["status"] == "stopped"
