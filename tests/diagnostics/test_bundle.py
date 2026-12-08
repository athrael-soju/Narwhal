"""Tests for diagnostic bundle collection, redaction and the diagnostics collect command."""

from __future__ import annotations

import hashlib
import json
import stat

import httpx
import pytest

from narwhal import command
from narwhal.diagnostics.bundle import SNAPSHOTS, collect

ROUTER = "http://router:8000"
TOKEN = "ab" * 32


def router(answers: dict[str, object] | None = None, seen: list | None = None):
    """Mock router transport that answers each path with a given response and records requests."""
    answers = answers or {}

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        answer = answers.get(request.url.path, httpx.Response(200, json={}))
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.MockTransport(handle)


def rows(manifest: dict, kind: str) -> dict[str, dict]:
    """Manifest rows of one kind, keyed by the last segment of their source."""
    return {
        row["source"].rsplit("/", 1)[-1]: row for row in manifest["sources"] if row["kind"] == kind
    }


def exported(bundle, row: dict) -> str:
    """Text of the bundle file exported for a manifest row."""
    return (bundle / row["file"]).read_text()


@pytest.mark.anyio
async def test_collect_saves_every_snapshot_privately_and_reports_success(tmp_path):
    seen: list[httpx.Request] = []
    out = tmp_path / "bundle"

    manifest = await collect(ROUTER, out, transport=router(seen=seen), token=TOKEN)

    assert manifest["status"] == "success"
    assert manifest["schema"] == "narwhal.diagnostic-bundle"
    assert [request.url.path for request in seen] == [path for _, path in SNAPSHOTS]
    assert all(request.headers["x-narwhal-diagnostic"] == "true" for request in seen)
    assert all(request.headers["authorization"] == f"Bearer {TOKEN}" for request in seen)
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    for row in manifest["sources"]:
        data = (out / row["file"]).read_bytes()
        assert (row["status"], row["http_status"]) == ("ok", 200)
        assert row["sha256"] == hashlib.sha256(data).hexdigest()
        assert stat.S_IMODE((out / row["file"]).stat().st_mode) == 0o600
    assert json.loads((out / "manifest.json").read_text()) == manifest


@pytest.mark.parametrize(
    ("answer", "status", "saved"),
    [
        pytest.param(
            httpx.Response(503, json={"detail": "standby"}), "http_error", True, id="http-error"
        ),
        pytest.param(httpx.ConnectError("refused"), "error", False, id="connect-error"),
        pytest.param(httpx.ReadTimeout("slow"), "timeout", False, id="timeout"),
    ],
)
@pytest.mark.anyio
async def test_a_failed_snapshot_leaves_a_partial_bundle(tmp_path, answer, status, saved):
    manifest = await collect(ROUTER, tmp_path / "b", transport=router({"/ready": answer}))

    row = rows(manifest, "http")["ready"]
    assert manifest["status"] == "partial"
    assert row["status"] == status
    assert ("file" in row) == saved
    assert rows(manifest, "http")["health"]["status"] == "ok"


@pytest.mark.parametrize(
    ("arguments", "identifier"),
    [
        pytest.param({"router": "ftp://router"}, "--router", id="scheme"),
        pytest.param({"router": "http://router:0"}, "--router port", id="port"),
        pytest.param({"router": "http://user:pw@router"}, "--router", id="credentials"),
        pytest.param({"source_timeout": 0.0}, "--source-timeout", id="source-timeout"),
        pytest.param({"timeout": float("nan")}, "--timeout", id="timeout"),
        pytest.param({"max_source_bytes": 0}, "--max-source-bytes", id="byte-limit"),
        pytest.param({"instance": "i", "run": "r"}, "--instance or --run", id="instance-and-run"),
    ],
)
@pytest.mark.anyio
async def test_collect_rejects_invalid_options_before_creating_the_bundle(
    tmp_path, arguments, identifier
):
    arguments = {"router": ROUTER} | arguments
    for name in ("instance", "run"):
        if name in arguments:
            arguments[name] = tmp_path / arguments[name]

    with pytest.raises(ValueError, match=identifier):
        await collect(output=tmp_path / "b", transport=router(), **arguments)

    assert not (tmp_path / "b").exists()


@pytest.fixture
def run_dir(tmp_path):
    """Run directory with selected files, request files and one file outside the selection."""
    run = tmp_path / "run"
    for name in (
        "fleet.json",
        "router.log",
        "deploy.stage.json",
        "journal.jsonl",
        "journal.jsonl.1",
        "notes.txt",
        "engine-0/completion.json",
        "engine-0/engine.stderr",
        "launch/run.json",
        "launch/stages/a/1/out.stdout",
    ):
        (run / name).parent.mkdir(parents=True, exist_ok=True)
        (run / name).write_text("{}" if name.endswith("json") else "line\n")
    return run


@pytest.mark.parametrize(
    ("include", "request_files"),
    [
        pytest.param(False, set(), id="default"),
        pytest.param(
            True, {"journal.jsonl", "journal.jsonl.1", "completion.json"}, id="request-content"
        ),
    ],
)
@pytest.mark.anyio
async def test_a_run_directory_contributes_its_selected_files(
    tmp_path, run_dir, include, request_files
):
    manifest = await collect(
        ROUTER, tmp_path / "b", run=run_dir, include_request_content=include, transport=router()
    )

    selected = {"fleet.json", "router.log", "deploy.stage.json", "engine.stderr", "run.json"}
    assert set(rows(manifest, "artifact")) == selected | {"out.stdout"} | request_files
    assert manifest["status"] == "success"


@pytest.mark.anyio
async def test_a_run_directory_with_its_record_at_the_root_contributes_its_stage_files(tmp_path):
    run = tmp_path / "run"
    for name in (
        "run.json",
        "run.salt",
        "deployment-status.json",
        "stages/preflight/r1/attempt-1/host/preflight-evidence.json",
        "stages/preflight/r1/attempt-1/logs/r1.log",
        "stages/discover/attempt-2/command.log",
        "stages/engine-prepare/engine-1/attempt-1/credential.json",
        "stages/engine-prepare/engine-1/attempt-1/.env.engine-1",
        "live/status/r1.log",
    ):
        (run / name).parent.mkdir(parents=True, exist_ok=True)
        (run / name).write_text("{}" if name.endswith("json") else "line\n")

    manifest = await collect(ROUTER, tmp_path / "b", run=run, transport=router())

    found = rows(manifest, "artifact")
    assert {name for name, row in found.items() if row["status"] == "ok"} == {
        "run.json",
        "deployment-status.json",
        "preflight-evidence.json",
        "r1.log",
        "command.log",
    }
    assert {name for name, row in found.items() if row["status"] == "excluded"} == {
        "credential.json"
    }


@pytest.mark.parametrize(
    "name",
    [
        "fleet-secrets.yaml",
        ".env",
        ".env.prod",
        "site.env",
        "tls.pem",
        "id_rsa",
        "credentials",
        "credential.json",
    ],
)
@pytest.mark.anyio
async def test_a_credential_file_is_excluded_by_policy(tmp_path, name):
    path = tmp_path / name
    path.write_text("TOKEN=zebra\n")

    manifest = await collect(ROUTER, tmp_path / "b", artifacts=(path,), transport=router())

    assert rows(manifest, "artifact")[name]["status"] == "excluded"
    assert manifest["status"] == "partial"
    assert "zebra" not in "".join(p.read_text() for p in (tmp_path / "b").iterdir())


@pytest.mark.parametrize("kind", ["missing", "directory", "symlink"])
@pytest.mark.anyio
async def test_an_artifact_that_is_not_a_regular_file_records_an_error(tmp_path, kind):
    path = tmp_path / "artifact.log"
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        (tmp_path / "target.log").write_text("x")
        path.symlink_to(tmp_path / "target.log")

    manifest = await collect(ROUTER, tmp_path / "b", artifacts=(path,), transport=router())

    row = rows(manifest, "artifact")["artifact.log"]
    assert row["status"] == "error"
    assert "file" not in row


@pytest.mark.anyio
async def test_a_source_over_the_byte_limit_keeps_its_first_bytes(tmp_path):
    path = tmp_path / "big.log"
    path.write_text("a" * 50)
    answer = httpx.Response(200, text="m" * 50)

    manifest = await collect(
        ROUTER,
        tmp_path / "b",
        artifacts=(path,),
        max_source_bytes=20,
        transport=router({"/metrics": answer}),
    )

    artifact, metrics = rows(manifest, "artifact")["big.log"], rows(manifest, "http")["metrics"]
    assert (artifact["status"], metrics["status"]) == ("truncated", "truncated")
    assert "source_sha256" not in artifact
    assert exported(tmp_path / "b", artifact) == "a" * 20
    assert exported(tmp_path / "b", metrics) == "m" * 20


RECORD = json.dumps({"engine_key": "k-123456", "prompt": "hello", "api_key_env": "SITE_KEY"})
JSONL = '{"token": "t-999999", "n": 1}\n{"prompt": "hi", "n": 2}\n'


@pytest.mark.parametrize(
    ("name", "text", "include", "kept", "gone"),
    [
        pytest.param("r.json", RECORD, False, ['"SITE_KEY"'], ["k-123456", "hello"], id="json"),
        pytest.param("r.json", RECORD, True, ['"hello"'], ["k-123456"], id="json-with-content"),
        pytest.param("e.log", JSONL, False, ['"n": 1', '"n": 2'], ["t-999999", "hi"], id="jsonl"),
        pytest.param(
            "e.log", "a\nPGPASSWORD=s3 x\nb\n", False, ["a"], ["s3", "b"], id="credential"
        ),
        pytest.param("e.log", "a\nprompt: hi\nb\n", False, ["a"], ["hi", "b"], id="request-field"),
        pytest.param("e.log", "a\nprompt: hi\n", True, ["prompt: hi"], [], id="text-with-content"),
        pytest.param(
            "e.log", "sent Basic dXNlcjpw\n", False, ["sent Basic"], ["dXNlcjpw"], id="basic"
        ),
    ],
)
@pytest.mark.anyio
async def test_exported_artifacts_lose_credentials_and_request_content_by_default(
    tmp_path, name, text, include, kept, gone
):
    path = tmp_path / name
    path.write_text(text)

    manifest = await collect(
        ROUTER,
        tmp_path / "b",
        artifacts=(path,),
        include_request_content=include,
        transport=router(),
    )

    saved = exported(tmp_path / "b", rows(manifest, "artifact")[name])
    assert all(part in saved for part in kept)
    assert not any(part in saved for part in gone)


@pytest.mark.anyio
async def test_a_secret_named_by_an_env_reference_is_redacted_from_every_source(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SITE_DB", "hunter2-value")
    fleet = tmp_path / "fleet.json"
    fleet.write_text(json.dumps({"database_env": "SITE_DB"}))
    log = tmp_path / "router.log"
    log.write_text("connected with hunter2-value\n")
    answer = httpx.Response(200, json={"seen": "hunter2-value"})

    manifest = await collect(
        ROUTER, tmp_path / "b", fleet=fleet, artifacts=(log,), transport=router({"/ready": answer})
    )

    bundle = "".join(p.read_text() for p in (tmp_path / "b").iterdir())
    assert "hunter2-value" not in bundle
    assert manifest["status"] == "success"


@pytest.fixture
def instance(tmp_path):
    """Local fleet directory with an instance file and a fleet file."""
    directory = tmp_path / "dev"
    directory.mkdir()
    for name in ("instance.json", "fleet.json"):
        (directory / name).write_text("{}")
    return directory


@pytest.mark.anyio
async def test_an_instance_contributes_its_files_and_the_run_its_lifecycle_names(
    tmp_path, instance
):
    run = instance / "run-1"
    run.mkdir()
    (run / "router.log").write_text("line\n")
    (instance / "lifecycle.json").write_text(json.dumps({"run": str(run)}))

    manifest = await collect(ROUTER, tmp_path / "b", instance=instance, transport=router())

    collected = {row["source"] for row in manifest["sources"] if row["kind"] == "artifact"}
    expected = ["instance.json", "lifecycle.json", "fleet.json", "run-1/router.log"]
    assert collected == {str(instance / name) for name in expected}


@pytest.mark.parametrize(
    ("lifecycle", "cause"),
    [
        pytest.param("[]", "JSON object", id="not-an-object"),
        pytest.param('{"run": "/elsewhere"}', "instance directory", id="run-outside"),
        pytest.param("{", "", id="malformed"),
    ],
)
@pytest.mark.anyio
async def test_an_unusable_instance_lifecycle_records_a_selection_error(
    tmp_path, instance, lifecycle, cause
):
    (instance / "lifecycle.json").write_text(lifecycle)

    manifest = await collect(ROUTER, tmp_path / "b", instance=instance, transport=router())

    selection = [row for row in manifest["sources"] if row["kind"] == "selection"]
    assert [row["status"] for row in selection] == ["error"]
    assert cause in selection[0]["error"]
    assert manifest["status"] == "partial"


@pytest.mark.anyio
async def test_every_source_times_out_once_the_overall_budget_is_spent(tmp_path, clock):
    path = tmp_path / "a.log"
    path.write_text("x")
    clock.step = 10.0

    manifest = await collect(
        ROUTER, tmp_path / "b", artifacts=(path,), timeout=15.0, transport=router()
    )

    assert {row["status"] for row in manifest["sources"]} == {"timeout"}
    assert len(manifest["sources"]) == 1 + len(SNAPSHOTS)


def test_the_json_result_reports_a_partial_bundle_as_degraded(tmp_path, clock, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    clock.step = 10.0
    out = tmp_path / "b"

    status = command.main(
        ["diagnostics", "collect", "--router", ROUTER, "--out", str(out), "--format", "json"]
    )

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["operation"]) == (3, "degraded", "diagnostics collect")
    assert result["errors"][0]["code"] == "collection_partial"
    assert result["data"]["collection_status"] == "partial"
    assert result["artifacts"][0]["path"] == str(out / "manifest.json")


@pytest.mark.parametrize(
    ("router_url", "existing", "cause"),
    [
        pytest.param("ftp://router", False, "--router", id="bad-router"),
        pytest.param(ROUTER, True, "File exists", id="existing-out"),
    ],
)
def test_the_command_exits_2_for_bad_arguments_or_an_existing_bundle(
    tmp_path, monkeypatch, capsys, router_url, existing, cause
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    out = tmp_path / "b"
    if existing:
        out.mkdir()

    status = command.main(["diagnostics", "collect", "--router", router_url, "--out", str(out)])

    assert status == 2
    assert cause in capsys.readouterr().err


def test_the_command_exits_2_without_the_control_token(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)

    status = command.main(
        ["diagnostics", "collect", "--router", ROUTER, "--out", str(tmp_path / "b")]
    )

    assert status == 2
    assert "NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err
    assert not (tmp_path / "b").exists()
