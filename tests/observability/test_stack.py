"""Test the monitoring stack's Docker Compose project."""

from __future__ import annotations

import base64
import json

import pytest

from narwhal.observability.stack.start.services import Container, StartupError
from narwhal.observability.stack.start.stack import (
    ADMIN_PASSWORD,
    ComposeStack,
    config_digest,
    project_name,
    stage_admin_password,
)


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Stack state directory inside a new working directory."""
    monkeypatch.chdir(tmp_path)
    return tmp_path / "runs" / "observability"


@pytest.fixture
def compose(state, fp):
    """Build a Compose stack in the test state directory."""

    def build(env=None, fleet="default"):
        return ComposeStack(env=env or {}, token_path=state / "renderer-token", fleet=fleet)

    return build


def test_a_fleet_name_compose_cannot_carry_gets_a_distinct_hashed_project():
    first, second = project_name("prod.a"), project_name("prod-a")

    assert first.startswith("narwhal-observability-prod-a-")
    assert len(first) == len("narwhal-observability-prod-a-") + 8
    assert first != second


def test_config_digest_changes_with_the_staged_files(tmp_path):
    paths = [tmp_path / "prometheus.yml", tmp_path / "alerts.yml"]
    assert config_digest(paths) == ""

    paths[0].write_text("a")
    first = config_digest(paths)
    paths[1].write_text("rules")
    second = config_digest(paths)

    assert len(first) == 64
    assert first != second


def test_stage_admin_password_rejects_a_symlinked_mount(tmp_path):
    (tmp_path / "mounts").mkdir()
    (tmp_path / "mounts" / "grafana-secrets").symlink_to(tmp_path)

    with pytest.raises(ValueError, match="grafana-secrets"):
        stage_admin_password(tmp_path / ADMIN_PASSWORD, tmp_path / "mounts" / "grafana-secrets")


def test_up_passes_the_listeners_token_and_config_digest_to_compose(compose, fp, state):
    up = fp.register(["docker", "compose", fp.any(), "up", "-d"], stdout="started\n")
    stack = compose({"NARWHAL_GRAFANA_BIND_ADDRESS": "0.0.0.0"}, fleet="prod")
    (state / "mounts" / "prometheus").mkdir(parents=True)
    (state / "mounts" / "prometheus" / "prometheus.yml").write_text("global: {}")

    stack.up()

    command, env = up.last_call.args, up.last_call.kwargs["env"]
    assert command[command.index("--project-name") + 1] == "narwhal-observability-prod"
    assert env["NARWHAL_GRAFANA_URL"] == "http://127.0.0.1:3000"
    assert env["NARWHAL_RENDERER_ADDRESS"] == "127.0.0.1:8081"
    assert env["NARWHAL_GRAFANA_ANONYMOUS"] == "false"
    assert env["NARWHAL_RENDERER_TOKEN"] == (state / "renderer-token").read_text()
    assert len(env["NARWHAL_PROMETHEUS_CONFIG_DIGEST"]) == 64
    mounted = state / "mounts" / "grafana-secrets" / ADMIN_PASSWORD
    assert mounted.read_text() == (state / ADMIN_PASSWORD).read_text()
    assert mounted.stat().st_mode & 0o777 == 0o644


def test_a_loopback_grafana_allows_anonymous_viewers(compose, fp):
    up = fp.register(["docker", "compose", fp.any(), "up", "-d"])

    compose().up()

    assert up.last_call.kwargs["env"]["NARWHAL_GRAFANA_ANONYMOUS"] == "true"


def test_retire_others_removes_the_containers_of_other_projects_of_this_stack(
    compose, fp, state, capsys
):
    here = str(state.resolve())
    rows = [
        f"c1\tnarwhal-observability-default\t{here}",
        f"c2\tnarwhal-observability-old\t{here}",
        "c3\tobservability\t/home/u/narwhal/tools/observability",
        "c4\tother\t/srv/other",
        "",
    ]
    fp.register(["docker", "ps", fp.any()], stdout="\n".join(rows))
    removed = fp.register(["docker", "rm", "--force", fp.any()])

    compose().retire_others()

    assert removed.last_call.args[3:] == ["c2", "c3"]
    err = capsys.readouterr().err
    assert "narwhal-observability-old" in err
    assert "observability, which ran this stack from /home/u" in err


def ps(fp, *ids):
    """Register the Compose `ps` answer for Prometheus."""
    fp.register(
        ["docker", "compose", fp.any(), "ps", "--all", "--quiet", "prometheus"],
        stdout="\n".join(ids),
    )


def test_container_reads_the_service_inspection(compose, fp):
    ps(fp, "c" * 64)
    inspection = {
        "State": {"Status": "running", "Restarting": False},
        "Config": {"Image": "prom/prometheus", "Cmd": ["--web.listen-address=127.0.0.1:9090"]},
    }
    fp.register(["docker", "inspect", "c" * 64], stdout=json.dumps([inspection]))

    container = compose().container("prometheus")

    assert container == Container("c" * 64, "prom/prometheus", "running", False, "127.0.0.1:9090")


@pytest.mark.parametrize(
    ("ids", "inspection", "cause"),
    [(["c1", "c2"], None, "2 containers"), (["c1"], [], "invalid inspection")],
    ids=["two-containers", "empty-inspection"],
)
def test_container_rejects_an_ambiguous_answer(compose, fp, ids, inspection, cause):
    ps(fp, *ids)
    fp.register(["docker", "inspect", "c1"], stdout=json.dumps(inspection))

    with pytest.raises(StartupError, match=cause):
        compose().container("prometheus")


def test_protect_grafana_resets_the_admin_password_that_the_headers_sign_in_with(
    compose, fp, state
):
    received = []
    fp.register(
        ["docker", "compose", fp.any(), "exec", "-T", "grafana", fp.any()],
        stdin_callable=received.append,
    )
    stack = compose()

    stack.protect_grafana()

    password = (state / ADMIN_PASSWORD).read_text()
    assert received == [password + "\n"]
    assert (state / ADMIN_PASSWORD).stat().st_mode & 0o777 == 0o600
    login = base64.b64decode(stack.grafana_headers()["Authorization"].removeprefix("Basic "))
    assert login.decode() == f"admin:{password}"
