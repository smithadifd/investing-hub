"""The price check: nine tests of one level against a year of daily closes.

``price_check`` is a pure function over plain values. It reads no clock, no file and no network, and
it does not know where the app's close came from. A level passes only when all nine tests ran and
passed. A test that cannot run gives ``cannot-tell``, which wins over ``suggestion``. Missing or
contradictory arguments give ``cannot-tell`` too: an unknown is said with ``"unknown"`` and no old
value with ``"none"``, so a forgotten ``None`` can never pass.

A finished session can lack its close (an empty date, see ``hub.bars.empty_dates``). A test that
needs that close cannot run, test 8 counts the session as inside the range, and test 4 is judged on
the closes that are there. The result names the date each time, also when the level passes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from hub.bars import (
    FUNCTIONS,
    NEW_YORK,
    NO_VALUE,
    UNKNOWN,
    Bar,
    Bars,
    Function,
    NoData,
    Split,
    empty_dates,
    finished_bars,
    function_gap,
    last_completed_session,
)

# Goes up with every change to what the check decides, a new default included.
RULES_VERSION = 1

APP_CLOSE_TOLERANCE = Decimal("0.01")
MIN_BARS = 200
YEAR_DAYS = 364
SCALE_BELOW_LOW = Decimal("0.5")
SCALE_ABOVE_HIGH = Decimal("2")
SPLIT_LOOKBACK_DAYS = 7
MAX_DAY_MOVE = Decimal("0.40")
ZONE_SESSIONS = 252
MAX_ZONE_SHARE = Decimal("0.25")
MAX_LEVEL_MOVE = Decimal("0.25")

DEFAULTS: dict[str, str] = {
    "app_close_tolerance": str(APP_CLOSE_TOLERANCE),
    "min_bars": str(MIN_BARS),
    "year_days": str(YEAR_DAYS),
    "scale_below_low": str(SCALE_BELOW_LOW),
    "scale_above_high": str(SCALE_ABOVE_HIGH),
    "split_lookback_days": str(SPLIT_LOOKBACK_DAYS),
    "max_day_move": str(MAX_DAY_MOVE),
    "zone_sessions": str(ZONE_SESSIONS),
    "max_zone_share": str(MAX_ZONE_SHARE),
    "max_level_move": str(MAX_LEVEL_MOVE),
}

# How many empty dates one line of text names. It decides nothing, so it is no default.
MAX_DATES_NAMED = 5

NO_OLD_VALUE: Literal["none"] = "none"

PASSED = "passed"
FAILED = "failed"
CANNOT_RUN = "cannot-run"

SUGGESTION = "suggestion"
CANNOT_TELL = "cannot-tell"

Range = tuple[Decimal, Decimal]


@dataclass(frozen=True)
class Level:
    """A level read from a source.

    ``side`` is "buy" or "sell" and ``kind`` is "price", "target" or "range". ``value`` is one
    price, or the lower and upper bound of a range. For a level given as a function it is that
    function's value on the latest close, or "no-value", and ``function`` names it for the report.
    """

    side: str
    kind: str
    value: Decimal | Range | Literal["no-value"]
    function: Function | None = None


@dataclass(frozen=True)
class Alias:
    """How the source named the instrument: "ticker" or "name".

    For a name, ``carries_over`` says whether a level quoted for it holds for the symbol: "yes",
    "no" or "no-entry". For a ticker it stays ``None``.
    """

    named_by: str
    carries_over: str | None = None


@dataclass(frozen=True)
class AppClose:
    """The app's latest close and the time it was recorded."""

    price: Decimal
    at: datetime


@dataclass(frozen=True)
class Check:
    """One test's result: "passed", "failed" or "cannot-run", and why in one line.

    ``empty_dates`` are the sessions without a close that touched it, a pass included.
    """

    number: int
    name: str
    status: str
    detail: str
    empty_dates: tuple[date, ...] = ()


@dataclass(frozen=True)
class PriceCheck:
    """All nine results, the outcome ("passed", "suggestion" or "cannot-tell") and the reason.

    ``reason_test`` is the number of the test the reason comes from. It is ``None`` when the level
    passed, and when the arguments themselves were refused. ``closes`` are the finished closes the
    tests used. ``empty_dates`` are all sessions without a close that touched a test, or for which
    the arguments were refused.
    """

    symbol: str
    outcome: str
    reason: str
    reason_test: int | None
    checks: tuple[Check, ...]
    closes: tuple[Bar, ...]
    empty_dates: tuple[date, ...]


@dataclass(frozen=True)
class _Input:
    level: Level
    source_date: date
    old_value: Decimal | Range | Literal["none"]
    alias: Alias
    data: Bars | NoData
    app_close: AppClose | Literal["unknown"]
    last_session: date | Literal["unknown"]
    bars: tuple[Bar, ...]
    empty: tuple[date, ...]

    def empty_since(self, start: date) -> tuple[date, ...]:
        return tuple(day for day in self.empty if day >= start)

    @property
    def bounds(self) -> Range | None:
        """The level as lower and upper bound, the same number twice for one price."""
        return None if self.level.value == NO_VALUE else _bounds(self.level.value)

    @property
    def latest(self) -> Decimal:
        return self.bars[-1].close

    @property
    def missing(self) -> str | None:
        """Why there is no finished bar to look at, or nothing when there is one."""
        if isinstance(self.data, NoData):
            return f"no data from {self.data.provider}: {self.data.reason} ({self.data.detail})"
        if self.last_session == UNKNOWN:
            return "the last completed session is unknown"
        if not self.bars:
            return "no bar of a finished session"
        return None

    @property
    def no_value(self) -> _Result | None:
        """The result for a function that has no value, or nothing."""
        if self.bounds is not None:
            return None
        gap = function_gap(self.level.function, self.data, self.last_session)
        return CANNOT_RUN, f"{_function_text(self.level.function)} has no value", gap

    @property
    def no_level(self) -> _Result | None:
        """The result when the level cannot be held against the bars, or nothing."""
        if self.missing:
            return CANNOT_RUN, self.missing, self.empty
        return self.no_value

    @property
    def no_latest(self) -> _Result | None:
        """The result when the last session has no close, or nothing.

        An older session's close is not the latest one.
        """
        if self.bars[-1].date == self.last_session:
            return None
        return CANNOT_RUN, self.behind, self.empty_since(self.last_session)

    @property
    def behind(self) -> str:
        return (
            f"the newest bar is of {self.bars[-1].date}, the last session was {self.last_session}"
        )


# Status, detail, and the empty dates that touched the result, if any.
_Result = tuple[str, str] | tuple[str, str, tuple[date, ...]]


def _data_agrees(given: _Input) -> _Result:
    if isinstance(given.data, NoData) or given.last_session == UNKNOWN:
        return CANNOT_RUN, given.missing or ""
    if not given.bars:
        return FAILED, "no bar of a finished session", given.empty
    newest = given.bars[-1].date
    if newest != given.last_session:
        return FAILED, given.behind, given.empty_since(given.last_session)
    if given.app_close == UNKNOWN:
        return FAILED, "the app's latest close is unknown"
    session = last_completed_session(given.app_close.at)
    if session == UNKNOWN:
        return CANNOT_RUN, "the session of the app's close is unknown"
    bar = next((bar for bar in given.bars if bar.date == session), None)
    if bar is None:
        gap = tuple(day for day in given.empty if day == session)
        return FAILED, f"no bar for {session}, the session of the app's close", gap
    price = given.app_close.price
    text = f"the app's close {price} against {bar.close} for {session}"
    if abs(price - bar.close) > bar.close * APP_CLOSE_TOLERANCE:
        return FAILED, text
    return PASSED, text


def _enough_data(given: _Input) -> _Result:
    if given.missing:
        return CANNOT_RUN, given.missing
    count = len(given.bars)
    return (FAILED if count < MIN_BARS else PASSED), f"{count} daily bars"


def _same_instrument(given: _Input) -> _Result:
    if given.alias.named_by == "ticker":
        return PASSED, "the source used the ticker"
    if given.alias.carries_over == "yes":
        return PASSED, "the name carries over to the symbol"
    if given.alias.carries_over == "no":
        return FAILED, "the name does not carry over to the symbol"
    return FAILED, "the name has no entry in the alias table"


def _plausible_scale(given: _Input) -> _Result:
    if given.no_level:
        return given.no_level
    start = given.bars[-1].date - timedelta(days=YEAR_DAYS)
    gap = given.empty_since(start)
    closes = [bar.close for bar in given.bars if bar.date >= start]
    low, high = min(closes), max(closes)
    text = f"52-week closes from {low} to {high}"
    lower, upper = given.bounds
    if lower < low * SCALE_BELOW_LOW or upper > high * SCALE_ABOVE_HIGH:
        return FAILED, text, gap
    return PASSED, text, gap


def _no_split(given: _Input) -> _Result:
    if isinstance(given.data, NoData):
        return CANNOT_RUN, given.missing or ""
    if given.data.splits == UNKNOWN:
        return CANNOT_RUN, "the split events are unknown"
    start = given.source_date - timedelta(days=SPLIT_LOOKBACK_DAYS)
    for split in given.data.splits:
        if split.date >= start:
            return FAILED, f"a {split.numerator}-for-{split.denominator} split on {split.date}"
    if given.missing:
        return CANNOT_RUN, given.missing, given.empty
    if given.bars[0].date >= start:
        return CANNOT_RUN, f"the bars begin on {given.bars[0].date}, too late to look from {start}"
    for before, bar in zip(given.bars, given.bars[1:], strict=False):
        if bar.date >= start and abs(bar.close - before.close) > before.close * MAX_DAY_MOVE:
            between = tuple(day for day in given.empty if before.date < day < bar.date)
            return FAILED, f"a move from {before.close} to {bar.close} on {bar.date}", between
    # The first day of the window is held against the close before it. With a session missing
    # between the newest close before the window and the window, that move is not the day's.
    anchor = max(bar.date for bar in given.bars if bar.date < start)
    gap = tuple(day for day in given.empty if day > anchor)
    if gap:
        return CANNOT_RUN, f"a jump since {start} cannot be ruled out", gap
    return PASSED, f"no split and no jump since {start}"


def _right_side(given: _Input) -> _Result:
    if given.no_level:
        return given.no_level
    if given.no_latest:
        return given.no_latest
    lower, upper = given.bounds
    wrong = upper >= given.latest if given.level.side == "buy" else lower <= given.latest
    return (FAILED if wrong else PASSED), f"the latest close is {given.latest}"


def _still_unused(given: _Input) -> _Result:
    if given.no_level:
        return given.no_level
    if given.bars[0].date > given.source_date:
        return CANNOT_RUN, f"the bars begin on {given.bars[0].date}, after the source's date"
    lower, upper = given.bounds
    for bar in given.bars:
        if bar.date < given.source_date:
            continue
        if bar.close <= upper if given.level.side == "buy" else bar.close >= lower:
            return FAILED, f"the close of {bar.date} was {bar.close}"
    gap = given.empty_since(given.source_date)
    if gap:
        return CANNOT_RUN, f"no close since {given.source_date} reached it, but one is missing", gap
    return PASSED, f"not reached since {given.source_date}"


def _means_something(given: _Input) -> _Result:
    if given.level.kind != "range":
        return PASSED, "only for a range"
    if given.no_level:
        return given.no_level
    lower, upper = given.bounds
    # A session without a close counts as inside, so it can only make this test fail.
    held = {bar.date: lower <= bar.close <= upper for bar in given.bars}
    held.update(dict.fromkeys(given.empty, True))
    sessions = sorted(held)[-ZONE_SESSIONS:]
    inside = sum(held[day] for day in sessions)
    gap = given.empty_since(sessions[0])
    text = f"{inside} of {len(sessions)} sessions were inside"
    if gap:
        text += f", {len(gap)} without a close counted as inside"
    return (FAILED if inside > len(sessions) * MAX_ZONE_SHARE else PASSED), text, gap


def _size_of_move(given: _Input) -> _Result:
    if given.no_value:
        return given.no_value
    if given.old_value != NO_OLD_VALUE:
        old, base = _bounds(given.old_value), "the old value"
    elif given.missing:
        return CANNOT_RUN, given.missing, given.empty
    elif given.no_latest:
        return given.no_latest
    else:
        old, base = (given.latest, given.latest), "the latest close"
    pairs = list(zip(given.bounds, old, strict=True))
    text = f"against {base}: " + ", ".join(f"{was} to {new}" for new, was in dict.fromkeys(pairs))
    if any(abs(new - was) > was * MAX_LEVEL_MOVE for new, was in pairs):
        return FAILED, text
    return PASSED, text


# Number, name, the test, and what a failure gives. A test that cannot run gives cannot-tell.
_TESTS: tuple[tuple[int, str, Callable[[_Input], _Result], str], ...] = (
    (1, "data is current and agrees", _data_agrees, CANNOT_TELL),
    (2, "enough data", _enough_data, CANNOT_TELL),
    (3, "same instrument", _same_instrument, SUGGESTION),
    (4, "plausible scale", _plausible_scale, CANNOT_TELL),
    (5, "no split or bad bar", _no_split, CANNOT_TELL),
    (6, "right side", _right_side, SUGGESTION),
    (7, "still unused", _still_unused, SUGGESTION),
    (8, "means something", _means_something, SUGGESTION),
    (9, "size of move", _size_of_move, SUGGESTION),
)


def price_check(
    *,
    symbol: str,
    level: Level,
    source_date: date,
    old_value: Decimal | Range | Literal["none"],
    alias: Alias,
    bars: Bars | NoData,
    app_close: AppClose | Literal["unknown"],
    checked_at: datetime,
    last_session: date | Literal["unknown"],
) -> PriceCheck:
    """Run all nine tests on one level.

    ``bars`` is what ``hub.bars.daily_bars`` returned, split events included. ``last_session`` is
    the last completed session at ``checked_at``, or "unknown".
    """
    problem = _problem(
        symbol, level, source_date, old_value, alias, bars, app_close, checked_at, last_session
    )
    gap: tuple[date, ...] = ()
    if not problem:
        finished, empty = finished_bars(bars, last_session), empty_dates(bars, last_session)
        problem, gap = _value_without_closes(level, bars, last_session, finished)
    if problem:
        checks = tuple(
            _check(number, name, CANNOT_RUN, problem, gap) for number, name, _, _ in _TESTS
        )
        reason = _naming(f"refused arguments: {problem}", gap)
        return PriceCheck(str(symbol), CANNOT_TELL, reason, None, checks, (), gap)

    given = _Input(
        level, source_date, old_value, alias, bars, app_close, last_session, finished, empty
    )
    checks = tuple(_check(number, name, *test(given)) for number, name, test, _ in _TESTS)
    touched = tuple(sorted({day for check in checks for day in check.empty_dates}))
    gives = {number: outcome for number, _, _, outcome in _TESTS}
    for outcome in (CANNOT_TELL, SUGGESTION):
        for check in checks:
            if check.status == PASSED:
                continue
            if outcome == (CANNOT_TELL if check.status == CANNOT_RUN else gives[check.number]):
                reason = f"test {check.number}, {check.name}: {check.detail}"
                return PriceCheck(symbol, outcome, reason, check.number, checks, finished, touched)
    reason = _naming("all nine tests passed", touched)
    return PriceCheck(symbol, PASSED, reason, None, checks, finished, touched)


def _naming(text: str, empty: tuple[date, ...]) -> str:
    """The text with the empty dates that touched the result, the oldest few by name."""
    if not empty:
        return text
    text += "; no close for " + ", ".join(map(str, empty[:MAX_DATES_NAMED]))
    more = len(empty) - MAX_DATES_NAMED
    return f"{text} and {more} more" if more > 0 else text


def _check(number: int, name: str, status: str, detail: str, empty: tuple[date, ...] = ()) -> Check:
    return Check(number, name, status, _naming(detail, empty), empty)


# --- arguments ------------------------------------------------------------------------------


def _bounds(value: Decimal | Range) -> Range:
    return value if isinstance(value, tuple) else (value, value)


def _function_text(function: Function | None) -> str:
    return "the level" if function is None else f"the {function.days}-day {function.name}"


def _is_price(value: Any) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _is_date(value: Any) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _is_time(value: Any) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _value_problem(value: Any, kind: str, name: str) -> str | None:
    """A range needs two ordered prices, any other kind one."""
    if kind != "range":
        return None if _is_price(value) else f"{name} is not one decimal price above zero"
    if not isinstance(value, tuple) or len(value) != 2 or not all(map(_is_price, value)):
        return f"{name} is not a pair of decimal prices above zero"
    return f"{name} has its lower bound above its upper" if value[0] > value[1] else None


def _level_problem(level: Any) -> str | None:
    if not isinstance(level, Level):
        return "the level is not a Level"
    if level.side not in ("buy", "sell"):
        return f"no such side: {level.side!r}"
    if level.kind not in ("price", "target", "range"):
        return f"no such kind: {level.kind!r}"
    function = level.function
    if function is not None:
        if level.kind == "range":
            return "a range cannot be a function"
        if not isinstance(function, Function) or function.name not in FUNCTIONS:
            return "no such function"
        if type(function.days) is not int or function.days < 1:
            return "the function needs a whole number of days above zero"
    if level.value == NO_VALUE:
        return "a level without a value has to be a function" if function is None else None
    return _value_problem(level.value, level.kind, "the level")


def _alias_problem(alias: Any) -> str | None:
    if not isinstance(alias, Alias):
        return "the alias result is not an Alias"
    if alias.named_by == "ticker" and alias.carries_over is None:
        return None
    if alias.named_by == "name" and alias.carries_over in ("yes", "no", "no-entry"):
        return None
    return f"no such alias result: {alias.named_by!r} with {alias.carries_over!r}"


def _bars_problem(symbol: str, data: Any) -> str | None:
    if not isinstance(data, Bars | NoData):
        return "the bars are neither Bars nor NoData"
    if data.symbol != symbol.upper():
        return f"the bars are for {data.symbol!r}"
    if isinstance(data, NoData):
        return None
    if not _is_time(data.requested_at):
        return "the time the bars were asked for has no time zone"
    if not isinstance(data.bars, tuple) or not all(isinstance(bar, Bar) for bar in data.bars):
        return "the bars are not a tuple of Bar values"
    if not all(_is_date(bar.date) and _is_price(bar.close) for bar in data.bars):
        return "a bar has no date, or no decimal close above zero"
    if any(a.date >= b.date for a, b in zip(data.bars, data.bars[1:], strict=False)):
        return "the bars are not in the order of their dates"
    if not isinstance(data.sent_empty, tuple) or not all(map(_is_date, data.sent_empty)):
        return "the dates sent with an empty close are not a list of dates"
    if data.splits == UNKNOWN:
        return None
    if not isinstance(data.splits, tuple) or not all(
        isinstance(split, Split) and _is_date(split.date) for split in data.splits
    ):
        return 'the split events are neither a list of splits nor "unknown"'
    return None


def _problem(
    symbol: Any,
    level: Any,
    source_date: Any,
    old_value: Any,
    alias: Any,
    data: Any,
    app_close: Any,
    checked_at: Any,
    last_session: Any,
) -> str | None:
    """The first missing, malformed or contradictory argument, or nothing."""
    if not isinstance(symbol, str) or not symbol:
        return "there is no symbol"
    problem = _level_problem(level) or _alias_problem(alias) or _bars_problem(symbol, data)
    if problem:
        return problem
    if old_value != NO_OLD_VALUE:
        problem = _value_problem(old_value, level.kind, "the old value")
        if problem:
            return problem
    if not _is_time(checked_at):
        return "the time of the check has no time zone"
    if not _is_date(source_date):
        return "the source has no date"
    if source_date > checked_at.astimezone(NEW_YORK).date():
        return "the source's date is after the check"
    if last_session != UNKNOWN:
        if not _is_date(last_session):
            return 'the last completed session is neither a date nor "unknown"'
        if last_session != last_completed_session(checked_at):
            return f"{last_session} was not the last completed session at the time of the check"
    if app_close != UNKNOWN:
        if not isinstance(app_close, AppClose) or not _is_price(app_close.price):
            return 'the app\'s close is neither a decimal price above zero nor "unknown"'
        if not _is_time(app_close.at):
            return "the time of the app's close has no time zone"
        if app_close.at > checked_at:
            return "the app's close is from after the check"
    return None


def _value_without_closes(
    level: Level,
    data: Bars | NoData,
    last_session: date | Literal["unknown"],
    finished: tuple[Bar, ...],
) -> tuple[str | None, tuple[date, ...]]:
    """Why a function cannot have the value it brings, and the empty dates in its window."""
    if level.function is None or level.value == NO_VALUE or not finished:
        return None, ()
    gap = function_gap(level.function, data, last_session)
    if len(finished) < level.function.days:
        return f"{_function_text(level.function)} has a value, but there are fewer bars", gap
    if gap:
        return f"{_function_text(level.function)} has a value, but not all its closes", gap
    return None, ()
