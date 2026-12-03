"""Provide Lease and router pod documents, a clock and a picker for the `narwhal.gateway` tests."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from narwhal.gateway.picker import Picker


@pytest.fixture
def clock() -> list[float]:
    """Return a list whose one item is the time in seconds that the picker reads."""
    return [1000.0]


@pytest.fixture
def lease() -> Callable[..., dict]:
    """Return a function that builds a 5 second Lease that `holder` holds at `epoch`."""

    def build(holder: object = "router-0:boot-1", *, version="1", epoch=1, **spec) -> dict:
        spec = {"holderIdentity": holder, "leaseTransitions": epoch, **spec}
        spec.setdefault("leaseDurationSeconds", 5)
        return {"metadata": {"uid": "lease-uid", "resourceVersion": version}, "spec": spec}

    return build


@pytest.fixture
def pod() -> Callable[..., dict]:
    """Return a function that builds a Running and Ready router pod at `ip`."""

    def build(ip: str = "10.0.0.1", container: str = "containerd://a") -> dict:
        router = {"name": "router", "containerID": container, "state": {"running": {}}}
        ready = [{"type": "Ready", "status": "True"}]
        status = {"phase": "Running", "podIP": ip, "conditions": ready}
        return {"metadata": {}, "status": {**status, "containerStatuses": [router]}}

    return build


@pytest.fixture
def picker(clock, lease, pod) -> Picker:
    """Return a synced picker whose Lease holder `router-0` is ready at 10.0.0.1."""
    found = Picker(("router-0", "router-1"), 8000, clock=lambda: clock[0])
    found.observe_lease(lease(), written=True)
    found.observe_pod("router-0", pod())
    found.observe_pod("router-1", pod("10.0.0.2", "containerd://s"))
    return found
