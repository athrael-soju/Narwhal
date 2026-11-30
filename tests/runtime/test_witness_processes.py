"""Two router processes elect their primary through a `narwhal-witness` process.

The routers run over simulated engines while the test kills, cuts off and restarts each of the
three.

Each router reaches the witness through its own TCP proxy, and its peer through another. The test
can therefore cut any pair of the three. A cut proxy drops every byte, as a firewall rule that drops
the port's packets does. Every 20 ms a sampler asks both routers for `/narwhal/targets`, which
answers 200 only while the router holds the lease. The test fails on any round in which both
answered 200.
"""

import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from narwhal.runtime.standby import LEASE_LOST_EXIT
from narwhal.runtime.witness import StateFile
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN
from tests.serving import test_control_token_processes as harness

# The pair's timings: a 2 s deadline after each renewal, and a takeover after 3 missed probes.
TTL_S = 3.0
MARGIN_S = 1.0
RENEW_S = 0.5
PROBE_S = 0.1
TAKEOVER_AFTER = 3
# The takeover's own checks of the simulated engines, beyond the lease's timing.
CHECKS_S = 3.0
# A standby takes over within this many seconds of the primary's loss.
TAKEOVER_BOUND_S = TTL_S + RENEW_S + TAKEOVER_AFTER * PROBE_S + CHECKS_S
SAMPLE_S = 0.02


class Proxy:
    """Forward a local port to `target` until `cut`. While cut, drop every byte both ways."""

    def __init__(self, target: int) -> None:
        self.target = target
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._lock = threading.Lock()
        self._cut = False
        self._open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def cut(self) -> None:
        with self._lock:
            self._cut = True

    def heal(self) -> None:
        """Forward again. The connections the cut stalled close, as a timed-out one would."""
        with self._lock:
            self._cut = False
            stalled, self._open = self._open, []
        for sock in stalled:
            sock.close()

    def close(self) -> None:
        self.server.close()
        self.heal()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(("127.0.0.1", self.target), timeout=1.0)
                upstream.settimeout(None)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._open += [client, upstream]
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        while True:
            try:
                data = source.recv(65536)
            except OSError:
                data = b""
            if not data:
                for sock in (source, sink):
                    sock.close()
                return
            with self._lock:
                if self._cut:
                    continue
            try:
                sink.sendall(data)
            except OSError:
                source.close()
                return


class Sampler:
    """Ask both routers whether they serve, every `SAMPLE_S`, and keep every round."""

    def __init__(self, urls: dict[str, str]) -> None:
        self.urls = urls
        # Each round's answers: True for 200, False for another answer or a refused
        # connection, None for a request that timed out on a loaded test host.
        self.rounds: list[tuple[float, dict[str, bool | None]]] = []
        self._stop = threading.Event()
        self._client = httpx.Client(timeout=0.2)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _serves(self, url: str) -> bool | None:
        try:
            return self._client.get(url + "/narwhal/targets").status_code == 200
        except httpx.TimeoutException:
            return None
        except httpx.HTTPError:
            return False

    def _run(self) -> None:
        while not self._stop.is_set():
            at = time.monotonic()
            self.rounds.append((at, {name: self._serves(url) for name, url in self.urls.items()}))
            self._stop.wait(SAMPLE_S)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()
        self._client.close()

    def both(self) -> list[float]:
        """Return the rounds in which both routers served."""
        return [at for at, serving in self.rounds if all(v is True for v in serving.values())]

    def first(self, name: str, after: float) -> float | None:
        """When `name` first served after `after`."""
        return next((at for at, serving in self.rounds if at > after and serving[name]), None)

    @staticmethod
    def _alone(name: str, serving: dict[str, bool | None]) -> bool:
        """Whether `name` served, or timed out, while the other router did not serve."""
        return serving[name] is not False and not any(
            value for other, value in serving.items() if other != name
        )

    def gaps(self, name: str, since: float) -> list[tuple[float, dict[str, bool]]]:
        """Return the rounds since `since` in which `name` did not serve alone."""
        return [
            (at, serving)
            for at, serving in self.rounds
            if at >= since and not self._alone(name, serving)
        ]

    def serving_since(self, name: str, since: float) -> bool:
        """Whether `name` served in every round since `since`, and the other in none."""
        rounds = [serving for at, serving in self.rounds if at >= since]
        return bool(rounds) and all(self._alone(name, serving) for serving in rounds)


class WitnessPairTests(unittest.TestCase):
    """Simulated engines run for the class; each test starts the witness and both routers."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.engine_processes = harness.Processes(cls.root)
        try:
            harness.RouterProcessTests.start_engines.__func__(cls)
        except BaseException:
            cls.engine_processes.stop()
            cls.folder.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.engine_processes.stop()
        finally:
            cls.folder.cleanup()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        (self.dir / "witness").mkdir()
        self.processes = harness.Processes(self.dir)
        self.addCleanup(self.processes.stop)
        self.profiles = self.dir / "profiles.json"
        self.profiles.write_bytes((self.root / "profiles.json").read_bytes())
        self.witness_port = harness.free_port()
        self.ports = {"a": harness.free_port(), "b": harness.free_port()}
        self.urls = {name: f"http://127.0.0.1:{port}" for name, port in self.ports.items()}
        # Each router's path to the witness, and to its peer.
        self.to_witness = {name: Proxy(self.witness_port) for name in self.ports}
        self.to_peer = {"a": Proxy(self.ports["b"]), "b": Proxy(self.ports["a"])}
        for proxy in (*self.to_witness.values(), *self.to_peer.values()):
            self.addCleanup(proxy.close)
        self.sampler = Sampler(self.urls)
        self.addCleanup(self.sampler.stop)
        if self._testMethodName.endswith("without_its_state"):
            return
        # A witness that ran before and granted nothing starts without a hold.
        StateFile(self.dir / "witness" / "lease.json").save(
            {"epoch": 0, "holder": "", "ttl_s": 0.0, "released": True}
        )
        self.start_witness()
        self.start_router("a")
        harness.eventually(lambda: self.serves("a"), "router a did not claim the lease")
        self.start_router("b")
        time.sleep(1.0)
        self.assertTrue(self.sampler.serving_since("a", time.monotonic() - 0.5))

    def tearDown(self):
        self.sampler.stop()
        self.assertEqual(self.sampler.both(), [], "both routers served at once")

    # Processes.

    def start_witness(self):
        process = self.processes.start(
            [
                *(sys.executable, "-m", "narwhal.runtime.witness"),
                *("--state", str(self.dir / "witness" / "lease.json")),
                *("--port", str(self.witness_port), "--max-ttl", "10"),
            ],
            "witness",
            {ROUTER_TOKEN_ENV: CONTROL_TOKEN},
        )
        self.processes.wait_for(f"http://127.0.0.1:{self.witness_port}/health", process, "witness")

    def start_router(self, name):
        fleet = {
            **harness.FLEET,
            "model": "simulated",
            "engines": self.engines,
            "engine_contract": harness.CONTRACT,
            "engine": {"tokenize": False, "engine_api_key_env": harness.KEY_VARIABLE},
            "profiles": {"path": str(self.profiles)},
            "recovery": {"state_path": str(self.dir / f"{name}-state.json")},
        }
        (self.dir / f"{name}-fleet.json").write_text(json.dumps(fleet))
        argv = [
            *(sys.executable, "-m", "narwhal.cli"),
            *("--fleet", str(self.dir / f"{name}-fleet.json")),
            *("--port", str(self.ports[name]), "--router-id", name),
            *("--journal", str(self.dir / f"{name}-journal.jsonl")),
            *("--lease-url", self.to_witness[name].url, "--standby-of", self.to_peer[name].url),
            *("--lease-ttl", str(TTL_S), "--lease-safety-margin", str(MARGIN_S)),
            *("--lease-renew-interval", str(RENEW_S)),
            *("--standby-probe-interval", str(PROBE_S)),
            *("--standby-takeover-after", str(TAKEOVER_AFTER)),
        ]
        if name == "a":
            argv.append("--first-start-primary")
        process = self.processes.start(
            argv,
            name,
            {harness.KEY_VARIABLE: harness.ENGINE_KEY, ROUTER_TOKEN_ENV: CONTROL_TOKEN},
        )
        self.processes.wait_for(f"{self.urls[name]}/health", process, name)

    def kill(self, name, sig=signal.SIGKILL):
        """Send `sig` to `name`, SIGKILL by default, and wait for it to exit."""
        for process, log, running in list(self.processes.running):
            if running == name:
                os.killpg(process.pid, sig)
                process.wait(harness.TIMEOUT_S)
                log.close()
                self.processes.running.remove((process, log, running))
                return
        raise AssertionError(f"{name} is not running")

    def serves(self, name):
        try:
            return httpx.get(self.urls[name] + "/narwhal/targets", timeout=1.0).status_code == 200
        except httpx.HTTPError:
            return False

    def wait_for_takeover(self, name, since, bound_s=TAKEOVER_BOUND_S):
        """Wait until `name` serves, and return how long after `since` it first did."""
        harness.eventually(
            lambda: self.sampler.first(name, since) is not None,
            f"router {name} did not take over",
            lambda: self.processes.log(name)[-4000:],
            timeout_s=bound_s + 10,
        )
        took = self.sampler.first(name, since) - since
        self.assertLessEqual(took, bound_s)
        return took

    # A first start.

    def test_a_first_start_on_a_witness_without_its_state(self):
        # The witness holds every claim for its --max-ttl of 10 s, so the first-start claim fails
        # and both routers shadow each other. One then starts the pair cold.
        self.start_witness()
        started = time.monotonic()
        self.start_router("a")
        self.start_router("b")
        harness.eventually(
            lambda: any(
                serving for _, rounds in self.sampler.rounds[-1:] for serving in rounds.values()
            ),
            "no router started the pair",
            timeout_s=10 + TAKEOVER_BOUND_S + 10,
        )
        self.assertGreaterEqual(time.monotonic() - started, 10)

    # Kills.

    def test_a_killed_primary_hands_over_and_rejoins_as_the_standby(self):
        killed = time.monotonic()
        self.kill("a")
        took = self.wait_for_takeover("b", killed)
        # B waited for A's lease to expire at the witness.
        self.assertGreaterEqual(took, TTL_S - MARGIN_S - RENEW_S)
        self.start_router("a")
        rejoined = time.monotonic()
        time.sleep(3 * TTL_S)
        self.assertTrue(self.sampler.serving_since("b", rejoined))

    def test_a_killed_standby_leaves_the_primary_serving(self):
        since = time.monotonic()
        self.kill("b")
        time.sleep(2 * TTL_S)
        self.start_router("b")
        time.sleep(2 * TTL_S)
        self.assertTrue(self.sampler.serving_since("a", since))

    def test_a_restarted_witness_keeps_the_primary(self):
        since = time.monotonic()
        self.kill("witness")
        self.start_witness()
        restarted = time.monotonic() - since
        time.sleep(3 * TTL_S)
        if restarted < TTL_S - MARGIN_S - RENEW_S:
            # Back inside the primary's deadline: its next renewal lands.
            self.assertTrue(self.sampler.serving_since("a", since))
        else:
            self.wait_for_takeover("b", since)

    def test_a_witness_replaced_in_one_step_keeps_the_primary_serving(self):
        # witness-start replaces the witness for a real change as one host command. systemd stops it
        # with SIGTERM and starts the new one at once, with the same state file.
        since = time.monotonic()
        self.kill("witness", signal.SIGTERM)
        self.start_witness()
        restarted = time.monotonic() - since
        deadline = TTL_S - MARGIN_S - RENEW_S
        if restarted >= deadline:
            self.skipTest(f"the witness took {restarted:.2f}s to restart, beyond the deadline")
        time.sleep(3 * TTL_S)
        self.assertTrue(self.sampler.serving_since("a", since))
        self.assertFalse(self.serves("b"))

    def test_a_long_witness_outage_fences_the_primary_until_the_witness_returns(self):
        self.kill("witness")
        time.sleep(TTL_S + 1.0)
        self.assertFalse(self.serves("a") or self.serves("b"))
        self.start_witness()
        restarted = time.monotonic()
        # The witness keeps the primary's lease one TTL from its start, so the fenced primary
        # claims its own epoch again and serves, and the standby never does.
        took = self.wait_for_takeover("a", restarted)
        self.assertLess(took, TTL_S)
        time.sleep(2 * TTL_S)
        self.assertTrue(self.sampler.serving_since("a", restarted + took))
        self.assertIsNone(self.sampler.first("b", restarted))
        self.assertIn("serves again", self.processes.log("a"))

    # Partitions.

    def test_a_primary_cut_from_the_witness_fences_before_the_standby_serves(self):
        cut = time.monotonic()
        self.to_witness["a"].cut()
        self.wait_for_takeover("b", cut)
        self.to_witness["a"].heal()
        healed = time.monotonic()
        time.sleep(2 * TTL_S)
        self.assertTrue(self.sampler.serving_since("b", healed))

    def test_a_primary_cut_from_the_witness_exits_once_it_returns_and_rejoins_as_standby(self):
        # A router fenced while cut off must not stay fenced in the same process for good, or its
        # pod stays Ready and the pair has no standby until someone restarts it.
        cut = time.monotonic()
        self.to_witness["a"].cut()
        self.wait_for_takeover("b", cut)
        [process] = [entry[0] for entry in self.processes.running if entry[2] == "a"]
        # While it cannot reach the witness it waits, fenced, and fails its readiness probe.
        self.assertIsNone(process.poll())
        health = httpx.get(self.urls["a"] + "/health", timeout=1.0)
        self.assertEqual((health.status_code, health.json()["status"]), (503, "fenced"))
        self.to_witness["a"].heal()
        # Once the witness answers, it exits for its supervisor to start it again.
        self.assertEqual(process.wait(timeout=30), LEASE_LOST_EXIT, self.processes.log("a"))
        self.assertIn("the lease store answers again", self.processes.log("a"))
        self.processes.stop("a")
        self.start_router("a")

        def standing_by() -> bool:
            try:
                ready = httpx.get(self.urls["a"] + "/ready", timeout=1.0)
            except httpx.HTTPError:
                return False
            return ready.status_code == 503 and ready.json()["reason"] == "shadowing"

        harness.eventually(standing_by, "router a did not rejoin as the standby")
        # The pair has a standby again: B's loss hands the fleet back to A.
        killed = time.monotonic()
        self.kill("b")
        self.wait_for_takeover("a", killed)

    def test_a_standby_cut_from_the_witness_never_serves(self):
        since = time.monotonic()
        self.to_witness["b"].cut()
        time.sleep(3 * TTL_S)
        self.to_witness["b"].heal()
        time.sleep(TTL_S)
        self.assertTrue(self.sampler.serving_since("a", since))

    def test_routers_cut_from_each_other_leave_the_primary_serving(self):
        since = time.monotonic()
        for proxy in self.to_peer.values():
            proxy.cut()
        time.sleep(3 * TTL_S)
        for proxy in self.to_peer.values():
            proxy.heal()
        time.sleep(TTL_S)
        self.assertTrue(self.sampler.serving_since("a", since))
