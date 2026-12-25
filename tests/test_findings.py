"""Findings identity, evidence and lifecycle; the stateful producer read; the beat baseline.

Every row, file and record here is synthetic.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from hub import producers, pulse, store
from hub.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "producers"
T0 = datetime(2026, 3, 2, 7, 0, 0, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "data" / "hub.db"
    conn = store.connect(path)
    store.migrate(conn)
    yield conn, path
    conn.close()


@pytest.fixture
def roots(tmp_path):
    out = {
        "mv_analyst_root": tmp_path / "mv-analyst",
        "week_ahead_root": tmp_path / "week-ahead",
        "triage_queue_dir": tmp_path / "triage-queue",
    }
    shutil.copytree(FIXTURES / "mv-analyst", out["mv_analyst_root"])
    shutil.copytree(FIXTURES / "week-ahead", out["week_ahead_root"])
    shutil.copytree(FIXTURES / "triage-queue", out["triage_queue_dir"])
    return out


def _flat(_candidate) -> float:
    return 0.5


def _write(conn, *, subject_key="item-1", evidence_identity="ev-1", now=T0, **extra):
    kwargs = {
        "kind": "synthetic_kind",
        "subject_key": subject_key,
        "source_identity": "synthetic-source",
        "subject": f"Synthetic subject {subject_key}",
        "score": 0.5,
        "evidence": {"note": f"synthetic evidence {evidence_identity}"},
        "evidence_identity": evidence_identity,
        "now": now,
    }
    kwargs.update(extra)
    return store.record_finding(conn, **kwargs)


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _cursors(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT * FROM producer_cursors ORDER BY source_path")]


# --- one row per key ---------------------------------------------------------------------------


def test_same_finding_written_twice_is_one_row_with_a_later_last_seen(db):
    conn, _ = db
    first = _write(conn, now=T0)
    second = _write(conn, now=T0 + timedelta(hours=1))
    assert first.created is True
    assert second.created is False
    assert second.id == first.id
    rows = conn.execute("SELECT first_seen_at, last_seen_at, status FROM findings").fetchall()
    assert len(rows) == 1
    assert rows[0]["first_seen_at"] < rows[0]["last_seen_at"]
    assert rows[0]["status"] == "new"


def test_a_different_source_id_is_a_different_finding(db):
    conn, _ = db
    _write(conn, subject_key="item-1")
    _write(conn, subject_key="item-2")
    assert _count(conn, "findings") == 2


@pytest.mark.parametrize("closed", ["settled", "dismissed"])
def test_closed_finding_reopens_only_when_its_evidence_identity_changes(db, closed):
    conn, _ = db
    write = _write(conn, evidence_identity="ev-1")
    store.set_finding_status(conn, write.id, closed)
    same = _write(conn, evidence_identity="ev-1", now=T0 + timedelta(hours=1))
    assert (same.reopened, same.status) == (False, closed)
    moved = _write(conn, evidence_identity="ev-2", now=T0 + timedelta(hours=2))
    assert (moved.reopened, moved.status) == (True, "new")
    assert _count(conn, "findings") == 1


@pytest.mark.parametrize("surfaced", ["read", "raised"])
def test_surfaced_finding_keeps_its_status_when_evidence_changes(db, surfaced):
    conn, _ = db
    write = _write(conn, evidence_identity="ev-1")
    store.queue_finding(conn, write.id, evidence_identity="ev-1")
    store.set_finding_status(conn, write.id, surfaced, delivered_evidence_identity="ev-1")
    again = _write(conn, evidence_identity="ev-2", now=T0 + timedelta(hours=1))
    assert (again.reopened, again.status) == (False, surfaced)


# --- the write grammar: refused writes leave no row -----------------------------------------


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"kind": ""}, "incomplete key"),
        ({"subject_key": " "}, "incomplete key"),
        ({"source_identity": ""}, "incomplete key"),
        ({"evidence": {}}, "empty evidence"),
        ({"evidence": "synthetic"}, "evidence not a JSON object"),
        ({"evidence": ["synthetic"]}, "evidence not a JSON object"),
        ({"evidence_identity": ""}, "empty evidence identity"),
        ({"deadline": "2026-1-20"}, "deadline not an ISO date"),
        ({"deadline": "2026-01-20T00:00:00Z"}, "deadline not an ISO date"),
        ({"deadline": "2026-02-30"}, "deadline not an ISO date"),
        ({"deadline": " 2026-01-20"}, "deadline not an ISO date"),
        ({"deadline": "20260120"}, "deadline not an ISO date"),
        ({"theme": "Inflation-Path"}, "theme not a slug"),
        ({"theme": "inflation path"}, "theme not a slug"),
        ({"theme": "-inflation"}, "theme not a slug"),
        ({"score": "high"}, "score not a number"),
        ({"score": float("nan")}, "score not a number"),
        ({"score": True}, "score not a number"),
    ],
)
def test_record_finding_refuses_outside_the_grammar(db, override, reason):
    conn, _ = db
    with pytest.raises(store.StoreError, match=f"^finding refused: {reason}$"):
        _write(conn, **override)
    assert _count(conn, "findings") == 0
    assert not conn.in_transaction


def test_record_finding_accepts_a_deadline_and_a_theme(db):
    conn, _ = db
    _write(conn, deadline="2026-01-20", theme="long-end-yields")
    row = conn.execute("SELECT deadline, theme, evidence FROM findings").fetchone()
    assert (row["deadline"], row["theme"]) == ("2026-01-20", "long-end-yields")
    assert json.loads(row["evidence"]) == {"note": "synthetic evidence ev-1"}


@pytest.mark.parametrize("status", ["New", " new", "pending", "seen", ""])
def test_the_schema_refuses_a_status_outside_the_lifecycle(db, status):
    conn, _ = db
    with pytest.raises(sqlite3.IntegrityError, match="finding refused: unknown status"):
        conn.execute(
            "INSERT INTO findings (kind, subject, subject_key, source_identity, score,"
            " evidence, evidence_identity, status) VALUES ('k', 's', 'sk', 'si', 0.1,"
            " '{\"a\": 1}', 'ev', ?)",
            (status,),
        )
    write = _write(conn)
    with pytest.raises(sqlite3.IntegrityError, match="finding refused: unknown status"):
        conn.execute("UPDATE findings SET status = ? WHERE id = ?", (status, write.id))


@pytest.mark.parametrize(
    ("column", "value", "reason"),
    [
        ("evidence", "{}", "empty evidence"),
        ("evidence", "not json", "empty evidence"),
        ("subject_key", "", "incomplete key"),
        ("evidence_identity", "", "empty evidence identity"),
        ("deadline", "2026-02-30", "deadline not an ISO date"),
    ],
)
def test_the_schema_refuses_a_raw_write_outside_the_grammar(db, column, value, reason):
    conn, _ = db
    write = _write(conn)
    with pytest.raises(sqlite3.IntegrityError, match=f"finding refused: {reason}"):
        conn.execute(f"UPDATE findings SET {column} = ? WHERE id = ?", (value, write.id))


def test_set_finding_status_refuses_unknown_and_store_owned_statuses(db):
    conn, _ = db
    write = _write(conn)
    with pytest.raises(store.StoreError, match="^finding refused: unknown status$"):
        store.set_finding_status(conn, write.id, "Settled")
    with pytest.raises(store.StoreError, match="is set by the store"):
        store.set_finding_status(conn, write.id, "queued")
    with pytest.raises(store.StoreError, match="^finding refused: read needs status queued$"):
        store.set_finding_status(conn, write.id, "read")
    with pytest.raises(store.StoreError, match="^finding refused: no such finding$"):
        store.set_finding_status(conn, write.id + 99, "settled")


def test_queue_records_the_evidence_it_was_composed_with(db):
    conn, _ = db
    write = _write(conn, evidence_identity="ev-1")
    with pytest.raises(store.StoreError, match="^finding refused: stale evidence$"):
        store.queue_finding(conn, write.id, evidence_identity="ev-0")
    store.queue_finding(conn, write.id, evidence_identity="ev-1")
    row = conn.execute("SELECT status, queued_evidence_identity FROM findings").fetchone()
    assert tuple(row) == ("queued", "ev-1")
    # The evidence moves while queued: the row says which revision was composed.
    _write(conn, evidence_identity="ev-2", now=T0 + timedelta(hours=1))
    row = conn.execute("SELECT status, evidence_identity, queued_evidence_identity FROM findings")
    assert tuple(row.fetchone()) == ("queued", "ev-2", "ev-1")


def test_a_queued_finding_stays_eligible_and_can_be_queued_again(db):
    """A failed delivery leaves a finding queued; the next read composes it again."""
    conn, _ = db
    write = _write(conn, evidence_identity="ev-1")
    store.queue_finding(conn, write.id, evidence_identity="ev-1")
    _write(conn, evidence_identity="ev-2", now=T0 + timedelta(hours=1))
    items = pulse.collect_pulse(conn, on=T0.date()).worth_discussing
    assert [item.subject for item in items] == ["Synthetic subject item-1"]
    assert "ev-2" in items[0].evidence
    store.queue_finding(conn, write.id, evidence_identity="ev-2")
    row = conn.execute("SELECT status, queued_evidence_identity FROM findings").fetchone()
    assert tuple(row) == ("queued", "ev-2")
    store.set_finding_status(conn, write.id, "read", delivered_evidence_identity="ev-2")
    with pytest.raises(
        store.StoreError, match="^finding refused: queue needs status new or queued$"
    ):
        store.queue_finding(conn, write.id, evidence_identity="ev-2")
    assert pulse.collect_pulse(conn, on=T0.date()).quiet is True


@pytest.mark.parametrize("requeue", [False, True])
def test_delivering_old_evidence_keeps_new_evidence_in_the_next_read(db, requeue):
    conn, _ = db
    write = _write(conn, evidence_identity="ev-1")
    store.queue_finding(conn, write.id, evidence_identity="ev-1", now=T0)
    _write(conn, evidence_identity="ev-2", now=T0 + timedelta(hours=1))
    if requeue:
        store.queue_finding(conn, write.id, evidence_identity="ev-2", now=T0 + timedelta(hours=1))
    before = tuple(
        conn.execute(
            "SELECT status, queued_evidence_identity, status_changed_at FROM findings"
        ).fetchone()
    )

    store.set_finding_status(
        conn,
        write.id,
        "read",
        delivered_evidence_identity="ev-1",
        now=T0 + timedelta(hours=2),
    )

    items = pulse.collect_pulse(conn, on=T0.date()).worth_discussing
    assert [json.loads(item.evidence) for item in items] == [{"note": "synthetic evidence ev-2"}]
    after = tuple(
        conn.execute(
            "SELECT status, queued_evidence_identity, status_changed_at FROM findings"
        ).fetchone()
    )
    assert after == before


@pytest.mark.parametrize("revision", [None, "", " "])
def test_read_refuses_a_missing_delivered_evidence_identity(db, revision):
    conn, _ = db
    write = _write(conn)
    store.queue_finding(conn, write.id, evidence_identity="ev-1")
    with pytest.raises(
        store.StoreError, match="^finding refused: read needs a delivered evidence identity$"
    ):
        store.set_finding_status(conn, write.id, "read", delivered_evidence_identity=revision)
    assert conn.execute("SELECT status FROM findings").fetchone()[0] == "queued"


def test_delivery_cannot_read_evidence_that_was_not_queued(db):
    conn, _ = db
    write = _write(conn, evidence_identity="ev-1")
    store.queue_finding(conn, write.id, evidence_identity="ev-1")
    _write(conn, evidence_identity="ev-2", now=T0 + timedelta(hours=1))
    store.set_finding_status(conn, write.id, "read", delivered_evidence_identity="ev-2")
    items = pulse.collect_pulse(conn, on=T0.date()).worth_discussing
    assert [json.loads(item.evidence) for item in items] == [{"note": "synthetic evidence ev-2"}]
    store.queue_finding(conn, write.id, evidence_identity="ev-2")
    store.set_finding_status(conn, write.id, "read", delivered_evidence_identity="ev-2")
    assert conn.execute("SELECT status FROM findings").fetchone()[0] == "read"
    assert pulse.collect_pulse(conn, on=T0.date()).quiet is True


# --- the composer ------------------------------------------------------------------------------


def test_composer_selects_only_eligible_findings_and_carries_their_evidence(db):
    conn, _ = db
    for status in ["new", "queued", "read", "raised", "settled", "dismissed", "expired"]:
        write = _write(conn, subject_key=f"item-{status}", evidence_identity=f"ev-{status}")
        if status == "new":
            continue
        store.queue_finding(conn, write.id, evidence_identity=f"ev-{status}")
        if status != "queued":
            store.set_finding_status(
                conn, write.id, status, delivered_evidence_identity=f"ev-{status}"
            )
    result = pulse.collect_pulse(conn, on=T0.date())
    items = result.high_bar + result.worth_discussing
    assert sorted(item.subject for item in items) == [
        "Synthetic subject item-new",
        "Synthetic subject item-queued",
    ]
    by_subject = {item.subject: json.loads(item.evidence) for item in items}
    assert by_subject["Synthetic subject item-new"] == {"note": "synthetic evidence ev-new"}
    assert "evidence: " in pulse.compose_deterministic(result)


def test_composer_skips_a_finding_first_seen_after_the_date(db):
    conn, _ = db
    _write(conn, now=T0)
    assert pulse.collect_pulse(conn, on=T0.date() - timedelta(days=1)).quiet is True
    assert pulse.collect_pulse(conn, on=T0.date() + timedelta(days=5)).quiet is False


def test_empty_composer_result_says_no_findings_are_recorded_not_all_clear(db):
    conn, _ = db
    result = pulse.collect_pulse(conn, on=T0.date())
    text = pulse.compose_deterministic(result)
    assert text.startswith("2026-03-02: No findings recorded.")
    assert "Not an all-clear" in text
    assert "Steady day" not in text


# --- the stateful read -------------------------------------------------------------------------


def test_consume_stores_candidates_and_the_cursor_once(db, roots):
    conn, _ = db
    first = producers.consume(conn, scorer=_flat, now=T0, **roots)
    assert first.findings_created > 0
    assert first.refused == ()
    rows = _count(conn, "findings")
    cursors = _cursors(conn)
    assert len(cursors) == 1
    second = producers.consume(conn, scorer=_flat, now=T0 + timedelta(hours=1), **roots)
    assert second.findings_created == 0
    assert second.reports[2].candidates == []  # the queue was consumed
    assert _count(conn, "findings") == rows
    assert _cursors(conn)[0][1] == cursors[0][1]


def test_consume_keeps_deadline_and_theme_on_the_findings(db, roots):
    conn, _ = db
    producers.consume(conn, scorer=_flat, now=T0, **roots)
    deadlines = {
        r["subject_key"]: r["deadline"]
        for r in conn.execute("SELECT subject_key, deadline FROM findings WHERE kind = 'open_call'")
    }
    assert deadlines["2026-01-12 Synthetic call A — threshold for fixture"] == "2026-01-20"
    themes = {r[0] for r in conn.execute("SELECT theme FROM findings WHERE kind = 'theme_axis'")}
    assert themes == {"gold-reserve-asset", "inflation-path", "long-end-yields"}


@pytest.mark.parametrize(
    ("root_key", "relative_path", "original_deadline", "source_id"),
    [
        (
            "mv_analyst_root",
            "index/calls.md",
            "2026-11-15",
            "Fixture Guest B — Synthetic upcoming call — threshold for fixture",
        ),
        (
            "week_ahead_root",
            "ledger/calls.md",
            "2026-01-20",
            "2026-01-12 Synthetic call A — threshold for fixture",
        ),
    ],
)
@pytest.mark.parametrize(
    ("deadline", "expected"),
    [
        ("2027-02-30", None),
        ("2027-13-01", None),
        ("0000-01-01", None),
        ("2028-02-29", "2028-02-29"),
    ],
)
def test_call_deadlines_are_calendar_dates_without_losing_candidates(
    db, roots, root_key, relative_path, original_deadline, source_id, deadline, expected
):
    conn, _ = db
    calls = roots[root_key] / relative_path
    calls.write_text(
        calls.read_text(encoding="utf-8").replace(original_deadline, deadline),
        encoding="utf-8",
    )
    result = producers.consume(conn, scorer=_flat, now=T0, **roots)
    assert result.refused == ()
    candidate = next(
        candidate
        for report in result.reports
        for candidate in report.candidates
        if candidate.source_id == source_id
    )
    assert candidate.deadline == expected
    row = conn.execute(
        "SELECT deadline FROM findings WHERE subject_key = ?", (source_id,)
    ).fetchone()
    assert row is not None
    assert row["deadline"] == expected


def test_a_call_going_overdue_updates_one_finding_and_its_evidence(db, roots):
    conn, _ = db
    calls = roots["mv_analyst_root"] / "index" / "calls.md"
    row = "| 2026-02-10 | Fixture Guest | Synthetic call | 2026-01-02 | unresolved |\n"

    def index(overdue: str, dated: str) -> str:
        columns = "Guest | Call | Made | Where it stands |\n"
        return (
            f"## Overdue\n\n| Was due | {columns}|---|---|---|---|---|\n{overdue}\n"
            f"## Open, with a resolution date\n\n| Resolves by | {columns}"
            f"|---|---|---|---|---|\n{dated}\n"
            f"## Open, with no resolution date\n\n| {columns}|---|---|---|---|\n"
        )

    calls.write_text(index(overdue="", dated=row), encoding="utf-8")
    producers.consume(conn, scorer=_flat, now=T0, **roots)
    query = "SELECT id, kind, evidence_identity, evidence FROM findings WHERE subject_key = ?"
    key = ("Fixture Guest — Synthetic call",)
    before = conn.execute(query, key).fetchone()

    calls.write_text(index(overdue=row, dated=""), encoding="utf-8")
    result = producers.consume(conn, scorer=_flat, now=T0 + timedelta(hours=1), **roots)
    after = conn.execute(query, key).fetchall()

    assert result.findings_created == 0
    assert len(after) == 1
    assert (after[0]["id"], after[0]["kind"]) == (before["id"], "open_call")
    assert after[0]["evidence_identity"] != before["evidence_identity"]
    assert "was due 2026-02-10" in json.loads(after[0]["evidence"])["summary"]
    items = pulse.collect_pulse(conn, on=T0.date()).worth_discussing
    assert [item.subject for item in items if "Fixture Guest — Synthetic call" in item.subject] == [
        "Fixture Guest — Synthetic call (was due 2026-02-10)"
    ]


def test_a_scorer_failure_rolls_back_everything_and_a_rerun_reads_it_all(db, roots):
    conn, _ = db

    def boom(candidate):
        # Fail on the last triage record: every mv-analyst and week-ahead finding has
        # already been written inside the transaction by then.
        if candidate.producer == producers.TRIAGE_QUEUE and candidate.source_id == "msg-003":
            raise RuntimeError("synthetic scorer failure")
        return 0.5

    with pytest.raises(RuntimeError, match="synthetic scorer failure"):
        producers.consume(conn, scorer=boom, now=T0, **roots)
    assert _count(conn, "findings") == 0
    assert _count(conn, "beat_baseline") == 0
    assert _cursors(conn) == []
    assert not conn.in_transaction
    rerun = producers.consume(conn, scorer=_flat, now=T0, **roots)
    assert len(rerun.reports[2].candidates) == 3
    assert rerun.findings_created == _count(conn, "findings") > 0


def test_a_second_writer_holding_the_store_blocks_consume_without_partial_writes(db, roots):
    conn, path = db
    holder = sqlite3.connect(path, isolation_level=None)
    other = sqlite3.connect(path, isolation_level=None, timeout=0.05)
    other.row_factory = sqlite3.Row
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            producers.consume(other, scorer=_flat, now=T0, **roots)
        holder.execute("ROLLBACK")
        assert _count(conn, "findings") == 0
        assert _cursors(conn) == []
        done = producers.consume(other, scorer=_flat, now=T0, **roots)
        assert len(done.reports[2].candidates) == 3
    finally:
        holder.close()
        other.close()


def test_consume_refuses_to_join_a_callers_transaction(db, roots):
    conn, _ = db
    conn.execute("BEGIN")
    try:
        with pytest.raises(store.StoreError, match="owns its transaction"):
            producers.consume(conn, scorer=_flat, now=T0, **roots)
    finally:
        conn.execute("ROLLBACK")


def test_a_candidate_without_a_source_id_is_refused_and_writes_no_row(db, roots):
    conn, _ = db
    queue = roots["triage_queue_dir"] / "primary.jsonl"
    queue.write_text(
        json.dumps({"queued": "2026-02-05T08:00:00+00:00", "account": "primary", "subject": "x"})
        + "\n"
    )
    result = producers.consume(conn, scorer=_flat, now=T0, **roots)
    assert any("no source id" in line for line in result.refused)
    kinds = {r[0] for r in conn.execute("SELECT kind FROM findings")}
    assert "triage_record" not in kinds


def _move_long_end_position(roots) -> None:
    board = roots["mv_analyst_root"] / "index" / "themes.md"
    board.write_text(
        board.read_text(encoding="utf-8").replace(
            "Fixture Guest C | The long end is priced for scarcity, not default",
            "Fixture Guest C | The long end now prices a scarcity bid, stance revised",
        )
    )


def test_changed_content_with_the_same_source_id_updates_one_finding(db, roots):
    """A new fingerprint under the same source id is the same finding, updated in place."""
    conn, _ = db
    producers.consume(conn, scorer=_flat, now=T0, **roots)
    query = "SELECT id, evidence_identity, subject FROM findings WHERE kind = 'theme_axis'"
    before = {r["id"]: (r["evidence_identity"], r["subject"]) for r in conn.execute(query)}
    total = _count(conn, "findings")
    _move_long_end_position(roots)
    result = producers.consume(conn, scorer=_flat, now=T0 + timedelta(hours=1), **roots)
    after = {r["id"]: (r["evidence_identity"], r["subject"]) for r in conn.execute(query)}
    assert result.findings_created == 0
    assert _count(conn, "findings") == total
    assert after.keys() == before.keys()
    moved = [i for i in before if before[i] != after[i]]
    assert len(moved) == 1
    assert "stance revised" in after[moved[0]][1]


def test_a_dismissed_finding_reopens_when_its_fingerprint_moves(db, roots):
    conn, _ = db
    producers.consume(conn, scorer=_flat, now=T0, **roots)
    row = conn.execute(
        "SELECT id, evidence_identity FROM findings WHERE subject_key = 'long-end-yields'"
    ).fetchone()
    store.set_finding_status(conn, row["id"], "dismissed")
    producers.consume(conn, scorer=_flat, now=T0 + timedelta(hours=1), **roots)
    status = conn.execute("SELECT status FROM findings WHERE id = ?", (row["id"],)).fetchone()
    assert status[0] == "dismissed"  # nothing moved: it stays dismissed
    _move_long_end_position(roots)
    producers.consume(conn, scorer=_flat, now=T0 + timedelta(hours=2), **roots)
    after = conn.execute(
        "SELECT status, evidence_identity FROM findings WHERE id = ?", (row["id"],)
    ).fetchone()
    assert after["status"] == "new"
    assert after["evidence_identity"] != row["evidence_identity"]


# --- beats: a silent baseline ------------------------------------------------------------------


def _thirty_beat_root(roots) -> Path:
    root = roots["week_ahead_root"]
    (root / "ledger" / "calls.md").unlink()  # beats only: no call findings
    beats = [{"name": f"Synthetic beat {n:02d}", "weight_raw": "watch"} for n in range(30)]
    (root / "scripts" / "read_beats.py").write_text(
        "import json\nprint(json.dumps(" + repr({"beats": beats, "warnings": []}) + "))\n",
        encoding="utf-8",
    )
    return root


def test_thirty_existing_beats_produce_no_proposals_and_no_composer_items(db, roots, tmp_path):
    conn, _ = db
    root = _thirty_beat_root(roots)
    absent = tmp_path / "absent"
    for hour in (0, 1):
        result = producers.consume(
            conn,
            scorer=_flat,
            now=T0 + timedelta(hours=hour),
            mv_analyst_root=absent,
            week_ahead_root=root,
            triage_queue_dir=absent,
        )
        assert result.beats_baselined == (30 if hour == 0 else 0)
    assert _count(conn, "beat_baseline") == 30
    assert _count(conn, "beats_proposals") == 0
    assert _count(conn, "findings") == 0
    composed = pulse.collect_pulse(conn, on=T0.date())
    assert composed.high_bar == ()
    assert composed.worth_discussing == ()
    assert composed.quiet is True


def test_legacy_proposed_beats_are_not_scored_by_the_composer(db):
    """Thirty proposal rows left by the old browse path are never high-priority items."""
    conn, _ = db
    today = datetime.now(UTC)
    for n in range(30):
        conn.execute(
            "INSERT INTO beats_proposals (proposal, rationale, status, created_at)"
            " VALUES (?, 'watch', 'proposed', ?)",
            (f"Synthetic beat {n:02d}", today.strftime("%Y-%m-%dT%H:%M:%fZ")),
        )
    result = pulse.collect_pulse(conn, on=today.date())
    assert result.high_bar == () and result.worth_discussing == ()


def test_migration_moves_proposed_beats_to_the_baseline_and_maps_legacy_findings(tmp_path):
    path = tmp_path / "hub.db"
    conn = store.connect(path)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 8])
    legacy = [
        ("pending", '{"note": "synthetic"}'),
        ("pending", "{}"),
        ("new", '{"note": "synthetic"}'),
        ("weird", '{"note": "synthetic"}'),
        ("settled", "{}"),
    ]
    for status, evidence in legacy:
        conn.execute(
            "INSERT INTO findings (kind, subject, score, evidence, status)"
            " VALUES ('legacy', 'Synthetic legacy subject', 0.5, ?, ?)",
            (evidence, status),
        )
    conn.execute(
        "INSERT INTO beats_proposals (proposal, rationale, status) VALUES ('Synthetic', NULL,"
        " 'proposed')"
    )
    assert store.migrate(conn) == [
        "0008_findings_lifecycle.sql",
        "0009_pack_observations.sql",
        "0010_sweep_runs.sql",
        "0011_ic_write_visibility.sql",
        "0012_daily_read.sql",
        "0013_read_delivery.sql",
        "0014_read_destination.sql",
        "0015_wake.sql",
        "0016_digest.sql",
        "0017_level_notes.sql",
        "0018_owed.sql",
    ]
    statuses = [r[0] for r in conn.execute("SELECT status FROM findings ORDER BY id")]
    assert statuses == ["new", "expired", "new", "expired", "settled"]
    keys = [tuple(r) for r in conn.execute("SELECT subject_key, source_identity FROM findings")]
    assert len(set(keys)) == 5
    assert [tuple(r) for r in conn.execute("SELECT name, weight FROM beat_baseline")] == [
        ("Synthetic", "")
    ]
    assert [r[0] for r in conn.execute("SELECT status FROM beats_proposals")] == ["baseline"]
    conn.close()


# --- browsing writes nothing; an un-migrated store degrades cleanly ---------------------------


def _list_argv(path: Path, roots: dict) -> list[str]:
    return [
        "producers",
        "list",
        "--db",
        str(path),
        "--mv-analyst-root",
        str(roots["mv_analyst_root"]),
        "--week-ahead-root",
        str(roots["week_ahead_root"]),
        "--triage-queue-dir",
        str(roots["triage_queue_dir"]),
    ]


def test_producers_list_twice_prints_the_same_items_and_leaves_the_cursor(db, roots, capsys):
    conn, path = db
    assert main(_list_argv(path, roots)) == 0
    first = capsys.readouterr().out
    assert main(_list_argv(path, roots)) == 0
    second = capsys.readouterr().out
    assert "triage-queue: ok — 3 candidate(s)" in first
    assert second == first
    assert _cursors(conn) == []
    assert _count(conn, "findings") == 0
    assert _count(conn, "beats_proposals") == 0
    assert _count(conn, "beat_baseline") == 0


def test_producers_list_after_a_consume_shows_the_queue_past_the_cursor(db, roots, capsys):
    conn, path = db
    producers.consume(conn, scorer=_flat, now=T0, **roots)
    cursors = _cursors(conn)
    findings = _count(conn, "findings")
    assert main(_list_argv(path, roots)) == 0
    out = capsys.readouterr().out
    assert "triage-queue: empty — 0 candidate(s)" in out
    assert _cursors(conn) == cursors
    assert _count(conn, "findings") == findings


def _schema_0007(path: Path) -> None:
    conn = store.connect(path)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 8])
    conn.close()


def test_producers_list_works_on_a_store_still_at_0007(tmp_path, roots, capsys):
    path = tmp_path / "data" / "hub.db"
    _schema_0007(path)
    assert main(_list_argv(path, roots)) == 0
    captured = capsys.readouterr()
    assert "triage-queue: ok — 3 candidate(s)" in captured.out
    assert captured.err == ""


def test_writers_on_a_store_still_at_0007_refuse_naming_hub_db_migrate(tmp_path, roots, capsys):
    path = tmp_path / "data" / "hub.db"
    _schema_0007(path)
    conn = store.connect(path)
    try:
        with pytest.raises(store.StoreError, match="run `hub db migrate`"):
            producers.consume(conn, scorer=_flat, now=T0, **roots)
        with pytest.raises(store.StoreError, match="run `hub db migrate`"):
            _write(conn)
        assert store.schema_version(conn) == 7
    finally:
        conn.close()
    rc = main(["pulse", "write", "--db", str(path), "--out-dir", str(tmp_path / "out")])
    assert rc == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "run `hub db migrate`" in err[0]


def test_collect_pulse_on_a_fresh_store_is_empty(db):
    conn, _ = db
    assert pulse.collect_pulse(conn, on=date(2026, 3, 2)).quiet is True
