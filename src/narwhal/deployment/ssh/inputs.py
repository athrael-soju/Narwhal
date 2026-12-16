"""Inputs of an SSH deployment and the settings of its router pair."""

from __future__ import annotations

import ipaddress
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest

from ...observability.stack.make_targets import (
    FLEET_NAME,
    TARGETS_URL_ENV,
    alertmanager_origin,
    metrics_authority,
)
from ...observability.stack.start.services import (
    StartupError,
    grafana_bind_host,
    parse_prometheus_listener,
)
from ...profiling import calibration
from ...profiling import store as profile_store
from ...runtime.control_token import (
    BASE64URL_CHARACTERS,
    GENERATE,
    HEX_DIGITS,
    ROUTER_TOKEN_ENV,
    token_problem,
)
from ...runtime.witness import DEFAULT_MAX_TTL_S
from .. import model_fetch
from ..capacity import fabric, fabric_budget
from ..launch_engine.backend import engine_backend
from ..launch_engine.plan import API_KEY_ENV as ENGINE_KEY_ENV
from ..pipeline import supervision
from ..pipeline.commands import stage_limit
from ..pipeline.runner.contract import Input
from ..provision import discovery
from ..remote import mount_layout
from ..spec import router_settings
from ..spec.hosts import Host
from ..spec.inputs import (
    CALIBRATION,
    FABRIC_TEST,
    GPU_EXPORTER_PORT_ENV,
    MARGIN,
    MONITORING,
    PROFILE,
    RELEASE,
    ROLE_SETTINGS,
    ROUTER_INPUTS,
    SLO,
    InputError,
    claimed_by,
    node_number,
    settings,
)
from ..spec.role_env import ATTESTATION_KEY_ENV
from ..spec.topology import SERVING_ENGINES
from . import trial as capacity

ROUTER_STOP_MARGIN_SECONDS = 15
_LOOPBACK = re.compile(r"localhost|127\.[0-9.]+|::1|\[::1\]")
_PORT_RANGE = re.compile(r"([0-9]{1,5})-([0-9]{1,5})")
_UNBOUND = re.compile(r"[:,\x00-\x1f\x7f]").search
_IMAGE = re.compile(r"(?:sha256:|[^\s]+@sha256:)[0-9a-f]{64}")


@dataclass(frozen=True)
class Pair:
    """Addresses and HAProxy image of a router pair."""

    standby_url: str
    balancer_url: str
    balancer_bind: str
    haproxy_image: str
    witness_url: str
    balancer_tls_url: str = ""
    balancer_tls_bind: str = ""
    balancer_tls_certificate: str = ""
    balancer_tls_connect: str = ""


def _origin(
    env: Mapping[str, str], name: str, what: str, problems: list[str], scheme: str = "http"
) -> str:
    address = urlsplit(env.get(name, ""))
    try:
        port = address.port
    except ValueError:
        port = None
    if address.scheme != scheme or not address.hostname or port is None or address.path.strip("/"):
        problems.append(f"set {name} to {what}'s {scheme}://HOST:PORT")
        return ""
    return address.netloc


def _wildcard(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def paired(env: Mapping[str, str]) -> bool:
    """Whether the fleet runs a standby router."""
    return bool(env.get("NARWHAL_STANDBY_ROUTER_SSH"))


SINGLE_ROUTER = (
    "spec.ssh.standby is unset, so the fleet runs one router with no standby, lease or load "
    "balancer: it has no router failover"
)


def pair(env: Mapping[str, str]) -> Pair:
    """Router pair settings of the fleet, refused with every problem named."""
    problems: list[str] = []
    primary = _origin(env, "NARWHAL_ROUTER_URL", "the primary router", [])
    standby = _origin(env, "NARWHAL_STANDBY_ROUTER_URL", "the standby router", problems)
    for name, origin in (("NARWHAL_ROUTER_URL", primary), ("NARWHAL_STANDBY_ROUTER_URL", standby)):
        host = urlsplit(env.get(name, "")).hostname or ""
        if origin and _LOOPBACK.fullmatch(host):
            problems.append(
                f"set {name} to an address the other router and the load balancer reach, "
                "not a loopback address"
            )
        elif origin and _wildcard(host):
            problems.append(
                f"set {name} to an address the other router and the load balancer reach, "
                f"such as http://192.0.2.10:8000, not the wildcard address {host}, which names "
                "no host"
            )
    if primary and primary == standby:
        problems.append("set NARWHAL_STANDBY_ROUTER_URL to another origin than the primary's")
    bind = _origin(env, "NARWHAL_LOAD_BALANCER_URL", "the load balancer", problems)
    witness = ""
    if _origin(env, "NARWHAL_WITNESS_URL", "the lease witness", []):
        witness = env["NARWHAL_WITNESS_URL"].rstrip("/")
        if _LOOPBACK.fullmatch(urlsplit(witness).hostname or ""):
            problems.append(
                f"spec.ssh.lease: the witness would listen at {witness}, a loopback address; "
                "give its host an address both router hosts reach"
            )
        elif _wildcard(urlsplit(witness).hostname or ""):
            problems.append(
                f"spec.ssh.lease: the routers would reach the witness at {witness}, a wildcard "
                "address that names no host; give its host an address both router hosts reach"
            )
    else:
        problems.append(
            "spec.ssh.lease: name no address for the witness to listen at; give "
            "spec.ssh.lease.witnessHost a destination with a host name or address both router "
            "hosts reach"
        )
    tls_url = env.get("NARWHAL_LOAD_BALANCER_TLS_URL", "").rstrip("/")
    certificate = env.get("NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE", "")
    tls_bind = connect = ""
    if tls_url or certificate:
        tls_bind = _origin(
            env,
            "NARWHAL_LOAD_BALANCER_TLS_URL",
            "the load balancer's TLS listener",
            problems,
            "https",
        )
        if not certificate.startswith("/") or ":" in certificate:
            problems.append(
                "set NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE to the absolute path of the PEM file "
                "on the load balancer's host, without a colon"
            )
        if tls_bind and _wildcard(urlsplit(tls_url).hostname or ""):
            problems.append(
                "set NARWHAL_LOAD_BALANCER_TLS_URL to a host name or address that the "
                "certificate names, not the wildcard address"
            )
        if explicit := env.get("NARWHAL_LOAD_BALANCER_TLS_BIND", ""):
            address = urlsplit(f"https://{explicit}")
            try:
                port = address.port
            except ValueError:
                port = None
            if not address.hostname or port is None or address.netloc != explicit:
                problems.append(
                    "set NARWHAL_LOAD_BALANCER_TLS_BIND to the HOST:PORT that HAProxy binds "
                    "with TLS"
                )
            else:
                tls_bind = explicit
                host = address.hostname
                if _wildcard(host):
                    host = "::1" if ":" in host else "127.0.0.1"
                connect = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        if tls_bind and tls_bind == bind:
            problems.append(
                "set NARWHAL_LOAD_BALANCER_TLS_URL to another port than NARWHAL_LOAD_BALANCER_URL"
            )
    image = env.get("NARWHAL_HAPROXY_IMAGE", "")
    if not _IMAGE.fullmatch(image):
        problems.append("pin NARWHAL_HAPROXY_IMAGE to an image ID or registry digest")
    if problems:
        raise InputError(problems)
    return Pair(
        env["NARWHAL_STANDBY_ROUTER_URL"].rstrip("/"),
        env["NARWHAL_LOAD_BALANCER_URL"].rstrip("/"),
        bind,
        image,
        witness,
        tls_url,
        tls_bind,
        certificate,
        connect,
    )


_ROLE_NAMES = {
    "router": "primary router",
    "standby-router": "standby router",
    "load-balancer": "load balancer",
    "witness": "witness",
}


def survival(env: Mapping[str, str]) -> str:
    """Note on the host losses that the routers of the fleet survive."""
    if not paired(env):
        return SINGLE_ROUTER
    hosts = discovery.derive_hosts(env)
    owner = {role: host.id for host in hosts for role in host.roles}
    roles = {
        host.id: [_ROLE_NAMES[role] for role in host.roles if role in _ROLE_NAMES] for host in hosts
    }
    engines = {host.id: sum(r.startswith("engine-") for r in host.roles) for host in hosts}
    needed = {owner["load-balancer"], owner["witness"]}
    routers = {owner["router"], owner["standby-router"]}
    stops = [host.id for host in hosts if host.id in needed or not routers - {host.id}]
    short = [
        host.id
        for host in hosts
        if host.id not in stops and sum(engines.values()) - engines[host.id] < SERVING_ENGINES
    ]
    survives = [host.id for host in hosts if host.id not in stops and host.id not in short]

    def named(ids: list[str]) -> str:
        return " or ".join(
            f"{host} ({', '.join(roles[host])})" if roles[host] else host for host in ids
        )

    text = (
        "The router pair elects its primary through narwhal-witness. It keeps serving through the "
        f"loss of {named(survives) or 'no single host'}"
    )
    if short:
        text += f". The loss of {named(short)} leaves fewer than {SERVING_ENGINES} engines"
    text += f". It stops when {named(stops)} is lost"
    moved = [
        field
        for field, role, named_by in (
            ("spec.ssh.loadBalancer.host", "load-balancer", ""),
            ("spec.ssh.lease.witnessHost", "witness", "NARWHAL_WITNESS_SSH"),
        )
        if owner.get(role) in routers and (not named_by or env.get(named_by))
    ]
    if moved:
        text += f". Put {' and '.join(moved)} on a third host to survive the loss of either "
        text += "router host"
    text += (
        f". A witness that starts without its state file grants no lease for "
        f"{DEFAULT_MAX_TTL_S:g}s, so a first start of the pair serves up to "
        f"{DEFAULT_MAX_TTL_S:g}s after witness-start"
    )
    return text


def _values(env: Mapping[str, str], names: Sequence[str]) -> dict[str, str]:
    return {name: env[name] for name in names if name in env}


def _router_stop_problems(env: Mapping[str, str]) -> list[str]:
    try:
        serving = router_settings.read(env).get("serving") or {}
        stop = supervision.stop_timeout(router_settings.drain_seconds({"serving": serving}))
        limit = stage_limit(env, "router-start")
    except ValueError:
        return []
    if stop + ROUTER_STOP_MARGIN_SECONDS <= limit:
        return []
    return [
        f"spec.serving.gracefulTimeoutS gives each router a stop timeout of {stop}s, its graceful "
        f"timeout plus {supervision.STOP_GRACE_SECONDS}s, and down and a router restart wait for "
        f"it within the {limit:g}s router-start time limit, which must leave "
        f"{ROUTER_STOP_MARGIN_SECONDS}s besides. Lower spec.serving.gracefulTimeoutS, or set "
        f"spec.timeouts.stages.router-start to at least {stop + ROUTER_STOP_MARGIN_SECONDS}"
    ]


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def inputs(env: Mapping[str, str], trial: capacity.Snapshot | None = None) -> dict[str, Input]:
    """Digested inputs of every stage, refused with every problem of the fleet named."""
    problems: list[str] = []
    if trial is not None:
        try:
            capacity.load(trial)
        except ValueError as error:
            problems.append(str(error))
    for reader in (settings, pair) if paired(env) else (settings,):
        try:
            reader(env)
        except InputError as error:
            problems.extend(error.problems)
    hosts: list[Host] = []
    try:
        hosts = discovery.derive_hosts(env)
    except ValueError as error:
        problems.append(str(error))
    if problem := token_problem(env.get(ROUTER_TOKEN_ENV, "")):
        problems.append(problem)
    elif env[ROUTER_TOKEN_ENV] == env.get(ENGINE_KEY_ENV):
        problems.append(
            f"{ROUTER_TOKEN_ENV} equals the engine API key in {ENGINE_KEY_ENV}; the engines hold "
            "that key, so generate a separate control token"
        )
    own = env.get(ATTESTATION_KEY_ENV, "")
    if own and (problem := token_problem(own, ATTESTATION_KEY_ENV)):
        problems.append(problem)
    elif own and own in (env.get(ROUTER_TOKEN_ENV), env.get(ENGINE_KEY_ENV)):
        problems.append(
            f"{ATTESTATION_KEY_ENV} equals the control token or the engine API key; generate a "
            "separate attestation key"
        )
    if env.get(ENGINE_KEY_ENV) and token_problem(env[ENGINE_KEY_ENV], ENGINE_KEY_ENV):
        problems.append(
            f"{ENGINE_KEY_ENV} must hold at least 32 random bytes: {HEX_DIGITS} hex digits or "
            f"{BASE64URL_CHARACTERS} base64url characters, as narwhal deploy init --engine-key "
            f"generates; generate one with {GENERATE}"
        )
    known = Path(env.get("NARWHAL_SSH_KNOWN_HOSTS", ""))
    if not env.get("NARWHAL_SSH_KNOWN_HOSTS") or not known.is_file():
        problems.append("set NARWHAL_SSH_KNOWN_HOSTS to the known-hosts file with every host key")
    try:
        fabric.inputs(env)
    except ValueError as error:
        problems.append(str(error))
    for host in hosts:
        for role in host.roles:
            if not role.startswith("engine-"):
                continue
            node = node_number(role)
            try:
                discovery.expected_tree(env, node)
            except ValueError as error:
                problems.append(str(error))
            image = discovery.value(env, node, "ENGINE_IMAGE")
            if not _IMAGE.fullmatch(image):
                problems.append(
                    f"{role}: pin NARWHAL_ENGINE_IMAGE to an image ID or registry digest"
                )
            problems.extend(
                f"{role}: set NARWHAL_{field} or NARWHAL_NODE_{node}_{field}"
                for field in ("MODEL_DIR", "RUN_DIR")
                if not discovery.value(env, node, field)
            )
            for field in ("MODEL_DIR", "RUN_DIR"):
                path = discovery.value(env, node, field)
                if path and (not path.startswith("/") or not path.strip("/") or _UNBOUND(path)):
                    own = f"NARWHAL_NODE_{node}_{field}"
                    problems.append(
                        f"{role}: {own if own in env else f'NARWHAL_{field}'} {path!r} must be "
                        "an absolute path below /, without ':', ',' or a control character"
                    )
                elif (
                    field == "MODEL_DIR"
                    and env.get(model_fetch.SOURCE_ENV)
                    and not posixpath.dirname(posixpath.normpath(path)).strip("/")
                ):
                    own = f"NARWHAL_NODE_{node}_{field}"
                    problems.append(
                        f"{role}: {own if own in env else f'NARWHAL_{field}'} {path!r} must be at "
                        "least two levels below /, such as /data/model, to receive a checkpoint "
                        f"from {model_fetch.SOURCE_ENV}"
                    )
            for field, form in (
                ("URL", "http://HOST:PORT, with no path"),
                ("ATTESTATION_URL", "http://HOST:PORT/v1/attestation"),
            ):
                given = env.get(f"NARWHAL_NODE_{node}_{field}", "")
                try:
                    if given:
                        discovery.service_url(env, node, field)
                except ValueError:
                    problems.append(
                        f"{role}: NARWHAL_NODE_{node}_{field} {given!r} must be {form}, "
                        "such as http://192.0.2.10:8001"
                        + ("/v1/attestation" if field == "ATTESTATION_URL" else "")
                    )
            address = env.get(f"NARWHAL_NODE_{node}_IP", "")
            if address and not _is_ip(address):
                problems.append(
                    f"{role}: NARWHAL_NODE_{node}_IP {address!r} must be an IP address of the "
                    "engine's fabric interface, such as 192.0.2.10 or 2001:db8::10, without "
                    "brackets or a port"
                )
            span = discovery.value(env, node, "UCX_TCP_PORT_RANGE")
            bounds = _PORT_RANGE.fullmatch(span)
            if span and (bounds is None or not 1 <= int(bounds[1]) <= int(bounds[2]) <= 65535):
                own = f"NARWHAL_NODE_{node}_UCX_TCP_PORT_RANGE"
                problems.append(
                    f"{role}: {own if own in env else 'NARWHAL_UCX_TCP_PORT_RANGE'} {span!r} "
                    "must be a port range LOW-HIGH, with LOW no greater than HIGH and both "
                    "from 1 to 65535"
                )
            if trial is not None and discovery.value(env, node, "PREFIX_CACHING") != "false":
                problems.append(
                    f"{role}: the capacity trial needs prefix caching off; set "
                    f"NARWHAL_PREFIX_CACHING or NARWHAL_NODE_{node}_PREFIX_CACHING to false"
                )
    problems.extend(
        discovery.size_problems(
            env,
            [
                node_number(role)
                for host in hosts
                for role in host.roles
                if role.startswith("engine-")
            ],
        )
    )
    try:
        backend = engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
    except ValueError as error:
        problems.append(f"NARWHAL_ENGINE_BACKEND: {error}")
    else:
        if backend.api_key_reason and not env.get(ENGINE_KEY_ENV):
            problems.append(f"set {ENGINE_KEY_ENV}: {backend.api_key_reason}")
    if not env.get("NARWHAL_ENGINE_MODEL_NAME"):
        problems.append("set NARWHAL_ENGINE_MODEL_NAME to the served model name")
    model = None
    try:
        model = model_inputs(env, hosts)
    except ValueError as error:
        problems.append(str(error))
    if not FLEET_NAME.fullmatch(env.get("NARWHAL_FLEET_NAME", "")):
        problems.append(
            "set NARWHAL_FLEET_NAME to the fleet's name, lowercase letters, digits, '.', '_' or "
            "'-', which labels every series"
        )
    if env.get("NARWHAL_ALERTMANAGER_URL"):
        try:
            alertmanager_origin(env["NARWHAL_ALERTMANAGER_URL"])
        except ValueError as error:
            problems.append(str(error))
    if "NARWHAL_GRAFANA_BIND_ADDRESS" in env:
        try:
            grafana_bind_host(env["NARWHAL_GRAFANA_BIND_ADDRESS"])
        except StartupError as error:
            problems.append(str(error))
    if "NARWHAL_PROMETHEUS_LISTEN_ADDRESS" in env:
        try:
            parse_prometheus_listener(env["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"])
        except StartupError as error:
            problems.append(f"NARWHAL_PROMETHEUS_LISTEN_ADDRESS: {error}")
    port = env.get(GPU_EXPORTER_PORT_ENV, "")
    if port and not (port.isdecimal() and 1 <= int(port) <= 65535):
        problems.append(f"set {GPU_EXPORTER_PORT_ENV} to a TCP port from 1 to 65535")
    if env.get(TARGETS_URL_ENV):
        try:
            metrics_authority(env[TARGETS_URL_ENV])
        except ValueError as error:
            problems.append(f"{TARGETS_URL_ENV}: {error}")
    problems.extend(router_settings.problems(env))
    problems.extend(_router_stop_problems(env))
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    access = {
        "passwords": sorted(h.password_env for h in hosts if h.password_env),
        "jump": env.get("NARWHAL_SSH_JUMP", ""),
        "known_hosts_sha256": file_digest(known),
    }
    destinations = placed(env, hosts, engines=True)
    router_hosts = placed(env, hosts, engines=False)
    discovered = {
        name: value
        for name, value in env.items()
        if name.startswith("NARWHAL_") and claimed_by(name) is None
    }
    source = "environment"
    return {
        "access": Input.value(access, "NARWHAL_SSH_KNOWN_HOSTS and the password variables"),
        "destinations": Input.value(destinations, DESTINATIONS),
        "router_hosts": Input.value(router_hosts, DESTINATIONS),
        "discovery": Input.value(discovered, source),
        "model": Input.value(model, source if model else "no NARWHAL_MODEL_SOURCE"),
        "release": Input.value(_values(env, RELEASE), "spec.release"),
        "slo": Input.value(_values(env, (*SLO, router_settings.ENV)), source),
        "deadline_margin": Input.value(_values(env, (MARGIN,)), source),
        "profiling": Input.value(
            _values(
                env,
                (*PROFILE, router_settings.PROFILE_ENV, router_settings.PREFILL_ON_DECODE_ENV),
            ),
            source,
        ),
        "calibration": Input.value(_values(env, CALIBRATION), source),
        "profile_method": Input.value(profile_store.METHOD_VERSION, "narwhal-profile"),
        "calibration_method": Input.value(calibration.METHOD_VERSION, "narwhal-check"),
        "container_mounts": Input.value(mount_layout(), "narwhal deploy"),
        "fabric_workload": Input.value(
            _values(env, [name for _, name, _ in fabric_budget.WORKLOAD]), source
        ),
        "fabric_test": Input.value(
            {name: value for name, value in env.items() if FABRIC_TEST.fullmatch(name)}, source
        ),
        "router": Input.value(_values(env, ROUTER_INPUTS), source),
        "monitoring": Input.value(_values(env, MONITORING), source),
        "role_settings": Input.value(_values(env, ROLE_SETTINGS), source),
        "trial": (
            Input("sha256:" + trial.digest, str(trial.path))
            if trial
            else Input.value(None, "no --trial")
        ),
    }


DESTINATIONS = "the SSH destination variables"


def placed(env: Mapping[str, str], hosts: Sequence[Host], *, engines: bool) -> dict[str, Any]:
    """SSH destination and roles of each host, for engine roles or for the other roles."""
    found: dict[str, Any] = {}
    for host in hosts:
        roles = [role for role in host.roles if role.startswith("engine-") == engines]
        if roles:
            found[host.id] = {"ssh": env[host.ssh_env], "roles": roles}
    return found


def model_inputs(env: Mapping[str, str], hosts: Sequence[Host]) -> dict[str, Any] | None:
    """Model source settings with the tree and directory of each engine, None without a source."""
    found = model_fetch.source(env)
    if found is None:
        return None
    engines = {}
    for host in hosts:
        for role in host.roles:
            if role.startswith("engine-"):
                engines[role] = {
                    "tree": discovery.value(env, node_number(role), "MODEL_TREE_SHA256"),
                    "dir": discovery.value(env, node_number(role), "MODEL_DIR"),
                }
    problems = []
    if len({engine["tree"] for engine in engines.values()}) > 1:
        problems.append(
            "the model stage stages one tree on every engine host; set one "
            "NARWHAL_MODEL_TREE_SHA256 for every engine"
        )
    if problems:
        raise ValueError("; ".join(problems))
    return {**_values(env, model_fetch.INPUTS), "engines": engines}
