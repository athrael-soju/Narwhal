"""Reconcile pass of a fleet: admission checks, generated Secrets and the stage run."""

from __future__ import annotations

import contextlib
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.runtime import kubernetes_api, kubernetes_lease
from narwhal.runtime.kubernetes_api import (
    CUSTOM_RESOURCE_DEFINITION,
    NODE,
    STATEFUL_SET,
    Conflict,
    Kind,
    KubernetesError,
)

from ...pipeline import run_record
from ...pipeline.run_record import (
    FAILED,
    TIMEOUT,
    RunLocked,
)
from ...pipeline.runner.contract import StageFailed, check_directory
from ...spec.fleet_resource import crd as fleet_resource_crd
from ...spec.fleet_resource import identity as fleet_resource
from ...spec.fleet_resource.identity import KIND, NAME, READY, STAGES
from ...spec.inputs import InputError
from .. import cluster as cluster_client
from .. import inputs as k8s_inputs
from .. import objects as kubernetes_objects
from .. import placement as kubernetes_placement
from .. import rollout as kubernetes_rollout
from ..objects import Owner, controlled
from ..placement import EngineNodes
from ..target import credentials
from ..target import deployment as kubernetes_target
from ..target.deployment import KubernetesDeployment
from . import controller as controller_module
from . import fleets, log, passes, runs
from .router_storage import router_storage_change
from .runs import prune_runs

if TYPE_CHECKING:
    from ..cluster import Cluster
    from .controller import Controller


STALL_FILE = "controller-stall.json"


MAX_AGE = {"link": 1800.0}


KEY_CHECK_FILE = "controller-key-check.json"


VALIDATING_ADMISSION_POLICY = Kind(
    "admissionregistration.k8s.io",
    "v1",
    "ValidatingAdmissionPolicy",
    "validatingadmissionpolicies",
    namespaced=False,
)


VALIDATING_ADMISSION_POLICY_BINDING = Kind(
    "admissionregistration.k8s.io",
    "v1",
    "ValidatingAdmissionPolicyBinding",
    "validatingadmissionpolicybindings",
    namespaced=False,
)


SCHEMA_STALE = "SchemaStale"


POLICY_MISSING = "AdmissionPolicyMissing"


INPUT_REFUSED = "InputRefused"


ROUTER_STORAGE = "RouterStorageImmutable"


SECRET_NOT_OWNED = "SecretNotOwned"


STAGE_FAILED = "StageFailed"


NAME_REFUSED = "NameRefused"


def _stage_failed(message: str) -> passes.Outcome:
    """Stalled outcome for a failed stage, marked when the failure left the engines stopped."""
    down = kubernetes_placement.ENGINES_STOPPED in message
    return passes.Outcome(
        stalled=(STAGE_FAILED, message),
        not_ready=controller_module.ENGINES_STOPPED if down else "Stalled",
    )


class Reconciler:
    """Reconciler that runs one pass of a fleet and publishes its outcome."""

    def __init__(
        self, controller: Controller, cluster: Callable[[Mapping[str, str], Path], Cluster]
    ) -> None:
        self.controller = controller
        self._cluster = cluster
        self._key_refused: dict[str, tuple[int, str, str]] = {}

    def forget(self, uid: str) -> None:
        """Drop the refused key recorded for a fleet."""
        self._key_refused.pop(uid, None)

    def reconcile(self, object_key: str) -> None:
        """Run one pass of a fleet, publish its outcome and queue a retry when needed."""
        fleet = self.controller.informer.get(object_key)
        if fleet is None:
            return
        uid, generation = fleets.uid(fleet), fleets.generation(fleet)
        status = fleet.get("status")
        live: dict[str, Any] = dict(status) if isinstance(status, dict) else {}
        if self.controller.written.get(uid) is None:
            self.controller.written[uid] = dict(live)
            self.controller.export_records.setdefault(uid, list(live.get("exports") or []))
            self.controller.fleet_answers.setdefault(uid, list(live.get("fleetRequests") or []))
            ready = next((c for c in live.get("conditions") or [] if c.get("type") == READY), None)
            if (
                ready
                and ready.get("status") == "True"
                and ready.get("observedGeneration") == generation
            ):
                self.controller.ready.setdefault(uid, generation)
        self.controller.notes = passes.PassNotes(self.controller.clock())
        self.controller.progress_at = self.controller.monotonic()
        self.controller.stuck_said = False
        try:
            self._read_nodes(fleet)
            try:
                outcome = self._reconcile(fleet)
            except Exception as exc:
                outcome = passes.Outcome(retrying=f"{type(exc).__name__}: {exc}")
                if self.controller.changed(uid, outcome):
                    log.log.exception("reconcile of %s failed; trying again", object_key)
                self.controller.queue.add_rate_limited(object_key)
            else:
                if outcome.retrying:
                    self.controller.queue.add_rate_limited(object_key)
                else:
                    self.controller.queue.forget(object_key)
            self.controller.publisher.publish(fleet, outcome)
            self.controller.log_pass(fleet, outcome)
        finally:
            self.controller.progress_at = None

    def _read_nodes(self, fleet: Mapping[str, Any]) -> None:
        """Read the engine nodes and the engines held by the routers, and log what changed."""
        uid = fleets.uid(fleet)
        try:
            env = self.controller.env(fleet)
            roles: dict[str, str] = {}
            directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
            if (directory / run_record.RECORD).is_file():
                check_directory(directory)
                deployment = self.deployment(directory, env)
                roles = deployment.start_roles()
                env = deployment.topology_env()
            nodes = EngineNodes.read(
                lambda name: self.controller.client.get(NODE, name), env, roles
            )
        except (InputError, KubernetesError, OSError, ValueError, KeyError) as exc:
            log.log.warning("the engine nodes were not read: %s", exc)
            self.controller.nodes.pop(uid, None)
        else:
            before = self.controller.nodes.get(uid)
            for name, why in nodes.lost.items():
                if before is None or name not in before.lost:
                    engines = ", ".join(r for r, node in nodes.nodes.items() if node == name)
                    log.log.warning(
                        "engine node %s %s; %s serve nothing until it returns", name, why, engines
                    )
            for name in before.lost if before is not None else ():
                if name not in nodes.lost:
                    log.log.info("engine node %s is Ready again", name)
            self.controller.nodes[uid] = nodes
        try:
            lease = self.controller.client.get(
                kubernetes_api.LEASE, kubernetes_objects.ROUTER_LEASE
            )
        except KubernetesError as exc:
            log.log.warning("the routers' Lease was not read: %s", exc)
            self.controller.held.pop(uid, None)
        else:
            held = kubernetes_lease.held_engines(lease)
            if held != self.controller.held.get(uid, {}):
                if held:
                    log.log.warning(
                        "the routers hold %s out of placement: %s",
                        ", ".join(sorted(held)),
                        "; ".join(f"{iid} {why}" for iid, why in sorted(held.items())),
                    )
                else:
                    log.log.info("the routers hold no engine out of placement")
            self.controller.held[uid] = held

    def _blocked(self, fleet: Mapping[str, Any]) -> tuple[str, str] | None:
        """Stall reason and message when the fleet may not be deployed, or None."""
        if (fleet.get("metadata") or {}).get("name") != NAME:
            return NAME_REFUSED, f"a namespace holds one {KIND}, and it is named {NAME}"
        crd = self.controller.client.get(CUSTOM_RESOURCE_DEFINITION, fleet_resource.CRD_NAME)
        if crd is None or not fleet_resource_crd.crd_current(crd):
            return SCHEMA_STALE, (
                f"the installed CRD {fleet_resource.CRD_NAME} does not hold this controller's "
                f"schema ({fleet_resource_crd.schema_digest()[:12]}); apply the CRD of this "
                "release's narwhal chart with kubectl apply --server-side"
            )
        if why := self._policy_missing(self.controller.settings.admission_policy):
            return POLICY_MISSING, why
        try:
            env = self.controller.env(fleet)
            k8s_inputs.inputs(env, policy=self.controller.settings.policy)
        except InputError as exc:
            return INPUT_REFUSED, "; ".join(exc.problems)
        except (ValueError, KeyError) as exc:
            return INPUT_REFUSED, str(exc)
        runtime = (
            (fleets.spec(fleet).get("engines") or {}).get("resources", {}).get("runtimeClassName")
        )
        if runtime and runtime not in self.controller.settings.runtime_classes:
            return INPUT_REFUSED, (
                f"engines.resources.runtimeClassName: the cluster admin allows only "
                f"{', '.join(self.controller.settings.runtime_classes) or 'no RuntimeClass'} in "
                "runtimeClassNames"
            )
        routers = fleets.spec(fleet).get("routers") or {}
        router_set = self.controller.client.get(STATEFUL_SET, kubernetes_objects.ROUTER_SET)
        if (
            isinstance(routers, Mapping)
            and router_set is not None
            and controlled(Owner.of(fleet), router_set)
            and (why := router_storage_change(router_set, routers))
        ):
            return ROUTER_STORAGE, why
        return None

    def _policy_missing(self, name: str) -> str | None:
        """Message when an admission policy or its denying binding is missing, or None."""
        policy = self.controller.client.get(VALIDATING_ADMISSION_POLICY, name)
        binding = self.controller.client.get(VALIDATING_ADMISSION_POLICY_BINDING, name)
        bound = (binding or {}).get("spec") or {}
        if (
            policy is None
            or bound.get("policyName") != name
            or "Deny" not in (bound.get("validationActions") or [])
        ):
            return (
                f"the admission policy {name} or its binding is missing or does not deny; the "
                "controller creates nothing until the narwhal chart installs them"
            )
        return None

    def _generate_secrets(
        self, fleet: Mapping[str, Any], env: Mapping[str, str]
    ) -> passes.Outcome | None:
        """Create the generated Secrets, and return an outcome when the pass must wait."""
        wanted = kubernetes_rollout.generated_secrets(env)
        if not wanted:
            return None
        if why := self._policy_missing(self.controller.settings.secret_policy):
            return passes.Outcome(stalled=(POLICY_MISSING, why))
        owner = Owner.of(fleet)
        for secret in wanted:
            name, key = secret["name"], secret["key"]
            found = self.controller.client.get(controller_module.SECRET, name)
            if found is None:
                document = kubernetes_objects.generated_secret(
                    owner, name, key, secrets.token_hex(32)
                )
                try:
                    self.controller.writer.create(controller_module.SECRET, document)
                except Conflict:
                    return passes.Outcome(retrying=f"the Secret {name} was made meanwhile")
                log.log.info("generated a Secret owned by the fleet")
                continue
            metadata = {"metadata": dict(found.get("metadata") or {})}
            usable = found.get("type") == "Opaque" and key in (found.get("data") or {})
            del found
            field = {
                fleet_resource.ROUTER_TOKEN_SECRET["name"]: "controlTokenSecret",
                fleet_resource.ENGINE_KEY_SECRET["name"]: "engines.apiKeySecret",
            }.get(name)
            named = f", or name a Secret in spec.{field}" if field else ""
            if controlled(owner, metadata):
                if not usable:
                    return passes.Outcome(
                        stalled=(
                            SECRET_NOT_OWNED,
                            f"the Secret {name} is not Opaque or holds no key {key}; delete it, "
                            "and the controller generates it again",
                        )
                    )
                continue
            earlier = [
                reference
                for reference in metadata["metadata"].get("ownerReferences") or []
                if reference.get("kind") == KIND and reference.get("controller") is True
            ]
            if earlier:
                return passes.Outcome(
                    retrying=f"the Secret {name} belongs to an earlier {KIND} of this name; "
                    "garbage collection deletes it"
                )
            return passes.Outcome(
                stalled=(
                    SECRET_NOT_OWNED,
                    f"the Secret {name} exists and the fleet does not own it, so the "
                    f"controller does not use it: delete it, and the controller generates it"
                    f"{named}",
                )
            )
        return None

    def _reconcile(self, fleet: dict[str, Any]) -> passes.Outcome:
        """Outcome of one pass: a stop, a stall or a stage run."""
        uid, generation = fleets.uid(fleet), fleets.generation(fleet)
        spec = fleets.spec(fleet)
        directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        if spec.get("stopped") and (fleet.get("metadata") or {}).get("name") == NAME:
            self._stop(directory, uid)
            return passes.Outcome(stopped=True)
        if blocked := self._blocked(fleet):
            return passes.Outcome(stalled=blocked)
        runs.private_dirs(directory.parent)
        source = spec.get("reuseFrom")
        self.controller.previous[uid] = prune_runs(
            self.controller.state,
            self.controller.namespace,
            uid,
            int(spec.get("retainRuns") or 3),
            source,
            self._prune_tree(directory, fleet),
        )
        if (
            source
            and source != uid
            and (
                runs.run_directory(self.controller.state, self.controller.namespace, source)
            ).is_dir()
        ):
            self.controller.previous[uid] = [source, *self.controller.previous[uid]]
        env = self.controller.env(fleet)
        if (held := self._generate_secrets(fleet, env)) is not None:
            return held
        refused = self._key_refused.get(uid)
        if refused is not None and refused[:2] == (generation, fleets.requested_at(fleet)):
            return passes.Outcome(stalled=(INPUT_REFUSED, refused[2]))
        stall = None
        if directory.exists():
            check_directory(directory)
            stall = runs.read_private(directory / STALL_FILE)
        if stall and (stall.get("generation"), stall.get("requested_at")) == (
            generation,
            fleets.requested_at(fleet),
        ):
            return _stage_failed(str(stall.get("message") or ""))
        return self._run(fleet, directory, env)

    def _prune_tree(self, directory: Path, fleet: Mapping[str, Any]) -> Callable[[str], bool]:
        """Function that starts the removal of a run's work tree from the fleet's volume."""

        def prune(run_id: str) -> bool:
            try:
                deployment = self.deployment(directory, self.controller.env(fleet))
                return deployment.prune_work_tree(deployment.cluster(None), run_id)
            except (ValueError, KeyError, OSError) as exc:
                log.log.warning("the work tree of run %s is not pruned yet: %s", run_id, exc)
                return False

        return prune

    def _reuse_source(self, spec: Mapping[str, Any], uid: str) -> Path | None:
        """Run directory of the fleet named by spec.reuseFrom, or None."""
        source = spec.get("reuseFrom")
        if not source or source == uid:
            return None
        directory = runs.run_directory(
            self.controller.state, self.controller.namespace, str(source)
        )
        if not directory.is_dir():
            log.log.warning("spec.reuseFrom names %s, whose run directory is gone", source)
            return None
        return directory

    def deployment(self, directory: Path, env: Mapping[str, str]) -> KubernetesDeployment:
        """Deployment of a fleet on the state volume, with the cluster access of the controller."""
        deployment = KubernetesDeployment(directory, env, cluster=self._cluster, max_age=MAX_AGE)
        deployment.announce = log.log.info
        return deployment

    def _key_check_due(self, directory: Path, fleet: Mapping[str, Any]) -> bool:
        """Whether a key check is due for this generation and request of the fleet."""
        if not directory.exists():
            return True
        check_directory(directory)
        last = runs.read_private(directory / KEY_CHECK_FILE)
        if last is None or (last.get("generation"), last.get("requested_at")) != (
            fleets.generation(fleet),
            fleets.requested_at(fleet),
        ):
            return True
        at = last.get("at")
        if isinstance(at, bool) or not isinstance(at, int | float):
            return True
        return self.controller.clock() - at >= self.controller.settings.key_check_period

    def _stop(self, directory: Path, uid: str) -> None:
        """Delete the workloads of a stopped fleet."""
        runs.private_dirs(directory)
        env = {
            cluster_client.NAMESPACE: self.controller.namespace,
            kubernetes_target.FLEET_UID: uid,
        }
        deployment = self.deployment(directory, env)
        deployment.progress = self.controller.progress
        with run_record.locked(directory):
            deleted = deployment.stop(deployment.cluster())
            deployment.forget_started()
        if deleted:
            log.log.info("stopped the fleet: deleted %d objects", len(deleted))

    def _run(self, fleet: dict[str, Any], directory: Path, env: dict[str, str]) -> passes.Outcome:
        """Run the stages of the fleet and return the outcome of the pass."""
        uid, generation = fleets.uid(fleet), fleets.generation(fleet)
        spec = fleets.spec(fleet)
        inputs = k8s_inputs.inputs(env, policy=self.controller.settings.policy)
        digests = {name: value.digest for name, value in inputs.items()}
        current = passes.Pass(kubernetes_api.key(fleet), uid, generation, digests)
        deployment = self.deployment(directory, env)
        deployment.progress = self.controller.progress
        deployment.key_check = self._key_check_due(directory, fleet)

        def announce(line: str) -> None:
            self.controller.progress()
            if not self.controller.notes.ran:
                self.controller.notes.ran = True
                log.log.info("pass of generation %d started", generation)
            log.log.info("%s", line)
            self.controller.publisher.publish(fleet, passes.Outcome(), directory=directory)

        deployment.announce = announce
        with self.controller.lock:
            self.controller.current_pass = current
        cached = self.controller.informer.get(kubernetes_api.key(fleet))
        if cached is None or fleets.uid(cached) != uid:
            current.stop.cancel(*STAGES)
        elif fleets.generation(cached) != generation:
            self.controller.interrupt(current, cached)
        try:
            self.controller.publisher.publish(
                fleet, passes.Outcome(), directory=directory, started=generation
            )
            self.controller.publisher.deployment_status(deployment)
            try:
                result = deployment.runner().run(
                    inputs,
                    until=spec.get("until"),
                    stop=current.stop,
                    reuse_from=self._reuse_source(spec, uid),
                )
            finally:
                if deployment.credentials.key_checked_at is not None and directory.exists():
                    runs.write_private(
                        directory,
                        KEY_CHECK_FILE,
                        {
                            "at": self.controller.clock(),
                            "generation": generation,
                            "requested_at": fleets.requested_at(fleet),
                        },
                    )
                self.controller.publisher.deployment_status(deployment)
                self.controller.notes.notes = list(deployment.notes)
        except StageFailed as exc:
            entry = exc.record
            if entry["status"] in (FAILED, TIMEOUT):
                message = f"{exc.key} {entry['status']}: {entry['failure']['message']}"
                runs.write_private(
                    directory,
                    STALL_FILE,
                    {
                        "generation": generation,
                        "requested_at": fleets.requested_at(fleet),
                        "stage": exc.key,
                        "message": message,
                    },
                )
                return _stage_failed(message)
            return passes.Outcome(retrying=str(exc))
        except RunLocked as exc:
            return passes.Outcome(retrying=str(exc))
        except credentials.KeyRefused as exc:
            message = "; ".join(exc.problems)
            self._key_refused[uid] = (generation, fleets.requested_at(fleet), message)
            return passes.Outcome(stalled=(INPUT_REFUSED, message))
        except InputError as exc:
            return passes.Outcome(stalled=(INPUT_REFUSED, "; ".join(exc.problems)))
        finally:
            with self.controller.lock:
                self.controller.current_pass = None
        if result.stopped:
            edited = self.controller.informer.get(kubernetes_api.key(fleet))
            return passes.Outcome(
                stopping=edited is not None
                and fleets.uid(edited) == uid
                and bool(fleets.spec(edited).get("stopped"))
            )
        with contextlib.suppress(FileNotFoundError):
            (directory / STALL_FILE).unlink()
        self.controller.ready[uid] = generation
        return passes.Outcome()
