import copy
import hashlib
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.objects import ApiKey, Deletion, Fleet, Owner
from narwhal.deployment.launch_engine import engine_set
from tests.deployment import chart_fixtures
from tests.deployment.chart_rendering import Comparison
from tests.deployment.fleet_objects import (
    GOLDEN,
    GROUP,
    INPUTS,
    OTHER,
    OWNER,
    ROOT,
    STATE_CLAIM,
    by_name,
    entry,
    everything,
    fleet,
    gate,
    live,
    metadata_blocks,
    named,
    policy_refusals,
    spec_only,
    template,
)

STATE_ROOT = {"name": "narwhal-state", "mountPath": "/narwhal-state"}


def without_state_root(document: dict) -> dict:
    document = copy.deepcopy(document)
    if document["kind"] == "Job":
        for container in template(document)["containers"]:
            container["volumeMounts"] = [m for m in container["volumeMounts"] if m != STATE_ROOT]
    return document


RUN_AS = ("runAsUser", "runAsGroup", "runAsNonRoot")


def without_run_as(document: dict, target: Fleet) -> dict:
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


MOVED_KEY = ("prepare-engine-1", "verify-engine-1")


KEY_VARIABLE = "NARWHAL_ENGINE_API_KEY"


def env_names(document: dict) -> list[str]:
    return [e["name"] for e in template(document)["containers"][0].get("env") or []]


class GoldenTests(unittest.TestCase):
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
                    has, lacks = (ours, chart) if key[1] == "verify-engine-1" else (chart, ours)
                    self.assertIn(KEY_VARIABLE, env_names(has))
                    self.assertNotIn(KEY_VARIABLE, env_names(lacks))
                    for side in (ours, chart):
                        container = template(side)["containers"][0]
                        container["env"] = [
                            e for e in container["env"] if e["name"] != KEY_VARIABLE
                        ]
                if key[0] == "Job" and key[1].startswith("probe-"):
                    [container] = template(ours)["containers"]
                    resources = container.pop("resources")
                    self.assertEqual(resources, {"limits": {fleet().rdma_resource: "1"}})
                if key == ("Deployment", objects.HAPROXY):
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
        annotations = deployment["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(
            annotations, {f"{GROUP}/config-sha256": hashlib.sha256(text.encode()).hexdigest()}
        )

    def test_haproxy_forwards_only_the_serving_routes(self):
        text = objects.haproxy(fleet())[0]["data"]["haproxy.cfg"]
        frontend = text.split("frontend narwhal\n", 1)[1].split("\n\n", 1)[0].splitlines()
        self.assertEqual(frontend[0], "    bind :8000")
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
        broken = copy.deepcopy(engines)
        for container in template(broken)["containers"]:
            container.setdefault("securityContext", {}).setdefault("capabilities", {})["add"] = [
                "CHOWN"
            ]
        self.assertEqual(policy_refusals(broken), ["capabilities"])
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
        self.assertEqual(job["metadata"]["labels"]["app.kubernetes.io/managed-by"], objects.MANAGER)

    def test_labels_and_a_fleet_from_another_group_are_checked(self):
        with self.assertRaisesRegex(ValueError, "invalid value"):
            objects.metadata(OWNER, "x", "gate", extra={"run": "not a label value"})
        with self.assertRaisesRegex(ValueError, "expected"):
            Owner.of({"apiVersion": f"other.{GROUP}/v1alpha1", "kind": "NarwhalFleet"})
        with self.assertRaisesRegex(ValueError, "uid"):
            Owner("fleet", "", "example")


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
