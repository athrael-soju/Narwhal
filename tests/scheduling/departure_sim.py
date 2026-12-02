"""A simulated fleet that departs requests on a fake clock."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.control import SLO, Thresholds
from narwhal.scheduling.controller import ReactiveController
from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.scheduling.scheduler.placement import GlobalScheduler
from narwhal.types import Instance, Role
from tests.fixtures import profile


class Sim:
    def __init__(self, directory: str, prefill: int = 7) -> None:
        self.now = 0.0
        clock = lambda: self.now
        profiles = ProfileStore(Path(directory) / "profiles.json")
        monitor = InstanceMonitor(clock=clock, profiles=profiles)
        for index in range(8):
            iid = f"e{index}"
            profiles.put(
                profile(
                    iid,
                    ttft_a=0.0,
                    ttft_b=0.355 / 8192,
                    ttft_c=0.0,
                    tpot_slope=1e-9,
                    tpot_intercept=0.008,
                    tpot_request_slope=0.0003,
                    kv_capacity_tokens=10_000_000,
                    decode_max_requests=16,
                    decode_max_kv_tokens=10_000_000,
                    decode_fit_mape=0.0,
                    decode_cv_mape=0.0,
                )
            )
            monitor.add(
                Instance(iid, f"http://{iid}", Role.PREFILL if index < prefill else Role.DECODE)
            )
        self.monitor = monitor
        self.events: list[dict[str, object]] = []
        self.scheduler = GlobalScheduler(
            monitor,
            profiles,
            SLO(2.1, 0.045),
            Thresholds(),
            clock=clock,
            on_control_event=self.events.append,
        )
        self.controller = ReactiveController(
            monitor,
            self.scheduler,
            clock=clock,
            window_s=120.0,
            confirmations=2,
            utilization=0.8,
            min_arrivals=10,
            demand_floor=0.5,
        )
        self.telemetry = patch.object(self.scheduler, "pool_load", return_value=0.0)
        self.telemetry.start()
        self.carry = 0.0

    def run(self, seconds: int, workload: tuple[int, int, float]) -> None:
        input_len, output_len, rate = workload
        for _ in range(seconds):
            self.carry += rate
            count = int(self.carry)
            self.carry -= count
            for k in range(count):
                self.controller.saw_arrival(
                    input_len, wanted_len=output_len, at=self.now + (k + 1) / (count + 1)
                )
            self.now += 1.0
            self.controller.sample()
            self.controller.step()

    @property
    def decisions(self) -> list[dict[str, object]]:
        return [event for event in self.events if event["event"] == "controller_decision"]

    def close(self) -> None:
        self.telemetry.stop()
