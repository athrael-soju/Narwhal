"""Images stage: the role files of each host and the release images pulled on it."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shlex
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from narwhal.files import digest as file_digest
from narwhal.files import write_private

from ...backends import DEFAULT_BACKEND
from ...observability.stack.start import services
from ...runtime.control_token import ROUTER_TOKEN_ENV
from ..launch_engine.backend import launcher
from ..remote import launch_root
from ..spec import release_manifest
from ..spec.hosts import HOST_CAUSE, ROUTER_ROLES, SSH, Host
from ..spec.inputs import node_number
from ..spec.role_env import (
    ATTESTATION_KEY,
    ATTESTATION_KEY_ENV,
    ATTESTATION_KEY_PATH,
    ENV_DIRECTORY,
    HELPER_DIRECTORY,
    attestation_key,
    env_file,
    helpers,
    select_values,
    write_environment,
)
from .engine_launch import (
    check_hardware,
    expose_colocated_gpus,
    load_launches,
    profiling_limits,
    select_intra_host_transport,
)

STAGE = "images"
DEPLOY_ROOT = "Narwhal-deploy"
ROLES = "roles"
EVIDENCE = "images.json"
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_FOUND = re.compile(r"narwhal-image (\S+) (sha256:[0-9a-f]{64})")
_PLATFORM = re.compile(r"narwhal-platform (\S+)")
MONITORING = ("prometheus", "grafana", "grafana-image-renderer")


def remote_dir(run_id: str) -> str:
    """Directory of a run on each host."""
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run ID must be 32 lowercase hexadecimal characters")
    return f"{DEPLOY_ROOT}/{run_id}"


def launches(run_id: str, role: str) -> str:
    """Launch directory of an engine role within the run directory of its host."""
    return f"{launch_root(run_id)}/{role}"


def required(env: Mapping[str, str], name: str, value: str) -> str:
    """Value of a required environment variable."""
    if not env.get(name):
        raise ValueError(f"Set {name} to {value}")
    return env[name]


def role_files(host: Host, helper_names: Sequence[str]) -> list[str]:
    """Names of the role files that a host receives."""
    files = [f".env.{role}" for role in host.roles]
    files += [f"engine-launch.{role}.json" for role in host.roles if role.startswith("engine-")]
    if any(role.startswith("engine-") for role in host.roles):
        files.extend(helper_names)
    if set(ROUTER_ROLES) & set(host.roles):
        files.extend(("fleet.local.json", "profiling-limits.json"))
    if attested(host):
        files.append(ATTESTATION_KEY)
    return files


def attested(host: Host) -> bool:
    """Whether a host runs a router or an attestation sidecar, which read the attestation key."""
    return any(role in ROUTER_ROLES or role.startswith("engine-") for role in host.roles)


def target(name: str) -> str:
    """Destination of a role file within the run directory of a host."""
    if name.startswith(".env."):
        return env_file(name.removeprefix(".env."))
    if name == "fleet.local.json":
        return "runs/deployment/fleet.json"
    if name == "profiling-limits.json":
        return "runs/deployment/profiling-limits.json"
    if name == ATTESTATION_KEY:
        return ATTESTATION_KEY_PATH
    if name.endswith(".py"):
        return f"{HELPER_DIRECTORY}/{name}"
    return f"config/{name}"


def write_roles(hosts: list[Host], env: Mapping[str, str], output: Path, revision: str) -> None:
    """Write the environment, launch and fleet files for the roles of every host."""
    fleet_path = Path(required(env, "NARWHAL_FLEET", "the fleet file that discovery wrote"))
    fleet = json.loads(fleet_path.read_text())
    selected: dict[str, dict[str, str]] = {}
    for host in hosts:
        for role in host.roles:
            node = node_number(role) if role.startswith("engine-") else None
            if role == "load-balancer":
                selected[role] = {}
            elif role == "witness":
                selected[role] = {
                    ROUTER_TOKEN_ENV: required(env, ROUTER_TOKEN_ENV, "the control token")
                }
            else:
                selected[role] = select_values("engine" if node else "router", node, fleet, env)
            selected[role]["NARWHAL_DEPLOYMENT_REVISION"] = revision
    engine_roles = [role for role in selected if role.startswith("engine-")]
    launches = load_launches(
        Path(env.get("NARWHAL_LAUNCH_CONFIG", "config/engine-launch.local.json")),
        engine_roles,
        selected,
    )
    check_hardware(fleet, launches)
    expose_colocated_gpus(launches, [list(host.roles) for host in hosts])
    select_intra_host_transport(launches, [list(host.roles) for host in hosts])
    selected_helpers = helpers(launcher(fleet.get("engine", {}).get("backend")))
    snapshots = {helper.name: helper.source.read_bytes() for helper in selected_helpers}
    for helper in selected_helpers:
        for role in engine_roles:
            selected[role][helper.sha256_env] = hashlib.sha256(snapshots[helper.name]).hexdigest()
    access_names = {name for h in hosts for name in (h.ssh_env, h.password_env) if name}
    if any(access_names.intersection(values) for values in selected.values()):
        raise ValueError(
            "Role environment references a management credential; correct the fleet references"
        )
    limits = profiling_limits(launches, fleet)
    key = attestation_key(
        required(env, ROUTER_TOKEN_ENV, "the control token"), env.get(ATTESTATION_KEY_ENV, "")
    )
    output.mkdir(mode=0o700, parents=True)
    for host in hosts:
        directory = output / host.id
        directory.mkdir(mode=0o700)
        if attested(host):
            write_private(directory / ATTESTATION_KEY, key + "\n")
        for role in host.roles:
            write_environment(directory / f".env.{role}", selected[role])
            if role in launches:
                write_private(
                    directory / f"engine-launch.{role}.json",
                    json.dumps(launches[role], indent=2).encode() + b"\n",
                )
        if any(role.startswith("engine-") for role in host.roles):
            for name, content in snapshots.items():
                write_private(directory / name, content)
        if set(ROUTER_ROLES) & set(host.roles):
            write_private(directory / "fleet.local.json", fleet_path.read_bytes())
            write_private(
                directory / "profiling-limits.json",
                json.dumps(limits, indent=2).encode() + b"\n",
            )


def wanted(
    host: Host, env: Mapping[str, str], manifest: release_manifest.Manifest
) -> dict[str, release_manifest.Image]:
    """Release images needed by the roles of a host."""
    found = {release_manifest.HOST: manifest.images[release_manifest.HOST]}
    if "load-balancer" in host.roles:
        haproxy = manifest.images["haproxy"]
        named = env.get("NARWHAL_HAPROXY_IMAGE") or haproxy.reference
        if named != haproxy.reference:
            raise ValueError(
                f"spec.images.haproxy is {named}, but release {manifest.version} pins HAProxy "
                f"{haproxy.reference}; SSH hosts run the release's HAProxy, so remove "
                "spec.images.haproxy or pin the release whose manifest names that image"
            )
        found["haproxy"] = haproxy
    if "router" in host.roles:
        pinned = {
            "prometheus": services.PROMETHEUS_IMAGE,
            "grafana": services.GRAFANA_IMAGE,
            "grafana-image-renderer": services.RENDERER_IMAGE,
        }
        for name in MONITORING:
            image = manifest.images[name]
            if image.reference != pinned[name]:
                raise ValueError(
                    f"release {manifest.version} pins {name} {image.reference}, but this "
                    f"Narwhal's monitoring stack runs {pinned[name]}; deploy with the Narwhal "
                    "of the release the fleet pins"
                )
            found[name] = image
    if any(role.startswith("engine-") for role in host.roles):
        backend = _backend(env)
        tested = manifest.engines.get(backend)
        named = env.get("NARWHAL_ENGINE_IMAGE", "")
        if tested is not None and (
            named == tested.reference
            or any(tested.matches(named, platform) for platform in tested.platforms)
        ):
            found[engine_name(backend)] = tested
    return found


def _backend(env: Mapping[str, str]) -> str:
    if env.get("NARWHAL_FLEET"):
        fleet = json.loads(Path(env["NARWHAL_FLEET"]).read_text())
        if backend := (fleet.get("engine") or {}).get("backend"):
            return str(backend)
    return env.get("NARWHAL_ENGINE_BACKEND") or DEFAULT_BACKEND


def engine_name(backend: str) -> str:
    """Name of the engine image of a backend in the images record."""
    return f"engine-{backend}"


def recorded(imaged: Path, name: str) -> str:
    """Image ID recorded by the images stage for an image on a host."""
    found = json.loads((imaged / EVIDENCE).read_text())["images"]
    if name not in found:
        raise ValueError(f"the images stage pulled no {name} image on this host; run it again")
    return str(found[name])


def pull_script(images: Mapping[str, release_manifest.Image], *, pull: bool = True) -> str:
    """Shell script that finds each image on a host and pulls the missing ones."""
    pulls = "\n".join(
        f"find {shlex.quote(name)} {shlex.quote(image.reference)}"
        for name, image in sorted(images.items())
    )
    missing = (
        '    pulled=$(docker pull --quiet "$2" 2>&1) ||\n'
        '      fail "cannot pull $2: $(printf \'%s\' "$pulled" | tail -n 1)"\n'
        "    id=$(docker image inspect --format '{{.Id}}' \"$2\") || "
        'fail "$2 is missing after its pull"'
        if pull
        else "    return 0"
    )
    return f"""set -eu
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
command -v docker > /dev/null 2>&1 || fail "the host has no docker command; install Docker"
platform=$(docker version --format '{{{{.Server.Os}}}}/{{{{.Server.Arch}}}}' 2>&1) ||
  fail "$(id -un) cannot reach the Docker daemon: $(printf '%s' "$platform" | tail -n 1); \
add the user to the docker group"
printf 'narwhal-platform %s\\n' "$platform"
find() {{
  if ! id=$(docker image inspect --format '{{{{.Id}}}}' "$2" 2> /dev/null); then
{missing}
  fi
  printf 'narwhal-image %s %s\\n' "$1" "$id"
}}
{pulls}
"""


def found_images(output: str) -> tuple[str, dict[str, str]]:
    """Docker platform and image IDs parsed from the output of the pull script."""
    platform = next((m[1] for m in map(_PLATFORM.fullmatch, output.splitlines()) if m), "")
    images = {m[1]: m[2] for m in map(_FOUND.fullmatch, output.splitlines()) if m}
    return platform, images


def check(
    host: Host,
    platform: str,
    found: Mapping[str, str],
    images: Mapping[str, release_manifest.Image],
) -> None:
    """Check the image IDs found on a host against the release manifest."""
    problems = []
    for name, image in sorted(images.items()):
        image_id = found.get(name)
        if image_id is None:
            problems.append(f"{name} {image.reference}: the host reported no image ID")
        elif not image.matches(image_id, platform):
            problems.append(
                f"{name} {image.reference} has image ID {image_id} on {platform}, which the "
                "release manifest does not record; remove that image from the host and run "
                "again, or pin the manifest of the release it belongs to"
            )
    if problems:
        raise ValueError(f"{host.id}: " + "; ".join(problems))


# Role files that the copy script removes from a host unless the host's roles include them.
# runs/deployment/.env.* matches the environment files of releases that predate ENV_DIRECTORY.
STALE = (
    f"runs/deployment/.env.* {ENV_DIRECTORY}/.env.* runs/deployment/fleet.json "
    f"runs/deployment/profiling-limits.json {ATTESTATION_KEY_PATH} config/engine-launch.*.json"
)


def copy_script(remote: str, files: Mapping[str, str]) -> str:
    """Shell script that unpacks the role files on a host and verifies their digests."""
    checks = "\n".join(
        f"place {shlex.quote(name)} {expected} {shlex.quote(target(name))}"
        for name, expected in sorted(files.items())
    )
    kept = " ".join(target(name) for name in sorted(files))
    return f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
mkdir -p {shlex.quote(remote)}
cd {shlex.quote(remote)}
mkdir -p runs/deployment {ENV_DIRECTORY} {HELPER_DIRECTORY} config
incoming=$(mktemp -d .roles.XXXXXXXX)
trap 'rm -rf "$incoming"' EXIT
tar -x -f - -C "$incoming" --no-same-owner --no-same-permissions ||
  fail "the role files arrived incomplete"
place() {{
  test -f "$incoming/$1" && test ! -L "$incoming/$1" || fail "$1 did not arrive"
  test "$(sha256sum "$incoming/$1" | cut -d' ' -f1)" = "$2" ||
    fail "$1 arrived with another SHA-256"
  chmod 600 "$incoming/$1"
  mv -f "$incoming/$1" "$3"
}}
{checks}
for stale in {STALE}; do
  case " {kept} " in *" $stale "*) ;; *) rm -f -- "$stale" ;; esac
done
"""


def archive(directory: Path, names: Sequence[str]) -> bytes:
    """Tar archive of the named files of a directory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in names:
            data = (directory / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def copy(
    ssh: SSH, host: Host, directory: Path, remote: str, helper_names: Sequence[str]
) -> list[str]:
    """Copy the role files of a host to its run directory and return their paths there."""
    names = role_files(host, helper_names)
    expected = {name: file_digest(directory / name) for name in names}
    with tempfile.TemporaryDirectory(prefix="narwhal-roles-") as folder:
        payload = Path(folder) / "roles.tar"
        write_private(payload, archive(directory, names))
        ssh.run(host, STAGE, "copy the role files", copy_script(remote, expected), payload=payload)
    return sorted(target(name) for name in names)


def missing_script(remote: str, paths: Sequence[str]) -> str:
    """Shell script that prints the run directory if a host lacks it, or else each missing file."""
    return (
        f"cd {shlex.quote(remote)} 2> /dev/null || {{ echo {shlex.quote(remote)}; exit 0; }}\n"
        f"for path in {' '.join(shlex.quote(path) for path in paths)}; do\n"
        '  test -f "$path" || echo "$path"\n'
        "done\n"
    )


def helper_names(env: Mapping[str, str]) -> list[str]:
    """Names of the helper scripts of the fleet's engine backend."""
    fleet = json.loads(Path(required(env, "NARWHAL_FLEET", "the fleet file")).read_text())
    return [helper.name for helper in helpers(launcher(fleet.get("engine", {}).get("backend")))]
