"""The evidence of an earlier run directory, which a new run copies for a reusable stage.

A stage the graph marks `reusable` may take an earlier run's evidence instead of running. This
needs two matches: every digest that reruns the stage matches the earlier run's record, and
the hosts' fingerprints match. The runner only reads the earlier run, the source. It checks
the source's directory as `status` does. It reads each file it copies once, checks it against
the digest, size and mode that the source record keeps under the source's own salt, and writes
the file from those bytes.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import run_record
from .run_record import PASSED

# Reads one file a passed stage recorded: `read(stage_key, path)`, with `path` relative to the
# stage's attempt directory. It raises `Unverified` for a file that differs from its record, and
# `Undecided` in a plan for a stage that would run first.
Read = Callable[[str, str], bytes]
# A target's host fingerprints: a value per name, such as `host_fingerprint[engine-1]`, read
# from the recorded evidence of one run.
Fingerprint = Callable[[Read], Mapping[str, Any]]


def host_fingerprint(observed: Mapping[str, Any]) -> dict[str, Any]:
    """Return the fingerprint of an engine host from its discovery record.

    It is what the record holds of the host: its hostname, GPU runtime, GPUs and device nodes,
    the GPU and compute driver versions and HCA firmware that `driver_identity` reads, and its
    fabric interface's name, link type, hardware address, MTU and addresses. It leaves out an
    address's lifetimes, because they count down. A record written before discovery read the
    drivers holds none, which differs from any version a newer record holds.
    """
    drivers = observed.get("drivers") or {}
    return {
        "hostname": observed.get("hostname"),
        "runtime": observed.get("runtime"),
        "gpus": observed.get("gpus"),
        "devices": observed.get("common_devices"),
        "gpu_driver": drivers.get("gpu_driver"),
        "compute_driver": drivers.get("compute_driver"),
        "hca_firmware": drivers.get("hca_firmware"),
        "interfaces": [
            {
                "name": interface.get("ifname"),
                "link_type": interface.get("link_type"),
                "address": interface.get("address"),
                "mtu": interface.get("mtu"),
                "addresses": sorted(
                    f"{entry.get('family')} {entry.get('local')}/{entry.get('prefixlen')}"
                    for entry in interface.get("addr_info", [])
                ),
            }
            for interface in observed.get("interfaces") or []
        ],
    }


class Unverified(ValueError):
    """A recorded file is missing, or differs from the digest, size or mode its record keeps."""


class Undecided(LookupError):
    """A plan reads a fingerprint from a stage that has not passed, or would run again."""


@dataclass(frozen=True)
class Evidence:
    """One verified file of a source attempt.

    It holds its path in the attempt directory, its bytes and its mode.
    """

    path: str
    data: bytes
    mode: int


@dataclass(frozen=True)
class Check:
    """How one stage instance compares with the source run's record of it.

    `mismatches` names each difference that blocks reuse. `pending` names, in a plan, the facts
    and fingerprints this run decides only once earlier stages run. `digests` holds each
    compared digest that matched, as this run records it: an input or a fingerprint keyed under
    this run's salt, and a product's `sha256:` digest.
    """

    run_id: str
    run: str
    mismatches: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    digests: Mapping[str, str] = field(default_factory=dict)

    @property
    def reusable(self) -> bool:
        return not self.mismatches and not self.pending


def verified(directory: Path, salt: bytes, output: Mapping[str, Any]) -> Evidence:
    """Read one output a run record lists, from that run's directory, and check it.

    The path stays inside `directory`, through no symbolic link, and the file must hold the
    keyed digest, size and mode the record gives. `Evidence.path` is the record's path.
    """
    relative = PurePosixPath(output["path"])
    path = directory / relative
    root = directory.resolve()
    if not path.parent.resolve().is_relative_to(root):
        raise Unverified(f"{relative} lies outside {directory}")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Unverified(f"{relative} cannot be read: {error.strerror}") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Unverified(f"{relative} is not a regular file")
        data = stream.read()
    mode = stat.S_IMODE(info.st_mode)
    digest = run_record.keyed(salt, "sha256:" + hashlib.sha256(data).hexdigest())
    if len(data) != output["size"] or f"{mode:04o}" != output["mode"]:
        raise Unverified(f"{relative} changed size or mode")
    if digest != output["hmac_sha256"]:
        raise Unverified(f"{relative} changed")
    return Evidence(str(relative), data, mode)


def write(directory: Path, files: Sequence[Evidence]) -> None:
    """Write each of `files` into the new `directory`, from its verified bytes, at its mode.

    `directory` must not exist yet. A copy that ends part way leaves a directory no later
    copy writes into, so it is never resumed. No file is written over, and none through a
    symbolic link.
    """
    for item in files:
        relative = PurePosixPath(item.path)
        if relative.is_absolute() or ".." in relative.parts:
            raise Unverified(f"{relative} lies outside the attempt directory")
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700)
    for item in files:
        path = directory / item.path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
            stream.write(item.data)
            os.fchmod(stream.fileno(), item.mode)


def read_output(directory: Path, salt: bytes, entry: Mapping[str, Any], path: str) -> bytes:
    """Return the verified bytes of `path`, relative to the attempt directory of `entry`."""
    wanted = str(PurePosixPath(entry["directory"], path))
    output = next((output for output in entry["outputs"] if output["path"] == wanted), None)
    if output is None:
        raise Unverified(f"{wanted} is not a recorded output")
    return verified(directory, salt, output).data


class Source:
    """An earlier run directory whose record and evidence a reusable stage may copy.

    The caller checks the directory with `runner.check_directory` first. The record must be of
    the same target, and the directory must hold its salt, so each digest can be checked.
    """

    def __init__(self, directory: Path, target: str) -> None:
        self.directory = directory.resolve()
        if not (self.directory / run_record.RECORD).is_file():
            raise ValueError(f"{directory} holds no run record to reuse")
        self.record = run_record.read(self.directory)
        if self.record["target"] != target:
            raise ValueError(f"{directory} holds a {self.record['target']} run, not a {target} run")
        salt = run_record.find_salt(self.directory)
        if salt is None:
            raise ValueError(f"{directory} holds no {run_record.SALT} to check its digests with")
        self.salt = salt
        # A digest an earlier runner left unkeyed is keyed here, in memory only.
        run_record.key_digests(self.record, salt, set(self.record["inputs"]))
        self.run_id: str = self.record["run_id"]

    def entry(self, name: str) -> Mapping[str, Any] | None:
        """Return the source's record of a stage instance."""
        found: Mapping[str, Any] | None = self.record["stages"].get(name)
        return found

    def read(self, name: str, path: str) -> bytes:
        """Return a verified file of a passed stage instance of the source. See `Read`."""
        entry = self.entry(name)
        if entry is None or entry["status"] != PASSED:
            raise Unverified(f"{name} has not passed in run {self.run_id}")
        return read_output(self.directory, self.salt, entry, path)

    def evidence(self, entry: Mapping[str, Any]) -> tuple[Evidence, ...]:
        """Return every verified file a passed source attempt wrote, with paths in its directory."""
        attempt = PurePosixPath(entry["directory"])
        files = []
        for output in entry["outputs"]:
            relative = PurePosixPath(output["path"])
            if attempt not in relative.parents:
                raise Unverified(f"{relative} lies outside {attempt}")
            found = verified(self.directory, self.salt, output)
            files.append(Evidence(str(relative.relative_to(attempt)), found.data, found.mode))
        return tuple(files)
