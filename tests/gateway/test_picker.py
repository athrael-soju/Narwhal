"""The endpoint picker sends a request only to the router that holds the router Lease.

It does so while the router's pod is Ready and the Lease is renewed. It never picks the standby.
"""

import unittest

from narwhal.gateway import metrics
from narwhal.gateway import picker as p

PODS = ("router-0", "router-1")
ADDRESSES = {"router-0": "10.244.1.5", "router-1": "10.244.2.7"}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def lease(holder, epoch=1, version="10", uid="lease-uid", duration=5, process="0f3a"):
    """Return the Lease as a router writes it: its holderIdentity is `<pod>:<process id>`."""
    return {
        "metadata": {"uid": uid, "resourceVersion": version},
        "spec": {
            "holderIdentity": f"{holder}:{process}" if holder else "",
            "leaseTransitions": epoch,
            "leaseDurationSeconds": duration,
        },
    }


def pod(name, *, ready=True, container="containerd://a", deleting=False, address=None):
    status = {
        "phase": "Running",
        "podIP": ADDRESSES[name] if address is None else address,
        "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        "containerStatuses": [
            {"name": "router", "containerID": container, "state": {"running": {}}}
        ],
    }
    metadata = {"name": name}
    if deleting:
        metadata["deletionTimestamp"] = "2026-11-28T00:00:00Z"
    return {"metadata": metadata, "status": status}


def endpoint(name):
    return f"{ADDRESSES[name]}:8000"


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.picker = p.Picker(PODS, 8000, clock=self.clock)
        for name in PODS:
            self.picker.observe_pod(name, pod(name))

    def renew(self, holder="router-0", version="11", **fields):
        self.picker.observe_lease(lease(holder, version=version, **fields), written=True)

    def test_the_ready_holder_is_picked(self):
        self.renew()
        found = self.picker.pick()
        self.assertEqual(found, p.Pick("router-0", endpoint("router-0")))
        self.assertEqual(self.picker.picks, {"router-0": 1})

    def test_a_holder_that_is_not_ready_is_not_picked_and_neither_is_the_standby(self):
        self.renew()
        for change in (
            pod("router-0", ready=False),
            pod("router-0", deleting=True),
            pod("router-0", address=""),
            pod("router-0", container=""),
            None,
        ):
            with self.subTest(change=change):
                self.picker.observe_pod("router-0", change)
                found = self.picker.pick()
                self.assertEqual(found.endpoint, "")
                self.assertEqual(found.reason, p.NOT_READY)
        self.assertEqual(self.picker.picks, {})
        self.assertEqual(self.picker.refusals, {p.NOT_READY: 5})

    def test_picks_follow_the_lease_to_the_new_holder(self):
        self.renew()
        self.assertEqual(self.picker.pick().endpoint, endpoint("router-0"))
        # The active router stops: its pod is deleted and it releases the Lease.
        self.picker.observe_pod("router-0", pod("router-0", deleting=True))
        self.assertEqual(self.picker.pick().reason, p.NOT_READY)
        self.renew("", version="12")
        self.assertEqual(self.picker.pick().reason, p.RELEASED)
        self.renew("router-1", epoch=2, version="13")
        self.assertEqual(self.picker.pick(), p.Pick("router-1", endpoint("router-1")))
        # The replaced router-0 comes back as the standby: still never picked.
        self.picker.observe_pod("router-0", pod("router-0", container="containerd://b"))
        for _ in range(3):
            self.assertEqual(self.picker.pick().router, "router-1")
        self.assertEqual(self.picker.picks, {"router-0": 1, "router-1": 4})
        self.assertEqual(self.picker.lease_changes, 2)

    def test_the_standby_is_never_picked(self):
        """Whatever the pods and the Lease say, a pick is the Lease holder's address."""
        states = [
            lease("router-0", version="20"),
            lease("router-1", epoch=2, version="21"),
            lease("", epoch=2, version="22"),
            lease("someone-else", epoch=3, version="23"),
            None,
        ]
        for step, state in enumerate(states):
            self.picker.observe_lease(state, written=True)
            for ready in (True, False):
                for name in PODS:
                    self.picker.observe_pod(name, pod(name, ready=ready))
                    found = self.picker.pick()
                    identity = (state or {}).get("spec", {}).get("holderIdentity", "")
                    holder = identity.partition(":")[0]
                    if found.endpoint:
                        self.assertEqual(found.router, holder, step)
                        self.assertEqual(found.endpoint, endpoint(holder), step)

    def test_a_lease_that_stopped_being_renewed_is_not_picked(self):
        self.renew()
        self.clock.now += 3.4
        self.assertEqual(self.picker.pick().router, "router-0")
        # The holder fences itself 4 s after it sent its last renewal with the default timings,
        # and the picker allows half a second for that renewal to reach it.
        self.clock.now += 0.1
        self.assertEqual(self.picker.pick().reason, p.STALE)
        self.renew(version="12")
        self.assertEqual(self.picker.pick().router, "router-0")

    def test_a_late_renewal_never_leaves_a_fenced_holder_picked(self):
        # The holder sends its last renewal at 0 and fences at 4 s, the 5 s Lease less its 1 s
        # margin, the picker's own. The renewal reaches the picker up to half a second late.
        for delay in (0.0, 0.25, p.EVENT_DELAY_S):
            with self.subTest(delay=delay):
                self.clock.now = 100.0 + delay
                self.renew(version=str(int(delay * 100) + 20))
                self.clock.now = 100.0 + 4.0
                self.assertEqual(self.picker.pick().reason, p.STALE)

    def test_a_lease_read_at_start_counts_once_the_holder_renews_it(self):
        self.picker.observe_lease(lease("router-0"), written=False)
        self.assertEqual(self.picker.pick().reason, p.UNCONFIRMED)
        # Read again, as after an expired watch: the same version stays unconfirmed.
        self.picker.observe_lease(lease("router-0"), written=False)
        self.assertEqual(self.picker.pick().reason, p.UNCONFIRMED)
        self.renew()
        self.assertEqual(self.picker.pick().router, "router-0")
        # A renewal the picker already holds keeps the time it first saw it.
        self.clock.now += 4.5
        self.renew()
        self.assertEqual(self.picker.pick().reason, p.STALE)

    def test_a_restarted_holder_container_is_a_standby_until_the_lease_moves(self):
        self.renew()
        self.assertEqual(self.picker.pick().router, "router-0")
        # The router container restarts. The new process starts as router-1's standby.
        self.picker.observe_pod("router-0", pod("router-0", ready=False, container=""))
        self.picker.observe_pod("router-0", pod("router-0", container="containerd://b"))
        self.renew(version="12")
        self.assertEqual(self.picker.pick().reason, p.RESTARTED)
        # Its new process may win the Lease again, at a new epoch, and is then picked.
        self.renew(epoch=2, version="13", process="77c1")
        self.assertEqual(self.picker.pick().router, "router-0")

    def test_a_holder_named_by_its_pod_alone_is_its_pod(self):
        bare = lease("router-1", version="11")
        bare["spec"]["holderIdentity"] = "router-1"
        self.picker.observe_lease(bare, written=True)
        self.assertEqual(self.picker.pick().endpoint, endpoint("router-1"))

    def test_a_holder_that_is_no_router_pod_is_not_picked(self):
        self.renew("router-9")
        self.assertEqual(self.picker.pick().reason, p.UNKNOWN_HOLDER)
        self.picker.observe_lease(None, written=True)
        self.assertEqual(self.picker.pick().reason, p.NO_LEASE)

    def test_the_gateways_subset_must_hold_the_holder(self):
        self.renew()
        self.assertEqual(self.picker.pick([endpoint("router-0")]).router, "router-0")
        found = self.picker.pick([endpoint("router-1")])
        self.assertEqual((found.endpoint, found.reason), ("", p.OUTSIDE_SUBSET))
        self.assertEqual(self.picker.pick([]).reason, p.OUTSIDE_SUBSET)

    def test_synced_once_the_lease_and_every_pod_are_read(self):
        fresh = p.Picker(PODS, 8000, clock=self.clock)
        self.assertFalse(fresh.synced)
        fresh.observe_lease(None, written=False)
        fresh.observe_pod("router-0", None)
        self.assertFalse(fresh.synced)
        fresh.observe_pod("router-1", pod("router-1"))
        self.assertTrue(fresh.synced)
        with self.assertRaises(ValueError):
            fresh.observe_pod("engine-1", pod("router-1"))

    def test_an_ipv6_pod_is_picked_in_brackets(self):
        self.picker.observe_pod("router-0", pod("router-0", address="fd00::5"))
        self.renew()
        self.assertEqual(self.picker.pick().endpoint, "[fd00::5]:8000")

    def test_settings_a_picker_cannot_work_with_are_refused(self):
        for pods, port, margin in (((), 8000, 1.0), (("a", "a"), 8000, 1.0), (PODS, 0, 1.0)):
            with self.subTest(pods=pods, port=port), self.assertRaises(ValueError):
                p.Picker(pods, port, safety_margin_s=margin)
        with self.assertRaises(ValueError):
            p.Picker(PODS, 8000, safety_margin_s=float("nan"))

    def test_the_metrics_count_picks_refusals_and_lease_changes(self):
        self.renew()
        self.picker.pick()
        self.renew("router-1", epoch=2, version="12")
        self.picker.observe_pod("router-1", pod("router-1", ready=False))
        self.picker.pick()
        text = metrics.render(self.picker)
        self.assertIn('narwhal_endpoint_picker_picks_total{router="router-0"} 1\n', text)
        self.assertIn('narwhal_endpoint_picker_picks_total{router="router-1"} 0\n', text)
        self.assertIn(
            'narwhal_endpoint_picker_no_router_total{reason="holder_not_ready"} 1\n', text
        )
        self.assertIn('narwhal_endpoint_picker_no_router_total{reason="no_lease"} 0\n', text)
        self.assertIn("narwhal_endpoint_picker_lease_changes_total 1\n", text)
        self.assertIn("narwhal_endpoint_picker_held_total 0\n", text)
        self.assertIn("narwhal_endpoint_picker_synced 1\n", text)
        for reason in p.REASONS:
            self.assertIn(f'reason="{reason}"', text)


if __name__ == "__main__":
    unittest.main()
