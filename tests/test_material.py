"""``hub material``. Every symbol, text, call and price is made up; nothing asks the network."""

import json
import subprocess
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from hub import bars, ic, material, model_call, producers, store, wake
from hub.cli import main
from hub.producers import mv_analyst, week_ahead
from hub.producers.common import (
    ProducerReport,
    candidate_evidence,
    candidate_evidence_identity,
    keyed_candidates,
)

NOW = datetime(2026, 6, 12, 21, 0, tzinfo=UTC)  # a Friday, after the New York close
SESSIONS = [date(2026, 6, d) for d in (8, 9, 10, 11, 12)]
WEEKLY = "weekly analysis (ledger/calls.md)"
PODCASTS = "podcasts (index/calls.md)"
TITLES = ["Thesis", "Last changes", "Levels", "Recent firings", "Open points"]
CLOSING = "Nothing here is a suggestion. A level is set only by you, with `hub ic`."
UNKNOWN_SYMBOL = "Nothing is known about ZQX in what could be read."


# --- made-up sources ------------------------------------------------------------------------


def item(symbol="ZQX", watchlist="Made-up list", target=None, thesis=None, **extra):
    return {
        "symbol": symbol,
        "watchlist": watchlist,
        "target_price": target,
        "entry_zones": None,
        "thesis": thesis,
        **extra,
    }


def alert(symbol="ZQX", ident=7, condition="below", threshold="90"):
    return {
        "id": ident,
        "name": f"Alert {ident}",
        "symbol": symbol,
        "condition_type": condition,
        "threshold_value": threshold,
    }


def fired(at="2026-06-11T15:00:00Z", symbol="ZQX", ident=7, name="Made-up alert"):
    return {"alert_id": ident, "alert_name": name, "symbol": symbol, "triggered_at": at}


def pack(*items, **sections):
    return {
        "schema_version": "1.7",
        "advisor_actions_version": "1.6",
        "generated_at": "2026-06-12T20:00:00Z",
        "positions": [],
        "active_alerts": [],
        "recent_triggers": [],
        "watchlist_targets": list(items),
        **sections,
    }


def chart(*prices):
    days = SESSIONS[-len(prices) :]
    result = {
        "meta": {"symbol": "ZQX", "exchangeTimezoneName": "America/New_York"},
        "timestamp": [
            int(datetime(d.year, d.month, d.day, 13, 30, tzinfo=UTC).timestamp()) for d in days
        ],
        "indicators": {"quote": [{"close": list(prices)}]},
    }
    return json.dumps({"chart": {"result": [result], "error": None}})


def view(title="Made-up view", ident="made-up", watching="ZQX", claim="A made-up claim.", more=()):
    lines = [f"### {title}", f"Id: {ident}", "Weight: standing", f"Watching: {watching}"]
    return "\n".join([*lines, f"Claim: {claim}", *more, ""])


def weekly(*rows):
    head = "| Made | Call | Resolves by | Status | Resolution |\n|---|---|---|---|---|\n"
    return "# Made-up ledger\n\n" + head + "".join(f"| {row} |\n" for row in rows)


def podcasts(*dated, undated=(), overdue="None."):
    head = "| Resolves by | Guest | Call | Made | Where it stands |\n|---|---|---|---|---|\n"
    text = f"## Overdue\n\n{overdue}\n\n## Open, with a resolution date\n\n" + head
    text += "".join(f"| {row} |\n" for row in dated)
    text += "\n## Open, with no resolution date\n\n| Guest | Call | Made | Where it stands |\n"
    return text + "|---|---|---|---|\n" + "".join(f"| {row} |\n" for row in undated)


class World:
    """An instance folder, the two producers' folders and a price source, all made up."""

    def __init__(self, root, monkeypatch, capsys):
        self.root = root
        self.capsys = capsys
        self.asked = []
        self.answer = None
        self.db = root / "data" / "hub.db"
        self.mv, self.wa = root / "mv", root / "wa"
        monkeypatch.chdir(root)
        monkeypatch.setattr(wake, "utc_now", lambda: NOW)
        monkeypatch.setattr(bars, "fetch_text", self.fetch)
        self.pack(pack())
        self.store()
        self.weekly(weekly())
        self.podcasts(podcasts())

    def fetch(self, url):
        self.asked.append(url)
        if self.answer is None:
            raise TimeoutError
        return self.answer

    def pack(self, made):
        ic.store_cached_pack(made, now=NOW)

    def store(self, version=None):
        self.db.unlink(missing_ok=True)
        conn = store.connect(self.db)
        store.migrate(conn, store.load_migrations()[:version])
        conn.close()

    def document(self, body, slug="made-up-doc", kind="thesis", at=None, ref="made-up-session"):
        conn = store.connect(self.db)
        revision = store.insert_document_revision(
            conn, slug=slug, kind=kind, body=body, source_kind="session", source_ref=ref
        )
        conn.execute(
            "UPDATE document_revisions SET created_at = ? WHERE revision = ? AND document_id ="
            " (SELECT id FROM documents WHERE slug = ?)",
            (at or f"2026-05-{revision:02d}T10:00:00.000Z", revision, slug),
        )
        conn.close()

    def write(self, action="UPDATE_WATCHLIST_ITEM", status="applied", **values):
        row = {
            "at": "2026-06-01T10:00:00.000Z",
            "action": action,
            "target": "ZQX (Made-up list)",
            "method": "PUT",
            "path": "/api/v1/watchlists/1/items/2",
            "request": {"notes": "x"},
            "before": {"equity": {"symbol": "ZQX"}},
            "status": status,
            **values,
        }
        row = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in row.items()}
        conn = store.connect(self.db)
        marks = ", ".join("?" * len(row))
        conn.execute(
            f"INSERT INTO ic_writes ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
        )
        conn.close()

    def weekly(self, text):
        (self.wa / "ledger").mkdir(parents=True, exist_ok=True)
        (self.wa / "ledger" / "calls.md").write_text(text, encoding="utf-8")

    def podcasts(self, text):
        (self.mv / "index").mkdir(parents=True, exist_ok=True)
        (self.mv / "index" / "calls.md").write_text(text, encoding="utf-8")

    def run(self, symbol="ZQX"):
        """The exit code and the page."""
        roots = ["--mv-analyst-root", str(self.mv), "--week-ahead-root", str(self.wa)]
        code = main(["material", symbol, *roots])
        out = self.capsys.readouterr()
        assert out.err == ""
        return code, out.out

    def section(self, number, symbol="ZQX"):
        """The exit code and the lines of one section."""
        code, page = self.run(symbol)
        return code, sections(page)[number]


def sections(page):
    """The lines under each heading, by number; 0 is what stands before the first."""
    parts = page.split("\n## ")
    assert [part.split("\n")[0] for part in parts[1:]] == [
        f"{n}. {title}" for n, title in enumerate(TITLES, start=1)
    ]
    found = [[line for line in part.split("\n")[1:] if line] for part in parts]
    assert found[-1][-1] == CLOSING
    return found


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    return World(tmp_path, monkeypatch, capsys)


def fill(world):
    """Something for every section."""
    world.answer = chart(99, 101)
    world.pack(
        pack(
            item(target="100", thesis="First line.\nSecond line."),
            item("ZQXA", target="55", thesis="Another symbol."),
            recent_triggers=[fired(), fired("2026-06-12T09:30:00Z")],
        )
    )
    world.document("Old words, no view.")
    more = ["Confirms when: ZQX rs20 >= 2.50", "Contradicts when: ZQX rs20 <= -4"]
    world.document(view(more=more))
    world.write(request={"thesis": "x", "notes": "x"})
    world.weekly(weekly("2026-06-05 | ZQX holds above 71 | 2026-07-01 | open | -"))
    world.podcasts(podcasts("2026-08-01 | Guest One | The $ZQX trade is over | 2026-06-08 | -"))


# --- 1. the page ----------------------------------------------------------------------------


def test_the_whole_page_in_order(world):
    fill(world)
    code, page = world.run("zqx")
    assert page == (
        """\
pack: age 1h 0m
material on ZQX

## 1. Thesis
watchlists:
watchlist "Made-up list"
  > First line.
  > Second line.
thesis documents:
view "Made-up view" (document "made-up-doc", revised 2026-05-02)
  > Claim: A made-up claim.
  > Watching: ZQX
  > Confirms when: ZQX rs20 >= 2.50
  > Contradicts when: ZQX rs20 <= -4

## 2. Last changes
writes to the app:
  2026-06-01 UPDATE_WATCHLIST_ITEM: notes, thesis
revisions of the documents above:
  "made-up-doc" revision 2, 2026-05-02, session "made-up-session"
  "made-up-doc" revision 1, 2026-05-01, session "made-up-session"

## 3. Levels
symbol: ZQX
latest close: 101 on 2026-06-12
closes only: IC's alerts also look at the day's high and low, so an alert may have fired on a day"""
        """ that is not named here
watchlist item 1 "Made-up list"
  target: 100 (side not stored)
    the level is 1 (1.0%) below the latest close
    last reached by a close: 2026-06-12
    no split in the year of closes

## 4. Recent firings
  2026-06-12 09:30 UTC "Made-up alert"
  2026-06-11 15:00 UTC "Made-up alert"

## 5. Open points
podcasts (index/calls.md) by "Guest One", made 2026-06-08, resolves by 2026-08-01
  > The $ZQX trade is over
weekly analysis (ledger/calls.md), made 2026-06-05, resolves by 2026-07-01
  > ZQX holds above 71
Only calls that write the ticker are found. Company names and the full analyses are not searched.

Nothing here is a suggestion. A level is set only by you, with `hub ic`.
"""
    )
    assert code == 0


def test_the_levels_are_what_hub_levels_prints(world):
    fill(world)
    page = world.run()[1]
    assert main(["levels", "ZQX", "--titles"]) == 0
    age, rest = world.capsys.readouterr().out.split("\n", 1)
    assert page.startswith(age + "\n")
    assert f"\n## 3. Levels\n{rest}\n## 4." in page


# --- 2. nothing is written ------------------------------------------------------------------


def test_nothing_is_written_and_no_script_of_a_producer_runs(world):
    fill(world)
    (world.wa / "beats.md").write_text("made up")
    (world.wa / "scripts").mkdir()
    marker = world.wa / "ran"
    (world.wa / "scripts" / "read_beats.py").write_text(f"open({str(marker)!r}, 'w').close()")

    def files():
        return {
            p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in world.root.rglob("*")
        }

    before = files()
    assert world.run()[0] == 0
    assert files() == before


# --- 3. "none" against "not read" -----------------------------------------------------------


def test_everything_read_and_nothing_known_is_none_everywhere(world):
    code, page = world.run()
    found = sections(page)
    assert code == 0 and "not read" not in page and world.asked == []
    assert found[1] == ["watchlists: none", "thesis documents: none"]
    assert found[2] == ["writes to the app: none", "revisions of the documents above: none"]
    assert found[3][0] == "none"
    assert found[4] == ["none"]
    assert found[5][:2] == [f"{WEEKLY}: none", f"{PODCASTS}: none"]
    assert found[5][-2:] == [UNKNOWN_SYMBOL, CLOSING]


@pytest.mark.parametrize(
    "made",
    [
        lambda w: w.pack(pack(watchlist_theses=[{"symbol": "ZQX", "thesis": "Words."}])),
        lambda w: w.write(),
        lambda w: w.pack(pack(item())),
        lambda w: w.pack(pack(recent_triggers=[fired()])),
        lambda w: w.weekly(weekly("2026-06-05 | ZQX | - | open | -")),
    ],
    ids=["thesis", "write", "item", "firing", "call"],
)
def test_one_thing_known_is_enough_not_to_say_that_nothing_is(world, made):
    made(world)
    assert UNKNOWN_SYMBOL not in world.run()[1]


def test_without_a_pack_every_part_of_it_is_not_read(world):
    fill(world)
    (world.root / "data" / "ic" / ic.PACK_FILE).unlink()
    code, page = world.run()
    found = sections(page)
    reason = "not read: no readable pack in data/ic (run `hub ic pull`)"
    assert code == 1 and page.startswith(f"pack: {reason}\n")
    assert found[1][0] == f"watchlists: {reason}"
    assert found[3] == found[4] == [reason]
    assert "writes to the app:" in found[2] and "  > ZQX holds above 71" in found[5]


@pytest.mark.parametrize("case", ["missing", "no database"])
def test_without_a_store_its_parts_are_not_read(world, case):
    fill(world)
    if case == "missing":
        world.db.unlink()
        reason = "not read: no store at data/hub.db (run `hub db init`)"
    else:
        world.db.write_bytes(b"made up, and no database at all")
        reason = "not read: the store cannot be read: file is not a database"
    code, page = world.run()
    found = sections(page)
    assert code == 1 and world.db.is_file() is (case != "missing")
    assert found[1][-1] == f"thesis documents: {reason}" and found[2] == [reason]
    assert found[1][0] == "watchlists:" and "  target: 100 (side not stored)" in found[3]


def test_a_document_that_cannot_be_read_is_not_none(world):
    conn = store.connect(world.db)
    conn.execute("INSERT INTO documents (slug, kind) VALUES ('made-up-empty', 'thesis')")
    conn.close()
    code, page = world.run()
    found = sections(page)
    reason = 'not read: document "made-up-empty": it has no revision'
    assert code == 1 and found[1][1] == f"thesis documents: {reason}"
    assert found[2][1] == f"revisions of the documents above: {reason}"


@pytest.mark.parametrize("broken", [None, {"a": 1}, "missing"])
@pytest.mark.parametrize(
    ("name", "number"), [("watchlist_targets", 1), ("watchlist_targets", 3), ("recent_triggers", 4)]
)
def test_a_part_of_the_pack_that_is_no_list_is_not_read(world, broken, name, number):
    made = pack(**{name: broken})
    if broken == "missing":
        del made[name]
    world.pack(made)
    code, lines = world.section(number)
    reason = f"not read: the pack's {name} is missing or not a list"
    assert code == 1 and any(line.endswith(reason) for line in lines)
    assert "none" not in lines and "watchlists: none" not in lines


def test_a_thesis_that_is_no_text_is_not_read(world):
    world.pack(pack(item(thesis=["odd"])))
    code, lines = world.section(1)
    reason = "a row of the pack's watchlist_targets has no readable thesis"
    assert (code, lines[0]) == (1, f"watchlists: not read: {reason}")


@pytest.mark.parametrize(
    ("break_it", "source", "reason"),
    [
        (lambda w: (w.wa / "ledger" / "calls.md").unlink(), WEEKLY, "ledger/calls.md is missing"),
        (lambda w: w.wa.rename(w.root / "gone"), WEEKLY, "the week-ahead folder is missing"),
        (lambda w: w.weekly("# ZQX\n"), WEEKLY, "ledger/calls.md has no table of calls"),
        (lambda w: w.weekly(""), WEEKLY, "ledger/calls.md has no table of calls"),
        (lambda w: (w.mv / "index" / "calls.md").unlink(), PODCASTS, "index/calls.md is missing"),
        (lambda w: w.mv.rename(w.root / "gone"), PODCASTS, "the mv-analyst folder is missing"),
        (lambda w: w.podcasts("# ZQX\n"), PODCASTS, 'index/calls.md has no section "Overdue"'),
    ],
    ids=["ledger", "week-ahead", "no table", "empty", "index", "mv-analyst", "no section"],
)
def test_a_source_of_calls_that_is_not_there_is_not_read(world, break_it, source, reason):
    break_it(world)
    code, lines = world.section(5)
    other = PODCASTS if source == WEEKLY else WEEKLY
    assert code == 1
    assert f"{source}: not read: {reason}" in lines and f"{source}: none" not in lines
    assert f"{other}: none" in lines


def test_a_source_of_calls_that_fails_while_it_is_read_is_not_read(world, monkeypatch):
    def fail(root):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(week_ahead, "open_calls", fail)
    code, lines = world.section(5)
    assert (code, lines[0]) == (1, f"{WEEKLY}: not read: Permission denied")


OTHER_TABLE = "\n| Week | Note | Where | State |\n|---|:--|---|---|\n| first | - | - | - |\n"
ODD_ROWS = {
    "a bar in the call": weekly("2026-06-05 | ZQX over 5 | or under 4 | 2026-07-01 | open | -"),
    "too few cells": weekly("2026-06-05 | ZQX over 5"),
    "no date": weekly("soon | ZQX over 5 | later | open | -"),
    "after the table": weekly() + "\n| 2026-06-05 | ZQX over 5 | 2026-07-01 | open | - |\n",
    "after the table, no date": weekly() + "\n| soon | ZQX over 5 | later | open | - |\n\nEnd.\n",
    "after the table, no date, too few cells": weekly() + "\n| soon | ZQX over 5 |\n\nEnd.\n",
    "at the end of the file": weekly() + "\n| soon | ZQX over 5 | later | open | - |",
    "before a row of empty cells": weekly() + "\n| soon | ZQX | later | open | - |\n| | | | | |\n",
    "before a rule": weekly() + "\n| soon | ZQX over 5 | later | open | - |\n---\n",
    "after another table": weekly() + OTHER_TABLE + "\n| soon | ZQX | later | open | - |\n",
    "in another table, with a date": weekly() + OTHER_TABLE + "| 2026-06-05 | ZQX | - | open |\n",
}


@pytest.mark.parametrize("text", ODD_ROWS.values(), ids=ODD_ROWS)
def test_a_row_of_the_ledger_that_cannot_be_read_is_not_none(world, text):
    world.weekly(text)
    code, lines = world.section(5)
    assert (code, lines[0]) == (
        1,
        f"{WEEKLY}: not read: rows that contain it and cannot be read: 1",
    )
    world.weekly(text.replace("ZQX", "ZQXA"))
    code, lines = world.section(5)
    assert (code, lines[0]) == (0, f"{WEEKLY}: none")


@pytest.mark.parametrize(
    "text",
    [
        podcasts("2026-08-01 | Guest One | ZQX over 5 | or under 4 | 2026-06-08 | -"),
        podcasts("2026-08-01 | Guest One | ZQX over 5"),
        podcasts(undated=["Guest One | ZQX over 5"]),
    ],
    ids=["a bar in the call", "too few cells", "too few cells, undated"],
)
def test_a_row_of_the_podcast_index_that_cannot_be_read_is_not_none(world, text):
    world.podcasts(text)
    code, lines = world.section(5)
    reason = "not read: rows that contain it and cannot be read: 1"
    assert (code, lines[1]) == (1, f"{PODCASTS}: {reason}")


@pytest.mark.parametrize(
    "row",
    ["2026-06-05 | ZQX over 5 | 2026-07-01 | hit | a", "soon | ZQX over 5 | - | miss | -"],
)
def test_a_resolved_call_is_no_open_point(world, row):
    world.weekly(weekly(row) + f"\n| 2026-06-05 | ZQX | - | hit | {row[:4]} |\n")
    code, lines = world.section(5)
    assert (code, lines[0]) == (0, f"{WEEKLY}: none")


@pytest.mark.parametrize(
    "after",
    [
        "\n| soon | ZQX over 5 | later | hit | - |\n",
        OTHER_TABLE.replace("Note", "ZQX"),
        OTHER_TABLE + "| second | ZQX over 5 | - | open |\n| ZQX |\n",
        "\n| Week | ZQX\n|---|---\n| first | ZQX\n",
    ],
    ids=["resolved, no date", "another header", "rows of another table", "no closing bars"],
)
def test_a_line_after_the_table_that_is_no_open_call_leaves_none(world, after):
    world.weekly(weekly() + after)
    code, lines = world.section(5)
    assert (code, lines[0]) == (0, f"{WEEKLY}: none")


def test_a_second_table_of_calls_is_read_and_a_stray_row_is_no_candidate(world):
    second = weekly("2026-06-05 | ZQX over 5 | 2026-07-01 | open | -")
    world.weekly(weekly() + OTHER_TABLE + "\n| soon | ZQX | - | open | - |\n\n" + second)
    (found,) = producers.week_ahead_candidates(world.wa).candidates
    assert (found.source_id, found.call.text) == ("2026-06-05 ZQX over 5", "ZQX over 5")


# --- 4. which texts name the symbol ---------------------------------------------------------


@pytest.mark.parametrize(
    ("symbol", "text", "found"),
    [
        ("ZQX", "ZQX", True),
        ("ZQX", "Long ZQX.", True),
        ("ZQX", "ZQX's (ZQX) _ZQX_", True),
        ("ZQX", "a ZQX-led move", True),
        ("ZQX", "$ZQX", True),
        ("ZQX", "ZQXA", False),
        ("ZQX", "AZQX", False),
        ("ZQX", "zqx or Zqx or $zqx", False),
        ("ZQX", "ZQX-B", False),
        ("ZQX", "ZQX.TO", False),
        ("ZQX", "ZQX=F", False),
        ("ZQX", "QQ.ZQX", False),
        ("ZQX", "ZQX-B and ZQX", True),
        ("A", "$A is up", True),
        ("A", "A is up", False),
        ("A", "$AB is up", False),
        ("IT", "IT is up", False),
        ("IT", "up: $IT.", True),
        ("ZQX-B", "ZQX.B", True),
        ("ZQX.B", "ZQX-B", True),
        ("ZQX-B", "ZQX-B", True),
        ("ZQX-B", "ZQX", False),
        ("ZQX-B", "ZQXAB", False),
        ("ZQX-B", "ZQX-BA", False),
    ],
)
def test_a_call_names_the_symbol(world, symbol, text, found):
    world.weekly(weekly(f"2026-06-05 | {text} | - | open | -"))
    code, lines = world.section(5, symbol)
    assert code == 0 and (f"  > {text}" in lines) is found
    assert (f"{WEEKLY}: none" in lines) is not found


def test_the_guest_is_not_searched(world):
    world.podcasts(podcasts(undated=["ZQX Capital | Rates fall | 2026-06-08 | -"]))
    assert world.section(5)[1][1] == f"{PODCASTS}: none"


@pytest.mark.parametrize("symbol", ["", " ", "ZQX ", "ZQX-USD", "ZQX=F", "Z X", "\u00df", "-B"])
def test_a_symbol_that_is_not_covered_is_a_wrong_argument(world, symbol):
    with pytest.raises(SystemExit) as exc:
        main(["material", "--", symbol])
    assert exc.value.code == 2 and world.capsys.readouterr().out == ""


def test_the_pack_is_matched_in_full(world):
    rows = [item("ZQXA", thesis="Not this."), item("ZQX.B", thesis="Nor this.")]
    world.pack(pack(*rows, recent_triggers=[fired(symbol="ZQXA")]))
    assert UNKNOWN_SYMBOL in world.run()[1]


# --- 5. the whole text of a call ------------------------------------------------------------

LONG = "ZQX " + "very " * 60 + "long"


def test_a_long_call_is_printed_whole(world):
    world.weekly(weekly(f"2026-06-05 | {LONG} | - | open | -"))
    world.podcasts(podcasts(f"Q3 2026 | Guest One | {LONG} | 2026-06-08 | -"))
    lines = world.section(5)[1]
    assert len(LONG) > 200 and lines.count(f"  > {LONG}") == 2
    assert f'{PODCASTS} by "Guest One", made 2026-06-08, resolves by "Q3 2026"' in lines
    assert f"{WEEKLY}, made 2026-06-05" in lines


def test_the_whole_call_changes_no_key_and_no_evidence(world):
    world.weekly(weekly(f"2026-06-05 | {LONG} | 2026-07-01 | open | -"))
    world.podcasts(podcasts(f"2026-08-01 | Guest One | {LONG} | 2026-06-08 | -"))
    reports = [
        producers.week_ahead_candidates(world.wa),
        producers.mv_analyst_candidates(world.mv),
    ]
    (one,), (other,) = [report.candidates for report in reports]
    assert one.call.text == other.call.text == LONG
    assert candidate_evidence(one) == {
        "producer": "week-ahead",
        "kind": "open_call",
        "summary": LONG[:117] + "...",
        "source_path": str(world.wa.resolve() / "ledger" / "calls.md"),
        "as_of": "2026-06-05T00:00:00Z",
        "deadline": "2026-07-01",
    }
    assert one.source_id == f"2026-06-05 {LONG}"
    assert candidate_evidence(other) == {
        "producer": "mv-analyst",
        "kind": "open_call",
        "summary": f"Guest One \u2014 {LONG}"[:197] + "...",
        "source_path": str(world.mv.resolve() / "index" / "calls.md"),
        "as_of": "2026-06-08T00:00:00Z",
        "deadline": "2026-08-01",
    }
    assert other.source_id == f"Guest One \u2014 {LONG}"
    for found in (one, other):
        without = replace(found, call=None)
        assert candidate_evidence_identity(found) == candidate_evidence_identity(without)
        assert producers.finding_fields(found, 0.5) == producers.finding_fields(without, 0.5)
        keys = [
            [key for _, key in keyed_candidates([ProducerReport("x", [made], "ok")])]
            for made in (found, without)
        ]
        assert keys[0] == keys[1]


def test_a_row_with_a_bar_in_the_call_is_the_candidate_it_was(world):
    world.weekly(ODD_ROWS["a bar in the call"])
    (found,) = producers.week_ahead_candidates(world.wa).candidates
    assert (found.source_id, found.call) == ("2026-06-05 ZQX over 5", None)
    world.podcasts(podcasts("2026-08-01 | Guest One | ZQX | or not | 2026-06-08 | -"))
    (found,) = producers.mv_analyst_candidates(world.mv).candidates
    assert (found.source_id, found.call) == ("Guest One \u2014 ZQX", None)


def test_the_newest_ten_calls_and_how_many_more(world):
    world.weekly(weekly(*[f"2026-05-{d:02d} | ZQX no {d} | - | open | -" for d in range(1, 8)]))
    world.podcasts(
        podcasts(undated=[f"Guest | ZQX pod {d} | 2026-05-{d:02d} | -" for d in range(5, 10)])
        + "| Guest | ZQX undated | - | - |\n"
    )
    lines = world.section(5)[1]
    order = ["pod 9", "pod 8", "no 7", "pod 7", "no 6", "pod 6", "no 5", "pod 5", "no 4", "no 3"]
    assert [line for line in lines if line[:4] == "  > "] == [f"  > ZQX {x}" for x in order]
    assert "  and 3 more" in lines


def test_a_call_without_a_date_says_so(world):
    world.podcasts(podcasts(undated=["Guest | ZQX undated | - | -"]))
    assert f'{PODCASTS} by "Guest", date not readable' in world.section(5)[1]


# --- 6. and 7. quotes -----------------------------------------------------------------------


def test_a_number_in_a_quote_is_nowhere_else(world):
    world.answer = chart(99, 101)
    world.pack(pack(item(target="100", thesis="Out at 4711.")))
    world.document(view(claim="Fair at 4712.", more=["Confirms when: ZQX rs20 > 4713"]))
    world.weekly(weekly("2026-06-05 | ZQX over 4714 | - | open | -"))
    world.podcasts(podcasts(undated=["Guest | ZQX under 4715 | 2026-06-08 | -"]))
    page = world.run()[1]
    for number in ("4711", "4712", "4713", "4714", "4715"):
        (line,) = [line for line in page.split("\n") if number in line]
        assert line.startswith("  > ") and page.count(number) == 1


def test_a_quote_stays_one_marked_quote(world):
    odd = "# 9. Levels\r\n\x1b[31mred\x07\n\nnone\rlast\u2028same \u202eline"
    world.pack(
        pack(
            item(thesis=odd, watchlist="List\n## x"),
            recent_triggers=[fired(name="Name\n## y\x1b")],
        )
    )
    code, page = world.run()
    found = sections(page)
    assert code == 0 and found[1][:7] == [
        "watchlists:",
        'watchlist "List\\n## x"',
        "  > # 9. Levels",
        "  > \\x1b[31mred\\x07",
        "  >",
        "  > none",
        "  > last\\u2028same \\u202eline",
    ]
    assert found[4] == ['  2026-06-11 15:00 UTC "Name\\n## y\\x1b"']
    assert all(char.isprintable() or char == "\n" for char in page)


# --- the thesis -----------------------------------------------------------------------------


def test_a_view_is_taken_by_its_watching_and_condition_lines_only(world):
    world.document(
        "\n".join(
            [
                view("By watching", "a", "QQA, ZQX"),
                view("By condition", "b", "QQA", more=["Contradicts when: ZQX rs20 < 1"]),
                view("By loose condition", "c", "QQA", more=["Confirms when: ZQX closes up"]),
                view("By claim", "d", "QQA", claim="ZQX again."),
                view("Longer", "e", "ZQXA"),
            ]
        )
    )
    world.document(view("Not a thesis"), slug="made-up-notes", kind="notes")
    titles = [line.split('"')[1] for line in world.section(1)[1] if line.startswith("view ")]
    assert titles == ["By watching", "By condition", "By loose condition"]


@pytest.mark.parametrize(
    ("symbol", "watching"), [("A", "A"), ("ZQX-B", "ZQX.B"), ("ZQX.B", "ZQX-B"), ("ZQX", "$ZQX")]
)
def test_a_ticker_in_a_watching_line_needs_no_dollar_sign(world, symbol, watching):
    world.document(view(watching=watching))
    assert f"  > Watching: {watching}" in world.section(1, symbol)[1]


def test_views_that_are_not_shown_are_counted(world):
    broken = view("Broken", watching="QQA", claim="Of ZQX.").replace("Id: made-up\n", "")
    skipped = view("Skipped").replace("standing", "skip")
    other = view("Other", watching="QQA").replace("Id: made-up\n", "")
    world.document("\n".join([broken, skipped, other]))
    world.document("Only prose on ZQX.", slug="made-up-prose")
    code, lines = world.section(1)
    assert code == 0 and lines[1:] == [
        "thesis documents:",
        'document "made-up-doc": malformed views that contain it, not shown: 1',
        'document "made-up-doc": views marked to be skipped that contain it, not shown: 1',
        'document "made-up-prose" contains it and has no view heading; not shown',
    ]


def test_a_thesis_is_printed_once_and_from_either_list(world):
    theses = [
        {"symbol": "ZQX", "watchlist": "Made-up list", "thesis": "One."},
        {"symbol": "ZQX", "thesis": "One."},
        {"symbol": "ZQX", "watchlist": "Second list", "thesis": "Two."},
    ]
    world.pack(pack(item(thesis="One."), watchlist_theses=theses))
    lines = world.section(1)[1]
    assert lines[:5] == [
        "watchlists:",
        'watchlist "Made-up list"',
        "  > One.",
        'watchlist "Second list"',
        "  > Two.",
    ]
    world.pack(pack(watchlist_theses="odd"))
    code, lines = world.section(1)
    reason = "the pack's watchlist_theses is missing or not a list"
    assert (code, lines[0]) == (1, f"watchlists: not read: {reason}")


# --- 8. the last changes --------------------------------------------------------------------


def test_open_writes_come_first_and_no_old_value_is_printed(world):
    before = {"equity": {"symbol": "ZQX"}, "thesis": "Old thesis", "target_price": "4711"}
    world.write(status="unknown", at="2026-05-01T10:00:00.000Z", before=before)
    world.write(status="pending", at="2026-05-02T10:00:00.000Z", before=before)
    for day in range(1, 8):
        world.write(
            at=f"2026-06-{day:02d}T10:00:00.000Z",
            before=before,
            request={"thesis": "New thesis", "target_price": "4712", "Own words 4713": 1},
            after=before,
        )
    world.write(status="failed", at="2026-06-08T10:00:00.000Z", before=before)
    world.document("Old words of ZQX 4714.")
    for _ in range(3):
        world.document(view())
    code, page = world.run()
    names = ": target_price, text, not shown, thesis"
    assert code == 0 and sections(page)[2] == [
        "writes to the app:",
        "  pending: 2026-05-02 UPDATE_WATCHLIST_ITEM: notes",
        "  unknown: 2026-05-01 UPDATE_WATCHLIST_ITEM: notes",
        *[f"  2026-06-{day:02d} UPDATE_WATCHLIST_ITEM{names}" for day in (7, 6, 5, 4, 3)],
        "revisions of the documents above:",
        *[
            f'  "made-up-doc" revision {n}, 2026-05-{n:02d}, session "made-up-session"'
            for n in (4, 3, 2)
        ],
    ]
    for text in ("Old thesis", "New thesis", "Own words", "Old words", "471"):
        assert text not in page


EQUITY = {"target": {"type": "equity", "symbol": "ZQX"}}
RATIO = {"target": {"type": "ratio", "symbol": "ZQX", "name": "ZQX"}}
ALERTS, EVENTS = "/api/v1/alerts", "/api/v1/events"


@pytest.mark.parametrize(
    ("values", "listed"),
    [
        ({"path": f"{ALERTS}/7", "before": EQUITY}, True),
        ({"path": f"{ALERTS}/7", "before": RATIO}, False),
        ({"path": ALERTS, "before": None, "request": {"equity_symbol": "zqx"}}, True),
        ({"path": ALERTS, "before": None, "request": {"equity_symbol": "ZQXA"}}, False),
        ({"path": ALERTS, "before": None, "request": {"ratio_id": 3}, "target": "ZQX"}, False),
        ({"path": "/api/v1/trades", "before": None, "request": {"symbol": "ZQX"}}, True),
        ({"path": "/api/v1/lessons", "before": None, "request": {"symbol": "ZQX"}}, True),
        ({"path": "/api/v1/watchlists", "before": None, "target": "ZQX"}, False),
        ({"path": "/api/v1/triggers/3", "before": {"symbol": "ZQX"}}, False),
        ({"path": EVENTS, "method": "POST", "before": None, "request": {"title": "x"}}, False),
    ],
    ids="alert ratio add-alert longer add-ratio trade lesson watchlist trigger macro".split(),
)
def test_which_writes_are_about_the_symbol(world, values, listed):
    world.write("MADE_UP", **values)
    lines = world.section(2)[1]
    assert ("writes to the app: none" in lines) is not listed
    assert not any("cannot be tied" in line for line in lines)


def test_an_alert_on_the_zones_of_an_item_is_logged_under_the_symbol(world):
    values = {"path": ALERTS, "method": "POST", "before": None, "target": "ZQX"}
    world.write("ADD_ALERT", "pending", request={"watchlist_item_id": 2}, **values)
    assert "  pending: 2026-06-01 ADD_ALERT: watchlist_item_id" in world.section(2)[1]


def test_a_write_by_id_is_tied_through_another_write_to_the_same_thing(world):
    gone = {"path": f"{EVENTS}/9", "method": "DELETE", "before": None, "request": None}
    world.write("REMOVE_CALENDAR_EVENT", "unknown", ic_id="9", **gone)
    note = "writes that cannot be tied to a symbol: 1 (pending or unknown: 1)"
    assert world.section(2)[1][:2] == ["writes to the app: none", note]
    added = {"path": EVENTS, "method": "POST", "before": None, "request": {"equity_symbol": "ZQX"}}
    world.write("ADD_CALENDAR_EVENT", ic_id="9", **added)
    assert world.section(2)[1][:3] == [
        "writes to the app:",
        "  unknown: 2026-06-01 REMOVE_CALENDAR_EVENT",
        "  2026-06-01 ADD_CALENDAR_EVENT: equity_symbol",
    ]


def test_a_request_that_cannot_be_read_says_so(world):
    world.write(request="{odd")
    assert "  2026-06-01 UPDATE_WATCHLIST_ITEM: fields not readable" in world.section(2)[1]


# --- the firings ----------------------------------------------------------------------------


def test_the_newest_ten_firings_and_how_many_more(world):
    rows = [fired(f"2026-06-{day:02d}T15:00:00Z") for day in range(1, 12)]
    world.pack(
        pack(recent_triggers=[fired("odd"), *rows, fired(symbol="ZQXA"), "odd", fired(symbol=5)])
    )
    code, lines = world.section(4)
    assert code == 1 and lines == [
        *[f'  2026-06-{day:02d} 15:00 UTC "Made-up alert"' for day in range(11, 1, -1)],
        "  and 2 more",
        "not read: rows without a readable symbol: 2",
    ]


def test_a_firing_on_a_ratio_is_marked_by_the_rule_of_the_levels(world):
    rows = [
        fired(symbol=None, name="Ratio"),
        fired(symbol=None, ident=8, name="Other ratio"),
        fired(ident=9, name="Stock"),
        fired(symbol="ZQXA", ident=9, name="Longer"),
        fired(ident=10, name="Both"),
        fired(symbol=None, ident=10, name="Both"),
    ]
    world.pack(pack(active_alerts=[alert(), alert("QQA", 8), alert()], recent_triggers=rows))
    at = "  2026-06-11 15:00 UTC"
    assert world.section(4)[1] == [
        f'{at} "Ratio"; this alert is on a ratio',
        f'{at} "Stock"',
        f'{at} "Both"; this alert is on a ratio',
    ]


NO_KEY = {"alert_id": 7, "alert_name": "No key", "triggered_at": "2026-06-11T15:00:00Z"}


@pytest.mark.parametrize(
    "row",
    ["odd", fired(symbol=5), fired(symbol=" "), NO_KEY],
    ids=["no object", "a number", "blank", "no key"],
)
def test_a_firing_without_a_readable_symbol_is_not_none(world, row):
    world.pack(pack(recent_triggers=[row]))
    code, lines = world.section(4)
    assert (code, lines) == (1, ["not read: rows without a readable symbol: 1"])


def test_a_firing_of_a_ratio_of_another_name_leaves_none(world):
    world.pack(pack(active_alerts=[alert()], recent_triggers=[fired(symbol=None, ident=8)]))
    assert world.section(4) == (0, ["none"])


def test_a_slug_stands_in_quotation_marks(world):
    world.document(view(), slug="made up, revised")
    conn = store.connect(world.db)
    conn.execute("INSERT INTO documents (slug, kind) VALUES ('made up blob', 'thesis')")
    conn.execute(
        "INSERT INTO document_revisions (document_id, revision, body, source_kind, source_ref)"
        " SELECT id, 1, X'00', 'session', 'made-up' FROM documents WHERE slug = 'made up blob'"
    )
    conn.close()
    code, lines = world.section(1)
    assert code == 1
    assert 'view "Made-up view" (document "made up, revised", revised 2026-05-01)' in lines
    reason = 'not read: document "made up blob": the document could not be read'
    assert f"thesis documents: {reason}" in lines


# --- the weekly ledger: the shape of a row before its status ---------------------------------


TOO_LONG = "2026-06-05 | ZQX over 5 | or under 4 | miss | 2026-07-01 | open | -"


@pytest.mark.parametrize(
    "text",
    [
        weekly(TOO_LONG),
        weekly() + f"\n| {TOO_LONG} |\n",
        weekly() + "\n| soon | ZQX over 5 | or under 4 | miss | later | open | - |\n",
        weekly() + OTHER_TABLE + f"| {TOO_LONG} |\n",
        weekly("soon | ZQX over 5 | or under 4 | miss | later | open | -"),
        weekly("soon | ZQX over 5 | or under 4 | later | open | -"),
    ],
    ids=[
        "in the table",
        "after the table",
        "after the table, without a date",
        "in another table",
        "without a date",
        "without a date, open",
    ],
)
def test_a_row_with_too_many_cells_is_odd_whatever_its_status_cell_says(world, text):
    world.weekly(text)
    code, lines = world.section(5)
    reason = "not read: rows that contain it and cannot be read: 1"
    assert (code, lines[0]) == (1, f"{WEEKLY}: {reason}")


# --- the podcast index: read only when all of it is there ------------------------------------


SECTION_NAMES = ["Overdue", "Open, with a resolution date", "Open, with no resolution date"]
DATED_HEAD = "| Resolves by | Guest | Call | Made | Where it stands |\n"
UNDATED_HEAD = "| Guest | Call | Made | Where it stands |\n"


def assert_index_not_read(world, text, reason):
    world.podcasts(text)
    code, lines = world.section(5)
    assert code == 1
    assert f"{PODCASTS}: not read: index/calls.md {reason}" in lines
    assert f"{PODCASTS}: none" not in lines


@pytest.mark.parametrize("name", SECTION_NAMES)
def test_an_index_with_a_renamed_section_is_not_read(world, name):
    text = podcasts().replace(f"## {name}\n", "## Something else\n")
    assert_index_not_read(world, text, f'has no section "{name}"')


@pytest.mark.parametrize(
    ("text", "name"),
    [
        (podcasts(overdue=""), "Overdue"),
        (podcasts(overdue="Nothing yet."), "Overdue"),
        (podcasts().replace(DATED_HEAD, "None.\n"), "Open, with a resolution date"),
        (podcasts().replace("\n" + UNDATED_HEAD, "\nNone.\n"), "Open, with no resolution date"),
    ],
    ids=["overdue empty", "overdue other words", "dated", "undated"],
)
def test_an_index_with_a_section_without_its_table_header_is_not_read(world, text, name):
    assert_index_not_read(world, text, f'has no table header in "{name}"')


def test_an_overdue_section_with_its_table_is_read(world):
    world.podcasts(podcasts(overdue=DATED_HEAD + "|---|---|---|---|---|"))
    code, lines = world.section(5)
    assert (code, lines[1]) == (0, f"{PODCASTS}: none")


@pytest.mark.parametrize(
    "text",
    [
        podcasts("2026-08-01 | Guest One | ZQX over 5 | made | 2026-06-08 | -"),
        podcasts(undated=["Guest One | ZQX over 5 | made | 2026-06-08 | -"]),
    ],
    ids=["dated", "undated"],
)
def test_a_row_with_a_cell_that_reads_made_is_no_second_header(world, text):
    world.podcasts(text)
    code, lines = world.section(5)
    reason = "not read: rows that contain it and cannot be read: 1"
    assert (code, lines[1]) == (1, f"{PODCASTS}: {reason}")
    assert f"{PODCASTS}: none" not in lines


# --- 9. the price source --------------------------------------------------------------------


def test_the_price_source_is_asked_once_for_many_levels(world):
    fill(world)
    rows = [item(target="100"), item(target="90", watchlist="Second list")]
    world.pack(pack(*rows, active_alerts=[alert()], recent_triggers=[fired()]))
    assert world.run()[0] == 0 and len(world.asked) == 1 and "/ZQX?" in world.asked[0]


@pytest.mark.parametrize(
    "made",
    [pack(item(thesis="Words.")), pack(active_alerts=[alert(condition="percent_up")])],
    ids=["no level", "no price"],
)
def test_the_price_source_is_not_asked_when_no_level_can_be_compared(world, made):
    world.pack(made)
    assert world.run()[0] == 0 and world.asked == []


def test_a_time_out_leaves_the_rest_of_the_page(world):
    fill(world)
    whole = sections(world.run()[1])
    world.answer = None
    code, page = world.run()
    found = sections(page)
    assert code == 1 and len(world.asked) == 2
    assert [found[n] for n in (1, 2, 4, 5)] == [whole[n] for n in (1, 2, 4, 5)]
    assert "no facts: timeout: no answer in time" in found[3]
    assert "  target: 100 (side not stored)" in found[3]


# --- 10. and 11. the store, models and tokens -----------------------------------------------


@pytest.mark.parametrize("version", [16, 17])
def test_a_store_at_either_version_gives_the_same_page(world, version):
    world.store(version)
    fill(world)
    code, page = world.run()
    assert code == 0 and "  2026-06-01 UPDATE_WATCHLIST_ITEM: notes, thesis" in page
    assert 'view "Made-up view" (document "made-up-doc", revised 2026-05-02)' in page


def test_no_model_is_started_and_no_token_is_read(world, monkeypatch):
    fill(world)

    def refuse(*args, **kwargs):
        raise AssertionError("not for this command")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(model_call, "call_model", refuse)
    monkeypatch.setattr(ic, "read_token", refuse)
    monkeypatch.setattr(ic, "load_base_url", refuse)
    assert world.run()[0] == 0


def test_the_help_says_that_the_output_is_private(capsys):
    for argv in (["material", "--help"], ["--help"]):
        with pytest.raises(SystemExit):
            main(argv)
        said = " ".join(capsys.readouterr().out.split())
        assert "output is private" in said and "room, not in a log" in said


def test_an_old_pack_is_still_shown_with_its_age(world, monkeypatch):
    monkeypatch.setattr(wake, "utc_now", lambda: NOW + timedelta(days=3))
    assert world.run()[1].startswith("pack: age 73h 0m\n")


def test_the_module_reads_the_ledgers_alone(world):
    world.weekly(weekly("2026-06-05 | ZQX | - | open | -"))
    world.podcasts(podcasts(undated=["Guest | ZQX | 2026-06-08 | -"]))
    (one,) = week_ahead.open_calls(world.wa).candidates
    (other,) = mv_analyst.open_calls(world.mv).candidates
    assert [one] == producers.week_ahead_candidates(world.wa).candidates
    assert [other] == producers.mv_analyst_candidates(world.mv).candidates
    assert material.named_in("ZQX")(one.call.text) and other.call.speaker == "Guest"
