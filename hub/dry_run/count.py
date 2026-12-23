"""How often past source items state a level the reading can use: numbers only, per 28 days.

Reads the two sources and the alias table, makes one model call per dated item, and prints
counts. No prices, no pack, no store, no file. It never prints an instrument, a level or a text,
and also when something fails only numbers and fixed reasons: no error's own text and no path.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from hub.dry_run import reading, rules, shapes
from hub.dry_run.aliases import DEFAULT_ALIASES_PATH, Alias, load_aliases
from hub.dry_run.propose import AskFn, Refused, ask_model, check_model
from hub.producers.common import (
    MV_ANALYST,
    SOURCE_PROBLEMS,
    WEEK_AHEAD,
    SourceItem,
    SourceUnreadable,
)
from hub.producers.mv_analyst import read_episodes
from hub.producers.week_ahead import read_call_rows

PERIOD_DAYS = 28
DEFAULT_PERIODS = 3
MAX_PERIODS = 100


@dataclass(frozen=True)
class Tally:
    """The counts of one source, over one period or over its items with no usable date."""

    source: str
    first: date | None
    last: date | None
    items: tuple[reading.ItemReading, ...]

    def _statements(self) -> list[reading.Statement]:
        return [statement for item in self.items for statement in item.statements]

    @property
    def outcomes(self) -> Counter[str]:
        """Items by outcome, with the reason when there is one."""
        return Counter(
            item.outcome if item.reason is None else f"{item.outcome}: {item.reason}"
            for item in self.items
        )

    @property
    def dropped(self) -> int:
        return sum(item.dropped for item in self.items)

    @property
    def proposed(self) -> int:
        return len(self._statements())

    @property
    def matched(self) -> int:
        return sum(statement.reading is not None for statement in self._statements())

    @property
    def refused(self) -> Counter[str]:
        return Counter(s.reason for s in self._statements() if s.reason is not None)

    @property
    def distinct(self) -> set[tuple]:
        """Statements as the pass bar counts them, however many passages say one."""
        return {statement_key(s) for s in self._statements() if s.reading is not None}

    @property
    def source_items(self) -> int:
        return len({key[:2] for key in self.distinct})

    @property
    def names_without_entry(self) -> int:
        return sum(
            s.reading is not None and s.reading.alias.carries == shapes.NO_ENTRY
            for s in self._statements()
        )


@dataclass(frozen=True)
class Report:
    on: date
    digest: str
    aliases: int | None  # None when there is no table
    tallies: tuple[Tally, ...]
    outside: dict[str, int] = field(default_factory=dict)
    problems: tuple[str, ...] = ()


def statement_key(statement: reading.Statement) -> tuple:
    """What makes two statements one: source item, instrument, field, side, level as written."""
    read = statement.reading
    if read is None:
        raise ValueError("a refused statement has no key")
    level = read.function or read.price or (read.low, read.high)
    return (
        statement.source,
        statement.item_id,
        read.instrument,
        read.kind,
        read.side,
        level,
    )


def run_count(
    *,
    on: date,
    periods: int,
    model: str,
    aliases_path: Path | None = None,
    week_ahead_root: Path | None = None,
    mv_analyst_root: Path | None = None,
    ask: AskFn = ask_model,
) -> Report:
    """Read every item of the last ``periods`` periods.

    Raises ``Refused`` or ``AliasError``, both with fixed text, before any call.
    """
    check_model(model)
    if not 1 <= periods <= MAX_PERIODS:
        raise Refused(f"--periods must be 1 to {MAX_PERIODS}")
    aliases: tuple[Alias, ...] | None
    if aliases_path is None and not DEFAULT_ALIASES_PATH.exists():
        aliases = None
    else:
        aliases = load_aliases(aliases_path or DEFAULT_ALIASES_PATH)
    readers: Sequence[tuple[str, Callable[[], list[SourceItem]]]] = (
        (WEEK_AHEAD, lambda: read_call_rows(week_ahead_root, on)),
        (MV_ANALYST, lambda: read_episodes(mv_analyst_root)),
    )
    tallies: list[Tally] = []
    outside: dict[str, int] = {}
    problems: list[str] = []
    for source, reader in readers:
        try:
            items = reader()
        except SourceUnreadable as exc:
            problems.append(f"not read: {source}: {SOURCE_PROBLEMS[exc.problem]}")
            continue
        except Exception:  # its text could hold a path or a piece of the source
            problems.append(f"not read: {source}: the source stopped on an unexpected error")
            continue
        placed: dict[int | None, list[reading.ItemReading]] = {n: [] for n in range(periods)}
        placed[None] = []
        for item in items:
            period = None
            if item.written is not None:
                # Below 0 for an item dated after the last day counted.
                period = (on - item.written).days // PERIOD_DAYS
                if not 0 <= period < periods:
                    outside[source] = outside.get(source, 0) + 1
                    continue
            placed[period].append(_read(item, aliases or (), ask, model))
        for period, results in placed.items():
            if period is None:
                if results:
                    tallies.append(Tally(source, None, None, tuple(results)))
                continue
            last = on - timedelta(days=PERIOD_DAYS * period)
            first = last - timedelta(days=PERIOD_DAYS - 1)
            tallies.append(Tally(source, first, last, tuple(results)))
        for detail, times in Counter(
            f"{result.reason} ({result.detail})" if result.detail else str(result.reason)
            for results in placed.values()
            for result in results
            if result.outcome == reading.NOT_READ
        ).items():
            problems.append(f"{source}: {times} item(s) not read: {detail}")
    return Report(
        on=on,
        digest=rules.rules_digest(),
        aliases=None if aliases is None else len(aliases),
        tallies=tuple(tallies),
        outside=outside,
        problems=tuple(problems),
    )


def _read(
    item: SourceItem, aliases: Sequence[Alias], ask: AskFn, model: str
) -> reading.ItemReading:
    """One item. Whatever goes wrong in it costs that item only, and none of its text is kept."""
    try:
        return reading.read_item(item, aliases, ask, model)
    except Exception:
        return reading.ItemReading(
            item,
            reading.NOT_READ,
            "source-unreadable",
            detail="the item stopped on an unexpected error",
        )


def _by_reason(counts: Counter[str]) -> str:
    if not counts:
        return "none"
    return ", ".join(f"{reason} {counts[reason]}" for reason in sorted(counts))


def render(report: Report) -> str:
    table = "no alias table" if report.aliases is None else f"{report.aliases} alias entries"
    lines = [f"rules {report.digest[:12]}; {table}; counted to {report.on.isoformat()}"]
    for tally in report.tallies:
        when = (
            f"{tally.first.isoformat()} to {tally.last.isoformat()}"
            if tally.first is not None and tally.last is not None
            else "no date"
        )
        lines += [
            "",
            f"{tally.source}, {when}",
            f"  items: {len(tally.items)} ({_by_reason(tally.outcomes)})",
            f"  passages proposed: {tally.proposed}; model entries dropped: {tally.dropped}",
            f"  matched: {tally.matched}; by a name with no alias entry:"
            f" {tally.names_without_entry}",
            f"  refused: {sum(tally.refused.values())} ({_by_reason(tally.refused)})",
            f"  distinct statements: {len(tally.distinct)} from {tally.source_items} source items",
        ]
    for source, number in sorted(report.outside.items()):
        lines += ["", f"{source}: {number} item(s) outside these periods, not counted"]
    if report.problems:
        lines += ["", "INCOMPLETE: something was not read, so these numbers are too low"]
    return "\n".join(lines) + "\n"
