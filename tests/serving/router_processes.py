"""Router and simulated engine processes for the process-level router tests."""

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from dataclasses import replace

import httpx

from narwhal.profiling.store import ProfileStore
from tests.fixtures import ROOT, profile

FLEET = json.loads((ROOT / "tests/data/fleet.json").read_text())


CONTRACT = {**FLEET["engine_contract"], "engine_version": "simulated"}


ENGINE_KEY = "engine-key-" + "7f" * 24


KEY_VARIABLE = "NARWHAL_TEST_ENGINE_KEY"


# Seconds any one wait, request or process stop may take.
TIMEOUT_S = 30.0


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def eventually(check, what, detail=str, timeout_s=TIMEOUT_S):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError(f"{what} within {timeout_s}s\n{detail()}")


class Processes:
    def __init__(self, folder):
        self.folder = folder
        self.running = []

    def start(self, argv, name, env=None, *, ready_line=False):
        log = open(self.folder / f"{name}.log", "w")  # noqa: SIM115 - closed with the process
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE if ready_line else log,
            stderr=log,
            text=True,
            env={**os.environ, **(env or {})},
            start_new_session=True,
        )
        self.running.append((process, log, name))
        return process

    def log(self, name):
        return (self.folder / f"{name}.log").read_text()

    def wait_for(self, url, process, name):
        """Wait until `url` answers below 500. Fail at once if `process` exits first."""

        def answers():
            if process.poll() is not None:
                raise AssertionError(f"{name} exited {process.returncode}:\n{self.log(name)}")
            try:
                return httpx.get(url, timeout=1.0).status_code < 500
            except httpx.HTTPError:
                return False

        eventually(answers, f"{url} did not answer")

    def stop(self, *names):
        running = [entry for entry in self.running if not names or entry[2] in names]
        self.running = [entry for entry in self.running if entry not in running]
        for process, _, _ in running:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        for process, log, _ in running:
            try:
                process.wait(TIMEOUT_S)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            if process.stdout is not None:
                process.stdout.close()
            log.close()


def start_simulated_engines(processes, root, roles):
    engines = []
    payloads = {}
    store = ProfileStore(root / "profiles.json")
    for iid, role in roles:
        engine = processes.start(
            [sys.executable, str(SIMULATED_ENGINE), "--iid", iid], iid, ready_line=True
        )
        readable, _, _ = select.select([engine.stdout], [], [], TIMEOUT_S)
        if not readable:
            raise AssertionError(f"{iid} printed no ready line within {TIMEOUT_S}s")
        ready = json.loads(engine.stdout.readline())
        document = root / f"attestation-{iid}.json"
        document.write_text(
            json.dumps(
                {
                    "schema": "narwhal.attestation",
                    "schema_version": 1,
                    "contract": CONTRACT,
                    "sources": {
                        name: "test"
                        for name, value in CONTRACT.items()
                        if isinstance(value, bool) or value not in (None, "", 0)
                    },
                }
            )
        )
        port = free_port()
        sidecar = processes.start(
            [
                *(sys.executable, "-m", "narwhal.engines.attestation_server"),
                *("--document", str(document), "--engine-base", ready["url"]),
                *("--backend", "vllm", "--port", str(port)),
            ],
            f"sidecar-{iid}",
        )
        attestation = f"http://127.0.0.1:{port}/v1/attestation"
        processes.wait_for(attestation, sidecar, f"sidecar-{iid}")
        payload = httpx.get(attestation, timeout=TIMEOUT_S).json()
        payloads[iid] = payload
        engines.append(
            {"iid": iid, "url": ready["url"], "attestation_url": attestation, "role": role}
        )
        store.put(replace(profile(iid), generation_digest=payload["attestation_digest"]))
    return engines, payloads


ENGINES = (("e0", "prefill"), ("e1", "decode"), ("e2", "decode"))


SIMULATED_ENGINE = ROOT / "tools" / "measurement" / "simulated_engine.py"
