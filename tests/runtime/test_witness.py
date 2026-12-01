"""Tests of `narwhal-witness`.

They cover its compare-and-swap, its state file, its start holds, its limits and its HTTP routes.
"""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.contracts import WITNESS, versioned
from narwhal.runtime import witness as w
from narwhal.runtime.witness import StateError, StateFile, Witness, WitnessServer
from tests import CONTROL_TOKEN


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class CountingState(StateFile):
    """A state file that counts its writes and can be made to fail them."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.saves = 0
        self.fail = False

    def save(self, record):
        if self.fail:
            raise StateError("disk full")
        self.saves += 1
        super().save(record)


def acquire(holder, ttl=5.0, after=0):
    return {"holder": holder, "ttl_s": ttl, "after_epoch": after}


def renew(holder, epoch, ttl=5.0):
    return {"holder": holder, "epoch": epoch, "ttl_s": ttl}


class WitnessTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "witness.json"
        self.clock = Clock()
        # A witness that ran before, with no lease granted, starts without a hold.
        StateFile(self.path).save({"epoch": 0, "holder": "", "ttl_s": 0.0, "released": True})
        self.state = CountingState(self.path)
        self.witness = Witness(self.state, clock=self.clock)

    def restart(self):
        self.state = CountingState(self.path)
        self.witness = Witness(self.state, clock=self.clock)
        return self.witness

    def test_one_acquisition_wins_and_each_new_holder_advances_the_epoch(self):
        first = self.witness.acquire(acquire("a:1"))
        self.assertEqual((first.status, first.body["epoch"]), (200, 1))
        refused = self.witness.acquire(acquire("b:1"))
        self.assertEqual((refused.status, refused.body["holder"]), (409, "a:1"))
        self.clock.now += 5.0
        second = self.witness.acquire(acquire("b:1"))
        self.assertEqual((second.status, second.body["epoch"]), (200, 2))

    def test_concurrent_acquisitions_grant_exactly_one(self):
        results = []
        barrier = threading.Barrier(16)

        def contend(index):
            barrier.wait()
            results.append(self.witness.acquire(acquire(f"r{index}:x")).status)

        threads = [threading.Thread(target=contend, args=(i,)) for i in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [200] + [409] * 15)
        self.assertEqual(self.witness.epoch, 1)

    def test_the_holder_reclaims_its_own_lease_at_the_same_epoch(self):
        self.witness.acquire(acquire("a:1"))
        again = self.witness.acquire(acquire("a:1"))
        self.assertEqual((again.status, again.body["epoch"]), (200, 1))
        self.assertEqual(self.state.saves, 1)

    def test_after_epoch_keeps_the_epoch_from_going_back(self):
        granted = self.witness.acquire(acquire("a:1", after=7))
        self.assertEqual(granted.body["epoch"], 8)

    def test_renewal_extends_only_the_unexpired_lease_of_its_holder_and_epoch(self):
        self.witness.acquire(acquire("a:1"))
        self.clock.now += 4.0
        self.assertEqual(self.witness.renew(renew("a:1", 1)).status, 200)
        self.clock.now += 4.0
        # Renewed 4 s ago with a 5 s TTL: still a's.
        self.assertEqual(self.witness.acquire(acquire("b:1")).status, 409)
        self.assertEqual(self.witness.renew(renew("a:1", 2)).status, 409)
        self.assertEqual(self.witness.renew(renew("b:1", 1)).status, 409)
        self.assertEqual(self.witness.renew(renew("a:1", 1, ttl=9.0)).status, 409)
        self.clock.now += 1.0
        expired = self.witness.renew(renew("a:1", 1))
        self.assertEqual(expired.status, 409)
        self.assertIn("not this holder's epoch", expired.body["error"])

    def test_renewals_write_nothing_and_acquisitions_and_releases_write_first(self):
        self.witness.acquire(acquire("a:1"))
        for _ in range(5):
            self.witness.renew(renew("a:1", 1))
        self.assertEqual(self.state.saves, 1)
        self.witness.release({"holder": "a:1", "epoch": 1})
        self.assertEqual(self.state.saves, 2)
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["schema"], "narwhal.witness-lease")
        self.assertEqual((stored["epoch"], stored["holder"], stored["released"]), (1, "a:1", True))

    def test_the_state_file_is_synced_before_and_after_its_rename(self):
        synced = []
        real_fsync = os.fsync
        real_replace = os.replace

        def fsync(descriptor):
            synced.append("fsync")
            real_fsync(descriptor)

        def replace(source, target):
            synced.append("rename")
            real_replace(source, target)

        with patch.object(w.os, "fsync", fsync), patch.object(w.os, "replace", replace):
            self.witness.acquire(acquire("a:1"))
        self.assertEqual(synced, ["fsync", "rename", "fsync"])
        self.assertEqual(oct(self.path.stat().st_mode & 0o777), "0o600")

    def test_a_failed_write_refuses_the_acquisition_and_changes_nothing(self):
        self.state.fail = True
        answer = self.witness.acquire(acquire("a:1"))
        self.assertEqual(answer.status, 503)
        self.assertEqual((self.witness.epoch, self.witness.holder), (0, ""))
        self.state.fail = False
        self.assertEqual(self.witness.acquire(acquire("b:1")).body["epoch"], 1)

    def test_a_failed_release_write_leaves_the_lease_to_expire(self):
        self.witness.acquire(acquire("a:1"))
        self.state.fail = True
        self.assertEqual(self.witness.release({"holder": "a:1", "epoch": 1}).status, 503)
        self.assertEqual(self.witness.acquire(acquire("b:1")).status, 409)
        self.clock.now += 5.0
        self.state.fail = False
        self.assertEqual(self.witness.acquire(acquire("b:1")).status, 200)

    def test_release_frees_only_its_own_epoch(self):
        self.witness.acquire(acquire("a:1"))
        self.assertEqual(self.witness.release({"holder": "b:1", "epoch": 1}).status, 409)
        self.assertEqual(self.witness.release({"holder": "a:1", "epoch": 2}).status, 409)
        self.assertEqual(self.witness.release({"holder": "a:1", "epoch": 1}).status, 200)
        granted = self.witness.acquire(acquire("b:1"))
        self.assertEqual((granted.status, granted.body["epoch"]), (200, 2))

    def test_a_restart_keeps_the_holders_lease_for_its_ttl_and_lets_it_renew(self):
        self.witness.acquire(acquire("a:1"))
        self.clock.now += 100.0
        witness = self.restart()
        self.assertEqual(witness.read().body["remaining_s"], 5.0)
        self.assertEqual(witness.acquire(acquire("b:1")).status, 409)
        self.assertEqual(witness.renew(renew("a:1", 1)).status, 200)
        self.clock.now += 5.0
        self.assertEqual(witness.acquire(acquire("b:1")).body["epoch"], 2)

    def test_a_restart_after_a_release_holds_nothing(self):
        self.witness.acquire(acquire("a:1"))
        self.witness.release({"holder": "a:1", "epoch": 1})
        witness = self.restart()
        self.assertEqual(witness.acquire(acquire("b:1")).body["epoch"], 2)

    def test_a_start_without_state_grants_nothing_for_the_max_ttl(self):
        self.witness.acquire(acquire("a:1", after=4))
        self.path.unlink()
        witness = self.restart()
        self.assertEqual(witness.read().body["hold_s"], w.DEFAULT_MAX_TTL_S)
        # The holder's renewal is refused too, because the restarted witness does not know its
        # epoch.
        self.assertEqual(witness.renew(renew("a:1", 5)).status, 409)
        held = witness.acquire(acquire("b:1", after=5))
        self.assertEqual(held.status, 409)
        self.assertIn("without its state", held.body["error"])
        # A restart during the hold holds again: nothing was written.
        self.assertFalse(self.path.exists())
        self.clock.now += w.DEFAULT_MAX_TTL_S - 1
        witness = self.restart()
        self.clock.now += w.DEFAULT_MAX_TTL_S - 1
        self.assertEqual(witness.acquire(acquire("b:1", after=5)).status, 409)
        self.clock.now += 1
        granted = witness.acquire(acquire("b:1", after=5))
        self.assertEqual((granted.status, granted.body["epoch"]), (200, 6))

    def test_a_malformed_or_foreign_state_file_stops_the_start(self):
        for content in (
            "{",
            json.dumps({"schema": "narwhal.router-lease", "schema_version": 1}),
            json.dumps(versioned(WITNESS, {"epoch": -1, "holder": "", "ttl_s": 0, "released": 1})),
        ):
            with self.subTest(content=content):
                self.path.write_text(content)
                with self.assertRaises(StateError):
                    self.restart()

    def test_requests_outside_the_limits_are_invalid(self):
        for body in (
            {"holder": "", "ttl_s": 5},
            {"holder": "x" * (w.HOLDER_LIMIT + 1), "ttl_s": 5},
            {"holder": "a", "ttl_s": w.DEFAULT_MAX_TTL_S + 1},
            {"holder": "a", "ttl_s": float("nan")},
            {"holder": "a", "ttl_s": True},
            {"holder": "a", "ttl_s": 5, "after_epoch": -1},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.witness.acquire(body).status, 400)
        self.assertEqual(self.witness.renew({"holder": "a", "ttl_s": 5, "epoch": 0}).status, 400)
        self.assertEqual(self.witness.release({"holder": "a"}).status, 400)
        self.assertEqual(self.witness.epoch, 0)

    def test_metrics_name_the_holder_epoch_and_request_outcomes(self):
        self.witness.acquire(acquire("node-1:8000:abc"))
        self.witness.acquire(acquire("node-2:8000:def"))
        text = self.witness.metrics()
        self.assertIn("narwhal_witness_lease_epoch 1\n", text)
        self.assertIn("narwhal_witness_lease_held 1\n", text)
        self.assertIn('narwhal_witness_lease_holder{router="node-1:8000"} 1\n', text)
        self.assertIn(
            'narwhal_witness_requests_total{operation="acquire",outcome="refused"} 1\n', text
        )
        self.assertIn("narwhal_witness_lease_remaining_seconds 5.000\n", text)
        self.clock.now += 6
        text = self.witness.metrics()
        self.assertIn("narwhal_witness_lease_held 0\n", text)
        self.assertNotIn("narwhal_witness_lease_holder{", text)


class WitnessHttpTests(unittest.TestCase):
    """The routes over a real socket."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "witness.json"
        StateFile(path).save({"epoch": 0, "holder": "", "ttl_s": 0.0, "released": True})
        self.witness = Witness(StateFile(path))
        self.server = WitnessServer(("127.0.0.1", 0), self.witness, CONTROL_TOKEN)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, method, path, body=b"", token=CONTROL_TOKEN, **signing):
        headers = w.signed_headers(token, method, path, body, **signing)
        answer = httpx.request(method, self.url + path, headers=headers, content=body)
        nonce = headers[w.NONCE_HEADER]
        expected = w.answer_signature(CONTROL_TOKEN, answer.status_code, answer.content, nonce)
        self.assertEqual(answer.headers[w.SIGNATURE_HEADER], expected)
        return answer

    def test_lease_routes_need_a_signature_under_the_control_token(self):
        body = json.dumps(acquire("a")).encode()
        for method, path in (
            ("GET", "/lease"),
            ("POST", "/lease/acquire"),
            ("POST", "/lease/renew"),
            ("POST", "/lease/release"),
        ):
            with self.subTest(path=path):
                unsigned = httpx.request(method, self.url + path, content=body)
                self.assertEqual(unsigned.status_code, 401)
                self.assertEqual(self.call(method, path, body, token="0" * 64).status_code, 401)
        # The token itself never travels: a bearer token is not a signature.
        bearer = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
        self.assertEqual(
            httpx.post(self.url + "/lease/acquire", headers=bearer, content=body).status_code, 401
        )
        self.assertEqual(self.witness.epoch, 0)
        self.assertEqual(httpx.get(self.url + "/health").status_code, 200)
        metrics = httpx.get(self.url + "/metrics").text
        self.assertIn(
            'narwhal_witness_requests_total{operation="acquire",outcome="unauthenticated"} 3',
            metrics,
        )

    def test_a_stale_or_replayed_request_is_refused(self):
        body = json.dumps(acquire("a")).encode()
        stale = self.call("POST", "/lease/acquire", body, at=time.time() - w.SIGNATURE_WINDOW_S - 5)
        self.assertEqual(stale.status_code, 401)
        self.assertIn("synchronise the hosts' clocks", stale.json()["error"])
        headers = w.signed_headers(CONTROL_TOKEN, "POST", "/lease/acquire", body)
        first = httpx.post(self.url + "/lease/acquire", headers=headers, content=body)
        replay = httpx.post(self.url + "/lease/acquire", headers=headers, content=body)
        self.assertEqual((first.status_code, replay.status_code), (200, 401))
        self.assertIn("replay", replay.json()["error"])

    def test_an_acquisition_over_http_grants_and_reads_back(self):
        granted = self.call("POST", "/lease/acquire", json.dumps(acquire("a")).encode())
        self.assertEqual((granted.status_code, granted.json()["epoch"]), (200, 1))
        read = self.call("GET", "/lease").json()
        self.assertEqual((read["holder"], read["epoch"]), ("a", 1))

    def test_bodies_past_the_limit_or_not_json_objects_are_refused(self):
        long = httpx.post(self.url + "/lease/acquire", content=b"{" + b" " * w.BODY_LIMIT)
        self.assertEqual(long.status_code, 413)
        for content in (b"[]", b"not json"):
            self.assertEqual(self.call("POST", "/lease/acquire", content).status_code, 400)
        self.assertEqual(httpx.get(self.url + "/nowhere").status_code, 404)

    def test_the_command_refuses_to_start_without_a_control_token(self):
        with (
            patch.dict(os.environ, {"NARWHAL_ROUTER_TOKEN": ""}),
            patch.object(w.logging, "basicConfig"),
        ):
            self.assertEqual(w.main(["--state", "/nonexistent/witness.json"]), 2)
