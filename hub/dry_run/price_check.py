"""The price check: nine tests of one level against a year of daily closes.

``price_check`` is a pure function over plain values. It reads no clock, no file and no network, and
it does not know where the app's close came from. A level passes only when all nine tests ran and
passed. A test that cannot run gives ``cannot-tell``, which wins over ``suggestion``. Missing or
contradictory arguments give ``cannot-tell`` too: an unknown is said with ``"unknown"`` and no old
value with ``"none"``, so a forgotten ``None`` can never pass.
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
    finished_bars,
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
    """One test's result: "passed", "failed" or "cannot-run", and why in one line."""

    number: int
    name: str
    status: str
    detail: str


@dataclass(frozen=True)
class PriceCheck:
    """All nine results, the outcome ("passed", "suggestion" or "cannot-tell") and the reason.

    ``reason_test`` is the number of the test the reason comes from. It is ``None`` when the level
    passed, and when the arguments themselves were refused. ``closes`` are the finished closes the
    tests used.
    """

    symbol: str
    outcome: str
    reason: str
    reason_test: int | None
    checks: tuple[Check, ...]
    closes: tuple[Bar, ...]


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
    def no_level(self) -> str | None:
        """Why the level cannot be held against the bars, or nothing when it can."""
        if self.missing:
            return self.missing
        if self.bounds is None:
            return f"{_function_text(self.level.function)} has no value"
        return None


_Result = tuple[str, str]


def _data_agrees(given: _Input) -> _Result:
    if isinstance(given.data, NoData) or given.last_session == UNKNOWN:
        return CANNOT_RUN, given.missing or ""
    if not given.bars:
        return FAILED, "no bar of a finished session"
    newest = given.bars[-1].date
    if newest != given.last_session:
        return FAILED, f"the newest bar is of {newest}, the last session was {given.last_session}"
    if given.app_close == UNKNOWN:
        return FAILED, "the app's latest close is unknown"
    session = last_completed_session(given.app_close.at)
    if session == UNKNOWN:
        return CANNOT_RUN, "the session of the app's close is unknown"
    bar = next((bar for bar in given.bars if bar.date == session), None)
    if bar is None:
        return FAILED, f"no bar for {session}, the session of the app's close"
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
        return CANNOT_RUN, given.no_level
    start = given.bars[-1].date - timedelta(days=YEAR_DAYS)
    closes = [bar.close for bar in given.bars if bar.date >= start]
    low, high = min(closes), max(closes)
    text = f"52-week closes from {low} to {high}"
    lower, upper = given.bounds
    if lower < low * SCALE_BELOW_LOW or upper > high * SCALE_ABOVE_HIGH:
        return FAILED, text
    return PASSED, text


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
        return CANNOT_RUN, given.missing
    if given.bars[0].date >= start:
        return CANNOT_RUN, f"the bars begin on {given.bars[0].date}, too late to look from {start}"
    for before, bar in zip(given.bars, given.bars[1:], strict=False):
        if bar.date >= start and abs(bar.close - before.close) > before.close * MAX_DAY_MOVE:
            return FAILED, f"a move from {before.close} to {bar.close} on {bar.date}"
    return PASSED, f"no split and no jump since {start}"


def _right_side(given: _Input) -> _Result:
    if given.no_level:
        return CANNOT_RUN, given.no_level
    lower, upper = given.bounds
    wrong = upper >= given.latest if given.level.side == "buy" else lower <= given.latest
    return (FAILED if wrong else PASSED), f"the latest close is {given.latest}"


def _still_unused(given: _Input) -> _Result:
    if given.no_level:
        return CANNOT_RUN, given.no_level
    if given.bars[0].date > given.source_date:
        return CANNOT_RUN, f"the bars begin on {given.bars[0].date}, after the source's date"
    lower, upper = given.bounds
    for bar in given.bars:
        if bar.date < given.source_date:
            continue
        if bar.close <= upper if given.level.side == "buy" else bar.close >= lower:
            return FAILED, f"the close of {bar.date} was {bar.close}"
    return PASSED, f"not reached since {given.source_date}"


def _means_something(given: _Input) -> _Result:
    if given.level.kind != "range":
        return PASSED, "only for a range"
    if given.no_level:
        return CANNOT_RUN, given.no_level
    lower, upper = given.bounds
    sessions = given.bars[-ZONE_SESSIONS:]
    inside = sum(1 for bar in sessions if lower <= bar.close <= upper)
    text = f"{inside} of {len(sessions)} closes were inside"
    return (FAILED if inside > len(sessions) * MAX_ZONE_SHARE else PASSED), text


def _size_of_move(given: _Input) -> _Result:
    if given.bounds is None:
        return CANNOT_RUN, f"{_function_text(given.level.function)} has no value"
    if given.old_value != NO_OLD_VALUE:
        old, base = _bounds(given.old_value), "the old value"
    elif given.missing:
        return CANNOT_RUN, given.missing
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
    if problem:
        checks = tuple(Check(number, name, CANNOT_RUN, problem) for number, name, _, _ in _TESTS)
        return PriceCheck(
            str(symbol), CANNOT_TELL, f"refused arguments: {problem}", None, checks, ()
        )

    finished = finished_bars(bars, last_session)
    given = _Input(level, source_date, old_value, alias, bars, app_close, last_session, finished)
    checks = tuple(Check(number, name, *test(given)) for number, name, test, _ in _TESTS)
    gives = {number: outcome for number, _, _, outcome in _TESTS}
    for outcome in (CANNOT_TELL, SUGGESTION):
        for check in checks:
            if check.status == PASSED:
                continue
            if outcome == (CANNOT_TELL if check.status == CANNOT_RUN else gives[check.number]):
                reason = f"test {check.number}, {check.name}: {check.detail}"
                return PriceCheck(symbol, outcome, reason, check.number, checks, finished)
    return PriceCheck(symbol, PASSED, "all nine tests passed", None, checks, finished)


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
    if not all(_is_date(bar.date) and _is_price(bar.close) for bar in data.bars):
        return "a bar has no date, or no decimal close above zero"
    if any(a.date >= b.date for a, b in zip(data.bars, data.bars[1:], strict=False)):
        return "the bars are not in the order of their dates"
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
    if level.function is not None and level.value != NO_VALUE:
        finished = finished_bars(data, last_session)
        if finished and len(finished) < level.function.days:
            return f"{_function_text(level.function)} has a value, but there are fewer bars"
    return None
