"""Preserve primary handoffs when a non-owning router shuts down."""

import asyncio
import contextlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime import state
from narwhal.runtime.lease import FileLease
from narwhal.runtime.standby import lease_role, standby_loop
from narwhal.serving.app import create_app
from narwhal.types import Role
from tests import CONTROL_TOKEN, handoff_response


class FleetCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cfg = FleetConfig(
            model="stub",
            slo=SLO(ttft_s=1.0, tpot_s=0.02),
            engines=[
                EngineSpec("p", "http://prefill", Role.PREFILL),
                EngineSpec("d", "http://decode", Role.DECODE),
            ],
            profiles_path=self.root / "profiles.json",
            state_path=self.root / "handoff.json",
            monitor_interval_s=60,
        )
        profiles = ProfileStore(self.cfg.profiles_path)
        generation = "sha256:" + "a" * 64
        generation_reader = patch(
            "narwhal.profiling.membership.read_generation",
            new=AsyncMock(return_value=GenerationEvidence(generation, {"engine": {}}, 100.0)),
        )
        generation_reader.start()
        self.addCleanup(generation_reader.stop)
        for iid in ("p", "d"):
            profiles.put(
                Profile(
                    iid,
                    0.0,
                    0.001,
                    0.01,
                    0.000001,
                    0.01,
                    decode_min_requests=1,
                    decode_max_requests=4,
                    decode_min_kv_tokens=1,
                    decode_max_kv_tokens=1024,
                    decode_fit_mape=0.0,
                    decode_cv_mape=0.0,
                    generation_digest=generation,
                )
            )


class StandbyRoleTests(FleetCase):
    async def test_a_standby_reports_standby_again_once_shadowing_resumes(self):
        """A takeover attempt without a fresh handoff fences the standby until the primary answers.

        The fence lasts no longer than that.
        """
        owner = FileLease(self.root / "lease.json", "primary", 30)
        self.assertTrue(owner.claim())
        self.addCleanup(owner.release)
        primary = create_app(self.cfg).state.router
        self.addAsyncCleanup(primary.engines.aclose)
        primary.lease_epoch, primary.lease_holder = owner.epoch, owner.holder
        document = state.snapshot(primary)
        router = create_app(self.cfg).state.router
        self.addAsyncCleanup(router.engines.aclose)
        router.standby = True
        router.lease = FileLease(self.root / "lease.json", "standby", 30)
        answering = False

        def transport(request):
            if not answering:
                return httpx.Response(503, json={"control_ready": False})
            if request.url.path == "/ready":
                return httpx.Response(200, json={"ready": True})
            return handoff_response(document)

        async def until(condition):
            for _ in range(2000):
                if condition():
                    return
                await asyncio.sleep(0.005)
            self.fail("the standby loop did not reach the expected state")

        loop = asyncio.create_task(
            standby_loop(
                router,
                "http://primary",
                router.lease,
                probe_interval_s=0.005,
                takeover_after=2,
                transport=httpx.MockTransport(transport),
                token=CONTROL_TOKEN,
            )
        )
        try:
            await until(lambda: router.failover_blocked == "no fresh handoff")
            self.assertEqual(lease_role(router), "fenced")
            self.assertFalse(router.primary_seen)
            answering = True
            await until(lambda: router.failover_blocked == "")
            self.assertEqual(lease_role(router), "standby")
            self.assertTrue(router.standby)
            # A probe that finds the primary controlling the fleet marks it live, and the next
            # probe that does not, such as after the primary is killed, clears the mark.
            self.assertTrue(router.primary_seen)
            answering = False
            await until(lambda: not router.primary_seen)
        finally:
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop


class ShadowCase(FleetCase):
    """A standby on a lease file whose primary answers with `answer`."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.owner = FileLease(self.root / "lease.json", "primary", 30)
        self.assertTrue(self.owner.claim())
        self.addCleanup(self.owner.release)
        primary = create_app(self.cfg).state.router
        self.addAsyncCleanup(primary.engines.aclose)
        primary.lease_epoch, primary.lease_holder = self.owner.epoch, self.owner.holder
        self.document = state.snapshot(primary)
        self.router = create_app(self.cfg).state.router
        self.addAsyncCleanup(self.router.engines.aclose)
        self.router.standby = True
        self.router.lease = FileLease(self.root / "lease.json", "standby", 30)
        self.probes = 0
        # The primary's handoff answer, or None once it has stopped.
        self.answer = None

    def transport(self, request):
        if self.answer is None:
            raise httpx.ConnectError("primary stopped", request=request)
        if request.url.path == "/ready":
            self.probes += 1
            return httpx.Response(200, json={"control_ready": True})
        return self.answer()

    async def shadow(self):
        loop = asyncio.create_task(
            standby_loop(
                self.router,
                "http://primary",
                self.router.lease,
                probe_interval_s=0.005,
                takeover_after=2,
                transport=httpx.MockTransport(self.transport),
                token=CONTROL_TOKEN,
            )
        )

        async def cancel():
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop

        self.addAsyncCleanup(cancel)
        return loop

    async def until(self, condition):
        async with asyncio.timeout(10):
            while not condition():
                await asyncio.sleep(0.005)


class MalformedAnswerTests(ShadowCase):
    async def test_a_handoff_signature_outside_ascii_is_a_failed_poll_and_shadowing_goes_on(self):
        signed = handoff_response({**self.document, "at": time.time()})
        self.answer = lambda: httpx.Response(
            200, content=signed.content, headers={state.SIGNATURE_HEADER: b"sha256=\xff"}
        )
        with self.assertLogs("narwhal.standby", "WARNING") as logs:
            loop = await self.shadow()
            await self.until(lambda: self.probes >= 5)
        self.assertFalse(loop.done())
        self.assertFalse(self.router.primary_seen)
        self.assertIn("handoff signature does not match", "\n".join(logs.output))
        self.answer = lambda: handoff_response({**self.document, "at": time.time()})
        await self.until(lambda: self.router.primary_seen)
        self.assertEqual(self.router.failover_blocked, "")

    async def test_a_standby_loop_that_stops_on_an_error_names_it_instead_of_shadowing(self):
        self.answer = lambda: handoff_response({**self.document, "at": time.time()})
        with (
            patch.object(self.router.lease, "read", side_effect=RuntimeError("store bug")),
            self.assertLogs("narwhal.standby", "ERROR"),
        ):
            loop = await self.shadow()
            await asyncio.wait_for(loop, timeout=10)
        self.assertEqual(
            self.router.failover_blocked, "standby polling stopped: RuntimeError: store bug"
        )
        self.assertEqual(lease_role(self.router), "fenced")
        self.assertFalse(self.router.primary_seen)


class IncompatibleReleaseTests(ShadowCase):
    """A standby behind a primary of another handoff version says so once and keeps shadowing.

    On a lease file it never serves.
    """

    async def test_a_standby_behind_an_earlier_release_names_it_once_and_never_serves(self):
        # An earlier release writes handoff version 1 and signs none.
        earlier = {**self.document, "schema_version": 1}
        self.answer = lambda: httpx.Response(200, json={**earlier, "at": time.time()})
        reason = (
            "incompatible handoff version: the primary writes version 1 and this router reads "
            "version 2, so the primary runs an earlier release; upgrade both routers together "
            "by stopping both and starting both on the same release"
        )
        with self.assertLogs("narwhal.standby", "WARNING") as logs:
            loop = await self.shadow()
            await self.until(lambda: self.probes >= 20)
            self.assertEqual(self.router.failover_blocked, f"no fresh handoff: {reason}")
            self.assertFalse(self.router.primary_seen)
            # The primary stops and frees its lease; a lease file never starts the pair cold.
            self.answer = None
            self.owner.release()
            probes = self.probes
            await asyncio.sleep(0.2)
            self.assertEqual(self.probes, probes)
            self.assertFalse(loop.done())
            self.assertFalse(self.router.lease.owned)
            self.assertTrue(self.router.standby)
            self.assertEqual(self.router.failover_blocked, f"no fresh handoff: {reason}")
        self.assertEqual(
            [(record.levelname, record.getMessage()) for record in logs.records],
            [("ERROR", f"refused the primary's handoff: {reason}")],
        )
        self.assertEqual(self.router.state()["ha"]["blocked"], f"no fresh handoff: {reason}")

    async def test_a_signed_handoff_of_a_later_version_is_refused_and_shadowing_goes_on(self):
        self.answer = lambda: handoff_response(self.document)
        loop = await self.shadow()
        await self.until(lambda: self.router.primary_seen)
        self.answer = lambda: handoff_response({**self.document, "schema_version": 99})
        with self.assertLogs("narwhal.standby", "ERROR") as logs:
            await self.until(lambda: not self.router.primary_seen)
            probes = self.probes
            await self.until(lambda: self.probes >= probes + 10)
        self.assertFalse(loop.done())
        self.assertIn("so the primary runs a later release", logs.output[0])
        self.assertEqual(len(logs.output), 1)

    async def test_a_handoff_an_earlier_release_saved_does_not_end_shadowing(self):
        self.cfg.state_path.write_text(json.dumps({**self.document, "schema_version": 1}))
        self.answer = lambda: handoff_response({**self.document, "at": time.time()})
        with self.assertLogs("narwhal.standby", "WARNING") as logs:
            await self.shadow()
            await self.until(lambda: self.router.primary_seen)
        self.assertIn("ignoring the saved handoff", logs.output[0])
        self.assertEqual(json.loads(self.cfg.state_path.read_text())["schema_version"], 2)

    def test_an_earlier_version_is_named_before_its_missing_signature(self):
        body = json.dumps({**self.document, "schema_version": 1}).encode()
        with self.assertRaisesRegex(state.HandoffIncompatible, "runs an earlier release"):
            state.verified(body, None, CONTROL_TOKEN)


class SignedHandoffTests(FleetCase):
    """A standby shadows only a handoff the primary signed under the pair's control token.

    The handoff is at or after the newest one it accepted and within the handoff age.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        owner = FileLease(self.root / "lease.json", "primary", 30)
        self.assertTrue(owner.claim())
        self.addCleanup(owner.release)
        self.primary = create_app(self.cfg).state.router
        self.addAsyncCleanup(self.primary.engines.aclose)
        self.primary.lease_epoch, self.primary.lease_holder = owner.epoch, owner.holder
        self.standby = create_app(self.cfg).state.router
        self.addAsyncCleanup(self.standby.engines.aclose)
        self.standby.standby = True
        self.standby.lease = FileLease(self.root / "lease.json", "standby", 30)

    def document(self, served, age_s=0.0):
        self.primary.served = served
        return {**state.snapshot(self.primary), "at": time.time() - age_s}

    async def shadow(self, answers):
        """Serve each of `answers` to one handoff read in turn, the last one from then on.

        Return whether the standby vouched for the primary after each, and the handoff it saved.
        """
        reads, seen = [], []

        def transport(request):
            if request.url.path == "/ready":
                # Each probe follows the standby's verdict on the read before it.
                if reads:
                    seen.append(self.standby.primary_seen)
                return httpx.Response(200, json={"ready": True})
            # The standby reads the handoff without the token: only the primary signs.
            self.assertNotIn("authorization", request.headers)
            reads.append(None)
            return answers[min(len(reads), len(answers)) - 1]

        loop = asyncio.create_task(
            standby_loop(
                self.standby,
                "http://primary",
                self.standby.lease,
                probe_interval_s=0.005,
                takeover_after=10_000,
                transport=httpx.MockTransport(transport),
                token=CONTROL_TOKEN,
            )
        )
        try:
            async with asyncio.timeout(5):
                while len(seen) < len(answers) + 2:
                    await asyncio.sleep(0.001)
        finally:
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop
        self.assertTrue(self.standby.standby)
        return seen, state.load(self.cfg.state_path)

    async def test_a_signed_current_handoff_is_shadowed(self):
        seen, saved = await self.shadow([handoff_response(self.document(9))])
        self.assertTrue(all(seen))
        self.assertEqual(saved["counters"]["served"], 9)

    async def test_a_forged_handoff_is_refused(self):
        document = self.document(9)
        body = json.dumps(document).encode()
        signed = handoff_response(document)
        tampered = json.dumps({**document, "ejected": ["p", "d"]}).encode()
        forged = {
            "unsigned": httpx.Response(200, json=document),
            "signed with another token": handoff_response(document, token="0" * 64),
            "a signature of another body": httpx.Response(
                200,
                content=tampered,
                headers={state.SIGNATURE_HEADER: signed.headers[state.SIGNATURE_HEADER]},
            ),
            "an empty signature": httpx.Response(
                200, content=body, headers={state.SIGNATURE_HEADER: ""}
            ),
            # An unsigned version it cannot read would otherwise end the shadowing.
            "an unsigned newer version": httpx.Response(
                200, json={**document, "schema_version": 99}
            ),
        }
        for name, answer in forged.items():
            with self.subTest(name):
                self.cfg.state_path.unlink(missing_ok=True)
                seen, saved = await self.shadow([answer])
                self.assertFalse(any(seen))
                self.assertIsNone(saved)

    async def test_a_replayed_earlier_handoff_is_refused(self):
        earlier = handoff_response(self.document(3, age_s=1.0))
        later = handoff_response(self.document(9))
        seen, saved = await self.shadow([later, earlier])
        self.assertEqual(seen[0], True)
        self.assertFalse(any(seen[1:]))
        self.assertEqual(saved["counters"]["served"], 9)

    async def test_a_handoff_older_than_the_handoff_age_is_refused(self):
        seen, saved = await self.shadow([handoff_response(self.document(9, age_s=31.0))])
        self.assertFalse(any(seen))
        self.assertIsNone(saved)

    async def test_the_primary_signs_its_handoff_and_reads_need_no_token(self):
        app = create_app(self.cfg)
        router = app.state.router
        self.addAsyncCleanup(router.engines.aclose)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://router") as client:
            response = await client.get("/narwhal/handoff")
        self.assertEqual(response.status_code, 200)
        signature = response.headers[state.SIGNATURE_HEADER]
        self.assertNotIn(CONTROL_TOKEN, signature)
        doc = state.verified(response.content, signature, CONTROL_TOKEN)
        self.assertEqual(doc["schema"], "narwhal.handoff")
        with self.assertRaises(state.HandoffRefused):
            state.verified(response.content, signature, "0" * 64)
        # A header byte outside ASCII, which the client reads as Latin-1, is a bad signature.
        for forged in ("sha256=\xff", signature[:-1] + "\xe9", "\u00ff" * 71):
            with self.subTest(signature=forged), self.assertRaises(state.HandoffRefused):
                state.verified(response.content, forged, CONTROL_TOKEN)


class ClaimFirstTests(FleetCase):
    async def start(self, holder_first: bool):
        if holder_first:
            peer = FileLease(self.root / "lease.json", "peer", 30)
            self.assertTrue(peer.claim())
            self.addCleanup(peer.release)
        probes = []

        def transport(request):
            probes.append(request.url.path)
            return httpx.Response(503, json={"ready": False, "control_ready": False})

        app = create_app(
            self.cfg,
            standby_of="http://peer",
            claim_first=True,
            standby_probe_interval_s=0.01,
            standby_transport=httpx.MockTransport(transport),
            lease=FileLease(self.root / "lease.json", "primary", 30),
        )
        return app, probes

    async def test_a_first_start_that_loses_the_claim_shadows_its_peer(self):
        app, probes = await self.start(holder_first=True)
        async with app.router.lifespan_context(app):
            async with asyncio.timeout(2):
                while "/ready" not in probes:
                    await asyncio.sleep(0.01)
            self.assertTrue(app.state.router.standby)
            self.assertEqual(app.state.router.failover_blocked, "")

    async def test_a_first_start_that_wins_the_claim_runs_no_takeover_loop(self):
        app, probes = await self.start(holder_first=False)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.1)
            self.assertFalse(app.state.router.standby)
            self.assertEqual(app.state.router.lease_holder, "primary")
        self.assertEqual(probes, [])


class ShutdownHandoffTests(FleetCase):
    async def test_standby_shutdown_preserves_polled_primary_handoff(self):
        owner = FileLease(self.root / "lease.json", "primary", 30)
        self.assertTrue(owner.claim())
        self.addCleanup(owner.release)
        primary = create_app(self.cfg).state.router
        self.addAsyncCleanup(primary.engines.aclose)
        primary.served = 9
        primary.lease_epoch, primary.lease_holder = owner.epoch, owner.holder
        document = state.snapshot(primary)

        def transport(request):
            if request.url.path == "/ready":
                return httpx.Response(200, json={"ready": True})
            self.assertEqual(request.url.path, "/narwhal/handoff")
            return handoff_response(document)

        app = create_app(
            self.cfg,
            standby_of="http://primary",
            standby_probe_interval_s=0.01,
            standby_transport=httpx.MockTransport(transport),
            lease=FileLease(self.root / "lease.json", "standby", 30),
        )
        async with app.router.lifespan_context(app):
            async with asyncio.timeout(2):
                while not self.cfg.state_path.exists():
                    await asyncio.sleep(0.01)
            before = self.cfg.state_path.read_bytes()
            self.assertEqual(json.loads(before)["counters"]["served"], 9)
            self.assertTrue(app.state.router.standby)
            self.assertEqual(app.state.router.served, 0)
        self.assertEqual(self.cfg.state_path.read_bytes(), before)

    async def test_active_shutdown_saves_latest_completed_work(self):
        app = create_app(self.cfg)
        async with app.router.lifespan_context(app):
            app.state.router.served = 11
            self.assertFalse(self.cfg.state_path.exists())
        self.assertEqual(state.load(self.cfg.state_path)["counters"]["served"], 11)

    async def test_fenced_shutdown_preserves_existing_handoff(self):
        app = create_app(self.cfg)
        async with app.router.lifespan_context(app):
            app.state.router.served = 7
            state.write(self.cfg.state_path, state.snapshot(app.state.router))
            before = self.cfg.state_path.read_bytes()
            app.state.router.standby = True
            app.state.router.served = 0
        self.assertEqual(self.cfg.state_path.read_bytes(), before)

    async def test_lease_expiry_during_cleanup_prevents_final_write(self):
        clock = [100.0]
        lease = FileLease(
            self.root / "lease.json",
            "primary",
            30,
            wall_clock=lambda: clock[0],
            monotonic_clock=lambda: clock[0],
        )
        app = create_app(self.cfg, lease=lease)
        original_close = app.state.router.engines.aclose

        async def expire_and_close():
            clock[0] += 60
            await original_close()

        with patch.object(app.state.router.engines, "aclose", side_effect=expire_and_close):
            async with app.router.lifespan_context(app):
                app.state.router.served = 7
                state.write(self.cfg.state_path, state.snapshot(app.state.router))
                before = self.cfg.state_path.read_bytes()
                app.state.router.served = 8
        self.assertEqual(self.cfg.state_path.read_bytes(), before)


class YieldControlTests(FleetCase):
    async def test_a_lease_holder_hands_off_as_shutdown_starts(self):
        lease = FileLease(self.root / "lease.json", "primary", 30)
        app = create_app(self.cfg, lease=lease)
        async with app.router.lifespan_context(app):
            router = app.state.router
            self.assertTrue(lease.owned)
            router.served = 5
            await app.state.yield_control()
            self.assertTrue(router.standby)
            self.assertEqual(router.failover_blocked, "shutting down")
            self.assertEqual(state.load(self.cfg.state_path)["counters"]["served"], 5)
            # The standby claims the lease while this process still drains.
            standby = FileLease(self.root / "lease.json", "standby", 30)
            self.assertTrue(standby.claim())
            self.addCleanup(standby.release)
            # Requests that finish during the drain do not overwrite the handoff.
            router.served = 6
        self.assertEqual(state.load(self.cfg.state_path)["counters"]["served"], 5)

    async def test_a_router_without_a_lease_keeps_control_through_the_drain(self):
        app = create_app(self.cfg)
        async with app.router.lifespan_context(app):
            await app.state.yield_control()
            self.assertFalse(app.state.router.standby)
            app.state.router.served = 3
        self.assertEqual(state.load(self.cfg.state_path)["counters"]["served"], 3)


class YieldingServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_server_stops_accepting_before_it_yields_control(self):
        import uvicorn

        from narwhal.cli import YieldingServer

        order = []

        class App:
            pass

        app = App()
        app.state = type(
            "State",
            (),
            {
                "yield_control": staticmethod(lambda: order.append("yield")),
                "begin_shutdown": staticmethod(lambda: order.append("begin")),
            },
        )()
        server = YieldingServer(uvicorn.Config(app, timeout_graceful_shutdown=0), drain_s=0)

        class Listener:
            def close(self):
                order.append("close")

        class Connection:
            def shutdown(self):
                order.append("shutdown")

        server.servers = [Listener()]
        server.server_state.connections.add(Connection())
        lifespan = AsyncMock(side_effect=lambda: order.append("lifespan"))
        server.lifespan = type("Lifespan", (), {"shutdown": lifespan})()
        with self.assertLogs("uvicorn.error", "INFO") as logs:
            await server.shutdown()
        # Requests that reach the router before the yield are admitted under the lease, and
        # each shutdown step runs once.
        self.assertEqual(order, ["begin", "close", "shutdown", "yield", "lifespan"])
        self.assertEqual(logs.output[0], "INFO:uvicorn.error:Shutting down")


class ShutdownDrainTests(unittest.IsolatedAsyncioTestCase):
    """A load balancer that reuses a keep-alive connection after SIGTERM gets a response."""

    async def start(self, drain_s: float):
        import uvicorn

        from narwhal.cli import YieldingServer

        events = []

        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                while True:
                    kind = (await receive())["type"]
                    await send({"type": f"{kind}.complete"})
                    if kind == "lifespan.shutdown":
                        return
            headers = [(b"content-length", b"2")]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": b"ok"})

        app.state = type(
            "State",
            (),
            {
                "yield_control": staticmethod(lambda: events.append("yield")),
                "begin_shutdown": staticmethod(lambda: events.append("begin")),
            },
        )()
        config = uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=1
        )
        server = YieldingServer(config, drain_s=drain_s)
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        return server, task, port, events

    async def request(self, reader, writer) -> bytes:
        writer.write(b"GET / HTTP/1.1\r\nhost: router\r\n\r\n")
        await writer.drain()
        return await asyncio.wait_for(reader.readuntil(b"ok"), timeout=2)

    async def test_a_reused_connection_is_served_during_the_drain(self):
        server, task, port, events = await self.start(drain_s=0.5)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self.assertIn(b"200 OK", await self.request(reader, writer))
        server.should_exit = True
        # uvicorn checks `should_exit` every 0.1 s, so shutdown has begun by now.
        await asyncio.sleep(0.2)
        # Readiness refuses, but the reused connection and a new one are still served.
        self.assertEqual(events, ["begin"])
        self.assertIn(b"200 OK", await self.request(reader, writer))
        new_reader, new_writer = await asyncio.open_connection("127.0.0.1", port)
        self.assertIn(b"200 OK", await self.request(new_reader, new_writer))
        new_writer.close()
        # Once the drain ends, the router stops listening, closes the idle connection, then
        # yields control.
        self.assertEqual(await asyncio.wait_for(reader.read(), timeout=2), b"")
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        await asyncio.wait_for(task, timeout=5)
        self.assertEqual(events, ["begin", "yield"])
