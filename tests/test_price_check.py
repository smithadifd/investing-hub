"""The nine tests of the price check, on invented tickers and synthetic closes only.

The base case passes all nine. Each case below changes one thing, so removing the test it names
turns it into a pass.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest

from hub.bars import (
    MARKET_HOLIDAYS,
    NEW_YORK,
    Bar,
    Bars,
    Function,
    NoData,
    Reason,
    Split,
    daily_bars,
    function_value,
)
from hub.dry_run import price_check as module
from hub.dry_run.price_check import (
    DEFAULTS,
    RULES_VERSION,
    Alias,
    AppClose,
    Level,
    price_check,
)

LAST = date(2027, 6, 11)  # a Friday
SOURCE = date(2027, 6, 7)  # the Monday before
AFTER_CLOSE = datetime(2027, 6, 11, 21, 0, tzinfo=UTC)  # 17:00 in New York
MONDAY_OPEN = datetime(2027, 6, 14, 15, 0, tzinfo=UTC)  # 11:00 in New York, a session under way


def D(text: str) -> Decimal:
    return Decimal(text)


def sessions(count: int, last: date = LAST) -> list[date]:
    """The newest ``count`` New York sessions up to ``last``, oldest first."""
    days: list[date] = []
    day = last
    while len(days) < count:
        if day.weekday() < 5 and day not in MARKET_HOLIDAYS[day.year]:
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def year(changes: dict[date, str] | None = None, *, count: int = 252, base: str = "50") -> Bars:
    """A flat year at ``base`` with some closes changed or added."""
    closes = {day: D(base) for day in sessions(count)}
    closes.update({day: D(text) for day, text in (changes or {}).items()})
    bars = tuple(Bar(day, closes[day]) for day in sorted(closes))
    return Bars("ZQXA", "test", AFTER_CLOSE, bars, (), ())


def emptied(data: Bars, *days: date) -> Bars:
    """The same bars, with the closes of ``days`` sent empty."""
    left = tuple(bar for bar in data.bars if bar.date not in days)
    return replace(data, bars=left, sent_empty=tuple(sorted(days)))


def buy(value: str = "40", function: Function | None = None) -> Level:
    return Level("buy", "price", D(value), function)


def sell(value: str = "60") -> Level:
    return Level("sell", "price", D(value))


def zone(lower: str, upper: str, side: str = "buy") -> Level:
    return Level(side, "range", (D(lower), D(upper)))


def check(**changes):
    given = {
        "symbol": "ZQXA",
        "level": buy(),
        "source_date": SOURCE,
        "old_value": "none",
        "alias": Alias("ticker"),
        "bars": year(),
        "app_close": AppClose(D("50"), AFTER_CLOSE),
        "checked_at": AFTER_CLOSE,
        "last_session": LAST,
    }
    given.update(changes)
    return price_check(**given)


def not_passed(result) -> dict[int, str]:
    return {c.number: c.status for c in result.checks if c.status != "passed"}


def assert_only(result, number: int, outcome: str, status: str = "failed") -> None:
    assert not_passed(result) == {number: status}
    assert (result.outcome, result.reason_test) == (outcome, number)
    assert result.reason.startswith(f"test {number}, ")


def touched(result) -> dict[int, tuple[date, ...]]:
    """The empty dates each test names, for the tests that name any."""
    return {c.number: c.empty_dates for c in result.checks if c.empty_dates}


def assert_passes(result) -> None:
    assert not_passed(result) == {}
    assert (result.outcome, result.reason_test) == ("passed", None)


@pytest.mark.parametrize(
    "level",
    [buy(), sell(), Level("sell", "target", D("60")), zone("40", "44"), zone("56", "60", "sell")],
)
def test_a_sound_level_passes_all_nine(level):
    result = check(level=level)
    assert_passes(result)
    assert [c.number for c in result.checks] == list(range(1, 10))
    assert result.closes[-1] == Bar(LAST, D("50"))


# --- test 1 ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("price", "passes"), [("50.5", True), ("49.5", True), ("50.51", False)])
def test_1_the_app_close_agrees_within_one_percent(price, passes):
    result = check(app_close=AppClose(D(price), AFTER_CLOSE))
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 1, "cannot-tell")


def test_1_the_newest_bar_is_the_last_sessions():
    data = year()
    # The app's close is of the session before, so only the missing newest bar is wrong.
    app_close = AppClose(D("50"), datetime(2027, 6, 10, 21, 0, tzinfo=UTC))
    result = check(bars=replace(data, bars=data.bars[:-1]), app_close=app_close)
    cannot_run = dict.fromkeys((5, 6, 7, 9), "cannot-run")
    assert not_passed(result) == {1: "failed", **cannot_run}
    assert (result.outcome, result.reason_test) == ("cannot-tell", 1)
    assert result.checks[0].empty_dates == (LAST,)


def test_1_an_app_close_from_an_earlier_session_is_held_against_that_sessions_bar():
    # Recorded on Friday before the close, so it is Thursday's, 48 and not Friday's 50.
    data = year({date(2027, 6, 10): "48"})
    before_close = datetime(2027, 6, 11, 19, 59, tzinfo=UTC)
    assert_passes(check(bars=data, app_close=AppClose(D("48"), before_close)))
    assert_only(check(bars=data, app_close=AppClose(D("50"), before_close)), 1, "cannot-tell")


def test_1_the_bar_for_the_app_closes_session_is_missing():
    data = year()
    holed = tuple(bar for bar in data.bars if bar.date != date(2027, 6, 10))
    app_close = AppClose(D("50"), datetime(2027, 6, 10, 21, 0, tzinfo=UTC))
    result = check(bars=replace(data, bars=holed), app_close=app_close)
    assert not_passed(result) == {1: "failed", 5: "cannot-run", 7: "cannot-run"}
    assert (result.outcome, result.reason_test) == ("cannot-tell", 1)
    assert result.checks[0].empty_dates == (date(2027, 6, 10),)


def test_1_an_unknown_app_close_is_cannot_tell():
    assert_only(check(app_close="unknown"), 1, "cannot-tell")


def test_1_an_app_close_from_a_year_without_holidays_is_cannot_tell():
    app_close = AppClose(D("50"), datetime(2024, 6, 12, 21, 0, tzinfo=UTC))
    assert_only(check(app_close=app_close), 1, "cannot-tell", "cannot-run")


def test_1_cannot_run_when_the_last_session_is_unknown():
    result = check(last_session="unknown")
    assert (result.outcome, result.reason_test) == ("cannot-tell", 1)
    assert {c.status for c in result.checks if c.number in (1, 2, 4, 5, 6, 7, 9)} == {"cannot-run"}


def test_1_bars_asked_for_before_the_close_do_not_hold_that_session():
    early = replace(year(), requested_at=datetime(2027, 6, 11, 19, 59, tzinfo=UTC))
    result = check(bars=early)
    assert not_passed(result) == {1: "failed", 6: "cannot-run", 9: "cannot-run"}
    assert (result.outcome, result.reason_test) == ("cannot-tell", 1)
    assert result.empty_dates == ()  # that session was still under way when asked


def chart(closes: dict[date, float | None], **meta) -> str:
    """The provider's answer with these closes, a ``None`` being an empty one."""
    opens = [datetime.combine(day, time(9, 30), NEW_YORK) for day in closes]
    result = {
        "meta": {
            "symbol": "ZQXA",
            "exchangeTimezoneName": "America/New_York",
            "dataGranularity": "1d",
            **meta,
        },
        "timestamp": [int(at.timestamp()) for at in opens],
        "indicators": {"quote": [{"close": list(closes.values())}]},
    }
    return json.dumps({"chart": {"result": [result], "error": None}})


def provider_answer(newest: str | None, stamped: str) -> str:
    """A year of closes at 50 as the provider sends them, with ``newest`` for the last session.

    The meta block carries ``stamped`` as the price at 16:00 of that session.
    """
    closes = dict.fromkeys(sessions(252), 50.0)
    closes[LAST] = None if newest is None else float(newest)
    return chart(
        closes,
        regularMarketPrice=float(stamped),
        regularMarketTime=int(datetime.combine(LAST, time(16), NEW_YORK).timestamp()),
    )


@pytest.mark.parametrize(
    ("level", "stamped", "filled", "suggests"),
    [
        ("40", "50.1", "50", False),
        ("45", "45.2", "45", True),  # the stamped price misses the level, the final close is on it
    ],
)
def test_1_an_empty_newest_close_gets_a_second_look(level, stamped, filled, suggests):
    def look(newest: str | None, at: datetime):
        answer = provider_answer(newest, stamped)
        return check(
            level=buy(level),
            bars=daily_bars("ZQXA", fetch=lambda url: answer, now=lambda: at),
            app_close=AppClose(D(filled), AFTER_CLOSE),
            checked_at=at,
        )

    evening = look(None, AFTER_CLOSE)
    cannot_run = dict.fromkeys((5, 6, 7, 9), "cannot-run")
    assert not_passed(evening) == {1: "failed", **cannot_run}
    assert (evening.outcome, evening.reason_test) == ("cannot-tell", 1)
    assert evening.closes[-1] == Bar(date(2027, 6, 10), D("50"))

    morning = look(filled, AFTER_CLOSE + timedelta(hours=15))
    assert morning.closes[-1] == Bar(LAST, D(filled))
    if suggests:
        assert not_passed(morning) == {6: "failed", 7: "failed"}
        assert (morning.outcome, morning.reason_test) == ("suggestion", 6)
    else:
        assert_passes(morning)


# --- tests 2 to 5 ---------------------------------------------------------------------------


def test_2_two_hundred_bars_are_enough():
    assert_passes(check(bars=year(count=200)))
    assert_only(check(bars=year(count=199)), 2, "cannot-tell")


@pytest.mark.parametrize("carries", ["no", "no-entry"])
def test_3_a_name_has_to_carry_over(carries):
    assert_only(check(alias=Alias("name", carries)), 3, "suggestion")
    assert_passes(check(alias=Alias("name", "yes")))


@pytest.mark.parametrize(
    ("level", "passes"),
    [
        (buy("25"), True),
        (buy("24.99"), False),
        (sell("100"), True),
        (sell("100.01"), False),
        (zone("24.99", "44"), False),
        (zone("60", "100.01", "sell"), False),
    ],
)
def test_4_both_bounds_are_on_the_scale_of_the_year(level, passes):
    result = check(level=level, old_value=level.value)
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 4, "cannot-tell")


@pytest.mark.parametrize(
    ("day", "passes"),
    [
        (date(2027, 6, 9), False),  # after the source
        (LAST, False),
        (SOURCE - timedelta(days=5), False),
        (SOURCE - timedelta(days=7), False),
        (SOURCE - timedelta(days=8), True),
        (SOURCE - timedelta(days=30), True),
    ],
)
def test_5_a_split_near_or_after_the_source_with_adjusted_closes(day, passes):
    result = check(bars=replace(year(), splits=(Split(day, D("2"), D("1")),)))
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 5, "cannot-tell")


def test_5_a_split_on_the_day_of_the_check_counts_before_its_session_has_ended():
    data = replace(year(), splits=(Split(date(2027, 6, 14), D("2"), D("1")),))
    result = check(bars=data, checked_at=MONDAY_OPEN)
    assert_only(result, 5, "cannot-tell")


def test_5_cannot_run_when_the_splits_are_unknown():
    result = check(bars=replace(year(), splits="unknown"))
    assert_only(result, 5, "cannot-tell", "cannot-run")


@pytest.mark.parametrize(("close", "passes"), [("70", True), ("70.01", False)])
def test_5_a_jump_since_a_week_before_the_source(close, passes):
    # The jump is on 2 June, before the source's date and inside the week before it.
    later = {day: close for day in sessions(252) if day >= date(2027, 6, 2)}
    result = check(
        bars=year(later),
        level=buy("60"),
        old_value=D("60"),
        app_close=AppClose(D(close), AFTER_CLOSE),
    )
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 5, "cannot-tell")


def test_5_an_older_jump_does_not_count():
    later = {day: "80" for day in sessions(252) if day >= date(2027, 5, 28)}
    level = {"level": buy("70"), "old_value": D("70")}
    assert_passes(check(bars=year(later), app_close=AppClose(D("80"), AFTER_CLOSE), **level))


def test_5_and_7_cannot_run_when_the_bars_begin_after_the_source():
    first = year().bars[0].date
    assert not_passed(check(source_date=first - timedelta(days=1))) == {
        5: "cannot-run",
        7: "cannot-run",
    }


# --- tests 6 to 9 ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "passes"),
    [
        (buy("49.99"), True),
        (buy("50"), False),
        (sell("50.01"), True),
        (sell("50"), False),
        (zone("45", "50"), False),
        (zone("50", "55", "sell"), False),
    ],
)
def test_6_the_level_is_on_its_side_of_the_latest_close(level, passes):
    # The source is of today, Monday, whose session has not ended: test 7 has no close to look at.
    before = "51" if level.side == "buy" else "49"
    result = check(
        level=level,
        source_date=date(2027, 6, 14),
        checked_at=MONDAY_OPEN,
        bars=year({LAST: "50"}, base=before),
    )
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 6, "suggestion")


@pytest.mark.parametrize(
    ("level", "close", "passes"),
    [
        (buy("45"), "45.01", True),
        (buy("45"), "45", False),
        (sell("55"), "54.99", True),
        (sell("55"), "55", False),
        (zone("42", "45"), "45", False),  # the upper bound of a buy range
        (zone("55", "58", "sell"), "55", False),  # the lower bound of a sell range
    ],
)
def test_7_one_close_at_the_level_since_the_source_uses_it_up(level, close, passes):
    result = check(level=level, bars=year({date(2027, 6, 9): close}))
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 7, "suggestion")


def test_7_the_sources_own_day_counts_and_the_day_before_does_not():
    assert_only(check(level=buy("45"), bars=year({SOURCE: "45"})), 7, "suggestion")
    assert_passes(check(level=buy("45"), bars=year({date(2027, 6, 4): "45"})))


def test_7_a_function_is_worked_out_once_and_held_against_every_day():
    data = year({date(2027, 6, 8): "45"})
    function = Function("low", 20)
    value = function_value(function, data, LAST)
    assert value == D("45")
    level = Level("buy", "price", value, function)
    assert_only(check(level=level, bars=data), 7, "suggestion")


@pytest.mark.parametrize(("inside", "passes"), [(63, True), (64, False)])
def test_8_a_zone_the_price_sits_in_for_a_quarter_of_the_year(inside, passes):
    closes = {day: "44" for day in sessions(252)[:inside]}
    result = check(level=zone("40", "44"), bars=year(closes))
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 8, "suggestion")


def test_8_looks_at_the_newest_252_sessions_and_only_at_ranges():
    # 120 of all 320 closes are inside, but only 52 of the newest 252.
    closes = {day: "44" for day in sessions(320)[:120]}
    data = year(closes, count=320)
    assert_passes(check(level=zone("40", "44"), bars=data))
    many = year({day: "44" for day in sessions(252)[:100]})
    assert_passes(check(level=buy("44"), bars=many))


@pytest.mark.parametrize(
    ("level", "old", "passes"),
    [
        (buy("37.5"), "none", True),
        (buy("37.49"), "none", False),
        (sell("62.51"), "none", False),
        (buy("40"), D("32"), True),
        (buy("40"), D("31.99"), False),
        (buy("30"), D("40"), True),
        (zone("37.49", "44"), "none", False),
        (zone("40", "44"), (D("31.99"), D("44")), False),  # only the lower bound moves far
        (zone("30", "45"), (D("30"), D("35.99")), False),  # only the upper bound moves far
    ],
)
def test_9_the_bound_that_moves_most(level, old, passes):
    result = check(level=level, old_value=old)
    if passes:
        assert_passes(result)
    else:
        assert_only(result, 9, "suggestion")


# --- a session without a close --------------------------------------------------------------


@pytest.mark.parametrize("sent", [True, False], ids=["an empty close", "no row at all"])
def test_a_missing_close_where_the_level_was_hit_is_never_a_pass(sent):
    last, hit = date(2026, 12, 23), date(2026, 12, 22)
    at = datetime(2026, 12, 24, 8, 0, tzinfo=NEW_YORK)

    def look(closes: dict[date, float | None]):
        data = daily_bars("ZQXA", fetch=lambda url: chart(closes), now=lambda: at)
        result = check(
            level=buy("92"),
            source_date=date(2026, 12, 18),
            bars=data,
            app_close=AppClose(D("100"), datetime(2026, 12, 23, 17, 0, tzinfo=NEW_YORK)),
            checked_at=at,
            last_session=last,
        )
        return result, function_value(Function("low", 5), data, last)

    filled = {**dict.fromkeys(sessions(240, last), 100.0), hit: 90.0}
    result, low = look(filled)
    assert_only(result, 7, "suggestion")
    assert low == D("90")

    holed = {day: close for day, close in filled.items() if day != hit}
    result, low = look({**filled, hit: None} if sent else holed)
    assert not_passed(result) == {5: "cannot-run", 7: "cannot-run"}
    assert (result.outcome, result.reason_test) == ("cannot-tell", 5)
    assert result.empty_dates == (hit,)
    assert "no close for 2026-12-22" in result.reason
    assert low == "no-value"


@pytest.mark.parametrize(
    ("empty", "passes"),
    [
        (date(2027, 6, 1), False),  # the first day of the look-back, 7 days before the source
        (date(2027, 6, 4), False),
        (date(2027, 5, 28), False),  # the session before the look-back
        (date(2027, 5, 27), True),  # a close follows it before the look-back starts
    ],
)
def test_5_cannot_run_with_an_empty_date_in_its_look_back(empty, passes):
    result = check(source_date=date(2027, 6, 8), bars=emptied(year(), empty))
    if passes:
        assert_passes(result)
        assert touched(result) == {4: (empty,)}
    else:
        assert_only(result, 5, "cannot-tell", "cannot-run")
        assert touched(result) == {4: (empty,), 5: (empty,)}


@pytest.mark.parametrize("missing", ["85", "50"], ids=["a jump", "no jump"])
def test_5_a_missing_close_before_the_look_back_can_hide_a_jump(missing):
    # The look-back starts on 1 June. The session before it is 28 May, and 31 May is a holiday.
    before = date(2027, 5, 28)
    data = year({before: missing})
    given = {"source_date": date(2027, 6, 8)}
    filled = check(bars=data, **given)
    if missing == "85":
        assert_only(filled, 5, "cannot-tell")  # 85 to 50 on the first day of the look-back
    else:
        assert_passes(filled)
    result = check(bars=emptied(data, before), **given)
    assert_only(result, 5, "cannot-tell", "cannot-run")
    assert result.checks[4].empty_dates == (before,)
    assert "no close for 2027-05-28" in result.reason


def test_5_a_split_or_a_jump_still_fails_beside_an_empty_date():
    empty = date(2027, 6, 2)
    split = replace(emptied(year(), empty), splits=(Split(SOURCE, D("2"), D("1")),))
    assert_only(check(bars=split), 5, "cannot-tell")
    later = {day: "80" for day in sessions(252) if day > empty}
    result = check(
        bars=emptied(year(later), empty),
        level=buy("70"),
        old_value=D("70"),
        app_close=AppClose(D("80"), AFTER_CLOSE),
    )
    assert_only(result, 5, "cannot-tell")
    assert result.checks[4].empty_dates == (empty,)  # the move spans it


def test_6_and_9_do_not_take_an_older_close_for_the_latest():
    # The source is of today, Monday, so test 7 has no session to look at.
    given = {
        "source_date": date(2027, 6, 14),
        "checked_at": MONDAY_OPEN,
        "bars": emptied(year(), LAST),
    }
    result = check(**given)
    cannot_run = dict.fromkeys((5, 6, 9), "cannot-run")
    assert not_passed(result) == {1: "failed", **cannot_run}
    assert touched(result) == dict.fromkeys((1, 4, 5, 6, 9), (LAST,))
    # With an old value test 9 does not use the latest close.
    result = check(**given, old_value=D("40"))
    assert not_passed(result) == {1: "failed", 5: "cannot-run", 6: "cannot-run"}


@pytest.mark.parametrize(
    ("empty", "changes", "status"),
    [
        (SOURCE, {}, "cannot-run"),  # the source's own day counts
        (date(2027, 6, 4), {}, "passed"),  # the session before it does not
        (SOURCE, {date(2027, 6, 9): "45"}, "failed"),  # another close did reach the level
    ],
)
def test_7_cannot_run_with_an_empty_date_since_the_source(empty, changes, status):
    result = check(level=buy("45"), bars=emptied(year(changes), empty))
    assert result.checks[6].status == status
    assert result.checks[6].empty_dates == ((empty,) if status == "cannot-run" else ())
    # The look-back of test 5 holds every one of these days too.
    assert (result.outcome, result.reason_test) == ("cannot-tell", 5)


def test_8_an_empty_date_counts_as_inside_and_stays_in_the_window():
    # 63 of the newest 252 sessions are inside, just not too many. The one before them is outside.
    days = sessions(253)
    data = year({day: "44" for day in days[1:64]}, count=253)
    assert_passes(check(level=zone("40", "44"), bars=data))
    result = check(level=zone("40", "44"), bars=emptied(data, days[200]))
    assert_only(result, 8, "suggestion")
    assert result.checks[7].detail.startswith("64 of 252 sessions were inside")
    assert result.checks[7].empty_dates == (days[200],)


def test_4_passes_on_the_closes_that_are_there_and_names_the_empty_date():
    empty = date(2026, 9, 14)
    result = check(bars=emptied(year(), empty))
    assert_passes(result)
    assert touched(result) == {4: (empty,)}
    assert result.empty_dates == (empty,)
    assert "no close for 2026-09-14" in result.checks[3].detail
    assert result.reason == "all nine tests passed; no close for 2026-09-14"


def test_an_empty_date_no_test_looks_at_is_not_named():
    result = check(bars=emptied(year(count=320), date(2026, 5, 14)))
    assert_passes(result)
    assert (result.empty_dates, result.reason) == ((), "all nine tests passed")


def test_a_line_names_five_empty_dates_and_the_field_holds_all():
    empty = tuple(day for day in sessions(252) if date(2026, 9, 14) <= day <= date(2026, 9, 22))
    assert len(empty) == 7
    result = check(bars=emptied(year(), *empty))
    assert_passes(result)
    assert result.empty_dates == empty
    assert result.reason == (
        "all nine tests passed; no close for "
        "2026-09-14, 2026-09-15, 2026-09-16, 2026-09-17, 2026-09-18 and 2 more"
    )
    five = check(bars=emptied(year(), *empty[:5]))
    assert five.reason.endswith("2026-09-17, 2026-09-18")


@pytest.mark.parametrize("asked", [MONDAY_OPEN, MONDAY_OPEN + timedelta(hours=6)])
def test_the_unfinished_row_of_today_is_not_an_empty_date(asked):
    data = replace(emptied(year(), date(2027, 6, 14)), requested_at=asked)
    result = check(bars=data, checked_at=MONDAY_OPEN)
    assert_passes(result)
    assert result.empty_dates == ()


def test_a_function_with_a_value_although_a_close_is_missing_is_refused():
    empty = date(2027, 5, 27)
    data = emptied(year({date(2027, 6, 1): "45"}), empty)
    assert function_value(Function("low", 20), data, LAST) == "no-value"
    result = check(level=buy("45", Function("low", 20)), bars=data)
    assert (result.outcome, result.reason_test) == ("cannot-tell", None)
    assert result.reason.startswith("refused arguments: the 20-day low has a value")
    assert "no close for 2027-05-27" in result.reason
    assert result.empty_dates == (empty,)
    # The nine closes of the shorter function are all later than the empty date.
    assert function_value(Function("low", 9), data, LAST) == D("45")
    assert_passes(check(level=buy("45", Function("low", 9)), bars=data))


def test_a_function_without_a_value_names_the_empty_date_in_its_window():
    empty = date(2027, 5, 27)
    level = Level("buy", "price", "no-value", Function("low", 20))
    result = check(level=level, bars=emptied(year(), empty))
    assert not_passed(result) == {n: "cannot-run" for n in (4, 6, 7, 9)}
    assert touched(result) == {n: (empty,) for n in (4, 6, 7, 9)}
    assert result.reason.endswith("the 20-day low has no value; no close for 2027-05-27")


# --- how the results combine ----------------------------------------------------------------


def test_cannot_tell_wins_over_a_lower_numbered_suggestion():
    result = check(
        alias=Alias("name", "no"),
        level=buy("45"),
        bars=replace(year({SOURCE: "45"}), splits=(Split(LAST, D("2"), D("1")),)),
    )
    assert not_passed(result) == {3: "failed", 5: "failed", 7: "failed"}
    assert (result.outcome, result.reason_test) == ("cannot-tell", 5)


def test_the_reason_is_the_lowest_numbered_of_the_winning_kind():
    two = check(alias=Alias("name", "no"), level=buy("45"), bars=year({SOURCE: "45"}))
    assert (two.outcome, two.reason_test) == ("suggestion", 3)
    both = check(app_close="unknown", bars=year(count=199))
    assert (both.outcome, both.reason_test) == ("cannot-tell", 1)


@pytest.mark.parametrize("reason", list(Reason))
def test_no_data_cannot_run(reason):
    result = check(bars=NoData("ZQXA", "test", AFTER_CLOSE, reason, "detail"))
    assert (result.outcome, result.reason_test) == ("cannot-tell", 1)
    assert not_passed(result) == {n: "cannot-run" for n in (1, 2, 4, 5, 6, 7, 9)}
    assert str(reason) in result.reason


@pytest.mark.parametrize("asked", [MONDAY_OPEN, MONDAY_OPEN + timedelta(hours=6)])
def test_an_unfinished_bar_is_left_out_before_any_test(asked):
    # Monday's bar is under way at 39: with it the buy level of 40 is on the wrong side and used.
    data = replace(year({date(2027, 6, 14): "39"}), requested_at=asked)
    result = check(bars=data, checked_at=MONDAY_OPEN)
    assert_passes(result)
    assert result.closes[-1].date == LAST


def test_a_function_over_more_days_than_there_are_bars_is_cannot_tell():
    function = Function("average", 253)
    assert function_value(function, year(), LAST) == "no-value"
    result = check(level=Level("buy", "price", "no-value", function))
    assert not_passed(result) == {n: "cannot-run" for n in (4, 6, 7, 9)}
    assert (result.outcome, result.reason_test) == ("cannot-tell", 4)
    assert "253-day average has no value" in result.reason


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": ""},
        {"symbol": "ZQXB"},
        {"level": Level("buy", "price", 40.0)},
        {"level": Level("buy", "price", None)},
        {"level": Level("buy", "price", "no-value")},
        {"level": Level("buy", "price", D("0"))},
        {"level": Level("buy", "price", D("NaN"))},
        {"level": Level("hold", "price", D("40"))},
        {"level": Level("buy", "stop", D("40"))},
        {"level": Level("buy", "range", D("40"))},
        {"level": Level("buy", "price", (D("40"), D("44")))},
        {"level": zone("44", "40")},
        {"level": Level("buy", "range", (D("40"), D("44")), Function("low", 20))},
        {"level": buy("40", Function("median", 20))},
        {"level": buy("40", Function("low", 0))},
        {"level": buy("40", Function("low", 253))},
        {"source_date": None},
        {"source_date": AFTER_CLOSE},
        {"source_date": date(2027, 6, 12)},
        {"old_value": None},
        {"old_value": "unknown"},
        {"old_value": (D("40"), D("44"))},
        {"level": zone("40", "44"), "old_value": (D("44"), D("40"))},
        {"alias": Alias("name")},
        {"alias": Alias("ticker", "no")},
        {"alias": Alias("guess")},
        {"bars": None},
        {"bars": replace(year(), splits=None)},
        {"bars": replace(year(), sent_empty=None)},
        {"bars": replace(year(), sent_empty=("2027-06-10",))},
        {"bars": replace(year(), bars=year().bars[::-1])},
        {"bars": replace(year(), bars=(*year().bars[:-1], Bar(LAST, D("0"))))},
        {"bars": replace(year(), bars=(*year().bars[:-1], Bar(LAST, 50.0)))},
        {"app_close": None},
        {"app_close": AppClose(50.0, AFTER_CLOSE)},
        {"app_close": AppClose(D("50"), datetime(2027, 6, 11, 21, 0))},
        {"app_close": AppClose(D("50"), AFTER_CLOSE + timedelta(seconds=1))},
        {"checked_at": datetime(2027, 6, 11, 21, 0)},
        {"last_session": None},
        {"last_session": date(2027, 6, 10)},
        {"last_session": date(2027, 6, 14)},
    ],
)
def test_a_missing_or_contradictory_argument_is_cannot_tell(changes):
    result = check(**changes)
    assert (result.outcome, result.reason_test) == ("cannot-tell", None)
    assert result.reason.startswith("refused arguments: ")
    assert {c.status for c in result.checks} == {"cannot-run"}


@pytest.mark.parametrize(
    "container",
    [list, lambda bars: None, lambda bars: (*bars[:-1], "a bar")],
    ids=["a list", "None", "a wrong element"],
)
def test_malformed_bars_are_refused_without_an_exception(container):
    data = year()
    result = check(bars=replace(data, bars=container(data.bars)))
    assert (result.outcome, result.reason_test) == ("cannot-tell", None)
    assert result.reason == "refused arguments: the bars are not a tuple of Bar values"


def test_the_zone_window_is_exactly_252_sessions():
    # One close inside on the oldest session of the window, and one on the session before it.
    days = sessions(254)
    data = year({days[-252]: "44", days[-253]: "44"}, count=254)
    result = check(level=zone("40", "44"), bars=data)
    assert_passes(result)
    assert result.checks[7].detail == "1 of 252 sessions were inside"


def test_the_year_of_the_scale_is_exactly_364_days():
    oldest = LAST - timedelta(days=364)
    data = year({oldest: "48", oldest - timedelta(days=1): "47"}, count=260)
    assert check(bars=data).checks[3].detail == "52-week closes from 48 to 50"


def test_the_defaults_are_exported_with_a_rules_version():
    assert RULES_VERSION == 1
    assert DEFAULTS == {name: str(getattr(module, name.upper())) for name in DEFAULTS}
    assert len(DEFAULTS) == 10
