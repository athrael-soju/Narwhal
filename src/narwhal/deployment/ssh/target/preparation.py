"""Preparation stages of an SSH deployment: access, model, discovery and images."""

from __future__ import annotations

import json
import posixpath
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.files import write_private

from ... import model_fetch, remote
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...provision import discovery, images
from ...spec import topology
from ...spec.hosts import SSH, Host, parallel
from ...spec.inputs import (
    node_number,
)
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


_MODEL_HOST = "python3 -c " + shlex.quote(model_fetch.HOST_SCRIPT)


def _sends(data: bytes) -> Callable[[Any], None]:

    def feed(output: Any) -> None:
        output.write(data)

    return feed


class Preparation:
    """Stage actions and live probes that prepare the hosts."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def access(self, context: StageContext) -> None:
        """Log in to a host and record its hostname."""
        host = self.deployment.host(context.instance)
        name = ssh_target.SSH(self.deployment.env, context.directory / "logs").run(
            host, "access", "management access", "hostname"
        )
        write_private(context.directory / "hostname.txt", (name + "\n").encode())

    def model_targets(self) -> list[tuple[Host, str]]:
        """Each host and model directory that receives the checkpoint."""
        targets: dict[tuple[str, str], Host] = {}
        for role in self.deployment.engines():
            host = self.deployment.owner(role)
            targets.setdefault(
                (host.id, discovery.value(self.deployment.env, node_number(role), "MODEL_DIR")),
                host,
            )
        return [(host, directory) for (_, directory), host in targets.items()]

    def model(self, context: StageContext) -> Outcome:
        """Fetch the checkpoint and stage it on every engine host."""
        found = model_fetch.source(self.deployment.env)
        assert found is not None
        expected = discovery.expected_tree(
            self.deployment.env, node_number(self.deployment.engines()[0])
        )
        tree: Path | None = None
        manifest: dict[str, Any] = {}
        if found.kind != model_fetch.HOST:
            token = self.deployment.env.get(found.token_env) if found.token_env else None
            cache = Path(
                self.deployment.env.get(model_fetch.CACHE_ENV) or model_fetch.DEFAULT_CACHE
            )
            tree, manifest = model_fetch.fetch(
                found, token, cache.resolve(), expected, announce=self.deployment.announce
            )
        login = self.deployment.ssh(context)
        sources = [found.location] if found.kind == model_fetch.HOST else []
        ssh = remote.ImageShell(
            login,
            lambda host: self.deployment.container_of(
                context, host, staging=True, writable=sources
            ),
        )
        for host, directory in self.model_targets():
            parent = posixpath.dirname(directory.rstrip("/")) or "/"
            login.run(
                host,
                context.stage,
                "create the model directory's parent",
                f"mkdir -p -- {shlex.quote(parent)}",
            )

        def stage(target: tuple[Host, str]) -> str:
            host, directory = target
            checked = json.loads(
                ssh.run(
                    host,
                    context.stage,
                    "check the staged checkpoint",
                    _MODEL_HOST,
                    feed=_sends(model_fetch.request("check", directory, expected)),
                )
            )
            if checked["status_sha256"] is not None:
                self.deployment.announce(f"model: {host.id} holds the checkpoint at {directory}")
                return str(checked["status_sha256"])
            if found.kind == model_fetch.HOST:
                head = model_fetch.request("copy", directory, expected, source=found.location)
                operation = "copy the checkpoint on the host"
            else:
                head = model_fetch.request("receive", directory, expected)
                operation = "stage the checkpoint"

            def feed(output: Any) -> None:
                output.write(head)
                if tree is not None:
                    model_fetch.send_tree(tree, manifest, output)

            staged = json.loads(ssh.run(host, context.stage, operation, _MODEL_HOST, feed=feed))
            self.deployment.announce(
                f"model: {host.id} {staged['action']} the checkpoint at {directory}"
            )
            return str(staged["status_sha256"])

        hosts: dict[str, dict[str, str]] = {}
        for (host, directory), status in parallel(ssh, stage, self.model_targets(), 4):
            hosts.setdefault(host.id, {})[directory] = status
        staged = {"tree_sha256": expected, "hosts": hosts}
        ssh_target.write_json(context.directory / "staged.json", staged)
        return Outcome({"staged_model": staged})

    def discover(self, context: StageContext) -> Outcome:
        """Discover the engine hosts, record the topology and stop engines that left the fleet."""
        ssh = self.deployment.ssh(context)
        self._check_homes(context, ssh)
        config = context.directory / "config"
        config.mkdir(mode=0o700)
        env = {
            **self.deployment.env,
            "NARWHAL_HOSTS": str(config / "hosts.local.json"),
            "NARWHAL_FLEET": str(config / "fleet.json"),
            "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
        }
        out = (context.directory / "discovery").resolve()
        discovery.discover(
            env,
            out,
            lambda login: remote.ImageShell(
                login, lambda host: self.deployment.container_of(context, host, gpus="auto")
            ),
        )
        self.deployment.supervised.stop_former_engines(context, ssh)
        return Outcome({"topology": topology.product(ssh_target.read_json(out / "topology.json"))})

    def _check_homes(self, context: StageContext, ssh: SSH) -> None:
        hosts = self.deployment.hosts()
        directory = shlex.quote(images.remote_dir(context.run_id))

        def write(host: Host) -> str:
            return ssh.run(
                host,
                context.stage,
                "write the host name to the run directory",
                f"umask 077 && mkdir -p {directory} && echo {shlex.quote(host.id)} "
                f"> {directory}/.host",
            )

        def read(host: Host) -> str:
            return ssh.run(
                host,
                context.stage,
                "read the host name from the run directory",
                f"cat {directory}/.host",
            )

        for _ in parallel(ssh, write, hosts, self.deployment.concurrency):
            pass
        found = {
            host.id: name
            for host, name in parallel(ssh, read, hosts, self.deployment.concurrency)
            if name != host.id
        }
        if found:
            shared = ", ".join(host.id for host in hosts if host.id in {*found, *found.values()})
            raise ValueError(
                f"the SSH user has the same home directory on these hosts: {shared}; give the "
                "user a separate home directory on each host"
            )

    def images(self, context: StageContext) -> Outcome:
        """Pull the release images on a host and record their IDs."""
        if self.deployment.release is None:
            raise ValueError(
                "the images stage needs the release manifest spec.release pins; run with "
                "--release-manifest FILE for a pre-release or air-gapped deploy"
            )
        host = self.deployment.host(context.instance)
        ssh = self.deployment.ssh(context)
        wanted = images.wanted(host, self.deployment.env, self.deployment.release)
        output = ssh.run(host, context.stage, "pull the release images", images.pull_script(wanted))
        platform, found = images.found_images(output)
        images.check(host, platform, found, wanted)
        pulled = {name: found[name] for name in sorted(wanted)}
        ssh_target.write_json(
            context.directory / images.EVIDENCE,
            {
                "host": host.id,
                "release": self.deployment.release.version,
                "platform": platform,
                "references": {name: wanted[name].reference for name in sorted(wanted)},
                "images": pulled,
            },
        )
        self.deployment.announce(
            f"images: {host.id} holds {', '.join(pulled)} of release "
            f"{self.deployment.release.version}"
        )
        return Outcome({"host_images": {"host": host.id, "images": pulled}})

    def model_staged(self, instance: str, recorded: Any) -> Any:
        """Recorded staging when every host still holds the checkpoint unchanged."""
        ssh = self.deployment.live_image_ssh(staging=True)
        hosts = {host.id: host for host in self.deployment.hosts()}
        for host_id, directories in recorded["hosts"].items():
            if host_id not in hosts:
                return None
            for directory, status in directories.items():
                found = json.loads(
                    ssh.run(
                        hosts[host_id],
                        "model",
                        "read the staged checkpoint's file status",
                        _MODEL_HOST,
                        feed=_sends(
                            model_fetch.request("status", directory, recorded["tree_sha256"])
                        ),
                    )
                )
                if found["status_sha256"] != status:
                    return None
        return recorded

    def host_images_now(self, instance: str, recorded: Any) -> Any:
        """Recorded images when the host still holds them."""
        ids = " ".join(shlex.quote(image) for image in recorded["images"].values())
        output = self.deployment.live_ssh(instance).run(
            self.deployment.host(recorded["host"]),
            "images",
            "read the release images",
            f"for id in {ids}; do docker image inspect --format '{{{{.Id}}}}' \"$id\" "
            f"2> /dev/null || {{ {remote.REQUIRE_DOCKER}; echo missing; }}; done",
        )
        found = output.split()
        return recorded if found == list(recorded["images"].values()) else None
