"""The daily read: one page a day at most, tying a change to a thesis view.

Every pack, document, board and drafter answer here is synthetic. No model is called: the
drafter is a stub passed as a function parameter, and the production drafter is exercised only
against a fake ``subprocess.run``.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from datetime import UTC, date, datetime, timedelta
from itertools import product
from pathlib import Path

import pytest

from hub import ic, model_call, observations, producers, read, store, sweep
from hub.cli import main
from hub.producers.common import AxisPosition, Candidate, ProducerReport, ThemeAxis

FIXTURES = Path(__file__).parent / "fixtures"
PACK_FIXTURE = FIXTURES / "pack" / "pack-1.7-read-synthetic.json"
PRODUCER_FIXTURES = FIXTURES / "producers"
DAY1, DAY2 = date(2026, 3, 4), date(2026, 3, 5)
NOW1 = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
NOW2 = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
MODEL = "claude-test-model"

MAPPED_VIEW = """### Synthetic long-end view
Id: synthetic-long-end
Weight: lead
Watching: ZZHELD
Beats: long-end-yields
Claim: A synthetic claim that the long end moves on term premium.
"""

UNMAPPED_VIEW = """### Synthetic held view
Id: synthetic-held
Weight: standing
Watching: ZZHELD
Claim: A synthetic view that watches a held symbol and maps no theme.
"""

OLD_POSITION = "Long-end yields move on term premium, not inflation"
NEW_POSITION = "Long-end yields move on inflation, not term premium"
THIRD_POSITION = "Long-end yields move on supply, not inflation"


# --- fixtures and helpers -----------------------------------------------------------------------


@pytest.fixture
def roots(tmp_path):
    """The three producer fixture trees, copied so a consume can move the triage cursor."""
    out = {}
    for key, name in (
        ("mv_analyst_root", "mv-analyst"),
        ("week_ahead_root", "week-ahead"),
        ("triage_queue_dir", "triage-queue"),
    ):
        shutil.copytree(PRODUCER_FIXTURES / name, tmp_path / name)
        out[key] = tmp_path / name
    return out


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "data" / "hub.db"
    conn = store.connect(path)
    store.migrate(conn)
    yield conn
    conn.close()


def _pack(
    now: datetime,
    *,
    statuses: dict | None = None,
    checked_hours: float = 1,
    events: list | None = None,
    firings: list | None = None,
    triggers: list | None = None,
    zone: str | None = None,
    signals: dict | None = None,
) -> dict:
    """The read fixture pack, generated an hour before ``now``; overrides per test."""
    pack = json.loads(PACK_FIXTURE.read_text(encoding="utf-8"))
    pack["generated_at"] = (now - timedelta(hours=1)).isoformat()
    checked = now - timedelta(hours=checked_hours, minutes=5)
    for alert in pack["active_alerts"]:
        alert["last_checked_at"] = checked.isoformat()
        alert["status"] = (statuses or {}).get(alert["name"], "armed")
    if events is not None:
        pack["upcoming_events"] = events
    if firings is not None:
        pack["recent_triggers"] = firings
    if triggers is not None:
        pack["triggers"] = triggers
    if zone is not None:
        pack["watchlist_targets"][0]["entry_zones"][0]["status"] = zone
    for trigger in pack["triggers"]:
        if signals and trigger["name"] in signals:
            trigger["signal"] = signals[trigger["name"]]
    return pack


def _quiet_pack(now: datetime, **kwargs) -> dict:
    """A pack with nothing for the calendar or upkeep: no events, no firings, one armed trigger."""
    pack = _pack(now, events=[], firings=[], **kwargs)
    pack["triggers"] = [t for t in pack["triggers"] if t["signal"] == "armed"]
    return pack


def _thesis(conn, *bodies: str) -> None:
    store.insert_document_revision(
        conn,
        slug="synthetic-thesis",
        kind="thesis",
        body="\n".join(bodies),
        source_kind="session",
        source_ref="synthetic",
    )


def _sweep(conn, tmp_path, roots, on, now, pack=None, *, record=True):
    """Cache ``pack`` (recording its generation unless ``record`` is false), then sweep ``on``."""
    pack_dir = tmp_path / "data" / "ic"
    if pack is not None:
        fetched = now - timedelta(minutes=30)

        def cache() -> None:
            ic.store_cached_pack(pack, pack_dir, now=fetched)

        if record:
            observations.record_generation(conn, pack, write_cache=cache)
        else:
            cache()
    return sweep.run_sweep(
        conn,
        on=on,
        dry_run=False,
        pack_dir=pack_dir,
        now=now,
        pack_warn_hours=24,
        **roots,
    )


def _move_axis(roots, old: str = OLD_POSITION, new: str = NEW_POSITION) -> None:
    board = roots["mv_analyst_root"] / "index" / "themes.md"
    text = board.read_text(encoding="utf-8")
    assert text.count(old) == 1
    board.write_text(text.replace(old, new), encoding="utf-8")


def _two_days(conn, tmp_path, roots, *, views=(MAPPED_VIEW,), move=False, day2=None):
    """Day one is the baseline; day two is swept after the optional board change."""
    _thesis(conn, *views)
    _sweep(conn, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    if move:
        _move_axis(roots)
    return _sweep(conn, tmp_path, roots, DAY2, NOW2, day2 if day2 is not None else _pack(NOW2))


def _answer(prompt: str) -> str:
    numbers = re.findall(r"^F(\d+) \[", prompt, re.M)
    return "".join(
        f"F{n} meaning: Synthetic meaning {n}.\nF{n} question: Synthetic question {n}?\n"
        for n in numbers
    )


class Stub:
    """A drafter stub: records each call and answers from ``reply(prompt)`` or a fixed text."""

    def __init__(self, reply=_answer):
        self.reply = reply
        self.calls: list[tuple[str, str]] = []

    def __call__(self, prompt: str, model: str) -> str:
        self.calls.append((prompt, model))
        return self.reply(prompt) if callable(self.reply) else self.reply


def _read(conn, tmp_path, on=DAY2, *, drafter=None, dry_run=False, settings=None, model=MODEL):
    return read.write_read(
        conn,
        on=on,
        model=model,
        out_dir=tmp_path / "out" / "reads",
        settings=settings,
        drafter=drafter if drafter is not None else Stub(),
        now=NOW2 + timedelta(minutes=10),
        dry_run=dry_run,
    )


def _plan(conn, on=DAY2, settings=None):
    return read.build_plan(conn, on, settings or read.Settings())


def _kinds(plan) -> list[str]:
    return [f.kind for f in plan.findings]


def _read_rows(conn) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT kind, subject_key, status, evidence_identity, queued_evidence_identity,"
            " status_changed_at FROM findings WHERE source_identity = 'read' ORDER BY id"
        )
    ]


def _activity(conn, on=DAY2):
    row = conn.execute(
        "SELECT activity FROM sweep_runs WHERE sweep_date = ?", (on.isoformat(),)
    ).fetchone()
    return row[0]


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


# --- thesis changes: a change no view maps yields nothing ----------------------------------------


def test_a_theme_change_with_no_mapped_view_yields_nothing(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, views=(UNMAPPED_VIEW,), move=True)
    plan = _plan(db)
    assert read.THEME_VS_THESIS not in _kinds(plan)
    themes = next(c for c in plan.checks if c.name == "themes")
    assert themes.status == sweep.OK
    assert "1 changed (0 on a mapped view, 1 on no view: not findings)" in themes.summary


def test_a_theme_change_with_a_mapped_view_is_one_finding_with_both_states(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    plan = _plan(db)
    found = [f for f in plan.findings if f.kind == read.THEME_VS_THESIS]
    assert len(found) == 1
    evidence = found[0].evidence
    assert evidence["view_id"] == "synthetic-long-end"
    assert evidence["slug"] == "long-end-yields"
    prior = [p["position"] for p in evidence["prior"]["positions"]]
    new = [p["position"] for p in evidence["new"]["positions"]]
    assert OLD_POSITION in prior and NEW_POSITION not in prior
    assert NEW_POSITION in new and OLD_POSITION not in new
    assert evidence["prior"]["sweep_date"] == "2026-03-04"
    assert evidence["new"]["sweep_date"] == "2026-03-05"
    assert evidence["source_path"].endswith("themes.md")
    assert found[0].theme == "long-end-yields"


def test_an_unchanged_axis_and_a_first_sighting_are_not_changes(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    board = roots["mv_analyst_root"] / "index" / "themes.md"
    board.write_text(
        board.read_text(encoding="utf-8") + "\n## A new axis\n`new-axis`\n\n"
        "| Guest | Position | Since | Episode |\n|---|---|---|---|\n"
        "| Fixture Guest D | A synthetic stance | 2026-03-01 | #903 |\n",
        encoding="utf-8",
    )
    _sweep(db, tmp_path, roots, DAY2, NOW2, _pack(NOW2))
    plan = _plan(db)
    assert read.THEME_VS_THESIS not in _kinds(plan)
    summary = next(c for c in plan.checks if c.name == "themes").summary
    assert summary == (
        "4 axis(es): 0 changed (0 on a mapped view, 0 on no view: not findings), 3 unchanged,"
        " 1 first seen"
    )


def test_the_first_run_is_the_theme_baseline_and_says_so(db, tmp_path, roots):
    _thesis(db, MAPPED_VIEW)
    _sweep(db, tmp_path, roots, DAY2, NOW2, _pack(NOW2))
    plan = _plan(db)
    themes = next(c for c in plan.checks if c.name == "themes")
    assert themes.status == sweep.NOT_RUN
    assert "no earlier run stored theme state" in themes.summary
    assert plan.coverage == sweep.INCOMPLETE


def _calls_index(roots, *, whole: bool) -> None:
    """Take a section heading out of the podcast calls index, or put it back."""
    index = roots["mv_analyst_root"] / "index" / "calls.md"
    old, new = ("\n## Gone\n", "\n## Overdue\n") if whole else ("\n## Overdue\n", "\n## Gone\n")
    text = index.read_text(encoding="utf-8")
    assert text.count(old) == 1
    index.write_text(text.replace(old, new), encoding="utf-8")


def _sweep_day(db, tmp_path, roots, days: int, hours: int = 0):
    now = NOW2 + timedelta(days=days, hours=hours)
    return _sweep(db, tmp_path, roots, now.date(), now, _pack(now))


def _theme_findings(db, days: int) -> list:
    plan = _plan(db, (NOW2 + timedelta(days=days)).date())
    return [f for f in plan.findings if f.kind == read.THEME_VS_THESIS]


def test_a_theme_change_while_the_source_is_not_read_whole_is_found_afterwards(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    _calls_index(roots, whole=False)
    _move_axis(roots)
    for days in (1, 2, 3):
        _sweep_day(db, tmp_path, roots, days)
        assert _theme_findings(db, days) == []
    _calls_index(roots, whole=True)
    _sweep_day(db, tmp_path, roots, 4)
    (found,) = _theme_findings(db, 4)
    assert found.evidence["prior"]["sweep_date"] == DAY2.isoformat()
    _sweep_day(db, tmp_path, roots, 5)
    assert _theme_findings(db, 5) == []


@pytest.mark.parametrize("reruns", [1, 2])
@pytest.mark.parametrize("was_read", [True, False])
def test_a_later_run_of_the_day_that_is_not_whole_neither_loses_nor_doubles_a_theme_change(
    db, tmp_path, roots, was_read, reruns
):
    _two_days(db, tmp_path, roots, move=True)
    if was_read:
        _read(db, tmp_path)
    _calls_index(roots, whole=False)
    for n in range(reruns):
        _sweep_day(db, tmp_path, roots, 0, hours=3 + n)
    _calls_index(roots, whole=True)
    _sweep_day(db, tmp_path, roots, 1)
    # A read has queued the change of day two; without one it is found on the next whole day.
    (found,) = _theme_findings(db, 1)
    assert found.subject_key.split("|")[2] == ("2026-03-05" if was_read else "2026-03-06")


def test_a_further_theme_change_after_a_found_one_and_a_degraded_rerun_is_found(
    db, tmp_path, roots
):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    _calls_index(roots, whole=False)
    _sweep_day(db, tmp_path, roots, 0, hours=3)
    _calls_index(roots, whole=True)
    _move_axis(roots, NEW_POSITION, THIRD_POSITION)
    _sweep_day(db, tmp_path, roots, 1)
    # The change is the one since the board that the read of day two saw, not since day one.
    (found,) = [f for f in _theme_findings(db, 1) if f.subject_key.split("|")[2] == "2026-03-06"]
    assert found.evidence["prior"]["sweep_date"] == DAY2.isoformat()
    assert NEW_POSITION in [p["position"] for p in found.evidence["prior"]["positions"]]
    assert THIRD_POSITION in [p["position"] for p in found.evidence["new"]["positions"]]


def _moves(db) -> list[tuple[str, str, str]]:
    """Every theme finding a read recorded: its date, and the first position before and after."""
    rows = db.execute(
        "SELECT evidence FROM findings WHERE kind = ? AND source_identity = ? ORDER BY id",
        (read.THEME_VS_THESIS, read.SOURCE_IDENTITY),
    )
    found = [json.loads(row["evidence"]) for row in rows]
    return [
        (e["sweep_date"], *(e[side]["positions"][0]["position"] for side in ("prior", "new")))
        for e in found
    ]


def _degraded_rerun(db, tmp_path, roots, hours: int) -> None:
    """Sweep day two once more while the calls index is not whole; it is whole again after."""
    _calls_index(roots, whole=False)
    _sweep_day(db, tmp_path, roots, 0, hours=hours)
    _calls_index(roots, whole=True)


def test_a_move_back_to_an_earlier_position_of_a_day_read_twice_is_found(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    _move_axis(roots, NEW_POSITION, THIRD_POSITION)
    _sweep_day(db, tmp_path, roots, 0, hours=1)
    _read(db, tmp_path)
    _degraded_rerun(db, tmp_path, roots, hours=2)
    _move_axis(roots, THIRD_POSITION, NEW_POSITION)
    _sweep_day(db, tmp_path, roots, 1)
    _read(db, tmp_path, date(2026, 3, 6))
    assert _moves(db) == [
        ("2026-03-05", OLD_POSITION, NEW_POSITION),
        ("2026-03-05", OLD_POSITION, THIRD_POSITION),
        ("2026-03-06", THIRD_POSITION, NEW_POSITION),
    ]


def test_a_move_back_after_a_found_change_and_a_degraded_rerun_is_found(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    _degraded_rerun(db, tmp_path, roots, hours=1)
    _move_axis(roots, NEW_POSITION, OLD_POSITION)
    _sweep_day(db, tmp_path, roots, 1)
    _read(db, tmp_path, date(2026, 3, 6))
    assert _moves(db) == [
        ("2026-03-05", OLD_POSITION, NEW_POSITION),
        ("2026-03-06", NEW_POSITION, OLD_POSITION),
    ]


def test_a_change_first_swept_on_a_day_without_a_read_is_found_by_the_next_read(
    db, tmp_path, roots
):
    _two_days(db, tmp_path, roots)
    _read(db, tmp_path)
    _move_axis(roots)
    _sweep_day(db, tmp_path, roots, 1)
    _sweep_day(db, tmp_path, roots, 2)
    _read(db, tmp_path, date(2026, 3, 7))
    assert _moves(db) == [("2026-03-07", OLD_POSITION, NEW_POSITION)]


def test_an_axis_that_leaves_the_board_within_a_day_keeps_the_state_a_read_saw(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    board = roots["mv_analyst_root"] / "index" / "themes.md"
    whole = board.read_text(encoding="utf-8")
    board.write_text(whole.replace("`long-end-yields`", "`renamed-axis`"), encoding="utf-8")
    _sweep_day(db, tmp_path, roots, 0, hours=1)
    _read(db, tmp_path)
    board.write_text(whole, encoding="utf-8")
    _sweep_day(db, tmp_path, roots, 1)
    _read(db, tmp_path, date(2026, 3, 6))
    assert _moves(db) == [("2026-03-05", OLD_POSITION, NEW_POSITION)]


def test_a_read_with_no_thesis_view_does_not_take_a_change_as_seen(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    _read(db, tmp_path)
    _move_axis(roots)
    _sweep_day(db, tmp_path, roots, 1)
    db.execute(
        "UPDATE sweep_runs SET read_inputs = json_set(read_inputs, '$.views', json('[]'))"
        " WHERE sweep_date = '2026-03-06'"
    )
    _read(db, tmp_path, date(2026, 3, 6))
    assert _moves(db) == []
    _sweep_day(db, tmp_path, roots, 2)
    _read(db, tmp_path, date(2026, 3, 7))
    assert _moves(db) == [("2026-03-07", OLD_POSITION, NEW_POSITION)]


def test_a_stored_board_of_a_run_that_was_not_whole_is_neither_compared_nor_seen(
    db, tmp_path, roots
):
    _two_days(db, tmp_path, roots, move=True)
    # Such a run stores no theme state now, but one that was stored earlier can still hold it.
    row = db.execute("SELECT checks FROM sweep_runs WHERE sweep_date = '2026-03-05'").fetchone()
    checks = json.loads(row["checks"])
    (producer,) = [c for c in checks if c["name"] == "producer:mv-analyst"]
    producer["status"] = sweep.NOT_RUN
    db.execute(
        "UPDATE sweep_runs SET checks = ? WHERE sweep_date = '2026-03-05'", (json.dumps(checks),)
    )
    themes = next(c for c in _read(db, tmp_path).plan.checks if c.name == "themes")
    assert themes.status == sweep.NOT_RUN
    assert themes.summary.startswith("not run: mv-analyst was not read cleanly")
    assert _moves(db) == []
    stored = db.execute(
        "SELECT theme_axes, json_extract(read_inputs, '$.themes_seen') FROM sweep_runs"
        " WHERE sweep_date = '2026-03-05'"
    ).fetchone()
    assert stored[0] is not None and stored[1] is None


def test_the_themes_check_does_not_run_when_the_source_is_absent(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    roots["mv_analyst_root"] = tmp_path / "no-such-folder"
    _sweep_day(db, tmp_path, roots, 1)
    themes = next(c for c in _plan(db, date(2026, 3, 6)).checks if c.name == "themes")
    assert themes.status == sweep.NOT_RUN
    assert themes.summary.startswith("not run: mv-analyst was not read cleanly")


def _themes_check(plan) -> sweep.Check:
    return next(c for c in plan.checks if c.name == "themes")


def _themes_seen(db, on: date) -> str | None:
    return db.execute(
        "SELECT json_extract(read_inputs, '$.themes_seen') FROM sweep_runs WHERE sweep_date = ?",
        (on.isoformat(),),
    ).fetchone()[0]


@pytest.mark.parametrize("rerun", [None, "whole", "degraded"])
def test_a_date_read_after_a_later_one_does_not_find_its_change_again(db, tmp_path, roots, rerun):
    _thesis(db, MAPPED_VIEW)
    _sweep(db, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    _read(db, tmp_path, DAY1)
    _move_axis(roots)
    _sweep(db, tmp_path, roots, DAY2, NOW2, _pack(NOW2))
    in_order = _plan(db)
    day3 = date(2026, 3, 6)
    _sweep_day(db, tmp_path, roots, 1)
    _read(db, tmp_path, day3)
    if rerun == "degraded":
        _calls_index(roots, whole=False)
    if rerun is not None:
        _sweep_day(db, tmp_path, roots, 1, hours=1)
    outcome = _read(db, tmp_path)
    assert _moves(db) == [("2026-03-06", OLD_POSITION, NEW_POSITION)]
    # The skipped check says so, and the date is not stored as seen.
    themes = _themes_check(outcome.plan)
    assert themes.status == sweep.NOT_RUN
    assert themes.summary == (
        "not run: the read of 2026-03-06 already saw a later positions board, so this date was not"
        " checked for theme changes"
    )
    assert f"- themes [not-run]: {themes.summary}\n" in outcome.text
    assert _themes_seen(db, DAY2) is None and _themes_seen(db, day3) is not None
    # The rest of the read answers as it would have in order.
    assert outcome.plan.checks[1:] == in_order.checks[1:]
    rest = [f for f in in_order.findings if f.kind != read.THEME_VS_THESIS]
    assert rest and outcome.plan.findings == rest


def test_a_reread_of_an_older_date_keeps_what_its_first_read_saw(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    seen = _themes_seen(db, DAY2)
    _sweep_day(db, tmp_path, roots, 1)
    _read(db, tmp_path, date(2026, 3, 6))
    _move_axis(roots, NEW_POSITION, THIRD_POSITION)
    _sweep(db, tmp_path, roots, DAY2, NOW2 + timedelta(days=1, hours=1))
    outcome = _read(db, tmp_path)
    assert _themes_check(outcome.plan).status == sweep.NOT_RUN
    assert _moves(db) == [("2026-03-05", OLD_POSITION, NEW_POSITION)]
    assert _themes_seen(db, DAY2) == seen


def test_a_later_read_that_saw_no_board_does_not_stop_an_older_themes_check(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _calls_index(roots, whole=False)
    _sweep_day(db, tmp_path, roots, 1)
    _read(db, tmp_path, date(2026, 3, 6))
    assert _themes_check(_read(db, tmp_path).plan).status == sweep.OK
    assert _moves(db) == [("2026-03-05", OLD_POSITION, NEW_POSITION)]


# One step of a sequence: is it on the next date, what the sweep reads, and does a read follow.
STEPS = list(product((False, True), ("A", "B", "C", "degraded"), (False, True)))


def _step(conn, out_dir, day: int, board: str, position: str, was_read: bool) -> None:
    """Store one sweep of ``day`` as ``hub sweep`` does, then compose its read if asked."""
    on, now = DAY1 + timedelta(days=day), NOW1 + timedelta(days=day)
    axis = ThemeAxis("long-end-yields", "The long end", (AxisPosition("Guest", position, "", ""),))
    candidate = Candidate(producers.MV_ANALYST, "theme_axis", "", "themes.md", "", axis=axis)
    status = producers.STATUS_DEGRADED if board == "degraded" else producers.STATUS_OK
    report = ProducerReport(producers.MV_ANALYST, [candidate], status)
    check = sweep.NOT_RUN if board == "degraded" else sweep.OK
    view = {"id": "synthetic-long-end", "title": "Synthetic", "beats": ["long-end-yields"]}
    run = sweep.Sweep(
        date=on,
        dry_run=False,
        checks=[sweep.Check(f"producer:{producers.MV_ANALYST}", check, "")],
        gaps=[],
        found={},
        observations={},
        candidates=[],
        read_inputs={"views": [view], "pack": None},
        theme_axes=sweep.theme_axes([report]),
    )
    sweep._write_run(conn, run, now)
    if was_read:
        read.write_read(conn, on=on, model=MODEL, out_dir=out_dir, drafter=Stub(""), now=now)


def test_every_short_sequence_of_sweeps_and_reads_finds_each_change_once(tmp_path, monkeypatch):
    """Every order of up to four steps after a first day that was read with the board at A.

    The rule: a read that sees the board finds the difference between it and the last board that a
    read saw on an earlier date, if there is one. So over the dates each change between two boards
    that reads saw is found once.

    The limit this allows: boards within one date are not compared with each other. Each is compared
    with the earlier date, so B then C on one date are found as A to B and A to C, and a move back
    to A on the same date is not found.
    """
    monkeypatch.setattr(read.letter, "write_text_atomic", lambda path, text: None)
    walked = 0

    def walk(conn, steps: tuple, day: int, seen: dict[int, str], expected: frozenset) -> None:
        """``seen`` is the last board that a read saw, by day."""
        nonlocal walked
        for step in STEPS:
            is_next, board, was_read = step
            path, on = (*steps, step), day + is_next
            sees = was_read and board != "degraded"
            if len(path) == 4 and not sees:
                continue  # with no read of a whole run at its end, it shows what its start shows
            if board == "C" and all(s[1] != "B" for s in steps):
                continue  # the same sequence as the one with B and C exchanged
            fork = sqlite3.connect(":memory:", isolation_level=None)
            fork.row_factory = sqlite3.Row
            conn.backup(fork)
            last = seen[max(seen)]
            # A degraded run reads a board that no read has seen last.
            position = {"A": "B", "B": "C", "C": "A"}[last] if board == "degraded" else board
            _step(fork, tmp_path, on, board, position, was_read)
            now_seen, now_expected = seen, expected
            if sees:
                before = seen[max(d for d in seen if d < on)] if min(seen) < on else board
                if before != board:
                    date_of = (DAY1 + timedelta(days=on)).isoformat()
                    now_expected = expected | {(date_of, before, board)}
                now_seen = {**seen, on: board}
            found = _moves(fork)
            assert len(found) == len(set(found)) and set(found) == now_expected, path
            walked += 1
            if len(path) < 4:
                walk(fork, path, on, now_seen, now_expected)
            fork.close()

    start = store.connect(tmp_path / "hub.db")
    store.migrate(start)
    _step(start, tmp_path, 0, "A", "A", True)
    walk(start, (), 0, {0: "A"}, frozenset())
    start.close()
    assert walked > 10_000


@pytest.mark.parametrize("rerun", [False, True])
def test_reads_in_any_order_of_dates_find_each_change_once(tmp_path, monkeypatch, rerun):
    """Four dates are swept, the first is read with the board at A, then any three reads follow.

    The rule: a read of a date older than one already read finds nothing and is not remembered. Any
    other read finds the difference between its board and the last one read on an earlier date.
    With ``rerun`` the sweep of a date is repeated just before and just after each read of it.
    """
    monkeypatch.setattr(read.letter, "write_text_atomic", lambda path, text: None)
    walked = 0

    def walk(conn, boards: tuple, path: tuple, seen: tuple, expected: frozenset) -> None:
        nonlocal walked
        for day in range(4):
            fork = sqlite3.connect(":memory:", isolation_level=None)
            fork.row_factory = sqlite3.Row
            conn.backup(fork)
            if rerun:
                _step(fork, tmp_path, day, boards[day], boards[day], False)
            on, now = DAY1 + timedelta(days=day), NOW1 + timedelta(days=day)
            read.write_read(fork, on=on, model=MODEL, out_dir=tmp_path, drafter=Stub(""), now=now)
            if rerun:
                _step(fork, tmp_path, day, boards[day], boards[day], False)
            now_seen, now_expected = seen, expected
            if day >= seen[-1]:
                now_seen = tuple(sorted({*seen, day}))
                before = boards[now_seen[-2]] if len(now_seen) > 1 else boards[day]
                if before != boards[day]:
                    now_expected = expected | {(on.isoformat(), before, boards[day])}
            found = _moves(fork)
            assert len(found) == len(set(found)) and set(found) == now_expected, (
                boards,
                (*path, day),
            )
            walked += 1
            if len(path) < 2:
                walk(fork, boards, (*path, day), now_seen, now_expected)
            fork.close()

    empty = store.connect(tmp_path / "hub.db")
    store.migrate(empty)
    for later in product("ABC", repeat=3):
        if "C" in later and "B" not in later[: later.index("C")]:
            continue  # the same boards as with B and C exchanged
        boards = ("A", *later)
        start = sqlite3.connect(":memory:", isolation_level=None)
        start.row_factory = sqlite3.Row
        empty.backup(start)
        for day, board in enumerate(boards):
            _step(start, tmp_path, day, board, board, day == 0)
        walk(start, boards, (), (0,), frozenset())
        start.close()
    empty.close()
    assert walked == 14 * (4 + 16 + 64)


LONG_BOARD_ROW = "| Fixture Guest {g} | {position} | 2026-01-15 | #90{n} |\n"


def _long_board(fifth: str) -> str:
    rows = "".join(
        LONG_BOARD_ROW.format(
            g=g, n=n, position=f"A deliberately long synthetic stance number {n} on the long end"
        )
        for n, g in enumerate("ABCD", start=1)
    )
    rows += LONG_BOARD_ROW.format(g="E", n=5, position=fifth)
    return (
        "# Themes\n\n## The long end\n`long-end-yields`\n\n"
        "| Guest | Position | Since | Episode |\n|---|---|---|---|\n" + rows
    )


def test_theme_state_is_stored_from_the_structured_fields_not_the_truncated_summary(
    db, tmp_path, roots
):
    board = roots["mv_analyst_root"] / "index" / "themes.md"
    board.write_text(_long_board("Guest E stance before"), encoding="utf-8")
    _thesis(db, MAPPED_VIEW)
    first = _sweep(db, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    assert first.theme_axes["long-end-yields"]["state"]["positions"][4] == {
        "guest": "Fixture Guest E",
        "position": "Guest E stance before",
        "since": "2026-01-15",
        "episode": "#905",
    }
    # The producer's summary is truncated before the fifth guest: it cannot see this change.
    candidate = next(
        c
        for c in producers.mv_analyst_candidates(roots["mv_analyst_root"]).candidates
        if c.kind == "theme_axis"
    )
    assert candidate.summary.endswith("...") and "Guest E" not in candidate.summary
    board.write_text(_long_board("Guest E stance after"), encoding="utf-8")
    _sweep(db, tmp_path, roots, DAY2, NOW2, _pack(NOW2))
    stored = json.loads(
        db.execute("SELECT theme_axes FROM sweep_runs WHERE sweep_date = '2026-03-05'").fetchone()[
            0
        ]
    )
    assert stored["long-end-yields"]["state"]["positions"][4]["position"] == "Guest E stance after"
    found = [f for f in _plan(db).findings if f.kind == read.THEME_VS_THESIS]
    assert len(found) == 1
    assert found[0].evidence["prior"]["positions"][4]["position"] == "Guest E stance before"
    assert found[0].evidence["new"]["positions"][4]["position"] == "Guest E stance after"


def test_an_alert_going_to_triggered_on_a_name_with_no_view_yields_nothing(db, tmp_path, roots):
    day2 = _pack(NOW2, statuses={"ZZLONE level": "triggered_recently"})
    _two_days(db, tmp_path, roots, views=(MAPPED_VIEW, UNMAPPED_VIEW), day2=day2)
    plan = _plan(db)
    assert read.STATUS_CHANGE_ON_THESIS not in _kinds(plan)
    check = next(c for c in plan.checks if c.name == "status-changes")
    assert check.status == sweep.LIMITED
    assert "0 finding(s) on a watched name, 1 on a name no view watches" in check.summary


def test_an_alert_going_to_triggered_on_a_watched_name_is_a_finding(db, tmp_path, roots):
    day2 = _pack(NOW2, statuses={"ZZHELD level": "triggered_recently"})
    _two_days(db, tmp_path, roots, day2=day2)
    found = [f for f in _plan(db).findings if f.kind == read.STATUS_CHANGE_ON_THESIS]
    assert len(found) == 1
    evidence = found[0].evidence
    assert evidence["view_id"] == "synthetic-long-end"
    assert evidence["alert"] == "ZZHELD level" and evidence["symbol"] == "ZZHELD"
    assert evidence["prior"]["state"] == "armed"
    assert evidence["new"]["state"] == "triggered_recently"


def test_a_stale_alert_is_unknown_never_a_change(db, tmp_path, roots):
    day2 = _pack(NOW2, statuses={"ZZHELD level": "triggered_recently"}, checked_hours=30)
    _two_days(db, tmp_path, roots, day2=day2)
    plan = _plan(db)
    assert read.STATUS_CHANGE_ON_THESIS not in _kinds(plan)
    check = next(c for c in plan.checks if c.name == "status-changes")
    # Both alerts are stale on day two, and an armed trigger signal is never known.
    assert "3 unknown (stale or unmeasured)" in check.lines[1]


def test_trigger_and_zone_changes_wait_for_pack_1_8(db, tmp_path, roots):
    day2 = _pack(NOW2, zone="in_zone", signals={"Synthetic unwatched ladder": "hit"})
    _two_days(db, tmp_path, roots, day2=day2)
    plan = _plan(db)
    assert read.STATUS_CHANGE_ON_THESIS not in _kinds(plan)
    check = next(c for c in plan.checks if c.name == "status-changes")
    assert check.lines[0] == (
        "alerts only: trigger and zone changes are not tied to a thesis until pack 1.8"
        " (2 such change(s) not considered)"
    )


def test_status_changes_need_a_recorded_generation(db, tmp_path, roots):
    _thesis(db, MAPPED_VIEW)
    _sweep(db, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    _sweep(db, tmp_path, roots, DAY2, NOW2, _pack(NOW2), record=False)
    check = next(c for c in _plan(db).checks if c.name == "status-changes")
    assert check.status == sweep.NOT_RUN
    assert "used no recorded pack generation" in check.summary


# --- calendar and upkeep ------------------------------------------------------------------------


def test_an_event_for_a_held_symbol_inside_the_window_is_a_calendar_finding(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    found = [f for f in _plan(db).findings if f.kind == read.EVENT_WINDOW]
    assert [(f.evidence["symbol"], f.evidence["date"], f.evidence["days_out"]) for f in found] == [
        ("ZZHELD", "2026-03-08", 3)
    ]
    assert found[0].deadline == "2026-03-08"
    wide = [
        f
        for f in _plan(db, settings=read.Settings(event_window_days=14)).findings
        if f.kind == read.EVENT_WINDOW
    ]
    assert [f.evidence["date"] for f in wide] == ["2026-03-08", "2026-03-18"]


def test_an_event_identity_ignores_the_days_out(db, tmp_path, roots):
    finding = read.ReadFinding(
        read.EVENT_WINDOW, "ZZHELD|2026-03-08|x", "s", {"symbol": "ZZHELD", "days_out": 3}
    )
    later = read.ReadFinding(
        read.EVENT_WINDOW, "ZZHELD|2026-03-08|x", "s", {"symbol": "ZZHELD", "days_out": 2}
    )
    assert finding.identity == later.identity


def test_alert_noise_is_a_lower_bound_and_unwatched_triggers_are_upkeep(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    plan = _plan(db)
    noise = [f for f in plan.findings if f.kind == read.ALERT_NOISE]
    assert [(f.evidence["alert"], f.evidence["at_least"]) for f in noise] == [("ZZHELD level", 3)]
    unwatched = sorted(
        (f.evidence["trigger"], f.evidence["signal"])
        for f in plan.findings
        if f.kind == read.NOTHING_WATCHING
    )
    assert unwatched == [
        ("Synthetic disarmed ladder", "disarmed"),
        ("Synthetic unwatched ladder", "unwatched"),
    ]
    text = _read(db, tmp_path).text
    upkeep = _section(text, "## Dashboard upkeep")
    assert "alert ZZHELD level (ZZHELD) fired at least 3 times in the last 7 days" in upkeep


# --- the page -----------------------------------------------------------------------------------


def test_a_quiet_fully_covered_day_writes_no_read_and_calls_no_model(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, day2=_quiet_pack(NOW2))
    stub = Stub()
    outcome = _read(db, tmp_path, drafter=stub)
    assert outcome.plan.coverage == sweep.COMPLETE
    assert outcome.activity == "quiet" and outcome.path is None and outcome.text is None
    assert not (tmp_path / "out" / "reads" / "2026-03-05.md").exists()
    assert stub.calls == []
    assert _activity(db) == "quiet"


def test_upkeep_alone_does_not_make_a_page_but_is_recorded(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, day2=_pack(NOW2, events=[]))
    outcome = _read(db, tmp_path)
    assert outcome.activity == "quiet" and outcome.path is None
    rows = _read_rows(db)
    assert sorted(r["kind"] for r in rows) == [
        read.ALERT_NOISE,
        read.NOTHING_WATCHING,
        read.NOTHING_WATCHING,
    ]
    assert {r["status"] for r in rows} == {"new"}


def test_an_incomplete_day_writes_a_read_that_says_what_was_not_checked(db, tmp_path, roots):
    _thesis(db, MAPPED_VIEW)
    _sweep(db, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    stale = _quiet_pack(NOW2 - timedelta(hours=29))
    _sweep(db, tmp_path, roots, DAY2, NOW2, stale, record=False)
    stub = Stub()
    outcome = _read(db, tmp_path, drafter=stub)
    assert outcome.activity == "active"
    text = (tmp_path / "out" / "reads" / "2026-03-05.md").read_text(encoding="utf-8")
    assert text == outcome.text
    coverage = _section(text, "## Coverage")
    assert "coverage: incomplete (not checked: pack (stale: age 1d 6h" in coverage
    assert "calendar (not run: the run's pack was not fresh" in coverage
    assert "No finding qualified on 2026-03-05. This is not an all-clear" in text
    assert "No model call" in text
    assert stub.calls == []
    assert _activity(db) == "active"


def test_an_empty_drafter_answer_leaves_every_deterministic_line(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    outcome = _read(db, tmp_path, drafter=Stub(""))
    text = outcome.text
    assert outcome.draft.note == "the drafter returned nothing"
    assert "Drafter: the drafter returned nothing; every drafted slot says (not drafted)." in text
    assert "coverage: complete (every check ran)" in text
    block = _section(text, "## Thesis changes")
    assert "### F1 theme_vs_thesis: theme long-end-yields moved" in block
    assert "- source: " in block and "themes.md, as of " in block
    assert "- prior view: Synthetic long-end view (synthetic-long-end): A synthetic claim" in block
    assert f"was Fixture Guest A: {OLD_POSITION}" in block
    assert f"now Fixture Guest A: {NEW_POSITION}" in block
    assert "- what it may mean (drafted): (not drafted)" in block
    assert "- open question (drafted): (not drafted)" in block
    assert re.search(r"^- evidence [0-9a-f]{12}, recorded as theme_vs_thesis ", block, re.M)
    calendar = _section(text, "## Calendar")
    assert "### F2 event_window: ZZHELD: Synthetic earnings on 2026-03-08" in calendar
    assert "- what it may mean (drafted): (not drafted)" in calendar
    asks = _section(text, "## Would have asked about")
    assert "- F1 theme_vs_thesis: thesis or position invalidation risk" in asks
    assert (tmp_path / "out" / "reads" / "2026-03-05.md").read_text(encoding="utf-8") == text


def test_a_failing_drafter_still_writes_the_page(db, tmp_path, roots):
    def boom(prompt):
        raise RuntimeError("synthetic outage")

    _two_days(db, tmp_path, roots, move=True)
    outcome = _read(db, tmp_path, drafter=Stub(boom))
    assert outcome.draft.note == "the drafter failed: RuntimeError: synthetic outage"
    assert "### F1 theme_vs_thesis" in outcome.text
    assert outcome.path is not None and outcome.path.is_file()


def test_drafted_lines_sit_between_deterministic_lines(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    stub = Stub()
    text = _read(db, tmp_path, drafter=stub).text
    lines = text.splitlines()
    at = lines.index("- what it may mean (drafted): Synthetic meaning 1.")
    assert lines[at - 1].startswith("- new evidence: ")
    assert lines[at + 1] == "- open question (drafted): Synthetic question 1?"
    assert lines[at + 2].startswith("- evidence ")
    prompt, model = stub.calls[0]
    assert model == MODEL
    assert "F1 [theme_vs_thesis]" in prompt and "F2 [event_window]" in prompt
    assert "alert_noise" not in prompt and "nothing_watching" not in prompt


def test_dashboard_upkeep_is_never_in_would_have_asked_about(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    text = _read(db, tmp_path).text
    assert "alert_noise" in _section(text, "## Dashboard upkeep")
    asks = _section(text, "## Would have asked about")
    assert "Shadow asks: listed here, never sent." in asks
    assert "- none: no finding on this page meets the ask bar" in asks
    assert "alert_noise" not in asks and "nothing_watching" not in asks
    assert "event_window" not in asks


def test_composing_a_read_queues_its_findings_and_records_them(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    outcome = _read(db, tmp_path)
    rows = {r["kind"]: r for r in _read_rows(db)}
    theme = rows[read.THEME_VS_THESIS]
    assert theme["status"] == "queued"
    assert theme["queued_evidence_identity"] == theme["evidence_identity"]
    assert {r["status"] for r in _read_rows(db)} == {"queued"}
    assert outcome.queued == len(_read_rows(db)) == 5
    assert _activity(db) == "active"


def test_a_rerun_rewrites_the_same_page_and_queues_nothing_twice(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    first = _read(db, tmp_path)
    before = _read_rows(db)
    second = _read(db, tmp_path)
    assert second.text == first.text
    assert second.queued == 0
    assert _read_rows(db) == before


def test_a_read_closed_finding_stays_off_the_page(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    row = db.execute(
        "SELECT id, evidence_identity FROM findings WHERE kind = 'theme_vs_thesis'"
    ).fetchone()
    store.set_finding_status(db, row["id"], "read", delivered_evidence_identity=row[1])
    text = _read(db, tmp_path).text
    assert "theme_vs_thesis" not in _section(text, "## Thesis changes")
    assert "1 finding(s) already read, raised or closed are not repeated." in text


def test_a_quiet_rerun_preserves_the_earlier_queued_page(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    first = _read(db, tmp_path)
    page = first.path
    assert page.is_file()
    _move_axis(roots, NEW_POSITION, OLD_POSITION)
    _sweep(db, tmp_path, roots, DAY2, NOW2, _quiet_pack(NOW2 + timedelta(minutes=30)))
    outcome = _read(db, tmp_path)
    assert outcome.activity == "active" and outcome.removed is None
    assert page.is_file()
    assert outcome.queued == 0
    expected = [f.evidence for f in first.plan.drafted]
    assert [f.evidence for f in outcome.plan.drafted] == expected


def test_a_dry_run_writes_nothing_and_calls_no_model(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    before = list(db.iterdump())
    stub = Stub()
    outcome = _read(db, tmp_path, drafter=stub, dry_run=True)
    assert list(db.iterdump()) == before
    assert not (tmp_path / "out").exists()
    assert stub.calls == []
    assert "Dry run: no model call." in outcome.text
    assert "### F1 theme_vs_thesis" in outcome.text
    assert _activity(db) is None


def test_the_read_uses_the_run_never_files_that_changed_later(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    ic.store_cached_pack(_quiet_pack(NOW2 + timedelta(hours=1)), tmp_path / "data" / "ic")
    _move_axis(roots, NEW_POSITION, OLD_POSITION)
    kinds = _kinds(_plan(db))
    assert read.THEME_VS_THESIS in kinds and read.EVENT_WINDOW in kinds


@pytest.mark.parametrize("kind", [read.EVENT_WINDOW, read.THEME_VS_THESIS])
def test_duplicate_qualifying_findings_keep_one_page_entry(db, tmp_path, roots, kind):
    pack = _quiet_pack(NOW2)
    views = (MAPPED_VIEW,)
    if kind == read.EVENT_WINDOW:
        event = _pack(NOW2)["upcoming_events"][0]
        pack["upcoming_events"] = [event, dict(event)]
    else:
        views = (MAPPED_VIEW, MAPPED_VIEW)
    _two_days(db, tmp_path, roots, views=views, move=kind == read.THEME_VS_THESIS, day2=pack)
    outcome = _read(db, tmp_path)
    found = [f for f in outcome.plan.drafted if f.kind == kind]
    assert len(found) == 1, "a duplicated qualifying key must retain one finding"
    assert outcome.activity == "active" and outcome.path.is_file()
    assert outcome.text.count(f" {kind}: ") >= 1
    assert outcome.queued == 1


def test_conflicting_duplicate_events_keep_one_and_mark_calendar_not_run(db, tmp_path, roots):
    event = _pack(NOW2)["upcoming_events"][0]
    pack = _quiet_pack(NOW2)
    pack["upcoming_events"] = [event, {**event, "importance": "low"}]
    _two_days(db, tmp_path, roots, day2=pack)
    outcome = _read(db, tmp_path)
    calendar = next(c for c in outcome.plan.checks if c.name == "calendar")
    assert calendar.status == sweep.NOT_RUN, "conflicting evidence must not claim coverage"
    assert "conflicting duplicate finding key(s)" in calendar.summary
    assert outcome.plan.coverage == sweep.INCOMPLETE
    assert len(outcome.plan.drafted) == 1


def test_a_watched_alert_returning_to_armed_is_not_a_finding(db, tmp_path, roots):
    _thesis(db, MAPPED_VIEW)
    _sweep(
        db,
        tmp_path,
        roots,
        DAY1,
        NOW1,
        _quiet_pack(NOW1, statuses={"ZZHELD level": "triggered_recently"}),
    )
    _sweep(db, tmp_path, roots, DAY2, NOW2, _quiet_pack(NOW2))
    outcome = _read(db, tmp_path)
    assert read.STATUS_CHANGE_ON_THESIS not in _kinds(outcome.plan)
    assert outcome.activity == "quiet" and outcome.path is None


def test_an_earlier_named_run_never_uses_the_newer_run(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    stub = Stub()
    outcome = _read(db, tmp_path, on=DAY1, drafter=stub)
    assert outcome.plan.run.name == "sweep-2026-03-04"
    assert datetime.fromisoformat(outcome.plan.run.pack_generation) == NOW1 - timedelta(hours=1)
    assert read.THEME_VS_THESIS not in _kinds(outcome.plan)
    assert "Composed from sweep-2026-03-04 " in outcome.text
    assert all(NEW_POSITION not in prompt for prompt, _ in stub.calls)


def test_a_later_theme_state_is_never_the_prior_for_an_earlier_read(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, day2=_quiet_pack(NOW2))
    _move_axis(roots)
    later = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, later.date(), later, _quiet_pack(later))
    outcome = _read(db, tmp_path)
    assert read.THEME_VS_THESIS not in _kinds(outcome.plan)
    assert outcome.activity == "quiet" and outcome.path is None


@pytest.mark.parametrize("kind", [read.THEME_VS_THESIS, read.STATUS_CHANGE_ON_THESIS])
def test_a_different_thesis_change_after_delivery_is_eligible_once(db, tmp_path, roots, kind):
    status_change = kind == read.STATUS_CHANGE_ON_THESIS
    pack = _quiet_pack(NOW2, statuses={"ZZHELD level": "approaching"} if status_change else {})
    _two_days(db, tmp_path, roots, move=not status_change, day2=pack)
    _read(db, tmp_path)
    row = db.execute(
        "SELECT id, evidence_identity FROM findings WHERE kind = ?", (kind,)
    ).fetchone()
    store.set_finding_status(
        db, row["id"], "read", delivered_evidence_identity=row["evidence_identity"]
    )
    later = NOW2 + timedelta(days=1)
    if not status_change:
        _move_axis(roots, NEW_POSITION, "A materially different synthetic position")
    _sweep(
        db,
        tmp_path,
        roots,
        later.date(),
        later,
        _quiet_pack(
            later, statuses={"ZZHELD level": "triggered_recently"} if status_change else {}
        ),
    )
    outcome = _read(db, tmp_path, on=later.date())
    changes = [f for f in outcome.plan.drafted if f.kind == kind]
    assert len(changes) == 1, "a different change after delivery must be eligible"
    second = db.execute(
        "SELECT id, evidence_identity FROM findings WHERE kind = ? AND status = 'queued'", (kind,)
    ).fetchone()
    store.set_finding_status(
        db, second["id"], "read", delivered_evidence_identity=second["evidence_identity"]
    )
    assert _read(db, tmp_path, on=later.date()).activity == "quiet"
    later += timedelta(days=1)
    _sweep(
        db,
        tmp_path,
        roots,
        later.date(),
        later,
        _quiet_pack(
            later, statuses={"ZZHELD level": "triggered_recently"} if status_change else {}
        ),
    )
    assert _read(db, tmp_path, on=later.date()).activity == "quiet"


def test_a_later_quiet_day_includes_pending_queued_evidence(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True, day2=_quiet_pack(NOW2))
    first = _read(db, tmp_path)
    later = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, later.date(), later, _quiet_pack(later))
    stub = Stub()
    outcome = _read(db, tmp_path, on=later.date(), drafter=stub)
    assert outcome.activity == "active", "pending delivery must survive a quiet day"
    assert outcome.path.is_file() and stub.calls
    assert outcome.queued == 0
    expected = [f.evidence for f in first.plan.drafted]
    assert [f.evidence for f in outcome.plan.drafted] == expected
    assert "sweep-2026-03-05" in outcome.text


def test_a_new_pack_does_not_reopen_an_unchanged_dismissed_event(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    _read(db, tmp_path)
    row = db.execute("SELECT id FROM findings WHERE kind = 'event_window'").fetchone()
    store.set_finding_status(db, row["id"], "dismissed")
    later = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, later.date(), later, _pack(later))
    outcome = _read(db, tmp_path, on=later.date())
    assert not any(f.kind == read.EVENT_WINDOW for f in outcome.plan.eligible), (
        "new generation provenance must not reopen the same dismissed event"
    )
    status = db.execute("SELECT status FROM findings WHERE id = ?", (row["id"],)).fetchone()
    assert status["status"] == "dismissed"


@pytest.mark.parametrize(
    ("offset", "window"),
    [(4, 7), (1, 1)],
    ids=["past-event", "outside-window"],
)
def test_queued_events_must_still_be_inside_the_read_window(db, tmp_path, roots, offset, window):
    _two_days(db, tmp_path, roots)
    _read(db, tmp_path)
    later = NOW2 + timedelta(days=offset)
    _sweep(db, tmp_path, roots, later.date(), later, _quiet_pack(later))
    stub = Stub()
    outcome = _read(
        db,
        tmp_path,
        on=later.date(),
        settings=read.Settings(event_window_days=window),
        drafter=stub,
    )
    assert outcome.plan.coverage == sweep.COMPLETE
    assert not outcome.plan.drafted, "an elapsed or out-of-window queued event is not current"
    assert outcome.activity == "quiet" and not stub.calls
    row = db.execute("SELECT status FROM findings WHERE kind = 'event_window'").fetchone()
    assert row["status"] == "queued", "omitting stale evidence must not change its lifecycle"


def test_queued_upkeep_must_still_qualify_in_the_named_runs_pack(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    _read(db, tmp_path)
    later = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, later.date(), later, _quiet_pack(later))
    outcome = _read(db, tmp_path, on=later.date())
    assert outcome.activity == "active"
    assert not any(f.group == read.UPKEEP for f in outcome.plan.eligible), (
        "resolved upkeep must not survive merely because delivery is pending"
    )
    assert "fired at least" not in _section(outcome.text, "## Dashboard upkeep")


def test_queued_event_days_out_tracks_the_named_read_date(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    first = _read(db, tmp_path)
    original = next(f for f in first.plan.drafted if f.kind == read.EVENT_WINDOW)
    later = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, later.date(), later, _quiet_pack(later))
    outcome = _read(db, tmp_path, on=later.date())
    carried = next(f for f in outcome.plan.drafted if f.kind == read.EVENT_WINDOW)
    assert carried.evidence["days_out"] == 2, "calendar offset must use the named run's date"
    assert carried.identity == original.identity
    assert outcome.queued == 0


def test_recomposing_a_b_a_b_keeps_each_runs_queued_evidence_revision(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    _read(db, tmp_path)
    a = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, a.date(), a, _quiet_pack(a))
    first_a = _read(db, tmp_path, on=a.date())
    b = a + timedelta(days=1)
    pack = _pack(b)
    pack["upcoming_events"][0]["importance"] = "critical"
    _sweep(db, tmp_path, roots, b.date(), b, pack)
    first_b = _read(db, tmp_path, on=b.date())

    def event(outcome):
        return next(f for f in outcome.plan.drafted if f.kind == read.EVENT_WINDOW)

    evidence_a, evidence_b = event(first_a).evidence, event(first_b).evidence
    assert evidence_a["importance"] != evidence_b["importance"]
    again_a = _read(db, tmp_path, on=a.date())
    assert event(again_a).evidence == evidence_a, "an earlier read must not import later evidence"
    stored = db.execute("SELECT evidence FROM findings WHERE kind = 'event_window'").fetchone()
    assert json.loads(stored["evidence"]) == evidence_b, (
        "historical composition must not roll the current evidence back"
    )
    again_b = _read(db, tmp_path, on=b.date())
    assert event(again_b).evidence == evidence_b, "A to B to A to B must preserve both revisions"
    assert again_a.queued == again_b.queued == 0


def test_first_historical_composition_uses_an_earlier_saved_revision(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    original = _read(db, tmp_path)
    earlier = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, earlier.date(), earlier, _quiet_pack(earlier))
    later = earlier + timedelta(days=1)
    pack = _pack(later)
    pack["upcoming_events"][0]["importance"] = "critical"
    _sweep(db, tmp_path, roots, later.date(), later, pack)
    _read(db, tmp_path, on=later.date())
    outcome = _read(db, tmp_path, on=earlier.date())
    event = next(f for f in outcome.plan.drafted if f.kind == read.EVENT_WINDOW)
    old = next(f for f in original.plan.drafted if f.kind == read.EVENT_WINDOW)
    assert event.evidence["importance"] == old.evidence["importance"], (
        "even a first historical composition must exclude a later revision"
    )


@pytest.mark.parametrize("kind", [read.THEME_VS_THESIS, read.STATUS_CHANGE_ON_THESIS])
def test_carried_thesis_findings_keep_the_original_view_snapshot(db, tmp_path, roots, kind):
    status = kind == read.STATUS_CHANGE_ON_THESIS
    _two_days(
        db,
        tmp_path,
        roots,
        move=not status,
        day2=_quiet_pack(NOW2, statuses={"ZZHELD level": "approaching"} if status else {}),
    )
    first = _read(db, tmp_path)
    original = next(f for f in first.plan.drafted if f.kind == kind)
    revised = MAPPED_VIEW.replace(
        "A synthetic claim that the long end moves on term premium.",
        "A revised synthetic claim that is not the prior view.",
    )
    _thesis(db, revised)
    later = NOW2 + timedelta(days=1)
    _sweep(
        db,
        tmp_path,
        roots,
        later.date(),
        later,
        _quiet_pack(later, statuses={"ZZHELD level": "approaching"} if status else {}),
    )
    stub = Stub()
    outcome = _read(db, tmp_path, on=later.date(), drafter=stub)
    carried = next(f for f in outcome.plan.drafted if f.kind == kind)
    assert carried.evidence == original.evidence
    assert "term premium." in _section(outcome.text, "## Thesis changes"), (
        "the prior view must come from the finding's original view snapshot"
    )
    assert "A revised synthetic claim" not in outcome.text
    assert "A revised synthetic claim" not in stub.calls[0][0]
    assert "term premium." in stub.calls[0][0]


@pytest.mark.parametrize("kind", [read.THEME_VS_THESIS, read.STATUS_CHANGE_ON_THESIS])
def test_a_separate_repeat_transition_is_new_but_its_reread_is_not(db, tmp_path, roots, kind):
    status = kind == read.STATUS_CHANGE_ON_THESIS
    _two_days(
        db,
        tmp_path,
        roots,
        move=not status,
        day2=_quiet_pack(NOW2, statuses={"ZZHELD level": "approaching"} if status else {}),
    )

    def deliver(outcome):
        finding = next(f for f in outcome.plan.drafted if f.kind == kind)
        row = db.execute(
            "SELECT id FROM findings WHERE kind = ? AND subject_key = ?",
            finding.key,
        ).fetchone()
        store.set_finding_status(
            db, row["id"], "read", delivered_evidence_identity=finding.identity
        )
        return finding

    first = deliver(_read(db, tmp_path))
    assert _read(db, tmp_path).activity == "quiet", "rereading a delivered transition is quiet"
    back = NOW2 + timedelta(days=1)
    if not status:
        _move_axis(roots, NEW_POSITION, OLD_POSITION)
    _sweep(db, tmp_path, roots, back.date(), back, _quiet_pack(back))
    back_read = _read(db, tmp_path, on=back.date())
    if not status:
        deliver(back_read)
    again = back + timedelta(days=1)
    if not status:
        _move_axis(roots)
    _sweep(
        db,
        tmp_path,
        roots,
        again.date(),
        again,
        _quiet_pack(again, statuses={"ZZHELD level": "approaching"} if status else {}),
    )
    outcome = _read(db, tmp_path, on=again.date())
    changes = [f for f in outcome.plan.drafted if f.kind == kind]
    assert len(changes) == 1, "a separate A to B transition must be eligible after delivery"
    assert changes[0].subject_key != first.subject_key
    deliver(outcome)
    assert _read(db, tmp_path, on=again.date()).activity == "quiet"


def test_carry_over_uses_run_date_not_the_compositions_utc_date(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True, day2=_quiet_pack(NOW2))
    original = read.write_read(
        db,
        on=DAY2,
        model=MODEL,
        out_dir=tmp_path / "out" / "reads",
        drafter=Stub(),
        now=NOW2 + timedelta(days=3),
    )
    later = NOW2 + timedelta(days=1)
    _sweep(db, tmp_path, roots, later.date(), later, _quiet_pack(later))
    outcome = _read(db, tmp_path, on=later.date())
    assert outcome.plan.drafted == original.plan.drafted, (
        "carry-over admission must use the originating run date, not first_seen_at in UTC"
    )


# --- refusals and failure paths -----------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5",
        "Claude-test-model",
        "claude",
        "claude-",
        " claude-test-model",
        "claude-test-model ",
        "claude-test model",
        "claude-Test",
        "sonnet",
        "",
        None,
    ],
)
def test_a_model_that_is_not_claude_is_refused_before_anything_runs(db, tmp_path, roots, model):
    _two_days(db, tmp_path, roots, move=True)
    stub = Stub()
    with pytest.raises(read.ReadError, match="does not name a Claude model"):
        _read(db, tmp_path, drafter=stub, model=model)
    assert stub.calls == []
    assert _read_rows(db) == []
    assert _activity(db) is None
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("model", ["claude-test-model", "claude-x-1", "claude-test-4.5"])
def test_a_claude_model_id_is_accepted(model):
    assert read.check_model(model) == model


def test_a_missing_run_refuses_and_names_hub_sweep(db, tmp_path):
    with pytest.raises(read.ReadError, match=r"run `hub sweep --date 2026-03-05` first"):
        _read(db, tmp_path)


def test_a_store_below_0012_refuses_and_names_the_migration(tmp_path):
    conn = store.connect(tmp_path / "old.db")
    try:
        store.migrate(conn, [m for m in store.load_migrations() if m.version < 12])
        with pytest.raises(read.ReadError, match="run `hub db migrate`"):
            _read(conn, tmp_path)
    finally:
        conn.close()


def test_a_run_recorded_without_read_inputs_refuses(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    db.execute("UPDATE sweep_runs SET read_inputs = NULL WHERE sweep_date = '2026-03-05'")
    with pytest.raises(read.ReadError, match="recorded without the read's inputs"):
        _read(db, tmp_path)


def test_a_sweep_rerun_while_the_read_is_composed_makes_it_refuse(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)

    def rerun(prompt):
        _sweep(db, tmp_path, roots, DAY2, NOW2)
        return _answer(prompt)

    with pytest.raises(read.ReadError, match="changed while the read was composed"):
        _read(db, tmp_path, drafter=Stub(rerun))
    assert _read_rows(db) == []
    assert _activity(db) is None
    assert not (tmp_path / "out").exists()


def test_a_finding_closed_while_the_read_is_composed_makes_it_refuse(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    page = _read(db, tmp_path).path
    first = page.read_text(encoding="utf-8")

    def dismiss(prompt):
        row = db.execute("SELECT id FROM findings WHERE kind = 'theme_vs_thesis'").fetchone()
        store.set_finding_status(db, row["id"], "dismissed")
        return _answer(prompt)

    with pytest.raises(read.ReadError, match="a finding's status changed while the read was"):
        _read(db, tmp_path, drafter=Stub(dismiss))
    assert page.read_text(encoding="utf-8") == first
    assert {r["status"] for r in _read_rows(db)} == {"queued", "dismissed"}


def test_the_read_owns_its_transaction(db, tmp_path, roots):
    _two_days(db, tmp_path, roots)
    db.execute("BEGIN")
    try:
        with pytest.raises(read.ReadError, match="owns its transaction"):
            _read(db, tmp_path)
    finally:
        db.execute("ROLLBACK")


def test_a_stop_after_the_commit_is_repaired_by_the_rerun(db, tmp_path, roots, monkeypatch):
    _two_days(db, tmp_path, roots, move=True)

    def fail(path, text):
        raise OSError("synthetic disk full")

    monkeypatch.setattr(read.letter, "write_text_atomic", fail)
    with pytest.raises(read.ReadError, match="recorded but its page was not written"):
        _read(db, tmp_path)
    queued = _read_rows(db)
    assert {r["status"] for r in queued} == {"queued"}
    assert _activity(db) == "active"
    assert not (tmp_path / "out" / "reads" / "2026-03-05.md").exists()
    monkeypatch.undo()
    outcome = _read(db, tmp_path)
    assert outcome.path.is_file() and outcome.queued == 0
    assert _read_rows(db) == queued


def test_a_second_writer_holding_the_store_fails_the_read_without_partial_writes(
    db, tmp_path, roots
):
    _two_days(db, tmp_path, roots, move=True)
    path = tmp_path / "data" / "hub.db"
    holder = sqlite3.connect(path, isolation_level=None)
    other = sqlite3.connect(path, isolation_level=None, timeout=0.05)
    other.row_factory = sqlite3.Row
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            _read(other, tmp_path)
        holder.execute("ROLLBACK")
        assert _read_rows(db) == []
        assert _activity(db) is None
        assert not (tmp_path / "out").exists()
        assert _read(other, tmp_path).path.is_file()
        assert _activity(db) == "active"
    finally:
        holder.close()
        other.close()


def test_an_incomplete_run_is_never_quiet(db, tmp_path, roots):
    _thesis(db, MAPPED_VIEW)
    _sweep(db, tmp_path, roots, DAY2, NOW2)  # no pack: incomplete
    outcome = _read(db, tmp_path)
    assert outcome.activity == "active"
    assert outcome.plan.run.coverage == sweep.INCOMPLETE


# --- the drafter's grammar and the production drafter ---------------------------------------------


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("f1 meaning: Synthetic.", "case"),
        ("F1 Meaning: Synthetic.", "case"),
        ("F1  meaning: Synthetic.", "spacing"),
        (" F1 meaning: Synthetic.", "spacing"),
        ("F1 meaning:Synthetic.", "spacing"),
        ("F1 meaning: Synthetic. ", "spacing"),
        ("- F1 meaning: Synthetic.", "bullet"),
        ("* F1 meaning: Synthetic.", "bullet"),
        ("1. F1 meaning: Synthetic.", "bullet"),
        ("```", "fence"),
        ("~~~text", "fence"),
        ("F1 meaning:", "empty text"),
        ("F1 meaning:   ", "empty text"),
        ("F3 meaning: Synthetic.", "unknown finding"),
        ("F0 meaning: Synthetic.", "unknown finding"),
        ("F1 meaning: " + "x" * 301, "too long"),
        ("F1 summary: Synthetic.", "not a draft line"),
        ("Here is the draft.", "not a draft line"),
        ("# F1 meaning: Synthetic.", "not a draft line"),
    ],
)
def test_a_draft_line_outside_the_grammar_is_refused_by_name(line, reason):
    draft = read.parse_draft(line, {1, 2})
    assert draft.texts == {}
    assert draft.refused == [(line, reason)]


def test_the_draft_grammar_accepts_its_two_forms_and_refuses_a_repeat():
    text = "F1 meaning: One.\n\nF1 question: Two?\r\nF2 meaning: Three.\nF1 meaning: Again.\n"
    draft = read.parse_draft(text, {1, 2})
    assert draft.texts == {
        (1, "meaning"): "One.",
        (1, "question"): "Two?",
        (2, "meaning"): "Three.",
    }
    assert draft.refused == [("F1 meaning: Again.", "repeated")]


def test_refused_draft_lines_are_counted_on_the_page(db, tmp_path, roots):
    _two_days(db, tmp_path, roots, move=True)
    answer = "- F1 meaning: Bulleted.\nF1 question: Kept?\n```\n"
    text = _read(db, tmp_path, drafter=Stub(answer)).text
    assert "Drafter: 2 line(s) refused (bullet 1, fence 1)." in text
    assert "- what it may mean (drafted): (not drafted)" in text
    assert "- open question (drafted): Kept?" in text


def _fake_run(seen, *, returncode=0, stdout=b"F1 meaning: x\n", stderr=b"", raises=None):
    def run(argv, *, input, capture_output, timeout, cwd, env):
        seen.append({"argv": argv[:3], "input": input, "timeout": timeout})
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    return run


def _found(monkeypatch):
    monkeypatch.setattr(model_call.shutil, "which", lambda name: f"/synthetic/bin/{name}")


def test_the_production_drafter_runs_claude_and_no_variable_swaps_it(monkeypatch):
    seen: list[dict] = []
    _found(monkeypatch)
    monkeypatch.setattr(read.subprocess, "run", _fake_run(seen))
    monkeypatch.setenv("HUB_PULSE_DRAFT_CMD", "/synthetic/other-drafter")
    monkeypatch.setenv("HUB_READ_DRAFT_CMD", "/synthetic/other-drafter")
    assert read.claude_drafter("synthetic prompt", MODEL) == "F1 meaning: x\n"
    assert seen == [
        {
            "argv": ["/synthetic/bin/claude", "-p", "--model"],
            "input": b"synthetic prompt",
            "timeout": read.DRAFTER_TIMEOUT_S,
        }
    ]


def test_the_production_drafter_refuses_a_non_claude_model_before_running(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(read.subprocess, "run", _fake_run(seen))
    with pytest.raises(read.ReadError, match="does not name a Claude model"):
        read.claude_drafter("synthetic prompt", "gpt-5")
    assert seen == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"returncode": 3, "stderr": b"synthetic failure\n"}, "the drafter exited 3: synthetic"),
        ({"raises": subprocess.TimeoutExpired("claude", 1)}, "the drafter timed out"),
        ({"raises": FileNotFoundError("claude")}, "the drafter could not start"),
    ],
)
def test_the_production_drafter_reports_its_failures(monkeypatch, kwargs, message):
    _found(monkeypatch)
    monkeypatch.setattr(read.subprocess, "run", _fake_run([], **kwargs))
    with pytest.raises(read.ReadError, match=message):
        read.claude_drafter("synthetic prompt", MODEL)


# --- settings and the command line ---------------------------------------------------------------


def test_settings_come_from_the_read_block_and_bad_values_warn(tmp_path):
    config = tmp_path / "config.yaml"
    assert read.resolve_settings(config) == (read.Settings(), [])
    config.write_text("read:\n  event_window_days: 10\n  alert_noise_count: 5\n", encoding="utf-8")
    assert read.resolve_settings(config) == (read.Settings(10, 5), [])
    config.write_text("read:\n  event_window_days: -1\n  alert_noise_count: 1\n", encoding="utf-8")
    settings, warnings = read.resolve_settings(config)
    assert settings == read.Settings()
    assert len(warnings) == 2
    assert "read.event_window_days" in warnings[0] and "using 7" in warnings[0]
    assert "read.alert_noise_count" in warnings[1] and "using 3" in warnings[1]


@pytest.mark.parametrize(
    ("text", "reason"),
    [("note: 2026-13-45\n", " (bad value at note)"), ("note: [\n", "")],
    ids=["bad value", "syntax"],
)
def test_the_warning_for_a_config_that_cannot_be_decoded(tmp_path, text, reason):
    config = tmp_path / "config.yaml"
    config.write_text(text, encoding="utf-8")
    assert read.resolve_settings(config) == (
        read.Settings(),
        [f"{config} cannot be decoded{reason}; using the read defaults"],
    )


def test_the_command_refuses_a_non_claude_model_first(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    args = ["read", "write", "--date", "2026-03-05", "--model", "gpt-5", "--db", "missing.db"]
    assert main(args) == 1
    err = capsys.readouterr().err
    assert err.startswith("hub read write: --model 'gpt-5' does not name a Claude model")


def test_the_command_needs_a_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["read", "write", "--date", "2026-03-05"])
    assert exc.value.code == 2


def test_the_command_on_a_quiet_day_writes_nothing_and_says_so(
    db, tmp_path, roots, monkeypatch, capsys
):
    _two_days(db, tmp_path, roots, day2=_quiet_pack(NOW2))
    monkeypatch.chdir(tmp_path)
    args = ["read", "write", "--date", "2026-03-05", "--model", MODEL]
    assert main([*args, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry run: quiet with complete coverage; no read would be written" in out
    assert _activity(db) is None
    assert main(args) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "read 2026-03-05: coverage complete; activity quiet; findings on the page:"
        " thesis changes 0, calendar 0, dashboard upkeep 0",
        "no read written: sweep-2026-03-05 is quiet with complete coverage",
    ]
    assert _activity(db) == "quiet"
    assert not Path("out").exists()


def test_the_command_on_a_missing_run_names_hub_sweep(db, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["read", "write", "--date", "2026-03-05", "--model", MODEL]) == 1
    assert "run `hub sweep --date 2026-03-05` first" in capsys.readouterr().err
