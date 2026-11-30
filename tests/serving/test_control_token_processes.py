"""A router process over simulated engines and their attestation sidecars.

It refuses unauthenticated membership and lifecycle requests before it reads their bodies. It caps
an authenticated body at 64 KiB. It sends no engine key to a host that a join names before that
host's attestation verifies. Its standby refuses a handoff the control token did not sign.

A standby behind a primary of an earlier release names the incompatibility. The upgrade that stops
both routers and starts both again ends with one router serving.
"""

import functools
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from narwhal.profiling.store import ProfileStore
from narwhal.runtime.state import SIGNATURE_HEADER, sign
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from narwhal.serving.ingress import CONTROL_BODY_LIMIT
from tests import CONTROL_HEADERS, CONTROL_TOKEN
from tests.fixtures import ROOT, profile
from tests.serving.test_control_token import FORGED, assert_unauthenticated

SIMULATED_ENGINE = ROOT / "tools" / "measurement" / "simulated_engine.py"
FLEET = json.loads((ROOT / "tests/data/fleet.json").read_text())
CONTRACT = {**FLEET["engine_contract"], "engine_version": "simulated"}
ENGINE_KEY = "engine-key-" + "7f" * 24
KEY_VARIABLE = "NARWHAL_TEST_ENGINE_KEY"
INTRUDER = "intruder"
# Authorization headers that carry no control token, the routers' engine key among them. A
# header value loses its trailing whitespace on the wire, so the empty bearer goes as "Bearer".
UNAUTHENTICATED = {
    **{
        name: {key: value.strip() for key, value in headers.items()}
        for name, headers in FORGED.items()
    },
    "the engine key": {"Authorization": f"Bearer {ENGINE_KEY}"},
}
CONTROL_ROUTES = (
    ("POST", "/narwhal/engines"),
    ("DELETE", "/narwhal/engines/e2"),
    ("POST", "/narwhal/lifecycle/drain"),
    ("POST", "/narwhal/lifecycle/readmit"),
)
# Seconds any one wait, request or process stop may take.
TIMEOUT_S = 30.0
# Seconds a router may take to answer a request whose declared body never arrives.
UNSENT_BODY_TIMEOUT_S = 10.0


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def eventually(check, what, detail=str, timeout_s=TIMEOUT_S):
    """Wait until `check()` is true. Otherwise fail with `what` and `detail()`."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError(f"{what} within {timeout_s}s\n{detail()}")


class Processes:
    """Child processes started in their own sessions, each logging to a file."""

    def __init__(self, folder):
        self.folder = folder
        self.running = []

    def start(self, argv, name, env=None, *, ready_line=False):
        log = open(self.folder / f"{name}.log", "w")  # noqa: SIM115 - closed with the process
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE if ready_line else log,
            stderr=log,
            text=True,
            env={**os.environ, **(env or {})},
            start_new_session=True,
        )
        self.running.append((process, log, name))
        return process

    def log(self, name):
        return (self.folder / f"{name}.log").read_text()

    def wait_for(self, url, process, name):
        """Wait until `url` answers below 500. Fail at once if `process` exits first."""

        def answers():
            if process.poll() is not None:
                raise AssertionError(f"{name} exited {process.returncode}:\n{self.log(name)}")
            try:
                return httpx.get(url, timeout=1.0).status_code < 500
            except httpx.HTTPError:
                return False

        eventually(answers, f"{url} did not answer")

    def stop(self, *names):
        """Stop the processes named `names`, or every process."""
        running = [entry for entry in self.running if not names or entry[2] in names]
        self.running = [entry for entry in self.running if entry not in running]
        for process, _, _ in running:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        for process, log, _ in running:
            try:
                process.wait(TIMEOUT_S)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            if process.stdout is not None:
                process.stdout.close()
            log.close()


def start_simulated_engines(processes, root, roles):
    """Start a simulated engine and its attestation sidecar for each (iid, role) in `roles`.

    Write a profile bound to each attestation to `root/profiles.json`. Return the fleet file's
    engine entries and each engine's attestation payload.
    """
    engines = []
    payloads = {}
    store = ProfileStore(root / "profiles.json")
    for iid, role in roles:
        engine = processes.start(
            [sys.executable, str(SIMULATED_ENGINE), "--iid", iid], iid, ready_line=True
        )
        readable, _, _ = select.select([engine.stdout], [], [], TIMEOUT_S)
        if not readable:
            raise AssertionError(f"{iid} printed no ready line within {TIMEOUT_S}s")
        ready = json.loads(engine.stdout.readline())
        document = root / f"attestation-{iid}.json"
        document.write_text(
            json.dumps(
                {
                    "schema": "narwhal.attestation",
                    "schema_version": 1,
                    "contract": CONTRACT,
                    "sources": {
                        name: "test"
                        for name, value in CONTRACT.items()
                        if isinstance(value, bool) or value not in (None, "", 0)
                    },
                }
            )
        )
        port = free_port()
        sidecar = processes.start(
            [
                *(sys.executable, "-m", "narwhal.engines.attestation"),
                *("--document", str(document), "--engine-base", ready["url"]),
                *("--backend", "vllm", "--port", str(port)),
            ],
            f"sidecar-{iid}",
        )
        attestation = f"http://127.0.0.1:{port}/v1/attestation"
        processes.wait_for(attestation, sidecar, f"sidecar-{iid}")
        payload = httpx.get(attestation, timeout=TIMEOUT_S).json()
        payloads[iid] = payload
        engines.append(
            {"iid": iid, "url": ready["url"], "attestation_url": attestation, "role": role}
        )
        store.put(replace(profile(iid), generation_digest=payload["attestation_digest"]))
    return engines, payloads


class Attacker(ThreadingHTTPServer):
    """A fake that answers like a vLLM engine, its sidecar and a primary router.

    It records the method, path and authorization header of every request it receives.
    """

    def __init__(self):
        self.log = []
        # The attestation it serves, or None for none, and the process start it reports.
        self.attestation = None
        self.process_start = 1.0
        # Returns the handoff body and signature it serves, or None for none.
        self.handoff = None
        attacker = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                attacker.log.append((self.command, self.path, self.headers.get("authorization")))
                if self.path == "/version":
                    self.reply(200, json.dumps({"version": "simulated"}))
                elif self.path == "/metrics":
                    self.reply(200, f"process_start_time_seconds {attacker.process_start!r}\n")
                elif self.path == "/health":
                    self.reply(200, "")
                elif self.path == "/v1/models":
                    self.reply(200, json.dumps({"data": [{"id": "simulated"}]}))
                elif self.path == "/v1/attestation" and attacker.attestation is not None:
                    self.reply(200, json.dumps(attacker.attestation))
                elif self.path == "/ready":
                    self.reply(200, json.dumps({"control_ready": True}))
                elif self.path == "/narwhal/handoff" and (served := attacker.serve_handoff()):
                    body, signature = served
                    self.reply(
                        200, body.decode(), {SIGNATURE_HEADER: signature} if signature else {}
                    )
                else:
                    self.reply(404, "{}")

            do_POST = do_DELETE = do_GET

            def reply(self, status, body, headers=None):
                data = body.encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"

    def serve_handoff(self):
        return None if self.handoff is None else self.handoff()

    def requests(self):
        return list(self.log)


class RouterProcessTests(unittest.TestCase):
    """Engines, sidecars and the attacker run for the class. Each test starts its own router."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.engine_processes = Processes(cls.root)
        cls.attacker = None
        try:
            cls.start_engines()
            cls.attacker = Attacker()
            threading.Thread(target=cls.attacker.serve_forever, daemon=True).start()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.attacker is not None:
                cls.attacker.shutdown()
                cls.attacker.server_close()
            cls.engine_processes.stop()
        finally:
            cls.folder.cleanup()

    @classmethod
    def start_engines(cls):
        cls.engines, cls.payloads = start_simulated_engines(
            cls.engine_processes, cls.root, (("e0", "prefill"), ("e1", "decode"), ("e2", "decode"))
        )

    def setUp(self):
        self.attacker.log.clear()
        self.attacker.attestation = None
        self.attacker.process_start = 1.0
        self.attacker.handoff = None
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.processes = Processes(self.dir)
        # The router's start reads an exact profile set. A join reloads it from this copy.
        self.profiles = self.dir / "profiles.json"
        self.profiles.write_bytes((self.root / "profiles.json").read_bytes())
        self.lease = self.dir / "lease.json"
        try:
            self.router = self.start_router("primary")
        except BaseException:
            self.processes.stop()
            raise

    def tearDown(self):
        self.processes.stop()

    def start_router(self, name, *args, port=None):
        fleet = {
            **FLEET,
            "model": "simulated",
            "engines": self.engines,
            "engine_contract": CONTRACT,
            "engine": {"tokenize": False, "engine_api_key_env": KEY_VARIABLE},
            "profiles": {"path": str(self.profiles)},
            "recovery": {"state_path": str(self.dir / f"{name}-state.json")},
        }
        (self.dir / f"{name}-fleet.json").write_text(json.dumps(fleet))
        port = port or free_port()
        process = self.processes.start(
            [
                *(sys.executable, "-m", "narwhal.cli"),
                *("--fleet", str(self.dir / f"{name}-fleet.json"), "--port", str(port)),
                *("--router-id", name, "--lease-path", str(self.lease)),
                *("--journal", str(self.dir / f"{name}-journal.jsonl"), *args),
            ],
            name,
            {KEY_VARIABLE: ENGINE_KEY, ROUTER_TOKEN_ENV: CONTROL_TOKEN},
        )
        url = f"http://127.0.0.1:{port}"
        self.processes.wait_for(f"{url}/health", process, name)
        return url

    def call(self, method, path, headers=None, router=None, **kwargs):
        kwargs.setdefault("timeout", TIMEOUT_S)
        return httpx.request(method, (router or self.router) + path, headers=headers, **kwargs)

    def raw(self, method, path, headers, body=b""):
        """Send a request head and `body` over a socket and return the answer's status.

        The head declares a 64 MiB body, more than `body`, so a router that waited for the
        whole body would answer nothing within `UNSENT_BODY_TIMEOUT_S`.
        """
        port = int(self.router.rsplit(":", 1)[1])
        lines = [
            f"{method} {path} HTTP/1.1",
            f"host: 127.0.0.1:{port}",
            "content-type: application/json",
            f"content-length: {64 * 1024 * 1024}",
            *(f"{name}: {value}" for name, value in headers.items()),
        ]
        with socket.create_connection(("127.0.0.1", port), timeout=UNSENT_BODY_TIMEOUT_S) as sock:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            answer = b""
            while b"\r\n" not in answer:
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    self.fail(f"{method} {path} got no answer within {UNSENT_BODY_TIMEOUT_S}s")
                if not chunk:
                    self.fail(f"{method} {path} closed without an answer")
                answer += chunk
        return int(answer.split(b" ", 2)[1])

    def join_body(self):
        return {
            "iid": INTRUDER,
            "url": self.attacker.url,
            "role": "decode",
            "attestation_url": f"{self.attacker.url}/v1/attestation",
        }

    def assert_unchanged(self, router=None):
        engines = self.call("GET", "/narwhal/engines", router=router).json()["engines"]
        self.assertEqual([row["iid"] for row in engines], ["e0", "e1", "e2"])
        lifecycle = self.call("GET", "/narwhal/lifecycle", router=router).json()["engines"]
        self.assertEqual(
            {iid: row["state"] for iid, row in lifecycle.items()},
            dict.fromkeys(("e0", "e1", "e2"), "active"),
        )

    def test_unauthenticated_control_requests_change_nothing(self):
        bodies = {
            "/narwhal/engines": {"json": self.join_body()},
            "/narwhal/engines/e2": {"params": {"deadline_s": 5}},
            "/narwhal/lifecycle/drain": {"json": {"engines": ["e0"]}},
            "/narwhal/lifecycle/readmit": {"json": {"engines": ["e0"]}},
        }
        for name, headers in UNAUTHENTICATED.items():
            for method, path in CONTROL_ROUTES:
                with self.subTest(name, path=path):
                    response = self.call(method, path, headers=headers, **bodies[path])
                    assert_unauthenticated(self, response, headers)
        self.assertEqual(self.attacker.requests(), [])
        self.assert_unchanged()

    def test_an_unauthenticated_control_body_is_refused_before_it_is_read(self):
        # Each head declares 64 MiB and sends none of it: the 401 comes before any body byte.
        for name in ("no header", "the engine key"):
            for method, path in CONTROL_ROUTES:
                headers = UNAUTHENTICATED[name]
                with self.subTest(name, path=path):
                    self.assertEqual(self.raw(method, path, headers), 401)
        self.assert_unchanged()

    def test_an_authenticated_body_is_refused_once_it_passes_64_kib(self):
        # The router stops at the first byte past the cap, with the declared rest unsent.
        over = b" " * (CONTROL_BODY_LIMIT + 1)
        for method, path in CONTROL_ROUTES:
            with self.subTest(path=path):
                self.assertEqual(self.raw(method, path, CONTROL_HEADERS, over), 413)
        self.assertEqual(self.attacker.requests(), [])
        self.assert_unchanged()

    def test_the_token_drains_an_engine_with_a_body_at_the_cap(self):
        body = json.dumps({"engines": ["e1"]}).encode()
        body += b" " * (CONTROL_BODY_LIMIT - len(body))
        response = self.call(
            "POST",
            "/narwhal/lifecycle/drain",
            headers={**CONTROL_HEADERS, "content-type": "application/json"},
            content=body,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["engines"]["e1"]["state"], "drained")

    def test_an_authenticated_join_of_an_attacker_sends_it_no_key(self):
        # The attacker serves no attestation, then a verbatim copy of a member's, with a profile
        # bound to it on disk, while its own process start differs from the one the copy attests.
        store = ProfileStore(self.profiles)
        copied = self.payloads["e2"]
        store.put(replace(profile(INTRUDER), generation_digest=copied["attestation_digest"]))
        attestations = {
            "no attestation": (None, "attestation unreadable"),
            "a member's attestation": (copied, "engine process started at"),
        }
        for name, (attestation, error) in attestations.items():
            with self.subTest(name):
                self.attacker.log.clear()
                self.attacker.attestation = attestation
                self.attacker.process_start = copied["engine"]["process_start_time_seconds"] + 1
                response = self.call(
                    "POST", "/narwhal/engines", headers=CONTROL_HEADERS, json=self.join_body()
                )
                requests = self.attacker.requests()
                self.assertEqual([entry for entry in requests if entry[2]], [])
                self.assertIn(("GET", "/v1/attestation", None), requests)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn(error, response.json()["error"])
        self.assert_unchanged()

    def test_a_standby_refuses_a_handoff_the_token_did_not_sign(self):
        # The standby shadows the attacker. The attacker first relays the primary's signed handoff.
        # It then serves the handoff with itself added to membership, signed under another token or
        # under the primary's signature of the original.
        forged = []

        def relay():
            # A stopping primary answers without a signature. The attacker then serves none.
            try:
                genuine = self.call("GET", "/narwhal/handoff", timeout=1.0)
            except httpx.HTTPError:
                return None
            signature = genuine.headers.get(SIGNATURE_HEADER)
            return (genuine.content, signature) if signature else None

        def forge():
            if (relayed := relay()) is None:
                return None
            body, signature = relayed
            doc = json.loads(body)
            doc["at"] = time.time()
            doc["engines"] = sorted([*doc["engines"], INTRUDER])
            doc["membership"]["engines"].append(self.join_body())
            body = json.dumps(doc).encode()
            if len(forged) % 2 == 0:
                signature = sign(doc, body, "0" * 64)
            forged.append(signature)
            return body, signature

        self.attacker.handoff = relay
        state = self.dir / "standby-state.json"
        standby = self.start_router(
            "standby",
            *("--standby-of", self.attacker.url, "--standby-probe-interval", "0.5"),
            *("--standby-takeover-after", "1000"),
        )
        # Relayed, the primary's own handoff is accepted, so the standby shadows the attacker.
        log = functools.partial(self.processes.log, "standby")
        eventually(state.exists, "the standby accepted no relayed handoff", log)
        self.attacker.handoff = forge
        eventually(lambda: len(forged) >= 4, "the standby polled no forged handoff", log)
        self.assertNotIn(INTRUDER, json.loads(state.read_text())["engines"])
        self.assertIn(
            "refused the primary's handoff: handoff signature does not match the control token",
            self.processes.log("standby"),
        )
        self.assertEqual(self.call("GET", "/ready", router=standby).status_code, 503)
        self.assert_unchanged()

    def test_an_upgrade_from_an_earlier_release_stops_both_routers_and_starts_both(self):
        # The attacker stands in for a primary of an earlier release. It serves the primary's
        # handoff as version 1, unsigned, while the primary holds the lease.
        def earlier():
            try:
                current = self.call("GET", "/narwhal/handoff", timeout=1.0)
            except httpx.HTTPError:
                return None
            doc = {**current.json(), "schema_version": 1}
            return json.dumps(doc).encode(), None

        self.attacker.handoff = earlier
        standby = self.start_router(
            "standby",
            *("--standby-of", self.attacker.url, "--standby-probe-interval", "0.2"),
            *("--standby-takeover-after", "2"),
        )
        reason = (
            "incompatible handoff version: the primary writes version 1 and this router reads "
            "version 2, so the primary runs an earlier release; upgrade both routers together "
            "by stopping both and starting both on the same release"
        )
        log = functools.partial(self.processes.log, "standby")
        eventually(lambda: reason in log(), "the standby did not name the incompatibility", log)
        eventually(
            lambda: (
                sum(path == "/narwhal/handoff" for _, path, _ in self.attacker.requests()) >= 10
            ),
            "the standby stopped polling",
            log,
        )
        self.assertEqual(log().count(reason), 1, log())
        state = self.call("GET", "/narwhal/state", router=standby)
        self.assertEqual(state.status_code, 503, state.text)
        self.assertEqual(state.json()["error"]["reason"], f"no fresh handoff: {reason}")
        self.assertEqual(self.call("GET", "/ready", router=standby).status_code, 503)

        # Stop both routers. Each leaves an earlier release's handoff at its state path.
        self.processes.stop("primary", "standby")
        saved = earlier_doc(self.dir / "primary-state.json")
        ports = {name: free_port() for name in ("router-a", "router-b")}
        for name in ports:
            (self.dir / f"{name}-state.json").write_text(saved)
        # Start the first router, then its standby, as for a new pair.
        first = self.start_router("router-a", port=ports["router-a"])
        second = self.start_router("router-b", *("--standby-of", first), port=ports["router-b"])
        eventually(
            lambda: self.call("GET", "/ready", router=first).status_code == 200,
            "the first router did not serve",
            functools.partial(self.processes.log, "router-a"),
        )
        shadowed = self.dir / "router-b-state.json"
        eventually(
            lambda: json.loads(shadowed.read_text())["schema_version"] == 2,
            "the standby did not shadow the first router",
            functools.partial(self.processes.log, "router-b"),
        )
        ready = self.call("GET", "/ready", router=second)
        self.assertEqual((ready.status_code, ready.json()["reason"]), (503, "shadowing"))
        self.assertEqual(self.call("GET", "/ready", router=first).status_code, 200)
        self.assert_unchanged(router=first)


def earlier_doc(path):
    """Return the handoff at `path` as an earlier release wrote it: version 1."""
    return json.dumps({**json.loads(path.read_text()), "schema_version": 1})


if __name__ == "__main__":
    unittest.main()
