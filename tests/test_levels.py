"""``hub levels``. Every pack, symbol, price and split here is made up; nothing asks the network."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from hub import bars as bars_module
from hub import ic, levels, observations, store, wake
from hub.bars import Bar, Bars, NoData, Reason, Split
from hub.cli import main

NOW = datetime(2026, 6, 12, 21, 0, tzinfo=UTC)  # a Friday, after the New York close
LAST = date(2026, 6, 12)
SESSIONS = [date(2026, 6, d) for d in (1, 2, 3, 4, 5, 8, 9, 10, 11, 12)]
MADE = NOW - timedelta(hours=1)
SPLIT = Split(date(2026, 6, 10), Decimal(2), Decimal(1))


def z(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def d(day):
    return date(2026, 6, day)


def item(symbol="AAA", watchlist="Hidden list", target=None, zones=None, **extra):
    return {
        "symbol": symbol,
        "watchlist": watchlist,
        "target_price": target,
        "entry_zones": zones,
        "thesis": "Hidden thesis",
        **extra,
    }


def zone(low, high, tier="Hidden tier"):
    return {"tier": tier, "low": low, "high": high, "status": "above"}


def alert(threshold="100.00", condition="below", symbol="AAA", ident=7, **extra):
    row = {
        "name": "Hidden alert name",
        "symbol": symbol,
        "condition_type": condition,
        "threshold_value": threshold,
        "comparison_period": None,
        "notes": "Hidden notes",
        **extra,
    }
    return row if ident is None else {"id": ident, **row}


def fired(symbol, ident=7):
    return {"alert_id": ident, "alert_name": "Hidden alert name", "symbol": symbol}


def pack(*items, alerts=(), at=MADE, **extra):
    return {
        "schema_version": "1.7",
        "advisor_actions_version": "1.6",
        "generated_at": z(at),
        "positions": [],
        "active_alerts": list(alerts),
        "recent_triggers": [],
        "watchlist_targets": list(items),
        "watchlist_theses": [],
        "triggers": [],
        **extra,
    }


def closes(*prices, splits=(), at=NOW, symbol="AAA"):
    """Closes of the newest sessions, oldest first; None is a session without a close."""
    days = SESSIONS[-len(prices) :]
    rows = tuple(Bar(x, Decimal(p)) for x, p in zip(days, prices, strict=True) if p is not None)
    return Bars(symbol, "made-up", at, rows, splits, ())


def nothing_recorded(keys):
    return {}


def report(the_pack, answer=None, symbol="AAA", history=nothing_recorded, now=NOW, meta=None):
    if meta is None:
        meta = {"generated_at": the_pack["generated_at"], "fetched_at": the_pack["generated_at"]}
    return levels.build_report(symbol, the_pack, meta, answer, history, now)


def facts(level_item, *prices, **kwargs):
    """The facts of the one level of one watchlist item."""
    (level,) = report(pack(level_item), closes(*prices, **kwargs)).levels
    return level.facts


def text(*args, titles=False, **kwargs):
    return levels.render(report(*args, **kwargs), titles=titles)


# --- which levels are read ------------------------------------------------------------------


def test_every_kind_of_level_is_listed_once_with_its_stored_value():
    zones = [zone("90.00", "95"), zone("80", None), zone(None, 70.5), zone(0, 60)]
    the_pack = pack(
        item(target="120.50", zones=zones),
        item(watchlist="Other list", target=130),
        item("BBB", target="999"),
        alerts=[alert("85.00")],
        recent_triggers=[fired("AAA")],
    )
    out = text(the_pack, closes("100", "101"))
    for line in (
        "  target: 120.50 (side not stored)",
        "  zone 1: 90.00 to 95 (side not stored)",
        "  zone 2: from 80 (side not stored)",
        "  zone 3: up to 70.5 (side not stored)",
        "  zone 4: 0 to 60 (side not stored)",
        "  target: 130 (side not stored)",
        "alert 1: below 85.00",
    ):
        assert out.splitlines().count(line) == 1, line
    assert "watchlist item 1\n" in out and "watchlist item 2\n" in out
    assert "999" not in out and "BBB" not in out
    assert all(level.facts is not None for level in report(the_pack, closes("100")).levels)


def test_an_item_without_a_target_or_a_zone_has_no_level_and_is_still_listed():
    empty = item(target=None, zones=[])
    assert report(pack(empty, item(target="5")), closes("5")).items[0].levels == ()
    assert "watchlist item 1: no target and no entry zone" in text(
        pack(empty, item(target="5")), closes("5")
    )


def test_the_symbol_is_compared_in_upper_case_and_in_full():
    found = report(pack(item("aaa", target="5"), item("AAAB", target="6")), closes("5"), "aAa")
    assert [level.stored for level in found.levels] == ["5"]
    assert found.symbol == "AAA"


@pytest.mark.parametrize("condition", ["above", "below", "crosses_above", "crosses_below"])
def test_the_four_price_conditions_are_compared(condition):
    the_pack = pack(alerts=[alert(condition=condition)], recent_triggers=[fired("AAA")])
    assert levels.needs_closes("AAA", the_pack)
    assert f"alert 1: {condition} 100.00\n    the level is" in text(the_pack, closes("90"))


@pytest.mark.parametrize("condition", ["percent_up", "percent_down", "percent_from_high", "odd"])
def test_other_conditions_are_no_price_level(condition):
    the_pack = pack(alerts=[alert("5", condition)], recent_triggers=[fired("AAA")])
    assert not levels.needs_closes("AAA", the_pack)
    assert f"alert 1: {condition} 5: not a price level" in text(the_pack)


def test_an_entry_zone_alert_follows_a_zone_and_has_no_level():
    the_pack = pack(alerts=[alert("0", "entry_zone")], recent_triggers=[fired("AAA")])
    assert not levels.needs_closes("AAA", the_pack)
    assert "alert 1: entry_zone: follows an entry zone; the pack does not say which one\n" in text(
        the_pack
    )


# --- a stock or a ratio ---------------------------------------------------------------------


def test_a_trigger_row_with_a_null_symbol_makes_the_alert_a_ratio():
    the_pack = pack(item(target="5"), alerts=[alert()], recent_triggers=[fired(None)])
    (level,) = report(the_pack, closes("5")).alerts
    assert (level.not_compared, level.facts) == (levels.IS_RATIO, None)


def test_a_trigger_row_with_the_symbol_proves_the_stock_without_a_warning():
    (level,) = report(pack(alerts=[alert()], recent_triggers=[fired("AAA")]), closes("5")).alerts
    assert level.not_compared is None and level.remark is None and level.facts is not None


def test_a_trigger_row_with_another_symbol_stops_the_comparison():
    the_pack = pack(item(target="5"), alerts=[alert()], recent_triggers=[fired("BBB")])
    (level,) = report(the_pack, closes("5")).alerts
    assert level.not_compared == levels.OTHER_SYMBOL


@pytest.mark.parametrize("names", [("AAA", "BBB"), ("BBB", "AAA"), (5, "aaa")])
def test_one_trigger_row_with_the_symbol_is_enough_beside_another(names):
    the_pack = pack(alerts=[alert()], recent_triggers=[fired(name) for name in names])
    (level,) = report(the_pack, closes("5")).alerts
    assert (level.not_compared, level.remark) == (None, None) and level.facts is not None


@pytest.mark.parametrize("names", [("AAA", None), (None, "AAA"), (None, "BBB"), ("BBB", None)])
def test_one_trigger_row_with_a_null_symbol_makes_it_a_ratio_beside_any_other(names):
    the_pack = pack(alerts=[alert()], recent_triggers=[fired(name) for name in names])
    assert report(the_pack).alerts[0].not_compared == levels.IS_RATIO


def test_a_trigger_row_of_another_alert_says_nothing():
    the_pack = pack(alerts=[alert()], recent_triggers=[fired("AAA", ident=8)])
    assert report(the_pack).alerts[0].not_compared == levels.STOCK_OR_RATIO


def test_an_alert_without_an_id_matches_no_trigger_row():
    the_pack = pack(alerts=[alert(ident=None)], recent_triggers=[fired("AAA", ident=None)])
    assert report(the_pack).alerts[0].not_compared == levels.STOCK_OR_RATIO


@pytest.mark.parametrize("section", ["watchlist_targets", "watchlist_theses", "positions"])
def test_a_symbol_the_pack_knows_is_compared_with_the_warning(section):
    the_pack = pack(alerts=[alert()], **{section: [{"symbol": "AAA"}]})
    (level,) = report(the_pack, closes("5")).alerts
    assert level.facts is not None
    assert (
        "    the pack does not prove that this alert is on the stock and not on a ratio of the"
        " same name\n" in text(the_pack, closes("5"))
    )


def test_a_name_the_pack_does_not_know_is_not_compared():
    the_pack = pack(alerts=[alert()], positions=[{"symbol": "BBB"}])
    assert not levels.needs_closes("AAA", the_pack)
    assert (
        "alert 1: below 100.00: not compared: the pack does not say whether this is a stock or a"
        " ratio\n" in text(the_pack)
    )


# --- numbers --------------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["12.50", 12.5, 12, "1.25E+1"])
def test_a_price_is_a_json_string_or_a_json_number(raw):
    (level,) = report(pack(item(target=raw)), closes("5")).levels
    assert level.not_compared is None and level.low == level.high == Decimal(str(raw))


@pytest.mark.parametrize(
    "raw", [True, "NaN", "Infinity", float("inf"), "-5", 0, "0.00", "abc", "", [5], "1" * 41]
)
def test_a_price_that_is_no_number_above_zero_cannot_be_read(raw):
    the_pack = pack(item(target=raw), alerts=[alert(raw)], recent_triggers=[fired("AAA")])
    target, threshold = report(the_pack).levels
    assert target.not_compared == "cannot be read: not a price above zero"
    assert threshold.not_compared == "cannot be read: not a price above zero"
    assert not levels.needs_closes("AAA", the_pack)


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        (zone(None, None), "no bound"),
        (zone("9", "9.0"), "the low is not below the high"),
        (zone("9", "8"), "the low is not below the high"),
        (zone(True, "8"), "the low is not a price"),
        (zone("-1", "8"), "the low is not a price"),
        (zone(None, "0"), "the high is not a price above zero"),
        ("Hidden text", "not an object"),
    ],
)
def test_one_bad_zone_does_not_hide_the_others(bad, why):
    the_pack = pack(item(zones=[zone("1", "2"), bad, zone("3", "4")]))
    first, second, third = report(the_pack, closes("5")).levels
    assert second.not_compared == f"cannot be read: {why}" and second.facts is None
    assert first.facts is not None and third.facts is not None
    assert "Hidden" not in text(the_pack, closes("5"))


def test_zones_that_are_no_list_cannot_be_read():
    (level,) = report(pack(item(zones={"low": 1}))).levels
    assert level.not_compared == "cannot be read: the zones are not a list"


FREE_TEXT = ["my words", "my 12.50", "12 50", "e", ".", "", "12\n", "\u0661\u0662", "1" * 41]


@pytest.mark.parametrize("words", FREE_TEXT)
@pytest.mark.parametrize("titles", [False, True])
def test_free_text_in_the_place_of_a_price_is_not_shown(words, titles):
    the_pack = pack(
        item(target=words, zones=[zone(words, "5"), zone("5", words)]),
        alerts=[alert(words), alert(words, "percent_up")],
    )
    lines = text(the_pack, titles=titles).splitlines()
    tier = ' "Hidden tier"' if titles else ""
    assert lines[3:] == [
        "  target: text, not shown: cannot be read: not a price above zero",
        f"  zone 1{tier}: low text, not shown, high 5: cannot be read: the low is not a price",
        f"  zone 2{tier}: low 5, high text, not shown:"
        " cannot be read: the high is not a price above zero",
        "alert 1: below text, not shown: cannot be read: not a price above zero",
        "alert 2: percent_up text, not shown: not a price level",
    ]


@pytest.mark.parametrize("raw", ["12,50", "+-1", "1.2.3", "1E", "1" * 39 + ","])
def test_a_string_that_looks_like_a_number_is_shown(raw):
    assert f'  target: "{raw}": cannot be read' in text(pack(item(target=raw)))


@pytest.mark.parametrize(
    "words", ["my words", "Above", "two\nlines", "caf\u00e9", "", "a" * 41, None, 5, ["my words"]]
)
@pytest.mark.parametrize("titles", [False, True])
def test_a_condition_that_is_no_plain_name_is_not_shown(words, titles):
    out = text(pack(alerts=[alert("5", words)]), titles=titles)
    assert out.splitlines()[2:] == [
        "alert 1: a condition that cannot be shown 5: not a price level"
    ]
    assert "alert 1: odd_2 5: not a price level" in text(pack(alerts=[alert("5", "odd_2")]))
    longest = "a" * 40
    assert f"alert 1: {longest} 5: not" in text(pack(alerts=[alert("5", longest)]))


def test_a_large_exponent_is_worked_with_and_not_a_crash():
    (level,) = report(pack(item(target="1e999")), closes("5")).levels
    assert level.facts.distance.word == "above"


def test_a_long_number_keeps_all_its_digits():
    out = text(pack(item(target="1" * 38)), closes("1"))
    assert f"    the level is {'1' * 37}0 (" in out


def test_rows_without_a_symbol_are_counted_in_one_line():
    the_pack = pack(
        item(None, target="1"),
        "x",
        item(" ", target="1"),
        item(target="5"),
        alerts=[alert(symbol=5)],
    )
    out = text(the_pack, closes("5"))
    assert "rows without a readable symbol, which cannot be tied to AAA: 4\n" in out


# --- which symbols are covered --------------------------------------------------------------


@pytest.mark.parametrize("symbol", ["AAA", "AAA-B", "AAA.TO", "AAA-B.TO", "AAA-UN.TO", "7A.T"])
def test_covered_symbols(symbol):
    assert levels.needs_closes(symbol, pack(item(symbol, target="5")))


@pytest.mark.parametrize(
    "symbol",
    ["AAA-USD", "AAA-EUR", "AAA=F", "^AAA", "?", "AAA.TOOOO", "AAA.TO-B", "AAA B", "AAA\n", "ÄAA"],
)
def test_symbols_that_are_not_covered_are_listed_and_not_compared(symbol):
    the_pack = pack(item(symbol, target="5", zones=[zone("1", "2")]), alerts=[alert(symbol=symbol)])
    assert not levels.needs_closes(symbol, the_pack)
    found = report(the_pack, symbol=symbol)
    reason = "not compared: this kind of symbol is not covered"
    assert [level.not_compared for level in found.levels] == [reason] * 3
    assert found.exit_code == 0


# --- distance -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "close", "word", "difference", "percent"),
    [
        ("105", "100", "above", "5", "5.0"),
        ("95", "100", "below", "-5", "-5.0"),
        ("100.00", "100", "at", "0", "0"),
        ("100.01", "100", "above", "0.01", "0.0"),
        ("100.25", "100", "above", "0.25", "0.3"),
        ("99.75", "100", "below", "-0.25", "-0.3"),
    ],
)
def test_distance_of_a_price(level, close, word, difference, percent):
    found = facts(item(target=level), close).distance
    assert (found.word, found.difference, str(found.percent)) == (
        word,
        Decimal(difference),
        percent,
    )


@pytest.mark.parametrize(
    ("close", "word", "bound", "difference"),
    [
        ("100", "inside", None, "0"),
        ("90", "inside", None, "0"),
        ("110", "inside", None, "0"),
        ("80", "above", "90", "10"),
        ("120", "below", "110", "-10"),
    ],
)
def test_distance_of_a_zone(close, word, bound, difference):
    found = facts(item(zones=[zone("90", "110")]), close).distance
    assert (found.word, found.difference) == (word, Decimal(difference))
    assert found.bound == (None if bound is None else Decimal(bound))


def test_distance_of_a_zone_with_one_bound():
    assert facts(item(zones=[zone(None, "90")]), "100").distance.bound == 90
    assert facts(item(zones=[zone("110", None)]), "100").distance.bound == 110
    assert facts(item(zones=[zone(None, "110")]), "100").distance.word == "inside"
    assert facts(item(zones=[zone("90", None)]), "100").distance.word == "inside"


def test_the_words_for_a_distance():
    the_pack = pack(item(target="95.5", zones=[zone("110", "120"), zone("99", "101")]))
    out = text(the_pack, closes("100"))
    assert "    the level is 4.5 (4.5%) below the latest close\n" in out
    assert "    the nearest bound 110 is 10 (10.0%) above the latest close\n" in out
    assert "    the latest close is inside the zone\n" in out
    assert "the level is at the latest close" in text(pack(item(target="100")), closes("100"))
    assert "latest close: 100 on 2026-06-12\n" in out
    assert out.count("closes only: IC's alerts also look at the day's high and low") == 1


# --- when a close last reached it -----------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "prices", "day"),
    [
        ("100", ("110", "105", "95", "90"), 11),  # from above
        ("100", ("90", "95", "105", "110"), 11),  # from below
        ("100", ("90", "100.00", "90", "80"), 10),  # an equal close
        ("100", ("100", "105"), 11),  # the close left it: only the first day counts
        ("100", ("100", "90", "80", "70"), 9),  # only the first close of the year
        ("100", ("90", "110", "90", "110", "120"), 11),  # the newest of several
        ("100", ("110", "105", "102"), None),
        ("100", ("90",), None),
    ],
)
def test_a_price_is_reached_by_an_equal_close_or_between_two(level, prices, day):
    found = facts(item(target=level), *prices).reached
    assert found.day == (None if day is None else d(day))
    assert found.after is None and found.missing == ()


@pytest.mark.parametrize(
    ("low", "high", "prices", "day"),
    [
        ("90", "100", ("80", "95", "80", "70"), 10),
        ("90", "100", ("80", "90", "80", "70"), 10),
        ("90", "100", ("110", "100", "110", "120"), 10),
        ("90", "100", ("80", "110", "120"), 11),  # a jump over it, upward
        ("90", "100", ("110", "80", "70"), 11),  # and downward
        ("90", "100", ("80", "100", "110"), 11),  # a jump that ends on a bound
        ("90", "100", ("70", "80", "85"), None),
        ("90", "100", ("110", "120", "105"), None),
        (None, "100", ("90", "100", "110", "120"), 10),
        (None, "100", ("110", "120", "105"), None),
        ("100", None, ("110", "100", "90", "80"), 10),
        ("100", None, ("80", "90"), None),
    ],
)
def test_when_a_zone_is_reached(low, high, prices, day):
    found = facts(item(zones=[zone(low, high)]), *prices).reached
    assert found.day == (None if day is None else d(day))


def test_the_words_when_no_close_reached_it():
    out = text(pack(item(target="100")), closes("110", "105", "102"))
    assert "    no close from 2026-06-10 to 2026-06-12 reached it\n" in out


# --- sessions without a close ---------------------------------------------------------------


def test_a_missing_session_before_the_day_that_reached_it_is_not_named():
    found = facts(item(target="100"), "90", None, "95", "100", "110").reached
    assert found == levels.Reached(d(11), None, (), ())


def test_a_missing_session_between_two_closes_that_pass_the_level_gives_both_dates():
    the_pack = pack(item(target="100"))
    answer = closes("90", None, "110", "120")
    assert facts(item(target="100"), "90", None, "110", "120").reached == levels.Reached(
        d(11), d(9), (d(10),), ()
    )
    line = "last reached by the closes: between 2026-06-09 and 2026-06-11; no close for 2026-06-10"
    assert f"    {line}\n" in text(the_pack, answer)


def test_a_close_that_touches_the_level_after_a_missing_session_is_named_alone():
    assert facts(item(target="100"), "90", None, "100").reached.after is None


@pytest.mark.parametrize("prices", [("100", "90", None, "80"), ("70", "90", None, "80")])
def test_a_missing_session_since_then_or_with_no_such_day_is_named(prices):
    assert facts(item(target="100"), *prices).reached.missing == (d(11),)
    out = text(pack(item(target="100")), closes(*prices))
    assert "    no close for 2026-06-11; it may have been reached then\n" in out


def test_a_foreign_listing_says_the_exchange_may_have_been_closed():
    the_pack = pack(item("AAA.TO", target="100"))
    out = text(the_pack, closes("90", None, "110", None), symbol="AAA.TO")
    closed = "; the exchange may have been closed"
    lines = [line.strip() for line in out.splitlines() if "no close for" in line]
    assert lines == [
        f"no close for 2026-06-12{closed}",
        "last reached by the closes: between 2026-06-09 and 2026-06-11;"
        f" no close for 2026-06-10{closed}",
        f"no close for 2026-06-12{closed}; it may have been reached then",
    ]
    assert closed not in text(pack(item(target="100")), closes("90", None, "110", None))


def test_a_last_session_without_a_close_leaves_the_facts_and_names_the_date():
    found = report(pack(item(target="100")), closes("90", "95", None))
    assert found.latest == Bar(d(11), Decimal(95)) and found.exit_code == 0
    assert "latest close: 95 on 2026-06-11\nno close for 2026-06-12\n" in levels.render(found)
    whole = text(pack(item(target="100")), closes("90", "95"))
    assert "no close for" not in whole


def test_an_unfinished_day_is_not_used():
    early = datetime(2026, 6, 12, 15, 0, tzinfo=UTC)
    answer = closes("80", "90", "100", at=early)
    found = report(pack(item(target="100")), answer, now=early)
    assert found.latest.date == d(11) and found.levels[0].facts.reached.day is None


@pytest.mark.parametrize(
    ("answer", "now", "why"),
    [
        (
            closes("100", at=datetime(2026, 6, 12, 15, 0, tzinfo=UTC)),
            datetime(2026, 6, 12, 15, 0, tzinfo=UTC),
            "the answer holds no close of a finished session",
        ),
        (
            closes("100"),
            datetime(2031, 6, 12, 21, 0, tzinfo=UTC),
            "the last completed session is not known",
        ),
        (NoData("AAA", "x", NOW, Reason.TIMEOUT, "no answer\nin time"), NOW, r"no answer\nin time"),
    ],
)
def test_without_a_finished_close_the_levels_are_listed_without_facts(answer, now, why):
    found = report(pack(item(target="100")), answer, now=now)
    out = levels.render(found)
    assert "no facts: " in out and why in out
    assert "  target: 100 (side not stored)\n" in out
    assert found.levels[0].facts is None and found.exit_code == 1


# --- splits ---------------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "hub.db"
    conn = store.connect(path)
    store.migrate(conn)
    conn.close()
    return path


def record(db, *packs):
    conn = store.connect(db)
    for one in packs:
        observations.record_generation(conn, one)
    conn.close()


def on(day, hour=12, minute=0):
    return datetime(2026, 6, day, hour, minute, tzinfo=UTC)


ROW = item(target="100.00", zones=[zone("90", "95")])


def states(the_pack, db, *splits):
    found = report(the_pack, closes("110", splits=splits), history=levels.store_history(db))
    return [[mark.state for mark in level.facts.splits] for level in found.levels]


def test_no_split_and_unreadable_splits_have_their_own_lines():
    the_pack = pack(item(target="100"))
    assert "    no split in the year of closes\n" in text(the_pack, closes("110"))
    out = text(the_pack, closes("110", splits="unknown"))
    assert "    the split events could not be read\n" in out and "no split" not in out


def test_a_level_recorded_before_the_split_and_ever_since_is_stale(db):
    the_pack = pack(ROW, alerts=[alert()], recent_triggers=[fired("AAA")])
    record(db, *({**the_pack, "generated_at": z(on(day))} for day in (8, 11)))
    assert states(the_pack, db, SPLIT) == [["stale"]] * 3
    out = text(the_pack, closes("110", splits=(SPLIT,)), history=levels.store_history(db))
    assert (
        "    stale: split on 2026-06-10, 2-for-1; recorded packs show that this level stood"
        " before it\n" in out
    )
    adjusted = ", against closes adjusted for the split\n"
    assert out.count(adjusted) == 6
    assert "the facts hold only" not in out


def test_without_a_store_nothing_is_proven(tmp_path):
    the_pack = pack(ROW)
    missing = tmp_path / "none.db"
    assert states(the_pack, missing, SPLIT) == [["not-stored"]] * 2
    assert not missing.exists()
    out = text(the_pack, closes("110", splits=(SPLIT,)))
    assert (
        "    a split on 2026-06-10, 2-for-1; it is not stored whether the level was set before or"
        " after it\n    the facts hold only if the level was set after the split\n" in out
    )
    assert "adjusted" not in out and "stale" not in out


def test_an_older_store_or_a_broken_one_proves_nothing(tmp_path):
    old, broken = tmp_path / "old.db", tmp_path / "broken.db"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE other (x)")
    conn.commit()
    conn.close()
    broken.write_bytes(b"not a database, only some bytes that are long enough" * 40)
    for path in (old, broken):
        assert states(pack(ROW), path, SPLIT) == [["not-stored"]] * 2


CHANGES = {
    "another target": (item(target="101", zones=[zone("90", "95")]), ["not-stored", "stale"]),
    "one other bound": (item(target="100", zones=[zone("90", "96")]), ["stale", "not-stored"]),
    "another tier": (item(target="100", zones=[zone("90", "95", "T")]), ["stale", "not-stored"]),
    "the item is gone": (item("BBB", target="100"), ["not-stored", "not-stored"]),
    "written otherwise": (item(target=100, zones=[zone(90.0, "95.00")]), ["stale", "stale"]),
    "another key scheme": (item(target="100", zones=[zone("90", "95")], id=3), ["not-stored"] * 2),
}


@pytest.mark.parametrize("name", CHANGES)
def test_the_walk_back_stops_where_the_level_was_not_the_same(db, name):
    between, expected = CHANGES[name]
    record(db, pack(ROW, at=on(5)), pack(between, at=on(9)), pack(ROW, at=on(11)))
    # Only what was recorded on 06-05 is before this split, so the walk has to pass 06-09.
    early = Split(d(8), Decimal(2), Decimal(1))
    assert states(pack(ROW), db, early) == [[state] for state in expected]


def test_an_ambiguous_recorded_row_stops_the_walk(db):
    record(db, pack(ROW, at=on(5)), pack(ROW, ROW, at=on(9)), pack(ROW, at=on(11)))
    assert states(pack(ROW), db, Split(d(8), Decimal(2), Decimal(1))) == [["not-stored"]] * 2


GOOD_ITEM = {"target_price": "100", "zones": [["Hidden tier", "90", "95"]]}
ODD_ITEMS = {
    "zones a string": {**GOOD_ITEM, "zones": "words"},
    "zones a number": {**GOOD_ITEM, "zones": 5},
    "zones true": {**GOOD_ITEM, "zones": True},
    "zones an object": {**GOOD_ITEM, "zones": {"low": "90"}},
    "an odd zone": {**GOOD_ITEM, "zones": [*GOOD_ITEM["zones"], "words"]},
    "a short zone": {**GOOD_ITEM, "zones": [*GOOD_ITEM["zones"], ["T", "1"]]},
    "an odd bound": {**GOOD_ITEM, "zones": [*GOOD_ITEM["zones"], ["T", 1, "2"]]},
    "an odd target": {**GOOD_ITEM, "target_price": ["100"]},
    "no object": [GOOD_ITEM],
}


def rewrite(db, kind, definition):
    """Replace what was recorded on 06-08 with another definition."""
    conn = store.connect(db)
    changed = conn.execute(
        "UPDATE pack_observations SET definition = ? WHERE kind = ? AND generated_ts LIKE ?",
        (definition, kind, "2026-06-08%"),
    )
    assert changed.rowcount == 1
    conn.close()


@pytest.mark.parametrize("name", ODD_ITEMS)
def test_an_odd_recorded_item_stops_the_walk_for_its_target_and_zones(db, name):
    record(db, *(pack(ROW, at=on(day)) for day in (5, 8, 11)))
    rewrite(db, "watchlist_item", json.dumps(GOOD_ITEM))
    assert states(pack(ROW), db, SPLIT) == [["stale"]] * 2
    rewrite(db, "watchlist_item", json.dumps(ODD_ITEMS[name]))
    assert states(pack(ROW), db, SPLIT) == [["not-stored"]] * 2


@pytest.mark.parametrize("content", ["not json", "[" * 200_000, "5", "null"])
def test_a_recorded_definition_that_cannot_be_read_stops_the_walk(db, content):
    record(db, *(pack(ROW, at=on(day)) for day in (5, 8, 11)))
    rewrite(db, "watchlist_item", content)
    assert states(pack(ROW), db, SPLIT) == [["not-stored"]] * 2


@pytest.mark.parametrize(
    "odd", [{"threshold_value": ["100"]}, {"symbol": {"a": 1}}, {"condition_type": True}, "words"]
)
def test_an_odd_recorded_alert_stops_the_walk(db, odd):
    mine = alert(ident=None)
    good = {"symbol": "AAA", "condition_type": "below", "threshold_value": "100"}
    record(db, *(pack(alerts=[mine], at=on(day)) for day in (5, 8, 11)))
    rewrite(db, "alert", json.dumps(good))
    assert states(pack(ROW, alerts=[mine]), db, SPLIT)[-1] == ["stale"]
    rewrite(db, "alert", json.dumps({**good, **odd} if isinstance(odd, dict) else odd))
    assert states(pack(ROW, alerts=[mine]), db, SPLIT)[-1] == ["not-stored"]


def test_the_newest_recorded_pack_must_hold_the_level(db):
    record(db, pack(ROW, at=on(5)), pack(item(target="7"), at=on(11)))
    assert states(pack(ROW), db, SPLIT) == [["not-stored"]] * 2


@pytest.mark.parametrize(
    "change", [{"symbol": "BBB"}, {"threshold_value": "99"}, {"condition_type": "above"}]
)
def test_an_alert_name_taken_over_by_another_alert_proves_nothing(db, change):
    mine = alert(ident=None)
    record(db, pack(alerts=[{**mine, **change}], at=on(5)), pack(alerts=[mine], at=on(11)))
    assert states(pack(ROW, alerts=[mine]), db, SPLIT)[-1] == ["not-stored"]


def test_of_two_splits_only_the_one_after_the_level_is_proven(db):
    record(db, pack(ROW, at=on(8)), pack(ROW, at=on(11)))
    first = Split(d(3), Decimal(3), Decimal(2))
    assert states(pack(ROW), db, first, SPLIT) == [["not-stored", "stale"]] * 2
    out = text(
        pack(item(target="100")), closes("110", splits=(first, SPLIT)), history=nothing_recorded
    )
    assert "2026-06-03, 3-for-2; it is not stored" in out
    assert out.count("the facts hold only if the level was set after the last split\n") == 1


@pytest.mark.parametrize(("made", "state"), [(on(9, 9, 59), "stale"), (on(9, 10, 0), "not-stored")])
def test_a_recorded_pack_is_dated_at_the_latest_date_anywhere(db, made, state):
    record(db, pack(ROW, at=made), pack(ROW, at=on(11)))
    assert states(pack(ROW), db, SPLIT) == [[state]] * 2


@pytest.mark.parametrize(
    ("made", "state"),
    [
        (on(9, 23), "stale-as-of-pack"),
        (on(10, 11), "stale-as-of-pack"),
        (on(11, 11, 59), "stale-as-of-pack"),
        (on(11, 12, 0), "stale"),
    ],
)
def test_the_pack_is_dated_at_the_earliest_date_anywhere(db, made, state):
    record(db, pack(ROW, at=on(8)))
    assert states(pack(ROW, at=made), db, SPLIT) == [[state]] * 2


def test_a_pack_that_may_be_older_than_the_split_says_so(db):
    record(db, pack(ROW, at=on(8)))
    today = Split(LAST, Decimal(1), Decimal(10))  # dated after the latest close
    answer = closes("110", None, splits=(today,))
    out = text(pack(ROW), answer, history=levels.store_history(db))
    assert (
        "    stale as of the pack of 2026-06-12; the pack may be older than the split: split on"
        " 2026-06-12, 1-for-10; recorded packs show that this level stood before it, and it may"
        " have been corrected since\n" in out
    )
    unknown = {**pack(ROW), "generated_at": "some day"}
    out = text(unknown, answer, history=levels.store_history(db))
    assert "    stale as of the pack; the pack's date is unknown: split on" in out


# --- the first line, missing parts and exit codes -------------------------------------------


@pytest.mark.parametrize(
    ("meta", "line"),
    [
        ({"generated_at": z(MADE), "fetched_at": z(NOW)}, "pack: age 1h 0m"),
        ({"generated_at": "2026-06-01T20:30:00Z", "fetched_at": z(NOW)}, "pack: age 264h 30m"),
        ({"generated_at": z(MADE)}, "pack: age unknown"),
        ({"generated_at": z(NOW + timedelta(hours=1)), "fetched_at": "2027-01-01"}, None),
    ],
)
def test_the_first_line_is_the_age_of_the_pack(meta, line):
    out = text(pack(item(target="5")), closes("5"), meta=meta)
    assert out.splitlines()[0] == (line or "pack: age unknown")


@pytest.mark.parametrize("broken", ["missing", None, {}])
@pytest.mark.parametrize("section", ["watchlist_targets", "active_alerts"])
def test_a_section_that_cannot_be_read_is_named_beside_what_the_other_holds(section, broken):
    the_pack = pack(
        item(target="5"), alerts=[alert()], recent_triggers=[fired("AAA")], **{section: broken}
    )
    if broken == "missing":
        del the_pack[section]
    found = report(the_pack, closes("5"))
    assert found.exit_code == 1 and len(found.levels) == 1
    assert found.levels[0].facts is not None
    assert f"\n{section}: that section cannot be read\n" in levels.render(found)


# --- the command ----------------------------------------------------------------------------


def chart(*prices, symbol="AAA", splits=None):
    """An answer of the price source with these closes for the newest sessions."""
    days = SESSIONS[-len(prices) :]
    stamps = [int(datetime(x.year, x.month, x.day, 13, 30, tzinfo=UTC).timestamp()) for x in days]
    result = {
        "meta": {"symbol": symbol, "exchangeTimezoneName": "America/New_York"},
        "timestamp": stamps,
        "indicators": {"quote": [{"close": list(prices)}]},
    }
    if splits is not None:
        result["events"] = {"splits": splits}
    return json.dumps({"chart": {"result": [result], "error": None}})


A_SPLIT = {"1": {"date": 1781098200, "numerator": 2, "denominator": 1}}  # 2026-06-10


@pytest.fixture
def command(tmp_path, monkeypatch, capsys):
    """Run ``hub levels`` in an instance folder of its own, with a made-up price source."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(wake, "utc_now", lambda: NOW)
    asked = []

    def run(*argv, the_pack=None, answer=None):
        def fetch(url):
            asked.append(url)
            if answer is None:
                raise TimeoutError
            return answer

        monkeypatch.setattr(bars_module, "fetch_text", fetch)
        if the_pack is not None:
            ic.store_cached_pack(the_pack, now=NOW)
        code = main(["levels", *argv])
        return code, capsys.readouterr()

    run.asked = asked
    return run


def test_one_request_and_the_facts(command):
    code, out = command("aaa", the_pack=pack(ROW), answer=chart(99, 101))
    assert code == 0 and len(command.asked) == 1 and "/AAA?" in command.asked[0]
    assert "    last reached by a close: 2026-06-12\n" in out.out and out.err == ""


@pytest.mark.parametrize(
    "the_pack",
    [
        pack(alerts=[alert()], recent_triggers=[fired(None)]),
        pack(alerts=[alert()]),
        pack(alerts=[alert("5", "percent_up")]),
        pack(item(target="abc")),
    ],
    ids=["ratio", "stock or ratio", "percent", "unreadable"],
)
def test_no_request_when_nothing_can_be_compared(command, the_pack):
    code, out = command("AAA", the_pack=the_pack)
    assert (code, command.asked) == (0, [])
    assert ": " in out.out.splitlines()[-1] and "no facts" not in out.out


def test_no_request_for_a_symbol_that_is_not_covered(command):
    code, out = command("AAA-USD", the_pack=pack(item("AAA-USD", target="5")))
    assert (code, command.asked) == (0, [])
    assert "  target: 5 (side not stored): not compared: this kind of symbol" in out.out


@pytest.mark.parametrize("the_pack", [pack(item("BBB", target="5")), pack(item(zones=[]))])
def test_no_level_is_one_line_and_no_request(command, the_pack):
    code, out = command("AAA", the_pack=the_pack)
    assert (code, command.asked) == (0, [])
    assert out.out.splitlines()[1:] == [
        "symbol: AAA",
        "no level and no active alert for AAA in the pack",
    ]


def test_no_pack_is_one_line_and_an_error(command, tmp_path):
    code, out = command("AAA")
    assert code == 1 and out.out == "" and len(out.err.splitlines()) == 1
    (tmp_path / "data" / "ic").mkdir(parents=True)
    (tmp_path / "data" / "ic" / ic.PACK_FILE).write_text("{")
    assert command("AAA")[0] == 1 and command.asked == []


def test_no_answer_lists_the_levels_and_is_an_error(command):
    code, out = command("AAA", the_pack=pack(ROW))
    assert code == 1 and len(command.asked) == 1
    assert "no facts: timeout: no answer in time\n" in out.out
    assert "  target: 100.00 (side not stored)\n" in out.out


@pytest.mark.parametrize("argv", [(), ("",), (" ",)])
def test_a_symbol_is_needed(command, argv):
    with pytest.raises(SystemExit) as exc:
        command(*argv, the_pack=pack(ROW))
    assert exc.value.code == 2


def test_free_text_and_holdings_stay_out_of_the_output(command):
    the_pack = pack(
        item(target="100", zones=[zone("90", "95", "Tier\none")], notes="Hidden notes"),
        alerts=[alert()],
        positions=[{"symbol": "AAA", "account": "Hidden account", "quantity": "Hidden 77"}],
        watchlist_theses=[{"symbol": "AAA", "thesis": "Hidden thesis"}],
        recent_triggers=[fired("AAA")],
    )
    plain = command("AAA", the_pack=the_pack, answer=chart(99, 101))[1].out
    assert "Hidden" not in plain and "Tier" not in plain
    titled = command("AAA", "--titles", answer=chart(99, 101))[1].out
    assert 'watchlist item 1 "Hidden list"\n' in titled
    assert '  zone 1 "Tier\\none": 90 to 95 (side not stored)\n' in titled
    assert titled.replace("Hidden list", "").count("Hidden") == 0


@pytest.mark.parametrize("case", ["no store", "closed store", "live writer"])
def test_a_run_changes_no_file(command, tmp_path, case):
    path = tmp_path / "data" / "hub.db"
    writer = None
    if case != "no store":
        path.parent.mkdir()
        writer = store.connect(path)
        store.migrate(writer)
        observations.record_generation(writer, pack(ROW, at=on(8)))
        if case == "closed store":
            writer.close()
    ic.store_cached_pack(pack(ROW), now=NOW)

    def files():
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = files()
    assert path.with_name("hub.db-wal").exists() is (case == "live writer")
    code, out = command("AAA", answer=chart(99, 101, splits=A_SPLIT))
    assert files() == before
    assert code == 0 and ("    stale: split on" in out.out) is (case != "no store")
    if case == "live writer":
        writer.close()
