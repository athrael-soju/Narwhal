"""Check the witness lease against the case table of its design, on fake clocks and a fake network.

Each host reads its own clocks, offset and running at its own rate from the real time the test
advances. A passing test therefore cannot depend on two monotonic clocks agreeing. Wall clocks
matter only to the requests' signatures, which the witness refuses outside `SIGNATURE_WINDOW_S`. The
network cuts, drops or delays each router's requests to the witness. At every step `Pair.check`
asserts the property that matters: no two routers are valid at once. The standby here claims at
every probe interval, whatever its probes would find, so it presses harder than a real standby does.
"""

import argparse
import asyncio
import json
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal import cli
from narwhal.runtime import standby
from narwhal.runtime.lease import LeaseError
from narwhal.runtime.witness import (
    DEFAULT_MAX_TTL_S,
    NONCE_HEADER,
    SIGNATURE_HEADER,
    SIGNATURE_WINDOW_S,
    STARTED_FIELD,
    STARTED_REFUSAL,
    TIME_HEADER,
    Gate,
    StateFile,
    Witness,
    answer_signature,
    respond,
    signed_headers,
)
from narwhal.runtime.witness_lease import WitnessLease, check_settings, check_url
from tests import CONTROL_TOKEN

URL = "http://witness:8470"
TTL = 5.0
MARGIN = 1.0
RENEW_S = 1.0
PROBE_S = 0.25
STEP_S = 0.01


class SplitBrain(AssertionError):
    """Two routers were valid at once."""


class Real:
    """Real time, as the test advances it."""

    def __init__(self) -> None:
        self.now = 0.0


class HostClock:
    """One host's clock: `offset + rate * real time`."""

    def __init__(self, real: Real, offset: float = 0.0, rate: float = 1.0) -> None:
        self.real, self.offset, self.rate = real, offset, rate

    def __call__(self) -> float:
        return self.offset + self.rate * self.real.now


class Link:
    """One router's path to the witness, and the faults its requests meet."""

    def __init__(self) -> None:
        self.cut = False
        # The next request reaches the witness, but its reply is lost.
        self.lose_reply = False
        # The next request is held here, to be delivered later by the test.
        self.hold = False
        self.held: list[tuple[str, dict]] = []
        self.held_requests: list[httpx.Request] = []


class Network(httpx.BaseTransport):
    """Carries one router's requests to the pair's witness."""

    def __init__(self, pair: "Pair", link: Link) -> None:
        self.pair, self.link = pair, link

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        witness = self.pair.witness
        if witness is None or self.link.cut:
            raise httpx.ConnectTimeout("unreachable", request=request)
        body = json.loads(request.content) if request.content else {}
        operation = request.url.path.removeprefix("/lease").strip("/") or "read"
        if self.link.hold:
            self.link.hold = False
            self.link.held.append((operation, body))
            self.link.held_requests.append(request)
            raise httpx.ReadTimeout("held", request=request)
        headers = {
            name: request.headers.get(name, "")
            for name in (TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER)
        }
        status, payload, signature = respond(
            witness, self.pair.gate, request.method, request.url.path, headers, request.content
        )
        if self.link.lose_reply:
            self.link.lose_reply = False
            raise httpx.ReadTimeout("reply lost", request=request)
        return httpx.Response(status, content=payload, headers=signature)


class Router:
    """A router as the pair runs it: renewing while it holds the lease, else claiming."""

    def __init__(
        self, pair: "Pair", name: str, offset: float, rate: float, wall: float = 0.0
    ) -> None:
        self.name = name
        self.link = Link()
        self.alive = True
        # A renewal that failed fences the router for good, as `lease_renew_loop` does.
        self.fenced = False
        self.last_renewal: float | None = None
        self.first_valid: float | None = None
        clock = HostClock(pair.real, offset, rate)
        self.lease = WitnessLease(
            URL,
            f"{name}:8000:{name * 8}",
            pair.ttl,
            CONTROL_TOKEN,
            safety_margin_s=pair.margin,
            transport=Network(pair, self.link),
            monotonic_clock=clock,
            wall_clock=HostClock(pair.real, 1.7e9 + wall, rate),
        )

    def serving(self) -> bool:
        return self.alive and not self.fenced and self.lease.valid()


class Pair:
    """Router A, the primary, router B, its standby, and the witness W."""

    def __init__(
        self,
        directory: Path,
        *,
        clocks: dict[str, tuple[float, ...]] | None = None,
        ttl: float = TTL,
        margin: float = MARGIN,
    ) -> None:
        clocks = {"A": (0.0, 1.0), "B": (0.0, 1.0), "W": (0.0, 1.0), **(clocks or {})}
        self.ttl, self.margin = ttl, margin
        self.real = Real()
        self.witness_clock = HostClock(self.real, *clocks["W"][:2])
        wall = clocks["W"][2] if len(clocks["W"]) > 2 else 0.0
        self.gate_clock = HostClock(self.real, 1.7e9 + wall, clocks["W"][1])
        self.gate = Gate(CONTROL_TOKEN, self.gate_clock)
        self.state = StateFile(directory / "witness.json")
        self.state.save({"epoch": 0, "holder": "", "ttl_s": 0.0, "released": True})
        self.witness: Witness | None = Witness(self.state, clock=self.witness_clock)
        self.a = Router(self, "a", *clocks["A"])
        self.b = Router(self, "b", *clocks["B"])
        self.routers = (self.a, self.b)
        self._next = {self.a.name: 0.0, self.b.name: 0.0}
        self.events: list[tuple[float, str]] = []

    def start(self) -> None:
        """Let A claim the lease first, so that B shadows it."""
        self.assertion(self.a.lease.claim(), "A claims the free lease")
        self.a.last_renewal = self.real.now
        self.a.first_valid = self.real.now
        self.assertion(not self.b.lease.claim(), "B is refused while A holds the lease")

    @staticmethod
    def assertion(value: bool, what: str) -> None:
        if not value:
            raise AssertionError(what)

    def run(self, seconds: float, until: Callable[[], bool] | None = None) -> None:
        end = self.real.now + seconds
        while self.real.now < end:
            self.real.now += STEP_S
            for router in self.routers:
                self._act(router)
            self.check()
            if until is not None and until():
                return

    def _act(self, router: Router) -> None:
        if not router.alive or router.fenced or self.real.now < self._next[router.name]:
            return
        lease = router.lease
        if lease.owned:
            self._next[router.name] = self.real.now + RENEW_S
            deadline = lease._valid_until
            if lease.renew():
                if lease._valid_until != deadline:
                    router.last_renewal = self.real.now
            else:
                router.fenced = True
                self.events.append((self.real.now, f"{router.name} fenced"))
            return
        self._next[router.name] = self.real.now + PROBE_S
        try:
            if lease.claim():
                router.last_renewal = self.real.now
                self.events.append((self.real.now, f"{router.name} claimed {lease.epoch}"))
        except LeaseError:
            pass

    def check(self) -> None:
        serving = [router for router in self.routers if router.serving()]
        if len(serving) > 1:
            raise SplitBrain(f"both routers serve at {self.real.now:.2f}s: {self.events}")
        for router in serving:
            if router.first_valid is None:
                router.first_valid = self.real.now

    def kill(self, router: Router) -> None:
        router.alive = False
        self.events.append((self.real.now, f"{router.name} killed"))

    def stop_witness(self) -> None:
        self.witness = None

    def start_witness(self) -> None:
        # A new process: the gate forgets the nonces it saw.
        self.gate = Gate(CONTROL_TOKEN, self.gate_clock)
        self.witness = Witness(self.state, clock=self.witness_clock)


class CaseTableTests(unittest.TestCase):
    """One test per row of the design's case table."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)

    def pair(self, **options) -> Pair:
        pair = Pair(self.directory, **options)
        pair.start()
        pair.run(3.0)
        return pair

    def assert_takeover(self, pair: Pair, bound_s: float) -> None:
        """B serves, and within `bound_s` of A's last renewal that landed."""
        pair.run(30.0, until=lambda: pair.b.first_valid is not None)
        self.assertIsNotNone(pair.b.first_valid, pair.events)
        assert pair.a.last_renewal is not None and pair.b.first_valid is not None
        gap = pair.b.first_valid - pair.a.last_renewal
        self.assertLessEqual(gap, bound_s, pair.events)
        # Never before the witness expired A's lease.
        self.assertGreaterEqual(gap, TTL - MARGIN, pair.events)

    def test_a_killed_primary_is_replaced_once_its_lease_expires(self):
        pair = self.pair()
        pair.kill(pair.a)
        self.assert_takeover(pair, TTL + PROBE_S + STEP_S)

    def test_a_released_lease_is_taken_at_the_next_claim(self):
        pair = self.pair()
        pair.a.lease.release()
        pair.kill(pair.a)
        released = pair.real.now
        pair.run(1.0, until=lambda: pair.b.first_valid is not None)
        assert pair.b.first_valid is not None
        self.assertLessEqual(pair.b.first_valid - released, PROBE_S + STEP_S)

    def test_a_primary_cut_from_the_witness_fences_before_the_standby_takes_over(self):
        pair = self.pair()
        pair.a.link.cut = True
        self.assert_takeover(pair, TTL + PROBE_S + STEP_S)
        self.assertFalse(pair.a.serving())
        pair.a.link.cut = False
        pair.run(10.0)
        self.assertTrue(pair.b.serving())

    def test_a_standby_cut_from_the_witness_never_serves(self):
        pair = self.pair()
        pair.b.link.cut = True
        pair.run(30.0)
        self.assertTrue(pair.a.serving())
        self.assertIsNone(pair.b.first_valid)

    def test_routers_cut_from_each_other_leave_the_primary_serving(self):
        # The standby misses every probe and claims at every interval; the witness refuses.
        pair = self.pair()
        pair.run(30.0)
        self.assertTrue(pair.a.serving())
        self.assertIsNone(pair.b.first_valid)

    def test_an_isolated_primary_fences_and_the_standby_takes_over(self):
        pair = self.pair()
        pair.a.link.cut = True
        self.assert_takeover(pair, TTL + PROBE_S + STEP_S)

    def test_an_isolated_standby_never_serves(self):
        pair = self.pair()
        pair.b.link.cut = True
        pair.run(30.0)
        self.assertTrue(pair.a.serving())
        self.assertIsNone(pair.b.first_valid)

    def test_a_lost_witness_fences_the_primary_and_no_router_serves(self):
        pair = self.pair()
        pair.stop_witness()
        stopped = pair.real.now
        pair.run(30.0)
        self.assertFalse(pair.a.serving())
        self.assertIsNone(pair.b.first_valid)
        assert pair.a.last_renewal is not None
        self.assertLess(pair.a.last_renewal, stopped)

    def test_every_pair_cut_leaves_no_router_serving(self):
        pair = self.pair()
        pair.a.link.cut = pair.b.link.cut = True
        pair.run(30.0)
        self.assertFalse(pair.a.serving() or pair.b.serving())

    def test_a_witness_restarted_within_the_deadline_keeps_the_primary(self):
        pair = self.pair()
        pair.stop_witness()
        pair.run(1.5)
        pair.start_witness()
        pair.run(30.0)
        self.assertTrue(pair.a.serving())
        self.assertIsNone(pair.b.first_valid)

    def test_a_restarted_witness_keeps_a_primary_whose_clock_runs_behind(self):
        # A's wall clock reads 4.5 s behind the witness's, longer than A's deadline allows
        # without a renewal: the witness's signed refusal names its start, and A signs from it.
        pair = Pair(self.directory, clocks={"A": (0.0, 1.0, -4.5)})
        # The witness ran for a minute before the routers started, so only the restart counts.
        pair.real.now = -60.0
        pair.gate = Gate(CONTROL_TOKEN, pair.gate_clock)
        pair.real.now = 0.0
        pair.start()
        pair.run(3.0)
        pair.stop_witness()
        pair.run(0.5)
        pair.start_witness()
        # A start whose six-decimal stamp rounds down, as about a third of starts do. A request
        # stamped at that rounded time would still be signed before the start.
        started = float(f"{pair.gate.started_at:.6f}") + 3e-7
        self.assertLess(float(f"{started:.6f}"), started)
        pair.gate.started_at = started
        pair.run(30.0)
        self.assertTrue(pair.a.serving(), pair.events)
        self.assertIsNone(pair.b.first_valid)
        assert pair.witness is not None
        self.assertGreaterEqual(pair.witness.requests[("renew", "granted")], 25)

    def test_a_start_past_the_window_does_not_move_the_routers_stamp(self):
        pair = Pair(self.directory)
        lease = pair.a.lease
        refusal = {"error": STARTED_REFUSAL, STARTED_FIELD: pair.gate_clock() + 3600}

        def refuse(request: httpx.Request) -> httpx.Response:
            payload = json.dumps(refusal).encode()
            nonce = request.headers[NONCE_HEADER]
            signature = answer_signature(CONTROL_TOKEN, 401, payload, nonce)
            return httpx.Response(401, content=payload, headers={SIGNATURE_HEADER: signature})

        lease._client._transport = httpx.MockTransport(refuse)
        with self.assertRaisesRegex(LeaseError, "signed before the witness started"):
            lease.claim()
        self.assertEqual(lease._stamp_floor, 0.0)
        # An unsigned refusal is not believed at all.
        lease._client._transport = httpx.MockTransport(
            lambda request: httpx.Response(401, json=refusal)
        )
        with self.assertRaisesRegex(LeaseError, "no signature of this request"):
            lease.claim()
        self.assertEqual(lease._stamp_floor, 0.0)

    def test_a_witness_restarted_after_the_deadline_hands_over_after_one_ttl(self):
        pair = self.pair()
        pair.stop_witness()
        pair.run(10.0)
        self.assertTrue(pair.a.fenced)
        pair.start_witness()
        restarted = pair.real.now
        pair.run(30.0, until=lambda: pair.b.first_valid is not None)
        assert pair.b.first_valid is not None
        # The witness keeps A's lease one TTL from its start, as A might have renewed just
        # before the stop.
        self.assertGreaterEqual(pair.b.first_valid - restarted, TTL)
        self.assertLessEqual(pair.b.first_valid - restarted, TTL + PROBE_S + STEP_S)
        self.assertEqual(pair.b.lease.epoch, 2)

    def test_a_witness_restarted_without_its_state_grants_nothing_for_the_max_ttl(self):
        pair = self.pair()
        epoch = pair.a.lease.epoch
        pair.stop_witness()
        pair.state.path.unlink()
        pair.start_witness()
        restarted = pair.real.now
        pair.run(60.0, until=lambda: pair.b.first_valid is not None)
        assert pair.b.first_valid is not None
        self.assertTrue(pair.a.fenced)
        self.assertGreaterEqual(pair.b.first_valid - restarted, DEFAULT_MAX_TTL_S)
        # B saw A's epoch, so the witness's epoch carries on from it.
        self.assertEqual(pair.b.lease.epoch, epoch + 1)

    def test_clock_offsets_change_nothing(self):
        # Monotonic clocks hours apart, wall clocks seconds apart.
        clocks = {"A": (-7200.0, 1.0, -20.0), "B": (3600.0, 1.0, 25.0), "W": (98765.0, 1.0, 3.0)}
        for cut in (False, True):
            with self.subTest(cut=cut):
                pair = self.pair(clocks=clocks)
                if cut:
                    pair.a.link.cut = True
                else:
                    pair.kill(pair.a)
                self.assert_takeover(pair, TTL + PROBE_S + STEP_S)

    def test_a_router_whose_wall_clock_is_past_the_window_fences_and_never_serves(self):
        pair = self.pair()
        # B's clock reads a minute ahead: the witness refuses every request it signs.
        skewed = Router(pair, "b", 0.0, 1.0, wall=SIGNATURE_WINDOW_S + 30)
        pair.b = skewed
        pair.routers = (pair.a, skewed)
        with self.assertRaisesRegex(LeaseError, "synchronise the hosts' clocks"):
            skewed.lease.claim()
        pair.kill(pair.a)
        pair.run(30.0)
        self.assertIsNone(skewed.first_valid)

    def test_a_replayed_request_is_refused(self):
        pair = self.pair()
        pair.a.link.hold = True
        pair.run(RENEW_S + STEP_S)
        [request] = pair.a.link.held_requests
        pair.a.link.hold = False
        headers = {n: request.headers[n] for n in (TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER)}
        assert pair.witness is not None
        first = respond(pair.witness, pair.gate, "POST", "/lease/renew", headers, request.content)
        again = respond(pair.witness, pair.gate, "POST", "/lease/renew", headers, request.content)
        self.assertEqual((first[0], again[0]), (200, 401))
        self.assertIn(b"replay", again[1])
        # A changed body breaks the signature.
        forged = request.content.replace(b'"ttl_s": 5.0', b'"ttl_s": 30.0')
        self.assertEqual(
            respond(pair.witness, pair.gate, "POST", "/lease/renew", headers, forged)[0], 401
        )

    def test_a_restarted_witness_refuses_a_lease_change_signed_before_it_started(self):
        pair = self.pair()
        pair.a.link.hold = True
        pair.run(RENEW_S + STEP_S)
        [request] = pair.a.link.held_requests
        pair.a.link.hold = False
        headers = {n: request.headers[n] for n in (TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER)}
        assert pair.witness is not None
        first = respond(pair.witness, pair.gate, "POST", "/lease/renew", headers, request.content)
        self.assertEqual(first[0], 200)
        # The restart forgets the nonce, and the renewal is still inside the time window.
        pair.stop_witness()
        pair.start_witness()
        assert pair.witness is not None
        again = respond(pair.witness, pair.gate, "POST", "/lease/renew", headers, request.content)
        self.assertEqual(again[0], 401)
        self.assertIn(b"signed before the witness started", again[1])
        self.assertEqual(pair.witness.requests[("renew", "unauthenticated")], 1)
        # A read changes nothing and stays open, and the primary renews once its clock passes
        # the start.
        reading = signed_headers(CONTROL_TOKEN, "GET", "/lease", b"", at=pair.gate_clock())
        self.assertEqual(respond(pair.witness, pair.gate, "GET", "/lease", reading, b"")[0], 200)
        pair.run(5.0)
        self.assertTrue(pair.a.serving())
        self.assertIsNone(pair.b.first_valid)

    def test_a_forged_answer_is_not_believed(self):
        pair = Pair(self.directory)
        granted = {"epoch": 1, "holder": pair.a.lease.holder, "remaining_s": 5, "hold_s": 0}
        pair.a.lease._client._transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=granted, headers={SIGNATURE_HEADER: "sha256=" + "0" * 64}
            )
        )
        with self.assertRaisesRegex(LeaseError, "no signature of this request"):
            pair.a.lease.claim()
        self.assertFalse(pair.a.lease.owned)

    def test_clock_rates_within_the_margin_keep_one_router(self):
        # margin / (2 ttl) is 10 %. Each clock here is off by 5 % the unsafe way.
        clocks = {"A": (0.0, 0.95), "B": (0.0, 1.05), "W": (0.0, 1.05)}
        pair = self.pair(clocks=clocks)
        pair.a.link.cut = True
        pair.run(30.0, until=lambda: pair.b.first_valid is not None)
        self.assertIsNotNone(pair.b.first_valid)

    def test_clock_rates_past_the_margin_would_split_the_pair(self):
        # The check above is not vacuous: a primary clock 30 % slow outlives the witness's TTL.
        pair = self.pair(clocks={"A": (0.0, 0.7)})
        pair.a.link.cut = True
        with self.assertRaises(SplitBrain):
            pair.run(30.0)

    def test_a_lost_claim_reply_is_claimed_again_at_the_same_epoch(self):
        pair = Pair(self.directory)
        pair.a.link.lose_reply = True
        with self.assertRaises(LeaseError):
            pair.a.lease.claim()
        self.assertFalse(pair.a.lease.owned)
        self.assertFalse(pair.b.lease.claim())
        self.assertTrue(pair.a.lease.claim())
        self.assertEqual(pair.a.lease.epoch, 1)

    def test_a_primary_fenced_past_the_witness_ttl_serves_again_at_the_next_epoch(self):
        # The witness stops answering both routers for longer than the TTL. A, the holder, reads
        # the lease first once it returns: its own expired epoch. Its claim takes the next one,
        # so a later takeover by B finds A's handoff one epoch before its claim.
        pair = self.pair()
        epoch = pair.a.lease.epoch
        pair.a.link.cut = pair.b.link.cut = True
        pair.run(30.0, until=lambda: pair.a.fenced)
        pair.run(TTL + 1.0)
        pair.a.link.cut = False
        record = pair.a.lease.read()
        self.assertTrue(asyncio.run(standby._kept(pair.a.lease, epoch, record)))
        self.assertEqual(pair.a.lease.epoch, epoch + 1)
        self.assertTrue(pair.a.lease.valid())
        pair.b.link.cut = False
        self.assertFalse(pair.b.lease.claim())
        # A router that finds B's epoch leaves the lease alone.
        pair.a.lease.release()
        self.assertTrue(pair.b.lease.claim())
        record = pair.a.lease.read()
        self.assertFalse(asyncio.run(standby._kept(pair.a.lease, epoch + 1, record)))
        assert pair.witness is not None
        self.assertEqual(pair.witness.holder, pair.b.lease.holder)
        self.assertEqual(pair.witness.epoch, epoch + 2)

    def test_a_primary_fenced_inside_the_witness_ttl_keeps_its_epoch_and_a_later_one_not(self):
        # After a fence, a claim keeps the epoch while the witness still holds it, and takes the
        # next one once it expired.
        for since, kept in ((TTL - MARGIN / 2, True), (TTL + 1.0, False)):
            with self.subTest(since_last_renewal=since):
                pair = self.pair()
                epoch = pair.a.lease.epoch
                pair.b.alive = False
                pair.a.link.cut = True
                pair.run(30.0, until=lambda pair=pair: pair.a.fenced)
                self.assertTrue(pair.a.fenced)
                assert pair.a.last_renewal is not None
                pair.run(pair.a.last_renewal + since - pair.real.now)
                pair.a.link.cut = False
                self.assertTrue(pair.a.lease.claim())
                self.assertEqual(pair.a.lease.epoch == epoch, kept, pair.events)

    def test_a_lost_renewal_reply_keeps_the_last_deadline(self):
        pair = self.pair()
        before = pair.a.lease._valid_until
        pair.a.link.lose_reply = True
        self.assertTrue(pair.a.lease.renew())
        self.assertEqual(pair.a.lease._valid_until, before)
        pair.run(20.0)
        self.assertTrue(pair.a.serving())

    def test_a_renewal_delivered_after_the_takeover_is_refused(self):
        pair = self.pair()
        pair.a.link.hold = True
        pair.run(RENEW_S + STEP_S)
        self.assertEqual(len(pair.a.link.held), 1)
        pair.a.link.cut = True
        self.assert_takeover(pair, TTL + PROBE_S + STEP_S)
        operation, body = pair.a.link.held[0]
        assert pair.witness is not None
        late = getattr(pair.witness, operation)(body)
        self.assertEqual(late.status, 409)
        self.assertEqual(pair.witness.holder, pair.b.lease.holder)


class WitnessLeaseTests(unittest.TestCase):
    """The client's checks and its reading of the witness's answers."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pair = Pair(Path(folder.name))

    def test_settings_and_urls_are_checked(self):
        for ttl, margin in ((5, 0), (5, 5), (float("inf"), 1), (0, 0)):
            with self.subTest(ttl=ttl, margin=margin), self.assertRaises(ValueError):
                check_settings(ttl, margin)
        for url in ("https://w:1", "http://w", "http://w:1/lease", "http://u@w:1", "w:1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_url(url)
        self.assertEqual(check_url("http://10.0.0.3:8470/"), "http://10.0.0.3:8470")

    def test_reads_map_the_witness_view_onto_this_hosts_clock(self):
        lease = self.pair.a.lease
        self.assertIsNone(lease.read())
        lease.claim()
        self.pair.real.now += 2.0
        record = lease.read()
        assert record is not None
        self.assertEqual((record.epoch, record.holder), (1, lease.holder))
        self.assertAlmostEqual(record.expires_at - record.updated_at, TTL - 2.0)
        lease.release()
        self.pair.real.now += 40.0
        record = lease.read()
        assert record is not None
        self.assertAlmostEqual(record.updated_at - record.expires_at, 40.0)

    def test_a_witness_on_its_start_hold_reads_as_held(self):
        self.pair.state.path.unlink()
        self.pair.start_witness()
        record = self.pair.a.lease.read()
        assert record is not None
        self.assertEqual((record.epoch, record.holder), (0, ""))
        self.assertAlmostEqual(record.expires_at - record.updated_at, DEFAULT_MAX_TTL_S)

    def test_a_refusal_loses_the_lease_and_an_unanswered_renewal_keeps_it_to_the_deadline(self):
        lease = self.pair.a.lease
        lease.claim()
        self.pair.a.link.cut = True
        self.pair.real.now += TTL - MARGIN - 0.1
        self.assertTrue(lease.renew())
        self.pair.real.now += 0.2
        self.assertFalse(lease.renew())
        self.assertFalse(lease.owned)

    def test_a_wrong_token_or_a_malformed_answer_is_a_lease_error(self):
        lease = WitnessLease(
            URL,
            "c:1",
            TTL,
            "f" * 64,
            transport=Network(self.pair, Link()),
        )
        with self.assertRaisesRegex(LeaseError, "same NARWHAL_ROUTER_TOKEN"):
            lease.claim()
        broken = WitnessLease(
            URL,
            "c:1",
            TTL,
            CONTROL_TOKEN,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"epoch": -1})),
        )
        with self.assertRaises(LeaseError):
            broken.read()
        with self.assertRaises(LeaseError):
            broken.claim()
        self.assertFalse(broken.owned)

    def test_an_answer_signature_outside_ascii_is_a_lease_error(self):
        # The client reads a header byte outside ASCII as Latin-1.
        forged = WitnessLease(
            URL,
            "c:1",
            TTL,
            CONTROL_TOKEN,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"epoch": 1}, headers={SIGNATURE_HEADER: b"sha256=\xff"}
                )
            ),
        )
        for request in (forged.read, forged.claim):
            with self.subTest(request=request.__name__), self.assertRaises(LeaseError):
                request()
        self.assertFalse(forged.owned)
        forged._owned, forged._valid_until, forged.epoch = True, float("inf"), 1
        self.assertTrue(forged.renew())

    def test_a_request_signature_outside_ascii_is_refused_with_an_answer(self):
        assert self.pair.witness is not None
        headers = signed_headers(CONTROL_TOKEN, "GET", "/lease", b"", at=self.pair.gate_clock())
        headers[SIGNATURE_HEADER] = "sha256=\xff"
        witness, gate = self.pair.witness, self.pair.gate
        status, payload, _ = respond(witness, gate, "GET", "/lease", headers, b"")
        self.assertEqual(status, 401)
        self.assertIn(b"does not match the router control token", payload)

    def test_requests_time_out_well_inside_the_deadline(self):
        lease = WitnessLease(URL, "c:1", 3.0, CONTROL_TOKEN, safety_margin_s=1.0)
        self.assertEqual(lease._client.timeout.read, 0.5)


class ServeOptionsTests(unittest.TestCase):
    """`narwhal-serve --lease-url` and the first start on a witness lease."""

    def test_the_witness_excludes_the_other_leases_and_needs_a_positive_margin(self):
        for argv, message in (
            (["--lease-url", URL, "--lease-path", "/x/y"], "give one of"),
            (["--lease-url", URL, "--kubernetes-lease", "l"], "give one of"),
            (["--lease-url", "https://w:1"], "--lease-url"),
            (["--lease-url", URL, "--lease-safety-margin", "0"], "safety margin"),
        ):
            with (
                self.subTest(argv=argv),
                patch.object(cli.FleetConfig, "load"),
                patch.object(cli, "_port_in_use", return_value=None),
                patch("sys.stderr"),
                self.assertRaises(SystemExit),
                patch.object(cli.argparse.ArgumentParser, "error", side_effect=SystemExit) as error,
            ):
                try:
                    cli.serve(["--fleet", "f.json", *argv])
                finally:
                    self.assertIn(message, error.call_args.args[0])

    def test_a_first_start_follows_the_witnesss_record(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pair = Pair(Path(folder.name))
        # The first start's lease signs with this host's real clock, so A signs with it too.
        pair.gate = Gate(CONTROL_TOKEN)
        pair.a.lease._wall_clock = time.time
        args = argparse.Namespace(
            kubernetes_lease="",
            lease_url=URL,
            lease_ttl=TTL,
            lease_safety_margin=MARGIN,
            standby_max_handoff_age=30.0,
        )

        def first_start() -> bool:
            transport = Network(pair, Link())
            original = httpx.Client.__init__

            def client(self, *a, **k):
                original(self, *a, **{**k, "transport": transport})

            with (
                patch.object(httpx.Client, "__init__", client),
                patch.dict("os.environ", {"NARWHAL_ROUTER_TOKEN": CONTROL_TOKEN}),
            ):
                return cli._first_start(args)

        self.assertTrue(first_start())
        pair.a.lease.claim()
        self.assertFalse(first_start())
        pair.a.lease.release()
        pair.real.now += 10.0
        # Released 10 s ago: a standby may still take over with a fresh handoff.
        self.assertFalse(first_start())
        pair.real.now += 30.0
        self.assertTrue(first_start())
        pair.stop_witness()
        self.assertFalse(first_start())
