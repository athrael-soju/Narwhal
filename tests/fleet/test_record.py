"""These tests check that `record.append` writes the action log at private modes."""

from __future__ import annotations

import json
import stat

import pytest

from narwhal.fleet import record


def test_append_writes_one_json_line_per_action_at_private_modes(tmp_path):
    record.append(tmp_path, {"action": "drain", "outcome": "ok"})
    path = record.append(tmp_path, {"action": "readmit", "outcome": "refused"})

    assert path == record.path(tmp_path)
    lines = path.read_text().splitlines()
    assert [json.loads(line)["action"] for line in lines] == ["drain", "readmit"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_append_refuses_a_log_that_other_users_may_read(tmp_path):
    path = record.append(tmp_path, {"action": "drain"})
    path.chmod(0o644)

    with pytest.raises(ValueError, match="chmod 600"):
        record.append(tmp_path, {"action": "drain"})


def test_append_refuses_a_log_that_is_a_link(tmp_path):
    (tmp_path / "fleet").mkdir(mode=0o700)
    (tmp_path / "elsewhere.jsonl").write_text("")
    record.path(tmp_path).symlink_to(tmp_path / "elsewhere.jsonl")

    with pytest.raises(OSError, match=r"actions\.jsonl"):
        record.append(tmp_path, {"action": "drain"})

    assert (tmp_path / "elsewhere.jsonl").read_text() == ""


@pytest.mark.parametrize("kind", ["file", "link"])
def test_append_refuses_a_log_directory_that_is_no_directory(tmp_path, kind):
    if kind == "file":
        (tmp_path / "fleet").write_text("")
    else:
        (tmp_path / "real").mkdir()
        (tmp_path / "fleet").symlink_to(tmp_path / "real")

    with pytest.raises(ValueError, match="fleet must be a directory"):
        record.append(tmp_path, {"action": "drain"})
