"""Runner of one gate command in a cluster, with its inputs archive and returned files."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

FILE = "narwhal-file "
FILE_GZ = "narwhal-file-gz "
MANIFEST = "narwhal-manifest "
CAUSE = "narwhal-gate: "
INPUTS = "inputs.tar.gz"
KEEP_ENV = "NARWHAL_GATE_KEEP"


def unpack(archive: Path, into: Path) -> None:
    """Unpack an inputs archive into a new directory."""
    into.mkdir(mode=0o700, parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            parts = PurePosixPath(member.name).parts
            if (
                member.name.startswith("/")
                or ".." in parts
                or not (member.isfile() or member.isdir())
            ):
                raise ValueError(f"the inputs hold the unsafe entry {member.name!r}")
            target = into.joinpath(*parts)
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = tar.extractfile(member)
            assert source is not None
            target.write_bytes(source.read())
            target.chmod(member.mode & 0o755)


def pack(files: dict[str, bytes], modes: dict[str, int] | None = None) -> bytes:
    """Reproducible gzip tar archive of files."""
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = (modes or {}).get(name, 0o600)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def returned(names: list[str]) -> dict[str, Path]:
    """Existing files named by NAME=PATH items, with every file of a named tree."""
    found: dict[str, Path] = {}
    for item in names:
        name, _, path = item.partition("=")
        source = Path(path)
        if name.endswith("/"):
            if source.is_dir():
                for file in sorted(p for p in source.rglob("*") if p.is_file()):
                    found[name + file.relative_to(source).as_posix()] = file
        elif source.is_file():
            found[name] = source
    return found


def emit(files: dict[str, bytes]) -> None:
    """Print files as narwhal-file-gz lines, followed by their manifest."""
    manifest = {}
    for name, data in sorted(files.items()):
        packed = gzip.compress(data, compresslevel=6, mtime=0)
        print(FILE_GZ + name + " " + base64.b64encode(packed).decode(), flush=True)
        manifest[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    print(MANIFEST + json.dumps(manifest, sort_keys=True), flush=True)


def run(inputs: Path | None, into: Path | None, names: list[str], command: list[str]) -> int:
    """Run a gate command on its unpacked inputs and print the files it returns."""
    if inputs is not None and into is not None:
        unpack(inputs, into)
    status = subprocess.run(command, stdout=sys.stderr, check=False).returncode
    files = {name: path.read_bytes() for name, path in returned(names).items()}
    if keep := os.environ.get(KEEP_ENV):
        for name, data in files.items():
            target = Path(keep, "files", *PurePosixPath(name).parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_bytes(data)
    emit(files)
    if status:
        print(f"{CAUSE}{command[0]} exited with status {status}", file=sys.stderr, flush=True)
    return status


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the gate runner."""
    parser = argparse.ArgumentParser(
        prog="python -m narwhal.deployment.kubernetes_gate",
        description="Run one gate command in a cluster Job and print the files it returns.",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    description = (
        "Unpack the inputs archive, run one gate command and print the files it returns. Each "
        "file is one narwhal-file-gz line, and a narwhal-manifest line with the digest and size "
        "of each file follows. The exit status is the status of the gate command."
    )
    action = actions.add_parser("run", help=description, description=description)
    action.add_argument(
        "--inputs", type=Path, help="inputs archive, a gzip tar file. Applies with --into"
    )
    action.add_argument(
        "--into",
        type=Path,
        help="directory to create and unpack the inputs into. It must not exist. Applies with "
        "--inputs",
    )
    action.add_argument(
        "--return",
        dest="names",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="name and path of a file to return. A name that ends with / returns every file "
        "under the directory at the path. A path that does not exist returns nothing",
    )
    action.add_argument(
        "command", nargs=argparse.REMAINDER, help="gate command and its arguments, after --"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the gate command named on the command line."""
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("name the command after --")
    os.umask(0o077)
    return run(args.inputs, args.into, args.names, command)


if __name__ == "__main__":
    sys.exit(main())
