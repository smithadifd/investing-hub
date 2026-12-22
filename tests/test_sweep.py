"""The sweep: coverage first, then findings. Every pack, document and producer tree is synthetic."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from hub import ic, letter, observations, producers, store, sweep
from hub.cli import main

PRODUCER_FIXTURES = Path(__file__).parent / "fixtures" / "producers"
NOW = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
DAY = date(2026, 3, 5)

HELD_VIEW = """### Synthetic held view
Id: synthetic-held
Weight: standing
Watching: ZZHELD
Claim: A synthetic view that watches a held symbol.
"""

LONELY_VIEW = """### Synthetic lonely view
Id: synthetic-lonely
Weight: watch
Watching: ZZNOWHERE
Claim: A synthetic view that watches nothing the pack shows.
"""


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
    yield conn, path
    conn.close()


def _pack(
    generated: datetime,
    *,
    positions=("ZZHELD",),
    targets=("ZZWATCH",),
    firings=0,
    events=0,
    alerts=(),
) -> dict:
    return {
        "generated_at": generated.isoformat(),
        "schema_version": "1",
        "advisor_actions_version": "1",
        "positions": [{"symbol": s, "account": None, "quantity": "1"} for s in positions],
        "watchlist_targets": [
            {
                "symbol": s,
                "watchlist": "Synthetic list",
                "target_price": "12",
                "latest_close": "10",
                "percent_to_target": None,
                "entry_zones": None,
                "thesis": None,
            }
            for s in targets
        ],
        "recent_triggers": [
            {"alert_name": f"Synthetic firing {i}", "symbol": "ZZHELD"} for i in range(firings)
        ],
        "upcoming_events": [{"title": f"Synthetic event {i}"} for i in range(events)],
        "active_alerts": list(alerts),
        "triggers": [],
    }


def _write_pack(pack_dir: Path, pack: dict, fetched: datetime) -> None:
    ic.store_cached_pack(pack, pack_dir, now=fetched)


def _thesis(conn, slug: str, body: str, *, title: str | None = None) -> None:
    store.insert_document_revision(
        conn,
        slug=slug,
        kind="thesis",
        body=body,
        source_kind="session",
        source_ref="synthetic",
        title=title,
    )


def _run(conn, tmp_path, roots, *, on=DAY, dry_run=False, now=NOW, warn_hours=24):
    return sweep.run_sweep(
        conn,
        on=on,
        dry_run=dry_run,
        pack_dir=tmp_path / "data" / "ic",
        now=now,
        pack_warn_hours=warn_hours,
        **roots,
    )


def _count(conn, table: str, where: str = "1") -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def _statuses(result) -> dict[str, str]:
    return {c.name: c.status for c in result.checks}


def _ready(conn, tmp_path, *, positions=("ZZHELD",), **pack_kwargs) -> None:
    """A fresh pack and one thesis whose view watches the held symbol: every check can pass."""
    _write_pack(
        tmp_path / "data" / "ic",
        _pack(NOW - timedelta(hours=1), positions=positions, **pack_kwargs),
        NOW,
    )
    _thesis(conn, "synthetic-thesis", HELD_VIEW)


# --- coverage: what was checked ---------------------------------------------------------------


def test_a_complete_sweep_names_every_check_and_leaves_activity_unset(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    result = _run(conn, tmp_path, roots)
    assert [c.name for c in result.checks] == list(sweep.REQUIRED_CHECKS)
    assert result.coverage == sweep.COMPLETE
    text = sweep.render(result)
    assert text.startswith("# Sweep 2026-03-05\n\n## Coverage\n")
    assert text.index("## Coverage") < text.index("## Found")
    assert "activity: unset (the read sets it)" in text
    row = conn.execute("SELECT name, coverage, activity FROM sweep_runs").fetchone()
    assert tuple(row) == ("sweep-2026-03-05", "complete", None)


def test_a_missing_pack_is_incomplete_never_quiet(db, tmp_path, roots):
    conn, _ = db
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    result = _run(conn, tmp_path, roots)
    statuses = _statuses(result)
    assert statuses["pack"] == sweep.NOT_RUN
    assert result.check("pack").summary.startswith("missing: no cached pack")
    assert statuses["holdings"] == sweep.NOT_RUN
    assert "not 'nothing held'" in result.check("holdings").summary
    assert result.coverage == sweep.INCOMPLETE
    text = sweep.render(result)
    assert "coverage: incomplete (not checked: pack (missing" in text
    assert "quiet" not in text.split("## Found")[0]
    row = conn.execute("SELECT coverage, activity FROM sweep_runs").fetchone()
    assert tuple(row) == ("incomplete", None)


def test_a_stale_pack_is_incomplete_and_says_its_age(db, tmp_path, roots):
    conn, _ = db
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    _write_pack(tmp_path / "data" / "ic", _pack(NOW - timedelta(hours=30)), NOW)
    result = _run(conn, tmp_path, roots)
    check = result.check("pack")
    assert check.status == sweep.NOT_RUN
    assert check.summary.startswith("stale: age 1d 6h, older than 24h")
    assert result.coverage == sweep.INCOMPLETE


def test_a_meta_that_disagrees_with_the_pack_is_not_a_fresh_pack(db, tmp_path, roots):
    """The meta file is derived state: a fresh meta over an older pack proves nothing."""
    conn, _ = db
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    pack_dir = tmp_path / "data" / "ic"
    _write_pack(pack_dir, _pack(NOW - timedelta(hours=1)), NOW)
    old = _pack(NOW - timedelta(days=9))
    (pack_dir / ic.PACK_FILE).write_text(json.dumps(old), encoding="utf-8")
    result = _run(conn, tmp_path, roots)
    check = result.check("pack")
    assert check.status == sweep.NOT_RUN
    assert "out of step with its meta" in check.summary
    assert result.coverage == sweep.INCOMPLETE


def test_a_thesis_document_without_view_headings_is_counted_and_becomes_a_finding(
    db, tmp_path, roots
):
    conn, _ = db
    _ready(conn, tmp_path)
    _thesis(conn, "synthetic-prose", "Prose about a thesis, with no view headings at all.\n")
    result = _run(conn, tmp_path, roots)
    check = result.check("thesis")
    assert check.data["documents_malformed"] == 1
    assert "malformed: synthetic-prose (no view headings)" in check.lines
    row = conn.execute(
        "SELECT score, status, evidence FROM findings WHERE kind = ? AND subject_key = ?",
        (sweep.KIND_THESIS, "synthetic-prose"),
    ).fetchone()
    assert row is not None
    assert row["score"] == sweep.COVERAGE_SCORE < 0.5
    assert row["status"] == "new"
    assert json.loads(row["evidence"])["reason"] == "no view headings"


def test_thesis_documents_skipped_on_purpose_malformed_and_unavailable_are_told_apart(
    db, tmp_path, roots
):
    conn, _ = db
    _ready(conn, tmp_path)
    _thesis(conn, "synthetic-paused", "### Paused\nId: paused\nWeight: skip\nWatching: ZZHELD\n")
    _thesis(conn, "synthetic-no-id", "### No id here\nWeight: standing\nWatching: ZZHELD\n")
    # A document row whose revision cannot be read: the source is unavailable.
    conn.execute("INSERT INTO documents (slug, kind) VALUES ('synthetic-gone', 'thesis')")
    result = _run(conn, tmp_path, roots)
    data = result.check("thesis").data
    assert (
        data["documents_parsed"],
        data["documents_skipped"],
        data["documents_malformed"],
        data["documents_unavailable"],
    ) == (1, 1, 1, 1)
    lines = result.check("thesis").lines
    assert "skipped on purpose: synthetic-paused (every view is weight: skip)" in lines
    assert "malformed: synthetic-no-id (no usable view)" in lines
    assert "unavailable: synthetic-gone (the document could not be read)" in lines
    # An unreadable document was not checked: coverage says so.
    assert result.check("thesis").status == sweep.NOT_RUN
    assert result.coverage == sweep.INCOMPLETE
    keys = {
        r[0]
        for r in conn.execute(
            "SELECT subject_key FROM findings WHERE kind = ?", (sweep.KIND_THESIS,)
        )
    }
    assert keys == {"synthetic-no-id", "synthetic-gone"}  # skipping on purpose is not a gap


def test_a_holding_with_no_view_is_counted_and_its_symbol_shows_only_with_titles(
    tmp_path, roots, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    assert main(["db", "init"]) == 0
    conn = store.connect(Path("data/hub.db"))
    _thesis(conn, "synthetic-thesis", HELD_VIEW, title="Synthetic title")
    conn.close()
    now = datetime.now(UTC)
    _write_pack(
        Path("data/ic"), _pack(now - timedelta(hours=1), positions=("ZZHELD", "ZZLONE")), now
    )
    capsys.readouterr()
    args = ["sweep", "--date", "2026-03-05", *_root_args(roots)]

    assert main(args) == 0
    plain = capsys.readouterr().out
    assert "2 held symbol(s) in the pack; 1 with no mapped view" in plain
    assert "ZZLONE" not in plain
    md = Path("out/sweep/2026-03-05.md").read_text(encoding="utf-8")
    twin = Path("out/sweep/2026-03-05.json").read_text(encoding="utf-8")
    assert "ZZLONE" not in md and "ZZLONE" not in twin
    assert "pass --titles to show them" in md

    assert main([*args, "--titles"]) == 0
    titled = capsys.readouterr().out
    assert "no mapped view: ZZLONE" in titled
    assert "ZZLONE" in Path("out/sweep/2026-03-05.md").read_text(encoding="utf-8")
    assert "ZZLONE" in Path("out/sweep/2026-03-05.json").read_text(encoding="utf-8")
    conn = store.connect(Path("data/hub.db"))
    try:
        assert _count(conn, "findings", f"kind = '{sweep.KIND_HOLDING}'") == 1
        stored = conn.execute("SELECT checks FROM sweep_runs").fetchone()[0]
        assert "ZZLONE" not in stored  # the run record keeps counts, not symbols
    finally:
        conn.close()


def test_holdings_are_not_mapped_against_a_partial_set_of_views(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path, positions=("ZZHELD", "ZZLONE"))
    conn.execute("INSERT INTO documents (slug, kind) VALUES ('synthetic-gone', 'thesis')")
    result = _run(conn, tmp_path, roots)
    check = result.check("holdings")
    assert check.status == sweep.NOT_RUN
    assert check.summary.startswith("not checked: 2 held symbol(s), but not every thesis")
    assert _count(conn, "findings", f"kind = '{sweep.KIND_HOLDING}'") == 0
    assert result.check("views").status == sweep.LIMITED  # each parsed view is still checked


def test_views_with_no_visible_held_or_watched_item_are_counted_as_limited(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _thesis(conn, "synthetic-lonely", LONELY_VIEW)
    result = _run(conn, tmp_path, roots)
    check = result.check("views")
    assert check.status == sweep.LIMITED
    assert check.summary == "2 view(s); 1 with no visible held or watched item"
    assert "nothing watched" not in sweep.render(result, titles=True)
    assert "no visible held or watched item: synthetic-lonely" in check.titled


def test_pack_limits_report_the_caps_and_the_names_not_comparable(db, tmp_path, roots):
    conn, _ = db
    twin = {"name": "Synthetic twin", "symbol": "ZZHELD", "status": "armed"}
    _ready(conn, tmp_path, firings=20, events=30, alerts=(twin, dict(twin)))
    result = _run(conn, tmp_path, roots)
    check = result.check("pack-limits")
    assert check.status == sweep.LIMITED
    assert "firings capped: the pack lists 20, its cap is 20" in check.lines
    assert "events capped: the pack lists 30, its cap is 30" in check.lines
    assert "1 name(s) not comparable: 1 repeated in the pack, 0 without a key" in check.lines
    assert result.observations["ambiguous"] == 1
    assert result.coverage == sweep.COMPLETE  # a stated limit is not a skipped check


@pytest.mark.parametrize(
    ("section", "check_name"),
    [
        ("watchlist_targets", "views"),
        ("recent_triggers", "pack-limits"),
        ("upcoming_events", "pack-limits"),
        ("active_alerts", "pack-limits"),
        ("triggers", "pack-limits"),
    ],
)
@pytest.mark.parametrize("invalid", ["absent", None, {}])
def test_missing_required_pack_sections_are_not_run(
    db, tmp_path, roots, section, check_name, invalid
):
    conn, _ = db
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    pack = _pack(NOW - timedelta(hours=1))
    if invalid == "absent":
        del pack[section]
    else:
        pack[section] = invalid
    _write_pack(tmp_path / "data/ic", pack, NOW)
    result = _run(conn, tmp_path, roots)
    assert result.check(check_name).status == sweep.NOT_RUN
    assert section in result.check(check_name).summary
    assert result.check("pack-limits").status == sweep.NOT_RUN
    assert result.coverage == sweep.INCOMPLETE
    assert result.observations == {}
    assert "coverage: incomplete" in sweep.render(result)


@pytest.mark.parametrize(
    ("root_key", "producer", "artifact"),
    [
        ("week_ahead_root", "week-ahead", "ledger/calls.md"),
        ("week_ahead_root", "week-ahead", "beats.md"),
        ("mv_analyst_root", "mv-analyst", "index/calls.md"),
        ("mv_analyst_root", "mv-analyst", "analysis/resolved-analysis.md"),
        ("triage_queue_dir", "triage-queue", "resolved.jsonl"),
    ],
)
def test_newest_artifact_does_not_depend_on_candidate_eligibility(
    db, tmp_path, roots, root_key, producer, artifact
):
    conn, _ = db
    _ready(conn, tmp_path)
    root = roots[root_key]
    old = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    for path in root.rglob("*"):
        if path.is_file():
            os.utime(path, (old, old))
    newest = root / artifact
    if artifact == "ledger/calls.md":
        newest.write_text(
            "| Made | Call | Resolves by | Status | Resolution |\n"
            "| 2026-01-01 | Old open call | 2026-04-01 | open | |\n"
            "| 2026-03-05 | New resolved call | 2026-03-05 | hit | done |\n",
            encoding="utf-8",
        )
    elif artifact != "beats.md":
        newest.write_text("# No eligible candidates\n", encoding="utf-8")
    os.utime(newest, (NOW.timestamp(), NOW.timestamp()))
    result = _run(conn, tmp_path, roots)
    check = result.check(f"producer:{producer}")
    assert check.data["newest_artifact"] == "2026-03-05"
    assert "newest artifact 2026-03-05" in check.summary


def test_an_ic_write_left_unknown_is_counted_and_becomes_a_finding(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    conn.execute(
        "INSERT INTO ic_writes (action, target, method, path, status)"
        " VALUES ('alert add', 'Synthetic rung', 'POST', '/api/v1/alerts', 'unknown')"
    )
    result = _run(conn, tmp_path, roots)
    check = result.check("ic-writes")
    assert check.data == {"unknown": 1, "pending": 0}
    assert "Synthetic rung" not in sweep.render(result)
    row = conn.execute(
        "SELECT subject_key, score FROM findings WHERE kind = ?", (sweep.KIND_WRITE,)
    ).fetchone()
    assert tuple(row) == ("1", sweep.COVERAGE_SCORE)


def test_a_refused_producer_candidate_makes_coverage_incomplete(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    with queue.open("a", encoding="utf-8") as fh:
        fh.write('{"queued": "2026-03-01T00:00:00Z", "account": "synthetic", "subject": "x"}\n')
    dry = _run(conn, tmp_path, roots, dry_run=True)
    real = _run(conn, tmp_path, roots)
    for result in (dry, real):
        check = result.check("producer:triage-queue")
        assert check.status == sweep.NOT_RUN
        assert check.summary.startswith("reached, but 1 of 4 candidate(s) refused")
        assert result.coverage == sweep.INCOMPLETE
    assert real.found["refused"] == 1


def test_same_date_reruns_retain_refusals_and_consumed_candidate_evidence(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    with queue.open("a", encoding="utf-8") as fh:
        fh.write(
            '{"queued": "2026-03-01T00:00:00Z", "account": "synthetic",'
            ' "subject": "Synthetic refused record"}\n'
        )
    first = _run(conn, tmp_path, roots)
    assert first.coverage == sweep.INCOMPLETE
    first_row = conn.execute("SELECT evidence FROM sweep_runs").fetchone()
    evidence = json.loads(first_row["evidence"])
    assert evidence["found"]["refused_lines"] == first.found["refused_lines"]
    refused = [
        c for c in evidence["candidates"] if c["producer"] == "triage-queue" and not c["source_id"]
    ]
    assert len(refused) == 1
    assert refused[0]["evidence_identity"]
    finding_count = _count(conn, "findings")

    for dry_run in (True, False, False):
        rerun = _run(conn, tmp_path, roots, dry_run=dry_run)
        assert rerun.coverage == sweep.INCOMPLETE
        assert rerun.check("producer:triage-queue").status == sweep.NOT_RUN
        assert rerun.check("producer:triage-queue").data["refused"] == 1
        assert rerun.found["refused"] == 1
        assert rerun.found["refused_lines"] == first.found["refused_lines"]
        assert rerun.candidates == first.candidates
        assert "earlier same-date consume refused 1" in sweep.render(rerun)
        assert "Synthetic refused record" not in sweep.render(rerun)
        assert "Synthetic refused record" not in json.dumps(sweep.to_json(rerun))
        assert "Synthetic refused record" in json.dumps(sweep.to_json(rerun, titles=True))
        row = conn.execute("SELECT coverage, evidence, runs FROM sweep_runs").fetchone()
        assert row["coverage"] == sweep.INCOMPLETE
        retained = json.loads(row["evidence"])
        assert retained["candidates"] == evidence["candidates"]
        assert retained["found"]["refused_lines"] == evidence["found"]["refused_lines"]
        assert _count(conn, "findings") == finding_count
    assert row["runs"] == 3


def _append_refused(roots, subject="Synthetic refused record"):
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    with queue.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"queued": NOW.isoformat(), "subject": subject}) + "\n")


def test_separate_same_date_refusals_are_all_counted(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots, "First synthetic refusal")
    first = _run(conn, tmp_path, roots)
    _append_refused(roots, "Second synthetic refusal")
    second = _run(conn, tmp_path, roots)
    assert second.found["refused"] == 2
    assert second.check("producer:triage-queue").data["refused"] == 2
    assert len(second.found["refused_lines"]) == 2
    assert first.found["refused_lines"][0] in second.found["refused_lines"]
    assert "Second synthetic refusal" in second.found["refused_lines"][1]
    for dry_run in (True, False):
        rerun = _run(conn, tmp_path, roots, dry_run=dry_run)
        assert rerun.found["refused"] == 2
        assert rerun.check("producer:triage-queue").data["refused"] == 2
        assert rerun.coverage == sweep.INCOMPLETE
    stored = json.loads(conn.execute("SELECT evidence FROM sweep_runs").fetchone()[0])
    assert stored["found"]["refused"] == 2


def test_identical_refusal_lines_count_distinct_records_not_reruns(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _append_refused(roots)
    first = _run(conn, tmp_path, roots)
    assert first.found["refused"] == 2
    assert first.check("producer:triage-queue").data["refused"] == 2
    assert len(set(first.found["refused_lines"])) == 1

    for expected, append in ((2, False), (3, True)):
        if append:
            _append_refused(roots)
        rerun = _run(conn, tmp_path, roots)
        assert rerun.found["refused"] == expected, "distinct refusal records must survive retention"
        assert rerun.check("producer:triage-queue").data["refused"] == expected
        records = rerun.found["refused_records"]
        assert len({record["identity"] for record in records}) == expected
        assert len(rerun.found["refused_lines"]) == expected
        assert len(set(rerun.found["refused_lines"])) == 1

    # Replaying the same file records must not count them again.
    conn.execute("DELETE FROM producer_cursors")
    replay = _run(conn, tmp_path, roots)
    assert replay.found["refused"] == 3
    assert replay.check("producer:triage-queue").data["refused"] == 3
    stored = json.loads(conn.execute("SELECT evidence FROM sweep_runs").fetchone()[0])
    assert stored["found"]["refused_records"] == replay.found["refused_records"]


def test_legacy_refusal_lines_without_identities_are_retained_as_is(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    first = _run(conn, tmp_path, roots)
    stored = json.loads(conn.execute("SELECT evidence FROM sweep_runs").fetchone()[0])
    stored["found"].pop("refused_records", None)
    stored["found"]["refused_lines"] *= 2
    conn.execute("UPDATE sweep_runs SET evidence = ?", (json.dumps(stored),))
    rerun = _run(conn, tmp_path, roots)
    assert rerun.found["refused_lines"] == first.found["refused_lines"] * 2
    assert rerun.found["refused"] == 2
    assert rerun.check("producer:triage-queue").data["refused"] == 2


@pytest.mark.parametrize(
    "evidence",
    [
        "{",
        "null",
        "[]",
        "{}",
        '{"candidates": null, "found": {}}',
        '{"candidates": [null], "found": {}}',
        '{"candidates": [], "found": null}',
        '{"candidates": [], "found": {"refused_lines": null}}',
        '{"candidates": [], "found": {"refused_lines": [null]}}',
    ],
)
@pytest.mark.parametrize("dry_run", [True, False])
def test_unreadable_same_date_evidence_fails_closed(db, tmp_path, roots, evidence, dry_run):
    conn, _ = db
    _ready(conn, tmp_path)
    _run(conn, tmp_path, roots)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("UPDATE sweep_runs SET evidence = ?", (evidence,))
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    result = _run(conn, tmp_path, roots, dry_run=dry_run)
    assert result.coverage == sweep.INCOMPLETE
    check = result.check("producer:triage-queue")
    assert check.status == sweep.NOT_RUN
    assert "stored same-date producer evidence unreadable" in check.summary
    if dry_run:
        assert conn.execute("SELECT evidence FROM sweep_runs").fetchone()[0] == evidence
    else:
        assert _run(conn, tmp_path, roots).coverage == sweep.INCOMPLETE


def test_an_absent_producer_is_not_reached_and_makes_coverage_incomplete(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    result = _run(conn, tmp_path, {**roots, "week_ahead_root": tmp_path / "absent"})
    check = result.check("producer:week-ahead")
    assert check.status == sweep.NOT_RUN
    assert check.summary == "not reached: its root is absent"
    assert result.coverage == sweep.INCOMPLETE


# --- writes: the producers' consume, findings, run record, files ------------------------------


def test_a_real_run_consumes_the_producers_once(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    first = _run(conn, tmp_path, roots)
    assert first.found["consumed"] is True
    assert first.check("producer:triage-queue").data["candidates"] == 3
    assert _count(conn, "producer_cursors") > 0
    second = _run(conn, tmp_path, roots)
    assert second.check("producer:triage-queue").data["candidates"] == 0
    assert second.check("producer:triage-queue").status == sweep.OK


def test_a_rerun_for_the_same_date_replaces_its_files_and_writes_no_duplicate_findings(
    tmp_path, roots, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    assert main(["db", "init"]) == 0
    conn = store.connect(Path("data/hub.db"))
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    _thesis(conn, "synthetic-prose", "No headings here.\n")
    conn.execute(
        "INSERT INTO ic_writes (action, target, method, path, status)"
        " VALUES ('event add', 'x', 'POST', '/api/v1/events', 'unknown')"
    )
    conn.close()
    now = datetime.now(UTC)
    _write_pack(
        Path("data/ic"), _pack(now - timedelta(hours=1), positions=("ZZHELD", "ZZLONE")), now
    )
    out = Path("out/sweep")
    out.mkdir(parents=True)
    (out / "2026-03-05.md").write_text("an older sweep\n", encoding="utf-8")
    args = ["sweep", "--date", "2026-03-05", *_root_args(roots)]

    assert main(args) == 0
    conn = store.connect(Path("data/hub.db"))
    try:
        after_first = _count(conn, "findings")
        gaps = _count(conn, "findings", "source_identity = 'sweep'")
        assert gaps == 3  # one thesis, one holding, one write
        assert main(args) == 0
        assert _count(conn, "findings") == after_first
        assert _count(conn, "findings", "source_identity = 'sweep'") == gaps
        assert [tuple(r) for r in conn.execute("SELECT name, runs FROM sweep_runs")] == [
            ("sweep-2026-03-05", 2)
        ]
    finally:
        conn.close()
    assert sorted(p.name for p in out.iterdir()) == ["2026-03-05.json", "2026-03-05.md"]
    md = (out / "2026-03-05.md").read_text(encoding="utf-8")
    assert md.startswith("# Sweep 2026-03-05\n\n## Coverage\n")
    assert "coverage findings: 3 recorded; 0 new, 3 updated" in md
    assert json.loads((out / "2026-03-05.json").read_text())["name"] == "sweep-2026-03-05"


def test_a_dry_run_writes_nothing_and_never_consumes(tmp_path, roots, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["db", "init"]) == 0
    conn = store.connect(Path("data/hub.db"))
    _thesis(conn, "synthetic-prose", "No headings here.\n")
    conn.close()
    db_bytes = Path("data/hub.db").read_bytes()

    def refuse(*_a, **_k):
        raise AssertionError("a dry run must not write")

    monkeypatch.setattr(producers, "consume", refuse)
    monkeypatch.setattr(store, "record_finding", refuse)
    capsys.readouterr()
    assert main(["sweep", "--dry-run", "--date", "2026-03-05", *_root_args(roots)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Sweep 2026-03-05\n\nDry run: nothing was written")
    assert "coverage findings: 1 would be recorded" in out
    assert "producer:triage-queue [ok]: reached: 3 candidate(s)" in out
    assert not Path("out").exists()
    assert Path("data/hub.db").read_bytes() == db_bytes
    conn = store.connect(Path("data/hub.db"))
    try:
        assert _count(conn, "findings") == 0
        assert _count(conn, "sweep_runs") == 0
        assert _count(conn, "producer_cursors") == 0
    finally:
        conn.close()


def test_neither_a_rerun_nor_a_dry_run_consumes_the_comparison_baseline(db, tmp_path, roots):
    conn, _ = db
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    pack_dir = tmp_path / "data" / "ic"

    def pull(generated: datetime, symbol_status: str) -> None:
        alert = {
            "name": "Synthetic rung",
            "symbol": "ZZHELD",
            "condition_type": "price_below",
            "threshold_value": "10",
            "comparison_period": None,
            "status": symbol_status,
            "distance_percent": "4",
            "last_checked_at": (generated - timedelta(minutes=5)).isoformat(),
        }
        pack = _pack(generated, alerts=(alert,))
        observations.record_generation(
            conn, pack, write_cache=lambda: _write_pack(pack_dir, pack, generated)
        )

    d1, d2, d3 = DAY, DAY + timedelta(days=1), DAY + timedelta(days=2)
    pull(NOW - timedelta(hours=1), "armed")
    _run(conn, tmp_path, roots, on=d1)
    pull(NOW + timedelta(days=1), "approaching")
    second = _run(conn, tmp_path, roots, on=d2, now=NOW + timedelta(days=1, hours=1))
    assert second.baseline["sweep"] == "sweep-2026-03-05"
    assert second.baseline["comparison"]["changes"] == 1
    rerun = _run(conn, tmp_path, roots, on=d2, now=NOW + timedelta(days=1, hours=2))
    assert rerun.baseline == second.baseline
    dry = _run(conn, tmp_path, roots, on=d3, dry_run=True, now=NOW + timedelta(days=1, hours=3))
    assert dry.baseline["sweep"] == "sweep-2026-03-06"
    assert _count(conn, "sweep_runs") == 2
    stored = conn.execute(
        "SELECT baseline_name FROM sweep_runs WHERE sweep_date = '2026-03-06'"
    ).fetchone()[0]
    assert stored == "sweep-2026-03-05"


# --- failure paths ------------------------------------------------------------------------------


def test_a_sweep_that_cannot_open_the_store_fails_with_exit_1(tmp_path, roots, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["sweep", "--date", "2026-03-05", *_root_args(roots)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("hub sweep: coverage failed: database not found")
    assert not Path("out").exists()


def test_a_store_below_0010_fails_and_names_the_migration(tmp_path, roots):
    path = tmp_path / "old.db"
    conn = store.connect(path)
    try:
        store.migrate(conn, [m for m in store.load_migrations() if m.version < 10])
        with pytest.raises(sweep.SweepError, match="run `hub db migrate`"):
            _run(conn, tmp_path, roots)
        assert _count(conn, "findings") == 0
        assert _count(conn, "producer_cursors") == 0
    finally:
        conn.close()


def test_a_dry_run_reads_a_store_below_0010_and_says_there_is_no_run_table(tmp_path, roots):
    path = tmp_path / "old.db"
    conn = store.connect(path)
    try:
        store.migrate(conn, [m for m in store.load_migrations() if m.version < 10])
        result = _run(conn, tmp_path, roots, dry_run=True)
        assert result.baseline == {
            "sweep": None,
            "note": "no sweep_runs table (run `hub db migrate`)",
        }
        assert _count(conn, "findings") == 0
    finally:
        conn.close()


@pytest.mark.parametrize("via_cli", [False, True])
def test_invalid_utf8_producer_records_an_incomplete_sweep(
    db, tmp_path, roots, monkeypatch, capsys, via_cli
):
    conn, path = db
    _ready(conn, tmp_path)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    with queue.open("ab") as fh:
        fh.write(b'{"queued": "2026-03-05", "subject": "\xff"}\n')
    if via_cli:
        monkeypatch.chdir(tmp_path)
        args = ["sweep", "--date", DAY.isoformat(), "--db", str(path), *_root_args(roots)]
        assert main(args) == 0
        output = capsys.readouterr()
        assert "coverage: incomplete" in output.out
        assert "not read: UnicodeDecodeError:" in output.out
        assert "Traceback" not in output.err
    else:
        result = _run(conn, tmp_path, roots)
        assert result.coverage == sweep.INCOMPLETE
        for name in sweep.PRODUCER_NAMES:
            check = result.check(f"producer:{name}")
            assert check.status == sweep.NOT_RUN
            assert check.summary.startswith("not read: UnicodeDecodeError:")
    assert not conn.in_transaction
    assert _count(conn, "producer_cursors") == 0
    assert _count(conn, "beat_baseline") == 0
    assert _count(conn, "findings") == 0
    assert _count(conn, "sweep_runs") == 1
    row = conn.execute("SELECT coverage, checks FROM sweep_runs").fetchone()
    assert row["coverage"] == sweep.INCOMPLETE
    triage = next(c for c in json.loads(row["checks"]) if c["name"] == "producer:triage-queue")
    assert triage["status"] == sweep.NOT_RUN
    assert "UnicodeDecodeError" in triage["summary"]


@pytest.mark.parametrize("fallback_error", [None, sqlite3.OperationalError, RuntimeError])
def test_plain_hook_exception_rolls_back_then_records_incomplete(
    db, tmp_path, roots, monkeypatch, fallback_error
):
    conn, _ = db
    _ready(conn, tmp_path, positions=("ZZHELD", "ZZLONE"))
    real = sweep._write_run
    calls = 0

    def fail_hook_once(connection, result, now):
        nonlocal calls
        calls += 1
        assert connection.in_transaction
        if calls == 1:
            assert _count(connection, "producer_cursors") > 0
            assert _count(connection, "findings") > 0
            assert _count(connection, "beat_baseline") > 0
            raise RuntimeError("synthetic hook failure")
        assert _count(connection, "producer_cursors") == 0
        assert _count(connection, "beat_baseline") == 0
        assert _count(connection, "findings", "source_identity != 'sweep'") == 0
        if fallback_error is not None:
            raise fallback_error("synthetic fallback failure")
        real(connection, result, now)

    monkeypatch.setattr(sweep, "_write_run", fail_hook_once)
    if fallback_error is not None:
        with pytest.raises(sweep.SweepError, match="run record not written: synthetic fallback"):
            _run(conn, tmp_path, roots)
        _assert_consume_rolled_back(conn)
    else:
        result = _run(conn, tmp_path, roots)
        assert result.coverage == sweep.INCOMPLETE
        assert result.found["consumed"] is False
        for name in sweep.PRODUCER_NAMES:
            check = result.check(f"producer:{name}")
            assert check.status == sweep.NOT_RUN
            assert check.summary == "not read: RuntimeError: synthetic hook failure"
        assert not conn.in_transaction
        assert _count(conn, "producer_cursors") == 0
        assert _count(conn, "beat_baseline") == 0
        assert _count(conn, "findings") == 1
        assert _count(conn, "findings", "source_identity = 'sweep'") == 1
        assert _count(conn, "sweep_runs") == 1
    assert calls == 2


@pytest.mark.parametrize("via_cli", [False, True])
def test_run_record_failure_rolls_back_consume_and_rerun_reports_refusal(
    db, tmp_path, roots, monkeypatch, capsys, via_cli
):
    conn, path = db
    _ready(conn, tmp_path, positions=("ZZHELD", "ZZLONE"))
    _append_refused(roots)
    real = sweep._write_run

    def fail_once(connection, result, now):
        assert connection.in_transaction
        assert _count(connection, "producer_cursors") > 0
        assert _count(connection, "findings") > 0
        assert _count(connection, "beat_baseline") > 0
        monkeypatch.setattr(sweep, "_write_run", real)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sweep, "_write_run", fail_once)
    if via_cli:
        monkeypatch.chdir(tmp_path)
        args = ["sweep", "--date", DAY.isoformat(), "--db", str(path), *_root_args(roots)]
        assert main(args) == 1
        error = capsys.readouterr().err
        assert "coverage failed: run record not written: database is locked" in error
        assert not (tmp_path / "out").exists()
    else:
        with pytest.raises(sweep.SweepError, match="run record not written: database is locked"):
            _run(conn, tmp_path, roots)
    _assert_consume_rolled_back(conn)
    result = _run(conn, tmp_path, roots)
    _assert_refusal_recorded(conn, result)
    assert _count(conn, "findings", "source_identity = 'sweep'") == 1


def test_baseexception_before_run_record_rolls_back_consume_and_preserves_refusal(
    db, tmp_path, roots, monkeypatch
):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    real = sweep._write_run

    def crash(connection, *_args):
        assert _count(connection, "producer_cursors") > 0
        monkeypatch.setattr(sweep, "_write_run", real)
        raise KeyboardInterrupt("synthetic crash before run record")

    monkeypatch.setattr(sweep, "_write_run", crash)
    with pytest.raises(KeyboardInterrupt, match="synthetic crash"):
        _run(conn, tmp_path, roots)
    _assert_consume_rolled_back(conn)
    _assert_refusal_recorded(conn, _run(conn, tmp_path, roots))


def test_consume_hook_failure_rolls_back_and_default_call_still_commits(db, roots):
    conn, _ = db
    _append_refused(roots)

    def crash(connection, result):
        assert connection is conn
        assert connection.in_transaction
        assert result.findings_created == _count(connection, "findings") > 0
        assert result.beats_baselined == _count(connection, "beat_baseline") > 0
        assert len(result.refused) == 1
        assert _count(connection, "producer_cursors") > 0
        raise RuntimeError("synthetic hook failure")

    with pytest.raises(RuntimeError, match="synthetic hook failure"):
        producers.consume(conn, scorer=lambda _: 0.5, before_commit=crash, **roots)
    _assert_consume_rolled_back(conn)
    result = producers.consume(conn, scorer=lambda _: 0.5, **roots)
    assert not conn.in_transaction
    assert result.findings_created == _count(conn, "findings") > 0
    assert _count(conn, "producer_cursors") > 0
    assert len(result.refused) == 1
    assert "Synthetic refused record" in result.refused[0]


def _assert_consume_rolled_back(conn):
    assert not conn.in_transaction
    assert _count(conn, "producer_cursors") == 0
    assert _count(conn, "findings") == 0
    assert _count(conn, "beat_baseline") == 0
    assert _count(conn, "sweep_runs") == 0


def _assert_refusal_recorded(conn, result):
    assert result.coverage == sweep.INCOMPLETE
    assert result.check("producer:triage-queue").status == sweep.NOT_RUN
    assert result.found["refused"] == 1
    assert "Synthetic refused record" in result.found["refused_lines"][0]
    assert _count(conn, "sweep_runs") == 1
    stored = json.loads(conn.execute("SELECT evidence FROM sweep_runs").fetchone()[0])
    assert stored["found"]["refused_lines"] == result.found["refused_lines"]


def test_a_stop_after_the_run_record_is_repaired_by_the_rerun(tmp_path, roots, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["db", "init"]) == 0
    conn = store.connect(Path("data/hub.db"))
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    conn.close()
    Path("out").mkdir()
    Path("out/sweep").write_text("a file where the folder should be\n", encoding="utf-8")
    args = ["sweep", "--date", "2026-03-05", *_root_args(roots)]
    assert main(args) == 1
    assert "the run is recorded but its files were not written" in capsys.readouterr().err
    Path("out/sweep").unlink()
    assert main(args) == 0
    assert Path("out/sweep/2026-03-05.md").is_file()
    conn = store.connect(Path("data/hub.db"))
    try:
        assert [tuple(r) for r in conn.execute("SELECT runs FROM sweep_runs")] == [(2,)]
    finally:
        conn.close()


def test_a_second_writer_holding_the_store_fails_the_sweep_without_partial_writes(
    db, tmp_path, roots
):
    conn, path = db
    _ready(conn, tmp_path, positions=("ZZHELD", "ZZLONE"))
    holder = sqlite3.connect(path, isolation_level=None)
    other = sqlite3.connect(path, isolation_level=None, timeout=0.05)
    other.row_factory = sqlite3.Row
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(sweep.SweepError, match="locked"):
            _run(other, tmp_path, roots)
        holder.execute("ROLLBACK")
        assert _count(conn, "findings") == 0
        assert _count(conn, "sweep_runs") == 0
        assert _count(conn, "producer_cursors") == 0
        assert _run(other, tmp_path, roots).coverage == sweep.COMPLETE
        assert _count(conn, "sweep_runs") == 1
    finally:
        holder.close()
        other.close()


def test_the_store_refuses_quiet_beside_anything_but_complete_coverage(db, tmp_path, roots):
    conn, _ = db
    _thesis(conn, "synthetic-thesis", HELD_VIEW)
    _run(conn, tmp_path, roots)  # no pack: incomplete
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("UPDATE sweep_runs SET activity = 'quiet'")
    conn.execute("UPDATE sweep_runs SET activity = 'active'")
    _write_pack(tmp_path / "data" / "ic", _pack(NOW - timedelta(hours=1)), NOW)
    assert _run(conn, tmp_path, roots).coverage == sweep.COMPLETE
    assert conn.execute("SELECT activity FROM sweep_runs").fetchone()[0] is None  # reset
    conn.execute("UPDATE sweep_runs SET activity = 'quiet'")


def test_exit_status_follows_coverage(tmp_path, roots, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["db", "init"]) == 0
    args = ["sweep", "--date", "2026-03-05", *_root_args(roots)]
    assert main(args) == 0  # incomplete: no pack
    assert "coverage: incomplete" in capsys.readouterr().out
    now = datetime.now(UTC)
    _write_pack(Path("data/ic"), _pack(now - timedelta(hours=1), positions=()), now)
    assert main(args) == 0
    assert "coverage: complete" in capsys.readouterr().out
    assert main([*args, "--db", "missing.db"]) == 1


# --- grammar ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["2026-3-05", "20260305", "2026-03-05T00:00", " 2026-03-05", "2026-03-05 ", "2026-02-30", ""],
)
def test_a_date_near_miss_is_refused_by_name(text, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["sweep", "--date", text]) == 1
    assert f"hub sweep: invalid --date {text!r} (expected YYYY-MM-DD)" in capsys.readouterr().err


@pytest.mark.parametrize("status", ["Ok", "not run", "skipped", "ok ", ""])
def test_a_check_status_outside_the_grammar_is_refused(status):
    with pytest.raises(ValueError, match="not in"):
        sweep.Check("pack", status, "synthetic")


def test_coverage_is_incomplete_when_a_required_check_is_missing():
    checks = [sweep.Check(name, sweep.OK, "ran") for name in sweep.REQUIRED_CHECKS[:-1]]
    assert sweep.coverage_of(checks) == sweep.INCOMPLETE
    assert sweep.unchecked(checks) == ["ic-writes (missing)"]
    full = [*checks, sweep.Check("ic-writes", sweep.LIMITED, "ran")]
    assert sweep.coverage_of(full) == sweep.COMPLETE


def test_a_check_that_raises_is_not_run(db, tmp_path, roots, monkeypatch):
    conn, _ = db
    _ready(conn, tmp_path)

    def boom(_conn):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(sweep, "check_ic_writes", boom)
    result = _run(conn, tmp_path, roots, dry_run=True)
    assert result.check("ic-writes").status == sweep.NOT_RUN
    assert result.coverage == sweep.INCOMPLETE


def test_view_classification_is_shared_with_the_letter():
    blocks = letter.classify_views_text(HELD_VIEW + LONELY_VIEW)
    assert [b.outcome for b in blocks] == [letter.VIEW_ACCEPTED, letter.VIEW_ACCEPTED]


def _root_args(roots) -> list[str]:
    return [
        "--mv-analyst-root",
        str(roots["mv_analyst_root"]),
        "--week-ahead-root",
        str(roots["week_ahead_root"]),
        "--triage-queue-dir",
        str(roots["triage_queue_dir"]),
    ]
