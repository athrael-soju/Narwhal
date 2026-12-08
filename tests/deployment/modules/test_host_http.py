"""Tests for the HTTP checks run on a host."""

from __future__ import annotations

import json
import threading
import time

import pytest
from prometheus_client.samples import Sample

from narwhal.deployment import host_http, remote
from narwhal.fleet import actions
from narwhal.observability.metrics import families
from narwhal.runtime import witness

from .conftest import Answer

BASE = "http://10.0.0.1:8000"
OTHER = "http://10.0.0.2:8000"
TOKEN = "ab" * 32


class Clock:
    """Fake clock, advanced by sleeping."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Fake clock behind time.monotonic and time.sleep."""
    found = Clock()
    monkeypatch.setattr(time, "monotonic", lambda: found.now)
    monkeypatch.setattr(time, "sleep", found.sleep)
    return found


def test_status_prints_the_answer_or_zero_when_nothing_answers(web, capsys):
    web.add(f"{BASE}/ready", Answer(503))

    host_http.status(f"{BASE}/ready")
    host_http.status(f"{OTHER}/ready")

    assert capsys.readouterr().out.split() == ["503", "0"]


def test_wait_returns_once_the_route_answers_200(web, clock):
    answers = iter([Answer(503), Answer(200)])
    web.add(f"{BASE}/health", lambda url, headers: next(answers))

    assert host_http.wait(f"{BASE}/health", 5) == 0


def test_wait_fails_naming_the_route_after_the_deadline(web, clock, capsys):
    assert host_http.wait(f"{BASE}/health", 3) == 1
    assert f"{BASE}/health did not answer HTTP 200 within 3 seconds" in capsys.readouterr().err


def authorization(web, url: str) -> str | None:
    """Authorization header of the last request to a URL."""
    [*_, sent] = [headers for found, headers in web.requests if found == url]
    return {name.lower(): value for name, value in sent.items()}.get("authorization")


def ready(controls: bool) -> Answer:
    """Response of /ready from a router that controls the fleet or does not."""
    return Answer(503, json.dumps({"status": "not_ready", "controls_fleet": controls}).encode())


@pytest.mark.parametrize(
    ("answers", "status", "out", "err"),
    [
        pytest.param({BASE: False, OTHER: True}, 0, OTHER, "", id="one"),
        pytest.param({BASE: True, OTHER: True}, 1, "", "all report controls_fleet", id="two"),
        pytest.param({BASE: False}, 1, "", f"{OTHER} answered nothing", id="none"),
    ],
)
def test_control_finds_the_one_router_that_controls_the_fleet(
    web, clock, capsys, answers, status, out, err
):
    for base, controls in answers.items():
        web.add(base + "/ready", ready(controls))

    assert host_http.control(2, [BASE, OTHER]) == status

    found = capsys.readouterr()
    assert found.out.strip() == out
    assert err in found.err
    assert all(authorization(web, url) is None for url, _ in web.requests)


@pytest.mark.parametrize(
    ("answer", "out"),
    [(ready(True), "true"), (ready(False), "false"), (Answer(200, b"[]"), "false")],
    ids=["controls", "standby", "not-json-object"],
)
def test_controls_reads_controls_fleet_from_ready(web, capsys, answer, out):
    web.add(f"{BASE}/ready", answer)

    assert host_http.main(["controls", BASE]) == 0
    assert capsys.readouterr().out.strip() == out


def test_responses_keeps_each_answer_and_names_the_routes_that_failed(web, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    for name, path in host_http.ROUTES:
        web.add(BASE + path, Answer(200, name.encode()))
    web.add(f"{BASE}/narwhal/state", Answer(503, b"standby"))
    web.add(f"{BASE}/v1/completions", Answer(200, b"{}"))

    status = host_http.responses(BASE, '{"prompt": "hi"}')

    out, err = capsys.readouterr()
    assert status == 1
    assert remote.files(out)["state.json"] == b"standby"
    assert remote.files(out)["completion.json"] == b"{}"
    assert "/narwhal/state answered HTTP 503" in err
    assert authorization(web, f"{BASE}/metrics") == f"Bearer {TOKEN}"


def test_responses_of_a_load_balancer_keep_the_serving_routes(web, capsys):
    web.add(f"{BASE}/health", b"{}")
    web.add(f"{BASE}/ready", b"{}")

    assert host_http.responses(BASE, None, serving=True) == 0
    assert set(remote.files(capsys.readouterr().out)) == {"health.json", "ready.json"}


def scrape(count: float, ttft: float, upstream: float, waits: float) -> list[Sample]:
    """Metric samples of the TTFT, prefill upstream and queue wait counters of a router."""
    return families.samples(
        f"narwhal_ttft_seconds_count {count}\n"
        f"narwhal_ttft_seconds_sum {ttft}\n"
        f'narwhal_upstream_seconds_total{{phase="prefill"}} {upstream}\n'
        f'narwhal_queue_wait_seconds_sum{{stage="admission"}} {waits}\n'
        f'narwhal_queue_wait_seconds_sum{{stage="prefill"}} {waits}\n'
    )


def test_overhead_terms_give_the_router_time_per_first_token():
    terms = host_http.overhead_terms(scrape(10, 5, 3, 0.5), scrape(14, 7, 4, 0.7))

    assert terms["requests"] == 4
    assert terms["overhead_seconds"] == pytest.approx((2 - 1 - 0.4) / 4)


def test_overhead_terms_refuse_counters_that_went_back():
    with pytest.raises(host_http.CounterReset, match="requests"):
        host_http.overhead_terms(scrape(10, 5, 3, 0.5), scrape(2, 6, 4, 0.6))


class Router:
    """Fake router that counts completions in its TTFT metrics."""

    def __init__(self, ttft: float, status: int = 200, counts: bool = True) -> None:
        self.ttft, self.status, self.counts = ttft, status, counts
        self.requests = 0
        self.lock = threading.Lock()

    def complete(self, url: str, headers: dict) -> Answer:
        """Count a completion and answer it."""
        with self.lock:
            self.requests += self.counts
        return Answer(self.status, b"{}")

    def metrics(self, url: str, headers: dict) -> Answer:
        """Answer the TTFT count and sum of the completions so far."""
        n = self.requests
        text = f"narwhal_ttft_seconds_count {n}\nnarwhal_ttft_seconds_sum {n * self.ttft}\n"
        return Answer(200, text.encode())


@pytest.mark.parametrize(
    ("router", "limit", "problem"),
    [
        pytest.param(Router(0.05), 0.1, None, id="within"),
        pytest.param(Router(0.05), 0.01, "exceeds NARWHAL_ROUTER_OVERHEAD_S", id="over"),
        pytest.param(
            Router(0.05, status=500), 0.1, "4 of 4 measurement requests failed", id="failed"
        ),
        pytest.param(Router(0.05, counts=False), 0.1, "counters reset in 3", id="uncounted"),
    ],
)
def test_overhead_reports_the_median_window_against_the_limit(
    web, monkeypatch, capsys, router, limit, problem
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    web.add(f"{BASE}/v1/completions", router.complete)
    web.add(f"{BASE}/metrics", router.metrics)

    status = host_http.overhead(BASE, "{}", 4, 2, limit, rounds=3, warmup=1)

    result = json.loads(remote.files(capsys.readouterr().out)["overhead.json"])
    assert status == 0
    assert authorization(web, f"{BASE}/metrics") == f"Bearer {TOKEN}"
    assert result["problem"] == problem or problem in result["problem"]
    if problem is None:
        assert result["overhead_seconds"] == pytest.approx(0.05)
        assert len(result["rounds"]) == 3


def test_readmit_waits_while_the_router_recovers_the_whole_fleet(monkeypatch, capsys):
    wave = {"wave_id": "wave-1", "state": "blocked", "restart_required": False}
    back = {"state": "active", "accepts_new": True}
    answers = iter(
        [
            {"wave": {"active": True, "id": "wave-1"}, "engines": {"p0": wave, "d0": wave}},
            {"wave": {}, "engines": {"p0": back, "d0": back}, "process_starts": {"p0": 2.0}},
        ]
    )

    async def lifecycle(client, deadline):
        return next(answers)

    async def sleep(seconds):
        pass

    monkeypatch.setattr(actions, "lifecycle", lifecycle)
    monkeypatch.setattr(host_http.asyncio, "sleep", sleep)
    monkeypatch.setattr(host_http, "read_token", lambda: TOKEN)

    assert host_http.readmit(BASE, ["p0=1.0"], 60) == 0


def lease(body: dict, status: int = 200, signed: bool = True):
    """Route that answers a lease with the signature of the witness."""
    data = json.dumps(body).encode()

    def answer(url: str, headers: dict) -> Answer:
        nonce = {k.lower(): v for k, v in headers.items()}[witness.NONCE_HEADER.lower()]
        signature = witness.answer_signature(TOKEN, status, data, nonce)
        return Answer(status, data, {witness.SIGNATURE_HEADER: signature} if signed else {})

    return answer


@pytest.mark.parametrize(
    ("epoch", "holder"), [(4, "router-a"), (0, None)], ids=["held", "never-held"]
)
def test_witness_prints_the_signed_lease(web, monkeypatch, capsys, epoch, holder):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    body = {"holder": "router-a", "epoch": epoch, "remaining_s": 2.0, "hold_s": 5.0}
    web.add(f"{BASE}/lease", lease(body))

    assert host_http.witness(BASE) == 0

    found = json.loads(capsys.readouterr().out)
    assert (found["holder"], found["epoch"], found["hold_s"]) == (holder, epoch, 5.0)
    assert found["expires_at"] == pytest.approx(found["now"] + 2.0)


@pytest.mark.parametrize(
    ("route", "named"),
    [
        (lease({}, signed=False), "without the witness's signature"),
        (lease({"detail": "replay"}, status=409), "answered HTTP 409"),
    ],
    ids=["unsigned", "refused"],
)
def test_witness_fails_on_an_unsigned_or_refused_answer(web, monkeypatch, capsys, route, named):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    web.add(f"{BASE}/lease", route)

    assert host_http.witness(BASE) == 1
    assert named in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["witness", BASE], "NARWHAL_ROUTER_TOKEN"),
        (["fleet", "--request", "{", BASE], "Expecting"),
    ],
    ids=["no-token", "bad-request"],
)
def test_main_fails_with_a_host_cause(monkeypatch, capsys, argv, named):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)

    assert host_http.main(argv) == 1

    err = capsys.readouterr().err
    assert err.startswith(host_http.CAUSE)
    assert named in err


def test_main_runs_the_named_check(web, capsys):
    web.add(f"{BASE}/ready", Answer(200))

    assert host_http.main(["status", f"{BASE}/ready"]) == 0
    assert capsys.readouterr().out.strip() == "200"
