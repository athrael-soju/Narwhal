"""Fetch the checkpoint for the `model` stage, from a model hub, object storage or a path.

`NARWHAL_MODEL_SOURCE` turns the stage on and names the source:

- `hf://<owner>/<name>`: a Hugging Face Hub model repository, at the commit that
  `NARWHAL_MODEL_SOURCE_REVISION` names by its full hash. The stage reads the file list from the
  Hub's HTTP API and checks each file against the SHA-256 or Git blob ID the API gives.
- `s3://<bucket>/<prefix>`: the objects under a prefix of an S3-compatible bucket, signed with
  AWS Signature Version 4 when a token is set.
- an absolute path, or `file://<path>`: a directory on the workstation.
- `host:<path>`: a directory on each engine host, such as a shared mount, which each host
  copies.

`NARWHAL_MODEL_SOURCE_TOKEN_ENV` names the variable that holds the access token: a Hub token, or
`<access key ID>:<secret access key>[:<session token>]` for object storage. The token stays in
this process. It travels only in a request header, and no message, log or record holds it.

On SSH hosts the workstation fetches once, into `NARWHAL_MODEL_SOURCE_CACHE`, and the stage streams
the tree to each engine host. A fetch that stops part way keeps what it wrote: each file
downloads to `<name>.narwhal-part` and is renamed only once whole and checked, and the next
fetch resumes a part with an HTTP range request. The tree counts as fetched only once its
digest equals `NARWHAL_MODEL_TREE_SHA256`.

Beside the tree, the cache records each file's source version: the SHA-256 or Git blob ID the
Hub lists, or the object's ETag, with the SHA-256 of the bytes that arrived. A cached file is
kept only while the source still lists that version and the file still holds those bytes. A
part resumes only onto the version it started from, and a resumed object request carries
`If-Range`. When the tree's digest differs, the files whose bytes no longer match their record,
and those whose source names no version, download again once before the fetch fails.

On Kubernetes, `python -m narwhal.deployment.model_fetch volume` runs in the model Job and
fetches into the model volume, under the `.cache/huggingface/` directory the tree digest leaves
out, then links the files into place.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import shutil
import ssl
import sys
import tarfile
import threading
import uuid
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Any
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

from narwhal.contracts import canonical_digest

from . import model_host
from .launch_engine import checkpoint

SOURCE_ENV = "NARWHAL_MODEL_SOURCE"
REVISION_ENV = "NARWHAL_MODEL_SOURCE_REVISION"
TOKEN_ENV = "NARWHAL_MODEL_SOURCE_TOKEN_ENV"
ENDPOINT_ENV = "NARWHAL_MODEL_SOURCE_ENDPOINT"
REGION_ENV = "NARWHAL_MODEL_SOURCE_REGION"
CACHE_ENV = "NARWHAL_MODEL_SOURCE_CACHE"
# The variables of the `model` input fact. The token's variable and the cache, where the
# workstation keeps the files, decide nothing about the tree, so neither is an input.
INPUTS = (SOURCE_ENV, REVISION_ENV, ENDPOINT_ENV, REGION_ENV)
NOT_INPUTS = (TOKEN_ENV, CACHE_ENV)
DEFAULT_CACHE = "runs/models"
# The variable the Kubernetes model Job reads its token from, set from the fleet's Secret.
JOB_TOKEN = "NARWHAL_MODEL_TOKEN"

HUB = "hub"
OBJECT = "object"
PATH = "path"
HOST = "host"
HUB_ENDPOINT = "https://huggingface.co"
DEFAULT_REGION = "us-east-1"
# What a failure line starts with, so a gate's log and an SSH step name the cause.
FAILURE = "narwhal-model: "

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}(/[A-Za-z0-9][A-Za-z0-9._-]{0,95})?")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_REGION = re.compile(r"[a-z0-9-]{1,32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REDIRECTS = 5
_TIMEOUT_S = 60
_WORKERS = 4
_CHUNK = 8 * 1024 * 1024
_PART = ".narwhal-part"
# The directory beside the tree that holds one record for each file of the source.
_RECORDS = "files"
# The manifest of the last tree a cache directory fetched whose digest matched.
_FETCHED = "fetched.json"
_S3 = "{http://s3.amazonaws.com/doc/2006-03-01/}"
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class FetchError(ValueError):
    """A fetch failed; the message never holds the token."""


@dataclass(frozen=True)
class Source:
    """Where the checkpoint comes from. `token_env` names the token's variable, never its value."""

    kind: str
    location: str
    revision: str | None = None
    endpoint: str | None = None
    region: str = DEFAULT_REGION
    token_env: str | None = None

    def key(self) -> str:
        """The cache directory of this source: a digest of what decides its files."""
        return canonical_digest([self.kind, self.location, self.revision, self.endpoint])[7:39]

    def describe(self) -> str:
        if self.kind == HUB:
            return f"hf://{self.location} at {self.revision}"
        if self.kind == OBJECT:
            return f"s3://{self.location}"
        if self.kind == HOST:
            return f"host:{self.location}"
        return self.location


def enabled(env: Mapping[str, str]) -> bool:
    """Whether the `model` stage runs: `NARWHAL_MODEL_SOURCE` names a source."""
    return bool(env.get(SOURCE_ENV))


def _endpoint(value: str, name: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.query:
        raise ValueError(f"{name} must be an https URL with no query, such as {HUB_ENDPOINT}")
    if parts.scheme == "http" and not _loopback(parts.hostname):
        raise ValueError(f"{name} must use https; plain http reaches only this machine")
    return value.rstrip("/")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def source(env: Mapping[str, str]) -> Source | None:
    """The source `env` names, or None when the stage is off. Raises `ValueError` naming every
    problem with the source, revision, endpoint, region or token variable."""
    value = env.get(SOURCE_ENV, "")
    if not value:
        stray = [name for name in (*INPUTS[1:], TOKEN_ENV) if env.get(name)]
        if stray:
            raise ValueError(f"set {SOURCE_ENV} to fetch the checkpoint, or unset {stray[0]}")
        return None
    problems: list[str] = []
    revision = env.get(REVISION_ENV) or None
    endpoint = env.get(ENDPOINT_ENV) or None
    token_env = env.get(TOKEN_ENV) or None
    region = env.get(REGION_ENV) or DEFAULT_REGION
    if value.startswith("hf://"):
        kind, location = HUB, value[5:]
        if not _REPO.fullmatch(location):
            problems.append(f"{SOURCE_ENV}: hf://<owner>/<name> names no repository: {value}")
        if revision is None or not _COMMIT.fullmatch(revision):
            problems.append(
                f"set {REVISION_ENV} to the full 40-character commit hash of the revision; "
                "a branch or tag can move"
            )
    elif value.startswith("s3://"):
        kind, location = OBJECT, value[5:]
        bucket, _, prefix = location.partition("/")
        if not _BUCKET.fullmatch(bucket):
            problems.append(f"{SOURCE_ENV}: s3://<bucket>/<prefix> names no bucket: {value}")
        if prefix:
            try:
                model_host.safe_name(prefix.rstrip("/"))
            except ValueError:
                problems.append(f"{SOURCE_ENV}: the prefix of {value} is not a plain path")
    elif value.startswith("host:"):
        kind, location = HOST, value[5:]
        if not location.startswith("/"):
            problems.append(f"{SOURCE_ENV}: host:<path> needs an absolute path on the hosts")
    else:
        kind, location = PATH, value.removeprefix("file://")
        if not location.startswith("/"):
            problems.append(
                f"{SOURCE_ENV} must be hf://<repo>, s3://<bucket>/<prefix>, host:<path> or an "
                f"absolute path on this workstation, not {value}"
            )
    if kind != HUB and revision is not None:
        problems.append(f"unset {REVISION_ENV}: only a hf:// source has a revision")
    if kind in (PATH, HOST):
        problems.extend(
            f"unset {name}: a path source reads no service"
            for name in (ENDPOINT_ENV, TOKEN_ENV)
            if env.get(name)
        )
    if kind != OBJECT and env.get(REGION_ENV):
        problems.append(f"unset {REGION_ENV}: only an s3:// source has a region")
    if endpoint is not None and kind in (HUB, OBJECT):
        try:
            endpoint = _endpoint(endpoint, ENDPOINT_ENV)
        except ValueError as error:
            problems.append(str(error))
    if not _REGION.fullmatch(region):
        problems.append(f"{REGION_ENV} must name a region, such as {DEFAULT_REGION}")
    if token_env is not None and kind in (HUB, OBJECT):
        if not _VARIABLE.fullmatch(token_env) or token_env.startswith("NARWHAL_"):
            problems.append(
                f"{TOKEN_ENV} must name a variable outside NARWHAL_ that holds the token, "
                "such as HF_TOKEN; every NARWHAL_ variable is a run input"
            )
        elif not env.get(token_env):
            problems.append(f"{TOKEN_ENV} names {token_env}, which is unset or empty")
        elif kind == OBJECT and len(env[token_env].split(":")) not in (2, 3):
            problems.append(
                f"{token_env} must hold <access key ID>:<secret access key>, with "
                ":<session token> after them for temporary credentials"
            )
    if problems:
        raise ValueError("; ".join(problems))
    return Source(kind, location, revision, endpoint, region, token_env)


def redact(text: str, token: str | None) -> str:
    """`text` with the token, and each part of an object storage token, replaced."""
    if not token:
        return text
    for secret in sorted({token, *token.split(":")}, key=len, reverse=True):
        if len(secret) >= 4:
            text = text.replace(secret, "[token]")
    return text


# HTTP.

Signer = Callable[[str, str, Mapping[str, str]], Mapping[str, str]]


@dataclass(frozen=True)
class _Remote:
    """One file of the source: its path in the tree, its size, and the URL that serves it."""

    path: str
    size: int
    url: str
    sha256: str | None = None
    git_sha1: str | None = None
    # The object's entity tag from the listing, which changes whenever the object does.
    etag: str | None = None

    def version(self) -> dict[str, Any]:
        """What names this version of the file at the source."""
        return {
            "size": self.size,
            "sha256": self.sha256,
            "git_sha1": self.git_sha1,
            "etag": self.etag,
        }

    def vouched(self) -> bool:
        """Whether the source names the version beyond its size, so a change shows."""
        return any(value is not None for value in (self.sha256, self.git_sha1, self.etag))


class _Records:
    """Each file's record: the source version it came from and, once whole, the SHA-256 of
    its bytes with the file status they were hashed at. Each record is its own file, so the
    download threads never write the same one."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, name: str) -> Path:
        return self.directory / (hashlib.sha256(name.encode()).hexdigest()[:32] + ".json")

    def read(self, name: str) -> dict[str, Any] | None:
        try:
            record = json.loads(self._path(name).read_text())
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and record.get("path") == name else None

    def write(self, name: str, version: Mapping[str, Any], digest: str | None, path: Path) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        status = _status(path) if digest is not None else None
        record = {"path": name, "source": dict(version), "sha256": digest, "status": status}
        target = self._path(name)
        temporary = target.with_name(f".{target.name}-{uuid.uuid4().hex}")
        temporary.write_text(json.dumps(record) + "\n")
        temporary.replace(target)

    def drop(self, name: str) -> None:
        self._path(name).unlink(missing_ok=True)

    def digest(self, name: str) -> str | None:
        record = self.read(name)
        return None if record is None else record.get("sha256")


def _status(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_size, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _digests(path: Path, size: int) -> tuple[str, str]:
    """The SHA-256 and the Git blob ID of the file at `path`, of `size` bytes."""
    content = hashlib.sha256()
    blob = hashlib.sha1(f"blob {size}\0".encode(), usedforsecurity=False)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(_CHUNK), b""):
            content.update(chunk)
            blob.update(chunk)
    return content.hexdigest(), blob.hexdigest()


def _listed(remote: _Remote, sha256: str, git_sha1: str) -> bool:
    """Whether the digests agree with every one the listing gives."""
    return (remote.sha256 is None or sha256 == remote.sha256) and (
        remote.git_sha1 is None or git_sha1 == remote.git_sha1
    )


class _Client:
    """HTTPS requests that send the credential only to the host it was issued for.

    A redirect to another host, as from the Hub to its content delivery network, goes there
    without the credential, so no third party receives it. The URL a redirect names may hold
    a signature of its own, so no message names it.
    """

    def __init__(self, signer: Signer | None, stop: threading.Event) -> None:
        self.signer = signer
        self.stop = stop
        self.context = ssl.create_default_context()

    @contextmanager
    def get(
        self, url: str, headers: Mapping[str, str] | None = None
    ) -> Iterator[http.client.HTTPResponse]:
        origin = urlsplit(url).netloc
        target = url
        for _ in range(_REDIRECTS + 1):
            parts = urlsplit(target)
            if parts.scheme == "http" and not _loopback(parts.hostname or ""):
                raise FetchError(f"{url} redirected to plain http")
            connection: http.client.HTTPConnection
            if parts.scheme == "https":
                connection = http.client.HTTPSConnection(
                    parts.netloc, timeout=_TIMEOUT_S, context=self.context
                )
            elif parts.scheme == "http":
                connection = http.client.HTTPConnection(parts.netloc, timeout=_TIMEOUT_S)
            else:
                raise FetchError(f"{url} redirected to a {parts.scheme or 'relative'} URL")
            request = {"User-Agent": "narwhal-model-fetch", **(headers or {})}
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            if self.signer is not None and parts.netloc == origin:
                request.update(self.signer(parts.netloc, path, request))
            try:
                connection.request("GET", path, headers=request)
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    response.read()
                    if not location:
                        raise FetchError(f"{url} redirected without a location")
                    target = urljoin(target, location)
                    continue
                yield response
                return
            except (OSError, http.client.HTTPException) as error:
                raise FetchError(f"GET {url}: {type(error).__name__}: {error}") from None
            finally:
                connection.close()
        raise FetchError(f"{url} redirected more than {_REDIRECTS} times")

    def json(self, url: str) -> Any:
        with self.get(url) as response:
            body = response.read(64 * 1024 * 1024)
            if response.status != 200:
                raise FetchError(f"GET {url} answered {response.status} {response.reason}")
        try:
            return json.loads(body)
        except ValueError:
            raise FetchError(f"GET {url} answered no JSON") from None

    def text(self, url: str) -> bytes:
        with self.get(url) as response:
            body = response.read(64 * 1024 * 1024)
            if response.status != 200:
                raise FetchError(f"GET {url} answered {response.status} {response.reason}")
        return body

    def download(self, remote: _Remote, destination: Path, records: _Records) -> None:
        """Download `remote` to `destination`, resuming the part an earlier fetch left of the
        same source version. A cached file stays only while it holds the source's version."""
        version = remote.version()
        record = records.read(remote.path)
        if destination.is_file():
            if _holds(remote, destination, record, records):
                return
            destination.unlink()
        part = destination.with_name(destination.name + _PART)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        resumable = (
            remote.vouched()
            and record is not None
            and record.get("source") == version
            and record.get("sha256") is None
        )
        if part.is_file() and (not resumable or part.stat().st_size > remote.size):
            # The part may hold the bytes of another version, which a resume would splice.
            part.unlink()
        offset = part.stat().st_size if part.is_file() else 0
        if offset == 0:
            records.write(remote.path, version, None, part)
        if offset < remote.size or remote.size == 0:
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            if offset and remote.etag is not None:
                # An object that changed since the listing answers whole instead.
                headers["If-Range"] = remote.etag
            with self.get(remote.url, headers) as response:
                if response.status == 206 and offset:
                    resumed = re.match(r"bytes (\d+)-", response.getheader("Content-Range", ""))
                    if not resumed or int(resumed[1]) != offset:
                        raise FetchError(f"GET {remote.url} resumed at another offset")
                    mode = "ab"
                elif response.status == 200:
                    mode = "wb"
                elif response.status == 416 and offset == remote.size:
                    mode = ""
                else:
                    raise FetchError(
                        f"GET {remote.url} answered {response.status} {response.reason}"
                    )
                if mode:
                    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, mode) as output:
                        if mode == "wb":
                            output.truncate(0)
                        while chunk := response.read(_CHUNK):
                            if self.stop.is_set():
                                raise FetchError("the fetch was stopped")
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
        size = part.stat().st_size
        if size != remote.size:
            raise FetchError(
                f"{remote.path}: the source sent {size} of {remote.size} bytes; fetch again "
                "to resume"
            )
        sha256, git_sha1 = _digests(part, remote.size)
        if not _listed(remote, sha256, git_sha1):
            part.unlink()
            records.drop(remote.path)
            raise FetchError(f"{remote.path}: the downloaded file differs from the listed one")
        os.replace(part, destination)
        records.write(remote.path, version, sha256, destination)


def _holds(
    remote: _Remote, path: Path, record: Mapping[str, Any] | None, records: _Records
) -> bool:
    """Whether the cached file at `path` holds the version of `remote` the source lists.

    A record of the same version vouches for the bytes while the file keeps the status they
    were hashed at, or still hashes to them. Without one, the listing's digests decide.
    """
    if path.stat().st_size != remote.size:
        return False
    if record is not None and record.get("source") == remote.version() and record.get("sha256"):
        if record.get("status") == _status(path):
            return True
        sha256, _ = _digests(path, remote.size)
        if sha256 == record["sha256"]:
            records.write(remote.path, remote.version(), sha256, path)
            return True
        return False
    if remote.sha256 is None and remote.git_sha1 is None:
        return False
    sha256, git_sha1 = _digests(path, remote.size)
    if not _listed(remote, sha256, git_sha1):
        return False
    records.write(remote.path, remote.version(), sha256, path)
    return True


# The Hub.


def hub_head(location: str, token: str | None, endpoint: str | None = None) -> str:
    """The full commit hash `main` of the Hub repository `location` names now, which
    `narwhal deploy init` pins, since a branch can move."""
    client = _Client(_hub_signer(token) if token else None, threading.Event())
    repo = quote(location, safe="/")
    try:
        info = client.json(f"{endpoint or HUB_ENDPOINT}/api/models/{repo}/revision/main")
    except FetchError as error:
        raise FetchError(redact(str(error), token)) from None
    sha = info.get("sha") if isinstance(info, dict) else None
    if not isinstance(sha, str) or not _COMMIT.fullmatch(sha):
        raise FetchError(f"hf://{location} names no commit for main")
    return sha


def _hub(source: Source, client: _Client) -> list[_Remote]:
    endpoint = source.endpoint or HUB_ENDPOINT
    assert source.revision is not None
    repo = quote(source.location, safe="/")
    info = client.json(f"{endpoint}/api/models/{repo}/revision/{source.revision}?blobs=true")
    if not isinstance(info, dict) or info.get("sha") != source.revision:
        raise FetchError(
            f"hf://{source.location} has no commit {source.revision}; name a full commit hash"
        )
    files = []
    for sibling in info.get("siblings") or []:
        name = str(sibling.get("rfilename", ""))
        model_host.safe_name(name)
        lfs = sibling.get("lfs") or {}
        size = lfs.get("size", sibling.get("size"))
        if not isinstance(size, int) or size < 0:
            raise FetchError(f"hf://{source.location}: the Hub lists no size for {name}")
        sha256 = lfs.get("sha256") if lfs else None
        blob = None if lfs else sibling.get("blobId")
        if sha256 is not None and not _SHA256.fullmatch(str(sha256)):
            raise FetchError(f"hf://{source.location}: the Hub lists a bad SHA-256 for {name}")
        files.append(
            _Remote(
                name,
                size,
                f"{endpoint}/{repo}/resolve/{source.revision}/{quote(name)}",
                sha256=sha256,
                git_sha1=blob,
            )
        )
    return files


def _hub_signer(token: str) -> Signer:
    def sign(host: str, path: str, headers: Mapping[str, str]) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {token}"}

    return sign


# Object storage.


def _bucket_url(source: Source) -> tuple[str, str]:
    """The bucket's URL and the key prefix of the tree, which ends with `/` unless empty."""
    bucket, _, prefix = source.location.partition("/")
    prefix = prefix.strip("/")
    prefix = prefix + "/" if prefix else ""
    if source.endpoint:
        return f"{source.endpoint}/{bucket}", prefix
    if "." in bucket:
        return f"https://s3.{source.region}.amazonaws.com/{bucket}", prefix
    return f"https://{bucket}.s3.{source.region}.amazonaws.com", prefix


def sigv4(
    *,
    access_key: str,
    secret_key: str,
    region: str,
    host: str,
    path: str,
    headers: Mapping[str, str],
    now: datetime.datetime,
    session_token: str | None = None,
    signed: Sequence[str] = (),
) -> dict[str, str]:
    """The headers that sign a GET request to S3 with AWS Signature Version 4.

    `path` is the request target as sent, percent-encoded. `signed` names request headers to
    sign beyond the host, date and payload headers.
    """
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    day = stamp[:8]
    added = {"x-amz-content-sha256": _EMPTY_SHA256, "x-amz-date": stamp}
    if session_token:
        added["x-amz-security-token"] = session_token
    lowered = {name.lower(): value for name, value in headers.items()}
    canonical = {"host": host, **added, **{name: lowered[name] for name in signed}}
    names = sorted(canonical)
    # `path` is the request target as sent, so each part is decoded and encoded once again.
    raw_path, _, raw_query = path.partition("?")
    query = sorted(
        (quote(unquote(name), safe="-_.~"), quote(unquote(value), safe="-_.~"))
        for name, _, value in (item.partition("=") for item in raw_query.split("&") if item)
    )
    request = "\n".join(
        [
            "GET",
            quote(unquote(raw_path), safe="/-_.~"),
            "&".join(f"{name}={value}" for name, value in query),
            "".join(f"{name}:{canonical[name].strip()}\n" for name in names),
            ";".join(names),
            _EMPTY_SHA256,
        ]
    )
    scope = f"{day}/{region}/s3/aws4_request"
    text = "\n".join(
        ["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()]
    )
    key = ("AWS4" + secret_key).encode()
    for part in (day, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
    added["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return added


def _object_signer(token: str, region: str) -> Signer:
    access_key, secret_key, *session = token.split(":")

    def sign(host: str, path: str, headers: Mapping[str, str]) -> Mapping[str, str]:
        return sigv4(
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            host=host,
            path=path,
            headers=headers,
            now=datetime.datetime.now(datetime.UTC),
            session_token=session[0] if session else None,
        )

    return sign


def _objects(source: Source, client: _Client) -> list[_Remote]:
    base, prefix = _bucket_url(source)
    files = []
    token = ""
    while True:
        query = {"list-type": "2", "prefix": prefix}
        if token:
            query["continuation-token"] = token
        body = client.text(f"{base}/?{urlencode(sorted(query.items()), quote_via=quote)}")
        try:
            root = ElementTree.fromstring(body)
        except ElementTree.ParseError:
            raise FetchError(f"s3://{source.location}: the listing is no XML") from None
        for item in root.iter(f"{_S3}Contents"):
            name = item.findtext(f"{_S3}Key") or ""
            size = item.findtext(f"{_S3}Size") or ""
            etag = item.findtext(f"{_S3}ETag") or None
            if name.endswith("/"):
                continue
            relative = name[len(prefix) :]
            model_host.safe_name(relative)
            if not size.isdigit():
                raise FetchError(f"s3://{source.location}: the listing gives no size for {name}")
            if etag is not None and not re.fullmatch(r'(W/)?"[\x21\x23-\x7e]*"', etag):
                raise FetchError(f"s3://{source.location}: the listing gives a bad ETag for {name}")
            files.append(_Remote(relative, int(size), f"{base}/{quote(name)}", etag=etag))
        if root.findtext(f"{_S3}IsTruncated") != "true":
            break
        token = root.findtext(f"{_S3}NextContinuationToken") or ""
        if not token:
            raise FetchError(f"s3://{source.location}: a truncated listing names no next page")
    return files


# The fetch.


def _inspect(root: Path) -> dict[str, Any]:
    try:
        return dict(checkpoint.inspect_checkpoint(root))
    except (OSError, ValueError) as error:
        raise FetchError(f"the tree at {root} is no checkpoint: {error}") from None


def _verify(
    root: Path, expected: str | None, manifest: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The manifest of the tree at `root`, refused unless its digest is `expected`, when
    given."""
    manifest = dict(manifest) if manifest is not None else _inspect(root)
    if expected is not None and manifest["model_tree_sha256"] != expected:
        raise FetchError(
            f"the tree's digest {manifest['model_tree_sha256']} differs from "
            f"NARWHAL_MODEL_TREE_SHA256 {expected}; check the source and revision, and set "
            "NARWHAL_MODEL_TREE_SHA256 only to the digest of a tree you trust"
        )
    return manifest


def _fetched(directory: Path, expected: str | None) -> dict[str, Any] | None:
    """The manifest of a cached tree whose digest matched `expected`, or any digest when
    `expected` is None, and whose files kept the status they had then, which shows no file
    changed without reading one."""
    try:
        manifest = json.loads((directory / _FETCHED).read_text())
        if expected in (None, manifest["model_tree_sha256"]) and manifest[
            "status_sha256"
        ] == checkpoint.checkpoint_status(directory / "tree"):
            return dict(manifest)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


@contextmanager
def _locked(directory: Path) -> Iterator[None]:
    fd = os.open(directory / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FetchError(f"another fetch holds {directory}; wait for it to end") from None
        yield
    finally:
        os.close(fd)


def _prune(tree: Path, keep: set[str]) -> None:
    """Remove every file under `tree` the source does not list, and the emptied directories."""
    for path in sorted(tree.rglob("*"), reverse=True):
        relative = path.relative_to(tree).as_posix()
        if path.is_dir() and not path.is_symlink():
            if not any(path.iterdir()):
                path.rmdir()
        elif relative not in keep and not (
            relative.endswith(_PART) and relative.removesuffix(_PART) in keep
        ):
            path.unlink()


def fetch(
    source: Source,
    token: str | None,
    cache: Path,
    expected: str | None,
    *,
    announce: Callable[[str], None] = lambda line: None,
    stop: threading.Event | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Fetch the tree of `source` and return its directory and manifest.

    A hub or object storage tree lands in `cache/<source key>/tree`; a workstation path is used
    where it is. Either way the tree's digest must equal `expected`. With `expected` None, as
    `narwhal deploy init` fetches a tree to learn its digest, any digest is kept and returned in
    the manifest.
    """
    stop = stop or threading.Event()
    try:
        if source.kind == PATH:
            root = Path(source.location)
            return root, _verify(root, expected)
        if source.kind not in (HUB, OBJECT):
            raise FetchError(f"{source.describe()} is not a source this machine fetches")
        directory = cache / source.key()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        tree = directory / "tree"
        with _locked(directory):
            if (kept := _fetched(directory, expected)) is not None:
                announce(f"model: the cache holds the tree of {source.describe()}")
                return tree, kept
            if source.kind == HUB:
                client = _Client(_hub_signer(token) if token else None, stop)
                files = _hub(source, client)
            else:
                signer = _object_signer(token, source.region) if token else None
                client = _Client(signer, stop)
                files = _objects(source, client)
            if not files:
                raise FetchError(f"{source.describe()} holds no files")
            if len({remote.path for remote in files}) != len(files):
                raise FetchError(f"{source.describe()} lists a file twice")
            tree.mkdir(mode=0o700, exist_ok=True)
            records = _Records(directory / _RECORDS)
            _prune(tree, {remote.path for remote in files})
            announce(f"model: fetching {len(files)} files from {source.describe()}")
            _download_all(client, files, tree, records, stop)
            _prune(tree, {remote.path for remote in files})
            manifest = _inspect(tree)
            if expected is not None and manifest["model_tree_sha256"] != expected:
                again = _suspect(files, manifest, records)
                if again:
                    announce(
                        f"model: the tree's digest differs; fetching {len(again)} files again "
                        "whose bytes the source does not vouch for"
                    )
                    for remote in again:
                        tree.joinpath(*PurePosixPath(remote.path).parts).unlink(missing_ok=True)
                        records.drop(remote.path)
                    _download_all(client, again, tree, records, stop)
                    manifest = _inspect(tree)
            manifest = _verify(tree, expected, manifest)
            record = directory / _FETCHED
            temporary = record.with_name(f".{record.name}-{uuid.uuid4().hex}")
            temporary.write_text(json.dumps(manifest) + "\n")
            temporary.replace(record)
            announce(
                f"model: fetched {manifest['bytes_verified']} bytes, tree digest "
                + ("matches" if expected is not None else manifest["model_tree_sha256"])
            )
        return tree, manifest
    except FetchError as error:
        raise FetchError(redact(str(error), token)) from None
    except (OSError, ValueError) as error:
        raise FetchError(redact(f"{type(error).__name__}: {error}", token)) from None


def _suspect(
    files: Sequence[_Remote], manifest: Mapping[str, Any], records: _Records
) -> list[_Remote]:
    """The files of a tree whose digest differs that may be the cause: each whose bytes differ
    from its record, and each whose source names no version beyond its size."""
    hashed = {row["path"]: row["sha256"] for row in manifest["files"]}
    return [
        remote
        for remote in files
        if not remote.vouched()
        or (remote.path in hashed and records.digest(remote.path) != hashed[remote.path])
    ]


def _download_all(
    client: _Client,
    files: Sequence[_Remote],
    tree: Path,
    records: _Records,
    stop: threading.Event,
) -> None:
    pool = ThreadPoolExecutor(max_workers=_WORKERS)
    futures = [
        pool.submit(
            client.download, remote, tree.joinpath(*PurePosixPath(remote.path).parts), records
        )
        for remote in files
    ]
    try:
        for future in futures:
            future.result()
    except BaseException:
        stop.set()
        raise
    finally:
        pool.shutdown(cancel_futures=True)


# The tree a stage sends a host.


def send_tree(root: Path, manifest: Mapping[str, Any], output: IO[bytes]) -> None:
    """Write the files `manifest` lists under `root` to `output` as one tar stream."""
    with tarfile.open(fileobj=output, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for row in manifest["files"]:
            info = tarfile.TarInfo(row["path"])
            info.size = row["size"]
            info.mode = 0o644
            with (root / row["path"]).open("rb") as stream:
                tar.addfile(info, stream)


def request(action: str, model_dir: str, tree: str, **extra: str) -> bytes:
    """The first line `model_host` reads: the action, the directory and `checkpoint.py`."""
    document = {
        "action": action,
        "model_dir": model_dir,
        "tree_sha256": tree,
        "checkpoint": Path(checkpoint.__file__).read_text(),
        **extra,
    }
    return json.dumps(document).encode() + b"\n"


HOST_SCRIPT = Path(model_host.__file__).read_text()


# The Kubernetes model Job.


def volume(spec: Mapping[str, Any], root: Path, token: str | None) -> dict[str, Any]:
    """Stage the tree `spec` names at `root`, the model volume, and return what was done.

    The files download under `root/.cache/huggingface/narwhal/`, which the tree digest leaves
    out, and are linked into place once their digest matches. A tree in place that already
    matches is kept.
    """
    expected = str(spec["tree_sha256"])
    fields = dict(spec["source"])
    source = Source(**fields)
    cache = root / ".cache" / "huggingface" / "narwhal"
    cache.mkdir(parents=True, exist_ok=True)
    if (status := model_host.staged(checkpoint, root, expected)) is not None:
        return {"tree_sha256": expected, "status_sha256": status, "action": "kept"}
    tree, manifest = fetch(source, token, cache, expected, announce=print)
    status = model_host.promote(checkpoint, tree, manifest, root)
    shutil.rmtree(tree.parent)
    return {"tree_sha256": expected, "status_sha256": status, "action": "staged"}


def source_fields(found: Source) -> dict[str, Any]:
    return asdict(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m narwhal.deployment.model_fetch")
    actions = parser.add_subparsers(dest="action", required=True)
    action = actions.add_parser("volume", help="stage the checkpoint in the model volume")
    action.add_argument("--spec", type=Path, required=True, help="the stage's request")
    action.add_argument("--root", type=Path, default=Path("/model"))
    action.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    token = os.environ.get(JOB_TOKEN) or None
    try:
        result = volume(json.loads(args.spec.read_text()), args.root, token)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"{FAILURE}{redact(str(error), token)}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.out.with_name(f".{args.out.name}-{uuid.uuid4().hex}")
    temporary.write_text(json.dumps(result) + "\n")
    temporary.replace(args.out)
    print(f"model: {result['action']} the tree {result['tree_sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
