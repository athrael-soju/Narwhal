"""Verified reuse of the stage outputs of an earlier run."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ..pipeline import run_record
from ..pipeline.run_record import PASSED

Read = Callable[[str, str], bytes]
Fingerprint = Callable[[Read], Mapping[str, Any]]


def host_fingerprint(observed: Mapping[str, Any]) -> dict[str, Any]:
    """Hardware, driver and interface facts of a host that outputs must share to be reused."""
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
    """Recorded output that fails verification against its run record."""

    pass


class Undecided(LookupError):
    """Reuse decision that waits for a stage of the current run."""

    pass


@dataclass(frozen=True)
class Evidence:
    """One verified output file with its path, content and mode."""

    path: str
    data: bytes
    mode: int


@dataclass(frozen=True)
class Check:
    """Result of comparing a stage with its record in an earlier run."""

    run_id: str
    run: str
    mismatches: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    digests: Mapping[str, str] = field(default_factory=dict)

    @property
    def reusable(self) -> bool:
        """Whether the earlier outputs match with nothing pending."""
        return not self.mismatches and not self.pending


def verified(directory: Path, salt: bytes, output: Mapping[str, Any]) -> Evidence:
    """Recorded output read from a run directory after its size, mode and keyed digest match."""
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
    """Write evidence files into a new attempt directory."""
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
    """Verified content of one recorded output of a stage."""
    wanted = str(PurePosixPath(entry["directory"], path))
    output = next((output for output in entry["outputs"] if output["path"] == wanted), None)
    if output is None:
        raise Unverified(f"{wanted} is not a recorded output")
    return verified(directory, salt, output).data


class Source:
    """Earlier run of the same target whose stage outputs can be reused."""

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
        run_record.key_digests(self.record, salt, set(self.record["inputs"]))
        self.run_id: str = self.record["run_id"]

    def entry(self, name: str) -> Mapping[str, Any] | None:
        """Record of a stage in the earlier run."""
        found: Mapping[str, Any] | None = self.record["stages"].get(name)
        return found

    def read(self, name: str, path: str) -> bytes:
        """Verified content of an output of a passed stage."""
        entry = self.entry(name)
        if entry is None or entry["status"] != PASSED:
            raise Unverified(f"{name} has not passed in run {self.run_id}")
        return read_output(self.directory, self.salt, entry, path)

    def evidence(self, entry: Mapping[str, Any]) -> tuple[Evidence, ...]:
        """Verified output files of a stage, with paths relative to its attempt directory."""
        attempt = PurePosixPath(entry["directory"])
        files = []
        for output in entry["outputs"]:
            relative = PurePosixPath(output["path"])
            if attempt not in relative.parents:
                raise Unverified(f"{relative} lies outside {attempt}")
            found = verified(self.directory, self.salt, output)
            files.append(Evidence(str(relative.relative_to(attempt)), found.data, found.mode))
        return tuple(files)
