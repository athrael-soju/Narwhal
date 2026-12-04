"""Downloads of the engine builds and model files pinned by a dev template."""

from __future__ import annotations

import http.client
import json
import platform
import shutil
import sys
import tarfile
import urllib.request
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from narwhal.files import digest

from .template import starts_directly

AUTO = "auto"
NO_ACCELERATOR = "none"
MODEL_URL = "https://huggingface.co/{repository}/resolve/{revision}/{filename}"
FETCH_TIMEOUT_S = 60
BLOCK = 1024 * 1024
Fetch = Callable[[str, Path], None]


def templates() -> dict[str, dict]:
    """Installed direct-start templates by lower-case model name, with the default first."""
    found = {}
    for entry in resources.files("narwhal.dev").iterdir():
        if entry.name.endswith(".json"):
            document = json.loads(entry.read_text())
            if (
                document.get("schema") == "narwhal.dev-template"
                and starts_directly(document)
                and "engine" in document
            ):
                found[document["model"]["served_name"].lower()] = document
    return dict(sorted(found.items(), key=lambda item: (not item[1].get("setup_default"), item[0])))


def fetch(url: str, path: Path) -> None:
    """Download an HTTPS URL to a file and print the progress to stderr."""
    if not url.startswith("https://"):
        raise ValueError(f"narwhal downloads pinned files over https only: {url}")
    request = urllib.request.Request(  # noqa: S310
        url, headers={"User-Agent": "narwhal-dev-download"}
    )
    partial = path.with_name(path.name + ".part")
    try:
        with (
            urllib.request.urlopen(  # noqa: S310
                request, timeout=FETCH_TIMEOUT_S
            ) as response,
            partial.open("wb") as output,
        ):
            total = int(response.headers.get("Content-Length") or 0)
            done = shown = 0
            for block in iter(lambda: response.read(BLOCK), b""):
                output.write(block)
                done += len(block)
                if total and done * 10 // total > shown:
                    shown = done * 10 // total
                    print(f"  {path.name}: {shown * 10}% of {total >> 20} MiB", file=sys.stderr)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def _asset(url: str, path: Path, sha256: str, get: Fetch) -> bool:
    """Download a file unless its copy matches the pinned digest, and return whether it did."""
    if path.is_file() and digest(path) == sha256:
        return False
    print(f"downloading {path.name}", file=sys.stderr)
    try:
        get(url, path)
    except http.client.HTTPException as exc:
        raise OSError(f"download of {path.name} failed: {exc!r}") from exc
    found = digest(path)
    if found != sha256:
        path.unlink()
        raise ValueError(f"{path.name} SHA-256 {found} differs from the pinned {sha256}")
    return True


def _build(engine: dict, accelerator: str) -> str:
    """Name of the engine build for an accelerator, detected from the host for `auto`."""
    known = engine["builds"]
    if accelerator == AUTO:
        detected = [
            name
            for name, build in known.items()
            if any(Path(path).exists() for path in build.get("detect", []))
        ]
        accelerator = detected[0] if detected else NO_ACCELERATOR
    if accelerator not in known:
        raise ValueError(
            f"the template pins no {accelerator} engine build; it pins {', '.join(sorted(known))}"
        )
    return accelerator


def _engine(engine: dict, name: str, assets: Path, get: Fetch) -> tuple[Path, list[str]]:
    """Download and unpack an engine build, and return its binary and the archives downloaded."""
    machine = platform.machine()
    archives = engine["builds"][name].get(machine)
    if not archives:
        raise ValueError(f"the template pins no {name} engine build for {machine}")
    downloaded = [
        archive["name"]
        for archive in archives
        if _asset(
            engine["url"].format(name=archive["name"]),
            assets / archive["name"],
            archive["sha256"],
            get,
        )
    ]
    target = assets / f"engine-{name}"
    marker = target / ".extracted"
    expected = json.dumps([archive["sha256"] for archive in archives])
    if not marker.is_file() or marker.read_text() != expected:
        staging = assets / f"engine-{name}.partial"
        for stale in (target, staging):
            shutil.rmtree(stale, ignore_errors=True)
        for archive in archives:
            try:
                with tarfile.open(assets / archive["name"]) as bundle:
                    bundle.extractall(staging, filter="data")
            except tarfile.TarError as exc:
                raise ValueError(f"{archive['name']} cannot be unpacked: {exc}") from exc
        (staging / ".extracted").write_text(expected)
        staging.rename(target)
    binaries = [path for path in target.rglob(engine["binary"]) if path.is_file()]
    if len(binaries) != 1:
        raise ValueError(
            f"the {name} engine build holds {len(binaries)} files named {engine['binary']}"
        )
    binary = binaries[0]
    for library in sorted([*target.rglob("*.so*"), *target.rglob("*.dylib")]):
        beside = binary.parent / library.name
        if (
            library.is_file()
            and library.parent != binary.parent
            and not (beside.is_symlink() or beside.exists())
        ):
            beside.symlink_to(library)
    return binary, downloaded


def hub_snapshot(repository: str, revision: str) -> Path:
    """Path of a model revision in the Hugging Face cache."""
    hub = Path.home() / ".cache/huggingface/hub"
    return hub / ("models--" + repository.replace("/", "--")) / "snapshots" / revision


def pinned_tree(
    repository: str, revision: str, files: dict[str, str], assets: Path, get: Fetch
) -> tuple[Path, list[str]]:
    """Directory that holds the pinned files of a model revision, and the files downloaded."""
    cached = hub_snapshot(repository, revision)
    if all(
        (cached / name).is_file() and digest(cached / name) == sha for name, sha in files.items()
    ):
        return cached, []
    directory = assets / f"{repository.replace('/', '--')}-{revision}"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    downloaded = []
    for name, sha256 in files.items():
        url = MODEL_URL.format(repository=repository, revision=revision, filename=name)
        if _asset(url, directory / name, sha256, get):
            downloaded.append(name)
    return directory, downloaded


def direct_engine(
    spec: dict, accelerator: str | None, assets: Path, get: Fetch = fetch
) -> tuple[str, Path, list[str]]:
    """Engine build name, binary path and downloaded archives of a direct-start template."""
    if not sys.platform.startswith(("linux", "darwin")):
        raise ValueError("the local target runs on Linux, macOS, and Windows under WSL2")
    if not hasattr(tarfile, "data_filter"):
        raise ValueError("the local target requires Python 3.11.4 or later")
    build = _build(spec["engine"], accelerator or AUTO)
    binary, downloaded = _engine(spec["engine"], build, assets, get)
    return build, binary, downloaded


def direct_model(spec: dict, assets: Path, get: Fetch = fetch) -> tuple[Path, list[str]]:
    """Model file path of the template, and the file name when the file was downloaded."""
    pinned = spec["model"]
    path = assets / pinned["filename"]
    return path, [pinned["filename"]] if _asset(
        MODEL_URL.format(**pinned), path, pinned["sha256"], get
    ) else []
