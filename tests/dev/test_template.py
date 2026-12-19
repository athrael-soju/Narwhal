"""Tests for the host checks of a template that launches its engines."""

from __future__ import annotations

import copy
import re
import sys
import tomllib
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from narwhal.dev import target, template

from .conftest import sha256, write_json

TOKENIZER = b'{"architectures": []}'
PROJECTOR = b"GGUF test projector"
A, B = "GPU-a", "GPU-b"
ROOT = Path(__file__).resolve().parents[2]
# Versions in the vllm/vllm-openai:v0.30.0 image, which deploy/vllm-gguf extends, of the packages
# that Narwhal requires.
VLLM_IMAGE = {
    "fastapi": "0.136.3",
    "httptools": "0.8.0",
    "httpx": "0.28.1",
    "httpx2": "2.13.0",
    "msgpack": "1.2.2",
    "prometheus-client": "0.24.1",
    "pydantic": "2.13.5",
    "pyyaml": "6.0.3",
    "pyzmq": "27.2.0",
    "rich": "15.0.0",
    "uvicorn": "0.53.0",
    "uvloop": "0.22.1",
}


@pytest.fixture
def launched_template(model_bytes, port_base):
    """Template that launches its engines, with the test model, tokenizer and free ports."""
    spec = copy.deepcopy(template.default_template())
    spec["model"].update(
        filename="tiny.gguf",
        sha256=sha256(model_bytes),
        mm_proj_filename="mmproj-F16.gguf",
        mm_proj_sha256=sha256(PROJECTOR),
    )
    spec["model"]["tokenizer_sha256"] = {"config.json": sha256(TOKENIZER)}
    spec["runtime"]["expected_packages"] = {"httpx": metadata.version("httpx")}
    for name in ("gguf_plugin_python_sha256", "gguf_plugin_extension_sha256"):
        del spec["runtime"][name]
    spec["allocation"].update(engine_memory_mib=1000, device_memory_mib=3000)
    spec["ports"].update(
        router=port_base,
        engine_first=port_base + 1,
        attestation_first=port_base + 3,
        side_channel_first=port_base + 5,
    )
    return spec


@pytest.fixture
def gpus(fp):
    """Register the GPUs that nvidia-smi lists, each with its used and total memory."""

    def register(*rows, returncode=0):
        names = "".join(f"{name}, {uuid}\n" for name, uuid, *_ in rows)
        memory = "".join(f"{uuid}, {used}, {total}\n" for _, uuid, used, total in rows)
        listing = [fp.program("nvidia-smi"), "--query-gpu=name,uuid", "--format=csv,noheader"]
        fp.register(listing, stdout=names, returncode=returncode)
        query = [fp.program("nvidia-smi"), "--query-gpu=uuid,memory.used,memory.total", fp.any()]
        fp.register(query, stdout=memory, occurrences=len(rows))

    return register


@pytest.fixture
def materialize(tmp_path, launched_template, model_bytes, fp):
    """Write a launched-engine instance in the test run directory."""
    fp.register([sys.executable, "-c", fp.any()], occurrences=2)
    model = tmp_path / "model" / "tiny.gguf"
    model.parent.mkdir()
    model.write_bytes(model_bytes)
    (model.parent / "mmproj-F16.gguf").write_bytes(PROJECTOR)
    tokenizer = tmp_path / "tokenizer"
    tokenizer.mkdir()
    (tokenizer / "config.json").write_bytes(TOKENIZER)

    def write(spec=None, **settings):
        arguments = {"model_dir": tokenizer, "model_path": model, "fabric_interface": "lo"}
        return template.materialize(
            tmp_path / "run", template=spec or launched_template, **{**arguments, **settings}
        )

    return write


CARD = ("Test Card", A, 0, 8000)


@pytest.mark.parametrize(
    ("rows", "settings", "named"),
    [
        ([CARD, ("Test Card", B, 0, 8000)], {}, "select exactly one physical GPU"),
        ([CARD], {"gpu_uuids": [A, B]}, "lists no GPU GPU-b"),
        ([CARD, ("Other Card", B, 0, 8000)], {"gpu_uuids": [A, B]}, "must be one product"),
        ([("Test Card", A, 5000, 8000)], {}, "GPU VRAM reserve failed"),
        ([CARD, ("Test Card", B, 7900, 8000)], {"gpu_uuids": [A, B]}, "GPU GPU-b VRAM reserve"),
        ([("Test Card", A, 0, 2000)], {}, "GPU VRAM of 2000 MiB is below"),
        ([CARD], {"engine_memory_mib": 2000}, "2 engines of 2000 MiB exceed"),
        ([CARD, ("Test Card", B, 0, 8000)], {"gpu_uuids": [A, B], "engine_memory_mib": 4000},
         "an engine of 4000 MiB exceeds"),
        ([CARD], {"engine_memory_mib": 0}, "allocation.engine_memory_mib"),
        ([CARD], {"gpu_memory_utilization": 0.6, "device_allowance": 1.0}, "budgets exceed"),
        ([CARD], {"gpu_memory_utilization": 0.6}, "needs both gpu_memory_utilization and"),
        ([CARD], {"gpu_memory_utilization": 0.1, "engine_memory_mib": 10}, "with one pair"),
        ([("Test, Card", A, 0, 8000)], {}, "invalid row"),
        ([], {}, "found no GPUs"),
    ],
    ids=[
        "two-gpus-unselected",
        "unknown-gpu",
        "mixed-products",
        "shared-reserve",
        "per-gpu-reserve",
        "total-below-allowance",
        "engines-exceed-allowance",
        "engine-exceeds-gpu",
        "zero-mib",
        "fractions-exceed",
        "half-a-fraction-pair",
        "both-units",
        "invalid-row",
        "no-gpus",
    ],
)  # fmt: skip
def test_materialize_checks_the_gpus_against_the_allocation(
    gpus, materialize, rows, settings, named
):
    gpus(*rows)

    with pytest.raises(ValueError, match=named):
        materialize(**settings)


@pytest.mark.parametrize(
    ("gpu", "named"),
    [
        ({"product": "Big Card"}, "template requires Big Card"),
        ({"minimum_total_mib": 9000}, "minimum"),
    ],
    ids=["product", "minimum-memory"],
)
def test_materialize_checks_the_gpu_the_template_pins(
    gpus, materialize, launched_template, gpu, named
):
    gpus(CARD)
    launched_template["gpu"].update(gpu)

    with pytest.raises(ValueError, match=named):
        materialize()


def test_materialize_reports_a_failed_gpu_discovery(gpus, materialize):
    gpus(CARD, returncode=1)

    with pytest.raises(ValueError, match="NVIDIA GPU discovery failed"):
        materialize()


@pytest.mark.parametrize(
    ("uuids", "named"),
    [
        ([A, A], "names GPU-a more than once"),
        (["0"], "start with GPU-"),
        ([A], "2 engines need 2 GPUs"),
    ],
    ids=["repeated", "index", "too-few"],
)
def test_materialize_refuses_a_gpu_list_it_cannot_use(materialize, uuids, named):
    with pytest.raises(ValueError, match=named):
        materialize(gpu_uuids=uuids)


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"model": {"sha256": "0" * 64}}, "GGUF file SHA-256 differs"),
        ({"model": {"filename": "other.gguf"}}, "template requires other.gguf"),
        ({"model": {"mm_proj_sha256": "0" * 64}}, "mmproj-F16.gguf SHA-256 differs"),
        ({"model": {"mm_proj_filename": "mmproj-BF16.gguf"}}, "mmproj-BF16.gguf beside tiny.gguf"),
        ({"model": {"tokenizer_sha256": {"config.json": "0" * 64}}}, "tokenizer file config.json"),
        ({"allocation": {"engine_count": 9}}, "2 to 8 engines"),
        ({"ports": {"attestation_first": 0}}, "attestation_first cannot fit"),
        ({"ports": {"side_channel_first": 0}}, "side_channel_first cannot fit"),
        ({"schema_version": 2}, "schema version 1"),
    ],
    ids=[
        "model-digest",
        "model-name",
        "projector-digest",
        "projector-missing",
        "tokenizer",
        "count",
        "port",
        "port-range",
        "schema",
    ],
)
def test_materialize_refuses_a_template_its_files_do_not_match(
    materialize, launched_template, change, named
):
    for section, values in change.items():
        if isinstance(values, dict):
            launched_template[section].update(values)
        else:
            launched_template[section] = values

    with pytest.raises(ValueError, match=named):
        materialize()


def test_materialize_refuses_ports_that_collide(materialize, launched_template, port_base):
    launched_template["ports"]["attestation_first"] = port_base + 2

    with pytest.raises(ValueError, match=f"ports collide at {port_base + 2}"):
        materialize()


def sglang_template():
    """Installed SGLang template."""
    return copy.deepcopy(target.installed()["small-cuda-sglang-v1.json"])


def test_port_layout_holds_an_nccl_port_100_above_each_sglang_side_channel_port():
    spec = sglang_template()
    spec["ports"]["side_channel_first"] = 5701

    assert {5801, 5802} <= template._port_layout(spec, 2)[1]


def test_port_layout_refuses_an_sglang_nccl_port_that_collides():
    spec = sglang_template()
    spec["ports"]["attestation_first"] = spec["ports"]["side_channel_first"] + 101

    with pytest.raises(ValueError, match="ports collide"):
        template._port_layout(spec, 2)


def test_port_layout_refuses_an_nccl_port_in_the_sglang_engine_arguments():
    spec = sglang_template()
    spec["runtime"]["extra_args"] = [*spec["runtime"].get("extra_args", []), "--nccl-port", "1"]

    with pytest.raises(ValueError, match="must not set --nccl-port"):
        template._port_layout(spec, 2)


def test_materialize_refuses_a_model_path_that_is_no_file(materialize, tmp_path):
    with pytest.raises(ValueError, match="GGUF model path must name a file"):
        materialize(model_path=tmp_path)


def test_materialize_refuses_a_tokenizer_directory_without_its_config(materialize, tmp_path):
    with pytest.raises(ValueError, match=re.escape("requires config.json")):
        materialize(model_dir=tmp_path)


def test_materialize_checks_each_file_of_a_checkpoint_directory(
    materialize, launched_template, tmp_path
):
    checkpoint = tmp_path / "checkpoint"
    checkpoint.mkdir()
    (checkpoint / "model.safetensors").write_bytes(b"changed")
    del launched_template["model"]["filename"]
    launched_template["model"]["files_sha256"] = {"model.safetensors": sha256(b"weights")}

    with pytest.raises(ValueError, match=re.escape("model.safetensors differs")):
        materialize(model_path=checkpoint)


def test_materialize_refuses_a_file_where_a_checkpoint_directory_belongs(
    materialize, launched_template, tmp_path
):
    del launched_template["model"]["filename"]
    launched_template["model"]["files_sha256"] = {}

    with pytest.raises(ValueError, match="checkpoint directory"):
        materialize(model_path=tmp_path / "model" / "tiny.gguf")


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"engine_binary": "llama-server"}, "takes no engine binary"),
        ({"gpu_uuid": A, "gpu_uuids": [A, B]}, "not both"),
    ],
    ids=["engine-binary", "both-gpu-options"],
)
def test_materialize_refuses_settings_that_do_not_apply(materialize, settings, named):
    with pytest.raises(ValueError, match=named):
        materialize(**settings)


def test_materialize_refuses_a_directory_that_holds_an_instance(materialize, tmp_path):
    write_json(tmp_path / "run" / "instance.json", {})

    with pytest.raises(ValueError, match="already holds an instance"):
        materialize()


@pytest.fixture
def torch_build(launched_template, distribution):
    """Installer for pinned vLLM, NIXL, and torch package metadata."""

    def install(pin, version):
        pins = {"torch": pin, "vllm": "0.30.0", "nixl": "1.4.1"}
        launched_template["runtime"]["expected_packages"] = pins
        for name, installed in {**pins, "torch": version}.items():
            distribution(name, installed)

    return install


@pytest.mark.parametrize(
    ("pin", "installed"),
    [("2.13.0", "2.13.0+cu130"), ("2.13.0", "2.13.0"), ("2.13.0+cu130", "2.13.0+cu130")],
    ids=["local-label", "release", "labeled-pin"],
)
def test_materialize_accepts_torch_label(gpus, materialize, torch_build, pin, installed):
    gpus(CARD)
    torch_build(pin, installed)

    assert materialize()


@pytest.mark.parametrize(
    ("pin", "installed"),
    [("2.13.0", "2.14.0+cu130"), ("2.13.0+cu130", "2.13.0+cu129")],
    ids=["other-release", "other-label"],
)
def test_materialize_refuses_other_torch_build(gpus, materialize, torch_build, pin, installed):
    gpus(CARD)
    torch_build(pin, installed)

    with pytest.raises(ValueError, match=rf"torch=={re.escape(pin)}; found {re.escape(installed)}"):
        materialize()


@pytest.mark.parametrize(
    ("packages", "named"),
    [
        ({"narwhal-test-absent": "1.0"}, "installed narwhal-test-absent==1.0"),
        ({"httpx": "0.0.1"}, "found"),
    ],
    ids=["absent", "other-version"],
)
def test_materialize_refuses_a_runtime_without_the_pinned_packages(
    gpus, materialize, launched_template, packages, named
):
    gpus(CARD)
    launched_template["runtime"]["expected_packages"] = packages

    with pytest.raises(ValueError, match=named):
        materialize()


def test_narwhal_requires_no_newer_package_than_the_vllm_templates_image_holds():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    requirements = [Requirement(line) for line in project["dependencies"]]

    refused = {
        name: str(requirement.specifier)
        for requirement in requirements
        if (name := canonicalize_name(requirement.name)) in VLLM_IMAGE
        and not requirement.specifier.contains(VLLM_IMAGE[name])
    }

    assert refused == {}


@pytest.mark.parametrize(
    ("interface", "named"),
    [
        ("eth0;", "Linux network interface name"),
        ("narwhal-none0", r"'narwhal-none0' is unavailable; this host has: .*\blo\b"),
    ],
    ids=["invalid-name", "absent"],
)
def test_materialize_refuses_a_fabric_interface_it_cannot_use(gpus, materialize, interface, named):
    gpus(CARD)

    with pytest.raises(ValueError, match=named):
        materialize(fabric_interface=interface)
