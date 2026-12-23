"""One year of daily closes for one symbol, with its split events.

``daily_bars`` asks Yahoo Finance's keyless chart address and returns ``Bars``, or ``NoData`` with
a reason from a closed list. It never returns an empty success. The fetch is a parameter, so tests
and other callers need no network.

What this module assumes of the provider: closes are adjusted for splits and not for dividends, and
a good answer to a request that asks for splits and lists none means there were none.
``scripts/check_bars_source.py`` shows both against the live source.

In the evening the row of that day's session can still have an empty close, with a price only in the
answer's ``meta`` block. That price is not proven to be the final close, so it is never used: the
row is left out, and the caller asks again on a later day. Futures are not covered: the provider
sends a second, live row for the same date, and the answer is refused as malformed.

A session in the middle can lack its close too. ``empty_dates`` names those dates, and a reader of
the bars has to ask it: a level can have been reached on a day whose close is not there.

It also holds what every reader of the bars needs: the last completed New York session, the cut
that leaves out unfinished bars, and the closed list of functions (N-day low, high and average).
Prices are decimals throughout.
"""

from __future__ import annotations

import http.client
import json
import re
import struct
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

PROVIDER = "yahoo"
TIMEOUT_SECONDS = 20.0
MAX_BYTES = 5_000_000
# How much of the provider's own text a detail repeats, and the mark that says it was cut.
MAX_PROVIDER_TEXT = 80
CUT_MARK = " [cut]"

UNKNOWN: Literal["unknown"] = "unknown"
NO_VALUE: Literal["no-value"] = "no-value"

NEW_YORK = ZoneInfo("America/New_York")
SESSION_CLOSE = time(16, 0)

_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    "?range=1y&interval=1d&events=div%2Csplits"
)
_SYMBOL = re.compile(r"[A-Z0-9.^][A-Z0-9.^=-]{0,20}")

# Full-day closures of the New York market. A year that is not here gives "unknown". A closure
# announced at short notice is not here either: the provider then has no bar for that day, so a
# check that needs the last session's bar fails instead of passing on an older one.
MARKET_HOLIDAYS: dict[int, frozenset[date]] = {
    2026: frozenset(
        {
            date(2026, 1, 1),
            date(2026, 1, 19),
            date(2026, 2, 16),
            date(2026, 4, 3),
            date(2026, 5, 25),
            date(2026, 6, 19),
            date(2026, 7, 3),
            date(2026, 9, 7),
            date(2026, 11, 26),
            date(2026, 12, 25),
        }
    ),
    2027: frozenset(
        {
            date(2027, 1, 1),
            date(2027, 1, 18),
            date(2027, 2, 15),
            date(2027, 3, 26),
            date(2027, 5, 31),
            date(2027, 6, 18),
            date(2027, 7, 5),
            date(2027, 9, 6),
            date(2027, 11, 25),
            date(2027, 12, 24),
        }
    ),
}


class Reason(StrEnum):
    """Why there is no data. This list is closed."""

    BAD_SYMBOL = "bad-symbol"
    UNKNOWN_SYMBOL = "unknown-symbol"
    TIMEOUT = "timeout"
    UNREACHABLE = "unreachable"
    REFUSED = "refused"
    MALFORMED = "malformed"
    EMPTY = "empty"
    BAD_CLOSE = "bad-close"


@dataclass(frozen=True)
class Bar:
    """One session: its date on the exchange, and its close."""

    date: date
    close: Decimal


@dataclass(frozen=True)
class Split:
    """One split event. A 2-for-1 split has numerator 2 and denominator 1."""

    date: date
    numerator: Decimal
    denominator: Decimal


@dataclass(frozen=True)
class Bars:
    """A year of bars, oldest first. ``splits`` is empty when the provider says there were none.

    ``sent_empty`` are the dates the provider sent with an empty close and no other close. It is
    not the whole list of dates without a close: ``empty_dates`` is.
    """

    symbol: str
    provider: str
    requested_at: datetime
    bars: tuple[Bar, ...]
    splits: tuple[Split, ...] | Literal["unknown"]
    sent_empty: tuple[date, ...]


@dataclass(frozen=True)
class NoData:
    """No usable answer, and why."""

    symbol: str
    provider: str
    requested_at: datetime
    reason: Reason
    detail: str


@dataclass(frozen=True)
class Function:
    """A level given as a function of the closes: ``low``, ``high`` or ``average`` over N days."""

    name: str
    days: int


FUNCTIONS = ("low", "high", "average")


class BarsError(Exception):
    """A fetch or an answer that gives no data."""

    def __init__(self, reason: Reason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


# --- the client -----------------------------------------------------------------------------


def chart_url(symbol: str) -> str:
    """The address of one year of daily bars with split events."""
    return _CHART_URL.format(symbol=quote(symbol, safe=".^=-"))


def fetch_text(url: str) -> str:
    """GET one address. Raises ``BarsError``, or the network error itself."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise BarsError(Reason.MALFORMED, f"the answer is over {MAX_BYTES} bytes")
    return raw.decode("utf-8")


def daily_bars(
    symbol: str,
    *,
    fetch: Callable[[str], str] = fetch_text,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Bars | NoData:
    """One year of daily bars for ``symbol``, written the way the provider writes it.

    The provider writes a share class with a hyphen (``ZQX-B``) and does not find it with a dot
    (``ZQX.B``). The symbol is asked for as given, so the caller rewrites it first.
    """
    asked = symbol.upper()
    requested_at = now()
    try:
        if not _SYMBOL.fullmatch(asked):
            raise BarsError(Reason.BAD_SYMBOL, f"not a symbol the provider can be asked: {asked!r}")
        text = _fetch(chart_url(asked), fetch)
        bars, splits, sent_empty = parse_chart(asked, text)
    except BarsError as exc:
        return NoData(asked, PROVIDER, requested_at, exc.reason, exc.detail)
    return Bars(asked, PROVIDER, requested_at, bars, splits, sent_empty)


def _fetch(url: str, fetch: Callable[[str], str]) -> str:
    try:
        return fetch(url)
    except urllib.error.HTTPError as exc:
        reason = Reason.UNKNOWN_SYMBOL if exc.code == 404 else Reason.REFUSED
        raise BarsError(reason, f"HTTP {exc.code}") from None
    except TimeoutError:
        raise BarsError(Reason.TIMEOUT, "no answer in time") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise BarsError(Reason.TIMEOUT, "no connection in time") from None
        raise BarsError(Reason.UNREACHABLE, f"no connection: {exc.reason}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise BarsError(Reason.UNREACHABLE, f"connection lost: {type(exc).__name__}") from None
    except UnicodeDecodeError:
        raise BarsError(Reason.MALFORMED, "the answer is not UTF-8") from None


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a number")


def parse_chart(
    symbol: str, text: str
) -> tuple[tuple[Bar, ...], tuple[Split, ...] | Literal["unknown"], tuple[date, ...]]:
    """Read one chart answer: the bars, the splits and the dates sent with an empty close.

    Raises ``BarsError`` when it holds no usable bars.
    """
    try:
        root = json.loads(text, parse_float=Decimal, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        raise BarsError(Reason.MALFORMED, "the answer is not JSON") from None
    chart = _dict(_dict(root, "answer").get("chart"), "chart")

    error = chart.get("error")
    if error is not None:
        code = error.get("code") if isinstance(error, dict) else None
        if code == "Not Found":
            raise BarsError(Reason.UNKNOWN_SYMBOL, "the provider does not know the symbol")
        detail = f"the provider answered with an error: {_provider_text(code)}"
        raise BarsError(Reason.REFUSED, detail)

    result = _dict(_first(chart.get("result"), "result"), "result")
    meta = _dict(result.get("meta"), "meta")
    named = meta.get("symbol")
    if not isinstance(named, str) or named.upper() != symbol:
        raise BarsError(Reason.MALFORMED, f"the answer is about {_provider_text(named)}")
    if meta.get("dataGranularity", "1d") != "1d":
        raise BarsError(Reason.MALFORMED, "the bars are not daily")
    zone = _zone(meta.get("exchangeTimezoneName"))

    if "timestamp" not in result:
        raise BarsError(Reason.EMPTY, "the answer holds no bars")
    stamps = _list(result["timestamp"], "timestamp")
    indicators = _dict(result.get("indicators"), "indicators")
    closes = _list(_dict(_first(indicators.get("quote"), "quote"), "quote").get("close"), "close")
    if len(stamps) != len(closes):
        raise BarsError(Reason.MALFORMED, f"{len(stamps)} dates but {len(closes)} closes")

    by_date: dict[date, Bar] = {}
    empty: set[date] = set()
    for stamp, raw in zip(stamps, closes, strict=True):
        day = _day(stamp, zone)
        if raw is None:
            empty.add(day)
            continue
        if day in by_date:
            raise BarsError(Reason.MALFORMED, f"two closes for {day}")
        by_date[day] = Bar(day, _close(raw, day))
    if not by_date:
        raise BarsError(Reason.EMPTY, "every close is empty")
    bars = tuple(by_date[day] for day in sorted(by_date))
    return bars, _splits(result, zone), tuple(sorted(empty - by_date.keys()))


def _dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BarsError(Reason.MALFORMED, f"{name} is missing or not an object")
    return value


def _list(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise BarsError(Reason.MALFORMED, f"{name} is missing or not a list")
    return value


def _first(value: Any, name: str) -> Any:
    items = _list(value, name)
    if not items:
        raise BarsError(Reason.MALFORMED, f"{name} is empty")
    return items[0]


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (TypeError, ValueError, OSError, KeyError):
        detail = f"no such exchange time zone: {_provider_text(name)}"
        raise BarsError(Reason.MALFORMED, detail) from None


def _provider_text(value: Any) -> str:
    """What the provider sent, made fit for a detail: one line, printable, and not long."""
    text = value if isinstance(value, str) else repr(value)
    # Every character becomes at least one, so one more than the limit is enough to look at.
    shown = "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text[: MAX_PROVIDER_TEXT + 1]
    )
    if len(shown) > MAX_PROVIDER_TEXT:
        return shown[:MAX_PROVIDER_TEXT] + CUT_MARK
    return shown


def _day(stamp: Any, zone: ZoneInfo) -> date:
    """The session's date where the exchange is; in UTC some exchanges fall on the day before."""
    if not isinstance(stamp, int) or isinstance(stamp, bool):
        raise BarsError(Reason.MALFORMED, "a bar's time is not a whole number")
    try:
        return datetime.fromtimestamp(stamp, zone).date()
    except (OverflowError, OSError, ValueError):
        raise BarsError(Reason.MALFORMED, "a bar's time is out of range") from None


def _number(raw: Any) -> Decimal | None:
    if isinstance(raw, bool) or not isinstance(raw, int | Decimal):
        return None
    value = Decimal(raw)
    return value if value.is_finite() and abs(value) < Decimal("1e15") else None


def _close(raw: Any, day: date) -> Decimal:
    value = _number(raw)
    if value is None:
        raise BarsError(Reason.MALFORMED, f"the close for {day} is not a usable number")
    # Judged on the number that is kept: a tiny positive one is turned into zero on the way.
    quoted = _as_quoted(value)
    if quoted <= 0:
        raise BarsError(Reason.BAD_CLOSE, f"the close for {day} is not above zero")
    return quoted


def _as_single(number: float) -> float:
    return struct.unpack("f", struct.pack("f", number))[0]


def _as_quoted(value: Decimal) -> Decimal:
    """Undo the provider's single-precision rounding: 45.279998779296875 was quoted as 45.28.

    Left as sent, a close exactly at a level would land just beside it. A value that is a single
    precision number becomes the shortest decimal for that same number; any other stays as sent.

    A limit of the source: from about 131,000 up, single precision is coarser than a cent, so the
    quoted price cannot be recovered.
    """
    number = float(value)
    if _as_single(number) != number:
        return value
    for digits in range(6, 9):
        text = f"{number:.{digits}g}"
        if _as_single(float(text)) == number:
            return Decimal(text)
    return value


def _splits(result: dict[str, Any], zone: ZoneInfo) -> tuple[Split, ...] | Literal["unknown"]:
    """The split events; none listed means none happened, an unreadable list means unknown."""
    events = result.get("events", {})
    if not isinstance(events, dict):
        return UNKNOWN
    listed = events.get("splits", {})
    if not isinstance(listed, dict):
        return UNKNOWN
    found = []
    for event in listed.values():
        if not isinstance(event, dict):
            return UNKNOWN
        numerator, denominator = _number(event.get("numerator")), _number(event.get("denominator"))
        if numerator is None or denominator is None or numerator <= 0 or denominator <= 0:
            return UNKNOWN
        try:
            day = _day(event.get("date"), zone)
        except BarsError:
            return UNKNOWN
        found.append(Split(day, numerator, denominator))
    return tuple(sorted(found, key=lambda split: split.date))


# --- sessions and functions -----------------------------------------------------------------


def _trades(day: date, holidays: frozenset[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


def last_completed_session(at: datetime) -> date | Literal["unknown"]:
    """The newest New York session whose close had passed at ``at``.

    Unknown when a day it has to look at is in a year ``MARKET_HOLIDAYS`` does not cover. Days with
    an early close count from the usual closing time, so for those few hours the answer is the
    session before.
    """
    if at.tzinfo is None:
        raise ValueError("the time needs a time zone")
    local = at.astimezone(NEW_YORK)
    day = local.date()
    if local.time() < SESSION_CLOSE:
        day -= timedelta(days=1)
    while True:
        holidays = MARKET_HOLIDAYS.get(day.year)
        if holidays is None:
            return UNKNOWN
        if _trades(day, holidays):
            return day
        day -= timedelta(days=1)


def _newest_finished(data: Bars | NoData, last_session: date | Literal["unknown"]) -> date | None:
    """The newest date a finished session can have, or nothing when that is unknown."""
    if isinstance(data, NoData) or last_session == UNKNOWN:
        return None
    ended_when_asked = last_completed_session(data.requested_at)
    if ended_when_asked == UNKNOWN:
        return None
    return min(last_session, ended_when_asked)


def finished_bars(data: Bars | NoData, last_session: date | Literal["unknown"]) -> tuple[Bar, ...]:
    """The bars of finished sessions only: the one cut every test and function goes through.

    A bar goes when it is later than the last completed session, and also when its session had not
    ended yet at the time the bars were asked for. Nothing is left when either is unknown.
    """
    newest = _newest_finished(data, last_session)
    if newest is None:
        return ()
    return tuple(bar for bar in data.bars if bar.date <= newest)


def empty_dates(data: Bars | NoData, last_session: date | Literal["unknown"]) -> tuple[date, ...]:
    """The dates of finished sessions that have no close, oldest first.

    These are the dates the provider sent with an empty close, and the New York trading days from
    the first bar on that have no row at all. The cut is the one of ``finished_bars``, so a session
    still under way is never here.

    Limits: a trading day without a row is only seen in a year ``MARKET_HOLIDAYS`` covers, so one
    missing in December 2025 is not. A closure of the market that was not planned counts as an
    empty date, and so does a holiday that only a foreign exchange keeps; both err on the safe side.
    """
    newest = _newest_finished(data, last_session)
    if newest is None:
        return ()
    days = {day for day in data.sent_empty if day <= newest}
    day = data.bars[0].date if data.bars else newest
    while day <= newest:
        holidays = MARKET_HOLIDAYS.get(day.year)
        if holidays is not None and _trades(day, holidays):
            days.add(day)
        day += timedelta(days=1)
    return tuple(sorted(days - {bar.date for bar in data.bars}))


def function_gap(
    function: Function, data: Bars | NoData, last_session: date | Literal["unknown"]
) -> tuple[date, ...]:
    """The empty dates after the oldest of the newest N finished closes.

    With one of these the N closes are not those of the newest N sessions.
    """
    window = finished_bars(data, last_session)[-function.days :]
    empty = empty_dates(data, last_session)
    return tuple(day for day in empty if not window or day > window[0].date)


def function_value(
    function: Function, data: Bars | NoData, last_session: date | Literal["unknown"]
) -> Decimal | Literal["no-value"]:
    """The function over the newest N finished closes.

    No value with fewer closes than N, when the last completed session's bar is not there, or when
    a session after the oldest of the N closes has no close.
    """
    if function.name not in FUNCTIONS:
        raise ValueError(f"no such function: {function.name!r}")
    if function.days < 1:
        raise ValueError("a function needs at least one day")
    bars = finished_bars(data, last_session)
    if len(bars) < function.days or bars[-1].date != last_session:
        return NO_VALUE
    if function_gap(function, data, last_session):
        return NO_VALUE
    closes = [bar.close for bar in bars[-function.days :]]
    if function.name == "low":
        return min(closes)
    if function.name == "high":
        return max(closes)
    return sum(closes, Decimal(0)) / len(closes)
