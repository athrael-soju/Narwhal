"""Narwhal test suite and shared fixtures."""

import atexit
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from narwhal.deployment.launch_engine import plan as _launch_plan
from narwhal.engines import host_process as _host_process
from narwhal.observability.tools import METRICS_URL_ENV
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV, headers
from narwhal.runtime.state import SIGNATURE_HEADER, sign
from tests import process_guard

process_guard.install()

UMASK = os.umask(0o077)
os.umask(UMASK)
_run = unittest.TestCase.run


def _run_then_restore_umask(self, result=None):
    """Run a test, then restore the run's umask, which the entry points under test set."""
    self.addCleanup(os.umask, UMASK)
    return _run(self, result)


unittest.TestCase.run = _run_then_restore_umask


def _fsync(descriptor):
    """`os.fsync` without the wait for the disk, for this test process."""
    os.fstat(descriptor if isinstance(descriptor, int) else descriptor.fileno())


os.fsync = _fsync

_KV_EVENTS_ROOT = Path(tempfile.mkdtemp(prefix="narwhal-test-"))
atexit.register(shutil.rmtree, _KV_EVENTS_ROOT, True)
_launch_plan.KV_EVENTS_ROOT = _KV_EVENTS_ROOT
_host_process.BOOT_RECORDS = _KV_EVENTS_ROOT

# Tool commands default --metrics-url from the environment; tests that need it set it.
os.environ.pop(METRICS_URL_ENV, None)

CONTROL_TOKEN = "5e" * 32
CONTROL_HEADERS = headers(CONTROL_TOKEN)
os.environ[ROUTER_TOKEN_ENV] = CONTROL_TOKEN


def handoff_response(document, token=CONTROL_TOKEN):
    """Return a primary's `/narwhal/handoff` answer with `document`, signed under `token`."""
    import httpx

    body = json.dumps(document).encode()
    signature = sign(json.loads(body), body, token)
    return httpx.Response(
        200, content=body, headers={"content-type": "application/json", SIGNATURE_HEADER: signature}
    )
