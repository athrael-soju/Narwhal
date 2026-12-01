"""The chart e2e's failure diagnostics keep why a router fenced, exited or restarted."""

from __future__ import annotations

import unittest
from typing import Any

from tools.maintenance import chart_e2e

PREVIOUS = """\
INFO:     10.244.2.5:36252 - "GET /narwhal/targets HTTP/1.0" 503 Service Unavailable
2026-11-29 16:03:56,450 INFO narwhal.monitoring_loop loop | Lp=0.000 Ld=0.000 | 1P1D | unserved=0
2026-11-29 16:03:56,451 INFO httpx HTTP Request: GET http://engine-1 "HTTP/1.1 200 OK"
2026-11-29 16:03:56,492 ERROR narwhal.standby router fenced: lease renewal failed for epoch 3
"""


class Cluster:
    """Two router pods: router-1 restarted once after its first container exited 3."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def get(self, *args: str) -> dict[str, Any]:
        pod = args[-1]
        restarted = pod == "router-1"
        last = {"terminated": {"exitCode": 3, "reason": "Error"}} if restarted else {}
        status = {"name": "router", "restartCount": int(restarted), "lastState": last}
        return {"status": {"containerStatuses": [status]}}

    def kubectl(self, *args: str, check: bool = True, **kw: Any) -> str:
        self.calls.append(args)
        return PREVIOUS if "--previous" in args else "2026-11-29 16:04:21 WARNING TAKEOVER\n"


class RouterLogsTests(unittest.TestCase):
    def test_a_restarted_router_shows_its_previous_container_without_routine_lines(self):
        cluster = Cluster()
        text = chart_e2e.router_logs(cluster)  # type: ignore[arg-type]
        self.assertIn("--- router-1: restarts 1, last exit {'exitCode': 3", text)
        self.assertIn("router fenced: lease renewal failed for epoch 3", text)
        for routine in ("GET /narwhal/targets", "monitoring_loop loop |", " httpx "):
            self.assertNotIn(routine, text)
        previous = [call for call in cluster.calls if "--previous" in call]
        self.assertEqual(previous, [("logs", "router-1", "-c", "router", "--previous")])
        self.assertEqual(text.count("TAKEOVER"), 2)


if __name__ == "__main__":
    unittest.main()
