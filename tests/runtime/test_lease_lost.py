"""A router whose lease renewal failed serves again once the store answers.

It serves again only if it still holds its epoch. Otherwise it exits, and its supervisor starts it
again as the standby. Meanwhile its /health tells its pod's readiness probe.
"""

from __future__ import annotations

import asyncio
import contextlib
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
    """A lease this router held, whose every renewal fails.

    The store answers a read only after `unreachable` reads.
    """

    holder = "router-0:4f2a"
    epoch = 3
    owned = True

    def __init__(self, unreachable: int, claims: int | None = None) -> None:
        self.unreachable = unreachable
        self.reads = 0
        # The epoch a claim takes once the store answers, or None when another router holds it.
        self.claims = claims
        self.released: list[int] = []
        # Claims the store fails after a read answered, as a store that flaps.
        self.failed_claims = 0

    def claim(self) -> bool:
        if self.failed_claims:
            self.failed_claims -= 1
            raise LeaseError("cannot read Lease narwhal-router: Unavailable: ReadTimeout")
        if self.claims is None:
            return False
        self.epoch = self.claims
        return True

    def release(self) -> None:
        self.released.append(self.epoch)

    def renew(self) -> bool:
        return False

    def read(self) -> None:
        self.reads += 1
        if self.reads <= self.unreachable:
            raise LeaseError("cannot read Lease narwhal-router: Unavailable: ConnectTimeout")


class LeaseLostTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_fenced_router_waits_for_the_lease_store_then_asks_to_exit(self):
        # A router fenced while its node was cut off stops answering 503 once the node returns and
        # the store answers. Otherwise the pair has no standby until someone deletes its pod.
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

    async def test_a_claim_that_takes_a_new_epoch_is_released_and_the_router_exits(self):
        # The witness or a lease file gives a new epoch once this router's own expired: other
        # holders may have come and gone, so the router's state is no longer the fleet's.
        lease = LostLease(unreachable=0, claims=4)
        lease.failed_claims = 2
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
        with self.assertLogs("narwhal.standby", "WARNING"):
            await asyncio.wait_for(
                standby.lease_renew_loop(
                    router,  # type: ignore[arg-type]
                    0.01,
                    on_lost=lambda: stops.append(router.exit_status),
                ),
                timeout=5,
            )
        # A claim the store failed waits for the store again, and decides nothing.
        self.assertEqual(lease.reads, 3)
        self.assertEqual(lease.released, [4])
        self.assertEqual(stops, [standby.LEASE_LOST_EXIT])

    async def test_a_lease_file_whose_storage_returns_in_time_keeps_the_router_serving(self):
        # A new primary that fences while its lease store stalls must not restart when no other
        # router has taken the lease, or clients meet no router for seconds.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        storage = Path(folder.name) / "lease"
        storage.mkdir()
        lease = FileLease(storage / "lease.json", "router-a:4f2a", 30.0, safety_margin_s=1.0)
        self.assertTrue(lease.claim())
        epoch = lease.epoch
        router = types.SimpleNamespace(
            lease=lease,
            standby=False,
            lease_lost=False,
            failover_blocked="",
            exit_status=0,
            lease_epoch=epoch,
            lease_holder=lease.holder,
        )
        lost = storage.with_name("unmounted")
        storage.rename(lost)
        stops: list[int] = []
        with (
            patch.object(standby, "STORE_RETRY_MAX_S", 0.02),
            self.assertLogs("narwhal.standby") as logged,
        ):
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
            self.assertTrue(router.standby)
            lost.rename(storage)
            async with asyncio.timeout(5):
                while router.lease_lost:
                    await asyncio.sleep(0.01)
            # It renews again at its epoch.
            await asyncio.sleep(0.1)
            self.assertFalse(task.done())
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.assertEqual(stops, [])
        self.assertEqual((router.standby, router.failover_blocked), (False, ""))
        self.assertEqual(lease.epoch, epoch)
        self.assertTrue(lease.valid())
        self.assertIn("serves again", logged.records[-1].getMessage())

    async def test_a_lease_file_whose_storage_returns_ends_the_fenced_router_too(self):
        # On SSH hosts the lease file's directory lies on shared storage the host can lose.
        # Another router took the lease while it was gone.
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
            # The peer, which still reaches the storage, claims the lease once it expires.
            peer = FileLease(lost / "lease.json", "router-b:9c1e", 3.0, safety_margin_s=1.0)
            await asyncio.sleep(3.1)
            self.assertTrue(peer.claim())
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

            def claim(self) -> bool:
                return False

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
