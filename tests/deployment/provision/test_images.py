"""Tests for the role files, the wanted images and their check in the images stage."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile

import pytest

from narwhal.deployment.provision import images
from narwhal.deployment.provision.images import (
    archive,
    check,
    copy,
    copy_script,
    found_images,
    recorded,
    remote_dir,
    role_files,
    target,
    wanted,
    write_roles,
)
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.spec.release_manifest import Image, Manifest, Platform
from narwhal.deployment.spec.role_env import attestation_key
from narwhal.files import digest as file_digest

ROUTER = Host("node-1", "SSH_A", None, ("engine-1", "router", "load-balancer"))
ENGINE = Host("node-2", "SSH_B", None, ("engine-2",))
WITNESS = Host("node-3", "SSH_C", None, ("witness",))


def image(reference, digit):
    """Image pinned by a digest of one repeated digit, on linux/amd64."""
    platform = Platform("sha256:" + "0" * 64, "sha256:" + digit * 64)
    return Image(
        f"{reference}@sha256:{digit * 64}", "sha256:" + digit * 64, {"linux/amd64": platform}
    )


@pytest.fixture
def manifest():
    """Release manifest with a host image, the upstream images and a vLLM engine image."""
    images = {release_manifest.HOST: image("host", "1")}
    images |= {
        name: Image(ref, "sha256:" + "2" * 64, {})
        for name, ref in release_manifest.UPSTREAM.items()
    }
    return Manifest("1.0.0", images, engines={"vllm": image("vllm", "3")})


def test_remote_dir_needs_a_run_id_of_32_hex_digits():
    assert remote_dir("a" * 32) == "Narwhal-deploy/" + "a" * 32
    with pytest.raises(ValueError, match="run ID"):
        remote_dir("A" * 32)


def test_role_files_give_engine_hosts_helpers_and_router_hosts_the_fleet():
    assert role_files(ENGINE, ["probe.py"]) == [
        ".env.engine-2",
        "engine-launch.engine-2.json",
        "probe.py",
        "attestation.key",
    ]
    assert set(role_files(ROUTER, [])) >= {
        ".env.router",
        "fleet.local.json",
        "profiling-limits.json",
        "attestation.key",
    }
    assert "attestation.key" not in role_files(WITNESS, [])


@pytest.mark.parametrize("own", ["", "c" * 64], ids=["derived", "own"])
def test_write_roles_gives_the_attestation_key_to_engine_and_router_hosts_only(
    tmp_path, monkeypatch, own
):
    for name in ("check_hardware", "expose_colocated_gpus", "select_intra_host_transport"):
        monkeypatch.setattr(images, name, lambda *args: None)
    monkeypatch.setattr(images, "select_values", lambda *args: {})
    monkeypatch.setattr(images, "load_launches", lambda *args: {})
    monkeypatch.setattr(images, "profiling_limits", lambda *args: {})
    monkeypatch.setattr(images, "helpers", lambda *args: [])
    fleet = tmp_path / "fleet.json"
    fleet.write_text("{}")
    token = "ab" * 32
    env = {
        "NARWHAL_FLEET": str(fleet),
        "NARWHAL_ROUTER_TOKEN": token,
        "NARWHAL_ATTESTATION_KEY": own,
    }

    write_roles([ROUTER, ENGINE, WITNESS], env, tmp_path / "roles", "r")

    key = own or attestation_key(token)
    for host in (ROUTER, ENGINE):
        assert (tmp_path / "roles" / host.id / "attestation.key").read_text() == key + "\n"
    assert not (tmp_path / "roles" / WITNESS.id / "attestation.key").exists()
    written = [path.read_text() for path in (tmp_path / "roles").rglob("*") if path.is_file()]
    assert sum(key in text for text in written) == 2


def test_the_attestation_key_derives_from_the_control_token_without_revealing_it():
    token = "ab" * 32

    key = attestation_key(token)

    assert key == attestation_key(token)
    assert key not in (token, attestation_key("cd" * 32))
    assert len(key) == 64


def test_a_fleet_with_its_own_attestation_key_signs_with_it():
    assert attestation_key("ab" * 32, "ef" * 32) == "ef" * 32


@pytest.mark.parametrize(
    ("name", "path"),
    [
        (".env.engine-1", "runs/deployment/env/.env.engine-1"),
        ("fleet.local.json", "runs/deployment/fleet.json"),
        ("profiling-limits.json", "runs/deployment/profiling-limits.json"),
        ("probe.py", "runs/deployment-tools/probe.py"),
        ("engine-launch.engine-1.json", "config/engine-launch.engine-1.json"),
        ("attestation.key", "runs/deployment/attestation.key"),
    ],
)
def test_target_places_each_role_file_in_the_deployment_directory(name, path):
    assert target(name) == path


def test_wanted_adds_the_monitoring_balancer_and_tested_engine_images(manifest):
    env = {
        "NARWHAL_ENGINE_BACKEND": "vllm",
        "NARWHAL_ENGINE_IMAGE": manifest.engines["vllm"].reference,
    }

    assert sorted(wanted(ROUTER, env, manifest)) == sorted(
        [
            "narwhal-host",
            "haproxy",
            "prometheus",
            "grafana",
            "grafana-image-renderer",
            "engine-vllm",
        ]
    )
    assert list(wanted(ENGINE, {"NARWHAL_ENGINE_IMAGE": "other@sha256:" + "9" * 64}, manifest)) == [
        "narwhal-host"
    ]


def test_wanted_refuses_a_balancer_image_the_release_does_not_pin(manifest):
    with pytest.raises(ValueError, match=r"spec\.images\.haproxy is haproxy:other"):
        wanted(ROUTER, {"NARWHAL_HAPROXY_IMAGE": "haproxy:other"}, manifest)


def test_wanted_refuses_a_monitoring_image_this_narwhal_does_not_run(manifest):
    images = dict(manifest.images) | {"grafana": image("grafana", "4")}

    with pytest.raises(ValueError, match="pins grafana grafana@"):
        wanted(ROUTER, {}, Manifest("1.0.0", images))


def test_check_accepts_the_image_ids_the_pull_script_printed(manifest):
    output = "narwhal-platform linux/amd64\nnarwhal-image narwhal-host sha256:" + "1" * 64 + "\n"

    platform, found = found_images(output)

    assert (platform, found) == ("linux/amd64", {"narwhal-host": "sha256:" + "1" * 64})
    check(ENGINE, platform, found, {"narwhal-host": manifest.images["narwhal-host"]})


@pytest.mark.parametrize(
    ("found", "match"),
    [({}, "reported no image ID"), ({"narwhal-host": "sha256:" + "8" * 64}, "does not record")],
    ids=["missing", "other-id"],
)
def test_check_refuses_an_image_the_manifest_does_not_record(manifest, found, match):
    with pytest.raises(ValueError, match=f"node-2: narwhal-host .*{match}"):
        check(ENGINE, "linux/amd64", found, {"narwhal-host": manifest.images["narwhal-host"]})


def test_copy_sends_the_role_files_as_a_tar_of_private_files(tmp_path, shell):
    for name in role_files(ENGINE, ["probe.py"]):
        (tmp_path / name).write_text(name)

    files = copy(shell, ENGINE, tmp_path, "Narwhal-deploy/run", ["probe.py"])

    assert files == [
        "config/engine-launch.engine-2.json",
        "runs/deployment-tools/probe.py",
        "runs/deployment/attestation.key",
        "runs/deployment/env/.env.engine-2",
    ]
    [(host, operation, payload)] = shell.calls
    assert (host, operation) == ("node-2", "copy the role files")
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        assert {(m.name, m.mode, m.uid) for m in tar.getmembers()} == {
            (name, 0o600, 0) for name in role_files(ENGINE, ["probe.py"])
        }
    assert payload == archive(tmp_path, role_files(ENGINE, ["probe.py"]))


def test_copy_removes_the_role_files_of_the_roles_a_host_lost(tmp_path):
    host = tmp_path / "host"
    former = ["runs/deployment/env/.env.router", "runs/deployment/fleet.json"]
    former += ["runs/deployment/profiling-limits.json", "runs/deployment/attestation.key"]
    former += ["config/engine-launch.engine-1.json"]
    for path in [*former, "runs/deployment/credentials/router/K"]:
        (host / path).parent.mkdir(parents=True, exist_ok=True)
        (host / path).write_text("old")
    names = role_files(WITNESS, [])
    for name in names:
        (tmp_path / name).write_text(name)
    files = {name: file_digest(tmp_path / name) for name in names}

    subprocess.run(
        ["sh", "-c", copy_script(str(host), files)], input=archive(tmp_path, names), check=True
    )

    assert [path for path in former if (host / path).exists()] == []
    assert (host / "runs/deployment/env/.env.witness").read_text() == ".env.witness"
    assert (host / "runs/deployment/credentials/router/K").exists()


@pytest.mark.parametrize(
    ("present", "printed"),
    [
        (["runs/deployment/env/.env.router", "runs/deployment/fleet.json"], ""),
        (["runs/deployment/fleet.json"], "runs/deployment/env/.env.router\n"),
        (None, "run\n"),
    ],
    ids=["complete", "missing-file", "missing-directory"],
)
def test_missing_script_prints_each_role_file_the_host_lacks(tmp_path, present, printed):
    for path in present or []:
        (tmp_path / "run" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "run" / path).write_text("kept")
    script = images.missing_script(
        "run", ["runs/deployment/env/.env.router", "runs/deployment/fleet.json"]
    )

    found = subprocess.run(["sh", "-c", script], cwd=tmp_path, capture_output=True, text=True)

    assert (found.returncode, found.stdout) == (0, printed)


def test_copy_removes_the_environment_files_where_earlier_releases_kept_them(tmp_path):
    host = tmp_path / "host"
    earlier = ["runs/deployment/.env.witness", "runs/deployment/.env.router"]
    for path in earlier:
        (host / path).parent.mkdir(parents=True, exist_ok=True)
        (host / path).write_text("old")
    names = role_files(WITNESS, [])
    for name in names:
        (tmp_path / name).write_text(name)
    files = {name: file_digest(tmp_path / name) for name in names}

    subprocess.run(
        ["sh", "-c", copy_script(str(host), files)], input=archive(tmp_path, names), check=True
    )

    assert [path for path in earlier if (host / path).exists()] == []
    assert (host / "runs/deployment/env/.env.witness").read_text() == ".env.witness"
    assert (host / "runs/deployment/env").stat().st_mode & 0o777 == 0o700


def test_recorded_returns_the_image_id_the_images_stage_found(tmp_path):
    (tmp_path / "images.json").write_text(json.dumps({"images": {"haproxy": "sha256:1"}}))

    assert recorded(tmp_path, "haproxy") == "sha256:1"
    with pytest.raises(ValueError, match="no grafana image"):
        recorded(tmp_path, "grafana")
