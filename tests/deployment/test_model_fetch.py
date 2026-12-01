"""Tests for the `model` stage.

They cover fetching a checkpoint from a fake Hub and a fake object store, staging it on hosts, the
digest and interruption rules, the token's secrecy, and the skip and rerun rules. No test reaches
the network: each source is a server on the loopback interface.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, quote, unquote, urlsplit
from xml.sax.saxutils import escape

from narwhal.deployment import (
    deploy,
    fleet_resource,
    kubernetes_objects,
    model_fetch,
    model_host,
    release_manifest,
)
from narwhal.deployment.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.hosts import write_private
from narwhal.deployment.kubernetes_graph import KUBERNETES_GRAPH
from narwhal.deployment.launch_engine import checkpoint
from narwhal.deployment.model_fetch import FetchError, Source
from tests.deployment import chart_live, deploy_hosts

REPO = "example/tiny"
REVISION = "a" * 40
OTHER_REVISION = "b" * 40
TOKEN = "hf_9f3c2b7d1e8a4f6b0c5d2e7a9b1c3d5e"
S3_TOKEN = "AKIDEXAMPLE:wJalrXUtnFEMI-secret-K7MDENG"
FILES = {
    "config.json": b'{"model_type": "tiny"}\n',
    "README.md": b"# tiny\n",
    "tokenizer/tokenizer.json": b'{"version": "1.0"}\n',
    # Larger than one read, so a dropped connection leaves a part behind.
    "model.safetensors": bytes(range(256)) * 40_000,
}
LFS = {"model.safetensors"}


def tree_digest(files: dict[str, bytes]) -> str:
    with tempfile.TemporaryDirectory() as folder:
        write_tree(Path(folder), files)
        return str(checkpoint.inspect_checkpoint(Path(folder))["model_tree_sha256"])


def write_tree(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


EXPECTED = tree_digest(FILES)


def etag(data: bytes) -> str:
    """Return the ETag S3 gives an object uploaded in one part: its quoted MD5."""
    return '"' + hashlib.md5(data, usedforsecurity=False).hexdigest() + '"'


def git_blob(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


class Served:
    """What the fake servers serve, and what they saw."""

    def __init__(self) -> None:
        self.files = dict(FILES)
        self.revisions = {REVISION, OTHER_REVISION}
        self.token: str | None = None
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        # Files whose next response stops halfway.
        self.drop: set[str] = set()
        self.cdn = ""
        # A listed SHA-256 that the served bytes do not match.
        self.lie: set[str] = set()
        # Whether the object store lists each object's ETag.
        self.etags = True
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    state: Served
    role: str

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve(self, name: str) -> None:
        data = self.state.files[name]
        start = 0
        if found := self.headers.get("Range"):
            start = int(found.removeprefix("bytes=").split("-")[0])
        if (condition := self.headers.get("If-Range")) is not None and condition != etag(data):
            # The object changed since the client's version: send it whole.
            start = 0
        if start >= len(data) and data:
            return self.send(416, b"")
        body = data[start:]
        with self.state.lock:
            drop = name in self.state.drop
            self.state.drop.discard(name)
        self.send_response(206 if start else 200)
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if drop:
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            self.connection.shutdown(2)
            return
        self.wfile.write(body)

    def do_GET(self) -> None:
        with self.state.lock:
            self.state.requests.append((self.role, self.path, dict(self.headers)))
        getattr(self, f"get_{self.role}")()


class _Hub(_Handler):
    role = "hub"

    def get_hub(self) -> None:
        path = urlsplit(self.path).path
        if self.state.token and self.headers.get("Authorization") != f"Bearer {self.state.token}":
            # A careless server that echoes what it was sent.
            return self.send(401, f"bad credential {self.headers.get('Authorization')}".encode())
        api = f"/api/models/{REPO}/revision/"
        if path.startswith(api):
            revision = path[len(api) :]
            if revision == "main":
                # A branch answers with the commit it names now.
                revision = REVISION
            if revision not in self.state.revisions:
                return self.send(404, b"no such revision")
            siblings = []
            for name, data in sorted(self.state.files.items()):
                entry: dict[str, Any] = {"rfilename": name, "size": len(data)}
                listed = hashlib.sha256(b"other" if name in self.state.lie else data).hexdigest()
                if name in LFS:
                    entry["lfs"] = {"sha256": listed, "size": len(data), "pointerSize": 130}
                else:
                    entry["blobId"] = git_blob(data)
                siblings.append(entry)
            return self.send(200, json.dumps({"sha": revision, "siblings": siblings}).encode())
        prefix = f"/{REPO}/resolve/"
        if path.startswith(prefix):
            revision, _, name = path[len(prefix) :].partition("/")
            name = unquote(name)
            if name not in self.state.files:
                return self.send(404, b"")
            if name in LFS:
                # Large files come from another host, as the Hub's content delivery network.
                return self.send(302, b"", {"Location": f"{self.state.cdn}/cdn/{quote(name)}"})
            return self.serve(name)
        self.send(404, b"")


class _Cdn(_Handler):
    role = "cdn"

    def get_cdn(self) -> None:
        self.serve(unquote(urlsplit(self.path).path.removeprefix("/cdn/")))


class _Store(_Handler):
    role = "s3"

    def get_s3(self) -> None:
        parts = urlsplit(self.path)
        if self.state.token and not self.signed():
            return self.send(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        if parts.path == "/models/":
            query = {name: values[0] for name, values in parse_qs(parts.query).items()}
            prefix = query.get("prefix", "")
            keys = sorted(f"tiny/{name}" for name in self.state.files)
            keys = [key for key in keys if key.startswith(prefix)]
            # One key per page, so the listing pages through every key.
            at = int(query.get("continuation-token", "0"))
            page = keys[at : at + 1]
            more = at + 1 < len(keys)
            items = "".join(
                f"<Contents><Key>{key}</Key><Size>{len(self.state.files[key[5:]])}</Size>"
                + (
                    f"<ETag>{escape(etag(self.state.files[key[5:]]))}</ETag>"
                    if self.state.etags
                    else ""
                )
                + "</Contents>"
                for key in page
            )
            body = (
                '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f"{items}<IsTruncated>{'true' if more else 'false'}</IsTruncated>"
                + (f"<NextContinuationToken>{at + 1}</NextContinuationToken>" if more else "")
                + "</ListBucketResult>"
            )
            return self.send(200, body.encode())
        if parts.path.startswith("/models/tiny/"):
            return self.serve(unquote(parts.path.removeprefix("/models/tiny/")))
        self.send(404, b"")

    def signed(self) -> bool:
        assert self.state.token is not None
        access, secret = self.state.token.split(":")
        stamp = self.headers.get("x-amz-date", "")
        try:
            now = datetime.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.UTC)
        except ValueError:
            return False
        expected = model_fetch.sigv4(
            access_key=access,
            secret_key=secret,
            region="eu-west-1",
            host=self.headers["Host"],
            path=self.path,
            headers={},
            now=now,
        )
        return self.headers.get("Authorization") == expected["Authorization"]


@contextlib.contextmanager
def servers() -> Iterator[tuple[Served, str, str]]:
    """Serve the fake Hub, its content host and the fake object store on loopback ports."""
    state = Served()
    started = []
    origins = []
    for handler in (_Hub, _Cdn, _Store):
        bound = type(handler.__name__, (handler,), {"state": state})
        server = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        started.append(server)
        origins.append(f"http://127.0.0.1:{server.server_address[1]}")
    state.cdn = origins[1]
    try:
        yield state, origins[0], origins[2]
    finally:
        for server in started:
            server.shutdown()
            server.server_close()


def hub_source(endpoint: str, revision: str = REVISION) -> Source:
    return Source(model_fetch.HUB, REPO, revision, endpoint)


class SourceTests(unittest.TestCase):
    def test_each_source_form_parses(self):
        env = {
            model_fetch.SOURCE_ENV: f"hf://{REPO}",
            model_fetch.REVISION_ENV: REVISION,
            model_fetch.TOKEN_ENV: "HF_TOKEN",
            "HF_TOKEN": TOKEN,
        }
        found = model_fetch.source(env)
        assert found is not None
        self.assertEqual((found.kind, found.location, found.revision), ("hub", REPO, REVISION))
        self.assertEqual(found.token_env, "HF_TOKEN")
        self.assertNotIn(TOKEN, repr(found))
        found = model_fetch.source({model_fetch.SOURCE_ENV: "s3://models/tiny"})
        assert found is not None
        self.assertEqual((found.kind, found.region), ("object", "us-east-1"))
        found = model_fetch.source({model_fetch.SOURCE_ENV: "file:///srv/tiny"})
        assert found is not None
        self.assertEqual((found.kind, found.location), ("path", "/srv/tiny"))
        found = model_fetch.source({model_fetch.SOURCE_ENV: "host:/mnt/models/tiny"})
        assert found is not None
        self.assertEqual(found.kind, "host")
        self.assertIsNone(model_fetch.source({}))

    def test_a_hub_revision_must_be_a_full_commit_hash(self):
        for revision in ("main", "v1.0", "a" * 39, ""):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, "commit"):
                model_fetch.source(
                    {model_fetch.SOURCE_ENV: f"hf://{REPO}", model_fetch.REVISION_ENV: revision}
                )

    def test_a_malformed_source_names_each_problem(self):
        cases = {
            "relative": {model_fetch.SOURCE_ENV: "models/tiny"},
            "revision off the hub": {
                model_fetch.SOURCE_ENV: "s3://models/tiny",
                model_fetch.REVISION_ENV: REVISION,
            },
            "plain http to another host": {
                model_fetch.SOURCE_ENV: "s3://models/tiny",
                model_fetch.ENDPOINT_ENV: "http://store.example.com",
            },
            "a token in a run input": {
                model_fetch.SOURCE_ENV: "s3://models/tiny",
                model_fetch.TOKEN_ENV: "NARWHAL_STORE_TOKEN",
                "NARWHAL_STORE_TOKEN": S3_TOKEN,
            },
            "an unset token": {model_fetch.SOURCE_ENV: "s3://models/tiny", "x": "y"}
            | {model_fetch.TOKEN_ENV: "STORE_TOKEN"},
            "an object token without its secret": {
                model_fetch.SOURCE_ENV: "s3://models/tiny",
                model_fetch.TOKEN_ENV: "STORE_TOKEN",
                "STORE_TOKEN": "only-a-key",
            },
            "a revision without a source": {model_fetch.REVISION_ENV: REVISION},
        }
        for name, env in cases.items():
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                model_fetch.source(env)
            for value in env.values():
                if value in (S3_TOKEN, "only-a-key"):
                    self.assertNotIn(value, str(caught.exception))

    def test_redaction_covers_the_token_and_each_of_its_parts(self):
        text = f"failed with {S3_TOKEN} and AKIDEXAMPLE"
        self.assertEqual(model_fetch.redact(text, S3_TOKEN), "failed with [token] and [token]")
        self.assertEqual(model_fetch.redact(text, None), text)

    def test_the_signature_matches_the_aws_example(self):
        # The GET Object example of the AWS Signature Version 4 documentation.
        headers = model_fetch.sigv4(
            access_key="AKIAIOSFODNN7EXAMPLE",
            secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            region="us-east-1",
            host="examplebucket.s3.amazonaws.com",
            path="/test.txt",
            headers={"Range": "bytes=0-9"},
            now=datetime.datetime(2013, 5, 24, tzinfo=datetime.UTC),
            signed=("range",),
        )
        self.assertTrue(
            headers["Authorization"].endswith(
                "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
            )
        )


class FetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.cache = self.root / "cache"

    def test_a_hub_fetch_checks_each_file_and_sends_the_token_to_the_hub_alone(self):
        with servers() as (state, hub, _):
            state.token = TOKEN
            tree, manifest = model_fetch.fetch(hub_source(hub), TOKEN, self.cache, EXPECTED)
            self.assertEqual(manifest["model_tree_sha256"], EXPECTED)
            self.assertEqual((tree / "model.safetensors").read_bytes(), FILES["model.safetensors"])
            cdn = [headers for role, _, headers in state.requests if role == "cdn"]
            self.assertTrue(cdn)
            self.assertTrue(all("Authorization" not in headers for headers in cdn))
            self.assertTrue(
                all(
                    headers.get("Authorization") == f"Bearer {TOKEN}"
                    for role, _, headers in state.requests
                    if role == "hub"
                )
            )
            # A cache that still holds the tree is used without asking the Hub again.
            before = len(state.requests)
            model_fetch.fetch(hub_source(hub), TOKEN, self.cache, EXPECTED)
            self.assertEqual(len(state.requests), before)

    def test_a_digest_mismatch_fails_with_the_digest_found(self):
        with (
            servers() as (_, hub, _),
            self.assertRaisesRegex(FetchError, f"digest {EXPECTED} differs") as caught,
        ):
            model_fetch.fetch(hub_source(hub), None, self.cache, "0" * 64)
        self.assertIn("0" * 64, str(caught.exception))
        # The verified-tree record names no tree, so nothing passes for fetched.
        self.assertFalse(list(self.cache.rglob(model_fetch._FETCHED)))

    def test_a_file_that_differs_from_the_listing_is_refused_and_removed(self):
        with servers() as (state, hub, _):
            state.lie.add("model.safetensors")
            with self.assertRaisesRegex(FetchError, "model.safetensors: the downloaded file"):
                model_fetch.fetch(hub_source(hub), None, self.cache, EXPECTED)
        self.assertFalse(list(self.cache.rglob("model.safetensors*")))

    def test_an_interrupted_fetch_resumes_its_part_and_never_passes_before_it_is_whole(self):
        with servers() as (state, hub, _):
            state.drop.add("model.safetensors")
            with self.assertRaises(FetchError):
                model_fetch.fetch(hub_source(hub), None, self.cache, EXPECTED)
            [part] = self.cache.rglob("model.safetensors.narwhal-part")
            size = part.stat().st_size
            self.assertGreater(size, 0)
            self.assertLess(size, len(FILES["model.safetensors"]))
            self.assertFalse(list(self.cache.rglob("tree/model.safetensors")))
            self.assertFalse(list(self.cache.rglob(model_fetch._FETCHED)))
            tree, manifest = model_fetch.fetch(hub_source(hub), None, self.cache, EXPECTED)
            ranges = [
                headers.get("Range")
                for role, path, headers in state.requests
                if role == "cdn" and "Range" in headers
            ]
        self.assertEqual(ranges, [f"bytes={size}-"])
        self.assertEqual(manifest["model_tree_sha256"], EXPECTED)
        self.assertFalse(list(tree.rglob("*.narwhal-part")))

    def test_a_fetch_without_a_digest_keeps_the_tree_it_found_and_names_it(self):
        with servers() as (_, hub, _):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                tree, manifest = model_fetch.fetch(hub_source(hub), None, self.cache, None)
            self.assertEqual(manifest["model_tree_sha256"], EXPECTED)
            self.assertEqual((tree / "model.safetensors").read_bytes(), FILES["model.safetensors"])
            # The tree it found then passes as that digest's.
            again, _ = model_fetch.fetch(hub_source(hub), None, self.cache, EXPECTED)
            self.assertEqual(again, tree)

    def test_init_pins_the_commit_main_names_now(self):
        with servers() as (state, hub, _):
            state.token = TOKEN
            self.assertEqual(model_fetch.hub_head(REPO, TOKEN, hub), REVISION)
            state.token = "the-right-token-value"
            with self.assertRaises(FetchError) as caught:
                model_fetch.hub_head(REPO, TOKEN, hub)
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_a_revision_the_hub_lacks_fails(self):
        with servers() as (state, hub, _):
            state.revisions = {REVISION}
            with self.assertRaisesRegex(FetchError, "404"):
                model_fetch.fetch(hub_source(hub, "c" * 40), None, self.cache, EXPECTED)

    def test_a_refused_token_never_reaches_the_message(self):
        with servers() as (state, hub, _):
            state.token = "the-right-token-value"
            with self.assertRaises(FetchError) as caught:
                model_fetch.fetch(hub_source(hub), TOKEN, self.cache, EXPECTED)
        self.assertIn("401", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_an_object_store_fetch_pages_the_listing_and_signs_each_request(self):
        with servers() as (state, _, store):
            state.token = S3_TOKEN
            source = Source(model_fetch.OBJECT, "models/tiny", endpoint=store, region="eu-west-1")
            tree, manifest = model_fetch.fetch(source, S3_TOKEN, self.cache, EXPECTED)
            listings = [path for role, path, _ in state.requests if "list-type" in path]
            self.assertEqual(len(listings), len(FILES))
            with self.assertRaisesRegex(FetchError, "403"):
                model_fetch.fetch(
                    Source(model_fetch.OBJECT, "models/tiny", endpoint=store, region="eu-west-1"),
                    "AKIDEXAMPLE:wrong-secret",
                    self.root / "other",
                    EXPECTED,
                )
        self.assertEqual(manifest["model_tree_sha256"], EXPECTED)
        self.assertEqual(
            (tree / "tokenizer/tokenizer.json").read_bytes(), FILES["tokenizer/tokenizer.json"]
        )

    def store_source(self, store: str) -> Source:
        return Source(model_fetch.OBJECT, "models/tiny", endpoint=store, region="eu-west-1")

    def test_a_cached_file_of_the_right_size_but_other_bytes_is_fetched_again(self):
        with servers() as (state, hub, _):
            tree, _ = model_fetch.fetch(hub_source(hub), None, self.cache, EXPECTED)
            shard = tree / "model.safetensors"
            shard.write_bytes(bytes(reversed(FILES["model.safetensors"])))
            config = tree / "config.json"
            config.write_bytes(b"x" * len(FILES["config.json"]))
            state.requests.clear()
            _, manifest = model_fetch.fetch(hub_source(hub), None, self.cache, EXPECTED)
            fetched = {
                path.rsplit("/", 1)[1] for _, path, _ in state.requests if "/api/" not in path
            }
        self.assertEqual(manifest["model_tree_sha256"], EXPECTED)
        self.assertEqual(shard.read_bytes(), FILES["model.safetensors"])
        self.assertEqual(config.read_bytes(), FILES["config.json"])
        # The files that kept their bytes were not downloaded again.
        self.assertEqual(fetched, {"config.json", "model.safetensors"})

    def test_an_object_replaced_by_one_of_the_same_size_is_fetched_again(self):
        fixed = {**FILES, "model.safetensors": bytes(reversed(FILES["model.safetensors"]))}
        with servers() as (state, _, store):
            model_fetch.fetch(self.store_source(store), None, self.cache, EXPECTED)
            state.files = dict(fixed)
            tree, manifest = model_fetch.fetch(
                self.store_source(store), None, self.cache, tree_digest(fixed)
            )
        self.assertEqual(manifest["model_tree_sha256"], tree_digest(fixed))
        self.assertEqual((tree / "model.safetensors").read_bytes(), fixed["model.safetensors"])

    def test_a_part_resumes_only_onto_the_object_version_it_started_from(self):
        fixed = {**FILES, "model.safetensors": bytes(reversed(FILES["model.safetensors"]))}
        with servers() as (state, _, store):
            state.drop.add("model.safetensors")
            with self.assertRaises(FetchError):
                model_fetch.fetch(self.store_source(store), None, self.cache, EXPECTED)
            [part] = self.cache.rglob("model.safetensors.narwhal-part")
            self.assertGreater(part.stat().st_size, 0)
            # The object changes before the next fetch, at the same size. A resume would
            # splice the old half onto the new one.
            state.files = dict(fixed)
            state.requests.clear()
            tree, manifest = model_fetch.fetch(
                self.store_source(store), None, self.cache, tree_digest(fixed)
            )
            ranged = [headers for _, _, headers in state.requests if "Range" in headers]
        self.assertEqual(ranged, [])
        self.assertEqual((tree / "model.safetensors").read_bytes(), fixed["model.safetensors"])
        self.assertEqual(manifest["model_tree_sha256"], tree_digest(fixed))

    def test_a_resumed_object_request_names_the_version_it_resumes(self):
        with servers() as (state, _, store):
            state.drop.add("model.safetensors")
            with self.assertRaises(FetchError):
                model_fetch.fetch(self.store_source(store), None, self.cache, EXPECTED)
            # The object changes between the listing and the resumed request.
            listed = etag(FILES["model.safetensors"])
            state.requests.clear()
            tree, _ = model_fetch.fetch(self.store_source(store), None, self.cache, EXPECTED)
            [resumed] = [headers for _, _, headers in state.requests if "Range" in headers]
        self.assertEqual(resumed["If-Range"], listed)
        self.assertEqual((tree / "model.safetensors").read_bytes(), FILES["model.safetensors"])

    def test_a_tree_digest_that_differs_fetches_the_unversioned_files_again_once(self):
        fixed = {**FILES, "model.safetensors": bytes(reversed(FILES["model.safetensors"]))}
        lines: list[str] = []
        with servers() as (state, _, store):
            # A store that names no version: a same-size change shows only in the tree digest.
            state.etags = False
            model_fetch.fetch(self.store_source(store), None, self.cache, EXPECTED)
            state.files = dict(fixed)
            tree, manifest = model_fetch.fetch(
                self.store_source(store),
                None,
                self.cache,
                tree_digest(fixed),
                announce=lines.append,
            )
            self.assertEqual(manifest["model_tree_sha256"], tree_digest(fixed))
            self.assertTrue(any("fetching 4 files again" in line for line in lines), lines)
            # A source that holds another tree still fails, after one more download.
            with self.assertRaisesRegex(FetchError, "differs from"):
                model_fetch.fetch(self.store_source(store), None, self.cache, EXPECTED)
        self.assertEqual((tree / "model.safetensors").read_bytes(), fixed["model.safetensors"])

    def test_a_workstation_path_is_checked_where_it_is(self):
        write_tree(self.root / "local", FILES)
        source = Source(model_fetch.PATH, str(self.root / "local"))
        tree, _ = model_fetch.fetch(source, None, self.cache, EXPECTED)
        self.assertEqual(tree, self.root / "local")
        self.assertFalse(self.cache.exists())


class HostTests(unittest.TestCase):
    """`model_host` as an engine host runs it."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.source = self.root / "source"
        write_tree(self.source, FILES)
        self.manifest = checkpoint.inspect_checkpoint(self.source)
        self.target = self.root / "models" / "tiny"

    def tar(self, files: dict[str, bytes] | None = None) -> bytes:
        root, manifest = self.source, self.manifest
        if files is not None:
            root = self.root / "other"
            write_tree(root, files)
            manifest = checkpoint.inspect_checkpoint(root)
        buffer = io.BytesIO()
        model_fetch.send_tree(root, manifest, buffer)
        return buffer.getvalue()

    def host(self, action: str, data: bytes = b"", **extra: str) -> subprocess.CompletedProcess:
        """Run the host script as the stage runs it on a host, from its source alone."""
        head = model_fetch.request(action, str(self.target), EXPECTED, **extra)
        return subprocess.run(
            [sys.executable, "-I", "-c", model_fetch.HOST_SCRIPT],
            input=head + data,
            capture_output=True,
            check=False,
            cwd=self.root,
        )

    def test_a_received_tree_replaces_the_old_one_whole(self):
        write_tree(self.target, {"config.json": b"{}", "old.bin": b"old"})
        result = self.host("receive", self.tar())
        self.assertEqual(result.returncode, 0, result.stderr)
        staged = json.loads(result.stdout)
        self.assertEqual(staged["action"], "staged")
        self.assertEqual(checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"], EXPECTED)
        self.assertFalse((self.target / "old.bin").exists())
        # Only the lock stays beside the directory.
        self.assertEqual(
            sorted(p.name for p in self.target.parent.iterdir()), [".tiny.narwhal-lock", "tiny"]
        )
        # A tree that still matches is kept, and the stream is not read.
        again = self.host("receive", self.tar())
        self.assertEqual(json.loads(again.stdout)["action"], "kept")
        status = self.host("status")
        self.assertEqual(json.loads(status.stdout)["status_sha256"], staged["status_sha256"])

    def test_a_tree_whose_digest_differs_is_never_put_in_place(self):
        write_tree(self.target, {"config.json": b"{}"})
        before = checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"]
        result = self.host("receive", self.tar({**FILES, "config.json": b"{}"}))
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"narwhal-host: the tree's digest", result.stderr)
        self.assertEqual(checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"], before)
        self.assertEqual(len(list(self.target.parent.glob(".tiny.narwhal-*"))), 1)

    def test_an_interrupted_stream_leaves_the_old_tree_and_the_next_stage_cleans_up(self):
        write_tree(self.target, {"config.json": b"{}"})
        before = checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"]
        data = self.tar()
        result = self.host("receive", data[: len(data) // 2])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"], before)
        # A stage killed part way leaves its hidden directory. The next one removes it.
        left = self.target.parent / f".tiny.narwhal-{'d' * 32}"
        write_tree(left, {"config.json": b"partial"})
        result = self.host("receive", data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(left.exists())
        self.assertEqual(checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"], EXPECTED)

    def test_a_tree_with_an_unsafe_entry_is_refused(self):
        import tarfile

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w|") as tar:
            info = tarfile.TarInfo("../escape")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        result = self.host("receive", buffer.getvalue())
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"unsafe path", result.stderr)
        self.assertFalse((self.root / "models" / "escape").exists())

    def test_a_host_path_is_copied_on_the_host(self):
        result = self.host("copy", source=str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(checkpoint.inspect_checkpoint(self.target)["model_tree_sha256"], EXPECTED)

    def test_a_directory_staged_by_hand_is_hashed_once_then_kept_by_its_marker(self):
        write_tree(self.target, FILES)
        status = model_host.staged(checkpoint, self.target, EXPECTED)
        self.assertIsNotNone(status)
        self.assertTrue((self.target / model_host.MARKER).is_file())
        with patch.object(checkpoint, "inspect_checkpoint", side_effect=AssertionError):
            self.assertEqual(model_host.staged(checkpoint, self.target, EXPECTED), status)
        (self.target / "config.json").write_bytes(b'{"changed": true}')
        self.assertIsNone(model_host.staged(checkpoint, self.target, EXPECTED))

    def test_a_volume_is_promoted_by_links_and_left_with_no_other_file(self):
        root = self.root / "volume"
        write_tree(root, {"config.json": b"{}", "stale.bin": b"x", ".cache/huggingface/keep": b""})
        cache = root / ".cache" / "huggingface" / "narwhal" / "key" / "tree"
        write_tree(cache, FILES)
        manifest = checkpoint.inspect_checkpoint(cache)
        status = model_host.promote(checkpoint, cache, manifest, root)
        self.assertEqual(checkpoint.inspect_checkpoint(root)["model_tree_sha256"], EXPECTED)
        self.assertFalse((root / "stale.bin").exists())
        self.assertTrue((root / ".cache/huggingface/keep").exists())
        self.assertEqual(model_host.staged(checkpoint, root, EXPECTED), status)


class VolumeTests(unittest.TestCase):
    """The Kubernetes model Job's fetch into the model volume."""

    def test_the_job_stages_the_volume_once_and_keeps_it_after(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        write_tree(root, {"config.json": b"{}"})
        with servers() as (state, hub, _):
            spec = {
                "tree_sha256": EXPECTED,
                "source": model_fetch.source_fields(hub_source(hub)),
            }
            state.drop.add("model.safetensors")
            with self.assertRaises(FetchError):
                model_fetch.volume(spec, root, None)
            # The stopped Job leaves no tree that passes for the checkpoint.
            self.assertIsNone(model_host.staged(checkpoint, root, EXPECTED))
            self.assertEqual(model_fetch.volume(spec, root, None)["action"], "staged")
            before = len(state.requests)
            self.assertEqual(model_fetch.volume(spec, root, None)["action"], "kept")
            self.assertEqual(len(state.requests), before)
        self.assertEqual(checkpoint.inspect_checkpoint(root)["model_tree_sha256"], EXPECTED)
        self.assertFalse(
            (root / ".cache/huggingface/narwhal").exists()
            and any((root / ".cache/huggingface/narwhal").rglob("*.narwhal-part"))
        )

    def test_the_job_reads_its_token_from_its_variable_and_never_prints_it(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        spec = root / "spec.json"
        with servers() as (state, hub, _):
            state.token = "the-right-token-value"
            spec.write_text(
                json.dumps(
                    {"tree_sha256": EXPECTED, "source": model_fetch.source_fields(hub_source(hub))}
                )
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "narwhal.deployment.model_fetch",
                    "volume",
                    "--spec",
                    str(spec),
                    "--root",
                    str(root / "model"),
                    "--out",
                    str(root / "out.json"),
                ],
                env={**os.environ, model_fetch.JOB_TOKEN: TOKEN},
                capture_output=True,
                check=False,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"narwhal-model: ", result.stderr)
        self.assertNotIn(TOKEN.encode(), result.stdout + result.stderr)


class JobTests(unittest.TestCase):
    """The model Job as the controller builds it."""

    def fleet(self, **fields: Any) -> kubernetes_objects.Fleet:
        return kubernetes_objects.Fleet(
            owner=chart_live.OWNER,
            narwhal_image=chart_live.NARWHAL,
            state_claim="narwhal-state",
            model_token=kubernetes_objects.ApiKey(model_fetch.JOB_TOKEN, "model-token", "token"),
            **fields,
        )

    def gate(self, kind: str = "model-fetch", **fields: Any) -> kubernetes_objects.GateJob:
        settings: dict[str, Any] = {
            "name": f"{kind}-job",
            "kind": kind,
            "command": ["true"],
            "deadline_seconds": 60,
            "keep": f"deploy/run/jobs/{kind}",
            "model_volume": {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}},
        }
        settings.update(fields)
        return kubernetes_objects.GateJob(**settings)

    def test_the_model_job_alone_writes_the_volume_and_reads_the_token_secret(self):
        job = kubernetes_objects.job(self.fleet(), self.gate(model_writes=True))
        spec = job["spec"]["template"]["spec"]
        [container] = spec["containers"]
        [model] = [m for m in container["volumeMounts"] if m["name"] == "model"]
        self.assertNotIn("readOnly", model)
        [volume] = [v for v in spec["volumes"] if v["name"] == "model"]
        self.assertEqual(volume["persistentVolumeClaim"], {"claimName": "models"})
        [token] = [e for e in container["env"] if e["name"] == model_fetch.JOB_TOKEN]
        self.assertEqual(
            token["valueFrom"], {"secretKeyRef": {"name": "model-token", "key": "token"}}
        )
        # The same rules as every gate in the controller's image.
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertEqual(spec["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertTrue(spec["securityContext"]["runAsNonRoot"])
        self.assertNotIn("hostNetwork", spec)
        labels = job["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels[fleet_resource.GATE_LABEL], "model-fetch")

    def test_no_other_gate_writes_the_model_or_reads_its_token(self):
        with self.assertRaisesRegex(ValueError, "only a model-fetch Job writes"):
            self.gate("discovery", node="node-a", model_writes=True)
        with self.assertRaisesRegex(ValueError, "names"):
            self.gate(model_writes=True, model_volume=None)
        job = kubernetes_objects.job(self.fleet(), self.gate("discovery", node="node-a"))
        [container] = job["spec"]["template"]["spec"]["containers"]
        self.assertTrue(all(e["name"] != model_fetch.JOB_TOKEN for e in container["env"]))
        [model] = [m for m in container["volumeMounts"] if m["name"] == "model"]
        self.assertTrue(model["readOnly"])


# A fake `ssh` that runs the remote command here, as sshd would, and records the arguments and
# environment of each connection.
FAKE_SSH = """#!/usr/bin/env python3
import json, os, subprocess, sys
with open(%r, "a") as log:
    log.write(json.dumps({"argv": sys.argv, "env": dict(os.environ)}) + "\\n")
shell = subprocess.Popen(["bash", "-c", sys.argv[-1]], start_new_session=True)
sys.exit(shell.wait())
"""


class StageTests(unittest.TestCase):
    """The `model` stage of `narwhal deploy run` through the real SSH client code."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        tools = self.root / "bin"
        tools.mkdir()
        self.log = self.root / "ssh.log"
        (tools / "ssh").write_text(FAKE_SSH % str(self.log))
        (tools / "ssh").chmod(0o700)
        (self.root / "home").mkdir()
        environ = {"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(self.root / "home")}
        patcher = patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = self.root / "run"
        self.dirs = [self.root / "node-1" / "tiny", self.root / "node-2" / "tiny"]

    def env(self, hub: str, **extra: str) -> dict[str, str]:
        return {
            **deploy_hosts.environment(self.root),
            "NARWHAL_MODEL_TREE_SHA256": EXPECTED,
            "NARWHAL_NODE_1_MODEL_DIR": str(self.dirs[0]),
            "NARWHAL_NODE_2_MODEL_DIR": str(self.dirs[1]),
            model_fetch.SOURCE_ENV: f"hf://{REPO}",
            model_fetch.REVISION_ENV: REVISION,
            model_fetch.ENDPOINT_ENV: hub,
            model_fetch.TOKEN_ENV: "HF_TOKEN",
            model_fetch.CACHE_ENV: str(self.root / "cache"),
            "HF_TOKEN": TOKEN,
            **extra,
        }

    @contextlib.contextmanager
    def without_docker(self, deployment: deploy.Deployment) -> Iterator[None]:
        """Run each host script on the machine, where there is no Docker, through the fake `ssh`.

        `images` records the release's host image without pulling it, and a host-image step runs its
        script on the fake host directly.
        """
        deployment.release = deploy_hosts.manifest()
        host_image = deployment.release.images[release_manifest.HOST].digest

        def images(self: deploy.Deployment, context: Any) -> deploy.Outcome:
            found = {"host": context.instance, "images": {release_manifest.HOST: host_image}}
            write_private(context.directory / deploy.images.EVIDENCE, json.dumps(found).encode())
            return deploy.Outcome({"host_images": found})

        wrap = getattr(self, "wrap", None) or patch.object(
            deploy.remote, "in_image", lambda container, script: script
        )
        with (
            patch.object(deploy.Deployment, "images", images),
            patch.object(deploy.Deployment, "host_images_now", lambda self, i, recorded: recorded),
            wrap,
        ):
            yield

    def deploy(self, env: dict[str, str]) -> dict[str, list[str]]:
        """Run to `model` through the real SSH client."""
        deployment = deploy.Deployment(self.run_dir, env)
        deployment.announce = lambda line: None
        with self.without_docker(deployment):
            result = deployment.runner().run(deploy.inputs(env), until="model")
        return {d.key: list(d.reasons) for d in result.decisions if d.ran}

    def test_the_stage_stages_every_host_then_skips_until_a_tree_or_input_changes(self):
        with servers() as (state, hub, _):
            state.token = TOKEN
            env = self.env(hub)
            self.assertEqual(self.deploy(env)["model"], ["no attempt yet"])
            for directory in self.dirs:
                manifest = checkpoint.inspect_checkpoint(directory)
                self.assertEqual(manifest["model_tree_sha256"], EXPECTED)
            # Nothing changed: the stage holds, read by each directory's file status.
            self.assertNotIn("model", self.deploy(env))
            # A file changed on one host: the stage runs again and stages that host anew.
            (self.dirs[1] / "config.json").write_bytes(b"{}")
            self.assertIn("staged_model is gone", self.deploy(env)["model"])
            self.assertEqual(
                checkpoint.inspect_checkpoint(self.dirs[1])["model_tree_sha256"], EXPECTED
            )
            # A new revision runs it again. The hosts already hold that tree and keep it.
            env[model_fetch.REVISION_ENV] = OTHER_REVISION
            self.assertEqual(self.deploy(env)["model"], ["model changed"])
            # Rotating the token changes nothing.
            state.token = TOKEN + "x"
            self.assertNotIn("model", self.deploy({**env, "HF_TOKEN": state.token}))

    def test_the_live_check_reads_the_checkpoint_in_the_host_image_as_the_stage_does(self):
        ran: list[tuple[str, bool]] = []
        mark = "# in the host image\n"
        real = deploy.SSH.run

        def run(ssh, host, stage, operation, script, **options):
            if stage == "model":
                ran.append((operation, script.startswith(mark)))
            return real(ssh, host, stage, operation, script, **options)

        with servers() as (state, hub, _), patch.object(deploy.SSH, "run", run):
            state.token = TOKEN
            env = self.env(hub)
            # A shell comment, which the fake host ignores, marks a script the image runs.
            wrap = patch.object(deploy.remote, "in_image", lambda container, script: mark + script)
            self.wrap = wrap
            self.assertEqual(self.deploy(env)["model"], ["no attempt yet"])
            staged = dict(ran)
            ran.clear()
            self.assertNotIn("model", self.deploy(env))
        self.assertTrue(staged["stage the checkpoint"])
        # No Python of the host's own: the next pass reads each file's status in the image.
        self.assertEqual(dict(ran), {"read the staged checkpoint's file status": True})

    def test_the_token_reaches_no_record_log_command_line_or_process(self):
        seen: list[str] = []
        done = threading.Event()

        def watch() -> None:
            # The process listing: every process's command line and environment, sampled
            # while the stage runs.
            while not done.is_set():
                for entry in Path("/proc").iterdir():
                    if not entry.name.isdecimal() or int(entry.name) == os.getpid():
                        continue
                    for name in ("cmdline", "environ"):
                        with contextlib.suppress(OSError):
                            if TOKEN.encode() in (entry / name).read_bytes():
                                seen.append(f"{entry.name}/{name}")

        watcher = threading.Thread(target=watch, daemon=True)
        with servers() as (state, hub, _):
            state.token = TOKEN
            watcher.start()
            try:
                self.deploy(self.env(hub))
            finally:
                done.set()
                watcher.join()
        self.assertEqual(seen, [])
        connections = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertGreater(len(connections), 2)
        for connection in connections:
            self.assertNotIn(TOKEN, json.dumps(connection))
        # The run record, every stage record and log, and the cache.
        for folder in (self.run_dir, self.root / "cache", self.root / "home"):
            for path in folder.rglob("*"):
                if path.is_file():
                    self.assertNotIn(TOKEN.encode(), path.read_bytes(), path)
        record = json.loads((self.run_dir / "run.json").read_text())
        self.assertEqual(record["stages"]["model"]["status"], "passed")
        # The record of what each argv a stage ran: none names the token either.
        self.assertNotIn(TOKEN, json.dumps(record))

    def test_without_a_source_the_stage_does_not_run_and_manual_staging_is_unchanged(self):
        env = deploy_hosts.environment(self.root)
        inputs = deploy.inputs(env)
        self.assertEqual(inputs["model"].source, "no NARWHAL_MODEL_SOURCE")
        deployment = deploy.Deployment(self.run_dir, env)
        deployment.announce = lambda line: None
        with self.without_docker(deployment):
            result = deployment.runner().run(inputs, until="model")
        self.assertEqual(
            [d.key for d in result.decisions],
            ["access[node-1]", "access[node-2]", "images[node-1]", "images[node-2]"],
        )
        # The discovery input holds the manually staged tree's digest and directory.
        with_source = deploy.inputs({**env, model_fetch.SOURCE_ENV: "host:/srv/share/tiny"})
        self.assertEqual(with_source["discovery"], inputs["discovery"])
        self.assertNotEqual(with_source["model"], inputs["model"])

    def test_every_engine_must_share_one_tree_for_the_stage(self):
        env = {
            **deploy_hosts.environment(self.root),
            model_fetch.SOURCE_ENV: "host:/srv/share/tiny",
            "NARWHAL_NODE_2_MODEL_TREE_SHA256": "1" * 64,
        }
        with self.assertRaisesRegex(deploy.InputError, "one NARWHAL_MODEL_TREE_SHA256"):
            deploy.inputs(env)


class GraphTests(unittest.TestCase):
    def test_a_changed_source_reruns_the_stage_and_a_changed_tree_everything_after_it(self):
        self.assertEqual([r.stage for r in DEPLOY_GRAPH.reruns("model")], ["model"])
        staged = [r.stage for r in DEPLOY_GRAPH.reruns("staged_model")]
        self.assertEqual(staged, ["model", *DEPLOY_GRAPH.order()[3:]])
        self.assertIn("model", DEPLOY_GRAPH.upstream("discover"))
        self.assertEqual(
            [r.stage for r in KUBERNETES_GRAPH.reruns("model")], list(KUBERNETES_GRAPH.order()[1:])
        )

    def test_the_token_is_no_input(self):
        self.assertNotIn(model_fetch.TOKEN_ENV, model_fetch.INPUTS)
        self.assertTrue(deploy._NOT_INPUTS.fullmatch(model_fetch.TOKEN_ENV))
        self.assertTrue(deploy._NOT_INPUTS.fullmatch(model_fetch.CACHE_ENV))


if __name__ == "__main__":
    unittest.main()
