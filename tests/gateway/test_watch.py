"""The endpoint picker's watches read each object by name, then watch it by name alone."""

import threading
import unittest

from narwhal.gateway import picker as p
from narwhal.gateway import watch as w
from narwhal.runtime import kubernetes_api as k
from tests.gateway.test_picker import PODS, endpoint, lease, pod


class ScriptedClient:
    """Answers get and watch from scripts, and stops the run once both are spent."""

    def __init__(self, stop, gets, watches):
        self.stop = stop
        self.gets = list(gets)
        self.watches = list(watches)
        self.calls = []

    def get(self, kind, name, *, namespace=None):
        self.calls.append(("get", kind.plural, name))
        if not self.gets:
            self.stop.set()
            return None
        found = self.gets.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    def watch(self, kind, *, resource_version, namespace=None, labels=None, fields=None, **kw):
        self.calls.append(("watch", kind.plural, resource_version, fields))
        if not self.watches:
            self.stop.set()
            return
        events = self.watches.pop(0)
        if isinstance(events, Exception):
            raise events
        yield from events


def versioned(obj, version):
    obj["metadata"]["resourceVersion"] = version
    return obj


class NamedWatchTests(unittest.TestCase):
    def run_watch(self, kind, name, gets, watches):
        stop = threading.Event()
        client = ScriptedClient(stop, gets, watches)
        seen = []
        watch = w.NamedWatch(
            client,
            kind,
            name,
            lambda obj, written: seen.append((obj, written)),
            poll_s=0,
            backoff=k.Backoff(base_s=0.001, cap_s=0.001),
            clock=iter(range(0, 10_000, 5)).__next__,
        )
        watch.run(stop)
        return client.calls, seen

    def test_it_reads_then_watches_the_one_name_from_the_version_read(self):
        renewed = lease("router-0", version="12")
        calls, seen = self.run_watch(
            k.LEASE,
            "narwhal-router",
            [lease("router-0", version="10")],
            [
                [
                    k.WatchEvent("MODIFIED", renewed),
                    k.WatchEvent("BOOKMARK", {"metadata": {"resourceVersion": "15"}}),
                ]
            ],
        )
        self.assertEqual(calls[0], ("get", "leases", "narwhal-router"))
        self.assertEqual(calls[1], ("watch", "leases", "10", {"metadata.name": "narwhal-router"}))
        # The next watch resumes after the bookmark.
        self.assertEqual(calls[2][2], "15")
        self.assertEqual([written for _, written in seen], [False, True])
        self.assertEqual(seen[1][0], renewed)

    def test_a_deleted_object_is_read_again_until_it_exists(self):
        calls, seen = self.run_watch(
            k.POD,
            "router-0",
            [versioned(pod("router-0"), "3"), None, versioned(pod("router-0"), "9")],
            [[k.WatchEvent("DELETED", versioned(pod("router-0"), "4"))]],
        )
        self.assertEqual([c[0] for c in calls[:4]], ["get", "watch", "get", "get"])
        self.assertEqual([obj is None for obj, _ in seen], [False, True, True, False])

    def test_an_expired_watch_or_a_failure_reads_again(self):
        with self.assertLogs("narwhal.gateway.watch", "INFO") as logs:
            calls, seen = self.run_watch(
                k.LEASE,
                "narwhal-router",
                [lease("router-0"), k.Unavailable(503, "Unavailable", "down"), lease("router-0")],
                [k.Gone(410, "Expired", "too old")],
            )
        self.assertIn("reading it again", logs.output[0])
        self.assertIn("down", logs.output[1])
        self.assertEqual([c[0] for c in calls[:4]], ["get", "watch", "get", "get"])
        self.assertEqual(len(seen), 2)

    def test_the_picker_gets_one_watch_of_the_lease_and_of_each_router(self):
        picker = p.Picker(PODS, 8000)
        found = w.watches(lambda: None, picker, "narwhal-router")
        self.assertEqual(
            [(x.kind.plural, x.name) for x in found],
            [("leases", "narwhal-router"), ("pods", "router-0"), ("pods", "router-1")],
        )
        found[1]._deliver(pod("router-0"), True)
        found[2]._deliver(pod("router-1"), True)
        found[0]._deliver(lease("router-0"), True)
        self.assertTrue(picker.synced)
        self.assertEqual(picker.pick().endpoint, endpoint("router-0"))


class HalfOpenTests(unittest.TestCase):
    """A Lease watch whose connection goes half-open hears nothing and raises nothing."""

    def test_a_silent_lease_watch_is_read_again_within_the_hold_window(self):
        now = [0.0]
        picker = p.Picker(PODS, 8000, clock=lambda: now[0])
        for name in PODS:
            picker.observe_pod(name, pod(name))
        stop = threading.Event()
        picked = []

        class HalfOpen:
            """Renewals arrive while the connection lives; the first one dies after one."""

            def __init__(self):
                self.gets = [lease("router-0", version="10"), lease("router-0", version="20")]
                self.silences = []

            def get(self, kind, name, *, namespace=None):
                return self.gets.pop(0)

            def watch(self, kind, *, resource_version, fields=None, **options):
                self.silences.append(options.get("read_timeout_s"))
                if len(self.silences) == 1:
                    yield k.WatchEvent("MODIFIED", lease("router-0", version="11"))
                    # The connection goes half-open: nothing arrives until the client's read
                    # timeout, the server's own 300 s and a margin when there is none.
                    now[0] += options.get("read_timeout_s") or k.WATCH_TIMEOUT_S + 30
                    raise k.Unavailable(0, "Unavailable", "ReadTimeout: timed out")
                # The next renewal, a second later, on a new connection.
                now[0] += 1
                yield k.WatchEvent("MODIFIED", lease("router-0", version="21"))
                picked.append((now[0], picker.pick().endpoint))
                stop.set()

        client = HalfOpen()
        [watch, *_] = w.watches(lambda: client, picker, "narwhal-router")
        watch._backoff = k.Backoff(base_s=0.001, cap_s=0.001)
        with self.assertLogs("narwhal.gateway.watch", "WARNING"):
            watch.run(stop)
        # The silence ends at the Lease's 5 s less the 1 s margin and the half second for a
        # renewal to arrive, when the picker would stop picking the holder anyway; a request
        # held from then is answered within 10 s.
        self.assertEqual(client.silences, [3.5, 3.5])
        [(at, found)] = picked
        self.assertEqual(found, endpoint("router-0"))
        self.assertLess(at - 3.5, 10.0)

    def test_only_a_lease_with_a_duration_bounds_its_silence(self):
        picker = p.Picker(PODS, 8000, safety_margin_s=1.0)
        self.assertEqual(w.lease_silence(lease("router-0", duration=15), picker), 13.5)
        self.assertEqual(w.lease_silence(lease("router-0", duration=1), picker), w.MIN_SILENCE_S)
        self.assertIsNone(w.lease_silence(lease("router-0", duration=0), picker))
        self.assertIsNone(w.lease_silence({"metadata": {}}, picker))

    def test_a_released_lease_is_read_again_only_after_a_long_silence(self):
        # Nobody renews a released Lease: its quiet watch is no lost connection.
        picker = p.Picker(PODS, 8000, safety_margin_s=1.0)
        released = lease("", duration=5)
        self.assertEqual(w.lease_silence(released, picker), w.RELEASED_SILENCE_S)
        self.assertGreater(w.RELEASED_SILENCE_S, 5)

    def test_a_router_pod_watch_waits_for_its_server_to_end_it(self):
        picker = p.Picker(PODS, 8000)
        _, *pods = w.watches(lambda: None, picker, "narwhal-router")
        self.assertEqual([watch._silence for watch in pods], [None, None])


if __name__ == "__main__":
    unittest.main()
