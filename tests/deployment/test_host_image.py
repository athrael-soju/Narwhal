"""The narwhal-host entry point refuses a remapped user namespace and any /dev but a read-only bind.

The bind must be of the host's /dev.
"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import host_image
from tests import source_tree

IDENTITY = "         0          0 4294967295\n"
# A container's /proc/self/mountinfo rows: its root, then the /dev it was given.
ROOT = "500 400 0:52 / / rw,relatime master:1 - overlay overlay rw,lowerdir=/l\n"
DEVICE_TMPFS = "501 500 0:55 / /dev rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755\n"
# The host's /dev, bind-mounted read-only and read-write.
HOST_DEV_RO = "503 500 0:5 / /dev ro,nosuid,relatime master:2 - devtmpfs udev rw,size=10k\n"
HOST_DEV_RW = "502 500 0:5 / /dev rw,nosuid,relatime master:2 - devtmpfs udev rw,size=10k\n"
# `--tmpfs /dev:ro,dev`: read-only, and holding only the nodes Docker made.
READ_ONLY_TMPFS = "504 500 0:57 / /dev ro,nosuid,noexec,relatime - tmpfs tmpfs rw,mode=755\n"
# A read-only bind of one directory of the host's devtmpfs.
SUBDIRECTORY = "505 500 0:5 /dri /dev ro,relatime master:2 - devtmpfs udev rw,size=10k\n"
FOLDERS: list[tempfile.TemporaryDirectory] = []


def proc(uid: str = IDENTITY, gid: str = IDENTITY, dev: str = HOST_DEV_RO) -> Path:
    scratch = tempfile.TemporaryDirectory()
    FOLDERS.append(scratch)
    folder = Path(scratch.name)
    (folder / "uid_map").write_text(uid)
    (folder / "gid_map").write_text(gid)
    (folder / "mountinfo").write_text(ROOT + dev)
    return folder


class UserNamespaceTests(unittest.TestCase):
    def test_only_the_full_identity_map_passes(self) -> None:
        self.assertTrue(host_image.identity_map(IDENTITY))
        for text in (
            "0 100000 65536\n",  # userns-remap
            "0 1000 1\n1 100000 65536\n",  # rootless Docker
            "0 0 65536\n",
            "",
        ):
            self.assertFalse(host_image.identity_map(text), text)

    def test_a_remapped_namespace_is_refused(self) -> None:
        self.assertEqual(host_image.problems(proc()), [])
        refused = host_image.problems(proc(uid="0 100000 65536\n"))
        self.assertEqual(len(refused), 1)
        self.assertIn("uid_map is not the host's identity map", refused[0])
        self.assertIn("--userns host", refused[0])
        self.assertIn("gid_map", host_image.problems(proc(gid="0 100000 65536\n"))[0])


# A container host's /dev, a tmpfs LXD made, bind-mounted read-only, and a tmpfs Docker made.
CONTAINER_HOST_DEV_RO = "506 500 0:61 / /dev ro,relatime master:3 - tmpfs none rw,size=492k\n"
DOCKER_TMPFS_RO = "507 500 0:62 / /dev ro,relatime - tmpfs tmpfs rw,mode=755\n"


class DeviceTests(unittest.TestCase):
    def test_a_container_host_s_dev_passes_by_its_device_number(self) -> None:
        # The host step passes its /dev's major:minor. A bind keeps it, and Docker's tmpfs does not.
        self.assertTrue(host_image.host_dev(ROOT + CONTAINER_HOST_DEV_RO, "0:61"))
        self.assertFalse(host_image.host_dev(ROOT + CONTAINER_HOST_DEV_RO))
        self.assertFalse(host_image.host_dev(ROOT + DOCKER_TMPFS_RO, "0:61"))
        writable = CONTAINER_HOST_DEV_RO.replace(" ro,", " rw,")
        self.assertFalse(host_image.host_dev(ROOT + writable, "0:61"))
        with patch.dict("os.environ", {host_image.HOST_DEV_ENV: "0:61"}):
            self.assertEqual(host_image.problems(proc(dev=CONTAINER_HOST_DEV_RO)), [])
        with patch.dict("os.environ", {host_image.HOST_DEV_ENV: ""}):
            [problem] = host_image.problems(proc(dev=CONTAINER_HOST_DEV_RO))
        self.assertIn(host_image.HOST_DEV_ENV, problem)

    def test_the_host_dev_number_reads_in_either_stat_output_form(self) -> None:
        # coreutils 9.0 and later print `stat -c %Hd:%Ld`, and every release prints `stat -c %d`.
        large = CONTAINER_HOST_DEV_RO.replace(" 0:61 ", " 0:300 ")
        for mountinfo, value in (
            (CONTAINER_HOST_DEV_RO, "0:61"),
            (CONTAINER_HOST_DEV_RO, "61"),
            (large, "0:300"),
            (large, "1048620"),
        ):
            with patch.dict("os.environ", {host_image.HOST_DEV_ENV: value}):
                self.assertEqual(host_image.problems(proc(dev=mountinfo)), [], value)
        for value in ("62", "?d:?d", "0:62", "9" * 30):
            with patch.dict("os.environ", {host_image.HOST_DEV_ENV: value}):
                self.assertEqual(len(host_image.problems(proc(dev=CONTAINER_HOST_DEV_RO))), 1)

    def test_only_a_read_only_bind_of_the_hosts_dev_passes(self) -> None:
        self.assertTrue(host_image.host_dev(ROOT + HOST_DEV_RO))
        # Docker's own /dev, with --device alone, holds no ACL. A writable host /dev is unsafe.
        self.assertFalse(host_image.host_dev(ROOT + DEVICE_TMPFS))
        self.assertFalse(host_image.host_dev(ROOT + HOST_DEV_RW))
        self.assertFalse(host_image.host_dev(ROOT))
        # A read-only tmpfs holds Docker's nodes, not the host's.
        self.assertFalse(host_image.host_dev(ROOT + READ_ONLY_TMPFS))
        self.assertFalse(host_image.host_dev(ROOT + SUBDIRECTORY))
        # A read-only bind over Docker's own /dev is the one that counts, and the reverse not.
        self.assertTrue(host_image.host_dev(ROOT + DEVICE_TMPFS + HOST_DEV_RO))
        self.assertFalse(host_image.host_dev(ROOT + HOST_DEV_RO + READ_ONLY_TMPFS))
        for dev in (HOST_DEV_RW, DEVICE_TMPFS, READ_ONLY_TMPFS, SUBDIRECTORY):
            [problem] = host_image.problems(proc(dev=dev))
            self.assertIn("-v /dev:/dev:ro", problem)


class EntryTests(unittest.TestCase):
    def test_the_command_runs_only_after_the_checks_pass(self) -> None:
        with (
            patch.object(host_image, "problems", return_value=[]),
            patch.object(host_image.os, "execvp") as execvp,
        ):
            host_image.main(["narwhal-engine", "--help"])
        execvp.assert_called_once_with("narwhal-engine", ["narwhal-engine", "--help"])
        stderr = io.StringIO()
        with (
            patch.object(host_image, "problems", return_value=["remapped"]),
            patch.object(host_image.os, "execvp") as execvp,
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(host_image.main(["narwhal-engine"]), 1)
        execvp.assert_not_called()
        self.assertIn("narwhal-host: remapped", stderr.getvalue())

    def test_no_command_is_a_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(host_image.main([]), 2)


class DockerfileTests(unittest.TestCase):
    def test_the_host_image_runs_the_entry_point(self) -> None:
        text = source_tree.checkout_file("Dockerfile").read_text()
        host = text.split(" AS host\n", 1)[1].split("\nFROM ", 1)[0]
        self.assertIn('ENTRYPOINT ["python3", "-I", "-m", "narwhal.deployment.host_image"]', host)


def tearDownModule() -> None:
    for folder in FOLDERS:
        folder.cleanup()


if __name__ == "__main__":
    unittest.main()
