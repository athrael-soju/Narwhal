"""Child processes of the router benchmark, with their environments, ready lines and shutdown."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .cpus import pinned
from .files import write_private

ROOT = Path(__file__).resolve().parents[3]


def child_env(pythonpath: str | None) -> dict[str, str]:
    """Minimal environment of a child process, with an optional PYTHONPATH."""
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["LANG"] = "C.UTF-8"
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    return env


ROUTER_TOKEN = secrets.token_hex(32)
ROUTER_HEADERS = {"Authorization": f"Bearer {ROUTER_TOKEN}"}


def router_env(pythonpath: str | None) -> dict[str, str]:
    """Child environment of a router, with the router token."""
    return {**child_env(pythonpath), "NARWHAL_ROUTER_TOKEN": ROUTER_TOKEN}


async def ready_line(process: subprocess.Popen, deadline: float) -> dict:
    """First JSON line printed by a child on stdout, awaited until a deadline."""
    assert process.stdout is not None, "the child runs with stdout=PIPE"
    fd = process.stdout.fileno()
    os.set_blocking(fd, False)
    buffer = b""
    while b"\n" not in buffer:
        if process.poll() is not None:
            raise RuntimeError(f"child {process.pid} exited {process.returncode} before ready")
        if time.monotonic() > deadline:
            raise RuntimeError(f"child {process.pid} printed no ready line in time")
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            await asyncio.sleep(0.05)
            continue
        if not chunk:
            raise RuntimeError(f"child {process.pid} closed stdout before ready")
        buffer += chunk
    return json.loads(buffer.split(b"\n", 1)[0])


class Children:
    """Router, engine and client processes of a run, with their PIDs recorded in a file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.router: subprocess.Popen | None = None
        self.engines: dict[str, subprocess.Popen] = {}
        self.clients: dict[str, subprocess.Popen] = {}

    def record(self) -> None:
        """Write the PIDs of the driver and the live children."""

        def live(group: dict[str, subprocess.Popen]) -> dict[str, int]:
            return {key: proc.pid for key, proc in group.items() if proc.poll() is None}

        router = self.router if self.router is not None and self.router.poll() is None else None
        write_private(
            self.path,
            {
                "driver": os.getpid(),
                "router": router and router.pid,
                "engines": live(self.engines),
                "clients": live(self.clients),
            },
        )

    def spawn(self, argv: list[str], cpu: int, **options: Any) -> subprocess.Popen:
        """Start a child pinned to one CPU."""
        return subprocess.Popen(argv, preexec_fn=pinned(cpu), **options)

    def stop(self, processes: list[subprocess.Popen]) -> None:
        """Terminate the processes and kill those still alive after 10 seconds."""
        live = [proc for proc in processes if proc.poll() is None]
        for proc in live:
            proc.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 10.0
        while any(proc.poll() is None for proc in live) and time.monotonic() < deadline:
            time.sleep(0.1)
        for proc in live:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.record()

    def stop_all(self) -> None:
        """Stop the clients and the router, then the engines."""
        self.stop([*self.clients.values(), *([self.router] if self.router else [])])
        self.stop(list(self.engines.values()))


def free_port() -> int:
    """A local TCP port that is free at the time of the call."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def clients_ready(clients: Mapping[str, subprocess.Popen]) -> None:
    """Wait until every client prints its ready line."""
    deadline = time.monotonic() + 60.0
    for process in clients.values():
        if await ready_line(process, deadline) != {"ready": True}:
            raise RuntimeError(f"client {process.pid} printed an unexpected ready line")


def release_clients(clients: Mapping[str, subprocess.Popen]) -> float:
    """Send every client a common start time one second ahead and return it."""
    start_at = time.monotonic() + 1.0
    for process in clients.values():
        assert process.stdin is not None, "clients run with stdin=PIPE"
        process.stdin.write((json.dumps({"start_at": start_at}) + "\n").encode())
        process.stdin.close()
    return start_at


def router_argv(python: str, fleet: Path, port: int, journal: Path) -> list[str]:
    """Command line that starts a router on a local port."""
    return [
        python,
        "-m",
        "narwhal.cli",
        "--fleet",
        str(fleet),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--journal",
        str(journal),
    ]
