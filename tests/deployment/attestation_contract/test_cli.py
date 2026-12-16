"""Tests for the failures reported by the attestation command line."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from narwhal.deployment.attestation_contract import cli, fleet

FLEET = Path(__file__).parents[2] / "data" / "fleet.json"


@pytest.mark.parametrize(
    "command",
    [
        ["capture"],
        ["serve", "--key-file", "attestation.key"],
        ["verify"],
        ["fetch", "--into", "copy"],
    ],
    ids=["capture", "serve", "verify", "fetch"],
)
def test_a_command_fails_with_status_1_without_a_launch_plan(tmp_path, capsys, command):
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*command, "--run", str(tmp_path / "run")])

    assert excinfo.value.code == 1
    assert "launch.json" in capsys.readouterr().err


def test_capture_refuses_pod_evidence_for_a_host_plan(launch, tmp_path, capsys):
    run = launch()

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["capture", "--run", str(run), "--pod-evidence", str(tmp_path)])

    assert excinfo.value.code == 1
    assert "runs on a host" in capsys.readouterr().err


def test_fetch_fails_once_the_wait_ends_without_evidence(launch, tmp_path, capsys):
    run = launch(attestation_url="http://127.0.0.1:1/v1/attestation")

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["fetch", "--run", str(run), "--into", str(tmp_path / "copy"), "--seconds", "0"])

    assert excinfo.value.code == 1
    assert "http://127.0.0.1:1/v1/pod-evidence" in capsys.readouterr().err


def test_finalize_fleet_refuses_a_linked_fleet_file(tmp_path, capsys):
    (tmp_path / "fleet.json").write_text("{}")
    (tmp_path / "link.json").symlink_to(tmp_path / "fleet.json")

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["finalize-fleet", "--fleet", str(tmp_path / "link.json")])

    assert excinfo.value.code == 1
    assert "regular private file" in capsys.readouterr().err


def test_finalize_fleet_names_the_contract_fields_that_differ(tmp_path, monkeypatch, capsys):
    document = json.loads(FLEET.read_text())
    contract = document.pop("engine_contract")
    (tmp_path / "fleet.json").write_text(json.dumps(document))
    decode = {"engine-3.invalid", "engine-4.invalid", "engine-5.invalid"}

    def sidecar(request):
        changes = {"model_dtype": "float16", "kv_cache_dtype": "fp8"}
        return httpx.Response(
            200, json={"contract": contract | (changes if request.url.host in decode else {})}
        )

    async def identity(*args, **options):
        return None

    client = httpx.Client
    transport = httpx.MockTransport(sidecar)
    monkeypatch.setattr(httpx, "Client", lambda **options: client(transport=transport, **options))
    monkeypatch.setattr(fleet, "fetch_spec_identity", identity)
    monkeypatch.setattr(fleet, "verify_attestation", lambda *args: [])

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["finalize-fleet", "--fleet", str(tmp_path / "fleet.json")])

    assert excinfo.value.code == 1
    assert (
        "model_dtype differs: 'float32' (e0, e1, e2), 'float16' (e3, e4, e5). "
        "kv_cache_dtype differs: 'auto' (e0, e1, e2), 'fp8' (e3, e4, e5)"
    ) in capsys.readouterr().err
