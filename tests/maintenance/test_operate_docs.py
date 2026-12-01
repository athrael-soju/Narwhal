"""Check the operator procedures against the code they drive."""

import inspect
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.contracts import CONTRACTS, HANDOFF, METRICS
from narwhal.deployment import balancer, remote, role_env
from narwhal.deployment.attestation_contract import cli as attestation_cli
from narwhal.deployment.launch_engine.cli import ACTIONS as ENGINE_ACTIONS
from narwhal.profiling.probe.sweep import DECODE_REPEATS
from narwhal.serving import app as serving_app
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_HEADERS
from tests.fixtures import ROOT, fleet

OPERATE = ROOT / "docs/operate"
# The subcommands of release 0.13.0's `narwhal-engine`, and of its attestation module.
ENGINE_ACTIONS_0_13 = (
    "prepare",
    "check",
    "measure-cache",
    "model-dimensions",
    "handshake-policy",
    "start",
    "capture-cache",
    "cache-registration",
    "start-shared",
    "start-native",
    "stop-native",
)
ATTESTATION_COMMANDS_0_13 = (
    "capture-connector",
    "native-capture",
    "capture-model-dimensions",
    "generate",
    "serve",
    "finalize-fleet",
)


def page(relative):
    return (ROOT / "docs" / relative).read_text()


def python_heredocs(text):
    """Return the body of every `python3 - ... <<'PY'` heredoc in the page."""
    return re.findall(r"<<'PY'\n(.*?)\nPY\n", text, flags=re.S)


class HandoffCheckTests(unittest.IsolatedAsyncioTestCase):
    """The held-state check of profile activation accepts a handoff the router writes."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = fleet(self.root)
        self.cfg.state_path = self.root / "handoff.json"
        app = serving_app.create_app(self.cfg)
        self.router = app.state.router
        self.addAsyncCleanup(self.router.engines.aclose)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://router",
            headers=CONTROL_HEADERS,
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_the_activation_check_accepts_the_routers_handoff_with_a_hold(self):
        with patch.object(
            serving_app,
            "capture_process_identities",
            new=AsyncMock(return_value=({"e0": 100}, {})),
        ):
            drained = await self.client.post("/narwhal/lifecycle/drain", json={"engines": ["e0"]})
        self.assertEqual(drained.status_code, 200, drained.text)
        handoff = await self.client.get("/narwhal/handoff")
        self.assertEqual(handoff.status_code, 200, handoff.text)
        saved = self.root / "activation-handoff.json"
        saved.write_bytes(handoff.content)
        source = json.loads((ROOT / "tests/data/fleet.json").read_text())
        names = {spec.iid for spec in self.cfg.engines}
        source["engines"] = [row for row in source["engines"] if row["iid"] in names]
        source.setdefault("recovery", {})["state_path"] = str(self.root / "resume-state.json")
        activation = self.root / "fleet-activation.json"
        activation.write_text(json.dumps(source))
        [check] = [
            block
            for block in python_heredocs(page("operate/03-Restart-Engines.md"))
            if '"narwhal.handoff"' in block
        ]
        result = subprocess.run(
            [sys.executable, "-", str(activation), str(saved)],
            input=check,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("saved holds: ['e0']", result.stdout)
        self.assertEqual((self.root / "resume-state.json").read_bytes(), handoff.content)


class HandoffVersionTests(unittest.TestCase):
    def test_pages_name_the_handoff_version_this_release_writes(self):
        current = CONTRACTS[HANDOFF].current
        recovery = page("configuration/03-Recovery-and-Validation.md")
        self.assertIn(f"- state handoff schema version {current}.", recovery)
        restart = page("operate/03-Restart-Engines.md")
        self.assertIn(f"a state handoff with `schema_version` {current},", restart)
        self.assertIn(f'handoff["schema_version"] == {current}', restart)


def sections(text):
    """Split a page into its introduction and its `## ` sections, each with its heading."""
    return re.split(r"\n(?=## )", text)


def fenced(text):
    return re.findall(r"```(?:bash|sh)\n(.*?)```", text, flags=re.S)


class ControlTokenDocsTests(unittest.TestCase):
    """Every documented way to start a router gives it the control token."""

    def test_the_fleet_example_gives_every_input_plan_requires(self):
        import yaml

        from narwhal.deployment import deploy, fleet_spec

        with self.assertRaises(deploy.InputError) as raised:
            deploy.inputs({})
        # A name with a placeholder, such as NARWHAL_NODE_<n>_SSH, is per host.
        required = {
            name
            for problem in raised.exception.problems
            for name in re.findall(r"NARWHAL_[A-Z0-9_]+<?", problem)
            if not name.endswith("<")
        }
        self.assertIn(ROUTER_TOKEN_ENV, required)
        example = yaml.safe_load((ROOT / "config/fleet.example.yaml").read_text())
        self.assertEqual(fleet_spec.check_document(example, target="ssh"), [])
        secrets = yaml.safe_load((ROOT / "config/fleet-secrets.example.yaml").read_text())
        self.assertEqual(set(secrets), {"routerToken"})
        env = fleet_spec.ssh_env(example, {"routerToken": "0" * 64})
        self.assertEqual(required - set(env), set())

    def test_the_router_role_file_rows_name_every_variable_the_role_holds(self):
        env = {f"NARWHAL_{field}": "synthetic" for field in role_env.ROUTER_OPTIONAL}
        env[ROUTER_TOKEN_ENV] = "synthetic"
        values = role_env.select_values("router", None, {"engines": []}, env)
        text = page("configuration/04-Deployment-Inputs.md")
        [row] = [
            line for line in text.splitlines() if line.startswith("| `runs/deployment/.env.router`")
        ]
        for name in values:
            with self.subTest(name=name):
                self.assertRegex(row, rf"`{name}[`=]")
        self.assertIn("| `runs/deployment/.env.standby-router`", text)

    def test_the_environment_table_names_what_create_app_reads(self):
        text = page("configuration/01-Fleet-Schema.md")
        for name in ("NARWHAL_FLEET", ROUTER_TOKEN_ENV):
            with self.subTest(name=name):
                self.assertRegex(text, rf"\n\| `{name}` +\|")
        self.assertIn(ROUTER_TOKEN_ENV, page("Configuration.md"))

    def test_every_narwhal_serve_example_in_operate_has_the_token(self):
        for path in sorted(OPERATE.glob("*.md")):
            parts = sections(path.read_text())
            for section in parts[1:]:
                for block in fenced(section):
                    if not re.search(r"^\s*(\S*/)?narwhal-serve\b", block, flags=re.M):
                        continue
                    with self.subTest(page=path.name, section=section.splitlines()[0]):
                        self.assertTrue(
                            ROUTER_TOKEN_ENV in section or ROUTER_TOKEN_ENV in parts[0],
                            "name NARWHAL_ROUTER_TOKEN in the section or the prerequisites",
                        )


def paragraph_before(text, index):
    """Return the paragraph that ends before `index`."""
    head = text[:index].rstrip()
    return head[head.rfind("\n\n") + 1 :]


class LeaseHolderDocsTests(unittest.TestCase):
    """Procedures read the routes that only the lease holder answers at its own address."""

    def test_every_router_url_setup_in_operate_names_the_lease_holder(self):
        for path in sorted(OPERATE.glob("*.md")):
            text = path.read_text()
            for block in re.finditer(r"```bash\n(.*?)```", text, flags=re.S):
                if not re.search(r"\bROUTER_URL=", block[1]):
                    continue
                with self.subTest(page=path.name):
                    before = paragraph_before(text, block.start())
                    self.assertIn("holds the lease", before)
                    self.assertIn("not the load balancer", before)
                    self.assertNotRegex(block[1], r"ROUTER_URL='[^']*'")

    def test_no_page_reads_a_lease_holder_route_through_the_load_balancer(self):
        forwarded = {path for _, path in balancer.SERVING_ROUTES}
        pages = [*OPERATE.glob("*.md"), *(ROOT / "docs/deploy").glob("*.md")]
        pages += [ROOT / "docs/troubleshoot/02-Router-Recovery.md"]
        through = r"through (?:the load balancer|HAProxy)"
        route = r"`(?:GET |POST )?(/narwhal/[a-z/]+|/metrics)`"
        # A route read in the same clause as the load balancer, before or after it.
        clause = re.compile(rf"{through}[^.;]*?{route}|{route}[^.;,]*?{through}", flags=re.I)
        for path in sorted(pages):
            for sentence in re.split(r"(?<=[.:])\s+", path.read_text()):
                if re.search(r"404|shipped file", sentence):
                    continue
                for found in clause.finditer(sentence):
                    read = found[1] or found[2]
                    with self.subTest(page=path.name, sentence=sentence[:80]):
                        self.assertIn(read, forwarded, "it answers 404 through the load balancer")


class DeployRouteDocsTests(unittest.TestCase):
    """Operate pages give the `narwhal deploy run` route for a deployed fleet."""

    def test_restart_and_membership_pages_link_the_rerun_table(self):
        for name in ("03-Restart-Engines.md", "08-Joining-and-Removing-Engines.md"):
            with self.subTest(page=name):
                text = (OPERATE / name).read_text()
                self.assertIn("## On a fleet that `narwhal deploy` runs", text)
                self.assertIn("(../Deploy.md#rerunning-after-a-change)", text)
                self.assertIn("stages/fleet-limits/attempt-<n>/fleet.json", text)
        rows = page("Deploy.md")
        self.assertIn("| Launch directory whose recorded engine has stopped |", rows)
        self.assertIn("| Engine process restarted |", rows)

    def test_recovery_pages_link_the_deploy_route(self):
        anchor = "03-Restart-Engines.md#on-a-fleet-that-narwhal-deploy-runs"
        self.assertIn(anchor, page("troubleshoot/01-Engine-Recovery.md"))
        self.assertIn("narwhal deploy run", page("troubleshoot/02-Router-Recovery.md"))

    def test_the_upgrade_page_states_the_contracts_that_change_from_0_13(self):
        text = page("operate/04-Upgrade-and-Validate.md")
        upgrade = text.split("## Upgrading from 0.13.0\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn(f"`narwhal.metrics` 3 to {CONTRACTS[METRICS].current}", upgrade)
        self.assertIn("`narwhal_slo_seconds` carries an `origin` label", upgrade)
        self.assertIn(f"`narwhal-profile --decode-repeats` defaults to {DECODE_REPEATS}", upgrade)
        self.assertIn("answers `/health` with HTTP 503", upgrade)
        self.assertIn("status_code = 503", inspect.getsource(serving_app))

    def test_the_upgrade_page_replaces_each_command_that_0_13_had_and_this_release_lacks(self):
        text = page("operate/04-Upgrade-and-Validate.md")
        self.assertIn("### Commands removed since 0.13.0\n", text)
        removed = text.split("### Commands removed since 0.13.0\n", 1)[1].split("\n#", 1)[0]
        rows = [line for line in removed.splitlines() if line.startswith("| `")]
        gone = [name for name in ENGINE_ACTIONS_0_13 if name not in ENGINE_ACTIONS]
        self.assertEqual(gone, ["handshake-policy", "cache-registration"])
        for name in gone:
            self.assertTrue(any(f"`narwhal-engine {name}" in row for row in rows), name)
        source = inspect.getsource(attestation_cli)
        for name in ATTESTATION_COMMANDS_0_13:
            if f'"{name}"' not in source:
                self.assertTrue(
                    any(f"`{name}" in row or f"cli {name}" in row for row in rows), name
                )
        for script in ("discover_deployment.py", "prepare_host_env.py", "fabric_budget.py"):
            self.assertTrue(any(script in row for row in rows), script)
        for command in ("plan", "check-access", "prepare", "install", "shell", "tunnel"):
            self.assertTrue(any(f"deploy_hosts.py {command}" in row for row in rows), command)
        # `probe` is new in this release, so the page never lists it as changed or removed.
        self.assertNotIn("narwhal-engine probe", removed)
        self.assertIn("`narwhal-engine` gains `inspect-host` and `probe`", text)

    def test_the_upgrade_page_gives_exit_status_4_to_deploy_host_scripts(self):
        text = page("operate/04-Upgrade-and-Validate.md")
        self.assertNotRegex(text, r"`narwhal-engine` exits 4")
        self.assertIn("host script exits 4", text)
        self.assertIn("exit 4", inspect.getsource(remote))
