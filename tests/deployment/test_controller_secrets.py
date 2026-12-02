"""The secrets, Grafana admin, release images and engine keys the fleet controller manages."""

import base64
import copy
import json
import threading
import time
from typing import ClassVar
from unittest.mock import patch

from narwhal.deployment.kubernetes import inputs as kubernetes_inputs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes.controller import controller as fleet_controller
from narwhal.deployment.kubernetes.controller import grafana as controller_grafana
from narwhal.deployment.kubernetes.controller import settings as controller_settings
from narwhal.deployment.kubernetes.controller.reconcile import VALIDATING_ADMISSION_POLICY_BINDING
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests.deployment import kubernetes_cluster
from tests.deployment.controllers import (
    POLICY,
    ControllerTest,
    Crash,
    store_kind,
)
from tests.deployment.kubernetes_cluster import (
    DEPLOYMENT,
    JOB,
    NAMESPACE,
    NARWHAL_IMAGE,
    POD,
    SECRET_KIND,
    ApiError,
    entry_of,
)
from tools.maintenance import fake_cluster, fake_release


class GrafanaAdminTests(ControllerTest):
    ADMIN: ClassVar[dict[str, str]] = {
        "secretName": "grafana-admin",
        "userKey": "user",
        "passwordKey": "password",
        "owner": "grafana",
    }

    def setUp(self):
        super().setUp()
        self.settings = Settings.of({**self.settings.values, "grafanaAdmin": dict(self.ADMIN)})

    def grafana(self) -> dict:
        return self.store.create(
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {
                    "name": "grafana",
                    "namespace": NAMESPACE,
                    "labels": {
                        "app.kubernetes.io/name": "narwhal",
                        "app.kubernetes.io/instance": "fleet",
                        "app.kubernetes.io/component": "grafana",
                        "app.kubernetes.io/managed-by": "Helm",
                    },
                },
                "spec": {
                    "selector": {"matchLabels": {"app.kubernetes.io/component": "grafana"}},
                    "template": {
                        "metadata": {"labels": {"app.kubernetes.io/component": "grafana"}},
                        "spec": {"containers": [{"name": "grafana", "image": "grafana"}]},
                    },
                },
            },
            field_manager="helm",
        )

    def secret(self) -> dict | None:
        try:
            return self.store.get(SECRET_KIND, NAMESPACE, "grafana-admin")
        except ApiError:
            return None

    def login(self) -> dict[str, str]:
        secret = self.secret()
        assert secret is not None
        if "stringData" in secret:
            return dict(secret["stringData"])
        return {k: base64.b64decode(v).decode() for k, v in secret["data"].items()}

    def test_the_holder_creates_the_login_once_owned_by_grafana(self):
        grafana = self.grafana()
        controller = self.leader()
        self.work(controller)
        secret = self.secret()
        assert secret is not None
        self.assertEqual(
            secret["metadata"]["ownerReferences"],
            [
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": "grafana",
                    "uid": grafana["metadata"]["uid"],
                }
            ],
        )
        self.assertEqual(
            secret["metadata"]["labels"],
            {
                "app.kubernetes.io/name": "narwhal",
                "app.kubernetes.io/instance": "fleet",
                "app.kubernetes.io/component": "grafana",
                "app.kubernetes.io/managed-by": objects.MANAGER,
            },
        )
        login = self.login()
        self.assertEqual(set(login), {"user", "password"})
        self.assertEqual(login["user"], "admin")
        self.assertGreaterEqual(len(login["password"]), 32)
        self.assertTrue(controller.grafana.make_grafana_admin())
        self.assertEqual(self.login(), login)

    def test_two_logins_differ(self):
        self.grafana()
        first = self.leader()
        self.assertTrue(first.grafana.make_grafana_admin())
        password = self.login()["password"]
        self.store.delete(SECRET_KIND, NAMESPACE, "grafana-admin")
        self.assertTrue(first.grafana.make_grafana_admin())
        self.assertNotEqual(self.login()["password"], password)

    def test_a_login_deleted_while_the_fleet_runs_is_made_again_within_a_minute(self):
        self.grafana()
        controller = self.leader()
        self.work(controller)
        password = self.login()["password"]
        self.store.delete(SECRET_KIND, NAMESPACE, "grafana-admin")
        controller.grafana.grafana_admin_once()
        self.assertIsNone(self.secret())
        self.store.clock.advance(controller_grafana.GRAFANA_ADMIN_SECONDS)
        controller.grafana.grafana_admin_once()
        self.assertNotEqual(self.login()["password"], password)
        self.store.delete(DEPLOYMENT, NAMESPACE, "grafana")
        self.store.settle()
        self.assertIsNone(self.secret())
        grafana = self.grafana()
        self.store.clock.advance(controller_grafana.GRAFANA_ADMIN_SECONDS)
        controller.grafana.grafana_admin_once()
        secret = self.secret()
        assert secret is not None
        self.assertEqual(
            [r["uid"] for r in secret["metadata"]["ownerReferences"]], [grafana["metadata"]["uid"]]
        )

    def test_a_login_deleted_while_a_pass_runs_is_made_again_within_a_minute(self):
        self.grafana()
        controller = self.leader()
        self.work(controller)
        password = self.login()["password"]
        running, ended = threading.Event(), threading.Event()
        release, stop = threading.Event(), threading.Event()

        def reconcile(object_key: str) -> None:
            running.set()
            release.wait(30)
            ended.set()

        threads = [t for t in controller.threads(stop) if t.name in ("worker", "grafana-admin")]
        self.assertEqual(len(threads), 2)
        with patch.object(controller.reconciler, "reconcile", side_effect=reconcile):
            controller.queue.add(f"{NAMESPACE}/{fleet_resource.NAME}")
            for thread in threads:
                thread.start()
            try:
                self.assertTrue(running.wait(10))
                self.store.delete(SECRET_KIND, NAMESPACE, "grafana-admin")
                self.store.clock.advance(controller_grafana.GRAFANA_ADMIN_SECONDS)
                deadline = time.monotonic() + 10
                while self.secret() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(ended.is_set())
                self.assertNotEqual(self.login()["password"], password)
            finally:
                stop.set()
                release.set()
                for thread in threads:
                    thread.join(10)

    def test_a_secret_someone_made_stays_as_it_is(self):
        self.grafana()
        self.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "grafana-admin", "namespace": NAMESPACE},
                "stringData": {"user": "site", "password": "kept"},
            }
        )
        self.assertTrue(self.leader().grafana.make_grafana_admin())
        self.assertEqual(self.login(), {"user": "site", "password": "kept"})

    def test_without_grafana_the_controller_waits_and_creates_nothing(self):
        controller = self.leader()
        self.work(controller)
        self.assertIsNone(self.secret())
        self.grafana()
        controller.grafana.grafana_admin_once()
        self.assertEqual(self.login()["user"], "admin")

    def test_without_the_setting_the_controller_writes_no_secret(self):
        self.settings = Settings.of({**self.settings.values, "grafanaAdmin": None})
        self.grafana()
        self.work(self.leader())
        self.assertIsNone(self.secret())

    def test_the_setting_must_name_a_secret_two_keys_and_an_owner(self):
        cases = {
            "missing owner": {k: v for k, v in self.ADMIN.items() if k != "owner"},
            "same keys": {**self.ADMIN, "passwordKey": "user"},
            "bad name": {**self.ADMIN, "secretName": "Grafana Admin"},
            "bad key": {**self.ADMIN, "userKey": "a/b"},
            "extra": {**self.ADMIN, "namespace": "other"},
        }
        for name, admin in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "grafanaAdmin"):
                Settings.of({**self.settings.values, "grafanaAdmin": admin})


SECRET_POLICY = POLICY + controller_settings.SECRET_POLICY_SUFFIX


class GeneratedSecretTests(ControllerTest):
    def setUp(self):
        super().setUp()
        self.install_policy(SECRET_POLICY)
        self.edit({"controlTokenSecret": None, "engines": {"apiKeySecret": None}})
        self.rig.secret = dict(fleet_resource.ENGINE_KEY_SECRET)
        self.rig.control_secret = dict(fleet_resource.ROUTER_TOKEN_SECRET)

    def secret(self, name: str) -> dict | None:
        try:
            return self.store.get(SECRET_KIND, NAMESPACE, name)
        except ApiError:
            return None

    def plant(self, name: str, owners: list[dict] | None = None) -> None:
        metadata: dict = {"name": name, "namespace": NAMESPACE}
        if owners is not None:
            metadata["ownerReferences"] = owners
        self.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": metadata,
                "type": "Opaque",
                "data": {"token": base64.b64encode(b"0" * 64).decode()},
            }
        )

    def test_the_fleet_runs_with_secrets_it_owns(self):
        since = len(self.rig.requests)
        controller = self.ready()
        owner = objects.Owner.of(self.fleet())
        values = {}
        for generated in fleet_resource.GENERATED_SECRETS:
            secret = self.secret(generated["name"])
            self.assertIsNotNone(secret, generated["name"])
            self.assertTrue(objects.controlled(owner, secret))
            self.assertEqual((secret["type"], secret["immutable"]), ("Opaque", True))
            value = base64.b64decode(secret["data"][generated["key"]]).decode()
            self.assertRegex(value, r"^[0-9a-f]{64}$")
            values[generated["name"]] = value
        self.assertNotEqual(*values.values())
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(
            token["valueFrom"]["secretKeyRef"], dict(fleet_resource.ROUTER_TOKEN_SECRET)
        )
        verbs = {(verb, resource) for verb, _, resource in self.rig.requests[since:]}
        self.assertEqual(
            {verb for verb, resource in verbs if resource == "secrets"}, {"get", "create"}
        )
        creates = [r for r in self.rig.requests[since:] if r[0] == "create" and r[2] == "secrets"]
        self.assertEqual(len(creates), 2)
        self.annotate({fleet_resource.REQUESTED_AT: "again"})
        since = len(self.rig.requests)
        self.ready(controller)
        self.assertFalse(
            [r for r in self.rig.requests[since:] if r[0] == "create" and r[2] == "secrets"]
        )
        for name, value in values.items():
            secret = self.secret(name)
            key = next(iter(secret["data"]))
            self.assertEqual(base64.b64decode(secret["data"][key]).decode(), value)

    def test_a_secret_the_fleet_does_not_own_stalls_it(self):
        name = fleet_resource.ROUTER_TOKEN_SECRET["name"]
        self.plant(name)
        controller = self.leader()
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "SecretNotOwned"))
        self.assertIn(f"the Secret {name} exists and the fleet does not own it", stalled["message"])
        self.assertIn("spec.controlTokenSecret", stalled["message"])
        self.assertEqual(self.rig.workloads, [])
        self.assertEqual(self.rig.jobs, {})
        self.store.remove(SECRET_KIND, NAMESPACE, name)
        self.annotate({fleet_resource.REQUESTED_AT: "again"})
        self.ready(controller)
        self.assertTrue(objects.controlled(objects.Owner.of(self.fleet()), self.secret(name)))

    def test_an_earlier_fleets_secret_holds_the_pass_until_it_is_collected(self):
        name = fleet_resource.ENGINE_KEY_SECRET["name"]
        earlier = {
            **objects.Owner.of(self.fleet()).reference(),
            "uid": "0" * 8 + "-0000-4000-8000-" + "0" * 12,
        }
        with patch.object(self.store, "_collect", lambda: None):
            self.plant(name, [earlier])
            controller = self.leader()
            controller.elect()
            controller.pump()
            controller.work_once()
        self.assertNotEqual(self.condition(fleet_resource.STALLED).get("status"), "True")
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual((reconciling["status"], reconciling["reason"]), ("True", "Retrying"))
        self.assertIn("belongs to an earlier NarwhalFleet", reconciling["message"])
        self.assertEqual(self.rig.jobs, {})
        self.store.clock.advance(60)
        self.ready(controller)
        self.assertTrue(objects.controlled(objects.Owner.of(self.fleet()), self.secret(name)))

    def test_nothing_is_generated_without_the_secret_policy(self):
        self.store.remove(store_kind(VALIDATING_ADMISSION_POLICY_BINDING), None, SECRET_POLICY)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "AdmissionPolicyMissing"))
        self.assertIn(SECRET_POLICY, stalled["message"])
        for generated in fleet_resource.GENERATED_SECRETS:
            self.assertIsNone(self.secret(generated["name"]))

    def test_a_fleet_that_names_its_secrets_needs_no_secret_policy(self):
        self.store.remove(store_kind(VALIDATING_ADMISSION_POLICY_BINDING), None, SECRET_POLICY)
        self.rig.control_secret = {
            "name": fake_cluster.CONTROL_SECRET_NAME,
            "key": fake_cluster.CONTROL_SECRET_KEY,
        }
        self.rig.secret = {
            "name": kubernetes_cluster.SECRET_NAME,
            "key": kubernetes_cluster.SECRET_KEY,
        }
        self.edit(
            {
                "controlTokenSecret": dict(self.rig.control_secret),
                "engines": {"apiKeySecret": dict(self.rig.secret)},
            }
        )
        self.ready()
        for generated in fleet_resource.GENERATED_SECRETS:
            self.assertIsNone(self.secret(generated["name"]))


class ReleaseImageTests(ControllerTest):
    HAPROXY = "registry.example/release-haproxy@sha256:" + "1" * 64
    HOST = "registry.example/release-host@sha256:" + "2" * 64
    ENGINE = "registry.example/release-engine@sha256:" + "3" * 64

    def manifest(self, **images: str) -> bytes:
        backend = kubernetes_inputs.engine_backend_name(self.rig.env)
        references = {
            "narwhal": "ghcr.io/athrael-soju/narwhal@"
            + kubernetes_rollout.image_digest(NARWHAL_IMAGE),
            "narwhal-host": self.HOST,
            **release_manifest.UPSTREAM,
            "haproxy": self.HAPROXY,
            **images,
        }
        document = fake_release.document("1.2.3")
        document["images"] = {
            name: fake_release.entry(reference) for name, reference in references.items()
        }
        document["engines"] = {backend: fake_release.entry(self.ENGINE)}
        return fake_release.encode(document)

    def pinned(self, data: bytes, settings: dict | None = None) -> dict:
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["release"] = fake_release.fleet(data)["spec"]["release"]
        fleet["spec"]["images"] = {}
        del fleet["spec"]["engines"]["image"]
        found = {**self.rig.settings, "releaseManifest": data.decode(), **(settings or {})}
        return kubernetes_rollout.settings_env(fleet, found)

    def test_every_pod_runs_an_image_of_the_pinned_release(self):
        data = self.manifest()
        self.settings = Settings.of(
            {**self.rig.settings, "admissionPolicy": POLICY, "releaseManifest": data.decode()}
        )
        release = fake_release.fleet(data)["spec"]["release"]
        self.edit({"release": release, "images": None, "engines": {"image": None}})
        self.ready()
        templates = [
            (obj.get("spec") or {}).get("template", {}).get("spec") or {}
            for obj in self.rig.workloads
        ]
        templates += [pod.get("spec") or {} for pod in self.store.live(POD, NAMESPACE)]
        used = {
            container["image"]
            for spec in templates
            for key in ("initContainers", "containers")
            for container in spec.get(key) or []
        }
        self.assertEqual(used, {NARWHAL_IMAGE, self.HAPROXY, self.HOST, self.ENGINE})

    def test_an_image_the_fleet_names_overrides_the_release(self):
        data = self.manifest()
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["release"] = fake_release.fleet(data)["spec"]["release"]
        env = kubernetes_rollout.settings_env(
            fleet, {**self.rig.settings, "releaseManifest": data.decode()}
        )
        images = fleet["spec"]["images"]
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], images["haproxy"])
        self.assertEqual(env[fleet_resource.FABRIC_IMAGE_ENV], images["host"])
        self.assertEqual(env["NARWHAL_ENGINE_IMAGE"], fleet["spec"]["engines"]["image"])
        env = self.pinned(data)
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], self.HAPROXY)
        self.assertEqual(env[fleet_resource.FABRIC_IMAGE_ENV], self.HOST)
        self.assertEqual(env["NARWHAL_ENGINE_IMAGE"], self.ENGINE)

    def test_the_release_replaces_the_charts_images_for_those_the_fleet_names_none_of(self):
        chart = "registry.example/chart@sha256:" + "4" * 64
        env = self.pinned(
            self.manifest(),
            {"haproxyImage": chart, "hostImage": chart, "engineImages": {"vllm": chart}},
        )
        self.assertNotIn(chart, env.values())

    def test_a_release_the_chart_does_not_carry_is_refused(self):
        data = self.manifest()
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["release"] = fake_release.fleet(data)["spec"]["release"]
        for settings, message in (
            ({}, "carries no release manifest; install it with --set-file releaseManifest="),
            (
                {"releaseManifest": self.manifest(haproxy=self.HOST).decode()},
                "the release manifest's SHA-256 is",
            ),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                kubernetes_rollout.settings_env(fleet, {**self.rig.settings, **settings})

    def test_a_chart_that_runs_another_releases_images_is_refused(self):
        other = "registry.example/other@sha256:" + "5" * 64
        for name, value in (
            ("narwhal", "images.narwhal"),
            ("prometheus", "monitoring.prometheus.image"),
            ("grafana", "monitoring.grafana.image"),
        ):
            data = self.manifest(**{name: other})
            with (
                self.subTest(image=name),
                self.assertRaisesRegex(
                    ValueError, f"names the {name} image sha256:5+, but the narwhal chart's {value}"
                ),
            ):
                self.pinned(
                    data,
                    {
                        "prometheusImage": release_manifest.UPSTREAM["prometheus"],
                        "grafanaImage": release_manifest.UPSTREAM["grafana"],
                    },
                )

    def test_a_malformed_release_manifest_refuses_only_the_fleets_that_pin_a_release(self):
        values = {**self.rig.settings, "admissionPolicy": POLICY, "releaseManifest": "{"}
        with self.assertLogs("narwhal.kubernetes_controller", "WARNING") as logged:
            self.settings = Settings.of(values)
        [line] = [record.getMessage() for record in logged.records]
        self.assertIn("releaseManifest: the release manifest is not", line)
        self.assertIn("a fleet that sets spec.release is refused", line)
        controller = self.ready()
        release = fake_release.fleet(self.manifest())["spec"]["release"]
        self.edit({"release": release})
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"), stalled)
        self.assertIn("spec.release: the release manifest's SHA-256 is", stalled["message"])
        with self.assertRaisesRegex(ValueError, "releaseManifest must hold a release manifest"):
            Settings.of({**values, "releaseManifest": 3})

    def test_a_fleet_with_a_release_the_chart_does_not_carry_stalls(self):
        release = fake_release.fleet(self.manifest())["spec"]["release"]
        self.edit({"release": release})
        self.work(self.leader())
        self.assertEqual(self.condition(fleet_resource.STALLED).get("reason"), "InputRefused")
        self.assertIn(
            "carries no release manifest", self.condition(fleet_resource.STALLED)["message"]
        )


class KeyCheckTests(ControllerTest):
    def key_checks(self, since: int = 0) -> list[dict]:
        return [e for e in self.rig.created[since:] if e["kind"] == "key-check"]

    def test_the_key_is_checked_after_an_edit_or_a_request_or_once_a_period(self):
        controller = self.ready()
        self.assertEqual(len(self.key_checks()), 1)
        created = len(self.rig.created)
        for _ in range(3):
            self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
            controller.informer.resync()
            self.work(controller)
        self.assertEqual(self.key_checks(created), [])
        self.store.clock.advance(self.settings.key_check_period)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)
        created = len(self.rig.created)
        self.annotate({fleet_resource.REQUESTED_AT: "2026-11-28T11:00:00Z"})
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)
        created = len(self.rig.created)
        self.edit({"slo": {"ttftS": "5"}})
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)

    def test_the_period_comes_from_the_settings(self):
        self.settings = Settings.of(
            {**self.rig.settings, "admissionPolicy": POLICY, "keyCheckPeriodSeconds": 30}
        )
        controller = self.ready()
        created = len(self.rig.created)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)

    def test_a_key_checks_log_and_kept_files_go_once_read(self):
        def keep(obj: dict, old: dict | None) -> None:
            labels = obj["metadata"].get("labels") or {}
            if old is None and labels.get(fleet_resource.GATE_LABEL) == "key-check":
                entry = entry_of(obj)
                kept = self.state / entry["keep"]
                kept.mkdir(parents=True)
                (kept / "log").write_text("kept\n")

        self.store.validators[JOB].append(keep)
        controller = self.ready()
        self.store.clock.advance(self.settings.key_check_period)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(len(self.key_checks()), 2)
        kept = self.state / "deploy" / "key-check"
        self.assertTrue(kept.is_dir())
        self.assertEqual(list(kept.iterdir()), [])
        self.assertEqual(list((self.directory() / "live").rglob("*.log")), [])

    def test_a_key_check_a_stopped_controller_left_is_deleted_not_adopted(self):
        ttl = fleet_controller.LEASE_SECONDS
        first = self.ready(self.leader("controller-a", ttl=ttl))
        self.store.clock.advance(self.settings.key_check_period)
        first.informer.resync()
        self.rig.hold = {"key-check"}

        def crash() -> None:
            if self.held("key-check"):
                raise Crash

        self.rig.on_tick = crash
        with (
            patch.object(kubernetes_target.KubernetesDeployment, "remove"),
            self.assertRaises(Crash),
        ):
            self.work(first)
        self.rig.on_tick = None
        [name] = {e["name"] for e in self.key_checks()}
        self.assertIsNotNone(self.store.get(JOB, NAMESPACE, name))
        second = self.controller("controller-b", ttl=ttl)
        second.elect()
        self.store.clock.advance(ttl)
        self.rig.hold = set()
        self.ready(second)
        self.assertEqual(len(self.key_checks()), 3)
        deletes = [d for d in self.store.deletes if d.name == name and d.kind == "Job"]
        self.assertTrue(deletes and all(d.propagation == "Background" for d in deletes))
        self.rig.settle()
        self.assertEqual(self.rig.live_jobs(), [])


class WeakKeyTests(ControllerTest):
    def test_a_weak_key_stalls_the_fleet_until_a_request_after_the_fix(self):
        self.rig.set_key("short-key")
        controller = self.leader()
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"))
        self.assertIn(
            f"the key {kubernetes_cluster.SECRET_KEY} of the Secret "
            f"{kubernetes_cluster.SECRET_NAME} holds fewer than 32 random bytes",
            stalled["message"],
        )
        self.assertNotIn("short-key", json.dumps(self.status()))
        self.assertEqual(self.rig.kinds, ["key-check"])
        self.store.clock.advance(self.settings.key_check_period)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.rig.kinds, ["key-check"])
        self.rig.set_key("ab" * 32)
        self.annotate({fleet_resource.REQUESTED_AT: "2026-11-28T11:00:00Z"})
        self.ready(controller)
