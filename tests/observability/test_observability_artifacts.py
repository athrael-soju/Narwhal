"""Monitoring mounts remain readable when deployment files use private permissions."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from narwhal.fleet_control.config import scrape_token
from narwhal.observability.stack import artifacts
from narwhal.observability.stack.make_targets import TargetContract


class MonitoringArtifactTests(unittest.TestCase):
    def test_private_checkout_produces_readable_mounts_without_exposing_role_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary)
            source = checkout / "stack"
            root = checkout / "runs" / "observability" / "mounts"
            contract = TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000")
            previous_umask = os.umask(0o077)
            try:
                for relative in (*artifacts.FILES, "grafana-narwhal.json"):
                    path = source / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes((artifacts.BASE / relative).read_bytes())
                secret = checkout / ".env.router"
                secret.write_text("SYNTHETIC_SECRET=private\n")
                original_modes = {path: path.stat().st_mode for path in checkout.rglob("*")}
                artifacts.stage_artifacts(contract, root=root, source=source)
                expected = {
                    *artifacts.FILES.values(),
                    artifacts.NARWHAL_DASHBOARD,
                    artifacts.CONTROL_TARGETS,
                    artifacts.CONTROL_TOKEN_FILE,
                    artifacts.TOOL_TARGETS,
                    "prometheus/targets/router.json",
                    "prometheus/targets/sidecars.json",
                }
                self.assertEqual(
                    {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}, expected
                )
                # Container UIDs need search/read on each mount root and its contents;
                # host ancestors retain the deployment account's access.
                for mount in root.iterdir():
                    for path in [mount, *mount.rglob("*")]:
                        mode = path.stat().st_mode
                        required = 0o005 if path.is_dir() else 0o004
                        self.assertEqual(mode & required, required, str(path))
                self.assertEqual(root.stat().st_mode & 0o777, 0o700)
                self.assertIn(
                    "url: http://127.0.0.1:8000/narwhal/targets",
                    (root / "prometheus/prometheus.yml").read_text(),
                )
                for relative, target in artifacts.FILES.items():
                    expected_bytes = (source / relative).read_bytes()
                    if relative == "prometheus.yml":
                        expected_bytes = artifacts.render_prometheus(
                            expected_bytes.decode(), contract
                        ).encode()
                    self.assertEqual((root / target).read_bytes(), expected_bytes)
                for path, mode in original_modes.items():
                    self.assertEqual(path.stat().st_mode, mode, str(path))
                # Staging restores readable modes on a prior private staging directory.
                for path in root.rglob("*"):
                    path.chmod(0o700 if path.is_dir() else 0o600)
                artifacts.stage_artifacts(contract, root=root, source=source)
                for path in root.rglob("*"):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o755 if path.is_dir() else 0o644)
            finally:
                os.umask(previous_umask)

    def test_the_staged_files_table_lists_every_staged_file(self):
        page = Path(__file__).resolve().parents[2] / "docs/observability/01-Start-and-Verify.md"
        section = page.read_text().split("## Staged monitoring files", 1)[1]
        table = section[section.index("\n| ") :].split("\n\n", 1)[0]
        rows = [line.split("|")[1:3] for line in table.splitlines() if line.startswith("| ")]
        # The header and the separator come first.
        documented = {re.findall(r"`([^`]+)`", staged)[0]: staged for _, staged in rows[2:]}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            artifacts.stage_artifacts(
                TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000"), root=root
            )
            staged = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
        # The stack start stages Grafana's admin password beside the files above.
        staged.add("grafana-secrets/grafana-admin-password")
        for path in sorted(staged):
            with self.subTest(path=path):
                self.assertTrue(
                    any(
                        path == name or (name.endswith("/") and path.startswith(name))
                        for name in documented
                    ),
                    path,
                )
        # Prometheus holds the derived scrape token, never the control token itself.
        self.assertIn("scrape token", documented[artifacts.CONTROL_TOKEN_FILE])

    def test_rejects_symlinked_mount_before_changing_external_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            root.mkdir()
            external = Path(temporary) / "private"
            external.mkdir(mode=0o700)
            (root / "prometheus").symlink_to(external, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "real directory"):
                artifacts.stage_artifacts(
                    TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000"), root=root
                )
            self.assertEqual(external.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(external.iterdir()), [])


class OrchestratorDashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shipped = artifacts.render_dashboard(
            json.loads((artifacts.BASE / "grafana-narwhal.json").read_text())
        )
        self.console = "http://127.0.0.1:18020/console"

    def test_the_served_dashboard_selects_a_fleet_in_every_query(self):
        marked = artifacts.narwhal_dashboard(self.shipped, self.console)
        variables = [v["spec"]["name"] for v in marked["spec"]["variables"]]
        self.assertEqual(variables[:2], ["DS_PROMETHEUS", "fleet"])
        expressions = []

        def collect(value, key=""):
            if isinstance(value, str) and key in ("expr", "query"):
                expressions.append(value)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, dict):
                for name, item in value.items():
                    collect(item, name)

        # The fleet variable lists every fleet; everything else reads the selected one.
        collect({k: v for k, v in marked["spec"].items() if k != "variables"})
        collect(marked["spec"]["variables"][2:])
        self.assertTrue(expressions)
        for expression in expressions:
            # Every selector, the engines' own series and `{__name__=~...}` among them: two
            # fleets in one Prometheus can share an engine ID.
            for selector in re.findall(r"\{[^{}]*\}", expression):
                self.assertIn(artifacts.FLEET_MATCHER, selector, expression)
            # A bare metric name selects every fleet's series.
            self.assertNotRegex(expression, r"\bnarwhal_\w+\b(?![{\w])")
        fleet = next(v for v in marked["spec"]["variables"] if v["spec"]["name"] == "fleet")
        self.assertNotIn("$fleet", fleet["spec"]["query"]["spec"]["query"])
        # One fleet at a time, so a count-once query never spans two fleets' routers.
        self.assertFalse(fleet["spec"]["includeAll"])
        self.assertFalse(fleet["spec"]["multi"])

    def test_the_orchestrator_dashboard_marks_fleet_control_activity(self):
        marked = artifacts.narwhal_dashboard(self.shipped, self.console)
        scoped = artifacts.scope_to_fleet(self.shipped)
        shipped = scoped["spec"]["annotations"]
        annotations = marked["spec"]["annotations"]
        self.assertEqual(annotations[: len(shipped)], shipped)
        self.assertEqual(marked["spec"]["elements"], scoped["spec"]["elements"])
        names = {a["spec"]["name"]: a["spec"] for a in annotations}
        actions = names["Fleet control actions"]["query"]["spec"]
        # The markers follow the selected fleet, as the panels do.
        self.assertEqual(actions["expr"], 'narwhal_control_action_started_ms{fleet=~"$fleet"}')
        self.assertTrue(actions["useValueForTime"])
        jobs = names["Load jobs"]["query"]["spec"]
        self.assertIn('narwhal_control_load_job_running{fleet=~"$fleet"}', jobs["expr"])
        self.assertFalse(jobs["useValueForTime"])
        for name in ("Fleet control actions", "Load jobs"):
            self.assertEqual((names[name]["enable"], names[name]["hide"]), (True, True))
        self.assertEqual(len(self.shipped["spec"]["annotations"]), len(shipped))

    def test_the_orchestrator_dashboard_links_to_the_console_in_a_new_tab(self):
        marked = artifacts.narwhal_dashboard(self.shipped, self.console)
        shipped = self.shipped["spec"]["links"]
        links = marked["spec"]["links"]
        self.assertEqual(links[: len(shipped)], shipped)
        (link,) = links[len(shipped) :]
        self.assertEqual(
            {key: link[key] for key in ("title", "type", "url", "targetBlank")},
            {"title": "Fleet control", "type": "link", "url": self.console, "targetBlank": True},
        )
        self.assertEqual(self.shipped["spec"]["links"], shipped)

    def test_staging_links_the_dashboard_to_the_configured_console(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            console = artifacts.console_url({artifacts.CONSOLE_URL_ENV: "/fleet-control/console"})
            artifacts.stage_artifacts(
                TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000"), console, root=root
            )
            staged = json.loads((root / artifacts.NARWHAL_DASHBOARD).read_text())
            urls = [link["url"] for link in staged["spec"]["links"] if link["type"] == "link"]
            self.assertEqual(urls, ["/fleet-control/console"])

    def test_control_target_needs_an_http_origin_and_the_token(self):
        self.assertIsNone(artifacts.control_target({}))
        target = artifacts.control_target(
            {
                artifacts.CONTROL_METRICS_URL_ENV: "http://127.0.0.1:8020",
                artifacts.CONTROL_TOKEN_ENV: "t" * 32,
            }
        )
        self.assertEqual(target, artifacts.ControlTarget("127.0.0.1:8020", scrape_token("t" * 32)))
        for env in (
            {artifacts.CONTROL_METRICS_URL_ENV: "http://127.0.0.1:8020"},
            {
                artifacts.CONTROL_METRICS_URL_ENV: "https://127.0.0.1:8020",
                "NARWHAL_CONTROL_TOKEN": "t",
            },
            {artifacts.CONTROL_METRICS_URL_ENV: "http://127.0.0.1", "NARWHAL_CONTROL_TOKEN": "t"},
        ):
            with (
                self.subTest(env=env),
                self.assertRaisesRegex(ValueError, artifacts.CONTROL_METRICS_URL_ENV),
            ):
                artifacts.control_target(env)

    def test_staging_writes_the_control_target_and_token(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            contract = TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000")
            artifacts.stage_artifacts(contract, root=root)
            self.assertEqual(json.loads((root / artifacts.CONTROL_TARGETS).read_text()), [])
            self.assertEqual((root / artifacts.CONTROL_TOKEN_FILE).read_text(), "")
            control = artifacts.ControlTarget("127.0.0.1:8020", "t" * 32)
            artifacts.stage_artifacts(contract, control=control, root=root)
            self.assertEqual(
                json.loads((root / artifacts.CONTROL_TARGETS).read_text()),
                [{"targets": ["127.0.0.1:8020"]}],
            )
            self.assertEqual((root / artifacts.CONTROL_TOKEN_FILE).read_text(), "t" * 32)

    def test_monitoring_holds_only_the_scrape_token_of_the_control_token(self):
        console = "c0" * 32
        env = {
            artifacts.CONTROL_METRICS_URL_ENV: "http://127.0.0.1:8020",
            artifacts.CONTROL_TOKEN_ENV: console,
        }
        control = artifacts.control_target(env)
        assert control is not None
        self.assertEqual(control.token, scrape_token(console))
        self.assertEqual(
            control.token,
            hmac.new(console.encode(), b"narwhal-metrics-scrape", hashlib.sha256).hexdigest(),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            contract = TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000")
            artifacts.stage_artifacts(contract, control=control, root=root)
            self.assertEqual((root / artifacts.CONTROL_TOKEN_FILE).read_text(), control.token)
            for path in root.rglob("*"):
                if path.is_file():
                    with self.subTest(path=str(path.relative_to(root))):
                        self.assertNotIn(console.encode(), path.read_bytes())

    def test_tool_target_needs_an_http_origin(self):
        self.assertIsNone(artifacts.tool_target({}))
        self.assertEqual(
            artifacts.tool_target({artifacts.TOOL_METRICS_URL_ENV: "http://127.0.0.1:18030"}),
            "127.0.0.1:18030",
        )
        for url in ("https://127.0.0.1:18030", "http://127.0.0.1", "http://127.0.0.1:18030/x"):
            with (
                self.subTest(url=url),
                self.assertRaisesRegex(ValueError, artifacts.TOOL_METRICS_URL_ENV),
            ):
                artifacts.tool_target({artifacts.TOOL_METRICS_URL_ENV: url})

    def test_a_pair_discovers_engines_from_one_source_that_reaches_the_active_router(self):
        """Prometheus keeps a failed discovery source's last list, one list per source.

        A router without the lease answers /narwhal/targets with HTTP 503, so a discovery
        source per router would keep the former active router's final list: an engine that
        leaves after a takeover would stay a target. The pair reads one source, the load
        balancer, and Prometheus scrapes each router's /metrics directly.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            pair = ("router-a:8000", "router-b:8000")
            artifacts.stage_artifacts(TargetContract(pair, "balancer:8000"), root=root)
            prometheus = (root / "prometheus/prometheus.yml").read_text()
            routers = json.loads((root / "prometheus/targets/router.json").read_text())
        engines = prometheus.split("  - job_name: engines\n")[1].split("  - job_name:")[0]
        self.assertEqual(
            re.findall(r"- url: (\S+)", prometheus), ["http://balancer:8000/narwhal/targets"]
        )
        self.assertEqual(engines.count("http_sd_configs:"), 1)
        self.assertEqual(routers, [{"targets": list(pair)}])

    def test_staging_writes_the_tool_target_for_the_tool_job(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mounts"
            contract = TargetContract(("127.0.0.1:8000",), "127.0.0.1:8000")
            artifacts.stage_artifacts(contract, root=root)
            self.assertEqual(json.loads((root / artifacts.TOOL_TARGETS).read_text()), [])
            artifacts.stage_artifacts(contract, tools="127.0.0.1:18030", root=root)
            self.assertEqual(
                json.loads((root / artifacts.TOOL_TARGETS).read_text()),
                [{"targets": ["127.0.0.1:18030"]}],
            )
            prometheus = (root / "prometheus/prometheus.yml").read_text()
        self.assertIn(
            "  - job_name: narwhal-tools\n"
            "    file_sd_configs:\n"
            '      - files: ["/etc/prometheus/targets/tools.json"]\n',
            prometheus,
        )

    def test_console_url_defaults_to_the_tunnel_port_and_refuses_unsafe_values(self):
        self.assertEqual(artifacts.console_url({}), "http://127.0.0.1:18020/console")
        for value in (
            "https://[::1]:8443/console",
            "http://control.example:18020/console",
            "/fleet-control/console",
        ):
            with self.subTest(value=value):
                self.assertEqual(artifacts.console_url({artifacts.CONSOLE_URL_ENV: value}), value)
        for value in (
            "",
            "javascript:alert(1)",
            "ftp://127.0.0.1/console",
            "http://user:secret@127.0.0.1/console",
            "http://127.0.0.1/console?x=1",
            "http://127.0.0.1/console#top",
            'http://127.0.0.1/"><script>',
            "http:///console",
            "http://127.0.0.1/con sole",
            "//control.example/console",
            "fleet-control/console",
        ):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, artifacts.CONSOLE_URL_ENV),
            ):
                artifacts.console_url({artifacts.CONSOLE_URL_ENV: value})
