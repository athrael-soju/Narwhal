"""Host preparation stages: access, model, discovery and images."""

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
from ...spec.hosts import Host, parallel
from ...spec.inputs import (
    node_number,
)
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


_MODEL_HOST = "python3 -c " + shlex.quote(model_fetch.HOST_SCRIPT)


def _sends(data: bytes) -> Callable[[Any], None]:
    """Return a `feed` that writes `data` to a host command's standard input."""

    def feed(output: Any) -> None:
        output.write(data)

    return feed


class Preparation:
    """Host preparation stages: access, model, discovery and images."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def access(self, context: StageContext) -> None:
        """Log in to the host and record its hostname: the `access` stage."""
        host = self.deployment.host(context.instance)
        name = ssh_target.SSH(self.deployment.env, context.directory / "logs").run(
            host, "access", "management access", "hostname"
        )
        write_private(context.directory / "hostname.txt", (name + "\n").encode())

    def model_targets(self) -> list[tuple[Host, str]]:
        """Each engine host and model directory the `model` stage stages, once each."""
        targets: dict[tuple[str, str], Host] = {}
        for role in self.deployment.engines():
            host = self.deployment.owner(role)
            targets.setdefault(
                (host.id, discovery.value(self.deployment.env, node_number(role), "MODEL_DIR")),
                host,
            )
        return [(host, directory) for (_, directory), host in targets.items()]

    def model(self, context: StageContext) -> Outcome:
        """Fetch the checkpoint once, on this workstation, and stage it on every engine host.

        The token never leaves this process: the host steps get the files, not the credential.
        """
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
            # The parent must exist before the container binds it, or the staged tree is lost.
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
        """Inspect the hosts and write the deployment package: the `discover` stage."""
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
        return Outcome({"topology": topology.product(ssh_target.read_json(out / "topology.json"))})

    def images(self, context: StageContext) -> Outcome:
        """Pull and check the release images this host runs."""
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
        """Return whether the staged checkpoint holds."""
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
        """Return whether a host's release images hold while the host has each recorded image ID."""
        ids = " ".join(shlex.quote(image) for image in recorded["images"].values())
        output = self.deployment.live_ssh(instance).run(
            self.deployment.host(recorded["host"]),
            "images",
            "read the release images",
            f"for id in {ids}; do docker image inspect --format '{{{{.Id}}}}' \"$id\" "
            "2> /dev/null || echo missing; done",
        )
        found = output.split()
        return recorded if found == list(recorded["images"].values()) else None
