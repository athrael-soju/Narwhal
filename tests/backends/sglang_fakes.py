"""A fake sglang package that registers the way the real one does."""

from pathlib import Path


def fake_sglang(root: Path) -> None:
    package = root / "sglang/srt/disaggregation"
    (package / "mooncake").mkdir(parents=True)
    for directory in (root / "sglang", root / "sglang/srt", package, package / "mooncake"):
        (directory / "__init__.py").write_text("")
    (package / "mooncake/conn.py").write_text(CONN)
    (package / "utils.py").write_text(UTILS)
    (package / "probe.py").write_text(PROBE)
    (package / "role_switch.py").write_text(ROLE_SWITCH)
    (package / "decode.py").write_text(DECODE)


CONN = """
import threading


class Engine:
    def __init__(self):
        self.calls = []

    def batch_register(self, pointers, lengths):
        self.calls.append(["register", pointers, lengths])

    def batch_deregister(self, pointers):
        self.calls.append(["deregister", pointers])


ENGINE = Engine()


class MooncakeKVManager:
    def __init__(self, regions):
        self.engine = ENGINE
        self.regions = regions
        self.connection_pool = {"peer": "endpoint"}
        self.connection_lock = threading.Lock()
        self.register_buffer_to_engine()

    def _registerable_regions(self):
        return self.regions

    def register_buffer_to_engine(self):
        pointers, lengths = zip(*self.regions)
        self.engine.batch_register(list(pointers), list(lengths))

    def deregister_buffer_to_engine(self):
        self.engine.batch_deregister([pointer for pointer, _ in self.regions])
        with self.connection_lock:
            self.connection_pool.clear()

    def teardown(self):
        self.deregister_buffer_to_engine()
"""


UTILS = """
class MetadataBuffers:
    def __init__(self, size, hidden_size=16):
        self.size = size
        self.hidden_size = hidden_size
"""


ROLE_SWITCH = """
def _reject_reason(scheduler, new_role):
    return scheduler.rejection
"""


DECODE = """
class DecodeTransferQueue:
    def __init__(self, pending):
        self.pending = pending

    def has_pending_deferred_releases(self):
        return bool(self.pending)
"""


PROBE = """
def run(queue):
    from sglang.srt.disaggregation.mooncake import conn

    first = conn.MooncakeKVManager([(4096, 64), (8192, 64)])
    first.teardown()
    second = conn.MooncakeKVManager([(4096, 64), (8192, 64), (16384, 32)])
    queue.put({"calls": conn.ENGINE.calls, "pool": second.connection_pool})
"""
