"""Tests for container and process start times and the recorded boot time."""

from __future__ import annotations

import os

import pytest

from narwhal import processes
from narwhal.engines.host_process import (
    boot_time,
    native_start,
    process_clock,
    started_at_seconds,
)

INSPECT = ["docker", "inspect", "--format", "{{.State.Running}} {{.State.StartedAt}}", "c1"]


@pytest.mark.parametrize(
    ("started", "seconds"),
    [("2024-01-01T00:00:00Z", 1704067200.0), ("2024-01-01T00:00:01.250000999Z", 1704067201.25)],
    ids=["whole", "nanoseconds"],
)
def test_started_at_seconds_reads_a_utc_container_start(started, seconds):
    assert started_at_seconds(started) == seconds


def test_started_at_seconds_rejects_a_time_with_an_offset():
    with pytest.raises(ValueError, match="2024-01-01T00:00:00"):
        started_at_seconds("2024-01-01T00:00:00+01:00")


def test_a_container_clock_reads_the_start_from_docker(fp):
    fp.register(INSPECT, stdout="true 2024-01-01T00:00:00.5Z\n")

    assert process_clock(container="c1")() == 1704067200.5


def test_a_container_clock_rejects_a_stopped_container(fp):
    fp.register(INSPECT, stdout="false 0001-01-01T00:00:00Z\n")

    with pytest.raises(ValueError, match="container c1 is not running"):
        process_clock(container="c1")()


@pytest.mark.parametrize("owners", [{}, {"container": "c1", "pid": 1}], ids=["none", "both"])
def test_a_process_clock_needs_exactly_one_owner(owners):
    with pytest.raises(ValueError, match="exactly one"):
        process_clock(**owners)


def test_boot_time_keeps_the_first_reading_of_this_boot(records):
    (records / "boot-b1").write_text("1000")

    assert boot_time() == 1000


def test_boot_time_records_the_kernel_reading_and_drops_earlier_boots(records):
    (records / "boot-b0").write_text("5")

    first = boot_time()

    assert (records / "boot-b1").read_text() == str(first)
    assert not (records / "boot-b0").exists()
    assert boot_time() == first


def test_boot_time_ignores_a_record_directory_that_others_can_reach(records):
    (records / "boot-b1").write_text("1000")
    records.chmod(0o770)

    assert boot_time() != 1000


def test_a_native_clock_adds_the_process_start_ticks_to_the_boot_time(records):
    (records / "boot-b1").write_text("1000")
    ticks = processes.stat(os.getpid()).start_ticks

    assert native_start(os.getpid()) == 1000 + ticks / os.sysconf("SC_CLK_TCK")
    assert process_clock(pid=os.getpid())() == native_start(os.getpid())


def test_a_native_start_on_macos_ignores_the_boot_time(records, monkeypatch):
    (records / "boot-b1").write_text("1000")
    started = processes.Stat("S", 1, 7, 7, 1_800_000_000 * processes.CLOCK_TICKS)
    monkeypatch.setattr(processes, "DARWIN", True)
    monkeypatch.setattr(processes, "stat", lambda pid: started)

    assert native_start(7) == 1_800_000_000
