"""The chart behind a Gateway API Gateway.

The HTTPRoute forwards what HAProxy forwards less the engine targets, and the InferencePool's
endpoint picker reads only the router Lease and the router pods. The tests render the chart with
helm, as `tests.deployment.test_helm_chart` does, and skip without it.
"""

import copy
import json
import unittest

from narwhal.deployment import balancer
from narwhal.deployment import kubernetes_objects as objects
from tests import source_tree
from tests.deployment import chart_fixtures
from tests.deployment.test_helm_chart import CHART, HELM, Rendering, pod_templates, rules

PICKER = "fleet-endpoint-picker"
# The control and state routes a client must not reach through a Gateway.
CONTROL_ROUTES = (
    ("GET", "/narwhal/state"),
    ("GET", "/narwhal/handoff"),
    ("GET", "/narwhal/engines"),
    ("POST", "/narwhal/engines"),
    ("DELETE", "/narwhal/engines/e0"),
    ("POST", "/narwhal/lifecycle/drain"),
    ("POST", "/narwhal/lifecycle/readmit"),
    ("GET", "/narwhal/targets"),
    ("POST", "/narwhal/targets"),
    ("GET", "/metrics"),
    ("GET", "/openapi.json"),
)


def haproxy_routes() -> set[tuple[str, str]]:
    """Return the (method, path) pairs `balancer.route_rules()` lets through HAProxy."""
    acls: dict[str, list[str]] = {}
    for line in balancer.route_rules().splitlines():
        words = line.split()
        if words[:1] == ["acl"]:
            acls[words[1]] = words[3:]
    found = set()
    for name, methods in acls.items():
        if name.endswith("_routes"):
            continue
        for method in methods:
            for path in acls[f"{name}_routes"]:
                found.add((method, path))
    return found


def matched(route: dict) -> set[tuple[str, str]]:
    [rule] = route["spec"]["rules"]
    found = set()
    for match in rule["matches"]:
        assert match["path"]["type"] == "Exact", match
        found.add((match["method"], match["path"]["value"]))
    return found


@unittest.skipUnless(HELM, "helm is not installed")
class GatewayChartTests(Rendering, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.route = cls.render(chart_fixtures.gateway("httpRoute"))
        cls.pool = cls.render(chart_fixtures.gateway("inferencePool"))

    def of(self, documents, kind, name="fleet"):
        [found] = [d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name]
        return found

    def test_the_route_forwards_what_haproxy_forwards_less_the_engine_targets(self):
        self.assertEqual(haproxy_routes(), set(balancer.SERVING_ROUTES))
        self.assertIn(("GET", "/narwhal/targets"), haproxy_routes())
        for documents in (self.route, self.pool):
            route = self.of(documents, "HTTPRoute")
            self.assertEqual(
                matched(route), set(balancer.SERVING_ROUTES) - {("GET", "/narwhal/targets")}
            )
            self.assertEqual(route["spec"]["parentRefs"], [chart_fixtures.GATEWAY])
            # The chart reads the same file the balancer does. In the checkout it is a link. In the
            # source distribution it is a copy, because the archive stores links as files.
            chart_routes = CHART / "files" / balancer.ROUTES
            package_routes = source_tree.ROOT / "src/narwhal/deployment" / balancer.ROUTES
            if not source_tree.SDIST:
                self.assertEqual(chart_routes.resolve(), package_routes.resolve())
            self.assertEqual(chart_routes.read_bytes(), package_routes.read_bytes())
            self.assertEqual(
                [(r["method"], r["path"]) for r in json.loads(chart_routes.read_text())["routes"]],
                list(balancer.SERVING_ROUTES),
            )

    def test_no_control_or_state_route_matches(self):
        for documents in (self.route, self.pool):
            found = matched(self.of(documents, "HTTPRoute"))
            for route in CONTROL_ROUTES:
                self.assertNotIn(route, found)
            self.assertFalse({path for _, path in found if path.startswith("/narwhal/")})

    def test_the_route_mode_sends_requests_to_haproxy(self):
        [rule] = self.of(self.route, "HTTPRoute")["spec"]["rules"]
        self.assertEqual(
            rule["backendRefs"],
            [{"kind": "Service", "name": objects.HAPROXY, "port": objects.HAPROXY_PORT}],
        )
        kinds = {d["kind"] for d in self.route}
        self.assertNotIn("InferencePool", kinds)
        self.assertNotIn(PICKER, {d["metadata"]["name"] for d in self.route})
        # HAProxy alone reaches the routers, as without a Gateway.
        policy = self.of(self.route, "NetworkPolicy", "fleet-routers")
        self.assertNotIn(chart_fixtures.GATEWAY_PEERS[0], policy["spec"]["ingress"][0]["from"])

    def test_without_a_mode_the_chart_renders_no_gateway_object(self):
        documents = self.render(chart_fixtures.values())
        kinds = {d["kind"] for d in documents}
        self.assertFalse(kinds & {"HTTPRoute", "InferencePool"})
        self.assertNotIn(PICKER, {d["metadata"]["name"] for d in documents})

    def test_the_pool_holds_the_router_pods_and_names_the_picker(self):
        [rule] = self.of(self.pool, "HTTPRoute")["spec"]["rules"]
        self.assertEqual(
            rule["backendRefs"],
            [{"group": "inference.networking.k8s.io", "kind": "InferencePool", "name": "fleet"}],
        )
        pool = self.of(self.pool, "InferencePool")
        self.assertEqual(pool["apiVersion"], "inference.networking.k8s.io/v1")
        spec = pool["spec"]
        self.assertEqual(spec["selector"]["matchLabels"], objects.labels(objects.ROUTER))
        self.assertEqual(spec["targetPorts"], [{"number": objects.ROUTER_PORT}])
        picker = spec["endpointPickerRef"]
        self.assertEqual(picker["failureMode"], "FailClose")
        service = self.of(self.pool, "Service", PICKER)
        [grpc] = [p for p in service["spec"]["ports"] if p["name"] == "grpc"]
        self.assertEqual((picker["name"], picker["port"]["number"]), (PICKER, grpc["port"]))
        deployment = self.of(self.pool, "Deployment", PICKER)
        self.assertLessEqual(
            service["spec"]["selector"].items(),
            deployment["spec"]["template"]["metadata"]["labels"].items(),
        )

    def test_the_picker_reads_only_the_lease_and_the_router_pods(self):
        role = self.of(self.pool, "Role", PICKER)
        self.assertEqual(
            rules(role),
            {
                ("coordination.k8s.io", "leases", "get", objects.ROUTER_LEASE),
                ("coordination.k8s.io", "leases", "watch", objects.ROUTER_LEASE),
                *(
                    ("", "pods", verb, pod)
                    for verb in ("get", "watch")
                    for pod in objects.ROUTER_PODS
                ),
            },
        )
        binding = self.of(self.pool, "RoleBinding", PICKER)
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": PICKER}])
        [container] = self.of(self.pool, "Deployment", PICKER)["spec"]["template"]["spec"][
            "containers"
        ]
        command = container["command"]
        self.assertEqual(command[:4], ["python3", "-I", "-m", "narwhal.gateway.cli"])
        self.assertEqual(command[command.index("--lease") + 1], objects.ROUTER_LEASE)
        pods = [command[i + 1] for i, word in enumerate(command) if word == "--pod"]
        self.assertEqual(pods, list(objects.ROUTER_PODS))
        self.assertEqual(command[command.index("--router-port") + 1], str(objects.ROUTER_PORT))
        # A request waits out the takeover window HAProxy holds one for.
        self.assertEqual(command[command.index("--hold-seconds") + 1], "10")

    def test_the_controller_holds_the_routers_to_the_pickers_margin(self):
        def settings(documents):
            config = self.of(documents, "ConfigMap", "fleet-controller")
            return json.loads(config["data"]["controller.json"])

        [container] = self.of(self.pool, "Deployment", PICKER)["spec"]["template"]["spec"][
            "containers"
        ]
        command = container["command"]
        margin = command[command.index("--lease-safety-margin") + 1]
        self.assertEqual(settings(self.pool)["pickerLeaseSafetyMargin"], float(margin))
        values = chart_fixtures.gateway("inferencePool")
        values["gateway"]["endpointPicker"] = {"leaseSafetyMargin": 2.5}
        self.assertEqual(settings(self.render(values))["pickerLeaseSafetyMargin"], 2.5)
        # Without a picker, no margin binds the routers.
        self.assertNotIn("pickerLeaseSafetyMargin", settings(self.route))

    def test_the_picker_runs_non_root_read_only_and_without_a_credential(self):
        template = self.of(self.pool, "Deployment", PICKER)["spec"]["template"]
        spec = template["spec"]
        self.assertEqual(spec["serviceAccountName"], PICKER)
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertTrue(spec["securityContext"]["runAsNonRoot"])
        self.assertNotEqual(spec["securityContext"]["runAsUser"], 0)
        [container] = spec["containers"]
        self.assertEqual(
            container["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
        )
        self.assertEqual(container["image"], chart_fixtures.values()["images"]["narwhal"])
        # No engine key, control token or other Secret, and no volume of the fleet: only the
        # projected ServiceAccount token.
        self.assertNotIn("env", container)
        self.assertNotIn("envFrom", container)
        [volume] = spec["volumes"]
        sources = [next(iter(source)) for source in volume["projected"]["sources"]]
        self.assertEqual(sources, ["serviceAccountToken", "configMap", "downwardAPI"])
        for word in ('"secret":', "secretKeyRef", "persistentVolumeClaim"):
            self.assertNotIn(word, json.dumps(spec))
        self.assertEqual(container["readinessProbe"]["grpc"]["service"], "readiness")
        self.assertEqual(container["livenessProbe"]["grpc"]["service"], "liveness")

    def test_only_the_gateway_reaches_the_picker_and_the_routers(self):
        policy = self.of(self.pool, "NetworkPolicy", PICKER)["spec"]
        self.assertEqual(policy["policyTypes"], ["Ingress"])
        grpc, metrics = policy["ingress"]
        self.assertEqual(grpc["from"], chart_fixtures.GATEWAY_PEERS)
        self.assertEqual(grpc["ports"], [{"protocol": "TCP", "port": 9002}])
        self.assertEqual(
            [
                p["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
                for p in metrics["from"]
            ],
            ["prometheus"],
        )
        self.assertEqual(metrics["ports"], [{"protocol": "TCP", "port": 9090}])
        routers = self.of(self.pool, "NetworkPolicy", "fleet-routers")["spec"]["ingress"][0]
        self.assertEqual(routers["from"][-1], chart_fixtures.GATEWAY_PEERS[0])
        self.assertEqual(routers["ports"], [{"protocol": "TCP", "port": objects.ROUTER_PORT}])

    def test_the_clusters_prometheus_scrapes_the_picker(self):
        self.assertNotIn("PodMonitor", {d["kind"] for d in self.pool})
        values = chart_fixtures.gateway("inferencePool", chart_fixtures.cluster_monitoring())
        documents = self.render(values)
        monitor = self.of(documents, "PodMonitor", PICKER)
        self.assertEqual(monitor["metadata"]["labels"]["release"], "kube-prometheus-stack")
        deployment = self.of(documents, "Deployment", PICKER)
        self.assertLessEqual(
            monitor["spec"]["selector"]["matchLabels"].items(),
            deployment["spec"]["template"]["metadata"]["labels"].items(),
        )
        [endpoint] = monitor["spec"]["podMetricsEndpoints"]
        self.assertEqual((endpoint["port"], endpoint["path"]), ("metrics", "/metrics"))
        self.assertIn({"targetLabel": "fleet", "replacement": "fleet"}, endpoint["relabelings"])
        # Only the peers in networkPolicy.monitoring reach the metrics then.
        policy = self.of(documents, "NetworkPolicy", PICKER)["spec"]
        self.assertEqual(len(policy["ingress"]), 1)

    def test_model_name_headers_join_every_match(self):
        header = {"name": "X-Gateway-Model-Name", "value": "example-model"}
        documents = self.render(chart_fixtures.gateway("inferencePool", headers=[header]))
        [rule] = self.of(documents, "HTTPRoute")["spec"]["rules"]
        for match in rule["matches"]:
            self.assertEqual(match["headers"], [header])

    def test_gateway_values_that_cannot_work_are_refused(self):
        cases = {
            "parentRefs": chart_fixtures.gateway("httpRoute", parentRefs=[]),
            "gateway.peers": chart_fixtures.gateway("inferencePool", peers=[]),
            "mode": chart_fixtures.gateway("ingress"),
            "endpointPicker": chart_fixtures.gateway(
                "inferencePool", endpointPicker={"replicas": 0, "leaseSafetyMargin": 1}
            ),
        }
        for message, values in cases.items():
            with self.subTest(message):
                result = self.helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        # Without NetworkPolicies, the picker needs no peers.
        values = chart_fixtures.gateway("inferencePool", peers=[])
        values["networkPolicy"] = {"enabled": False}
        documents = self.render(values)
        self.assertNotIn("NetworkPolicy", {d["kind"] for d in documents})
        self.of(documents, "Deployment", PICKER)

    def test_every_pod_template_is_pinned_and_confined(self):
        values = copy.deepcopy(chart_fixtures.gateway("inferencePool"))
        for workload, template in pod_templates(self.render(values)):
            with self.subTest(workload):
                for container in template["spec"]["containers"]:
                    self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
