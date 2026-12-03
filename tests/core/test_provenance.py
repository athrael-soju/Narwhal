"""Tests for the installed commit and the provenance stamp."""

from __future__ import annotations

import re
from importlib import metadata

import pytest

from narwhal import contracts, provenance


class Distribution:
    """Fake distribution with a recorded `direct_url.json`."""

    def __init__(self, recorded: str | None) -> None:
        self.recorded = recorded

    def read_text(self, name: str) -> str | None:
        """Recorded text of `direct_url.json`, or None for another file."""
        return self.recorded if name == "direct_url.json" else None


@pytest.mark.parametrize(
    ("distribution", "expected"),
    [
        (lambda _: Distribution('{"vcs_info": {"commit_id": "0123456789abcdef"}}'), " (01234567)"),
        (lambda _: Distribution('{"dir_info": {"editable": true}}'), ""),
        (lambda _: Distribution("{not json"), ""),
    ],
    ids=["vcs-install", "editable-install", "malformed-record"],
)
def test_install_commit_reports_the_commit_pip_recorded(monkeypatch, distribution, expected):
    monkeypatch.setattr(metadata, "distribution", distribution)

    assert provenance.install_commit() == expected


def test_stamp_records_the_package_version_and_source_digest():
    meta = provenance.stamp()["meta"]

    assert meta["package"] == "narwhal-inference"
    assert meta["version"] == provenance.version()
    assert meta["source"] == provenance.source_digest()
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", meta["source"])


def test_stamp_adds_the_run_fields_and_the_contract_identity():
    meta = provenance.stamp({"rate_rps": 2.0}, contract=contracts.TRIAL)["meta"]

    assert meta["rate_rps"] == 2.0
    assert contracts.validate_document(meta, contracts.TRIAL) == 1


def test_stamp_refuses_run_fields_that_replace_build_fields():
    with pytest.raises(ValueError, match="source, version"):
        provenance.stamp({"version": "x", "source": "y", "rate_rps": 1.0})
