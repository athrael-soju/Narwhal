"""Capacity trial stage of an SSH deployment."""

from __future__ import annotations

import contextlib
import json
import math
import os
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from narwhal.files import write_private

from ....backends import DEFAULT_BACKEND
from ....observability.stack.start.services import (
    DEFAULT_PROMETHEUS_LISTEN_ADDRESS,
    parse_prometheus_listener,
)
from ....runtime.control_token import ROUTER_TOKEN_ENV
from ...launch_engine.evidence import CheckFailed
from ...pipeline import stages
from ...pipeline.commands import stage_limit
from ...pipeline.deploy_graph import ROUTER
from ...pipeline.runner.context import StageContext
from .. import trial as capacity
from ..inputs import pair, paired
from ..reconcile import reconcile
from . import deployment as ssh_target

SERIES_MARGIN_S = 15
_LOAD_CLIENT = (sys.executable, "-m", "narwhal.deployment.load_trial")
_SUMMARY = (
    "offered",
    "within_candidate_limits",
    "attainment",
    "required_attainment",
    "client_schedule_valid",
    "ttft_s",
    "tpot_s",
)


def _load_client(argv: Sequence[str], log: Path, limit: float, env: Mapping[str, str]) -> int:
    return stages.run(
        list(argv),
        stage="trial",
        log=log,
        cwd=log.parent,
        timeout=limit,
        env=client_environment(env),
        environ=env,
    ).returncode


def client_environment(env: Mapping[str, str]) -> dict[str, str]:
    """Environment of the load client: the workstation's, with the deployment's router token."""
    found = dict(os.environ)
    if token := env.get(ROUTER_TOKEN_ENV):
        found[ROUTER_TOKEN_ENV] = token
    return found


def fleet_backend(fleet: Mapping[str, Any]) -> str:
    """Engine backend of a fleet file, which the load client shapes its requests for."""
    return str((fleet.get("engine") or {}).get("backend", DEFAULT_BACKEND))


def _reachable(address: str | None) -> str:
    if address in (None, "", "0.0.0.0"):
        return "127.0.0.1"
    return "::1" if address == "::" else str(address)


def journal_rows_command(journal: str, run_id: str) -> str:
    """Shell command for the rows of a run, and a journal_rotated_out row if rows may be lost."""
    current, rotated, run = (shlex.quote(text) for text in (journal, journal + ".1", run_id))
    marker = shlex.quote(json.dumps({"journal_rotated_out": True}))
    # Rows may be lost when the first row after the metadata of the rotated file has the run ID.
    return (
        f"test -r {current} && {{ ! test -e {rotated} || test -r {rotated}; }} "
        f"&& {{ ! test -e {rotated} || cat -- {rotated}; cat -- {current}; }} "
        f"| {{ grep -F -- {run} || test $? -eq 1; }} "
        f"&& {{ ! sed -n 2p -- {rotated} 2>/dev/null | grep -qF -- {run} || echo {marker}; }}"
    )


def output_check_command(fleet_file: str, router_url: str, journal: str) -> str:
    """Shell command that runs the output check on a router host."""
    options = ["--fleet", fleet_file, "--router-url", router_url, "--journal", journal]
    return shlex.join(["narwhal-check", "--check-output", *options, "--format", "json"])


def journal_path(context: StageContext, router: str) -> str:
    """Journal path that router-start recorded for a router."""
    started = ssh_target.read_json(context.outputs("router-start", router) / "router.json")
    journal = started.get("journal")
    if not isinstance(journal, str):
        raise ValueError(f"router-start[{router}] didn't record a journal path; restart the router")
    return journal


class TrialRun:
    """Capacity trial offered from the workstation through SSH forwards."""

    def __init__(self, deployment: ssh_target.Deployment) -> None:
        self.deployment = deployment

    def trial(self, context: StageContext) -> None:
        """Run the capacity trial and write trial-result.json."""
        if self.deployment.trial_snapshot is None:
            raise ValueError("the trial stage runs only with --trial")
        definition = capacity.load(self.deployment.trial_snapshot)
        write_private(context.directory / "trial.json", self.deployment.trial_snapshot.data)
        result: dict[str, Any] = {
            "passed": False,
            "rates": [],
            "series": [],
            "ring": None,
            "output": None,
        }
        try:
            self._trial(context, definition, result)
        except Exception as error:
            result["failure"] = str(error)
            raise
        finally:
            ssh_target.write_json(context.directory / "trial-result.json", result)

    def _trial(self, context: StageContext, definition: capacity.Definition, result: dict) -> None:
        checked = {
            role: ssh_target.read_json(context.outputs("engine-check", role) / "checked.json")
            for role in self.deployment.engines()
        }
        ssh_target.write_json(
            context.directory / "prefix-caching.json",
            {role: record.get("prefix_caching") for role, record in checked.items()},
        )
        if found := capacity.caching_problems(checked):
            raise CheckFailed("; ".join(found))
        limits = context.outputs("fleet-limits")
        fleet = ssh_target.read_json(limits / "fleet.json")
        store = ssh_target.read_json(limits / "profiles.json")
        rows = store.get("profiles", []) if isinstance(store, dict) else []
        if found := capacity.domain_problems(definition, rows):
            raise CheckFailed(
                "the trial workload is outside the profiled domain: "
                + "; ".join(found)
                + "; profile a range that covers it, or change the trial"
            )
        forwards: dict[str, dict[str, tuple[str, int]]] = {}
        routers = self.deployment.topology().instances(ROUTER)
        for router in routers:
            origin = urlsplit(self.deployment.router_url(router))
            forwards.setdefault(router, {})[router] = (
                _reachable(origin.hostname),
                int(origin.port or 80),
            )
        if paired(self.deployment.env):
            balancer = urlsplit(pair(self.deployment.env).balancer_url)
            forwards.setdefault(self.deployment.owner("load-balancer").id, {})["load-balancer"] = (
                _reachable(balancer.hostname),
                int(balancer.port or 80),
            )
        listener = parse_prometheus_listener(
            self.deployment.env.get(
                "NARWHAL_PROMETHEUS_LISTEN_ADDRESS", DEFAULT_PROMETHEUS_LISTEN_ADDRESS
            )
        )
        forwards.setdefault(self.deployment.primary(), {})["prometheus"] = (
            _reachable(listener.host),
            listener.port,
        )
        ssh = self.deployment.ssh(context)
        with contextlib.ExitStack() as stack:
            held = [
                stack.enter_context(
                    ssh.forward(self.deployment.host(host_id), context.stage, ports)
                )
                for host_id, ports in forwards.items()
            ]
            sockets = {name: path for item in held for name, path in item.sockets.items()}

            def alive() -> None:
                for item in held:
                    item.check()

            client = sockets[
                "load-balancer" if paired(self.deployment.env) else self.deployment.primary()
            ]
            scraping = capacity.prometheus_started(sockets["prometheus"]) + capacity.FIRST_SCRAPES_S
            if (wait := scraping - time.time()) > 0:
                self.deployment.announce(
                    f"trial: waiting {wait:.0f}s for Prometheus's first scrapes"
                )
                self.deployment.pause(wait)
            self.deployment.announce(
                "trial: offering load through SSH forwards from the workstation"
            )
            started = time.time()
            self._offer(
                context,
                definition,
                fleet,
                client,
                {router: sockets[router] for router in routers},
                result,
                alive,
            )
            restarted = capacity.prometheus_started(sockets["prometheus"])
            if restarted + capacity.FIRST_SCRAPES_S != scraping:
                raise CheckFailed(
                    "Prometheus started again during the trial, so its series cannot cover the "
                    "trial; run the trial again"
                )
            window = max(1, math.ceil(time.time() - max(started - SERIES_MARGIN_S, scraping)))
            iids = [str(engine["iid"]) for engine in fleet["engines"]]
            with capacity.prometheus_at(sockets["prometheus"]) as query:
                series, found = capacity.check_series(
                    query, self.deployment.env["NARWHAL_FLEET_NAME"], window, iids
                )
            alive()
            ssh_target.write_json(context.directory / "series.json", series)
            result["series"] = [{key: row[key] for key in ("series", "passed")} for row in series]
            if found:
                raise CheckFailed("; ".join(found) + "; the queries and samples are in series.json")
        work = shlex.quote(self.deployment.remote(context))
        fleet_file = self.deployment.measurement.limits_path(context)
        self.deployment.routers.router_step(
            context,
            "run the post-load KV ring",
            f"narwhal-check --fleet {shlex.quote(fleet_file)} --ring --format json "
            f"> {work}/ring.json",
            host_id=self.deployment.primary(),
        )
        result["ring"] = "passed"
        router = str(result["rates"][-1]["control"]["after"]["router"])
        url = self.deployment.router_url(router)
        self.deployment.routers.router_step(
            context,
            "check the output of split requests",
            # Each step fetches the whole directory, and the first one already fetched ring.json.
            f"rm -f {work}/ring.json && "
            f"{output_check_command(fleet_file, url, journal_path(context, router))} "
            f"> {work}/output.json",
            host_id=router,
        )
        result.update(output="passed", passed=True)
        self.deployment.announce(
            "trial: every rate, the reconciliation, the series, the KV ring and the output check "
            "passed"
        )

    def _offer(
        self,
        context: StageContext,
        definition: capacity.Definition,
        fleet: Mapping[str, Any],
        client: Path,
        routers: Mapping[str, Path],
        result: dict,
        alive: Callable[[], None],
    ) -> None:
        limit = stage_limit(self.deployment.env, context.stage)
        workload = context.directory / "workload"
        common = [
            "--base",
            capacity.LOCAL_ORIGIN,
            "--unix-socket",
            str(client),
            "--timeout",
            f"{definition.timeout_s:g}",
            "--backend",
            fleet_backend(fleet),
        ]
        prepared = _load_client(
            [
                *_LOAD_CLIENT,
                "prepare",
                *common,
                "--input-tokens",
                str(definition.input_tokens),
                "--output-tokens",
                str(definition.output_tokens),
                "--seed",
                str(definition.seed),
                "--out",
                str(workload),
            ],
            context.directory / "workload.log",
            limit,
            self.deployment.env,
        )
        alive()
        if prepared:
            raise RuntimeError(
                f"the load client exited {prepared} preparing the workload; inspect "
                f"{context.directory / 'workload.log'}"
            )

        def sample() -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
            token = self.deployment.env[ROUTER_TOKEN_ENV]
            taken = [
                capacity.sample_router(path, router, token) for router, path in routers.items()
            ]
            return taken, *capacity.control(taken)

        for rate in definition.rates_rps:
            name = capacity.rate_name(rate)
            out = context.directory / name
            log = context.directory / f"{name}.log"
            samples, before, unknown_before = sample()
            state: list[str] = []
            if client not in routers.values():
                if before is None:
                    ssh_target.write_json(
                        context.directory / f"{name}-samples-before.json", samples
                    )
                    raise CheckFailed(
                        f"{name}: the fleet's control is not one router throughout: "
                        f"{unknown_before} before the rate; a failover invalidates the rate. The "
                        f"router samples are in {context.directory / f'{name}-samples-before.json'}"
                    )
                state = ["--state-socket", str(routers[str(before["router"])])]
            code = _load_client(
                [
                    *_LOAD_CLIENT,
                    "run",
                    *common,
                    *state,
                    "--router-token-env",
                    ROUTER_TOKEN_ENV,
                    "--workload",
                    str(workload / "workload.json"),
                    "--expected-model",
                    str(fleet["model"]),
                    "--rate",
                    f"{rate:g}",
                    "--requests",
                    str(definition.requests),
                    "--ttft",
                    f"{definition.ttft_s:g}",
                    "--tpot",
                    f"{definition.tpot_s:g}",
                    "--attainment",
                    f"{definition.attainment:g}",
                    "--max-inflight",
                    str(definition.max_inflight),
                    "--max-lag",
                    f"{definition.max_lag_s:g}",
                    "--out",
                    str(out),
                ],
                log,
                limit,
                self.deployment.env,
            )
            alive()
            after_samples, after, unknown_after = sample()
            samples += after_samples
            alive()
            if code not in (0, 2):
                raise RuntimeError(f"{name}: the load client exited {code}; inspect {log}")
            if not (out / "summary.json").is_file():
                raise RuntimeError(
                    f"{name}: the load client exited {code} without a summary; inspect {log}"
                )
            summary = ssh_target.read_json(out / "summary.json")
            row = {
                "rate_rps": rate,
                **{key: summary[key] for key in _SUMMARY},
                "passed": code == 0,
            }
            row["control"] = {"before": before, "after": after}
            result["rates"].append(row)
            joined = self._reconcile(context, name, out, samples)
            row["reconciled"] = not joined["diagnostics"]
            moved = (
                capacity.control_problem(before, after)
                if before is not None and after is not None
                else ""
            )
            if unknown := unknown_before or unknown_after or moved:
                when = (
                    "before the rate"
                    if unknown_before
                    else "after the rate"
                    if unknown_after
                    else "during the rate"
                )
                raise CheckFailed(
                    f"{name}: the fleet's control is not one router throughout: {unknown} "
                    f"{when}; a failover invalidates the rate. The router samples are in "
                    f"{out / 'samples.json'}"
                )
            self.deployment.announce(
                f"trial: {name}: {summary['within_candidate_limits']} of "
                f"{summary['offered']} offers within the limits"
            )
            if code:
                cause = (
                    "the client missed its schedule"
                    if not summary["client_schedule_valid"]
                    else f"attainment {summary['attainment']:g} is below {definition.attainment:g}"
                )
                raise CheckFailed(f"{name}: {cause}; the offers are in {out}")
            if joined["diagnostics"]:
                kinds = sorted({item["kind"] for item in joined["diagnostics"]})
                raise CheckFailed(
                    f"{name}: the offers do not reconcile with the routers ({', '.join(kinds)})"
                    f"; all router traffic must be trial traffic. See {out / 'reconcile.json'}"
                )

    def _reconcile(
        self, context: StageContext, name: str, out: Path, samples: list[dict[str, Any]]
    ) -> dict[str, Any]:
        run_id = str(ssh_target.read_json(out / "manifest.json")["run_id"])
        journal = self._journal(context, run_id)
        ssh_target.write_json(out / "journal-rows.json", journal)
        ssh_target.write_json(out / "samples.json", samples)
        rows = [
            json.loads(line) for line in (out / "requests.jsonl").read_text().splitlines() if line
        ]
        rows.append({**ssh_target.read_json(out / "warmup.json"), "benchmark_warmup": True})
        span = max(samples[-1]["monotonic"] - samples[0]["monotonic"], 1.0)
        joined = reconcile(name, rows, journal, samples, span)
        ssh_target.write_json(out / "reconcile.json", joined)
        return joined

    def _journal(self, context: StageContext, run_id: str) -> list[dict[str, Any]]:
        env, remote_dir, _ = self.deployment.package_of(context)
        ssh = self.deployment.ssh(context, env)
        rows = []
        for router in self.deployment.topology().instances(ROUTER):
            journal = journal_path(context, router)
            output = ssh.run(
                self.deployment.host(router),
                context.stage,
                "read the router journal",
                f"cd {shlex.quote(remote_dir)} && {journal_rows_command(journal, run_id)}",
            )
            rows += [json.loads(line) for line in output.splitlines() if line.strip()]
        return rows
