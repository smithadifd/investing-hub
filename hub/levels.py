"""``hub levels``: one symbol's levels in the context pack, and facts about each.

A level is a watchlist item's target, an entry zone or the threshold of a price alert. The report
says how far each is from the latest close, when a close last reached it, and what is known about
splits. It never says that a level is good, bad, far or due, and never puts another number in its
place. What is not stored is said to be not stored.

``build_report`` takes values and returns data: it reads no clock and no file, and the recorded
packs come through a function that is handed in. ``render`` turns the data into text. Free text of
the pack (watchlist names, zone tiers) is in the data and is printed only with ``titles``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import Any, Literal

from hub import ic, observations, sweep
from hub.bars import (
    UNKNOWN,
    Bar,
    Bars,
    NoData,
    Split,
    empty_dates,
    finished_bars,
    last_completed_session,
)

TARGETS, ALERTS = "watchlist_targets", "active_alerts"
# A symbol in one of these is a stock the pack knows, not only the name of a ratio.
STOCK_SECTIONS = (TARGETS, "watchlist_theses", "positions")

PRICE_CONDITIONS = ("above", "below", "crosses_above", "crosses_below")
ZONE_CONDITION = "entry_zone"

# A ticker, then a share class or unit after a hyphen, then a foreign listing after a dot.
_COVERED = re.compile(r"[A-Z0-9]+(-[A-Z]{1,2})?(\.[A-Z]{1,4})?")
_NUMBER = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]{1,3})?")
# The longest number that is read, and how much of a value that cannot be read is shown.
MAX_SHOWN = 40
# What a string has to be made of to be shown: a number that cannot be read, or a type of alert.
# Any other string may be somebody's own words.
_LIKE_A_NUMBER = re.compile(r"(?=.*[0-9])[0-9.,+eE-]+")
_LIKE_A_CONDITION = re.compile(r"[a-z0-9_]+")
HIDDEN_VALUE = "text, not shown"
HIDDEN_CONDITION = "a condition that cannot be shown"
# Enough digits to work with any number of that length without rounding it.
_DIGITS = 3000
# A split's date is in its exchange's own zone, which is not known, so each date is taken where it
# errs toward knowing less: the latest date anywhere for a pack that has to be older than the
# split, the earliest date anywhere for the pack that has to be newer than it.
_LATEST_ZONE = timezone(timedelta(hours=14))
_EARLIEST_ZONE = timezone(timedelta(hours=-12))

NOT_COVERED = "not compared: this kind of symbol is not covered"
IS_RATIO = "not compared: this alert is on a ratio"
OTHER_SYMBOL = "not compared: a recent trigger of this alert names another symbol"
STOCK_OR_RATIO = "not compared: the pack does not say whether this is a stock or a ratio"
NOT_PROVEN = (
    "the pack does not prove that this alert is on the stock and not on a ratio of the same name"
)
FOLLOWS_ZONE = "follows an entry zone; the pack does not say which one"
NOT_A_PRICE = "not a price level"

SplitState = Literal["stale", "stale-as-of-pack", "not-stored"]


@dataclass(frozen=True)
class Distance:
    """From the latest close to the level, or to a zone's nearest bound."""

    word: Literal["above", "below", "at", "inside"]
    bound: Decimal | None = None  # the price measured to; None inside a zone
    difference: Decimal = Decimal(0)
    percent: Decimal = Decimal(0)  # of the latest close, to one decimal


@dataclass(frozen=True)
class Reached:
    """The newest finished close that reached the level; ``day`` is None when none did."""

    day: date | None
    # Set when the level was passed between two closes with a session without a close between them.
    after: date | None
    between: tuple[date, ...]  # those sessions
    missing: tuple[date, ...]  # sessions without a close on which it may have been reached since


@dataclass(frozen=True)
class SplitMark:
    split: Split
    state: SplitState


@dataclass(frozen=True)
class Facts:
    distance: Distance
    reached: Reached
    splits: tuple[SplitMark, ...]


@dataclass(frozen=True)
class Trace:
    """Where the recorded packs keep a level, and the value they must hold for it to be this one."""

    key: tuple[str, str, str]  # kind, key scheme, item key
    value: Any


@dataclass(frozen=True)
class Level:
    kind: Literal["target", "zone", "alert"]
    number: int  # among the item's zones, or among the symbol's alerts; 0 for a target
    stored: str
    low: Decimal | None = None  # a single price has the same low and high
    high: Decimal | None = None
    condition: str | None = None
    tier: str | None = None
    not_compared: str | None = None
    remark: str | None = None
    trace: Trace | None = None
    facts: Facts | None = None


@dataclass(frozen=True)
class Judged:
    """A level that is compared, and what the recorded packs prove about each split."""

    level: Level
    stood_since: date | None  # the date of the oldest recorded pack that proves it
    marks: tuple[SplitMark, ...]


@dataclass(frozen=True)
class Item:
    number: int
    watchlist: str | None
    levels: tuple[Level, ...]


@dataclass(frozen=True)
class Report:
    symbol: str
    age: timedelta | None
    unreadable: tuple[str, ...]  # sections that are missing or not a list
    items: tuple[Item, ...]
    alerts: tuple[Level, ...]
    rows_without_symbol: int
    pack_day: date | None  # the earliest date anywhere at which the pack was made
    no_facts: str | None = None  # why a level that can be compared has no facts
    first: Bar | None = None
    latest: Bar | None = None
    last_session: date | None = None
    splits_unreadable: bool = False

    @property
    def levels(self) -> tuple[Level, ...]:
        return (*(level for item in self.items for level in item.levels), *self.alerts)

    @property
    def foreign(self) -> bool:
        return "." in self.symbol

    @property
    def exit_code(self) -> int:
        return 1 if self.unreadable or self.no_facts else 0


@dataclass(frozen=True)
class Recorded:
    """One recorded pack and what it holds under one key; no definition when it holds nothing."""

    generated: str
    ambiguous: bool
    definition: str | None


Key = tuple[str, str, str]
# The recorded packs under each key, newest first, one entry per pack also when the key is absent.
History = Callable[[Iterable[Key]], dict[Key, tuple[Recorded, ...]]]


# --- reading the pack -----------------------------------------------------------------------


def printable(text: str) -> str:
    """One line whatever the text holds."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def _number(raw: Any) -> Decimal | None:
    """A JSON number, or a JSON string that is one; None for anything else."""
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    text = str(raw)
    return Decimal(text) if len(text) <= MAX_SHOWN and _NUMBER.fullmatch(text) else None


def _fits(pattern: re.Pattern[str], raw: Any) -> bool:
    return isinstance(raw, str) and len(raw) <= MAX_SHOWN and pattern.fullmatch(raw) is not None


def _shown(raw: Any) -> str:
    """A stored value, for a line. Never free text, nor the content of a list or an object."""
    number = _number(raw)
    if number is not None:
        return format(number, "f")
    if raw is None:
        return "none"
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, str):
        return f'"{raw}"' if _fits(_LIKE_A_NUMBER, raw) else HIDDEN_VALUE
    if not isinstance(raw, int | float):
        return "a list or an object"
    text = str(raw)
    return text[:MAX_SHOWN] + ("..." if len(text) > MAX_SHOWN else "")


def _symbol_of(row: Any) -> str | None:
    symbol = row.get("symbol") if isinstance(row, dict) else None
    return symbol.upper() if isinstance(symbol, str) and symbol.strip() else None


def _rows(pack: dict, section: str) -> list:
    rows = pack.get(section)
    return rows if isinstance(rows, list) else []


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _trace(section: str, row: dict, kind: str) -> Trace | None:
    """The key and the value of a level, both by the rule that records the packs."""
    identity = observations.identify(section, row)
    if identity is None:
        return None
    try:
        definition = json.loads(identity.definition)
    except ArithmeticError:  # a number beside this one that is too large to be recorded
        return None
    key = (identity.kind, identity.key_scheme, identity.item_key)
    return Trace(key, _values(kind, definition)[0])


def _values(kind: str, definition: dict) -> list:
    """The values a recorded definition holds for one kind of level."""
    if kind == "target":
        return [definition.get("target_price")]
    if kind == "zone":
        return definition.get("zones") or []
    return [[definition.get(k) for k in ("symbol", "condition_type", "threshold_value")]]


def _target(row: dict, covered: bool) -> Level | None:
    raw = row.get("target_price")
    if raw is None:
        return None
    level = Level("target", 0, _shown(raw))
    price = _number(raw)
    if price is None or price <= 0:
        return replace(level, not_compared="cannot be read: not a price above zero")
    level = replace(level, low=price, high=price)
    if not covered:
        return replace(level, not_compared=NOT_COVERED)
    return replace(level, trace=_trace(TARGETS, {**row, "entry_zones": None}, "target"))


def _zone(row: dict, number: int, zone: Any, covered: bool) -> Level:
    if not isinstance(zone, dict):
        return Level("zone", number, "", not_compared="cannot be read: not an object")
    raw_low, raw_high = zone.get("low"), zone.get("high")
    stored = f"low {_shown(raw_low)}, high {_shown(raw_high)}"
    level = Level("zone", number, stored, tier=_text(zone.get("tier")))
    if raw_low is None and raw_high is None:
        return replace(level, not_compared="cannot be read: no bound")
    low, high = _number(raw_low), _number(raw_high)
    if raw_low is not None and (low is None or low < 0):
        return replace(level, not_compared="cannot be read: the low is not a price")
    if raw_high is not None and (high is None or high <= 0):
        return replace(level, not_compared="cannot be read: the high is not a price above zero")
    if low is None:
        stored = f"up to {_shown(raw_high)}"
    elif high is None:
        stored = f"from {_shown(raw_low)}"
    elif low < high:
        stored = f"{_shown(raw_low)} to {_shown(raw_high)}"
    else:
        return replace(level, not_compared="cannot be read: the low is not below the high")
    level = replace(level, stored=stored, low=low, high=high)
    if not covered:
        return replace(level, not_compared=NOT_COVERED)
    return replace(level, trace=_trace(TARGETS, {**row, "entry_zones": [zone]}, "zone"))


def _item(row: dict, number: int, covered: bool) -> Item:
    levels = []
    target = _target(row, covered)
    if target is not None:
        levels.append(target)
    zones = row.get("entry_zones")
    if isinstance(zones, list):
        levels += [_zone(row, n, zone, covered) for n, zone in enumerate(zones, start=1)]
    elif zones is not None:
        levels.append(Level("zone", 1, "", not_compared="cannot be read: the zones are not a list"))
    return Item(number, _text(row.get("watchlist")), tuple(levels))


def _same_id(one: Any, other: Any) -> bool:
    usable = all(isinstance(x, int | str) and not isinstance(x, bool) for x in (one, other))
    return usable and str(one).strip() == str(other).strip() != ""


def _stock_or_ratio(row: dict, symbol: str, pack: dict) -> tuple[str | None, str | None]:
    """Why an alert is not compared, or else the remark that goes with comparing it.

    For an alert on a ratio the pack puts the ratio's free name where the symbol goes.
    """
    named = [
        fired.get("symbol")
        for fired in _rows(pack, "recent_triggers")
        if isinstance(fired, dict) and _same_id(fired.get("alert_id"), row.get("id"))
    ]
    if any(name is None for name in named):
        return IS_RATIO, None
    if any(isinstance(name, str) and name.upper() == symbol for name in named):
        return None, None
    if named:
        return OTHER_SYMBOL, None
    if any(_symbol_of(r) == symbol for section in STOCK_SECTIONS for r in _rows(pack, section)):
        return None, NOT_PROVEN
    return STOCK_OR_RATIO, None


def _alert(row: dict, number: int, symbol: str, covered: bool, pack: dict) -> Level:
    condition, raw = row.get("condition_type"), row.get("threshold_value")
    shown = condition if _fits(_LIKE_A_CONDITION, condition) else HIDDEN_CONDITION
    if condition == ZONE_CONDITION:
        return Level("alert", number, "", condition=shown, not_compared=FOLLOWS_ZONE)
    level = Level("alert", number, _shown(raw), condition=shown)
    if condition not in PRICE_CONDITIONS:
        return replace(level, not_compared=NOT_A_PRICE)
    price = _number(raw)
    if price is None or price <= 0:
        return replace(level, not_compared="cannot be read: not a price above zero")
    level = replace(level, low=price, high=price)
    if not covered:
        return replace(level, not_compared=NOT_COVERED)
    reason, remark = _stock_or_ratio(row, symbol, pack)
    if reason is not None:
        return replace(level, not_compared=reason)
    return replace(level, remark=remark, trace=_trace(ALERTS, row, "alert"))


def _read(symbol: str, pack: dict) -> tuple[tuple[Item, ...], tuple[Level, ...]]:
    covered = _COVERED.fullmatch(symbol) is not None
    targets = [row for row in _rows(pack, TARGETS) if _symbol_of(row) == symbol]
    alerts = [row for row in _rows(pack, ALERTS) if _symbol_of(row) == symbol]
    return (
        tuple(_item(row, n, covered) for n, row in enumerate(targets, start=1)),
        tuple(_alert(row, n, symbol, covered, pack) for n, row in enumerate(alerts, start=1)),
    )


def _compared(symbol: str, pack: dict) -> list[Level]:
    items, alerts = _read(symbol.upper(), pack)
    found = (*(level for item in items for level in item.levels), *alerts)
    return [level for level in found if level.not_compared is None]


def needs_closes(symbol: str, pack: dict) -> bool:
    """Whether at least one of the symbol's levels can be compared with closes."""
    return bool(_compared(symbol, pack))


def symbols_compared(pack: dict) -> list[str]:
    """Every symbol with at least one level that can be compared with closes, by name."""
    named = {_symbol_of(row) for section in (TARGETS, ALERTS) for row in _rows(pack, section)}
    return sorted(symbol for symbol in named - {None} if needs_closes(symbol, pack))


def values_held(section: str, row: dict, kind: str) -> list | None:
    """The values a row holds for one kind of level, in the form in which they are recorded.

    None when the row has a level that cannot be read, of whatever kind: nothing follows from it.
    """
    if section == TARGETS:
        found = _item(row, 1, True).levels
        if any(level.low is None and level.high is None for level in found):
            return None
    else:
        condition = row.get("condition_type")
        if _symbol_of(row) is None or not _fits(_LIKE_A_CONDITION, condition):
            return None
        price = _number(row.get("threshold_value"))
        if condition in PRICE_CONDITIONS and (price is None or price <= 0):
            return None
    try:
        return _values(kind, json.loads(observations.identify(section, row).definition))
    except ArithmeticError:  # a number that is too large to be recorded
        return None


# --- the facts ------------------------------------------------------------------------------


def _distance(level: Level, close: Decimal) -> Distance:
    single = level.low == level.high
    if level.low is not None and close < level.low:
        bound = level.low
    elif level.high is not None and close > level.high:
        bound = level.high
    else:
        return Distance("at", close) if single else Distance("inside")
    with localcontext(prec=_DIGITS):
        difference = bound - close
        percent = (difference / close * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)
    return Distance("above" if difference > 0 else "below", bound, difference, percent)


def _touched(level: Level, close: Decimal) -> bool:
    return (level.low is None or close >= level.low) and (level.high is None or close <= level.high)


def _passed(level: Level, before: Decimal, close: Decimal) -> bool:
    """Whether the level lies wholly between two closes, from either direction."""
    if level.low is None or level.high is None:
        return False
    return min(before, close) < level.low and level.high < max(before, close)


def _reached(level: Level, bars: tuple[Bar, ...], empty: tuple[date, ...]) -> Reached:
    for n in range(len(bars) - 1, -1, -1):
        bar = bars[n]
        touched = _touched(level, bar.close)
        if not touched and not (n and _passed(level, bars[n - 1].close, bar.close)):
            continue
        missing = tuple(day for day in empty if day > bar.date)
        if not touched:
            before = bars[n - 1].date
            between = tuple(day for day in empty if before < day < bar.date)
            if between:
                return Reached(bar.date, before, between, missing)
        return Reached(bar.date, None, (), missing)
    return Reached(None, None, (), empty)


def _date_in(when: Any, zone: timezone) -> date | None:
    parsed = observations.parse_time(when)
    try:
        return None if parsed is None else parsed.astimezone(zone).date()
    except OverflowError:
        return None


def _as_recorded(definition: Any) -> bool:
    """Whether a recorded definition has the form in which the recording writes its values."""

    def text(*values: Any) -> bool:
        return all(value is None or isinstance(value, str) for value in values)

    if not isinstance(definition, dict):
        return False
    zones = definition.get("zones")
    if not text(definition.get("target_price"), definition.get("threshold_value")):
        return False
    return zones is None or (
        isinstance(zones, list)
        and all(isinstance(zone, list) and len(zone) == 3 and text(*zone) for zone in zones)
    )


def _stood_since(level: Level, recorded: tuple[Recorded, ...]) -> date | None:
    """The date of the oldest recorded pack in an unbroken run that holds this same level."""
    oldest = None
    for entry in recorded:
        if entry.ambiguous or entry.definition is None:
            break
        try:
            definition = json.loads(entry.definition)
        except (ValueError, RecursionError):
            break
        if not _as_recorded(definition):
            break
        if level.trace.value not in _values(level.kind, definition):
            break
        oldest = entry.generated
    return _date_in(oldest, _LATEST_ZONE)


def pack_day(generated_at: Any) -> date | None:
    """The earliest date anywhere at which a pack with this generated time was made."""
    return _date_in(generated_at, _EARLIEST_ZONE)


def pack_may_be_older(made: date | None, split: Split) -> bool:
    """Whether a pack made on ``made`` (by ``pack_day``) may be older than the split."""
    return made is None or made <= split.date


def _split_state(split: Split, stood_since: date | None, made: date | None) -> SplitState:
    if stood_since is None or stood_since >= split.date:
        return "not-stored"
    return "stale-as-of-pack" if pack_may_be_older(made, split) else "stale"


def _asked_history(
    compared: Iterable[Level], splits: tuple[Split, ...], history: History
) -> dict[Key, tuple[Recorded, ...]]:
    """The recorded packs of these levels; asked at most once, and only for a split to judge."""
    traces = {level.trace.key for level in compared if level.trace is not None}
    return history(traces) if splits and traces else {}


def _judged(
    level: Level,
    splits: tuple[Split, ...],
    recorded: dict[Key, tuple[Recorded, ...]],
    made: date | None,
) -> Judged:
    since = None
    if level.trace is not None:
        since = _stood_since(level, recorded.get(level.trace.key, ()))
    marks = tuple(SplitMark(split, _split_state(split, since, made)) for split in splits)
    return Judged(level, since, marks)


def judge_splits(
    symbol: str, pack: dict, splits: tuple[Split, ...], history: History
) -> tuple[Judged, ...]:
    """What the report says about ``splits`` for each level of the symbol that is compared."""
    compared = _compared(symbol, pack)
    recorded = _asked_history(compared, splits, history)
    made = pack_day(pack.get("generated_at"))
    return tuple(_judged(level, splits, recorded, made) for level in compared)


def build_report(
    symbol: str,
    pack: dict,
    meta: dict,
    closes: Bars | NoData | None,
    history: History,
    now: datetime,
) -> Report:
    """Every level the pack holds for ``symbol``, with the facts that follow from ``closes``.

    ``closes`` may be None when ``needs_closes`` says so. ``history`` is asked at most once, and
    only when there is a split to judge.
    """
    symbol = symbol.upper()
    items, alerts = _read(symbol, pack)
    age = ic.cached_pack_age(meta, now)
    report = Report(
        symbol,
        None if age is None or age < timedelta(0) else age,
        tuple(name for name in (TARGETS, ALERTS) if not isinstance(pack.get(name), list)),
        items,
        alerts,
        sum(_symbol_of(row) is None for name in (TARGETS, ALERTS) for row in _rows(pack, name)),
        pack_day(pack.get("generated_at")),
    )
    compared = [level for level in report.levels if level.not_compared is None]
    if not compared:
        return report
    if closes is None:
        return replace(report, no_facts="no closes were asked for")
    if isinstance(closes, NoData):
        return replace(report, no_facts=f"{closes.reason.value}: {printable(closes.detail)}")
    last_session = last_completed_session(now)
    if last_session == UNKNOWN:
        return replace(report, no_facts="the last completed session is not known")
    bars = finished_bars(closes, last_session)
    if not bars:
        return replace(report, no_facts="the answer holds no close of a finished session")

    empty = empty_dates(closes, last_session)
    splits = () if closes.splits == UNKNOWN else closes.splits
    recorded = _asked_history(compared, splits, history)

    def with_facts(level: Level) -> Level:
        if level.not_compared is not None:
            return level
        marks = _judged(level, splits, recorded, report.pack_day).marks
        reached = _reached(level, bars, empty)
        return replace(level, facts=Facts(_distance(level, bars[-1].close), reached, marks))

    return replace(
        report,
        items=tuple(replace(i, levels=tuple(map(with_facts, i.levels))) for i in items),
        alerts=tuple(map(with_facts, alerts)),
        first=bars[0],
        latest=bars[-1],
        last_session=last_session,
        splits_unreadable=closes.splits == UNKNOWN,
    )


def store_history(db: Path) -> History:
    """The recorded packs in the store at ``db``, opened for reading only and for one question.

    No store, an older store or any error of the store is an empty answer: nothing is known.
    """

    def ask(keys: Iterable[Key]) -> dict[Key, tuple[Recorded, ...]]:
        if not db.is_file():  # opening a path that is not there would make the file
            return {}
        try:
            with sweep.open_readonly(db) as conn:
                return recorded_in(conn)(keys)
        except (sqlite3.Error, OSError):
            return {}

    return ask


def recorded_in(conn: sqlite3.Connection) -> History:
    """The recorded packs in an open store."""
    return lambda keys: {key: _recorded(conn, key) for key in keys}


def _recorded(conn: sqlite3.Connection, key: Key) -> tuple[Recorded, ...]:
    try:
        rows = conn.execute(
            "SELECT g.generated_ts, o.ambiguous, o.definition FROM pack_generations g"
            " LEFT JOIN pack_observations o ON o.generated_ts = g.generated_ts"
            " AND o.kind = ? AND o.key_scheme = ? AND o.item_key = ?"
            " ORDER BY g.generated_ts DESC",
            key,
        )
    except UnicodeEncodeError:  # a name the store cannot hold was never recorded
        return ()
    return tuple(Recorded(r[0], bool(r[1]), r[2]) for r in rows)


# --- output ---------------------------------------------------------------------------------


def _plain(number: Decimal) -> str:
    return format(number, "f")


def ratio(split: Split) -> str:
    return f"{_plain(split.numerator.normalize())}-for-{_plain(split.denominator.normalize())}"


def _no_close(days: Iterable[date], foreign: bool) -> str:
    text = f"no close for {', '.join(str(day) for day in days)}"
    return f"{text}; the exchange may have been closed" if foreign else text


def _age_line(age: timedelta | None) -> str:
    if age is None:
        return "pack: age unknown"
    minutes = int(age.total_seconds()) // 60
    return f"pack: age {minutes // 60}h {minutes % 60}m"


def _distance_text(level: Level, distance: Distance) -> str:
    if distance.word == "inside":
        return "the latest close is inside the zone"
    if distance.word == "at":
        return "the level is at the latest close"
    what = "the level" if level.kind != "zone" else f"the nearest bound {_plain(distance.bound)}"
    return (
        f"{what} is {_plain(distance.difference.copy_abs())}"
        f" ({_plain(distance.percent.copy_abs())}%)"
        f" {distance.word} the latest close"
    )


def _reached_text(reached: Reached, report: Report) -> str:
    if reached.day is None:
        return f"no close from {report.first.date} to {report.latest.date} reached it"
    if reached.after is None:
        return f"last reached by a close: {reached.day}"
    gap = _no_close(reached.between, report.foreign)
    return f"last reached by the closes: between {reached.after} and {reached.day}; {gap}"


def _split_lines(level: Level, report: Report) -> Iterator[str]:
    marks = level.facts.splits
    if report.splits_unreadable:
        yield "the split events could not be read"
    elif not marks:
        yield "no split in the year of closes"
    for mark in marks:
        split = f"split on {mark.split.date}, {ratio(mark.split)}"
        proof = "recorded packs show that this level stood before it"
        if mark.state == "stale":
            yield f"stale: {split}; {proof}"
        elif mark.state == "stale-as-of-pack":
            pack = (
                "stale as of the pack; the pack's date is unknown"
                if report.pack_day is None
                else f"stale as of the pack of {report.pack_day};"
                " the pack may be older than the split"
            )
            yield f"{pack}: {split}; {proof}, and it may have been corrected since"
        else:
            yield f"a {split}; it is not stored whether the level was set before or after it"
    if marks and not _stale(level):
        which = "split" if len(marks) == 1 else "last split"
        yield f"the facts hold only if the level was set after the {which}"


def _stale(level: Level) -> bool:
    return any(mark.state != "not-stored" for mark in level.facts.splits)


def _fact_lines(level: Level, report: Report) -> Iterator[str]:
    reached = level.facts.reached
    against = ", against closes adjusted for the split" if _stale(level) else ""
    yield _distance_text(level, level.facts.distance) + against
    yield _reached_text(reached, report) + against
    if reached.missing:
        yield f"{_no_close(reached.missing, report.foreign)}; it may have been reached then"
    yield from _split_lines(level, report)


def _level_lines(level: Level, report: Report, titles: bool) -> Iterator[str]:
    if level.kind == "alert":
        head = f"alert {level.number}: {level.condition} {level.stored}".rstrip()
    elif level.kind == "zone":
        tier = f' "{printable(level.tier)}"' if titles and level.tier else ""
        head = f"  zone {level.number}{tier}: {level.stored}".rstrip(": ")
    else:
        head = f"  target: {level.stored}"
    if level.kind != "alert" and (level.low is not None or level.high is not None):
        head += " (side not stored)"
    if level.not_compared is not None:
        yield f"{head}: {level.not_compared}"
        return
    yield head
    if level.remark is not None:
        yield f"    {level.remark}"
    if level.facts is not None:
        yield from (f"    {line}" for line in _fact_lines(level, report))


def _closes_lines(report: Report) -> Iterator[str]:
    if report.no_facts is not None:
        yield f"no facts: {report.no_facts}"
    if report.latest is None:
        return
    yield f"latest close: {_plain(report.latest.close)} on {report.latest.date}"
    if report.latest.date < report.last_session:
        yield _no_close([report.last_session], report.foreign)
    yield (
        "closes only: IC's alerts also look at the day's high and low, so an alert may have fired"
        " on a day that is not named here"
    )


def _lines(report: Report, titles: bool) -> Iterator[str]:
    symbol = printable(report.symbol)
    yield _age_line(report.age)
    yield f"symbol: {symbol}"
    yield from (f"{name}: that section cannot be read" for name in report.unreadable)
    if report.rows_without_symbol:
        yield (
            f"rows without a readable symbol, which cannot be tied to {symbol}:"
            f" {report.rows_without_symbol}"
        )
    if not report.levels:
        where = "the pack" if not report.unreadable else "what can be read of the pack"
        yield f"no level and no active alert for {symbol} in {where}"
        return
    yield from _closes_lines(report)
    for item in report.items:
        name = ""
        if titles:
            name = f' "{printable(item.watchlist)}"' if item.watchlist else " (no readable name)"
        none = "" if item.levels else ": no target and no entry zone"
        yield f"watchlist item {item.number}{name}{none}"
        for level in item.levels:
            yield from _level_lines(level, report, titles)
    for level in report.alerts:
        yield from _level_lines(level, report, titles)


def render(report: Report, *, titles: bool = False) -> str:
    """The report as text. Watchlist names and zone tiers are shown only with ``titles``."""
    return "\n".join(_lines(report, titles)) + "\n"
