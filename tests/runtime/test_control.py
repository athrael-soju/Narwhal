import asyncio
import contextlib
import math
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from narwhal.runtime import control
from narwhal.runtime.control import Standby, router_lease, take_control
from narwhal.runtime.lease import LeaseError, LeaseOptions


class FakeLease:
    def __init__(self, claimed=True, error=None, delay=0.0):
        self.claimed, self.error, self.delay = claimed, error, delay
        self.epoch, self.holder = 7, "router-a"

    def claim(self):
        if self.error is not None:
            raise self.error
        return self.claimed

    def serving_delay(self):
        return self.delay


def router(lease):
    return SimpleNamespace(
        lease=lease, standby=False, failover_blocked="", lease_epoch=0, lease_holder=""
    )


class ArgumentTests(unittest.TestCase):
    def test_claim_first_needs_a_peer(self):
        with self.assertRaisesRegex(ValueError, "claim_first needs standby_of"):
            Standby(claim_first=True)

    def test_a_standby_needs_a_shared_lease(self):
        with self.assertRaisesRegex(ValueError, "requires a shared lease_path"):
            router_lease(None, LeaseOptions(), Standby(peer="http://a"), "router", "token")

    def test_conflicting_lease_arguments_are_refused_before_timing_ranges(self):
        options = LeaseOptions(path="/tmp/lease")
        with self.assertRaisesRegex(ValueError, "give one of lease"):
            router_lease(FakeLease(), options, Standby(probe_interval_s=0), "router", "token")

    def test_timings_are_checked_finite_before_positive(self):
        standby = Standby(probe_interval_s=math.nan, max_handoff_age_s=0)
        with self.assertRaisesRegex(ValueError, "standby_probe_interval_s must be finite"):
            router_lease(FakeLease(), LeaseOptions(), standby, "router", "token")
        standby = Standby(probe_interval_s=0, max_handoff_age_s=0)
        with self.assertRaisesRegex(ValueError, "standby_max_handoff_age_s must be positive"):
            router_lease(FakeLease(), LeaseOptions(), standby, "router", "token")

    def test_a_given_lease_is_returned(self):
        lease = FakeLease()
        self.assertIs(router_lease(lease, LeaseOptions(), Standby(), "router", "token"), lease)


class TakeControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = []

        async def lease_renew_loop(*args, **kwargs):
            self.started.append("lease_renew_loop")
            await asyncio.Event().wait()

        async def standby_loop(*args, **kwargs):
            self.started.append("standby_loop")
            await asyncio.Event().wait()

        for fake in (lease_renew_loop, standby_loop):
            patcher = patch.object(control, fake.__name__, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def take(self, router, standby=None):
        tasks = await take_control(
            router, standby or Standby(), renew_interval_s=1.0, token="token", on_lost=lambda: None
        )
        await asyncio.sleep(0)
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return tasks

    async def test_a_claim_records_the_epoch_and_waits_out_an_unseen_holder(self):
        target = router(FakeLease(delay=2.5))
        with patch.object(control.asyncio, "sleep", AsyncMock()) as sleep:
            tasks = await take_control(
                target, Standby(), renew_interval_s=1.0, token="token", on_lost=lambda: None
            )
        sleep.assert_awaited_once_with(2.5)
        self.assertEqual((target.lease_epoch, target.lease_holder), (7, "router-a"))
        self.assertFalse(target.standby)
        self.assertEqual(len(tasks), 1)
        tasks[0].cancel()

    async def test_a_lost_claim_without_a_peer_fences_the_router(self):
        target = router(FakeLease(claimed=False))
        await self.take(target)
        self.assertTrue(target.standby)
        self.assertEqual(target.failover_blocked, "lease held by another router")

    async def test_an_unavailable_lease_without_a_peer_fences_the_router(self):
        target = router(FakeLease(error=LeaseError("store down")))
        await self.take(target)
        self.assertTrue(target.standby)
        self.assertEqual(target.failover_blocked, "lease unavailable: store down")

    async def test_a_standby_shadows_its_peer_and_cancels_that_loop_first(self):
        target = router(FakeLease())
        tasks = await self.take(target, Standby(peer="http://a"))
        self.assertTrue(target.standby)
        self.assertEqual(target.failover_blocked, "")
        self.assertEqual(
            [task.get_coro().__name__ for task in tasks], ["standby_loop", "lease_renew_loop"]
        )

    async def test_a_lost_claim_first_shadows_the_peer(self):
        target = router(FakeLease(claimed=False))
        await self.take(target, Standby(peer="http://a", claim_first=True))
        self.assertEqual(target.failover_blocked, "")
        self.assertIn("standby_loop", self.started)

    async def test_a_standby_without_a_lease_is_refused(self):
        with self.assertRaisesRegex(ValueError, "requires a shared lease"):
            await self.take(router(None), Standby(peer="http://a"))
