"""Monitoring mounts remain readable when deployment files use private permissions."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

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
                    artifacts.TOOL_TARGETS,
                    "prometheus/targets/router.json",
                    "prometheus/targets/sidecars.json",
                    "prometheus/targets/witness.json",
                }
                self.assertEqual(
                    {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}, expected
                )
                # Container UIDs need search and read on each mount root and its contents. Host
                # ancestors retain the deployment account's access.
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

    def test_the_served_dashboard_selects_a_fleet_in_every_query(self):
        marked = artifacts.narwhal_dashboard(self.shipped)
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

    def test_the_dashboard_marks_drains_and_readmissions_for_the_selected_fleet(self):
        marked = artifacts.narwhal_dashboard(self.shipped)
        names = {a["spec"]["name"]: a["spec"] for a in marked["spec"]["annotations"]}
        drains = names["Engine drains"]["query"]["spec"]["expr"]
        readmissions = names["Engine readmissions"]["query"]["spec"]["expr"]
        # A drain from any source marks the rising edge of the router's draining gauge, and a
        # readmission a new recovery or the gauge's falling edge.
        self.assertIn('narwhal_engine_draining{fleet=~"$fleet",job="narwhal-router"', drains)
        self.assertIn("narwhal_engine_readmissions_total{fleet=~", readmissions)
        self.assertIn('"evidence", "operator"', readmissions)
        for name in ("Engine drains", "Engine readmissions"):
            self.assertEqual((names[name]["enable"], names[name]["hide"]), (True, True))
        self.assertFalse(any("narwhal_control_" in json.dumps(a) for a in names.values()))
        # The dashboard links to nothing outside Grafana.
        self.assertEqual(marked["spec"]["links"], self.shipped["spec"]["links"])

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

        A router without the lease answers /narwhal/targets with HTTP 503. A discovery source per
        router would then keep the former active router's final list, and an engine that leaves
        after a takeover would stay a target. The pair reads one source, the load balancer, and
        Prometheus scrapes each router's /metrics directly.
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
