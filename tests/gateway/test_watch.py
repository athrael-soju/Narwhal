"""Tests for the watches that feed the Lease and the router pods to the picker."""

from __future__ import annotations

import itertools
import threading

import pytest

from narwhal.gateway.picker import Pick, Picker
from narwhal.gateway.watch import NamedWatch, lease_silence, watches
from narwhal.runtime import kubernetes_api as k


class ScriptedClient:
    """Fake API client that answers reads and watches from a script and then stops the watch."""

    def __init__(self, reads=(), streams=()) -> None:
        self.reads, self.streams = list(reads), list(streams)
        self.watched: list[dict] = []
        self.stop = threading.Event()

    def get(self, kind, name, *, namespace=None):
        """Next scripted read, raised when it is an exception."""
        if not self.reads:
            self.stop.set()
            raise k.KubernetesError(0, "script", "finished")
        if isinstance(found := self.reads.pop(0), Exception):
            raise found
        return found

    def watch(self, kind, *, resource_version, **options):
        """Events of the next scripted watch stream."""
        self.watched.append({"resource_version": resource_version, **options})
        for event in self.streams.pop(0) if self.streams else []:
            if isinstance(event, Exception):
                raise event
            yield event
        if not self.streams:
            self.stop.set()


def obj(version: str) -> dict:
    """Object named thing at a resource version."""
    return {"metadata": {"name": "thing", "resourceVersion": version}}


def run(client: ScriptedClient) -> list:
    """Deliveries of a watch that runs against a scripted client."""
    seen: list = []
    ticks = itertools.count(0.0, 10.0)
    backoff = k.Backoff(base_s=0.001, cap_s=0.001)
    deliver = lambda found, written: seen.append((found, written))
    watch = NamedWatch(
        client, k.POD, "thing", deliver, poll_s=0.0, backoff=backoff, clock=lambda: next(ticks)
    )
    watch.run(client.stop)
    return seen


def test_a_watch_delivers_the_read_then_each_change_and_resumes_from_the_last_version():
    first = [k.WatchEvent("MODIFIED", obj("2")), k.WatchEvent("BOOKMARK", obj("5"))]
    client = ScriptedClient([obj("1")], [first, [k.WatchEvent("DELETED", obj("6"))]])

    seen = run(client)

    assert seen == [(obj("1"), False), (obj("2"), True), (None, True)]
    assert [options["resource_version"] for options in client.watched] == ["1", "5"]
    assert client.watched[0]["fields"] == {"metadata.name": "thing"}


def test_a_watch_reads_a_missing_object_again_until_it_exists():
    assert run(ScriptedClient([None, obj("1")])) == [(None, False), (obj("1"), False)]


@pytest.mark.parametrize(
    "error",
    [k.Gone(410, "Gone", "expired"), k.KubernetesError(500, "Error", "boom"), ValueError("bad")],
    ids=["expired", "api-error", "malformed"],
)
def test_a_watch_reads_the_object_again_after_a_failure(error):
    client = ScriptedClient(
        [error, obj("1"), obj("3")], [[k.WatchEvent("MODIFIED", obj("2")), error]]
    )

    assert run(client) == [(obj("1"), False), (obj("2"), True), (obj("3"), False)]


@pytest.mark.parametrize(
    ("holder", "duration", "silence"),
    [("router-0:b", 5, 3.5), ("router-0:b", 1, 1.0), ("", 5, 30.0), ("router-0:b", 0, None)],
    ids=["held", "short-duration", "released", "zero-duration"],
)
def test_lease_silence_bounds_how_long_the_lease_watch_hears_nothing(
    picker, lease, holder, duration, silence
):
    assert lease_silence(lease(holder, leaseDurationSeconds=duration), picker) == silence


def test_watches_feed_the_lease_and_each_router_pod_to_the_picker(lease, pod):
    found = Picker(("router-0", "router-1"), 8000)
    renewal = [k.WatchEvent("MODIFIED", lease(version="2"))]
    clients = [
        ScriptedClient([lease()], [renewal]),
        ScriptedClient([pod()]),
        ScriptedClient([pod("10.0.0.2")]),
    ]
    built = watches(iter(clients).__next__, found, "narwhal-router")

    for watch, client in zip(built, clients, strict=True):
        watch.run(client.stop)

    assert [watch.name for watch in built] == ["narwhal-router", "router-0", "router-1"]
    assert clients[0].watched[0]["read_timeout_s"] == 3.5
    assert (found.synced, found.pick()) == (True, Pick("router-0", "10.0.0.1:8000"))
