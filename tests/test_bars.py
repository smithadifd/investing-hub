"""The daily-bars client, the last completed session and the functions, on invented data."""

from __future__ import annotations

import http.client
import importlib.util
import io
import json
import urllib.error
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from hub import bars as module
from hub.bars import (
    Bar,
    Bars,
    BarsError,
    Function,
    NoData,
    Reason,
    Split,
    daily_bars,
    empty_dates,
    finished_bars,
    function_gap,
    function_value,
    last_completed_session,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "bars"
NOW = datetime(2026, 6, 12, 21, 0, tzinfo=UTC)
LAST = date(2026, 6, 12)


def D(text: str) -> Decimal:
    return Decimal(text)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def ask(answer: str | Exception, symbol: str = "ZQXA") -> Bars | NoData:
    def fetch(url: str) -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return daily_bars(symbol, fetch=fetch, now=lambda: NOW)


def changed(change, name: str = "plain.json") -> str:
    """A fixture with its one result changed in place."""
    body = json.loads(fixture(name))
    change(body["chart"]["result"][0])
    return json.dumps(body)


def with_closes(closes: list) -> str:
    return changed(lambda r: r["indicators"]["quote"][0].update(close=closes))


# --- a good answer --------------------------------------------------------------------------


def test_a_year_is_asked_for_with_splits_and_carries_provider_and_time():
    urls = []

    def fetch(url: str) -> str:
        urls.append(url)
        return fixture("plain.json")

    data = daily_bars("zqxa", fetch=fetch, now=lambda: NOW)
    assert urls == [
        "https://query1.finance.yahoo.com/v8/finance/chart/ZQXA"
        "?range=1y&interval=1d&events=div%2Csplits"
    ]
    assert (data.symbol, data.provider, data.requested_at) == ("ZQXA", "yahoo", NOW)
    assert [bar.date.day for bar in data.bars] == [8, 9, 10, 11, 12]
    assert data.bars[-1] == Bar(LAST, D("46.25"))


def test_no_split_listed_means_there_were_none():
    assert ask(fixture("plain.json")).splits == ()


def test_split_events_are_read():
    data = ask(fixture("split.json"), "ZQXB")
    assert data.splits == (Split(date(2026, 6, 10), D("2"), D("1")),)


def test_a_dividend_alone_is_no_split():
    text = changed(lambda r: r["events"].pop("splits"), "split.json")
    assert ask(text, "ZQXB").splits == ()


@pytest.mark.parametrize(
    "events",
    [
        None,
        [],
        {"splits": None},
        {"splits": []},
        {"splits": {"1": None}},
        {"splits": {"1": {"numerator": 2, "denominator": 1}}},
        {"splits": {"1": {"date": 1781098200, "denominator": 1}}},
        {"splits": {"1": {"date": 1781098200, "numerator": 2, "denominator": 0}}},
        {"splits": {"1": {"date": 1781098200, "numerator": "2", "denominator": 1}}},
    ],
)
def test_split_events_that_cannot_be_read_are_unknown_and_the_bars_stay(events):
    data = ask(changed(lambda r: r.update(events=events)))
    assert data.splits == "unknown"
    assert len(data.bars) == 5


def test_a_single_precision_close_is_read_as_it_was_quoted():
    # As sent it is just under 45.28, so a level of 45.28 would not look reached.
    assert ask(fixture("plain.json")).bars[1].close == D("45.28")


@pytest.mark.parametrize(
    ("sent", "read"),
    [
        (6000.1201171875, "6000.12"),
        (750000.25, "750000.25"),
        (123.456789, "123.456789"),  # not a single-precision number: left as sent
        (0.012345679104328156, "0.012345679"),
        (45, "45"),
    ],
)
def test_other_closes_keep_their_value(sent, read):
    assert ask(with_closes([sent] * 5)).bars[0].close == D(read)


def test_an_empty_close_is_left_out():
    data = ask(with_closes([45.0, None, 45.5, 46.1, None]))
    assert [bar.date.day for bar in data.bars] == [8, 10, 11]


def test_the_dates_sent_with_an_empty_close_are_handed_out():
    assert ask(fixture("plain.json")).sent_empty == ()
    data = ask(with_closes([45.0, None, 45.5, 46.1, None]))
    assert data.sent_empty == (date(2026, 6, 9), LAST)


@pytest.mark.parametrize("closes", [[None, 45.0], [45.0, None]])
def test_an_empty_row_beside_a_close_for_the_same_date_is_not_an_empty_date(closes):
    def twice(result: dict) -> None:
        result["timestamp"][1] = result["timestamp"][0]
        result["indicators"]["quote"][0]["close"][:2] = closes

    data = ask(changed(twice))
    assert data.bars[0] == Bar(date(2026, 6, 8), D("45"))
    assert data.sent_empty == ()


def test_bars_come_oldest_first():
    data = ask(changed(lambda r: r["timestamp"].reverse()))
    assert [bar.date.day for bar in data.bars] == [8, 9, 10, 11, 12]
    assert data.bars[0].close == D("46.25")


def test_a_session_has_the_date_of_its_exchange():
    # 23:30 UTC on the 7th is the morning of the 8th in Sydney.
    def move(result: dict) -> None:
        result["meta"]["exchangeTimezoneName"] = "Australia/Sydney"
        result["timestamp"] = [stamp - 14 * 3600 for stamp in result["timestamp"]]

    assert ask(changed(move)).bars[0].date == date(2026, 6, 8)


# --- no data --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TimeoutError("slow"), Reason.TIMEOUT),
        (urllib.error.URLError(TimeoutError("slow")), Reason.TIMEOUT),
        (urllib.error.URLError("no route"), Reason.UNREACHABLE),
        (ConnectionResetError(), Reason.UNREACHABLE),
        (http.client.IncompleteRead(b""), Reason.UNREACHABLE),
        (urllib.error.HTTPError("u", 404, "m", None, io.BytesIO()), Reason.UNKNOWN_SYMBOL),
        (urllib.error.HTTPError("u", 429, "m", None, io.BytesIO()), Reason.REFUSED),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), Reason.MALFORMED),
        (BarsError(Reason.MALFORMED, "too long"), Reason.MALFORMED),
    ],
)
def test_a_failed_request_is_no_data(error, reason):
    data = ask(error)
    assert isinstance(data, NoData)
    assert (data.symbol, data.requested_at, data.reason) == ("ZQXA", NOW, reason)
    assert data.detail


@pytest.mark.parametrize(
    "symbol", ["", " ZQXA", "ZQ XA", "ZQXA\n", "../ZQXA", "ZQXA?x=1", "Z" * 22]
)
def test_a_bad_symbol_is_never_asked_for(symbol):
    def fetch(url: str) -> str:
        raise AssertionError("no request may be made")

    data = daily_bars(symbol, fetch=fetch, now=lambda: NOW)
    assert (type(data), data.reason) == (NoData, Reason.BAD_SYMBOL)


@pytest.mark.parametrize("symbol", ["ZQXA", "ZQX-B", "ZQX.TO", "^ZQX", "ZQ=F", "7999.T"])
def test_every_kind_of_symbol_is_asked_for_as_written(symbol):
    text = changed(lambda r: r["meta"].update(symbol=symbol))
    assert isinstance(ask(text, symbol), Bars)
    assert f"/{symbol}?" in module.chart_url(symbol)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (fixture("not-found.json"), Reason.UNKNOWN_SYMBOL),
        ('{"chart": {"result": null, "error": {"code": "Internal"}}}', Reason.REFUSED),
        ("", Reason.MALFORMED),
        ("<html></html>", Reason.MALFORMED),
        ("[]", Reason.MALFORMED),
        ("{}", Reason.MALFORMED),
        ('{"chart": {"result": []}}', Reason.MALFORMED),
        ('{"chart": {"result": [null]}}', Reason.MALFORMED),
        (changed(lambda r: r.pop("meta")), Reason.MALFORMED),
        (changed(lambda r: r["meta"].update(symbol="ZQXC")), Reason.MALFORMED),
        (changed(lambda r: r["meta"].update(dataGranularity="1wk")), Reason.MALFORMED),
        (changed(lambda r: r["meta"].update(exchangeTimezoneName="No/Where")), Reason.MALFORMED),
        (changed(lambda r: r["meta"].pop("exchangeTimezoneName")), Reason.MALFORMED),
        (changed(lambda r: r.pop("timestamp")), Reason.EMPTY),
        (changed(lambda r: r.update(timestamp=None)), Reason.MALFORMED),
        (changed(lambda r: r["timestamp"].pop()), Reason.MALFORMED),
        (changed(lambda r: r["timestamp"].__setitem__(0, "x")), Reason.MALFORMED),
        (changed(lambda r: r["timestamp"].__setitem__(0, 10**18)), Reason.MALFORMED),
        (changed(lambda r: r["timestamp"].__setitem__(0, r["timestamp"][1])), Reason.MALFORMED),
        (changed(lambda r: r.pop("indicators")), Reason.MALFORMED),
        (changed(lambda r: r["indicators"].update(quote=[])), Reason.MALFORMED),
        (changed(lambda r: r["indicators"].update(quote=[{}])), Reason.MALFORMED),
        (with_closes([None] * 5), Reason.EMPTY),
        (with_closes([45.0, "45", 45.0, 45.0, 45.0]), Reason.MALFORMED),
        (with_closes([45.0, True, 45.0, 45.0, 45.0]), Reason.MALFORMED),
        (with_closes([45.0, float("nan"), 45.0, 45.0, 45.0]), Reason.MALFORMED),
        (with_closes([45.0, 1e300, 45.0, 45.0, 45.0]), Reason.MALFORMED),
        (with_closes([45.0, 0, 45.0, 45.0, 45.0]), Reason.BAD_CLOSE),
        (with_closes([45.0, -1.5, 45.0, 45.0, 45.0]), Reason.BAD_CLOSE),
    ],
)
def test_an_answer_without_usable_bars_is_no_data(text, reason):
    data = ask(text)
    assert isinstance(data, NoData)
    assert data.reason == reason


def test_a_close_that_becomes_zero_is_a_bad_close():
    # Above zero as sent, and too small for the number it is turned into.
    text = with_closes([45.0, "tiny", 45.0, 45.0, 45.0]).replace('"tiny"', "1e-400")
    data = ask(text)
    assert isinstance(data, NoData)
    assert data.reason == Reason.BAD_CLOSE


def other_symbol(text: str) -> str:
    return changed(lambda r: r["meta"].update(symbol=text))


def other_zone(text: str) -> str:
    return changed(lambda r: r["meta"].update(exchangeTimezoneName=text))


def error_code(text: str) -> str:
    return json.dumps({"chart": {"result": None, "error": {"code": text}}})


SAYS = {
    other_symbol: "the answer is about ",
    other_zone: "no such exchange time zone: ",
    error_code: "the provider answered with an error: ",
}


@pytest.mark.parametrize("answer", list(SAYS), ids=lambda answer: answer.__name__)
def test_long_provider_text_is_cut_in_a_detail(answer):
    assert ask(answer("Z" * 300_000)).detail == SAYS[answer] + "Z" * 80 + " [cut]"
    assert ask(answer("Z" * 80)).detail == SAYS[answer] + "Z" * 80


def test_provider_text_that_is_not_printable_is_escaped():
    data = ask(error_code("Bad\nWARN\r\u2028\x1b"))
    assert data.detail == SAYS[error_code] + "Bad\\nWARN\\r\\u2028\\x1b"


class _Response(io.BytesIO):
    status = 200


def test_the_default_fetch_sends_one_bounded_get(monkeypatch):
    seen = []

    def urlopen(request, timeout):
        seen.append((request.get_method(), request.full_url, timeout))
        return _Response(b"abc")

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    assert module.fetch_text("https://example.invalid/x") == "abc"
    assert seen == [("GET", "https://example.invalid/x", module.TIMEOUT_SECONDS)]
    monkeypatch.setattr(module, "MAX_BYTES", 2)
    with pytest.raises(BarsError) as caught:
        module.fetch_text("https://example.invalid/x")
    assert caught.value.reason == Reason.MALFORMED


# --- sessions -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (datetime(2026, 6, 12, 19, 59, 59, tzinfo=UTC), date(2026, 6, 11)),
        (datetime(2026, 6, 12, 20, 0, tzinfo=UTC), date(2026, 6, 12)),  # 16:00 in summer
        (datetime(2026, 1, 14, 20, 59, tzinfo=UTC), date(2026, 1, 13)),
        (datetime(2026, 1, 14, 21, 0, tzinfo=UTC), date(2026, 1, 14)),  # 16:00 in winter
        (datetime(2026, 6, 13, 2, 0, tzinfo=UTC), date(2026, 6, 12)),  # still Friday there
        (datetime(2026, 6, 14, 23, 0, tzinfo=UTC), date(2026, 6, 12)),  # a Sunday
        (datetime(2026, 7, 5, 12, 0, tzinfo=UTC), date(2026, 7, 2)),  # the 3rd is a holiday
        (datetime(2027, 1, 1, 23, 0, tzinfo=UTC), date(2026, 12, 31)),
        (datetime(2026, 1, 1, 23, 0, tzinfo=UTC), "unknown"),  # reaches into 2025
        (datetime(2025, 6, 12, 23, 0, tzinfo=UTC), "unknown"),
        (datetime(2028, 1, 5, 23, 0, tzinfo=UTC), "unknown"),
        (datetime(2024, 6, 12, 23, 0, tzinfo=UTC), "unknown"),
    ],
)
def test_the_last_completed_session(at, expected):
    assert last_completed_session(at) == expected


def test_a_time_without_a_zone_is_refused():
    with pytest.raises(ValueError, match="time zone"):
        last_completed_session(datetime(2026, 6, 12, 21, 0))


def test_holidays_are_weekdays_of_their_own_year():
    for year, days in module.MARKET_HOLIDAYS.items():
        assert all(day.year == year and day.weekday() < 5 for day in days)


# --- the cut and the functions --------------------------------------------------------------


def series(*closes: str, requested_at: datetime = NOW) -> Bars:
    """Daily bars, the last one on the last session."""
    days = [LAST - timedelta(days=back) for back in range(len(closes))][::-1]
    bars = tuple(Bar(day, D(text)) for day, text in zip(days, closes, strict=True))
    return Bars("ZQXA", "test", requested_at, bars, (), ())


def on(*days: date, sent_empty: tuple[date, ...] = ()) -> Bars:
    """Bars at 45 on these dates, asked for on the evening of the last one."""
    bars = tuple(Bar(day, D("45")) for day in days)
    asked = datetime(days[-1].year, days[-1].month, days[-1].day, 22, 0, tzinfo=UTC)
    return Bars("ZQXA", "test", asked, bars, (), sent_empty)


def test_unfinished_bars_are_cut():
    data = series("40", "41", "42")
    assert finished_bars(data, LAST) == data.bars
    assert finished_bars(data, date(2026, 6, 11)) == data.bars[:2]
    assert finished_bars(data, "unknown") == ()
    early = series("40", "41", "42", requested_at=NOW - timedelta(hours=2))
    assert finished_bars(early, LAST) == early.bars[:2]
    uncovered = series("40", "41", requested_at=datetime(2028, 6, 1, 21, 0, tzinfo=UTC))
    assert finished_bars(uncovered, LAST) == ()


def test_a_trading_day_without_a_row_is_an_empty_date():
    # 3 July 2026 is a listed holiday, the 4th and the 5th are a weekend.
    first, last = date(2026, 7, 1), date(2026, 7, 7)
    whole = on(first, date(2026, 7, 2), date(2026, 7, 6), last)
    assert empty_dates(whole, last) == ()
    holed = on(first, last)
    assert empty_dates(holed, last) == (date(2026, 7, 2), date(2026, 7, 6))


def test_an_empty_date_is_one_of_a_finished_session():
    monday, last = date(2026, 6, 8), date(2026, 6, 11)
    data = on(monday, date(2026, 6, 9), sent_empty=(date(2026, 6, 10), last, LAST))
    asked = replace(data, requested_at=NOW)
    assert empty_dates(asked, LAST) == (date(2026, 6, 10), last, LAST)
    assert empty_dates(asked, last) == (date(2026, 6, 10), last)
    assert empty_dates(replace(asked, requested_at=NOW - timedelta(hours=2)), LAST) == (
        date(2026, 6, 10),
        last,
    )
    assert empty_dates(asked, "unknown") == ()
    assert empty_dates(NoData("ZQXA", "test", NOW, Reason.TIMEOUT, "slow"), LAST) == ()


def test_in_a_year_without_holidays_only_an_empty_close_is_seen():
    # 31 December 2025 has no row either, and is not seen.
    last = date(2026, 1, 5)
    data = on(date(2025, 12, 29), last, sent_empty=(date(2025, 12, 30),))
    assert empty_dates(data, last) == (date(2025, 12, 30), date(2026, 1, 2))


@pytest.mark.parametrize(("name", "value"), [("low", "41"), ("high", "46"), ("average", "43")])
def test_a_function_has_no_value_with_an_empty_date_in_its_window(name, value):
    data = series("40", "90", "42", "41", "46")
    holed = replace(data, bars=(data.bars[0], *data.bars[2:]), sent_empty=(date(2026, 6, 9),))
    assert function_value(Function(name, 3), holed, LAST) == D(value)  # just before the window
    assert function_gap(Function(name, 3), holed, LAST) == ()
    assert function_value(Function(name, 4), holed, LAST) == "no-value"
    assert function_gap(Function(name, 4), holed, LAST) == (date(2026, 6, 9),)


@pytest.mark.parametrize(("name", "value"), [("low", "41"), ("high", "46"), ("average", "43")])
def test_a_function_uses_the_newest_closes_only(name, value):
    data = series("10", "90", "42", "41", "46")
    assert function_value(Function(name, 3), data, LAST) == D(value)


def test_a_function_leaves_the_unfinished_bar_out():
    data = series("42", "41", "1")
    assert function_value(Function("low", 2), data, date(2026, 6, 11)) == D("41")


def test_a_function_has_no_value_without_enough_or_current_bars():
    data = series("42", "41", "46")
    assert function_value(Function("low", 3), data, LAST) == D("41")
    assert function_value(Function("low", 4), data, LAST) == "no-value"
    assert function_value(Function("low", 1), data, "unknown") == "no-value"
    assert function_value(Function("low", 1), data, date(2026, 6, 15)) == "no-value"
    gone = NoData("ZQXA", "test", NOW, Reason.TIMEOUT, "slow")
    assert function_value(Function("low", 1), gone, LAST) == "no-value"


@pytest.mark.parametrize("function", [Function("median", 3), Function("low", 0)])
def test_a_function_outside_the_closed_list_is_refused(function):
    with pytest.raises(ValueError):
        function_value(function, series("42", "41", "46"), LAST)


# --- the source check -----------------------------------------------------------------------


def test_the_source_check_prints_and_goes_on_after_a_failure(capsys):
    spec = importlib.util.spec_from_file_location(
        "check_bars_source", ROOT / "scripts" / "check_bars_source.py"
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def fetch(url: str) -> str:
        if "/ZQXA?" in url:
            return fixture("plain.json")
        if "/BRK.B?" in url:
            return fixture("not-found.json")
        raise urllib.error.URLError("no route")

    assert script.main(["ZQXA"], fetch=fetch) == 1
    printed = capsys.readouterr().out
    assert "bars: 5, 2026-06-08 to 2026-06-12" in printed
    assert "events in the answer: no such key" in printed
    assert "no data: unknown-symbol" in printed
    assert "Dividends" in printed

    def split_fetch(url: str) -> str:
        text = fixture("split.json").replace("ZQXB", script.SPLIT_SYMBOL)
        return text

    script.SPLIT_DAY = date(2026, 6, 10)
    script._show_split(split_fetch)
    assert "closes adjusted for the split: yes" in capsys.readouterr().out
