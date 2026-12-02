"""The engine key and router token: their HMACs, the key check and the recorded credential."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

from narwhal.files import write_private
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    JOB,
)

from ....runtime.control_token import BASE64URL_CHARACTERS, GENERATE, HEX_DIGITS, ROUTER_TOKEN_ENV
from ... import kubernetes_gate
from ...launch_engine.kubernetes import (
    api_key_secret,
)
from ...launch_engine.plan import API_KEY_ENV
from ...pipeline import run_record
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Input
from ...spec.fleet_resource import identity as fleet_resource
from ...spec.inputs import InputError
from .. import jobs, placement
from .. import objects as kubernetes_objects
from ..inputs import (
    FLEET_UID,
)
from . import deployment as kubernetes_target
from .contexts import KEY_CHECK, KeyContext

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


CREDENTIAL_FILE = "credential.json"


ENGINE_KEY_WEAK = "engine_key_weak"


_KEY_HMAC = f"""import hashlib, hmac, json, os
from narwhal.runtime.control_token import token_problem
salt = bytes.fromhex(open('/tmp/narwhal-in/salt').read().strip())
names = {{"hmac_sha256": {API_KEY_ENV!r}, "control_hmac_sha256": {ROUTER_TOKEN_ENV!r}}}
digests = {{
    field: hmac.new(salt, os.environ[name].encode(), hashlib.sha256).hexdigest()
    for field, name in names.items()
    if name in os.environ
}}
if {API_KEY_ENV!r} in os.environ:
    digests[{ENGINE_KEY_WEAK!r}] = token_problem(os.environ[{API_KEY_ENV!r}]) is not None
with open('/tmp/narwhal-key.json', 'w') as out:
    json.dump(digests, out)
"""


KEYED_FACTS = {"hmac_sha256": "credential", "control_hmac_sha256": "control_credential"}


_RECORDED = {"hmac_sha256": "hmac", "control_hmac_sha256": "control_hmac"}


class KeyRefused(InputError):
    """The Secret that spec.engines.apiKeySecret names holds an engine API key too weak to use."""


class Credentials:
    """The engine key and router token: their HMACs, the key check and the recorded credential."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment
        self._credential: dict[str, str] | None = None
        self.key_checked_at: float | None = None

    def keyed(self, inputs: Mapping[str, Input], *, observe: bool) -> dict[str, Input]:
        """Return `inputs` with each credential's HMAC added to its fact."""
        found = dict(inputs)
        if not any(fact in found for fact in KEYED_FACTS.values()):
            return found
        if observe and not self._fleet_holds():
            return found
        digests = self.key_hmacs(observe=observe)
        for reported, fact in KEYED_FACTS.items():
            if fact in found and digests.get(reported) is not None:
                reference = found[fact]
                found[fact] = Input.value(
                    {"reference": reference.digest, "key_hmac_sha256": digests[reported]},
                    reference.source,
                )
        return found

    def located(self, inputs: Mapping[str, Input]) -> dict[str, Input]:
        """Return `inputs` with the stale node inventory `discover` recorded added to `cluster`."""
        found = dict(inputs)
        stale = placement.stale_inventory(self.deployment.directory)
        if stale is not None and "cluster" in found:
            reference = found["cluster"]
            found["cluster"] = Input.value(
                {"reference": reference.digest, "stale_inventory": stale}, reference.source
            )
        return found

    def _fleet_holds(self) -> bool:
        """Whether the namespace holds the fleet of this run's uid."""
        live = self.deployment.cluster().get(kubernetes_target.FLEET, fleet_resource.NAME)
        return live is not None and live["metadata"].get("uid") == self.deployment.env[FLEET_UID]

    def recorded_credential(self) -> dict[str, str] | None:
        """Return the salt and the HMACs the last key check left in the run directory, or None."""
        path = self.deployment.directory / CREDENTIAL_FILE
        if not path.is_file():
            return None
        found = placement.read_json(path)
        fields = (
            [field for field in _RECORDED.values() if field in found]
            if isinstance(found, dict)
            else []
        )
        if not isinstance(found, dict) or not all(
            isinstance(found.get(field), str) and kubernetes_target.HEX64.fullmatch(found[field])
            for field in ("salt", *fields)
        ):
            raise ValueError(f"{path} holds no salt and HMAC; remove it and run again")
        return {field: found[field] for field in ("salt", *fields)}

    def key_hmacs(self, *, observe: bool) -> dict[str, str]:
        """Return the HMAC-SHA256 of each credential under the fleet's salt, by `KEYED_FACTS` field.

        The salt is drawn once per run directory and kept there.
        """
        recorded = self.recorded_credential()
        if not observe:
            return {
                field: recorded[name]
                for field, name in _RECORDED.items()
                if recorded and name in recorded
            }
        salt = recorded["salt"] if recorded else secrets.token_hex(32)
        digests = self._key_check(salt)
        self._credential = {
            "salt": salt,
            **{_RECORDED[field]: digest for field, digest in digests.items()},
        }
        self.save_credential()
        self.key_checked_at = time.time()
        return digests

    def save_credential(self) -> None:
        """Keep the key check's salt and HMAC once the run directory holds its record."""
        if (
            self._credential is None
            or not (self.deployment.directory / run_record.RECORD).is_file()
        ):
            return
        path = self.deployment.directory / CREDENTIAL_FILE
        if path.is_file() and placement.read_json(path) == self._credential:
            return
        pending = path.with_name(f".{CREDENTIAL_FILE}.{os.getpid()}")
        write_private(pending, (json.dumps(self._credential) + "\n").encode())
        os.replace(pending, path)

    def _key_check(self, salt: str) -> dict[str, str]:
        """Run a key-check Job and return the credentials' HMACs by `KEYED_FACTS` field."""
        cluster = self.deployment.cluster()
        # Delete a key check an earlier process left: its HMAC may be of an earlier key.
        name = kubernetes_objects.job_name(
            KEY_CHECK, self.deployment.env[FLEET_UID], KEY_CHECK, "", 0, 0
        )
        command = jobs.gate_command(
            inputs=True,
            returns={"key.json": "/tmp/narwhal-key.json"},
            command=["python", "-c", _KEY_HMAC],
        )
        files = {kubernetes_gate.INPUTS: kubernetes_gate.pack({"salt": salt.encode()})}
        gate = jobs.Gate(KEY_CHECK, KEY_CHECK, command, files=files)
        keep = f"deploy/{KEY_CHECK}/{name}"
        job = self.deployment.gates.gate_job_at(gate, name, keep, None)
        fleet = self.deployment.fleet()
        inputs = kubernetes_objects.inputs(fleet, job, gate.files)
        with tempfile.TemporaryDirectory() as folder:
            logs = Path(folder)
            if (self.deployment.directory / run_record.RECORD).is_file():
                logs = self.deployment.directory / "live" / KEY_CHECK
            context = cast(StageContext, KeyContext(logs))
            try:
                self.deployment.remove(cluster, JOB, name)
                self.deployment.gates.gone(cluster, name)
                self.deployment.apply(cluster, inputs)
                self.deployment.gates.create_job(
                    cluster, jobs.stamp(kubernetes_objects.job(fleet, job), inputs)
                )
                result = self.deployment.gates.finish_gate(context, gate, name)
            finally:
                self.deployment.remove(cluster, JOB, name)
                self.deployment.remove(cluster, CONFIG_MAP, name)
        reported = jobs.gate_json(result, result.files["key.json"], "key.json")
        held = {"control_hmac_sha256": "the router control token"}
        if api_key_secret(self.deployment.env) is not None:
            held["hmac_sha256"] = "the engine API key"
        digests = {}
        for name_of, what in held.items():
            digest = reported.get(name_of) if isinstance(reported, dict) else None
            if not isinstance(digest, str) or not kubernetes_target.HEX64.fullmatch(digest):
                raise jobs.GateOutputError(f"Job {name} reported no HMAC of {what}")
            digests[name_of] = digest
        result.log.unlink(missing_ok=True)
        if self.deployment.state_root is not None:
            kept = self.deployment.state_root / keep
            if kept.is_dir() and not kept.is_symlink():
                shutil.rmtree(kept, ignore_errors=True)
        if (secret := api_key_secret(self.deployment.env)) is not None:
            weak = reported.get(ENGINE_KEY_WEAK)
            if not isinstance(weak, bool):
                raise jobs.GateOutputError(f"Job {name} reported no check of the engine API key")
            if weak:
                raise KeyRefused(
                    [
                        f"spec.engines.apiKeySecret: the key {secret['key']} of the Secret "
                        f"{secret['name']} holds fewer than 32 random bytes. Put {HEX_DIGITS} hex "
                        f"digits or {BASE64URL_CHARACTERS} base64url characters, such as "
                        f"{GENERATE} prints, in a new Secret and name it in "
                        "spec.engines.apiKeySecret"
                    ]
                )
        return digests
