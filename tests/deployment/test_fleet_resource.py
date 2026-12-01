"""Tests for the NarwhalFleet resource.

They cover the names derived from one API group, a schema whose every list, string and map is
bounded, the CRD rendered from that schema, and the variables a fleet gives
`kubernetes_target.inputs()`.
"""

import copy
import hashlib
import json
import re
import unittest
from pathlib import Path

import yaml

from narwhal.deployment import (
    discovery,
    fleet_resource,
    kubernetes_target,
    release_manifest,
    stages,
)
from narwhal.deployment.deploy import InputError
from narwhal.deployment.fleet_resource import (
    GROUP,
    LAUNCH_REFUSED,
    SCHEMA,
    STAGES,
    spec_env,
)
from narwhal.deployment.launch_engine.kubernetes import MODEL_VOLUME_SOURCES
from narwhal.observability.stack.chart_dashboard import chart_dashboard
from narwhal.runtime import kubernetes_lease
from tests.deployment import fleet_fixtures, kubernetes_cluster
from tools.maintenance import crd_schema

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "src" / "narwhal" / "contracts.py"
# The retired API group of the fleet resource.
OLD_GROUP = "narwhal.io"
# The variables a full fleet gives that the stub's environment does not hold, with the fact
# each one belongs to, as `inputs()` classifies them.
NEW_VARIABLES = {
    "NARWHAL_KUBERNETES_FLEET_UID": "cluster",
    "NARWHAL_KUBERNETES_API_KEY_SECRET": "credential",
    "NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET": "control_credential",
    "NARWHAL_KUBERNETES_ROUTERS": "router",
    "NARWHAL_KUBERNETES_HAPROXY": "router",
    "NARWHAL_KUBERNETES_HAPROXY_IMAGE": "router",
    "NARWHAL_KUBERNETES_FABRIC_IMAGE": "discovery",
    "NARWHAL_KUBERNETES_RDMA_RESOURCE": "discovery",
    "NARWHAL_KUBERNETES_RUNTIME_CLASS": "discovery",
    "NARWHAL_ENGINE_PORT": "discovery",
    "NARWHAL_ATTEST_PORT": "discovery",
    "NARWHAL_KV_SIDE_CHANNEL_PORT": "discovery",
    "NARWHAL_UCX_TCP_PORT_RANGE": "discovery",
    "NARWHAL_NODE_2_ENGINE_PORT": "discovery",
    "NARWHAL_NODE_2_ATTEST_PORT": "discovery",
    "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "discovery",
    "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "discovery",
    "NARWHAL_MODEL_PATH": "discovery",
    "NARWHAL_MODEL_SHA256": "discovery",
    "NARWHAL_ENGINE_BACKEND": "discovery",
    "NARWHAL_NODE_1_FABRIC_INTERFACE": "discovery",
    "NARWHAL_NODE_2_FABRIC_INTERFACE": "discovery",
    "NARWHAL_NODE_2_RDMA_GID_INDEX": "fabric_test",
    "NARWHAL_NODE_2_RDMA_ROCE_MODE": "fabric_test",
    "NARWHAL_RDMA_GID_INDEX": "fabric_test",
    "NARWHAL_RDMA_ROCE_MODE": "fabric_test",
    "NARWHAL_FLEET_SETTINGS": "slo",
    "NARWHAL_PROFILE_DECODE_CONCURRENCY": "profiling",
    "NARWHAL_STAGE_TIMEOUT_SECONDS": None,
    "NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS": None,
}
# Credential names with and without a prefix, plural, and as files.
CREDENTIALS = (
    "NARWHAL_TOKEN",
    "NARWHAL_HF_TOKEN",
    "NARWHAL_HF_TOKEN_FILE",
    "NARWHAL_NODE_1_TOKEN",
    "NARWHAL_TOKENS",
    "NARWHAL_SECRET",
    "NARWHAL_SECRET_FILE",
    "NARWHAL_CLIENT_SECRETS",
    "NARWHAL_APIKEY",
    "NARWHAL_OPENAI_APIKEY_FILE",
    "NARWHAL_API_KEYS",
    "NARWHAL_KEY",
    "NARWHAL_KEY_FILE",
    "NARWHAL_CREDENTIALS",
    "NARWHAL_CREDENTIALS_FILE",
    "NARWHAL_AWS_CREDENTIAL_FILE",
    "NARWHAL_CREDS",
    "NARWHAL_DB_PASSWORD_FILE",
    "NARWHAL_PASSWD",
    "NARWHAL_ROUTER_TOKEN",
    "NARWHAL_CONTROL_TOKEN",
)
CLAIM = "narwhal-state"
# The narwhal chart's default: a claim and nothing else.
POLICY = fleet_resource.VolumePolicy()


def nodes(node, path=""):
    """Every schema node under `node`, with its path."""
    yield path, node
    for name, child in node.get("properties", {}).items():
        yield from nodes(child, f"{path}.{name}")
    if isinstance(node.get("items"), dict):
        yield from nodes(node["items"], f"{path}[]")
    if isinstance(node.get("additionalProperties"), dict):
        yield from nodes(node["additionalProperties"], f"{path}{{}}")


def go_match(pattern, value):
    """Return whether `value` matches `pattern` as the API server's Go regexp matches it.

    There `$` ends the text, where Python's also matches before a final newline.
    """
    if pattern.endswith("$"):
        pattern = pattern[:-1] + r"\Z"
    return re.search(pattern, value) is not None


def schema_path(field):
    """Return a field as the API server names it, as a path of `at`: `a.b[1].c` is `a.b.[].c`."""
    return re.sub(r"\[[0-9]+\]", ".[]", field)


def value_at(document, field):
    value = document
    for name in re.findall(r"[^.\[\]]+|\[[0-9]+\]", field):
        value = value[int(name[1:-1])] if name.startswith("[") else value[name]
    return value if field else document["metadata"]["name"]


def strings(value, path):
    """Every string in a document, with the field path the API server would name."""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from strings(item, f"{path}.{name}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from strings(item, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def rules(node):
    return [item["rule"] for item in node.get("x-kubernetes-validations", [])]


def at(path):
    node = SCHEMA
    for name in path.split(".") if path else ():
        if name == "[]":
            node = node["items"]
        elif "properties" in node:
            node = node["properties"][name]
        else:
            node = node["additionalProperties"]
    return node


def names_domain(text: str, domain: str) -> bool:
    """Whether `text` names `domain`, or a name under it, as a word of its own."""
    for word in re.findall(r"[A-Za-z0-9.-]+", text):
        word = word.strip(".-")
        if word == domain or word.endswith("." + domain):
            return True
    return False


class Names(unittest.TestCase):
    def test_every_name_derives_from_the_group(self):
        for name in (
            fleet_resource.PLACEMENT_GATE,
            fleet_resource.GATE_LABEL,
            fleet_resource.CONFIG_SHA256,
            fleet_resource.SCHEMA_SHA256,
            fleet_resource.REQUESTED_AT,
            fleet_resource.stage_condition("profile"),
        ):
            with self.subTest(name):
                self.assertTrue(name.endswith(f"{GROUP}/{name.rpartition('/')[2]}"))
        self.assertEqual(fleet_resource.CONTROLLER_LEASE, f"controller.{GROUP}")
        self.assertEqual(fleet_resource.CRD_NAME, f"narwhalfleets.{GROUP}")
        self.assertEqual(fleet_resource.API_VERSION, f"{GROUP}/v1alpha1")

    def test_the_group_is_written_once_and_the_old_one_is_gone(self):
        self.assertEqual(CONTRACTS.read_text().count(GROUP), 1)
        self.assertTrue(GROUP.endswith(".example.com"))
        self.assertEqual(kubernetes_lease.RELEASED, f"{GROUP}/released-by")
        # The charts write the group through the `narwhal.group` template. Nothing in the package,
        # the charts, the tools or the docs names the retired group. The goldens hold the rendering
        # that the controller's builders replaced.
        stale = []
        for top in ("src", "deploy", "tools", "docs"):
            for path in sorted((ROOT / top).rglob("*")):
                text = path.suffix in {".py", ".yaml", ".tpl", ".json", ".md"} and path.is_file()
                if text and names_domain(path.read_text(), OLD_GROUP):
                    stale.append(str(path.relative_to(ROOT)))
        self.assertEqual(stale, [])

    def test_the_stale_group_check_finds_the_old_group_in_any_of_its_forms(self):
        for text in ("apiVersion: fleets.narwhal.io/v1", "narwhal.io/role: router", "narwhal.io."):
            with self.subTest(text):
                self.assertTrue(names_domain(text, OLD_GROUP))
        self.assertFalse(names_domain("unnarwhal.io and narwhal.iot", OLD_GROUP))

    def test_each_stage_has_a_condition_the_status_can_hold(self):
        pattern = at("status.conditions.[].type")["pattern"]
        for stage in STAGES:
            with self.subTest(stage):
                self.assertRegex(fleet_resource.stage_condition(stage), pattern)
                self.assertLessEqual(len(fleet_resource.stage_condition(stage)), 316)
        for condition in fleet_resource.CONDITIONS:
            self.assertRegex(condition, pattern)
        self.assertEqual(
            at("status.conditions")["maxItems"], len(fleet_resource.CONDITIONS) + len(STAGES)
        )
        self.assertEqual(at("status.conditions")["x-kubernetes-list-map-keys"], ["type"])
        with self.assertRaisesRegex(ValueError, "not a stage"):
            fleet_resource.stage_condition("helm-upgrade")

    def test_stage_names_follow_the_graph(self):
        self.assertEqual(at("spec.until")["enum"], list(STAGES))
        timed = list(at("spec.timeouts.stages")["properties"])
        self.assertEqual(timed, list(fleet_resource.TIMEOUT_STAGES))
        self.assertEqual(timed[: len(STAGES)], list(STAGES))
        self.assertEqual(list(at("status.stages")["properties"]), list(STAGES))
        self.assertEqual(
            fleet_resource.stage_timeout_env("engine-prepare"),
            "NARWHAL_STAGE_ENGINE_PREPARE_TIMEOUT_SECONDS",
        )
        self.assertIn(
            '"NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS"',
            Path(stages.__file__).read_text(),
        )


class FleetTerms(unittest.TestCase):
    def test_a_variable_becomes_its_field_once(self):
        self.assertEqual(
            fleet_resource.fleet_terms("set NARWHAL_TRANSFER_DEVICES"),
            "set the spec.engines.launch entry NARWHAL_TRANSFER_DEVICES",
        )
        # A placeholder message already names the entry.
        named = "spec.engines.launch entry NARWHAL_TRANSFER_DEVICES still holds CHANGE-ME"
        self.assertEqual(fleet_resource.fleet_terms(named), named)


class Bounds(unittest.TestCase):
    """Bounds on fleet input.

    Unbounded input would let a fleet grow without limit and push a CEL rule over the API server's
    cost budget, which refuses the CRD.
    """

    def test_a_pattern_ends_at_the_end_of_the_text(self):
        schema = {"type": "string", "maxLength": 63, "pattern": "^[a-z0-9-]+$"}
        self.assertEqual(fleet_resource.structural_problems("node-1", schema, "name"), [])
        self.assertEqual(
            fleet_resource.structural_problems("node-1\n", schema, "name"),
            ["name: 'node-1\\n' is not of the form the field takes"],
        )

    def test_every_list_string_and_map_is_bounded(self):
        for path, node in nodes(SCHEMA):
            with self.subTest(path or "/"):
                if node.get("type") == "array":
                    self.assertIn("maxItems", node)
                    self.assertIn(node.get("x-kubernetes-list-type"), ("atomic", "map"))
                if node.get("type") == "string":
                    self.assertIn("maxLength", node)
                if "additionalProperties" in node:
                    self.assertIn("maxProperties", node)
                if node.get("type") == "integer":
                    self.assertTrue("maximum" in node or node.get("format") == "int64")

    def test_a_check_finds_a_missing_bound(self):
        broken = copy.deepcopy(SCHEMA)
        del broken["properties"]["spec"]["properties"]["engines"]["properties"]["nodes"]["maxItems"]
        unbounded = [
            path
            for path, node in nodes(broken)
            if node.get("type") == "array" and "maxItems" not in node
        ]
        self.assertEqual(unbounded, [".spec.engines.nodes"])

    def test_every_rule_reads_only_bounded_values(self):
        for path, node in nodes(SCHEMA):
            for rule in rules(node):
                with self.subTest(path=path, rule=rule):
                    if node.get("type") == "string":
                        self.assertIn("maxLength", node)
                    if ".all(" in rule or ".filter(" in rule:
                        iterated = [
                            node["properties"][name]
                            for name in re.findall(r"self\.(\w+)\.all\(", rule)
                        ]
                        self.assertTrue(
                            "maxProperties" in node
                            or "maxItems" in node
                            or "[" in rule
                            or (iterated and all("maxItems" in item for item in iterated))
                        )


class Rules(unittest.TestCase):
    def test_a_namespace_holds_one_fleet_named_fleet(self):
        self.assertIn("self.metadata.name == 'fleet'", rules(SCHEMA))
        with self.assertRaisesRegex(ValueError, "named fleet"):
            spec_env(
                fleet_fixtures.changed(lambda d: d["metadata"].update(name="x")),
                state_claim=CLAIM,
                policy=POLICY,
            )

    def test_the_model_volume_takes_exactly_one_source_read_only(self):
        volume = at("spec.engines.modelVolume")
        self.assertEqual(list(volume["properties"]), list(MODEL_VOLUME_SOURCES))
        [rule] = rules(volume)
        for source in MODEL_VOLUME_SOURCES:
            self.assertIn(f"has(self.{source})", rule)
        self.assertTrue(rule.endswith(".size() == 1"))
        for source in ("persistentVolumeClaim", "nfs", "csi"):
            read_only = volume["properties"][source]["properties"]["readOnly"]
            self.assertEqual(rules(read_only), ["self"])
            self.assertIs(read_only["default"], True)
        self.assertNotIn("readOnly", volume["properties"]["hostPath"]["properties"])

    def test_no_source_allows_unchecked_fields(self):
        for path, node in nodes(SCHEMA):
            self.assertNotIn("x-kubernetes-preserve-unknown-fields", node, path)

    def test_launch_refuses_every_variable_the_fleet_sets(self):
        env = spec_env(fleet_fixtures.fleet(), state_claim=CLAIM, policy=POLICY)
        launch = {item["name"] for item in fleet_fixtures.fleet()["spec"]["engines"]["launch"]}
        for name in set(env) - launch:
            with self.subTest(name):
                self.assertRegex(name, LAUNCH_REFUSED)

    def test_launch_refuses_credentials_and_runner_variables(self):
        for name in (
            *CREDENTIALS,
            "NARWHAL_ENGINE_API_KEY",
            "NARWHAL_SGLANG_API_KEY",
            "NARWHAL_SSH_PASSWORD",
            "NARWHAL_HOSTS",
            "NARWHAL_STAGE_TIMEOUT_SECONDS",
            "NARWHAL_TRIAL_RATE",
            "NARWHAL_DEPLOYMENT_REVISION",
            "NARWHAL_NODE_2_IP",
            "NARWHAL_NODE_3_RDMA_GID_INDEX",
            "NARWHAL_KUBERNETES_SERVICE_ACCOUNT",
            "NARWHAL_POD_UID",
        ):
            with self.subTest(name):
                self.assertRegex(name, LAUNCH_REFUSED)
                with self.assertRaisesRegex(ValueError, name):
                    spec_env(
                        fleet_fixtures.changed(
                            lambda d, n=name: d["spec"]["engines"]["launch"].append(
                                {"name": n, "value": "x"}
                            )
                        ),
                        state_claim=CLAIM,
                        policy=POLICY,
                    )

    def test_launch_takes_backend_inputs(self):
        for name in (
            "NARWHAL_ENGINE_BACKEND",
            "NARWHAL_ENGINE_CONNECTOR",
            "NARWHAL_ENGINE_ENV",
            "NARWHAL_TRANSFER_NET_DEVICES",
            "NARWHAL_NODE_2_TRANSFER_NET_DEVICES",
            "NARWHAL_MAX_SEQUENCES",
            "NARWHAL_TOKENIZER_READY",
        ):
            with self.subTest(name):
                self.assertNotRegex(name, LAUNCH_REFUSED)

    def test_cel_patterns_are_raw_strings_that_python_compiles(self):
        for path, node in nodes(SCHEMA):
            for rule in rules(node):
                for pattern in re.findall(r"matches\(r'([^']*)'\)", rule):
                    with self.subTest(path=path, pattern=pattern):
                        re.compile(pattern)
                self.assertNotIn("matches('", rule)

    def test_path_rules_refuse_dot_segments(self):
        [dots, _] = rules(at("spec.engines.modelVolume.hostPath.path"))
        pattern = re.search(r"r'([^']*)'", dots)[1]
        for path in ("/a/../b", "/a/./b", "/..", "../a", "a/.."):
            self.assertRegex(path, pattern)
        for path in ("/models", "/a/..b/c", "/a/b..", "model.gguf"):
            self.assertNotRegex(path, pattern)

    def test_reserved_resource_domains_are_refused(self):
        [rule] = rules(at("spec.engines.resources.gpu"))
        pattern = re.search(r"r'([^']*)'", rule)[1]
        for name in ("kubernetes.io/gpu", "nvidia.k8s.io/gpu", "a.kubernetes.io/x"):
            self.assertRegex(name, pattern)
        for name in ("gpu.example.com/gpu", "nvidia.com/gpu", "notkubernetes.io/gpu"):
            self.assertNotRegex(name, pattern)

    def test_each_refused_case_meets_the_check_its_field_holds(self):
        """Each case names its field and check, and the check exists there.

        Where Python can run it, it refuses the case's value and accepts the fixture's.
        """
        for case, refusal in fleet_fixtures.REFUSED.items():
            with self.subTest(case):
                node = at(schema_path(refusal.field))
                bad = value_at(fleet_fixtures.changed(refusal.change), refusal.field)
                if refusal.check == "rule":
                    [rule] = [
                        item["rule"]
                        for item in node.get("x-kubernetes-validations", [])
                        if item["message"] == refusal.message
                    ]
                    if match := re.fullmatch(r"!self\.matches\(r'([^']*)'\)", rule):
                        self.assertRegex(bad, match[1])
                elif refusal.check == "pattern":
                    self.assertFalse(go_match(node["pattern"], bad))
                else:
                    self.assertNotIn(bad, node["enum"])

    def test_the_host_path_rule_and_the_controller_share_one_expression(self):
        [_, system] = rules(at("spec.engines.modelVolume.hostPath.path"))
        self.assertEqual(system, f"!self.matches(r'{fleet_resource.HOST_PATH_REFUSED}')")
        node = at("spec.engines.modelVolume.hostPath")
        self.assertEqual(node["properties"]["type"]["enum"], ["Directory"])
        # Directory is the only type, so the API server fills it in.
        self.assertEqual(node["properties"]["type"]["default"], "Directory")
        self.assertEqual(node["required"], ["path"])

    def test_the_resource_rule_lets_the_controller_derive_the_gpu_beside_rdma(self):
        [rule] = at("spec.engines.resources")["x-kubernetes-validations"]
        # gpu has no default: access derives it, so the rule must not read an unset gpu.
        self.assertTrue(rule["rule"].startswith("!has(self.rdma) || !has(self.gpu) || "))
        self.assertNotIn("default", at("spec.engines.resources.gpu"))

    def test_host_paths_are_matched_by_segment(self):
        for path in (
            "/proc",
            "/proc/1/root",
            "/sys/fs",
            "/dev",
            "/run/containerd/containerd.sock",
            "/var/run/docker.sock",
            "/etc",
            "/etc/kubernetes/pki",
            "/var/lib/kubelet/pods",
            "/var/lib/containerd",
            "/var/lib/docker",
            "/var/lib/containers/storage",
            "/var/lib/rancher/k3s",
            "/var/lib/etcd/member",
            "/var/lib/k0s",
            "/var/lib/cni/networks",
            "/var/log",
            "/var/snap/microk8s",
            "/root",
            "/home/user/.ssh",
            "/opt/cni/bin",
            "/host",
            "/boot",
            "/var",
            "/var/lib",
            "/opt",
        ):
            self.assertRegex(path, fleet_resource.HOST_PATH_REFUSED)
        for path in (
            "/process",
            "/etcd/models",
            "/devices",
            "/var/lib/kubeletx",
            "/srv/models",
            "/homes",
            "/opt/models",
            "/hosted",
            "/var/lib/models",
        ):
            self.assertNotRegex(path, fleet_resource.HOST_PATH_REFUSED)

    def test_every_string_that_reaches_a_variable_refuses_control_characters(self):
        documents = [fleet_fixtures.full_fleet()] + [
            fleet_fixtures.changed(
                lambda d, v=volume: d["spec"]["engines"].update(modelVolume=copy.deepcopy(v))
            )
            for volume in fleet_fixtures.VOLUMES
        ]
        documents += [
            fleet_fixtures.changed(
                lambda d, f=fetch: d["spec"]["engines"]["model"].update(fetch=copy.deepcopy(f))
            )
            for fetch in fleet_fixtures.FETCHES
        ]
        witness = fleet_fixtures.full_fleet()
        witness["spec"]["ssh"]["lease"] = {"witnessHost": "node-2"}
        documents.append(witness)
        released = fleet_fixtures.full_fleet()
        released["spec"]["release"] = {"version": "1.2.3", "manifestSha256": "a" * 64}
        documents.append(released)
        tolerated = fleet_fixtures.full_fleet()
        tolerated["spec"]["engines"]["tolerations"] = [
            {"key": "example.com/dedicated", "operator": "Equal", "value": "inference"}
        ]
        documents.append(tolerated)
        checked = set()
        for document in documents:
            for path, value in strings(document["spec"], "spec"):
                node = at(schema_path(path))
                checked.add(re.sub(r"\[[0-9]+\]", "[]", path))
                with self.subTest(path):
                    if "enum" in node:
                        continue
                    self.assertIn("pattern", node)
                    self.assertTrue(go_match(node["pattern"], value))
                    for control in ("\x00", "\x01", "\n", "\x1b", "\x7f", "\x85"):
                        for spoiled in (
                            value + control,
                            control + value,
                            value[:1] + control + value[1:],
                        ):
                            self.assertFalse(go_match(node["pattern"], spoiled), repr(spoiled))
        unchecked = (
            {
                path
                for path, node in nodes(SCHEMA["properties"]["spec"], "spec")
                if node.get("type") == "string" and "enum" not in node
            }
            - checked
            # Map values: a driver's attributes, and node labels, which inputs() checks.
            - {"spec.engines.modelVolume.csi.volumeAttributes{}", "spec.engines.nodeSelector{}"}
        )
        self.assertEqual(unchecked, set())
        label = at(schema_path("spec.engines.nodeSelector"))["additionalProperties"]["pattern"]
        self.assertTrue(go_match(label, "gpu-pool.a"))
        for control in ("\x00", "\n", "\x7f", "\x85"):
            self.assertFalse(go_match(label, "gpu" + control))

    def test_a_control_character_never_reaches_a_variable(self):
        document = fleet_fixtures.changed(
            lambda d: d["spec"]["engines"]["launch"].append(
                {"name": "NARWHAL_ENGINE_ENV", "value": "{}\n"}
            )
        )
        with self.assertRaisesRegex(ValueError, "control character reaches NARWHAL_ENGINE_ENV"):
            spec_env(document, state_claim=CLAIM, policy=POLICY)


class Variables(unittest.TestCase):
    def test_a_fleet_gives_the_variables_the_target_reads_and_no_others(self):
        env = spec_env(fleet_fixtures.full_fleet(), state_claim=CLAIM, policy=POLICY)
        today = kubernetes_cluster.environment()
        # The fleet forces the model volume read-only.
        volume = json.loads(today["NARWHAL_KUBERNETES_MODEL_VOLUME"])
        volume["persistentVolumeClaim"]["readOnly"] = True
        today["NARWHAL_KUBERNETES_MODEL_VOLUME"] = json.dumps(volume, sort_keys=True)
        # The full fleet gives engine-2 its own ports.
        host = f"engine-2.engines.{kubernetes_cluster.NAMESPACE}.svc"
        today["NARWHAL_NODE_2_URL"] = f"http://{host}:8101"
        today["NARWHAL_NODE_2_ATTESTATION_URL"] = f"http://{host}:8201/v1/attestation"
        for name in sorted(set(today) & set(env)):
            with self.subTest(name):
                self.assertEqual(env[name], today[name])
        self.assertEqual(set(today) - set(env), set())
        self.assertEqual(
            {name: fleet_resource.variable_fact(name) for name in set(env) - set(today)},
            NEW_VARIABLES,
        )
        for n in (1, 2):
            self.assertEqual(
                env[f"NARWHAL_NODE_{n}_FABRIC_INTERFACE"], today["NARWHAL_FABRIC_INTERFACE"]
            )

    def test_a_control_token_in_the_engine_keys_secret_key_is_refused(self):
        def shared(document):
            spec = document["spec"]
            spec["engines"]["apiKeySecret"] = dict(spec["controlTokenSecret"])

        with self.assertRaisesRegex(ValueError, "keep the control token in its own Secret"):
            spec_env(fleet_fixtures.changed(shared), state_claim=CLAIM, policy=POLICY)

        def other_key(document):
            spec = document["spec"]
            spec["engines"]["apiKeySecret"] = {**spec["controlTokenSecret"], "key": "api-key"}

        spec_env(fleet_fixtures.changed(other_key), state_claim=CLAIM, policy=POLICY)

    def test_routers_that_fence_before_the_picker_stops_picking_are_refused(self):
        def margin(*args):
            def change(document):
                document["spec"].setdefault("routers", {})["args"] = list(args)

            return fleet_fixtures.changed(change)

        def env(document, picker):
            return spec_env(document, state_claim=CLAIM, policy=POLICY, picker_margin=picker)

        for args in (("--lease-safety-margin", "3"), ("--lease-safety-margin=1.5",)):
            with (
                self.subTest(args),
                self.assertRaisesRegex(
                    ValueError, r"--lease-safety-margin [0-9.]+ exceeds the endpoint picker's 1,"
                ),
            ):
                env(margin(*args), 1.0)
        # argparse takes the last value.
        env(margin("--lease-safety-margin", "3", "--lease-safety-margin=1"), 1.0)
        env(margin("--lease-safety-margin", "0.5"), 1.0)
        # Without the option the router fences on its default, 1 second.
        env(margin(), 1.0)
        with self.assertRaisesRegex(ValueError, "--lease-safety-margin 1 exceeds"):
            env(margin(), 0.5)
        # Without a picker nothing reads the margin.
        env(margin("--lease-safety-margin", "3"), None)
        settings = {**SETTINGS, "pickerLeaseSafetyMargin": 1}
        with self.assertRaisesRegex(ValueError, "exceeds the endpoint picker's"):
            kubernetes_target.settings_env(margin("--lease-safety-margin", "2"), settings)

    def test_each_variable_has_the_fact_the_design_gives_it(self):
        env = spec_env(fleet_fixtures.full_fleet(), state_claim=CLAIM, policy=POLICY)
        facts = {name: fleet_resource.variable_fact(name) for name in env}
        expected = {
            "NARWHAL_KUBERNETES_NAMESPACE": "cluster",
            "NARWHAL_ENGINE_IMAGE": "discovery",
            "NARWHAL_KUBERNETES_MODEL_VOLUME": "discovery",
            "NARWHAL_NODE_1_KUBERNETES_NODE": "discovery",
            "NARWHAL_NODE_1_URL": "discovery",
            "NARWHAL_TTFT_S": "slo",
            "NARWHAL_ROUTER_OVERHEAD_S": "slo",
            "NARWHAL_FIRST_TOKEN_MARGIN_S": "deadline_margin",
            "NARWHAL_PROFILE_DECODE_CONCURRENCY": "profiling",
            "NARWHAL_CALIBRATION_SAMPLES": "calibration",
            "NARWHAL_FABRIC_HEADROOM": "fabric_workload",
            "NARWHAL_FABRIC_TEST_PORT": "fabric_test",
            **NEW_VARIABLES,
        }
        for name, fact in expected.items():
            with self.subTest(name):
                self.assertEqual(facts[name], fact)
        with self.assertRaisesRegex(ValueError, "no variable of a fleet"):
            fleet_resource.variable_fact("PATH")

    def test_each_engine_takes_its_node_urls_and_rdma_port(self):
        document = fleet_fixtures.changed(
            lambda d: d["spec"]["engines"]["nodes"][1].update(
                rdma={"gidIndex": 3, "roceMode": "v2"}
            )
        )
        env = spec_env(document, state_claim=CLAIM, policy=POLICY)
        self.assertEqual(env["NARWHAL_NODE_2_KUBERNETES_NODE"], "gpu-b")
        self.assertEqual(
            env["NARWHAL_NODE_2_URL"],
            f"http://engine-2.engines.{kubernetes_cluster.NAMESPACE}.svc:8100",
        )
        self.assertEqual(
            env["NARWHAL_NODE_1_ATTESTATION_URL"],
            f"http://engine-1.engines.{kubernetes_cluster.NAMESPACE}.svc:8200/v1/attestation",
        )
        self.assertEqual(env["NARWHAL_NODE_2_RDMA_GID_INDEX"], "3")
        self.assertEqual(env["NARWHAL_NODE_2_RDMA_ROCE_MODE"], "v2")
        self.assertNotIn("NARWHAL_NODE_1_RDMA_GID_INDEX", env)

    def test_an_engine_with_its_own_ports_takes_them_as_an_ssh_host_override(self):
        def own(document):
            document["spec"]["engines"]["nodes"][1]["ports"] = {
                "engine": 8101,
                "sideChannel": 5601,
                "ucxTcpPortRange": "20100-20199",
            }

        env = spec_env(fleet_fixtures.changed(own), state_claim=CLAIM, policy=POLICY)
        host = f"engine-2.engines.{kubernetes_cluster.NAMESPACE}.svc"
        self.assertEqual(env["NARWHAL_NODE_2_URL"], f"http://{host}:8101")
        # A port the entry leaves out is the fleet's.
        self.assertEqual(
            env["NARWHAL_NODE_2_ATTESTATION_URL"], f"http://{host}:8200/v1/attestation"
        )
        self.assertEqual(env["NARWHAL_NODE_2_ENGINE_PORT"], "8101")
        self.assertEqual(env["NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT"], "5601")
        self.assertEqual(env["NARWHAL_NODE_2_UCX_TCP_PORT_RANGE"], "20100-20199")
        self.assertNotIn("NARWHAL_NODE_2_ATTEST_PORT", env)
        self.assertNotIn("NARWHAL_NODE_1_ENGINE_PORT", env)
        # The role environment resolves each port as on an SSH host: the engine's, else the
        # fleet's.
        for n, expected in ((1, "8100"), (2, "8101")):
            self.assertEqual(discovery.value(env, n, "ENGINE_PORT"), expected)
        for n, expected in ((1, "20000-20099"), (2, "20100-20199")):
            self.assertEqual(discovery.value(env, n, "UCX_TCP_PORT_RANGE"), expected)

    def test_the_rest_of_the_spec_becomes_its_variables(self):
        def change(d):
            spec = d["spec"]
            spec["engines"]["model"].update(file="gguf/model.gguf", fileSha256="a" * 64)
            spec["engines"]["apiKeySecret"] = {"name": "engine-key-v2", "key": "api-key"}
            spec["engines"]["resources"]["runtimeClassName"] = "nvidia"
            spec["profiling"]["decodeConcurrency"] = [1, 8]
            spec["timeouts"] = {"defaultSeconds": 600, "stages": {"profile": 7200}}

        env = spec_env(fleet_fixtures.changed(change), state_claim=CLAIM, policy=POLICY)
        self.assertEqual(env["NARWHAL_MODEL_PATH"], "/model/gguf/model.gguf")
        self.assertEqual(env["NARWHAL_MODEL_SHA256"], "a" * 64)
        self.assertEqual(env["NARWHAL_KUBERNETES_API_KEY_SECRET"], "engine-key-v2/api-key")
        self.assertEqual(env["NARWHAL_KUBERNETES_RUNTIME_CLASS"], "nvidia")
        self.assertEqual(env["NARWHAL_PROFILE_DECODE_CONCURRENCY"], "1,8")
        self.assertEqual(env["NARWHAL_STAGE_TIMEOUT_SECONDS"], "600")
        self.assertEqual(env["NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS"], "7200")
        self.assertEqual(env[fleet_resource.FLEET_UID_ENV], fleet_fixtures.UID)
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], fleet_fixtures.HAPROXY_IMAGE)
        self.assertEqual(
            json.loads(env[fleet_resource.ROUTERS_ENV]),
            {"size": "1Gi", "storageClassName": "local"},
        )
        self.assertEqual(
            json.loads(env[fleet_resource.HAPROXY_ENV]),
            {"clusterDomain": "cluster.local", "replicas": 1},
        )
        self.assertEqual(env["NARWHAL_ENGINE_BACKEND"], "vllm")

    def test_no_variable_comes_from_until_stopped_or_retained_runs(self):
        base = spec_env(fleet_fixtures.fleet(), state_claim=CLAIM, policy=POLICY)
        edited = spec_env(
            fleet_fixtures.changed(
                lambda d: d["spec"].update(until="profile", stopped=True, retainRuns=5)
            ),
            state_claim=CLAIM,
            policy=POLICY,
        )
        self.assertEqual(base, edited)

    def test_the_model_volume_is_read_only_whatever_the_spec_says(self):
        writable = fleet_fixtures.changed(
            lambda d: d["spec"]["engines"]["modelVolume"]["persistentVolumeClaim"].update(
                readOnly=False
            )
        )
        env = spec_env(writable, state_claim=CLAIM, policy=POLICY)
        self.assertEqual(
            json.loads(env["NARWHAL_KUBERNETES_MODEL_VOLUME"]),
            {"persistentVolumeClaim": {"claimName": "model", "readOnly": True}},
        )
        for volume in ({}, {"hostPath": {"path": "/m"}, "nfs": {"server": "s", "path": "/m"}}):
            with self.subTest(volume), self.assertRaisesRegex(ValueError, "exactly one"):
                spec_env(
                    fleet_fixtures.changed(
                        lambda d, v=volume: d["spec"]["engines"].update(modelVolume=v)
                    ),
                    state_claim=CLAIM,
                    policy=POLICY,
                )

    def test_a_missing_field_gives_no_variable_unless_it_has_a_default(self):
        env = spec_env(
            {
                "metadata": {"name": "fleet", "namespace": "n", "uid": fleet_fixtures.UID},
                "spec": {},
            },
            state_claim=CLAIM,
            policy=POLICY,
        )
        defaults = {
            # spec.slo defaults to an empty object, so its router overhead takes its default.
            "NARWHAL_ROUTER_OVERHEAD_S": "0.05",
            "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.1",
            "NARWHAL_PROFILE_PREFILL_LENS": "1024,1300,2300,4096,4300,8192,8300,12300",
            "NARWHAL_PROFILE_DECODE_INPUT_LENS": "512,4096,8192",
            "NARWHAL_PROFILE_WARMUP_REQUESTS": "2",
            "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,1024,4096",
            "NARWHAL_CALIBRATION_SAMPLES": "100",
            "NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S": "20",
            "NARWHAL_FABRIC_PROMPT_TOKENS": "1024",
            "NARWHAL_FABRIC_HANDOFFS_PER_S": "1",
            "NARWHAL_FABRIC_BURST": "1",
            "NARWHAL_FABRIC_TRANSFER_BUDGET_S": "1",
            "NARWHAL_FABRIC_HEADROOM": "1.25",
            "NARWHAL_FABRIC_TEST_PORT": "5201",
        }
        self.assertEqual(
            env,
            {
                "NARWHAL_KUBERNETES_NAMESPACE": "n",
                fleet_resource.FLEET_UID_ENV: fleet_fixtures.UID,
                "NARWHAL_KUBERNETES_STATE_CLAIM": CLAIM,
                **defaults,
            },
        )


# The controller's settings, as the narwhal chart writes controller.json.
SETTINGS = {
    "stateClaim": CLAIM,
    "engineServiceAccount": kubernetes_cluster.ENGINE_ACCOUNT,
    "image": kubernetes_cluster.NARWHAL_IMAGE,
    "hostImage": kubernetes_cluster.FABRIC_IMAGE,
    "haproxyImage": "registry.example/chart-haproxy@sha256:" + "d" * 64,
    "engineImages": {"vllm": "registry.example/chart-vllm@sha256:" + "e" * 64},
}


class ChartImageTests(unittest.TestCase):
    """The chart's images.host and images.haproxy stand in for a fleet that names neither."""

    def env(self, images: dict | None, settings: dict = SETTINGS) -> dict[str, str]:
        def change(document: dict) -> None:
            document["spec"].pop("images", None)
            if images is not None:
                document["spec"]["images"] = images

        return kubernetes_target.settings_env(fleet_fixtures.changed(change), settings)

    def test_a_fleet_without_images_runs_the_chart_s(self) -> None:
        env = self.env(None)
        self.assertEqual(env[fleet_resource.FABRIC_IMAGE_ENV], SETTINGS["hostImage"])
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], SETTINGS["haproxyImage"])

    def test_the_fleet_s_own_images_win(self) -> None:
        env = self.env(
            {"host": fleet_fixtures.FABRIC_IMAGE, "haproxy": fleet_fixtures.HAPROXY_IMAGE}
        )
        self.assertEqual(env[fleet_resource.FABRIC_IMAGE_ENV], fleet_fixtures.FABRIC_IMAGE)
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], fleet_fixtures.HAPROXY_IMAGE)

    def test_the_controller_refuses_chart_images_not_by_digest(self) -> None:
        from narwhal.deployment.kubernetes_controller import Settings

        values = {**SETTINGS, "admissionPolicy": "fleet-narwhal"}
        self.assertEqual(Settings.of(values).values["hostImage"], SETTINGS["hostImage"])
        self.assertEqual(Settings.of({**values, "hostImage": ""}).values["hostImage"], "")
        for name in ("hostImage", "haproxyImage"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, f"{name} must name"):
                Settings.of({**values, name: "haproxy:3.4-alpine"})

    def test_without_a_chart_host_image_the_fleet_is_refused(self) -> None:
        settings = {k: v for k, v in SETTINGS.items() if k not in ("hostImage", "haproxyImage")}
        env = self.env(None, settings)
        # HAProxy falls back to this build's own pin. The narwhal-host image has none.
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], release_manifest.HAPROXY_IMAGE)
        self.assertNotIn(fleet_resource.FABRIC_IMAGE_ENV, env)
        with self.assertRaises(InputError) as caught:
            kubernetes_target.inputs(env, policy=POLICY)
        self.assertIn(
            f"set {fleet_resource.FABRIC_IMAGE_ENV} to the narwhal-host image by registry digest",
            caught.exception.problems,
        )


class ControllerDefaultTests(unittest.TestCase):
    """What the controller gives a fleet that leaves out the image, Secrets, digest or nodes."""

    def env(self, change, settings: dict = SETTINGS) -> dict[str, str]:
        return kubernetes_target.settings_env(fleet_fixtures.changed(change), settings)

    def test_a_fleet_without_an_engine_image_runs_the_chart_s_for_its_backend(self) -> None:
        env = self.env(lambda d: d["spec"]["engines"].pop("image"))
        self.assertEqual(env["NARWHAL_ENGINE_IMAGE"], SETTINGS["engineImages"]["vllm"])
        kubernetes_target.inputs(env, policy=POLICY)
        # The fleet's own image wins.
        env = self.env(lambda d: None)
        self.assertEqual(env["NARWHAL_ENGINE_IMAGE"], fleet_fixtures.IMAGE)

    def test_a_backend_the_chart_names_no_image_for_is_refused(self) -> None:
        def change(document: dict) -> None:
            engines = document["spec"]["engines"]
            engines.pop("image")
            engines["launch"][0]["value"] = "sglang"

        env = self.env(change)
        self.assertNotIn("NARWHAL_ENGINE_IMAGE", env)
        with self.assertRaises(InputError) as caught:
            kubernetes_target.inputs(env, policy=POLICY)
        self.assertIn(
            "engine-1: set spec.engines.image to an image by registry digest; neither the "
            "release spec.release pins nor the narwhal chart names an engine image for the "
            "backend sglang",
            caught.exception.problems,
        )

    def test_the_controller_refuses_engine_images_not_by_digest(self) -> None:
        from narwhal.deployment.kubernetes_controller import Settings

        values = {**SETTINGS, "admissionPolicy": "fleet-narwhal"}
        for images in ({"vllm": "vllm/vllm-openai:latest"}, ["vllm"], {"vllm": 3}):
            with self.subTest(images), self.assertRaisesRegex(ValueError, "engineImages"):
                Settings.of({**values, "engineImages": images})

    def test_a_fleet_without_secrets_names_those_the_controller_generates(self) -> None:
        def change(document: dict) -> None:
            document["spec"].pop("controlTokenSecret")
            document["spec"]["engines"].pop("apiKeySecret", None)

        env = self.env(change)
        self.assertEqual(env[fleet_resource.CONTROL_TOKEN_SECRET_ENV], "narwhal-router-token/token")
        self.assertEqual(env[kubernetes_target.API_KEY_SECRET_ENV], "narwhal-engine-key/key")
        self.assertEqual(
            kubernetes_target.generated_secrets(env), list(fleet_resource.GENERATED_SECRETS)
        )
        kubernetes_target.inputs(env, policy=POLICY)
        # A fleet that names its own generates none of them.
        named = self.env(
            lambda d: d["spec"]["engines"].update(apiKeySecret={"name": "key", "key": "key"})
        )
        self.assertEqual(kubernetes_target.generated_secrets(named), [])

    def test_a_fleet_without_a_tree_leaves_it_to_discover(self) -> None:
        env = self.env(lambda d: d["spec"]["engines"]["model"].pop("treeSha256"))
        self.assertNotIn("NARWHAL_MODEL_TREE_SHA256", env)
        kubernetes_target.inputs(env, policy=POLICY)

    def test_a_fetch_needs_the_tree_it_checks(self) -> None:
        def change(document: dict) -> None:
            model = document["spec"]["engines"]["model"]
            model.pop("treeSha256")
            model["fetch"] = {"source": "hf://example/tiny", "revision": "a" * 40}

        rule = "!has(self.fetch) || has(self.treeSha256)"
        self.assertIn(rule, rules(at("spec.engines.model")))
        with self.assertRaises(InputError) as caught:
            kubernetes_target.inputs(self.env(change), policy=POLICY)
        self.assertTrue(any("one treeSha256" in p for p in caught.exception.problems))

    def test_node_count_and_selector_reach_the_controller(self) -> None:
        def change(document: dict) -> None:
            engines = document["spec"]["engines"]
            engines.pop("nodes")
            engines.update(nodeCount=2, nodeSelector={"pool": "gpu", "example.com/zone": "a"})

        env = self.env(change)
        self.assertEqual(env[fleet_resource.NODE_COUNT_ENV], "2")
        self.assertEqual(
            kubernetes_target.node_choice(env), (2, {"example.com/zone": "a", "pool": "gpu"})
        )
        # A new count or selector reruns access, which lists the nodes, and every stage after.
        for name in (fleet_resource.NODE_COUNT_ENV, fleet_resource.NODE_SELECTOR_ENV):
            self.assertEqual(kubernetes_target.fact_of(name), "cluster")
        self.assertEqual(kubernetes_target.node_choice(self.env(lambda d: None)), (None, {}))

    def test_nodes_and_a_node_choice_are_refused_together(self) -> None:
        rule = "!has(self.nodes) || !(has(self.nodeCount) || has(self.nodeSelector))"
        self.assertIn(rule, rules(at("spec.engines")))
        env = self.env(lambda d: d["spec"]["engines"].update(nodeCount=1))
        with self.assertRaises(InputError) as caught:
            kubernetes_target.inputs(env, policy=POLICY)
        self.assertIn(
            "spec.engines.nodes places every engine itself; leave out nodeCount and nodeSelector",
            caught.exception.problems,
        )

    def test_a_label_the_api_server_would_refuse_is_refused(self) -> None:
        for selector in ({"bad key!": "a"}, {"pool": "-a"}, {"a/b/c": "x"}):
            env = {fleet_resource.NODE_SELECTOR_ENV: json.dumps(selector)}
            with self.subTest(selector), self.assertRaisesRegex(ValueError, "nodeSelector"):
                kubernetes_target.node_choice(env)
        with self.assertRaisesRegex(ValueError, "nodeCount"):
            kubernetes_target.node_choice({fleet_resource.NODE_COUNT_ENV: "0"})

    def test_tolerations_reach_the_controller_and_rerun_access(self) -> None:
        tolerations = [
            {"key": "example.com/dedicated", "operator": "Equal", "value": "inference"},
            {"key": "maintenance", "operator": "Exists", "effect": "NoExecute"},
        ]
        env = self.env(lambda d: d["spec"]["engines"].update(tolerations=tolerations))
        self.assertEqual(kubernetes_target.tolerations(env), tolerations)
        self.assertEqual(kubernetes_target.fact_of(fleet_resource.TOLERATIONS_ENV), "cluster")
        self.assertEqual(kubernetes_target.tolerations(self.env(lambda d: None)), [])
        toleration = at("spec.engines.tolerations")["items"]
        self.assertIn(
            "has(self.key) || (has(self.operator) && self.operator == 'Exists')", rules(toleration)
        )
        self.assertIn(
            "!has(self.tolerationSeconds) || (has(self.effect) && self.effect == 'NoExecute')",
            rules(toleration),
        )
        self.assertEqual(fleet_resource.TARGET_ONLY["spec.engines.tolerations"], "Kubernetes")

    def test_ssh_hosts_refuse_tolerations(self) -> None:
        from narwhal.deployment import fleet_spec

        document = fleet_fixtures.changed(
            lambda d: d["spec"]["engines"].update(tolerations=[{"operator": "Exists"}])
        )
        problems = fleet_spec.check_document(document, target="ssh")
        self.assertTrue(any(p.startswith("spec.engines.tolerations chooses") for p in problems))

    def test_gpus_per_engine_reaches_the_controller_as_discovery_input(self) -> None:
        env = self.env(lambda d: d["spec"]["engines"].update(gpusPerEngine=2))
        self.assertEqual(env[fleet_resource.GPUS_PER_ENGINE_ENV], "2")
        self.assertEqual(kubernetes_target.fact_of(fleet_resource.GPUS_PER_ENGINE_ENV), "discovery")
        self.assertNotIn(fleet_resource.GPUS_PER_ENGINE_ENV, self.env(lambda d: None))
        # No launch entry sets it in place of the field.
        self.assertIsNotNone(re.fullmatch(LAUNCH_REFUSED, "NARWHAL_GPUS_PER_ENGINE"))

    def test_gpu_ids_that_disagree_with_gpus_per_engine_name_both_fields(self) -> None:
        engines = {
            "gpusPerEngine": 2,
            "launch": [
                {"name": "NARWHAL_NODE_1_GPU_IDS", "value": "0,1"},
                {"name": "NARWHAL_NODE_2_GPU_IDS", "value": "2,3,4"},
            ],
        }
        self.assertEqual(
            fleet_resource.gpu_ids_problems(engines),
            [
                "the spec.engines.launch entry NARWHAL_NODE_2_GPU_IDS names 3 GPUs and "
                "spec.engines.gpusPerEngine is 2: give the entry 2 GPU IDs, or leave it out"
            ],
        )
        self.assertEqual(fleet_resource.gpu_ids_problems({"launch": engines["launch"]}), [])
        with self.assertRaisesRegex(ValueError, "spec.engines.gpusPerEngine is 2"):
            self.env(lambda d: d["spec"]["engines"].update(engines))

    def test_ssh_hosts_take_gpus_per_engine_only_with_the_engines_named(self) -> None:
        from narwhal.deployment import fleet_spec

        named = fleet_fixtures.changed(lambda d: d["spec"]["engines"].update(gpusPerEngine=2))
        problems = fleet_spec.check_document(named, target="ssh")
        self.assertFalse(any("gpusPerEngine" in problem for problem in problems))

        def unnamed(document: dict) -> None:
            document["spec"]["engines"].pop("nodes")
            document["spec"]["engines"]["gpusPerEngine"] = 2

        problems = fleet_spec.check_document(fleet_fixtures.changed(unnamed), target="ssh")
        self.assertIn(
            "spec.engines.gpusPerEngine needs spec.engines.nodes on SSH hosts: name each "
            "engine's host there, as narwhal deploy init --gpus-per-engine writes it",
            problems,
        )

    def test_ssh_hosts_still_need_the_image_and_the_tree(self) -> None:
        from narwhal.deployment import fleet_spec

        document = fleet_fixtures.changed(
            lambda d: (
                d["spec"]["engines"].pop("image"),
                d["spec"]["engines"]["model"].pop("treeSha256"),
                d["spec"]["engines"].update(nodeCount=2),
            )
        )
        problems = fleet_spec.check_document(document, target="ssh")
        for wanted in ("set spec.engines.image", "set spec.engines.model.treeSha256"):
            self.assertIn(wanted, problems)
        self.assertTrue(any(p.startswith("spec.engines.nodeCount chooses") for p in problems))
        for field in fleet_resource.SSH_REQUIRED_FIELDS:
            self.assertNotIn(field, fleet_resource.KUBERNETES_REQUIRED_FIELDS)


# Optional fields a rule of the schema sets only together.
TOGETHER = {
    "spec.engines.model.file": ("spec.engines.model.fileSha256",),
    "spec.engines.model.fileSha256": ("spec.engines.model.file",),
}
# A rule takes exactly one of this object's fields, so none of them is optional alone.
ONE_OF = ("spec.engines.modelVolume",)


def optional_fields(node, path, document):
    """Each field `document` sets that the schema does not require, with its schema node."""
    if isinstance(document, list) and isinstance(node.get("items"), dict):
        for index, item in enumerate(document):
            yield from optional_fields(node["items"], f"{path}[{index}]", item)
        return
    if not isinstance(document, dict) or "properties" not in node:
        return
    required = set(node.get("required", ()))
    for name, child in node["properties"].items():
        if name not in document:
            continue
        here = f"{path}.{name}"
        # A field a CEL rule of the spec requires on Kubernetes, or that holds one.
        ruled = any(
            field == here or field.startswith(here + ".")
            for field in fleet_resource.KUBERNETES_REQUIRED_FIELDS
        ) or (re.fullmatch(r"spec\.engines\.nodes\[[0-9]+\]\.fabricInterface", here) is not None)
        if name not in required and path not in ONE_OF and not ruled:
            yield here, child
        yield from optional_fields(child, here, document[name])


def without(document, field):
    """Return `document` without `field`, or with the schema's default in its place.

    The API server stores a fleet that leaves the field out the same way.
    """
    found = copy.deepcopy(document)
    for each in (field, *TOGETHER.get(field, ())):
        *parents, last = re.findall(r"[^.\[\]]+|\[[0-9]+\]", each)
        holder = value_at(found, "".join(p if p.startswith("[") else f".{p}" for p in parents)[1:])
        node = at(schema_path(each))
        default = node.get("default")
        if default is None:
            del holder[last]
        else:
            # The API server fills in the defaults of an object a default creates.
            holder[last] = fleet_resource.with_defaults(default, node)
    return found


def refusals(document):
    """Return what the controller refuses in a fleet: `spec_env`'s and `inputs()`'s problems."""
    try:
        env = kubernetes_target.settings_env(document, SETTINGS)
        kubernetes_target.inputs(env, policy=POLICY)
    except InputError as error:
        return list(error.problems)
    except ValueError as error:
        return [str(error)]
    return []


# The SLO fields the schema leaves optional before the deployment inputs accept them.
# One SLO target without the other is refused, by the CRD's rule and by the inputs alike.
ONE_SLO_TARGET = ["set both NARWHAL_TTFT_S and NARWHAL_TPOT_S, or neither"]


class SchemaAgreesWithController(unittest.TestCase):
    """The API server and the controller refuse the same fleets.

    Every field the CRD leaves optional, and every default it fills in, passes the controller's
    input checks.
    """

    def test_the_full_fleet_passes_the_controller(self):
        self.assertEqual(refusals(fleet_fixtures.full_fleet()), [])

    def test_every_optional_field_may_be_left_out(self):
        document = fleet_fixtures.full_fleet()
        walked = dict(optional_fields(SCHEMA["properties"]["spec"], "spec", document["spec"]))
        # The walk reaches each level of the spec, the engines' entries included.
        for field in (
            "spec.engines.apiKeySecret",
            "spec.engines.nodes[1].rdma.gidIndex",
            "spec.engines.nodes[1].ports.engine",
            "spec.profiling.decodeConcurrency",
            "spec.timeouts.stages.profile",
            "spec.haproxy.replicas",
        ):
            self.assertIn(field, walked)
        for field in walked:
            with self.subTest(field):
                if field == "spec.routers.size":
                    # A router claim needs its size. Routers on emptyDir volumes do not.
                    claimed = refusals(without(document, field))
                    self.assertEqual(
                        claimed,
                        [f"{fleet_resource.ROUTERS_ENV}: {fleet_resource.ROUTER_CLAIM_SIZE}"],
                    )
                    unclaimed = without(document, "spec.routers.storageClassName")
                    self.assertEqual(refusals(without(unclaimed, field)), [])
                    continue
                if field in ("spec.slo.ttftS", "spec.slo.tpotS"):
                    self.assertEqual(refusals(without(document, field)), ONE_SLO_TARGET)
                    continue
                self.assertEqual(refusals(without(document, field)), [])

    def test_a_field_the_controller_needs_is_required_or_defaulted(self):
        # The CRD leaves each optional. The schema defaults the first two. The controller defaults
        # the ports, by engine.
        for field in ("spec.profiling.warmupRequests", "spec.calibration.samples"):
            with self.subTest(field):
                self.assertIn("default", at(schema_path(field)))
        for field in ("spec.engines.ports.sideChannel", "spec.engines.ports.ucxTcpPortRange"):
            with self.subTest(field):
                self.assertEqual(refusals(without(fleet_fixtures.fleet(), field)), [])
        env = fleet_resource.spec_env(
            without(fleet_fixtures.fleet(), "spec.engines.ports.sideChannel"),
            state_claim="state",
            policy=POLICY,
        )
        self.assertEqual(
            (
                env["NARWHAL_NODE_1_KV_SIDE_CHANNEL_PORT"],
                env["NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT"],
            ),
            ("5601", "5602"),
        )

    def test_the_walk_finds_a_field_the_schema_leaves_optional(self):
        schema = copy.deepcopy(SCHEMA["properties"]["spec"])
        schema["properties"]["engines"]["properties"]["model"]["required"].remove("name")
        document = fleet_fixtures.fleet()
        walked = dict(optional_fields(schema, "spec", document["spec"]))
        self.assertIn("spec.engines.model.name", walked)
        self.assertNotEqual(refusals(without(document, "spec.engines.model.name")), [])


def volume(source):
    """`fleet()` with `source` as its model volume."""
    return fleet_fixtures.changed(lambda d: d["spec"]["engines"].update(modelVolume=source))


def policy(*sources, **lists):
    return fleet_resource.VolumePolicy(sources, **lists)


HOST = {"hostPath": {"path": "/srv/models", "type": "Directory"}}
NFS = {"nfs": {"server": "nfs.example.com", "path": "/exports/models", "readOnly": True}}
CSI = {"csi": {"driver": "csi.example.com", "readOnly": True}}
NFS_POLICY = fleet_resource.VolumePolicy(
    ("nfs",), nfs_servers=("nfs.example.com",), nfs_path_prefixes=("/exports/models",)
)
# /proc/self/mountinfo in a controller pod whose state claim is an NFS export, as an NFS
# subdir provisioner makes it, with an unrelated mount after it.
MOUNTINFO = (
    "1180 1100 0:53 / / rw,relatime master:1 - overlay overlay rw,lowerdir=/x\n"
    "1201 1180 0:60 / /narwhal-state rw,relatime shared:9 - nfs4 "
    "nfs.example.com:/exports/example-narwhal-state-pvc-0 "
    "rw,vers=4.2,addr=192.0.2.10,clientaddr=192.0.2.20\n"
    "1202 1180 0:61 / /etc/narwhal ro,relatime - tmpfs tmpfs rw\n"
)


class ModelVolumes(unittest.TestCase):
    """A fleet mounts only the model volumes the cluster admin allows.

    A claim is allowed by default. A hostPath, NFS export or CSI volume needs the admin to list it
    and what it may name.
    """

    def check(self, source, allowed):
        fleet_resource.check_model_volume(volume(source), allowed)

    def refused(self, source, allowed, message):
        with self.assertRaisesRegex(ValueError, message):
            self.check(source, allowed)

    def test_by_default_only_a_claim_is_allowed(self):
        self.check(fleet_fixtures.fleet()["spec"]["engines"]["modelVolume"], POLICY)
        everything = policy(
            "persistentVolumeClaim",
            host_path_prefixes=("/srv",),
            nfs_servers=("nfs.example.com",),
            csi_drivers=("csi.example.com",),
        )
        for source, kind in ((HOST, "hostPath"), (NFS, "nfs"), (CSI, "csi")):
            with self.subTest(kind):
                self.refused(source, POLICY, f"{kind}: the cluster admin allows only")
                self.refused(source, everything, "allows only persistentVolumeClaim")
        self.refused(
            fleet_fixtures.fleet()["spec"]["engines"]["modelVolume"],
            policy("nfs", nfs_servers=("nfs.example.com",)),
            "persistentVolumeClaim: the cluster admin allows only nfs",
        )

    def test_a_listed_source_needs_its_own_list(self):
        self.refused(HOST, policy("hostPath"), "hostPath is off")
        self.refused(NFS, policy("nfs"), "nfs.example.com is not in modelNfsServers")
        self.refused(CSI, policy("csi"), "csi.example.com is not in modelCsiDrivers")
        self.check(HOST, policy("hostPath", host_path_prefixes=("/srv",)))
        self.refused(NFS, policy("nfs", nfs_servers=("nfs.example.com",)), "nfs is off")
        self.check(NFS, NFS_POLICY)
        self.check(CSI, policy("csi", csi_drivers=("csi.example.com",)))

    def test_an_unlisted_nfs_server_or_csi_driver_is_refused(self):
        loopback = {"nfs": {"server": "127.0.0.1", "path": "/etc", "readOnly": True}}
        self.refused(
            loopback, policy("nfs", nfs_servers=("nfs.example.com",)), "127.0.0.1 is not in"
        )
        other = {"csi": {"driver": "hostpath.csi.k8s.io", "readOnly": True}}
        self.refused(
            other, policy("csi", csi_drivers=("csi.example.com",)), "hostpath.csi.k8s.io is not"
        )

    def test_a_volume_needs_exactly_one_source(self):
        for source in ({}, {**HOST, **NFS}):
            with self.subTest(source):
                self.refused(source, POLICY, "exactly one")

    def test_a_policy_names_only_real_sources_and_normalised_prefixes(self):
        with self.assertRaisesRegex(ValueError, "emptyDir is no model volume source"):
            policy("emptyDir")
        with self.assertRaisesRegex(ValueError, "modelHostPathPrefixes: '/srv/'"):
            policy("hostPath", host_path_prefixes=("/srv/",))

    def test_spec_env_applies_the_policy(self):
        with self.assertRaisesRegex(ValueError, "allows only"):
            spec_env(volume(HOST), state_claim=CLAIM, policy=POLICY)
        env = spec_env(
            volume({"hostPath": {"path": "/srv/models"}}),
            state_claim=CLAIM,
            policy=policy("hostPath", host_path_prefixes=("/srv",)),
        )
        self.assertEqual(
            json.loads(env["NARWHAL_KUBERNETES_MODEL_VOLUME"]),
            {"hostPath": {"path": "/srv/models", "type": "Directory"}},
        )

    def test_the_chart_allows_a_claim_only_by_default(self):
        chart = kubernetes_cluster.CHART
        values = yaml.safe_load((chart / "values.yaml").read_text())
        self.assertEqual(fleet_resource.VolumePolicy.from_values(values), POLICY)
        self.assertEqual(fleet_resource.VolumePolicy.from_values({}), fleet_resource.VolumePolicy())
        schema = json.loads((chart / "values.schema.json").read_text())["properties"]
        self.assertEqual(schema["modelVolumeSources"]["items"]["enum"], list(MODEL_VOLUME_SOURCES))
        self.assertEqual(
            schema["modelHostPathPrefixes"]["items"]["pattern"], fleet_resource._NORMALISED
        )
        self.assertEqual(
            schema["modelNfsServers"]["items"]["pattern"],
            at("spec.engines.modelVolume.nfs.server")["pattern"],
        )
        self.assertEqual(
            schema["modelNfsPathPrefixes"]["items"]["pattern"], fleet_resource._NORMALISED
        )
        self.assertEqual(
            schema["modelCsiDrivers"]["items"]["pattern"],
            at("spec.engines.modelVolume.csi.driver")["pattern"],
        )


class NfsPaths(unittest.TestCase):
    """An NFS model export lies in one of the admin's directories.

    It never reaches the export behind the state volume, whose salts and HMACs the engine image must
    not read.
    """

    def nfs(self, path, allowed=NFS_POLICY, server="nfs.example.com"):
        fleet_resource.check_model_volume(
            volume({"nfs": {"server": server, "path": path, "readOnly": True}}), allowed
        )

    def test_a_path_lies_in_a_listed_directory_by_whole_segments(self):
        self.nfs("/exports/models")
        self.nfs("/exports/models/llama")
        for path, message in (
            ("/exports/models2", "lies outside modelNfsPathPrefixes"),
            ("/exports", "lies outside modelNfsPathPrefixes"),
            ("/exports/models/../state", "not a normalised absolute path"),
            ("/exports//models", "not a normalised absolute path"),
        ):
            with self.subTest(path), self.assertRaisesRegex(ValueError, message):
                self.nfs(path)
        with self.assertRaisesRegex(ValueError, "modelNfsPathPrefixes: '/exports/'"):
            policy("nfs", nfs_path_prefixes=("/exports/",))

    def test_the_controller_reads_the_state_volumes_export_from_its_mount(self):
        exports = fleet_resource.state_exports(MOUNTINFO, "/narwhal-state")
        self.assertEqual(
            exports,
            (
                ("192.0.2.10", "/exports/example-narwhal-state-pvc-0"),
                ("nfs.example.com", "/exports/example-narwhal-state-pvc-0"),
            ),
        )
        # A bind mount of a directory inside the export names that directory too.
        bound = MOUNTINFO.replace(" / /narwhal-state ", " /sub\\040dir /narwhal-state ")
        self.assertIn(
            ("nfs.example.com", "/exports/example-narwhal-state-pvc-0/sub dir"),
            fleet_resource.state_exports(bound, "/narwhal-state"),
        )
        # A claim on local storage names no export.
        local = MOUNTINFO.replace("nfs4 nfs.example.com:", "ext4 /dev/sda1:")
        self.assertEqual(fleet_resource.state_exports(local, "/narwhal-state"), ())
        self.assertEqual(fleet_resource.state_exports(MOUNTINFO, "/elsewhere"), ())
        values = {
            "modelVolumeSources": ["nfs"],
            "modelNfsServers": ["nfs.example.com"],
            fleet_resource.STATE_EXPORTS: [list(e) for e in exports],
        }
        self.assertEqual(fleet_resource.VolumePolicy.from_values(values).state_exports, exports)

    def test_no_model_volume_reaches_the_state_volumes_export(self):
        exports = fleet_resource.state_exports(MOUNTINFO, "/narwhal-state")
        wide = fleet_resource.VolumePolicy(
            ("nfs", "csi"),
            nfs_servers=("nfs.example.com", "192.0.2.10"),
            nfs_path_prefixes=("/exports",),
            csi_drivers=("nfs.csi.k8s.io",),
            state_exports=exports,
        )
        self.nfs("/exports/models", wide)
        state = "/exports/example-narwhal-state-pvc-0"
        # The export itself, a directory in it, one that holds it, by name or by address.
        for server, path in (
            ("nfs.example.com", state),
            ("nfs.example.com", state + "/runs"),
            ("nfs.example.com", "/exports"),
            ("192.0.2.10", state),
        ):
            with (
                self.subTest(server=server, path=path),
                self.assertRaisesRegex(ValueError, "the export behind the state volume"),
            ):
                self.nfs(path, wide, server)

        # An NFS CSI driver names the same export by its server and share attributes.
        def csi(attributes):
            source = {"driver": "nfs.csi.k8s.io", "readOnly": True, "volumeAttributes": attributes}
            fleet_resource.check_model_volume(volume({"csi": source}), wide)

        csi({"server": "nfs.example.com", "share": "/exports", "subDir": "models"})
        for attributes in (
            {"server": "nfs.example.com", "share": "/exports"},
            {"server": "NFS.example.com", "share": "/", "subDir": "exports"},
            {
                "server": "nfs.example.com",
                "share": "/exports",
                "subDir": "example-narwhal-state-pvc-0",
            },
        ):
            with self.subTest(attributes), self.assertRaisesRegex(ValueError, "state volume"):
                csi(attributes)
        with self.assertRaisesRegex(ValueError, "no . or .. segment"):
            csi({"server": "nfs.example.com", "share": "/exports/models", "subDir": ".."})


class HostPaths(unittest.TestCase):
    """hostPath stays off until the cluster admin lists prefixes.

    It never reaches a node's system, kubelet or runtime directories.
    """

    def host(self, path, prefixes):
        fleet_resource.check_model_volume(
            volume({"hostPath": {"path": path, "type": "Directory"}}),
            policy("hostPath", host_path_prefixes=prefixes),
        )

    def test_without_prefixes_host_path_is_off(self):
        with self.assertRaisesRegex(ValueError, "hostPath is off"):
            self.host("/srv/models", ())

    def test_a_path_must_lie_at_or_below_a_prefix_by_segment(self):
        prefixes = ("/srv/models", "/data")
        for path in ("/srv/models", "/srv/models/llama", "/data/x/y"):
            self.host(path, prefixes)
        for path in ("/srv/models2", "/srv", "/opt/models", "/database"):
            with self.subTest(path), self.assertRaisesRegex(ValueError, "outside"):
                self.host(path, prefixes)

    def test_a_prefix_never_admits_a_system_directory(self):
        for path in (
            "/var/lib/kubelet/pods",
            "/var/run/docker.sock",
            "/etc/kubernetes",
            "/var/lib/etcd",
            "/var/log/pods",
            "/root/.kube",
            "/home/admin",
            "/opt/cni/bin",
            "/host/etc",
        ):
            with self.subTest(path), self.assertRaisesRegex(ValueError, "container runtime"):
                self.host(path, ("/var", "/etc", "/root", "/home", "/opt", "/host"))

    def test_a_path_must_be_normalised(self):
        for path in (
            "//models",
            "/models/",
            "/models/../etc",
            "/models/./a",
            "/",
            "models",
            "/m\n",
        ):
            with self.subTest(path), self.assertRaisesRegex(ValueError, "normalised"):
                self.host(path, ("/models",))


class Definition(unittest.TestCase):
    def test_the_crd_serves_and_stores_one_namespaced_version_with_status(self):
        crd = fleet_resource.crd()
        spec = crd["spec"]
        self.assertEqual(crd["metadata"]["name"], fleet_resource.CRD_NAME)
        self.assertEqual(spec["group"], GROUP)
        self.assertEqual(spec["scope"], "Namespaced")
        [version] = spec["versions"]
        self.assertEqual(
            (version["name"], version["served"], version["storage"]), ("v1alpha1", True, True)
        )
        self.assertEqual(version["subresources"], {"status": {}})
        self.assertEqual(
            [column["name"] for column in version["additionalPrinterColumns"]],
            ["Serving", "Ready", "Stage", "Engines", "Age"],
        )

    def test_the_crd_carries_its_schema_digest(self):
        annotations = fleet_resource.crd()["metadata"]["annotations"]
        self.assertEqual(set(annotations), {f"{GROUP}/schema-sha256"})
        self.assertEqual(
            annotations[f"{GROUP}/schema-sha256"],
            hashlib.sha256(
                json.dumps(
                    fleet_resource.crd_spec(), sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest(),
        )

    def test_the_digest_follows_the_schema(self):
        before = fleet_resource.schema_digest()
        original = SCHEMA["properties"]["spec"]["properties"]["retainRuns"]["maximum"]
        try:
            SCHEMA["properties"]["spec"]["properties"]["retainRuns"]["maximum"] = original + 1
            self.assertNotEqual(fleet_resource.schema_digest(), before)
        finally:
            SCHEMA["properties"]["spec"]["properties"]["retainRuns"]["maximum"] = original
        self.assertEqual(fleet_resource.schema_digest(), before)


class StoredDefinition(unittest.TestCase):
    """The controller checks the CRD the API server holds from its spec, not its annotation."""

    def stored(self):
        document = copy.deepcopy(fleet_resource.crd())
        # What the API server adds to a CRD it stores.
        document["metadata"].update(uid=fleet_fixtures.UID, resourceVersion="1", generation=1)
        document["spec"]["conversion"] = {"strategy": "None"}
        document["status"] = {"storedVersions": ["v1alpha1"], "conditions": []}
        return document

    def test_a_stored_crd_with_server_defaults_is_current(self):
        self.assertTrue(fleet_resource.crd_current(self.stored()))
        self.assertEqual(
            fleet_resource.stored_digest(self.stored()), fleet_resource.schema_digest()
        )

    def test_a_changed_schema_is_found_whatever_the_annotation_says(self):
        document = self.stored()
        engines = document["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"][
            "spec"
        ]["properties"]["engines"]
        del engines["properties"]["modelVolume"]["x-kubernetes-validations"]
        self.assertEqual(
            document["metadata"]["annotations"][fleet_resource.SCHEMA_SHA256],
            fleet_resource.schema_digest(),
        )
        self.assertFalse(fleet_resource.crd_current(document))

    def test_a_wrong_annotation_alone_does_not_stall_the_fleet(self):
        document = self.stored()
        document["metadata"]["annotations"][fleet_resource.SCHEMA_SHA256] = "0" * 64
        self.assertTrue(fleet_resource.crd_current(document))

    def test_another_crd_is_not_the_fleet_crd(self):
        document = self.stored()
        document["metadata"]["name"] = "other.example.com"
        self.assertFalse(fleet_resource.crd_current(document))


class Generated(unittest.TestCase):
    def test_the_charts_generated_files_are_current(self):
        self.assertEqual(
            crd_schema.stale(),
            [],
            "run tools/maintenance/crd_schema.py after changing fleet_resource.py or the dashboard",
        )

    def test_the_crd_file_is_plain_yaml_of_the_crd(self):
        text = crd_schema.crd_template()
        self.assertNotIn("{{", text)
        self.assertTrue(text.startswith("# Generated from "))
        self.assertEqual(yaml.safe_load(text), fleet_resource.crd())

    def test_the_chart_holds_the_dashboard_make_observe_renders(self):
        path = crd_schema.CHART / "files" / "observability" / "grafana-narwhal.json"
        self.assertEqual(path.read_text(), chart_dashboard())

    def test_the_yaml_form_round_trips(self):
        document = {
            "on": True,
            "a": [{"b": ["x", 1, False]}, [], {}],
            "quoted": 'it\'s "x" \\ é\n',
            "a/b": {"c": []},
        }
        self.assertEqual(yaml.safe_load("\n".join(crd_schema.yaml_lines(document))), document)

    def test_the_group_template_gives_the_group(self):
        self.assertIn(
            f'{{{{- define "narwhal.group" -}}}}{GROUP}{{{{- end -}}}}', crd_schema.group_template()
        )


if __name__ == "__main__":
    unittest.main()
