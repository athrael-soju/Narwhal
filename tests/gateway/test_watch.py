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


if __name__ == "__main__":
    unittest.main()
