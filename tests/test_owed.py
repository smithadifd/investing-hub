"""``hub owed``. Every pack, name, rule and number here is made up; nothing asks the network."""

import json
import re
import shlex
import sqlite3
import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from hub import ic, observations, owed, restore, store, wake
from hub.cli import build_parser, main
from hub.ic_cli import cmd_ic_alert_modify, cmd_ic_trigger_retire, cmd_ic_trigger_update

D1 = datetime(2026, 6, 1, 16, 0, tzinfo=UTC)  # noon in New York
LIST = ("list",)
ASK = ("ask",)


def on(day, hour=16, minute=0):
    return datetime(2026, 6, day, hour, minute, tzinfo=UTC)


def trigger(signal="armed", name="Hidden order", ident=None, status="active", **extra):
    row = {
        "name": name,
        "rule": "IF hidden rung fills",
        "action": "hidden starter",
        "tier": None,
        "status": status,
        "signal": signal,
        "executed_at": None,
        **extra,
    }
    return row if ident is None else {"id": ident, **row}


def alert(name="Hidden alert", ident=None, threshold="10.00", condition="below", **extra):
    row = {
        "name": name,
        "symbol": "ZZSYN",
        "condition_type": condition,
        "threshold_value": threshold,
        "comparison_period": None,
        "last_checked_at": None,
        "distance_percent": None,
        "status": "triggered_recently",
        **extra,
    }
    return row if ident is None else {"id": ident, **row}


def pack(at, *triggers, alerts=()):
    return {
        "schema_version": "1.7",
        "advisor_actions_version": "1.6",
        "generated_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "positions": [],
        "active_alerts": list(alerts),
        "recent_triggers": [],
        "watchlist_targets": [],
        "triggers": list(triggers),
    }


def key_of(at):
    return observations.generation_key(at)


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    """An instance folder with a store, in New York, with a clock that only the test moves."""
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "data" / "hub.db"
    conn = store.connect(db)
    store.migrate(conn)
    conn.close()
    desk = SimpleNamespace(now=D1, db=db)
    monkeypatch.setattr(wake, "utc_now", lambda: desk.now)

    def run(*argv, at=None):
        if at is not None:
            desk.now = at
        code = main(["owed", *argv])
        out = capsys.readouterr()
        return SimpleNamespace(code=code, out=out.out, err=out.err)

    def sql(statement, *params):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(row) for row in conn.execute(statement, params)]
            conn.commit()
        finally:
            conn.close()
        return rows

    def record(*packs):
        conn = store.connect(db)
        for one in packs:
            observations.record_generation(conn, one)
        conn.close()

    def write(source_ref, status="applied", at=D1, action="UPDATE_TRIGGER", reverted_by=None):
        sql(
            "INSERT INTO ic_writes (at, action, target, method, path, source_ref, status,"
            " reverted_by) VALUES (?, ?, 'x', 'PUT', '/x', ?, ?, ?)",
            at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            action,
            source_ref,
            status,
            reverted_by,
        )

    def status():
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return owed.status_lines(conn, desk.now)
        finally:
            conn.close()

    def opened(*more):
        """One item of a trigger that became ``hit`` on day 2, read on that day."""
        record(pack(on(1), trigger("armed")))
        run("list", at=on(1))
        record(pack(on(2), trigger("hit")), *more)
        found = run("list", at=on(2))
        assert found.code == 0, found.err
        return found

    desk.run, desk.sql, desk.record, desk.write = run, sql, record, write
    desk.status, desk.opened = status, opened
    desk.items = lambda: sql("SELECT * FROM owed_items ORDER BY id")
    desk.states = lambda: [(i["state"], i["outcome"], i["ended_by"]) for i in desk.items()]
    desk.cursor = lambda: [row["pack_ts"] for row in sql("SELECT pack_ts FROM owed_cursor")]
    desk.stored = lambda: (desk.items(), desk.cursor())
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "America/New_York")
        time.tzset()
        yield desk
    time.tzset()


STILL_OPEN = ("open", None, None)


# --- what opens an item -----------------------------------------------------------------------


def test_a_trigger_that_becomes_hit_opens_one_item(desk):
    desk.opened()
    (item,) = desk.items()
    assert (item["kind"], item["key_scheme"], item["name"]) == ("trigger", "name", "Hidden order")
    assert (item["state"], item["asks"], item["last_asked_on"]) == ("open", 0, None)
    assert (item["pack_ts"], item["ask_on"]) == (key_of(on(2)), "2026-06-05")
    assert desk.cursor() == [key_of(on(2))]


def test_the_first_run_reads_only_the_newest_pack(desk):
    desk.record(
        pack(on(1), trigger("hit", "Old order"), trigger("hit", "Standing order")),
        pack(on(2), trigger("armed", "Old order"), trigger("hit", "Standing order")),
    )
    desk.run(*LIST, at=on(2))
    assert [item["name"] for item in desk.items()] == ["Standing order"]


def test_a_hit_that_goes_on_or_fades_is_one_item(desk):
    desk.opened(pack(on(3), trigger("hit")), pack(on(4), trigger("approaching")))
    assert [item["state"] for item in desk.items()] == ["open"]


def test_hit_ended_armed_hit_opens_a_second_item(desk):
    desk.opened()
    assert desk.run("done", "1").code == 0
    desk.record(pack(on(3), trigger("armed")), pack(on(4), trigger("hit")))
    desk.run(*LIST, at=on(4))
    assert [item["state"] for item in desk.items()] == ["ended", "open"]


@pytest.mark.parametrize("between", [None, "some new word", 5])
def test_an_unknown_signal_between_two_hits_is_no_new_hit(desk, between):
    desk.opened()
    desk.run("done", "1")
    desk.record(pack(on(3), trigger(between)), pack(on(4)), pack(on(5), trigger("hit")))
    desk.run(*LIST, at=on(5))
    assert len(desk.items()) == 1


def days_after(at, days):
    return at + timedelta(days=days)


def kept_packs(desk):
    return [r["generated_ts"] for r in desk.sql("SELECT generated_ts FROM pack_generations")]


@pytest.mark.parametrize("between", [[], [trigger(None)], [trigger("some new word")]])
def test_an_answered_hit_is_no_new_hit_after_its_packs_are_deleted(desk, between):
    desk.opened()
    desk.run("done", "1")
    for days in (30, 61):
        desk.record(pack(days_after(on(2), days), *between))
        desk.run(*LIST, at=days_after(on(2), days))
    last = days_after(on(2), 95)
    desk.record(pack(last, trigger("hit")))
    assert key_of(on(2)) not in kept_packs(desk)
    desk.run(*LIST, at=last)
    assert [item["state"] for item in desk.items()] == ["ended"]


def test_a_trigger_that_was_armed_opens_after_its_packs_are_deleted(desk):
    desk.opened()
    desk.run("done", "1")
    desk.record(pack(on(3), trigger("armed")))
    desk.run(*LIST, at=on(3))
    last = days_after(on(3), 70)
    desk.record(pack(last, trigger("hit")))
    assert kept_packs(desk) == [key_of(last)]
    desk.run(*LIST, at=last)
    assert [item["state"] for item in desk.items()] == ["ended", "open"]


def test_a_hit_from_before_the_first_run_is_known_after_its_pack_is_deleted(desk):
    desk.record(pack(on(1), trigger("hit")), pack(on(2)))
    desk.run(*LIST, at=on(2))
    last = days_after(on(2), 70)
    desk.record(pack(last, trigger("hit")))
    assert kept_packs(desk) == [key_of(last)]
    desk.run(*LIST, at=last)
    assert desk.items() == []


@pytest.mark.parametrize("rule", ["IF hidden rung fills", "IF changed"])
def test_a_hit_from_before_the_ids_is_known_after_its_packs_are_deleted(desk, rule):
    """The rows with ids have no known signal until the packs with names are gone."""
    desk.opened()
    desk.run("done", "1")
    desk.record(pack(on(3), trigger(None, ident=41, rule=rule)))
    desk.run(*LIST, at=on(3))
    last = days_after(on(3), 70)
    desk.record(pack(last, trigger("hit", ident=41, rule=rule)))
    assert kept_packs(desk) == [key_of(last)]
    desk.run(*LIST, at=last)
    assert [item["state"] for item in desk.items()] == ["ended"]


OPENS_NOTHING = {
    "approaching": [trigger("approaching")],
    "unwatched": [trigger("unwatched")],
    "not active": [trigger("hit", status="paused")],
    "executed": [trigger("hit", status="executed")],
    "no status": [trigger("hit", status=None)],
    "no rule": [trigger("hit", rule=None)],
    "twice under one name": [trigger("hit"), trigger("hit")],
    "no name": [trigger("hit", None)],
}


@pytest.mark.parametrize("name", OPENS_NOTHING)
def test_other_rows_open_nothing(desk, name):
    desk.record(pack(on(1), trigger("armed")))
    desk.run(*LIST)
    desk.record(pack(on(2), *OPENS_NOTHING[name], alerts=[alert()]))
    assert desk.run(*LIST, at=on(2)).code == 0
    assert desk.items() == [] and desk.cursor() == [key_of(on(2))]


def test_a_new_hit_on_an_open_item_counts_its_asks_from_the_start_and_leaves_the_date(desk):
    desk.opened()
    desk.sql("UPDATE owed_items SET asks = 2, ask_on = '2026-06-20'")
    desk.record(pack(on(3), trigger("hit")))
    desk.run(*LIST, at=on(3))
    assert desk.items()[0]["asks"] == 2
    desk.record(pack(on(4), trigger("armed")), pack(on(5), trigger("hit")))
    desk.run(*LIST, at=on(5))
    (item,) = desk.items()
    assert (item["asks"], item["ask_on"]) == (0, "2026-06-20")


def test_the_store_refuses_a_second_open_item_for_one_key(desk):
    desk.opened()
    copy = (
        "INSERT INTO owed_items (kind, key_scheme, item_key, definition, pack_ts, opened_at,"
        " ask_on) SELECT kind, key_scheme, item_key, definition, pack_ts, opened_at, ask_on"
        " FROM owed_items WHERE id = 1"
    )
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        desk.sql(copy)
    desk.run("done", "1")
    desk.sql(copy)
    assert [item["state"] for item in desk.items()] == ["ended", "open"]


# --- one transaction --------------------------------------------------------------------------


@pytest.mark.parametrize("table", ["owed_items", "owed_signals", "owed_cursor"])
def test_a_crash_between_the_items_and_the_cursor_loses_and_doubles_nothing(desk, table):
    desk.record(pack(on(1), trigger("hit")))
    desk.sql(
        f"CREATE TRIGGER broken BEFORE INSERT ON {table}"
        " BEGIN SELECT RAISE(ABORT, 'made-up crash'); END"
    )
    found = desk.run(*LIST)
    assert found.code == 1 and "made-up crash" in found.err
    assert desk.stored() == ([], []) and desk.sql("SELECT * FROM owed_signals") == []
    desk.sql("DROP TRIGGER broken")
    assert desk.run(*LIST).code == 0
    assert len(desk.items()) == 1 and desk.cursor() == [key_of(on(1))]


@pytest.mark.parametrize("command", [LIST, ASK])
def test_a_second_run_changes_nothing(desk, command):
    desk.opened()
    desk.record(pack(on(3), trigger("armed")), pack(on(4), trigger("hit")))
    desk.run(*command, at=on(10))
    before = desk.stored()
    assert desk.run(*command).code == 0
    assert desk.stored() == before


# --- what ends an item ------------------------------------------------------------------------


def test_an_executed_trigger_is_done_although_its_definition_is_another(desk):
    desk.opened()
    desk.write("owed:1", at=on(2))
    desk.record(pack(on(3), trigger("armed", status="executed")))
    found = desk.run(*LIST, at=on(3))
    assert desk.states() == [("ended", "done", f"pack:{key_of(on(3))}")]
    assert "item 1 ended: done\n" in found.out and "open items: 0\n" in found.out


def test_an_executed_row_that_cannot_be_read_ends_nothing_and_a_write_still_does(desk):
    desk.opened()
    desk.record(pack(on(3), trigger("armed", status="executed", rule=None)))
    desk.run(*LIST, at=on(3))
    assert desk.states() == [STILL_OPEN]
    desk.write("owed:1", at=on(4))
    desk.record(pack(on(5), trigger("armed", status="executed", rule=None)))
    desk.run(*LIST, at=on(5))
    assert desk.states() == [("ended", "changed", "write:1")]


@pytest.mark.parametrize("other", [{"rule": "IF another"}, {"action": "another"}, {"tier": "one"}])
def test_another_definition_ends_an_item_as_changed(desk, other):
    desk.opened()
    desk.record(pack(on(3), trigger("hit", **other)))
    desk.run(*LIST, at=on(3))
    assert desk.states() == [("ended", "changed", f"pack:{key_of(on(3))}")]


def test_a_new_definition_that_becomes_hit_opens_its_own_item(desk):
    desk.opened(pack(on(3), trigger("armed")), pack(on(4), trigger("hit", rule="IF another")))
    assert [item["outcome"] for item in desk.items()] == ["changed", None]


ENDS_NOTHING = {
    "a faded hit": [trigger("armed")],
    "a missing row": [],
    "a row that occurs twice": [trigger("armed", rule="IF another")] * 2,
    "a row without a rule": [trigger("hit", rule=None)],
    "a row without a status": [trigger("hit", status=None)],
}


@pytest.mark.parametrize("name", ENDS_NOTHING)
def test_an_unclear_row_ends_nothing(desk, name):
    desk.opened()
    desk.record(pack(on(3), *ENDS_NOTHING[name]))
    desk.run(*LIST, at=on(3))
    assert desk.states() == [STILL_OPEN]


def test_only_a_newer_pack_ends_an_item(desk):
    desk.record(pack(on(1), alerts=[alert()]))
    desk.run(*LIST)
    ic.store_cached_pack(pack(on(3), alerts=[alert()]), now=on(3))
    assert desk.run("add", "--alert", "Hidden alert", at=on(3)).code == 0
    desk.record(
        pack(on(2), alerts=[alert(threshold="8")]), pack(on(3), alerts=[alert(threshold="8")])
    )
    desk.run(*LIST)
    assert desk.states() == [STILL_OPEN]
    desk.record(pack(on(4), alerts=[alert(threshold=None)]))
    desk.run(*LIST)
    assert desk.states() == [STILL_OPEN]
    desk.record(pack(on(5), alerts=[alert(threshold="9")]))
    desk.run(*LIST)
    assert desk.states() == [("ended", "changed", f"pack:{key_of(on(5))}")]


def test_an_applied_write_that_carries_the_item_ends_it_without_a_new_pack(desk):
    desk.opened()
    desk.write("owed:1", at=on(3))
    desk.run(*LIST, at=on(3))
    assert desk.states() == [("ended", "changed", "write:1")]


@pytest.mark.parametrize(
    "write",
    [
        {"status": "pending"},
        {"status": "unknown"},
        {"status": "failed"},
        {"reverted_by": 1},
        {"action": "REVERT_UPDATE_TRIGGER"},
        {"source_ref": "owed:11"},
        {"source_ref": "room"},
        {"source_ref": None},
    ],
)
def test_other_writes_end_nothing(desk, write):
    desk.opened()
    desk.write(**{"source_ref": "owed:1", "at": on(2), **write})
    desk.record(pack(on(3), trigger("hit")))
    desk.run(*LIST, at=on(3))
    assert desk.states() == [STILL_OPEN]


def test_a_hit_after_the_write_opens_the_next_item_also_when_it_is_read_late(desk):
    desk.opened()
    desk.write("owed:1", at=on(2, 20))
    desk.record(pack(on(3), trigger("armed")), pack(on(4), trigger("hit")))
    desk.run(*LIST, at=on(4))
    assert desk.states() == [("ended", "changed", "write:1"), STILL_OPEN]


def test_he_ends_an_item_once_and_for_all(desk):
    desk.opened()
    assert desk.run("drop", "1").out == "item 1 ended: dropped\n"
    assert desk.states() == [("ended", "dropped", "owner")]
    before = desk.stored()
    for argv in (("done", "1"), ("drop", "1"), ("cannot", "1")):
        found = desk.run(*argv)
        assert (found.code, found.out) == (1, "") and "item 1 has ended (dropped)" in found.err
    desk.record(pack(on(3), trigger("hit", status="executed")))
    desk.run(*LIST, at=on(3))
    assert desk.items() == before[0]


@pytest.mark.parametrize("ident", ["0", "2", str(2**70)])
@pytest.mark.parametrize("command", ["done", "drop", "cannot"])
def test_a_number_no_item_has_is_refused(desk, command, ident):
    desk.opened()
    found = desk.run(command, ident)
    assert (found.code, found.out) == (1, "") and f"there is no item {ident};" in found.err
    assert desk.states() == [STILL_OPEN]


def test_the_store_refuses_any_other_change_of_state(desk):
    desk.opened()
    desk.run("done", "1")
    for change in (
        "state = 'open', outcome = NULL, ended_at = NULL, ended_by = NULL",
        "outcome = 'dropped'",
        "asks = 1",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="an ended item does not change"):
            desk.sql(f"UPDATE owed_items SET {change}")
    with pytest.raises(sqlite3.IntegrityError, match="a new item is open"):
        desk.sql(
            "INSERT INTO owed_items (kind, key_scheme, item_key, definition, pack_ts, opened_at,"
            " ask_on, state, outcome, ended_at, ended_by) VALUES ('alert', 'id', '1', '{}', 'then',"
            " 'then', '2026-06-01', 'ended', 'done', 'then', 'owner')"
        )


# --- from names to ids ------------------------------------------------------------------------


def test_an_open_item_takes_the_id_of_the_one_row_with_its_definition(desk):
    desk.opened()
    desk.sql("UPDATE owed_items SET asks = 1")
    desk.record(pack(on(3), trigger("hit", ident=41), trigger(ident=42, rule="IF another")))
    desk.run(*LIST, at=on(3))
    (item,) = desk.items()
    assert (item["key_scheme"], item["item_key"], item["state"]) == ("id", '"41"', "open")
    # The same hit goes on: it is not a new one.
    assert (item["name"], item["asks"]) == ("Hidden order", 1)


def test_an_item_with_no_single_row_for_it_stays_as_it_is(desk):
    desk.opened()
    desk.record(pack(on(3), trigger("hit", ident=41), trigger("hit", ident=42)))
    desk.run(*LIST, at=on(3))
    (item,) = desk.items()
    assert (item["key_scheme"], item["state"]) == ("name", "open")


def test_two_items_with_one_definition_do_not_share_the_one_row_that_is_left(desk):
    twins = ("One order", "Two order")
    desk.record(pack(on(1), *(trigger("hit", name) for name in twins)))
    desk.run(*LIST)
    desk.record(pack(on(2), trigger("hit", ident=41)))
    assert desk.run(*LIST, at=on(2)).code == 0
    assert [item["key_scheme"] for item in desk.items()] == ["name", "name"]


def test_an_item_does_not_take_an_id_that_another_open_item_has(desk):
    desk.opened(pack(on(3), trigger("armed", ident=41), trigger("armed", ident=42)))
    desk.record(pack(on(4), trigger("hit", ident=41), trigger("armed", ident=42)))
    desk.run(*LIST, at=on(4))
    desk.record(pack(on(5), trigger("hit", ident=41)))
    assert desk.run(*LIST, at=on(5)).code == 0
    assert [item["item_key"] for item in desk.items()] == ['{"name":"Hidden order"}', '"41"']


def test_an_item_keeps_its_name_while_the_pack_still_has_rows_with_names(desk):
    desk.opened()
    rows = (trigger("hit", ident=41), trigger("armed", "Other order", rule="IF other"))
    desk.record(pack(on(3), *rows))
    desk.run(*LIST, at=on(3))
    assert desk.items()[0]["key_scheme"] == "name"


def test_a_closed_item_is_not_opened_again_by_the_first_pack_with_ids(desk):
    desk.opened()
    desk.run("done", "1")
    desk.record(pack(on(3), trigger("hit", ident=41)))
    desk.run(*LIST, at=on(3))
    assert len(desk.items()) == 1
    desk.record(pack(on(4), trigger("armed", ident=41)), pack(on(5), trigger("hit", ident=41)))
    desk.run(*LIST, at=on(5))
    assert [item["item_key"] for item in desk.items()] == ['{"name":"Hidden order"}', '"41"']


def test_in_the_first_pack_with_ids_a_row_that_was_armed_opens_and_an_unclear_one_does_not(desk):
    desk.record(pack(on(1), trigger("armed"), trigger("armed", "Other order", rule="IF other")))
    desk.run(*LIST)
    rows = (trigger("hit", ident=41), trigger("hit", ident=42, rule="IF changed"))
    desk.record(pack(on(2), *rows))
    desk.run(*LIST, at=on(2))
    assert [item["item_key"] for item in desk.items()] == ['"41"']


def test_a_new_trigger_with_an_id_that_is_hit_at_once_opens_an_item(desk):
    desk.record(pack(on(1), trigger("armed", ident=41)))
    desk.run(*LIST)
    desk.record(pack(on(2), trigger("hit", ident=42)))
    desk.run(*LIST, at=on(2))
    assert [item["item_key"] for item in desk.items()] == ['"42"']


def test_the_name_of_a_trigger_with_an_id_comes_from_the_cached_pack(desk):
    the_pack = pack(on(1), trigger("hit", "Odd\nname", 41), trigger("hit", "Gone", 42))
    desk.record(the_pack)
    ic.store_cached_pack({**the_pack, "triggers": the_pack["triggers"][:1]}, now=on(1))
    out = desk.run("list", "--titles").out
    assert [item["name"] for item in desk.items()] == ["Odd\\nname", None]
    assert 'trigger "Odd\\nname"\n' in out and "trigger with the id 42\n" in out


# --- an alert he names ------------------------------------------------------------------------


def test_add_opens_an_item_for_the_one_alert_with_that_name(desk):
    rows = [alert(), alert("Hidden alert two")]
    ic.store_cached_pack(pack(on(1), alerts=rows), now=on(1))
    found = desk.run("add", "--alert", "hidden ALERT", at=on(3))
    assert (found.code, found.out) == (0, "item 1 is open; not asked about before 2026-06-06\n")
    (item,) = desk.items()
    assert (item["kind"], item["name"], item["pack_ts"]) == (
        "alert",
        "Hidden alert",
        key_of(on(1)),
    )
    again = desk.run("add", "--alert", "Hidden alert")
    assert again.code == 1 and "already has the open item 1;" in again.err
    # The pack has ids now, the item is still kept by its name.
    ic.store_cached_pack(pack(on(3), alerts=[alert(ident=7)]), now=on(3))
    assert "already has the open item 1;" in desk.run("add", "--alert", "Hidden alert").err
    assert len(desk.items()) == 1
    desk.run("done", "1")
    assert desk.run("add", "--alert", "Hidden alert").code == 0


@pytest.mark.parametrize(
    ("rows", "why"),
    [
        ([alert("Hidden alert two")], "no alerts in the cached pack"),
        ([alert(ident=1), alert(ident=2)], "2 alerts in the cached pack"),
        ([alert(), alert()], "2 alerts in the cached pack"),
        ([alert(ident=1), alert("Other", ident=1)], "cannot be read"),
        ([alert(threshold="words")], "cannot be read"),
        ([alert(condition=None)], "cannot be read"),
        (None, "no readable pack"),
    ],
)
def test_add_refuses_all_but_one_readable_match(desk, rows, why):
    if rows is not None:
        ic.store_cached_pack(pack(on(1), alerts=rows), now=on(1))
    found = desk.run("add", "--alert", "Hidden alert")
    assert (found.code, found.out) == (1, "") and why in found.err
    assert len(found.err.splitlines()) == 1 and desk.items() == []


# --- asking -----------------------------------------------------------------------------------


def test_an_item_is_asked_about_three_local_days_after_its_pack(desk):
    # 02:00 UTC on the 3rd is still the 2nd in New York.
    desk.record(pack(on(3, 2), trigger("hit")))
    assert desk.run(*ASK, at=on(3, 2)).out == "nothing to ask\n"
    assert desk.items()[0]["ask_on"] == "2026-06-05"
    assert desk.run(*ASK, at=on(5, 3)).out == "nothing to ask\n"  # the 4th, 23:00
    assert desk.items()[0]["asks"] == 0
    assert "item 1: " in desk.run(*ASK, at=on(5, 5)).out
    assert desk.items()[0]["asks"] == 1


def test_the_question_holds_everything_that_is_due(desk):
    ic.store_cached_pack(pack(on(1), alerts=[alert()]), now=on(1))
    desk.run("add", "--alert", "Hidden alert")
    desk.record(pack(on(2), trigger("hit")))
    found = desk.run(*ASK, at=on(6))
    assert found.code == 0
    assert found.out.splitlines() == [
        "Did you act on these, can you not, or are they no longer relevant?",
        'item 1: alert "Hidden alert", you asked to be reminded',
        "    ZZSYN below 10",
        'item 2: trigger "Hidden order", hit in the pack of 2026-06-02',
        "    rule: IF hidden rung fills",
        "    action: hidden starter",
        "record each answer: hub owed done ID | hub owed cannot ID [--reason TEXT]"
        " [--until DATE] | hub owed drop ID",
    ]


def test_a_second_ask_on_the_same_day_prints_the_same_and_counts_once(desk):
    desk.opened()
    desk.sql("UPDATE owed_items SET asks = 2")
    first = desk.run(*ASK, at=on(5))
    # Due since today too, but not part of today's question.
    desk.sql(
        "INSERT INTO owed_items (kind, key_scheme, item_key, definition, name, pack_ts, opened_at,"
        " ask_on) SELECT kind, 'id', '9', definition, 'Later', pack_ts, opened_at, ask_on"
        " FROM owed_items WHERE id = 1"
    )
    second = desk.run(*ASK, at=on(5, 22))
    assert "item 1: " in first.out and second.out == first.out
    assert [item["asks"] for item in desk.items()] == [3, 0]
    desk.run("cannot", "1")
    assert desk.run(*ASK).out == "nothing to ask\n"


def test_the_ask_is_stored_before_it_is_printed(desk):
    desk.opened()
    conn = store.connect(desk.db)

    def show(line):
        assert desk.items()[0]["asks"] == 1
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        owed.ask(conn, now=on(5), show=show)
    conn.close()
    assert "item 1: " in desk.run(*ASK, at=on(5)).out
    assert desk.items()[0]["asks"] == 1


def test_a_new_question_comes_after_seven_days_at_the_earliest(desk):
    desk.opened()
    desk.run(*ASK, at=on(5))
    ic.store_cached_pack(pack(on(1), alerts=[alert()]), now=on(1))
    desk.run("add", "--alert", "Hidden alert")  # due on the 8th
    desk.run("done", "1")  # the last question counts also when its item has ended
    found = desk.run(*ASK, at=on(11))
    assert found.code == 0
    assert found.out == (
        "nothing to ask: the last question was on 2026-06-05, the next can come on 2026-06-12\n"
    )
    assert desk.items()[1]["asks"] == 0
    assert "item 2: " in desk.run(*ASK, at=on(12)).out
    assert desk.items()[1]["asks"] == 1


def test_after_three_asks_an_item_is_listed_and_not_asked_about(desk):
    desk.opened()
    for day in (5, 12, 19):
        assert "item 1: " in desk.run(*ASK, at=on(day)).out
    assert desk.run(*ASK, at=on(26)).out == "nothing to ask\n"
    assert desk.items()[0]["asks"] == 3 and desk.states() == [STILL_OPEN]
    assert "item 1: trigger, open since 2026-06-02, quiet after 3 asks\n" in desk.run(*LIST).out
    assert desk.status() == ["owed: 1 open, 0 due, 1 quiet, 0 packs not read"]


# --- he cannot --------------------------------------------------------------------------------


def test_cannot_keeps_the_item_and_moves_the_next_ask(desk):
    desk.opened()
    desk.sql("UPDATE owed_items SET asks = 2")
    found = desk.run("cannot", "1", "--reason", "Hidden reason", at=on(5))
    assert found.code == 0
    (item,) = desk.items()
    assert (item["state"], item["asks"], item["ask_on"]) == ("open", 0, "2026-06-12")
    assert (item["cannot_at"], item["cannot_reason"]) == (key_of(on(5)), "Hidden reason")
    assert found.out.splitlines() == [
        "item 1 stays open; not asked about before 2026-06-12",
        "to change it, settle how with him, fill in what stands in <>, then run one of these:",
        "    hub ic trigger update 'Hidden order' --rule <RULE> --action <ACTION>"
        " --source-ref owed:1",
        "    hub ic trigger retire 'Hidden order' --source-ref owed:1",
    ]
    desk.run("cannot", "1", "--until", "2026-06-06")
    (item,) = desk.items()
    assert (item["ask_on"], item["cannot_reason"]) == ("2026-06-06", None)
    assert "item 1: " in desk.run(*ASK, at=on(6)).out


def test_the_commands_for_an_alert_leave_the_level_blank(desk):
    rows = [alert("It's hidden"), alert("Zone", condition="entry_zone", threshold=None)]
    ic.store_cached_pack(pack(on(1), alerts=rows), now=on(1))
    desk.run("add", "--alert", "It's hidden")
    desk.run("add", "--alert", "Zone")
    name = "'It'\"'\"'s hidden'"
    assert desk.run("cannot", "1").out.splitlines()[2:] == [
        f"    hub ic alert modify {name} --threshold <LEVEL> --source-ref owed:1",
        f"    hub ic alert modify {name} --inactive --source-ref owed:1",
        "each of them needs his yes, then --yes",
    ]
    assert desk.run("cannot", "2").out.splitlines()[2:] == [
        "    hub ic alert modify Zone --inactive --source-ref owed:2",
        "each of them needs his yes, then --yes",
    ]


def test_the_commands_for_a_trigger_with_an_id_use_the_id(desk):
    desk.record(pack(on(1), trigger("hit", ident=41)))
    desk.run(*LIST)
    assert "    hub ic trigger retire --id 41 --source-ref owed:1\n" in desk.run("cannot", "1").out


def printed_commands(out):
    """The printed commands as ``hub`` parses them, with every placeholder filled in."""
    lines = [line.strip() for line in out.splitlines() if line.startswith("    hub ic ")]
    parsed = []
    for line in lines:
        filled = line.replace("<LEVEL>", "5").replace("<RULE>", "r").replace("<ACTION>", "a")
        program, *argv = shlex.split(filled)
        assert program == "hub"
        parsed.append(build_parser().parse_args(argv))
    return parsed


@pytest.mark.parametrize(
    "name", ["Plain", 'It\'s "$HOME" `x` \\ <y>', "-dash first", "-5", "--yes", "--threshold=3"]
)
def test_the_printed_commands_name_the_right_thing_when_they_are_parsed(desk, name):
    ic.store_cached_pack(pack(on(1), alerts=[alert(name)]), now=on(1))
    assert desk.run("add", f"--alert={name}").code == 0
    desk.record(pack(on(1), trigger("hit", name)))
    desk.run(*LIST)
    level, off = printed_commands(desk.run("cannot", "1").out)
    assert (level.handler, level.name, level.threshold) == (cmd_ic_alert_modify, name, "5")
    assert (off.handler, off.name, off.is_active) == (cmd_ic_alert_modify, name, False)
    update, retire = printed_commands(desk.run("cannot", "2").out)
    assert (update.handler, update.name, update.id) == (cmd_ic_trigger_update, name, None)
    assert (update.rule, update.action) == ("r", "a")
    assert (retire.handler, retire.name, retire.id) == (cmd_ic_trigger_retire, name, None)
    assert [one.source_ref for one in (level, off, update, retire)] == ["owed:1"] * 2 + [
        "owed:2"
    ] * 2
    assert not any(one.yes for one in (level, off, update, retire))


@pytest.mark.parametrize("ident", [41, "-7", "--yes", "a b"])
def test_the_printed_commands_give_the_right_id_when_they_are_parsed(desk, ident):
    desk.record(pack(on(1), trigger("hit", ident=ident)))
    desk.run(*LIST)
    commands = printed_commands(desk.run("cannot", "1").out)
    assert [(one.name, one.id, one.yes) for one in commands] == [(None, str(ident), False)] * 2


@pytest.mark.parametrize("name", ["Two\nlines", "Bell\x07", "Turned \u202eround"])
def test_a_name_that_cannot_be_printed_gives_no_command(desk, name):
    ic.store_cached_pack(pack(on(1), alerts=[alert(name)]), now=on(1))
    desk.run("add", "--alert", name)
    desk.record(pack(on(1), trigger("hit", name), trigger("hit", ident=name)))
    desk.run(*LIST)
    for ident in ("1", "2", "3"):
        found = desk.run("cannot", ident)
        assert found.code == 0
        assert found.out.splitlines() == [
            f"item {ident} stays open; not asked about before 2026-06-08",
            "its name or id cannot be printed as a command: look it up in the app, and put"
            f" --source-ref owed:{ident} on the hub ic command",
        ]


@pytest.mark.parametrize("until", ["2026-06-02", "2026-06-01"])
def test_cannot_needs_a_day_after_today(desk, until):
    desk.opened()
    before = desk.stored()
    found = desk.run("cannot", "1", "--until", until)
    assert (found.code, found.out) == (1, "") and "after today" in found.err
    assert desk.stored() == before


# --- what is printed --------------------------------------------------------------------------

HIDDEN = re.compile("hidden|zzsyn", re.IGNORECASE)


def test_the_list_and_session_open_show_no_text_without_titles(desk):
    ic.store_cached_pack(pack(on(1), alerts=[alert()]), now=on(1))
    desk.run("add", "--alert", "Hidden alert")
    desk.record(pack(on(1), trigger("hit")))
    first = desk.run(*LIST).out
    assert "packs read: 1, items opened: 1\n" in first
    desk.run("cannot", "2", "--reason", "Hidden\nreason")
    plain = desk.run(*LIST).out
    assert not HIDDEN.search(first + plain + "".join(desk.status()))
    assert plain.splitlines() == [
        "open items: 2",
        "item 1: alert, open since 2026-06-01, not asked about before 2026-06-04",
        "item 2: trigger, open since 2026-06-01, not asked about before 2026-06-08",
        "    you could not act on 2026-06-01",
    ]
    assert desk.run("list", "--titles").out.splitlines() == [
        "open items: 2",
        "item 1: alert, open since 2026-06-01, not asked about before 2026-06-04",
        '    alert "Hidden alert"',
        "    ZZSYN below 10",
        "item 2: trigger, open since 2026-06-01, not asked about before 2026-06-08",
        "    you could not act on 2026-06-01",
        '    trigger "Hidden order"',
        "    rule: IF hidden rung fills",
        "    action: hidden starter",
        "    reason: Hidden\\nreason",
    ]


def test_the_counts_for_session_open(desk):
    assert desk.status() == ["owed: 0 open, 0 due, 0 quiet, 0 packs not read"]
    desk.record(pack(on(1), trigger("armed")), pack(on(2), trigger("hit")))
    unread = "owed: 0 open, 0 due, 0 quiet, 1 packs not read (run hub owed ask)"
    assert desk.status() == [unread]
    desk.run(*LIST, at=on(2))
    desk.record(pack(on(3), trigger("hit")), pack(on(4), trigger("hit")))
    desk.now = on(5)
    assert desk.status() == ["owed: 1 open, 1 due, 0 quiet, 2 packs not read (run hub owed ask)"]


# --- the store and the arguments --------------------------------------------------------------

FORMS = [
    LIST,
    ASK,
    ("add", "--alert", "Hidden alert"),
    ("cannot", "1"),
    ("done", "1"),
    ("drop", "1"),
]


@pytest.mark.parametrize("form", FORMS)
def test_a_missing_or_older_store_is_refused_and_not_changed(desk, tmp_path, form):
    ic.store_cached_pack(pack(on(1), alerts=[alert()]), now=on(1))
    missing = desk.run(*form, "--db", str(tmp_path / "none" / "hub.db"))
    assert (missing.code, missing.out) == (1, "") and "database not found" in missing.err
    assert not (tmp_path / "none").exists()
    old = tmp_path / "old.db"
    conn = store.connect(old)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 18])
    refused = desk.run(*form, "--db", str(old))
    assert (refused.code, refused.out) == (1, "")
    assert "needs 0018; run `hub db migrate`" in refused.err
    assert len(refused.err.splitlines()) == 1 and store.schema_version(conn) == 17
    assert owed.status_lines(conn, desk.now) == []
    conn.close()


@pytest.mark.parametrize(
    "argv",
    [
        ("add",),
        ("cannot",),
        ("cannot", "one"),
        ("cannot", "1", "--until", "20260620"),
        ("cannot", "1", "--until", "soon"),
        ("done",),
        ("drop", "-1"),
    ],
)
def test_wrong_arguments_are_a_usage_error(desk, argv):
    with pytest.raises(SystemExit) as exc:
        desk.run(*argv)
    assert exc.value.code == 2


@pytest.mark.parametrize("form", [LIST, ASK, ("done", "1")])
def test_a_store_that_another_connection_has_locked_is_left_as_it_is(desk, monkeypatch, form):
    desk.opened()
    desk.record(pack(on(3), trigger("armed", status="executed")))
    before, connect = desk.stored(), store.connect

    def impatient(path):
        conn = connect(path)
        conn.execute("PRAGMA busy_timeout = 10")
        return conn

    monkeypatch.setattr(store, "connect", impatient)
    other = sqlite3.connect(desk.db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        found = desk.run(*form, at=on(10))
        assert (found.code, found.out) == (1, "")
        assert found.err == f"hub owed {form[0]}: database is locked\n"
        assert desk.stored() == before
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert desk.run(*form).code == 0


def test_the_migration_keeps_the_rows_of_the_version_before_it(tmp_path):
    db = tmp_path / "hub.db"
    conn = store.connect(db)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 18])
    observations.record_generation(conn, pack(on(1), trigger("hit"), alerts=[alert()]))
    conn.execute("INSERT INTO briefs (body) VALUES ('made-up brief')")
    conn.execute(
        "INSERT INTO ic_writes (action, target, method, path) VALUES ('A', 'x', 'PUT', '/x')"
    )
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name <> 'schema_version'"
        )
    ]

    def rows():
        return {t: [tuple(row) for row in conn.execute(f"SELECT * FROM {t}")] for t in tables}

    before = rows()
    assert store.migrate(conn) == ["0018_owed.sql"]
    assert rows() == before and len(before["pack_observations"]) == 2
    assert conn.execute("SELECT COUNT(*) FROM owed_items").fetchone()[0] == 0
    assert owed.take_in(conn, on(1), UTC).opened == [1]
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    made = store.backup(db, tmp_path / "backups", now=on(1))
    checks = restore.restore_check(made.path, db)
    assert {check.status for check in checks} == {restore.PASS}
    assert "rows: owed_items" in {check.name for check in checks}


def test_the_migration_works_on_an_empty_store(tmp_path):
    conn = store.connect(tmp_path / "hub.db")
    assert store.migrate(conn)[-1] == "0018_owed.sql"
    assert owed.status_lines(conn, D1, UTC) == ["owed: 0 open, 0 due, 0 quiet, 0 packs not read"]
    conn.close()


def test_the_numbers_are_the_proposed_ones():
    assert (owed.FIRST_ASK_DAYS, owed.ASK_EVERY_DAYS, owed.QUIET_AFTER_ASKS) == (3, 7, 3)
    assert date(2026, 6, 1) + timedelta(days=owed.CANNOT_DAYS) == date(2026, 6, 8)


def test_a_definition_is_stored_as_the_packs_record_it(desk):
    desk.opened()
    assert json.loads(desk.items()[0]["definition"]) == {
        "rule": "IF hidden rung fills",
        "action": "hidden starter",
        "tier": None,
        "status": "active",
    }
