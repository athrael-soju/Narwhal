"""The `narwhal deploy --target ssh` commands: init, the stage commands and the host tools."""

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
from .. import model_fetch, remote
from ..capacity import cache_groups, fabric, feasibility
from ..capacity.estimate import (
    UNDERIVED,
    Estimated,
    config_path,
    estimate,
    estimate_field,
    workstation_config,
)
from ..capacity.estimate import priced as price_env
from ..launch_engine.plan import launch_dtype, unloadable_dtype
from ..pipeline import deployment_status, progress, run_record, supervision
from ..pipeline.command_rows import (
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
from . import inputs as ssh_inputs
from . import listen_ports
from . import trial as capacity
from .target import deployment as stage_run
from .target import routers

# On Kubernetes the fleet controller runs the graph, so only the SSH target runs it in this process.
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
    """Write the SSH fleet file `out` and its secrets file from the options `init` and `run` share.

    Return None after naming each missing option.
    """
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
    """Write the fleet file of a `run` that names its hosts and has none, as `init` does.

    Return None when the run can continue, else the exit code.
    """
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
    launch_config = Path(env["NARWHAL_LAUNCH_CONFIG"])
    evidence: dict[str, dict[str, Path]] = {}
    for option, pairs in (
        ("--cache-layout", args.cache_layout),
        ("--transfer-record", args.transfer_record),
    ):
        roles = [role for role, _ in pairs]
        if len(set(roles)) != len(roles):
            raise ValueError(f"Give one {option} for each role")
        evidence[option] = dict(pairs)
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
    """Return the deployment of the run directory `--run` names and its hosts, from its record."""
    deployment = stage_run.Deployment(args.run.resolve(), env)
    stage_env, _, _ = deployment.recorded_package()
    return deployment, load_hosts(Path(stage_env["NARWHAL_HOSTS"]), stage_env)


def transfer_measure_command(
    args: argparse.Namespace, hosts: list[Host], env: dict[str, str]
) -> int:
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
    """Refuse a trial on Kubernetes, and a run to the trial stage without a trial."""
    if args.trial is not None and args.target != "ssh":
        raise ValueError("--trial runs the capacity trial on SSH hosts only")
    if args.until == TRIAL_STAGE and args.trial is None:
        raise ValueError("--until trial needs --trial with the trial's workload file")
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
    """Refuse `--skip-signature-check` off SSH hosts or without `--release-manifest`."""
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
    """Return the target's deployment of the run directory. On SSH hosts it carries `--trial`."""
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
    """Return the run's inputs, or None after reporting every missing or malformed one."""
    try:
        if args.target == "ssh":
            # The trial's bytes are read once: the trial input is their digest.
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
    """Return the config.json of the checkpoint tree the fleet's model source fetched here.

    Return None when the fleet fetches nothing, or nothing was fetched yet.
    """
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
    try:
        config = json.loads((tree / "config.json").read_text())
    except (OSError, ValueError):
        return None, ""
    return (config, str(tree / "config.json")) if isinstance(config, dict) else (None, "")


def _host_config_path(env: Mapping[str, str], hosts: Sequence[Host]) -> tuple[Host | None, str]:
    """Return engine 1's host and the path of the model's config.json there.

    The host is None when the fleet names no model directory or engine host.
    """
    directory = discovery.value(env, 1, "MODEL_DIR")
    host = next((h for h in hosts if any(r.startswith("engine-") for r in h.roles)), None)
    if not directory or host is None:
        return None, ""
    return host, f"{directory.rstrip('/')}/config.json"


def _host_config(env: Mapping[str, str], hosts: Sequence[Host]) -> tuple[dict | None, str]:
    """Return the model configuration engine 1's host holds in its model directory, read over SSH.

    Return None and why not when it cannot be read.
    """
    host, path = _host_config_path(env, hosts)
    if host is None:
        return None, "no first-token budget estimate: the fleet names no engine host's model"
    try:
        text = SSH(env, access_logs()).run(
            host, "access", "read the model's config.json", f"cat -- {shlex.quote(path)}"
        )
        config = json.loads(text)
    except (RemoteError, ValueError):
        return None, (
            f"no first-token budget estimate: {host.id} holds no {path} yet, which the model "
            "stage stages; give --model with a copy of config.json to estimate now"
        )
    if not isinstance(config, dict):
        return None, f"no first-token budget estimate: {path} on {host.id} holds no model"
    return config, ""


def _dtype_refusal(env: Mapping[str, str], config: Mapping[str, Any] | None) -> str:
    """Return the refusal `discover` would make of the model's dtype, or nothing."""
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


@dataclasses.dataclass
class _Inspected:
    """What `plan` learned by inspecting the engine hosts as `discover` will.

    `derived` is the topology, None when `plan` made no inspection or `discover` would refuse.
    """

    derived: topology.Derived | None = None
    unchecked: str = ""
    hosts: dict[str, str] = dataclasses.field(default_factory=dict)
    fleet: str = ""

    @property
    def why(self) -> str:
        """Why there is no topology."""
        return self.unchecked or self.fleet or "; ".join(self.hosts.values())


def _inspect(args: argparse.Namespace, env: Mapping[str, str], ssh: SSH) -> _Inspected:
    """Inspect each engine host in the release's host image, with its GPUs passed through."""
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
    env: Mapping[str, str], inspected: _Inspected | None
) -> tuple[dict[str, str], str]:
    """Return the variables the estimate prices on SSH hosts, and which topology they come from."""
    if inspected is None or inspected.derived is None:
        why = inspected.why if inspected else "an engine host's Docker daemon gave no answer"
        return dict(env), (
            f"the estimate prices the fleet's own variables, not the topology discover derives: "
            f"{why}; {UNDERIVED}"
        )
    priced = topology.overlay(env, inspected.derived.values)
    return priced, price_env(priced, "discover derives from the engine hosts")


def _tcp_engines(env: Mapping[str, str], hosts: Sequence[Host]) -> list[str]:
    """Return the engines whose KV goes over ucx_tcp, as the fleet or `discover` sets it."""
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
    """What `plan` checks before any stage: each host's problems and the first-token estimate.

    The estimate's `code` is the exit code when the budget cannot fit.
    """

    problems: dict[str, list[str]]
    estimated: Estimated
    refused: list[str] = dataclasses.field(default_factory=list)
    unchecked: str = ""


def _host_checks(
    args: argparse.Namespace, env: dict[str, str], model: str | None, action: str
) -> _Checked:
    """Check each host's Docker daemon and ports, and estimate the first-token budget."""
    missing = "no first-token budget estimate: give --model with the model's config.json"
    estimated: Estimated | None = None
    derives = args.target == "ssh" and not feasibility.named(env)
    config: dict[str, Any] | None
    if model is not None:
        config, source = workstation_config(model), str(config_path(model))
    else:
        config, source = _fetched_config(env)
    if config is not None and not derives:
        estimated = estimate(
            args, env, config, missing, estimate_field, action=action, source=source
        )
        if estimated.code is not None:
            return _Checked({}, estimated)
    problems: dict[str, list[str]] = {}
    refused: list[str] = []
    unchecked = ""
    priced, basis = dict(env), ""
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
        # The ports outgoing connections take on each host, which no UCX listener can count on.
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
        tcp = _tcp_engines(values, hosts)
        for host in hosts:
            found = listen_ports.ucx_problems(values, host, ports[host.id], local[host.id], tcp)
            if found:
                problems.setdefault(host.id, []).extend(map(fleet_spec.terms, found))
        if derives and config is not None:
            priced, basis = _derived_env(env, inspected)
        elif inspected is not None and inspected.unchecked:
            unchecked = (
                "plan did not check that Docker passes each engine host's GPUs to a "
                f"container, or the layout discover derives: {inspected.unchecked}"
            )
    if refusal := _dtype_refusal(env, config):
        refused.append(refusal)
    if estimated is None:
        estimated = estimate(args, priced, config, missing, estimate_field, basis, action, source)
    return _Checked(problems, estimated, refused, unchecked)


def _host_problems(
    problems: Mapping[str, Sequence[str]], action: str, refused: Sequence[str] = ()
) -> int:
    """Report each host's problems as a failed gate of `action`, and return its exit code."""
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
    checked = _host_checks(args, env, args.model, "plan")
    problems, estimated = checked.problems, checked.estimated
    refused, unchecked = checked.refused, checked.unchecked
    if estimated.code is not None:
        return estimated.code
    directory = args.run.resolve()
    deployment = _deployment(args, env, dry=True)
    result = deployment.runner().plan(
        inputs,
        until=_until(args),
        reuse_from=_reuse_from(args),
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
    """Return the note `plan` and `run` print each time `--skip-signature-check` applies."""
    return (
        f"--skip-signature-check: the release manifest {args.release_manifest} deploys without "
        "a check of its signature, as a manifest built locally"
    )


def _topology_notes(args: argparse.Namespace, env: dict[str, str]) -> list[str]:
    """Return what the inventory leaves out that an operator should know before a run."""
    if args.target == "ssh":
        exposed = [] if getattr(args, "fleet_written", None) else _exposure(env)
        directory = args.run.resolve()
        left = stage_run.stranded(directory, env)
        # The default run directory follows the fleet's name, so a renamed fleet starts afresh.
        if directory.parent == RUNS.resolve():
            left += stage_run.earlier_runs(directory, env)
        return [ssh_inputs.survival(env), *exposed, *left]
    return []


def _exposure(env: Mapping[str, str]) -> list[str]:
    """Return a note when the router's address in the fleet file is public."""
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


def _reuse_from(args: argparse.Namespace) -> Path | None:
    """Return the earlier run directory `--reuse-from` names on SSH hosts."""
    return Path(args.reuse_from) if args.reuse_from else None


def _check_reuse_from(args: argparse.Namespace) -> None:
    """Refuse a `--reuse-from` directory that is no earlier run directory, before any host."""
    if (source := _reuse_from(args)) is not None:
        check_source(source, args.run)


def _trial_result(directory: Path) -> dict[str, Any] | None:
    """Return the trial result of the run's last trial attempt, when it wrote one."""
    entry = run_record.read(directory)["stages"].get(TRIAL_STAGE)
    path = directory / entry["directory"] / "trial-result.json" if entry else None
    if path is None or not path.is_file():
        return None
    result: dict[str, Any] = json.loads(path.read_text())
    return result


def _publish(deployment: Any) -> None:
    """Give the routers the run's status.

    A missed upload is a warning, not a failure.
    """
    publish = getattr(deployment, "publish_status", None)
    for warning in publish() if publish else ():
        print(f"narwhal: deploy run: warning: {warning}", file=sys.stderr)


def _console(args: argparse.Namespace) -> Any:
    """Return the console that shows an SSH deployment's command in a terminal, or None.

    None means the plain lines belong: see `progress.terminal`.
    """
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
    """Return the command line that runs this command again."""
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
    """Return the options that point another command at this run, where not the defaults."""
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


def _served(
    args: argparse.Namespace,
    env: Mapping[str, str],
    view: progress.View,
    directory: Path,
    ran: Sequence[str],
    held: int,
) -> None:
    """Print the summary of a run that reached its last stage."""
    name = env.get("NARWHAL_FLEET_NAME") or "The fleet"
    until = _until(args)
    last = until in (stage_run.LAST_STAGE, TRIAL_STAGE)
    balancer = env.get("NARWHAL_LOAD_BALANCER_URL", "")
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
        # Only the fleet's hosts can reach its address. A tunnel brings it to this workstation.
        served = urlsplit(balancer or env.get("NARWHAL_ROUTER_URL", ""))
        role = " --role load-balancer" if balancer else ""
        if served.hostname and served.port:
            commands.append(
                f"narwhal deploy tunnel{scope}{role} --remote-address {served.hostname} "
                f"--forward 18000:{served.port}  # requests, at http://127.0.0.1:18000"
            )
        commands.append(
            f"narwhal deploy tunnel{scope} --forward 19090:9090 --forward 13000:3000"
            "  # Prometheus and Grafana"
        )
    title = f"{name} is serving" if last else f"{name} reached {until}"
    view.succeeded(title, [fact for fact in facts if fact[1]], commands)


def _heading(args: argparse.Namespace, env: Mapping[str, str]) -> progress.Heading:
    """Return what heads a run's live view, as the fleet file gives it."""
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
        address=env.get("NARWHAL_LOAD_BALANCER_URL") or env.get("NARWHAL_ROUTER_URL", ""),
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
            checked = _host_checks(args, env, None, "run")
        stops = bool(checked.estimated.code is not None or checked.problems or checked.refused)
        if shown is not None and not stops:
            passed = [progress.checked([host.id for host in discovery.derive_hosts(env)])]
            notes = [*checked.estimated.notes, *filter(None, [checked.unchecked])]
        if stops:
            results.set_data({"run": str(directory), "hosts": checked.problems, **first})
            if checked.estimated.code is not None:
                return checked.estimated.code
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
    for note in _topology_notes(args, env):
        if view is None:
            print(f"Note: {note}")
        else:
            notes.append(note)
    if view is not None:
        view.notes = notes

    def stale(found: Mapping[str, Any] | None) -> dict[str, Any]:
        """Print a stale lock the run found, and return the result data that carries it."""
        if found is None:
            return {}
        print(f"narwhal: deploy run: {stale_notice(found)}", file=sys.stderr)
        return {"stale_lock": dict(found)}

    try:
        with view.shown() if view is not None else nullcontext():
            result = runner.run(
                inputs,
                until=_until(args),
                reuse_from=_reuse_from(args),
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
            first, _ = stage_rows(run_record.read(directory), directory, quiet=True)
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
        checking.finish(live, ("holds", "restarted and checked"))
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
    """Return the run's containers that its record does not name, and a line for each.

    The result is None, with a warning line, when a host does not answer.
    """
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
