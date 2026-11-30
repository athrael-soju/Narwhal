"""Run the `images` stage: pull the release's images and write each host's role files.

The stage runs once per host. Each host runs every Narwhal step from the release's
`narwhal-host` image. The stage checks that the SSH user reaches the Docker daemon, pulls each
image the host lacks by its pinned reference, and refuses an image whose ID differs from the
one that the release manifest records for the host's platform. It then writes every host's
role files and copies the host's own into its deployment directory, `Narwhal-deploy/<run ID>`
below the SSH user's home, where the host checks each file by SHA-256.
"""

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

from ..backends import DEFAULT_BACKEND
from ..observability.stack.start import services
from ..serving.control_token import ROUTER_TOKEN_ENV
from . import release_manifest
from .engine_launch import check_hardware, expose_colocated_gpus, load_launches, profiling_limits
from .hosts import HOST_CAUSE, ROUTER_ROLES, SSH, Host, write_private
from .launch_engine.backend import launcher
from .role_env import HELPER_DIRECTORY, helpers, select_values, write_environment

STAGE = "images"
# The deployment directory of a run on every host, below the SSH user's home.
DEPLOY_ROOT = "Narwhal-deploy"
# The directory of an `images` attempt that holds every host's role files, by host ID.
ROLES = "roles"
# The images the stage found on its host, by manifest name, with the host's platform.
EVIDENCE = "images.json"
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_FOUND = re.compile(r"narwhal-image (\S+) (sha256:[0-9a-f]{64})")
_PLATFORM = re.compile(r"narwhal-platform (\S+)")
# The monitoring images, which the primary router's host runs through Compose. The Compose
# file pins the same references.
MONITORING = ("prometheus", "grafana", "grafana-image-renderer")


def remote_dir(run_id: str) -> str:
    """Return the run's deployment directory on every host, relative to the SSH user's home."""
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run ID must be 32 lowercase hexadecimal characters")
    return f"{DEPLOY_ROOT}/{run_id}"


def launches(run_id: str, role: str) -> str:
    """Return where the run's launch directories of `role` are, relative to `remote_dir`.

    Each `engine-prepare` attempt writes one, as `attempt-<n>/launch` below it.
    """
    return f"runs/deploy/{run_id}/stages/engine-prepare/{role}"


def required(env: Mapping[str, str], name: str, value: str) -> str:
    if not env.get(name):
        raise ValueError(f"Set {name} to {value}")
    return env[name]


def role_files(host: Host, helper_names: Sequence[str]) -> list[str]:
    """Return the role files `host` receives, by their name in its role directory."""
    files = [f".env.{role}" for role in host.roles]
    files += [f"engine-launch.{role}.json" for role in host.roles if role.startswith("engine-")]
    if any(role.startswith("engine-") for role in host.roles):
        files.extend(helper_names)
    if set(ROUTER_ROLES) & set(host.roles):
        files.extend(("fleet.local.json", "profiling-limits.json"))
    return files


def target(name: str) -> str:
    """Where the deployment directory keeps a role file."""
    if name.startswith(".env."):
        return f"runs/deployment/{name}"
    if name == "fleet.local.json":
        return "runs/deployment/fleet.json"
    if name == "profiling-limits.json":
        return "runs/deployment/profiling-limits.json"
    if name.endswith(".py"):
        return f"{HELPER_DIRECTORY}/{name}"
    return f"config/{name}"


def write_roles(hosts: list[Host], env: Mapping[str, str], output: Path, revision: str) -> None:
    """Write every host's role files under `output/<host ID>/`.

    `revision` is the release manifest's SHA-256. Each role environment records it as
    `NARWHAL_DEPLOYMENT_REVISION`, and launch plans and attestations carry it. Engine hosts
    run the helper snapshots of the Narwhal that writes them, each pinned by its SHA-256.
    """
    fleet_path = Path(required(env, "NARWHAL_FLEET", "the fleet file that discovery wrote"))
    fleet = json.loads(fleet_path.read_text())
    selected: dict[str, dict[str, str]] = {}
    for host in hosts:
        for role in host.roles:
            node = int(role.split("-")[1]) if role.startswith("engine-") else None
            # The load balancer's host runs HAProxy alone, with no Narwhal role settings. The
            # witness needs only the control token the routers authenticate with.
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
    output.mkdir(mode=0o700, parents=True)
    for host in hosts:
        directory = output / host.id
        directory.mkdir(mode=0o700)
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
    """Return the manifest's images `host` runs, by manifest name.

    Every host runs its Narwhal steps, sidecars, routers and witness from the host image. The load
    balancer's host runs the release's HAProxy, and the primary router's host its monitoring
    images. An engine host runs the release's tested engine image when the fleet's
    `spec.engines.image` is that image. The function refuses any other image that a host would
    run and the manifest does not pin, apart from an engine image that the fleet names itself.
    """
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
    """Return the fleet's engine backend.

    It is the fleet file's backend, as the role files take it. Without one, it is the launch
    setting, and without that, the default.
    """
    if env.get("NARWHAL_FLEET"):
        fleet = json.loads(Path(env["NARWHAL_FLEET"]).read_text())
        if backend := (fleet.get("engine") or {}).get("backend"):
            return str(backend)
    return env.get("NARWHAL_ENGINE_BACKEND") or DEFAULT_BACKEND


def engine_name(backend: str) -> str:
    """Return the name the stage records the release's tested engine image of `backend` under."""
    return f"engine-{backend}"


def recorded(imaged: Path, name: str) -> str:
    """Return the ID of image `name` that the `images` attempt `imaged` found on its host."""
    found = json.loads((imaged / EVIDENCE).read_text())["images"]
    if name not in found:
        raise ValueError(f"the images stage pulled no {name} image on this host; run it again")
    return str(found[name])


def pull_script(images: Mapping[str, release_manifest.Image], *, pull: bool = True) -> str:
    """Return the host script that pulls the images and prints the platform and image IDs.

    The script checks Docker access, and pulls each image by its reference when the host lacks it.
    Without `pull`, it changes nothing on the host and prints no ID for an image that the host
    lacks.
    """
    pulls = "\n".join(
        f"find {shlex.quote(name)} {shlex.quote(image.reference)}"
        for name, image in sorted(images.items())
    )
    # A host that lacks the image pulls it, or without `pull` reports no ID for it.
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
    """Return the platform and each image ID that `pull_script` printed."""
    platform = next((m[1] for m in map(_PLATFORM.fullmatch, output.splitlines()) if m), "")
    images = {m[1]: m[2] for m in map(_FOUND.fullmatch, output.splitlines()) if m}
    return platform, images


def check(
    host: Host,
    platform: str,
    found: Mapping[str, str],
    images: Mapping[str, release_manifest.Image],
) -> None:
    """Refuse an image the host lacks after its pull, or whose ID is not the manifest's."""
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


def copy_script(remote: str, files: Mapping[str, str]) -> str:
    """Return the host script that installs the role files from the tar on its standard input.

    The script checks each file's SHA-256 and renames the file into place in the deployment
    directory, so a reader sees either the old file or the new one.
    """
    checks = "\n".join(
        f"place {shlex.quote(name)} {expected} {shlex.quote(target(name))}"
        for name, expected in sorted(files.items())
    )
    return f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
mkdir -p {shlex.quote(remote)}
cd {shlex.quote(remote)}
mkdir -p runs/deployment {HELPER_DIRECTORY} config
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
"""


def archive(directory: Path, names: Sequence[str]) -> bytes:
    """Return a tar of `names` in `directory`, each a regular file, with no owner or path."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in names:
            data = (directory / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def copy(ssh: SSH, host: Host, directory: Path, remote: str, helper_names: Sequence[str]) -> None:
    """Copy `host`'s role files from `directory` into its deployment directory `remote`."""
    names = role_files(host, helper_names)
    expected = {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in names}
    with tempfile.TemporaryDirectory(prefix="narwhal-roles-") as folder:
        payload = Path(folder) / "roles.tar"
        write_private(payload, archive(directory, names))
        ssh.run(host, STAGE, "copy the role files", copy_script(remote, expected), payload=payload)


def helper_names(env: Mapping[str, str]) -> list[str]:
    """Return the helper snapshots engine hosts receive, by name."""
    fleet = json.loads(Path(required(env, "NARWHAL_FLEET", "the fleet file")).read_text())
    return [helper.name for helper in helpers(launcher(fleet.get("engine", {}).get("backend")))]
