"""Runner of ordered external benchmark clients against a router, engines or a frontend."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

DESCRIPTION = (
    "Run the external benchmark client of each plan point in order against a Narwhal router, "
    "aggregated engines, or the frontend of another serving framework, and stop at the first point "
    "that does not complete."
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from narwhal import backends
from narwhal.deployment.load_trial import poll_drain
from narwhal.files import digest as file_digest
from narwhal.observability.stack.make_targets import GPU_UUID
from tools.measurement.attainment import (
    DEFAULT_RECORDS,
    DEFAULT_SHARE,
    highest_rates,
    score,
    trace_rate,
)
from tools.measurement.benchmark_evidence import EvidenceCollector
from tools.measurement.engine_checks import KEEPALIVE, Engines


def now() -> str:
    """Current UTC time in ISO 8601 format."""
    return datetime.now(UTC).isoformat()


def write_json(path: Path, value: object) -> None:
    """Write a value as JSON to a new owner-only file."""
    with open(
        path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)
    ) as file:
        json.dump(value, file, indent=2, allow_nan=False)
        file.write("\n")


def positive(value: object, name: str) -> float:
    """A plan value as a float, required to be finite and positive."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def identifier(value: object) -> bool:
    """Whether a value is a nonempty string of letters, digits, hyphens and underscores."""
    return isinstance(value, str) and bool(value) and all(c.isalnum() or c in "-_" for c in value)


def load_plan(path: Path) -> dict:
    """Benchmark plan read from a JSON file and validated."""
    plan = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(plan, dict) or plan.get("schema") != 1:
        raise ValueError("benchmark plan requires schema 1")
    points = plan.get("points")
    if not isinstance(points, list) or not points:
        raise ValueError("benchmark plan requires ordered points")
    seen = set()
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("each point must be an object")
        name = point.get("id")
        if not identifier(name):
            raise ValueError("point id must contain only letters, digits, hyphens, or underscores")
        if name in seen:
            raise ValueError(f"duplicate point id: {name}")
        seen.add(name)
        if not isinstance(point.get("workload"), dict) or not point["workload"]:
            raise ValueError(f"{name}: workload must be a nonempty object")
        command = point.get("client_argv")
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(arg, str) or not arg for arg in command)
        ):
            raise ValueError(f"{name}: client_argv must be a nonempty string array")
        for field in ("client_timeout_s", "drain_timeout_s"):
            positive(point.get(field), f"{name}.{field}")
        trace = point.get("trace")
        if "trace" in point and (
            not isinstance(trace, dict)
            or not identifier(trace.get("name"))
            or not isinstance(trace.get("file"), str)
            or not trace["file"]
        ):
            raise ValueError(
                f"{name}: trace requires a name of letters, digits, hyphens, "
                "or underscores, and a file"
            )
        if isinstance(trace, dict) and trace["file"] not in point["client_argv"]:
            raise ValueError(f"{name}: client_argv must pass trace.file to the client")
    attainment = plan.get("attainment")
    if attainment is not None or any("trace" in point for point in points):
        if not isinstance(attainment, dict):
            raise ValueError("points with a trace require an attainment object")
        for field in ("ttft_s", "tpot_s"):
            positive(attainment.get(field), f"attainment.{field}")
        share = attainment.get("share", DEFAULT_SHARE)
        if type(share) not in (int, float) or not 0 < share <= 1:
            raise ValueError("attainment.share must be above 0 and at most 1")
        records = attainment.get("client_records", DEFAULT_RECORDS)
        if not isinstance(records, str) or "{point_dir}" not in records:
            raise ValueError("attainment.client_records must contain {point_dir}")
        unknown = set(re.findall(r"\{([^{}]*)\}", records)) - {"point_dir", "point_id"}
        if unknown:
            raise ValueError(
                "attainment.client_records takes only {point_dir} and {point_id}, not "
                + ", ".join("{" + name + "}" for name in sorted(unknown))
            )
    evidence = plan.get("evidence")
    if evidence is not None:
        if not isinstance(evidence, dict):
            raise ValueError("evidence must be an object")
        for field in ("journal_path", "fleet_path", "profiles_path"):
            if not isinstance(evidence.get(field), str) or not evidence[field]:
                raise ValueError(f"evidence.{field} must name a local file")
        positive(evidence.get("sample_interval_s"), "evidence.sample_interval_s")
        urls = evidence.get("engine_metrics_urls")
        if (
            not isinstance(urls, dict)
            or not urls
            or any(
                not isinstance(key, str)
                or not isinstance(url, str)
                or not url.startswith(("http://", "https://"))
                for key, url in urls.items()
            )
        ):
            raise ValueError(
                "evidence.engine_metrics_urls requires engine names and HTTP metrics URLs"
            )
        exporters = evidence.get("gpu_metrics", {})
        if (
            not isinstance(exporters, dict)
            or (exporters and set(exporters) != set(urls))
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("url"), str)
                or not item["url"].startswith(("http://", "https://"))
                or not isinstance(item.get("gpus"), list)
                or not item["gpus"]
                or not all(isinstance(gpu, str) and GPU_UUID.fullmatch(gpu) for gpu in item["gpus"])
                for item in exporters.values()
            )
        ):
            raise ValueError(
                "set evidence.gpu_metrics to a map from each engine name in "
                "evidence.engine_metrics_urls to {url: an HTTP metrics URL, gpus: the engine's "
                "GPU UUIDs in lowercase}"
            )
        listed = [gpu for item in exporters.values() for gpu in item["gpus"]]
        if len(listed) != len(set(listed)):
            raise ValueError("evidence.gpu_metrics lists a GPU UUID more than once")
        identity = evidence.get("identity")
        required = (
            "narwhal_revision",
            "model_id",
            "benchmark_client_version",
            "engine_image",
            "engine_version",
            "checkpoint_revision",
            "gpu_shape",
            "gpu_allocation",
            "initial_role_split",
        )
        if not isinstance(identity, dict) or any(not identity.get(key) for key in required):
            raise ValueError(
                "evidence.identity requires revision, engine, checkpoint, GPU, and role fields"
            )
        if any(not isinstance(identity[key], str) for key in required if key != "gpu_allocation"):
            raise ValueError("evidence.identity labels must be strings")
    return plan


def command_for(point: dict, base: str, model: str, directory: Path) -> list[str]:
    """Client command of a point with the router URL, model and point directory filled in."""
    substitutions = {
        "base": base,
        "model": model,
        "point_id": point["id"],
        "point_dir": str(directory),
    }
    command = []
    for arg in point["client_argv"]:
        for key, value in substitutions.items():
            arg = arg.replace("{" + key + "}", value)
        command.append(arg)
    if not any("{base}" in arg for arg in point["client_argv"]):
        raise ValueError(f"{point['id']}: client_argv must pass {{base}} to the client")
    if not any("{model}" in arg for arg in point["client_argv"]):
        raise ValueError(f"{point['id']}: client_argv must pass {{model}} to the client")
    return command


def probe(client: httpx.Client, base: str, model: str) -> dict:
    """Readiness probe record with the condition of the router and its served model."""
    result: dict[str, Any] = {"at": now()}
    try:
        ready = client.get(base + "/ready")
        result["ready"] = {"status": ready.status_code, "body": ready.json()}
        if ready.status_code != 200 or result["ready"]["body"].get("status") != "ready":
            result["condition"] = "readiness_refused"
            return result
        models = client.get(base + "/v1/models")
        result["models"] = {"status": models.status_code, "body": models.json()}
        if models.status_code != 200:
            result["condition"] = "models_unavailable"
        elif [item.get("id") for item in result["models"]["body"]["data"]] != [model]:
            result["condition"] = "model_mismatch"
        else:
            result["condition"] = "ready"
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        result["condition"] = "probe_error"
        result["error"] = str(error)
    return result


def wait_for_drain(
    client: httpx.Client,
    base: str,
    timeout: float,
    poll_s: float = 0.25,
    headers: dict[str, str] | None = None,
) -> dict:
    """Wait until the router is idle and return the drain record with its timing."""
    start = time.monotonic()
    started_at = now()

    async def observe() -> dict:
        async with httpx.AsyncClient(
            headers=headers or client.headers, timeout=10, trust_env=False
        ) as observer:
            return await poll_drain(observer, base, timeout, poll_s)

    result = asyncio.run(observe())
    result["started_at"] = started_at
    result["finished_at"] = now()
    result["elapsed_s"] = time.monotonic() - start
    return result


CLIENT_GRACE_S = 10.0


def stop_client(process: subprocess.Popen) -> None:
    """Stop the client process group."""
    try:
        with contextlib.suppress(ProcessLookupError, subprocess.TimeoutExpired):
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=CLIENT_GRACE_S)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def interrupt(*_: object) -> None:
    """Handle SIGTERM like Ctrl+C."""
    raise KeyboardInterrupt


def run_client(command: list[str], directory: Path, timeout: float) -> dict:
    """Run the client command with a timeout and return its exit record."""
    result: dict[str, Any] = {"started_at": now(), "argv": command, "exit_status": None}
    with (
        open(
            directory / "client.stdout", "x", opener=lambda p, flags: os.open(p, flags, 0o600)
        ) as stdout,
        open(
            directory / "client.stderr", "x", opener=lambda p, flags: os.open(p, flags, 0o600)
        ) as stderr,
    ):
        try:
            process = subprocess.Popen(
                command, stdout=stdout, stderr=stderr, start_new_session=True
            )
            try:
                result["exit_status"] = process.wait(timeout=timeout)
                result["condition"] = "exited"
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                result["condition"] = "timeout"
            except BaseException:
                stop_client(process)
                raise
        except OSError as error:
            result["condition"] = "start_error"
            result["error"] = str(error)
    result["finished_at"] = now()
    return result


def trace_rates(plan: dict) -> dict[str, dict]:
    """Offered rate of the trace of each point that names one."""
    rates = {}
    for point in plan["points"]:
        if "trace" in point:
            try:
                rates[point["id"]] = trace_rate(Path(point["trace"]["file"]))
            except (OSError, ValueError) as error:
                raise ValueError(f"{point['id']}: trace file: {error}") from error
    return rates


def score_point(settings: dict, point: dict, directory: Path, rate: dict) -> dict:
    """SLO attainment of one point from its client records."""
    records = (
        settings.get("client_records", DEFAULT_RECORDS)
        .replace("{point_dir}", str(directory))
        .replace("{point_id}", point["id"])
    )
    result = score(
        Path(records),
        rate["requests"],
        settings["ttft_s"],
        settings["tpot_s"],
        settings.get("share", DEFAULT_SHARE),
    )
    return {
        "trace": point["trace"]["name"],
        "trace_sha256": rate["sha256"],
        "offered_rps": rate["offered_rps"],
        **result,
    }


def write_attainment(plan: dict, out: Path, scored: list[dict]) -> None:
    """Write the attainment targets and the highest passing rate of each trace."""
    settings = plan["attainment"]
    write_json(
        out / "attainment.json",
        {
            "ttft_s": settings["ttft_s"],
            "tpot_s": settings["tpot_s"],
            "share": settings.get("share", DEFAULT_SHARE),
            "traces": highest_rates(scored),
        },
    )


def run(
    plan: dict,
    base: str,
    model: str,
    out: Path,
    client: httpx.Client,
    rates: dict[str, dict] | None = None,
    state_base: str | None = None,
    router: dict[str, str] | None = None,
    engines: Engines | None = None,
) -> int:
    """Run each point in order and stop at the first that does not complete."""
    rates = trace_rates(plan) if rates is None else rates
    state_base = state_base or base
    state_headers = {**dict(client.headers), **(router or {})}

    def drained(timeout: float) -> dict:
        if engines:
            return engines.wait_idle(client, timeout)
        return wait_for_drain(client, state_base, timeout, headers=state_headers)

    scored: list[dict] = []
    status = 0
    for point in plan["points"]:
        directory = out / point["id"]
        directory.mkdir(mode=0o700)
        record = {"id": point["id"], "workload": point["workload"], "started_at": now()}
        if engines:
            record["readiness"] = engines.probe(client, model)
        else:
            record["readiness"] = probe(client, base, model)
        if record["readiness"]["condition"] != "ready":
            record["condition"] = record["readiness"]["condition"]
        else:
            record["initial_drain"] = drained(point["drain_timeout_s"])
            if record["initial_drain"]["condition"] != "idle":
                record["condition"] = "initial_drain_" + record["initial_drain"]["condition"]
            else:
                command = command_for(point, base, model, directory)
                collector = None
                try:
                    if plan.get("evidence"):
                        collector = EvidenceCollector(
                            plan["evidence"],
                            state_base,
                            point,
                            directory,
                            state_headers,
                            plan.get("attainment"),
                        )
                        collector.start()
                    record["client"] = run_client(command, directory, point["client_timeout_s"])
                    record["drain"] = drained(point["drain_timeout_s"])
                    if collector:
                        evidence = collector.finish()
                        record["evidence"] = {
                            "file": "evidence.json",
                            "diagnostics": len(evidence["diagnostics"]),
                        }
                    if record["drain"]["condition"] != "idle":
                        record["condition"] = "drain_" + record["drain"]["condition"]
                    elif (
                        record["client"]["condition"] != "exited"
                        or record["client"]["exit_status"] != 0
                    ):
                        record["condition"] = "client_failure"
                    else:
                        record["condition"] = "completed"
                except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError) as error:
                    record["condition"] = "evidence_error"
                    record["evidence_error"] = str(error)
        if record["condition"] == "completed" and point["id"] in rates:
            try:
                record["attainment"] = score_point(
                    plan["attainment"], point, directory, rates[point["id"]]
                )
                scored.append(
                    {
                        "id": point["id"],
                        "trace": point["trace"]["name"],
                        "attainment": record["attainment"],
                    }
                )
            except (OSError, ValueError) as error:
                record["condition"] = "attainment_error"
                record["attainment_error"] = str(error)
        record["finished_at"] = now()
        write_json(directory / "result.json", record)
        print(f"{point['id']}: {record['condition']}")
        if record["condition"] != "completed":
            status = 1
            break
    if rates:
        write_attainment(plan, out, scored)
    return status


def same_url(url: str) -> str:
    """URL with its scheme and host in lowercase and no trailing slash, to compare two URLs."""
    parts = urlsplit(url)
    return (
        parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
        .geturl()
        .rstrip("/")
    )


def main(argv: list[str] | None = None) -> int:
    """Validate the plan and the options, write the manifest and run the points."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--base",
        required=True,
        help="URL of the router, a router pair's load balancer, the load balancer in front of the "
        "--engine engines, or the frontend of the --engine-metrics engines",
    )
    parser.add_argument(
        "--engine",
        action="append",
        dest="engines",
        metavar="URL",
        help="URL of an aggregated engine behind --base, repeated for each engine. List every "
        "engine that --base sends requests to. The runner checks each engine's model and waits "
        "for its queues to empty, instead of the router checks",
    )
    parser.add_argument(
        "--engine-metrics",
        action="append",
        metavar="URL",
        help="metrics URL of one engine that another serving framework, such as NVIDIA Dynamo or "
        "llm-d, runs behind the --base frontend, repeated for each engine. List every prefill and "
        "decode engine. The runner checks that the frontend lists only --model and waits for each "
        "engine's queues to stay empty for a second, instead of the router checks",
    )
    parser.add_argument(
        "--backend",
        choices=backends.names(),
        help="engine backend of the --engine or --engine-metrics engines "
        f"(default: {backends.DEFAULT_BACKEND}). The runner reads this backend's queue gauges "
        "and appends its metrics path to each --engine URL. --engine-metrics needs vllm",
    )
    parser.add_argument(
        "--state-base",
        help="URL of the router that holds the lease. The drain waits and the evidence reads use "
        "it (default: --base)",
    )
    parser.add_argument(
        "--model",
        required=True,
        help="model ID that the router, the frontend or every --engine engine must serve",
    )
    parser.add_argument(
        "--plan",
        required=True,
        type=Path,
        help="JSON file of the benchmark plan",
    )
    parser.add_argument("--out", required=True, type=Path, help="run directory. Must not exist")
    parser.add_argument(
        "--api-key-env", help="name of the environment variable that contains the bearer token"
    )
    parser.add_argument(
        "--router-token-env",
        help="name of the environment variable that contains the router control token, which the "
        "drain waits and the evidence reads send. A client_argv that runs load_trial passes it "
        "with its own --router-token-env",
    )
    args = parser.parse_args(argv)
    urls = [("--base", args.base)]
    urls += [("--state-base", args.state_base)] if args.state_base is not None else []
    urls += [("--engine", url) for url in args.engines or []]
    urls += [("--engine-metrics", url) for url in args.engine_metrics or []]
    engine_urls = args.engines or args.engine_metrics or []
    if args.engines and args.engine_metrics:
        parser.error("--engine and --engine-metrics are mutually exclusive")
    if engine_urls and (args.state_base or args.router_token_env):
        parser.error(
            "--state-base and --router-token-env need a Narwhal router, not --engine or "
            "--engine-metrics"
        )
    if args.backend and not engine_urls:
        parser.error("--backend requires --engine or --engine-metrics")
    if args.engine_metrics and args.backend not in (None, "vllm"):
        parser.error(
            "--engine-metrics needs --backend vllm, because vLLM counts the requests between "
            "prefill and decode in its queue gauges"
        )
    if len({same_url(url) for url in engine_urls}) != len(engine_urls):
        parser.error("each --engine or --engine-metrics URL must be different")
    for option, value in urls:
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.netloc
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            parser.error(
                f"{option} must be an HTTP URL without embedded credentials, query, or fragment"
            )
        if option == "--engine-metrics" and url.path in ("", "/"):
            parser.error(
                "--engine-metrics must be a URL with the path of the metrics page, such as /metrics"
            )
    if not args.model:
        parser.error("--model must be nonempty")
    signal.signal(signal.SIGTERM, interrupt)
    try:
        plan = load_plan(args.plan)
        if engine_urls and plan.get("evidence"):
            raise ValueError(
                "the runner reads evidence from a router journal and can't collect it with "
                "--engine or --engine-metrics"
            )
        backend = args.backend or backends.DEFAULT_BACKEND
        base = args.base.rstrip("/")
        frontend = base if args.engine_metrics else None
        engines = Engines(engine_urls, backend, frontend) if engine_urls else None
        state_base = args.state_base.rstrip("/") if args.state_base else base
        out = args.out.resolve()
        for point in plan["points"]:
            command_for(point, base, args.model, out / point["id"])
        rates = trace_rates(plan)
        headers = {}
        if args.api_key_env:
            if not os.environ.get(args.api_key_env):
                parser.error("named API key environment variable is empty")
            headers["authorization"] = "Bearer " + os.environ[args.api_key_env]
        router = {}
        if args.router_token_env:
            if not os.environ.get(args.router_token_env):
                parser.error("named router token environment variable is empty")
            router["authorization"] = "Bearer " + os.environ[args.router_token_env]
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        write_json(
            out / "manifest.json",
            {
                "schema": 1,
                "started_at": now(),
                "router": None if engines else base,
                "load_balancer": base if args.engines else None,
                "frontend": frontend,
                "engines": args.engines,
                "engine_metrics": args.engine_metrics,
                "backend": backend if engines else None,
                "state_base": None if engines else state_base,
                "expected_model": args.model,
                "api_key_env": args.api_key_env,
                "router_token_env": args.router_token_env,
                "plan_sha256": file_digest(args.plan),
                "runner_sha256": file_digest(Path(__file__)),
                "command": sys.argv if argv is None else [sys.argv[0], *argv],
                "plan": plan,
            },
        )
        with httpx.Client(headers=headers, timeout=10, trust_env=False, limits=KEEPALIVE) as client:
            return run(plan, base, args.model, out, client, rates, state_base, router, engines)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        print(f"Benchmark blocked: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
