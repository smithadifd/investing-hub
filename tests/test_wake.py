"""The wake. Folders, markers and analyses are made up; the test sets the clock and the zone."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hub import cli, ic, producers, store, sweep, wake
from hub.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "producers"
NY = ZoneInfo("America/New_York")
WA, MV = "week-ahead", "mv-analyst"
OLD = "2026-01-20 12:00"


class Stop(BaseException):
    """A run that is stopped in the middle."""


def at(text: str) -> datetime:
    """A local (New York) time as an instant."""
    return datetime.fromisoformat(text).replace(tzinfo=NY).astimezone(UTC)


class Clock:
    """Set by the test; one second later at each reading."""

    def __init__(self) -> None:
        self.now = at(OLD)

    def set(self, text: str) -> None:
        self.now = at(text) - timedelta(seconds=1)

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


class World:
    """One made-up instance and its two sources."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.roots = {}
        for key, name in (
            ("mv_analyst_root", MV),
            ("week_ahead_root", WA),
            ("triage_queue_dir", "triage-queue"),
        ):
            shutil.copytree(FIXTURES / name, root / name)
            self.roots[key] = root / name
        for marker in (root / MV / "state" / "done").iterdir():
            marker.unlink()
        (root / WA / "state" / "done").mkdir(parents=True)
        for name in (MV, WA):
            for path in (root / name).rglob("*"):
                if path.is_file():
                    self.touch(path, OLD)
        self.db = root / "data" / "hub.db"
        conn = store.connect(self.db)
        store.migrate(conn)
        conn.close()
        self.clock = Clock()
        self.sources = wake.default_sources(
            mv_analyst_root=self.roots["mv_analyst_root"],
            week_ahead_root=self.roots["week_ahead_root"],
        )
        self.sweeps: list[str] = []

    # --- the sources ---

    def path(self, source: str, relative: str) -> Path:
        return self.root / source / relative

    def folder(self, source: str) -> Path:
        return self.path(source, "state/done")

    def touch(self, path: Path, when: str) -> None:
        moment = at(when).timestamp()
        os.utime(path, (moment, moment))

    def mark(self, source: str, item: str, when: str, text: str | None = None) -> Path:
        """Write a marker at ``when``, stating that time unless ``text`` is given."""
        if text is None:
            text = at(when).astimezone(NY).strftime("%Y-%m-%dT%H:%M:%S%z") + "\n"
            if source == WA:
                text += "slot: synthetic\n"
        path = self.folder(source) / item
        path.write_text(text, encoding="utf-8")
        self.touch(path, when)
        return path

    def edit(self, source: str, relative: str, when: str) -> None:
        path = self.path(source, relative)
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self.touch(path, when)

    # --- runs ---

    def wake(
        self, when: str, *, before_sweep=None, after_sweep=None, sources=None, digest=None
    ) -> wake.Outcome:
        self.clock.set(when)

        def run_sweep(*, on, now):
            if before_sweep is not None:
                before_sweep()
            result = cli.sweep_once(
                "wake", db=self.db, on=on, now=now, out_dir=self.root / "out/sweep", **self.roots
            )
            self.sweeps.append(on.isoformat())
            if after_sweep is not None:
                after_sweep()
            return result

        conn = store.connect(self.db)
        try:
            return wake.run_wake(
                conn,
                sources=self.sources if sources is None else sources,
                sweep=run_sweep,
                clock=self.clock,
                zone=NY,
                digest=digest,
            )
        finally:
            conn.close()

    def begin(self) -> None:
        """The starting point at 08:00 on Thursday 2026-03-05, and that day's daily run."""
        assert self.wake("2026-03-05 08:00").exit_code == 0
        assert self.wake("2026-03-05 09:30").exit_code == 0
        assert self.daily("2026-03-05")["status"] == "done"
        self.sweeps.clear()

    # --- the store ---

    def rows(self, query: str, params=()) -> list[sqlite3.Row]:
        conn = store.connect(self.db)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def landings(self) -> list[sqlite3.Row]:
        return self.rows(
            "SELECT l.*, s.status, s.attempts, s.unquiet_at, s.done_at, s.alerted_on, s.reason,"
            " s.sweep_name"
            " FROM wake_steps s JOIN source_landings l ON l.id = s.landing_id ORDER BY l.id"
        )

    def statuses(self) -> list[tuple[str, str]]:
        return [(row["item"], row["status"]) for row in self.landings()]

    def daily(self, day: str) -> sqlite3.Row | None:
        rows = self.rows("SELECT * FROM wake_steps WHERE kind = 'daily' AND local_date = ?", (day,))
        return rows[0] if rows else None

    def folders(self) -> list[tuple[str, str, str]]:
        rows = self.rows("SELECT * FROM wake_steps WHERE kind = 'folder' ORDER BY id")
        return [(row["source"], row["local_date"], row["status"]) for row in rows]

    def words(self) -> dict[str, str]:
        return {
            row["item"]: wake.timeliness(
                datetime.fromisoformat(row["landed_at"]), datetime.fromisoformat(row["done_at"]), NY
            )
            for row in self.landings()
            if row["status"] == "done"
        }

    def shown(self, when: str) -> list[str]:
        """What session-open prints for the wake."""
        with sweep.open_readonly(self.db) as conn:
            return wake.status_lines(conn, lock_file=wake.lock_path(), now=at(when), zone=NY)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ic.TOKEN_ENV, raising=False)
    monkeypatch.delenv(ic.PACK_TOKEN_ENV, raising=False)
    return World(tmp_path)


@pytest.fixture
def new_york():
    """The machine's own time zone, for the commands that ask the system."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


def argv(world: World, command: str, *extra: str) -> list[str]:
    return [
        command,
        "--db",
        str(world.db),
        "--mv-analyst-root",
        str(world.roots["mv_analyst_root"]),
        "--week-ahead-root",
        str(world.roots["week_ahead_root"]),
        "--triage-queue-dir",
        str(world.roots["triage_queue_dir"]),
        *extra,
    ]


# --- no work, and the starting point ------------------------------------------------------------


def test_with_no_work_one_line_exit_0_and_the_store_is_unchanged(world):
    world.begin()
    before = world.db.read_bytes()
    outcome = world.wake("2026-03-05 10:00")
    assert (outcome.exit_code, outcome.lines, outcome.problems) == (0, ["nothing to do"], [])
    assert world.db.read_bytes() == before
    assert world.sweeps == []


def test_the_first_wake_stores_the_starting_point_also_with_empty_folders(world):
    outcome = world.wake("2026-03-05 08:00")
    assert outcome.exit_code == 0
    assert [r["source"] for r in world.rows("SELECT * FROM wake_starts ORDER BY source")] == [
        MV,
        WA,
    ]
    assert world.landings() == [] and world.sweeps == []
    assert world.shown("2026-03-05 08:05") == [
        "wake week-ahead: nothing since the start on 2026-03-05",
        "wake mv-analyst: nothing since the start on 2026-03-05",
    ]


def test_old_landings_are_a_baseline_and_the_next_one_is_processed(world):
    world.mark(WA, "2026-02-23", "2026-02-22 16:20")
    world.mark(MV, "mv903", "2026-02-19 15:00")
    world.wake("2026-03-05 08:00")
    assert world.statuses() == [("2026-02-23", "baseline"), ("mv903", "baseline")]
    assert world.sweeps == []
    world.mark(WA, "2026-03-02", "2026-03-05 08:10")
    world.wake("2026-03-05 08:35")
    assert world.sweeps == ["2026-03-05"]
    assert world.statuses() == [
        ("2026-02-23", "baseline"),
        ("mv903", "baseline"),
        ("2026-03-02", "done"),
    ]


def test_a_source_whose_folder_is_missing_starts_when_it_is_back(world):
    folder = world.folder(MV)
    folder.rmdir()
    assert world.wake("2026-03-05 08:00").exit_code == 1
    assert [r["source"] for r in world.rows("SELECT source FROM wake_starts")] == [WA]
    folder.mkdir()
    world.mark(MV, "mv903", "2026-02-19 15:00")
    assert world.wake("2026-03-05 08:30").exit_code == 0
    assert world.statuses() == [("mv903", "baseline")]
    world.mark(MV, "mv904", "2026-03-05 08:35")
    world.wake("2026-03-05 09:00")
    assert world.statuses() == [("mv903", "baseline"), ("mv904", "done")]


def test_a_source_added_later_starts_with_its_own_baseline(world):
    world.mark(MV, "mv903", "2026-02-19 15:00")
    only_week_ahead = world.sources[:1]
    world.wake("2026-03-05 08:00", sources=only_week_ahead)
    assert world.landings() == []
    world.wake("2026-03-05 08:30")
    assert world.statuses() == [("mv903", "baseline")]


def test_a_stop_halfway_through_the_starting_point_leaves_nothing(world, monkeypatch):
    world.mark(WA, "2026-02-23", "2026-02-22 16:20")
    world.mark(MV, "mv903", "2026-02-19 15:00")
    real, calls = wake._insert_landing, []

    def stop_at_the_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise Stop
        real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(wake, "_insert_landing", stop_at_the_second)
        with pytest.raises(Stop):
            world.wake("2026-03-05 08:00")
    assert world.landings() == [] and world.rows("SELECT * FROM wake_starts") == []
    world.wake("2026-03-05 08:30")
    assert world.statuses() == [("2026-02-23", "baseline"), ("mv903", "baseline")]


# --- a marker folder that cannot be read --------------------------------------------------------


def test_a_missing_folder_exits_1_once_a_day_is_shown_and_ends_when_it_is_back(world):
    world.begin()
    folder = world.folder(MV)
    folder.rmdir()
    first = world.wake("2026-03-05 10:00")
    assert first.exit_code == 1
    assert first.problems == ["mv-analyst: the marker folder is missing"]
    assert world.wake("2026-03-05 10:30").exit_code == 0
    assert "WARN wake mv-analyst: the marker folder is missing" in world.shown("2026-03-05 10:35")
    assert world.wake("2026-03-06 08:00").exit_code == 1
    assert world.folders() == [(MV, "2026-03-05", "failed"), (MV, "2026-03-06", "failed")]
    folder.mkdir()
    assert world.wake("2026-03-06 08:30").exit_code == 0
    assert world.folders() == [(MV, "2026-03-05", "done"), (MV, "2026-03-06", "done")]
    assert "wake mv-analyst: nothing since the start on 2026-03-05" in world.shown(
        "2026-03-06 08:35"
    )


def test_a_folder_gone_twice_on_one_date_is_shown_again_without_a_second_alert(world):
    world.begin()
    folder = world.folder(MV)
    folder.rmdir()
    assert world.wake("2026-03-05 10:00").exit_code == 1
    folder.mkdir()
    world.wake("2026-03-05 10:30")
    folder.rmdir()
    assert world.wake("2026-03-05 11:00").exit_code == 0
    assert world.folders() == [(MV, "2026-03-05", "failed")]


def test_a_daily_run_is_not_done_while_a_marker_folder_is_missing(world):
    world.wake("2026-03-05 08:00")
    world.folder(MV).rmdir()
    world.wake("2026-03-05 09:30")
    daily = world.daily("2026-03-05")
    assert daily["status"] == "failed"
    assert daily["reason"] == "mv-analyst: the marker folder is missing"


@pytest.mark.parametrize("kind", ["link", "folder", "oversize"])
def test_a_marker_that_cannot_be_read_is_a_failure_and_never_a_landing(world, kind):
    world.begin()
    marker = world.folder(MV) / "mv905"
    if kind == "link":
        target = world.root / "elsewhere"
        target.write_text("2026-03-05T10:00:00-0500\n", encoding="utf-8")
        marker.symlink_to(target)
    elif kind == "folder":
        marker.mkdir()
    else:
        marker.write_bytes(b"x" * (wake.MARKER_MAX_BYTES + 1))
    outcome = world.wake("2026-03-05 11:00")
    assert outcome.exit_code == 1
    assert outcome.problems == ["mv-analyst: 1 marker(s) cannot be read"]
    assert world.landings() == []


# --- a landing ----------------------------------------------------------------------------------


def test_a_weekly_marker_waits_20_minutes_then_gives_one_sweep(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 16:20")
    outcome = world.wake("2026-03-05 16:30")
    assert outcome.exit_code == 0
    assert outcome.lines == ["waits: week-ahead 2026-03-02: waiting until both sources are quiet"]
    assert world.sweeps == [] and world.statuses() == [("2026-03-02", "open")]
    world.wake("2026-03-05 17:00")
    assert world.sweeps == ["2026-03-05"]
    assert world.statuses() == [("2026-03-02", "done")]
    assert world.landings()[0]["sweep_name"] == "sweep-2026-03-05"
    assert (world.root / "out/sweep/2026-03-05.md").is_file()
    assert world.wake("2026-03-05 17:30").lines == ["nothing to do"]
    assert world.sweeps == ["2026-03-05"]


def test_index_files_older_than_the_marker_do_not_hold_it_back(world):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 15:00")
    world.edit(MV, "index/calls.md", "2026-03-05 15:02")  # the other index files stay old
    world.wake("2026-03-05 15:30")
    assert world.statuses() == [("mv903", "done")]


def test_a_landing_waits_for_the_other_source_then_gets_one_attempt_after_3_hours(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 16:00")
    world.path(WA, "beats.md").unlink()  # so that the attempt fails
    for when in ("16:30", "17:30", "18:30"):
        world.edit(MV, "index/themes.md", f"2026-03-05 {when}")
        world.wake(f"2026-03-05 {when}")
    assert world.sweeps == []
    world.edit(MV, "index/themes.md", "2026-03-05 19:25")
    assert world.wake("2026-03-05 19:30").exit_code == 1
    assert world.sweeps == ["2026-03-05"]
    assert world.landings()[0]["unquiet_at"] is not None
    world.edit(MV, "index/themes.md", "2026-03-05 19:55")
    world.wake("2026-03-05 20:00")
    assert world.sweeps == ["2026-03-05"], "the one attempt without quiet is used"
    world.wake("2026-03-05 20:30")
    assert len(world.sweeps) == 2, "quiet again"


def test_an_old_failed_landing_does_not_finish_a_fresh_one_still_being_written(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    assert world.wake("2026-03-05 10:30").exit_code == 1
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 10:35")
    world.mark(MV, "mv903", "2026-03-05 13:55")
    world.wake("2026-03-05 14:00")
    assert world.sweeps == ["2026-03-05", "2026-03-05"]
    assert world.statuses() == [("2026-03-02", "done"), ("mv903", "open")]
    assert world.landings()[1]["attempts"] == 0
    world.wake("2026-03-05 14:30")
    assert world.statuses() == [("2026-03-02", "done"), ("mv903", "done")]


def test_before_noon_an_attempt_without_quiet_does_not_finish_the_daily_run(world):
    world.wake("2026-03-05 08:00")
    world.mark(WA, "2026-03-02", "2026-03-05 08:10")
    for when in ("08:30", "09:30", "10:30"):
        world.edit(MV, "index/themes.md", f"2026-03-05 {when}")
        world.wake(f"2026-03-05 {when}")
    world.edit(MV, "index/themes.md", "2026-03-05 11:25")
    world.wake("2026-03-05 11:30")
    assert world.statuses() == [("2026-03-02", "done")]
    daily = world.daily("2026-03-05")
    assert (daily["status"], daily["attempts"], daily["unquiet_at"]) == ("open", 0, None)


def test_a_stop_in_the_attempt_without_quiet_uses_it_up(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.edit(MV, "index/themes.md", "2026-03-05 13:25")

    def stop():
        raise Stop

    with pytest.raises(Stop):
        world.wake("2026-03-05 13:30", before_sweep=stop)
    assert world.landings()[0]["unquiet_at"] is not None
    world.edit(MV, "index/themes.md", "2026-03-05 13:55")
    world.wake("2026-03-05 14:00")
    assert world.sweeps == []
    assert "an attempt did not finish" in world.shown("2026-03-05 14:01")[0]


def test_a_failed_attempt_with_quiet_does_not_use_up_the_one_without(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    world.wake("2026-03-05 10:30")
    row = world.landings()[0]
    assert (row["status"], row["attempts"], row["unquiet_at"]) == ("failed", 1, None)
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 13:25")
    world.wake("2026-03-05 13:30")
    assert world.statuses() == [("2026-03-02", "done")]


def test_a_failed_landing_past_the_limit_gets_its_attempt_like_an_open_one(world):
    """The 3-hour limit asks for open or failed, not for open alone."""
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    world.wake("2026-03-05 10:30")
    assert world.statuses() == [("2026-03-02", "failed")]
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 10:35")
    world.edit(MV, "index/themes.md", "2026-03-05 13:25")
    world.wake("2026-03-05 13:30")
    assert world.landings()[0]["unquiet_at"] is not None
    assert world.statuses() == [("2026-03-02", "done")]


def test_an_attempt_without_quiet_counts_only_for_rows_that_have_not_used_theirs(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.path(WA, "beats.md").unlink()
    world.edit(MV, "index/themes.md", "2026-03-05 13:25")
    world.wake("2026-03-05 13:30")
    assert world.landings()[0]["attempts"] == 1
    world.mark(MV, "mv903", "2026-03-05 13:35")
    world.edit(MV, "index/themes.md", "2026-03-05 16:55")
    world.wake("2026-03-05 17:00")
    assert [(r["item"], r["status"], r["attempts"]) for r in world.landings()] == [
        ("2026-03-02", "failed", 1),
        ("mv903", "done", 1),
    ]


def test_a_file_written_after_the_wake_started_is_not_quiet(world):
    """The quiet time is measured from a reading taken after the files were listed."""
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    path = world.path(MV, "index/themes.md")
    moment = at("2026-03-05 11:00").timestamp() + 0.5
    os.utime(path, (moment, moment))
    world.wake("2026-03-05 11:00")
    assert world.sweeps == []


def test_a_file_time_later_than_now_is_ignored(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.touch(world.path(MV, "index/themes.md"), "2026-03-09 10:00")
    world.wake("2026-03-05 10:30")
    assert world.statuses() == [("2026-03-02", "done")]


# --- changed while reading ----------------------------------------------------------------------


@pytest.mark.parametrize("change", ["file", "marker", "new marker"])
def test_a_change_during_the_sweep_fails_the_landing_and_the_daily_run(world, change):
    world.wake("2026-03-05 08:00")
    world.mark(WA, "2026-03-02", "2026-03-05 08:40")
    world.mark(MV, "mv903", "2026-03-05 08:45")

    def write():
        if change == "file":
            world.edit(WA, "ledger/calls.md", "2026-03-05 09:30")
        elif change == "marker":
            world.mark(WA, "2026-03-02", "2026-03-05 09:30")
        else:
            world.mark(WA, "2026-03-09", "2026-03-05 09:30")

    outcome = world.wake("2026-03-05 09:30", before_sweep=write)
    assert outcome.exit_code == 1
    assert world.statuses() == [("2026-03-02", "failed"), ("mv903", "done")]
    assert world.daily("2026-03-05")["status"] == "failed"
    world.wake("2026-03-05 10:00")
    assert world.daily("2026-03-05")["status"] == "done"
    assert "failed" not in dict(world.statuses()).values()


def test_a_marker_gone_just_before_the_sweep_fails_the_landing_and_the_daily_run(
    world, monkeypatch
):
    world.wake("2026-03-05 08:00")
    marker = world.mark(WA, "2026-03-02", "2026-03-05 08:40")
    real = wake._begin_attempt

    def begin_then_remove(*args):
        real(*args)
        marker.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(wake, "_begin_attempt", begin_then_remove)
        assert world.wake("2026-03-05 09:30").exit_code == 1
    assert world.statuses() == [("2026-03-02", "failed")]
    assert world.daily("2026-03-05")["status"] == "failed"


# --- redone analyses ----------------------------------------------------------------------------


def test_a_failed_landing_whose_marker_is_rewritten_is_superseded_and_gives_no_alert(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 16:00")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    assert world.wake("2026-03-05 16:30").exit_code == 1
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 16:40")
    world.mark(WA, "2026-03-02", "2026-03-05 16:41")
    assert world.wake("2026-03-05 17:30").exit_code == 0
    assert world.statuses() == [("2026-03-02", "superseded"), ("2026-03-02", "done")]
    beats.unlink()  # the source cannot be read next day: only a due landing would alert
    assert world.wake("2026-03-06 08:00").lines == ["nothing to do"]
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-06 08:01")
    assert world.wake("2026-03-06 09:30").exit_code == 0
    assert not any("WARN" in line for line in world.shown("2026-03-06 09:35"))


def test_a_failed_landing_with_the_same_marker_is_finished_by_the_next_quiet_wake(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 16:00")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    assert world.wake("2026-03-05 16:30").exit_code == 1
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 16:35")
    assert world.wake("2026-03-05 17:00").exit_code == 0
    row = world.landings()[0]
    assert (row["status"], row["attempts"], row["reason"]) == ("done", 2, None)


def test_an_open_landing_whose_marker_is_rewritten_is_superseded(world):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 15:00")
    world.wake("2026-03-05 15:10")
    world.mark(MV, "mv903", "2026-03-05 15:20")
    world.wake("2026-03-05 15:30")
    assert world.statuses() == [("mv903", "superseded"), ("mv903", "open")]
    world.wake("2026-03-05 16:00")
    assert world.statuses() == [("mv903", "superseded"), ("mv903", "done")]


def test_a_marker_put_back_unchanged_goes_on_as_the_same_landing(world):
    world.begin()
    marker = world.mark(MV, "mv903", "2026-03-05 15:00")
    text = marker.read_text(encoding="utf-8")
    world.wake("2026-03-05 15:10")
    marker.unlink()
    world.wake("2026-03-05 15:30")
    assert world.landings()[0]["marker_gone_at"] is not None and world.sweeps == []
    world.mark(MV, "mv903", "2026-03-05 15:35", text)
    world.wake("2026-03-05 16:00")
    assert world.statuses() == [("mv903", "done")]
    assert world.landings()[0]["marker_gone_at"] is None


def test_a_done_marker_put_back_unchanged_is_not_new_work(world):
    world.begin()
    marker = world.mark(MV, "mv903", "2026-03-05 15:00")
    text = marker.read_text(encoding="utf-8")
    world.wake("2026-03-05 15:30")
    marker.unlink()
    world.wake("2026-03-05 16:00")
    world.mark(MV, "mv903", "2026-03-05 16:05", text)
    assert world.wake("2026-03-05 16:30").lines == ["nothing to do"]


def test_a_failed_landing_whose_marker_is_back_is_done_by_the_next_quiet_wake(world):
    world.begin()
    first = world.mark(WA, "2026-03-02", "2026-03-05 10:00").read_text(encoding="utf-8")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    assert world.wake("2026-03-05 10:30").exit_code == 1
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 10:35")
    world.mark(WA, "2026-03-02", "2026-03-05 10:50")
    world.wake("2026-03-05 11:00")
    assert world.statuses() == [("2026-03-02", "superseded"), ("2026-03-02", "open")]
    world.mark(WA, "2026-03-02", "2026-03-05 11:05", first)
    assert world.wake("2026-03-05 11:30").exit_code == 0
    assert world.statuses() == [("2026-03-02", "done"), ("2026-03-02", "superseded")]
    assert world.wake("2026-03-05 12:00").lines == ["nothing to do"]


@pytest.mark.parametrize("status", ["done", "baseline"])
def test_a_marker_back_to_a_finished_landing_leaves_nothing_due(world, status):
    landed = "2026-03-05 15:00" if status == "done" else "2026-02-19 15:00"
    if status == "done":
        world.begin()
    first = world.mark(MV, "mv903", landed).read_text(encoding="utf-8")
    if status == "baseline":
        world.begin()
    world.wake("2026-03-05 15:30")
    assert world.statuses() == [("mv903", status)]
    world.sweeps.clear()
    world.mark(MV, "mv903", "2026-03-05 15:40")
    world.wake("2026-03-05 15:50")
    assert world.statuses() == [("mv903", status), ("mv903", "open")]
    world.mark(MV, "mv903", "2026-03-05 15:55", first)
    assert world.wake("2026-03-05 16:30").lines == ["nothing to run"]
    assert world.statuses() == [("mv903", status), ("mv903", "superseded")]
    assert world.wake("2026-03-05 17:00").lines == ["nothing to do"]
    assert world.sweeps == []


def _superseded_then_done(world: World) -> str:
    """mv903 with one content superseded and a later one done; returns the first content."""
    world.begin()
    first = world.mark(MV, "mv903", "2026-03-05 15:00").read_text(encoding="utf-8")
    world.wake("2026-03-05 15:10")
    world.mark(MV, "mv903", "2026-03-05 15:20")
    world.wake("2026-03-05 15:50")
    assert world.statuses() == [("mv903", "superseded"), ("mv903", "done")]
    assert world.wake("2026-03-05 16:20").lines == ["nothing to do"]
    return first


def test_a_returned_marker_is_work_when_nothing_else_is_due(world):
    first = _superseded_then_done(world)
    world.mark(MV, "mv903", "2026-03-05 16:25", first)
    outcome = world.wake("2026-03-05 16:50")
    assert "mv-analyst mv903: done, same day" in outcome.lines
    assert world.statuses() == [("mv903", "done"), ("mv903", "done")]
    assert world.wake("2026-03-05 17:20").lines == ["nothing to do"]


def test_the_dry_run_shows_a_returned_marker_as_a_wake_would_take_it(world):
    first = _superseded_then_done(world)
    world.mark(MV, "mv903", "2026-03-05 16:25", first)
    before = world.db.read_bytes()

    def preview(when: str) -> list[str]:
        world.clock.set(when)
        with sweep.open_readonly(world.db) as conn:
            return wake.preview(conn, sources=world.sources, clock=world.clock, zone=NY)

    assert preview("2026-03-05 16:30") == [
        "would run no sweep",
        "waits: mv-analyst mv903: waiting until both sources are quiet",
    ]
    assert preview("2026-03-05 16:50") == [
        "would run sweep-2026-03-05, for:",
        "  mv-analyst mv903",
    ]
    assert world.db.read_bytes() == before


def test_a_returned_landing_keeps_its_times_attempts_and_alert_date(world):
    """Its one attempt without quiet stays used, so it waits for quiet, after a restart too."""
    world.begin()
    first = world.mark(WA, "2026-03-02", "2026-03-05 10:00").read_text(encoding="utf-8")
    beats = world.path(WA, "beats.md")
    text = beats.read_text(encoding="utf-8")
    beats.unlink()
    world.edit(MV, "index/themes.md", "2026-03-05 13:25")
    assert world.wake("2026-03-05 13:30").exit_code == 1
    kept = ("landed_at", "landed_estimated", "first_seen_at", "attempts", "unquiet_at")
    kept += ("alerted_on",)
    original = {key: world.landings()[0][key] for key in kept}
    assert original["attempts"] == 1 and original["unquiet_at"] is not None
    assert original["alerted_on"] == "2026-03-05"

    world.mark(WA, "2026-03-02", "2026-03-05 13:40")
    world.wake("2026-03-05 13:45")
    assert world.statuses() == [("2026-03-02", "superseded"), ("2026-03-02", "open")]
    world.mark(WA, "2026-03-02", "2026-03-05 14:10", first)
    # Each wake is a new connection: only the store says that the attempt was used.
    for when in ("14:30", "15:00"):
        world.edit(MV, "index/themes.md", f"2026-03-05 {when}")
        assert world.wake(f"2026-03-05 {when}").exit_code == 0
        assert world.statuses() == [("2026-03-02", "open"), ("2026-03-02", "superseded")]
        assert {key: world.landings()[0][key] for key in kept} == original
    assert world.sweeps == ["2026-03-05"], "no second attempt without quiet"
    assert world.shown("2026-03-05 15:01")[0] == (
        "wake week-ahead: 2026-03-02 waiting, landed 5h 1m ago:"
        " waiting until both sources are quiet"
    )

    assert world.wake("2026-03-05 15:30").exit_code == 0, "it failed again on the same date"
    assert world.statuses()[0] == ("2026-03-02", "failed")
    beats.write_text(text, encoding="utf-8")
    world.touch(beats, "2026-03-05 15:35")
    world.wake("2026-03-05 16:00")
    assert world.statuses() == [("2026-03-02", "done"), ("2026-03-02", "superseded")]
    assert world.landings()[0]["attempts"] == 3


def test_a_stop_between_superseding_and_opening_again_leaves_both_as_they_were(world, monkeypatch):
    world.begin()
    first = world.mark(MV, "mv903", "2026-03-05 15:00").read_text(encoding="utf-8")
    world.wake("2026-03-05 15:10")
    world.mark(MV, "mv903", "2026-03-05 15:20")
    world.wake("2026-03-05 15:30")
    before = world.statuses()
    assert before == [("mv903", "superseded"), ("mv903", "open")]
    world.mark(MV, "mv903", "2026-03-05 15:35", first)
    real, calls = wake._set_status, []

    def stop_at_the_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise Stop
        real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(wake, "_set_status", stop_at_the_second)
        with pytest.raises(Stop):
            world.wake("2026-03-05 15:40")
    assert world.statuses() == before
    world.wake("2026-03-05 16:00")
    assert world.statuses() == [("mv903", "done"), ("mv903", "superseded")]


def test_a_landing_whose_marker_is_gone_waits_and_the_daily_run_does_not(world):
    world.begin()
    marker = world.mark(MV, "mv903", "2026-03-05 15:00")
    world.wake("2026-03-05 15:10")
    marker.unlink()
    outcome = world.wake("2026-03-05 15:30")
    assert outcome.lines == ["waits: mv-analyst mv903: waiting for its marker"]
    early = world.shown("2026-03-05 16:00")[1]
    assert early.startswith("wake mv-analyst: mv903 waiting, landed 1h 0m ago")
    assert "gone" not in early
    world.wake("2026-03-05 19:30")
    assert world.sweeps == []
    assert world.shown("2026-03-05 19:30")[1].endswith("; its marker is gone")
    assert world.wake("2026-03-06 09:30").exit_code == 0
    assert world.daily("2026-03-06")["status"] == "done"
    assert world.statuses() == [("mv903", "open")]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "2026-03-07T10:00:00-0500\n",  # later than now
        "2026-03-05T14:50:00\n",  # no offset
        " 2026-03-05T14:50:00-0500\n",
        "2026-03-05 14:50:00-0500\n",
        "at 2026-03-05T14:50:00-0500\n",
        "2026-02-30T14:50:00-0500\n",
    ],
)
def test_a_marker_without_a_usable_time_gets_an_estimated_one(world, text):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 15:00", text)
    world.wake("2026-03-05 15:30")
    row = world.landings()[0]
    assert row["landed_estimated"] == 1 and row["landed_at"] == row["first_seen_at"]
    assert row["landed_at"].startswith("2026-03-05T15:30:")
    assert row["status"] == "done"
    assert "(estimated)" in world.shown("2026-03-05 15:35")[1]


@pytest.mark.parametrize(
    "text",
    [
        "2026-03-05T14:50:00-0500\n",
        "2026-03-05T14:50:00-05:00",
        "2026-03-05T19:50:00Z\nslot: synthetic\n",
    ],
)
def test_the_accepted_forms_of_a_marker_time(world, text):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 15:00", text)
    world.wake("2026-03-05 15:10")
    row = world.landings()[0]
    assert row["landed_estimated"] == 0
    assert datetime.fromisoformat(row["landed_at"]) == at("2026-03-05 14:50")


@pytest.mark.parametrize(
    ("source", "name"),
    [
        (MV, "mv0903"),
        (MV, "MV903"),
        (MV, "mv903.tmp"),
        (MV, "2026-03-02"),
        (WA, "2026-3-02"),
        (WA, "2026-02-30"),
        (WA, "mv903"),
        (WA, "2026-03-02~"),
    ],
)
def test_a_name_that_does_not_fit_is_ignored(world, source, name):
    world.begin()
    world.mark(source, name, "2026-03-05 10:00")
    assert world.wake("2026-03-05 11:00").lines == ["nothing to do"]
    assert world.landings() == []


# --- one sweep, several records -----------------------------------------------------------------


def test_three_landings_and_a_daily_run_take_one_sweep_and_four_records(world):
    world.wake("2026-03-05 08:00")
    world.mark(MV, "mv904", "2026-03-05 08:20")
    world.mark(MV, "mv903", "2026-03-05 08:10")
    world.mark(WA, "2026-03-02", "2026-03-05 08:15")
    world.wake("2026-03-05 09:30")
    assert world.sweeps == ["2026-03-05"]
    done = sorted(world.landings(), key=lambda r: datetime.fromisoformat(r["done_at"]))
    assert [r["item"] for r in done] == ["mv903", "2026-03-02", "mv904"], "oldest first"
    assert len({r["done_at"] for r in done}) == 3, "each with its own time"
    assert world.daily("2026-03-05")["status"] == "done"


def test_one_source_read_and_the_other_not(world):
    world.wake("2026-03-05 08:00")
    world.mark(WA, "2026-03-02", "2026-03-05 08:15")
    world.mark(MV, "mv903", "2026-03-05 08:20")
    world.path(MV, "index/themes.md").unlink()
    outcome = world.wake("2026-03-05 09:30")
    assert outcome.exit_code == 1
    assert world.statuses() == [("2026-03-02", "done"), ("mv903", "failed")]
    daily = world.daily("2026-03-05")
    assert daily["status"] == "failed"
    assert daily["reason"] == "mv-analyst: missing: index/themes.md"


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("scripts/read_beats.py", "the sweep reports the source as degraded"),
        ("beats.md", "missing: beats.md"),
        ("ledger/calls.md", "missing: ledger/calls.md"),
    ],
)
def test_a_degraded_source_or_a_missing_file_fails_the_landing(world, damage, reason):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.path(WA, damage).unlink()
    assert world.wake("2026-03-05 10:30").exit_code == 1
    assert world.landings()[0]["reason"] == reason
    assert reason in world.shown("2026-03-05 10:35")[0]


def test_every_analysis_missing_fails_a_macrovoices_landing(world):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 10:00")
    for path in world.path(MV, "analysis").glob("*-analysis.md"):
        path.unlink()
    world.wake("2026-03-05 10:30")
    assert world.landings()[0]["reason"] == "missing: analysis/*-analysis.md"


def test_a_source_the_sweep_could_not_read_fails_though_the_sweep_is_recorded(world, monkeypatch):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")

    def broken(_root=None):
        raise ValueError("synthetic source text")

    monkeypatch.setattr(producers, "read_week_ahead", broken)
    assert world.wake("2026-03-05 10:30").exit_code == 1
    assert len(world.rows("SELECT * FROM sweep_runs")) == 1
    row = world.landings()[0]
    assert row["reason"] == "the sweep reports the source as not read"


def test_a_ledger_with_only_settled_calls_is_done(world):
    world.begin()
    ledger = world.path(WA, "ledger/calls.md")
    ledger.write_text(ledger.read_text(encoding="utf-8").replace("| open |", "| hit |"), "utf-8")
    world.touch(ledger, "2026-03-05 10:00")
    world.mark(WA, "2026-03-02", "2026-03-05 10:01")
    world.wake("2026-03-05 10:30")
    assert world.statuses() == [("2026-03-02", "done")]


def test_refused_records_do_not_fail_the_landing_and_are_noted(world, monkeypatch):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    real = producers.read_week_ahead

    def with_a_refused_one(root=None):
        report, beats = real(root)
        refused = producers.Candidate(
            producer=WA,
            kind="open_call",
            summary="Synthetic refused record",
            source_path="synthetic",
            as_of="2026-03-05T00:00:00Z",
            source_id="",
        )
        report.candidates.append(refused)
        return report, beats

    monkeypatch.setattr(producers, "read_week_ahead", with_a_refused_one)
    assert world.wake("2026-03-05 10:30").exit_code == 0
    row = world.landings()[0]
    assert (row["status"], row["note"]) == ("done", "1 record(s) refused by the sweep")
    assert world.shown("2026-03-05 10:35")[0].endswith("; 1 record(s) refused by the sweep")


# --- failures and alerts ------------------------------------------------------------------------


def test_a_failing_landing_exits_1_once_on_each_date_and_then_works(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 21:00")

    def fail():
        raise RuntimeError("synthetic source text")

    codes = [
        world.wake(when, before_sweep=fail).exit_code
        for when in ("2026-03-05 21:30", "2026-03-05 22:00", "2026-03-06 07:00", "2026-03-06 07:30")
    ]
    assert codes == [1, 0, 1, 0]
    assert world.landings()[0]["reason"] == "the sweep failed (RuntimeError)"
    world.mark(MV, "mv903", "2026-03-06 07:35")
    assert world.wake("2026-03-06 08:00", before_sweep=fail).exit_code == 1, "its own exit 1"
    assert world.wake("2026-03-06 08:30").exit_code == 0
    assert world.statuses() == [("2026-03-02", "done"), ("mv903", "done")]
    assert world.words()["2026-03-02"] == "late"


def test_a_wake_that_fails_after_midnight_alerts_for_the_new_date_and_only_once(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 23:20")

    def fail():
        raise RuntimeError("synthetic")

    def fail_after_midnight():
        world.clock.set("2026-03-06 00:05")
        fail()

    assert world.wake("2026-03-05 23:55", before_sweep=fail_after_midnight).exit_code == 1
    assert world.landings()[0]["alerted_on"] == "2026-03-06"
    assert world.wake("2026-03-06 00:30", before_sweep=fail).exit_code == 0
    assert world.landings()[0]["attempts"] == 2
    assert world.wake("2026-03-07 00:30", before_sweep=fail).exit_code == 1


def test_a_daily_run_that_fails_after_midnight_keeps_its_date_and_alerts_for_the_new_one(world):
    world.wake("2026-03-05 08:00")

    def fail_after_midnight():
        world.clock.set("2026-03-06 00:05")
        raise RuntimeError("synthetic")

    assert world.wake("2026-03-05 23:55", before_sweep=fail_after_midnight).exit_code == 1
    daily = world.daily("2026-03-05")
    assert (daily["status"], daily["alerted_on"]) == ("failed", "2026-03-06")
    assert world.daily("2026-03-06") is None


def test_a_folder_found_missing_after_midnight_alerts_once_on_the_new_date(world):
    world.begin()
    world.folder(MV).rmdir()
    # The wake starts in the last second of the day; the folder is found missing in the next one.
    assert world.wake("2026-03-05 23:59:59").exit_code == 1
    assert world.folders() == [(MV, "2026-03-06", "failed")]
    row = world.rows("SELECT alerted_on FROM wake_steps WHERE kind = 'folder'")[0]
    assert row["alerted_on"] == "2026-03-06"
    assert world.wake("2026-03-06 00:30").exit_code == 0


# --- the daily run ------------------------------------------------------------------------------


def test_the_daily_run_is_due_from_0915_and_once(world):
    world.wake("2026-03-05 08:00")
    assert world.wake("2026-03-05 09:14").lines == ["nothing to do"]
    world.wake("2026-03-05 09:15")
    assert world.sweeps == ["2026-03-05"]
    assert world.wake("2026-03-05 09:45").lines == ["nothing to do"]
    assert world.sweeps == ["2026-03-05"]


def test_a_landing_done_early_does_not_cancel_the_daily_run(world):
    world.wake("2026-03-05 07:00")
    world.mark(WA, "2026-03-02", "2026-03-05 07:25")
    world.wake("2026-03-05 07:50")
    assert world.statuses() == [("2026-03-02", "done")] and len(world.sweeps) == 1
    world.wake("2026-03-05 09:20")
    assert len(world.sweeps) == 2
    assert world.daily("2026-03-05")["status"] == "done"


def test_a_marker_after_the_daily_run_is_stored_and_taken_in(world):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 18:00")
    world.wake("2026-03-05 18:30")
    assert world.sweeps == ["2026-03-05"] and world.statuses() == [("mv903", "done")]


def test_a_failed_daily_run_stays_due(world):
    world.wake("2026-03-05 08:00")
    themes = world.path(MV, "index/themes.md")
    text = themes.read_text(encoding="utf-8")
    themes.unlink()
    assert world.wake("2026-03-05 09:30").exit_code == 1
    assert world.shown("2026-03-05 09:35")[-1] == (
        "WARN wake job: today's daily run failed: mv-analyst: missing: index/themes.md"
    )
    assert world.wake("2026-03-05 10:00").exit_code == 0
    themes.write_text(text, encoding="utf-8")
    world.touch(themes, "2026-03-05 10:05")
    assert world.wake("2026-03-05 10:30").exit_code == 0
    assert world.daily("2026-03-05")["status"] == "done"


@pytest.mark.parametrize("day", ["2026-03-05", "2026-03-08", "2026-11-01"])
def test_a_daily_run_that_never_finds_quiet_runs_at_noon(world, day):
    """Also on the two dates the clocks change."""
    world.wake(f"{day} 08:00")
    assert world.wake(f"{day} 09:10").lines == ["nothing to do"]
    for when in ("09:20", "10:30", "11:50"):
        world.edit(MV, "index/themes.md", f"{day} {when}")
        world.wake(f"{day} {when}")
    assert world.sweeps == [] and world.daily(day)["status"] == "open"
    world.edit(MV, "index/themes.md", f"{day} 11:58")
    world.wake(f"{day} 12:00")
    assert world.sweeps == [day]
    row = world.daily(day)
    assert row["status"] == "done" and row["unquiet_at"] is not None


def test_a_stop_in_the_daily_attempt_without_quiet_uses_it_up(world):
    world.wake("2026-03-05 08:00")
    world.edit(MV, "index/themes.md", "2026-03-05 11:58")

    def stop():
        raise Stop

    with pytest.raises(Stop):
        world.wake("2026-03-05 12:00", before_sweep=stop)
    world.edit(MV, "index/themes.md", "2026-03-05 12:28")
    world.wake("2026-03-05 12:30")
    assert world.sweeps == []


def test_a_daily_run_failed_on_tuesday_is_lapsed_on_thursday_without_a_warning(world):
    world.wake("2026-03-03 08:00")
    themes = world.path(MV, "index/themes.md")
    text = themes.read_text(encoding="utf-8")
    themes.unlink()
    world.wake("2026-03-03 09:30")
    themes.write_text(text, encoding="utf-8")
    world.touch(themes, "2026-03-03 10:00")
    world.wake("2026-03-05 09:30")
    assert world.sweeps == ["2026-03-03", "2026-03-05"], "no missed day is made up"
    assert world.daily("2026-03-03")["status"] == "lapsed"
    assert world.daily("2026-03-04") is None
    assert not any("WARN" in line for line in world.shown("2026-03-05 09:35"))


# --- stops --------------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["before the files", "before done"])
def test_a_stop_after_the_sweep_is_recorded_means_the_next_wake_runs_again(
    world, monkeypatch, where
):
    world.wake("2026-03-05 08:00")
    world.mark(WA, "2026-03-02", "2026-03-05 08:30")

    def stop(*_args, **_kwargs):
        raise Stop

    with monkeypatch.context() as patch:
        if where == "before the files":
            patch.setattr(sweep, "write_outputs", stop)
        with pytest.raises(Stop):
            world.wake("2026-03-05 09:30", after_sweep=stop)
    assert len(world.rows("SELECT * FROM sweep_runs")) == 1
    findings = len(world.rows("SELECT * FROM findings"))
    assert findings > 0
    assert world.statuses() == [("2026-03-02", "open")]
    assert world.daily("2026-03-05")["status"] == "open"
    world.wake("2026-03-05 10:00")
    assert world.statuses() == [("2026-03-02", "done")]
    assert world.daily("2026-03-05")["status"] == "done"
    assert len(world.rows("SELECT * FROM findings")) == findings
    assert (world.root / "out/sweep/2026-03-05.json").is_file()


def test_done_is_not_stored_before_the_files(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    seen = []

    def look():
        seen.append((world.statuses(), (world.root / "out/sweep/2026-03-05.md").is_file()))

    world.wake("2026-03-05 10:30", after_sweep=look)
    assert seen == [([("2026-03-02", "open")], True)]
    assert world.statuses() == [("2026-03-02", "done")]


def test_files_that_cannot_be_written_are_a_failed_attempt(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    out = world.root / "out/sweep"
    shutil.rmtree(out)
    out.write_text("a file where the folder should be\n", encoding="utf-8")
    assert world.wake("2026-03-05 10:30").exit_code == 1
    assert world.landings()[0]["reason"] == "the sweep failed (SweepFilesError)"


def test_a_stop_between_two_results_leaves_the_later_one_due(world, monkeypatch):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.mark(MV, "mv903", "2026-03-05 10:05")
    real, calls = wake._set_done, []

    def stop_at_the_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise Stop
        real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(wake, "_set_done", stop_at_the_second)
        with pytest.raises(Stop):
            world.wake("2026-03-05 10:30")
    assert world.statuses() == [("2026-03-02", "done"), ("mv903", "open")]
    world.wake("2026-03-05 11:00")
    assert world.statuses() == [("2026-03-02", "done"), ("mv903", "done")]


def test_a_landing_still_waiting_survives_a_restart(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 16:20")
    world.wake("2026-03-05 16:30")
    # Every wake is a new process on a new connection: only the store carries the landing over.
    world.wake("2026-03-05 17:00")
    row = world.landings()[0]
    assert row["first_seen_at"].startswith("2026-03-05T16:30:")
    assert row["status"] == "done"


# --- same day, next day, late -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("landed", "waiting", "done", "word"),
    [
        ("2026-03-05 23:05", "2026-03-05 23:20", "2026-03-05 23:30", "same day"),
        ("2026-03-05 23:15", "2026-03-05 23:30", "2026-03-06 00:00", "next day"),
        ("2026-03-05 23:50", "2026-03-06 00:00", "2026-03-06 00:20", "next day"),
        ("2026-03-05 22:00", "2026-03-05 22:10", "2026-03-06 01:30", "late"),
        ("2026-07-09 23:05", "2026-07-09 23:20", "2026-07-09 23:30", "same day"),
    ],
)
def test_when_a_landing_was_done(world, landed, waiting, done, word):
    world.wake("2026-03-05 08:00")
    world.wake(f"{landed[:10]} 09:30")
    world.sweeps.clear()
    world.mark(MV, "mv903", landed)
    world.wake(waiting)
    assert world.sweeps == []
    outcome = world.wake(done)
    assert f"mv-analyst mv903: done, {word}" in outcome.lines
    assert world.words() == {"mv903": word}
    assert f"done {word}" in world.shown(done)[1]


def test_a_wake_that_crosses_midnight_uses_its_start_for_the_date_and_the_end_for_done(world):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 23:30")
    world.wake("2026-03-05 23:59", after_sweep=lambda: world.clock.set("2026-03-06 00:02"))
    assert world.sweeps == ["2026-03-05"]
    assert world.landings()[0]["done_at"].startswith("2026-03-06T00:02:")
    assert world.words() == {"mv903": "next day"}


def test_three_days_off_give_one_sweep_and_a_late_landing(world):
    world.begin()
    world.mark(WA, "2026-03-09", "2026-03-06 16:20")
    outcome = world.wake("2026-03-08 09:30")
    assert outcome.exit_code == 0
    assert world.sweeps == ["2026-03-08"]
    assert world.words() == {"2026-03-09": "late"}
    assert world.daily("2026-03-06") is None and world.daily("2026-03-07") is None


def test_every_landing_from_an_off_period_is_done_oldest_first(world):
    world.begin()
    world.mark(MV, "mv904", "2026-03-07 22:30")
    world.mark(WA, "2026-03-09", "2026-03-06 16:20")
    world.mark(MV, "mv903", "2026-03-05 15:00")
    world.wake("2026-03-08 00:30")
    assert [status for _, status in world.statuses()] == ["done"] * 3, "none left out"
    done = sorted(world.landings(), key=lambda r: datetime.fromisoformat(r["done_at"]))
    assert [r["item"] for r in done] == ["mv903", "2026-03-09", "mv904"]
    assert world.words() == {"mv903": "late", "2026-03-09": "late", "mv904": "next day"}
    assert world.sweeps == ["2026-03-08"]


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ("2026-03-06T03:30:00+00:00", "2026-03-05"),  # 22:30 in winter
        ("2026-07-10T02:30:00+00:00", "2026-07-09"),  # 22:30 in summer
    ],
)
def test_the_local_date_in_winter_and_in_summer(moment, expected):
    assert wake.local_date(datetime.fromisoformat(moment), NY).isoformat() == expected


# --- the commands: the local date, the lock, the dry run ----------------------------------------


@pytest.mark.parametrize("day", ["2026-03-05", "2026-07-09"])
def test_in_the_evening_both_commands_use_the_local_date(world, new_york, monkeypatch, day):
    world.clock.set(f"{day} 22:30")
    monkeypatch.setattr(wake, "utc_now", world.clock)
    assert main(argv(world, "sweep")) == 0
    assert main(argv(world, "wake")) == 0
    names = [r["name"] for r in world.rows("SELECT name FROM sweep_runs")]
    assert names == [f"sweep-{day}"]
    assert world.daily(day)["status"] == "done"
    assert (world.root / f"out/sweep/{day}.md").is_file()


@pytest.mark.parametrize(
    ("text", "reason"),
    [("note: 2026-13-45\n", " (bad value at note)"), ("note: [\n", "")],
    ids=["bad value", "syntax"],
)
def test_a_config_that_cannot_be_decoded_is_a_warning_and_the_sweep_is_made(
    world, new_york, monkeypatch, capsys, text, reason
):
    warning = (
        f"WARN config: config.yaml cannot be decoded{reason};"
        " ignoring session_open.pack_warn_hours and using 24\n"
    )
    report = world.root / "out/sweep/2026-03-05.md"
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.wake("2026-03-05 08:00")
    Path("config.yaml").write_text(text, encoding="utf-8")
    world.clock.set("2026-03-05 09:30")
    assert main(argv(world, "wake")) == 0
    said = capsys.readouterr()
    assert said.err == f"hub wake: {warning}"
    assert "hub wake: daily run 2026-03-05: done" in said.out and report.is_file()
    report.unlink()
    assert main(argv(world, "sweep")) == 0
    assert capsys.readouterr().err == f"hub sweep: {warning}"
    assert report.is_file()


def test_read_write_keeps_the_utc_date_as_its_default(world, new_york, monkeypatch, capsys):
    monkeypatch.setattr(wake, "utc_now", lambda: at("2026-03-05 22:30"))
    monkeypatch.setattr(cli.pulse, "today_utc", lambda: at("2026-03-05 22:30").date())
    assert main(["read", "write", "--db", str(world.db), "--model", "claude-synthetic"]) == 1
    assert "2026-03-06" in capsys.readouterr().err


def test_the_command_says_nothing_about_the_sweep_report(world, new_york, monkeypatch, capsys):
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.clock.set("2026-03-05 09:30")
    assert main(argv(world, "wake")) == 0
    out = capsys.readouterr().out
    assert "hub wake: ran sweep-2026-03-05 for 1 due item(s)" in out
    assert "## Coverage" not in out


def test_a_store_below_0015_is_refused_by_name_and_other_commands_go_on(
    world, new_york, monkeypatch, capsys
):
    old = world.root / "old" / "hub.db"
    conn = store.connect(old)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 15])
    conn.close()
    world.db = old
    for extra in ([], ["--dry-run"]):
        assert main(argv(world, "wake", *extra)) == 1
        assert "needs 0015; run `hub db migrate`" in capsys.readouterr().err
    assert main(argv(world, "sweep")) == 0
    assert world.shown("2026-03-05 10:00") == []


def test_a_missing_store_is_refused(world, capsys):
    world.db = world.root / "nowhere" / "hub.db"
    assert main(argv(world, "wake")) == 1
    assert "database not found" in capsys.readouterr().err
    assert not (world.root / "nowhere").exists()


def test_a_wake_that_finds_the_lock_held_exits_0_and_a_sweep_gives_up_with_1(
    world, new_york, monkeypatch, capsys
):
    monkeypatch.setattr(wake, "SWEEP_LOCK_WAIT", 0.0)
    path = wake.lock_path()
    with wake.run_lock(path) as lock:
        wake.write_run_time(lock, at("2026-03-05 09:00"), NY)
        # The lock still holds after the time was written into the file.
        assert main(argv(world, "wake")) == 0
        assert "nothing was done" in capsys.readouterr().out
        assert main(argv(world, "sweep")) == 1
        assert "hub sweep: a wake is running" in capsys.readouterr().err
        assert main(argv(world, "sweep", "--dry-run")) == 0, "a dry run takes no lock"
        assert main(argv(world, "wake", "--dry-run")) == 0
    assert world.rows("SELECT * FROM sweep_runs") == []
    assert main(argv(world, "sweep")) == 0


def _other_store(world: World) -> Path:
    """A second database, outside the instance's data folder."""
    path = world.root / "elsewhere" / "hub.db"
    conn = store.connect(path)
    store.migrate(conn)
    conn.close()
    return path


@pytest.mark.parametrize("first", ["wake", "sweep"])
def test_commands_with_different_databases_contend_on_the_lock_of_the_instance(
    world, new_york, monkeypatch, capsys, first
):
    """Both write the instance's output files, so ``--db`` must not choose the lock."""
    monkeypatch.setattr(wake, "SWEEP_LOCK_WAIT", 0.0)
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.clock.set("2026-03-05 09:30")
    own, other = world.db, _other_store(world)
    real, codes = sweep.write_outputs, []

    def run_the_other_command(*args, **kwargs):
        if not codes:
            codes.append(None)
            world.db = other
            codes[0] = main(argv(world, "sweep" if first == "wake" else "wake"))
        return real(*args, **kwargs)

    monkeypatch.setattr(sweep, "write_outputs", run_the_other_command)
    assert main(argv(world, first)) == 0
    said = capsys.readouterr()
    if first == "wake":
        assert codes == [1] and "hub sweep: a wake is running" in said.err
    else:
        assert codes == [0] and "nothing was done" in said.out
    conn = store.connect(other)
    try:
        assert conn.execute("SELECT count(*) FROM sweep_runs").fetchone()[0] == 0
    finally:
        conn.close()
    assert (world.root / "data" / "wake.lock").is_file()
    assert not (other.parent / "wake.lock").exists()
    world.db = own


def test_session_open_reads_the_time_from_the_lock_of_the_instance(world, capsys):
    other = _other_store(world)
    old = datetime.now(UTC) - timedelta(hours=30)
    with wake.run_lock(world.root / "data" / "wake.lock") as lock:
        wake.write_run_time(lock, old)
    assert main(["session-open", "--db", str(other)]) == 0
    assert "WARN wake job: last ran 1d 6h ago" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("command", ["sweep", "wake"])
def test_an_instance_without_a_data_folder_still_runs(world, new_york, monkeypatch, command):
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.clock.set("2026-03-05 09:30")
    world.db = _other_store(world)
    instance = world.root / "instance"
    instance.mkdir()
    monkeypatch.chdir(instance)
    assert main(argv(world, command, "--dry-run")) == 0
    assert list(instance.iterdir()) == [], "a dry run makes nothing"
    assert main(argv(world, command)) == 0
    assert (instance / "data" / "wake.lock").is_file()
    assert (instance / "out/sweep/2026-03-05.md").is_file()


def test_a_typed_sweep_waits_60_seconds_for_the_lock(tmp_path):
    path = tmp_path / "wake.lock"
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    with wake.run_lock(path), pytest.raises(wake.LockHeld):
        with wake.run_lock(path, wait=wake.SWEEP_LOCK_WAIT, sleep=sleep, monotonic=lambda: now[0]):
            pass
    assert now[0] == 60.0


def test_a_waiting_sweep_goes_on_when_the_lock_is_freed(tmp_path):
    path = tmp_path / "wake.lock"
    held = wake.run_lock(path)
    held.__enter__()
    taken = []
    with wake.run_lock(path, wait=60, sleep=lambda _s: held.__exit__(None, None, None)):
        taken.append(True)
    assert taken == [True]


def test_a_killed_run_frees_the_lock(tmp_path):
    path = tmp_path / "wake.lock"
    script = (
        "import sys, time\nfrom pathlib import Path\nfrom hub import wake\n"
        "with wake.run_lock(Path(sys.argv[1])):\n"
        "    print('held', flush=True)\n    time.sleep(120)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(path)], stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        assert holder.stdout.readline() == "held\n"
        with pytest.raises(wake.LockHeld), wake.run_lock(path):
            pass
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
        with wake.run_lock(path):
            pass
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()


def test_the_time_is_written_in_place(tmp_path):
    path = tmp_path / "wake.lock"
    path.write_text("x" * 50, encoding="utf-8")
    inode = path.stat().st_ino
    with wake.run_lock(path) as lock:
        wake.write_run_time(lock, at("2026-03-05 09:00"), NY)
    assert path.read_text(encoding="utf-8") == "2026-03-05T09:00:00-05:00\n"
    assert path.stat().st_ino == inode
    assert wake.last_run(path) == at("2026-03-05 09:00")


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_dry_run_says_what_it_would_do_and_changes_nothing(world, new_york, monkeypatch, capsys):
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.mark(WA, "2026-02-23", "2026-02-22 16:20")
    before = _tree(world.root)
    world.clock.set("2026-03-05 08:00")
    assert main(argv(world, "wake", "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "would store the starting point of week-ahead: 1 earlier landing(s)" in out
    assert "would run no sweep" in out
    assert _tree(world.root) == before

    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.mark(MV, "mv903", "2026-03-05 13:55")
    before = _tree(world.root)
    world.clock.set("2026-03-05 14:00")
    assert main(argv(world, "wake", "--dry-run")) == 0
    assert capsys.readouterr().out.splitlines() == [
        "dry run: nothing was written",
        "would run sweep-2026-03-05, without waiting for quiet, for:",
        "  week-ahead 2026-03-02",
        "waits: mv-analyst mv903: waiting until both sources are quiet",
    ]
    assert _tree(world.root) == before


def test_a_full_run_opens_no_connection_and_starts_only_the_week_ahead_reader(
    world, new_york, monkeypatch
):
    started = []
    real = subprocess.Popen

    class Spy(real):
        def __init__(self, args, *rest, **options):
            started.append(list(args))
            super().__init__(args, *rest, **options)

    def refuse(*_args, **_kwargs):
        raise AssertionError("no connection and no write to the app")

    monkeypatch.setattr(subprocess, "Popen", Spy)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(ic, "_request", refuse)
    monkeypatch.setattr(ic.IcClient, "call", refuse)
    monkeypatch.setattr(wake, "utc_now", world.clock)
    world.clock.set("2026-03-05 09:30")
    assert main(argv(world, "wake")) == 0
    assert world.daily("2026-03-05")["status"] == "done"
    assert [Path(args[1]).name for args in started] == ["read_beats.py"]


# --- session-open and the store -----------------------------------------------------------------


def test_the_job_line_warns_after_24_hours_and_never_where_no_wake_ran(world):
    path = wake.lock_path()
    assert world.shown("2026-03-05 10:00") == []
    with wake.run_lock(path):
        pass  # a typed sweep makes the file and writes no time
    assert world.shown("2026-03-05 10:00") == []
    with wake.run_lock(path) as lock:
        wake.write_run_time(lock, at("2026-03-05 10:00"), NY)
    assert world.shown("2026-03-06 10:00") == []
    assert world.shown("2026-03-06 11:00") == ["WARN wake job: last ran 1d 1h ago"]
    path.write_text("not a time\n", encoding="utf-8")
    assert world.shown("2026-03-05 10:00") == [
        "WARN wake job: the time of the last wake cannot be read"
    ]


def test_session_open_shows_failed_and_open_landings_with_how_long(world):
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 16:00")
    world.path(WA, "beats.md").unlink()
    world.wake("2026-03-05 16:30")
    world.mark(MV, "mv903", "2026-03-05 16:45")
    world.wake("2026-03-05 17:00")
    assert world.shown("2026-03-05 17:00") == [
        "WARN wake week-ahead: 2026-03-02 failed, landed 1h 0m ago: missing: beats.md",
        "wake mv-analyst: mv903 waiting, landed 0h 15m ago: waiting until both sources are quiet",
    ]


def test_the_store_refuses_a_change_of_status_outside_the_grammar(world):
    world.mark(WA, "2026-02-23", "2026-02-22 16:20")
    world.begin()
    world.mark(WA, "2026-03-02", "2026-03-05 10:00")
    world.wake("2026-03-05 10:30")
    conn = store.connect(world.db)
    try:
        for item, status in (("2026-02-23", "open"), ("2026-03-02", "failed")):
            with pytest.raises(sqlite3.IntegrityError, match="not allowed"):
                conn.execute(
                    "UPDATE wake_steps SET status = ? WHERE landing_id ="
                    " (SELECT id FROM source_landings WHERE item = ?)",
                    (status, item),
                )
    finally:
        conn.close()


def test_the_store_lets_a_superseded_landing_open_again_and_nothing_else_new(world):
    world.begin()
    world.mark(MV, "mv903", "2026-03-05 15:00")
    world.wake("2026-03-05 15:10")
    world.mark(MV, "mv903", "2026-03-05 15:20")
    world.wake("2026-03-05 15:50")
    assert world.statuses() == [("mv903", "superseded"), ("mv903", "done")]
    first, second = (row["id"] for row in world.landings())
    change = "UPDATE wake_steps SET status = ?, reason = 'synthetic', done_at = ? WHERE"
    conn = store.connect(world.db)
    try:
        for landing, status in (
            (first, "failed"),
            (first, "done"),
            (first, "baseline"),
            (second, "open"),
            (second, "superseded"),
        ):
            done_at = "2026-03-05T16:00:00-05:00" if status == "done" else None
            with pytest.raises(sqlite3.IntegrityError, match="not allowed"):
                conn.execute(f"{change} landing_id = ?", (status, done_at, landing))
        with pytest.raises(sqlite3.IntegrityError, match="not allowed"):
            conn.execute(f"{change} kind = 'daily'", ("open", None))
        conn.execute(f"{change} landing_id = ?", ("open", None, first))
    finally:
        conn.close()
    assert world.statuses() == [("mv903", "open"), ("mv903", "done")]
