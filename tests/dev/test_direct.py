"""Tests for the instance files of engines that start directly and for the usable CPU count."""

from __future__ import annotations

import copy
import json
import os
import socket

import pytest

from narwhal.dev import direct, template


@pytest.fixture
def materialize(tmp_path, direct_template, engine_binary, model_bytes):
    """Write a direct-start instance in the test run directory."""
    model = tmp_path / "m.gguf"
    model.write_bytes(model_bytes)

    def write(spec=None, **settings):
        arguments = {
            "engine_binary": engine_binary,
            "model_path": model,
            "engine_count": None,
            "port_base": None,
            "accelerated": True,
            **settings,
        }
        return direct.materialize(tmp_path / "run", spec or direct_template, **arguments)

    return write


def test_materialize_writes_the_instance_and_the_routers_fleet_file(
    materialize, direct_template, monkeypatch
):
    monkeypatch.setenv("NARWHAL_ENGINE_API_KEY", "k")

    root = materialize(recorded={"fleet_settings": "s"})

    instance = json.loads((root / "instance.json").read_text())
    fleet = json.loads((root / "fleet.json").read_text())
    router = direct_template["ports"]["router"]
    assert (instance["start"], instance["engine_version"]) == ("direct", "b12365-0123abc")
    assert (instance["router_url"], instance["fleet_settings"]) == (
        f"http://127.0.0.1:{router}",
        "s",
    )
    assert [engine["role"] for engine in fleet["engines"]] == ["prefill", "decode"]
    assert fleet["engines"][1]["url"] == f"http://127.0.0.1:{router + 2}"
    assert fleet["engine"]["engine_api_key_env"] == "NARWHAL_ENGINE_API_KEY"
    assert json.loads((root / "template.json").read_text()) == direct_template


def test_materialize_takes_the_engine_count_and_port_base(materialize, port_base):
    root = materialize(engine_count=4, port_base=port_base + 1)

    instance = json.loads((root / "instance.json").read_text())
    assert instance["ports"] == {"router": port_base + 1, "engine_first": port_base + 2}
    assert instance["engine_count"] == 4


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"allocation": {"engine_count": 9}}, "2 to 8 engines"),
        ({"ports": {"router": 0, "engine_first": 18101}}, "router port is invalid"),
        ({"ports": {"router": 18000, "engine_first": 65535}}, "engine_first cannot fit"),
        ({"ports": {"router": 18001, "engine_first": 18001}}, "ports collide"),
        ({"runtime": {"slots": 0}}, "runtime.slots"),
        ({"runtime": {"extra_args": "--flag"}}, "runtime.extra_args"),
        ({"model": {"sha256": "0" * 64}}, "SHA-256 differs"),
    ],
    ids=["count", "router-port", "engine-ports", "collision", "slots", "extra-args", "model"],
)
def test_materialize_refuses_a_template_the_host_cannot_run(
    materialize, direct_template, tmp_path, change, named
):
    spec = copy.deepcopy(direct_template)
    for section, values in change.items():
        spec[section].update(values)

    with pytest.raises(ValueError, match=named):
        materialize(spec)

    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"engine_binary": None}, "requires an engine binary and a model file"),
        ({"engine_binary": "missing"}, "executable file"),
        ({"engine_binary": "m.gguf"}, "executable file"),
        ({"model_path": "missing"}, "copy of tiny.gguf"),
    ],
    ids=["no-binary", "missing-binary", "not-executable", "missing-model"],
)
def test_materialize_refuses_a_binary_or_model_it_cannot_use(
    materialize, tmp_path, settings, named
):
    resolved = {key: value and tmp_path / value for key, value in settings.items()}

    with pytest.raises(ValueError, match=named):
        materialize(**resolved)


def test_materialize_refuses_a_cpu_fleet_larger_than_the_hosts_memory(materialize, direct_template):
    spec = copy.deepcopy(direct_template)
    spec["runtime"]["memory_mib"] = 1 << 40

    with pytest.raises(ValueError, match="host memory check failed"):
        materialize(spec, accelerated=False)


def test_materialize_refuses_a_port_in_use(materialize, direct_template):
    port = direct_template["ports"]["engine_first"] + 1
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen()

        with pytest.raises(ValueError, match=f"port {port} is unavailable"):
            materialize()


def test_template_materialize_refuses_launched_settings_for_a_direct_template(
    tmp_path, direct_template
):
    with pytest.raises(ValueError, match="takes no GPU, interface"):
        template.materialize(
            tmp_path / "run", template=direct_template, gpu_uuid="GPU-1", fabric_interface="lo"
        )


def write_cgroup(root, name, text):
    """Write one cgroup control file."""
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)


@pytest.mark.parametrize(
    ("files", "membership", "quota"),
    [
        ({"a/b/cpu.max": "max 100000", "a/cpu.max": "150000 100000"}, "0::/a/b\n", 2),
        ({"a/b/cpu.max": "100000 100000", "a/cpu.max": "300000 100000"}, "0::/a/b\n", 1),
        ({"cpu,cpuacct/cpu.cfs_quota_us": "250000", "cpu,cpuacct/cpu.cfs_period_us": "100000"},
         "4:cpu,cpuacct:/\n", 3),
        ({"cpu/cpu.cfs_quota_us": "-1", "cpu/cpu.cfs_period_us": "100000"}, "4:cpu:/\n", None),
        ({"a/cpu.max": "broken"}, "0::/a\n1:memory:/\n", None),
        ({}, None, None),
    ],
    ids=["v2-parent", "v2-tightest", "v1", "v1-unlimited", "unreadable", "no-membership"],
)  # fmt: skip
def test_usable_cpus_caps_the_affinity_by_the_cgroup_quota(tmp_path, files, membership, quota):
    for name, text in files.items():
        write_cgroup(tmp_path / "cgroup" / os.path.dirname(name), os.path.basename(name), text)
    if membership is not None:
        (tmp_path / "membership").write_text(membership)
    cpus = len(os.sched_getaffinity(0))

    found = direct.usable_cpus(tmp_path / "cgroup", tmp_path / "membership")

    assert found == (cpus if quota is None else min(cpus, quota))


def test_available_memory_on_macos_counts_free_inactive_and_speculative_pages():
    report = (
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        "Pages free:                               64.\n"
        "Pages active:                           9999.\n"
        "Pages inactive:                          128.\n"
        "Pages speculative:                        64.\n"
    )

    assert direct._darwin_available_mib(report) == 4

    with pytest.raises(ValueError, match="page size"):
        direct._darwin_available_mib("Pages free: 1.\n")
