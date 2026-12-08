"""Tests for the capacity trial definition, router control and Prometheus series checks."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from narwhal.deployment.ssh.target import trial_run
from narwhal.deployment.ssh.trial import (
    DEFAULTS,
    SERIES,
    Definition,
    caching_problems,
    check_series,
    control,
    control_problem,
    domain_problems,
    expression,
    load,
    problems,
    prometheus,
    router_sample,
    scrapes,
    snapshot,
)
from narwhal.diagnostics.check.cli import build_parser
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV

VALID = {
    "schema": "narwhal.capacity-trial",
    "schema_version": 1,
    "input_tokens": 512,
    "output_tokens": 64,
    "seed": 0,
    "requests": 100,
    "rates_rps": [0.5, 1.0],
    "ttft_s": 2.0,
    "tpot_s": 0.1,
    "attainment": 0.9,
}


def load_definition(**fields):
    """Valid trial definition with the given fields changed."""
    document = {**VALID, **fields}
    return Definition(**{k: v for k, v in document.items() if not k.startswith("schema")})


def test_load_reads_a_definition_and_fills_the_defaults(trial_file):
    found = load(trial_file().path)

    assert found == Definition(512, 64, 0, 100, (0.5, 1.0), 2.0, 0.1, 0.9, **DEFAULTS)


def test_load_reads_a_snapshot_without_reading_the_file_again(trial_file):
    taken = trial_file(max_inflight=8)
    taken.path.unlink()

    assert load(taken).max_inflight == 8


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"extra": 1}, "unknown fields extra"),
        ({"seed": None}, "set seed$"),
        ({"input_tokens": 0}, "set input_tokens to an integer of at least 1"),
        ({"requests": True}, "set requests to an integer"),
        ({"max_inflight": 1.5}, "set max_inflight to an integer"),
        ({"ttft_s": 0}, "set ttft_s to a positive number"),
        ({"timeout_s": float("inf")}, "set timeout_s to a positive number"),
        ({"attainment": 1.5}, "set attainment to a fraction"),
        ({"rates_rps": [1.0, 1.0]}, "set rates_rps"),
        ({"rates_rps": []}, "set rates_rps"),
        ({"rates_rps": "1"}, "set rates_rps"),
        ({"schema": "narwhal.other"}, "schema"),
    ],
    ids=[
        "unknown",
        "missing",
        "too-small",
        "boolean",
        "fraction",
        "zero-seconds",
        "infinite",
        "attainment",
        "not-increasing",
        "no-rates",
        "not-a-list",
        "schema",
    ],
)
def test_problems_name_each_invalid_field(change, named):
    document = {k: v for k, v in {**VALID, **change}.items() if v is not None}

    assert any(re.search(named, problem) for problem in problems(document))


def test_a_valid_definition_has_no_problems():
    assert problems(VALID) == []


def test_load_names_the_file_and_every_problem(trial_file):
    taken = trial_file(seed=-1, ttft_s=-1)

    with pytest.raises(ValueError, match=f"--trial {taken.path}: set seed.*; set ttft_s"):
        load(taken)


def test_load_refuses_a_file_that_is_no_json(tmp_path):
    path = tmp_path / "trial.json"
    path.write_text("{")

    with pytest.raises(ValueError, match=f"--trial {path}"):
        load(path)


@pytest.mark.parametrize("kind", ["missing", "symlink"])
def test_snapshot_refuses_a_missing_file_or_a_symbolic_link(tmp_path, kind):
    path = tmp_path / "trial.json"
    if kind == "symlink":
        (tmp_path / "real.json").write_text("{}")
        path.symlink_to(tmp_path / "real.json")

    with pytest.raises(ValueError, match=f"--trial {path}"):
        snapshot(path)


def test_caching_problems_name_each_engine_without_prefix_caching_off():
    checked = {
        "engine-2": {},
        "engine-1": {"prefix_caching": True},
        "engine-3": {"prefix_caching": False},
    }

    found = caching_problems(checked)

    assert [problem.split(":")[0] for problem in found] == ["engine-1", "engine-2"]
    assert "prefix_caching true" in found[0]
    assert "no prefix_caching" in found[1]


def test_domain_problems_name_each_value_outside_an_engines_profile():
    definition = load_definition(input_tokens=5000, output_tokens=600)
    rows = [
        {
            "iid": "e1",
            "prefill_min_tokens": 100,
            "prefill_max_tokens": 4096,
            "decode_min_output_tokens": 1,
            "decode_max_output_tokens": 512,
            "decode_max_kv_tokens": 4000,
        },
        {"iid": "e2"},
    ]

    found = domain_problems(definition, rows)

    assert found == [
        "e1: input_tokens 5000 is outside the profiled 100 to 4096",
        "e1: output_tokens 600 is outside the profiled 1 to 512",
        "e1: one request's 5600 tokens exceed the profiled 4000 resident KV tokens",
    ]


def test_domain_problems_refuse_an_empty_profile_store():
    assert domain_problems(load_definition(), []) == ["the profile store holds no profiles"]


TOKEN = "ab" * 32


def router(state, metrics="narwhal_served_total 1\n", after=None):
    """Client of a fake router that returns the given state, metrics and second state."""
    reads = iter([state, after if after is not None else state])

    def handle(request):
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401)
        if request.url.path == "/metrics":
            return httpx.Response(200, text=metrics) if metrics else httpx.Response(503)
        found = next(reads)
        return httpx.Response(200, json=found) if found else httpx.Response(500)

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_router_sample_reads_the_state_metrics_and_lease_again():
    state = {"journal_run": "r1", "ha": {"role": "active", "epoch": 3, "holder": "node-1"}}

    with router(state) as client:
        item = router_sample(client, "http://router", TOKEN)

    assert item["state"] == state
    assert item["router_metrics"] == "narwhal_served_total 1\n"
    assert (item["journal_run_after"], item["ha_after"]) == ("r1", state["ha"])
    assert item["errors"] == {}


def test_router_sample_records_each_read_that_failed():
    with router({"journal_run": "r1"}, metrics="", after={}) as client:
        item = router_sample(client, "http://router", TOKEN)

    assert set(item["errors"]) == {"router_metrics", "state_after"}
    assert item["journal_run_after"] is None


def held(name, role="active", epoch=1, holder="h"):
    """Router sample whose lease is steady across both state reads."""
    lease = {"role": role, "epoch": epoch, "holder": holder}
    return {"router": name, "state": {"ha": lease}, "ha_after": lease}


def test_control_names_the_one_router_that_held_the_lease():
    found = control([held("node-1"), held("node-3", role="standby")])

    assert found == ({"router": "node-1", "epoch": 1, "holder": "h"}, "")


def test_a_single_router_without_fencing_holds_control_at_epoch_zero():
    sample = {"router": "node-1", "state": {}, "ha_after": {}}

    assert control([sample]) == ({"router": "node-1", "epoch": 0, "holder": None}, "")


@pytest.mark.parametrize(
    ("samples", "named"),
    [
        ([held("node-1"), held("node-3")], "node-1 and node-3 reported control"),
        ([held("node-1", role="standby")], "no router reported control"),
        ([{"router": "node-1", "state": {}}], "node-1's state could not be read"),
        (
            [{**held("node-1"), "ha_after": {"role": "active", "epoch": 2, "holder": "h"}}],
            "node-1's lease changed",
        ),
    ],
    ids=["two-active", "none-active", "unread", "lease-changed"],
)
def test_control_refuses_a_round_without_one_steady_holder(samples, named):
    found, problem = control(samples)

    assert found is None
    assert named in problem


@pytest.mark.parametrize(
    ("after", "named"),
    [
        ({"router": "node-3", "epoch": 2, "holder": "x"}, "control moved from node-1"),
        ({"router": "node-1", "epoch": 2, "holder": "h"}, "node-1 took the lease again"),
        ({"router": "node-1", "epoch": 1, "holder": "h"}, ""),
    ],
    ids=["moved", "retaken", "steady"],
)
def test_control_problem_names_a_change_of_control_between_rounds(after, named):
    found = control_problem({"router": "node-1", "epoch": 1, "holder": "h"}, after)

    assert found.startswith(named)
    assert bool(found) == bool(named)


def prometheus_client(body):
    """Client of a fake Prometheus that answers every query with one body."""
    return httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    )


def test_a_prometheus_query_returns_the_vector_samples():
    result = [{"metric": {"iid": "e1"}, "value": [0, "1"]}]
    body = {"status": "success", "data": {"resultType": "vector", "result": result}}

    with prometheus_client(body) as client:
        assert prometheus("http://prom", client)("up") == result


@pytest.mark.parametrize(
    "body",
    [
        {"status": "error", "error": "bad query"},
        {"status": "success", "data": {"resultType": "matrix", "result": []}},
    ],
    ids=["error", "matrix"],
)
def test_a_prometheus_query_refuses_an_answer_that_holds_no_vector(body):
    with prometheus_client(body) as client, pytest.raises(ValueError, match="for up"):
        prometheus("http://prom", client)("up")


def test_scrapes_count_one_less_than_the_scrapes_a_window_spans():
    assert (scrapes(60), scrapes(5), scrapes(60, 10)) == (11, 1, 5)


@pytest.mark.parametrize(
    "series", SERIES, ids=lambda series: f"{series.name}-{series.meaning[:20]}"
)
def test_each_series_expression_is_scoped_to_the_fleet_and_window(series):
    text = expression(series, "first-fleet", 120)

    assert 'fleet="first-fleet"' in text
    assert [token for token in ("@", "<<", "$") if token in text] == []


def answers(iids, missing=()):
    """Fake query function in which each series shows every engine except the missing ones."""

    def query(text):
        if "by (iid)" in text:
            return [
                {"metric": {"iid": iid}, "value": [0, "1"]} for iid in iids if iid not in missing
            ]
        if "by (role)" in text:
            return [{"metric": {"role": role}, "value": [0, "1"]} for role in ("prefill", "decode")]
        return [{"metric": {}, "value": [0, "1"]}]

    return query


def test_check_series_passes_when_every_series_shows_every_engine():
    rows, found = check_series(answers(["e1", "e2"]), "first-fleet", 120, ["e1", "e2"])

    assert found == []
    assert [row["series"] for row in rows] == [series.name for series in SERIES]
    assert all(row["passed"] for row in rows)


def test_check_series_names_each_engine_a_series_misses():
    rows, found = check_series(answers(["e1", "e2"], missing=["e2"]), "f", 120, ["e1", "e2"])

    assert found == [
        "engine: not shown for e2: " + SERIES[0].meaning,
        "role: not shown for e2: " + SERIES[5].meaning,
    ]
    assert [row["passed"] for row in rows].count(False) == 2


def test_check_series_names_the_fleet_for_a_fleet_wide_series():
    def query(text):
        return [] if "narwhal_served_total" in text else answers(["e1"])(text)

    _, found = check_series(query, "f", 120, ["e1"])

    assert found == ["request: not shown for the fleet: the routers served requests"]


@pytest.mark.parametrize(
    ("fleet", "backend"),
    [({"engine": {"backend": "trtllm"}}, "trtllm"), ({"engine": {}}, "vllm"), ({}, "vllm")],
)
def test_the_load_client_takes_the_backend_of_the_fleet(fleet, backend):
    assert trial_run.fleet_backend(fleet) == backend


def test_the_load_client_gets_the_router_token_of_the_deployment(monkeypatch):
    monkeypatch.delenv(ROUTER_TOKEN_ENV, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")

    found = trial_run.client_environment({ROUTER_TOKEN_ENV: "token", "OTHER": "x"})

    assert (found[ROUTER_TOKEN_ENV], found["PATH"], "OTHER" in found) == (
        "token",
        "/usr/bin",
        False,
    )


@pytest.mark.parametrize(
    ("files", "found"),
    [
        pytest.param({"journal.jsonl.1": ["a1"], "journal.jsonl": ["a2"]}, ["a1", "a2"],
                     id="rotated-during-the-run"),
        pytest.param({"journal.jsonl": ["a2"]}, ["a2"], id="not-rotated"),
        pytest.param({"journal.jsonl": ["b1"]}, [], id="no-rows-of-the-run"),
    ],
)  # fmt: skip
def test_the_trial_reads_the_rows_of_its_run_across_a_rotated_journal(tmp_path, files, found):
    for name, requests in files.items():
        lines = [json.dumps({"run": request[0], "request": request}) for request in requests]
        (tmp_path / name).write_text("".join(line + "\n" for line in lines))

    command = trial_run.journal_rows_command(str(tmp_path / "journal.jsonl"), '"run": "a"')
    output = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=True)

    assert [json.loads(line)["request"] for line in output.stdout.splitlines()] == found


def journal_file(path, requests):
    lines = [json.dumps({"schema": "meta"})]
    lines += [json.dumps({"run": request[0], "request": request}) for request in requests]
    path.write_text("".join(line + "\n" for line in lines))


@pytest.mark.parametrize(
    ("files", "rotated"),
    [
        pytest.param({"journal.jsonl.1": ["a3"], "journal.jsonl": ["a4"]}, True,
                     id="rotated-twice-during-the-run"),
        pytest.param({"journal.jsonl.1": ["b1", "a1"], "journal.jsonl": ["a2"]}, False,
                     id="rotated-once-during-the-run"),
        pytest.param({"journal.jsonl": ["b1", "a1"]}, False, id="not-rotated"),
        pytest.param({"journal.jsonl": ["a1", "a2"]}, False, id="first-rows-of-a-new-journal"),
    ],
)  # fmt: skip
def test_the_trial_marks_a_run_whose_first_rows_were_rotated_away(tmp_path, files, rotated):
    for name, requests in files.items():
        journal_file(tmp_path / name, requests)

    command = trial_run.journal_rows_command(str(tmp_path / "journal.jsonl"), '"run": "a"')
    output = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=True)

    rows = [json.loads(line) for line in output.stdout.splitlines()]
    assert any(row.get("journal_rotated_out") for row in rows) is rotated


@pytest.mark.parametrize("missing", ["journal.jsonl", "journal.jsonl.1"])
def test_the_trial_fails_to_read_an_unreadable_journal_file(tmp_path, missing):
    for name in {"journal.jsonl", "journal.jsonl.1"} - {missing}:
        journal_file(tmp_path / name, ["a1"])
    if missing == "journal.jsonl.1":
        journal_file(tmp_path / missing, ["a1"])
        (tmp_path / missing).chmod(0)
    command = trial_run.journal_rows_command(str(tmp_path / "journal.jsonl"), "a")

    assert subprocess.run(["sh", "-c", command], check=False).returncode != 0


def test_reconcile_names_a_journal_rotated_out_instead_of_a_count_mismatch():
    client = [{"client_rid": f"r{index}", "outcome": "completed"} for index in range(3)]
    journal = [
        {"client_rid": "r2", "terminal": "completed", "run": "x"},
        {"journal_rotated_out": True},
    ]

    found = trial_run.reconcile("p", client, journal, [], 1.0)

    assert [item["kind"] for item in found["diagnostics"]] == ["journal_rotated_out"]


def test_the_output_check_accepts_the_options_of_the_trial():
    command = trial_run.output_check_command("runs/my fleet.json", "http://r:8000", "runs/j.jsonl")

    program, *options = shlex.split(command)
    args = build_parser().parse_args(options)

    assert program == "narwhal-check"
    assert (args.check_output, args.fleet, args.router_url, args.journal) == (
        True,
        "runs/my fleet.json",
        "http://r:8000",
        Path("runs/j.jsonl"),
    )


@pytest.mark.parametrize("started", [{}, {"journal": None}])
def test_the_trial_names_a_router_without_a_journal_path(tmp_path, started):
    (tmp_path / "router.json").write_text(json.dumps(started))
    context = SimpleNamespace(outputs=lambda stage, router: tmp_path)

    with pytest.raises(ValueError, match=r"router-start\[node-3\] recorded no journal path"):
        trial_run.journal_path(context, "node-3")  # type: ignore[arg-type]
