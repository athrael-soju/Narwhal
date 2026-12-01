from __future__ import annotations

import asyncio
import io
import itertools
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.dev import watch
from narwhal.fleet.routers import RouterClient
from narwhal.fleet.watch import Reader
from narwhal.serving import app as serving_app
from tests.fixtures import fleet as fixture_fleet
from tests.fleet.fakes import ROUTER_A, ROUTER_B, Fleet, Pair, entry
from tests.fleet.test_fleet_commands import FleetCommandTest, ForwardedFleetTest


def metrics(served: int, tokens: int, fast: int) -> str:
    return (
        f"narwhal_served_total {served}\n"
        f"narwhal_output_tokens_total {tokens}\n"
        f'narwhal_ttft_seconds_bucket{{slo="5",le="0.25"}} {fast}\n'
        f'narwhal_ttft_seconds_bucket{{slo="5",le="0.5"}} {served}\n'
        f'narwhal_ttft_seconds_bucket{{slo="5",le="+Inf"}} {served}\n'
    )


def context() -> watch.Context:
    return watch.Context(instance=None, router=ROUTER_A, model=None, slots=None, interval=1.0)


class PairReads(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = Fleet([entry("e0", "prefill"), entry("e1"), entry("e2")])
        self.pair = Pair(self.fleet)
        self.pair.routers[ROUTER_A].metrics = metrics(500, 9000, 500)
        self.pair.routers[ROUTER_B].metrics = metrics(10, 400, 0)
        self.sent: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            self.sent.append(request)
            return self.pair.handle(request)

        client = RouterClient(
            [ROUTER_A, ROUTER_B],
            timeout_s=5,
            transport=httpx.MockTransport(handle),
            retry_s=0.01,
        )
        self.reader = Reader(client)
        self.enterContext(self.reader)

    def follow(self, **options):
        ticks = itertools.count(0.0, 10.0)
        return watch.follow(
            ROUTER_A,
            context(),
            fetch=self.reader.fetch,
            source=lambda: self.reader.url,
            title="narwhal fleet watch",
            clock=lambda: next(ticks),
            **options,
        )


class ReaderTests(PairReads):
    def test_the_reader_reads_state_and_metrics_from_the_lease_holder_only(self):
        def grow(seconds: float) -> None:
            self.pair.routers[ROUTER_B].metrics = metrics(30, 1400, 0)

        shown = self.follow(once=True, sleep=grow)
        self.assertEqual(self.reader.url, ROUTER_B)
        self.assertEqual(
            [(e["iid"], e["role"], e["state"]) for e in shown["engines"]],
            [("e0", "prefill", "live"), ("e1", "decode", "live"), ("e2", "decode", "live")],
        )
        # The standby's own counters never enter the figures.
        self.assertEqual((shown["served"], shown["requests_per_second"]), (30, 2.0))
        self.assertEqual(shown["ttft_s"]["p50"], 0.375)
        metrics_reads = [str(r.url) for r in self.sent if r.url.path == "/metrics"]
        self.assertEqual(metrics_reads, [ROUTER_B + "/metrics"] * 2)
        self.assertEqual([r.method for r in self.sent], ["GET"] * len(self.sent))
        self.assertFalse(any("authorization" in r.headers for r in self.sent))

    def test_a_takeover_between_two_reads_starts_the_figures_at_the_new_holder(self):
        self.pair.takeover = lambda request, calls: request.url.path == "/metrics"
        shown = self.follow(once=True, sleep=lambda seconds: None)
        self.assertEqual(self.reader.url, ROUTER_A)
        # Router A counts what it served before it stood by, so no rate spans the two routers.
        self.assertEqual((shown["served"], shown["window_s"]), (500, None))
        self.assertIsNone(shown["requests_per_second"])

    def test_the_view_follows_a_takeover_and_keeps_drawing_while_no_router_controls(self):
        self.reader.read_s = 0.05
        naps = itertools.count()

        def sleep(seconds: float) -> None:
            # The lease lapses after the first frame, and router A takes it after the second.
            nap = next(naps)
            for url, router in self.pair.routers.items():
                router.controls = nap == 1 and url == ROUTER_A

        out = io.StringIO()
        shown = self.follow(frames=3, out=out, sleep=sleep)
        drawn = out.getvalue().split("\nnarwhal fleet watch  ")[1:]
        self.assertEqual([frame.split("\n")[0] for frame in drawn], [ROUTER_B] * 2 + [ROUTER_A])
        self.assertIn("router unreachable: no router controls the fleet: HTTP 503", drawn[1])
        self.assertEqual((shown["served"], shown["window_s"]), (500, None))


class ReaderInterruptTests(unittest.TestCase):
    def test_closing_the_reader_cancels_the_read_that_ctrl_c_left_pending(self):
        client = RouterClient(
            [ROUTER_A], timeout_s=5, transport=httpx.MockTransport(lambda r: httpx.Response(200))
        )
        reader = Reader(client)
        with reader:
            pending = reader._loop.create_task(asyncio.sleep(3600))
        self.assertTrue(pending.cancelled())


class RecordedRouterTests(unittest.TestCase):
    def test_the_view_shows_a_real_router_pairs_engines_and_latency_from_the_holder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        apps = {}
        for name in ("a", "b"):
            cfg = fixture_fleet(Path(folder.name) / name, engines=("e0", "e1", "e3"))
            cfg.state_path = Path(folder.name) / name / "handoff.json"
            apps[name] = serving_app.create_app(cfg)
            self.addCleanup(asyncio.run, apps[name].state.router.engines.aclose())
        apps["a"].state.router.standby = True
        transports = {
            f"router-{name}.invalid": httpx.ASGITransport(app=app) for name, app in apps.items()
        }
        hosts: list[tuple[str, str]] = []

        class Hosts(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                hosts.append((request.url.host, request.url.path))
                return await transports[request.url.host].handle_async_request(request)

        holder = apps["b"].state.router

        def served(seconds: float) -> None:
            for value in (0.1, 0.3, 0.3, 0.3):
                holder.ttft.observe(value)

        client = RouterClient([ROUTER_A, ROUTER_B], timeout_s=5, transport=Hosts(), retry_s=0.01)
        with Reader(client) as reader:
            shown = watch.follow(
                ROUTER_A,
                context(),
                once=True,
                fetch=reader.fetch,
                source=lambda: reader.url,
                sleep=served,
            )
        self.assertEqual(reader.url, ROUTER_B)
        roles = {iid: role for role, members in holder.state()["pools"].items() for iid in members}
        self.assertEqual({e["iid"]: e["role"] for e in shown["engines"]}, roles)
        self.assertEqual({e["iid"] for e in shown["engines"]}, {"e0", "e1", "e3"})
        self.assertIsNotNone(shown["ttft_s"]["p50"])
        self.assertEqual(shown["status"], "observed")
        self.assertNotIn(("router-a.invalid", "/metrics"), hosts)


class WatchCommandTests(FleetCommandTest):
    def setUp(self) -> None:
        super().setUp()
        self.pair.routers[ROUTER_B].metrics = metrics(10, 400, 0)

    def test_once_with_json_prints_one_command_result_naming_the_holder(self):
        code, result, _ = self.fleet_command(
            "watch", "--router", ROUTER_A, "--router", ROUTER_B, "--interval", "0.01"
        )
        self.assertEqual(
            (code, result["status"], result["operation"]), (0, "success", "fleet watch")
        )
        data = result["data"]
        self.assertEqual(
            (data["router"], data["status"], data["target"]), (ROUTER_B, "observed", "ssh")
        )
        self.assertEqual([e["iid"] for e in data["engines"]], ["e0", "e1", "e2"])
        self.assertEqual(self.pair.posts(), [])

    def test_once_in_text_prints_the_frame_from_the_fleet_files_routers(self):
        code, out, _ = self.text(
            "watch", "--fleet", str(self.fleet_file), "--once", "--interval", "0.01"
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"narwhal fleet watch  {ROUTER_B}\n1 prefill, 2 decode"))
        self.assertEqual(len(self.reached), 1)

    def test_ctrl_c_before_the_first_frame_exits_130_without_a_traceback(self):
        with patch("narwhal.fleet.cli._follow", side_effect=KeyboardInterrupt):
            code, out, err = self.text("watch", "--router", ROUTER_A, "--interval", "0.01")
        self.assertEqual((code, out), (130, ""))
        self.assertNotIn("Traceback", err)

    def test_no_router_that_controls_the_fleet_is_an_error(self):
        for router in self.pair.routers.values():
            router.controls = False
        with patch("narwhal.fleet.watch.READ_SECONDS", 0.05):
            code, result, err = self.fleet_command(
                "watch", "--router", ROUTER_A, "--interval", "0.01"
            )
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertEqual(result["errors"][0]["code"], "no_controller")
        self.assertIn("no router controls the fleet: HTTP 503", err)

    def test_a_kubernetes_fleet_and_a_bad_interval_are_refused(self):
        argv = ("watch", "--target", "kubernetes", "--fleet", str(self.fleet_file))
        code, result, _ = self._bare(*argv)
        self.assertEqual(code, 2)
        self.assertIn("in Grafana", result["errors"][0]["message"])
        code, result, _ = self._bare("watch", "--router", ROUTER_A, "--interval", "0")
        self.assertEqual(code, 2)
        self.assertEqual(self.pair.calls, [])


class WatchForwardTests(ForwardedFleetTest):
    def test_watch_reaches_the_holder_through_the_forward_to_its_host(self):
        self.pair.routers[ROUTER_B].metrics = metrics(10, 400, 0)
        code, result, _ = self.fleet_command(
            "watch", "--run", str(self.run_dir), "--interval", "0.01"
        )
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual([host for host, _, _ in self.ssh.forwards], ["host-a", "host-b"])
        self.assertEqual(result["data"]["router"], ROUTER_B)
        self.assertEqual(self.ssh.logs, [self.run_dir.resolve() / "live" / "fleet"])
        self.tcp.assert_not_awaited()

    def test_a_forward_whose_ssh_ended_stops_the_watch_with_its_cause(self):
        self.ssh.ended = ("host-a", "host-b")
        code, result, _ = self.fleet_command(
            "watch", "--run", str(self.run_dir), "--interval", "0.01"
        )
        self.assertEqual((code, result["status"]), (4, "error"), result)
        self.assertEqual(result["errors"][0]["code"], "operation_failed")
        self.assertIn("cannot reach the router on host-a over SSH", result["errors"][0]["message"])


del FleetCommandTest, ForwardedFleetTest
