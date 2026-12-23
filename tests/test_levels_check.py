"""``hub levels --check``, ``--stale`` and ``--leave``.

Every pack, symbol, price and split here is made up; nothing asks the network and nothing waits.
"""

import json
import sqlite3
import time
import urllib.error
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_levels import (
    MADE,
    NOW,
    SESSIONS,
    alert,
    chart,
    d,
    fired,
    item,
    on,
    pack,
    record,
    zone,
)

from hub import bars as bars_module
from hub import ic, levels, levels_check, read_send, store, wake
from hub.cli import main

LATER = MADE + timedelta(minutes=30)
TARGET = item(target="100.00")
NOT_STORED = "it is not stored whether the level was set before it"


def split_on(*days, numerator=2, denominator=1):
    return {
        str(n): {
            "date": int(on(day, 13, 30).timestamp()),
            "numerator": numerator,
            "denominator": denominator,
        }
        for n, day in enumerate(days)
    }


def http(code):
    return urllib.error.HTTPError("made-up", code, "made-up", None, None)


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys):
    """An instance folder with a store, a made-up price source and a clock only a pause moves."""
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "data" / "hub.db"
    conn = store.connect(db)
    store.migrate(conn)
    conn.close()
    b = SimpleNamespace(now=NOW, db=db, answers={}, asked=[], pauses=[])

    def fetch(url):
        symbol = url.split("/chart/")[1].split("?")[0]
        b.asked.append(symbol)
        answer = b.answers.get(symbol, chart(100, 101, symbol=symbol))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def pause(seconds):
        b.pauses.append(seconds)
        b.now += timedelta(seconds=seconds)

    monkeypatch.setattr(wake, "utc_now", lambda: b.now)
    monkeypatch.setattr(bars_module, "fetch_text", fetch)
    monkeypatch.setattr(time, "sleep", pause)

    def run(*argv, the_pack=None):
        if the_pack is not None:
            ic.store_cached_pack(the_pack, now=NOW)
        b.asked.clear()
        b.pauses.clear()
        code = main(["levels", *argv])
        out = capsys.readouterr()
        return SimpleNamespace(code=code, out=out.out, err=out.err)

    def sql(statement, *params):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute(statement, params)]
        conn.commit()
        conn.close()
        return rows

    def symbol(name):
        return sql("SELECT * FROM level_check_symbols WHERE symbol = ?", name)[0]

    def proven(*rows, splits=None, **extra):
        """Record these rows before the split and check the same rows after it."""
        record(db, pack(*rows, at=on(8), **extra))
        b.answers["AAA"] = chart(100, 101, splits=splits or split_on(10))
        found = run("--check", the_pack=pack(*rows, **extra))
        assert found.code == 0
        return found

    b.run, b.sql, b.symbol, b.proven = run, sql, symbol, proven
    b.notes = lambda: sql("SELECT * FROM level_notes ORDER BY id")
    b.stored = lambda: [
        sql(f"SELECT * FROM {name}")
        for name in ("level_check_runs", "level_check_symbols", "level_notes")
    ]
    b.status = lambda: levels_check.status_lines(connect(db), b.now, UTC)
    return b


def connect(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


# --- making a note ----------------------------------------------------------------------------


def test_a_proven_split_makes_one_note_and_an_unproven_one_a_line(bench):
    out = bench.proven(TARGET, splits=split_on(3, 10)).out
    (note,) = bench.notes()
    assert json.loads(note["level"]) == {"level": "target", "value": "100"}
    assert (note["kind"], note["key_scheme"]) == ("watchlist_item", "name")
    assert (note["symbol"], note["split_date"], note["split_ratio"]) == (
        "AAA",
        "2026-06-10",
        "2-for-1",
    )
    assert (note["state"], note["ratio_remark"], note["missing_from"]) == ("open", 0, None)
    assert out.splitlines() == [
        "AAA: checked, split on 2026-06-03, 2026-06-10",
        f"  AAA: split on 2026-06-03: {NOT_STORED}",
        "  AAA: note 1: may be from before the split on 2026-06-10, 2-for-1",
        "symbols: 1 checked, 0 not checked, 0 not asked",
        "open notes: 1 (run hub levels --stale)",
    ]


def test_a_split_on_another_date_makes_a_second_note(bench):
    bench.proven(TARGET)
    bench.answers["AAA"] = chart(100, 101, splits=split_on(10, 11))
    assert "note 2: may be from before the split on 2026-06-11" in bench.run("--check").out
    assert [note["split_date"] for note in bench.notes()] == ["2026-06-10", "2026-06-11"]


ONE_LEVEL = {
    "target": ((TARGET,), {}),
    "zone with one bound": ((item(zones=[zone(None, "95")]),), {}),
    "alert": ((), {"alerts": [alert()], "recent_triggers": [fired("AAA")]}),
}


@pytest.mark.parametrize("kind", ONE_LEVEL)
def test_a_note_is_never_made_twice(bench, kind):
    rows, extra = ONE_LEVEL[kind]
    bench.proven(*rows, **extra)
    assert "note" not in bench.run("--check").out.splitlines()[1]
    assert [note["state"] for note in bench.notes()] == ["open"]
    assert bench.run("--leave", "1").code == 0
    assert bench.run("--check").code == 0
    bench.answers["AAA"] = chart(100, 101, splits=split_on(10, numerator=3))
    assert bench.run("--check").code == 0
    assert [(note["state"], note["split_ratio"]) for note in bench.notes()] == [("left", "2-for-1")]


def test_an_answer_without_a_finished_close_is_good_when_its_splits_can_be_read(bench):
    bench.now = datetime(2026, 6, 12, 15, 0, tzinfo=UTC)
    bench.answers["AAA"] = chart(100, splits=split_on(3))
    assert bars_module.last_completed_session(bench.now) < SESSIONS[-1]
    assert bench.run("--check", the_pack=pack(TARGET, at=on(12, 14))).code == 0
    assert bench.symbol("AAA")["result"] == "good"


# --- checked and not checked ------------------------------------------------------------------


FAILURES = {
    "timeout": (TimeoutError(), "timeout: "),
    "refused": (http(429), "refused: HTTP 429"),
    "unknown symbol": (http(404), "unknown-symbol: HTTP 404"),
    "unreachable": (urllib.error.URLError("made-up"), "unreachable: "),
    "malformed": ("not json", "malformed: "),
    "no close": (chart(None, None), "empty: "),
    "a close of zero": (chart(0, 0), "bad-close: "),
    "unknown splits": (chart(100, 101, splits=[]), "the split events could not be read"),
}


@pytest.mark.parametrize("name", FAILURES)
def test_a_failed_or_odd_answer_is_not_checked(bench, name):
    bench.proven(TARGET)
    good, notes = bench.symbol("AAA")["last_good"], bench.notes()
    assert good is not None
    bench.answers["AAA"], reason = FAILURES[name]
    bench.now += timedelta(hours=1)
    found = bench.run("--check")
    assert found.code == 1 and f"AAA: not checked: {reason}" in found.out
    assert "no split" not in found.out
    row = bench.symbol("AAA")
    assert (row["result"], row["last_good"]) == ("not-checked", good)
    assert row["reason"].startswith(reason) and row["last_asked"] > good
    assert bench.notes() == notes


@pytest.mark.parametrize(
    ("made", "code", "dates"),
    [
        (on(12, 11, 59), 1, ["2026-06-10"]),
        (on(12, 12, 0), 0, ["2026-06-10", "2026-06-11"]),
    ],
)
def test_a_pack_that_may_be_older_than_a_split_does_not_settle_it(bench, made, code, dates):
    record(bench.db, pack(TARGET, at=on(8)))
    assert bench.run("--check", the_pack=pack(TARGET, at=made)).code == 0
    first = bench.symbol("AAA")["last_good"]
    bench.now += timedelta(hours=1)
    bench.answers["AAA"] = chart(100, 101, splits=split_on(10, 11))
    found = bench.run("--check")
    assert found.code == code and [note["split_date"] for note in bench.notes()] == dates
    assert (bench.symbol("AAA")["last_good"] == first) is (code == 1)
    why = (
        "AAA: not checked: the pack may be older than the split on 2026-06-11; pull again after"
        " 12:00 UTC on the day after it\n"
    )
    assert (why in found.out) is (code == 1)


def test_a_split_without_proof_still_needs_a_pack_made_after_it(bench):
    bench.answers["AAA"] = chart(100, 101, splits=split_on(12))
    assert bench.run("--check", the_pack=pack(TARGET)).code == 1
    assert bench.symbol("AAA")["last_good"] is None and bench.notes() == []


def test_only_symbols_with_a_level_the_report_compares_are_asked(bench):
    the_pack = pack(
        TARGET,
        item("AAA-USD", target="5"),
        item("EMPTY", zones=[]),
        alerts=[alert(symbol="RATIO", ident=8), alert(symbol="NAME", ident=9)],
        recent_triggers=[fired(None, 8)],
    )
    assert bench.run("--check", the_pack=the_pack).code == 0
    assert bench.asked == ["AAA"]
    assert [row["symbol"] for row in bench.sql("SELECT symbol FROM level_check_symbols")] == ["AAA"]


# --- the order, the limit and the stop --------------------------------------------------------


def targets(*symbols):
    return pack(*(item(symbol, target="100") for symbol in symbols))


def test_never_asked_comes_first_then_longest_ago_then_the_name(bench):
    for symbols in (("DDD", "CCC"), ("BBB",)):
        bench.run("--check", the_pack=targets(*symbols))
        bench.now += timedelta(hours=1)
    # DDD and CCC get one time, so only their names order them.
    bench.sql("UPDATE level_check_symbols SET last_asked = '2026-06-01' WHERE symbol <> 'BBB'")
    found = bench.run("--check", the_pack=targets("BBB", "CCC", "DDD", "FFF", "EEE"))
    assert found.code == 0
    assert bench.asked == ["EEE", "FFF", "CCC", "DDD", "BBB"]


def test_symbols_that_always_fail_do_not_keep_another_from_being_asked(bench):
    bench.answers |= dict.fromkeys(("AAA", "BBB", "CCC"), TimeoutError())
    assert bench.run("--check", the_pack=targets("AAA", "BBB", "CCC", "DDD")).code == 1
    assert bench.asked == ["AAA", "BBB", "CCC"]
    bench.now += timedelta(hours=1)
    bench.run("--check")
    assert bench.asked[0] == "DDD"


def test_a_run_stops_at_its_limit_and_the_next_goes_on_there(bench):
    names = ("AAA", "BBB", "CCC", "DDD", "EEE")
    found = bench.run("--check", "--max", "2", the_pack=targets(*names))
    assert found.code == 1 and bench.asked == ["AAA", "BBB"] and bench.pauses == [1.0]
    assert (
        "stopped at the limit of 2 requests; 3 symbols not asked, run it again to go on\n"
        in found.out
    )
    assert bench.symbol("CCC")["last_asked"] is None
    found = bench.run("--check", "--max", "3")
    assert bench.asked == ["CCC", "DDD", "EEE"] and found.code == 1


def test_a_run_that_asks_every_symbol_within_its_limit_does_not_stop(bench):
    found = bench.run("--check", "--max", "2", the_pack=targets("AAA", "BBB"))
    assert found.code == 0 and "stopped" not in found.out and "run it again" not in found.out


def test_without_a_number_the_limit_is_forty(bench):
    found = bench.run("--check", the_pack=targets(*(f"S{n:02}" for n in range(41))))
    assert len(bench.asked) == 40
    assert "stopped at the limit of 40 requests; 1 symbols not asked" in found.out


def test_three_requests_in_a_row_without_an_answer_stop_the_run(bench):
    bench.answers = {
        "AAA": TimeoutError(),
        "BBB": http(429),
        "CCC": urllib.error.URLError("made-up"),
    }
    found = bench.run("--check", the_pack=targets("AAA", "BBB", "CCC", "DDD", "EEE"))
    assert found.code == 1 and bench.asked == ["AAA", "BBB", "CCC"]
    assert (
        "stopped after 3 requests in a row that were refused or got no answer; 2 symbols not"
        " asked, run it again to go on\n" in found.out
    )


@pytest.mark.parametrize("third", [chart(100, 101, symbol="CCC"), http(404)])
def test_two_and_then_an_answer_do_not_stop_the_run(bench, third):
    bench.answers |= dict.fromkeys(("AAA", "BBB", "DDD", "EEE"), TimeoutError())
    bench.answers["CCC"] = third
    names = ("AAA", "BBB", "CCC", "DDD", "EEE")
    found = bench.run("--check", the_pack=targets(*names))
    assert tuple(bench.asked) == names and "stopped" not in found.out


# --- how a note ends --------------------------------------------------------------------------


NAMED = alert(ident=None)
STOCK = {"watchlist_theses": [{"symbol": "AAA"}]}
ENDED = {
    "another target": ((TARGET,), {}, (item(target="50"),), {}),
    "the target is gone": ((TARGET,), {}, (item(target=None),), {}),
    "another bound": ((item(zones=[zone("90", "95")]),), {}, (item(zones=[zone("90", "96")]),), {}),
    "the zones are gone": ((item(zones=[zone("90", "95")]),), {}, (item(zones=None),), {}),
    "another threshold": (
        (),
        {"alerts": [NAMED], **STOCK},
        (),
        {"alerts": [{**NAMED, "threshold_value": "50"}], **STOCK},
    ),
    "another type of alert": (
        (),
        {"alerts": [NAMED], **STOCK},
        (),
        {"alerts": [{**NAMED, "condition_type": "percent_up"}], **STOCK},
    ),
    "the alert's name on another symbol": (
        (),
        {"alerts": [NAMED], **STOCK},
        (),
        {"alerts": [{**NAMED, "symbol": "BBB"}], **STOCK},
    ),
}


@pytest.mark.parametrize("name", ENDED)
def test_a_note_ends_when_its_row_no_longer_has_the_value(bench, name):
    before, before_extra, after, after_extra = ENDED[name]
    bench.proven(*before, **before_extra)
    found = bench.run("--stale", the_pack=pack(*after, at=LATER, **after_extra))
    (note,) = bench.notes()
    assert (note["state"], note["missing_from"]) == ("ended", None)
    assert note["closed_at"] is not None
    assert "notes ended, because the pack no longer holds their value: 1\n" in found.out
    assert "open notes: 0\n" in found.out and "note 1:" not in found.out


ZONE = zone("90", "95")
NOT_ENDED = {
    "the same value": (item(target="100", zones=[ZONE]), LATER),
    "a second zone with the same tier": (
        item(target="100", zones=[zone("80", "85"), ZONE]),
        LATER,
    ),
    "a zone list that cannot be read": (item(target="1", zones="words"), LATER),
    "a zone that cannot be read": (item(target="1", zones=["words"]), LATER),
    "a target that cannot be read": (item(target="words", zones=[]), LATER),
    "a pack of the same time": (item(target="1", zones=[]), MADE),
    "an older pack": (item(target="1", zones=[]), MADE - timedelta(minutes=30)),
}


@pytest.mark.parametrize("name", NOT_ENDED)
def test_a_note_does_not_end_without_a_readable_newer_row(bench, name):
    bench.proven(item(target="100", zones=[ZONE]))
    row, made = NOT_ENDED[name]
    assert bench.run("--stale", the_pack=pack(row, at=made)).code == 0
    assert [(n["state"], n["missing_from"]) for n in bench.notes()] == [("open", None)] * 2


def test_an_ambiguous_row_neither_ends_nor_marks_a_note(bench):
    bench.proven(TARGET)
    other = item(target="1")
    bench.run("--stale", the_pack=pack(other, other, at=LATER))
    assert [(n["state"], n["missing_from"]) for n in bench.notes()] == [("open", None)]


def test_an_alert_that_cannot_be_read_ends_no_note(bench):
    bench.proven(alerts=[NAMED], **STOCK)
    for odd in ({"threshold_value": "words"}, {"condition_type": "Odd words"}, {"symbol": None}):
        bench.run("--stale", the_pack=pack(alerts=[{**NAMED, **odd}], at=LATER, **STOCK))
        assert [note["state"] for note in bench.notes()] == ["open"], odd


def test_of_two_zones_with_one_tier_only_the_one_that_is_gone_ends(bench):
    bench.proven(item(zones=[ZONE, zone("80", "85")]))
    bench.run("--stale", the_pack=pack(item(zones=[ZONE]), at=LATER))
    states = {json.loads(n["level"])["value"][1]: n["state"] for n in bench.notes()}
    assert states == {"90": "open", "80": "ended"}


def test_a_run_that_stops_still_compares_the_notes_of_symbols_it_did_not_ask(bench):
    rows = [item(name, target="100") for name in ("AAA", "BBB")]
    bench.answers["BBB"] = chart(100, 101, symbol="BBB", splits=split_on(10))
    bench.proven(*rows)
    the_pack = pack(*(item(name, target="1") for name in ("AAA", "CCC", "DDD")), at=LATER)
    bench.run("--check", "--max", "1", the_pack=the_pack)
    assert bench.asked == ["CCC"]
    ended, marked = bench.notes()
    assert (ended["symbol"], ended["state"]) == ("AAA", "ended")
    assert (marked["symbol"], marked["state"]) == ("BBB", "open")
    assert marked["missing_from"].startswith("2026-06-12T20:30")


def test_the_mark_goes_on_when_the_row_is_gone_and_off_when_it_is_back(bench):
    bench.proven(TARGET)
    assert "levels: 1 may be from before a split, 0 symbols" in bench.status()[0]
    gone = bench.run("--stale", the_pack=pack(at=LATER))
    assert (
        "    not in the pack of 2026-06-12; if you removed it, `hub levels --leave 1` closes this"
        " note\n" in gone.out
    )
    assert bench.notes()[0]["state"] == "open"
    assert bench.status() == [
        "levels: none known to be from before a split; last run 2026-06-12",
    ]
    back = bench.run("--stale", the_pack=pack(TARGET, at=LATER + timedelta(minutes=5)))
    assert "note 1: AAA, target 100\n" in back.out and "not in the pack" not in back.out
    assert bench.notes()[0]["missing_from"] is None
    assert "levels: 1 may be" in bench.status()[0]


# --- leaving a level --------------------------------------------------------------------------


def test_leave_closes_an_open_note_once(bench, monkeypatch):
    monkeypatch.setattr(read_send.getpass, "getuser", lambda: "somebody")
    bench.proven(TARGET)
    bench.now += timedelta(hours=1)
    assert bench.run("--leave", "1").code == 0
    (note,) = bench.notes()
    assert (note["state"], note["left_by"]) == ("left", "somebody")
    assert note["closed_at"].startswith("2026-06-12T22:00")
    before = bench.stored()
    again = bench.run("--leave", "1")
    assert again.code == 1 and "note 1 is left, not open" in again.err
    assert len(again.err.splitlines()) == 1 and bench.stored() == before


def test_leave_refuses_a_note_that_has_ended(bench):
    bench.proven(TARGET)
    bench.run("--stale", the_pack=pack(item(target="1"), at=LATER))
    refused = bench.run("--leave", "1")
    assert refused.code == 1 and "note 1 is ended, not open" in refused.err
    assert bench.notes()[0]["state"] == "ended"


@pytest.mark.parametrize("ident", ["0", "2", str(2**70)])
def test_leave_refuses_a_number_no_note_has(bench, ident):
    bench.proven(TARGET)
    refused = bench.run("--leave", ident)
    assert refused.code == 1 and f"there is no note {ident};" in refused.err
    assert bench.notes()[0]["state"] == "open"


def test_leave_works_on_a_marked_note_without_a_pack_and_without_a_login_name(bench, monkeypatch):
    def nobody():
        raise OSError("no login name")

    monkeypatch.setattr(read_send.getpass, "getuser", nobody)
    bench.proven(TARGET)
    bench.run("--stale", the_pack=pack(at=LATER))
    (bench.db.parent / "ic" / ic.PACK_FILE).unlink()
    assert bench.run("--leave", "1").code == 0
    assert (bench.notes()[0]["state"], bench.notes()[0]["left_by"]) == ("left", "unknown")


@pytest.mark.parametrize("final", ["ended", "left"])
def test_the_store_refuses_to_change_a_final_state(bench, final):
    bench.proven(TARGET)
    by = "somebody" if final == "left" else None
    bench.sql("UPDATE level_notes SET state = ?, closed_at = 'then', left_by = ?", final, by)
    with pytest.raises(sqlite3.IntegrityError, match="only an open note"):
        bench.sql("UPDATE level_notes SET state = 'open', closed_at = NULL, left_by = NULL")


# --- the list ---------------------------------------------------------------------------------


def test_what_the_list_says_about_a_note(bench):
    bench.proven(
        item(target="100", zones=[ZONE, zone(None, "70"), zone("10", None)]), alerts=[NAMED]
    )
    found = bench.run("--stale")
    assert found.code == 0 and bench.asked == []
    lines = found.out.splitlines()
    assert lines[:5] == [
        "open notes: 5",
        "the app does not send the date on which a level was set",
        "note 1: AAA, target 100",
        "    may be from before the split on 2026-06-10, 2-for-1",
        "    the pack history shows this value on 2026-06-09",  # taken at UTC+14, as in the report
    ]
    for line in (
        "note 2: AAA, zone 90 to 95",
        "note 3: AAA, zone up to 70",
        "note 4: AAA, zone from 10",
        "note 5: AAA, alert below 100",
    ):
        assert line in lines
    assert lines[-2:] == [
        f"    {levels.NOT_PROVEN}",
        "symbols not checked in the last run on 2026-06-12: 0",
    ]
    assert found.out.count(levels.NOT_PROVEN) == 1
    assert found.out.count("does not send the date") == 1


def test_the_date_of_the_proof_stays_when_the_recorded_packs_are_gone(bench):
    bench.proven(TARGET)
    bench.sql("DELETE FROM pack_observations")
    bench.sql("DELETE FROM pack_generations")
    assert bench.run("--check").code == 0
    assert "    the pack history shows this value on 2026-06-09\n" in bench.run("--stale").out


def test_the_list_names_the_symbols_that_were_not_checked(bench):
    bench.run("--check", the_pack=targets("AAA"))
    bench.now += timedelta(hours=1)
    bench.answers |= dict.fromkeys(("AAA", "BBB"), http(404))
    bench.run("--check", "--max", "2", the_pack=targets("AAA", "BBB", "CCC"))
    assert bench.asked == ["BBB", "CCC"]
    bench.run("--check", "--max", "2")
    assert bench.asked == ["AAA", "BBB"]
    assert bench.run("--stale").out.splitlines()[-4:] == [
        "symbols not checked in the last run on 2026-06-12: 3",
        "  AAA: unknown-symbol: HTTP 404; last good check: 2026-06-12",
        "  BBB: unknown-symbol: HTTP 404; last good check: never",
        "  CCC: not asked; last good check: 2026-06-12",
    ]


def test_the_list_before_any_check(bench):
    found = bench.run("--stale", the_pack=pack(TARGET))
    assert found.code == 0
    assert found.out.splitlines() == [
        "open notes: 0",
        "never checked for splits (run hub levels --check)",
    ]


def test_free_text_and_holdings_stay_out_of_the_output(bench):
    the_pack = dict(
        alerts=[NAMED],
        positions=[{"symbol": "AAA", "account": "Hidden account", "quantity": "Hidden 77"}],
        watchlist_theses=[{"symbol": "AAA", "thesis": "Hidden thesis"}],
    )
    row = item(target="100", zones=[zone("90", "95", "Tier\none")], notes="Hidden notes")
    assert "Hidden" not in bench.proven(row, **the_pack).out
    plain = bench.run("--stale").out
    assert "Hidden" not in plain and "Tier" not in plain and "note 3:" in plain
    titled = bench.run("--stale", "--titles").out
    assert 'note 2: AAA, zone "Tier\\none" 90 to 95 in "Hidden list"\n' in titled
    assert titled.replace("Hidden list", "").count("Hidden") == 0


# --- a run that is stopped, and two at once ---------------------------------------------------


def test_a_run_that_is_stopped_keeps_what_it_found(bench):
    record(bench.db, pack(TARGET, at=on(8)))
    bench.answers["AAA"] = chart(100, 101, splits=split_on(10))
    bench.answers["BBB"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        bench.run("--check", the_pack=pack(TARGET, *targets("BBB", "CCC")["watchlist_targets"]))
    assert len(bench.notes()) == 1
    results = bench.sql("SELECT symbol, result FROM level_check_symbols ORDER BY symbol")
    assert [tuple(row.values()) for row in results] == [
        ("AAA", "good"),
        ("BBB", "not-asked"),
        ("CCC", "not-asked"),
    ]
    assert "levels: 1 may be from before a split, 2 symbols not checked" in bench.status()[0]
    del bench.answers["BBB"]
    assert bench.run("--check").code == 0 and bench.asked == ["BBB", "CCC", "AAA"]


def test_a_run_without_symbols_replaces_the_last_one(bench):
    bench.answers["AAA"] = http(404)
    bench.run("--check", the_pack=pack(TARGET))
    assert "1 symbols not checked" in bench.status()[0]
    found = bench.run("--check", the_pack=pack(at=LATER))
    assert found.code == 0 and bench.asked == []
    assert bench.status() == ["levels: none known to be from before a split; last run 2026-06-12"]


def test_a_second_run_beside_a_running_one_asks_nothing(bench):
    ic.store_cached_pack(pack(TARGET), now=NOW)
    with wake.run_lock(bench.db.parent / "levels.lock"):
        found = bench.run("--check")
    assert (found.code, found.out, bench.asked) == (1, "", [])
    assert "another check is running" in found.err and len(found.err.splitlines()) == 1
    assert bench.stored() == [[], [], []]


# --- the store, the pack and the exit codes ---------------------------------------------------


FORMS = [("--check",), ("--stale",), ("--leave", "1")]


@pytest.mark.parametrize("form", FORMS)
def test_a_missing_store_is_not_created(bench, tmp_path, form):
    ic.store_cached_pack(pack(TARGET), now=NOW)
    folder = tmp_path / "other"
    folder.mkdir()
    for db in (folder / "hub.db", tmp_path / "none" / "hub.db"):
        found = bench.run(*form, "--db", str(db))
        assert (found.code, found.out, bench.asked) == (1, "", [])
        assert "database not found" in found.err and len(found.err.splitlines()) == 1
    assert list(folder.iterdir()) == [] and not (tmp_path / "none").exists()


@pytest.mark.parametrize("form", FORMS)
def test_an_older_store_is_refused_and_not_migrated(bench, tmp_path, form):
    ic.store_cached_pack(pack(TARGET), now=NOW)
    db = tmp_path / "old.db"
    conn = store.connect(db)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 17])
    found = bench.run(*form, "--db", str(db))
    assert (found.code, found.out, bench.asked) == (1, "", [])
    assert "run `hub db migrate`" in found.err and len(found.err.splitlines()) == 1
    assert store.schema_version(conn) == 16
    assert levels_check.status_lines(conn, NOW, UTC) == []
    conn.close()
    assert bench.run("AAA", "--db", str(db)).code == 0


def without(section):
    the_pack = pack(TARGET)
    del the_pack[section]
    return the_pack


UNUSABLE = {
    "no pack": None,
    "no targets": without("watchlist_targets"),
    "no alerts": without("active_alerts"),
    "a section that is no list": pack(TARGET, active_alerts={}),
    "no date": {**pack(TARGET), "generated_at": "some day"},
    "a date before all others": {**pack(TARGET), "generated_at": "0001-01-01T00:00:00+05:00"},
}


@pytest.mark.parametrize("name", UNUSABLE)
def test_without_a_usable_pack_a_check_does_nothing(bench, name):
    found = bench.run("--check", the_pack=UNUSABLE[name])
    assert (found.code, found.out, bench.asked) == (1, "", [])
    assert len(found.err.splitlines()) == 1 and bench.stored() == [[], [], []]


@pytest.mark.parametrize("name", UNUSABLE)
def test_without_a_usable_pack_the_notes_are_listed_as_they_are_stored(bench, name):
    bench.proven(TARGET)
    before = bench.stored()
    if UNUSABLE[name] is None:
        (bench.db.parent / "ic" / ic.PACK_FILE).write_text("{")
    found = bench.run("--stale", the_pack=UNUSABLE[name])
    assert found.code == 0 and "note 1: AAA, target 100\n" in found.out
    assert found.out.startswith("not compared with a pack: ")
    assert bench.stored() == before


def test_the_report_makes_no_note(bench):
    record(bench.db, pack(TARGET, at=on(8)))
    bench.answers["AAA"] = chart(100, 101, splits=split_on(10))
    before = bench.db.read_bytes()
    found = bench.run("AAA", the_pack=pack(TARGET))
    assert found.code == 0 and "    stale: split on 2026-06-10" in found.out
    assert bench.stored() == [[], [], []] and bench.db.read_bytes() == before
    assert not (bench.db.parent / "levels.lock").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ("--check", "--stale"),
        ("--check", "--leave", "1"),
        ("--stale", "--leave", "1"),
        ("AAA", "--check"),
        ("--check", "AAA"),
        ("AAA", "--stale"),
        ("AAA", "--leave", "1"),
        ("AAA", "--max", "5"),
        ("--stale", "--max", "5"),
        ("--check", "--max", "0"),
        ("--check", "--max", "101"),
        ("--check", "--max", "ten"),
        ("--check", "--max", "1_0"),
        ("--check", "--max"),
        ("--check", "--titles"),
        ("--leave", "1", "--titles"),
        ("--leave", "one"),
        ("--leave", "-1"),
        ("--leave",),
        ("--titles",),
    ],
)
def test_forms_that_do_not_go_together_are_a_usage_error(bench, argv):
    ic.store_cached_pack(pack(TARGET), now=NOW)
    with pytest.raises(SystemExit) as exc:
        bench.run(*argv)
    assert exc.value.code == 2
    assert bench.asked == [] and bench.stored() == [[], [], []]


@pytest.mark.parametrize("number", ["1", "100"])
def test_the_ends_of_the_range_are_accepted(bench, number):
    assert bench.run("--check", "--max", number, the_pack=pack(TARGET)).code == 0


def test_a_name_the_store_cannot_hold_proves_nothing_and_stops_nothing(bench):
    odd = item(watchlist="\ud800", target="100")
    split = bars_module.Split(d(10), 2, 1)
    conn = connect(bench.db)
    (judged,) = levels.judge_splits("AAA", pack(odd), (split,), levels.recorded_in(conn))
    conn.close()
    assert [mark.state for mark in judged.marks] == ["not-stored"]
