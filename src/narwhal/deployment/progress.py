"""What `narwhal deploy` shows its operator: plain lines, or a live view in a terminal.

`Reporter` prints the plain lines of a run. `View` hears the same events from the stage runner and
draws them with Rich, grouped by the gates of `docs/Deploy.md`: one line for a gate whose stages
hold or have passed, and one line per stage for the gate that is running. The tables that `plan`,
`status` and `down` print in a terminal are here too.
"""

from __future__ import annotations

import math
import re
import statistics
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, cast

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.padding import Padding
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from .. import logo
from . import hosts
from .graph import Stage
from .run_record import PASSED, key
from .runner import Decision, Observer

# Redraws of the live view each second: enough for its spinners to turn smoothly.
REFRESH_PER_SECOND = 12.5
# The width of the bar that shows how many of a stage's instances are settled, and the most
# instances a lane shows one block each for before the bar takes its place.
BAR_WIDTH = 12
LANE = 16
# The terminal rows the live view needs to head itself with the large logo, and with the small one.
# A shorter terminal gets the heading's text alone.
TALL, SHORT = 38, 30
# The colours the views share with `narwhal dev watch`: cyan and magenta for the fleet's two
# kinds of work, and white for the third fact beside them.
CHIPS = ("cyan", "magenta", "white")
# Findings the live view keeps in sight, the latest last. The summary lists every one.
LIVE_FINDINGS = 4
# Instances named on a running stage's line before the rest are counted.
NAMED = 3

PENDING, HOLDS, REUSED, ACTIVE, DONE, STOPPED = (
    "pending",
    "holds",
    "reused",
    "running",
    "passed",
    "stopped",
)
_SETTLED = (HOLDS, REUSED, DONE)
# A gate between its stages whose next stage waits for a stage of another gate.
WAITING = "waiting"
# The colour of what is under way and of what a bar or a lane has filled: the tusk's.
_ACCENT = "bright_cyan"
_STYLES = {
    PENDING: "dim",
    WAITING: "dim",
    HOLDS: "green",
    REUSED: "green",
    ACTIVE: "cyan",
    DONE: "green",
    STOPPED: "red",
}
# A stage's or gate's name: plain while it runs or has stopped, dim once settled or not begun.
_NAME_STYLES = {
    PENDING: "dim",
    WAITING: "",
    HOLDS: "",
    REUSED: "",
    ACTIVE: "bold",
    DONE: "",
    STOPPED: "bold",
}
# Each state's mark, and its spelling for a terminal that cannot show the first.
_MARKS = {
    PENDING: ("·", "."),
    WAITING: ("·", "."),
    HOLDS: ("✓", "="),
    REUSED: ("✓", "="),
    ACTIVE: ("●", ">"),
    DONE: ("✓", "+"),
    STOPPED: ("✗", "x"),
}
_GATE_PAGE = re.compile(r"(?:.*/)?(\d+)-([A-Za-z-]+)\.md")
_KEY = re.compile(r"([^\[\]]+)(?:\[(.*)\])?")
_RETRY = re.compile(r"attempt \d+ (?!passed)\w+|resumes interrupted attempt \d+")


class Reporter(Observer):
    """Report a run as the plain lines `narwhal deploy run` prints outside a terminal.

    It prints one line when an attempt starts and one when it passes, each through `emit`.
    """

    def __init__(self, emit: Callable[[str], None]) -> None:
        self.emit = emit

    def started(self, stage: str, instance: str, attempt: int) -> None:
        self.emit(f"{key(stage, instance)}: attempt {attempt}")

    def passed(self, stage: str, instance: str) -> None:
        self.emit(f"{key(stage, instance)}: passed")

    def stopped(self, name: str, host: str) -> None:
        """`down` stopped, or found stopped, the process `name` on `host`."""


def terminal(json: bool) -> Console | None:
    """Return the console of a live view, or None where the plain lines belong.

    The plain lines belong with `--format json`, when standard output is no terminal, and in a
    terminal that cannot redraw, such as `TERM=dumb`. `NO_COLOR` keeps the view and drops its
    colours.
    """
    if json:
        return None
    console = Console(file=sys.stdout, highlight=False, markup=False)
    return console if console.is_interactive else None


def gate(stage: Stage) -> tuple[int, str]:
    """Return the gate a stage belongs to, by the number and name of its gate page.

    A stage whose page has neither is in no gate.
    """
    found = _GATE_PAGE.fullmatch(stage.page.partition("#")[0])
    if found is None:
        return 0, ""
    words = found[2].replace("-", " ")
    return int(found[1]), words[:1] + words[1:].lower()


def split(name: str) -> tuple[str, str]:
    """Split a record key into its stage and instance."""
    found = _KEY.fullmatch(name)
    return (found[1], found[2] or "") if found else (name, "")


def clock(seconds: float) -> str:
    """Seconds as `m:ss`, or `h:mm:ss` from an hour."""
    minutes, rest = divmod(max(int(seconds), 0), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{rest:02d}" if hours else f"{minutes}:{rest:02d}"


def counted(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def generic(text: str, instance: str) -> str:
    """Return `text` with each mention of `instance` in brackets replaced.

    The reasons of a stage's instances then compare equal when only the instance differs.
    """
    return text.replace(f"[{instance}]", "[*]") if instance else text


def brief(reasons: Sequence[str]) -> list[str]:
    """Return the reasons a stage runs, shortened to fit a table.

    A fact that is gone is not also said to have changed, and a stage that follows another says only
    which.
    """
    gone = {reason.removesuffix(" is gone") for reason in reasons if reason.endswith(" is gone")}
    found: list[str] = []
    for reason in reasons:
        if reason.endswith(" changed") and reason.removesuffix(" changed") in gone:
            continue
        if reason.startswith("runs after "):
            reason = re.sub(r" if \S+ changes$", "", reason.removeprefix("runs "))
        if reason not in found:
            found.append(reason)
    return found


def _mark(console: Console, state: str) -> Text:
    return Text(_MARKS[state][console.options.ascii_only], style=_STYLES[state])


def _grid(*, ellipsis: bool = False) -> Table:
    """Build the table of gates and stages.

    Each row holds a gate's mark, a name, a count, what there is to say, and a time. A live table
    cuts what does not fit. A printed table folds it.
    """
    grid = Table.grid(padding=(0, 1), expand=True)
    grid.add_column(no_wrap=True)
    grid.add_column(no_wrap=True)
    grid.add_column(no_wrap=True, justify="right")
    grid.add_column(ratio=1, no_wrap=ellipsis, overflow="ellipsis" if ellipsis else "fold")
    grid.add_column(no_wrap=True, justify="right")
    return grid


class _Lines:
    """A text stream that hands each whole line written to it to `sink`.

    It stands in for standard output while a live view is drawn, so what a stage prints does not
    scroll the view away.
    """

    def __init__(self, sink: Callable[[str], None]) -> None:
        self._sink = sink
        self._rest = ""
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        with self._lock:
            *lines, self._rest = (self._rest + text).split("\n")
        for line in lines:
            self._sink(line)
        return len(text)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


@dataclass
class _Instance:
    state: str = PENDING
    attempt: int = 0
    retry: bool = False
    began: float | None = None
    ended: float | None = None
    status: str = ""


@dataclass
class _Row:
    """One stage of the run, with its instances, why it runs and how long they took.

    The times come from the attempts the run record holds. A stage is `known` when the run's inputs
    decide its instances before the pass reaches it.
    """

    stage: Stage
    gate: tuple[int, str]
    earlier: list[float] = field(default_factory=list)
    instances: dict[str, _Instance] = field(default_factory=dict)
    reached: bool = False
    known: bool = False
    reason: str = ""

    @property
    def unknown(self) -> bool:
        """Whether the stage's instances come from a stage that has not run yet."""
        return not (self.reached or self.known)

    @property
    def shown(self) -> bool:
        """Whether the stage runs, or may run, for an instance."""
        return bool(self.instances) or self.unknown

    def count(self, *states: str) -> int:
        return sum(found.state in states for found in self.instances.values())

    @property
    def state(self) -> str:
        if self.count(STOPPED):
            return STOPPED
        if self.count(ACTIVE):
            return ACTIVE
        if not self.reached or self.count(PENDING):
            return ACTIVE if self.count(DONE) else PENDING
        return DONE if self.count(DONE) else REUSED if self.count(REUSED) else HOLDS

    def elapsed(self, now: float) -> float | None:
        begun = [found.began for found in self.instances.values() if found.began is not None]
        if not begun:
            return None
        ends = [found.ended for found in self.instances.values() if found.began is not None]
        last = (
            now if any(end is None for end in ends) else max(end for end in ends if end is not None)
        )
        return last - min(begun)

    def estimate(self, concurrency: int) -> float | None:
        """Return how long the instances this pass runs take together.

        The time is the median of the earlier attempts the record holds, or None without one.
        """
        runs = self.count(PENDING, ACTIVE, DONE)
        if not self.earlier or not runs:
            return None
        together = min(concurrency, runs) if self.stage.concurrent else 1
        return statistics.median(self.earlier) * math.ceil(runs / together)


@dataclass(frozen=True)
class Heading:
    """What heads the live view beside the logo.

    It holds the fleet, its release and hosts, a few facts as chips and further lines. Once
    `serving`, the stage that starts the router, has passed, it also holds the address the fleet
    answers on.
    """

    fleet: str = ""
    release: str = ""
    hosts: str = ""
    chips: Sequence[str] = ()
    lines: Sequence[str] = ()
    address: str = ""
    serving: str = "router-start"


@dataclass(frozen=True)
class Failure:
    """A run that stopped at a stage, as its summary shows it."""

    key: str
    status: str
    cause: str
    log: str
    evidence: str
    recovery: str
    others: Sequence[str] = ()
    resume: str = ""


class View(Reporter):
    """A run in a terminal: a live table of the gates and their stages, then a summary.

    The summary stays in the scrollback. The runner's threads report into the view and Rich redraws
    it, so every method takes the lock. `hidden` lists the endings of notes the table already shows,
    such as a stage whose container is gone and so runs again. `now` times the stages, and
    `refresh_per_second` of 0 redraws at each event instead of on a clock.
    """

    def __init__(
        self,
        console: Console,
        *,
        title: str = "narwhal deploy run",
        concurrency: int = 1,
        hidden: Sequence[str] = (),
        now: Callable[[], float] = time.monotonic,
        refresh_per_second: float = REFRESH_PER_SECOND,
        animated: bool | None = None,
        heading: Heading | None = None,
    ) -> None:
        super().__init__(self.note)
        self.heading = heading
        self.console = console
        self.title = title
        self.concurrency = concurrency
        self.hidden = tuple(hidden)
        self.now = now
        self.rows: dict[str, _Row] = {}
        # Each finding with how many more lines differed from it only in their numbers.
        self.findings: list[list[Any]] = []
        self.run_id = ""
        self.began = now()
        self._lock = threading.RLock()
        # Rich redraws the view on its own clock. With no clock, each event redraws it.
        self._timed = refresh_per_second > 0
        # A view on a clock turns a spinner beside what runs and draws a bar of each stage's
        # instances. A view redrawn at each event keeps the marks, which read the same in a log.
        self.animated = self._timed if animated is None else animated
        self._spinner = Spinner(
            "line" if console.options.ascii_only else "dots", style=_STYLES[ACTIVE]
        )
        # The last line a stage printed, which the view shows until the next one.
        self.latest = ""
        # The view takes standard output and error for itself while it is drawn: a stage's
        # lines would otherwise scroll it away.
        self._live = Live(
            console=console,
            get_renderable=self.frame,
            auto_refresh=self._timed,
            refresh_per_second=refresh_per_second or REFRESH_PER_SECOND,
            transient=True,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self._shown = False

    # The run's events.

    def begin(
        self,
        stages: Sequence[Stage],
        record: Mapping[str, Any],
        instances: Mapping[str, Sequence[str]],
    ) -> None:
        with self._lock:
            self.run_id = str(record.get("run_id", ""))
            for stage in stages:
                shown = self.rows.setdefault(stage.name, _Row(stage, gate(stage)))
                if stage.name in instances:
                    # A stage of no instance is left out. The others show each instance waiting.
                    shown.known = True
                    for instance in instances[stage.name]:
                        shown.instances.setdefault(instance, _Instance())
            for entry in record.get("stages", {}).values():
                row = self.rows.get(entry["stage"])
                took = (entry.get("ended_at") or 0) - (entry.get("started_at") or 0)
                measured = entry["status"] == PASSED and took > 0 and not entry.get("reused")
                if row is not None and measured:
                    row.earlier.append(took)
        self.refresh()

    def stage(self, name: str, instances: Sequence[str]) -> None:
        with self._lock:
            row = self.rows[name]
            row.reached = True
            for instance in instances:
                row.instances.setdefault(instance, _Instance())
        self.refresh()

    def decided(self, decision: Decision) -> None:
        name, instance = split(decision.key)
        with self._lock:
            row = self.rows[name]
            found = row.instances.setdefault(instance, _Instance())
            if decision.ran:
                found.state = PENDING
                found.retry = any(_RETRY.match(reason) for reason in decision.reasons)
                if not row.reason and decision.reasons:
                    row.reason = generic(brief(decision.reasons)[0], instance)
            elif decision.reuse is not None and decision.reuse.reusable:
                found.state = REUSED
                found.status = f"reuses run {decision.reuse.run_id}"
            elif found.state != DONE:
                found.state = HOLDS
        self.refresh()

    def started(self, stage: str, instance: str, attempt: int) -> None:
        with self._lock:
            found = self.rows[stage].instances.setdefault(instance, _Instance())
            found.state, found.attempt, found.began, found.ended = ACTIVE, attempt, self.now(), None
        self.refresh()

    def passed(self, stage: str, instance: str) -> None:
        with self._lock:
            found = self.rows[stage].instances[instance]
            found.state, found.ended = DONE, self.now()
        self.refresh()

    def ended(self, stage: str, instance: str, status: str) -> None:
        with self._lock:
            found = self.rows[stage].instances.setdefault(instance, _Instance())
            found.state, found.status, found.ended = STOPPED, status, self.now()
        self.refresh()

    def note(self, line: str) -> None:
        """Keep a line a stage reports.

        Lines that differ only in their numbers, as each engine's does, count as one finding.
        """
        line = line.rstrip()
        if not line or line.endswith(self.hidden):
            return
        shape = re.sub(r"\d+", "#", line)
        with self._lock:
            for finding in self.findings:
                if finding[1] == shape:
                    finding[2] += 1
                    break
            else:
                self.findings.append([line, shape, 0])
        self.refresh()

    def activity(self, line: str) -> None:
        """Show a line a stage printed until its next one.

        The run's logs keep it. The summary leaves it out.
        """
        line = line.strip()
        if line:
            with self._lock:
                self.latest = line
            self.refresh()

    def command(self, host: str, heading: str) -> None:
        """Show the host command that just started, as what the run is doing now."""
        stage, _, operation = heading.partition(": ")
        self.activity(f"{host}: {operation or stage}" + (f" ({stage})" if operation else ""))

    def progress(self) -> tuple[float, int, int]:
        """Return how far the run is.

        The result is the stages settled, each running stage counted by the share of its instances
        that are, then the stages settled and the stages in all. The count in all holds each stage
        whose instances are not known yet.
        """
        rows = [row for row in self.rows.values() if row.shown]
        done = 0.0
        settled = 0
        for row in rows:
            if row.reached and row.instances and row.state in _SETTLED:
                done += 1
                settled += 1
            elif row.instances:
                done += row.count(*_SETTLED) / len(row.instances)
        return done, settled, len(rows)

    def take(self, pattern: re.Pattern[str]) -> list[re.Match[str]]:
        """Remove the findings `pattern` matches and return the matches.

        The caller shows them another way in a summary.
        """
        with self._lock:
            found = [(finding, pattern.match(finding[0])) for finding in self.findings]
            self.findings = [finding for finding, match in found if match is None]
        return [match for _, match in found if match is not None]

    # Drawing.

    def mark(self, state: str, *, live: bool = False) -> RenderableType:
        """Return the mark of `state`: a spinner for what is running in an animated view."""
        if live and self.animated and state == ACTIVE:
            return self._spinner
        return _mark(self.console, state)

    def _named(self, row: _Row, state: str) -> str:
        found = [
            name + (f" retry {instance.attempt}" if instance.retry and instance.attempt else "")
            for name, instance in row.instances.items()
            if instance.state == state
        ]
        names = [name for name in found if name.strip()]
        more = len(names) - NAMED
        return ", ".join(names[:NAMED]) + (f" +{more}" if more > 0 else "")

    def _lane(self, row: _Row, now: float) -> Text:
        """Return a stage's instances as one block each.

        A block is low while the stage waits, pulses while it runs, is full once it is settled, and
        is red where it stopped.
        """
        lane = Text(no_wrap=True)
        ascii_only = self.console.options.ascii_only
        pulse = int(now * 4) % 2
        for found in row.instances.values():
            if found.state == STOPPED:
                lane.append("x" if ascii_only else "▇", style=_STYLES[STOPPED])
            elif found.state == ACTIVE:
                lane.append(
                    ("-", "=")[pulse] if ascii_only else ("▄", "▅")[pulse], style="bright_white"
                )
            elif found.state in _SETTLED:
                lane.append("#" if ascii_only else "▇", style=_ACCENT)
            else:
                lane.append("." if ascii_only else "▁", style="dim")
        return lane

    def _stage_cells(
        self, row: _Row, now: float, *, live: bool = False
    ) -> tuple[RenderableType, ...]:
        """Return one stage's line.

        The line holds its mark and name, how many of its instances are settled, what it is doing,
        and how long it has taken.
        """
        total = len(row.instances)
        state = row.state
        elapsed = row.elapsed(now)
        if state == STOPPED:
            status = next(i.status for i in row.instances.values() if i.state == STOPPED)
            detail = f"{status}: {self._named(row, STOPPED)}".removesuffix(": ")
        elif state == ACTIVE:
            detail = self._named(row, ACTIVE)
        elif state == PENDING:
            detail = row.reason if row.reached else ""
        elif state == DONE:
            detail = f"{row.count(HOLDS, REUSED)} held" if row.count(HOLDS, REUSED) else ""
        else:
            detail = "reuses an earlier run's evidence" if state == REUSED else "holds"
        took = clock(elapsed) if elapsed is not None else ""
        if state == ACTIVE and took and (estimate := row.estimate(self.concurrency)):
            # Against how long the stage took before.
            took += f" of ~{clock(estimate)}"
        name = Table.grid(padding=(0, 1))
        name.add_row(self.mark(state, live=live), Text(row.stage.name, style=_NAME_STYLES[state]))
        settled = row.count(*_SETTLED)
        count: RenderableType = Text(f"{settled}/{total}" if total > 1 else "", style="dim")
        if live and self.animated and total > 1:
            # One block for each instance, as the role lanes of `narwhal dev watch`; a bar
            # for more instances than a lane has room for.
            shown: RenderableType = (
                self._lane(row, now)
                if total <= LANE
                else ProgressBar(
                    total=total,
                    completed=settled,
                    width=BAR_WIDTH,
                    complete_style=_ACCENT,
                    finished_style=_ACCENT,
                )
            )
            count = Table.grid(padding=(0, 1))
            count.add_row(shown, Text(f"{settled}/{total}", style="dim"))
        return (
            name,
            count,
            Text(detail, style="red" if state == STOPPED else "dim"),
            Text(took, style="dim"),
        )

    def _gate_cells(
        self, title: str, rows: Sequence[_Row], now: float
    ) -> tuple[tuple[RenderableType, ...], str]:
        """Return one gate's line and its state.

        The state is stopped with a stopped stage, and running while one of its stages runs or
        until every stage is settled. A gate whose next stage runs after an unsettled stage of
        another gate is waiting instead, as `Install` waits for `discover` of `Discover`.
        Otherwise the state is what its stages did.
        """
        shown = [row for row in rows if row.shown]
        states = {row.state for row in shown} or {HOLDS}
        others = ""
        if STOPPED in states:
            state = STOPPED
        elif ACTIVE in states:
            state = ACTIVE
        elif states <= {PENDING}:
            state = PENDING
        elif PENDING in states:
            others = self._waits_for(shown)
            state = WAITING if others else ACTIVE
        else:
            state = DONE if DONE in states else REUSED if REUSED in states else HOLDS
        ran = [row for row in shown if row.count(DONE)]
        if state in (HOLDS, REUSED):
            detail = "holds" if state == HOLDS else "reuses an earlier run's evidence"
        elif state == DONE:
            instances = sum(row.count(DONE) for row in ran)
            detail = "ran " + counted(len(ran), "stage")
            if instances > len(ran):
                detail += f", {instances} instances"
            if held := sum(row.count(HOLDS, REUSED) for row in shown):
                detail += f", {held} held"
        else:
            done = sum(row.state in _SETTLED for row in shown)
            detail = "" if state == PENDING else f"{done} of {_stages(shown)}"
            if state == WAITING:
                detail += f", waits for {others}"
        times = [took for row in shown if (took := row.elapsed(now)) is not None]
        cells = (
            Text(title, style=_NAME_STYLES[state]),
            Text(""),
            Text(detail, style="red" if state == STOPPED else "dim"),
            Text(clock(sum(times)) if times else "", style="dim"),
        )
        return cells, state

    def _waits_for(self, shown: Sequence[_Row]) -> str:
        """Return the unsettled stages of other gates that the gate's next stage runs after."""
        own = {row.stage.name for row in shown}
        following = next((row for row in shown if row.state == PENDING), None)
        if following is None:
            return ""
        return ", ".join(
            name
            for name in following.stage.after
            if name not in own
            and (other := self.rows.get(name)) is not None
            and other.shown
            and other.state not in _SETTLED
        )

    def table(self, *, final: bool = False) -> Table:
        """Return the gates, each on one line, with the stages of a gate that is running or stopped.

        The final table opens only a gate that stopped.
        """
        now = self.now()
        grid = _grid(ellipsis=True)
        gates: dict[tuple[int, str], list[_Row]] = {}
        for row in self.rows.values():
            gates.setdefault(row.gate, []).append(row)
        for (number, name), rows in sorted(gates.items(), key=lambda item: item[0][0]):
            if number:
                cells, state = self._gate_cells(f"{number} {name}", rows, now)
                grid.add_row(self.mark(state, live=not final), *cells)
                if state != STOPPED and (state != ACTIVE or final):
                    continue
            # A graph without gate pages lists its stages. The final table leaves out the
            # stages the run never reached.
            for row in rows:
                if row.shown and (row.reached or not final):
                    grid.add_row("", *self._stage_cells(row, now, live=not final))
        return grid

    def _findings(self, limit: int | None = None) -> list[Text]:
        found = self.findings[-limit:] if limit else self.findings
        lines = []
        for line, _, more in found:
            text = Text(line, style="dim", no_wrap=limit is not None, overflow="ellipsis")
            if more:
                text.append(f" (and {more} more like it)")
            lines.append(text)
        return lines

    def frame(self) -> RenderableType:
        """Return the live view: a heading, the gates and the latest findings."""
        with self._lock:
            latest = (
                [
                    Text.assemble(
                        ("> " if self.console.options.ascii_only else "▸ ", _ACCENT),
                        (self.latest, "dim"),
                        no_wrap=True,
                        overflow="ellipsis",
                    )
                ]
                if self.latest
                else []
            )
            parts: list[RenderableType] = [self._head()]
            if self.animated and self.heading is not None:
                parts.append(Text(""))
            parts += [self.table(), *self._findings(LIVE_FINDINGS)]
            if latest and self.animated and self.heading is not None:
                parts.append(Text(""))
            return Group(*parts, *latest)

    def _overall(self) -> Table:
        """Return one bar over every stage of the run.

        The bar shows how many stages are settled and how long the run has taken.
        """
        done, settled, total = self.progress()
        rows = [row for row in self.rows.values() if row.shown]
        overall = Table.grid(padding=(0, 1), expand=True)
        overall.add_column(ratio=1)
        overall.add_column(no_wrap=True, justify="right")
        overall.add_row(
            ProgressBar(
                total=max(total, 1),
                completed=done,
                complete_style=_ACCENT,
                finished_style=_STYLES[DONE],
            ),
            Text(
                f"{settled} of {_stages(rows)}  {clock(self.now() - self.began)}",
                style="dim",
            ),
        )
        return overall

    def _head(self) -> RenderableType:
        """Return what heads the live view.

        With a heading, the view shows the logo beside the fleet's facts and the overall bar, as
        `narwhal dev watch` heads its own. The logo is the large one in a tall terminal, the small
        one in a shorter one, and left out where there is no room. Without a heading, the view shows
        the title, and the bar under it in an animated view.
        """
        run = f"  run {self.run_id[:8]}" if self.run_id else ""
        title = Text.assemble(
            (self.title, "bold"), (f"{run}  {clock(self.now() - self.began)}", "dim")
        )
        if not self.animated or not self.rows:
            return title
        found = self.heading
        if found is None:
            return Group(title, self._overall())
        served = False
        row = self.rows.get(found.serving)
        if row is not None and row.instances:
            served = row.state in _SETTLED
        chips = Text()
        for index, chip in enumerate(found.chips):
            chips.append(f" {chip} ", style=f"bold black on {CHIPS[index % len(CHIPS)]}")
            chips.append(" ")
        about = "  ·  ".join(part for part in (found.release, found.hosts) if part)
        lines: list[RenderableType] = [
            Text.assemble(
                ("Narwhal", "bold bright_white"),
                ("  deploy  ", "dim"),
                (found.fleet, "bold"),
                (run, "dim"),
            ),
            Text(about, style="dim"),
            chips,
            *(Text(line, style="dim") for line in found.lines),
            Text.assemble(
                ("router  ", "dim"),
                (found.address if served else "not started", "" if served else "dim"),
            ),
            Text(""),
            self._overall(),
        ]
        height, width = self.console.size.height, self.console.size.width
        art = (
            None
            if self.console.options.ascii_only
            else logo.LARGE
            if height >= TALL and width >= 96
            else logo.SMALL
            if height >= SHORT and width >= 80
            else None
        )
        if art is None:
            return Group(*lines)
        head = Table.grid(padding=(0, 3), expand=True)
        head.add_column(no_wrap=True)
        head.add_column(ratio=1)
        head.add_row(logo.art(art), Group(*lines))
        return head

    def refresh(self) -> None:
        if self._shown and not self._timed:
            self._live.refresh()

    # Starting and ending.

    @contextmanager
    def shown(self) -> Iterator[View]:
        """Draw the live view for the block.

        It is erased as the block ends, so what the caller prints next, such as the summary, takes
        its place.
        """
        self.began = self.now()
        self._shown = True
        streams = (sys.stdout, sys.stderr)
        # A line a stage prints shows until its next one, and a warning stays as a finding.
        sys.stdout, sys.stderr = cast(Any, _Lines(self.activity)), cast(Any, _Lines(self.note))
        hosts.watch(self.command)
        self._live.start(refresh=True)
        try:
            yield self
        finally:
            self._shown = False
            self._live.stop()
            hosts.watch(None)
            sys.stdout, sys.stderr = streams

    def _summary(self) -> None:
        with self._lock:
            lines = [self.table(final=True), *self._findings()]
        for line in lines:
            self.console.print(line)

    def succeeded(
        self, title: str, facts: Sequence[tuple[str, str]], commands: Sequence[str] = ()
    ) -> None:
        """Print the summary of a run that reached its last stage.

        The summary holds the gates, the findings, `facts` in a panel named `title`, and the
        commands that come next.
        """
        self._summary()
        width = self.console.size.width
        art = None
        if self.animated and self.heading is not None and not self.console.options.ascii_only:
            art = logo.LARGE if width >= 96 else logo.SMALL if width >= 80 else None
        if art is None:
            panel = Panel(_pairs(facts), title=Text(title), title_align="left", expand=False)
        else:
            # The card a run ends on mirrors the heading it began under.
            body = Table.grid(padding=(0, 4))
            said = Group(Text(title, style=f"bold {_STYLES[DONE]}"), Text(""), _pairs(facts))
            body.add_row(logo.art(art), said)
            panel = Panel(body, border_style=_STYLES[DONE], padding=(1, 3), expand=False)
        self.console.print(panel)
        for index, command in enumerate(commands):
            label = "Next" if index == 0 else ""
            # A command may say what it is for after `  # `.
            line, _, purpose = command.partition("  # ")
            self.console.print(
                Text.assemble(
                    (f"{label:<6}", "dim"),
                    (line, _ACCENT if art else ""),
                    (f"  # {purpose}" if purpose else "", "dim"),
                ),
                soft_wrap=True,
            )

    def failed(self, failure: Failure) -> None:
        """Print the summary of a run that stopped at a stage.

        The cause is in a panel. The paths, the recovery page and the command that resumes follow it
        on lines of their own, so each can be copied whole.
        """
        self._summary()
        cause = Text(failure.cause)
        if failure.others:
            cause.append(f"\nAlso {failure.status}: {', '.join(failure.others)}", style="dim")
        self.console.print(
            Panel(
                cause,
                title=Text(f"{failure.key} {failure.status}"),
                title_align="left",
                border_style="red",
                expand=False,
            )
        )
        facts = (
            ("Log", failure.log if failure.log != failure.evidence else ""),
            ("Evidence", failure.evidence),
            ("Recovery", failure.recovery),
            ("Resume", failure.resume),
        )
        for label, value in facts:
            if value:
                self.console.print(Text(f"{label:<9}{value}"), soft_wrap=True)

    def interrupted(self, message: str, resume: str) -> None:
        """Print the summary of a run its operator interrupted."""
        self._summary()
        self.console.print(Text(message, style="yellow"), soft_wrap=True)
        if resume:
            self.console.print(Text(f"{'Resume':<9}{resume}"), soft_wrap=True)


def _stages(rows: Sequence[_Row]) -> str:
    """Count the stages of `rows`, as "up to" while the instances of one are not known yet."""
    return ("up to " if any(row.unknown for row in rows) else "") + counted(len(rows), "stage")


def _pairs(facts: Sequence[tuple[str, str]]) -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim", no_wrap=True)
    grid.add_column(overflow="fold")
    for label, value in facts:
        grid.add_row(Text(label), Text(value))
    return grid


@contextmanager
def working(console: Console | None, text: str) -> Iterator[Callable[[str], None]]:
    """Show `text` beside a spinner while the block runs, and yield the function that replaces it.

    The function replaces the text as the work moves on. Without a console nothing is shown.
    """
    if console is None:
        yield lambda _: None
        return
    with console.status(Text(text), spinner="dots") as status:
        yield lambda line: status.update(Text(line))


def print_written(
    console: Console,
    out: str,
    facts: Sequence[tuple[str, str]],
    notes: Sequence[str],
    warnings: Sequence[str],
) -> None:
    """Print the fleet file init wrote as a few labelled lines.

    Lines follow on what the operator should know and act on. Each value's source is a comment in
    the file itself.
    """
    console.print(Text.assemble(_mark(console, DONE), " ", (f"Wrote {out}", "bold")))
    console.print(Padding(_pairs(facts), (0, 0, 0, 2)))
    console.print(Text(f"  Each value's source is a comment in {out}.", style="dim"))
    for note in notes:
        console.print(Text(f"  {note}", style="dim"))
    for warning in warnings:
        console.print(Text.assemble(("Warning  ", "bold yellow"), warning))


def print_checked(console: Console, hosts: Sequence[str], notes: Sequence[str]) -> None:
    """Print that the hosts passed the pre-stage checks, and the first-token estimate."""
    names = ", ".join(hosts)
    console.print(
        Text.assemble(
            _mark(console, DONE),
            " ",
            (f"Checked {names}", "bold"),
            ": Docker answers, and the fleet's ports are free",
        )
    )
    for note in notes:
        console.print(Text(f"  {note}", style="dim"))


# `plan`, `status` and `down` in a terminal.


def _by_gate(
    stages: Sequence[Stage], rows: Sequence[Mapping[str, Any]]
) -> list[tuple[str, list[tuple[str, list[Mapping[str, Any]]]]]]:
    """Return the result rows of `plan` or `status`, grouped by gate and stage.

    Each gate's heading comes with its stages in the order of `stages`, each with its instances'
    rows. Rows of a stage the graph does not know come last, under no heading.
    """
    order = {stage.name: (gate(stage), index) for index, stage in enumerate(stages)}
    by_stage: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_stage.setdefault(split(row["stage"])[0], []).append(row)
    last = ((math.inf, ""), math.inf)
    names = sorted(
        by_stage, key=lambda name: (order.get(name, last)[0][0], order.get(name, last)[1])
    )
    gates: dict[str, list[tuple[str, list[Mapping[str, Any]]]]] = {}
    for name in names:
        number, title = order[name][0] if name in order else (0, "")
        gates.setdefault(f"{number} {title}" if number else "", []).append((name, by_stage[name]))
    return list(gates.items())


def _count(found: Sequence[Mapping[str, Any]], counted: Sequence[Any]) -> str:
    """Return `counted` of a stage's instances, for a stage that has more than one."""
    return f"{len(counted)}/{len(found)}" if len(found) > 1 else ""


def print_plan(
    console: Console, stages: Sequence[Stage], rows: Sequence[Mapping[str, Any]]
) -> None:
    """Print what `plan` decided, a line for each stage under its gate.

    Each line says whether the stage runs, for how many of its instances, and why. `rows` are the
    result's `stages`, each with the reuse it compared, if any, as `line`.
    """
    grid = _grid()
    for heading, found in _by_gate(stages, rows):
        runs = any(row["runs"] for _, group in found for row in group)
        if heading:
            grid.add_row(_mark(console, ACTIVE if runs else HOLDS), Text(heading, style="bold"))
        for stage, group in found:
            running = [row for row in group if row["runs"]]
            reused = [row for row in group if (row.get("reuse") or {}).get("reused")]
            watched = [row for row in group if row.get("unobserved") and not row["runs"]]
            state = ACTIVE if running else REUSED if reused else HOLDS
            why: list[str] = []
            for row in running or reused or watched:
                instance = split(row["stage"])[1]
                reasons = [*row["reasons"], *filter(None, [row.get("line")])]
                if row in watched:
                    reasons = [f"run checks {', '.join(row['unobserved'])}, which plan cannot"]
                why += [text for reason in brief(reasons) if (text := generic(reason, instance))]
            verdict = "runs" if running else "reuses" if reused else "holds"
            text = verdict + (": " + "; ".join(dict.fromkeys(why)) if why else "")
            grid.add_row(
                "",
                Text.assemble(_mark(console, state), " ", stage),
                Text(_count(group, running or reused) if running or reused else "", style="dim"),
                Text(text, style="" if running else "dim"),
            )
    console.print(grid)


def print_status(
    console: Console, stages: Sequence[Stage], rows: Sequence[Mapping[str, Any]]
) -> None:
    """Print a run's record, a line for each stage under its gate.

    Only each stage instance that did not pass is shown in full, with its failure and its evidence.
    `rows` are the result's `stages`.
    """
    grid = _grid()
    trouble: list[Mapping[str, Any]] = []
    for heading, found in _by_gate(stages, rows):
        failed = any(row["status"] != PASSED for _, group in found for row in group)
        if heading and not failed:
            # A gate whose stages all passed takes one line, as it does when a run ends.
            count = sum(len(group) for _, group in found)
            said = "passed: " + counted(len(found), "stage")
            if count > len(found):
                said += f", {count} instances"
            if (attempts := max(row["attempt"] for _, group in found for row in group)) > 1:
                said += f", up to attempt {attempts}"
            grid.add_row(
                _mark(console, DONE), Text(heading, style="bold"), Text(""), Text(said, style="dim")
            )
            continue
        if heading:
            grid.add_row(_mark(console, STOPPED), Text(heading, style="bold"))
        for stage, group in found:
            passed = [row for row in group if row["status"] == PASSED]
            other = [row for row in group if row["status"] != PASSED]
            trouble += other
            if other:
                detail = ", ".join(
                    f"{split(row['stage'])[1]} {row['status']}".strip() for row in other
                )
            elif reused := [row for row in group if row.get("reused_from")]:
                detail = f"passed, reused from run {reused[0]['reused_from']}"
            else:
                detail = "passed"
            if (attempts := max(row["attempt"] for row in group)) > 1:
                detail += f", attempt {attempts}"
            grid.add_row(
                "",
                Text.assemble(_mark(console, STOPPED if other else DONE), " ", stage),
                Text(_count(group, passed), style="dim"),
                Text(detail, style="red" if other else "dim"),
            )
    console.print(grid)
    for row in trouble:
        console.print(
            Text(f"{row['stage']}: {row['status']}, attempt {row['attempt']}", style="red")
        )
        if row.get("failure"):
            console.print(Text(f"  {row['failure']}"), soft_wrap=True)
        if row.get("recovery"):
            console.print(Text(f"  Recovery  {row['recovery']}"), soft_wrap=True)
        console.print(Text(f"  Evidence  {row['evidence']}"), soft_wrap=True)


def print_live(console: Console, live: Sequence[Mapping[str, Any]], fine: Sequence[str]) -> None:
    """Print how many of a run's live checks hold, and each one whose state is not in `fine`.

    Each failing check comes with what it found.
    """
    if not live:
        return
    held = [check for check in live if check["state"] in fine]
    style = "green" if len(held) == len(live) else "yellow"
    console.print(Text(f"{len(held)} of {counted(len(live), 'live check')} hold", style=style))
    for check in live:
        if check["state"] not in fine:
            detail = f": {check['detail']}" if check.get("detail") else ""
            line = f"  {check['key']}: {check['state']}{detail}"
            console.print(Text(line, style="yellow"), soft_wrap=True)


class Checking:
    """The live checks of `status` in a terminal, as they are made.

    It shows a lane for each kind of fact the run recorded, one block for each engine, host or
    router it is checked on, and the host command under way. `Runner.inspect` reports into it from
    its threads.
    """

    def __init__(self, console: Console) -> None:
        self.console = console
        self.kinds: dict[str, dict[str, str]] = {}
        self.latest = ""
        self._lock = threading.Lock()
        self._spinner = Spinner(
            "line" if console.options.ascii_only else "dots", style=_STYLES[ACTIVE]
        )
        self._live = Live(
            console=console,
            get_renderable=self.frame,
            refresh_per_second=REFRESH_PER_SECOND,
            transient=True,
        )

    def planned(self, keys: Sequence[str]) -> None:
        with self._lock:
            for name in keys:
                fact, instance = split(name)
                self.kinds.setdefault(fact, {})[instance] = ACTIVE

    def checked(self, name: str) -> None:
        fact, instance = split(name)
        with self._lock:
            self.kinds.setdefault(fact, {})[instance] = DONE

    def command(self, host: str, heading: str) -> None:
        stage, _, operation = heading.partition(": ")
        with self._lock:
            self.latest = f"{host}: {operation or stage}"

    def _grid(self, *, live: bool) -> Table:
        grid = Table.grid(padding=(0, 1))
        ascii_only = self.console.options.ascii_only
        pulse = int(time.monotonic() * 4) % 2
        for fact, found in self.kinds.items():
            states = list(found.values())
            state = STOPPED if STOPPED in states else ACTIVE if ACTIVE in states else DONE
            lane = Text(no_wrap=True)
            for value in states:
                if value == STOPPED:
                    lane.append("x" if ascii_only else "▇", style=_STYLES[STOPPED])
                elif value == ACTIVE:
                    lane.append(
                        ("-", "=")[pulse] if ascii_only else ("▄", "▅")[pulse],
                        style="bright_white" if live else "dim",
                    )
                else:
                    lane.append("#" if ascii_only else "▇", style=_ACCENT)
            mark: RenderableType = (
                self._spinner if live and state == ACTIVE else _mark(self.console, state)
            )
            settled = sum(value == DONE for value in states)
            grid.add_row(
                mark,
                Text(fact.replace("_", " ")),
                lane if len(states) <= LANE else Text(""),
                Text(f"{settled}/{len(states)}", style="dim"),
            )
        return grid

    def frame(self) -> RenderableType:
        with self._lock:
            title = Text("Checking what the run started", style="bold")
            latest = (
                [
                    Text.assemble(
                        ("> " if self.console.options.ascii_only else "▸ ", _ACCENT),
                        (self.latest, "dim"),
                        no_wrap=True,
                        overflow="ellipsis",
                    )
                ]
                if self.latest
                else []
            )
            return Group(title, self._grid(live=True), *latest)

    @contextmanager
    def shown(self) -> Iterator[Checking]:
        """Draw the checks while the block makes them. `finish` prints the lanes it leaves."""
        hosts.watch(self.command)
        self._live.start(refresh=True)
        try:
            yield self
        finally:
            self._live.stop()
            hosts.watch(None)

    def finish(self, live: Sequence[Mapping[str, Any]], fine: Sequence[str]) -> None:
        """Print each kind of check with what it found.

        A block shows each one that holds, a red one each that does not, then the count and every
        check that needs a look.
        """
        with self._lock:
            for check in live:
                fact, instance = split(check["key"])
                self.kinds.setdefault(fact, {})[instance] = (
                    DONE if check["state"] in fine else STOPPED
                )
            grid = self._grid(live=False)
        if live:
            self.console.print(grid)
        print_live(self.console, live, fine)


def stopped_lines(processes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return the lines for what `down` stopped, one for each host.

    A line lists the host's processes by kind, with how many of each, then those that were not
    running and the containers it removed besides.
    """
    hosts: dict[str, list[Mapping[str, Any]]] = {}
    for process in processes:
        hosts.setdefault(str(process["host"]), []).append(process)
    lines = []
    for host, found in hosts.items():
        parts = []
        for stopped in (True, False):
            kinds: dict[str, int] = {}
            for process in found:
                if bool(process["stopped"]) == stopped:
                    kind = re.sub(r"-\d+$", "", str(process["name"]))
                    kinds[kind] = kinds.get(kind, 0) + 1
            if kinds:
                parts.append(("stopped " if stopped else "found stopped: ") + _kinds(kinds))
        exited = sum(len(process.get("removed_exited", ())) for process in found)
        unrecorded = sum(len(process.get("removed_unrecorded", ())) for process in found)
        if unrecorded:
            parts.append(
                f"removed {counted(unrecorded, 'running container')} of a start the run never "
                "recorded"
            )
        if exited:
            parts.append(f"removed {counted(exited, 'exited container')}")
        lines.append(f"{host}: {'; '.join(parts)}")
    return lines


def _kinds(kinds: Mapping[str, int]) -> str:
    """Process kinds with their counts, as `8 engines, 8 sidecars, the router and monitoring`."""
    words = []
    for kind, count in kinds.items():
        if count > 1:
            words.append(f"{count} {kind}s")
        elif kind in ("monitoring", "haproxy"):
            words.append("HAProxy" if kind == "haproxy" else kind)
        else:
            words.append(f"the {kind}")
    return ", ".join(words[:-1]) + (" and " if len(words) > 1 else "") + words[-1]


class Stopping(Reporter):
    """`down` in a terminal: a status line that names each process as it stops.

    `down` stops several processes at once, so `stopped` takes a lock: the line counts each one
    and names the last.
    """

    def __init__(self, console: Console) -> None:
        super().__init__(lambda line: None)
        self.console = console
        self.count = 0
        self._status = console.status(Text("Stopping what the run started"))
        self._lock = threading.Lock()

    def stopped(self, name: str, host: str) -> None:
        with self._lock:
            self.count += 1
            self._status.update(
                Text(f"Stopping what the run started: {self.count} done, last {name} on {host}")
            )

    @contextmanager
    def shown(self) -> Iterator[Stopping]:
        with self._status:
            yield self
