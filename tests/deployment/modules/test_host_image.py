"""Test the container checks of the `host_image` entry point."""

from __future__ import annotations

import re

import pytest

from narwhal.deployment import host_image

IDENTITY = "         0          0 4294967295\n"
# A /dev mount line of /proc/self/mountinfo: device 0:5, root /, options ro, source devtmpfs.
DEVTMPFS = "36 35 0:5 / /dev ro,nosuid master:2 - devtmpfs udev rw"


@pytest.mark.parametrize(
    ("text", "expected"),
    [(IDENTITY, True), ("0 100000 65536\n", False), (IDENTITY * 2, False), ("", False)],
    ids=["identity", "remapped", "two-rows", "empty"],
)
def test_identity_map_accepts_only_the_whole_identity_map(text, expected):
    assert host_image.identity_map(text) is expected


@pytest.mark.parametrize(("value", "expected"), [("2049", "8:1"), ("8:1", "8:1"), ("", "")])
def test_device_number_gives_major_and_minor(value, expected):
    assert host_image.device_number(value) == expected


@pytest.mark.parametrize(
    ("mountinfo", "device", "expected"),
    [
        pytest.param(DEVTMPFS, "", True, id="devtmpfs"),
        pytest.param(DEVTMPFS.replace(" ro,", " rw,"), "", False, id="writable"),
        pytest.param(DEVTMPFS.replace("devtmpfs", "tmpfs"), "", False, id="tmpfs"),
        pytest.param(DEVTMPFS.replace("devtmpfs", "tmpfs"), "0:5", True, id="host-device"),
        pytest.param(DEVTMPFS.replace(" / /dev", " /sub /dev"), "", False, id="subtree"),
        pytest.param(
            DEVTMPFS + "\n" + DEVTMPFS.replace("devtmpfs", "tmpfs"), "", False, id="hidden"
        ),
        pytest.param("36 35 0:5 / /proc ro - proc proc rw", "", False, id="no-dev"),
    ],
)
def test_host_dev_accepts_only_the_hosts_dev_mounted_read_only(mountinfo, device, expected):
    assert host_image.host_dev(mountinfo, device) is expected


def write_proc(tmp_path, uid=IDENTITY, gid=IDENTITY, mountinfo=DEVTMPFS):
    """Write the `/proc/self` files that `problems` reads."""
    for name, text in (("uid_map", uid), ("gid_map", gid), ("mountinfo", mountinfo)):
        if text is not None:
            (tmp_path / name).write_text(text)
    return tmp_path


def test_problems_passes_a_container_with_host_ids_and_the_hosts_dev(tmp_path):
    assert host_image.problems(write_proc(tmp_path)) == []


@pytest.mark.parametrize(
    ("files", "named"),
    [
        ({"uid": "0 1000 1\n"}, "uid_map is not the host's identity map"),
        ({"gid": None}, "cannot read .*gid_map"),
        ({"mountinfo": None}, "cannot read .*mountinfo"),
        ({"mountinfo": DEVTMPFS.replace(" ro,", " rw,")}, "NARWHAL_HOST_DEV"),
    ],
    ids=["remapped", "no-gid-map", "no-mountinfo", "writable-dev"],
)
def test_problems_names_what_keeps_the_container_from_a_host_step(tmp_path, files, named):
    found = host_image.problems(write_proc(tmp_path, **files))

    assert len(found) == 1
    assert re.search(named, found[0])


def test_main_needs_a_command(capsys):
    assert host_image.main([]) == 2
    assert "name the command" in capsys.readouterr().err
