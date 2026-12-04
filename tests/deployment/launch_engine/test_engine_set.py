"""Tests for the StatefulSet values of Kubernetes engines and their launcher."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from narwhal.deployment import credential_files
from narwhal.deployment.launch_engine.engine_set import (
    LAUNCHER_DEFINITIONS,
    SCHEMA,
    check,
    statefulset_values,
)

from .conftest import ENGINE_IMAGE, SIDECAR_IMAGE, with_settings


@pytest.fixture
def engine_run(prepared_kubernetes, kubernetes_record, kubernetes_env):
    """Function that prepares the Kubernetes launch directory of one engine."""

    def prepare_engine(n, *, record_settings=None, env_settings=None):
        env = {
            **kubernetes_env,
            f"NARWHAL_NODE_{n}_URL": f"http://engine-{n}.engines.serving.svc:8000",
            f"NARWHAL_NODE_{n}_ATTESTATION_URL": (
                f"http://engine-{n}.engines.serving.svc:8010/v1/attestation"
            ),
        }
        return prepared_kubernetes(
            name=f"engine-{n}",
            base=with_settings(kubernetes_record, {"role": f"engine-{n}"}),
            env=env,
            record_settings=record_settings,
            env_settings=env_settings,
        )

    return prepare_engine


def test_statefulset_values_run_every_engine_from_one_pod_template(engine_run):
    runs = [engine_run(2), engine_run(1)]

    values = statefulset_values(runs)

    assert (values["schema"], values["count"], values["image"]) == (SCHEMA, 2, ENGINE_IMAGE)
    assert (values["serviceName"], values["namespace"]) == ("engines", "serving")
    assert values["sidecars"] == [
        "engine-1.engines.serving.svc:8010",
        "engine-2.engines.serving.svc:8010",
    ]
    assert (values["gpuResource"], values["gpus"], values["rdmaResource"]) == (
        "nvidia.com/gpu",
        1,
        "rdma.test/hca",
    )
    assert values["modelVolume"] == {"nfs": {"server": "nfs", "path": "/m"}}
    names = [item["metadata"]["name"] for item in values["configMaps"]]
    assert sum(name.startswith("narwhal-spec-engine-") for name in names) == 2
    template = values["podTemplate"]
    engine = next(c for c in template["containers"] if c["name"] == "engine")
    assert engine["image"] is None
    assert engine["command"][-1] == "engine"
    spec = next(v for v in template["volumes"] if v["name"] == "narwhal-spec")
    paths = [item["path"] for s in spec["projected"]["sources"] for item in s["configMap"]["items"]]
    assert "engine-1/engine.json" in paths
    assert "engine-2/runtime-check.json" in paths


def test_the_launcher_starts_the_role_command_from_its_pinned_spec_file(engine_run, tmp_path):
    values = statefulset_values([engine_run(1)])
    engine = next(c for c in values["podTemplate"]["containers"] if c["name"] == "engine")
    pins = json.loads(engine["command"][-2].replace("$$", "$"))
    spec_map = next(
        m for m in values["configMaps"] if m["metadata"]["name"].startswith("narwhal-spec")
    )
    (tmp_path / "engine.json").write_text(spec_map["data"]["engine.json"])
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)
    started = []

    namespace["launch"](
        str(tmp_path),
        pins,
        "engine",
        {"NARWHAL_ROLE": "engine-1", "NARWHAL_POD_IP": "10.1.0.5"},
        lambda program, argv, environ: started.append((argv, environ)),
    )

    [(argv, environ)] = started
    assert argv[:7] == ["python3", "-I", "-B", "-c", argv[4], argv[5], "serve"]
    assert environ["NIXL_HOST_IP"] == "10.1.0.5"
    assert "NARWHAL_ROLE" not in environ


def test_a_keyed_engine_loads_its_key_file_into_the_engine_environment(engine_run, tmp_path):
    run = engine_run(1, env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"})
    values = statefulset_values([run])
    engine = next(c for c in values["podTemplate"]["containers"] if c["name"] == "engine")
    spec_map = next(
        m for m in values["configMaps"] if m["metadata"]["name"].startswith("narwhal-spec")
    )
    (tmp_path / "engine.json").write_text(spec_map["data"]["engine.json"])
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)
    started = []
    namespace["launch"](
        str(tmp_path),
        json.loads(engine["command"][-2].replace("$$", "$")),
        "engine",
        {"NARWHAL_ROLE": "engine-1"},
        lambda program, argv, environ: started.append(argv),
    )
    [argv] = started
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "VLLM_API_KEY").write_text("engine-key-value")

    prefix = list(credential_files.prefix(["VLLM_API_KEY"]))
    assert argv[: len(prefix)] == prefix
    assert argv[len(prefix) : len(prefix) + 4] == [
        "python3",
        "-I",
        "-B",
        "-c",
    ]
    loaded = subprocess.run(
        [
            *argv[:3],
            str(keys),
            argv[4],
            sys.executable,
            "-c",
            "import os; print(os.environ['VLLM_API_KEY'])",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert loaded.stdout == "engine-key-value\n"
    (keys / "VLLM_API_KEY").write_text("")
    empty = subprocess.run(
        [*argv[:3], str(keys), argv[4], sys.executable, "-c", "print('started')"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (empty.returncode, empty.stdout) == (1, "")
    assert credential_files.mount("engine-credentials") in engine["volumeMounts"]
    assert all("valueFrom" not in item or "fieldRef" in item["valueFrom"] for item in engine["env"])


def test_the_launcher_refuses_a_spec_file_that_differs_from_its_pin(engine_run, tmp_path):
    (tmp_path / "engine.json").write_text("{}")
    namespace: dict = {}
    exec(LAUNCHER_DEFINITIONS, namespace)

    with pytest.raises(SystemExit, match="engine-1"):
        namespace["launch"](
            str(tmp_path), {}, "engine", {"NARWHAL_ROLE": "engine-1"}, lambda *a: None
        )


@pytest.mark.parametrize(
    ("second", "cause"),
    [
        ({"env_settings": {"NARWHAL_ENGINE_IMAGE": "other/vllm@sha256:" + "d" * 64}}, "image"),
        ({"record_settings": {"gpu_ids": ["0", "1"]}}, "resource limits"),
        ({"env_settings": {"NARWHAL_KUBERNETES_RUNTIME_CLASS": "gpu"}}, "beyond its role"),
    ],
    ids=["image", "gpus", "runtime-class"],
)
def test_statefulset_values_refuse_engines_whose_pods_differ(engine_run, second, cause):
    runs = [engine_run(1), engine_run(2, **second)]

    with pytest.raises(ValueError, match=cause):
        statefulset_values(runs)


def test_statefulset_values_refuse_roles_that_skip_a_pod_name(engine_run):
    with pytest.raises(ValueError, match="engine-2"):
        statefulset_values([engine_run(2)])


def test_statefulset_values_refuse_an_empty_fleet():
    with pytest.raises(ValueError, match="at least one engine"):
        statefulset_values([])


def test_statefulset_values_refuse_a_container_plan(prepared):
    run = prepared()
    (run / "kubernetes.json").write_text("{}")

    with pytest.raises(ValueError, match="no Kubernetes launch plan"):
        statefulset_values([run])


def test_statefulset_values_refuse_manifests_of_another_plan(engine_run):
    run = engine_run(1)
    document = json.loads((run / "kubernetes.json").read_text())
    (run / "kubernetes.json").write_text(json.dumps({**document, "plan_sha256": "0" * 64}))

    with pytest.raises(ValueError, match=r"another launch\.json"):
        statefulset_values([run])


@pytest.mark.parametrize(
    ("url", "cause"),
    [
        ("http://10.0.0.11:8000", "headless Service"),
        ("http://engine-2.engines.other.svc:8000", "more than one headless Service"),
    ],
)
def test_statefulset_values_refuse_engine_urls_outside_one_headless_service(engine_run, url, cause):
    runs = [engine_run(1), engine_run(2, env_settings={"NARWHAL_NODE_2_URL": url})]

    with pytest.raises(ValueError, match=cause):
        statefulset_values(runs)


SECRET = {"name": "engine-key", "key": "token"}


def test_check_accepts_values_for_the_fleet_namespace_image_and_secret(engine_run):
    values = statefulset_values(
        [engine_run(1, env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"})]
    )

    check(values, namespace="serving", narwhal_image=SIDECAR_IMAGE, api_key_secret=SECRET)


@pytest.mark.parametrize(
    ("namespace", "image", "secret", "cause"),
    [
        ("default", SIDECAR_IMAGE, SECRET, "namespace serving"),
        ("serving", "registry.test/narwhal@sha256:" + "e" * 64, SECRET, "Narwhal image"),
        ("serving", SIDECAR_IMAGE, None, "Secret engine-key key token"),
        ("serving", SIDECAR_IMAGE, {"name": "engine-key", "key": "other"}, "key token"),
    ],
    ids=["namespace", "sidecar-image", "no-secret", "other-key"],
)
def test_check_refuses_values_for_another_fleet(engine_run, namespace, image, secret, cause):
    values = statefulset_values(
        [engine_run(1, env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"})]
    )

    with pytest.raises(ValueError, match=cause):
        check(values, namespace=namespace, narwhal_image=image, api_key_secret=secret)
