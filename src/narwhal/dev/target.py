"""The local target of `narwhal deploy`: a fleet on one workstation.

A `NarwhalFleet` file whose `spec.local` names a dev template defines the fleet. The run
directory is the dev instance. It holds `fleet.yaml`, the downloads under `assets`, the
instance files that `prepare` writes from the fleet file, `lifecycle.json`, the router token
and one `run-*` directory for each generation of the fleet.

The fleet file is the only input. `instance.json` keeps the SHA-256 of the settings that it was
written from. When the fleet file changes, a run writes the instance again, once the fleet is
stopped, and the stage graph reruns from `package`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import tempfile
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from narwhal.config.loading import load as load_fleet
from narwhal.contracts import canonical_digest
from narwhal.deployment import fleet_resource, router_settings, run_record
from narwhal.deployment.deploy import InputError
from narwhal.deployment.dev_graph import DIRECT_GRAPH, LAUNCHED_GRAPH
from narwhal.deployment.fleet_spec import read_document
from narwhal.deployment.launch_engine.runtime import write_private
from narwhal.deployment.runner import RunResult

from . import downloads, launch, lifecycle, template
from .template import starts_directly

# The run directory `--target local` uses unless `--run` names another, and its fleet file.
DEFAULT_RUN = Path("runs/dev")
FLEET_FILE = "fleet.yaml"
# The files `prepare` writes from the fleet file.
INSTANCE_FILES = ("instance.json", "template.json", "fleet.json", "engine-launch.json")
# The key in `instance.json` that holds the digest of the settings it was written from.
SETTINGS = "fleet_settings"
DOCS = "https://athrael-soju.github.io/Narwhal/cli/Dev/"

# The spec fields of the other targets, and the local field that replaces each where one does.
REFUSED = {
    "ssh": "spec.local",
    "engines": "spec.local.model, spec.local.engineCount, spec.local.portBase and spec.local.gpus",
    "routers": None,
    "haproxy": None,
    "images": None,
    "controlTokenSecret": "router-token in the run directory, or NARWHAL_ROUTER_TOKEN",
    "calibration": None,
    "firstTokenMarginS": None,
    "fabric": None,
    "timeouts": None,
    "until": None,
    "stopped": None,
    "retainRuns": None,
}
# The fields of spec.local that apply to one kind of template only.
LAUNCHED_ONLY = ("tokenizerDir", "gpus", "interface", "memory")
DIRECT_ONLY = ("accelerator", "engineBinary")


def installed() -> dict[str, dict[str, Any]]:
    """Return the installed dev templates, by file name."""
    found = {}
    for entry in resources.files("narwhal.dev").iterdir():
        if entry.name.endswith(".json"):
            document = json.loads(entry.read_text())
            if document.get("schema") == "narwhal.dev-template":
                found[entry.name] = document
    return dict(sorted(found.items()))


def default_template() -> str:
    """Return the installed template that a fleet file runs when init names none.

    Its engines start directly and run on a GPU or on the CPU.
    """
    return next(name for name, document in installed().items() if document.get("setup_default"))


def template_for_model(served: str) -> str:
    """Return the installed template whose engines start directly and serve the model `served`."""
    found = {
        document["model"]["served_name"].lower(): name
        for name, document in installed().items()
        if starts_directly(document)
    }
    if served.lower() not in found:
        raise ValueError(f"no installed template serves {served}; choose from {', '.join(found)}")
    return found[served.lower()]


def _read_template(value: str, base: Path) -> tuple[dict[str, Any], str]:
    """Return the template `spec.local.template` names, and the SHA-256 of its file."""
    if "/" in value:
        path = Path(value).expanduser()
        data = (path if path.is_absolute() else base / path).read_bytes()
    else:
        name = value if value.endswith(".json") else value + ".json"
        if name not in installed():
            raise InputError(
                [
                    f"spec.local.template: no installed template is named {value}; choose from "
                    f"{', '.join(installed())}, or give a template file's path"
                ]
            )
        data = resources.files("narwhal.dev").joinpath(name).read_bytes()
    document = json.loads(data)
    if document.get("schema") != "narwhal.dev-template" or document.get("schema_version") != 1:
        raise InputError([f"spec.local.template: {value} is no narwhal.dev-template version 1"])
    return document, hashlib.sha256(data).hexdigest()


def _path(value: str, base: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path).absolute()


@dataclass(frozen=True)
class Fleet:
    """A checked local fleet file and the template it runs, with the file's overrides."""

    path: Path
    document: dict[str, Any]
    template: dict[str, Any]
    template_sha256: str

    @property
    def spec(self) -> dict[str, Any]:
        return dict(self.document["spec"])

    @property
    def local(self) -> dict[str, Any]:
        return dict(self.document["spec"]["local"])

    @property
    def direct(self) -> bool:
        return starts_directly(self.template)

    def settings(self) -> dict[str, Any]:
        """Return everything that shapes the instance: the template's bytes and every field.

        Paths are resolved against the fleet file's directory.
        """
        local = self.local
        local.pop("templateSha256", None)
        for name in ("engineBinary", "model", "tokenizerDir"):
            if name in local:
                local[name] = str(_path(local[name], self.path.parent))
        return {
            "template": self.template_sha256,
            "local": local,
            **{
                name: self.spec[name]
                for name in ("slo", *router_settings.SECTIONS, "profiling")
                if name in self.spec
            },
        }

    def digest(self) -> str:
        return canonical_digest(self.settings())

    @property
    def graph(self) -> Any:
        return DIRECT_GRAPH if self.direct else LAUNCHED_GRAPH


def check(document: dict[str, Any]) -> list[str]:
    """Return what is wrong with a local fleet document, field by field."""
    problems = []
    if document.get("apiVersion") != fleet_resource.API_VERSION:
        problems.append(f"set apiVersion to {fleet_resource.API_VERSION}")
    if document.get("kind") != fleet_resource.KIND:
        problems.append(f"set kind to {fleet_resource.KIND}")
    metadata = document.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("name") != fleet_resource.NAME:
        problems.append(f"set metadata.name to {fleet_resource.NAME}")
    if "status" in document:
        problems.append("a fleet file holds no status")
    spec = document.get("spec")
    if not isinstance(spec, dict) or "local" not in spec:
        problems.append("set spec.local.template: the dev template the workstation's fleet runs")
        return problems
    rest = {}
    for name, value in spec.items():
        if name in REFUSED:
            replacement = REFUSED[name]
            problems.append(
                f"spec.{name} does not apply to the local target"
                + (f"; set {replacement}" if replacement else "")
            )
        else:
            rest[name] = value
    problems.extend(fleet_resource.structural_problems(rest, fleet_resource.LOCAL_SPEC, "spec"))
    memory = spec["local"].get("memory") if isinstance(spec["local"], dict) else None
    if isinstance(memory, dict):
        pairs = (("engineMiB", "deviceMiB"), ("engineFraction", "deviceFraction"))
        given = [pair for pair in pairs if any(name in memory for name in pair)]
        if len(given) > 1 or any(not all(name in memory for name in pair) for pair in given):
            problems.append(
                "spec.local.memory: set engineMiB and deviceMiB, or engineFraction and "
                "deviceFraction"
            )
    return problems


def load(path: Path) -> Fleet:
    """Read and check the local fleet file at `path`.

    Raises `InputError` naming every problem by field.
    """
    if not path.is_file():
        raise InputError(
            [f"{path} does not exist; write it with narwhal deploy init --target local"]
        )
    document = read_document(path)
    problems = check(document)
    if problems:
        raise InputError(problems)
    local = document["spec"]["local"]
    spec, sha256 = _read_template(local["template"], path.parent)
    if local.get("templateSha256", sha256) != sha256:
        problems.append(
            f"spec.local.templateSha256: the template {local['template']} now has SHA-256 "
            f"{sha256}; check what changed, then set templateSha256 to it"
        )
    direct = starts_directly(spec)
    for name in LAUNCHED_ONLY if direct else DIRECT_ONLY:
        if name in local:
            kind = "starts its engines directly" if direct else "launches its engines"
            problems.append(f"spec.local.{name}: the template {local['template']} {kind}")
    if direct and "profiling" in document["spec"]:
        problems.append(
            "spec.profiling: engines that start directly take nominal profiles from short "
            "requests, so no sweep runs"
        )
    if problems:
        raise InputError(problems)
    return Fleet(path, document, _overridden(spec, document["spec"]), sha256)


def _overridden(spec: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Return the template with the fleet file's profiling fields in place of its own."""
    spec = copy.deepcopy(spec)
    profiling = fields.get("profiling") or {}
    for field, key in (
        ("prefillLens", "prefill_lens"),
        ("decodeInputLens", "decode_input_lens"),
        ("decodeConcurrency", "decode_concurrency"),
        ("warmupRequests", "warmup_requests"),
    ):
        if field in profiling:
            spec.setdefault("profile", {})[key] = profiling[field]
    return spec


def _router_fields(fleet: Fleet, document: dict[str, Any]) -> dict[str, Any]:
    """Return the router fleet file with the fleet file's SLO and router settings applied.

    The fleet file's settings go over the template's. A fleet file without SLO targets keeps
    the template's.
    """
    document = copy.deepcopy(document)
    slo = fleet.spec.get("slo")
    if slo is not None:
        targets = (
            {"ttft_s": float(slo["ttftS"]), "tpot_s": float(slo["tpotS"])}
            if "ttftS" in slo
            else dict(document.get("slo", {}))
        )
        document["slo"] = {
            **targets,
            **(
                {"router_overhead_s": float(slo["routerOverheadS"])}
                if "routerOverheadS" in slo
                else {}
            ),
        }
    router_settings.merge(document, router_settings.sections(fleet.spec))
    with tempfile.TemporaryDirectory(prefix="narwhal-local-check-") as temporary:
        trial = Path(temporary) / "fleet.json"
        trial.write_text(json.dumps(document))
        try:
            load_fleet(trial)
        except ValueError as error:
            raise InputError(
                [f"spec.slo, spec.controller, spec.serving or spec.recovery: {error}"]
            ) from None
    return document


# Writing the fleet file.


def fleet_text(local: dict[str, Any]) -> str:
    """Return a local fleet file with `local` as spec.local, commented with its settable fields."""
    document = {
        "apiVersion": fleet_resource.API_VERSION,
        "kind": fleet_resource.KIND,
        "metadata": {"name": fleet_resource.NAME},
        "spec": {"local": local},
    }
    header = [
        "narwhal deploy init --target local wrote this NarwhalFleet. narwhal deploy plan",
        "and run --target local read it from the run directory. spec.local.template names",
        "the dev template, which pins the model, the runtime, the memory budget and the",
        "ports. Other fields override it: spec.local.engineCount, portBase and model;",
        "accelerator or engineBinary for engines that start directly; gpus, interface, memory and",
        "tokenizerDir for engines the template launches; and spec.slo, spec.controller,",
        "spec.serving, spec.recovery and spec.profiling. Every field:",
        DOCS + "#the-fleet-file",
    ]
    return "".join(f"# {line}\n" for line in header) + yaml.safe_dump(document, sort_keys=False)


def init(
    root: Path,
    *,
    template_name: str | None = None,
    local: dict[str, Any] | None = None,
    get: downloads.Fetch = downloads.fetch,
) -> dict[str, Any]:
    """Write `root/fleet.yaml` for `template_name` with the spec.local fields `local`.

    Then download what the template pins. A fleet file that exists is kept when it is the same, and
    refused, naming the fields that differ, when it is not.
    """
    name = template_name or default_template()
    _, sha256 = _read_template(name, root)
    wanted = {"template": name, "templateSha256": sha256, **(local or {})}
    path = root / FLEET_FILE
    status = "written"
    if path.exists():
        found = read_document(path)
        existing = (found.get("spec") or {}).get("local") or {}
        differ = sorted(
            key for key in set(wanted) | set(existing) if wanted.get(key) != existing.get(key)
        )
        if differ:
            raise ValueError(
                f"{path} already holds a fleet whose spec.local differs in "
                f"{', '.join(differ)}; edit it, or name another --run"
            )
        status = "reused"
    else:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(path, fleet_text(wanted))
    fleet = load(path)
    downloaded = fetch(fleet, root, get)["downloaded"]
    return {
        "status": status,
        "fleet": str(path),
        "run": str(root),
        "template": name,
        "template_sha256": sha256,
        "downloaded": downloaded,
    }


# Preparing the instance.


def fetch(fleet: Fleet, root: Path, get: downloads.Fetch = downloads.fetch) -> dict[str, Any]:
    """Download what the template pins and the fleet file does not give, into `root/assets`.

    Return the sources of the instance as `template.materialize` takes them, and the downloads.
    """
    local = fleet.local
    base = fleet.path.parent
    assets = root / "assets"
    assets.mkdir(mode=0o700, parents=True, exist_ok=True)
    pinned = fleet.template["model"]
    downloaded: list[str] = []
    recorded: dict[str, Any] = {}
    sources: dict[str, Any] = {
        "engine_count": local.get("engineCount"),
        "port_base": local.get("portBase"),
    }
    if fleet.direct:
        if "engineBinary" in local:
            binary = _path(local["engineBinary"], base)
            accelerated = local.get("accelerator", downloads.AUTO) != downloads.NO_ACCELERATOR
        else:
            build, binary, found = downloads.direct_engine(
                fleet.template, local.get("accelerator"), assets, get
            )
            downloaded += found
            accelerated = build != downloads.NO_ACCELERATOR
            recorded["engine_build"] = build
        if "model" in local:
            model = _path(local["model"], base)
        else:
            model, found = downloads.direct_model(fleet.template, assets, get)
            downloaded += found
        sources.update(engine_binary=binary, model_path=model, accelerated=accelerated)
    else:
        if "tokenizerDir" in local:
            tokenizer = _path(local["tokenizerDir"], base)
        else:
            tokenizer, found = downloads.pinned_tree(
                pinned["tokenizer_repository"],
                pinned["tokenizer_revision"],
                dict(pinned.get("tokenizer_sha256", {})),
                assets,
                get,
            )
            downloaded += found
        if "model" in local:
            model = _path(local["model"], base)
        else:
            files = (
                {pinned["filename"]: pinned["sha256"]}
                if "filename" in pinned
                else dict(pinned["files_sha256"])
            )
            directory, found = downloads.pinned_tree(
                pinned["repository"], pinned["revision"], files, assets, get
            )
            downloaded += found
            model = directory / pinned["filename"] if "filename" in pinned else directory
        gpus = local.get("gpus") or []
        memory = local.get("memory") or {}
        sources.update(
            model_dir=tokenizer,
            model_path=model,
            fabric_interface=local.get("interface"),
            gpu_uuid=gpus[0] if len(gpus) == 1 else None,
            gpu_uuids=list(gpus) if len(gpus) > 1 else None,
            engine_memory_mib=memory.get("engineMiB"),
            device_memory_mib=memory.get("deviceMiB"),
            gpu_memory_utilization=(
                float(memory["engineFraction"]) if "engineFraction" in memory else None
            ),
            device_allowance=(
                float(memory["deviceFraction"]) if "deviceFraction" in memory else None
            ),
        )
    return {"sources": sources, "recorded": recorded, "downloaded": downloaded}


def prepared(fleet: Fleet, root: Path) -> bool:
    """Whether the run directory's instance was written from this fleet file's settings."""
    path = root / "instance.json"
    if not path.is_file():
        return False
    return bool(lifecycle.read(path).get(SETTINGS) == fleet.digest())


def _stopped(root: Path) -> None:
    """Refuse to write the instance again while its fleet is up."""
    if not (root / "lifecycle.json").is_file() or not (root / "instance.json").is_file():
        return
    state = lifecycle.status(root)["status"]
    if state != "stopped":
        raise ValueError(
            f"the fleet file's settings differ from the {state} fleet's; stop it with narwhal "
            f"deploy down --target local --run {root}, then run again"
        )


def prepare(fleet: Fleet, root: Path, get: downloads.Fetch = downloads.fetch) -> dict[str, Any]:
    """Bring the instance in `root` to the fleet file's settings.

    It keeps the instance when they match. Otherwise it downloads what is missing and writes the
    instance again, which needs the fleet stopped.
    """
    if prepared(fleet, root):
        return {"instance": "reused", "downloaded": []}
    _stopped(root)
    found = fetch(fleet, root, get)
    with lifecycle.locked(root):
        held = {
            name: (root / name).read_text() for name in INSTANCE_FILES if (root / name).is_file()
        }
        for name in held:
            (root / name).unlink()
        try:
            template.materialize(
                root,
                template=fleet.template,
                recorded={SETTINGS: fleet.digest(), **found["recorded"]},
                **found["sources"],
            )
            router = lifecycle.read(root / "fleet.json")
            overridden = _router_fields(fleet, router)
            if overridden != router:
                lifecycle.write(root / "fleet.json", overridden)
        except BaseException:
            for name in INSTANCE_FILES:
                (root / name).unlink(missing_ok=True)
            for name, text in held.items():
                write_private(root / name, text)
            raise
    return {"instance": "rewritten" if held else "written", "downloaded": found["downloaded"]}


# The stage commands.


def _state(root: Path) -> dict[str, Any] | None:
    """Return the lifecycle record of a fleet that is not stopped, or None."""
    if not (root / "lifecycle.json").is_file():
        return None
    state = lifecycle._read_state(root)
    if lifecycle.status(root)["status"] == "stopped":
        return None
    return state


@dataclass(frozen=True)
class Planned:
    """What `run` would do: the instance's fate, the stages, and anything that stops it."""

    instance: str
    result: RunResult | None
    stages: tuple[str, ...]
    problems: tuple[str, ...]


def plan(fleet: Fleet, root: Path) -> Planned:
    """Decide, read-only, what `run` would do with this fleet file in `root`."""
    if not prepared(fleet, root):
        problems: tuple[str, ...] = ()
        try:
            _stopped(root)
        except ValueError as error:
            problems = (str(error),)
        fate = "rewritten" if (root / "instance.json").is_file() else "written"
        return Planned(fate, None, fleet.graph.order(), problems)
    state = _state(root)
    if state is None:
        return Planned("reused", None, fleet.graph.order(), ())
    config = lifecycle.instance(root)
    spec = lifecycle.read(root / "template.json")
    result = launch.planned(root, Path(state["run"]), config, spec, state)
    return Planned("reused", result, (), ())


def run(
    fleet: Fleet, root: Path, *, alongside: bool = False, get: downloads.Fetch = downloads.fetch
) -> dict[str, Any]:
    """Prepare the instance, then run its stage graph to a verified fleet."""
    found = prepare(fleet, root, get)
    result = lifecycle.up(root, alongside=alongside)
    return {**result, "instance": found["instance"], "downloaded": found["downloaded"]}


def status(root: Path) -> dict[str, Any]:
    """Return the fleet's state, the run record's stages and each live check of the current run."""
    if not (root / "instance.json").is_file():
        return {"status": "stopped", "record": None, "checks": ()}
    found = lifecycle.status(root)
    record = None
    checks: tuple[Any, ...] = ()
    run = Path(found["run"]) if "run" in found else None
    if run is not None and (run / launch.RECORD / run_record.RECORD).is_file():
        config = lifecycle.instance(root)
        spec = lifecycle.read(root / "template.json")
        state = lifecycle._read_state(root)
        record, checks = launch.inspected(root, run, config, spec, state)
    return {**found, "record": record, "checks": checks}


# What `init` writes in a run directory before any run prepares an instance there. A first run
# that failed before it prepared an instance leaves the lock.
LOCK_FILE = "lifecycle.lock"
INIT_PATHS = (FLEET_FILE, "assets", LOCK_FILE)


def _not_local(path: Path, *, strict: bool) -> list[str]:
    """Return why the fleet file at `path` is no local fleet.

    With `strict`, it returns every problem `check` finds. Otherwise it returns only a file that
    names another target.
    """
    try:
        document = read_document(path)
    except InputError as error:
        return list(error.problems)
    spec = document.get("spec")
    if not isinstance(spec, dict):
        return ["it holds no spec"]
    foreign = [
        f"it sets spec.{name}, which the local target does not use"
        for name in spec
        if name in REFUSED
    ]
    if foreign or "local" not in spec:
        return foreign or ["it sets no spec.local"]
    return check(document) if strict else []


def _deletable(root: Path, prepared: bool) -> None:
    """Refuse to delete a directory that is no local run directory, naming what it holds."""
    fleet = root / FLEET_FILE
    if fleet.is_symlink() or (fleet.exists() and not fleet.is_file()):
        raise ValueError(f"{fleet} is not a regular file; {root} was not deleted")
    if fleet.is_file():
        problems = _not_local(fleet, strict=not prepared)
        if problems:
            raise ValueError(
                f"{fleet} is no local fleet ({'; '.join(problems)}), so {root} is not a local "
                f"run directory and was not deleted"
            )
    if prepared:
        return
    assets = root / "assets"
    foreign = sorted(entry.name for entry in root.iterdir() if entry.name not in INIT_PATHS)
    if assets.is_symlink() or (assets.exists() and not assets.is_dir()):
        foreign.append("assets")
    lock = root / LOCK_FILE
    if lock.is_symlink() or (lock.exists() and not lock.is_file()):
        foreign.append(LOCK_FILE)
    if foreign:
        raise ValueError(
            f"{root} holds {', '.join(foreign)}, which narwhal deploy init --target local did "
            f"not write; {root} was not deleted"
        )


def down(root: Path, *, delete: bool = False) -> dict[str, Any]:
    """Stop the fleet's processes, and with `delete` delete the run directory too.

    Deletion removes the downloads and logs. A directory is refused and left as it is when it
    holds a fleet file of another target, or holds no instance and anything that `init` did not
    write.
    """
    if not (root / "instance.json").is_file():
        # A run directory that init wrote and no run prepared holds nothing that runs.
        if delete and (root / FLEET_FILE).exists():
            _deletable(root, prepared=False)
            if (root / "assets").is_dir():
                shutil.rmtree(root / "assets")
            (root / LOCK_FILE).unlink(missing_ok=True)
            (root / FLEET_FILE).unlink()
            root.rmdir()
            return {"status": "removed", "run": str(root), "stopped": []}
        return {"status": "stopped", "run": str(root), "stopped": []}
    if delete:
        _deletable(root, prepared=True)
    found = lifecycle.down(root)
    stopped = (
        list(lifecycle._read_state(root).get("stopped", []))
        if (root / "lifecycle.json").is_file()
        else []
    )
    if delete:
        lifecycle.remove(root)
        return {"status": "removed", "run": str(root), "stopped": stopped}
    return {**found, "stopped": stopped}
