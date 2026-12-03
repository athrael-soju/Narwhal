"""Tests for the admission queue, the sliding windows and membership changes."""

from __future__ import annotations

import asyncio

import anyio
import pytest

from narwhal.config import EngineSpec
from narwhal.config.model import SharedDeviceAllocation
from narwhal.serving.admission import AdmissionQueue, QueueExpired, QueueFull
from narwhal.serving.router.membership import Membership
from narwhal.serving.saturation import RecentDelays
from narwhal.serving.seats import InputLengths


class Seats:
    """Fake pool of free seats."""

    def __init__(self, free: int) -> None:
        self.free = free
        self.handed = 0

    def take(self) -> int | None:
        """Number of the seat taken, or None when none is free."""
        if not self.free:
            return None
        self.free -= 1
        self.handed += 1
        return self.handed


class Clock:
    """Fake monotonic clock at t=100 s, advanced by hand."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        """Current time."""
        return self.now


async def waiting(queue: AdmissionQueue, count: int) -> None:
    """Wait until a number of requests are queued."""
    await anyio.wait_all_tasks_blocked()
    assert len(queue) == count


@pytest.mark.anyio
async def test_a_free_seat_is_reserved_at_once():
    queue = AdmissionQueue[int](1, 1.0)

    assert await queue.acquire(Seats(1).take, deadline=1e12) == 1


@pytest.mark.anyio
async def test_waiters_receive_freed_seats_in_arrival_order():
    queue, seats = AdmissionQueue[int](4, 5.0), Seats(0)
    tasks = [asyncio.create_task(queue.acquire(seats.take, deadline=1e12)) for _ in range(3)]
    await waiting(queue, 3)

    seats.free = 2
    queue.notify()

    assert [await tasks[0], await tasks[1]] == [1, 2]
    assert len(queue) == 1
    assert queue.high_water == 3
    seats.free = 1
    queue.notify()
    assert await tasks[2] == 3


@pytest.mark.anyio
async def test_a_full_queue_raises_queue_full():
    queue, seats = AdmissionQueue[int](1, 5.0), Seats(0)
    first = asyncio.create_task(queue.acquire(seats.take, deadline=1e12))
    await waiting(queue, 1)

    with pytest.raises(QueueFull):
        await queue.acquire(seats.take, deadline=1e12)
    first.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("wait_s", "deadline_s", "at_deadline"),
    [(0.01, 5.0, False), (5.0, 0.01, True)],
    ids=["queue-limit", "caller-deadline"],
)
async def test_a_wait_that_runs_out_records_which_limit_ended_it(wait_s, deadline_s, at_deadline):
    deadline = asyncio.get_running_loop().time() + deadline_s
    queue = AdmissionQueue[int](1, 5.0, clock=asyncio.get_running_loop().time)

    with pytest.raises(QueueExpired) as excinfo:
        await queue.acquire(Seats(0).take, deadline=deadline, wait_s=wait_s)

    assert excinfo.value.at_deadline is at_deadline
    assert len(queue) == 0


@pytest.mark.anyio
@pytest.mark.parametrize(("now", "wait_s"), [(200.0, None), (100.0, 0.0)], ids=["past", "no-wait"])
async def test_a_request_with_no_time_left_expires_without_waiting(now, wait_s):
    clock = Clock()
    clock.now = now

    with pytest.raises(QueueExpired):
        await AdmissionQueue[int](1, 5.0, clock=clock).acquire(
            Seats(0).take, deadline=150.0, wait_s=wait_s
        )


@pytest.mark.anyio
async def test_a_check_that_raises_ends_the_wait_and_frees_the_position():
    queue, seats = AdmissionQueue[int](2, 5.0), Seats(0)
    calls = []

    def check() -> float | None:
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("hold began")
        return None

    held = asyncio.create_task(queue.acquire(seats.take, deadline=1e12, check=check))
    later = asyncio.create_task(queue.acquire(seats.take, deadline=1e12))
    await waiting(queue, 2)

    queue.wake_all()

    with pytest.raises(RuntimeError, match="hold began"):
        await held
    seats.free = 1
    queue.notify()
    assert await later == 1


@pytest.mark.anyio
async def test_a_reserve_error_reaches_its_waiter():
    queue, calls = AdmissionQueue[int](1, 5.0), []

    def reserve() -> int | None:
        calls.append(1)
        if len(calls) > 1:
            raise LookupError("seat table gone")
        return None

    task = asyncio.create_task(queue.acquire(reserve, deadline=1e12))
    await waiting(queue, 1)

    queue.notify()

    with pytest.raises(LookupError):
        await task


def test_recent_delays_report_the_median_inside_the_window():
    clock = Clock()
    delays = RecentDelays(2.0, clock, min_samples=3)
    for delay in (0.1, 0.5, 0.3, 0.9):
        delays.add(delay)

    assert delays.median() == pytest.approx(0.4)
    clock.now += 3.0
    delays.add(0.7)
    assert (len(delays), delays.median()) == (1, 0.0)


def test_input_lengths_average_the_window_and_forget_old_requests():
    clock = Clock()
    lengths = InputLengths(10.0, clock)
    assert lengths.mean() is None
    lengths.add(10)
    clock.now += 5
    lengths.add(30)

    assert lengths.mean() == 20
    clock.now += 6
    assert lengths.mean() == 30


def spec(iid: str) -> EngineSpec:
    """Engine entry for an id."""
    return EngineSpec(iid, f"http://{iid}:8000")


def test_membership_joins_and_leaves_advance_the_generation():
    first = Membership.initial([spec("a")])

    joined = first.joined(spec("b"))
    left = joined.left("a")

    assert (joined.generation, joined.ids) == (1, ["a", "b"])
    assert (left.generation, left.ids, "a" in left) == (2, ["b"], False)
    assert left.spec("b") == spec("b")
    assert left.by_id() == {"b": spec("b")}


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda m: m.joined(spec("a")), "already a member"),
        (lambda m: m.left("z"), "not a member"),
        (lambda m: Membership(0, (spec("a"), spec("a"))), "duplicate"),
        (lambda m: Membership(-1, ()), "nonnegative"),
    ],
    ids=["join-member", "leave-stranger", "duplicate", "negative-generation"],
)
def test_membership_refuses_an_inconsistent_snapshot(change, match):
    with pytest.raises(ValueError, match=match):
        change(Membership.initial([spec("a")]))


def test_applying_a_membership_installs_its_engines(router):
    router.apply_membership(router.membership.joined(spec("d1")))

    assert list(router.monitor.instances) == ["p0", "d0", "d1"]
    assert router.state()["membership"]["generation"] == 1


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda m: Membership(0, m.specs), "does not follow"),
        (lambda m: Membership(1, (spec("p0"), *m.specs[1:])), "changed in place"),
        (
            lambda m: m.joined(
                EngineSpec(
                    "s0",
                    "http://s0:8000",
                    shared_device=SharedDeviceAllocation("g", "GPU-0", 0.9, 0.4),
                )
            ),
            "shared-device",
        ),
    ],
    ids=["same-generation", "changed-spec", "shared-device"],
)
def test_applying_a_membership_refuses_an_unsafe_change(router, change, match):
    with pytest.raises(ValueError, match=match):
        router.apply_membership(change(router.membership))


def test_adopting_a_saved_membership_keeps_its_generation(router):
    saved = Membership(5, (router.membership.spec("p0"), spec("d1")))

    router.adopt_membership(saved)

    assert (router.membership.generation, list(router.monitor.instances)) == (5, ["p0", "d1"])


def test_adopting_an_older_membership_is_refused(router):
    router.apply_membership(router.membership.joined(spec("d1")))

    with pytest.raises(ValueError, match="precedes"):
        router.adopt_membership(Membership(0, router.membership.specs))
