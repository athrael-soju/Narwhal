"""A fleet the reactive controller reads, with its metrics on a fake clock."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.config import EngineSpec, FleetConfig
from narwhal.engines.wire import Dial, dial_tcp
from narwhal.observability.journal import RunJournal
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.control import SLO, Thresholds
from narwhal.scheduling.controller import ReactiveController
from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.scheduling.scheduler.placement import GlobalScheduler
from narwhal.serving.policy import ServingPolicy
from narwhal.serving.router.routing import NarwhalRouter
from narwhal.types import Instance, Role


class Fleet:
    """Real policy, demand, scoring and scheduler with controlled telemetry and time."""

    def __init__(
        self,
        directory: str,
        transport: httpx.AsyncBaseTransport | None = None,
        dial: Dial = dial_tcp,
    ) -> None:
        self.now = 0.0
        self.profiles = ProfileStore(Path(directory) / "profiles.json")
        self.monitor = InstanceMonitor(clock=lambda: self.now, profiles=self.profiles)
        for index in range(6):
            iid = f"e{index}"
            self.profiles.put(
                Profile(
                    iid,
                    0.0,
                    0.001,
                    0.0,
                    0.000001,
                    0.001,
                    kv_capacity_tokens=100_000,
                    decode_min_requests=1,
                    decode_max_requests=100,
                    decode_min_kv_tokens=1,
                    decode_max_kv_tokens=100_000,
                    decode_fit_mape=0.0,
                    decode_cv_mape=0.0,
                )
            )
            self.monitor.add(
                Instance(iid, f"http://{iid}", Role.PREFILL if index == 0 else Role.DECODE)
            )
        self.scheduler = GlobalScheduler(
            self.monitor,
            self.profiles,
            SLO(1.0, 0.01),
            Thresholds(cooldown_s=10.0, dwell_s=20.0),
            clock=lambda: self.now,
        )
        self.controller = ReactiveController(
            self.monitor,
            self.scheduler,
            clock=lambda: self.now,
            window_s=120.0,
            confirmations=2,
            utilization=0.8,
            min_arrivals=10,
            demand_floor=0.1,
            step_s=5.0,
            evidence_span_s=60.0,
            evidence_max_span_s=120.0,
            evidence_min_arrivals=10,
        )
        if transport is not None:
            cfg = FleetConfig(
                model="stub",
                engines=[EngineSpec(i.iid, i.url, i.role) for i in self.monitor.instances.values()],
                slo=self.scheduler.slo,
                thresholds=self.scheduler.th,
                profiles_path=self.profiles.path,
                reactive_demand_floor=0.1,
                admission="off",
                tokenize=False,
                serving=ServingPolicy(
                    queue_capacity=8,
                    queue_timeout_s=10.0,
                ),
            )
            self.journal = RunJournal(Path(directory) / "journal.jsonl")
            self.journal.open()
            self.router = NarwhalRouter(
                cfg, self.journal, transport, clock=lambda: self.now, dial=dial
            )
            self.profiles = self.router.profiles
            self.monitor = self.router.monitor
            self.scheduler = self.router.scheduler
            self.controller = self.router.controller
        self.pressure = {Role.PREFILL: 6.0, Role.DECODE: 6.0}
        self.telemetry = patch.object(
            self.scheduler,
            "pool_load",
            side_effect=lambda role: self.pressure[role] / len(self.monitor.pool(role)),
        )
        self.telemetry.start()
        self.advance(60)

    def advance(self, seconds: int = 5) -> None:
        for _ in range(seconds):
            self.controller.saw_arrival(100, wanted_len=10, at=self.now)
            self.now += 1.0

    def step(self):
        self.advance()
        return self.controller.step()

    def confirm(self):
        result = None
        for _ in range(
            max(self.controller.confirmations_needed, self.scheduler.th.sustained_intervals)
        ):
            result = self.step()
        return result
