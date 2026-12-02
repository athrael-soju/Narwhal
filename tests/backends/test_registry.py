import json
import sys
import tempfile
import unittest
from pathlib import Path

from narwhal.backends import EngineBackend, load, names
from narwhal.config.loading import load as load_fleet
from narwhal.deployment.launch_engine.backend import EngineLauncher
from narwhal.engines.attestation import EngineIdentityReader
from narwhal.engines.connector import KvHandoff
from narwhal.engines.dialect import EngineDialect
from narwhal.engines.fabric import FabricLifecycle
from narwhal.engines.kv_events import KvEventDecoder
from narwhal.engines.metrics import EngineMetrics
from narwhal.engines.role_switch import RoleSwitcher

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools/maintenance"))
import check_boundary  # noqa: E402


class RegistryTests(unittest.TestCase):
    def test_every_registered_backend_implements_each_interface(self):
        self.assertIn("vllm", names())
        for name in names():
            backend = load(name)
            with self.subTest(backend=name):
                self.assertIsInstance(backend, EngineBackend)
                self.assertEqual(backend.name, name)
                self.assertIsInstance(backend.dialect, EngineDialect)
                self.assertTrue(backend.connectors)
                for connector in backend.connectors.values():
                    self.assertIsInstance(connector, KvHandoff)
                self.assertIsInstance(backend.identity, EngineIdentityReader)
                self.assertIsInstance(backend.kv_events, KvEventDecoder)
                self.assertIsInstance(backend.metrics, EngineMetrics)
                self.assertIsInstance(backend.fabric, FabricLifecycle)
                if backend.launcher is not None:
                    self.assertIsInstance(backend.launcher(), EngineLauncher)
                self.assertIsInstance(backend.role_switch, RoleSwitcher)

    def test_unknown_backend_and_connector_are_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown engine backend 'nope'.*vllm"):
            load("nope")
        with self.assertRaisesRegex(ValueError, "no connector 'nope'.*nixl"):
            load("vllm").connector("nope")

    def test_fleet_config_selects_and_validates_the_backend(self):
        fleet = json.loads((ROOT / "tests/data/fleet.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fleet.json"
            path.write_text(json.dumps(fleet))
            self.assertEqual(load_fleet(path).backend, "vllm")
            for engine, error in (
                ({"backend": "nope"}, "unknown engine backend 'nope'"),
                ({"connector": "nope"}, "backend 'vllm' has no connector 'nope'"),
                ({"dialect": "nope"}, "backend 'vllm' has no dialect 'nope'"),
            ):
                path.write_text(
                    json.dumps({**fleet, "engine": {**fleet.get("engine", {}), **engine}})
                )
                with self.subTest(engine=engine), self.assertRaisesRegex(ValueError, error):
                    load_fleet(path)


class VllmBackendTests(unittest.TestCase):
    def setUp(self):
        self.backend = load("vllm")

    def test_handoff_bound_leaves_one_renewal_interval(self):
        nixl = self.backend.connector("nixl")
        for lease in (6, 7, 30, 60):
            self.assertEqual(nixl.handoff_bound(lease), lease - lease // 6)

    def test_transfer_totals_sum_ranks(self):
        text = (
            'vllm:nixl_xfer_time_seconds_count{rank="0"} 2\n'
            'vllm:nixl_xfer_time_seconds_sum{rank="0"} 0.5\n'
            'vllm:nixl_xfer_time_seconds_count{rank="1"} 3\n'
            'vllm:nixl_xfer_time_seconds_sum{rank="1"} 1.0\n'
        )
        self.assertEqual(self.backend.metrics.transfer_totals(text), (5.0, 1.5))
        self.assertIsNone(self.backend.metrics.transfer_totals("other 1\n"))


class BoundaryTests(unittest.TestCase):
    def test_coupling_is_found_in_code_and_imports_but_not_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "module.py"
            for source, expected in (
                ("# vLLM closes idle connections.\nx = 1\n", False),
                ('PATH = "/reset_prefix_cache_vllm"\n', True),
                ("from ..backends.vllm import backend\n", True),
                ("from ..backends import load\n", False),
                ("nixl = True\n", True),
                ('message = f"{iid} vLLM {version}"\n', True),
            ):
                path.write_text(source)
                with self.subTest(source=source):
                    self.assertEqual(check_boundary.coupled(path), expected)

    def test_repository_respects_the_boundary(self):
        self.assertEqual(check_boundary.main(), 0)

    def planted(self, files: dict[str, str]) -> list[str]:
        """Return the boundary violations of a package that holds only `files`."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "narwhal"
        for name, text in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return check_boundary.violations(source)

    def test_each_import_rule_fails_on_a_planted_import(self):
        cases = {
            "profiling/ and diagnostics/ do not import runtime/": {
                "runtime/lease.py": "x = 1\n",
                "diagnostics/check/gate.py": "def run():\n    from ...runtime import lease\n",
            },
            "runtime/ imports serving/ at run time only for Membership in runtime/state.py": {
                "serving/app.py": "x = 1\n",
                "runtime/witness.py": "from ..serving import app\n",
            },
            "scheduling/control.py and serving/policy.py load no router construction": {
                "serving/router/routing.py": "x = 1\n",
                "serving/retry.py": "from .router.routing import x\n",
                "serving/policy.py": "from .retry import x\n",
            },
            (
                "the stage runner, deploy inputs, CRD schema and fleet environment load no SSH "
                "client"
            ): {
                "deployment/spec/hosts.py": "SSH = 1\n",
                "deployment/capacity/fabric.py": "from ..spec.hosts import SSH\n",
                "deployment/spec/fleet_resource/identity.py": "from ...capacity import fabric\n",
            },
            "the router loads no profiling probe": {
                "profiling/probe/calibrate.py": "x = 1\n",
                "profiling/calibration.py": "from .probe.calibrate import x\n",
                "serving/app.py": "from ..profiling.calibration import x\n",
            },
        }
        for name, files in cases.items():
            with self.subTest(rule=name):
                found = [line for line in self.planted(files) if line.endswith(name)]
                self.assertEqual(len(found), 1, found)

    def test_type_checking_and_allowed_imports_pass_the_rules(self):
        found = self.planted(
            {
                "serving/router/membership.py": "x = 1\n",
                "serving/router/routing.py": "x = 1\n",
                "runtime/state.py": "def load():\n    from ..serving.router.membership import x\n",
                "runtime/standby.py": (
                    "from typing import TYPE_CHECKING\n"
                    "if TYPE_CHECKING:\n"
                    "    from ..serving.router.routing import x\n"
                ),
            }
        )
        self.assertEqual([line for line in found if "runtime/" in line], [])

    def test_a_standalone_module_fails_on_any_import_outside_the_standard_library(self):
        for source in ("import httpx\n", "def f():\n    from .plan import x\n"):
            with self.subTest(source=source):
                found = self.planted({"deployment/launch_engine/verdict.py": source})
                self.assertIn(
                    "narwhal/deployment/launch_engine/verdict.py imports "
                    + ("httpx" if "httpx" in source else ".plan")
                    + ": standalone modules import only the standard library",
                    found,
                )

    def test_a_name_comes_from_the_subpackage_module_that_defines_it(self):
        files = {
            "profiling/probe/engine.py": "from .sweep import grid\n",
            "profiling/probe/sweep.py": "def grid():\n    pass\n",
            "profiling/store.py": "from .probe.engine import grid\n",
        }
        self.assertIn(
            "narwhal.profiling.store imports grid from narwhal.profiling.probe.engine, "
            "which does not define it",
            self.planted(files),
        )
        files["profiling/store.py"] = "from .probe.sweep import grid\n"
        self.assertNotIn("does not define", " ".join(self.planted(files)))
