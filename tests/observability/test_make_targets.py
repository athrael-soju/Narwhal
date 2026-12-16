"""Tests for the target contract and the discovery target files."""

from __future__ import annotations

import json
import sys

import pytest

from narwhal.observability.stack.make_targets import (
    FLEET_ENV,
    TARGETS_URL_ENV,
    EngineGpu,
    alertmanager_origin,
    engine_gpus,
    load_contract,
    main,
    metrics_authority,
    write_contract,
    write_targets,
)

A = "http://10.0.0.1:8000"
B = "http://10.0.0.2:8000"
LB = "http://10.0.0.9:8080"
GPU_A = "GPU-00000000-0000-0000-0000-00000000000a"
GPU_B = "GPU-00000000-0000-0000-0000-00000000000b"


@pytest.mark.parametrize(
    ("url", "cause"),
    [
        ("https://10.0.0.1:8000", "requires http"),
        ("http://10.0.0.1", "explicit host and port"),
        ("http://u:p@10.0.0.1:8000", "credentials"),
        ("http://10.0.0.1:8000/metrics", "HTTP origin"),
        ("http://10.0.0.1:8000?q=1", "HTTP origin"),
        ("http://10.0.0.1:99999", "invalid metrics URL"),
    ],
    ids=["https", "no-port", "credentials", "path", "query", "port-out-of-range"],
)
def test_metrics_authority_rejects_a_url_that_is_not_an_http_origin(url, cause):
    with pytest.raises(ValueError, match=cause):
        metrics_authority(url)


def test_a_single_router_serves_its_own_engine_targets():
    contract = load_contract([A])

    assert contract.routers == ("10.0.0.1:8000",)
    assert contract.engine_targets_url == "http://10.0.0.1:8000/narwhal/targets"
    assert (contract.fleet, contract.sidecars, contract.witness) == ("default", (), None)


def test_a_router_pair_reads_its_engine_targets_through_the_load_balancer():
    contract = load_contract([f"{A},{B}"], LB, sidecars=[f"{A},{B}"], witness=LB, fleet="f.1")

    assert contract.routers == ("10.0.0.1:8000", "10.0.0.2:8000")
    assert contract.targets == "10.0.0.9:8080"
    assert contract.sidecars == contract.routers
    assert (contract.fleet, contract.witness) == ("f.1", "10.0.0.9:8080")


@pytest.mark.parametrize(
    ("urls", "targets_url", "cause"),
    [
        ([], None, "at least one router"),
        ([A, A], LB, "repeat a router"),
        ([A, B], None, f"requires --targets-url or {TARGETS_URL_ENV}"),
        ([A, B], A, "names router 10.0.0.1:8000"),
    ],
    ids=["no-router", "repeated-router", "pair-without-targets", "targets-is-a-router"],
)
def test_load_contract_rejects_an_unusable_router_set(urls, targets_url, cause):
    with pytest.raises(ValueError, match=cause):
        load_contract(urls, targets_url)


@pytest.mark.parametrize("fleet", ["Upper", "-lead", "a" * 64, "sp ace"])
def test_load_contract_rejects_a_fleet_name_prometheus_and_compose_cannot_carry(fleet):
    with pytest.raises(ValueError, match=FLEET_ENV):
        load_contract([A], fleet=fleet)


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("http://am:9093", ("http", "am:9093", "/")),
        ("https://am:443/alertmanager/", ("https", "am:443", "/alertmanager")),
    ],
)
def test_alertmanager_origin_splits_scheme_authority_and_path(url, origin):
    assert alertmanager_origin(url) == origin
    assert load_contract([A], alertmanager=url).alertmanager == origin


@pytest.mark.parametrize(
    "url",
    ["ftp://am:9093", "http://am", "http://u:p@am:9093", "http://am:9093?x=1", "http://am:x"],
    ids=["scheme", "no-port", "credentials", "query", "bad-port"],
)
def test_alertmanager_origin_rejects_an_unusable_url(url):
    with pytest.raises(ValueError, match="NARWHAL_ALERTMANAGER_URL"):
        alertmanager_origin(url)


def read(path):
    """JSON content of a file."""
    return json.loads(path.read_text())


def test_write_targets_writes_readable_router_sidecar_witness_and_gpu_files(tmp_path):
    out = tmp_path / "targets"

    write_targets([A, B], LB, out)

    assert read(out / "router.json") == [{"targets": ["10.0.0.1:8000", "10.0.0.2:8000"]}]
    assert read(out / "sidecars.json") == []
    assert read(out / "witness.json") == []
    assert read(out / "gpus.json") == []
    assert {path.stat().st_mode & 0o777 for path in out.iterdir()} == {0o644}
    assert out.stat().st_mode & 0o777 == 0o755


def test_engine_gpus_name_each_gpu_with_its_engine_and_exporter():
    gpus = engine_gpus([f"n1={GPU_A}@http://10.0.0.5:9400,n2={GPU_B}@http://10.0.0.5:9400"])

    assert gpus == (
        EngineGpu("n1", GPU_A, "10.0.0.5:9400"),
        EngineGpu("n2", GPU_B, "10.0.0.5:9400"),
    )


@pytest.mark.parametrize(
    ("entry", "cause"),
    [
        (f"{GPU_A}@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        (f"={GPU_A}@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        ("n1=GPU-8f1c@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        (f"n1=GPU-{GPU_A[4:].upper()}@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        (f"n1={GPU_A[4:]}@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        (f"n1={GPU_A}/1/0@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        ("n1=0@http://10.0.0.5:9400", "IID=UUID@ORIGIN"),
        (f"n1={GPU_A}", "IID=UUID@ORIGIN"),
        (f"n1={GPU_A}@http://10.0.0.5:9400/metrics", "HTTP origin"),
        (
            f"n1={GPU_A}@http://10.0.0.5:9400,n2={GPU_A}@http://10.0.0.6:9400",
            f"GPUs {GPU_A} appear more than once",
        ),
    ],
    ids=[
        "no-engine",
        "empty-engine",
        "short-uuid",
        "capitals",
        "no-prefix",
        "uuid-suffix",
        "index",
        "no-exporter",
        "path",
        "repeated",
    ],
)
def test_engine_gpus_reject_an_unusable_entry(entry, cause):
    with pytest.raises(ValueError, match=cause):
        engine_gpus([entry])


def test_write_contract_labels_each_gpu_target_with_its_engine_and_uuid(tmp_path):
    contract = load_contract([A], gpus=[f"n1={GPU_A}@http://10.0.0.5:9400"])

    write_contract(contract, tmp_path)

    assert read(tmp_path / "gpus.json") == [
        {"targets": ["10.0.0.5:9400"], "labels": {"iid": "n1", "engine_gpu": GPU_A}}
    ]


def test_main_writes_the_targets_and_names_the_routers(tmp_path, monkeypatch, capsys):
    argv = ["make_targets", "--router-url", A, "--router-url", B, "--targets-url", LB]
    monkeypatch.setattr(sys, "argv", [*argv, "--output-dir", str(tmp_path)])

    assert main() == 0
    assert "10.0.0.1:8000, 10.0.0.2:8000" in capsys.readouterr().out
    assert read(tmp_path / "router.json")[0]["targets"][1] == "10.0.0.2:8000"


def test_main_exits_with_status_2_for_an_invalid_router_set(tmp_path, monkeypatch, capsys):
    argv = ["make_targets", "--router-url", f"{A},{B}", "--output-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as excinfo:
        main()

    assert excinfo.value.code == 2
    assert TARGETS_URL_ENV in capsys.readouterr().err
