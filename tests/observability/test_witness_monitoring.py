"""The monitoring stack scrapes `narwhal-witness`, and the dashboard reads what it exports."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from narwhal.observability.stack import artifacts, make_targets
from narwhal.observability.stack.make_targets import TargetContract
from narwhal.observability.stack.start import cli as observe_cli
from narwhal.runtime.witness import StateFile, Witness


def witness_metric_names() -> set[str]:
    """Return the metric names a running witness exports."""
    with tempfile.TemporaryDirectory() as folder:
        state = StateFile(Path(folder) / "witness.json")
        state.save({"epoch": 0, "holder": "", "ttl_s": 0.0, "released": True})
        witness = Witness(state)
        witness.acquire({"holder": "node-1:8000:abc", "ttl_s": 5.0})
        text = witness.metrics()
    return {line.split("{")[0].split()[0] for line in text.splitlines() if not line.startswith("#")}


class WitnessTargetTests(unittest.TestCase):
    def test_the_witness_origin_is_checked_and_written_to_its_own_targets_file(self):
        contract = make_targets.load_contract(
            ["http://router-a:8000", "http://router-b:8000"],
            "http://balancer:8000",
            witness="http://balancer:8470/",
        )
        self.assertEqual(contract.witness, "balancer:8470")
        with self.assertRaisesRegex(ValueError, "requires http"):
            make_targets.load_contract(["http://a:8000"], witness="https://balancer:8470")
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            make_targets.write_contract(contract, output)
            self.assertEqual(
                json.loads((output / "witness.json").read_text()),
                [{"targets": ["balancer:8470"]}],
            )
            make_targets.write_contract(TargetContract(("a:8000",), "a:8000"), output)
            self.assertEqual(json.loads((output / "witness.json").read_text()), [])

    def test_prometheus_scrapes_the_witness_targets_with_the_fleet_label(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "mounts"
            contract = TargetContract(("a:8000",), "a:8000", fleet="fleet-a", witness="w:8470")
            artifacts.stage_artifacts(contract, root=root)
            config = yaml.safe_load((root / "prometheus/prometheus.yml").read_text())
            jobs = {job["job_name"]: job for job in config["scrape_configs"]}
            [discovery] = jobs["narwhal-witness"]["file_sd_configs"]
            [path] = discovery["files"]
            staged = root / "prometheus" / path.removeprefix("/etc/prometheus/")
            self.assertEqual(json.loads(staged.read_text()), [{"targets": ["w:8470"]}])
            self.assertEqual(
                jobs["narwhal-witness"]["relabel_configs"],
                [{"target_label": "fleet", "replacement": "fleet-a"}],
            )

    def test_a_fleet_named_like_a_yaml_value_keeps_its_name_as_the_label(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "mounts"
            for fleet in ("null", "true", "123"):
                contract = TargetContract(("a:8000",), "a:8000", fleet=fleet)
                artifacts.stage_artifacts(contract, root=root)
                config = yaml.safe_load((root / "prometheus/prometheus.yml").read_text())
                labels = [
                    rule["replacement"]
                    for job in config["scrape_configs"]
                    for rule in job.get("relabel_configs", [])
                    if rule.get("target_label") == "fleet"
                ]
                self.assertEqual(set(labels), {fleet})

    def test_the_start_command_reads_the_witness_url_from_its_option_or_variable(self):
        base = ["--router-url", "http://a:8000"]
        for argv, env in (
            ([*base, "--witness-url", "http://w:8470"], {}),
            (base, {"NARWHAL_WITNESS_URL": "http://w:8470"}),
            (base, {}),
        ):
            with (
                self.subTest(argv=argv, env=env),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(observe_cli, "ComposeStack"),
                mock.patch.object(observe_cli, "compose_problem", return_value=None),
                mock.patch.object(observe_cli, "start") as start,
            ):
                self.assertEqual(observe_cli.main(argv), 0)
            witness = start.call_args.args[2].witness
            self.assertEqual(witness, "w:8470" if "8470" in str((argv, env)) else None)


class WitnessPanelTests(unittest.TestCase):
    def test_the_lease_witness_panel_reads_only_what_the_witness_exports(self):
        shipped = json.loads((artifacts.BASE / "grafana-narwhal.json").read_text())
        [panel] = [
            element
            for element in shipped["spec"]["elements"].values()
            if element["spec"]["title"] == "Lease witness"
        ]
        expressions = [
            query["spec"]["query"]["spec"]["expr"]
            for query in panel["spec"]["data"]["spec"]["queries"]
        ]
        used = {
            name
            for expression in expressions
            for name in re.findall(r"\b(narwhal_witness_[a-z_]+)\{", expression)
        }
        self.assertEqual(
            used,
            {
                "narwhal_witness_lease_holder",
                "narwhal_witness_lease_epoch",
                "narwhal_witness_requests_total",
                "narwhal_witness_hold_seconds",
            },
        )
        self.assertLessEqual(used, witness_metric_names())
        for expression in expressions:
            # Every selector names the witness job, so the fleet matcher scopes each one.
            for selector in re.findall(r"\{([^{}]*)\}", expression):
                self.assertIn('job="narwhal-witness"', selector)
        # The panel sits in the dashboard's layout.
        names = [
            item["spec"]["element"]["name"]
            for row in shipped["spec"]["layout"]["spec"]["rows"]
            for item in row["spec"]["layout"]["spec"]["items"]
        ]
        [key] = [k for k, v in shipped["spec"]["elements"].items() if v is panel]
        self.assertIn(key, names)


def witness_panel() -> dict:
    shipped = json.loads((artifacts.BASE / "grafana-narwhal.json").read_text())
    [panel] = [
        element["spec"]
        for element in shipped["spec"]["elements"].values()
        if element["spec"]["title"] == "Lease witness"
    ]
    return panel


class NoWitnessLaneTests(unittest.TestCase):
    """A fleet whose witness Prometheus does not scrape gets one lane that says so."""

    def lane(self) -> tuple[str, dict]:
        panel = witness_panel()
        label = "No witness is scraped for this fleet"
        [query] = [
            query["spec"]
            for query in panel["data"]["spec"]["queries"]
            if query["spec"]["query"]["spec"]["legendFormat"] == label
        ]
        [override] = [
            override
            for override in panel["vizConfig"]["spec"]["fieldConfig"]["overrides"]
            if override["matcher"] == {"id": "byFrameRefID", "options": query["refId"]}
        ]
        return query["query"]["spec"]["expr"], override

    def test_the_lane_shows_no_witness_without_a_colour(self):
        _, override = self.lane()
        self.assertEqual(
            override["properties"],
            [
                {
                    "id": "mappings",
                    "value": [
                        {
                            "type": "value",
                            "options": {"0": {"text": "No witness", "color": "transparent"}},
                        }
                    ],
                }
            ],
        )

    def test_the_lane_appears_only_when_no_witness_was_scraped_in_the_window(self):
        from .test_engine_state_promql import RUN_TIMEOUT_S, UNAVAILABLE, promtool

        expression, _ = self.lane()
        router = ('up{job="narwhal-router",instance="r:8000"}', "1x24")
        witness = 'up{job="narwhal-witness",instance="w:8470"}'
        cases = {
            "no witness": ([router], "0"),
            "witness up": ([router, (witness, "1x24")], None),
            # A witness whose scrape fails shows Down in its own lane instead.
            "witness down": ([router, (witness, "0x24")], None),
        }
        for name, (inputs, expected) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                command = promtool(Path(folder))
                if command is None:
                    self.skipTest(UNAVAILABLE)
                lines = ["rule_files: []", "tests:", "  - interval: 5s", "    input_series:"]
                for series, values in inputs:
                    lines += [
                        f"      - series: {json.dumps(series)}",
                        f"        values: '{values}'",
                    ]
                lines += [
                    "    promql_expr_test:",
                    f"      - expr: {json.dumps(expression.replace('$__range', '2m'))}",
                    "        eval_time: 2m",
                    "        exp_samples:",
                ]
                if expected is None:
                    lines[-1] += " []"
                else:
                    lines += ["          - labels: '{}'", f"            value: {expected}"]
                path = Path(folder) / "lane_test.yml"
                path.write_text("\n".join(lines) + "\n")
                result = subprocess.run(
                    [*command, "test", "rules", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=RUN_TIMEOUT_S,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
