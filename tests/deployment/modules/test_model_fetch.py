"""Tests for checkpoint sources, signed requests and fetches."""

from __future__ import annotations

import datetime
import hashlib
import http.client
import json
import threading
from pathlib import Path

import pytest

from narwhal.deployment import model_fetch
from narwhal.deployment.model_fetch import FetchError, Source

from .conftest import FILES, Answer

REVISION = "a" * 40
HUB = "https://huggingface.co"
BUCKET = "https://models-1.s3.us-east-1.amazonaws.com"
S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"
HUB_SOURCE = Source(model_fetch.HUB, "org/model", REVISION)
S3_SOURCE = Source(model_fetch.OBJECT, "models-1/team/m")


def blob_id(data: bytes) -> str:
    """Git blob ID of data."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def serve_hub(web, files=FILES, *, sha256=None) -> None:
    """Serve a Hub revision and its files from the fake web."""
    siblings = []
    for name, data in files.items():
        if name == "weights/model.bin":
            digest = sha256 or hashlib.sha256(data).hexdigest()
            siblings.append({"rfilename": name, "lfs": {"size": len(data), "sha256": digest}})
        else:
            siblings.append({"rfilename": name, "size": len(data), "blobId": blob_id(data)})
        web.add(f"{HUB}/org/model/resolve/{REVISION}/{name}", data)
    web.add(
        f"{HUB}/api/models/org/model/revision/{REVISION}",
        {"sha": REVISION, "siblings": siblings},
    )


def listing(keys: dict[str, bytes], *, etags: bool = True, token: str = "") -> bytes:
    """S3 bucket listing page of the given keys."""
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{len(data)}</Size>"
        + (
            f"<ETag>&quot;{hashlib.md5(data, usedforsecurity=False).hexdigest()}&quot;</ETag>"
            if etags
            else ""
        )
        + "</Contents>"
        for key, data in keys.items()
    )
    more = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>"
    return (
        f'<ListBucketResult xmlns="{S3_NS}">{contents}'
        f"{more if token else '<IsTruncated>false</IsTruncated>'}</ListBucketResult>"
    ).encode()


def serve_bucket(web, *, etags: bool = True) -> None:
    """Serve a bucket listing in two pages and its objects from the fake web."""
    keys = {f"team/m/{name}": data for name, data in FILES.items()}
    first, second = dict(list(keys.items())[:1]), dict(list(keys.items())[1:])

    def page(url, headers):
        later = "continuation-token=next" in url
        return Answer(
            body=listing(second if later else first, etags=etags, token="" if later else "next")
        )

    web.add(f"{BUCKET}/", page)
    for key, data in keys.items():
        web.add(f"{BUCKET}/{key}", data)


GOOD = [
    pytest.param(
        {"NARWHAL_MODEL_SOURCE": "hf://org/model", "NARWHAL_MODEL_SOURCE_REVISION": REVISION},
        HUB_SOURCE,
        id="hub",
    ),
    pytest.param(
        {
            "NARWHAL_MODEL_SOURCE": "s3://models-1/team/m",
            "NARWHAL_MODEL_SOURCE_REGION": "eu-west-1",
            "NARWHAL_MODEL_SOURCE_ENDPOINT": "http://127.0.0.1:9000/",
            "NARWHAL_MODEL_SOURCE_TOKEN_ENV": "S3_TOKEN",
            "S3_TOKEN": "key:secret",
        },
        Source("object", "models-1/team/m", None, "http://127.0.0.1:9000", "eu-west-1", "S3_TOKEN"),
        id="object",
    ),
    pytest.param(
        {"NARWHAL_MODEL_SOURCE": "host:/models/m"}, Source("host", "/models/m"), id="host"
    ),
    pytest.param(
        {"NARWHAL_MODEL_SOURCE": "file:///models/m"}, Source("path", "/models/m"), id="path"
    ),
    pytest.param({}, None, id="off"),
]


@pytest.mark.parametrize(("env", "expected"), GOOD)
def test_source_reads_the_source_the_environment_names(env, expected):
    assert model_fetch.source(env) == expected
    assert model_fetch.enabled(env) is (expected is not None)


HF = {"NARWHAL_MODEL_SOURCE": "hf://org/model", "NARWHAL_MODEL_SOURCE_REVISION": REVISION}
S3 = {"NARWHAL_MODEL_SOURCE": "s3://models-1/m"}
PATH = {"NARWHAL_MODEL_SOURCE": "/models/m"}


@pytest.mark.parametrize(
    ("env", "named"),
    [
        pytest.param(
            {"NARWHAL_MODEL_SOURCE_REVISION": REVISION},
            "NARWHAL_MODEL_SOURCE_REVISION",
            id="no-source",
        ),
        pytest.param({**HF, "NARWHAL_MODEL_SOURCE_REVISION": "main"}, "40-character", id="branch"),
        pytest.param({**HF, "NARWHAL_MODEL_SOURCE": "hf://-x"}, "no repository", id="repository"),
        pytest.param({"NARWHAL_MODEL_SOURCE": "s3://A"}, "no bucket", id="bucket"),
        pytest.param({"NARWHAL_MODEL_SOURCE": "s3://models-1/../x"}, "plain path", id="prefix"),
        pytest.param({"NARWHAL_MODEL_SOURCE": "host:m"}, "absolute path", id="host-relative"),
        pytest.param({"NARWHAL_MODEL_SOURCE": "models/m"}, "hf://<repo>", id="relative"),
        pytest.param(
            {**PATH, "NARWHAL_MODEL_SOURCE_REVISION": REVISION}, "REVISION", id="path-revision"
        ),
        pytest.param(
            {**PATH, "NARWHAL_MODEL_SOURCE_ENDPOINT": HUB}, "ENDPOINT", id="path-endpoint"
        ),
        pytest.param({**HF, "NARWHAL_MODEL_SOURCE_REGION": "eu-west-1"}, "REGION", id="hub-region"),
        pytest.param({**S3, "NARWHAL_MODEL_SOURCE_REGION": "EU WEST"}, "REGION", id="region"),
        pytest.param(
            {**S3, "NARWHAL_MODEL_SOURCE_ENDPOINT": "http://store.example"}, "https", id="http"
        ),
        pytest.param(
            {**S3, "NARWHAL_MODEL_SOURCE_ENDPOINT": "ftp://store"}, "ENDPOINT", id="scheme"
        ),
        pytest.param(
            {**HF, "NARWHAL_MODEL_SOURCE_TOKEN_ENV": "NARWHAL_T"}, "TOKEN_ENV", id="token-name"
        ),
        pytest.param(
            {**HF, "NARWHAL_MODEL_SOURCE_TOKEN_ENV": "HF_TOKEN"}, "HF_TOKEN", id="token-unset"
        ),
        pytest.param(
            {**S3, "NARWHAL_MODEL_SOURCE_TOKEN_ENV": "S3_TOKEN", "S3_TOKEN": "secret"},
            "S3_TOKEN",
            id="token-shape",
        ),
    ],
)
def test_source_rejects_an_environment_that_names_no_usable_source(env, named):
    with pytest.raises(ValueError, match=named):
        model_fetch.source(env)


def test_the_cache_key_follows_the_tree_inputs_and_ignores_the_token():
    keyed = Source("hub", "org/model", REVISION, token_env="HF_TOKEN")

    assert keyed.key() == HUB_SOURCE.key()
    assert Source("hub", "org/model", "b" * 40).key() != HUB_SOURCE.key()


def test_redact_hides_a_storage_token_and_each_of_its_parts():
    text = model_fetch.redact(
        "sent AKIDX and s3cr3tvalue as AKIDX:s3cr3tvalue", "AKIDX:s3cr3tvalue"
    )

    assert "AKIDX" not in text
    assert "s3cr3tvalue" not in text


@pytest.mark.parametrize(
    ("path", "headers", "signed", "signature"),
    [
        (
            "/test.txt",
            {"Range": "bytes=0-9"},
            ("range",),
            "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        ),
        (
            "/?max-keys=2&prefix=J",
            {},
            (),
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        ),
        ("/?lifecycle", {}, (), "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
    ],
    ids=["get-object", "list-objects", "bucket-lifecycle"],
)
def test_sigv4_gives_the_signature_aws_documents(path, headers, signed, signature):
    added = model_fetch.sigv4(
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        host="examplebucket.s3.amazonaws.com",
        path=path,
        headers=headers,
        signed=signed,
        now=datetime.datetime(2013, 5, 24, tzinfo=datetime.UTC),
    )

    assert added["Authorization"].endswith(f"Signature={signature}")


def test_sigv4_signs_a_session_token():
    added = model_fetch.sigv4(
        access_key="a",
        secret_key="b",
        region="r",
        host="h",
        path="/",
        headers={},
        now=datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
        session_token="session",
    )

    assert added["x-amz-security-token"] == "session"
    assert "x-amz-security-token" in added["Authorization"]


def test_fetch_returns_a_path_source_after_checking_its_digest(make_tree, tree_digest, tmp_path):
    root = make_tree()

    found, manifest = model_fetch.fetch(Source("path", str(root)), None, tmp_path, tree_digest())

    assert (found, manifest["model_tree_sha256"]) == (root, tree_digest())
    assert model_fetch.cached(Source("path", str(root)), tmp_path, None) == root
    with pytest.raises(FetchError, match="NARWHAL_MODEL_TREE_SHA256"):
        model_fetch.fetch(Source("path", str(root)), None, tmp_path, "0" * 64)


def test_fetch_refuses_a_source_on_the_hosts(tmp_path):
    source = Source("host", "/models/m")

    with pytest.raises(FetchError, match="host:/models/m"):
        model_fetch.fetch(source, None, tmp_path, None)
    assert model_fetch.cached(source, tmp_path, None) is None


def test_fetch_downloads_a_hub_revision_and_then_answers_from_the_cache(web, tree_digest, tmp_path):
    serve_hub(web)
    lines: list[str] = []

    tree, manifest = model_fetch.fetch(
        HUB_SOURCE, "hf_tok", tmp_path, tree_digest(), announce=lines.append
    )
    served = len(web.requests)
    again, _ = model_fetch.fetch(
        HUB_SOURCE, "hf_tok", tmp_path, tree_digest(), announce=lines.append
    )

    assert manifest["model_tree_sha256"] == tree_digest()
    assert (tree / "weights/model.bin").read_bytes() == FILES["weights/model.bin"]
    assert (again, len(web.requests)) == (tree, served)
    assert "cache holds" in lines[-1]
    assert model_fetch.cached(HUB_SOURCE, tmp_path, tree_digest()) == tree
    assert all(headers["Authorization"] == "Bearer hf_tok" for _, headers in web.requests)


def test_fetch_sends_the_token_to_the_hub_and_drops_it_on_a_redirect_elsewhere(
    web, tree_digest, tmp_path
):
    serve_hub(web)
    weights = f"{HUB}/org/model/resolve/{REVISION}/weights/model.bin"
    web.add(weights, Answer(302, headers={"Location": "https://cdn.example/blob/1"}))
    web.add("https://cdn.example/blob/1", FILES["weights/model.bin"])

    model_fetch.fetch(HUB_SOURCE, "hf_tok", tmp_path, tree_digest())

    sent = {url: headers.get("Authorization") for url, headers in web.requests}
    assert sent[weights] == "Bearer hf_tok"
    assert sent["https://cdn.example/blob/1"] is None


@pytest.mark.parametrize(
    ("location", "cause"),
    [
        ("http://cdn.example/blob", "plain http"),
        ("ftp://cdn.example/blob", "ftp URL"),
        (None, "location"),
    ],
    ids=["plain-http", "other-scheme", "no-location"],
)
def test_fetch_refuses_a_redirect_it_cannot_follow_safely(web, tmp_path, location, cause):
    serve_hub(web)
    headers = {"Location": location} if location else {}
    web.add(f"{HUB}/org/model/resolve/{REVISION}/config.json", Answer(301, headers=headers))

    with pytest.raises(FetchError, match=cause):
        model_fetch.fetch(HUB_SOURCE, None, tmp_path, None)


def test_fetch_stops_following_a_redirect_loop(web, tmp_path):
    serve_hub(web)
    url = f"{HUB}/org/model/resolve/{REVISION}/config.json"
    web.add(url, Answer(307, headers={"Location": url}))

    with pytest.raises(FetchError, match="redirected more than"):
        model_fetch.fetch(HUB_SOURCE, None, tmp_path, None)


def test_fetch_refuses_a_download_whose_bytes_differ_from_the_listing(web, tmp_path):
    serve_hub(web, sha256="0" * 64)

    with pytest.raises(FetchError, match=r"weights/model\.bin.*differs from the listed one"):
        model_fetch.fetch(HUB_SOURCE, None, tmp_path, None)


def test_fetch_resumes_a_download_an_earlier_fetch_left_short(web, tree_digest, tmp_path):
    serve_hub(web)
    url = f"{HUB}/org/model/resolve/{REVISION}/weights/model.bin"
    data = FILES["weights/model.bin"]
    web.add(url, data[:10])
    with pytest.raises(FetchError, match="sent 10 of 64 bytes"):
        model_fetch.fetch(HUB_SOURCE, None, tmp_path, tree_digest())
    web.add(url, Answer(206, data[10:], {"Content-Range": "bytes 10-63/64"}))

    tree, _ = model_fetch.fetch(HUB_SOURCE, None, tmp_path, tree_digest())

    assert (tree / "weights/model.bin").read_bytes() == data
    assert web.requests[-1][1]["Range"] == "bytes=10-"


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        pytest.param(Answer(404), "answered 404", id="missing"),
        pytest.param(Answer(body=b"<html>"), "no JSON", id="not-json"),
        pytest.param({"sha": "b" * 40, "siblings": []}, "has no commit", id="other-commit"),
        pytest.param({"sha": REVISION, "siblings": []}, "holds no files", id="empty"),
        pytest.param(
            {"sha": REVISION, "siblings": [{"rfilename": "a"}]}, "no size for a", id="size"
        ),
        pytest.param(
            {"sha": REVISION, "siblings": [{"rfilename": "a", "lfs": {"size": 1, "sha256": "x"}}]},
            "bad SHA-256 for a",
            id="lfs-digest",
        ),
        pytest.param(
            {"sha": REVISION, "siblings": [{"rfilename": "a", "size": 1}] * 2},
            "lists a file twice",
            id="twice",
        ),
    ],
)
def test_fetch_refuses_a_hub_listing_it_cannot_use(web, tmp_path, answer, cause):
    web.add(f"{HUB}/api/models/org/model/revision/{REVISION}", answer)

    with pytest.raises(FetchError, match=cause):
        model_fetch.fetch(HUB_SOURCE, None, tmp_path, None)


def test_fetch_downloads_every_page_of_a_bucket_listing_with_signed_requests(
    web, tree_digest, tmp_path
):
    serve_bucket(web)

    tree, manifest = model_fetch.fetch(S3_SOURCE, "AKIDX:s3cr3t", tmp_path, tree_digest())

    assert manifest["file_count"] == len(FILES)
    assert (tree / "config.json").read_bytes() == FILES["config.json"]
    for _, headers in web.requests:
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDX/")
        assert "s3cr3t" not in json.dumps(headers)


@pytest.mark.parametrize(
    ("endpoint", "host"),
    [
        ("https://s3.example:443", "s3.example"),
        ("http://127.0.0.1:80", "127.0.0.1"),
        ("https://s3.example:9000", "s3.example:9000"),
    ],
)
def test_a_request_signs_the_host_that_it_sends(monkeypatch, endpoint, host):
    signed, sent = [], []

    def send(connection, data):
        sent.append(data)
        raise OSError("sent")

    def sign(host, path, headers):
        signed.append(host)
        return {}

    monkeypatch.setattr(http.client.HTTPConnection, "send", send)

    with pytest.raises(FetchError, match="sent"):
        model_fetch._Client(sign, threading.Event()).json(f"{endpoint}/models")

    assert signed == [host]
    assert f"\r\nHost: {host}\r\n".encode() in sent[0]


def test_a_redirect_to_the_same_host_without_its_default_port_is_signed(web):
    web.add("https://s3.example:443/a", Answer(307, headers={"Location": "https://s3.example/b"}))
    web.add("https://s3.example/b", b"{}")

    client = model_fetch._Client(lambda *_: {"Authorization": "signed"}, threading.Event())
    client.json("https://s3.example:443/a")

    assert [headers.get("Authorization") for _, headers in web.requests] == ["signed", "signed"]


def test_fetch_downloads_unvouched_objects_again_when_the_digest_differs(web, tmp_path):
    serve_bucket(web, etags=False)
    lines: list[str] = []

    with pytest.raises(FetchError, match="NARWHAL_MODEL_TREE_SHA256"):
        model_fetch.fetch(S3_SOURCE, None, tmp_path, "0" * 64, announce=lines.append)

    assert any(f"fetching {len(FILES)} files again" in line for line in lines)


@pytest.mark.parametrize(
    ("body", "cause"),
    [
        pytest.param(b"not xml", "no XML", id="not-xml"),
        pytest.param(
            listing({"team/m/a": b"x"}).replace(b"<Size>1", b"<Size>x"), "no size", id="size"
        ),
        pytest.param(listing({"team/m/a": b"x"}).replace(b"&quot;", b"'"), "bad ETag", id="etag"),
        pytest.param(
            listing({"team/m/a": b"x"}).replace(b"false", b"true"), "no next page", id="no-token"
        ),
    ],
)
def test_fetch_refuses_a_bucket_listing_it_cannot_use(web, tmp_path, body, cause):
    web.add(f"{BUCKET}/", body)

    with pytest.raises(FetchError, match=cause):
        model_fetch.fetch(S3_SOURCE, None, tmp_path, None)


def test_hub_head_returns_the_commit_main_names(web):
    web.add(f"{HUB}/api/models/org/model/revision/main", {"sha": REVISION})

    assert model_fetch.hub_head("org/model", "hf_tok") == REVISION


def test_hub_head_refuses_an_answer_without_a_commit(web):
    web.add(f"{HUB}/api/models/org/model/revision/main", {"sha": "main"})

    with pytest.raises(FetchError, match="no commit for main"):
        model_fetch.hub_head("org/model", None)


def write_spec(tmp_path: Path, expected: str) -> Path:
    """Write the request of a volume stage for the Hub source."""
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps({"tree_sha256": expected, "source": model_fetch.source_fields(HUB_SOURCE)})
    )
    return spec


def test_main_makes_a_tree_of_an_earlier_release_readable(web, tree_digest, tmp_path):
    serve_hub(web)
    root, out = tmp_path / "volume", tmp_path / "result.json"
    spec = write_spec(tmp_path, tree_digest())
    argv = ["volume", "--spec", str(spec), "--root", str(root), "--out", str(out)]
    assert model_fetch.main(argv) == 0
    (root / "config.json").chmod(0o600)

    assert model_fetch.main(argv) == 0

    assert (root / "config.json").stat().st_mode & 0o777 == 0o644
    status = model_fetch.checkpoint.checkpoint_status(root)
    assert json.loads(out.read_text())["status_sha256"] == status
    assert json.loads(out.read_text())["action"] == "kept"


def test_main_stages_the_tree_in_the_volume_and_keeps_it_on_the_next_run(
    web, tree_digest, tmp_path, capsys, monkeypatch
):
    serve_hub(web)
    spec, root, out = (
        write_spec(tmp_path, tree_digest()),
        tmp_path / "volume",
        tmp_path / "out/result.json",
    )
    argv = ["volume", "--spec", str(spec), "--root", str(root), "--out", str(out)]

    assert model_fetch.main(argv) == 0
    staged = json.loads(out.read_text())
    modes = {
        path.stat().st_mode & 0o777 for path in (root / "config.json", root / "weights/model.bin")
    }
    monkeypatch.setattr(model_fetch.checkpoint, "inspect_checkpoint", None)
    assert model_fetch.main(argv) == 0

    assert staged["action"] == "staged"
    assert modes == {0o644}
    assert json.loads(out.read_text()) == {**staged, "action": "kept"}
    assert (root / "weights/model.bin").read_bytes() == FILES["weights/model.bin"]
    assert "kept" in capsys.readouterr().out


def test_main_fails_with_a_model_cause_and_no_token(web, tmp_path, monkeypatch, capsys):
    web.add(f"{HUB}/api/models/org/model/revision/{REVISION}", Answer(401))
    monkeypatch.setenv(model_fetch.JOB_TOKEN, "hf_secret_token")
    spec = write_spec(tmp_path, "0" * 64)

    status = model_fetch.main(
        ["volume", "--spec", str(spec), "--root", str(tmp_path / "v"), "--out", str(tmp_path / "o")]
    )

    err = capsys.readouterr().err
    assert status == 1
    assert err.startswith(model_fetch.FAILURE)
    assert "401" in err
    assert "hf_secret_token" not in err
