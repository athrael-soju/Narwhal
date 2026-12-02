"""The engine key, control token and run salt of an SSH deployment."""

import contextlib
import hashlib
import io
import json
import os
import stat

from narwhal import command
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.provision import images
from narwhal.deployment.ssh.target import deployment as deploy
from narwhal.files import digest
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN
from tests.deployment import fleet_files
from tests.deployment.deploy_hosts import (
    ROUTERS,
    DeployCase,
)


class DeployTests(DeployCase):
    def keyed_run(self, key: str) -> dict:
        os.environ["NARWHAL_ENGINE_KEY"] = key
        code, result = self.deploy("run", "--until", "roles")
        self.assertEqual(code, 0, result)
        return result

    def test_the_run_record_digests_of_the_engine_key_need_the_run_salt(self):
        key = "3" * 64
        self.keyed_run(key)
        text = (self.run / "run.json").read_text()
        record = run_record.read(self.run)
        written = [
            self.run / output["path"]
            for entry in record["stages"].values()
            for output in entry["outputs"]
        ]
        self.assertTrue(written)
        for path in written:
            self.assertNotIn(digest(path), text)
        env = dict(os.environ)
        guesses = {
            guess: deploy.inputs({**env, "NARWHAL_ENGINE_KEY": guess})["discovery"].digest
            for guess in (("1" * 64), ("2" * 64), key, ("4" * 64))
        }
        self.assertEqual([g for g, d in guesses.items() if d.split(":")[1] in text], [])
        salt = run_record.find_salt(self.run)
        recorded = record["inputs"]["discovery"]["digest"]
        self.assertEqual(
            [g for g, d in guesses.items() if run_record.keyed(salt, d) == recorded], [key]
        )
        for value in record["inputs"].values():
            self.assertRegex(value["digest"], "^hmac-sha256:[0-9a-f]{64}$")
        for entry in record["stages"].values():
            for output in entry["outputs"]:
                self.assertEqual(set(output), {"path", "hmac_sha256", "size", "mode"})
        info = (self.run / run_record.SALT).stat()
        self.assertEqual((info.st_mode & 0o777, info.st_size), (0o600, 32))

    def test_plan_refuses_a_missing_or_short_control_token(self):
        for token, problem in (
            (None, "set routerToken in the secrets file to the router control token"),
            ("", "set routerToken in the secrets file to the router control token"),
            ("a" * 63, "must hold at least 32 random bytes"),
            ("A" * 42, "must hold at least 32 random bytes"),
            ("a b" * 30, "must hold at least 32 random bytes"),
        ):
            with self.subTest(token=token):
                os.environ.pop(ROUTER_TOKEN_ENV, None)
                if token is not None:
                    os.environ[ROUTER_TOKEN_ENV] = token
                code, result = self.deploy("plan")
                self.assertEqual(code, 2, result)
                messages = [error["message"] for error in result["errors"]]
                self.assertTrue(any(problem in m for m in messages), messages)
        self.assertFalse(self.run.exists())
        os.environ[ROUTER_TOKEN_ENV] = "A_-" * 15
        self.assertEqual(self.deploy("plan")[0], 0)

    def test_plan_refuses_a_control_token_equal_to_the_engine_key(self):
        os.environ["NARWHAL_ENGINE_KEY"] = os.environ[ROUTER_TOKEN_ENV]
        code, result = self.deploy("plan")
        self.assertEqual(code, 2, result)
        messages = [error["message"] for error in result["errors"]]
        self.assertTrue(any("equals the engine API key" in m for m in messages), messages)
        self.assertFalse(self.run.exists())

    def test_plan_refuses_an_environment_that_still_sets_deployment_variables(self):
        path, _ = fleet_files.write(os.environ, self.root / "fleet-file")
        os.environ["NARWHAL_DEPLOYMENT_REVISION"] = "b" * 40
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = command.main(
                ["deploy", "plan", "--run", str(self.run), "--fleet", str(path), "--format", "json"]
            )
        result = json.loads(out.getvalue())
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("NARWHAL_TTFT_S is retired: set spec.slo.ttftS", messages)
        self.assertTrue(
            any(
                m.startswith("NARWHAL_DEPLOYMENT_REVISION is retired")
                and "spec.release.manifestSha256" in m
                for m in messages
            ),
            messages,
        )
        self.assertFalse(self.run.exists())

    def test_plan_refuses_an_env_file_and_names_each_replacement(self):
        env_file = self.root / ".env"
        env_file.write_text("".join(f"{k}='{v}'\n" for k, v in sorted(self.env.items())))
        code, result = self.deploy("plan", "--fleet", str(env_file))
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        messages = [error["message"] for error in result["errors"]]
        self.assertIn("is an .env file", messages[0])
        self.assertIn(
            "NARWHAL_NODE_2_SSH is retired: set spec.ssh.hosts[].destination, of the host "
            "spec.engines.nodes[1].node names",
            messages,
        )
        self.assertIn(
            "NARWHAL_STANDBY_ROUTER_URL is retired: set spec.ssh.standby.url",
            messages,
        )
        self.assertFalse(self.run.exists())

    def test_no_run_file_or_log_holds_the_control_token(self):
        self.assertEqual(self.deploy("run")[0], 0)
        token = CONTROL_TOKEN.encode()
        plain = hashlib.sha256(token).hexdigest().encode()
        for path in self.run.rglob("*"):
            if not path.is_file():
                continue
            with self.subTest(path=str(path.relative_to(self.run))):
                if images.ROLES in path.relative_to(self.run).parts[:-2]:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    continue
                self.assertNotIn(token, path.read_bytes())
                self.assertNotIn(plain, path.read_bytes())
        self.assertNotIn(CONTROL_TOKEN, self.stderr.getvalue())
        for value in run_record.read(self.run)["inputs"].values():
            self.assertRegex(value["digest"], "^hmac-sha256:[0-9a-f]{64}$")

    def test_a_changed_control_token_reruns_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        os.environ[ROUTER_TOKEN_ENV] = "d4" * 32
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertTrue(
            {"discover", "roles[node-1]", *(f"router-start[{host}]" for host in ROUTERS)}
            <= self.ran(result)
        )
        self.assertEqual(self.ran(self.deploy("run")[1]), set())

    def test_a_changed_engine_key_reruns_the_stages_its_input_feeds(self):
        self.keyed_run("1" * 64)
        salt = (self.run / run_record.SALT).read_bytes()
        self.assertEqual(self.ran(self.keyed_run("1" * 64)), set())
        self.assertTrue({"discover", "roles[node-1]"} <= self.ran(self.keyed_run("2" * 64)))
        self.assertEqual((self.run / run_record.SALT).read_bytes(), salt)

    def test_a_record_of_an_earlier_version_is_refused_with_the_way_on(self):
        self.keyed_run("1" * 64)
        document = json.loads((self.run / "run.json").read_text())
        self.assertEqual(document["schema_version"], 7)
        for version in (2, 6):
            with self.subTest(version=version):
                (self.run / "run.json").write_text(
                    json.dumps({**document, "schema_version": version})
                )
                os.environ["NARWHAL_ENGINE_KEY"] = "1" * 64
                code, result = self.deploy("run", "--until", "images")
                self.assertEqual(code, 2, result)
                message = result["errors"][0]["message"]
                self.assertIn(f"is a version {version} run record", message)
                self.assertIn("start a new run directory", message)

    def test_a_salt_other_users_can_read_is_refused(self):
        self.keyed_run("1" * 64)
        (self.run / run_record.SALT).chmod(0o644)
        os.environ["NARWHAL_ENGINE_KEY"] = "1" * 64
        code, result = self.deploy("run", "--until", "images")
        self.assertEqual(code, 2, result)
        self.assertIn("run.salt must be a regular file", result["errors"][0]["message"])

    def test_status_and_down_refuse_a_run_directory_other_users_may_enter(self):
        self.deploy("run")
        units = dict(self.fleet.units)
        self.run.chmod(0o750)
        for action in ("status", "down"):
            code, result = self.deploy(action)
            self.assertEqual(code, 2, result)
            self.assertIn("lets other users in", result["errors"][0]["message"])
        self.assertEqual(self.fleet.units, units)
        self.run.chmod(0o700)
        record = self.run / "run.json"
        moved = self.run / "elsewhere.json"
        record.rename(moved)
        record.symlink_to(moved)
        for action in ("status", "down"):
            code, result = self.deploy(action)
            self.assertEqual(code, 2, result)
            self.assertIn("must be a regular file", result["errors"][0]["message"])
        self.assertEqual(self.fleet.units, units)
