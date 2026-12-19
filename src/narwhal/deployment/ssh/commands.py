"""The narwhal deploy commands for a fleet on SSH hosts."""

from __future__ import annotations

import argparse
import dataclasses
import ipaddress
import json
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ... import command_results as results
from ...observability.stack.start.services import configured_services, is_address
from .. import model_fetch, remote
from ..capacity import cache_groups, fabric, feasibility
from ..capacity.estimate import (
    QUANTIZATION_FILE,
    UNDERIVED,
    Estimated,
    config_path,
    estimate,
    estimate_field,
    quantization_beside,
    with_quantization,
    workstation_config,
)
from ..capacity.estimate import priced as price_env
from ..launch_engine.backend import engine_backend
from ..launch_engine.plan import launch_dtype, unloadable_dtype
from ..pipeline import deployment_status, progress, run_record, supervision
from ..pipeline.command_rows import (
    HEALTHY,
    RUNS,
    access_logs,
    decision_rows,
    default_run,
    degraded,
    invalid,
    live_rows,
    reuse_row,
    slo_row,
    stage_rows,
    stopped_stages,
)
from ..pipeline.command_rows import until as until_stage
from ..pipeline.commands import RemoteError, RemoteTimeout
from ..pipeline.deploy_graph import DEPLOY_GRAPH, TRIAL_STAGE
from ..pipeline.run_record import RunLocked
from ..pipeline.runner.contract import RunCancelled, StageFailed, check_source, stage_result
from ..pipeline.runner.run import stale_notice
from ..provision import discovery
from ..spec import deploy_init, fleet_env, fleet_spec, topology
from ..spec import inputs as deploy_inputs
from ..spec.hosts import SSH, Host, SignalStop, load_hosts
from ..spec.role_env import ATTESTATION_KEY_ENV
from . import inputs as ssh_inputs
from . import listen_ports
from . import trial as capacity
from .target import deployment as stage_run
from .target import routers

TARGETS: dict[str, Any] = {"ssh": stage_run}


FIRST_RUN = (
    "hosts",
    "known_hosts",
    "jump",
    "model",
    "engine_key",
    "backend",
    "transport",
    "name",
    "router_pair",
    "model_token_env",
    "gpus_per_engine",
    "interface",
)


def init_command(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Write the fleet file of an SSH fleet and print the next steps."""
    local = [
        option
        for option in ("run", "template", "engine_count", "port_base", "accelerator")
        if getattr(args, option) is not None
    ]
    if local:
        invalid(
            args.action,
            [f"--{option.replace('_', '-')} applies to --target local only" for option in local],
        )
        return 2
    console = progress.terminal(results.json_mode())
    written = _write_fleet(args, args.out or Path(deploy_init.FLEET_FILE), console)
    if written is None:
        return 2
    results.set_data(written.data())
    print("Then:")
    for step in written.next_steps:
        print(f"  {step}")
    return 0


def _write_fleet(
    args: argparse.Namespace, out: Path, console: Any = None
) -> deploy_init.Written | None:
    refused = []
    if not args.hosts:
        refused.append("--hosts: name each engine host's SSH destination")
    if not args.known_hosts:
        refused.append("--known-hosts: name the known-hosts file that holds each host's key")
    if not args.model:
        refused.append(
            "--model: name the checkpoint directory every engine host holds, or the hf:// or "
            "s3:// source to fetch"
        )
    if args.skip_signature_check and args.release_manifest is None:
        refused.append(_NEEDS_FILE)
    if refused:
        invalid(args.action, refused)
        return None
    if args.skip_signature_check:
        print(f"Note: {unsigned_note(args)}")
    with progress.working(console, "Reading the hosts") as step:
        written = deploy_init.ssh_init(
            out,
            args.hosts,
            args.model,
            known_hosts=args.known_hosts,
            jump=args.jump,
            engine_key=args.engine_key,
            backend=args.backend or "",
            transport=args.transport,
            release=args.release,
            release_file=args.release_manifest,
            model_token_env=args.model_token_env,
            name=args.name,
            router_pair=args.router_pair,
            gpus_per_engine=args.gpus_per_engine,
            interface=args.interface,
            signed=not args.skip_signature_check,
            step=step,
        )
    results.add_artifact("fleet", written.out)
    results.add_artifact("secrets", written.secrets)
    if console is not None:
        notes = [note for note in written.notes if note not in written.covered]
        progress.print_written(console, str(written.out), written.facts, notes, written.warnings)
        return written
    for note in written.notes:
        print(note)
    print(f"Wrote {written.out}:")
    for value in written.values:
        print(f"  {value.name}: {json.dumps(value.value)}, from {value.source}")
    print(f"Wrote the secrets {', '.join(written.secret_names)} to {written.secrets}, at mode 0600")
    for warning in written.warnings:
        print(f"narwhal: deploy {args.action}: warning: {warning}", file=sys.stderr)
    return written


def first_run(args: argparse.Namespace) -> int | None:
    """Write the fleet file for a run that names the options of a first deployment."""
    given = [option for option in FIRST_RUN if getattr(args, option, None)]
    if not given:
        return None
    names = ", ".join("--" + option.replace("_", "-") for option in given)
    if args.target != "ssh":
        invalid(
            args.action,
            [f"{names}: these write the fleet file of SSH hosts; use them with --target ssh"],
        )
        return 2
    out = args.fleet or Path(deploy_init.FLEET_FILE)
    if out.exists():
        invalid(
            args.action,
            [
                f"{names}: {out} exists, and run deploys it as written; leave these options "
                "out, or move the file aside to write a new one"
            ],
        )
        return 2
    written = _write_fleet(args, out, progress.terminal(results.json_mode()))
    if written is None:
        return 2
    args.fleet = out
    args.fleet_written = written.data()
    return None


def fleet_hosts(args: argparse.Namespace, env: dict[str, str]) -> list[Host]:
    """Hosts of the fleet inventory."""
    return load_hosts(args.hosts or Path(env["NARWHAL_HOSTS"]), env)


def _role_host(hosts: list[Host], role: str) -> Host:
    host = next((h for h in hosts if role in h.roles), None)
    if host is None:
        raise ValueError(f"Select a role from the inventory, not {role}")
    return host


def _ssh(env: dict[str, str], logs: Path) -> SSH:
    ssh = SSH(env, logs)
    print(f"Private command logs: {logs}", flush=True)
    return ssh


def discover_command(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Discover the engine hosts and write the private fleet configuration."""
    fleet = Path(env["NARWHAL_FLEET"])
    results.add_artifact("deployment_env", fleet.with_name("deployment.env"))
    derived = discovery.discover(env, args.out)
    results.set_data({"out": str(args.out), "deployment_env": str(derived)})
    print(
        f"Generated private configuration in {fleet.parent}; the subcommands read {derived} from "
        "there"
    )
    return 0


def cache_groups_command(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Group the engines by cache layout and transfer record and print each group."""
    evidence: dict[str, dict[str, Path]] = {}
    for option, pairs in (
        ("--cache-layout", args.cache_layout),
        ("--transfer-record", args.transfer_record),
    ):
        roles = [role for role, _ in pairs]
        if len(set(roles)) != len(roles):
            raise ValueError(f"Give one {option} for each role")
        evidence[option] = dict(pairs)
    deployment = stage_run.Deployment(args.run.resolve(), env)
    launch_config = Path(
        deployment.stage_env(deployment.recorded("discover"))["NARWHAL_LAUNCH_CONFIG"]
    )
    results.add_artifact("cache_groups", args.out / cache_groups.EVIDENCE)
    document = cache_groups.derive(
        launch_config,
        evidence["--cache-layout"],
        evidence["--transfer-record"],
        stage_run.recorded_roles(args.run.resolve()),
        args.out,
    )
    groups = [
        {key: group[key] for key in ("id", "representative", "roles")}
        for group in document["groups"]
    ]
    results.set_data({"out": str(args.out), "groups": groups})
    for group in groups:
        members = ",".join(group["roles"])
        print(f"{group['id']}: representative={group['representative']}; roles={members}")
    return 0


def access_command(hosts: list[Host], env: dict[str, str]) -> int:
    """Log in to every host and report its roles."""
    logs = access_logs()
    ssh = _ssh(env, logs)
    for host in hosts:
        ssh.run(host, "access", "management access", "hostname")
        print(f"{host.id}: {', '.join(host.roles)}; host key matched, SSH login verified")
    results.set_data(
        {"logs": str(logs), "hosts": [{"id": h.id, "roles": list(h.roles)} for h in hosts]}
    )
    return 0


def recorded(args: argparse.Namespace, env: dict[str, str]) -> tuple[Any, list[Host]]:
    """Deployment of a run directory and the hosts recorded by its discovery."""
    deployment = stage_run.Deployment(args.run.resolve(), env)
    stage_env, _, _ = deployment.recorded_package()
    return deployment, load_hosts(Path(stage_env["NARWHAL_HOSTS"]), stage_env)


def transfer_measure_command(
    args: argparse.Namespace, hosts: list[Host], env: dict[str, str]
) -> int:
    """Measure the KV handoffs between the engines of a recorded run."""
    deployment, hosts = recorded(args, env)
    stage_env, remote_dir, roles = deployment.recorded_package()
    location = {"remote_dir": remote_dir}
    engines, peers, prompt_tokens = fabric.measure_handoffs(hosts, location, roles, stage_env)
    args.out.mkdir(mode=0o700, parents=True)
    results.add_artifact("transfer-measure", args.out / "transfer-measure.json")
    shell = remote.ImageShell(_ssh(stage_env, args.out / "logs"), deployment.live_container)
    summary = fabric.measure(engines, peers, prompt_tokens, remote_dir, shell, args.out)
    results.set_data({"out": str(args.out), **summary})
    print(f"Measured the handoffs of {len(peers)} engines; records in {args.out}")
    return 0


def fabric_command(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    """Qualify the fabric between the engine hosts of a recorded run."""
    deployment, hosts = recorded(args, env)
    stage_env, remote_dir, roles = deployment.recorded_package()
    if args.retained is not None and not (args.retained / "fabric.json").is_file():
        raise ValueError(f"--retained {args.retained} holds no fabric.json; name an earlier --out")
    plan = fabric.load(hosts, {"remote_dir": remote_dir}, roles, stage_env, args.groups)
    args.out.mkdir(mode=0o700, parents=True)
    results.add_artifact("fabric", args.out / "fabric.json")
    shell = remote.ImageShell(
        _ssh(stage_env, args.out / "logs"),
        lambda host: deployment.live_container(host, rdma=True),
    )
    try:
        summary = fabric.qualify(plan, shell, args.out, args.retained)
    except fabric.BelowBudget as exc:
        results.set_data({"out": str(args.out)})
        results.set_status("failed_gate")
        results.record_error("gate_failed", str(exc), stage=exc.stage, context=exc.context)
        if not results.json_mode():
            print(f"narwhal: deploy fabric: {exc}", file=sys.stderr)
        return 1
    results.set_data({"out": str(args.out), **summary})
    print(f"Qualified {len(summary['edges'])} directed samples; evidence in {args.out}")
    return 0


def shell_command(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    """Open a shell on the host of a role, inside the host image when a run is given."""
    if args.run:
        deployment, hosts = recorded(args, env)
        host = _role_host(hosts, args.role)
        script = remote.shell_script(deployment.live_container(host), args.role)
        _ssh(env, args.run / "logs").shell(host, script)
    else:
        host = _role_host(hosts, args.role)
        _ssh(env, access_logs()).shell(host, "exec bash -l")
    return 0


def tunnel_command(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    """Forward local ports to an address on the host of a role until interrupted."""
    host = _role_host(hosts, args.role)
    if len({local for local, _ in args.forward}) != len(args.forward):
        raise ValueError("Select a distinct local port for each forward")
    address = str(args.remote_address)
    if args.remote_address.version == 6:
        address = f"[{address}]"
    forwards = [f"127.0.0.1:{local}:{address}:{remote}" for local, remote in args.forward]
    ssh = _ssh(env, access_logs())
    print(
        "Keep this terminal open; Ctrl-C closes its forwards. SSH errors appear here.", flush=True
    )
    try:
        ssh.tunnel(host, forwards)
    except SignalStop as stop:
        return 128 + stop.signum
    except KeyboardInterrupt:
        return 130
    return 0


def check_trial(args: argparse.Namespace) -> None:
    """Reject trial and concurrency options that the target does not support."""
    if args.trial is not None and args.target != "ssh":
        raise ValueError("--trial runs the capacity trial on SSH hosts only")
    if args.until == TRIAL_STAGE and args.trial is None:
        raise ValueError("--until trial needs --trial with the trial file")
    if args.concurrency is not None and args.target != "ssh":
        raise ValueError(
            "--concurrency applies on SSH hosts only; the other targets run one stage "
            "instance at a time"
        )


_NEEDS_FILE = (
    "--skip-signature-check needs --release-manifest FILE: only a manifest built locally has no "
    "release signature, and the GitHub release's manifest has one"
)


def check_signature(args: argparse.Namespace) -> None:
    """Reject --skip-signature-check without a local release manifest on SSH hosts."""
    if not args.skip_signature_check:
        return
    if args.target != "ssh":
        raise ValueError(
            "--skip-signature-check applies on SSH hosts only: plan and run check no release "
            "manifest signature on the other targets"
        )
    if args.release_manifest is None:
        raise ValueError(_NEEDS_FILE)


def _until(args: argparse.Namespace) -> str:
    return until_stage(args, str(TARGETS[args.target].LAST_STAGE))


def _deployment(args: argparse.Namespace, env: dict[str, str], *, dry: bool = False) -> Any:
    directory = args.run.resolve()
    if args.target == "ssh":
        trial = getattr(args, "trial_snapshot", None)
        release = getattr(args, "release_loaded", None)
        concurrency = getattr(args, "concurrency", None) or stage_run.CONCURRENCY
        return stage_run.Deployment(
            directory, env, dry=dry, trial=trial, release=release, concurrency=concurrency
        )
    return TARGETS[args.target].Deployment(directory, env, dry=dry)


def _inputs(args: argparse.Namespace, env: dict[str, str]) -> dict[str, Any] | None:
    try:
        if args.target == "ssh":
            try:
                args.trial_snapshot = capacity.snapshot(args.trial) if args.trial else None
            except ValueError as error:
                raise deploy_inputs.InputError([str(error)]) from None
            inputs: dict[str, Any] = stage_run.inputs(env, args.trial_snapshot)
        else:
            inputs = TARGETS[args.target].inputs(env)
        return inputs
    except deploy_inputs.InputError as error:
        terms = fleet_spec.terms if args.target == "ssh" else fleet_env.fleet_terms
        invalid(args.action, [terms(problem) for problem in error.problems])
        return None


def _fetched_config(env: Mapping[str, str]) -> tuple[dict[str, Any] | None, str]:
    try:
        found = model_fetch.source(env)
    except ValueError:
        return None, ""
    if found is None:
        return None, ""
    engines = feasibility.engines(env)
    expected = discovery.value(env, engines[0] if engines else 1, "MODEL_TREE_SHA256")
    cache = Path(env.get(model_fetch.CACHE_ENV) or model_fetch.DEFAULT_CACHE).resolve()
    pinned = expected if re.fullmatch(r"[0-9a-f]{64}", expected) else None
    tree = model_fetch.cached(found, cache, pinned)
    if tree is None:
        return None, ""
    path = tree / "config.json"
    try:
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, ""
    if not isinstance(config, dict):
        return None, ""
    return with_quantization(config, quantization_beside(path)), str(path)


def _host_config_path(env: Mapping[str, str], hosts: Sequence[Host]) -> tuple[Host | None, str]:
    directory = discovery.value(env, 1, "MODEL_DIR")
    host = next((h for h in hosts if any(r.startswith("engine-") for r in h.roles)), None)
    if not directory or host is None:
        return None, ""
    return host, f"{directory.rstrip('/')}/config.json"


def _host_config(env: Mapping[str, str], hosts: Sequence[Host]) -> tuple[dict | None, str]:
    host, path = _host_config_path(env, hosts)
    if host is None:
        return None, "no first-token budget estimate: the fleet names no engine host's model"
    quantization = shlex.quote(path.removesuffix("config.json") + QUANTIZATION_FILE)
    # JSON text can't hold a raw NUL byte, so one marks the end of config.json.
    script = (
        f"cat -- {shlex.quote(path)} && printf '\\0' && "
        f"{{ cat -- {quantization} 2>/dev/null || true; }}"
    )
    try:
        ssh = SSH(env, access_logs())
        text = ssh.run(host, "access", "read the model's config.json", script)
        own, _, beside = text.partition("\0")
        config = json.loads(own)
    except (RemoteError, ValueError):
        return None, (
            f"no first-token budget estimate: {host.id} holds no {path} yet, which the model "
            "stage stages; give --model with a copy of config.json to estimate now"
        )
    if not isinstance(config, dict):
        return None, f"no first-token budget estimate: {path} on {host.id} holds no model"
    return with_quantization(config, beside), ""


def _dtype_refusal(env: Mapping[str, str], config: Mapping[str, Any] | None) -> str:
    found = None if config is None else unloadable_dtype(config)
    if found is None:
        return ""
    for number in feasibility.engines(env) or [0]:
        try:
            launch_dtype(found, partial(discovery.value, env, number))
        except ValueError as error:
            return (
                f"discover would refuse the model's dtype {found}, which the engines do not "
                f"load: {error}"
            )
    return ""


def _kv_cache_refusal(env: Mapping[str, str]) -> str:
    backend = engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
    try:
        engine = backend.engine_launcher()
        discovery.check_fleet_settings(env, engine)
    except ValueError as error:
        return f"discover would refuse the fleet: {fleet_spec.terms(str(error))}"
    found = feasibility.kv_cache_dtype(env)
    if found not in engine.kv_cache_dtypes:
        return (
            f"discover would refuse the KV cache dtype {found!r}, which {backend.label} engines do "
            "not launch: set the spec.engines.launch entry NARWHAL_KV_CACHE_DTYPE to one of "
            f"{', '.join(engine.kv_cache_dtypes)}"
        )
    return ""


@dataclasses.dataclass
class _Inspected:
    """Topology derived from the engine hosts, or the reasons that plan could not derive it."""

    derived: topology.Derived | None = None
    unchecked: str = ""
    hosts: dict[str, str] = dataclasses.field(default_factory=dict)
    fleet: str = ""

    @property
    def why(self) -> str:
        """Reason that the topology was not derived."""
        return self.unchecked or self.fleet or "; ".join(self.hosts.values())


def _inspect(args: argparse.Namespace, env: Mapping[str, str], ssh: SSH) -> _Inspected:
    manifest = getattr(args, "release_loaded", None)
    try:
        if manifest is None:
            raise stage_run.Uninspected(
                "plan read no release manifest, whose host image inspects the hosts"
            )
        return _Inspected(stage_run.planned_topology(env, ssh, manifest))
    except stage_run.Uninspected as error:
        return _Inspected(unchecked=str(error))
    except RemoteError as error:
        host = str(error.context["host"])
        detail = str(error).removeprefix(f"{host}: ")
        return _Inspected(
            hosts={
                host: "plan could not inspect this host in the release's host image, as "
                f"discover does: {detail}; when Docker cannot pass the host's GPUs to a "
                "container, install or configure the NVIDIA Container Toolkit"
            }
        )
    except ValueError as error:
        return _Inspected(fleet=f"discover would refuse this fleet: {error}")


def _derived_env(
    env: Mapping[str, str], inspected: _Inspected | None, read: topology.Derived | None = None
) -> tuple[dict[str, str], str]:
    """Environment that prices the estimate and the basis of that choice."""
    if inspected is not None and read is not None and read.engines:
        priced = topology.overlay(env, read.values)
        return priced, f"{inspected.why}, so " + price_env(priced, "that nvidia-smi gives")
    if inspected is None or inspected.derived is None:
        why = inspected.why if inspected else "an engine host's Docker daemon gave no answer"
        priced = dict(env)
        if read is not None:
            # Without the engines' GPUs, the read still prices an unset transport between hosts.
            priced = topology.overlay(env, read.values)
            why += ", and nvidia-smi gave no GPUs for the engines"
        return priced, (
            f"the estimate prices the fleet's own variables, not the topology discover derives: "
            f"{why}; {UNDERIVED}"
        )
    priced = topology.overlay(env, inspected.derived.values)
    return priced, price_env(priced, "discover derives from the engine hosts")


def _tcp_engines(env: Mapping[str, str], hosts: Sequence[Host]) -> list[str]:
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]
    found = []
    for host in engine_hosts:
        for role in host.roles:
            if not role.startswith("engine-"):
                continue
            transport = discovery.value(env, int(role.split("-")[1]), "TRANSFER_TRANSPORT")
            if transport == topology.TCP or (not transport and len(engine_hosts) == 1):
                found.append(role)
    return found


@dataclasses.dataclass
class _Checked:
    """Host problems, budget estimate and refusals found before a plan or a run."""

    problems: dict[str, list[str]]
    estimated: Estimated
    refused: list[str] = dataclasses.field(default_factory=list)
    unchecked: str = ""


def _host_checks(
    args: argparse.Namespace,
    env: dict[str, str],
    model: str | None,
    action: str,
    inputs: Mapping[str, Any],
) -> _Checked:
    """Check the Docker daemon, ports and clock of each host and estimate the first-token budget."""
    missing = "no first-token budget estimate: give --model with the model's config.json"
    estimated: Estimated | None = None
    derives = args.target == "ssh" and not feasibility.named(env)
    config: dict[str, Any] | None
    if model is not None:
        config, source = workstation_config(model), str(config_path(model))
    else:
        config, source = _fetched_config(env)
    # On SSH hosts, the estimate waits for the inspection, which names the GPU product.
    if config is not None and args.target != "ssh":
        estimated = estimate(
            args, env, config, missing, estimate_field, action=action, source=source, inputs=inputs
        )
        if estimated.code is not None:
            return _Checked({}, estimated)
    problems: dict[str, list[str]] = {}
    refused: list[str] = []
    unchecked = ""
    priced, basis, gpu, nvlink = dict(env), "", "", False
    read: topology.Derived | None = None
    if args.target == "ssh":
        ssh = SSH(env, access_logs())
        hosts = discovery.derive_hosts(env)
        ports = listen_ports.wanted(env, hosts)
        own = listen_ports.recorded_in(args.run.resolve())
        run_id, monitored = listen_ports.run_in(args.run.resolve())
        release = getattr(args, "release_loaded", None)
        pulled = stage_run.pulled_engine_images(env, hosts, release)
        for name, problem in stage_run.refused_images(env, hosts, release).items():
            problems[name] = [fleet_spec.terms(problem)]
        usable = reached = True
        local: dict[str, frozenset[int]] = {}
        offsets: dict[str, tuple[float, float] | None] = {}
        for host in hosts:
            asks = listen_ports.asked(env, host, ports[host.id], pulled[host.id], run_id, monitored)
            try:
                checked = listen_ports.inspect_host(
                    ssh, host, ports[host.id], own.get(host.id, {}), asks
                )
            except (RemoteError, RemoteTimeout) as error:
                problems.setdefault(host.id, []).append(str(error).removeprefix(f"{host.id}: "))
                local[host.id], offsets[host.id] = frozenset(), None
                reached = usable = False
                continue
            local[host.id] = checked.local
            offsets[host.id] = checked.offset
            problems.setdefault(host.id, []).extend(
                fleet_spec.terms(problem) for problem in checked.problems
            )
            if not problems[host.id]:
                del problems[host.id]
            if not checked.docker and any(role.startswith("engine-") for role in host.roles):
                usable = False
        if config is None and reached:
            config, missing = _host_config(env, hosts)
            first, path = _host_config_path(env, hosts)
            source = f"{path} on {first.id}" if first is not None else source
        inspected = _inspect(args, env, ssh) if usable else None
        if inspected is not None:
            for name, problem in inspected.hosts.items():
                problems.setdefault(name, []).append(problem)
            if inspected.fleet:
                refused.append(fleet_spec.terms(inspected.fleet))
        if stage_run.paired(env):
            for name, problem in listen_ports.clock_problems(hosts, offsets).items():
                problems.setdefault(name, []).append(problem)
        derived = inspected.derived if inspected is not None else None
        values = topology.overlay(env, derived.values) if derived is not None else env
        gpu = derived.gpu_product if derived is not None else ""
        nvlink = derived is not None and derived.nvlink
        compared = config is not None and bool(env.get("NARWHAL_TTFT_S"))
        if compared and inspected is not None and inspected.unchecked:
            # Plan cannot inspect the hosts before they hold the release's host image, as until
            # the images stage of a release upgrade pulls it. nvidia-smi on the engine hosts then
            # gives the GPU product, NVLink and each engine's GPUs.
            read = stage_run.nvidia_smi_topology(env, ssh, hosts)
            gpu, nvlink = read.gpu_product, read.nvlink
        tcp = _tcp_engines(values, hosts)
        for host in hosts:
            found = listen_ports.ucx_problems(values, host, ports[host.id], local[host.id], tcp)
            if found:
                problems.setdefault(host.id, []).extend(map(fleet_spec.terms, found))
        if derives and config is not None:
            priced, basis = _derived_env(env, inspected, read)
        elif inspected is not None and inspected.unchecked:
            unchecked = (
                "plan did not check that Docker passes each engine host's GPUs to a "
                f"container, or the layout discover derives: {inspected.unchecked}"
            )
    if refusal := _dtype_refusal(env, config):
        refused.append(refusal)
    if refusal := _kv_cache_refusal(env):
        refused.append(refusal)
    if estimated is None:
        estimated = estimate(
            args,
            priced,
            config,
            missing,
            estimate_field,
            basis,
            action,
            source,
            inputs,
            gpu=gpu,
            nvlink=nvlink,
        )
    return _Checked(problems, estimated, refused, unchecked)


def _host_problems(
    problems: Mapping[str, Sequence[str]], action: str, refused: Sequence[str] = ()
) -> int:
    for name, found in problems.items():
        for problem in found:
            message = f"{name}: {problem}"
            results.record_error("gate_failed", message, stage=action)
            print(f"narwhal: deploy {action}: {message}", file=sys.stderr)
    for message in refused:
        results.record_error("gate_failed", message, stage=action)
        print(f"narwhal: deploy {action}: {message}", file=sys.stderr)
    results.set_status("failed_gate")
    return 1


def _plan(args: argparse.Namespace, env: dict[str, str]) -> int:
    check_trial(args)
    inputs = _inputs(args, env)
    if inputs is None:
        return 2
    _check_reuse_from(args)
    checked = _host_checks(args, env, args.model, "plan", inputs)
    problems, estimated = checked.problems, checked.estimated
    refused, unchecked = checked.refused, checked.unchecked
    if estimated.code is not None:
        return estimated.code
    directory = args.run.resolve()
    deployment = _deployment(args, env, dry=True)
    result = deployment.runner().plan(
        inputs,
        until=_until(args),
        reuse_from=_reuse_from(args, env),
    )
    rows = decision_rows(result.decisions, _console(args))
    notes = [*estimated.notes, *_topology_notes(args, env), *result.notes]
    if unchecked:
        notes.append(unchecked)
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "stages": rows,
            "hosts": problems,
            "notes": notes,
            "estimate": estimated.data,
        }
    )
    if problems or refused:
        return _host_problems(problems, "plan", refused)
    return 0


def unsigned_note(args: argparse.Namespace) -> str:
    """Note that the release manifest deploys without a check of its signature."""
    return (
        f"--skip-signature-check: the release manifest {args.release_manifest} deploys without "
        "a check of its signature, as a manifest built locally"
    )


def _topology_notes(args: argparse.Namespace, env: dict[str, str]) -> list[str]:
    if args.target == "ssh":
        exposed = [] if getattr(args, "fleet_written", None) else _exposure(env)
        directory = args.run.resolve()
        left = stage_run.stranded(directory, env)
        if directory.parent == RUNS.resolve():
            left += stage_run.earlier_runs(directory, env)
        return [ssh_inputs.survival(env), *exposed, *_derived_key(env), *left]
    return []


def _exposure(env: Mapping[str, str]) -> list[str]:
    """Note for a router URL on a public address."""
    try:
        address = ipaddress.ip_address(urlsplit(env.get("NARWHAL_ROUTER_URL", "")).hostname or "")
    except ValueError:
        return []
    if not address.is_global:
        return []
    return [
        f"spec.ssh.router.url serves on {address}, a public address: unless a firewall closes "
        "it, anyone on the internet reaches the router, and the engines and sidecars that "
        "discover places on the same interface. Set it to an address of another interface to "
        "serve there"
    ]


def _derived_key(env: Mapping[str, str]) -> list[str]:
    """Note for a fleet whose attestation key derives from the control token."""
    if env.get(ATTESTATION_KEY_ENV):
        return []
    return [
        "the secrets file has no attestationKey, so the attestation key derives from "
        "routerToken and every host that holds the control token can sign an attestation. Add "
        "attestationKey, 64 hex digits from python -c 'import secrets; "
        "print(secrets.token_hex(32))', and run the deployment again"
    ]


def _reuse_from(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> Path | None:
    if args.reuse_from:
        return Path(args.reuse_from)
    return None if env is None else stage_run.newest_earlier_run(args.run.resolve(), env)


def _check_reuse_from(args: argparse.Namespace) -> None:
    if (source := _reuse_from(args)) is not None:
        check_source(source, args.run)


def _trial_result(directory: Path) -> dict[str, Any] | None:
    entry = run_record.read(directory)["stages"].get(TRIAL_STAGE)
    path = directory / entry["directory"] / "trial-result.json" if entry else None
    if path is None or not path.is_file():
        return None
    result: dict[str, Any] = json.loads(path.read_text())
    return result


def _publish(deployment: Any) -> None:
    publish = getattr(deployment, "publish_status", None)
    for warning in publish() if publish else ():
        print(f"narwhal: deploy run: warning: {warning}", file=sys.stderr)


def _console(args: argparse.Namespace) -> Any:
    return progress.terminal(results.json_mode()) if args.target == "ssh" else None


_RESUMED = (
    "release",
    "release_manifest",
    "skip_signature_check",
    "until",
    "trial",
    "concurrency",
    "reuse_from",
)


def _invocation(action: str, args: argparse.Namespace) -> str:
    """Command line that repeats this command."""
    if getattr(args, "fleet_written", None):
        kept = [
            f" --{name.replace('_', '-')}"
            + ("" if value is True else f" {shlex.quote(str(value))}")
            for name in _RESUMED
            if (value := getattr(args, name, None)) is not None and value is not False
        ]
        return f"narwhal deploy {action}{_scope(args)}" + "".join(kept)
    if sys.argv[1:2] == ["deploy"]:
        return shlex.join(["narwhal", *sys.argv[1:]])
    return f"narwhal deploy {action}"


def _scope(args: argparse.Namespace) -> str:
    scope = ""
    if args.fleet is not None and Path(args.fleet) != Path(deploy_init.FLEET_FILE):
        scope += " --fleet " + shlex.quote(str(args.fleet))
    try:
        default = default_run(args).resolve()
    except ValueError:
        default = None
    if args.run.resolve() != default:
        scope += " --run " + shlex.quote(str(args.run))
    return scope


_READY = re.compile(r"monitoring: (\w+) ready at (\S+)")


def monitoring_tunnels(scope: str, env: Mapping[str, str]) -> list[str]:
    """Tunnel commands for Prometheus and Grafana."""
    defaults = deploy_inputs.MONITORING_DEFAULTS
    listeners = {name: env.get(name) or default for name, default in defaults.items()}
    services: dict[str, list[tuple[str, str]]] = {}
    for local, service in zip((19090, 13000), configured_services(listeners), strict=True):
        address = str(urlsplit(service.listener.url).hostname)
        address = "127.0.0.1" if address == "localhost" else address
        if not is_address(address):
            continue
        forward = f" --forward {local}:{service.listener.port}"
        services.setdefault(address, []).append((forward, service.label))
    return [
        f"narwhal deploy tunnel{scope}"
        + ("" if address == "127.0.0.1" else f" --remote-address {address}")
        + "".join(forward for forward, _ in found)
        + f"  # {' and '.join(label for _, label in found)}"
        for address, found in services.items()
    ]


def _served(
    args: argparse.Namespace,
    env: Mapping[str, str],
    view: progress.View,
    directory: Path,
    ran: Sequence[str],
    held: int,
) -> None:
    name = env.get("NARWHAL_FLEET_NAME") or "The fleet"
    until = _until(args)
    last = until in (stage_run.LAST_STAGE, TRIAL_STAGE)
    balancer = env.get("NARWHAL_LOAD_BALANCER_TLS_URL") or env.get("NARWHAL_LOAD_BALANCER_URL", "")
    facts = [
        ("Load balancer" if balancer else "Router", balancer or env.get("NARWHAL_ROUTER_URL", ""))
    ]
    facts += [(found[1][:1].upper() + found[1][1:], found[2]) for found in view.take(_READY)]
    targets = deployment_status.slo(run_record.read(directory), directory)
    if targets is not None:
        facts.append(
            ("SLO", f"ttft {targets['ttft_s']}s, tpot {targets['tpot_s']}s, {targets['origin']}")
        )
    took = progress.clock(view.now() - view.began)
    facts.append(("Ran", f"{progress.counted(len(ran), 'stage instance')} in {took}; {held} held"))
    facts.append(("Run", str(directory)))
    scope = _scope(args)
    commands = [
        f"narwhal deploy status{scope}  # what the run started, checked on the hosts",
        f"narwhal fleet status{scope}  # the engines and their roles, from the router",
    ]
    if last:
        served = urlsplit(balancer or env.get("NARWHAL_ROUTER_URL", ""))
        role = " --role load-balancer" if balancer else ""
        if served.hostname and served.port:
            commands.append(
                f"narwhal deploy tunnel{scope}{role} --remote-address {served.hostname} "
                f"--forward 18000:{served.port}  # requests, at http://127.0.0.1:18000"
            )
        commands += monitoring_tunnels(scope, env)
    title = f"{name} is serving" if last else f"{name} reached {until}"
    view.succeeded(title, [fact for fact in facts if fact[1]], commands)


def _heading(args: argparse.Namespace, env: Mapping[str, str]) -> progress.Heading:
    hosts = discovery.derive_hosts(dict(env))
    engines = sum(role.startswith("engine-") for host in hosts for role in host.roles)
    chips = [progress.counted(engines, "engine")]
    if len(hosts) > 1:
        chips.append(progress.counted(len(hosts), "host"))
    if transport := env.get("NARWHAL_TRANSFER_TRANSPORT"):
        chips.append(transport)
    model = env.get("NARWHAL_ENGINE_MODEL_NAME", "")
    context = env.get("NARWHAL_CONTEXT_LENGTH", "")
    release = getattr(getattr(args, "release_loaded", None), "version", "")
    return progress.Heading(
        fleet=env.get("NARWHAL_FLEET_NAME", ""),
        release=f"release {release}" if release else "",
        hosts=", ".join(host.id for host in hosts),
        chips=chips,
        lines=[
            " · ".join(part for part in (model, f"context {context}" if context else "") if part)
        ],
        address=env.get("NARWHAL_LOAD_BALANCER_TLS_URL")
        or env.get("NARWHAL_LOAD_BALANCER_URL")
        or env.get("NARWHAL_ROUTER_URL", ""),
    )


def _run(args: argparse.Namespace, env: dict[str, str]) -> int:
    check_trial(args)
    inputs = _inputs(args, env)
    if inputs is None:
        return 2
    _check_reuse_from(args)
    wrote = getattr(args, "fleet_written", None)
    first = {"fleet_written": wrote} if wrote else {}
    directory = args.run.resolve()
    passed: list[str] = []
    notes: list[str] = []
    if args.target == "ssh":
        shown = _console(args)
        with progress.working(shown, "Checking each host's Docker daemon and ports"):
            checked = _host_checks(args, env, None, "run", inputs)
        stops = bool(checked.estimated.code is not None or checked.problems or checked.refused)
        results.set_data({"estimate": checked.estimated.data})
        if checked.estimated.code is not None:
            results.set_data({"run": str(directory), "hosts": checked.problems, **first})
            return checked.estimated.code
        notes = [*checked.estimated.notes, *filter(None, [checked.unchecked])]
        if shown is not None and not stops:
            passed = [progress.checked([host.id for host in discovery.derive_hosts(env)])]
        if stops:
            for note in notes:
                print(f"Note: {note}")
            results.set_data(
                {"run": str(directory), "hosts": checked.problems, "notes": notes, **first}
            )
            return _host_problems(checked.problems, "run", checked.refused)
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    results.add_artifact("run_record", directory / "run.json")
    deployment = _deployment(args, env)
    view = None
    if (console := _console(args)) is not None:
        name = env.get("NARWHAL_FLEET_NAME", "")
        heading = _heading(args, env)
        view = progress.View(
            console,
            title=f"narwhal deploy run{'  ' + name if name else ''}",
            concurrency=deployment.concurrency,
            hidden=(routers.GONE,),
            heading=dataclasses.replace(heading, lines=[*heading.lines, *passed]),
        )
        deployment.reporter = view
        deployment.announce = view.note
    runner = deployment.runner()
    notes += _topology_notes(args, env)
    if view is not None:
        view.notes = notes
    else:
        for note in notes:
            print(f"Note: {note}")
    results.set_data({"notes": notes})

    def stale(found: Mapping[str, Any] | None) -> dict[str, Any]:
        if found is None:
            return {}
        print(f"narwhal: deploy run: {stale_notice(found)}", file=sys.stderr)
        return {"stale_lock": dict(found)}

    try:
        with view.shown() if view is not None else nullcontext():
            result = runner.run(
                inputs,
                until=_until(args),
                reuse_from=_reuse_from(args, env),
            )
    except StageFailed as error:
        failure = error.record["failure"]
        recovery = deploy_inputs.recovery_url(failure["recovery"])
        status, code, exit_code = stage_result(error.record, error.__cause__)
        failed: dict[str, Any] = {"run": str(directory), "failed_stage": error.key}
        if error.others:
            failed["also_failed"] = list(error.others)
        if error.key == TRIAL_STAGE and (found := _trial_result(directory)):
            failed["trial"] = found
        results.set_data({**failed, **stale(error.stale_lock), **first})
        results.record_error(
            code,
            failure["message"],
            stage=error.key,
            context={**failure["context"], "recovery": recovery, "status": error.record["status"]},
        )
        results.set_status(status)
        evidence = directory / error.record["directory"]
        if view is not None:
            cause, _, log = failure["message"].partition("; inspect ")
            view.failed(
                progress.Failure(
                    error.key,
                    error.record["status"],
                    cause,
                    log or str(failure["context"].get("log", "")),
                    str(evidence),
                    recovery,
                    error.others,
                    _invocation("run", args),
                )
            )
        if view is None or not sys.stderr.isatty():
            print(
                f"narwhal: deploy run: {error.key} {error.record['status']}: {failure['message']}",
                file=sys.stderr,
            )
            print(f"Recovery: {recovery}", file=sys.stderr)
            print(f"Evidence: {evidence}", file=sys.stderr)
            if error.others:
                print(f"Also failed: {', '.join(error.others)}", file=sys.stderr)
        _publish(deployment)
        return exit_code
    except RunCancelled as error:
        results.set_data(
            {
                "run": str(directory),
                "cancelled_stage": error.key,
                **stale(error.stale_lock),
                **first,
            }
        )
        results.record_error("stage_cancelled", str(error), stage=error.key)
        results.set_status("interrupted")
        if view is not None:
            view.interrupted(f"Interrupted: {error}", _invocation("run", args))
        if view is None or not sys.stderr.isatty():
            print(f"narwhal: deploy run: {error}", file=sys.stderr)
        try:
            _publish(deployment)
        except KeyboardInterrupt:
            print(
                "narwhal: deploy run: warning: interrupted again; the deployment status was "
                "not uploaded",
                file=sys.stderr,
            )
        return 130
    _publish(deployment)
    ran = [decision.key for decision in result.decisions if decision.ran]
    data: dict[str, Any] = {"run": str(directory), "run_id": result.run_id, "ran": ran}
    for decision in result.decisions:
        if decision.reuse is not None:
            row, line = reuse_row(decision.reuse)
            data.setdefault("reuse", {})[decision.key] = row
            if view is None:
                print(f"{decision.key}: {line}")
            else:
                view.note(f"{decision.key}: {line}")
    if _until(args) == TRIAL_STAGE and (found := _trial_result(directory)):
        data["trial"] = found
    results.set_data({**data, **stale(result.stale_lock), **first})
    if view is None:
        print(f"Run {result.run_id} reached {_until(args)}; {len(ran)} stage instances ran.")
    else:
        _served(args, env, view, directory, ran, len(result.decisions) - len(ran))
    return 0


def _status(args: argparse.Namespace, env: dict[str, str]) -> int:
    directory = args.run.resolve()
    locked = False
    target = TARGETS[args.target]
    console = _console(args)
    said: list[str] = []
    deployment = target.Deployment(directory, env)
    checking = None
    if console is not None:
        deployment.announce = said.append
        checking = progress.Checking(console)
        if (directory / run_record.RECORD).exists():
            found = run_record.read(directory)
            found["stages"] = deployment.runner().current_stages(found)
            first, _ = stage_rows(found, directory, quiet=True)
            progress.print_status(console, list(DEPLOY_GRAPH.stages.values()), first)

    def inspect(found: Any, refresh: bool) -> Any:
        if checking is None:
            return found.runner().inspect(refresh=refresh)
        with checking.shown():
            return found.runner().inspect(refresh=refresh, watcher=checking)

    try:
        record, checks = inspect(deployment, True)
    except RunLocked as error:
        locked = True
        print(f"{error}; reporting without recording restarts", file=sys.stderr)
        deployment = target.Deployment(directory, env, dry=True)
        if console is not None:
            deployment.announce = said.append
        record, checks = inspect(deployment, False)
    rows, stopped = stage_rows(record, directory, quiet=console is not None)
    live = live_rows(checks, quiet=console is not None)
    if checking is not None:
        checking.finish(live, HEALTHY)
    slo = slo_row(record, directory)
    left = _strays(deployment) if args.target == "ssh" else (None, [])
    if console is not None:
        for line in said:
            console.print(line, style="dim", soft_wrap=True, markup=False)
    for line in left[1]:
        if console is None:
            print(line)
        else:
            console.print(line, soft_wrap=True, markup=False)
    results.set_data(
        {
            "run": str(directory),
            "run_id": record["run_id"],
            "locked": locked,
            "stages": rows,
            "slo": slo,
            "live": live,
            **({"unrecorded": left[0]} if args.target == "ssh" else {}),
        }
    )
    if stopped:
        stopped_stages(stopped)
        return 1
    if degraded(checks):
        results.set_status("degraded")
        return 3
    return 0


def _strays(deployment: Any) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """Containers that the run never recorded and a line for each."""
    try:
        found = deployment.teardown.strays()
    except (RemoteError, RemoteTimeout, supervision.SupervisionError, OSError) as error:
        return None, [f"warning: the search for containers the run never recorded failed: {error}"]
    lines = [
        f"{item['container']} on {item['host']}, the {item['name']}: "
        f"{'running' if item['running'] else 'exited'}, from a start the run never recorded; "
        "the next narwhal deploy run or down removes it"
        for item in found
    ]
    return found, lines


def _down(args: argparse.Namespace, env: dict[str, str]) -> int:
    directory = args.run.resolve()
    options = (
        {"concurrency": args.concurrency or stage_run.CONCURRENCY} if args.target == "ssh" else {}
    )
    deployment = TARGETS[args.target].Deployment(directory, env, **options)
    if (console := _console(args)) is not None:
        deployment.reporter = stopping = progress.Stopping(console)
        with stopping.shown():
            stopped = deployment.down()
        for line in progress.stopped_lines(stopped) or ["Nothing of this run was running"]:
            console.print(line, soft_wrap=True, markup=False)
        results.set_data({"run": str(directory), "processes": stopped})
        return 0
    stopped = deployment.down()
    for process in stopped:
        state = "stopped" if process["stopped"] else "not running"
        if process.get("host_left"):
            state = (
                f"not found on the fleet's hosts; the fleet file no longer names {process['host']}"
            )
        if removed := process.get("removed_unrecorded"):
            state += (
                f"; removed {len(removed)} running container{'s' * (len(removed) > 1)} "
                "of a start the run never recorded"
            )
        if removed := process.get("removed_exited"):
            state += f"; removed {len(removed)} exited container{'s' * (len(removed) > 1)}"
        print(f"{process['name']} on {process['host']}: {state}")
    results.set_data({"run": str(directory), "processes": stopped})
    return 0


STAGE_COMMANDS: dict[str, Any] = {"plan": _plan, "run": _run, "status": _status, "down": _down}
