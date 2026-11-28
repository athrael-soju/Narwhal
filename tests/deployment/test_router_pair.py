"""The router pair's host helpers: the lease check, the HAProxy configuration and overhead."""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import balancer, host_http, lease_check


class LeaseCheckTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.lease = self.root / "lease.json"

    def command(self, *argv: str) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(lease_check.main(list(argv)), 0)
        return out.getvalue().strip()

    def test_a_claim_is_read_refused_and_taken_over_after_it_expires(self):
        self.assertEqual(self.command("read", str(self.lease)), "null")
        self.assertEqual(self.command("claim", str(self.lease), "a", "0.5"), "claimed 1")
        self.assertEqual(
            json.loads(self.command("read", str(self.lease))), {"holder": "a", "epoch": 1}
        )
        self.assertEqual(self.command("claim", str(self.lease), "b", "0.5"), "refused")
        claimed = self.command("claim", str(self.lease), "b", "0.5", "--wait", "5")
        self.assertEqual(claimed, "claimed 2")

    def test_a_held_lock_reads_blocked_from_another_process(self):
        marker = self.root / "held"
        holder = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "narwhal.deployment.lease_check",
                "hold",
                str(self.lease),
                "3",
                str(marker),
            ],
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(holder.wait)
        for _ in range(100):
            if marker.exists():
                break
            holder.poll()

            time.sleep(0.05)
        self.assertEqual(self.command("probe", str(self.lease)), "blocked")
        holder.wait(10)
        self.assertEqual(self.command("probe", str(self.lease)), "free")


ACTIMEO_1 = ["acregmin=1", "acregmax=1", "acdirmin=1", "acdirmax=1"]


class MountTests(unittest.TestCase):
    def problems(self, *options, kind="nfs4"):
        return lease_check.mount_problems({"type": kind, "options": list(options)})

    def test_an_nfs_mount_made_for_the_lease_passes(self):
        self.assertEqual(self.problems("rw", "vers=4.2", "hard", "local_lock=none", *ACTIMEO_1), [])
        self.assertEqual(self.problems("rw", "vers=4.2", "noac"), [])
        self.assertEqual(self.problems("rw", "actimeo=1"), [])

    def test_the_default_attribute_cache_is_too_long(self):
        [problem] = self.problems("rw", "vers=4.2", "local_lock=none")
        self.assertIn("up to 60s (acregmin=3, acregmax=60, acdirmin=30, acdirmax=60)", problem)
        self.assertIn("beyond the 1s the lease reserves; remount with actimeo=1 or noac", problem)
        [problem] = self.problems("rw", *ACTIMEO_1[:1], "acregmax=2", *ACTIMEO_1[2:])
        self.assertIn("up to 2s (acregmax=2)", problem)

    def test_each_option_that_breaks_the_lease_is_named_with_its_fix(self):
        problems = self.problems("rw", "nocto", "nolock", "local_lock=flock", *ACTIMEO_1)
        self.assertEqual(len(problems), 3, problems)
        self.assertIn("remount without nocto", problems[0])
        self.assertIn("local_lock=flock keeps flock on this host", problems[1])
        self.assertIn("remount with local_lock=none", problems[1])
        self.assertIn("remount without nolock", problems[2])

    def test_options_of_other_file_systems_are_not_judged(self):
        self.assertEqual(self.problems("rw", "nocto", kind="ext4"), [])

    def test_the_mount_that_holds_a_path_is_read_from_mountinfo(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lease = root / "lease dir"
            lease.mkdir()
            device = os.stat(lease).st_dev
            numbers = f"{os.major(device)}:{os.minor(device)}"
            target = str(root).replace(" ", "\\040")
            mountinfo = root / "mountinfo"
            mountinfo.write_text(
                f"21 1 {numbers} / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
                f"40 21 {numbers} / {target} rw,relatime shared:9 - nfs4 server:/export "
                "rw,vers=4.2,actimeo=1,local_lock=none\n"
                f"41 21 99:99 / {target}/other rw - tmpfs tmpfs rw\n"
            )
            found = json.loads(lease_check.mount(lease, mountinfo))
        self.assertEqual(found["type"], "nfs4")
        self.assertEqual(found["target"], str(root))
        self.assertEqual(
            found["options"], ["actimeo=1", "local_lock=none", "relatime", "rw", "vers=4.2"]
        )
        missing = json.loads(lease_check.mount(Path(folder) / "absent", mountinfo))
        self.assertEqual(missing["type"], "missing")


class BalancerTests(unittest.TestCase):
    def test_the_shipped_configuration_binds_the_pair(self):
        text = balancer.render(
            balancer.shipped(), "10.0.0.1:8080", ("10.0.0.1:8000", "10.0.0.2:8000")
        )
        self.assertIn("    bind 10.0.0.1:8080\n", text)
        self.assertIn("server router-a 10.0.0.1:8000\n", text)
        self.assertIn("server router-b 10.0.0.2:8000\n", text)
        self.assertNotIn("ADDRESS", text)
        shipped = (Path(__file__).resolve().parents[2] / "deploy/ha/haproxy.cfg").read_text()
        self.assertEqual(balancer.shipped(), shipped)

    def test_the_ssh_balancer_forwards_only_the_serving_routes(self):
        text = balancer.render(
            balancer.shipped(), "10.0.0.1:8080", ("10.0.0.1:8000", "10.0.0.2:8000")
        )
        frontend = text.split("frontend narwhal", 1)[1].split("backend ", 1)[0]
        acls = {}
        for line in frontend.splitlines():
            words = line.split()
            if words[:1] == ["acl"]:
                acls[words[1]] = (words[2], set(words[3:]))
        deny = next(line for line in frontend.splitlines() if "http-request deny" in line)
        self.assertIn("deny_status 404 unless", deny)
        clauses = [clause.split() for clause in deny.split(" unless ", 1)[1].split(" || ")]

        def forwarded(method, path):
            def holds(name):
                kind, values = acls[name]
                return (method if kind == "method" else path) in values

            return any(all(holds(name) for name in clause) for clause in clauses)

        for method, path in balancer.SERVING_ROUTES:
            self.assertTrue(forwarded(method, path), (method, path))
        for method, path in (
            ("POST", "/narwhal/engines"),
            ("GET", "/narwhal/engines"),
            ("DELETE", "/narwhal/engines/e0"),
            ("POST", "/narwhal/lifecycle/drain"),
            ("POST", "/narwhal/lifecycle/readmit"),
            ("GET", "/narwhal/state"),
            ("GET", "/narwhal/handoff"),
            ("GET", "/metrics"),
            ("POST", "/narwhal/targets"),
            ("GET", "//narwhal/targets"),
        ):
            self.assertFalse(forwarded(method, path), (method, path))

    def test_a_configuration_without_its_placeholders_is_refused(self):
        with self.assertRaisesRegex(ValueError, "ROUTER_B_ADDRESS"):
            balancer.render("bind :8000\nROUTER_A_ADDRESS:8000\n", "h:1", ("a:1", "b:1"))


def scrape(ttft_sum, ttft_count, prefill, admission, seat):
    return {
        ("narwhal_ttft_seconds_sum", '{slo="2.5"}'): ttft_sum,
        ("narwhal_ttft_seconds_count", '{slo="2.5"}'): ttft_count,
        ("narwhal_upstream_seconds_total", '{phase="prefill"}'): prefill,
        ("narwhal_upstream_seconds_total", '{phase="decode"}'): 100.0,
        ("narwhal_queue_wait_seconds_sum", '{stage="admission",slo="2.5"}'): admission,
        ("narwhal_queue_wait_seconds_sum", '{stage="prefill",slo="2.5"}'): seat,
        ("narwhal_queue_wait_seconds_sum", '{stage="decode",slo="2.5"}'): 50.0,
    }


class OverheadTests(unittest.TestCase):
    def test_the_overhead_is_the_routers_own_first_token_time_per_request(self):
        before = scrape(10.0, 10, 6.0, 1.0, 0.5)
        after = scrape(30.0, 20, 18.0, 4.0, 1.5)
        terms = host_http.overhead_terms(before, after)
        # (20 - 12 - 3 - 1) / 10 requests
        self.assertAlmostEqual(terms["overhead_seconds"], 0.4)
        self.assertEqual(terms["requests"], 10)

    def test_a_counter_reset_is_refused_and_the_window_measured_again(self):
        # The router restarted during the first window: its counters went back, then a
        # window without a restart measures it.
        windows = iter(
            [
                scrape(30.0, 20, 18.0, 4.0, 1.5),
                scrape(2.0, 4, 1.0, 0.2, 0.1),
                scrape(2.0, 4, 1.0, 0.2, 0.1),
                scrape(2.0 + 0.5 * 4, 8, 1.0 + 0.8, 0.2, 0.1),
            ]
        )
        with (
            patch.object(host_http, "_metrics", lambda base: next(windows)),
            patch.object(host_http, "_request", lambda url, body, timeout: (200, b"{}")),
        ):
            result = self.overhead(requests=4)
        self.assertIsNone(result["problem"], result)
        self.assertEqual(len(result["resets"]), 1)
        self.assertIn("went back over the window: ", result["resets"][0])
        # (2.0 - 0.8) / 4 requests
        self.assertAlmostEqual(result["overhead_seconds"], 0.3)

    def test_counters_that_reset_in_three_windows_fail_the_check(self):
        windows = iter([scrape(30.0, 20, 18.0, 4.0, 1.5), scrape(2.0, 4, 1.0, 0.2, 0.1)] * 3)
        with (
            patch.object(host_http, "_metrics", lambda base: next(windows)),
            patch.object(host_http, "_request", lambda url, body, timeout: (200, b"{}")),
        ):
            result = self.overhead(requests=4)
        self.assertIn("reset in 3 measurement windows", result["problem"])

    def test_the_median_round_is_judged_and_every_round_is_reported(self):
        # Three rounds as one live pair measured them: one noisy round above the limit does
        # not decide the verdict, and the file keeps each round.
        with self.rounds(0.023, 0.068, 0.003):
            result = self.overhead(requests=4, limit=0.05, rounds=3)
        self.assertIsNone(result["problem"], result)
        self.assertAlmostEqual(result["overhead_seconds"], 0.023)
        self.assertEqual(
            [round(r["overhead_seconds"], 3) for r in result["rounds"]], [0.023, 0.068, 0.003]
        )
        self.assertEqual(result["requests"], 12)

    def test_a_median_round_above_the_limit_fails_and_names_each_round(self):
        with self.rounds(0.06, 0.01, 0.07):
            result = self.overhead(requests=4, limit=0.05, rounds=3)
        self.assertIn("median router overhead 0.0600s over 3 rounds of 4", result["problem"])
        self.assertIn("(rounds: 0.0600s, 0.0100s, 0.0700s)", result["problem"])

    def test_the_warmup_completions_go_before_the_first_window_and_are_not_measured(self):
        calls = []
        windows = iter([scrape(0.0, 0, 0.0, 0.0, 0.0), scrape(0.4, 4, 0.0, 0.0, 0.0)])

        def metrics(base):
            calls.append("scrape")
            return next(windows)

        def request(url, body, timeout):
            calls.append("completion")
            return 200, b"{}"

        with (
            patch.object(host_http, "_metrics", metrics),
            patch.object(host_http, "_request", request),
        ):
            result = self.overhead(requests=4, rounds=1, warmup=3)
        self.assertEqual(calls, ["completion"] * 3 + ["scrape"] + ["completion"] * 4 + ["scrape"])
        self.assertEqual(result["warmup"], {"requests_sent": 3, "statuses": {"200": 3}})
        self.assertEqual(result["requests"], 4)

    def test_a_failed_completion_ends_the_measurement(self):
        windows = iter([scrape(0.0, 0, 0.0, 0.0, 0.0), scrape(0.3, 3, 0.0, 0.0, 0.0)])
        codes = iter([200, 503, 200, 200])
        with (
            patch.object(host_http, "_metrics", lambda base: next(windows)),
            patch.object(host_http, "_request", lambda url, body, timeout: (next(codes), b"")),
        ):
            result = self.overhead(requests=4, rounds=3)
        self.assertIn("1 of 4 measurement requests failed in round 1", result["problem"])
        self.assertEqual(len(result["rounds"]), 1)

    def rounds(self, *seconds, requests=4):
        """Serve one measurement window for each of `seconds`, the router's own time per
        request."""
        windows = iter(
            scrape(value, count, 0.0, 0.0, 0.0)
            for each in seconds
            for value, count in ((0.0, 0), (each * requests, requests))
        )
        stack = ExitStack()
        stack.enter_context(patch.object(host_http, "_metrics", lambda base: next(windows)))
        stack.enter_context(
            patch.object(host_http, "_request", lambda url, body, timeout: (200, b"{}"))
        )
        return stack

    def test_fewer_first_tokens_than_completions_is_a_reset(self):
        # A restart between the scrapes that the new process's counters outgrew.
        windows = iter([scrape(1.0, 10, 0.5, 0.1, 0.1), scrape(1.2, 11, 0.6, 0.1, 0.1)] * 3)
        with (
            patch.object(host_http, "_metrics", lambda base: next(windows)),
            patch.object(host_http, "_request", lambda url, body, timeout: (200, b"{}")),
        ):
            result = self.overhead(requests=4)
        self.assertIn("counted 1 first tokens for 4 completed requests", result["problem"])

    def overhead(self, requests, *, limit=0.5, rounds=1, warmup=0):
        out = io.StringIO()
        with redirect_stdout(out):
            code = host_http.overhead(
                "http://r", "{}", requests, 2, limit, rounds=rounds, warmup=warmup
            )
            self.assertEqual(code, 0)
        line = next(line for line in out.getvalue().splitlines() if "overhead.json" in line)
        return json.loads(base64.b64decode(line.split()[-1]))

    def test_the_samples_parse_from_the_exposition(self):
        text = (
            "# TYPE narwhal_ttft_seconds histogram\n"
            'narwhal_ttft_seconds_sum{slo="2.5"} 1.5\n'
            'narwhal_upstream_seconds_total{phase="prefill"} 0.5\n'
            "narwhal_offered_total 3\n"
        )
        samples = {}
        for line in text.splitlines():
            if match := host_http._SAMPLE.match(line):
                samples[(match[1], match[2] or "")] = float(match[3])
        self.assertEqual(samples[("narwhal_offered_total", "")], 3)
        self.assertEqual(host_http._total(samples, "narwhal_ttft_seconds_sum"), 1.5)


if __name__ == "__main__":
    unittest.main()
