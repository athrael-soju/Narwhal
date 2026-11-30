"""The fleet file both targets read: its SSH section, its secrets file, the refusal of an
`.env`, the converter from one, and the router settings it carries."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from narwhal.config import FleetConfig
from narwhal.deployment import (
    deploy,
    fleet_convert,
    fleet_resource,
    fleet_spec,
    kubernetes_cli,
    release_manifest,
    router_settings,
)
from narwhal.deployment.deploy import InputError
from narwhal.deployment.deploy_init import secrets_path
from narwhal.deployment.hosts import write_private
from narwhal.dev import cli
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN
from tests.deployment import fleet_files, fleet_fixtures, test_release_manifest
from tests.deployment.deploy_hosts import environment


def resolve(field: str) -> dict:
    """The schema node of a field the mapping names, such as `spec.engines.nodes[].node`."""
    node = fleet_resource.SCHEMA
    for name in re.findall(r"[A-Za-z0-9]+|\[\]", field):
        node = node["items"] if name == "[]" else node["properties"][name]
    return node


class Mapping(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.env = environment(self.root)

    def test_every_field_the_mapping_names_is_in_the_schema(self):
        for row in fleet_spec.MAPPING:
            fields = re.findall(r"\bspec\.[A-Za-z0-9.\[\]<>=-]+", row.field)
            for field in fields:
                field = re.sub(r"\[[^\]]*\]", "[]", field).replace("<stage>", "profile")
                with self.subTest(row=row.shown, field=field):
                    resolve(field.rstrip("."))

    def test_every_variable_of_the_env_has_a_row(self):
        for name in self.env:
            with self.subTest(name):
                self.assertIsNotNone(fleet_spec.replacement(name))

    def test_each_retired_variable_names_its_field(self):
        problems = fleet_spec.retired(
            {
                "NARWHAL_TTFT_S": "4",
                "NARWHAL_NODE_2_SSH": "deploy@h2",
                "NARWHAL_NODE_2_FABRIC_INTERFACE": "fabric1",
                "NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS": "60",
                "NARWHAL_ENGINE_BACKEND": "vllm",
                "NARWHAL_KUBECTL": "kubectl",
            }
        )
        self.assertEqual(
            problems,
            [
                "NARWHAL_ENGINE_BACKEND is retired: set the spec.engines.launch entry "
                "NARWHAL_ENGINE_BACKEND",
                "NARWHAL_NODE_2_FABRIC_INTERFACE is retired: set "
                "spec.engines.nodes[1].fabricInterface",
                "NARWHAL_NODE_2_SSH is retired: set spec.ssh.hosts[].destination, of the host "
                "spec.engines.nodes[1].node names",
                "NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS is retired: set "
                "spec.timeouts.stages.profile",
                "NARWHAL_TTFT_S is retired: set spec.slo.ttftS",
            ],
        )

    def test_a_message_names_fields_not_variables(self):
        self.assertEqual(
            fleet_spec.terms("set NARWHAL_TTFT_S to a positive number"),
            "set spec.slo.ttftS to a positive number",
        )
        self.assertEqual(fleet_spec.terms("NARWHAL_KUBECTL is unset"), "NARWHAL_KUBECTL is unset")

    def test_a_named_launch_entry_is_not_named_twice(self):
        # A placeholder refusal already names the entry, as fleet_resource.fleet_terms keeps it.
        named = "spec.engines.launch entry NARWHAL_TRANSFER_DEVICES still holds CHANGE-ME"
        self.assertEqual(fleet_spec.terms(named), named)
        self.assertEqual(
            fleet_spec.terms("set NARWHAL_TRANSFER_DEVICES"),
            "set the spec.engines.launch entry NARWHAL_TRANSFER_DEVICES",
        )

    def test_the_workstation_keeps_only_its_own_variables(self):
        kept = fleet_spec.workstation(
            {"PATH": "/bin", "NARWHAL_KUBECTL": "kubectl", "NARWHAL_TTFT_S": "4"}
        )
        self.assertEqual(kept, {"PATH": "/bin", "NARWHAL_KUBECTL": "kubectl"})


class Conversion(unittest.TestCase):
    """A converted `.env` gives the stages the variables it gave, so a migrated fleet reruns
    no stage."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.env = environment(self.root)
        self.env["NARWHAL_ENGINE_KEY"] = "engine-key-value"
        self.env["NARWHAL_NODE_1_SSH_PASSWORD"] = "host-password"

    def test_a_converted_env_gives_back_its_inputs_and_digests(self):
        converted = fleet_convert.convert(self.env, secrets_file="fleet-secrets.yaml")
        self.assertEqual(converted.notes, [])
        given = fleet_spec.ssh_env(converted.fleet, converted.secrets)
        self.assertEqual(given, self.env)
        before, after = deploy.inputs(self.env), deploy.inputs(given)
        self.assertEqual(
            {name: fact.digest for name, fact in before.items()},
            {name: fact.digest for name, fact in after.items()},
        )

    def test_the_fleet_file_holds_no_secret(self):
        converted = fleet_convert.convert(self.env)
        text = fleet_convert.dump(converted.fleet)
        for secret in (CONTROL_TOKEN, "engine-key-value", "host-password"):
            self.assertNotIn(secret, text)
        self.assertEqual(
            converted.secrets,
            {
                "routerToken": CONTROL_TOKEN,
                "engineKey": "engine-key-value",
                "sshPasswords": {"node-1": "host-password"},
            },
        )

    def test_a_model_source_converts_and_its_token_moves_to_the_secrets(self):
        self.env.update(
            NARWHAL_MODEL_SOURCE="hf://example/tiny",
            NARWHAL_MODEL_SOURCE_REVISION="a" * 40,
            NARWHAL_MODEL_SOURCE_TOKEN_ENV="HF_TOKEN",
            NARWHAL_MODEL_SOURCE_CACHE="/srv/cache",
            HF_TOKEN="hub-token-value",
        )
        converted = fleet_convert.convert(self.env)
        model = converted.fleet["spec"]["engines"]["model"]
        self.assertEqual(model["fetch"], {"source": "hf://example/tiny", "revision": "a" * 40})
        self.assertEqual(converted.fleet["spec"]["ssh"]["modelCache"], "/srv/cache")
        self.assertEqual(converted.secrets[fleet_spec.MODEL_TOKEN], "hub-token-value")
        self.assertNotIn("hub-token-value", fleet_convert.dump(converted.fleet))
        self.assertNotIn("hub-token-value", " ".join(converted.notes))
        given = fleet_spec.ssh_env(converted.fleet, converted.secrets)
        # The token reaches the stage outside every NARWHAL_ variable, so no digest holds it.
        self.assertEqual(given["NARWHAL_MODEL_SOURCE_TOKEN_ENV"], fleet_spec.MODEL_TOKEN_VARIABLE)
        self.assertEqual(given[fleet_spec.MODEL_TOKEN_VARIABLE], "hub-token-value")
        before, after = deploy.inputs(self.env), deploy.inputs(given)
        self.assertEqual(before["model"].digest, after["model"].digest)
        self.assertEqual(
            fleet_spec.retired({"NARWHAL_MODEL_SOURCE": "hf://x/y"}),
            ["NARWHAL_MODEL_SOURCE is retired: set spec.engines.model.fetch.source"],
        )

    def test_a_default_the_env_left_out_is_noted(self):
        for name in ("NARWHAL_ENGINE_PORT", "NARWHAL_ATTEST_PORT"):
            self.env.pop(name)
        notes = fleet_convert.convert(self.env).notes
        self.assertIn("NARWHAL_NODE_2_ENGINE_PORT takes its default, 8002", notes)
        self.assertIn("NARWHAL_NODE_1_ATTEST_PORT takes its default, 9001", notes)

    def test_the_release_converts_and_the_wheel_inputs_are_left_out(self):
        self.env.update(NARWHAL_WHEEL="dist/narwhal.whl", NARWHAL_REQUIREMENTS_SHA256="c" * 64)
        converted = fleet_convert.convert(self.env)
        self.assertEqual(
            converted.fleet["spec"]["release"],
            {
                "version": self.env["NARWHAL_RELEASE_VERSION"],
                "manifestSha256": self.env["NARWHAL_RELEASE_MANIFEST_SHA256"],
            },
        )
        self.assertNotIn("package", converted.fleet["spec"]["ssh"])
        reason = "the hosts run the release's images, which spec.release pins"
        for name in ("NARWHAL_WHEEL", "NARWHAL_REQUIREMENTS_SHA256"):
            self.assertIn(f"{name} left out: {reason}", converted.notes)

    def test_convert_env_prints_the_fleet_and_writes_the_secrets_privately(self):
        env_file = self.root / ".env"
        env_file.write_text("".join(f"{k}='{v}'\n" for k, v in sorted(self.env.items())))
        secrets = self.root / "fleet-secrets.yaml"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["deploy", "convert-env", str(env_file), "--secrets", str(secrets)])
        self.assertEqual(code, 0, err.getvalue())
        document = yaml.safe_load(out.getvalue())
        self.assertEqual(document["kind"], fleet_resource.KIND)
        self.assertEqual(document["spec"]["ssh"]["secretsFile"], str(secrets))
        self.assertNotIn(CONTROL_TOKEN, out.getvalue())
        self.assertEqual(stat.S_IMODE(secrets.stat().st_mode), 0o600)
        self.assertEqual(yaml.safe_load(secrets.read_text())["routerToken"], CONTROL_TOKEN)

    def test_convert_env_without_secrets_names_the_file_init_writes(self):
        env_file = self.root / ".env"
        env_file.write_text("".join(f"{k}='{v}'\n" for k, v in sorted(self.env.items())))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["deploy", "convert-env", str(env_file)])
        self.assertEqual(code, 0, err.getvalue())
        named = secrets_path(Path("config/fleet.yaml")).as_posix()
        self.assertEqual(named, "config/fleet-secrets.yaml")
        self.assertEqual(yaml.safe_load(out.getvalue())["spec"]["ssh"]["secretsFile"], named)
        self.assertIn(f"write them to {named} at mode 0600", err.getvalue())
        self.assertNotIn(CONTROL_TOKEN, out.getvalue() + err.getvalue())

    def test_a_kubernetes_env_converts_to_the_fleet_it_described(self):
        from tests.deployment.test_kubernetes_cli import workstation_env

        fleet = fleet_fixtures.fleet()
        converted = fleet_convert.convert(workstation_env(fleet), target="kubernetes")
        self.assertEqual(converted.secrets, {})
        self.assertNotIn("stopped", converted.fleet["spec"])
        self.assertEqual(fleet_spec.check_document(converted.fleet, target="kubernetes"), [])
        self.assertEqual(converted.fleet["spec"]["engines"], fleet["spec"]["engines"])

    def test_convert_env_names_an_unreadable_line(self):
        env_file = self.root / ".env"
        env_file.write_text("NARWHAL_TTFT_S='4\n")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(["deploy", "convert-env", str(env_file)])
        self.assertEqual(code, 2)
        self.assertIn(".env line 1", err.getvalue())


class Files(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.env = environment(self.root)
        path, _ = fleet_files.write(self.env, self.root / "files")
        self.path = path
        self.document = yaml.safe_load(path.read_text())

    def write(self, document: dict) -> Path:
        path = self.root / "edited.yaml"
        path.write_text(yaml.safe_dump(document))
        return path

    def test_the_file_loads_to_the_variables_of_the_env(self):
        loaded = fleet_spec.load(self.path, target="ssh")
        self.assertEqual(loaded.env, self.env)

    def release(self) -> tuple[dict, Path, bytes]:
        """The fleet without an HAProxy image, pinned to a manifest in a file beside it."""
        data = test_release_manifest.encode(test_release_manifest.document())
        manifest = self.root / release_manifest.FILE_NAME
        manifest.write_bytes(data)
        document = copy.deepcopy(self.document)
        del document["spec"]["images"]
        document["spec"]["release"] = {
            "version": "1.2.3",
            "manifestSha256": release_manifest.sha256(data),
        }
        return document, manifest, data

    def test_a_pinned_manifest_gives_the_images_the_fleet_leaves_out(self):
        document, manifest, _ = self.release()
        loaded = fleet_spec.load(
            self.write(document), target="ssh", manifest=True, release_file=manifest
        )
        assert loaded.release is not None
        self.assertEqual(loaded.release.version, "1.2.3")
        self.assertEqual(loaded.env["NARWHAL_HAPROXY_IMAGE"], release_manifest.HAPROXY_IMAGE)
        # Without the file, the pinned version is read from its release.
        fetched: list[str] = []

        def fetch(version: str) -> bytes:
            fetched.append(version)
            return manifest.read_bytes()

        fleet_spec.load(self.write(document), target="ssh", manifest=True, fetcher=fetch)
        self.assertEqual(fetched, ["1.2.3"])
        # The subcommands other than plan and run read no manifest.
        loaded = fleet_spec.load(self.write(document), target="ssh", fetcher=fetch)
        self.assertEqual(fetched, ["1.2.3"])
        self.assertIsNone(loaded.release)
        # SSH hosts run the release's HAProxy: a fleet's own pin bypasses the manifest.
        document["spec"]["images"] = {"haproxy": "haproxy@sha256:" + "e" * 64}
        with self.assertRaises(InputError) as caught:
            fleet_spec.load(
                self.write(document), target="ssh", manifest=True, release_file=manifest
            )
        self.assertIn(
            "spec.images.haproxy is haproxy@sha256:" + "e" * 64 + ", but release 1.2.3 pins "
            f"HAProxy {release_manifest.HAPROXY_IMAGE}; SSH hosts run the release's HAProxy, so "
            "remove spec.images.haproxy or pin the release that names it",
            caught.exception.problems,
        )
        document["spec"]["images"] = {"haproxy": release_manifest.HAPROXY_IMAGE}
        loaded = fleet_spec.load(
            self.write(document), target="ssh", manifest=True, release_file=manifest
        )
        self.assertEqual(loaded.env["NARWHAL_HAPROXY_IMAGE"], release_manifest.HAPROXY_IMAGE)

    def test_a_manifest_that_differs_from_the_pin_is_refused_by_field(self):
        document, manifest, data = self.release()
        manifest.write_bytes(data + b"\n")
        with self.assertRaises(InputError) as caught:
            fleet_spec.load(
                self.write(document), target="ssh", manifest=True, release_file=manifest
            )
        [problem] = caught.exception.problems
        self.assertTrue(problem.startswith("spec.release: the release manifest's SHA-256"))
        del document["spec"]["release"]
        with self.assertRaises(InputError) as caught:
            fleet_spec.load(
                self.write(document), target="ssh", manifest=True, release_file=manifest
            )
        self.assertIn(
            "set spec.release to the release whose manifest pins the images: SSH hosts run "
            "every step from its narwhal-host image",
            caught.exception.problems,
        )

    def test_without_a_release_the_build_s_own_haproxy_pin_applies(self):
        document = copy.deepcopy(self.document)
        del document["spec"]["images"]
        env = fleet_spec.load(self.write(document), target="ssh").env
        self.assertEqual(env["NARWHAL_HAPROXY_IMAGE"], release_manifest.HAPROXY_IMAGE)

    def refused_launch(self, name: str) -> list[str]:
        """The problems of the fleet with one more launch entry, `name`, set to a value."""
        document = copy.deepcopy(self.document)
        document["spec"]["engines"].setdefault("launch", []).append(
            {"name": name, "value": "http://10.0.0.9:9000"}
        )
        with self.assertRaises(InputError) as caught:
            fleet_spec.load(self.write(document), target="ssh")
        return [p for p in caught.exception.problems if p.startswith("spec.engines.launch:")]

    def test_a_launch_entry_may_not_set_a_variable_another_field_sets(self):
        # Every variable this fleet's other fields set, and every one a stage input other than
        # the launch policy reads, whether or not this fleet sets it.
        loaded = fleet_spec.load(self.path, target="ssh")
        launch = {item["name"] for item in self.document["spec"]["engines"].get("launch", [])}
        names = {n for n in loaded.env if n.startswith("NARWHAL_") and n not in launch}
        names |= set(deploy._claimed())
        names |= {
            "NARWHAL_WITNESS_SSH",
            "NARWHAL_WITNESS_URL",
            "NARWHAL_STANDBY_ROUTER_SSH",
            "NARWHAL_LOAD_BALANCER_SSH",
            "NARWHAL_TARGETS_URL",
            "NARWHAL_MODEL_SOURCE_CACHE",
        }
        for name in sorted(names):
            with self.subTest(name=name):
                [problem] = self.refused_launch(name)
                self.assertTrue(problem.startswith(f"spec.engines.launch: {name} is set by "))
        self.assertIn("spec.ssh.lease.path", self.refused_launch("NARWHAL_LEASE_PATH")[0])
        self.assertIn("spec.ssh.lease.witnessHost", self.refused_launch("NARWHAL_WITNESS_URL")[0])
        # The launch policy itself still loads.
        document = copy.deepcopy(self.document)
        document["spec"]["engines"]["launch"] = [{"name": "NARWHAL_NODE_2_GPU_IDS", "value": "1"}]
        env = fleet_spec.load(self.write(document), target="ssh").env
        self.assertEqual(env["NARWHAL_NODE_2_GPU_IDS"], "1")

    def test_an_env_file_is_refused_with_each_replacement(self):
        env_file = self.root / ".env"
        env_file.write_text("NARWHAL_TTFT_S=4\nexport NARWHAL_ROUTER_URL=http://x:8000\n")
        with self.assertRaises(fleet_spec.EnvFileRefused) as caught:
            fleet_spec.read_document(env_file)
        problems = caught.exception.problems
        self.assertIn("narwhal deploy convert-env", problems[0])
        self.assertEqual(
            list(problems[1:]),
            [
                "NARWHAL_ROUTER_URL is retired: set spec.ssh.router.url",
                "NARWHAL_TTFT_S is retired: set spec.slo.ttftS",
            ],
        )

    def test_an_unknown_or_missing_field_is_named(self):
        document = copy.deepcopy(self.document)
        document["spec"]["engines"]["colour"] = "blue"
        del document["spec"]["ssh"]["knownHosts"]
        problems = fleet_spec.check_document(document, target="ssh")
        self.assertIn("set spec.ssh.knownHosts", problems)
        self.assertTrue(any("spec.engines.colour" in p for p in problems), problems)
        del document["spec"]["ssh"]
        self.assertIn(
            "set spec.ssh: the hosts and the router",
            fleet_spec.check_document(document, target="ssh"),
        )

    def test_an_ssh_fleet_names_an_earlier_run_with_the_flag_not_the_spec(self):
        document = copy.deepcopy(self.document)
        document["spec"]["reuseFrom"] = "0f5c7f0e-7d1a-4f0a-9a43-1b2c3d4e5f60"
        self.assertTrue(
            any("--reuse-from" in p for p in fleet_spec.check_document(document, target="ssh"))
        )
        kubernetes = fleet_spec.check_document(document, target="kubernetes")
        self.assertFalse(any("reuseFrom" in p for p in kubernetes), kubernetes)

    def test_a_fleet_may_leave_both_slo_targets_to_fleet_limits_but_not_one(self):
        document = copy.deepcopy(self.document)
        del document["spec"]["slo"]
        for target in ("ssh", "kubernetes"):
            problems = fleet_spec.check_document(document, target=target)
            self.assertFalse(any("slo" in p for p in problems), problems)
        document["spec"]["slo"] = {"routerOverheadS": "0.1"}
        self.assertFalse(any("slo" in p for p in fleet_spec.check_document(document, target="ssh")))
        for kept in ("ttftS", "tpotS"):
            with self.subTest(kept=kept):
                document["spec"]["slo"] = {kept: "1"}
                self.assertIn(
                    "set both spec.slo.ttftS and spec.slo.tpotS, or neither",
                    fleet_spec.check_document(document, target="ssh"),
                )
        # The API server applies the same rule to a cluster's fleet.
        rule = fleet_resource.SCHEMA["properties"]["spec"]["properties"]["slo"][
            "x-kubernetes-validations"
        ]
        self.assertEqual(
            rule,
            [
                {
                    "rule": "has(self.ttftS) == has(self.tpotS)",
                    "message": "set both spec.slo.ttftS and spec.slo.tpotS, or neither",
                }
            ],
        )

    def test_the_secrets_file_must_be_private_and_hold_only_secrets(self):
        secrets = Path(self.document["spec"]["ssh"]["secretsFile"])
        self.assertEqual(fleet_spec.read_secrets(secrets)["routerToken"], CONTROL_TOKEN)
        secrets.chmod(0o640)
        with self.assertRaisesRegex(InputError, "chmod 600"):
            fleet_spec.read_secrets(secrets)
        secrets.chmod(0o600)
        link = self.root / "linked.secrets"
        link.symlink_to(secrets)
        with self.assertRaisesRegex(InputError, "not a regular file"):
            fleet_spec.read_secrets(link)
        other = self.root / "other.secrets"
        write_private(other, b"routerToken: x\napiToken: y\n")
        with self.assertRaisesRegex(InputError, "apiToken is no secret a fleet reads"):
            fleet_spec.read_secrets(other)

    def test_a_node_must_name_a_host_and_every_host_must_serve(self):
        secrets = fleet_spec.read_secrets(Path(self.document["spec"]["ssh"]["secretsFile"]))
        document = copy.deepcopy(self.document)
        document["spec"]["engines"]["nodes"][1]["node"] = "node-9"
        with self.assertRaisesRegex(InputError, "node-9"):
            fleet_spec.ssh_env(document, secrets)
        document = copy.deepcopy(self.document)
        document["spec"]["ssh"]["hosts"].append({"name": "spare", "destination": "deploy@h9"})
        with self.assertRaisesRegex(InputError, "spare"):
            fleet_spec.ssh_env(document, secrets)

    def lease_env(self, lease: dict | None, *hosts: dict) -> dict[str, str]:
        document = copy.deepcopy(self.document)
        ssh = document["spec"]["ssh"]
        ssh["hosts"] += list(hosts)
        if lease is None:
            del ssh["lease"]
        else:
            ssh["lease"] = lease
        secrets = fleet_spec.read_secrets(Path(ssh["secretsFile"]))
        return fleet_spec.ssh_env(document, secrets)

    def test_a_pair_without_a_lease_path_elects_through_a_witness(self):
        env = self.lease_env(None)
        # The witness shares the load balancer's host, and so its address.
        self.assertEqual(env["NARWHAL_WITNESS_URL"], "http://10.0.0.1:8470")
        self.assertNotIn("NARWHAL_LEASE_PATH", env)
        self.assertNotIn("NARWHAL_WITNESS_SSH", env)
        self.assertEqual(deploy.pair(env).lease, "witness")
        third = {"name": "arbiter", "destination": "ssh://deploy@10.0.0.3:2222"}
        env = self.lease_env({"kind": "witness", "witnessHost": "arbiter"}, third)
        self.assertEqual(env["NARWHAL_WITNESS_SSH"], "ssh://deploy@10.0.0.3:2222")
        self.assertEqual(env["NARWHAL_WITNESS_URL"], "http://10.0.0.3:8470")
        # Deploy names a host of its own role alone after that role.
        self.assertIn(
            "stops when node-1 (primary router, load balancer) or witness (witness) is lost",
            deploy.survival(env),
        )

    def test_a_lease_file_keeps_its_path_and_takes_no_witness(self):
        env = self.lease_env({"kind": "file", "path": "/srv/shared/lease.json"})
        self.assertEqual(env["NARWHAL_LEASE_PATH"], "/srv/shared/lease.json")
        self.assertNotIn("NARWHAL_WITNESS_URL", env)
        self.assertEqual(deploy.pair(env).lease, "file")
        with self.assertRaisesRegex(InputError, "witnessHost needs spec.ssh.lease.kind witness"):
            self.lease_env({"path": "/srv/shared/lease.json", "witnessHost": "node-2"})
        with self.assertRaisesRegex(InputError, "witnessHost names nowhere"):
            self.lease_env({"witnessHost": "nowhere"})

    def test_the_schema_refuses_a_lease_of_two_kinds(self):
        rules = {
            rule["message"]: rule["rule"]
            for rule in resolve("spec.ssh.lease")["x-kubernetes-validations"]
        }
        self.assertEqual(
            sorted(rules),
            [
                "a lease of kind file needs a path",
                "a witness lease takes no path",
                "witnessHost needs a witness lease",
            ],
        )
        self.assertEqual(resolve("spec.ssh.lease.kind")["enum"], ["witness", "file"])

    def test_a_short_fleet_takes_each_default(self):
        spec = self.document["spec"]
        short = {
            **self.document,
            "spec": {
                "engines": {
                    "image": spec["engines"]["image"],
                    "model": spec["engines"]["model"],
                    "nodes": [{"node": n["node"]} for n in spec["engines"]["nodes"]],
                    "fabricInterface": "fabric0",
                },
                "slo": {"ttftS": "4", "tpotS": "0.1"},
                "release": spec["release"],
                "ssh": {
                    name: spec["ssh"][name]
                    for name in (
                        "knownHosts",
                        "secretsFile",
                        "hosts",
                        "router",
                        "modelDir",
                        "runDir",
                    )
                },
            },
        }
        self.assertEqual(fleet_spec.check_document(short, target="ssh"), [])
        env = fleet_spec.ssh_env(short, fleet_spec.read_secrets(Path(spec["ssh"]["secretsFile"])))
        expected = {
            "NARWHAL_NODE_1_ENGINE_PORT": "8001",
            "NARWHAL_NODE_2_ENGINE_PORT": "8002",
            "NARWHAL_NODE_2_ATTEST_PORT": "9002",
            "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "5602",
            "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "20100-20199",
            "NARWHAL_ROUTER_OVERHEAD_S": "0.05",
            "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.1",
            "NARWHAL_PROFILE_WARMUP_REQUESTS": "2",
            "NARWHAL_CALIBRATION_SAMPLES": "100",
            "NARWHAL_FABRIC_HEADROOM": "1.25",
            "NARWHAL_FLEET_NAME": "default",
        }
        for name, value in expected.items():
            with self.subTest(name):
                self.assertEqual(env[name], value)
        self.assertNotIn("NARWHAL_STANDBY_ROUTER_SSH", env)


class Kubernetes(unittest.TestCase):
    def test_the_cluster_takes_the_file_as_written(self):
        document = fleet_fixtures.fleet()
        document["spec"]["ssh"] = fleet_fixtures.ssh_section()
        env = fleet_resource.spec_env(
            document, state_claim="state", policy=kubernetes_cli.permissive([document])
        )
        built = kubernetes_cli.prepare(document, env, until="router-start")
        self.assertEqual(built.fleet["spec"]["until"], "router-start")
        self.assertIs(built.fleet["spec"]["stopped"], False)
        self.assertEqual(built.fleet["spec"]["ssh"], document["spec"]["ssh"])
        self.assertEqual(built.dropped, ("spec.ssh",))
        with self.assertRaisesRegex(InputError, "no stage helm"):
            kubernetes_cli.prepare(document, env, until="helm")

    def test_only_the_api_server_requires_the_cluster_fields(self):
        # The API server runs the CRD's rules; an SSH fleet file is checked without them.
        rules = [
            rule["rule"]
            for rule in fleet_resource.SCHEMA["properties"]["spec"]["x-kubernetes-validations"]
        ]
        for field in fleet_resource.KUBERNETES_REQUIRED_FIELDS:
            with self.subTest(field):
                self.assertIn(f"has(self.{field.removeprefix('spec.')})", rules)
                *parent, name = field.split(".")
                self.assertNotIn(name, resolve(".".join(parent)).get("required", []))


class RouterSettings(unittest.TestCase):
    """spec.controller, spec.serving and spec.recovery carry the router fleet file's sections
    of the same names."""

    def fleet_file(self, sections: dict) -> FleetConfig:
        fleet = {
            "schema": "narwhal.fleet",
            "schema_version": 2,
            "model": "check",
            "engines": [
                {"iid": f"n{n}", "url": f"http://127.0.0.1:{n}", "role": role}
                for n, role in ((1, "prefill"), (2, "decode"))
            ],
            "slo": {"ttft_s": 1.0, "tpot_s": 0.1},
        }
        router_settings.merge(fleet, sections)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "fleet.json"
            path.write_text(json.dumps(fleet))
            return FleetConfig.load(path)

    def test_each_default_is_the_routers_own(self):
        spec: dict = {}
        for setting in router_settings.SETTINGS:
            node = spec
            for part in setting.path[:-1]:
                node = node.setdefault(router_settings.camel(part), {})
            node[router_settings.camel(setting.path[-1])] = setting.default
        # The file's digest differs; every setting it gives is the same.
        written = dataclasses.asdict(self.fleet_file(router_settings.sections(spec)))
        default = dataclasses.asdict(self.fleet_file({}))
        self.assertNotEqual(written.pop("source_sha256"), default.pop("source_sha256"))
        self.assertEqual(written, default)

    def test_an_unset_section_gives_no_variable_and_keeps_the_digests(self):
        env = environment(Path(tempfile.mkdtemp()))
        self.assertEqual(router_settings.env({"slo": {"ttftS": "4"}}), {})
        before = deploy.inputs(env)
        changed = {
            **env,
            **router_settings.env(
                {"serving": {"maxAttempts": 2}, "controller": {"advisory": True}}
            ),
        }
        self.assertEqual(
            json.loads(changed[router_settings.ENV]),
            {"controller": {"advisory": True}, "serving": {"max_attempts": 2}},
        )
        after = deploy.inputs(changed)
        self.assertEqual(
            [name for name in before if before[name].digest != after[name].digest], ["slo"]
        )

    def test_a_value_the_router_refuses_names_its_field(self):
        env = router_settings.env({"serving": {"maxAttempts": 7}})
        [problem] = router_settings.problems(env)
        self.assertTrue(problem.startswith("spec.serving.maxAttempts "), problem)

    def test_the_sections_reach_the_router_fleet_file(self):
        fleet = {"serving": {"queue_capacity": 4}, "model": "m"}
        router_settings.merge(fleet, {"serving": {"max_attempts": 2}})
        self.assertEqual(fleet["serving"], {"queue_capacity": 4, "max_attempts": 2})

    def test_the_schema_names_each_default(self):
        for setting in router_settings.SETTINGS:
            with self.subTest(setting.field):
                node = resolve("spec." + setting.field)
                self.assertNotIn("default", node)
                self.assertIn("efault", node["description"])


class EnvironmentRefusal(unittest.TestCase):
    def test_plan_refuses_deployment_variables_in_the_environment(self):
        root = Path(tempfile.mkdtemp())
        env = environment(root)
        path, _ = fleet_files.write(env, root / "files")
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"NARWHAL_TTFT_S": "4", ROUTER_TOKEN_ENV: "x"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = cli.main(
                [
                    "deploy",
                    "plan",
                    "--run",
                    str(root / "run"),
                    "--fleet",
                    str(path),
                    "--format",
                    "json",
                ]
            )
        self.assertEqual(code, 2)
        messages = [error["message"] for error in json.loads(out.getvalue())["errors"]]
        self.assertIn("NARWHAL_TTFT_S is retired: set spec.slo.ttftS", messages)
        self.assertTrue(any(m.startswith(f"{ROUTER_TOKEN_ENV} is retired") for m in messages))


if __name__ == "__main__":
    unittest.main()
