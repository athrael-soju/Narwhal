"""Pods, endpoints and a lease clock for the endpoint picker tests."""

PODS = ("router-0", "router-1")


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


ADDRESSES = {"router-0": "10.244.1.5", "router-1": "10.244.2.7"}
