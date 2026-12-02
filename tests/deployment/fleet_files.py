"""Run `narwhal deploy` from a fleet file the tests' deployment variables describe."""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import patch

from narwhal import command
from narwhal.deployment import fleet_spec
from narwhal.deployment.hosts import write_private
from tests.deployment import env_fleets

_NO_FILE = ("init", "cache-groups")


def write(
    env: Mapping[str, str], directory: Path, *, target: str = "ssh"
) -> tuple[Path, env_fleets.Converted]:
    directory.mkdir(parents=True, exist_ok=True)
    secrets = directory / "fleet-secrets.yaml"
    secrets.unlink(missing_ok=True)
    converted = env_fleets.convert(
        {name: value for name, value in env.items() if name.startswith("NARWHAL_")},
        target=target,
        secrets_file=str(secrets),
    )
    if target == "ssh":
        write_private(secrets, env_fleets.dump(converted.secrets).encode())
    path = directory / "fleet.yaml"
    path.write_text(env_fleets.dump(converted.fleet))
    return path, converted


_STAGE_COMMANDS = ("plan", "run", "status", "down")


def argv(arguments: Sequence[str], env: Mapping[str, str] | None = None) -> list[str]:
    """`arguments`, a `deploy` command line, with `--fleet` naming the fleet `env` describes."""
    words = list(arguments)
    if len(words) < 2 or words[0] != "deploy" or words[1] in _NO_FILE or "--fleet" in words:
        return words
    if words[1] not in _STAGE_COMMANDS:
        return [*words, "--fleet", os.devnull]
    target = words[words.index("--target") + 1] if "--target" in words else "ssh"
    directory = Path(tempfile.mkdtemp(prefix="fleet-file-"))
    path, _ = write(dict(os.environ if env is None else env), directory, target=target)
    return [*words, "--fleet", str(path)]


def main(arguments: Sequence[str]) -> int:
    """Run `narwhal <arguments>` from the fleet file the environment's variables describe."""
    words = argv(arguments)
    variables = {name: value for name, value in os.environ.items() if name.startswith("NARWHAL_")}
    kept = fleet_spec.workstation(os.environ)
    with contextlib.ExitStack() as stack:
        if (
            len(words) > 1
            and words[0] == "deploy"
            and words[1] not in (*_STAGE_COMMANDS, *_NO_FILE)
        ):

            def load(
                path: Path,
                *,
                target: str,
                environ: Mapping[str, str] | None = None,
                **release: object,
            ) -> fleet_spec.Loaded:
                return fleet_spec.Loaded(path, {}, variables)

            stack.enter_context(patch.object(fleet_spec, "load", load))
        stack.enter_context(patch.dict(os.environ, kept, clear=True))
        return command.main(words)


def controller_main(arguments: Sequence[str]) -> int:
    """Run `narwhal <arguments>` with the environment's variables as the ones a fleet file gives."""
    words = [*arguments, "--fleet", os.devnull] if "--fleet" not in arguments else list(arguments)
    variables = {name: value for name, value in os.environ.items() if name.startswith("NARWHAL_")}

    def load(
        path: Path, *, target: str, environ: Mapping[str, str] | None = None, **release: object
    ) -> fleet_spec.Loaded:
        return fleet_spec.Loaded(path, {}, variables)

    with (
        patch.object(fleet_spec, "load", load),
        patch.dict(os.environ, fleet_spec.workstation(os.environ), clear=True),
    ):
        return command.main(words)
