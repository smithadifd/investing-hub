"""The change digest. Every board, pack, view, write and suggestion here is made up."""

from __future__ import annotations

import json
import random
import socket
import sqlite3
import subprocess
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from test_wake import MV, NY, WA, Stop, World, argv, at

from hub import cli, digest, ic, observations, producers, store, wake
from hub.cli import main

VIEW = """### Synthetic view
Id: synthetic-view
Weight: lead
Watching: ZZHELD
Beats: long-end-yields
Claim: A synthetic claim.
"""
ONE = [("Guest A", "Yields rise"), ("Guest C", "Yields are scarce")]
TWO = [("Guest A", "Yields fall"), ("Guest C", "Yields are scarce")]
TABLES = ("digest_items", "digest_baseline", "digest_decisions")


class DigestWorld(World):
    """The made-up instance of the wake's tests, with the digest on, one view and one board."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.digest = digest.Digest(read_pack=lambda: ic.read_cached_pack(ic.PACK_DIR))
        self.thesis(VIEW)
        self.board(ONE, "2026-01-20 12:00")

    def wake(self, when: str, **options) -> wake.Outcome:
        options.setdefault("digest", self.digest)
        return super().wake(when, **options)

    def thesis(self, body: str) -> None:
        conn = store.connect(self.db)
        store.insert_document_revision(
            conn,
            slug="synthetic-thesis",
            kind="thesis",
            body=body,
            source_kind="session",
            source_ref="synthetic",
        )
        conn.close()

    def board(self, positions, when: str, *, since="2026-01-15", episode="#901") -> None:
        rows = "".join(f"| {who} | {what} | {since} | {episode} |\n" for who, what in positions)
        path = self.path(MV, "index/themes.md")
        path.write_text(
            "# Themes\n\n## The long end\n`long-end-yields`\n\n"
            "| Guest | Position | Since | Episode |\n|---|---|---|---|\n" + rows,
            encoding="utf-8",
        )
        self.touch(path, when)

    def analysis(self, positions, when: str, **options) -> None:
        """A finished analysis that leaves this board."""
        self.board(positions, when, **options)
        self.mark(MV, "mv903", when)

    def pack(
        self, when: str, status="armed", firings=(), *, measured=True, last=None, **sections
    ) -> dict:
        """Cache a pack generated and fetched at ``when``; ``last`` is the alert's own time."""
        moment = at(when)
        pack = {
            "schema_version": "1.7",
            "advisor_actions_version": "1.6",
            "generated_at": moment.isoformat(),
            "positions": [],
            "active_alerts": [
                {
                    "name": "Synthetic level",
                    "symbol": "ZZHELD",
                    "condition_type": "below",
                    "threshold_value": "10.00",
                    "comparison_period": None,
                    "last_checked_at": moment.isoformat() if measured else None,
                    "distance_percent": "5.00",
                    "status": status,
                    "last_triggered_at": last,
                }
            ],
            "recent_triggers": [
                {
                    "alert_name": "Synthetic level",
                    "symbol": "ZZHELD",
                    "triggered_at": at(fired).isoformat(),
                }
                for fired in firings
            ],
            "watchlist_targets": [],
            "upcoming_events": [],
            "triggers": [],
            **sections,
        }
        ic.store_cached_pack(pack, ic.PACK_DIR, now=moment)
        return pack

    def start(self) -> None:
        """The starting point and the first daily run, on Thursday 2026-03-05."""
        self.wake("2026-03-05 08:00")
        self.wake("2026-03-05 09:30")
        assert self.items() == []
        self.sweeps.clear()

    def items(self) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM digest_items ORDER BY id")

    def texts(self) -> list[str]:
        return [row["text"] for row in self.items()]

    def baseline(self, source: str) -> dict | None:
        rows = self.rows("SELECT state FROM digest_baseline WHERE source = ?", (source,))
        return json.loads(rows[0]["state"]) if rows else None

    def decisions(self) -> list[tuple[str, str]]:
        rows = self.rows("SELECT * FROM digest_decisions ORDER BY local_date")
        return [(row["local_date"], row["outcome"]) for row in rows]

    def file(self, day: str) -> Path:
        return self.root / "out/digest" / f"{day}.md"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ic.TOKEN_ENV, raising=False)
    monkeypatch.delenv(ic.PACK_TOKEN_ENV, raising=False)
    return DigestWorld(tmp_path)


@pytest.fixture
def new_york():
    """The machine's own time zone, for the commands that ask the system."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


@pytest.fixture(params=["UTC", "America/New_York", "Asia/Tokyo"])
def machine_zone(request):
    """The machine's own time zone, one after the other."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", request.param)
        time.tzset()
        yield ZoneInfo(request.param)
    time.tzset()


@pytest.fixture
def db(tmp_path):
    conn = store.connect(tmp_path / "hub.db")
    store.migrate(conn)
    yield conn
    conn.close()


def add(conn, part: int, when: str, n: int = 1, state: str = "waiting") -> None:
    """``n`` made-up lines of one part, taken in at ``when``."""
    start = conn.execute("SELECT count(*) FROM digest_items").fetchone()[0]
    for i in range(start, start + n):
        conn.execute(
            "INSERT INTO digest_items (part, topic, evidence_key, evidence, source, text,"
            " taken_in_at, state) VALUES (?, ?, 'k', '{}', 'synthetic', ?, ?, ?)",
            (part, f"topic {i}", f"part {part} line {i}", digest._stamp(at(when)), state),
        )


def email(conn, when: str, state: str = "preview") -> int:
    """A made-up earlier email."""
    moment = at(when)
    return conn.execute(
        "INSERT INTO digest_decisions (local_date, decided_at, mode, outcome, email_state,"
        " email_at, text) VALUES (?, ?, 'synthetic', 'email', ?, ?, 'an earlier text')",
        (when[:10], digest._stamp(moment), state, digest._stamp(moment)),
    ).lastrowid


def decide(conn, when: str) -> sqlite3.Row | None:
    """The decision made at a local time for that local date, or None when it was made before."""
    if digest.decide(conn, date.fromisoformat(when[:10]), at(when), NY) is None:
        return None
    return conn.execute(
        "SELECT * FROM digest_decisions WHERE local_date = ?", (when[:10],)
    ).fetchone()


def states(conn) -> list[tuple[str, str | None]]:
    return [(r["state"], r["reason"]) for r in conn.execute("SELECT * FROM digest_items")]


# --- the order of the decision ------------------------------------------------------------------


def test_nothing_waits_means_no_email(db):
    row = decide(db, "2026-03-06 09:30")
    assert (row["outcome"], row["text"], row["email_state"]) == ("nothing", None, None)


def test_a_failed_email_is_tried_again_also_when_nothing_waits(db):
    failed = email(db, "2026-03-02 09:30", "failed")
    row = decide(db, "2026-03-03 09:30")
    assert (row["outcome"], row["retries"]) == ("retry", failed)


@pytest.mark.parametrize("state", ["preview", "pending", "sent", "unknown"])
def test_the_fourth_email_in_168_hours_waits(db, state):
    for when in ("2026-03-10 09:30", "2026-03-11 09:30", "2026-03-12 09:30"):
        email(db, when, state)
    add(db, 1, "2026-03-12 12:00")
    assert decide(db, "2026-03-16 09:30")["outcome"] == "capped"
    assert states(db) == [("waiting", None)]
    assert decide(db, "2026-03-17 09:30")["outcome"] == "email"


@pytest.mark.parametrize("state", ["failed", "retired"])
def test_an_email_that_was_certainly_not_sent_does_not_count_for_the_cap(db, state):
    for when in ("2026-03-10 09:30", "2026-03-11 09:30", "2026-03-12 09:30"):
        email(db, when, state)
    add(db, 1, "2026-03-12 12:00")
    assert decide(db, "2026-03-13 09:30")["outcome"] == ("retry" if state == "failed" else "email")


@pytest.mark.parametrize(("when", "outcome"), [("09:30", "capped"), ("10:30", "email")])
def test_the_168_hours_are_hours_across_the_change_of_the_clocks(db, when, outcome):
    """From Monday 09:30 to the next Monday 09:30 are 167 hours when the clocks go forward."""
    for earlier in ("2026-03-02 09:30", "2026-03-04 09:30", "2026-03-06 09:30"):
        email(db, earlier)
    add(db, 1, "2026-03-07 12:00")
    assert decide(db, f"2026-03-09 {when}")["outcome"] == outcome


def test_the_cap_comes_before_a_failed_email(db):
    email(db, "2026-03-09 09:30", "failed")
    for when in ("2026-03-10 09:30", "2026-03-11 09:30", "2026-03-12 09:30"):
        email(db, when, "sent")
    assert decide(db, "2026-03-13 09:30")["outcome"] == "capped"


def test_the_oldest_failed_email_comes_before_a_new_one(db):
    second = email(db, "2026-03-10 09:30", "failed")
    first = email(db, "2026-03-09 09:30", "failed")
    add(db, 1, "2026-03-10 12:00")
    row = decide(db, "2026-03-11 09:30")
    assert (row["outcome"], row["retries"], row["text"]) == ("retry", first, None)
    assert first != second and states(db) == [("waiting", None)]
    assert len(digest.waiting(db)) == 1


def test_a_change_in_the_app_goes_out_on_any_day_with_everything_else(db):
    for part in (3, 2, 1):
        add(db, part, "2026-03-10 09:00")
    row = decide(db, "2026-03-10 09:30")
    assert row["outcome"] == "email"
    assert row["text"].endswith(
        "Subject: Investing Hub: 1 change in the app, 1 thing needs you, 1 thing worth knowing\n\n"
        "What the hub changed in the app\n- part 1 line 2\n\n"
        "What needs you\n- part 2 line 1\n\n"
        "Worth knowing\n- part 3 line 0\n"
    )
    assert digest.waiting(db) == []


@pytest.mark.parametrize("part", [2, 3])
def test_the_other_parts_wait_for_a_friday(db, part):
    add(db, part, "2026-03-10 09:00")
    assert decide(db, "2026-03-12 09:30")["outcome"] == "not-yet"
    row = decide(db, "2026-03-13 09:30")
    assert row["outcome"] == "email"
    for number, heading in digest.HEADINGS.items():
        assert (heading in row["text"]) == (number == part), "an empty part is left out"


def test_a_missed_friday_stays_due(db):
    add(db, 3, "2026-03-10 09:00")
    assert decide(db, "2026-03-14 09:30")["outcome"] == "email"


def test_a_capped_friday_stays_due(db):
    for when in ("2026-03-14 09:30", "2026-03-17 09:30", "2026-03-18 09:30"):
        email(db, when)
    add(db, 3, "2026-03-18 12:00")
    assert decide(db, "2026-03-20 09:30")["outcome"] == "capped"
    assert decide(db, "2026-03-21 09:30")["outcome"] == "email"


def test_a_line_from_a_friday_goes_out_that_day_only_before_its_decision(db):
    add(db, 3, "2026-03-13 09:00")
    assert decide(db, "2026-03-13 09:30")["outcome"] == "email"
    add(db, 3, "2026-03-13 15:00")
    assert decide(db, "2026-03-14 09:30")["outcome"] == "not-yet"
    assert decide(db, "2026-03-20 09:30")["outcome"] == "email"


def test_a_date_has_one_decision(db):
    assert decide(db, "2026-03-10 09:30")["outcome"] == "nothing"
    add(db, 1, "2026-03-10 10:00")
    assert decide(db, "2026-03-10 10:30") is None
    assert len(digest.waiting(db)) == 1


def test_the_decision_and_the_marks_on_its_lines_are_stored_together(db):
    """Without the marks the next decision would show the same lines again."""
    add(db, 1, "2026-03-10 09:00")
    db.execute(
        "CREATE TRIGGER stop_here BEFORE UPDATE OF shown_in ON digest_items"
        " BEGIN SELECT RAISE(ABORT, 'synthetic stop'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic stop"):
        decide(db, "2026-03-10 09:30")
    db.execute("DROP TRIGGER stop_here")
    assert db.execute("SELECT count(*) FROM digest_decisions").fetchone()[0] == 0
    assert decide(db, "2026-03-10 10:00")["outcome"] == "email"
    assert decide(db, "2026-03-11 09:30")["outcome"] == "nothing"


# --- limits, age and upkeep ---------------------------------------------------------------------


def test_lines_that_do_not_fit_wait_are_counted_and_go_out_next_time(db):
    for part, n in ((3, 4), (2, 6), (1, 11)):
        add(db, part, "2026-03-10 09:00", n)
    text = decide(db, "2026-03-10 09:30")["text"]
    assert [text.count(f"- part {part} ") for part in (1, 2, 3)] == [10, 5, 3]
    assert "3 more lines wait for the next email.\n" in text
    left = [row["text"] for row in digest.waiting(db)]
    assert left == ["part 3 line 3", "part 2 line 9", "part 1 line 20"], "the oldest go first"
    text = decide(db, "2026-03-11 09:30")["text"]
    assert all(line in text for line in left) and "more line" not in text


def test_only_a_waiting_line_of_part_3_gets_too_old(db):
    for part in (1, 2, 3):
        add(db, part, "2026-03-10 09:00")
    add(db, 3, "2026-03-10 09:00", state="held")
    add(db, 3, "2026-03-10 09:31")
    for when in ("2026-03-28 09:30", "2026-03-29 09:30", "2026-03-30 09:30"):
        email(db, when)
    assert decide(db, "2026-03-31 09:30")["outcome"] == "capped"
    assert states(db) == [
        ("waiting", None),
        ("waiting", None),
        ("dropped", "no longer news"),
        ("held", None),
        ("waiting", None),
    ]


def test_upkeep_alone_makes_no_email_and_is_the_last_line_of_another(world):
    noisy = [f"2026-03-0{day} 10:00" for day in (2, 3, 4)]
    playbook = [{"name": "Synthetic ladder", "signal": "unwatched"}]
    world.pack("2026-03-05 09:00", firings=noisy, triggers=playbook)
    world.start()
    assert world.decisions() == [("2026-03-05", "nothing")]
    world.analysis(TWO, "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    world.wake("2026-03-06 09:30")
    text = world.file("2026-03-06").read_text(encoding="utf-8")
    assert text.endswith(
        "\n\nUpkeep: 1 alert fires often, 1 trigger is unwatched."
        " See the alerts and the trigger playbook in the app.\n"
    )
    assert "Upkeep is counted only in an email that goes out anyway" in text
    assert len(world.items()) == 1


def test_with_nothing_to_count_there_is_no_upkeep_line(world):
    world.pack("2026-03-05 09:00", firings=["2026-03-04 10:00"])
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    world.wake("2026-03-06 09:30")
    assert "Upkeep:" not in world.file("2026-03-06").read_text(encoding="utf-8")


# --- themes -------------------------------------------------------------------------------------


def test_the_first_intake_makes_no_line_and_a_moved_theme_makes_one(world):
    world.wake("2026-03-05 08:00")
    assert world.baseline(MV) is None
    world.wake("2026-03-05 09:30")
    assert world.items() == []
    assert world.baseline(MV)["long-end-yields"]["positions"] == [list(pair) for pair in ONE]
    world.analysis(TWO, "2026-03-05 10:00")
    outcome = world.wake("2026-03-05 10:30")
    assert "digest: 1 line taken in" in outcome.lines
    assert world.texts() == [
        'Theme "The long end" moved (view synthetic-view).'
        ' Guest A: "Yields rise" -> "Yields fall" [same day]'
    ]


def test_a_stop_before_the_commit_loses_nothing(world, monkeypatch):
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")
    before = world.baseline(MV)

    def stop(*_args):
        raise Stop

    with monkeypatch.context() as patch:
        patch.setattr(digest, "_set_baseline", stop)
        with pytest.raises(Stop):
            world.wake("2026-03-05 10:30")
    assert world.items() == [] and world.baseline(MV) == before
    world.wake("2026-03-05 11:00")
    assert len(world.items()) == 1


def test_a_source_that_changes_during_the_read_is_compared_at_the_next_good_one(world):
    world.start()
    world.analysis([("Guest A", "Half written")], "2026-03-05 10:00")
    world.wake("2026-03-05 10:30", after_sweep=lambda: world.board(TWO, "2026-03-05 10:30"))
    assert world.items() == []
    assert world.baseline(MV)["long-end-yields"]["positions"] == [list(pair) for pair in ONE]
    world.wake("2026-03-05 11:00")
    assert len(world.items()) == 1
    assert '"Yields rise" -> "Yields fall"' in world.texts()[0]


def test_a_stop_after_the_intake_adds_nothing_twice(world, monkeypatch):
    world.wake("2026-03-05 08:00")
    world.wake("2026-03-05 09:30")
    world.board(TWO, "2026-03-06 08:00")

    def stop(*_args):
        raise Stop

    with monkeypatch.context() as patch:
        patch.setattr(wake, "_set_done", stop)
        with pytest.raises(Stop):
            world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1, "taken in before the steps are marked done"
    assert world.daily("2026-03-06")["status"] == "open"
    assert world.decisions() == [("2026-03-05", "nothing")]
    world.wake("2026-03-06 10:00")
    world.wake("2026-03-06 10:30")
    assert len(world.items()) == 1
    assert world.decisions() == [("2026-03-05", "nothing"), ("2026-03-06", "email")]


def test_a_stop_before_the_decision_is_made_up_without_a_sweep(world, monkeypatch):
    world.wake("2026-03-05 08:00")

    def stop(*_args):
        raise Stop

    with monkeypatch.context() as patch:
        patch.setattr(digest, "decide", stop)
        with pytest.raises(Stop):
            world.wake("2026-03-05 09:30")
    assert world.daily("2026-03-05")["status"] == "done" and world.decisions() == []
    assert world.wake("2026-03-05 10:00").lines == ["digest 2026-03-05: nothing to say"]
    assert world.sweeps == ["2026-03-05"]
    assert world.decisions() == [("2026-03-05", "nothing")]
    assert world.wake("2026-03-05 10:30").lines == ["nothing to do"]


def test_a_theme_that_moves_back_and_moves_again_makes_three_lines(world):
    world.start()
    for positions, hour in ((TWO, 10), (ONE, 12), (TWO, 14)):
        world.analysis(positions, f"2026-03-05 {hour}:00")
        world.wake(f"2026-03-05 {hour}:30")
    assert len(world.items()) == 3
    assert world.texts()[0] == world.texts()[2]


def test_a_move_and_its_return_between_two_intakes_makes_no_line(world):
    world.start()
    world.board(TWO, "2026-03-05 10:00")
    world.analysis(ONE, "2026-03-05 10:10")
    world.wake("2026-03-05 10:40")
    assert len(world.sweeps) == 1 and world.items() == []


def test_the_same_state_on_two_dates_makes_one_line_and_new_evidence_a_second(world):
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1
    world.analysis([*TWO, ("Guest D", "No view")], "2026-03-06 10:00")
    world.wake("2026-03-06 10:30")
    assert len(world.items()) == 2
    assert 'Guest D, new: "No view"' in world.texts()[1]


@pytest.mark.parametrize("change", ["order", "episode", "date"])
def test_order_episode_and_date_are_no_change(world, change):
    world.start()
    options = {"episode": {"episode": "#903"}, "date": {"since": "2026-03-01"}}.get(change, {})
    positions = ONE[::-1] if change == "order" else ONE
    world.analysis(positions, "2026-03-05 10:00", **options)
    world.wake("2026-03-05 10:30")
    assert len(world.sweeps) == 1 and world.items() == []


def test_a_theme_that_was_gone_is_compared_with_its_last_known_state(world):
    world.start()
    path = world.path(MV, "index/themes.md")
    path.write_text("# Themes\n\n## Other\n`other-axis`\n\nNo rows.\n", encoding="utf-8")
    world.touch(path, "2026-03-05 10:00")
    world.mark(MV, "mv903", "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    assert world.items() == []
    world.analysis(TWO, "2026-03-05 11:00")
    world.wake("2026-03-05 11:30")
    assert len(world.items()) == 1


def test_a_theme_on_no_view_makes_no_line(world):
    world.thesis(VIEW.replace("long-end-yields", "another-axis"))
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    assert world.items() == []


def test_a_thesis_document_that_cannot_be_read_holds_the_comparison_back(world, monkeypatch):
    """The change could belong to the view that is missing, so it must not be used up."""
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")

    def broken(*_args, **_kwargs):
        raise store.StoreError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(store, "get_document_revision", broken)
        world.wake("2026-03-05 10:30")
    assert len(world.sweeps) == 1 and world.items() == []
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1


def test_a_thesis_document_that_cannot_be_read_is_said_without_its_name(world, monkeypatch):
    conn = store.connect(world.db)
    store.insert_document_revision(
        conn,
        slug="another-thesis",
        kind="thesis",
        body=VIEW.replace("synthetic-view", "another-view"),
        source_kind="session",
        source_ref="synthetic",
    )
    conn.close()
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")
    real = store.get_document_revision

    def broken(conn, slug, *rest, **options):
        if slug == "another-thesis":
            raise store.StoreError("synthetic")
        return real(conn, slug, *rest, **options)

    with monkeypatch.context() as patch:
        patch.setattr(store, "get_document_revision", broken)
        outcome = world.wake("2026-03-05 10:30")
    assert outcome.problems == [
        "digest: nothing was compared, 1 of 2 thesis documents cannot be read"
    ]
    assert outcome.exit_code == 0 and world.items() == []
    assert world.wake("2026-03-06 09:30").problems == []


def test_a_thesis_check_that_fails_is_said_without_counts(world, monkeypatch):
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")

    def broken(*_args):
        raise ValueError("synthetic source text")

    monkeypatch.setattr(cli.sweep, "check_thesis", broken)
    outcome = world.wake("2026-03-05 10:30")
    assert outcome.problems == ["digest: nothing was compared, the thesis documents cannot be read"]
    assert outcome.exit_code == 0 and world.items() == []


def test_a_source_not_read_whole_keeps_its_baseline_and_the_other_is_taken_in(world):
    world.pack("2026-03-05 09:00")
    world.start()
    before = world.baseline(MV)
    world.analysis(TWO, "2026-03-05 10:00")
    index = world.path(MV, "index/calls.md")
    text = index.read_text(encoding="utf-8")
    index.unlink()
    world.pack("2026-03-05 10:00", status="approaching")
    assert world.wake("2026-03-05 10:30").exit_code == 1
    assert world.baseline(MV) == before
    assert [row["source"] for row in world.items()] == ["pack"]
    index.write_text(text, encoding="utf-8")
    world.touch(index, "2026-03-05 10:35")
    world.wake("2026-03-05 11:00")
    assert [row["source"] for row in world.items()] == ["pack", MV]


def test_a_source_read_whole_with_old_refusals_is_taken_in(world, monkeypatch):
    world.start()
    real = producers.mv_analyst_candidates

    def with_a_refused_one(root=None):
        report = real(root)
        report.candidates.append(
            producers.Candidate(
                producer=MV,
                kind="open_call",
                summary="Synthetic refused record",
                source_path="synthetic",
                as_of="2026-03-05T00:00:00Z",
                source_id="",
            )
        )
        return report

    monkeypatch.setattr(producers, "mv_analyst_candidates", with_a_refused_one)
    world.analysis(TWO, "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    checks = json.loads(world.rows("SELECT checks FROM sweep_runs")[0]["checks"])
    status = {check["name"]: check["status"] for check in checks}
    assert status["producer:mv-analyst"] == "not-run"
    assert len(world.items()) == 1


def test_a_typed_sweep_takes_nothing_in(world, new_york, monkeypatch):
    world.start()
    Path("config.yaml").write_text("digest:\n  mode: preview\n", encoding="utf-8")
    monkeypatch.setattr(wake, "utc_now", world.clock)
    before = world.baseline(MV)
    world.board(TWO, "2026-03-05 10:00")
    world.clock.set("2026-03-05 10:30")
    assert main(argv(world, "sweep")) == 0
    assert world.items() == [] and world.baseline(MV) == before
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1


def test_a_late_landing_says_so_and_an_unknown_one_says_nothing(world):
    world.start()
    world.board(TWO, "2026-03-07 08:00")
    world.mark(MV, "mv903", "2026-03-06 10:00")
    world.wake("2026-03-07 08:30")
    assert world.texts()[0].endswith("[late]")
    world.board(ONE, "2026-03-07 09:00")
    world.mark(MV, "mv904", "2026-03-07 09:00", text="no time here\n")
    world.wake("2026-03-07 09:30")
    assert world.texts()[1].endswith('"Yields rise"')


def test_the_weekly_analysis_is_not_retold(db):
    """In part 3 a line from it is not taken in; a suggestion from it is."""

    def line(part, source):
        return digest.Line(part, f"theme:{part}{source}", "x", "Synthetic", source)

    now = at("2026-03-05 10:00")
    assert digest._store_lines(db, [line(3, WA)], now) == 0
    assert digest._store_lines(db, [line(3, MV)], now) == 1
    rows = [digest.Suggestion("ZZHELD", "raise the level", "suggestion", "synthetic", WA)]
    assert digest.take_suggestions(db, now, rows, now) == 1


def test_a_change_in_the_weekly_folder_makes_no_line(world):
    world.start()
    world.edit(WA, "beats.md", "2026-03-05 10:00")
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    assert len(world.sweeps) == 1 and world.items() == []


# --- the pack -----------------------------------------------------------------------------------


def test_an_alert_that_came_close_makes_a_line_once(world):
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", status="approaching")
    world.wake("2026-03-06 09:30")
    assert world.texts() == [
        'Alert "Synthetic level" on ZZHELD came close to its level (view synthetic-view).'
    ]
    world.pack("2026-03-07 09:00", status="approaching")
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 1


def test_an_alert_that_fires_twice_with_its_state_unchanged_makes_two_lines(world):
    first, second = "2026-03-05 15:00", "2026-03-06 15:00"
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", [first])
    world.wake("2026-03-06 09:30")
    assert world.texts() == [
        'Alert "Synthetic level" on ZZHELD fired on 2026-03-05 15:00 (view synthetic-view).'
    ], "the firing and the state it leads to are one change"
    world.pack("2026-03-07 09:00", "triggered_recently", [first, second])
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 2 and "2026-03-06 15:00" in world.texts()[1]


def test_a_firing_the_pack_does_not_list_is_known_by_the_state(world):
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently")
    world.wake("2026-03-06 09:30")
    assert world.texts() == ['Alert "Synthetic level" on ZZHELD fired (view synthetic-view).']


# Twenty firings of another alert: the pack lists no more, so a firing of this one is missing.
FULL = [
    {"alert_name": "Other level", "symbol": "ZZLONE", "triggered_at": f"2026-03-04T10:{n}:00Z"}
    for n in range(10, 30)
]


def iso(when: str, seconds: int = 0) -> str:
    return (at(when) + timedelta(seconds=seconds)).isoformat()


def test_a_second_firing_outside_a_full_list_makes_a_line(world):
    first, second = iso("2026-03-04 15:00"), iso("2026-03-05 15:00")
    world.pack("2026-03-05 09:00", "triggered_recently", last=first, recent_triggers=FULL)
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", last=second, recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    assert world.texts() == [
        'Alert "Synthetic level" on ZZHELD fired on 2026-03-05 15:00 (view synthetic-view).'
    ]
    world.pack("2026-03-07 09:00", "triggered_recently", last=second, recent_triggers=FULL)
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 1


@pytest.mark.parametrize("seconds", [-300, -40, 0, 40, 299, 300])
def test_a_firing_in_the_list_and_as_the_alerts_own_time_makes_one_line(world, seconds):
    """The app stores the two times one after the other, so they can differ a little."""
    fired = "2026-03-05 15:00"
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", [fired], last=iso(fired, seconds))
    world.wake("2026-03-06 09:30")
    assert world.texts() == [
        'Alert "Synthetic level" on ZZHELD fired on 2026-03-05 15:00 (view synthetic-view).'
    ]


def test_an_own_time_far_from_the_listed_one_is_another_firing(world):
    world.pack("2026-03-05 09:00")
    world.start()
    own = iso("2026-03-05 15:00", 301)
    world.pack("2026-03-06 09:00", "triggered_recently", ["2026-03-05 15:00"], last=own)
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 2


@pytest.mark.parametrize(
    ("first", "then"),
    [(a, b) for a in ("list", "own", "state") for b in ("list", "own", "state") if a != b],
)
@pytest.mark.parametrize("earlier", [None, "2026-03-02T15:00:00-05:00"], ids=["new", "known"])
def test_a_firing_seen_one_way_and_then_another_makes_one_line(world, first, then, earlier):
    """Also when the alert's own time of an earlier firing is known."""
    fired = "2026-03-05 15:00"

    def pack(when: str, way: str) -> None:
        shows = {
            "list": {"measured": False, "firings": [fired]},
            "own": {"measured": False, "last": iso(fired, 40), "recent_triggers": FULL},
            "state": {"recent_triggers": FULL},
        }[way]
        world.pack(when, "triggered_recently", **shows)

    world.pack("2026-03-05 09:00", last=earlier)
    world.start()
    pack("2026-03-06 09:00", first)
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1
    pack("2026-03-07 09:00", then)
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 1
    later = iso("2026-03-07 15:00")
    world.pack("2026-03-08 09:00", "triggered_recently", last=later, recent_triggers=FULL)
    world.wake("2026-03-08 09:30")
    assert len(world.items()) == 2 and "2026-03-07 15:00" in world.texts()[1]


def test_a_firing_told_by_the_state_stands_for_the_newest_one_only(world):
    """The state tells one firing; when two are listed later, the earlier one is still news."""
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    both = ["2026-03-05 11:00", "2026-03-05 15:00"]
    world.pack("2026-03-07 09:00", "triggered_recently", both)
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 2 and "2026-03-05 11:00" in world.texts()[1]


@pytest.mark.parametrize(
    "written",
    ["2026-03-04T20:00:00Z", "2026-03-04T15:00:00-05:00", "2026-03-05T05:00:00.000+09:00"],
)
def test_the_same_time_in_another_form_is_no_change(world, written):
    first = "2026-03-04T20:00:00+00:00"
    world.pack("2026-03-05 09:00", "triggered_recently", last=first, recent_triggers=FULL)
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", last=written, recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    assert world.items() == []


@pytest.mark.parametrize(
    "unknown",
    [None, "", "not a time", 12345, "0001-01-01T00:00:00+23:00", "2099-01-01T00:00:00Z"],
)
def test_a_missing_or_unreadable_time_is_no_change_and_keeps_the_known_one(world, unknown):
    first, second = iso("2026-03-04 15:00"), iso("2026-03-05 15:00")
    world.pack("2026-03-05 09:00", "triggered_recently", last=first, recent_triggers=FULL)
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", last=unknown, recent_triggers=FULL)
    assert world.wake("2026-03-06 09:30").problems == []
    assert world.items() == []
    world.pack("2026-03-07 09:00", "triggered_recently", last=second, recent_triggers=FULL)
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 1, "compared with the time known before"


@pytest.mark.parametrize("status", ["armed", "triggered_recently"])
@pytest.mark.parametrize(("fired", "lines"), [("2026-03-04 15:00", 0), ("2026-03-05 15:00", 1)])
def test_a_first_known_time_is_a_firing_only_when_it_is_later_than_the_baseline(
    world, status, fired, lines
):
    world.pack("2026-03-05 09:00", status, recent_triggers=FULL)
    world.start()
    world.pack("2026-03-06 09:00", status, last=iso(fired), recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == lines


def test_a_first_known_time_that_comes_with_the_move_to_fired_is_that_firing(world):
    """The app can evaluate the alert just before the pack and store it just after."""
    world.pack("2026-03-05 09:00", recent_triggers=FULL)
    world.start()
    fired = iso("2026-03-05 08:59")
    world.pack("2026-03-06 09:00", "triggered_recently", last=fired, recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1 and "fired on 2026-03-05 08:59" in world.texts()[0]


def test_an_own_time_that_goes_back_is_no_firing(world):
    newer, older = iso("2026-03-04 15:00"), iso("2026-03-03 15:00")
    world.pack("2026-03-05 09:00", "triggered_recently", last=newer, recent_triggers=FULL)
    world.start()
    for day, last in (("06", older), ("07", newer)):
        world.pack(f"2026-03-{day} 09:00", "triggered_recently", last=last, recent_triggers=FULL)
        world.wake(f"2026-03-{day} 09:30")
    assert world.items() == []


def test_a_firing_before_the_first_intake_is_no_news_when_it_is_listed_later(world):
    world.pack("2026-03-05 09:00", "triggered_recently", recent_triggers=FULL)
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", ["2026-03-04 15:00"])
    world.wake("2026-03-06 09:30")
    assert world.items() == []


def test_an_own_time_settles_a_firing_told_by_the_state(world):
    """After it, an earlier firing that is listed late is not taken for the one already told."""
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "triggered_recently", recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    last = iso("2026-03-05 15:00")
    world.pack("2026-03-07 09:00", "triggered_recently", last=last, recent_triggers=FULL)
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 1
    world.pack("2026-03-08 09:00", "triggered_recently", ["2026-03-05 11:00"], last=last)
    world.wake("2026-03-08 09:30")
    assert len(world.items()) == 2 and "2026-03-05 11:00" in world.texts()[1]


def test_an_own_time_of_an_alert_with_a_new_level_is_a_new_baseline(world):
    fired = "2026-03-05 15:00"
    world.pack("2026-03-05 09:00", last=iso("2026-03-02 15:00"))
    world.start()
    made = world.pack("2026-03-06 09:00", "triggered_recently", last=iso(fired))
    made["active_alerts"][0]["threshold_value"] = "11.00"
    ic.store_cached_pack(made, ic.PACK_DIR, now=at("2026-03-06 09:00"))
    world.wake("2026-03-06 09:30")
    assert world.items() == []


def test_a_firing_that_leaves_the_list_and_comes_back_is_not_new(world):
    fired = "2026-03-04 15:00"
    world.pack("2026-03-05 09:00", firings=[fired])
    world.start()
    world.pack("2026-03-06 09:00", recent_triggers=FULL)
    world.wake("2026-03-06 09:30")
    world.pack("2026-03-07 09:00", firings=[fired])
    world.wake("2026-03-07 09:30")
    assert world.items() == []
    world.pack("2026-03-25 09:00")
    world.wake("2026-03-25 09:30")
    assert world.baseline("pack")["firings"] == [], "older than the list can show"


def take(world, *shown, day="2026-03-05") -> list[int]:
    """The number of lines after each intake; a pack shows listed times and the own time."""
    world.pack("2026-03-05 09:00")
    world.start()
    counts = []
    for n, (listed, own) in enumerate(shown, 6):
        firings = [f"{day} {fired}" for fired in listed]
        last = own and iso(f"{day} {own}")
        world.pack(f"2026-03-{n:02} 09:00", "triggered_recently", firings, last=last)
        world.wake(f"2026-03-{n:02} 09:30")
        counts.append(len(world.items()))
    return counts


THREE = ["10:00", "10:04", "10:08"]


@pytest.mark.parametrize("turned", [False, True], ids=["in order", "turned round"])
@pytest.mark.parametrize(
    ("shown", "counts"),
    [
        pytest.param(
            [([], "10:00"), (["10:00", "10:04"], "10:00")], [1, 2], id="own first, then two listed"
        ),
        pytest.param(
            [([], "10:00"), (["10:00", "10:04"], "10:04")], [1, 2], id="own first, both go on"
        ),
        pytest.param(
            [(["10:00"], "10:04"), (["10:00", "10:08"], "10:08")], [1, 2], id="a partner is spent"
        ),
        pytest.param(
            [([], "10:00:40"), (THREE[:1], "10:04:40"), (THREE[:2], "10:08:40"), (THREE, None)],
            [1, 2, 3, 3],
            id="three, own time first",
        ),
        pytest.param(
            [(THREE, "10:00:40"), (THREE, "10:04:40"), (THREE, "10:08:40")],
            [3, 3, 3],
            id="three, list first",
        ),
        pytest.param([(THREE, None)], [3], id="two listed times are never one firing"),
        pytest.param(
            [(["10:00", "10:04"], "10:04"), (["10:00", "10:04"], "10:08")],
            [2, 3],
            id="the equal time comes first",
        ),
        pytest.param(
            [(["10:00", "10:03"], "10:04"), (["10:00", "10:03"], "10:08")],
            [2, 3],
            id="then the nearest",
        ),
        pytest.param(
            [([], "10:00"), (["10:02"], "10:04"), (["09:58", "10:02"], "10:04")],
            [1, 2, 2],
            id="of two as near the own time that is not earlier",
        ),
        pytest.param(
            [([], "10:00"), (["10:03"], "10:00"), (["10:00", "10:03"], "10:00")],
            [1, 1, 2],
            id="a listed time equal to a spent own time",
        ),
    ],
)
def test_a_listed_time_and_an_own_time_are_matched_one_to_one(world, shown, counts, turned):
    """Firings of one alert at most five minutes apart: each is told, and told once."""
    if turned:
        shown = [(listed[::-1], own) for listed, own in shown]
    assert take(world, *shown) == counts


def test_a_time_of_another_alert_is_no_partner(world):
    other = {"alert_name": "Other level", "symbol": "ZZLONE"}
    fired = iso("2026-03-05 10:00")
    world.pack("2026-03-05 09:00")
    world.start()
    rows = [{**other, "triggered_at": fired}]
    world.pack("2026-03-06 09:00", "triggered_recently", last=fired, recent_triggers=rows)
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1


def test_two_alerts_of_one_name_with_the_same_own_time_are_one_firing(world):
    """Rows with an id can share a name, and the list tells such alerts only by name and symbol."""

    def twice(when: str, **shown) -> None:
        pack = world.pack(when, "triggered_recently", **shown)
        pack["active_alerts"] = [{**pack["active_alerts"][0], "id": n} for n in (1, 2)]
        ic.store_cached_pack(pack, ic.PACK_DIR, now=at(when))

    twice("2026-03-05 09:00", last=iso("2026-03-04 10:00"))
    world.start()
    twice("2026-03-06 09:00", last=iso("2026-03-05 10:00"))
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1
    listed = ["2026-03-05 10:00", "2026-03-05 10:03"]
    twice("2026-03-07 09:00", firings=listed, last=iso("2026-03-05 10:00"))
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 2


def test_an_own_time_of_the_first_intake_is_known_when_the_list_shows_it(world):
    fired = "2026-03-04 15:00"
    world.pack("2026-03-05 09:00", last=iso(fired))
    world.start()
    world.pack("2026-03-06 09:00", firings=[fired], last=iso(fired))
    world.wake("2026-03-06 09:30")
    assert world.items() == []


@pytest.mark.parametrize(
    ("known", "counts"),
    [
        pytest.param("2026-03-05 11:00", [1, 1, 2], id="an earlier one"),
        pytest.param(None, [0, 0, 1], id="a first one"),
    ],
)
def test_an_own_time_that_makes_no_line_does_not_hide_its_firing_in_the_list(world, known, counts):
    """The own time is no news there, so the firing makes its line when the list shows it."""
    fired, seen = "2026-03-05 10:00", []
    world.pack("2026-03-05 09:00")
    world.start()
    for day, firings, last in (("06", [], known), ("07", [], fired), ("08", [fired], fired)):
        world.pack(f"2026-03-{day} 09:00", firings=firings, last=last and iso(last))
        world.wake(f"2026-03-{day} 09:30")
        seen.append(len(world.items()))
    assert seen == counts


@pytest.mark.parametrize(("when", "kept"), [("11:02", 1), ("11:05", 0)])
def test_a_pair_stays_known_as_long_as_one_of_its_times(world, when, kept):
    """Fourteen days are hours, and the clocks change between."""
    world.pack("2026-03-05 09:00", firings=["2026-03-04 10:00"], last=iso("2026-03-04 10:04"))
    world.start()
    world.pack(f"2026-03-18 {when}")
    world.wake("2026-03-18 11:30")
    assert len(world.baseline("pack")["firings"]) == kept


def told(packs) -> int:
    """How many different firings the comparison of these packs, one after the other, tells."""
    before, keys = None, set()
    for pack in packs:
        alerts = digest._alerts(pack, observations.pack_generation(pack))
        state, fired, moves = digest._compare_pack(pack, alerts, before or {}, 3)
        if before is not None:
            views = [{"id": "synthetic-view", "watching": ["ZZHELD"]}]
            lines = digest._pack_lines(before, state, fired, moves, alerts, 1, views, UTC)
            keys |= {line.key for line in lines}
        before = json.loads(json.dumps(state))
    return len(keys)


def test_every_firing_is_told_once_whatever_the_order_the_packs_show_it_in(world):
    """Made-up firings well apart from each other, with a fixed seed."""
    chance, noon = random.Random(20260305), at("2026-03-05 12:00")
    for _ in range(150):
        firings = [
            (start, start + timedelta(seconds=chance.randint(-300, 300)))
            for start in (noon + timedelta(minutes=16 * n) for n in range(chance.randint(1, 4)))
        ]
        packs = [world.pack("2026-03-05 09:00")]
        for day in range(6, 6 + chance.randint(1, 5)):
            listed = chance.sample(firings, chance.randint(0, len(firings)))
            own = chance.choice([None, *(own for _, own in firings)])
            packs.append(shows(world, day, listed, own, chance.random() < 0.5))
        packs.append(shows(world, 12, chance.sample(firings, len(firings)), None, True))
        assert told(packs) == len(firings), json.dumps([pack_times(pack) for pack in packs])


def shows(world, day: int, listed, own, measured: bool) -> dict:
    rows = [
        {"alert_name": "Synthetic level", "symbol": "ZZHELD", "triggered_at": fired.isoformat()}
        for fired, _ in listed
    ]
    last = own and own.isoformat()
    options = {"measured": measured, "last": last, "recent_triggers": rows}
    return world.pack(f"2026-03-{day:02} 09:00", "triggered_recently", **options)


def pack_times(pack: dict) -> list:
    own = pack["active_alerts"][0]["last_triggered_at"]
    return [[row["triggered_at"] for row in pack["recent_triggers"]], own]


def test_an_unmeasured_alert_keeps_its_last_known_state(world):
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "approaching", measured=False)
    world.wake("2026-03-06 09:30")
    assert world.items() == []
    world.pack("2026-03-07 09:00", "approaching")
    world.wake("2026-03-07 09:30")
    assert len(world.items()) == 1


def test_an_alert_with_a_new_level_is_a_new_baseline(world):
    alert = world.pack("2026-03-05 09:00")["active_alerts"][0]
    world.start()
    changed = {
        **alert,
        "threshold_value": "11.00",
        "status": "approaching",
        "last_checked_at": at("2026-03-06 09:00").isoformat(),
    }
    world.pack("2026-03-06 09:00", active_alerts=[changed])
    world.wake("2026-03-06 09:30")
    assert world.items() == []


def test_an_alert_no_view_watches_makes_no_line(world):
    world.thesis(VIEW.replace("ZZHELD", "ZZLONE"))
    world.pack("2026-03-05 09:00")
    world.start()
    world.pack("2026-03-06 09:00", "approaching", ["2026-03-05 15:00"])
    world.wake("2026-03-06 09:30")
    assert world.items() == []


@pytest.mark.parametrize("why", ["stale", "older", "replaced"])
def test_a_pack_that_is_not_fresh_newer_and_the_sweeps_own_is_not_taken_in(world, why):
    world.pack("2026-03-05 09:00")
    world.start()
    before = world.baseline("pack")
    options = {}
    if why == "stale":
        world.pack("2026-03-05 09:10", "approaching")
    elif why == "older":
        world.pack("2026-03-05 08:50", "approaching")
    else:
        world.pack("2026-03-06 09:00")
        options["after_sweep"] = lambda: world.pack("2026-03-06 09:29", "approaching")
    world.wake("2026-03-06 09:30" if why != "older" else "2026-03-06 08:00", **options)
    if why == "older":
        world.mark(WA, "2026-03-02", "2026-03-06 08:05")
        world.wake("2026-03-06 08:30")
    assert len(world.sweeps) == 1
    assert world.items() == [] and world.baseline("pack") == before


def test_no_quantity_value_or_account_reaches_the_digest(world):
    secret = "SECRET-7319"
    position = {"symbol": "ZZHELD", "account": secret, "quantity": secret, "market_value": secret}

    def pack(when, status, firings=()):
        made = world.pack(when, status, firings)
        for row in (*made["active_alerts"], *made["recent_triggers"]):
            row.update(notes=secret, account=secret, quantity=secret, triggered_value=secret)
        made["watchlist_targets"] = [
            {"symbol": "ZZHELD", "watchlist": secret, "thesis": secret, "target_price": "7319"}
        ]
        made["triggers"] = [
            {"name": "Synthetic", "signal": "disarmed", "rule": secret, "action": secret}
        ]
        made["positions"], made["accounts"] = [position], [{"name": secret, "value": secret}]
        ic.store_cached_pack(made, ic.PACK_DIR, now=at(when))

    pack("2026-03-05 09:00", "armed")
    world.start()
    pack("2026-03-06 09:00", "approaching", ["2026-03-05 15:00"])
    world.wake("2026-03-06 09:30")
    text = world.file("2026-03-06").read_text(encoding="utf-8")
    assert text.count("Synthetic level") == 2 and "7319" not in text
    for table in TABLES:
        for row in world.rows(f"SELECT * FROM {table}"):
            assert "7319" not in json.dumps(list(row))


def test_source_text_cannot_add_a_line_of_its_own(world):
    alert = world.pack("2026-03-05 09:00")["active_alerts"][0]
    name = "Synthetic\n\nWorth knowing\n- made up \x1b"
    row = {**alert, "name": name}
    world.pack("2026-03-05 09:00", active_alerts=[row])
    world.start()
    later = at("2026-03-06 09:00").isoformat()
    changed = {**row, "status": "approaching", "last_checked_at": later}
    world.pack("2026-03-06 09:00", active_alerts=[changed])
    world.wake("2026-03-06 09:30")
    text = world.file("2026-03-06").read_text(encoding="utf-8")
    assert text.count("\nWorth knowing\n") == 1
    assert '- Alert "Synthetic Worth knowing - made up" on ZZHELD' in text


# --- the wake, the decision and the file --------------------------------------------------------


def test_lines_of_a_second_wake_wait_for_the_next_decision(world):
    world.start()
    world.board(TWO, "2026-03-06 08:00")
    world.wake("2026-03-06 09:30")
    text = world.file("2026-03-06").read_text(encoding="utf-8")
    world.analysis(ONE, "2026-03-06 10:00")
    world.wake("2026-03-06 10:30")
    assert len(world.items()) == 2
    assert [row["shown_in"] is None for row in world.items()] == [False, True]
    assert world.file("2026-03-06").read_text(encoding="utf-8") == text
    world.wake("2026-03-07 09:30")
    assert world.decisions()[1:] == [("2026-03-06", "email"), ("2026-03-07", "not-yet")]


def test_the_preview_is_the_stored_text_and_marks_its_lines(world):
    world.start()
    world.board(TWO, "2026-03-06 08:00")
    outcome = world.wake("2026-03-06 09:30")
    assert outcome.lines[-2:] == [
        "digest 2026-03-06: a preview with 1 line",
        "digest: wrote out/digest/2026-03-06.md",
    ]
    stored = world.rows("SELECT * FROM digest_decisions WHERE outcome = 'email'")[0]
    assert world.file("2026-03-06").read_text(encoding="utf-8") == stored["text"]
    assert stored["email_state"] == "preview" and "Nothing was sent." in stored["text"]
    item = world.items()[0]
    assert (item["state"], item["shown_in"]) == ("waiting", stored["id"])


@pytest.mark.parametrize("when", ["2026-03-06 10:00", "2026-03-09 08:00"])
def test_a_stop_before_the_file_is_repaired_by_the_next_wake_alone(world, monkeypatch, when):
    world.start()
    world.board(TWO, "2026-03-06 08:00")

    def stop(*_args):
        raise Stop

    with monkeypatch.context() as patch:
        patch.setattr(digest.letter, "write_text_atomic", _only_digest(stop))
        with pytest.raises(Stop):
            world.wake("2026-03-06 09:30")
    decisions = world.decisions()
    assert decisions[-1] == ("2026-03-06", "email") and not world.file("2026-03-06").exists()
    world.sweeps.clear()
    assert world.wake(when).lines == ["digest: wrote out/digest/2026-03-06.md"]
    assert world.file("2026-03-06").is_file()
    assert world.sweeps == [] and world.decisions() == decisions


def _only_digest(action):
    """``write_text_atomic`` that does ``action`` for the digest's files and else the real thing."""
    real = digest.letter.write_text_atomic
    return lambda path, text: (action if "digest" in str(path) else real)(path, text)


def test_a_file_that_cannot_be_written_exits_1_once_a_day_and_is_tried_again(world):
    world.start()
    world.board(TWO, "2026-03-06 08:00")
    out = world.root / "out/digest"
    out.write_text("a file where the folder should be\n", encoding="utf-8")
    outcome = world.wake("2026-03-06 09:30")
    assert outcome.exit_code == 1
    assert "digest: out/digest/2026-03-06.md was not written" in outcome.problems[0]
    assert world.wake("2026-03-06 10:00").exit_code == 0
    assert world.wake("2026-03-07 08:00").exit_code == 1
    out.unlink()
    assert world.wake("2026-03-07 08:30").exit_code == 0
    assert world.file("2026-03-06").is_file()


def test_a_missing_decision_of_a_past_date_is_not_made_up(world, monkeypatch):
    world.start()
    world.board(TWO, "2026-03-06 08:00")

    def stop(*_args):
        raise Stop

    with monkeypatch.context() as patch:
        patch.setattr(digest, "decide", stop)
        with pytest.raises(Stop):
            world.wake("2026-03-06 09:30")
    world.wake("2026-03-07 08:00")
    assert world.decisions() == [("2026-03-05", "nothing")]
    world.wake("2026-03-07 09:30")
    assert world.decisions() == [("2026-03-05", "nothing"), ("2026-03-07", "email")]
    assert "Yields fall" in world.file("2026-03-07").read_text(encoding="utf-8")


def test_a_wake_that_crosses_midnight_leaves_the_decision_to_the_next_daily_run(
    world, machine_zone, monkeypatch
):
    """The decision belongs to the date on which it is made; the old date's is not made up."""

    def moment(when: str) -> datetime:
        return datetime.fromisoformat(when).replace(tzinfo=machine_zone).astimezone(UTC)

    def run(when: str, ends: str | None = None) -> None:
        def sweep_until(*args, **options):
            result = real(*args, **options)
            if ends is not None:
                world.clock.now = moment(ends)
            return result

        world.clock.now = moment(when)
        monkeypatch.setattr(cli, "sweep_once", sweep_until)
        assert main(argv(world, "wake")) == 0

    real = cli.sweep_once
    monkeypatch.setattr(wake, "utc_now", world.clock)
    _config("digest:\n  mode: preview\n")
    run("2026-03-04 08:00")
    run("2026-03-04 09:30")
    world.board(TWO, "2026-03-04 10:00")
    run("2026-03-05 23:50", ends="2026-03-06 00:05")
    assert world.daily("2026-03-05")["status"] == "done" and len(world.items()) == 1
    assert world.decisions() == [("2026-03-04", "nothing")]
    run("2026-03-06 00:30")
    assert world.decisions() == [("2026-03-04", "nothing")]
    run("2026-03-06 09:30")
    run("2026-03-06 10:00")
    assert world.decisions() == [("2026-03-04", "nothing"), ("2026-03-06", "email")]
    assert "Yields fall" in world.file("2026-03-06").read_text(encoding="utf-8")


def test_a_wake_that_crosses_midnight_in_utc_only_makes_its_decision(world):
    world.wake("2026-03-05 08:00")
    world.wake("2026-03-05 18:55", after_sweep=lambda: world.clock.set("2026-03-05 19:05"))
    assert world.decisions() == [("2026-03-05", "nothing")]


def test_no_decision_without_a_finished_daily_run(world):
    world.wake("2026-03-05 08:00")
    world.path(WA, "beats.md").unlink()
    assert world.wake("2026-03-05 09:30").exit_code == 1
    assert world.decisions() == []


def test_the_first_wake_after_switching_on_makes_one_decision(world):
    world.wake("2026-03-03 08:00", digest=None)
    for day in ("03", "04", "05"):
        world.wake(f"2026-03-{day} 09:30", digest=None)
    assert world.wake("2026-03-05 10:00", digest=None).lines == ["nothing to do"]
    assert world.decisions() == []
    world.wake("2026-03-05 10:30")
    assert world.decisions() == [("2026-03-05", "nothing")]


def test_an_intake_that_fails_is_said_and_made_again_and_does_not_stop_the_wake(world, monkeypatch):
    world.start()
    world.analysis(TWO, "2026-03-05 10:00")

    def broken(*_args):
        raise ValueError("synthetic source text")

    with monkeypatch.context() as patch:
        patch.setattr(digest, "theme_state", broken)
        outcome = world.wake("2026-03-05 10:30")
    assert outcome.exit_code == 1
    assert outcome.problems == ["digest: nothing was taken in (ValueError)"]
    assert world.statuses() == [("mv903", "done")] and world.items() == []
    world.wake("2026-03-06 09:30")
    assert len(world.items()) == 1


def test_a_decision_that_fails_is_said_and_made_by_the_next_wake(world, monkeypatch):
    world.wake("2026-03-05 08:00")

    def broken(*_args):
        raise ValueError("synthetic source text")

    with monkeypatch.context() as patch:
        patch.setattr(digest, "_next_step", broken)
        outcome = world.wake("2026-03-05 09:30")
    assert outcome.exit_code == 1
    assert outcome.problems == ["digest 2026-03-05: no decision was made (ValueError)"]
    assert world.daily("2026-03-05")["status"] == "done" and world.decisions() == []
    world.wake("2026-03-05 10:00")
    assert world.decisions() == [("2026-03-05", "nothing")]


# --- the mode and the command -------------------------------------------------------------------


def _config(text: str | None) -> None:
    if text is not None:
        Path("config.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "text",
    [
        None,
        "ic: {}\n",
        "digest:\n",
        "digest: {}\n",
        "digest:\n  mode: off\n",
        'digest:\n  mode: "off"\n',
    ],
)
def test_with_the_mode_off_or_missing_the_wake_does_no_digest_work(
    world, new_york, monkeypatch, capsys, text
):
    """The same output and exit code as a wake that has no digest, and no table touched."""
    _config(text)
    monkeypatch.setattr(wake, "utc_now", world.clock)
    monkeypatch.setattr(digest, "Digest", None)
    world.pack("2026-03-05 09:00")
    said = []
    for when in ("2026-03-05 08:00", "2026-03-05 09:30", "2026-03-05 10:00"):
        world.clock.set(when)
        assert main(argv(world, "wake")) == 0
        said += capsys.readouterr().out.splitlines()
    assert said == [
        "hub wake: nothing to run",
        "hub wake: ran sweep-2026-03-05 for 1 due item(s)",
        "hub wake: daily run 2026-03-05: done",
        "hub wake: nothing to do",
    ]
    assert all(world.rows(f"SELECT * FROM {table}") == [] for table in TABLES)
    assert not (world.root / "out/digest").exists()


@pytest.mark.parametrize(
    "text",
    [
        "digest:\n  mode: on\n",
        "digest:\n  mode: Preview\n",
        "digest:\n  mode: send\n",
        "digest:\n  mode:\n",
        "digest:\n  mode: [preview]\n",
        "digest: preview\n",
    ],
)
@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_any_other_mode_is_refused_before_the_wake_does_anything(world, capsys, text, extra):
    _config(text)
    before = world.db.read_bytes()
    assert main(argv(world, "wake", *extra)) == 1
    said = capsys.readouterr()
    assert said.out == "" and len(said.err.splitlines()) == 1 and "digest" in said.err
    assert not wake.lock_path().exists() and world.db.read_bytes() == before


@pytest.mark.parametrize(
    "line",
    [
        b"note: 2026-13-45",
        b"note: !!int ''",
        b"note: !!bool maybe",
        b"note: !!timestamp soon",
        b"note: " + b"[" * 5000,
        b"note: [",
        b"note: \xff",
        b"note: \x00",
    ],
    ids=["date", "int", "bool", "timestamp", "deep", "open", "bytes", "nul"],
)
@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_config_that_cannot_be_read_is_the_same_as_none(
    world, new_york, monkeypatch, capsys, line, extra
):
    monkeypatch.setattr(wake, "utc_now", world.clock)
    monkeypatch.setattr(digest, "Digest", None)

    def said(when: str):
        world.clock.set(when)
        return main(argv(world, "wake", *extra)), *capsys.readouterr()

    world.wake("2026-03-05 08:00", digest=None)
    without = said("2026-03-05 08:10")
    assert without[0] == 0 and "nothing to do" in without[1]
    Path("config.yaml").write_bytes(b"digest:\n  mode: preview\n" + line + b"\n")
    assert said("2026-03-05 08:20") == without


def test_a_bad_value_and_no_mode_is_off_and_silent(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text("note: 2026-13-45\n", encoding="utf-8")
    assert digest.resolve_mode(config) == digest.OFF
    assert capsys.readouterr() == ("", "")


def test_the_example_block_turns_the_preview_on(tmp_path):
    example = (Path(__file__).parent.parent / "config.example.yaml").read_text(encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(example, encoding="utf-8")
    assert digest.resolve_mode(config) == digest.OFF, "as shipped the block is a comment"
    block = example[example.index("# digest:\n") :].splitlines()[:2]
    config.write_text("\n".join(line[2:] for line in block) + "\n", encoding="utf-8")
    assert digest.resolve_mode(config) == digest.PREVIEW


def test_a_store_below_0016_is_refused_with_preview_and_works_with_the_mode_off(
    world, new_york, monkeypatch, capsys
):
    old = world.root / "old" / "hub.db"
    conn = store.connect(old)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 16])
    conn.close()
    world.db = old
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.clock.set("2026-03-05 09:30")
    _config("digest:\n  mode: preview\n")
    for extra in ([], ["--dry-run"]):
        assert main(argv(world, "wake", *extra)) == 1
        assert "needs 0016; run `hub db migrate`" in capsys.readouterr().err
    assert world.rows("SELECT * FROM wake_steps") == []
    _config("digest:\n  mode: off\n")
    assert main(argv(world, "wake")) == 0
    assert world.daily("2026-03-05")["status"] == "done"


def test_the_command_with_preview_opens_no_connection_and_writes_the_page(
    world, new_york, monkeypatch, capsys
):
    started = []
    real = subprocess.Popen

    class Spy(real):
        def __init__(self, args, *rest, **options):
            started.append(Path(args[1]).name)
            super().__init__(args, *rest, **options)

    def refuse(*_args, **_kwargs):
        raise AssertionError("no connection")

    monkeypatch.setattr(subprocess, "Popen", Spy)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(ic, "_request", refuse)
    monkeypatch.setattr(wake, "utc_now", world.clock)
    _config("digest:\n  mode: preview\nread:\n  alert_noise_count: 2\n")
    world.pack("2026-03-05 09:00", firings=["2026-03-03 10:00", "2026-03-04 10:00"])
    world.clock.set("2026-03-05 09:30")
    assert main(argv(world, "wake")) == 0
    world.board(TWO, "2026-03-06 08:00")
    world.clock.set("2026-03-06 09:30")
    assert main(argv(world, "wake")) == 0
    assert "hub wake: digest: wrote out/digest/2026-03-06.md" in capsys.readouterr().out
    text = world.file("2026-03-06").read_text(encoding="utf-8")
    assert "Yields fall" in text and "1 alert fires often" in text
    assert set(started) == {"read_beats.py"}
    findings = world.rows("SELECT status FROM findings")
    assert findings and {row["status"] for row in findings} == {"new"}
    assert world.rows("SELECT * FROM read_deliveries") == []


def test_a_dry_run_says_what_is_owed_and_changes_nothing(world, monkeypatch):
    world.start()
    world.board(TWO, "2026-03-06 08:00")
    world.wake("2026-03-06 09:30")
    world.file("2026-03-06").unlink()
    world.wake("2026-03-07 09:30", digest=None)
    before = [world.rows(f"SELECT * FROM {table}") for table in TABLES]
    world.clock.set("2026-03-07 10:00")
    with cli.sweep.open_readonly(world.db) as conn:
        lines = wake.preview(
            conn, sources=world.sources, clock=world.clock, zone=NY, digest=world.digest
        )
    assert lines == [
        "would make the digest's decision for 2026-03-07",
        "would write out/digest/2026-03-06.md",
    ]
    assert [world.rows(f"SELECT * FROM {table}") for table in TABLES] == before
    assert not world.file("2026-03-06").exists()


# --- parts 1 and 2, on made-up rows -------------------------------------------------------------

NOW = at("2026-03-10 09:00")


def write(n: int, status="applied", *, old="10", new="12", attended=False, undoes=None):
    return digest.AppWrite(
        n, f"Level {n}", old, new, status, attended, "the text moved", MV, "2026-03-09", undoes
    )


def texts(conn) -> list[str]:
    return [row["text"] for row in digest.waiting(conn)]


def test_a_change_in_the_app_shows_old_new_why_source_and_date_once(db):
    assert digest.take_writes(db, [write(1)], NOW) == 1
    assert digest.take_writes(db, [write(1)], NOW + timedelta(days=1)) == 0
    assert texts(db) == ["Level 1: 10 -> 12. Why: the text moved. Source: mv-analyst, 2026-03-09."]


def test_a_change_made_in_a_session_is_not_news(db):
    assert digest.take_writes(db, [write(1, attended=True)], NOW) == 0
    assert digest.take_writes(db, [write(2, "failed"), write(3, "pending")], NOW) == 0
    assert states(db) == []


@pytest.mark.parametrize("side", ["old", "new"])
def test_a_missing_value_is_said(db, side):
    digest.take_writes(db, [write(1, **{side: None})], NOW)
    assert texts(db)[0].startswith(f"Level 1: changed, {side} value not recorded.")


@pytest.mark.parametrize("settled", ["applied", "failed"])
def test_an_unknown_write_and_its_settlement(db, settled):
    digest.take_writes(db, [write(1, "unknown")], NOW)
    assert "not known whether the app took it" in texts(db)[0]
    digest.take_writes(db, [write(1, settled)], NOW)
    assert states(db)[0] == ("dropped", "settled")
    assert len(texts(db)) == (1 if settled == "applied" else 0)


def test_an_unknown_write_that_went_out_and_was_applied_makes_its_own_line(db):
    digest.take_writes(db, [write(1, "unknown")], NOW)
    decide(db, "2026-03-10 09:30")
    digest.take_writes(db, [write(1)], NOW)
    assert states(db) == [("waiting", None), ("waiting", None)]
    assert len(texts(db)) == 1 and "10 -> 12" in texts(db)[0]


@pytest.mark.parametrize("attended", [False, True])
def test_a_change_undone_while_it_waits_drops_both(db, attended):
    digest.take_writes(db, [write(1)], NOW)
    undo = write(2, old="12", new="10", undoes=1, attended=attended)
    for _ in range(2):
        assert digest.take_writes(db, [write(1), undo], NOW) == 0
        assert texts(db) == []
    assert set(states(db)) == {("dropped", "undone")}


def test_a_change_undone_after_it_went_out_makes_a_new_line(db):
    digest.take_writes(db, [write(1)], NOW)
    decide(db, "2026-03-10 09:30")
    digest.take_writes(db, [write(1), write(2, old="12", new="10", undoes=1)], NOW)
    assert len(texts(db)) == 1 and texts(db)[0].startswith("Level 2: undone: 12 -> 10.")


def test_an_undo_waits_while_the_change_is_in_an_email_on_its_way(db):
    digest.take_writes(db, [write(1)], NOW)
    db.execute("UPDATE digest_items SET state = 'held'")
    both = [write(1), write(2, undoes=1)]
    assert digest.take_writes(db, both, NOW) == 0
    db.execute("UPDATE digest_items SET state = 'sent'")
    assert digest.take_writes(db, both, NOW) == 1


def suggest(change="raise the level", outcome="suggestion"):
    return digest.Suggestion("ZZHELD", change, outcome, "the text moved", MV)


def run(day: int) -> datetime:
    return at(f"2026-03-{day:02d} 07:00")


def test_only_a_suggestion_makes_a_line_with_its_reason_and_the_age_of_the_run(db):
    rows = [suggest(), digest.Suggestion("ZZLONE", "none", "cannot-tell", "no price", MV)]
    assert digest.take_suggestions(db, run(10), rows, NOW) == 1
    assert digest.take_suggestions(db, run(11), rows, NOW) == 0, "the same suggestion again"
    text = decide(db, "2026-03-13 09:30")["text"]
    assert "- ZZHELD: raise the level. Why: the text moved. (from a run 2 days old)\n" in text, (
        "the age of the newest run"
    )


@pytest.mark.parametrize("later", ["none", "cannot-tell", "another"])
def test_a_suggestion_a_newer_run_no_longer_gives_is_dropped(db, later):
    digest.take_suggestions(db, run(10), [suggest()], NOW)
    rows = {
        "none": [],
        "cannot-tell": [suggest(outcome="cannot-tell")],
        "another": [suggest("lower the level")],
    }[later]
    digest.take_suggestions(db, run(11), rows, NOW)
    assert states(db)[0] == ("dropped", "overtaken")
    assert len(texts(db)) == (1 if later == "another" else 0)
    digest.take_suggestions(db, run(12), [suggest()], NOW)
    assert len(texts(db)) == 1 and "raise the level" in texts(db)[0], "given again later"


def test_an_older_run_changes_nothing(db):
    digest.take_suggestions(db, run(10), [suggest()], NOW)
    assert digest.take_suggestions(db, run(9), [], NOW) == 0
    assert len(texts(db)) == 1


# --- the store ----------------------------------------------------------------------------------


def test_the_store_refuses_a_change_of_state_outside_the_grammar(db):
    add(db, 1, "2026-03-10 09:00")
    change = "UPDATE digest_items SET state = ?, reason = ?"
    with pytest.raises(sqlite3.IntegrityError, match="not allowed"):
        db.execute(change, ("sent", None))
    db.execute(change, ("held", None))
    db.execute(change, ("sent", None))
    for state, reason in (("waiting", None), ("dropped", "synthetic")):
        with pytest.raises(sqlite3.IntegrityError, match="not allowed"):
            db.execute(change, (state, reason))
