"""A router whose lease renewal failed exits once the lease store answers, for its supervisor
to start it again as the standby, and its /health tells its pod's readiness probe meanwhile."""

from __future__ import annotations

import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.runtime import standby
from narwhal.runtime.lease import FileLease, LeaseError
from narwhal.serving.app import create_app
from tests.fixtures import fleet


class LostLease:
    """A lease this router held: every renewal fails, and the store answers a read only after
    `unreachable` reads."""

    holder = "router-0:4f2a"
    epoch = 3
    owned = True

    def __init__(self, unreachable: int) -> None:
        self.unreachable = unreachable
        self.reads = 0

    def renew(self) -> bool:
        return False

    def read(self) -> None:
        self.reads += 1
        if self.reads <= self.unreachable:
            raise LeaseError("cannot read Lease narwhal-router: Unavailable: ConnectTimeout")


class LeaseLostTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_fenced_router_waits_for_the_lease_store_then_asks_to_exit(self):
        # A router fenced while its node was cut off kept answering 503 for ten minutes after
        # the node came back, and the pair had no standby until someone deleted its pod.
        lease = LostLease(unreachable=3)
        router = types.SimpleNamespace(
            lease=lease,
            standby=False,
            lease_lost=False,
            failover_blocked="",
            exit_status=0,
            lease_epoch=3,
            lease_holder=lease.holder,
        )
        stops: list[int] = []
        with (
            patch.object(standby, "STORE_RETRY_MAX_S", 0.02),
            self.assertLogs("narwhal.standby", "WARNING") as logged,
        ):
            await asyncio.wait_for(
                standby.lease_renew_loop(
                    router,  # type: ignore[arg-type]
                    0.01,
                    on_lost=lambda: stops.append(router.exit_status),
                ),
                timeout=5,
            )
        # It is fenced at once, and asks to stop only once a read reached the store.
        self.assertTrue(router.standby)
        self.assertTrue(router.lease_lost)
        self.assertEqual(router.failover_blocked, "lease renewal failed")
        self.assertEqual(lease.reads, 4)
        self.assertEqual(stops, [standby.LEASE_LOST_EXIT])
        self.assertNotEqual(standby.LEASE_LOST_EXIT, 0)
        lines = [record.getMessage() for record in logged.records]
        self.assertEqual(len(lines), 3, lines)
        self.assertIn("lease renewal failed for epoch 3", lines[0])
        self.assertIn("waiting for the lease store to answer", lines[1])
        self.assertIn("exiting with status 3", lines[2])

    async def test_a_lease_file_whose_storage_returns_ends_the_fenced_router_too(self):
        # On SSH hosts the lease file's directory lies on shared storage the host can lose.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        storage = Path(folder.name) / "lease"
        storage.mkdir()
        lease = FileLease(storage / "lease.json", "router-a:4f2a", 3.0, safety_margin_s=1.0)
        self.assertTrue(lease.claim())
        router = types.SimpleNamespace(
            lease=lease,
            standby=False,
            lease_lost=False,
            failover_blocked="",
            exit_status=0,
            lease_epoch=lease.epoch,
            lease_holder=lease.holder,
        )
        lost = storage.with_name("unmounted")
        storage.rename(lost)
        stops: list[int] = []
        with patch.object(standby, "STORE_RETRY_MAX_S", 0.02), self.assertLogs("narwhal.standby"):
            task = asyncio.create_task(
                standby.lease_renew_loop(
                    router,  # type: ignore[arg-type]
                    0.01,
                    on_lost=lambda: stops.append(router.exit_status),
                )
            )
            async with asyncio.timeout(5):
                while not router.lease_lost:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
            self.assertEqual(stops, [])
            lost.rename(storage)
            await asyncio.wait_for(task, timeout=5)
        self.assertEqual(stops, [standby.LEASE_LOST_EXIT])


class HeldPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_renewal_carries_the_engines_the_holder_keeps_out(self):
        written: list[dict[str, str]] = []

        class Held:
            holder, epoch, owned = "router-1:77c1", 4, True

            def __init__(self) -> None:
                self.held: dict[str, str] = {}

            def renew(self) -> bool:
                written.append(dict(self.held))
                return len(written) < 3

            def read(self) -> None:
                return None

        outs = [{"n2": "blocked: fabric n2->n1"}, {}]
        router = types.SimpleNamespace(
            lease=Held(),
            standby=False,
            lease_lost=False,
            failover_blocked="",
            exit_status=0,
            lease_epoch=4,
            lease_holder="router-1:77c1",
            lifecycle=types.SimpleNamespace(held_out=lambda: outs.pop(0) if outs else {}),
        )
        with self.assertLogs("narwhal.standby", "ERROR"):
            await asyncio.wait_for(
                standby.lease_renew_loop(router, 0.01),  # type: ignore[arg-type]
                timeout=5,
            )
        self.assertEqual(written, [{"n2": "blocked: fabric n2->n1"}, {}, {}])


class LostLeaseHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = create_app(fleet(Path(folder.name), engines=("e0", "e1")))
        self.router = app.state.router
        self.addAsyncCleanup(self.router.engines.aclose)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://router"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_health_answers_503_once_the_lease_is_lost_and_200_on_a_standby(self):
        self.router.standby = True
        response = await self.client.get("/health")
        self.assertEqual((response.status_code, response.json()["status"]), (200, "standby"))
        # A transient takeover block on a standby keeps its pod Ready.
        self.router.failover_blocked = "no fresh handoff"
        response = await self.client.get("/health")
        self.assertEqual((response.status_code, response.json()["status"]), (200, "fenced"))
        self.router.lease_lost = True
        self.router.failover_blocked = "lease renewal failed"
        response = await self.client.get("/health")
        self.assertEqual((response.status_code, response.json()["status"]), (503, "fenced"))
