"""SSH access pins host keys, keeps passwords off argument lists and bounds every command."""

import base64
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from narwhal.deployment import hosts, remote
from narwhal.deployment.hosts import (
    HOST_GRACE_S,
    SSH,
    Host,
    RemoteError,
    RemoteTimeout,
    bounded,
    load_hosts,
    replace_private,
    stage_limit,
)
from narwhal.deployment.launch_engine import checkpoint
from tests.deployment import fleet_files
from tests.deployment.deploy_hosts import environment

PASSWORD = "synthetic-management-secret"


def askpass_answer(helper):
    """Return what the askpass helper answers, read without starting a process.

    The tests that patch `subprocess` cannot run the helper. The tests with a fake `ssh` on PATH run
    it. The helper reads the password from a FIFO, never from a file.
    """
    channel = Path(shlex.split(Path(helper).read_text().splitlines()[1])[-1])
    assert stat.S_ISFIFO(channel.stat().st_mode), f"{channel} is not a FIFO"
    pipe = os.open(channel, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return os.read(pipe, 1024)
    finally:
        os.close(pipe)


# Stands in for `ssh` and the host's sshd. It runs the command string in a session of its own, with
# bash as the login shell. Like sshd's login shells, bash runs a lone command in place of itself. It
# exits with 255 when a signal ended that shell, as OpenSSH does.
SSHD_LIKE = """#!/usr/bin/env python3
import os, subprocess, sys
helper = os.environ.get("SSH_ASKPASS")
if helper and subprocess.run([helper, "password:"], capture_output=True).stdout != %r:
    sys.exit(255)
shell = subprocess.Popen(["bash", "-c", sys.argv[-1]], start_new_session=True)
status = shell.wait()
sys.exit(255 if status < 0 else status)
"""

# A `timeout` that, like uutils coreutils on Ubuntu 25.10 and later, signals only its child
# and never its process group.
CHILD_ONLY_TIMEOUT = """#!/usr/bin/env python3
import os, signal, subprocess, sys
args = sys.argv[1:]
kill_after = float(args[1])
limit, command = float(args[2].rstrip("s")), args[3:]
os.setpgid(0, 0)
child = subprocess.Popen(command)
try:
    sys.exit(child.wait(limit))
except subprocess.TimeoutExpired:
    child.send_signal(signal.SIGTERM)
try:
    child.wait(kill_after)
    sys.exit(124)
except subprocess.TimeoutExpired:
    child.kill()
    child.wait()
    sys.exit(137)
"""


# A `timeout` whose child's parent is another process, as when `timeout` died before its child
# started. That process leads a process group with a sentinel in it, which must survive.
STRANGER_TIMEOUT = """#!/usr/bin/env python3
import json, os, subprocess, sys
middle = (
    "import json, os, subprocess\\n"
    "quiet = {name: subprocess.DEVNULL for name in ('stdin', 'stdout', 'stderr')}\\n"
    "sentinel = subprocess.Popen(['sleep', '30'], **quiet)\\n"
    "open(%r, 'w').write(str(sentinel.pid))\\n"
    "subprocess.call(json.loads(os.environ['NARWHAL_FAKE_COMMAND']))\\n"
)
env = {**os.environ, "NARWHAL_FAKE_COMMAND": json.dumps(sys.argv[4:])}
subprocess.call([sys.executable, "-c", middle], env=env, start_new_session=True)
sys.exit(124)
"""


LISTENER = """\
import os, socket, sys, time
specs = [sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg == "-L"]
listening = []
for spec in specs:
    server = socket.socket(socket.AF_UNIX)
    server.bind(spec.split(":")[0])
    server.listen()
    listening.append(server)
with open(sys.argv[1], "w") as record:
    record.write("\\n".join([str(os.getpid()), *specs]))
time.sleep(float(os.environ.get("LISTEN_FOR", "60")))
"""


class FakeProcess:
    """Stands in for one OpenSSH process, recording how the client started it."""

    def __init__(self, test, result, args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.pid = 0
        self.returncode = result[0]
        self.stdout, self.stderr = io.BytesIO(result[1]), io.BytesIO(result[2])
        test.started.append(self)
        helper = kwargs["env"].get("SSH_ASKPASS")
        self.password = helper and askpass_answer(helper)
        self.stdin = kwargs["stdin"].read()

    def wait(self, timeout=None):
        self.timeout = timeout
        return self.returncode


class SshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.known_hosts = self.root / "known-hosts"
        self.known_hosts.write_text("synthetic.invalid ssh-ed25519 synthetic-public-key\n")
        self.hosts = [
            Host("node-1", "NODE_1_SSH", "NODE_1_PASSWORD", ("router", "engine-1")),
            Host("node-2", "NODE_2_SSH", None, ("engine-2",)),
        ]
        self.env = {
            "NODE_1_SSH": "operator@one.example.invalid",
            "NODE_1_PASSWORD": PASSWORD,
            "NODE_2_SSH": "operator@two.example.invalid",
            "NARWHAL_SSH_KNOWN_HOSTS": str(self.known_hosts),
        }
        self.started = []

    def popen(self, result=(0, b"", b"")):
        return patch(
            "narwhal.deployment.hosts.subprocess.Popen",
            side_effect=lambda args, **kwargs: FakeProcess(self, result, args, **kwargs),
        )

    def assert_private_logs(self):
        for path in (self.root / "logs").iterdir():
            self.assertTrue(path.is_file(), f"{path} remains after the command")
            self.assertNotIn(PASSWORD, path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def fake_ssh(self, body):
        """Put an `ssh` on PATH that checks the askpass password, then runs `body`."""
        tools = self.root / "bin"
        tools.mkdir(exist_ok=True)
        fake = tools / "ssh"
        replace_private(
            fake,
            (
                "#!/bin/sh\n"
                'if test -n "${SSH_ASKPASS:-}"; then\n'
                f'  test "$("$SSH_ASKPASS" password:)" = {shlex.quote(PASSWORD)} || exit 255\n'
                "fi\n"
                "for last; do :; done\n" + body + "\n"
            ).encode(),
        )
        fake.chmod(0o700)
        return patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"})

    def assert_stopped(self, pid_file):
        child = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("a process of the remote command survived the time limit")

    def test_every_command_pins_host_keys_and_passes_the_password_through_askpass(self):
        payload = self.root / "payload"
        payload.write_bytes(b"synthetic-role-file")
        ssh = SSH(self.env, self.root / "logs")
        with self.popen():
            for host in self.hosts:
                ssh.run(host, "images", "test", "cat", payload=payload)
        password, key = self.started
        for process in self.started:
            args = process.args
            self.assertEqual(args[0], "ssh")
            for option in (
                "StrictHostKeyChecking=yes",
                "UpdateHostKeys=no",
                "GlobalKnownHostsFile=/dev/null",
                f"UserKnownHostsFile={self.known_hosts.resolve()}",
                "KnownHostsCommand=none",
                "VerifyHostKeyDNS=no",
                "ControlMaster=no",
                "ControlPath=none",
                "ControlPersist=no",
                "ProxyJump=none",
                "ProxyCommand=none",
                "PermitLocalCommand=no",
                "RemoteCommand=none",
                "ForwardAgent=no",
                "ClearAllForwardings=yes",
            ):
                self.assertEqual(args[args.index(option) - 1], "-o", option)
            self.assertIn("-T", args)
            self.assertNotIn("StrictHostKeyChecking=accept-new", args)
            self.assertNotIn(PASSWORD, " ".join(args))
            self.assertNotIn(PASSWORD, "".join(process.kwargs["env"].values()))
            self.assertLessEqual(
                set(process.kwargs["env"]),
                {
                    "PATH",
                    "HOME",
                    "TERM",
                    "SSH_AUTH_SOCK",
                    "XDG_RUNTIME_DIR",
                    "SSH_ASKPASS",
                    "SSH_ASKPASS_REQUIRE",
                },
            )
            self.assertEqual(args[args.index("SetEnv=NARWHAL_DEPLOY=1") - 1], "-o")
            self.assertFalse(any(name.startswith("NARWHAL_") for name in process.kwargs["env"]))
            self.assertTrue(process.kwargs["start_new_session"])
            self.assertEqual(process.stdin, payload.read_bytes())
            self.assertAlmostEqual(process.timeout, 1800 + HOST_GRACE_S, delta=1)
            self.assertEqual(shlex.split(args[-1])[:2], ["sh", "-c"])
            self.assertRegex(
                shlex.split(args[-1])[2],
                r"\ntimeout -k 5 1800.000s sh -c '(.|\n)*' narwhal-[0-9a-f]{32} cat\n"
                r"status=\$\?\n(.|\n)*124 \| 137\)(.|\n)* kill -s KILL -- \"-\$pid\" ",
            )
        self.assertEqual(password.password, (PASSWORD + "\n").encode())
        self.assertEqual(password.kwargs["env"]["SSH_ASKPASS_REQUIRE"], "force")
        self.assertIn("NumberOfPasswordPrompts=1", password.args)
        self.assertNotIn("BatchMode=yes", password.args)
        self.assertFalse(Path(password.kwargs["env"]["SSH_ASKPASS"]).exists())
        self.assertIsNone(key.password)
        self.assertIn("BatchMode=yes", key.args)
        self.assert_private_logs()

    @unittest.skipUnless(shutil.which("ssh"), "needs the OpenSSH client")
    def test_ssh_config_cannot_weaken_the_host_key_check(self):
        config = self.root / "ssh_config"
        config.write_text(
            "Host *\n"
            "  KnownHostsCommand /bin/echo synthetic-key\n"
            "  VerifyHostKeyDNS yes\n"
            "  ControlMaster auto\n"
            "  ControlPath /tmp/synthetic-%r@%h:%p\n"
            "  ControlPersist yes\n"
            "  ProxyJump unpinned.example.invalid\n"
            "  StrictHostKeyChecking no\n"
            "  UserKnownHostsFile /tmp/synthetic-known-hosts\n"
            "  GlobalKnownHostsFile /tmp/synthetic-global-known-hosts\n"
            "  UpdateHostKeys yes\n"
            "  PermitLocalCommand yes\n"
            "  LocalCommand touch /tmp/synthetic-local-command\n"
            "  RemoteCommand id\n"
            "  ForwardAgent yes\n"
            "  BatchMode no\n"
            "  SetEnv SYNTHETIC_SECRET=1\n"
        )

        def effective(ssh, host):
            # `ssh -G` prints the configuration a connection would use, without connecting.
            args = ssh._arguments(host, ["-T"])
            output = subprocess.run(
                ["ssh", "-F", str(config), "-G", *args[1:]],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            return dict(line.split(" ", 1) for line in output.splitlines())

        values = effective(SSH(self.env, self.root / "logs"), self.hosts[1])
        for name, value in (
            ("stricthostkeychecking", "true"),
            ("userknownhostsfile", str(self.known_hosts.resolve())),
            ("globalknownhostsfile", "/dev/null"),
            ("verifyhostkeydns", "false"),
            ("updatehostkeys", "false"),
            ("controlmaster", "false"),
            ("controlpersist", "no"),
            ("permitlocalcommand", "no"),
            ("forwardagent", "no"),
            ("batchmode", "yes"),
            ("setenv", "NARWHAL_DEPLOY=1"),
        ):
            self.assertEqual(values[name], value, name)
        for name in (
            "knownhostscommand",
            "controlpath",
            "proxyjump",
            "proxycommand",
            "remotecommand",
        ):
            self.assertNotIn(name, values)
        self.env["NARWHAL_SSH_JUMP"] = "operator@jump.example.invalid"
        values = effective(SSH(self.env, self.root / "logs"), self.hosts[1])
        self.assertNotIn("proxyjump", values)
        hop = shlex.split(values["proxycommand"])
        self.assertEqual(hop[0], "ssh")
        self.assertEqual(hop[-3:], ["-W", "[%h]:%p", "operator@jump.example.invalid"])
        for option in (
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={self.known_hosts.resolve()}",
            "KnownHostsCommand=none",
            "ControlPath=none",
            "ProxyJump=none",
            "ProxyCommand=none",
            "BatchMode=yes",
        ):
            self.assertEqual(hop[hop.index(option) - 1], "-o", option)

    def test_jump_and_known_hosts_inputs_that_openssh_would_misread_are_refused(self):
        for value in ("-oProxyCommand=x", "jump host", ""):
            with (
                self.subTest(value=value),
                patch.dict(self.env, {"NARWHAL_SSH_JUMP": value}),
            ):
                if value:
                    with self.assertRaisesRegex(ValueError, "NARWHAL_SSH_JUMP must be an SSH"):
                        SSH(self.env, self.root / "logs")
                else:
                    self.assertIn("ProxyCommand=none", SSH(self.env, self.root / "logs").options)
        for name in ("known hosts", "known%hosts"):
            store = self.root / name
            store.write_text(self.known_hosts.read_text())
            self.env["NARWHAL_SSH_KNOWN_HOSTS"] = str(store)
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "contains whitespace or %; move the file"),
            ):
                SSH(self.env, self.root / "logs")

    def test_a_missing_known_hosts_file_stops_before_any_login(self):
        for value in ("", str(self.root / "absent")):
            self.env["NARWHAL_SSH_KNOWN_HOSTS"] = value
            with (
                self.subTest(value=value),
                self.popen(),
                self.assertRaisesRegex(ValueError, "NARWHAL_SSH_KNOWN_HOSTS must name"),
            ):
                SSH(self.env, self.root / "logs")
        self.assertEqual(self.started, [])

    def test_an_unknown_or_changed_host_key_names_the_host(self):
        ssh = SSH(self.env, self.root / "logs")
        failure = (255, b"", b"Host key verification failed.\r\n")
        with (
            self.popen(failure),
            self.assertRaisesRegex(
                RemoteError,
                "^node-2: blocked at management access: the host key differs from "
                "the spec.ssh.knownHosts file or is missing from it; inspect ",
            ),
        ):
            ssh.run(self.hosts[1], "access", "management access", "hostname")

    def test_each_stage_bounds_its_remote_commands(self):
        self.assertEqual(stage_limit({}, "access"), 60)
        self.assertEqual(stage_limit({}, "discover"), 3600)
        self.assertEqual(stage_limit({"NARWHAL_STAGE_TIMEOUT_SECONDS": "90"}, "images"), 90)
        both = {
            "NARWHAL_STAGE_TIMEOUT_SECONDS": "90",
            "NARWHAL_STAGE_IMAGES_TIMEOUT_SECONDS": "2.5",
        }
        self.assertEqual(stage_limit(both, "images"), 2.5)
        # A limit that `timeout` would see as 0.000s would remove the host-side limit.
        for value in ("0", "-1", "inf", "nan", "soon", "0.0001", "0.0009"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "must be finite and at least 0.001"),
            ):
                stage_limit({"NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS": value}, "access")
        self.assertEqual(
            stage_limit({"NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS": "0.001"}, "access"), 0.001
        )

    def sshd_like(self):
        """Put an `ssh` on PATH that runs the remote command as OpenSSH and sshd would."""
        tools = self.root / "sshd-bin"
        tools.mkdir(exist_ok=True)
        fake = tools / "ssh"
        replace_private(fake, (SSHD_LIKE % (PASSWORD + "\n").encode()).encode())
        fake.chmod(0o700)
        # The "host" keeps its command records in a home of its own.
        home = self.root / "host-home"
        home.mkdir(exist_ok=True)
        return patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(home)})

    def interrupt_when(self, *paths):
        """Send this process SIGINT once every path in `paths` exists. Return when it was sent."""
        sent = []

        def interrupt():
            deadline = time.monotonic() + 10
            while not all(path.exists() for path in paths) and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.2)
            sent.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGINT)

        threading.Thread(target=interrupt, daemon=True).start()
        return sent

    def test_an_interrupted_command_is_stopped_on_the_host(self):
        # sshd sends no signal to a command without a terminal when its client dies, so the
        # client must stop the command on the host through a second connection.
        children = self.root / "children"
        script = f"sleep 30 & echo $! > {shlex.quote(str(children))}; wait"
        with self.sshd_like():
            ssh = SSH(self.env, self.root / "logs")
            self.interrupt_when(children)
            began = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                ssh.run(self.hosts[1], "access", "management access", script)
            self.assertLess(time.monotonic() - began, 10)
            self.assert_stopped(children)
            self.assertEqual(list((self.root / "host-home/.cache/narwhal-commands").iterdir()), [])
            self.assertIn("access: stop management access", ssh.log(self.hosts[1]).read_text())
        self.assert_private_logs()

    def test_another_thread_interrupts_a_command_and_it_is_stopped_on_the_host(self):
        # A concurrent stage's instance runs in a worker thread, which Ctrl+C never reaches. The
        # main thread interrupts its commands through their Interruption instead.
        children = self.root / "children"
        script = f"sleep 30 & echo $! > {shlex.quote(str(children))}; wait"
        interruption = hosts.Interruption()
        raised = []

        def worker():
            with hosts.interruptible(interruption):
                try:
                    ssh.run(self.hosts[1], "access", "management access", script)
                except BaseException as error:
                    raised.append(error)
                # The interruption is delivered once, so the cleanup that follows still runs.
                raised.append(ssh.run(self.hosts[1], "access", "cleanup", "echo cleaned"))

        with self.sshd_like():
            ssh = SSH(self.env, self.root / "logs")
            thread = threading.Thread(target=worker)
            thread.start()
            deadline = time.monotonic() + 10
            while not children.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            began = time.monotonic()
            interruption.interrupt()
            thread.join(20)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - began, 10)
            self.assertIsInstance(raised[0], hosts.CommandCancelled)
            self.assertEqual(raised[1], "cleaned")
            self.assert_stopped(children)
            self.assertIn("access: stop management access", ssh.log(self.hosts[1]).read_text())
        self.assert_private_logs()

    def test_an_interruption_between_commands_stops_the_next_one_before_it_starts(self):
        interruption = hosts.Interruption()
        interruption.interrupt()
        ssh = SSH(self.env, self.root / "logs")
        with self.popen() as popen, hosts.interruptible(interruption):
            with self.assertRaises(hosts.CommandCancelled):
                ssh.run(self.hosts[1], "access", "management access", "true")
            self.assertEqual(popen.call_count, 0)
            ssh.run(self.hosts[1], "access", "management access", "true")
            self.assertEqual(popen.call_count, 1)

    def test_an_interruption_as_a_command_ends_stops_the_next_one_before_it_starts(self):
        # The interrupt lands after the command's last look and before it leaves: the
        # command returns what it did, and the thread's next command takes the interrupt.
        interruption = hosts.Interruption()
        ssh = SSH(self.env, self.root / "logs")
        waited = hosts._await

        def ends_then_interrupted(*args, **kwargs):
            waited(*args, **kwargs)
            interruption.interrupt()

        with self.popen() as popen, hosts.interruptible(interruption):
            with patch.object(hosts, "_await", ends_then_interrupted):
                ssh.run(self.hosts[1], "access", "management access", "true")
            self.assertEqual(popen.call_count, 1)
            with self.assertRaises(hosts.CommandCancelled):
                ssh.run(self.hosts[1], "access", "management access", "true")
            self.assertEqual(popen.call_count, 1)
            # Delivered once: what follows, such as cleanup, reaches the host.
            ssh.run(self.hosts[1], "access", "management access", "true")
            self.assertEqual(popen.call_count, 2)

    @contextlib.contextmanager
    def dropping_ssh(self, drops, message="Connection closed by UNKNOWN port 65535", then=""):
        """Put an `ssh` on PATH whose first `drops` connections end before the command starts.

        Each connection adds a line to `self.attempts`. The later ones run the command as sshd
        would, and then `then`.
        """
        self.attempts = self.root / "attempts"
        body = (
            f"echo attempt >> {self.attempts}\n"
            f'if test "$(wc -l < {self.attempts})" -le {drops}; then\n'
            f"  echo {shlex.quote(message)} >&2; exit 255\n"
            "fi\n"
            'bash -c "$last"\n' + then
        )
        home = self.root / "host-home"
        home.mkdir(exist_ok=True)
        with self.fake_ssh(body), patch.dict(os.environ, {"HOME": str(home)}):
            yield

    def attempted(self):
        return len(self.attempts.read_text().splitlines())

    def test_a_connection_dropped_before_the_command_started_is_retried(self):
        # sshd drops a connection past its MaxStartups before the command runs. Nothing ran on the
        # host, so the command is safe to send again, with its input and its password.
        ran, payload = self.root / "ran", self.root / "payload"
        payload.write_bytes(b"synthetic-role-file")
        with self.dropping_ssh(2), patch.object(hosts, "CONNECT_RETRY_S", (0.01, 0.01, 0.01, 0.01)):
            ssh = SSH(self.env, self.root / "logs")
            for host in self.hosts:
                with self.subTest(host=host.id):
                    self.attempts.unlink(missing_ok=True)
                    ran.unlink(missing_ok=True)
                    output = ssh.run(
                        host, "access", "probe", f"echo once >> {ran}; cat", payload=payload
                    )
                    self.assertEqual(output, "synthetic-role-file")
                    self.assertEqual(ran.read_text(), "once\n")
                    self.assertEqual(self.attempted(), 3)
                    log = ssh.log(host).read_text()
                    self.assertEqual(
                        log.count("exit=255\nConnection closed by UNKNOWN port 65535"), 2
                    )
                    for retry in ("retry 1 of 4 in 0.01s", "retry 2 of 4 in 0.01s"):
                        self.assertIn(
                            f"the connection failed before the command started; {retry}", log
                        )
                    self.assertNotIn("retry 3 of 4", log)
        self.assert_private_logs()

    def test_a_retried_command_reads_its_fed_input_once(self):
        # The feed writes nothing until the command starts, so a dropped connection read none.
        feeds = []

        def feed(sink):
            feeds.append(sink)
            sink.write(b"synthetic-tree")

        with self.dropping_ssh(1), patch.object(hosts, "CONNECT_RETRY_S", (0.01,)):
            ssh = SSH(self.env, self.root / "logs")
            output = ssh.run(self.hosts[1], "access", "probe", "cat", feed=feed)
        self.assertEqual(output, "synthetic-tree")
        self.assertEqual((len(feeds), self.attempted()), (1, 2))

    def test_a_connection_lost_after_the_command_started_is_not_retried(self):
        # The command reported its start, so it may have changed the host: it runs once.
        ran = self.root / "ran"
        with (
            self.dropping_ssh(0, then="exit 255"),
            patch.object(hosts, "CONNECT_RETRY_S", (0.01, 0.01)),
        ):
            ssh = SSH(self.env, self.root / "logs")
            with self.assertRaisesRegex(RemoteError, "^node-2: blocked at probe; inspect "):
                ssh.run(self.hosts[1], "access", "probe", f"echo once >> {ran}")
            self.assertEqual((ran.read_text(), self.attempted()), ("once\n", 1))
            self.assertNotIn("retry", ssh.log(self.hosts[1]).read_text())

    def test_the_retries_of_a_dropped_connection_are_bounded_and_name_the_cause(self):
        ran = self.root / "ran"
        script = f"echo once >> {ran}"
        with self.dropping_ssh(99), patch.object(hosts, "CONNECT_RETRY_S", (0.01, 0.01, 0.01)):
            ssh = SSH(self.env, self.root / "logs")
            with self.assertRaisesRegex(
                RemoteError,
                "^node-2: blocked at probe: the SSH connection failed before the command "
                "started, on each of 4 attempts: Connection closed by UNKNOWN port 65535; "
                "inspect ",
            ):
                ssh.run(self.hosts[1], "access", "probe", script)
            self.assertEqual(self.attempted(), 4)
            # A retry later than the connection timeout after the first attempt never starts.
            self.attempts.unlink()
            with (
                patch.object(hosts, "CONNECT_TIMEOUT_S", 0),
                self.assertRaisesRegex(
                    RemoteError,
                    "blocked at probe: the SSH connection failed before the command started: "
                    "Connection closed by UNKNOWN port 65535; inspect ",
                ),
            ):
                ssh.run(self.hosts[1], "access", "probe", script)
            self.assertEqual(self.attempted(), 1)
        self.assertFalse(ran.exists())

    def test_a_refused_login_or_host_key_is_not_retried(self):
        for refusal, cause in (
            ("operator@synthetic.invalid: Permission denied (publickey).", "probe; inspect "),
            ("Host key verification failed.", "probe: the host key differs from "),
        ):
            with (
                self.subTest(refusal=refusal),
                self.dropping_ssh(99, message=refusal),
                patch.object(hosts, "CONNECT_RETRY_S", (0.01, 0.01)),
            ):
                self.attempts.unlink(missing_ok=True)
                ssh = SSH(self.env, self.root / "logs")
                with self.assertRaisesRegex(RemoteError, f"^node-2: blocked at {cause}"):
                    ssh.run(self.hosts[1], "access", "probe", "true")
                self.assertEqual(self.attempted(), 1)

    def pausing(self, ssh):
        """Return an event that is set once a command of `ssh` waits to retry its connection."""
        waiting = threading.Event()
        pause = ssh._pause

        def paused(*args):
            waiting.set()
            return pause(*args)

        ssh._pause = paused
        return waiting

    def test_an_interrupt_cancels_a_command_that_waits_to_retry_its_connection(self):
        interruption = hosts.Interruption()
        errors: list[BaseException] = []

        def run():
            try:
                with hosts.interruptible(interruption):
                    ssh.run(self.hosts[1], "access", "probe", "true")
            except BaseException as error:
                errors.append(error)

        with self.dropping_ssh(99), patch.object(hosts, "CONNECT_RETRY_S", (20.0,)):
            ssh = SSH(self.env, self.root / "logs")
            waiting = self.pausing(ssh)
            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(waiting.wait(10))
            interruption.interrupt()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(self.attempted(), 1)
        self.assertIsInstance(errors[0], hosts.CommandCancelled)
        self.assertIn("probe was interrupted before it started", str(errors[0]))

    def test_cancel_ends_a_command_that_waits_to_retry_its_connection(self):
        errors: list[BaseException] = []

        def run():
            try:
                ssh.run(self.hosts[1], "access", "probe", "true")
            except BaseException as error:
                errors.append(error)

        with self.dropping_ssh(99), patch.object(hosts, "CONNECT_RETRY_S", (20.0,)):
            ssh = SSH(self.env, self.root / "logs")
            waiting = self.pausing(ssh)
            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(waiting.wait(10))
            # The wait is registered under the lock that `cancel` takes.
            while not ssh._pausing:
                time.sleep(0.01)
            ssh.cancel()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(self.attempted(), 1)
        self.assertIsInstance(errors[0], RemoteError)
        self.assertIn("the SSH connection failed before the command started", str(errors[0]))

    def logging_in(self, jump=False):
        """Run six commands at once and return how many connections were logging in at once.

        The stand-in for `ssh` takes 0.2 s to log in, before the command starts.
        """
        live, peaks = self.root / "live", self.root / "peaks"
        live.mkdir()
        body = (
            f'touch {live}/"$$"; ls {live} | wc -l >> {peaks}; sleep 0.2; rm {live}/"$$"\n'
            'exec bash -c "$last"'
        )
        home = self.root / "host-home"
        home.mkdir()
        env = (
            {**self.env, "NARWHAL_SSH_JUMP": "operator@jump.example.invalid"} if jump else self.env
        )
        with self.fake_ssh(body), patch.dict(os.environ, {"HOME": str(home)}):
            ssh = SSH(env, self.root / "logs")
            threads = [
                threading.Thread(
                    target=ssh.run, args=(self.hosts[1], "access", f"check {n}", "true")
                )
                for n in range(6)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        counts = [int(line) for line in peaks.read_text().split()]
        self.assertEqual(len(counts), 6)
        return max(counts)

    def test_connections_that_log_in_share_the_startup_limit_across_threads(self):
        # sshd drops connections past its MaxStartups, which counts the connections still logging
        # in. So the commands of every thread, such as stage instances and their live checks, have
        # at most that many logging in at once.
        self.assertEqual((hosts.SSH_STARTUPS, hosts.STARTUPS, hosts._startups.slots), (10, 8, 8))
        hosts.limit_startups(2)
        self.addCleanup(hosts.limit_startups, hosts.STARTUPS)
        self.assertLessEqual(self.logging_in(), 2)

    def test_a_jump_host_halves_the_connections_that_log_in_at_once(self):
        # Through a jump host a command opens two connections, and both may reach one sshd.
        hosts.limit_startups(2)
        self.addCleanup(hosts.limit_startups, hosts.STARTUPS)
        self.assertEqual(self.logging_in(jump=True), 1)

    def test_a_command_gives_up_its_startup_slot_once_it_started(self):
        # Only a connection that is logging in counts against MaxStartups, so a command that
        # runs for an hour holds no other command back.
        hosts.limit_startups(1)
        self.addCleanup(hosts.limit_startups, hosts.STARTUPS)
        began, finish = self.root / "began", self.root / "finish"
        long = f"touch {began}; while ! test -e {finish}; do sleep 0.02; done; echo long"
        results = []
        with self.sshd_like():
            ssh = SSH(self.env, self.root / "logs")
            first = threading.Thread(
                target=lambda: results.append(ssh.run(self.hosts[1], "access", "long", long))
            )
            first.start()
            deadline = time.monotonic() + 10
            while not began.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            second = threading.Thread(
                target=lambda: results.append(
                    ssh.run(self.hosts[1], "access", "short", "echo short")
                )
            )
            second.start()
            second.join(20)
            self.assertEqual(results, ["short"])
            self.assertTrue(first.is_alive())
            finish.touch()
            first.join(20)
        self.assertEqual(results, ["short", "long"])

    def test_a_command_waiting_for_a_startup_slot_is_cancelled_by_an_interrupt(self):
        hosts.limit_startups(1)
        self.addCleanup(hosts.limit_startups, hosts.STARTUPS)
        interruption = hosts.Interruption()
        waiting = threading.Event()
        errors: list[BaseException] = []

        def run():
            try:
                with hosts.interruptible(interruption):
                    waiting.set()
                    ssh.run(self.hosts[0], "access", "waits", "true")
            except BaseException as error:
                errors.append(error)

        holder = hosts._Startup(hosts._startups, 1)
        holder.acquire(None, "holder", "held")
        self.addCleanup(holder.release)
        with self.sshd_like():
            ssh = SSH(self.env, self.root / "logs")
            thread = threading.Thread(target=run)
            thread.start()
            waiting.wait(5)
            time.sleep(0.3)
            interruption.interrupt()
            thread.join(5)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], hosts.CommandCancelled)
        self.assertIn("waits was interrupted before it started", str(errors[0]))

    def test_parallel_calls_run_under_the_caller_s_interruption(self):
        interruption = hosts.Interruption()
        with hosts.interruptible(interruption):
            found = [
                result
                for _, result in hosts.parallel(
                    None, lambda _: hosts.current_interruption(), range(3), 3
                )
            ]
        self.assertEqual(found, [interruption] * 3)
        self.assertIsNone(hosts.current_interruption())

    def test_an_interrupt_after_the_client_exited_stays_an_interrupt(self):
        # Ctrl+C can land after `ssh` exited and was reaped, so its process group is gone and
        # killing it raises ESRCH. The interrupt must still reach the caller.
        class Exited:
            pid = 4242
            returncode = 0
            stdin = SimpleNamespace(write=lambda data: None, flush=lambda: None, close=lambda: None)

            def __init__(self, *args, **kwargs):
                self.stdout, self.stderr = io.BytesIO(), io.BytesIO()

            def wait(self, timeout=None):
                if timeout is not None:
                    raise KeyboardInterrupt
                return 0

        def gone(pid, sig):
            raise ProcessLookupError(3, "No such process")

        ssh = SSH(self.env, self.root / "logs")
        with (
            patch("narwhal.deployment.hosts.subprocess.Popen", Exited),
            patch("narwhal.deployment.hosts.os.killpg", gone),
            patch.object(SSH, "stop"),
            self.assertRaises(KeyboardInterrupt),
        ):
            ssh.run(self.hosts[1], "router-start", "management access", "true")

    def test_an_interrupt_stops_the_commands_that_other_threads_run(self):
        first, second = self.root / "first", self.root / "second"
        scripts = {
            path: f"sleep 30 & echo $! > {shlex.quote(str(path))}; wait" for path in (first, second)
        }
        with self.sshd_like():
            ssh = SSH(self.env, self.root / "logs")
            self.interrupt_when(first, second)
            began = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                for _ in hosts.parallel(
                    ssh,
                    lambda job: ssh.run(job[0], "access", "management access", scripts[job[1]]),
                    zip(self.hosts, scripts, strict=True),
                    2,
                ):
                    pass
            self.assertLess(time.monotonic() - began, 10)
            self.assert_stopped(first)
            self.assert_stopped(second)

    def child_only_timeout(self):
        """Put first on PATH a `timeout` that signals only its child, as uutils does."""
        tools = self.root / "child-only-timeout"
        tools.mkdir(exist_ok=True)
        (tools / "timeout").write_text(CHILD_ONLY_TIMEOUT)
        (tools / "timeout").chmod(0o700)
        return patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"})

    def test_a_host_command_keeps_the_default_sigint_and_sigquit(self):
        # A background job of a shell without job control ignores SIGINT and SIGQUIT. A `timeout`
        # that sets no handlers of its own passes that on to the script.
        script = "awk '/^SigIgn:/ { print $2 }' /proc/$$/status"
        for tools in ("host", "child-only"):
            with (
                self.subTest(timeout=tools),
                self.child_only_timeout() if tools == "child-only" else contextlib.nullcontext(),
                self.sshd_like(),
            ):
                ssh = SSH(self.env, self.root / "logs")
                ignored = int(ssh.run(self.hosts[1], "access", "signals", script), 16)
                self.assertEqual(ignored & (1 << (signal.SIGINT - 1)), 0, "SIGINT is ignored")
                self.assertEqual(ignored & (1 << (signal.SIGQUIT - 1)), 0, "SIGQUIT is ignored")

    def test_an_interrupt_stops_every_host_at_once(self):
        # Each command outlives SIGTERM, so each host takes KILL_AFTER_S to stop.
        first, second = self.root / "first", self.root / "second"
        scripts = {
            path: f"trap '' TERM; sleep 30 & echo $! > {shlex.quote(str(path))}; wait"
            for path in (first, second)
        }
        with self.sshd_like(), patch("narwhal.deployment.hosts.KILL_AFTER_S", 3):
            ssh = SSH(self.env, self.root / "logs")
            sent = self.interrupt_when(first, second)
            with self.assertRaises(KeyboardInterrupt):
                for _ in hosts.parallel(
                    ssh,
                    lambda job: ssh.run(job[0], "access", "management access", scripts[job[1]]),
                    zip(self.hosts, scripts, strict=True),
                    2,
                ):
                    pass
            stopped = time.monotonic() - sent[0]
            self.assert_stopped(first)
            self.assert_stopped(second)
        # Stopping the hosts one after another would take twice KILL_AFTER_S.
        self.assertGreater(stopped, 2.5)
        self.assertLess(stopped, 5)

    def test_a_command_that_cannot_be_recorded_does_not_run(self):
        # Without its record, neither the group kill nor `stop_script` could reach it.
        ran = self.root / "ran"
        home = self.root / "host-home"
        for blocked in (home / ".cache", home / ".cache/narwhal-commands"):
            with self.subTest(blocked=str(blocked.relative_to(home))), self.sshd_like():
                blocked.mkdir(parents=True, exist_ok=True)
                blocked.chmod(0o500)
                try:
                    ssh = SSH(self.env, self.root / "logs")
                    with self.assertRaisesRegex(
                        RemoteError,
                        r"cannot create .*/\.cache/narwhal-commands to record the command",
                    ):
                        ssh.run(self.hosts[1], "access", "management access", f"touch {ran}")
                    self.assertFalse(ran.exists())
                finally:
                    blocked.chmod(0o700)
                    ran.unlink(missing_ok=True)

    def test_a_command_whose_parent_is_not_its_timeout_does_not_run_or_kill_a_group(self):
        tools = self.root / "stranger-timeout"
        tools.mkdir()
        sentinel = self.root / "sentinel"
        (tools / "timeout").write_text(STRANGER_TIMEOUT % str(sentinel))
        (tools / "timeout").chmod(0o700)
        ran = self.root / "ran"
        with (
            patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"}),
            self.sshd_like(),
        ):
            ssh = SSH(self.env, self.root / "logs")
            with contextlib.suppress(RemoteError, RemoteTimeout):
                ssh.run(self.hosts[1], "access", "management access", f"touch {ran}")
        pid = int(sentinel.read_text())

        def stop_sentinel():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

        self.addCleanup(stop_sentinel)
        time.sleep(0.2)
        os.kill(pid, 0)  # The sentinel in the other process group still runs.
        self.assertFalse(ran.exists(), "the command ran under a process that is not its timeout")
        log = ssh.log(self.hosts[1]).read_text()
        self.assertIn("the parent of the command is not its timeout", log)

    def test_a_recorded_process_id_with_a_leading_zero_kills_no_group(self):
        # dash reads `kill -- -01` as `kill -- -1`. The fake `timeout` records 01 and reports a time
        # limit. A shell function stands in for `kill`, so nothing is signalled.
        tools = self.root / "zero-timeout"
        tools.mkdir()
        (tools / "timeout").write_text(
            "#!/bin/sh\n"
            'for argument; do case "$argument" in narwhal-*) token=${argument#narwhal-} ;; esac; '
            "done\n"
            'echo 01 > "$HOME/.cache/narwhal-commands/$token"\n'
            "exit 124\n"
        )
        (tools / "timeout").chmod(0o700)
        home = self.root / "host-home"
        home.mkdir()
        calls = self.root / "kill-calls"
        script = f'kill() {{ echo "$*" >> {shlex.quote(str(calls))}; }}\n' + bounded(
            "true", 1, "0" * 32
        )
        result = subprocess.run(
            ["sh", "-c", script],
            env={**os.environ, "HOME": str(home), "PATH": f"{tools}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertFalse(calls.exists(), calls.read_text() if calls.exists() else "")

    def test_the_command_record_follows_no_symbolic_link(self):
        token = SimpleNamespace(hex="ab" * 16)
        records = self.root / "host-home/.cache/narwhal-commands"
        records.mkdir(parents=True, mode=0o700)
        victim = self.root / "victim"
        victim.write_text("untouched\n")
        (records / token.hex).symlink_to(victim)
        with self.sshd_like(), patch("narwhal.deployment.hosts.uuid.uuid4", return_value=token):
            ssh = SSH(self.env, self.root / "logs")
            self.assertEqual(ssh.run(self.hosts[1], "access", "probe", "echo ran"), "ran")
        self.assertEqual(victim.read_text(), "untouched\n")
        self.assertEqual(list(records.iterdir()), [])

    def test_a_record_directory_that_others_can_write_is_refused(self):
        records = self.root / "host-home/.cache/narwhal-commands"
        records.mkdir(parents=True)
        ran = self.root / "ran"
        for mode in (0o770, 0o707, 0o1777):
            records.chmod(mode)
            with self.subTest(mode=oct(mode)), self.sshd_like():
                ssh = SSH(self.env, self.root / "logs")
                with self.assertRaisesRegex(
                    RemoteError,
                    r"\.cache/narwhal-commands is writable by other users; run chmod go-w on it",
                ):
                    ssh.run(self.hosts[1], "access", "probe", f"touch {ran}")
                self.assertFalse(ran.exists())
        self.assertEqual(oct(records.stat().st_mode & 0o7777), oct(0o1777))
        records.rmdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        records.symlink_to(elsewhere)
        with self.sshd_like():
            ssh = SSH(self.env, self.root / "logs")
            with self.assertRaisesRegex(RemoteError, "is a symbolic link or belongs to another"):
                ssh.run(self.hosts[1], "access", "probe", f"touch {ran}")
        self.assertFalse(ran.exists())

    def test_a_supervisor_input_reaches_standard_input_and_no_log_or_argument_list(self):
        secret = "engine-key-that-must-stay-private"
        target = self.root / "unit.env"
        started = []
        real = subprocess.Popen

        def recording(args, **kwargs):
            started.append(list(args))
            return real(args, **kwargs)

        with (
            self.sshd_like(),
            patch("narwhal.deployment.hosts.subprocess.Popen", recording),
        ):
            ssh = SSH(self.env, self.root / "logs")
            runner = remote.SSHRunner(ssh, self.hosts[0], "sidecar-start")
            result = runner(
                ["sh", "-c", 'cat > "$1"', "sh", str(target)],
                input=f'NARWHAL_ENGINE_API_KEY="{secret}"\n',
            )
            empty = runner(["sh", "-c", "cat"])
        self.assertEqual((result.returncode, empty.returncode, empty.stdout), (0, 0, ""))
        self.assertEqual(target.read_text(), f'NARWHAL_ENGINE_API_KEY="{secret}"\n')
        encoded = base64.b64encode(secret.encode()).decode()[:16]
        arguments = json.dumps(started)
        log = ssh.log(self.hosts[0]).read_text()
        for text in (arguments, log):
            self.assertNotIn(secret, text)
            self.assertNotIn(encoded, text)

    def test_the_host_stops_a_command_that_exceeds_its_time_limit(self):
        # `timeout` on the "host" must stop the script and its child, whether the script
        # leaves at SIGTERM or ignores it until SIGKILL.
        # The host's own `timeout`, and one that signals only its child, must both stop it.
        children = self.root / "children"
        self.env["NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS"] = "0.5"
        child_only = self.root / "child-only-timeout"
        child_only.mkdir()
        (child_only / "timeout").write_text(CHILD_ONLY_TIMEOUT)
        (child_only / "timeout").chmod(0o700)
        cases = [
            (tools, host, ignore)
            for tools in ("host", "child-only")
            for host, ignore in ((self.hosts[0], ""), (self.hosts[1], ""), (self.hosts[1], "x"))
        ]
        for tools, host, ignore in cases:
            script = f"sleep 30 & echo $! > {shlex.quote(str(children))}; wait"
            if ignore:
                script = "trap '' TERM; " + script
            path = os.environ["PATH"]
            if tools == "child-only":
                path = f"{child_only}:{path}"
            with (
                self.subTest(timeout=tools, host=host.id, ignores_term=bool(ignore)),
                patch.dict(os.environ, {"PATH": path}),
                self.sshd_like(),
                patch("narwhal.deployment.hosts.HOST_GRACE_S", 60.0),
                patch("narwhal.deployment.hosts.KILL_AFTER_S", 1),
            ):
                ssh = SSH(self.env, self.root / "logs")
                started = time.monotonic()
                with self.assertRaisesRegex(
                    RemoteTimeout,
                    f"^{host.id}: management access exceeded the 0.5s access time limit",
                ) as raised:
                    ssh.run(host, "access", "management access", script)
                self.assertLess(time.monotonic() - started, 10)
                self.assertEqual(raised.exception.stage, "access")
                self.assertEqual(raised.exception.context["host"], host.id)
                self.assert_stopped(children)
                self.assertIn(
                    "timeout=0.5s; the host stopped the command",
                    ssh.log(host).read_text(),
                )
        self.assert_private_logs()

    def test_a_host_that_stops_answering_is_cut_off_with_the_local_client(self):
        # The fake ssh never runs the command, as a host that stopped answering would not.
        children = self.root / "children"
        self.env["NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS"] = "0.5"
        body = f"sleep 30 & echo $! > {shlex.quote(str(children))}\nwait"
        for host in self.hosts:
            # The second connection that stops the command gets no answer either.
            with (
                self.subTest(host=host.id),
                self.fake_ssh(body),
                patch("narwhal.deployment.hosts.HOST_GRACE_S", 0.5),
                patch("narwhal.deployment.hosts.STOP_LIMIT_S", 0.5),
            ):
                ssh = SSH(self.env, self.root / "logs")
                with self.assertRaisesRegex(RemoteTimeout, f"^{host.id}: management access"):
                    ssh.run(host, "access", "management access", "hostname")
                self.assert_stopped(children)
                self.assertIn("timeout=0.5s; the host did not answer", ssh.log(host).read_text())
        self.assert_private_logs()

    def listening_ssh(self, record: Path, listen_for: float = 60):
        """Return a fake `ssh` that listens on each -L socket for `listen_for` seconds.

        OpenSSH listens once it has logged in, and so does the fake. It writes its process ID and
        forwards to `record`. `ssh` gets no other environment, so the script names the interpreter
        and the record itself.
        """
        listener = self.root / "listener.py"
        listener.write_text(LISTENER)
        python, script = shlex.quote(sys.executable), shlex.quote(str(listener))
        return self.fake_ssh(
            f'LISTEN_FOR={listen_for} exec {python} {script} {shlex.quote(str(record))} "$@"'
        )

    def test_forwards_hold_while_the_block_runs_and_their_ssh_stops_after(self):
        record = self.root / "forward.record"
        ports = {"router": ("10.0.0.1", 8080), "prometheus": ("::1", 9090)}
        with self.listening_ssh(record):
            ssh = SSH(self.env, self.root / "logs")
            with ssh.forward(self.hosts[0], "trial", ports) as held:
                pid, *specs = record.read_text().splitlines()
                sockets = dict(held.sockets)
                directory = sockets["router"].parent
                # Only this user can reach the forwards' directory.
                self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
                for path in sockets.values():
                    with socket.socket(socket.AF_UNIX) as probe:
                        probe.connect(str(path))
                held.check()
        self.assertEqual(set(sockets), {"router", "prometheus"})
        self.assertEqual(
            specs,
            [
                f"{sockets['router']}:10.0.0.1:8080",
                f"{sockets['prometheus']}:[::1]:9090",
            ],
        )
        self.assertFalse(directory.exists())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("the forward's ssh outlived its block")
        log = (self.root / "logs" / "node-1.log").read_text()
        self.assertIn("[forwards of trial]", log)
        self.assert_private_logs()

    def test_a_forward_whose_ssh_exits_inside_the_block_fails_its_check(self):
        record = self.root / "forward.record"
        with self.listening_ssh(record, listen_for=0.5):
            ssh = SSH(self.env, self.root / "logs")
            with ssh.forward(self.hosts[0], "trial", {"router": ("10.0.0.1", 8000)}) as held:
                held.check()
                deadline = time.monotonic() + 5
                while held.process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                with self.assertRaisesRegex(RemoteError, "node-1: .*ssh exited 0"):
                    held.check()

    def test_a_forward_whose_ssh_exits_names_the_host_and_status(self):
        with self.fake_ssh("exit 255"):
            ssh = SSH(self.env, self.root / "logs")
            with (
                self.assertRaisesRegex(RemoteError, "node-2: .*forward /.*ssh exited 255"),
                ssh.forward(self.hosts[1], "trial", {"router": ("10.0.0.2", 8000)}),
            ):
                self.fail("the block ran without its forward")

    def test_a_forward_that_never_listens_times_out_and_stops_its_ssh(self):
        record = self.root / "silent.pid"
        body = f"echo $$ > {shlex.quote(str(record))}; exec sleep 60"
        with self.fake_ssh(body), patch.object(hosts, "CONNECT_TIMEOUT_S", 0.5):
            ssh = SSH(self.env, self.root / "logs")
            with (
                self.assertRaisesRegex(RemoteError, "no forward listened within 0.5s"),
                ssh.forward(self.hosts[1], "trial", {"router": ("10.0.0.2", 8000)}),
            ):
                self.fail("the block ran without its forward")
        self.assert_stopped(record)

    def test_a_host_without_coreutils_timeout_is_named(self):
        tools = self.root / "host-bin"
        tools.mkdir()
        (tools / "sh").symlink_to(shutil.which("sh"))
        shell = shutil.which("sh")
        with self.fake_ssh(f'PATH={shlex.quote(str(tools))} exec {shell} -c "$last"'):
            ssh = SSH(self.env, self.root / "logs")
            with self.assertRaisesRegex(
                RemoteError,
                "^node-2: blocked at management access: the host lacks the coreutils timeout "
                "command; inspect ",
            ):
                ssh.run(self.hosts[1], "access", "management access", "hostname")

    def test_a_failed_checkpoint_hash_names_the_reason_the_command_reports(self):
        ssh = SSH(self.env, self.root / "logs")
        model = self.root / "model"
        model.mkdir()
        (model / "config.json").write_text("{}")
        (self.root / "outside.json").write_text("{}")
        (model / "extra-out.json").symlink_to("../outside.json")
        payload = self.root / "payload"
        payload.write_text(json.dumps({"model_dir": str(model)}))
        script = "python3 -c " + shlex.quote(Path(checkpoint.__file__).read_text())
        remote = subprocess.run(
            ["sh", "-c", script], input=payload.read_bytes(), capture_output=True
        )
        self.assertEqual(remote.returncode, 1)
        host = self.hosts[0]
        for reason, message in (
            (
                checkpoint.FAILURE,
                f"^{host.id}: blocked at hash checkpoint files: checkpoint entry resolves "
                r"outside the model directory: extra-out\.json; inspect ",
            ),
            (None, f"^{host.id}: blocked at hash checkpoint files; inspect "),
        ):
            with (
                self.subTest(reason=reason),
                self.popen((remote.returncode, remote.stdout, b"ssh notice\n" + remote.stderr)),
                self.assertRaisesRegex(RemoteError, message),
            ):
                ssh.run(
                    host,
                    "discover",
                    "hash checkpoint files",
                    script,
                    payload=payload,
                    reason=reason,
                )

    def test_tunnel_reuses_inventory_authentication_and_opens_no_remote_shell(self):
        ssh = SSH(self.env, self.root / "logs")
        calls = []

        def execute(args, **kwargs):
            calls.append(args)
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("ExitOnForwardFailure=yes", args)
            self.assertIn("ServerAliveInterval=30", args)
            self.assertIn("-N", args)
            self.assertNotIn("-t", args)
            self.assertEqual(args[args.index("-L") + 1], "127.0.0.1:18000:127.0.0.1:8000")
            self.assertIn(args[-1], [self.env[h.ssh_env] for h in self.hosts])
            self.assertNotIn(PASSWORD, " ".join(args))
            helper = kwargs["env"].get("SSH_ASKPASS")
            if helper:
                self.assertEqual(askpass_answer(helper), (PASSWORD + "\n").encode())
            return SimpleNamespace(wait=lambda: 0)

        with patch("narwhal.deployment.hosts.subprocess.Popen", side_effect=execute):
            for host in self.hosts:
                ssh.tunnel(host, ["127.0.0.1:18000:127.0.0.1:8000"])
        self.assertEqual([args[0] for args in calls], ["ssh", "ssh"])
        self.assert_private_logs()
        with (
            patch(
                "narwhal.deployment.hosts.subprocess.Popen",
                return_value=SimpleNamespace(wait=lambda: 255),
            ),
            self.assertRaisesRegex(RemoteError, "^node-1: blocked at service tunnel"),
        ):
            ssh.tunnel(self.hosts[0], ["127.0.0.1:18000:127.0.0.1:8000"])

    def test_a_stop_signal_closes_the_tunnel_and_its_ssh(self):
        # Ctrl+C reaches `ssh` through the terminal's process group, but SIGTERM and SIGHUP
        # reach only `narwhal`, so each signal goes to `narwhal` alone.
        inventory = self.root / "hosts.json"
        router = {"id": "node-1", "ssh_env": "NODE_2_SSH", "roles": ["router", "engine-1"]}
        inventory.write_text(json.dumps({"hosts": [router]}))
        program = "import sys; from narwhal.dev.cli import main; sys.exit(main())"
        fleet, _ = fleet_files.write(environment(self.root), self.root / "fleet-file")
        tunnel = [sys.executable, "-c", program, "deploy", "tunnel", "--hosts", str(inventory)]
        tunnel += ["--fleet", str(fleet)]
        for stop, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)):
            with self.subTest(signal=stop.name):
                record = self.root / f"ssh-{stop.name}.pid"
                started = shlex.quote(str(record))
                with self.fake_ssh(
                    f"echo $$ > {started}.new && mv {started}.new {started}\nexec sleep 60"
                ):
                    narwhal = subprocess.Popen(
                        [*tunnel, "--forward", "18000:8000"],
                        cwd=self.root,
                        env={**os.environ, **self.env},
                        stdout=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                self.addCleanup(narwhal.kill)
                deadline = time.monotonic() + 30
                while not record.exists():
                    self.assertIsNone(narwhal.poll(), "the tunnel ended before ssh started")
                    self.assertLess(time.monotonic(), deadline, "ssh did not start")
                    time.sleep(0.05)
                self.addCleanup(self.kill_quietly, int(record.read_text()))
                os.kill(narwhal.pid, stop)
                self.assertEqual(narwhal.wait(30), code)
                self.assert_stopped(record)

    @staticmethod
    def kill_quietly(pid):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)

    def test_role_shell_allocates_a_terminal(self):
        ssh = SSH(self.env, self.root / "logs")
        with patch(
            "narwhal.deployment.hosts.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0),
        ) as run:
            ssh.shell(self.hosts[1], "exec bash -l")
        args = run.call_args.args[0]
        self.assertIn("-t", args)
        self.assertNotIn("BatchMode=yes", args)
        self.assertEqual(args[-1], "sh -c " + shlex.quote("exec bash -l"))


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "NODE_1_SSH": "operator@one.example.invalid",
            "NODE_1_PASSWORD": PASSWORD,
            "NODE_2_SSH": "operator@two.example.invalid",
        }
        self.entries = [
            {
                "id": "node-1",
                "ssh_env": "NODE_1_SSH",
                "password_env": "NODE_1_PASSWORD",
                "roles": ["router", "engine-1"],
            },
            {"id": "node-2", "ssh_env": "NODE_2_SSH", "password_env": None, "roles": ["engine-2"]},
        ]

    def inventory(self, folder):
        path = Path(folder) / "hosts.json"
        path.write_text(json.dumps({"hosts": self.entries}))
        return path

    def test_roles_resolve_to_one_authentication_entry(self):
        with tempfile.TemporaryDirectory() as folder:
            inventory = self.inventory(folder)
            self.assertNotIn(PASSWORD, inventory.read_text())
            hosts = load_hosts(inventory, self.env)
            router = next(h for h in hosts if "router" in h.roles)
            engine = next(h for h in hosts if "engine-1" in h.roles)
            self.assertIs(router, engine)
            self.assertEqual(len(hosts), 2)
            self.env["NODE_2_SSH"] = self.env["NODE_1_SSH"]
            with self.assertRaisesRegex(ValueError, "combine roles"):
                load_hosts(inventory, self.env)

    def test_a_host_id_may_start_with_a_digit_as_a_fleet_s_host_name_may(self):
        with tempfile.TemporaryDirectory() as folder:
            self.entries[1]["id"] = "4090-1"
            hosts = load_hosts(self.inventory(folder), self.env)
            self.assertEqual([host.id for host in hosts], ["node-1", "4090-1"])

    def test_duplicate_roles_and_missing_credentials_fail_locally(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.inventory(folder)
            del self.env["NODE_1_PASSWORD"]
            with self.assertRaisesRegex(ValueError, "NODE_1_PASSWORD is unset"):
                load_hosts(path, self.env)
            self.env["NODE_1_PASSWORD"] = "synthetic"
            self.entries[1]["roles"].append("router")
            path = self.inventory(folder)
            with self.assertRaisesRegex(ValueError, "one owner"):
                load_hosts(path, self.env)


if __name__ == "__main__":
    unittest.main()
