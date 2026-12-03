"""Tests for capture attempts, their sharing and their publication."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.attestation_contract import capture


@pytest.fixture
def attempt(tmp_path):
    """New capture attempt with a document, an identity record and a nested log."""
    found = capture.new_attempt(tmp_path / "home")
    (found / "engine-attestation.json").write_text("{}")
    (found / "pod-identity.json").write_text(json.dumps({"container_id": "home"}))
    (found / "nested").mkdir()
    (found / "nested/log.txt").write_text("started")
    return found


@pytest.mark.parametrize(
    ("backend", "given", "named"),
    [("container", True, "runs on a host"), ("kubernetes", False, "pass --pod-evidence")],
    ids=["host-plan", "pod-plan"],
)
def test_require_pod_evidence_matches_the_plan(tmp_path, backend, given, named):
    with pytest.raises(ValueError, match=named):
        capture.require_pod_evidence({"backend": backend}, tmp_path if given else None)


def test_publish_names_the_attempt_and_refuses_a_second_one(tmp_path, attempt):
    home = tmp_path / "home"
    capture.publish(home, attempt)
    later = capture.new_attempt(home)
    (later / "engine-attestation.json").write_text("{}")

    with pytest.raises(capture.AlreadyPublished) as excinfo:
        capture.publish(home, later)

    assert capture.published_attempt(home) == attempt
    assert excinfo.value.attempt == attempt.name


def test_publish_refuses_a_directory_outside_the_attempts(tmp_path):
    with pytest.raises(ValueError, match="not a capture attempt"):
        capture.publish(tmp_path / "home", tmp_path)


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda home, attempt: (home / capture.PUBLISHED).unlink(), "missing"),
        (
            lambda home, attempt: (home / capture.PUBLISHED).write_text('{"attempt": "../x"}'),
            "names no",
        ),
        (lambda home, attempt: (attempt / "engine-attestation.json").write_text("[]"), "differs"),
    ],
    ids=["missing", "bad-name", "changed-document"],
)
def test_published_attempt_refuses_a_record_it_cannot_trust(tmp_path, attempt, change, named):
    home = tmp_path / "home"
    capture.publish(home, attempt)
    change(home, attempt)

    with pytest.raises(ValueError, match=named):
        capture.published_attempt(home)


def test_share_opens_the_attempt_to_the_sidecar_group(tmp_path, attempt):
    capture.share(tmp_path / "home", attempt, {"engine-key"})

    assert (attempt / "nested/log.txt").stat().st_mode & 0o777 == 0o640
    assert (attempt / "nested").stat().st_mode & 0o777 == 0o750


def test_share_withholds_an_attempt_that_holds_a_credential(tmp_path, attempt):
    (attempt / "nested/log.txt").write_text("--api-key engine-key")

    with pytest.raises(ValueError, match="nested/log"):
        capture.share(tmp_path / "home", attempt, {"engine-key", ""})

    refusal = json.loads((tmp_path / "home" / capture.REFUSED).read_text())
    assert (refusal["attempt"], refusal["files"]) == (attempt.name, ["nested/log.txt"])


def test_holding_refuses_a_symbolic_link(attempt):
    (attempt / "link").symlink_to(attempt / "nested")

    with pytest.raises(ValueError, match="symbolic link"):
        capture.holding(attempt, {"x"})


def test_require_home_refuses_an_attempt_of_another_container(tmp_path, attempt):
    capture.require_home(tmp_path / "home", attempt)

    with pytest.raises(ValueError, match="started again"):
        capture.require_home(tmp_path / "other", attempt)


def test_capture_refuses_pod_evidence_for_a_host_plan(launch, tmp_path):
    with pytest.raises(ValueError, match="runs on a host"):
        capture.capture(launch(), pod_evidence=tmp_path)


def test_capture_refuses_an_engine_that_already_published(launch):
    run = launch()
    attempt = capture.new_attempt(run)
    (attempt / "engine-attestation.json").write_text("{}")
    capture.publish(run, attempt)

    with pytest.raises(capture.AlreadyPublished):
        capture.capture(run)


def test_capture_records_the_step_that_failed(launch):
    run = launch()
    (run / "container.id").write_text("not-an-id")

    with pytest.raises(capture.CaptureFailed, match="startup-log") as excinfo:
        capture.capture(run)

    [attempt] = (run / capture.ATTEMPTS).iterdir()
    failure = json.loads((attempt / capture.FAILURE).read_text())
    assert (failure["capture"], excinfo.value.capture) == ("startup-log", "startup-log")
    assert "ID is invalid" in failure["error"]
    assert not (run / capture.PUBLISHED).exists()
