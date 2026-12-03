"""Fixtures for the gateway tests: clock, Lease and Pod objects and a synced picker."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from narwhal.gateway.picker import Picker


@pytest.fixture
def clock() -> list[float]:
    """Fake clock reading in a one-item list, at t=1000 s."""
    return [1000.0]


@pytest.fixture
def lease() -> Callable[..., dict]:
    """Make a Lease object held by router-0 at epoch 1 for 5 s."""

    def build(holder: object = "router-0:boot-1", *, version="1", epoch=1, **spec) -> dict:
        spec = {"holderIdentity": holder, "leaseTransitions": epoch, **spec}
        spec.setdefault("leaseDurationSeconds", 5)
        return {"metadata": {"uid": "lease-uid", "resourceVersion": version}, "spec": spec}

    return build


@pytest.fixture
def pod() -> Callable[..., dict]:
    """Make a ready router Pod object."""

    def build(ip: str = "10.0.0.1", container: str = "containerd://a") -> dict:
        router = {"name": "router", "containerID": container, "state": {"running": {}}}
        ready = [{"type": "Ready", "status": "True"}]
        status = {"phase": "Running", "podIP": ip, "conditions": ready}
        return {"metadata": {}, "status": {**status, "containerStatuses": [router]}}

    return build


@pytest.fixture
def picker(clock, lease, pod) -> Picker:
    """Picker of router-0 and router-1 that has seen the Lease and both pods."""
    found = Picker(("router-0", "router-1"), 8000, clock=lambda: clock[0])
    found.observe_lease(lease(), written=True)
    found.observe_pod("router-0", pod())
    found.observe_pod("router-1", pod("10.0.0.2", "containerd://s"))
    return found
