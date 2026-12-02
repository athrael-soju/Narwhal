"""What `narwhal deploy plan` checks before any stage runs, and the release signature check."""

import contextlib
import dataclasses
import io
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import ANY, patch

import yaml

from narwhal.deployment import remote
from narwhal.deployment.pipeline import run_record, supervision
from narwhal.deployment.provision import discovery
from narwhal.deployment.spec import hosts, release_manifest
from narwhal.deployment.ssh import listen_ports
from narwhal.deployment.ssh.target import deployment as deploy
from tests.deployment import deploy_hosts, fleet_files
from tests.deployment.deploy_hosts import (
    HOSTS,
    SLO_RERUN,
    DeployCase,
)
from tools.maintenance import fake_release

PROBE = "inspect GPUs, interfaces and HCAs"

RESOLVE = release_manifest.resolve

RUN_STEP = remote.run


class DeployTests(DeployCase):
    def test_every_engine_that_fails_a_concurrent_stage_is_reported(self):
        self.fleet.fail_stage = "engine-check"
        code, result = self.deploy("run")
        self.assertEqual(code, 1)
        self.assertEqual(result["data"]["failed_stage"], "engine-check[engine-1]")
        self.assertEqual(result["data"]["also_failed"], ["engine-check[engine-2]"])
        self.assertIn("Also failed: engine-check[engine-2]", self.stderr.getvalue())
        self.run = self.root / "serial"
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 1)
        self.assertEqual(result["data"]["failed_stage"], "engine-check[engine-1]")
        self.assertNotIn("also_failed", result["data"])
        self.assertNotIn("engine-check[engine-2]", run_record.read(self.run)["stages"])

    def test_the_default_concurrency_is_eight(self):
        self.assertEqual(deploy.CONCURRENCY, 8)
        runner = deploy.Deployment(self.run, self.env).runner()
        self.assertEqual(runner.concurrency, 8)

    def test_concurrency_must_be_a_positive_whole_number_on_ssh_hosts(self):
        for value in ("0", "-1", "two", "1.5"):
            with self.subTest(value=value):
                code, result = self.deploy("run", "--concurrency", value)
                self.assertEqual(code, 2, result)
        code, result = self.deploy(
            "run", "--concurrency", "2", "--target", "kubernetes", "--fleet", os.devnull
        )
        self.assertEqual(code, 2, result)
        self.assertIn("--concurrency applies on SSH hosts only", result["errors"][0]["message"])

    def test_a_host_step_that_fails_without_a_verdict_is_an_operational_error(self):
        self.fleet.fail_stage = "engine-inspect"
        self.fleet.fail_status = 4
        code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertEqual(result["errors"][0]["code"], "operation_failed")
        self.assertEqual(result["data"]["failed_stage"], "engine-inspect[engine-1]")

    def test_a_shell_utility_that_fails_in_a_host_step_is_an_operational_error(self):
        self.deploy("run")
        host = self.root / "host"
        (host / "runs/deployment").mkdir(parents=True)
        tools = self.root / "tools"
        tools.mkdir()
        for name, body in (("python", "exit 0"), ("docker", "exit 1")):
            (tools / name).write_text(f"#!/bin/sh\n{body}\n")
            (tools / name).chmod(0o755)

        class Shell:
            def run(self, host_, stage, operation, script):
                done = subprocess.run(
                    ["bash", "-c", script],
                    cwd=host,
                    env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(host)},
                    capture_output=True,
                    text=True,
                )
                return done.stdout

            def log(self, host_):
                return host / "log"

        for operation in (
            "read the published attestation",
            "verify the sidecar against the live engine",
            "finalize the fleet contract",
            "start HAProxy",
        ):
            with self.subTest(operation=operation):
                step = self.fleet.steps[operation]
                role = step.role
                (host / f"runs/deployment/.env.{role}").write_text("")
                step = dataclasses.replace(step, remote_dir=str(host), workdir=None)
                with self.assertRaises(remote.StepFailed) as caught:
                    RUN_STEP(Shell(), step, Path(tempfile.mkdtemp()))
                # Exit 4 is an operational error. Only a Narwhal command's 1 rejects a gate.
                self.assertEqual(caught.exception.context["exit_status"], 4)

    def signed_release(self, status: int) -> Path:
        data = fake_release.encode(fake_release.document())
        manifest = self.root / "release" / release_manifest.FILE_NAME
        manifest.parent.mkdir()
        manifest.write_bytes(data)
        manifest.with_name(release_manifest.BUNDLE_NAME).write_text("{}")
        cosign = fake_release.fake_cosign(
            self.root / "bin", status, "Error: none of the expected identities matched\n"
        )
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        pin = {
            "NARWHAL_RELEASE_MANIFEST_SHA256": release_manifest.sha256(data),
            "PATH": str(cosign),
        }
        stack.enter_context(patch.dict(os.environ, pin))
        stack.enter_context(patch.object(release_manifest, "resolve", RESOLVE))
        return manifest

    def test_plan_refuses_a_manifest_cosign_refuses_before_any_host(self):
        manifest = self.signed_release(1)
        code, result = self.deploy("plan", "--release-manifest", str(manifest))
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        [error] = result["errors"]
        self.assertTrue(
            error["message"].startswith(
                "spec.release: cosign refused the release manifest's signature: Error: none of "
                "the expected identities matched. Download the manifest and its bundle"
            ),
            error,
        )
        self.assertEqual(len(fake_release.cosign_calls(self.root / "bin")), 1)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(self.run.exists())

    def test_plan_without_cosign_refuses_and_names_the_install_page(self):
        manifest = self.signed_release(0)
        (self.root / "bin" / "cosign").unlink()
        code, result = self.deploy("plan", "--release-manifest", str(manifest))
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        [error] = result["errors"]
        self.assertIn("cosign is not on PATH", error["message"])
        self.assertIn(release_manifest.SIGNATURE_PAGE, error["message"])
        self.assertEqual(sum(self.fleet.calls.values()), 0)

    def test_plan_and_run_check_the_signature_unless_skipped_with_a_note_each_time(self):
        manifest = self.root / release_manifest.FILE_NAME
        manifest.write_bytes(self.fleet.release.encode())
        signed: list[bool] = []

        def resolve(document: dict, **options: Any) -> release_manifest.Manifest:
            signed.append(options["signed"])
            return self.fleet.release

        out = io.StringIO()
        skip = ["--release-manifest", str(manifest), "--skip-signature-check"]
        with patch.object(release_manifest, "resolve", resolve):
            for action, options in (("plan", []), ("plan", skip), ("plan", skip), ("run", skip)):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = fleet_files.main(["deploy", action, "--run", str(self.run), *options])
                self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(signed, [True, False, False, False])
        note = (
            f"Note: --skip-signature-check: the release manifest {manifest} deploys without a "
            "check of its signature, as a manifest built locally"
        )
        self.assertEqual(out.getvalue().count(note), 3, out.getvalue())

    def test_the_signature_check_is_skipped_only_for_a_manifest_file_on_ssh_hosts(self):
        code, result = self.deploy("plan", "--skip-signature-check")
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        self.assertEqual(
            result["errors"][0]["message"],
            "--skip-signature-check needs --release-manifest FILE: only a manifest built "
            "locally has no release signature, and the GitHub release's manifest has one",
        )
        code, result = self.deploy(
            "plan", "--target", "kubernetes", "--fleet", os.devnull, "--release-manifest",
            "m.json", "--skip-signature-check",
        )  # fmt: skip
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        self.assertIn(
            "--skip-signature-check applies on SSH hosts only", result["errors"][0]["message"]
        )

    def test_plan_names_every_missing_input_before_any_host(self):
        path, _ = fleet_files.write(os.environ, self.root / "fleet-file")
        document = yaml.safe_load(path.read_text())
        del document["spec"]["slo"]["ttftS"]
        document["spec"]["profiling"]["prefillLens"] = [256, "x"]
        path.write_text(yaml.safe_dump(document))
        code, result = self.deploy("plan", "--fleet", str(path))
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("set both spec.slo.ttftS and spec.slo.tpotS, or neither", messages)
        self.assertIn("spec.profiling.prefillLens[1] must be an integer", messages)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(self.run.exists())

    def test_plan_and_run_refuse_a_missing_reuse_from_before_any_host(self):
        missing = self.root / "no-such-run"
        with patch.object(listen_ports, "inspect_host", side_effect=AssertionError("host")):
            for action in ("plan", "run"):
                with self.subTest(action=action):
                    code, result = self.deploy(action, "--reuse-from", str(missing))
                    self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
                    self.assertIn(
                        f"{missing} is not a run directory to reuse",
                        result["errors"][0]["message"],
                    )
        self.assertFalse(self.run.exists())

    def test_plan_names_the_field_of_each_input_the_stages_refuse(self):
        os.environ["NARWHAL_TTFT_S"] = "0"
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("set spec.slo.ttftS to a positive number", messages)

    def test_plan_refuses_a_grafana_bind_address_that_carries_a_port(self):
        for address in ("127.0.0.1:13000", "[::1]:13000", "grafana.example:3000"):
            with self.subTest(address=address):
                os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = address
                code, result = self.deploy("plan")
                self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
                [message] = [error["message"] for error in result["errors"]]
                self.assertEqual(
                    message,
                    f"spec.ssh.monitoring.grafanaBindAddress {address!r} carries a port; give "
                    "the address alone, since Grafana always listens on port 3000",
                )
                self.assertEqual(sum(self.fleet.calls.values()), 0)
                self.assertFalse(self.run.exists())
        for address in ("192.0.2.10", "0.0.0.0", "::", "[::1]", "localhost"):
            with self.subTest(address=address):
                os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = address
                code, result = self.deploy("plan")
                self.assertEqual(code, 0, result)

    def test_plan_refuses_a_prometheus_listen_address_without_a_port(self):
        os.environ["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"] = "127.0.0.1"
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (2, "invalid_input"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "spec.ssh.monitoring.prometheusListenAddress: Prometheus listener requires "
                "address:port, got '127.0.0.1'"
            ],
        )

    def test_plan_decides_each_stage_without_running_one(self):
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        stages = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertEqual(stages["access[node-1]"]["reasons"], ["no attempt yet"])
        self.assertEqual(stages["discover"]["reasons"], ["no attempt yet"])
        self.assertEqual(stages["fabric-budget"]["reasons"], ["runs after cache-groups"])
        self.assertIn("router-start[node-1]", stages)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(self.run.exists())

        self.deploy("run")
        os.environ["NARWHAL_TTFT_S"] = "5"
        code, result = self.deploy("plan")
        stages = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertFalse(stages["calibrate"]["runs"])
        self.assertEqual(stages["fleet-limits"]["reasons"], ["slo changed"])
        self.assertEqual(stages["preflight[node-1]"]["reasons"], ["slo changed"])
        self.assertEqual({name for name, row in stages.items() if row["runs"]}, SLO_RERUN)
        self.assertEqual(
            run_record.read(self.run)["inputs"]["slo"]["digest"],
            run_record.keyed(
                run_record.find_salt(self.run), deploy.inputs({**self.env})["slo"].digest
            ),
        )

    def test_plan_names_a_host_that_cannot_run_supervised_containers(self):
        with patch.object(supervision, "check_docker_host", lambda runner: ["no docker"]):
            code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        self.assertIn("node-1: no docker", [error["message"] for error in result["errors"]])

    def test_plan_names_a_monitoring_image_this_build_does_not_run(self):
        manifest = self.fleet.release
        other = dataclasses.replace(
            manifest.images["prometheus"], reference="prom/prometheus@sha256:" + "d" * 64
        )
        self.fleet.release = deploy.release_manifest.Manifest(
            manifest.version, {**manifest.images, "prometheus": other}
        )
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        [message] = [error["message"] for error in result["errors"]]
        self.assertIn("node-1: release", message)
        self.assertIn("pins prometheus", message)

    def test_plan_names_what_holds_a_port_the_fleet_listens_on(self):
        self.fleet.listening["node-1"] = (
            "LISTEN 0 4096 127.0.0.1:9090 0.0.0.0:*\nLISTEN 0 4096 *:3000 *:*\n"
        )
        self.fleet.host_network["node-1"] = [
            {
                "Id": "a" * 64,
                "Name": "/observability-prometheus-1",
                "Config": {"Image": "prom/prometheus", "Cmd": ["--web.listen-address=:9090"]},
            },
            {
                "Id": "b" * 64,
                "Name": "/observability-grafana-1",
                "Config": {"Image": "grafana/grafana:12.0.0"},
            },
        ]
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        messages = [error["message"] for error in result["errors"]]
        self.assertEqual(len(messages), 2, messages)
        self.assertTrue(
            messages[0].startswith(
                "node-1: port 9090, where Prometheus will listen, is held by container "
                "observability-prometheus-1 (prom/prometheus)"
            ),
            messages,
        )
        self.assertTrue(
            messages[1].startswith(
                "node-1: port 3000, where Grafana will listen, is held by container "
                "observability-grafana-1 (grafana/grafana:12.0.0)"
            ),
            messages,
        )
        self.assertFalse(self.run.exists())

    def test_plan_names_a_ucx_tcp_range_outgoing_connections_take_ports_from(self):
        self.fleet.host_files["node-2"] = {"ephemeral": b"20000\t60999\n", "reserved": b"\n"}
        self.assertEqual(self.deploy("plan")[0], 0)
        os.environ["NARWHAL_TRANSFER_TRANSPORT"] = "ucx_tcp"
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-2: engine-2's UCX TCP port range 20000-20099 shares 20000-20099 with the "
                "host's net.ipv4.ip_local_port_range, from which outgoing connections take their "
                "source ports and hold them in TIME-WAIT; set "
                "spec.engines.nodes[1].ports.ucxTcpPortRange to a range outside it, or reserve "
                "the range with net.ipv4.ip_local_reserved_ports"
            ],
        )
        self.fleet.host_files["node-2"]["reserved"] = b"20000-20099\n"
        self.assertEqual(self.deploy("plan")[0], 0)

    def test_plan_names_a_router_host_whose_clock_the_witness_would_refuse(self):
        now = time.time()
        later = f"{now + 120:.9f}\n".encode()
        self.fleet.host_files["node-1"] = {"clock": f"{now:.9f}\n".encode()}
        self.fleet.host_files["node-2"] = {"clock": later}
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [error] = result["errors"]
        self.assertRegex(
            error["message"],
            r"^node-2: this host's clock runs at least 1[0-2][0-9]\.[0-9]s ahead of the clock of "
            r"node-1, where the witness runs, which refuses a request signed more than 30s from "
            r"its own clock; synchronise the hosts' clocks, as with NTP$",
        )
        self.fleet.host_files["node-1"] = {"clock": later}
        self.assertEqual(self.deploy("plan")[0], 0)

    def test_plan_names_an_address_a_host_does_not_hold(self):
        self.fleet.host_files["node-1"] = {
            "addresses": b"1: lo    inet 127.0.0.1/8 scope host lo\n"
            b"2: eth0    inet 192.0.2.1/24 scope global eth0\n"
        }
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-1: the router will listen on 10.0.0.1, an address this host does not "
                "hold; it holds 127.0.0.1, 192.0.2.1, so set spec.ssh.router.url to one of them",
                "node-1: the load balancer will listen on 10.0.0.1, an address this host does "
                "not hold; it holds 127.0.0.1, 192.0.2.1, so set spec.ssh.loadBalancer.url to "
                "one of them",
            ],
        )
        self.assertEqual(result["data"]["hosts"], {"node-1": [ANY, ANY]})
        self.assertFalse(self.run.exists())

    def test_plan_names_a_listen_name_a_host_cannot_resolve(self):
        os.environ["NARWHAL_GRAFANA_BIND_ADDRESS"] = "grafana.example"
        self.fleet.host_files["node-1"] = {
            "addresses": b"2: eth0    inet 10.0.0.1/24 scope global eth0\n",
            "name.0": b"",
            "name.0.status": b"2\n",
        }
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertIn("getent ahosts grafana.example", self.fleet.host_scripts["node-1"])
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-1: Grafana will listen on grafana.example, a name this host cannot "
                "resolve; it holds 10.0.0.1, so set spec.ssh.monitoring.grafanaBindAddress to "
                "one of them, or to 0.0.0.0 for every address, or add the name to the host's "
                "/etc/hosts"
            ],
        )

    def test_plan_names_what_holds_the_fabric_test_port(self):
        self.fleet.listening["node-2"] = (
            'LISTEN 0 128 0.0.0.0:5201 0.0.0.0:* users:(("iperf3",pid=41,fd=3))\n'
        )
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-2: port 5201, where fabric qualification's test listener will listen, is "
                "held by process iperf3 (PID 41); stop it, or give fabric qualification's test "
                "listener another port, with spec.fabric.testPort"
            ],
        )

    def test_plan_names_a_checkpoint_and_an_engine_image_a_host_lacks(self):
        self.fleet.host_files["node-2"] = {"directory.0": b"absent\n", "image.0": b"1\n"}
        self.fleet.host_files["node-1"] = {"directory.0": b"present\n", "image.0": b"0\n"}
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        image = self.env["NARWHAL_ENGINE_IMAGE"]
        self.assertIn("[ ! -d /models/checkpoint ]", self.fleet.host_scripts["node-2"])
        self.assertIn(f"docker image inspect {image}", self.fleet.host_scripts["node-2"])
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                "node-2: the model directory /models/checkpoint, which engine-2 serves, does "
                "not exist on this host, and the fleet names no model source to stage it "
                "from; stage the checkpoint there, or set spec.engines.model.fetch.source",
                f"node-2: the engine image {image}, which engine-2 runs, is not on this host, "
                "and the release does not pull it; pull or load it there, or set "
                "spec.engines.image to an image the host holds",
            ],
        )

    def test_plan_leaves_a_checkpoint_the_model_stage_brings(self):
        os.environ["NARWHAL_MODEL_SOURCE"] = "host:/srv/checkpoint"
        self.fleet.host_files["node-2"] = {"directory.0": b"absent\n", "image.0": b"0\n"}
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertNotIn("/models/checkpoint", self.fleet.host_scripts["node-2"])

    def held_host_image(self) -> None:
        release = self.fleet.release
        name = deploy.release_manifest.HOST
        for host in HOSTS:
            self.fleet.present[host] = {release.reference(name): release.images[name].digest}

    def test_plan_inspects_the_engine_hosts_as_discover_will(self):
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.calls[PROBE], 0)
        self.assertIn(
            "plan did not check that Docker passes each engine host's GPUs to a container, or "
            "the layout discover derives: node-1 does not hold the release's host image yet, "
            "which init and the images stage pull",
            result["data"]["notes"],
        )
        self.held_host_image()
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.calls[PROBE], 2)
        self.assertFalse(any("did not check" in note for note in result["data"]["notes"]))
        self.assertEqual(self.fleet.pulled, [])
        self.assertFalse(self.run.exists())

    def test_plan_names_a_host_whose_inspection_fails(self):
        self.held_host_image()
        self.fleet.uninspectable = {"node-2"}
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [message] = [error["message"] for error in result["errors"]]
        self.assertTrue(
            message.startswith(
                "node-2: plan could not inspect this host in the release's host image, as "
                "discover does: blocked at inspect GPUs, interfaces and HCAs: could not select "
                "device driver with capabilities: [[gpu]]; inspect "
            ),
            message,
        )
        self.assertTrue(
            message.endswith(
                "; when Docker cannot pass the host's GPUs to a container, install or "
                "configure the NVIDIA Container Toolkit"
            ),
            message,
        )

    def test_plan_names_each_host_it_cannot_reach_with_one_exit_code(self):
        def unreachable(ssh: Any, host: Any, *args: Any) -> Any:
            log = self.root / f"{host.id}.log"
            raise hosts.RemoteError(host.id, "access", listen_ports.OPERATION, log, ": exit 255")

        names = [host.id for host in discovery.derive_hosts(self.fleet.env)]
        self.assertGreater(len(names), 1)
        with patch.object(listen_ports, "inspect_host", unreachable):
            code, result = self.deploy("plan")
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                text_code = fleet_files.main(["deploy", "plan", "--run", str(self.run)])
        self.assertEqual((code, text_code, result["status"]), (1, 1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            [
                f"{name}: blocked at {listen_ports.OPERATION}: exit 255; inspect "
                f"{self.root / name}.log"
                for name in names
            ],
        )

    def test_plan_names_what_discover_would_refuse(self):
        self.held_host_image()
        self.fleet.inspected["node-1"] = deploy_hosts.inspection(0, "198.51.100.1", "fabric0")
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        self.assertEqual(
            [error["message"] for error in result["errors"]],
            ["discover would refuse this fleet: node-1: GPU inspection found no GPU: no GPU"],
        )

    def test_plan_leaves_the_inspection_of_a_host_whose_docker_gives_no_answer(self):
        self.held_host_image()
        with patch.object(supervision, "check_docker_host", lambda runner: ["no docker"]):
            code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        self.assertEqual(self.fleet.calls[PROBE], 0)

    def test_plan_accepts_ports_the_run_s_own_containers_hold(self):
        self.deploy("run")
        own = listen_ports.recorded_in(self.run)
        self.assertIn("monitoring", own["node-1"])
        for host in ("node-1", "node-2"):
            self.fleet.running[host] = [{"ID": cid} for ids in own[host].values() for cid in ids]
        self.fleet.listening["node-1"] = "".join(
            f"LISTEN 0 4096 0.0.0.0:{port} 0.0.0.0:*\n"
            for port in (8000, 8001, 5601, 9001, 8080, 8470, 9090, 3000, 8081)
        )
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.fleet.running["node-1"] = [
            c for c in self.fleet.running["node-1"] if c["ID"] not in own["node-1"]["load-balancer"]
        ]
        code, result = self.deploy("plan")
        self.assertEqual((code, result["status"]), (1, "failed_gate"), result)
        [error] = result["errors"]
        self.assertTrue(
            error["message"].startswith("node-1: port 8080, where the load balancer will listen"),
            error,
        )
