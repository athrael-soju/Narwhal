"""Evidence collection for one benchmark point from samples, journal rows and client records."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from narwhal.deployment.ssh.reconcile import reconcile
from narwhal.files import digest as file_digest
from narwhal.observability.journal import rotated_path
from tools.measurement.attainment import DEFAULT_RECORDS, measured_records, within_slo
from tools.measurement.gpu_usage import gpu_readings, gpu_usage
from tools.measurement.rows import client_row


def stamp() -> str:
    """Current UTC time in ISO 8601 format."""
    return datetime.now(UTC).isoformat()


def private_json(path: Path, value: object) -> None:
    """Write a value as JSON to a new owner-only file."""
    with open(
        path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)
    ) as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def retain_client_file(path: Path, directory: Path, snapshot_name: str) -> tuple[str, dict]:
    """Text, retained path and digest of a client file, with a copy in the point directory."""
    content = path.read_bytes()
    root = directory.resolve()
    source = path.resolve()
    if not source.is_relative_to(root):
        retained = directory / snapshot_name
        with open(retained, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            stream.write(content)
    else:
        retained = source
    return content.decode("utf-8"), {
        "path": str(retained.relative_to(root)),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def cursor(path: Path) -> dict:
    """Identity and size of the journal file, marking a read position."""
    stat = path.stat()
    return {"device": stat.st_dev, "inode": stat.st_ino, "offset": stat.st_size}


def read_journal(path: Path, start: dict, end: dict) -> tuple[list[dict], list[dict]]:
    """Journal rows written between two cursors, with diagnostics for a replaced or cut journal."""
    if (start["device"], start["inode"]) == (end["device"], end["inode"]):
        spans = [(path, start["offset"], end["offset"])]
    else:
        rotated = rotated_path(path)
        try:
            moved = rotated.stat()
        except FileNotFoundError:
            return [], [{"kind": "journal_replaced", "from": start, "to": end}]
        if (moved.st_dev, moved.st_ino) != (start["device"], start["inode"]):
            return [], [{"kind": "journal_replaced", "from": start, "to": end}]
        spans = [(rotated, start["offset"], moved.st_size), (path, 0, end["offset"])]
    if any(stop < begin for _, begin, stop in spans):
        return [], [{"kind": "journal_truncated", "from": start, "to": end}]
    content = b""
    for file, begin, stop in spans:
        with file.open("rb") as stream:
            stream.seek(begin)
            content += stream.read(stop - begin)
    rows = []
    diagnostics = []
    for number, line in enumerate(content.splitlines(), 1):
        try:
            rows.append(json.loads(line))
        except (ValueError, UnicodeDecodeError):
            diagnostics.append({"kind": "journal_parse_error", "line": number})
    return rows, diagnostics


def anonymize_timeline(
    timeline: list[dict], label: Callable[[str], str] | None = None
) -> list[dict]:
    """Role timeline with engine IDs replaced by numbered labels."""
    label = label or engine_labels()
    safe = []
    for item in timeline:
        if item.get("pools"):
            safe.append(
                {
                    "observed_at": item["observed_at"],
                    "pools": {
                        role: [label(iid) for iid in iids] for role, iids in item["pools"].items()
                    },
                }
            )
        if "flip" in item:
            safe.append(
                {
                    "observed_at": item["observed_at"],
                    "flip": {
                        "iid": label(item["flip"]["iid"]),
                        "to": item["flip"].get("to"),
                        "by": item["flip"].get("by"),
                    },
                }
            )
    return safe


def measured_requests(
    path: Path, slo: dict | None
) -> tuple[int | None, tuple[float, float] | None]:
    """Count of measured AIPerf records within the SLO, and the span of measured request times."""
    qualified = 0
    starts: list[float] = []
    ends: list[float] = []
    for _, row in measured_records(path):
        if slo is not None:
            qualified += within_slo(row, slo["ttft_s"], slo["tpot_s"])
        start = row["metadata"].get("request_start_ns")
        end = row["metadata"].get("request_end_ns")
        if isinstance(start, int) and isinstance(end, int):
            starts.append(start / 1e9)
            ends.append(end / 1e9)
    return (qualified if slo is not None else None), ((min(starts), max(ends)) if starts else None)


def gpu_urls(exporters: dict) -> list[str]:
    """Each distinct metrics URL of the engines' GPU exporters."""
    return sorted({exporter["url"] for exporter in exporters.values()})


def gpu_evidence(
    samples: list[dict],
    exporters: dict,
    span: tuple[float, float] | None,
    qualified: int | None,
) -> dict | None:
    """GPU usage of each engine over the measured span, with energy per qualified request."""
    urls = gpu_urls(exporters)
    timelines: dict[tuple[str, str], list[tuple[float, dict[str, float]]]] = {
        (iid, gpu): [] for iid, exporter in exporters.items() for gpu in exporter["gpus"]
    }
    firsts: dict[str, float] = {}
    lasts: dict[str, float] = {}
    for item in samples:
        read_at = item.get("read_at", {})
        for name, at in read_at.items():
            firsts.setdefault(name, at)
            lasts[name] = at
        for iid, exporter in exporters.items():
            name = f"gpu:{urls.index(exporter['url'])}"
            text = item.get(name)
            if not isinstance(text, str):
                continue
            for gpu, reading in gpu_readings(text, exporter["gpus"]).items():
                timelines.setdefault((iid, gpu), []).append((read_at[name], reading))
    if not firsts:
        return None
    # The collector reads the exporters one after another in each sample, so without request
    # times the span covers the time in which every exporter answered, or every read when the
    # exporters answered in disjoint windows.
    start, end = span or (max(firsts.values()), min(lasts.values()))
    if start > end:
        start, end = min(firsts.values()), max(lasts.values())
    usage = gpu_usage(timelines, start, end)
    if usage is None:
        return None
    energy = usage["energy_j"]
    return usage | {
        "span_s": end - start,
        "span_source": "requests" if span else "samples",
        "samples": len(samples),
        "qualified_requests": qualified,
        "energy_per_qualified_request_j": (
            energy / qualified if energy is not None and qualified and span else None
        ),
    }


def engine_labels() -> Callable[[str], str]:
    """Labeler that names engine IDs engine-1, engine-2 and onward, in order of first appearance."""
    identities: dict[str, str] = {}

    def label(iid: str) -> str:
        if iid not in identities:
            identities[iid] = f"engine-{len(identities) + 1}"
        return identities[iid]

    return label


def anonymize_gpus(usage: dict | None, label: Callable[[str], str]) -> dict | None:
    """GPU usage with engines named by a labeler and GPUs by their position."""
    if usage is None:
        return None
    per_gpu = [
        item | {"engine": label(item["engine"]), "gpu": f"gpu-{n}"}
        for n, item in enumerate(usage["per_gpu"], 1)
    ]
    engines = {label(iid): value for iid, value in usage["engines"].items()}
    return usage | {"engines": engines, "per_gpu": per_gpu}


class EvidenceCollector:
    """Background sampler of router, engine and GPU exporter state during one benchmark point."""

    def __init__(
        self,
        config: dict,
        base: str,
        point: dict,
        directory: Path,
        headers: dict,
        slo: dict | None = None,
    ):
        self.config = config
        self.slo = slo
        self.base = base
        self.point = point
        self.directory = directory
        self.headers = headers
        self.journal = Path(config["journal_path"])
        self.interval = config["sample_interval_s"]
        self.samples: list[dict] = []
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def sample(self) -> None:
        """Record one sample of router state and of router, engine and GPU exporter metrics."""
        item: dict[str, Any] = {"at": stamp(), "monotonic": time.monotonic(), "errors": {}}
        with httpx.Client(timeout=5, trust_env=False) as client:
            for name, url, json_body in [
                ("state", self.base + "/narwhal/state", True),
                ("router_metrics", self.base + "/metrics", False),
                ("state_after", self.base + "/narwhal/state", True),
                *(
                    (f"engine:{iid}", url, False)
                    for iid, url in self.config["engine_metrics_urls"].items()
                ),
                *(
                    (f"gpu:{number}", url, False)
                    for number, url in enumerate(gpu_urls(self.config.get("gpu_metrics") or {}))
                ),
            ]:
                try:
                    response = client.get(
                        url,
                        headers=self.headers
                        if name in ("state", "router_metrics", "state_after")
                        else {},
                    )
                    response.raise_for_status()
                    item[name] = response.json() if json_body else response.text
                    if name.startswith("gpu:"):
                        item.setdefault("read_at", {})[name] = time.time()
                except (httpx.HTTPError, ValueError) as error:
                    item["errors"][name] = str(error)
        if "state_after" in item:
            item["journal_run_after"] = item.pop("state_after").get("journal_run")
        elif "state_after" in item["errors"]:
            item["journal_run_after"] = None
        self.samples.append(item)

    def gpu_usage(self, diagnostics: list[dict]) -> dict | None:
        """GPU usage of the point, over the span of its measured client records when known."""
        exporters = self.config.get("gpu_metrics") or {}
        if not exporters:
            return None
        records = Path(
            (self.slo or {})
            .get("client_records", DEFAULT_RECORDS)
            .replace("{point_dir}", str(self.directory))
            .replace("{point_id}", self.point["id"])
        )
        qualified, span = None, None
        try:
            if records.exists():
                qualified, span = measured_requests(records, self.slo)
        except ValueError as error:
            detail = str(error).replace(str(records), records.name)
            diagnostics.append(
                {"kind": "gpu_records_error", "point": self.point["id"], "error": detail}
            )
        return gpu_evidence(self.samples, exporters, span, qualified)

    def start(self) -> None:
        """Mark the journal position, digest the input files and start sampling."""
        self.start_cursor = cursor(self.journal)
        self.start_digests = {
            name: file_digest(Path(self.config[field]))
            for name, field in (("fleet", "fleet_path"), ("profiles", "profiles_path"))
        }
        self.sample()

        def loop() -> None:
            while not self.stop_event.wait(self.interval):
                self.sample()

        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def finish(self) -> dict:
        """Stop sampling, reconcile the client records with the journal and write the evidence."""
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        self.sample()
        end_cursor = cursor(self.journal)
        rows, journal_errors = read_journal(self.journal, self.start_cursor, end_cursor)
        client_path = Path(
            self.config.get("client_records", "{point_dir}/client/requests.jsonl").format_map(
                {"point_dir": str(self.directory), "point_id": self.point["id"]}
            )
        )
        client_rows = []
        client_files = {}
        if client_path.exists():
            client_text, client_files["records"] = retain_client_file(
                client_path, self.directory, "client-records.snapshot.jsonl"
            )
            for number, line in enumerate(client_text.splitlines(), 1):
                try:
                    client_rows.append(client_row(json.loads(line)))
                except ValueError:
                    journal_errors.append(
                        {"kind": "client_parse_error", "point": self.point["id"], "line": number}
                    )
            warmup = client_path.with_name("warmup.json")
            if warmup.exists():
                warmup_text, client_files["warmup"] = retain_client_file(
                    warmup, self.directory, "client-warmup.snapshot.json"
                )
                try:
                    client_rows.append(json.loads(warmup_text) | {"benchmark_warmup": True})
                except ValueError:
                    journal_errors.append({"kind": "warmup_parse_error", "point": self.point["id"]})
        else:
            journal_errors.append({"kind": "client_records_missing", "point": self.point["id"]})
        client_summary = client_path.with_name("summary.json")
        summary_text = None
        if client_summary.exists():
            summary_text, client_files["summary"] = retain_client_file(
                client_summary, self.directory, "client-summary.snapshot.json"
            )
        result = reconcile(self.point["id"], client_rows, rows, self.samples, self.interval)
        result["diagnostics"].extend(journal_errors)
        result["cursors"] = {"start": self.start_cursor, "end": end_cursor}
        result["sample_interval_s"] = self.interval
        result["point_window"] = {
            "first_sample": self.samples[0]["at"],
            "last_sample": self.samples[-1]["at"],
        }
        result["identity"] = self.config["identity"]
        end_digests = {
            name: file_digest(Path(self.config[field]))
            for name, field in (("fleet", "fleet_path"), ("profiles", "profiles_path"))
        }
        result["file_digests"] = self.start_digests | {
            f"client_{name}": item["sha256"] for name, item in client_files.items()
        }
        result["retained_client_files"] = {
            name: item["path"] for name, item in client_files.items()
        }
        for name, value in end_digests.items():
            if value != self.start_digests[name]:
                result["diagnostics"].append(
                    {"kind": "input_changed", "point": self.point["id"], "input": name}
                )
        result["workload"] = self.point["workload"]
        result["gpu"] = self.gpu_usage(result["diagnostics"])
        private_json(self.directory / "evidence.json", result)
        private_json(self.directory / "samples.json", self.samples)
        private_json(self.directory / "journal-rows.json", rows)
        safe_identity = {
            key: self.config["identity"].get(key)
            for key in (
                "narwhal_revision",
                "model_id",
                "benchmark_client_version",
                "engine_version",
                "checkpoint_revision",
                "gpu_shape",
            )
        }
        safe_identity["engine_image_sha256"] = hashlib.sha256(
            self.config["identity"]["engine_image"].encode()
        ).hexdigest()
        safe_identity["gpu_allocation_sha256"] = hashlib.sha256(
            json.dumps(self.config["identity"]["gpu_allocation"], sort_keys=True).encode()
        ).hexdigest()
        performance = {}
        if summary_text is not None:
            source = json.loads(summary_text)
            performance = {
                key: source.get(key)
                for key in (
                    "completed_rps_including_drain",
                    "completed_output_tokens_per_s_including_drain",
                    "ttft_s",
                    "tpot_s",
                    "attainment",
                )
            }
        label = engine_labels()
        shareable = {
            "point": self.point["id"],
            "identity": safe_identity,
            "file_digests": result["file_digests"],
            "workload": {
                key: self.point["workload"].get(key)
                for key in ("rate_rps", "requests", "input_tokens", "output_tokens")
            },
            "client": result["client"],
            "performance": performance,
            "journal": result["journal"],
            "counter_deltas_by_run": result["counter_deltas_by_run"],
            "role_timeline": anonymize_timeline(result["role_timeline"], label),
            "gpu": anonymize_gpus(result["gpu"], label),
            "diagnostics": [
                item
                | {
                    "targets": [
                        "engine-metrics"
                        if target.startswith("engine:")
                        else "gpu-metrics"
                        if target.startswith("gpu:")
                        else target
                        for target in item["targets"]
                    ]
                }
                if "targets" in item
                else item
                for item in result["diagnostics"]
            ],
        }
        private_json(self.directory / "summary.shareable.json", shareable)
        return result
