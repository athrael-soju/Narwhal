import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from narwhal.deployment.launch_engine.plan import API_KEY_ENV as ENGINE_KEY_ENV
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.provision import images
from narwhal.deployment.spec import inputs
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.spec.role_env import ROUTER_OPTIONAL, helpers, read_environment
from narwhal.deployment.ssh.target import deployment as deploy
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests.deployment.deploy_hosts import Fleet
from tests.deployment.fixtures import launch_document, runtime
from tests.deployment.hardware_fixtures import SYNTHETIC_HARDWARE

HOSTS = [
    Host("node-1", "NARWHAL_NODE_1_SSH", None, ("router", "engine-1")),
    Host("node-2", "NARWHAL_NODE_2_SSH", None, ("standby-router", "engine-2")),
    Host("node-3", "NARWHAL_LOAD_BALANCER_SSH", None, ("load-balancer", "witness")),
]
RELEASE = "release"
CHANGED = {
    "NARWHAL_ROUTER_URL": "http://192.0.2.1:9000",
    "NARWHAL_TARGETS_URL": "http://192.0.2.9:8080",
    "NARWHAL_FLEET_NAME": "fleet-b",
    "NARWHAL_ALERTMANAGER_URL": "http://192.0.2.9:9093",
    "NARWHAL_GRAFANA_BIND_ADDRESS": "127.0.0.2",
    "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "127.0.0.2:9090",
}


class Asked(dict):
    def __init__(self, given: dict[str, str], mark: str, *, overridden: bool) -> None:
        super().__init__(given)
        self.mark = mark
        self.overridden = overridden

    def get(self, name, default=None):
        return super().get(name) or f"{self.mark}{name}"

    def __getitem__(self, name):
        return self.get(name)

    def __contains__(self, name):
        return self.overridden or super().__contains__(name)


def reruns_roles(fact: str) -> bool:
    return any(rerun.stage == "roles" for rerun in DEPLOY_GRAPH.reruns(fact))


class RoleInputTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        fleet = {
            "hardware": SYNTHETIC_HARDWARE,
            "engine": {"engine_api_key_env": ENGINE_KEY_ENV},
            "engines": [
                {
                    "iid": f"n{n}",
                    "url": f"${{NARWHAL_NODE_{n}_URL}}",
                    "attestation_url": f"${{NARWHAL_NODE_{n}_ATTESTATION_URL}}",
                }
                for n in (1, 2)
            ],
        }
        (self.root / "fleet.json").write_text(json.dumps(fleet))
        records = launch_document()
        records["engines"]["engine-1"]["runtime"] = {**runtime(), "max_sequences": 8}
        records["engines"]["engine-2"] = records["engines"]["engine-1"]
        (self.root / "launch.json").write_text(json.dumps(records))

    def written(self, mark: str, revision: str, *, overridden: bool) -> dict[str, dict[str, str]]:
        given = {
            "NARWHAL_FLEET": str(self.root / "fleet.json"),
            "NARWHAL_LAUNCH_CONFIG": str(self.root / "launch.json"),
            "NARWHAL_NODE_1_IP": f"{mark}NARWHAL_NODE_1_IP",
            "NARWHAL_NODE_2_IP": f"{mark}NARWHAL_NODE_2_IP",
        }
        output = self.root / f"roles-{mark}-{overridden}"
        images.write_roles(HOSTS, Asked(given, mark, overridden=overridden), output, revision)
        return {
            path.name.removeprefix(".env."): read_environment(path)
            for path in sorted(output.glob("*/.env.*"))
        }

    def sources(self) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for overridden in (False, True):
            first = self.written("a.", "1" * 64, overridden=overridden)
            second = self.written("b.", "2" * 64, overridden=overridden)
            self.assertEqual(set(first), {role for host in HOSTS for role in host.roles})
            for role, values in first.items():
                self.assertEqual(set(values), set(second[role]), role)
                for name, value in values.items():
                    sources = found.setdefault(name, set())
                    if value.startswith("a."):
                        self.assertEqual(second[role][name], "b." + value[2:], name)
                        sources.add(value[2:])
                    elif value == "1" * 64:
                        self.assertEqual(second[role][name], "2" * 64, name)
                        sources.add(RELEASE)
                    else:
                        self.assertEqual(value, second[role][name], f"{role} {name}")
        return found

    def test_the_role_files_are_read_with_every_optional_value(self):
        sources = self.sources()
        self.assertEqual(sources["NARWHAL_DEPLOYMENT_REVISION"], {RELEASE})
        self.assertEqual(sources[ROUTER_TOKEN_ENV], {ROUTER_TOKEN_ENV})
        self.assertEqual(sources["NARWHAL_FLEET"], set())
        self.assertEqual(
            sources["NARWHAL_ENGINE_PORT"],
            {"NARWHAL_ENGINE_PORT", "NARWHAL_NODE_1_ENGINE_PORT", "NARWHAL_NODE_2_ENGINE_PORT"},
        )
        for field in ROUTER_OPTIONAL:
            self.assertEqual(sources[f"NARWHAL_{field}"], {f"NARWHAL_{field}"})

    def test_a_helper_pin_names_the_file_the_same_attempt_writes(self):
        # The one value that follows neither an input nor the release is the SHA-256 of a helper
        # of the Narwhal that runs `roles`. The attempt copies the helper with the role file.
        values = self.written("a.", "1" * 64, overridden=False)["engine-1"]
        chosen = helpers(images.launcher(None))
        self.assertTrue(chosen)
        for helper in chosen:
            copied = self.root / "roles-a.-False" / "node-1" / helper.name
            self.assertEqual(
                values[helper.sha256_env], hashlib.sha256(copied.read_bytes()).hexdigest()
            )

    def test_every_value_comes_from_an_input_that_reruns_roles(self):
        stale = []
        for name, sources in sorted(self.sources().items()):
            for source in sorted(sources):
                facts = ("release",) if source == RELEASE else inputs.digested_by(source)
                if not any(reruns_roles(fact) for fact in facts):
                    stale.append(f"{name} from {source} ({', '.join(facts) or 'no input'})")
        self.assertEqual(
            stale,
            [],
            "the roles stage writes these to a role file, but no input that digests them "
            "reruns roles, so a host keeps the old value; name each in an input fact of "
            "deploy_graph.py that reruns roles",
        )

    def test_a_changed_role_setting_changes_the_inputs_that_digest_it(self):
        self.assertEqual(set(CHANGED), set(inputs.ROLE_SETTINGS), "give each setting a value")
        (self.root / "fleet").mkdir()
        env = Fleet(self.root / "fleet").env
        before = deploy.inputs(env)
        for name, value in CHANGED.items():
            self.assertNotEqual(env.get(name), value, name)
            after = deploy.inputs({**env, name: value})
            changed = {fact for fact in before if before[fact].digest != after[fact].digest}
            self.assertEqual(changed, set(inputs.digested_by(name)), name)
            self.assertIn("role_settings", changed, name)


if __name__ == "__main__":
    unittest.main()
