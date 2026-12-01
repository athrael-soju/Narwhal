"""Tests of the objects the fleet controller derives.

They cover the pod specs the chart rendered, owner references, labels from the allow-list only,
deterministic Job names and pruning. `golden/kubernetes_objects.json` holds `helm template` output
of the chart's engine, gate and HAProxy templates, with the values it was rendered from, and the
tests compare the builders' objects with it. `golden/kubernetes_routers.json` holds the same of the
chart's router templates.
"""

import base64
import copy
import dataclasses
import gzip
import hashlib
import json
import os
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from narwhal.deployment import fleet_resource
from narwhal.deployment import kubernetes_objects as objects
from narwhal.deployment.kubernetes_objects import (
    ApiKey,
    Deletion,
    Fleet,
    GateJob,
    Owner,
    Routers,
)
from narwhal.deployment.kubernetes_target import ROUTER_HOME, ROUTERS
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import source_tree
from tests.deployment import chart_fixtures
from tests.deployment.pod_fixtures import POD_IP, SECRET_VALUE, expand
from tests.deployment.test_helm_chart import Comparison

ROOT = Path(__file__).resolve().parents[2]
GROUP = objects.GROUP
GOLDEN = json.loads((Path(__file__).parent / "golden" / "kubernetes_objects.json").read_text())
INPUTS = GOLDEN["inputs"]
ROUTER_GOLDEN = json.loads(
    (Path(__file__).parent / "golden" / "kubernetes_routers.json").read_text()
)
OWNER = Owner("fleet", "0b6f4c1e-5d1a-4c55-9f7e-3a1f0f5e9a11", chart_fixtures.NAMESPACE)
OTHER = Owner("fleet", "6a3c2b9d-1e8f-4f70-8b2a-5c4d3e2f1a00", chart_fixtures.NAMESPACE)
CHART_PLACEMENT = "narwhal.io/placement"
# The routers' control token, which the routers and the gates that call them read.
CONTROL = ApiKey(ROUTER_TOKEN_ENV, "router-token", "token")


# The chart's state claim, which the controller and its gate Jobs mount and no engine pod does.
STATE_CLAIM = "narwhal-state"


def fleet(owner: Owner = OWNER, **overrides: Any) -> Fleet:
    """Return the fleet the golden values describe."""
    engines = INPUTS["engines"]
    key = INPUTS["credentials"]["engineApiKey"]
    settings: dict[str, Any] = {
        "owner": owner,
        "narwhal_image": INPUTS["images"]["narwhal"],
        "haproxy_image": INPUTS["images"]["haproxy"],
        "fabric_image": INPUTS["images"]["host"],
        "state_claim": STATE_CLAIM,
        "api_key": ApiKey(key["env"], key["secretName"], key["key"]),
        "control_token": CONTROL,
        "engine_account": engines["podTemplate"]["serviceAccountName"],
        "rdma_resource": engines["rdmaResource"],
        "model_volume": engines["modelVolume"],
        "cluster_domain": INPUTS["haproxy"]["clusterDomain"],
        "haproxy_replicas": INPUTS["haproxy"]["replicas"],
    }
    settings.update(overrides)
    return Fleet(**settings)


def gate(entry: dict, **overrides: Any) -> GateJob:
    """Return the gate a chart `gates` entry describes."""
    settings: dict[str, Any] = {
        "name": entry["name"],
        "kind": entry["kind"],
        "command": entry["command"],
        "deadline_seconds": entry["deadlineSeconds"],
        "keep": entry["keep"],
        "node": entry.get("node"),
        "env": entry.get("env", {}),
        "resources": entry.get("resources", {}),
        "image": entry.get("image"),
        "runtime_class": entry.get("runtimeClassName"),
        "host_network": entry.get("hostNetwork", False),
        "inputs": entry.get("inputs"),
        "model_volume": entry.get("modelVolume"),
        "service_account": entry.get("serviceAccount", False),
    }
    settings.update(overrides)
    return GateJob(**settings)


def gate_of(kind: str) -> GateJob:
    """Return a gate of `kind` with the settings that kind needs."""
    return GateJob(
        name=f"{kind}-job",
        kind=kind,
        command=["true"],
        deadline_seconds=60,
        keep=f"deploy/run/jobs/{kind}",
        node="node-a" if kind in objects.NODE_KINDS else None,
        host_network=kind in objects.HOST_NETWORK_KINDS,
        service_account=kind == objects.ACCOUNT_KIND,
    )


def entry(name: str) -> dict:
    [found] = [item for item in INPUTS["gates"] if item["name"] == name]
    return copy.deepcopy(found)


def everything(target: Fleet | None = None) -> list[dict]:
    """Every object the builders make for the golden fleet."""
    target = target or fleet()
    documents = objects.engines(target, INPUTS["engines"])
    documents += [objects.job(target, gate(item)) for item in INPUTS["gates"]]
    documents += [
        objects.inputs(target, gate(item), {"inputs.json": b"{}"})
        for item in INPUTS["gates"]
        if item.get("inputs")
    ]
    return documents + objects.haproxy(target) + objects.routers(target, router_settings())


# The files fleet-limits leaves beside the routers' fleet file.
ROUTER_FILES = {
    "fleet.json": b'{"model": "m", "profiles": {"path": "profiles.json"}}\n',
    "profiles.json": b'{"profiles": []}\n',
}


def router_settings(**overrides: Any) -> Routers:
    """Return the router settings the router golden's values describe."""
    values = ROUTER_GOLDEN["inputs"]["routers"]
    settings: dict[str, Any] = {
        "fleet_file": values["fleet"],
        "files": ROUTER_FILES,
        "storage_class": values["storageClassName"],
        "size": values["size"],
        "args": tuple(values["args"]),
    }
    settings.update(overrides)
    return Routers(**settings)


def router_fleet(**overrides: Any) -> Fleet:
    """Return the fleet the router golden's values describe."""
    inputs = ROUTER_GOLDEN["inputs"]
    key = inputs["credentials"]["engineApiKey"]
    token = inputs["credentials"]["routerControlToken"]
    settings: dict[str, Any] = {
        "narwhal_image": inputs["images"]["narwhal"],
        "state_claim": inputs["stateClaim"],
        "api_key": ApiKey(key["env"], key["secretName"], key["key"]),
        "control_token": ApiKey(token["env"], token["secretName"], token["key"]),
        "cluster_domain": inputs["haproxy"]["clusterDomain"],
    }
    settings.update(overrides)
    return fleet(**settings)


def unpacked(documents: list[dict]) -> dict[str, bytes]:
    """Return the files the routers' ConfigMaps among `documents` hold, joined and decompressed."""
    parts: dict[str, dict[int, bytes]] = {}
    for document in documents:
        if document["kind"] != "ConfigMap" or "binaryData" not in document:
            continue
        for key, value in document["binaryData"].items():
            name, _, index = key.rpartition(".gz.")
            parts.setdefault(name, {})[int(index)] = base64.b64decode(value)
    return {
        name: gzip.decompress(b"".join(found[i] for i in range(len(found))))
        for name, found in parts.items()
    }


def sixteen_engine_files(engines: int) -> dict[str, bytes]:
    """Return a fleet file, profiles and first-token calibration for `engines` engines.

    The calibration is as `narwhal-check --calibrate-first-token` writes it: 100 attempts of each
    directed pair at each of three input lengths, with measured timings that do not repeat.
    """
    generator = random.Random(engines)
    iids = [f"n{n}" for n in range(1, engines + 1)]
    lengths = [256, 4096, 8190]
    attempts, groups = [], []
    for producer in iids:
        for consumer in iids:
            if producer == consumer:
                continue
            for target in lengths:
                attempts.extend(
                    {
                        "producer": producer,
                        "consumer": consumer,
                        "target_input_tokens": target,
                        "requested_output_tokens": 4,
                        "attempt": attempt,
                        "round": None,
                        "actual_input_tokens": target - generator.randint(0, 1),
                        "prefill_seconds": generator.uniform(0.01, 0.2),
                        "first_token_seconds": generator.uniform(0.1, 0.9),
                        "status": "completed",
                    }
                    for attempt in range(1, 101)
                )
                groups.append(
                    {
                        "producer": producer,
                        "consumer": consumer,
                        "target_input_tokens": target,
                        "completed": 100,
                        "failed": 0,
                        "p99_seconds": generator.random(),
                        "maximum_seconds": generator.random(),
                        "candidate_deadline_s": generator.random(),
                    }
                )
    calibration = {
        "schema": "narwhal.first-token-calibration",
        "schema_version": 1,
        "engine_urls": {iid: f"http://engine-{iid[1:]}.engines.example.svc:8000" for iid in iids},
        "input_tokens": lengths,
        "samples_per_group": 100,
        "groups": groups,
        "attempts": attempts,
    }
    profiles = {
        "profiles": [
            {
                "iid": iid,
                "prefill_ms_per_token": generator.random(),
                "decode_ms": generator.random(),
            }
            for iid in iids
        ]
    }
    return {
        "fleet.json": json.dumps({"engines": [{"iid": iid} for iid in iids]}, indent=2).encode(),
        "profiles.json": json.dumps(profiles, indent=2).encode(),
        "first-token-calibration.json": (json.dumps(calibration, indent=2) + "\n").encode(),
    }


def router_set(target: Fleet | None = None, settings: Routers | None = None) -> dict:
    [found] = [
        d
        for d in objects.routers(target or router_fleet(), settings or router_settings())
        if d["kind"] == "StatefulSet"
    ]
    return found


def metadata_blocks(document: Any) -> list[dict]:
    """Every metadata mapping anywhere in an object."""
    found = []
    if isinstance(document, dict):
        for key, value in document.items():
            if key == "metadata" and isinstance(value, dict):
                found.append(value)
            else:
                found += metadata_blocks(value)
    elif isinstance(document, list):
        for value in document:
            found += metadata_blocks(value)
    return found


def spec_only(document: dict) -> dict:
    """Return an object without what differs by design.

    That is the labels and annotations, the owner, the namespace, the release in selectors, the
    group of the placement gate and a Job's pod failure policy, which `GateTests` checks.
    """
    document = copy.deepcopy(document)
    if document.get("kind") == "Job":
        document["spec"].pop("podFailurePolicy", None)
    for block in metadata_blocks(document):
        for key in ("labels", "annotations", "ownerReferences", "namespace"):
            block.pop(key, None)
    selector = document.get("spec", {}).get("selector", {})
    for labels in (selector, selector.get("matchLabels", {})):
        labels.pop("app.kubernetes.io/instance", None)
    for gate_ in (document.get("spec", {}).get("template", {}).get("spec", {})).get(
        "schedulingGates", []
    ):
        if gate_["name"] == CHART_PLACEMENT:
            gate_["name"] = objects.PLACEMENT_GATE
    return document


# The golden Narwhal gates mount the whole state volume writable. The builders mount only the
# directories a gate names, by their own subPaths, which `GateTests` checks.
STATE_ROOT = {"name": "narwhal-state", "mountPath": "/narwhal-state"}


def without_state_root(document: dict) -> dict:
    """Return a Job without the chart's mount of the whole state volume."""
    document = copy.deepcopy(document)
    if document["kind"] == "Job":
        for container in template(document)["containers"]:
            container["volumeMounts"] = [m for m in container["volumeMounts"] if m != STATE_ROOT]
    return document


# The golden gates run as the Narwhal image's own user. The builders pin each gate in that image to
# the controller's user and group, which `GateTests` checks.
RUN_AS = ("runAsUser", "runAsGroup", "runAsNonRoot")


def without_run_as(document: dict, target: Fleet) -> dict:
    """Return a Job without the builders' pin of its pod to `target`'s user and group."""
    document = copy.deepcopy(document)
    if document["kind"] == "Job":
        context = template(document)["securityContext"]
        if "runAsUser" in context:
            assert [context[key] for key in RUN_AS] == [
                target.run_as_user,
                target.run_as_group,
                True,
            ], context
            for key in RUN_AS:
                del context[key]
    return document


def by_name(documents: list[dict]) -> dict[tuple[str, str], dict]:
    return {(d["kind"], d["metadata"]["name"]): d for d in documents}


def template(document: dict) -> dict:
    return document["spec"]["template"]["spec"]


# The gate Jobs whose engine API key the builders give differently from the chart.
MOVED_KEY = ("prepare-engine-1", "verify-engine-1")
KEY_VARIABLE = "NARWHAL_ENGINE_API_KEY"


def env_names(document: dict) -> list[str]:
    return [e["name"] for e in template(document)["containers"][0].get("env") or []]


class GoldenTests(unittest.TestCase):
    """The builders render the pod specs the chart's templates rendered."""

    def test_the_engines_gates_and_haproxy_match_the_chart(self):
        built = by_name(
            objects.engines(fleet(), INPUTS["engines"])
            + [objects.job(fleet(), gate(item)) for item in INPUTS["gates"]]
            + objects.haproxy(fleet())
        )
        rendered = by_name(GOLDEN["rendered"])
        self.assertEqual(sorted(built), sorted(rendered))
        for key, document in rendered.items():
            with self.subTest(kind=key[0], name=key[1]):
                ours = spec_only(without_run_as(built[key], fleet()))
                chart = spec_only(without_state_root(document))
                self.assertEqual(ours, without_state_root(ours))
                if key[1] in MOVED_KEY:
                    # The golden chart gives the key to prepare, whose launch checks read it. The
                    # builders give it to sidecar-verify, which calls the engine.
                    has, lacks = (ours, chart) if key[1] == "verify-engine-1" else (chart, ours)
                    self.assertIn(KEY_VARIABLE, env_names(has))
                    self.assertNotIn(KEY_VARIABLE, env_names(lacks))
                    for side in (ours, chart):
                        container = template(side)["containers"][0]
                        container["env"] = [
                            e for e in container["env"] if e["name"] != KEY_VARIABLE
                        ]
                if key[0] == "Job" and key[1].startswith("probe-"):
                    # The builders give the interface probe the fleet's RDMA resource, so it lists
                    # only the HCA the node gives the engine pods. The golden template gives it
                    # none.
                    [container] = template(ours)["containers"]
                    resources = container.pop("resources")
                    self.assertEqual(resources, {"limits": {fleet().rdma_resource: "1"}})
                if key == ("Deployment", objects.HAPROXY):
                    # The builders spread HAProxy across nodes and move it off a lost node sooner.
                    # The golden template does neither.
                    spec = template(ours)
                    selector = objects.labels(objects.HAPROXY)
                    self.assertEqual(
                        spec.pop("topologySpreadConstraints"), objects.spread(selector)
                    )
                    self.assertEqual(
                        [(t["key"], t["tolerationSeconds"]) for t in spec.pop("tolerations")],
                        [
                            (taint, objects.HAPROXY_EVICTION_SECONDS)
                            for taint in objects.NODE_LOST_TAINTS
                        ],
                    )
                self.assertEqual(ours, chart)

    def test_a_placed_engine_set_matches_the_chart(self):
        [statefulset] = [
            d
            for d in objects.engines(fleet(), INPUTS["engines"], GOLDEN["placement"])
            if d["kind"] == "StatefulSet"
        ]
        self.assertEqual(spec_only(statefulset), spec_only(GOLDEN["placed"]))
        self.assertEqual(template(statefulset)["schedulingGates"], [{"name": f"{GROUP}/placement"}])

    def test_gates_before_any_engine_match_the_chart(self):
        bare = fleet(engine_account=None, rdma_resource=None, model_volume=None)
        kinds = ("discovery", "fabric-probe", "preflight")
        built = by_name(
            [objects.job(bare, gate(item)) for item in INPUTS["gates"] if item["kind"] in kinds]
        )
        rendered = by_name(GOLDEN["withoutEngines"])
        self.assertEqual(sorted(built), sorted(rendered))
        for key, document in rendered.items():
            with self.subTest(name=key[1]):
                self.assertEqual(
                    spec_only(without_run_as(built[key], bare)),
                    spec_only(without_state_root(document)),
                )

    def test_selectors_keep_the_charts_labels_except_the_release(self):
        rendered = by_name(GOLDEN["rendered"])
        for key, document in by_name(everything()).items():
            if key not in rendered or "selector" not in document.get("spec", {}):
                continue
            with self.subTest(kind=key[0], name=key[1]):
                selector = document["spec"]["selector"]
                chart = rendered[key]["spec"]["selector"]
                if "matchLabels" in chart:
                    selector, chart = selector["matchLabels"], chart["matchLabels"]
                chart = {k: v for k, v in chart.items() if k != "app.kubernetes.io/instance"}
                self.assertEqual(selector, chart)
                self.assertEqual(
                    set(selector), {"app.kubernetes.io/name", "app.kubernetes.io/component"}
                )

    def test_haproxy_finds_each_router_pod_by_its_dns_name(self):
        config, deployment, _ = objects.haproxy(fleet())
        text = config["data"]["haproxy.cfg"]
        shipped = (ROOT / "deploy" / "ha" / "haproxy.cfg").read_text().splitlines()
        servers = re.findall(r"(?m)^\s*server (router-[ab]) (\S+) (.*)$", text)
        domain = "routers.example.svc.cluster.example"
        self.assertEqual(
            servers,
            [
                ("router-a", f"router-0.{domain}:8000", "resolvers kubernetes init-addr none"),
                ("router-b", f"router-1.{domain}:8000", "resolvers kubernetes init-addr none"),
            ],
        )
        lines = text.splitlines()
        kept = [line for line in shipped if line.strip() and "_ADDRESS:8000" not in line]
        self.assertEqual([line for line in lines if line in kept], kept)
        self.assertIn("resolvers kubernetes", lines)
        self.assertIn("    parse-resolv-conf", lines)
        [golden] = [
            d
            for d in GOLDEN["rendered"]
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "haproxy"
        ]
        self.assertEqual(text, golden["data"]["haproxy.cfg"])
        # The pods roll whenever any part of the configuration changes.
        annotations = deployment["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(
            annotations, {f"{GROUP}/config-sha256": hashlib.sha256(text.encode()).hexdigest()}
        )

    def test_haproxy_forwards_only_the_serving_routes(self):
        text = objects.haproxy(fleet())[0]["data"]["haproxy.cfg"]
        frontend = text.split("frontend narwhal\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(frontend[0], "    bind :8000")
        # The deny rule comes before anything sends a request on.
        deny = next(n for n, line in enumerate(frontend) if "http-request deny" in line)
        backend = next(n for n, line in enumerate(frontend) if "default_backend" in line)
        self.assertLess(deny, backend)
        acls: dict[str, list[str]] = {}
        for line in frontend:
            words = line.split()
            if words[:1] == ["acl"]:
                acls[words[1]] = words[2:]
        condition = frontend[deny].split(" unless ", 1)[1]
        self.assertEqual(
            frontend[deny].split(" unless ")[0].split(),
            ["http-request", "deny", "deny_status", "404"],
        )

        def forwarded(method: str, path: str) -> bool:
            def holds(name: str) -> bool:
                kind, *values = acls[name]
                return (method if kind == "method" else path) in values

            return any(
                all(holds(name) for name in alternative.split())
                for alternative in condition.split(" || ")
            )

        routes = {
            ("GET", "/narwhal/state"),
            ("GET", "/narwhal/handoff"),
            ("GET", "/narwhal/lifecycle"),
            ("POST", "/narwhal/lifecycle/drain"),
            ("POST", "/narwhal/lifecycle/readmit"),
            ("GET", "/narwhal/engines"),
            ("POST", "/narwhal/engines"),
            ("DELETE", "/narwhal/engines/n1"),
            ("GET", "/metrics"),
            ("GET", "/openapi.json"),
            ("GET", "/docs"),
            ("GET", "/v1/completions"),
            ("POST", "/v1/models"),
            ("POST", "/narwhal/targets"),
            ("GET", "//health"),
            *objects.SERVING_ROUTES,
        }
        self.assertEqual(
            {route for route in routes if forwarded(*route)}, set(objects.SERVING_ROUTES)
        )
        self.assertIn(("GET", "/narwhal/targets"), objects.SERVING_ROUTES)
        self.assertEqual(
            {path for _, path in objects.SERVING_ROUTES if path.startswith("/narwhal/")},
            {"/narwhal/targets"},
        )


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.runs, values = chart_fixtures.example(cls.root / "fleet")
        cls.values = values["engines"]
        key = values["credentials"]["engineApiKey"]
        cls.fleet = fleet(
            narwhal_image=values["images"]["narwhal"],
            state_claim=STATE_CLAIM,
            api_key=ApiKey(key["env"], key["secretName"], key["key"]),
            engine_account=cls.values["podTemplate"]["serviceAccountName"],
        )
        cls.documents = objects.engines(cls.fleet, cls.values)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_the_launchs_engine_pods_pass_the_charts_admission_policy(self):
        engines = by_name(self.documents)[("StatefulSet", "engine")]
        self.assertEqual(policy_refusals(engines), [])
        spec = template(engines)
        [checkpoint] = [c for c in spec["initContainers"] if c["name"] == "checkpoint"]
        self.assertEqual(checkpoint["securityContext"]["capabilities"]["add"], ["CHOWN", "FOWNER"])
        # CHOWN and FOWNER are the checkpoint step's alone.
        broken = copy.deepcopy(engines)
        for container in template(broken)["containers"]:
            container.setdefault("securityContext", {}).setdefault("capabilities", {})["add"] = [
                "CHOWN"
            ]
        self.assertEqual(policy_refusals(broken), ["capabilities"])
        # The engine container runs as root and the sidecar as its own user in the controller's
        # group, whatever the images set. The test refuses an engine image's own USER, such as the
        # sidecar's.
        for change, held in (
            ({"runAsUser": 10002, "runAsGroup": 10001}, "engine"),
            ({"runAsUser": 0, "runAsGroup": 10001}, "engine"),
            ({"runAsUser": 10002, "runAsGroup": 10002}, "attestation"),
        ):
            moved = copy.deepcopy(engines)
            for container in template(moved)["containers"]:
                if container["name"] == held:
                    container["securityContext"].update(change)
            with self.subTest(change=change, container=held):
                self.assertEqual(policy_refusals(moved), ["engine identities"])
        unpinned = copy.deepcopy(engines)
        for container in template(unpinned)["containers"]:
            if container["name"] == "engine":
                del container["securityContext"]["runAsUser"]
        self.assertEqual(policy_refusals(unpinned), ["engine identities"])
        grouped = copy.deepcopy(engines)
        template(grouped).setdefault("securityContext", {})["supplementalGroups"] = [10001]
        self.assertEqual(policy_refusals(grouped), ["engine identities"])

    def test_the_engine_statefulset_runs_each_plans_pod(self):
        found = by_name(self.documents)
        engines = found[("StatefulSet", "engine")]
        self.assertEqual(engines["spec"]["replicas"], 2)
        self.assertEqual(engines["spec"]["ordinals"], {"start": 1})
        self.assertEqual(engines["spec"]["updateStrategy"], {"type": "OnDelete"})
        self.assertEqual(engines["spec"]["serviceName"], "engines")
        maps = {name: d for (kind, name), d in found.items() if kind == "ConfigMap"}
        self.assertEqual(
            set(maps), {item["metadata"]["name"] for item in self.values["configMaps"]}
        )
        scratch = self.root / "scratch"
        scratch.mkdir()
        for run in self.runs:
            Comparison(self, scratch).same(run, template(engines), maps)
        service = found[("Service", "engines")]
        self.assertEqual(service["spec"]["clusterIP"], "None")
        self.assertTrue(service["spec"]["publishNotReadyAddresses"])
        self.assertNotIn("schedulingGates", template(engines))

    def test_placement_holds_each_engine_pod_until_the_run_pins_it(self):
        placed = objects.engines(self.fleet, self.values, {"engine-1": "a", "engine-2": "b"})
        statefulset = by_name(placed)[("StatefulSet", "engine")]
        self.assertEqual(template(statefulset)["schedulingGates"], [{"name": f"{GROUP}/placement"}])
        with self.assertRaisesRegex(ValueError, "placement names no node for engine-2"):
            objects.engines(self.fleet, self.values, {"engine-1": "a"})

    def test_the_engines_must_fit_their_fleet(self):
        cases = {
            "run the fleet there": (fleet(Owner("fleet", OWNER.uid, "other")), self.values),
            "another Narwhal image": (
                self.fleet_with(narwhal_image="x@sha256:" + "d" * 64),
                self.values,
            ),
            "set the fleet's engine API key": (self.fleet_with(api_key=None), self.values),
            "Secret engine-credential key api-key": (
                self.fleet_with(api_key=ApiKey("KEY", "other", "api-key")),
                self.values,
            ),
            "ServiceAccount": (self.fleet_with(engine_account="other"), self.values),
        }
        cases["fleet's Service engines"] = (self.fleet, {**self.values, "serviceName": "routers"})
        cases["fleet's RDMA resource"] = (
            self.fleet_with(rdma_resource="rdma.example.com/other"),
            self.values,
        )
        cases["the fleet names None"] = (self.fleet_with(rdma_resource=None), self.values)
        cases["another model volume"] = (
            self.fleet_with(model_volume={"hostPath": {"path": "/models"}}),
            self.values,
        )
        cases["mount another model volume"] = (self.fleet_with(model_volume=None), self.values)
        for message, (target, values) in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                objects.engines(target, values)

    def test_the_fabric_and_discovery_gates_use_the_engine_pods_resource_and_volume(self):
        statefulset = by_name(self.documents)[("StatefulSet", "engine")]
        pod = template(statefulset)
        limits = [c["resources"]["limits"] for c in pod["containers"] if c.get("resources")]
        [model] = [v for v in pod["volumes"] if v["name"] == "model"]
        server = template(objects.job(self.fleet, gate(entry("fabric-node-a-node-b-server"))))
        [rdma] = server["containers"][0]["resources"]["limits"]
        self.assertTrue(limits)
        self.assertTrue(all(limit[rdma] == "1" for limit in limits))
        discovery = template(objects.job(self.fleet, gate(entry("discover-node-a"))))
        self.assertIn(model, discovery["volumes"])

    def test_the_engine_pods_carry_the_fleets_tolerations(self):
        self.assertNotIn(
            "tolerations", template(by_name(self.documents)[("StatefulSet", "engine")])
        )
        tolerations = ({"key": "example.com/dedicated", "operator": "Exists"},)
        tolerant = objects.engines(self.fleet_with(tolerations=tolerations), self.values)
        engines = by_name(tolerant)[("StatefulSet", "engine")]
        self.assertEqual(template(engines)["tolerations"], list(tolerations))
        self.assertEqual(policy_refusals(engines), [])

    def fleet_with(self, **overrides: Any) -> Fleet:
        settings = {name: getattr(self.fleet, name) for name in self.fleet.__dataclass_fields__}
        settings.update(overrides)
        return Fleet(**settings)

    def test_check_names_each_difference_between_the_plans_and_the_fleet(self):
        arguments = {
            "namespace": chart_fixtures.NAMESPACE,
            "narwhal_image": self.values["sidecarImage"],
            "api_key_secret": {"name": "engine-credential", "key": "api-key"},
        }
        engine_set.check(self.values, **arguments)
        for name, value, message in (
            ("namespace", "other", "name namespace example"),
            ("narwhal_image", "x@sha256:" + "d" * 64, "another Narwhal image"),
            ("api_key_secret", {"name": "engine-credential", "key": "other"}, "key api-key"),
        ):
            with self.subTest(name), self.assertRaisesRegex(ValueError, message):
                engine_set.check(self.values, **{**arguments, name: value})


class GateTests(unittest.TestCase):
    def jobs(self, target: Fleet | None = None) -> dict[str, dict]:
        target = target or fleet()
        return {item["name"]: template(objects.job(target, gate(item))) for item in INPUTS["gates"]}

    def test_gate_jobs_run_once_on_their_node(self):
        job = objects.job(fleet(), gate(entry("fabric-node-a-node-b-server")))
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        # A pod the cluster ends for its own reasons counts as no failure: the Job runs another.
        self.assertEqual(
            job["spec"]["podFailurePolicy"],
            {"rules": [{"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}]},
        )
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 180)
        spec = template(job)
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertEqual(spec["nodeName"], "node-b")
        self.assertTrue(spec["hostNetwork"])
        [container] = spec["containers"]
        self.assertEqual(container["image"], chart_fixtures.FABRIC_IMAGE)
        self.assertEqual(container["resources"]["limits"], {"rdma.example.com/hca": "1"})

    def test_a_gate_pinned_to_a_node_carries_the_fleets_tolerations(self):
        tolerations = ({"key": "example.com/dedicated", "value": "inference"},)
        tolerant = fleet(tolerations=tolerations)
        for name, pinned in (("fabric-node-a-node-b-server", True), ("preflight", False)):
            with self.subTest(name):
                spec = template(objects.job(tolerant, gate(entry(name))))
                self.assertEqual("nodeName" in spec, pinned)
                if pinned:
                    self.assertEqual(spec["tolerations"], list(tolerations))
                else:
                    self.assertNotIn("tolerations", spec)
                self.assertNotIn("tolerations", template(objects.job(fleet(), gate(entry(name)))))

    def test_a_gates_command_and_variables_reach_its_shell_as_written(self):
        # The kubelet expands `$$` to `$` and `$(NAME)` to a variable the container defines.
        script = 'stage="$target.$$"; echo "$(NARWHAL_GATE_KEEP)" "$(date)"'
        written = gate(
            entry("fabric-node-a-node-b-server"),
            command=["sh", "-c", script],
            env={"PRICE": "$$5 $(NARWHAL_GATE_KEEP)"},
        )
        [container] = template(objects.job(fleet(), written))["containers"]
        defined: dict[str, str] = {}
        for item in container["env"]:
            defined[item["name"]] = expand(item["value"], defined)
        self.assertEqual([expand(part, defined) for part in container["command"]][-1], script)
        self.assertEqual(defined["PRICE"], "$$5 $(NARWHAL_GATE_KEEP)")

    def test_every_narwhal_image_gate_runs_as_the_controllers_user_and_group(self):
        # Not the image's own user, which may be the sidecars' or any other. The sidecars share
        # their published attempts with this primary group. Storage that ignores a client's
        # supplementary groups, as an NFS server started with --manage-gids does, honours the
        # primary group.
        custom = dataclasses.replace(fleet(), run_as_user=2000, run_as_group=3000)
        pinned = {
            "seccompProfile": {"type": "RuntimeDefault"},
            "runAsUser": 2000,
            "runAsGroup": 3000,
            "runAsNonRoot": True,
        }
        for item in INPUTS["gates"]:
            built = gate(item)
            spec = template(objects.job(custom, built))
            narwhal = not built.kind.startswith("fabric-") and built.image is None
            with self.subTest(item["name"]):
                self.assertNotIn("supplementalGroups", spec["securityContext"])
                if narwhal:
                    self.assertEqual(spec["containers"][0]["image"], custom.narwhal_image)
                    self.assertEqual(spec["securityContext"], pinned)
                else:
                    self.assertNotIn("runAsUser", spec["securityContext"])
        pod = {"engines/engine-1/" + "1" * 8: False}
        state = template(objects.job(custom, gate(entry("state-1"), state=pod)))
        self.assertEqual(state["securityContext"], pinned)

    def test_the_runners_gates_get_their_inputs_node_and_identity(self):
        jobs = self.jobs()
        prepare = jobs["prepare-engine-1"]
        mounts = {m["mountPath"]: m for m in prepare["containers"][0]["volumeMounts"]}
        self.assertTrue(mounts["/narwhal-input"]["readOnly"])
        self.assertTrue(mounts["/model"]["readOnly"])
        volumes = {v["name"]: v for v in prepare["volumes"]}
        self.assertEqual(volumes["narwhal-input"]["configMap"]["name"], "prepare-engine-1")
        self.assertEqual(prepare["nodeName"], "node-a")
        probe = jobs["probe-node-a"]
        self.assertTrue(probe["hostNetwork"])
        # The probe holds the fleet's RDMA resource, as the engine pods do, so the verbs device
        # it finds is theirs; it registers no memory, so it keeps no capability.
        self.assertEqual(
            probe["containers"][0]["resources"], {"limits": {fleet().rdma_resource: "1"}}
        )
        self.assertEqual(
            probe["containers"][0]["securityContext"],
            {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
        )
        # Without an RDMA resource the engines send KV over TCP, and the probe holds nothing.
        tcp = template(objects.job(fleet(rdma_resource=None), gate(entry("probe-node-a"))))
        self.assertNotIn("resources", tcp["containers"][0])
        verify = jobs["verify-engine-1"]
        self.assertEqual(verify["serviceAccountName"], "narwhal-attestation")
        self.assertTrue(verify["automountServiceAccountToken"])
        # Discovery reads the engines' model volume unless its gate names one.
        discovery = {v["name"]: v for v in jobs["discover-node-a"]["volumes"]}
        self.assertEqual(
            {k: v for k, v in discovery["model"].items() if k != "name"},
            INPUTS["engines"]["modelVolume"],
        )
        own = {v["name"]: v for v in jobs["discover-node-b"]["volumes"]}
        self.assertEqual(own["model"]["hostPath"], {"path": "/models", "type": "Directory"})
        self.assertEqual(jobs["discover-node-b"]["runtimeClassName"], "nvidia")

    def test_only_fabric_and_transfer_jobs_run_on_the_host_network(self):
        # The chart's admission policy allows the host network on these gate kinds alone.
        for kind in objects.GATE_KINDS:
            with self.subTest(kind):
                settings = {"kind": kind, "node": "node-a", "host_network": True}
                if kind in objects.HOST_NETWORK_KINDS:
                    job = objects.job(fleet(), gate(entry("preflight"), **settings))
                    self.assertTrue(template(job)["hostNetwork"])
                else:
                    with self.assertRaisesRegex(ValueError, "run on the host network"):
                        gate(entry("preflight"), **settings)
        on_host = {
            item["kind"]
            for item in INPUTS["gates"]
            if template(objects.job(fleet(), gate(item))).get("hostNetwork")
        }
        self.assertLessEqual(on_host, set(objects.HOST_NETWORK_KINDS))

    def test_gate_and_haproxy_pods_run_the_runtime_default_seccomp_profile(self):
        # The chart's admission policy refuses a pod outside the engines without one.
        pods = [*self.jobs().values(), template(objects.haproxy(fleet())[1])]
        for spec in pods:
            self.assertEqual(spec["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})

    def test_only_a_sidecar_verify_job_gets_a_token(self):
        for name, spec in self.jobs().items():
            with self.subTest(name):
                verify = name == "verify-engine-1"
                self.assertEqual(spec["automountServiceAccountToken"], verify)
                self.assertEqual("serviceAccountName" in spec, verify)
        for kind in objects.GATE_KINDS:
            if kind == objects.ACCOUNT_KIND:
                continue
            with self.subTest(kind), self.assertRaisesRegex(ValueError, "only a sidecar-verify"):
                gate(entry("preflight"), kind=kind, node="node-a", service_account=True)
        deployment = objects.haproxy(fleet())[1]
        self.assertFalse(template(deployment)["automountServiceAccountToken"])

    def test_only_the_gates_that_call_engines_get_the_key_and_fabric_jobs_are_confined(self):
        jobs = self.jobs()

        def env(job: str) -> dict:
            return {e["name"]: e for e in jobs[job]["containers"][0]["env"]}

        for job in ("preflight", "verify-engine-1", "measure-node-a"):
            self.assertEqual(
                env(job)["NARWHAL_ENGINE_API_KEY"]["valueFrom"]["secretKeyRef"],
                {"name": "engine-credential", "key": "api-key"},
            )
        for job in (
            "discover-node-a",
            "fabric-node-a-node-b-server",
            "probe-node-a",
            "prepare-engine-1",
            "state-1",
        ):
            self.assertNotIn("NARWHAL_ENGINE_API_KEY", env(job))
            self.assertEqual(env(job)["NARWHAL_GATE_KEEP"]["value"], "/narwhal-keep")
        server = jobs["fabric-node-a-node-b-server"]["containers"][0]
        # The fabric image writes only its own keep directory and sees no other state.
        self.assertEqual(
            server["volumeMounts"],
            [
                {
                    "name": "narwhal-state",
                    "mountPath": "/narwhal-keep",
                    "subPath": entry("fabric-node-a-node-b-server")["keep"],
                }
            ],
        )
        self.assertEqual(
            server["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"], "add": ["IPC_LOCK"]},
            },
        )
        preflight = {m["mountPath"]: m for m in jobs["preflight"]["containers"][0]["volumeMounts"]}
        self.assertEqual(set(preflight), {"/narwhal-keep"})
        self.assertNotIn("securityContext", jobs["preflight"]["containers"][0])
        unkeyed = {
            e["name"] for e in self.jobs(fleet(api_key=None))["preflight"]["containers"][0]["env"]
        }
        self.assertEqual(unkeyed, {"NARWHAL_GATE_KEEP"})

    def test_a_gate_mounts_only_the_directories_it_names_each_by_its_own_subpath(self):
        work = "deploy/run-1/stages/preflight/attempt-1"
        limits = "deploy/run-1/stages/fleet-limits/attempt-1"
        preflight = gate(entry("preflight"), state={work: True, limits: False})
        [container] = template(objects.job(fleet(), preflight))["containers"]
        state = [m for m in container["volumeMounts"] if m["name"] == "narwhal-state"]
        self.assertEqual(
            state,
            [
                {"name": "narwhal-state", "mountPath": "/narwhal-keep", "subPath": preflight.keep},
                {
                    "name": "narwhal-state",
                    "mountPath": f"/narwhal-state/{limits}",
                    "subPath": limits,
                    "readOnly": True,
                },
                {"name": "narwhal-state", "mountPath": f"/narwhal-state/{work}", "subPath": work},
            ],
        )
        # No Job mounts the volume's root, so none reaches the run directories under runs/,
        # with their salts and credential HMACs.
        for name, spec in self.jobs().items():
            for mount in spec["containers"][0]["volumeMounts"]:
                if mount["name"] == "narwhal-state":
                    with self.subTest(name, mount=mount["mountPath"]):
                        self.assertRegex(mount["subPath"], r"^(deploy|engines)/")
        refused = {
            "deploy/ or engines/": [
                {"state": {path: False}}
                for path in ("", "runs/example/uid", "deploy", "deploy/../runs", "engines/.x")
            ],
            "whether the gate writes": [{"state": {work: "yes"}}],
        }
        for message, cases in refused.items():
            for overrides in cases:
                with self.subTest(overrides), self.assertRaisesRegex(ValueError, message):
                    gate(entry("preflight"), **overrides)
        # The fabric image and the engine image mount no directory of the state volume.
        for name in ("fabric-node-a-node-b-server", "discover-node-b"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "controller's own image"):
                gate(entry(name), state={work: True})

    def test_a_gate_that_cannot_run_is_refused(self):
        preflight = entry("preflight")
        refused = {
            "keep": [
                {"keep": keep}
                for keep in ("deploy/../fleet.json", "fleet.json", "deploy/run/.hidden")
            ],
            "invalid variable": [{"env": {"A: b": "1"}}],
            "own": [{"env": {"NARWHAL_GATE_KEEP": "/x"}}],
            "invalid resource": [{"resources": {"cpu x": "1"}}, {"resources": {"cpu": "lots"}}],
            "registry digest": [{"image": "narwhal:latest"}],
            "Kubernetes name": [{"name": "Prepare_1"}, {"name": "x" * 64}, {"node": "Node A"}],
            "no gate kind": [{"kind": "shell"}],
            "list of strings": [{"command": []}],
            "positive whole second": [{"deadline_seconds": 0}],
            "model volume": [{"model_volume": {"emptyDir": {}}}],
            "runs on the node": [{"kind": kind} for kind in objects.NODE_KINDS],
        }
        for message, cases in refused.items():
            for overrides in cases:
                with self.subTest(overrides), self.assertRaisesRegex(ValueError, message):
                    gate(preflight, **overrides)
        server = gate(entry("fabric-node-a-node-b-server"))
        for target, message in (
            (fleet(fabric_image=None), "needs the narwhal-host image"),
            (fleet(rdma_resource=None), "RDMA resource"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                objects.job(target, server)
        with self.assertRaisesRegex(ValueError, "engines' ServiceAccount"):
            objects.job(fleet(engine_account=None), gate(entry("verify-engine-1")))

    def test_job_names_are_the_same_on_every_replay_and_differ_by_attempt(self):
        arguments = (OWNER.uid, "fabric-edge", "gpu-a-to-gpu-b", 2, 0)
        name = objects.job_name("fabric-server", *arguments)
        self.assertEqual(name, objects.job_name("fabric-server", *arguments))
        self.assertRegex(name, r"^fabric-server-[0-9a-f]{12}$")
        for index in range(len(arguments)):
            changed = list(arguments)
            changed[index] = changed[index] + 1 if isinstance(changed[index], int) else "x"
            with self.subTest(index):
                self.assertNotEqual(objects.job_name("fabric-server", *changed), name)
        # A fleet recreated under the same name gets a new uid and new Job names.
        self.assertNotEqual(objects.job_name("fabric-server", OTHER.uid, *arguments[1:]), name)
        longest = max(objects.GATE_KINDS, key=len)
        self.assertLessEqual(len(objects.job_name(longest, *arguments)), 63)
        # The parts cannot run into each other.
        self.assertNotEqual(
            objects.job_name("state", OWNER.uid, "a", "bc", 1, 0),
            objects.job_name("state", OWNER.uid, "ab", "c", 1, 0),
        )
        with self.assertRaisesRegex(ValueError, "no gate kind"):
            objects.job_name("shell", *arguments)

    def test_inputs_hold_the_gates_files(self):
        prepare = gate(entry("prepare-engine-1"), run="a" * 32)
        files = {"inputs.json": b'{"a": 1}', "gate.py": b"print()"}
        document = objects.inputs(fleet(), prepare, files)
        self.assertEqual(document["metadata"]["name"], "prepare-engine-1")
        self.assertEqual({k: base64.b64decode(v) for k, v in document["binaryData"].items()}, files)
        self.assertEqual(document["metadata"]["labels"][f"{GROUP}/run"], "a" * 32)
        self.assertEqual(document["metadata"]["labels"][f"{GROUP}/gate"], "prepare")
        job = objects.job(fleet(), prepare)
        self.assertEqual(job["metadata"]["labels"][f"{GROUP}/run"], "a" * 32)
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            objects.inputs(fleet(), prepare, {"big": b"x" * objects.INPUTS_BYTES})
        with self.assertRaisesRegex(ValueError, "ConfigMap key"):
            objects.inputs(fleet(), prepare, {"../x": b""})
        with self.assertRaisesRegex(ValueError, "names no inputs"):
            objects.inputs(fleet(), gate(entry("preflight")), files)


# Every key the denylist names, with a sample key for each prefix.
DENIED = {
    "app.kubernetes.io/instance": "fleet",
    "app.kubernetes.io/managed-by": "Helm",
    "helm.sh/chart": "narwhal-0.13.0",
    "argocd.argoproj.io/tracking-id": f"narwhal:{GROUP}/NarwhalFleet:example/fleet",
    "argocd.argoproj.io/instance": "narwhal",
    "argocd.argoproj.io/sync-options": "SkipDryRunOnMissingResource=true",
    "meta.helm.sh/release-name": "narwhal",
    "meta.helm.sh/release-namespace": "example",
    "kustomize.toolkit.fluxcd.io/name": "narwhal",
    "kustomize.toolkit.fluxcd.io/namespace": "flux-system",
    "helm.toolkit.fluxcd.io/name": "narwhal",
    "helm.toolkit.fluxcd.io/namespace": "flux-system",
}


class MetadataTests(unittest.TestCase):
    def test_every_builder_names_the_fleet_as_controlling_owner(self):
        for document in everything():
            with self.subTest(kind=document["kind"], name=document["metadata"]["name"]):
                self.assertEqual(
                    document["metadata"]["ownerReferences"],
                    [
                        {
                            "apiVersion": f"{GROUP}/v1alpha1",
                            "kind": "NarwhalFleet",
                            "name": "fleet",
                            "uid": OWNER.uid,
                            "controller": True,
                        }
                    ],
                )
                self.assertEqual(document["metadata"]["namespace"], chart_fixtures.NAMESPACE)
                self.assertTrue(objects.controlled(OWNER, document))
                self.assertFalse(objects.controlled(OTHER, document))

    def test_no_derived_object_carries_the_fleets_metadata(self):
        resource = {
            "apiVersion": f"{GROUP}/v1alpha1",
            "kind": "NarwhalFleet",
            "metadata": {
                "name": "fleet",
                "namespace": chart_fixtures.NAMESPACE,
                "uid": OWNER.uid,
                "labels": {**DENIED, "team": "inference"},
                "annotations": {
                    **DENIED,
                    "kubectl.kubernetes.io/last-applied-configuration": "{}",
                },
            },
        }
        owner = Owner.of(resource)
        self.assertEqual(owner, OWNER)
        fleet_keys = set(resource["metadata"]["labels"]) | set(resource["metadata"]["annotations"])
        for document in everything(fleet(owner)):
            for block in metadata_blocks(document):
                with self.subTest(kind=document["kind"], name=document["metadata"]["name"]):
                    for field_name in ("labels", "annotations"):
                        keys = block.get(field_name, {})
                        self.assertFalse(set(keys) & fleet_keys - set(objects.ALLOWED_LABELS))
                        for key in keys:
                            self.assertTrue(
                                key.startswith(f"{GROUP}/") or key in objects.ALLOWED_LABELS, key
                            )
                    self.assertNotEqual(
                        block.get("labels", {}).get("app.kubernetes.io/managed-by"), "Helm"
                    )
                    self.assertNotIn("app.kubernetes.io/instance", block.get("labels", {}))

    def test_the_denylist_names_every_helm_argo_cd_and_flux_key(self):
        # Apart from the allow-list, which would refuse these keys as well.
        for key, value in DENIED.items():
            with self.subTest(key):
                self.assertTrue(objects.denied(key, value))
        for key, value in (
            ("app.kubernetes.io/managed-by", objects.MANAGER),
            ("app.kubernetes.io/name", "narwhal"),
            (f"{GROUP}/gate", "preflight"),
            ("team", "inference"),
        ):
            with self.subTest(key):
                self.assertFalse(objects.denied(key, value))

    def test_check_metadata_refuses_every_denied_key_wherever_it_stands(self):
        job = objects.job(fleet(), gate(entry("preflight")))
        objects.check_metadata(job)
        for key, value in [*DENIED.items(), ("team", "inference")]:
            for field_name in ("labels", "annotations"):
                for path in ("object", "template"):
                    document = copy.deepcopy(job)
                    block = (
                        document["metadata"]
                        if path == "object"
                        else document["spec"]["template"]["metadata"]
                    )
                    block.setdefault(field_name, {})[key] = value
                    with (
                        self.subTest(key=key, field=field_name, path=path),
                        self.assertRaisesRegex(ValueError, re.escape(key)),
                    ):
                        objects.check_metadata(document)
        # The managed-by label is the controller's; only Helm's value is refused.
        self.assertEqual(job["metadata"]["labels"]["app.kubernetes.io/managed-by"], objects.MANAGER)

    def test_labels_and_a_fleet_from_another_group_are_checked(self):
        with self.assertRaisesRegex(ValueError, "invalid value"):
            objects.metadata(OWNER, "x", "gate", extra={"run": "not a label value"})
        with self.assertRaisesRegex(ValueError, "expected"):
            Owner.of({"apiVersion": f"other.{GROUP}/v1alpha1", "kind": "NarwhalFleet"})
        with self.assertRaisesRegex(ValueError, "uid"):
            Owner("fleet", "", "example")


def live(document: dict, *, uid: str = "", owner: Owner | None = OWNER, **meta: Any) -> dict:
    """Return an object as the API returns it."""
    document = copy.deepcopy(document)
    document["metadata"]["uid"] = (
        uid
        or hashlib.sha256(
            json.dumps(document["metadata"]["name"] + document["kind"]).encode()
        ).hexdigest()[:8]
    )
    if owner is None:
        document["metadata"].pop("ownerReferences", None)
    else:
        document["metadata"]["ownerReferences"] = [owner.reference()]
    document["metadata"].update(meta)
    return document


def named(
    kind: str,
    name: str,
    owner: Owner | None = OWNER,
    namespace: str = chart_fixtures.NAMESPACE,
    **meta: Any,
) -> dict:
    api = {"Deployment": "apps/v1", "StatefulSet": "apps/v1", "Job": "batch/v1"}
    return live(
        {
            "apiVersion": api.get(kind, "v1"),
            "kind": kind,
            "metadata": {"name": name, "namespace": namespace},
        },
        owner=owner,
        **meta,
    )


def without_release(document: dict) -> dict:
    """Return an object without what differs by design, as `spec_only`, and without the release.

    The release is the one in the routers' spread constraint. The golden routers have no security
    context, volume check or deployment status, and the builder adds them. This also drops the init
    containers, the scratch, state and fleet file volumes and mounts, the start script and
    `--deployment-status`. Other tests check those.
    """
    document = spec_only(document)
    pod = document["spec"].get("template", {}).get("spec", {})
    for constraint in pod.get("topologySpreadConstraints", []):
        constraint["labelSelector"]["matchLabels"].pop("app.kubernetes.io/instance", None)
    if pod:
        pod.pop("securityContext", None)
        pod.pop("initContainers", None)
        added = (
            objects.TMP_VOLUME,
            objects.DEPLOYMENT_STATUS,
            objects.STATE_VOLUME,
            objects.ROUTER_FLEET_VOLUME,
            objects.ROUTER_PACKED_VOLUME,
        )
        pod["volumes"] = [v for v in pod["volumes"] if v["name"] not in added]
        for container in pod["containers"]:
            container.pop("securityContext", None)
            container["command"][3] = "<router start>"
            if "--deployment-status" in container["command"]:
                at = container["command"].index("--deployment-status")
                del container["command"][at : at + 2]
            container["volumeMounts"] = [
                m for m in container["volumeMounts"] if m["name"] not in added
            ]
    return document


# The chart's admission policy, mirrored in Python for workloads a requester creates: the CEL
# cannot run here. Each entry is one of the policy's validations, in its order.
POLICY = ROOT / "deploy" / "helm" / "narwhal" / "templates" / "admission-policy.yaml"
CONTROLLER_NAME = "fleet-controller"
CONTROLLER_USER = f"system:serviceaccount:{chart_fixtures.NAMESPACE}:{CONTROLLER_NAME}"
# A requester who may update the admission policy, as the chart's installer may.
INSTALLER = "user:installer"
# The state claim's paths a container other than the controller's may mount by subPath.
STATE_SUBPATH = re.compile(r"deploy/.*")
RUN_SUBPATH = re.compile(r"runs/[^/]+/[^/]+/(run[.]json|stages/.+)")
POLICY_KINDS = {
    "engine": ["StatefulSet"],
    "router": ["StatefulSet"],
    "gate": ["Job"],
    "haproxy": ["Deployment", "ReplicaSet"],
}
SYSCTLS = {
    "kernel.shm_rmid_forced",
    "net.ipv4.ip_local_port_range",
    "net.ipv4.ip_unprivileged_port_start",
    "net.ipv4.tcp_syncookies",
    "net.ipv4.ping_group_range",
    "net.ipv4.ip_local_reserved_ports",
    "net.ipv4.tcp_keepalive_time",
    "net.ipv4.tcp_fin_timeout",
    "net.ipv4.tcp_keepalive_intvl",
    "net.ipv4.tcp_keepalive_probes",
}
SELINUX_TYPES = {"", "container_t", "container_init_t", "container_kvm_t", "container_engine_t"}
VOLUME_TYPES = (
    "configMap",
    "secret",
    "emptyDir",
    "projected",
    "downwardAPI",
    "persistentVolumeClaim",
)


def policy_refusals(
    document: dict,
    requester: str = CONTROLLER_USER,
    *,
    volumes: fleet_resource.VolumePolicy | None = None,
    runtime_classes: tuple[str, ...] = (),
    state_claim: str = "narwhal-state",
    sidecar: tuple[int, int] = (10002, 10001),
) -> list[str]:
    """Return the admission policy's validations that refuse a workload `requester` creates.

    `volumes` is the model volume allow-lists, `runtime_classes` the RuntimeClasses, and `sidecar`
    the chart's sidecarUser and controller.runAsGroup.
    """
    allowed = volumes or fleet_resource.VolumePolicy()
    pod = document["spec"]["template"]
    spec = pod["spec"]
    labels = (pod.get("metadata") or {}).get("labels") or {}
    component = (
        labels.get("app.kubernetes.io/component", "")
        if labels.get("app.kubernetes.io/name") == "narwhal"
        else ""
    )
    trusted = document["kind"] if requester == CONTROLLER_USER else ""
    controlled = component in POLICY_KINDS and trusted in POLICY_KINDS[component]
    engine = component == "engine" and controlled
    host_network_gate = (
        component == "gate"
        and controlled
        and labels.get(fleet_resource.GATE_LABEL) in objects.HOST_NETWORK_KINDS
    )
    host_network_allowed = engine or host_network_gate
    rocm_engine = engine and any(
        key.startswith(launch_kubernetes.ROCM_RESOURCE_PREFIX)
        for c in spec["containers"]
        for key in ((c.get("resources") or {}).get("limits") or {})
    )
    model_writer = (
        component == "gate"
        and controlled
        and labels.get(fleet_resource.GATE_LABEL) in objects.MODEL_WRITE_KINDS
    )
    containers = [
        *spec["containers"],
        *spec.get("initContainers", []),
        *spec.get("ephemeralContainers", []),
    ]
    checkpoint = engine and any(c["name"] == "checkpoint" for c in spec.get("initContainers", []))
    pod_context = spec.get("securityContext") or {}
    contexts = [pod_context] if "securityContext" in spec else []
    contexts += [c["securityContext"] for c in containers if "securityContext" in c]
    pod_seccomp = (pod_context.get("seccompProfile") or {}).get("type", "")
    volumes = spec.get("volumes", [])
    model = objects.MODEL_VOLUME

    def context(c: dict) -> dict:
        return c.get("securityContext") or {}

    def seccomp(c: dict) -> str:
        found = context(c).get("seccompProfile")
        return found["type"] if found else pod_seccomp

    def adds(c: dict) -> list[str]:
        return (context(c).get("capabilities") or {}).get("add") or []

    annotations = (pod.get("metadata") or {}).get("annotations") or {}
    # A workload's requester makes it; only the installer's controller Deployment is its own.
    controller_path = (
        document["kind"] == "Deployment"
        and document["metadata"]["name"] == CONTROLLER_NAME
        and requester == INSTALLER
    )
    state_volumes = {
        v["name"]
        for v in volumes
        if (v.get("persistentVolumeClaim") or {}).get("claimName") == state_claim
    }

    def state_mount(m: dict) -> bool:
        path = m.get("subPath", "")
        return bool(
            STATE_SUBPATH.fullmatch(path) or (m.get("readOnly") and RUN_SUBPATH.fullmatch(path))
        )

    account = spec.get("serviceAccountName", spec.get("serviceAccount", ""))
    rules = {
        "host network": not spec.get("hostNetwork") or host_network_allowed,
        "reserved label": component not in POLICY_KINDS or controlled,
        # A workload's create relabels no pod; `chart_live` sends this rule its cases.
        "relabel": True,
        "host namespaces": not spec.get("hostPID") and not spec.get("hostIPC"),
        "privileged": not any(context(c).get("privileged") for c in containers),
        "capabilities": all(
            (a == "IPC_LOCK" and host_network_allowed)
            or (a in ("CHOWN", "FOWNER") and c["name"] == "checkpoint" and checkpoint)
            for c in containers
            for a in adds(c)
        ),
        "seccomp": rocm_engine
        or all(seccomp(c) in ("RuntimeDefault", "Localhost") for c in containers),
        "host ports": all(
            not port.get("hostPort")
            or (spec.get("hostNetwork") and port["hostPort"] == port["containerPort"])
            for c in containers
            for port in c.get("ports", [])
        ),
        "SELinux": all(
            "seLinuxOptions" not in s
            or (
                s["seLinuxOptions"].get("type", "") in SELINUX_TYPES
                and "user" not in s["seLinuxOptions"]
                and "role" not in s["seLinuxOptions"]
            )
            for s in contexts
        ),
        "AppArmor": all(
            (s.get("appArmorProfile") or {}).get("type") != "Unconfined" for s in contexts
        )
        and not any(
            key.partition("/")[0] == "container.apparmor.security.beta.kubernetes.io"
            and value == "unconfined"
            for key, value in annotations.items()
        ),
        "procMount": all(context(c).get("procMount", "Default") == "Default" for c in containers),
        "Windows host process": not any(
            (s.get("windowsOptions") or {}).get("hostProcess") for s in contexts
        ),
        "sysctls": all(item["name"] in SYSCTLS for item in pod_context.get("sysctls", [])),
        "RuntimeClass": "runtimeClassName" not in spec
        or spec["runtimeClassName"] in runtime_classes,
        "image digest": all(
            "image" in c and re.search(fleet_resource._DIGEST, c["image"]) for c in containers
        ),
        "volume types": all(
            v["name"] == model or any(kind in v for kind in VOLUME_TYPES) for v in volumes
        ),
        "model volume source": all(
            v["name"] != model or any(kind in v for kind in allowed.sources) for v in volumes
        ),
        # The hostPath, nfs and csi allow-lists apply only to a model volume of those sources,
        # as the controller's own check applies them.
        "model hostPath": all(
            v["name"] != model
            or "hostPath" not in v
            or (v["hostPath"].get("type") == "Directory" and model_volume_allowed(v, allowed))
            for v in volumes
        ),
        "model nfs": all(
            v["name"] != model or "nfs" not in v or model_volume_allowed(v, allowed)
            for v in volumes
        ),
        "model csi": all(
            v["name"] != model or "csi" not in v or model_volume_allowed(v, allowed)
            for v in volumes
        ),
        "model read-only": model_writer
        or all(
            m["name"] != model or m.get("readOnly")
            for c in containers
            for m in c.get("volumeMounts", [])
        ),
        "controller ServiceAccount": account != CONTROLLER_NAME or controller_path,
        # A workload's create: only a StatefulSet the controller applies runs as the routers'.
        "router ServiceAccount": account != objects.ROUTER_ACCOUNT
        or (document["kind"] == "StatefulSet" and requester == CONTROLLER_USER),
        "state claim": not any(
            (v.get("persistentVolumeClaim") or {}).get("claimName") == state_claim for v in volumes
        )
        or (component == "gate" and controlled)
        or controller_path,
        "state subPath": controller_path
        or all(
            m["name"] not in state_volumes or state_mount(m)
            for c in containers
            for m in c.get("volumeMounts", [])
        ),
        # A workload's create sets no pod's annotation, adds no ephemeral container, changes no
        # pod's image and makes no pod; `chart_live` sends these rules their cases.
        "checked launch": True,
        "attestation port": True,
        "ephemeral containers": True,
        "pod images": True,
        "Job pods": True,
        "engine identities": not engine
        or (
            not {"supplementalGroups", "fsGroup"} & set(pod_context)
            and all(
                (context(c).get("runAsUser"), context(c).get("runAsGroup"))
                == (sidecar if c["name"] == "attestation" else (0, 0))
                for c in containers
            )
        ),
    }
    return [name for name, holds in rules.items() if not holds]


def model_volume_allowed(volume: dict, policy: fleet_resource.VolumePolicy) -> bool:
    """Report whether the controller's check admits a pod's model volume under `policy`.

    The volume's source is not checked.
    """
    [(kind, settings)] = [(k, v) for k, v in volume.items() if k != "name"]
    source = fleet_resource.VolumePolicy(
        (*policy.sources, kind),
        policy.host_path_prefixes,
        policy.nfs_servers,
        policy.csi_drivers,
        policy.nfs_path_prefixes,
    )
    try:
        fleet_resource.check_model_volume(
            {"spec": {"engines": {"modelVolume": {kind: settings}}}}, source
        )
    except ValueError:
        return False
    return True


# The golden fleet's model volume and RuntimeClass, as its cluster admin would allow them.
GOLDEN_VOLUMES = fleet_resource.VolumePolicy(
    ("persistentVolumeClaim", "hostPath"), host_path_prefixes=("/models",)
)
GOLDEN_RUNTIME_CLASSES = ("nvidia",)


def with_launch_identities(document: dict) -> dict:
    """Return `document` with the identities the launch gives an engine pod's containers.

    That is the users and the RuntimeDefault seccomp profile on a GPU other than AMD's, when the
    document is the engine StatefulSet. The golden pod template sets neither, and the builders keep
    a template's containers as the launch writes them.
    """
    document = copy.deepcopy(document)
    if document["kind"] == "StatefulSet" and document["metadata"]["name"] == "engine":
        spec = template(document)
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            ids = (10002, 10001) if container["name"] == "attestation" else (0, 0)
            context = container.setdefault("securityContext", {})
            context.update(runAsUser=ids[0], runAsGroup=ids[1])
            context.setdefault("seccompProfile", {"type": "RuntimeDefault"})
    return document


def workloads(documents: list[dict]) -> list[dict]:
    """Return the documents the admission policy checks."""
    return [d for d in documents if d["kind"] in ("Job", "StatefulSet", "Deployment")]


class PolicyTests(unittest.TestCase):
    """The chart's admission policy admits every workload the controller builds.

    It refuses each one from another requester.
    """

    def test_every_workload_the_controller_builds_passes_the_policy(self):
        documents = [with_launch_identities(d) for d in workloads(everything())]
        self.assertEqual(
            {d["kind"] for d in documents}, {"Job", "StatefulSet", "Deployment"}, documents
        )
        for document in documents:
            with self.subTest(document["metadata"]["name"]):
                self.assertEqual(
                    policy_refusals(
                        document,
                        volumes=GOLDEN_VOLUMES,
                        runtime_classes=GOLDEN_RUNTIME_CLASSES,
                    ),
                    [],
                )
                self.assertIn(
                    "reserved label",
                    policy_refusals(
                        document,
                        f"system:serviceaccount:{chart_fixtures.NAMESPACE}:x",
                        volumes=GOLDEN_VOLUMES,
                        runtime_classes=GOLDEN_RUNTIME_CLASSES,
                    ),
                )

    def test_the_model_volume_allow_lists_refuse_what_the_controller_refuses(self):
        [document] = [
            d for d in workloads(everything()) if d["metadata"]["name"] == "discover-node-b"
        ]
        refused = {
            "model volume source": fleet_resource.VolumePolicy(),
            "model hostPath": fleet_resource.VolumePolicy(
                ("persistentVolumeClaim", "hostPath"), host_path_prefixes=("/srv",)
            ),
        }
        for rule, volumes in refused.items():
            with self.subTest(rule):
                self.assertIn(
                    rule,
                    policy_refusals(
                        document, volumes=volumes, runtime_classes=GOLDEN_RUNTIME_CLASSES
                    ),
                )
        self.assertEqual(policy_refusals(document, volumes=GOLDEN_VOLUMES), ["RuntimeClass"])


class RouterTests(unittest.TestCase):
    """The router pair of the chart's templates, on the Lease: its Service and StatefulSet."""

    def test_the_router_pair_matches_the_chart(self):
        built = by_name(objects.routers(router_fleet(), router_settings()))
        rendered = by_name(ROUTER_GOLDEN["rendered"])
        # The golden routers have no ConfigMap of the fleet file. They read the state volume.
        [files] = [key for key in built if key[0] == "ConfigMap"]
        self.assertEqual(files[1], router_settings().fleet_map() + "-0")
        del built[files]
        self.assertEqual(sorted(built), [("Service", "routers"), ("StatefulSet", "router")])
        self.assertEqual(sorted(built), sorted(rendered))
        # The golden router pods take the kubelet's 30 s grace, no longer than the router's default
        # graceful timeout, so a stopping router can be killed mid-stream.
        self.assertEqual(
            template(built[("StatefulSet", "router")]).pop("terminationGracePeriodSeconds"), 40
        )
        # The golden router has no readiness probe, so its pod stays Ready while it is fenced.
        [router] = template(built[("StatefulSet", "router")])["containers"]
        self.assertEqual(
            router.pop("readinessProbe"),
            {
                "httpGet": {"path": "/health", "port": "http"},
                "periodSeconds": 2,
                "timeoutSeconds": 2,
                "failureThreshold": 3,
            },
        )
        for key, document in rendered.items():
            with self.subTest(kind=key[0], name=key[1]):
                self.assertEqual(without_release(built[key]), without_release(document))
        # The script is the chart's files/router-start.py with the router volume check added.
        [container] = template(rendered[("StatefulSet", "router")])["containers"]
        chart = container["command"][3]
        self.assertIn("import sys\n\nname = ", chart)
        self.assertEqual(
            objects.ROUTER_START,
            chart.replace("import sys\n\n", "import sys\n\n" + objects.ROUTER_VOLUME_CHECK, 1),
        )
        [built_container] = template(router_set())["containers"]
        self.assertEqual(built_container["command"][3], objects.ROUTER_START)

    def test_a_router_pod_outlasts_its_graceful_timeout(self):
        def grace(fleet: bytes, *args: str) -> int:
            files = {**ROUTER_FILES, "fleet.json": fleet}
            settings = router_settings(files=files, args=args)
            return template(router_set(settings=settings))["terminationGracePeriodSeconds"]

        # The router's default 30 s, then the fleet file's, then a fleet's own option, each
        # with the 10 s stop grace on top; a longer shutdown drain counts too.
        self.assertEqual(grace(ROUTER_FILES["fleet.json"]), 40)
        configured = b'{"model": "m", "serving": {"graceful_timeout_s": 90.0}}'
        self.assertEqual(grace(configured), 100)
        self.assertEqual(grace(configured, "--graceful-timeout", "5"), 15)
        self.assertEqual(grace(configured, "--graceful-timeout=5", "--shutdown-drain", "2.5"), 18)

    def test_the_routers_export_the_runs_status(self):
        statefulset = router_set()
        spec = template(statefulset)
        [container] = spec["containers"]
        command = container["command"]
        path = command[command.index("--deployment-status") + 1]
        self.assertEqual(path, "/narwhal-deployment/deployment-status.json")
        [mount] = [m for m in container["volumeMounts"] if m["name"] == objects.DEPLOYMENT_STATUS]
        self.assertEqual(mount, {**mount, "mountPath": "/narwhal-deployment", "readOnly": True})
        [volume] = [v for v in spec["volumes"] if v["name"] == objects.DEPLOYMENT_STATUS]
        # A router that starts before the first status runs, and exports none until it comes.
        self.assertEqual(
            volume["configMap"],
            {"name": objects.DEPLOYMENT_STATUS, "optional": True, "defaultMode": 0o444},
        )
        self.assertEqual(policy_refusals(statefulset), [])
        document = {"schema": "narwhal.deployment-status", "schema_version": 1, "stages": []}
        built = objects.deployment_status(router_fleet(), document)
        self.assertEqual(built["metadata"]["name"], volume["configMap"]["name"])
        self.assertTrue(objects.controlled(OWNER, built))
        self.assertEqual(json.loads(built["data"][objects.DEPLOYMENT_STATUS_KEY]), document)
        self.assertEqual(Path(path).name, objects.DEPLOYMENT_STATUS_KEY)
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            objects.deployment_status(router_fleet(), {"stages": ["x" * objects.INPUTS_BYTES]})

    def test_a_router_pod_mounts_no_network_storage(self):
        # A router that exits on a node cut off from an NFS server mounted `hard` hangs in the
        # unmount, and so does the node's shutdown. The router reads the fleet file, profiles
        # and calibration from an emptyDir mounted where fleet-limits wrote them, which its init
        # container fills from ConfigMaps.
        documents = objects.routers(router_fleet(), router_settings(storage_class="", size=""))
        [statefulset] = [d for d in documents if d["kind"] == "StatefulSet"]
        spec = template(statefulset)
        self.assertEqual([v for v in spec["volumes"] if "persistentVolumeClaim" in v], [])
        self.assertNotIn(objects.STATE_VOLUME, [v["name"] for v in spec["volumes"]])
        [container] = spec["containers"]
        folder = router_settings().fleet_file.rpartition("/")[0]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == objects.ROUTER_FLEET_VOLUME]
        self.assertEqual(
            mount,
            {
                "name": objects.ROUTER_FLEET_VOLUME,
                "mountPath": f"{objects.STATE_MOUNT}/{folder}",
                "readOnly": True,
            },
        )
        command = container["command"]
        self.assertEqual(
            command[command.index("--fleet") + 1], f"{objects.STATE_MOUNT}/{folder}/fleet.json"
        )
        volumes = {v["name"]: v for v in spec["volumes"]}
        self.assertEqual(set(volumes[objects.ROUTER_FLEET_VOLUME]), {"name", "emptyDir"})
        [files] = [d for d in documents if d["kind"] == "ConfigMap"]
        self.assertEqual(
            volumes[objects.ROUTER_PACKED_VOLUME]["projected"]["sources"],
            [{"configMap": {"name": files["metadata"]["name"]}}],
        )
        self.assertEqual(unpacked(documents), ROUTER_FILES)
        self.assertTrue(files["immutable"])
        self.assertTrue(objects.controlled(OWNER, files))
        self.assertEqual(policy_refusals(statefulset), [])
        # With a storage class, the only claim is the router's own, from its claim template.
        claimed = router_set()
        self.assertEqual(
            [v for v in template(claimed)["volumes"] if "persistentVolumeClaim" in v], []
        )
        self.assertEqual(
            [c["metadata"]["name"] for c in claimed["spec"]["volumeClaimTemplates"]],
            [objects.ROUTER_VOLUME],
        )

    def test_the_init_container_gives_the_router_exactly_the_pinned_files(self):
        documents = objects.routers(router_fleet(), router_settings())
        [unpack] = template(router_set())["initContainers"]
        self.assertEqual(unpack["image"], router_fleet().narwhal_image)
        self.assertEqual(
            unpack["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
        )
        maps = [d for d in documents if d["kind"] == "ConfigMap"]
        with tempfile.TemporaryDirectory() as scratch:
            source, target = Path(scratch, "packed"), Path(scratch, "fleet")
            for directory in (source, target):
                directory.mkdir()

            def run() -> str:
                command = unpack["command"]
                argv = [command[3], expand(command[4], {}), str(source), str(target)]
                with patch.object(sys, "argv", argv):
                    try:
                        exec(command[3], {"__name__": "__main__"})
                    except SystemExit as stop:
                        return str(stop)
                return ""

            for document in maps:
                for key, value in document["binaryData"].items():
                    Path(source, key).write_bytes(base64.b64decode(value))
            # A kubelet's own entries in a ConfigMap volume are skipped.
            Path(source, "..data").mkdir()
            self.assertEqual(run(), "")
            found = {path.name: path.read_bytes() for path in target.iterdir()}
            self.assertEqual(found, ROUTER_FILES)
            self.assertEqual(Path(target, "fleet.json").stat().st_mode & 0o777, 0o444)
            # A changed part, a missing part or an extra key stops the pod before the router.
            [key] = [k for k in maps[0]["binaryData"] if k.startswith("profiles.json")]
            original = Path(source, key).read_bytes()
            Path(source, key).write_bytes(gzip.compress(b'{"profiles": [2]}\n', mtime=0))
            self.assertIn("differs from the SHA-256", run())
            Path(source, key).unlink()
            self.assertIn("lacks parts of profiles.json", run())
            Path(source, key).write_bytes(original)
            Path(source, "extra.json.gz.0").write_bytes(original)
            self.assertIn("no part of a file the pod pins", run())

    def test_the_router_files_of_sixteen_engines_fit(self):
        # The calibration holds 100 samples of each directed pair at each of three lengths, so
        # it grows with the square of the engine count: 12 pairs at four engines, 240 at 16.
        files = sixteen_engine_files(16)
        self.assertGreater(len(files["first-token-calibration.json"]), 20 * 1024 * 1024)
        settings = router_settings(files=files)
        documents = objects.routers(router_fleet(), settings)
        maps = [d for d in documents if d["kind"] == "ConfigMap"]
        self.assertGreater(len(maps), 1)
        self.assertLessEqual(len(maps), objects.ROUTER_FLEET_MAPS)
        for document in maps:
            with self.subTest(document["metadata"]["name"]):
                size = sum(
                    len(key) + len(base64.b64decode(value))
                    for key, value in document["binaryData"].items()
                )
                self.assertLessEqual(size, objects.INPUTS_BYTES)
                # The API server takes the base64 of each part in the request.
                self.assertLess(len(json.dumps(document)), 3 * 1024 * 1024)
                self.assertTrue(document["metadata"]["name"].startswith(settings.fleet_map()))
        self.assertEqual(unpacked(documents), files)
        volumes = {v["name"]: v for v in template(router_set(settings=settings))["volumes"]}
        limit = volumes[objects.ROUTER_FLEET_VOLUME]["emptyDir"]["sizeLimit"]
        self.assertGreater(
            int(limit.removesuffix("Mi")) * 1024 * 1024, sum(map(len, files.values()))
        )

    def test_a_new_fleet_file_gets_a_new_configmap(self):
        first = router_settings()
        again = router_settings(files=dict(ROUTER_FILES))
        changed = router_settings(files={**ROUTER_FILES, "profiles.json": b'{"profiles": [1]}\n'})
        self.assertEqual(first.fleet_map(), again.fleet_map())
        self.assertNotEqual(first.fleet_map(), changed.fleet_map())
        self.assertRegex(first.fleet_map(), r"^router-fleet-[0-9a-f]{12}$")
        # New files change the pod template, in the ConfigMaps it projects and the SHA-256 its
        # init container pins, so the StatefulSet rolls its pods to a new revision, which
        # router-start waits for.
        before, after = template(router_set(settings=first)), template(router_set(settings=changed))

        def sources(spec: dict) -> list[str]:
            [packed] = [v for v in spec["volumes"] if v["name"] == objects.ROUTER_PACKED_VOLUME]
            return [source["configMap"]["name"] for source in packed["projected"]["sources"]]

        self.assertEqual(sources(after), [f"{changed.fleet_map()}-0"])
        self.assertNotEqual(sources(before), sources(after))
        self.assertNotEqual(
            before["initContainers"][0]["command"], after["initContainers"][0]["command"]
        )
        with self.assertRaisesRegex(ValueError, "hold no fleet.json"):
            router_settings(files={"profiles.json": b"{}"})
        with self.assertRaisesRegex(ValueError, "not a ConfigMap key"):
            router_settings(files={**ROUTER_FILES, "../x": b"{}"})
        # Files that compress to more than ROUTER_FLEET_MAPS ConfigMaps are refused.
        noise = os.urandom(objects.ROUTER_FLEET_MAPS * objects.INPUTS_BYTES)
        with self.assertRaisesRegex(ValueError, "more than 16"):
            objects.router_fleet(
                router_fleet(), router_settings(files={**ROUTER_FILES, "big.json": noise})
            )

    def test_routers_without_a_storage_class_keep_their_state_on_their_node(self):
        # A router on a network volume that its node cut off from the server cannot exit: the
        # kernel flushes the open journal at exit and waits for the server for ever.
        statefulset = router_set(settings=router_settings(storage_class="", size=""))
        self.assertNotIn("volumeClaimTemplates", statefulset["spec"])
        spec = template(statefulset)
        volumes = {volume["name"]: volume for volume in spec["volumes"]}
        self.assertEqual(
            volumes[objects.ROUTER_VOLUME],
            {"name": objects.ROUTER_VOLUME, "emptyDir": {"sizeLimit": "1Gi"}},
        )
        [container] = spec["containers"]
        self.assertIn(
            {"name": objects.ROUTER_VOLUME, "mountPath": objects.ROUTER_HOME},
            container["volumeMounts"],
        )
        self.assertEqual(policy_refusals(statefulset), [])
        sized = router_set(settings=router_settings(storage_class="", size="256Mi"))
        volumes = {volume["name"]: volume for volume in template(sized)["volumes"]}
        self.assertEqual(volumes[objects.ROUTER_VOLUME]["emptyDir"], {"sizeLimit": "256Mi"})
        # With a storage class, the claim template holds the volume, and the pod no emptyDir.
        claimed = router_set()
        self.assertEqual(len(claimed["spec"]["volumeClaimTemplates"]), 1)
        names = [volume["name"] for volume in template(claimed)["volumes"]]
        self.assertNotIn(objects.ROUTER_VOLUME, names)

    def test_haproxy_spreads_over_nodes_and_leaves_a_lost_node_sooner(self):
        [deployment] = [d for d in objects.haproxy(fleet()) if d["kind"] == "Deployment"]
        spec = template(deployment)
        [spread] = spec["topologySpreadConstraints"]
        self.assertEqual(spread["topologyKey"], "kubernetes.io/hostname")
        self.assertEqual(spread["whenUnsatisfiable"], "DoNotSchedule")
        # A lost node's taints keep it out of the count, so the replacement schedules.
        self.assertEqual(spread["nodeTaintsPolicy"], "Honor")
        self.assertEqual(
            spread["labelSelector"]["matchLabels"], deployment["spec"]["selector"]["matchLabels"]
        )
        self.assertEqual(
            {(t["key"], t["effect"], t["tolerationSeconds"]) for t in spec["tolerations"]},
            {
                ("node.kubernetes.io/unreachable", "NoExecute", 30),
                ("node.kubernetes.io/not-ready", "NoExecute", 30),
            },
        )
        self.assertEqual(policy_refusals(deployment), [])
        # The routers keep the default: the StatefulSet replaces no pod of a lost node.
        self.assertNotIn("tolerations", template(router_set()))
        self.assertEqual(template(router_set())["topologySpreadConstraints"][0]["maxSkew"], 1)

    def test_haproxy_runs_one_pod_per_engine_node_up_to_two(self):
        self.assertEqual(objects.haproxy_replicas(["a"]), 1)
        self.assertEqual(objects.haproxy_replicas(["a", "a", "a"]), 1)
        self.assertEqual(objects.haproxy_replicas(["a", "b"]), 2)
        self.assertEqual(objects.haproxy_replicas(["a", "b", "c"]), 2)
        self.assertEqual(objects.haproxy_replicas([]), 1)

    def test_the_routers_names_agree_with_haproxy_the_target_and_the_chart(self):
        statefulset = router_set()
        names = tuple(f"{statefulset['metadata']['name']}-{n}" for n in range(2))
        self.assertEqual(statefulset["spec"]["replicas"], 2)
        self.assertNotIn("ordinals", statefulset["spec"])
        self.assertEqual(names, objects.ROUTER_PODS)
        self.assertEqual(names, ROUTERS)
        self.assertEqual(objects.ROUTER_HOME, ROUTER_HOME)
        self.assertEqual(statefulset["spec"]["serviceName"], objects.ROUTER_SERVICE)
        config = objects.haproxy_config(chart_fixtures.NAMESPACE, "cluster.example")
        for pod in names:
            self.assertIn(
                f"{pod}.routers.{chart_fixtures.NAMESPACE}.svc.cluster.example:8000", config
            )
        # The chart's Role grants the routers' ServiceAccount the Lease of the same name.
        helpers = (ROOT / "deploy/helm/narwhal/templates/_helpers.tpl").read_text()
        [name] = re.findall(r'define "narwhal.routerName" -}}\n(\S+)\n', helpers)
        self.assertEqual(name, objects.ROUTER_ACCOUNT)
        self.assertEqual(objects.ROUTER_LEASE, objects.ROUTER_ACCOUNT)

    def test_the_cold_start_procedure_makes_the_lease_the_routers_cannot_create(self):
        access = (ROOT / "deploy/helm/narwhal/templates/router-access.yaml").read_text()
        [verbs] = re.findall(
            r"resources: \[leases\]\n\s+resourceNames: \[.+\]\n\s+verbs: (.+)", access
        )
        self.assertNotIn("create", verbs)
        # After the documented delete, only a chart upgrade makes the Lease again.
        guide = (ROOT / "docs/deploy/Kubernetes.md").read_text()
        [step] = [line for line in guide.splitlines() if "start the pair cold" in line]
        cold = step[step.index("start the pair cold") :]
        self.assertLess(
            cold.index("delete the router claims and the Lease"), cold.index("helm upgrade")
        )

    def test_router_0_claims_the_lease_first_until_it_holds_a_handoff(self):
        [container] = template(router_set())["containers"]
        self.assertEqual(container["workingDir"], "/narwhal-router")
        variables = {
            "NARWHAL_POD_IP": POD_IP,
            "NARWHAL_ROUTERS_DOMAIN": container["env"][2]["value"],
        }
        argv = [expand(part, variables) for part in container["command"]]
        self.assertEqual(
            argv[argv.index("--fleet") + 1],
            "/narwhal-state/deploy/run-1/stages/fleet-limits/fleet.json",
        )
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = Path(scratch.name)
        handoff = folder / "router-state.json"
        fleet_file = folder / "fleet.json"
        fleet_file.write_text(json.dumps({"recovery": {"state_path": str(handoff)}}))
        argv[argv.index("--fleet") + 1] = str(fleet_file)
        domain = f"routers.{chart_fixtures.NAMESPACE}.svc.cluster.example:8000"
        first, second = f"http://router-1.{domain}", f"http://router-0.{domain}"
        # Each case: the router, whether its handoff exists, and the standby options it takes.
        cases = (
            ("router-0", False, ["--standby-of", first, "--first-start-primary"]),
            ("router-1", False, ["--standby-of", second]),
            ("router-0", True, ["--standby-of", first]),
            ("router-1", True, ["--standby-of", second]),
        )
        for name, saved, standby in cases:
            with self.subTest(name=name, saved=saved):
                handoff.unlink(missing_ok=True)
                if saved:
                    handoff.write_text("{}")
                executed: list[list[str]] = []
                environment = {**variables, "NARWHAL_POD_NAME": name}
                with (
                    patch.dict(os.environ, environment),
                    patch("os.getcwd", return_value=str(folder)),
                    patch.object(sys, "argv", ["-c", *argv[4:]]),
                    patch.object(sys, "executable", "python3"),
                    patch("os.execv", lambda path, args, found=executed: found.append(args)),
                ):
                    exec(argv[3], {"__name__": "__main__"})
                [args] = executed
                self.assertEqual(args[:5], ["python3", "-I", "-m", "narwhal.cli", "--fleet"])
                tail = ["--router-id", name, *standby]
                self.assertEqual(args[-len(tail) :], tail)
                self.assertEqual(args[args.index("--kubernetes-lease") + 1], "narwhal-router")
                self.assertNotIn("--lease-path", args)
                self.assertEqual(args[args.index("--host") + 1], POD_IP)
                self.assertEqual(args[args.index("--lease-ttl") + 1], "6")

    def test_only_the_router_container_holds_the_lease_token(self):
        spec = template(router_set())
        self.assertEqual(spec["serviceAccountName"], "narwhal-router")
        self.assertFalse(spec["automountServiceAccountToken"])
        [api] = [volume for volume in spec["volumes"] if volume["name"] == "narwhal-api"]
        sources = api["projected"]["sources"]
        self.assertEqual(
            sources[0], {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}}
        )
        self.assertEqual(sources[1]["configMap"]["name"], "kube-root-ca.crt")
        self.assertEqual(
            sources[2]["downwardAPI"]["items"][0]["fieldRef"]["fieldPath"], "metadata.namespace"
        )
        # The init container that unpacks the fleet file mounts no token.
        [unpack] = spec["initContainers"]
        self.assertNotIn("narwhal-api", [m["name"] for m in unpack["volumeMounts"]])
        [container] = spec["containers"]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == "narwhal-api"]
        self.assertEqual(mount["mountPath"], "/var/run/secrets/kubernetes.io/serviceaccount")
        self.assertTrue(mount["readOnly"])
        # The routers mount no claim but their own. test_a_router_pod_mounts_no_network_storage
        # checks the ConfigMap of their fleet file.
        self.assertEqual([v for v in spec["volumes"] if "persistentVolumeClaim" in v], [])
        # No other derived object runs as the routers' ServiceAccount.
        for document in everything():
            if document["kind"] in ("StatefulSet", "Deployment", "Job"):
                with self.subTest(kind=document["kind"], name=document["metadata"]["name"]):
                    account = template(document).get("serviceAccountName")
                    self.assertEqual(
                        account == "narwhal-router", document["metadata"]["name"] == "router"
                    )

    def test_each_router_runs_unprivileged_on_a_read_only_root(self):
        spec = template(router_set())
        self.assertEqual(
            spec["securityContext"],
            {
                "runAsNonRoot": True,
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fsGroup": 10001,
                "fsGroupChangePolicy": "OnRootMismatch",
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        )
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            with self.subTest(container["name"]):
                self.assertEqual(
                    container["securityContext"],
                    {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                )
        custom = template(router_set(router_fleet(run_as_user=2000, run_as_group=3000)))
        self.assertEqual(
            {k: custom["securityContext"][k] for k in ("runAsUser", "runAsGroup", "fsGroup")},
            {"runAsUser": 2000, "runAsGroup": 3000, "fsGroup": 3000},
        )
        for value in (0, -1, 2**31, True, "10001"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "non-root"):
                router_fleet(run_as_user=value)
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "non-root"):
                router_fleet(run_as_group=value)

    def test_the_router_writes_only_its_own_volume_and_scratch(self):
        spec = template(router_set())
        [container] = spec["containers"]
        volumes = {volume["name"]: volume for volume in spec["volumes"]}
        writable = {}
        for mount in container["volumeMounts"]:
            if not mount.get("readOnly"):
                writable[mount["mountPath"]] = mount["name"]
        self.assertEqual(writable, {"/narwhal-router": "router-state", "/tmp": "tmp"})
        self.assertEqual(volumes["tmp"], {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}})
        [claim] = router_set()["spec"]["volumeClaimTemplates"]
        self.assertEqual(claim["metadata"]["name"], "router-state")
        # What the router writes: its journal, its handoff state with the temporary file
        # written beside it, and any relative path from its working directory.
        argv = container["command"]
        work = Path(container["workingDir"])
        # fleet-limits sets the handoff state path under the target's ROUTER_HOME.
        handoff = Path(ROUTER_HOME) / "router-state.json"
        written = [
            Path(argv[argv.index("--journal") + 1]),
            handoff,
            handoff.with_name(f".{handoff.name}.1.0.tmp"),
            work / "runs" / "state.json",
        ]
        for path in written:
            with self.subTest(path=str(path)):
                self.assertTrue(any(path.is_relative_to(mount) for mount in writable), path)

    def test_no_one_but_the_controller_runs_as_its_account_or_mounts_the_state_claim(self):
        from tests.deployment import chart_live

        workstation = f"user:{chart_live.WORKSTATION}"
        for name, case in chart_live.workstation_refused("fleet").items():
            if case.document["kind"] == "Pod":
                continue
            with self.subTest(name):
                rule = {
                    chart_live.ACCOUNT: "controller ServiceAccount",
                    chart_live.ROUTER_ACCOUNT: "router ServiceAccount",
                }.get(case.words, "state claim")
                self.assertIn(rule, policy_refusals(case.document, workstation))
        # The installer's controller Deployment, and the export Job the controller makes.
        admitted = chart_live.admitted(chart_fixtures.NAMESPACE, "fleet")
        export = admitted["an export Job"].document
        self.assertEqual(policy_refusals(export), [])
        self.assertIn("state claim", policy_refusals(export, workstation))
        deployment = chart_live._workload(
            "Deployment",
            CONTROLLER_NAME,
            objects.labels("controller"),
            chart_live._plain(
                serviceAccountName=CONTROLLER_NAME,
                volumes=[{"name": "s", "persistentVolumeClaim": {"claimName": "narwhal-state"}}],
            ),
        )
        self.assertEqual(policy_refusals(deployment, INSTALLER), [])
        # A user who may not change the policy, as one with the namespace's edit role may not,
        # neither changes the controller's Deployment nor makes one of its name.
        self.assertEqual(
            policy_refusals(deployment, "user:editor"), ["controller ServiceAccount", "state claim"]
        )
        # The controller's own Jobs mount the state claim only by subPath: never its root, a
        # run directory's salt or credential HMACs, nor a run directory writable.
        runs = f"runs/{chart_fixtures.NAMESPACE}/{OWNER.uid}"
        for name, mount in {
            "the root": {"mountPath": "/narwhal-state"},
            "the salt": {"mountPath": "/s", "subPath": f"{runs}/run.salt", "readOnly": True},
            "the HMACs": {
                "mountPath": "/s",
                "subPath": f"{runs}/credential.json",
                "readOnly": True,
            },
            "a run directory": {"mountPath": "/s", "subPath": runs, "readOnly": True},
            "a writable record": {"mountPath": "/s", "subPath": f"{runs}/run.json"},
            "another tree": {"mountPath": "/s", "subPath": "other/x"},
        }.items():
            with self.subTest(name):
                forged = copy.deepcopy(export)
                [container] = template(forged)["containers"]
                container["volumeMounts"].append({"name": "state", **mount})
                self.assertEqual(policy_refusals(forged), ["state subPath"])

    def test_the_controllers_jobs_mount_the_state_claim_only_by_subpath(self):
        from tests.deployment import chart_live

        namespace = chart_fixtures.NAMESPACE
        for name, case in chart_live.admitted(namespace, "fleet").items():
            if case.document["kind"] != "Pod" and case.user == CONTROLLER_USER:
                with self.subTest(name):
                    self.assertEqual(policy_refusals(case.document), [])
        cases = chart_live.refused("fleet", namespace).items()
        subpath = {name: case for name, case in cases if case.words == chart_live.SUBPATH}
        self.assertEqual(len(subpath), 4)
        for name, case in subpath.items():
            with self.subTest(name):
                self.assertEqual(case.user, CONTROLLER_USER)
                self.assertEqual(policy_refusals(case.document), ["state subPath"])
        # Not even the controller's routers, engines or HAProxy mount the state claim.
        state = {
            name: case
            for name, case in cases
            if case.words == chart_live.STATE and case.user == CONTROLLER_USER
        }
        self.assertEqual(len(state), 3)
        for name, case in state.items():
            with self.subTest(name):
                self.assertIn("state claim", policy_refusals(case.document))

    def test_the_router_pair_passes_the_charts_admission_policy(self):
        validations = POLICY.read_text().split("  validations:\n", 1)[1].split("\n---", 1)[0]
        # The mirror holds every validation of the policy.
        self.assertEqual(validations.count("\n    - expression:") + 1, 31)
        statefulset = router_set()
        self.assertEqual(policy_refusals(statefulset), [])
        # The router labels are reserved: only the controller may apply them.
        self.assertEqual(
            policy_refusals(statefulset, f"system:serviceaccount:{chart_fixtures.NAMESPACE}:x"),
            # Nor may anyone else run as the routers' ServiceAccount.
            ["reserved label", "router ServiceAccount"],
        )
        # Each rule the routers keep to refuses them once broken.
        broken = {
            "seccomp": lambda pod, c: pod["securityContext"].update(
                seccompProfile={"type": "Unconfined"}
            ),
            "image digest": lambda pod, c: c.update(image="registry.example/narwhal:latest"),
            "capabilities": lambda pod, c: c["securityContext"]["capabilities"].update(
                add=["NET_ADMIN"]
            ),
            "host network": lambda pod, c: pod.update(hostNetwork=True),
            "privileged": lambda pod, c: c["securityContext"].update(privileged=True),
            "volume types": lambda pod, c: pod["volumes"].append(
                {"name": "host", "hostPath": {"path": "/"}}
            ),
        }
        for rule, breaks in broken.items():
            with self.subTest(rule):
                document = copy.deepcopy(statefulset)
                pod = template(document)
                breaks(pod, pod["containers"][0])
                self.assertIn(rule, policy_refusals(document))
        # The router pod runs the RuntimeDefault profile and adds no capability.
        pod = template(statefulset)
        self.assertEqual(pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertNotIn("add", pod["containers"][0]["securityContext"]["capabilities"])
        self.assertTrue(re.search(fleet_resource._DIGEST, pod["containers"][0]["image"]))

    def test_the_engines_may_not_run_as_the_routers_service_account(self):
        with self.assertRaisesRegex(ValueError, "may not be narwhal-router"):
            fleet(engine_account="narwhal-router")

    def test_the_routers_never_share_a_node_while_another_can_take_one(self):
        statefulset = router_set()
        [constraint] = template(statefulset)["topologySpreadConstraints"]
        self.assertEqual(
            constraint,
            {
                "maxSkew": 1,
                "topologyKey": "kubernetes.io/hostname",
                "whenUnsatisfiable": "DoNotSchedule",
                # A tainted node the routers cannot run on is not a node to spread over.
                "nodeTaintsPolicy": "Honor",
                "labelSelector": {"matchLabels": statefulset["spec"]["selector"]["matchLabels"]},
            },
        )
        self.assertEqual(
            statefulset["spec"]["selector"]["matchLabels"],
            {"app.kubernetes.io/name": "narwhal", "app.kubernetes.io/component": "router"},
        )

    def test_only_the_router_container_gets_the_engine_key(self):
        [container] = template(router_set())["containers"]
        self.assertEqual(
            container["env"][-2],
            {
                "name": "NARWHAL_ENGINE_API_KEY",
                "valueFrom": {"secretKeyRef": {"name": "engine-credential", "key": "api-key"}},
            },
        )
        [bare] = template(router_set(router_fleet(api_key=None)))["containers"]
        self.assertNotIn("NARWHAL_ENGINE_API_KEY", json.dumps(bare))
        self.assertNotIn(
            SECRET_VALUE, json.dumps(objects.routers(router_fleet(), router_settings()))
        )

    def test_the_routers_and_only_the_control_gates_get_the_control_token(self):
        [container] = template(router_set())["containers"]
        token = {
            "name": ROUTER_TOKEN_ENV,
            "valueFrom": {"secretKeyRef": {"name": "router-token", "key": "token"}},
        }
        self.assertEqual(container["env"][-1], token)
        held = {
            kind
            for kind in objects.GATE_KINDS
            if ROUTER_TOKEN_ENV in json.dumps(template(objects.job(fleet(), gate_of(kind))))
        }
        self.assertEqual(held, {"key-check", "router-check"})
        # The router refuses to start without the token, so no router pair is built without it.
        with self.assertRaisesRegex(ValueError, "spec.controlTokenSecret"):
            objects.routers(router_fleet(control_token=None), router_settings())

    def test_a_fleets_router_option_reaches_narwhal_serve_as_written(self):
        written = ("--log-level", "$(NARWHAL_ENGINE_API_KEY)", "$$x")
        [container] = template(router_set(settings=router_settings(args=written)))["containers"]
        variables = {"NARWHAL_ENGINE_API_KEY": SECRET_VALUE, "NARWHAL_POD_IP": POD_IP}
        argv = [expand(part, variables) for part in container["command"]]
        self.assertEqual(tuple(argv[-3:]), written)
        self.assertNotIn(SECRET_VALUE, argv)

    def test_router_settings_come_from_the_fleet_spec(self):
        spec = {"storageClassName": "local-path", "size": "2Gi", "args": ["--lease-ttl", "6"]}
        self.assertEqual(
            Routers.of(spec, "deploy/run-1/fleet.json", ROUTER_FILES),
            Routers(
                "deploy/run-1/fleet.json", ROUTER_FILES, "local-path", "2Gi", ("--lease-ttl", "6")
            ),
        )
        self.assertEqual(
            Routers.of(
                {"storageClassName": "a", "size": "1Gi"}, "deploy/r/f.json", {"f.json": b"{}"}
            ).args,
            (),
        )

    def test_router_settings_that_cannot_run_the_pair_are_refused(self):
        for fleet_file in (
            "../fleet.json",
            "/fleet.json",
            "a/../../fleet.json",
            "fleet.json\nx",
            ".hidden/fleet.json",
            "fleet.yaml",
            "a//fleet.json",
            # Outside an attempt's work directory: the volume's root, or a run directory.
            "fleet.json",
            "runs/example/uid/fleet.json",
            "deploy/fleet.json",
        ):
            with (
                self.subTest(fleet_file=fleet_file),
                self.assertRaisesRegex(ValueError, "fleet file"),
            ):
                router_settings(fleet_file=fleet_file)
        with self.assertRaisesRegex(ValueError, "storage class"):
            router_settings(storage_class="Local_Path")
        with self.assertRaisesRegex(ValueError, "quantity"):
            router_settings(size="2 GiB")
        with self.assertRaisesRegex(ValueError, "quantity"):
            router_settings(storage_class="", size="2 GiB")
        with self.assertRaisesRegex(ValueError, "claim needs a size"):
            router_settings(size="")
        with self.assertRaisesRegex(ValueError, "at most 32"):
            router_settings(args=("--log-level", "info") * 17)
        with self.assertRaisesRegex(ValueError, "at most 32"):
            router_settings(args=["--log-level", "info"])
        for argument in ("x\ny", "\x1b[2J", "a" * 257):
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, "printable"):
                router_settings(args=(argument,))
        # An option of the pair's own, whole, with its value, or as a prefix argparse expands.
        for argument, reserved in (
            ("--kubernetes-lease", "--kubernetes-lease"),
            ("--kubernetes-lease=other", "--kubernetes-lease"),
            ("--kube", "--kubernetes-lease"),
            ("--lease-path", "--lease-path"),
            ("--lease-witness=/w", "--lease-witness"),
            ("--standby-of", "--standby-of"),
            ("--first-start-primary", "--first-start-primary"),
            ("--router-id", "--router-id"),
            ("--fleet=/etc/fleet.json", "--fleet"),
            ("--journal", "--journal"),
            ("--host", "--host"),
            ("--port", "--port"),
            ("--deployment-status=/other.json", "--deployment-status"),
        ):
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, reserved):
                router_settings(args=(argument, "x"))
        # Whatever ends option parsing, exits, or stops the router at start.
        for arguments in (
            ("--",),
            ("--lease-ttl", "6", "--", "-x"),
            ("--help",),
            ("--he",),
            ("-h",),
            ("--version",),
            ("--vers",),
            ("--log",),
            ("--lease-tl", "6"),
            ("-x",),
            ("--log-level", "-v"),
        ):
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(ValueError, "no option the pair takes|the pair's own"),
            ):
                router_settings(args=arguments)
        router_settings(
            args=(
                "--lease-ttl",
                "6",
                "--lease-safety-margin=1",
                "--standby-max-handoff-age",
                "30",
                "--resume",
                "--shutdown-drain",
                "-0.5",
            )
        )

    def test_the_options_the_pair_takes_or_sets_are_every_narwhal_serve_option(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from narwhal.cli import serve

        output = StringIO()
        # Wide enough that no option name wraps.
        with (
            patch.dict(os.environ, {"COLUMNS": "10000"}),
            redirect_stdout(output),
            self.assertRaises(SystemExit),
        ):
            serve(["--help"])
        offered = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]*[a-z])", output.getvalue()))
        self.assertEqual(
            offered,
            {*objects.ROUTER_OPTIONS, *objects.ROUTER_SERVE_OPTIONS, "--help", "--version"},
        )
        self.assertFalse(set(objects.ROUTER_OPTIONS) & set(objects.ROUTER_SERVE_OPTIONS))

    def test_a_router_whose_volume_it_cannot_write_stops_with_the_fix(self):
        [container] = template(router_set())["containers"]
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        missing = Path(scratch.name) / "router-state"
        with (
            patch("os.getcwd", return_value=str(missing)),
            patch.dict(os.environ, {"NARWHAL_POD_NAME": "router-0"}),
            patch("os.execv") as execv,
            self.assertRaises(SystemExit) as stopped,
        ):
            exec(container["command"][3], {"__name__": "__main__"})
        execv.assert_not_called()
        message = str(stopped.exception.code)
        self.assertIn(f"the router volume {missing} is not writable by UID {os.getuid()}", message)
        self.assertIn("Delete this router's router-state PVC", message)
        if os.getuid() != 0:
            locked = Path(scratch.name) / "locked"
            locked.mkdir(mode=0o555)
            self.addCleanup(locked.chmod, 0o755)
            with (
                patch("os.getcwd", return_value=str(locked)),
                patch("os.execv") as execv,
                self.assertRaises(SystemExit),
            ):
                exec(container["command"][3], {"__name__": "__main__"})
            execv.assert_not_called()
            self.assertEqual(list(locked.iterdir()), [])

    def test_the_image_user_is_the_uid_the_routers_run_as(self):
        dockerfile = source_tree.checkout_file("Dockerfile").read_text()
        self.assertIn("groupadd --system --gid 10001 narwhal", dockerfile)
        self.assertIn("useradd --system --uid 10001 --gid 10001 --create-home narwhal", dockerfile)
        # A numeric user lets the kubelet check runAsNonRoot without the pod's runAsUser.
        self.assertIn("\nUSER 10001:10001\n", dockerfile)
        defaults = fleet()
        self.assertEqual((defaults.run_as_user, defaults.run_as_group), (10001, 10001))

    def test_stopping_deletes_the_routers_and_keeps_their_volumes(self):
        live = [
            named(d["kind"], d["metadata"]["name"])
            for d in objects.routers(router_fleet(), router_settings())
        ]
        live.append(named("PersistentVolumeClaim", "router-state-router-0", owner=None))
        deletions = objects.prune(OWNER, [], live)
        self.assertEqual(
            [(d.kind, d.name) for d in deletions],
            [
                ("StatefulSet", "router"),
                ("Service", "routers"),
                ("ConfigMap", router_settings().fleet_map() + "-0"),
            ],
        )
        for deletion in deletions:
            self.assertEqual(deletion.options()["propagationPolicy"], "Background")


class PruneTests(unittest.TestCase):
    def test_prune_deletes_only_what_the_fleet_controls_and_no_longer_wants(self):
        desired = objects.engines(fleet(), INPUTS["engines"]) + objects.haproxy(fleet())
        stale_map = named("ConfigMap", "narwhal-engine-1-000000000000-hooks")
        chart_owned = named(
            "ConfigMap",
            "grafana",
            owner=None,
            labels={"app.kubernetes.io/managed-by": "Helm"},
        )
        not_controller = named("Service", "shared")
        not_controller["metadata"]["ownerReferences"][0]["controller"] = False
        state = named("PersistentVolumeClaim", "narwhal-state")
        live_objects = [
            *[live(document) for document in desired],
            stale_map,
            named("Job", "preflight-0123456789ab"),
            named("Deployment", "old-haproxy"),
            named("StatefulSet", "router"),
            named("Service", "old-engines"),
            chart_owned,
            named("ConfigMap", "other-fleet", owner=OTHER),
            not_controller,
            state,
            named("Secret", "engine-credential"),
            named("ConfigMap", "leaving", deletionTimestamp="2026-11-27T00:00:00Z"),
        ]
        deletions = objects.prune(OWNER, desired, live_objects)
        self.assertEqual(
            [(d.kind, d.name) for d in deletions],
            [
                ("Deployment", "old-haproxy"),
                ("StatefulSet", "router"),
                ("Job", "preflight-0123456789ab"),
                ("Service", "old-engines"),
                ("ConfigMap", "narwhal-engine-1-000000000000-hooks"),
            ],
        )
        self.assertEqual(deletions[-1].uid, stale_map["metadata"]["uid"])

    def test_every_deletion_propagates_in_the_background(self):
        deletions = objects.prune(
            OWNER, [], [named(kind, kind.lower()) for kind in objects.PRUNED_KINDS]
        )
        self.assertEqual({d.kind for d in deletions}, set(objects.PRUNED_KINDS))
        for deletion in deletions:
            with self.subTest(deletion.kind):
                options = deletion.options()
                self.assertEqual(options["propagationPolicy"], "Background")
                self.assertEqual(options["preconditions"], {"uid": deletion.uid})
            self.assertEqual(deletion.namespace, chart_fixtures.NAMESPACE)
        self.assertEqual(
            Deletion("Job", "preflight-0123456789ab", "example", "1234").options(),
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "propagationPolicy": "Background",
                "preconditions": {"uid": "1234"},
            },
        )
        with self.assertRaisesRegex(ValueError, "no uid"):
            Deletion("Job", "preflight-0123456789ab", "example", None).options()

    def test_prune_leaves_objects_in_other_namespaces(self):
        elsewhere = [
            named("Job", "preflight-0123456789ab", namespace="other"),
            named("ConfigMap", "stale", namespace=None),
        ]
        self.assertEqual(objects.prune(OWNER, [], elsewhere), [])

    def test_a_hook_map_a_running_engine_pod_mounts_stays(self):
        old = "narwhal-engine-1-000000000000-hooks"
        spec = "narwhal-spec-engine-1-000000000000"
        pod = {
            "metadata": {"name": "engine-1"},
            "spec": {
                "volumes": [
                    {"name": "narwhal-hooks", "configMap": {"name": old}},
                    {
                        "name": "narwhal-spec",
                        "projected": {"sources": [{"configMap": {"name": spec}}, {"secret": {}}]},
                    },
                    {"name": "model", "persistentVolumeClaim": {"claimName": "models"}},
                ]
            },
        }
        self.assertEqual(objects.mounted_maps([pod]), {old, spec})
        stale = [named("ConfigMap", old), named("ConfigMap", spec), named("ConfigMap", "gone")]
        deletions = objects.prune(OWNER, [], stale, pods=[pod])
        self.assertEqual([d.name for d in deletions], ["gone"])
        self.assertEqual(len(objects.prune(OWNER, [], stale)), 3)

    def test_prune_refuses_a_desired_object_of_another_owner(self):
        [service] = [d for d in objects.haproxy(fleet(OTHER)) if d["kind"] == "Service"]
        with self.assertRaisesRegex(ValueError, "another owner"):
            objects.prune(OWNER, [service], [])


if __name__ == "__main__":
    unittest.main()
