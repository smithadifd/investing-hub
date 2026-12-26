"""The sweep: coverage first, then findings. Every pack, document and producer tree is synthetic."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from dataclasses import replace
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
    elif artifact == "index/calls.md":
        newest.write_text(
            "## Overdue\n\nNone.\n\n## Open, with a resolution date\n\n"
            "| Resolves by | Guest | Call | Made | Where it stands |\n|---|---|---|---|---|\n"
            "\n## Open, with no resolution date\n\n"
            "| Guest | Call | Made | Where it stands |\n|---|---|---|---|\n",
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
        assert "refusing in this run: 1" in check.summary
        assert result.coverage == sweep.INCOMPLETE
    assert real.found["refused"] == 1


def test_same_date_reruns_retain_refusals_and_consumed_candidate_evidence(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    first = _run(conn, tmp_path, roots)
    assert first.coverage == sweep.INCOMPLETE
    rows = sweep._read_rows(conn, DAY)
    assert sum(r["outcome"] == "refused" for r in rows) == 1
    assert first.candidates
    finding_count = _count(conn, "findings")
    for dry_run in (True, False, False):
        rerun = _run(conn, tmp_path, roots, dry_run=dry_run)
        assert rerun.coverage == sweep.INCOMPLETE
        check = rerun.check("producer:triage-queue")
        assert check.status == sweep.NOT_RUN
        assert check.data["refused"] == rerun.found["refused"] == 1
        assert rerun.found["refused_lines"] == first.found["refused_lines"]
        assert rerun.candidates == first.candidates, "accepted evidence must survive cursor advance"
        assert "refused earlier on 2026-03-05: 1; refusing in this run: 0" in check.summary
        assert "Synthetic refused record" not in sweep.render(rerun)
        assert "Synthetic refused record" not in json.dumps(sweep.to_json(rerun))
        assert "Synthetic refused record" in json.dumps(sweep.to_json(rerun, titles=True))
        assert sweep._read_rows(conn, DAY) == rows
        evidence = json.loads(conn.execute("SELECT evidence FROM sweep_runs").fetchone()[0])
        assert set(evidence) == {"gaps"}, "run JSON must not own candidate or refusal history"
        assert _count(conn, "findings") == finding_count
    assert conn.execute("SELECT runs FROM sweep_runs").fetchone()[0] == 3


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
    assert any("Second synthetic refusal" in line for line in second.found["refused_lines"])
    for dry_run in (True, False):
        rerun = _run(conn, tmp_path, roots, dry_run=dry_run)
        assert rerun.found["refused"] == 2
        assert rerun.check("producer:triage-queue").data["refused"] == 2
        assert rerun.coverage == sweep.INCOMPLETE
    assert len(_refused_rows(conn)) == 2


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
        records = _refused_rows(conn)
        assert len({record["record_key"] for record in records}) == expected
        assert len(rerun.found["refused_lines"]) == expected
        assert len(set(rerun.found["refused_lines"])) == 1

    # Replaying the same file records must not count them again.
    conn.execute("DELETE FROM producer_cursors")
    replay = _run(conn, tmp_path, roots)
    assert replay.found["refused"] == 3
    assert replay.check("producer:triage-queue").data["refused"] == 3
    assert len(_refused_rows(conn)) == 3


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
    assert "Synthetic refused record" in result.refused[0].line


def _assert_consume_rolled_back(conn):
    assert not conn.in_transaction
    assert _count(conn, "producer_cursors") == 0
    assert _count(conn, "findings") == 0
    assert _count(conn, "beat_baseline") == 0
    assert _count(conn, "sweep_runs") == 0
    assert _count(conn, "sweep_reads") == 0


def _assert_refusal_recorded(conn, result):
    assert result.coverage == sweep.INCOMPLETE
    assert result.check("producer:triage-queue").status == sweep.NOT_RUN
    assert result.found["refused"] == 1
    assert "Synthetic refused record" in result.found["refused_lines"][0]
    assert _count(conn, "sweep_runs") == 1
    assert [r["line"] for r in _refused_rows(conn)] == result.found["refused_lines"]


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


def test_rename_replay_keeps_one_refusal(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    first = _run(conn, tmp_path, roots)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    replacement = queue.with_suffix(".replacement")
    replacement.write_bytes(queue.read_bytes())
    replacement.replace(queue)
    replay = _run(conn, tmp_path, roots)
    assert replay.found["refused"] == first.found["refused"] == 1, (
        "renaming unchanged content must not add a refusal"
    )


def _refused_rows(conn, on=DAY):
    return [r for r in sweep._read_rows(conn, on) if r["outcome"] == "refused"]


def _queue_bytes(*, subject="Refusal R", message_id=None):
    record = {"queued": NOW.isoformat(), "subject": subject}
    if message_id is not None:
        record["message_id"] = message_id
    return (json.dumps(record) + "\n").encode()


def _rewrite(queue, content):
    old = queue.stat().st_mtime_ns
    queue.write_bytes(content)
    os.utime(queue, ns=(old + 1_000_000, old + 1_000_000))


def test_in_place_refusal_edit_preserves_both_texts_and_replays_add_no_rows(
    db, tmp_path, roots, monkeypatch
):
    conn, _ = db
    _ready(conn, tmp_path)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    sentinel = _queue_bytes(subject="Unchanged sentinel", message_id="sentinel")
    original = _queue_bytes(subject="Refusal OLD-RRR")
    revised = _queue_bytes(subject="Refusal NEW-XYZ")
    assert original != revised and len(original) == len(revised)
    queue.write_bytes(sentinel + original)
    before = queue.stat()
    offered = []
    write_reads = sweep._write_reads

    def track_reads(connection, on, rows, now):
        offered.append(sum(row["producer"] == "triage-queue" for row in rows))
        return write_reads(connection, on, rows, now)

    monkeypatch.setattr(sweep, "_write_reads", track_reads)
    assert _run(conn, tmp_path, roots).found["refused"] == 1
    original_rows = _refused_rows(conn)
    assert len(original_rows) == 1 and "OLD-RRR" in original_rows[0]["line"]

    # Keep line 1, inode, offset and size: only the refused content and mtime change.
    with queue.open("r+b") as fh:
        fh.seek(len(sentinel))
        fh.write(revised)
    os.utime(queue, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    after = queue.stat()
    assert (after.st_ino, after.st_size) == (before.st_ino, before.st_size)
    assert after.st_mtime_ns > before.st_mtime_ns

    result = _run(conn, tmp_path, roots)
    refusals = _refused_rows(conn)
    assert original_rows[0] in refusals, "in-place edit lost the original refusal evidence"
    assert any("NEW-XYZ" in row["line"] for row in refusals), (
        "in-place edit did not retain the revised refusal text"
    )
    assert len(refusals) == result.found["refused"] == 2
    stored = sweep._read_rows(conn, DAY)

    for _ in range(2):
        conn.execute("DELETE FROM producer_cursors")
        conn.commit()
        assert _run(conn, tmp_path, roots).found["refused"] == 2
        assert sweep._read_rows(conn, DAY) == stored, "unchanged replay changed stored evidence"
    assert offered == [2, 2, 2, 2], "each replay must actually re-read both queue records"


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("append", 3),
        ("clear-cursor", 1),
        ("edit-refusal", 2),
        ("edit-accepted", 1),
        ("shorten-accepted", 1),
        ("replace-offset", 2),
        ("truncate-append", 1),
        ("drop-append-copy", 2),
        ("edit-first-copy", 3),
    ],
)
def test_queue_content_multiplicity(db, tmp_path, roots, scenario, expected):
    conn, _ = db
    _ready(conn, tmp_path)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    sentinel = _queue_bytes(subject="Unchanged sentinel", message_id="sentinel")
    accepted = _queue_bytes(subject="Long accepted content", message_id="accepted")
    r = _queue_bytes()
    x = _queue_bytes(subject="Refusal X")
    copies = 2 if scenario in ("drop-append-copy", "edit-first-copy") else 1
    _rewrite(queue, sentinel + accepted + r * copies)
    _run(conn, tmp_path, roots)
    original_lines = [row["line"] for row in _refused_rows(conn)]
    if scenario == "append":
        for _ in range(2):
            with queue.open("ab") as fh:
                fh.write(r)
            _run(conn, tmp_path, roots)
    elif scenario == "clear-cursor":
        conn.execute("DELETE FROM producer_cursors")
    elif scenario == "edit-refusal":
        # Line 1 is unchanged: a position key would collide on the edited third line.
        _rewrite(queue, sentinel + accepted + x)
    elif scenario == "edit-accepted":
        _rewrite(queue, sentinel + accepted.replace(b"Long", b"New!") + r)
    elif scenario == "shorten-accepted":
        _rewrite(queue, sentinel + _queue_bytes(subject="a", message_id="accepted") + r)
    elif scenario == "replace-offset":
        _rewrite(queue, sentinel + accepted)
        _run(conn, tmp_path, roots)  # Commit the truncated intermediate cursor.
        with queue.open("ab") as fh:
            fh.write(x)
    elif scenario == "truncate-append":
        _rewrite(queue, sentinel + accepted)
        _run(conn, tmp_path, roots)
        with queue.open("ab") as fh:
            fh.write(r)
    elif scenario == "drop-append-copy":
        _rewrite(queue, sentinel + accepted + r)
        _run(conn, tmp_path, roots)
        with queue.open("ab") as fh:
            fh.write(r)
    elif scenario == "edit-first-copy":
        _rewrite(queue, sentinel + accepted + x + r)
    result = _run(conn, tmp_path, roots)
    assert result.found["refused"] == expected, "content copies, not cursor positions or arrivals"
    assert len(_refused_rows(conn)) == expected
    assert all(line in result.found["refused_lines"] for line in original_lines)


def test_changed_device_replay_keeps_one_refusal(db, tmp_path, roots, monkeypatch):
    from hub.producers import triage_queue

    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    real_stat = Path.stat
    queue_root = roots["triage_queue_dir"]

    class DeviceStat:
        def __init__(self, stat):
            self.stat = stat
            self.st_dev = stat.st_dev + 1

        def __getattr__(self, name):
            return getattr(self.stat, name)

    def device_stat(path, *args, **kwargs):
        stat = real_stat(path, *args, **kwargs)
        return DeviceStat(stat) if path.parent == queue_root else stat

    monkeypatch.setattr(triage_queue.Path, "stat", device_stat)
    result = _run(conn, tmp_path, roots)
    assert result.check("producer:triage-queue").data["candidates"] > 0
    assert result.found["refused"] == 1, "device changes must only replay, not add evidence"


def test_refusals_are_scoped_to_sweep_date(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    tomorrow = DAY + timedelta(days=1)
    next_day = _run(conn, tmp_path, roots, on=tomorrow)
    assert next_day.coverage == sweep.COMPLETE
    assert next_day.found["refused"] == 0
    assert _run(conn, tmp_path, roots).found["refused"] == 1


def _reread(monkeypatch, roots, producer="mv-analyst", *, status="ok", **fields):
    candidate = producers.Candidate(
        producer=producer,
        kind="synthetic_candidate",
        summary="Synthetic content",
        source_path=str(roots["mv_analyst_root"] / "synthetic.md"),
        as_of=NOW.isoformat(),
        source_id="synthetic-source",
        **fields,
    )
    candidates = [candidate]

    def report(_root=None):
        return producers.ProducerReport(producer, list(candidates), status)

    if producer == "mv-analyst":
        monkeypatch.setattr(producers, "mv_analyst_candidates", report)
    else:
        monkeypatch.setattr(producers, "read_week_ahead", lambda _root=None: (report(), []))
        monkeypatch.setattr(producers, "week_ahead_candidates", report)
    return candidates


def test_reread_refusal_keys_cover_fields_not_timestamps(db, tmp_path, roots, monkeypatch):
    conn, _ = db
    _ready(conn, tmp_path)
    candidates = _reread(monkeypatch, roots, identity="fixed", theme="bad theme")
    _run(conn, tmp_path, roots)
    candidates[0] = replace(candidates[0], as_of="2026-03-06T00:00:00Z")
    assert _run(conn, tmp_path, roots).found["refused"] == 1
    candidates[0] = replace(candidates[0], theme="other bad theme")
    assert _run(conn, tmp_path, roots).found["refused"] == 2
    assert len(_refused_rows(conn)) == 2


def test_reread_duplicate_copies_and_dry_overlap(db, tmp_path, roots, monkeypatch):
    conn, _ = db
    _ready(conn, tmp_path)
    candidates = _reread(monkeypatch, roots, theme="bad theme")
    candidates.append(candidates[0])
    _run(conn, tmp_path, roots)
    before = sweep._read_rows(conn, DAY)
    for dry_run in (True, False):
        result = _run(conn, tmp_path, roots, dry_run=dry_run)
        assert result.found["refused"] == 2, "unchanged re-read copies must not increase counts"
    assert sweep._read_rows(conn, DAY) == before


@pytest.mark.parametrize("degraded", [False, True])
def test_week_ahead_refusals_keep_date_incomplete_after_fix(
    db, tmp_path, roots, monkeypatch, degraded
):
    conn, _ = db
    _ready(conn, tmp_path)
    candidates = _reread(monkeypatch, roots, "week-ahead", status="degraded" if degraded else "ok")
    candidates[0] = replace(candidates[0], source_id="")
    _run(conn, tmp_path, roots)
    candidates[0] = replace(candidates[0], as_of="2026-03-06T00:00:00Z")
    assert _run(conn, tmp_path, roots).found["refused"] == 1
    tomorrow = DAY + timedelta(days=1)
    assert _run(conn, tmp_path, roots, on=tomorrow).found["refused"] == 1
    candidates[0] = replace(candidates[0], source_id="fixed")
    result = _run(conn, tmp_path, roots)
    assert result.coverage == sweep.INCOMPLETE
    assert "refused earlier on 2026-03-05: 1; refusing in this run: 0" in (
        result.check("producer:week-ahead").summary
    )
    if not degraded:
        assert (
            _run(conn, tmp_path, roots, on=tomorrow + timedelta(days=1)).coverage == sweep.COMPLETE
        )


def test_refusal_counts_group_by_producer(db, tmp_path, roots, monkeypatch):
    conn, _ = db
    _ready(conn, tmp_path)
    _reread(monkeypatch, roots, theme="bad theme")
    _append_refused(roots)
    result = _run(conn, tmp_path, roots)
    assert result.found["refused"] == 2
    for name, expected in (("mv-analyst", 1), ("triage-queue", 1), ("week-ahead", 0)):
        check = result.check(f"producer:{name}")
        assert check.data["refused"] == expected, "counts must be grouped by producer"
        assert check.status == (sweep.NOT_RUN if expected else sweep.OK)


@pytest.mark.parametrize("first_refused", [False, True])
def test_same_content_keeps_both_outcomes(db, tmp_path, roots, monkeypatch, first_refused):
    conn, _ = db
    _ready(conn, tmp_path)
    _reread(monkeypatch, roots)
    real = store.record_finding

    def refuse(connection, **kwargs):
        if kwargs["source_identity"] == "mv-analyst":
            raise store.StoreError("synthetic changed rule")
        return real(connection, **kwargs)

    monkeypatch.setattr(store, "record_finding", refuse if first_refused else real)
    _run(conn, tmp_path, roots)
    monkeypatch.setattr(store, "record_finding", real if first_refused else refuse)
    result = _run(conn, tmp_path, roots)
    rows = [r for r in sweep._read_rows(conn, DAY) if r["producer"] == "mv-analyst"]
    assert {r["outcome"] for r in rows} == {"recorded", "refused"}
    assert len({r["record_key"] for r in rows}) == 1
    assert result.coverage == sweep.INCOMPLETE, "later acceptance cannot erase a refusal"


@pytest.mark.parametrize("preview", [False, True])
def test_same_key_retains_different_refusal_reasons(db, tmp_path, roots, monkeypatch, preview):
    conn, _ = db
    _ready(conn, tmp_path)
    _reread(monkeypatch, roots)
    real = store.validate_finding
    reason = "reason A"

    def changed_rule(**kwargs):
        if kwargs["source_identity"] == "mv-analyst":
            raise store.StoreError(reason)
        return real(**kwargs)

    monkeypatch.setattr(store, "validate_finding", changed_rule)
    _run(conn, tmp_path, roots)
    reason = "reason B"
    result = _run(conn, tmp_path, roots, dry_run=preview)
    assert result.found["refused"] == 2, "reason belongs in the outcome tuple"
    assert any("reason A" in line for line in result.found["refused_lines"])
    assert any("reason B" in line for line in result.found["refused_lines"])
    assert len(_refused_rows(conn)) == (1 if preview else 2)


@pytest.mark.parametrize(
    "fields,reason",
    [
        ({"deadline": "not-a-date"}, "deadline not an ISO date"),
        ({"theme": "not a slug"}, "theme not a slug"),
    ],
)
def test_preview_uses_shared_finding_validation(db, tmp_path, roots, monkeypatch, fields, reason):
    conn, _ = db
    _ready(conn, tmp_path)
    candidates = _reread(monkeypatch, roots)
    _run(conn, tmp_path, roots)
    before = sweep._read_rows(conn, DAY)
    candidates[0] = replace(candidates[0], **fields)
    result = _run(conn, tmp_path, roots, dry_run=True)
    assert result.found["refused"] == 1, "preview must validate all refusal-relevant fields"
    assert reason in result.found["refused_lines"][0]
    assert sweep._read_rows(conn, DAY) == before
    assert _run(conn, tmp_path, roots).found["refused"] == 1


def test_preview_preserves_recorded_and_refused_same_key(db, tmp_path, roots, monkeypatch):
    conn, _ = db
    _ready(conn, tmp_path)
    _reread(monkeypatch, roots)
    _run(conn, tmp_path, roots)
    before = sweep._read_rows(conn, DAY)
    real = store.validate_finding

    def changed_rule(**kwargs):
        if kwargs["source_identity"] == "mv-analyst":
            raise store.StoreError("new refusal rule")
        return real(**kwargs)

    monkeypatch.setattr(store, "validate_finding", changed_rule)
    result = _run(conn, tmp_path, roots, dry_run=True)
    assert result.found["refused"] == 1
    assert any(c["producer"] == "mv-analyst" for c in result.candidates)
    assert sweep._read_rows(conn, DAY) == before


def test_fallback_does_not_poison_repaired_run_or_erase_history(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    queue = next(roots["triage_queue_dir"].glob("*.jsonl"))
    clean = queue.read_bytes()
    queue.write_bytes(clean + b'{"queued": "2026-03-05", "subject": "\xff"}\n')
    assert _run(conn, tmp_path, roots).coverage == sweep.INCOMPLETE
    assert sweep._read_rows(conn, DAY) == []
    queue.write_bytes(clean)
    assert _run(conn, tmp_path, roots).coverage == sweep.COMPLETE
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    rows = sweep._read_rows(conn, DAY)
    clean = queue.read_bytes()
    queue.write_bytes(clean + b'{"queued": "2026-03-05", "subject": "\xff"}\n')
    failed_read = _run(conn, tmp_path, roots)
    assert failed_read.found["refused"] == 1, "fallback must derive history from sweep_reads"
    assert "refused earlier on 2026-03-05: 1" in failed_read.check("producer:triage-queue").summary
    assert sweep._read_rows(conn, DAY) == rows
    queue.write_bytes(clean)
    assert _run(conn, tmp_path, roots).coverage == sweep.INCOMPLETE
    absent = dict(roots, triage_queue_dir=tmp_path / "absent")
    result = _run(conn, tmp_path, absent)
    assert "not reached" in result.check("producer:triage-queue").summary
    assert "refused earlier on 2026-03-05: 1" in result.check("producer:triage-queue").summary
    assert result.found["refused"] == 1


def test_read_row_write_failure_rolls_back_consume(db, tmp_path, roots, monkeypatch):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    real = sweep._write_reads

    def fail(*_args):
        raise sqlite3.OperationalError("synthetic read row failure")

    monkeypatch.setattr(sweep, "_write_reads", fail)
    with pytest.raises(
        sweep.SweepError, match="run record not written: synthetic read row failure"
    ):
        _run(conn, tmp_path, roots)
    _assert_consume_rolled_back(conn)
    monkeypatch.setattr(sweep, "_write_reads", real)
    _assert_refusal_recorded(conn, _run(conn, tmp_path, roots))


def test_deferred_commit_failure_rolls_back_consume(db, roots):
    conn, _ = db

    def orphan(connection, _result):
        connection.execute(
            "INSERT INTO sweep_reads VALUES"
            " ('2026-03-05', 'triage-queue', 'triage_record', 'refused', 'no source id', ?,"
            " '', 'evidence', 'Synthetic orphan', '2026-03-05')",
            ("a" * 64,),
        )

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        producers.consume(conn, scorer=lambda _: 0.5, before_commit=orphan, **roots)
    _assert_consume_rolled_back(conn)
    result = producers.consume(conn, scorer=lambda _: 0.5, **roots)
    assert result.findings_created > 0
    assert _count(conn, "producer_cursors") > 0


@pytest.mark.parametrize("old_store", [False, True])
def test_dry_preview_merges_rows_without_writes(db, tmp_path, roots, old_store):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    if old_store:
        conn.execute("DROP TABLE sweep_reads")
        conn.execute("DROP TABLE sweep_runs")
    else:
        _run(conn, tmp_path, roots)
    _append_refused(roots)
    before = list(conn.iterdump())
    result = _run(conn, tmp_path, roots, dry_run=True)
    assert result.found["refused"] == 2, "preview merges stored and new content copies"
    assert result.coverage == sweep.INCOMPLETE
    assert list(conn.iterdump()) == before, "dry preview must never write"


def test_read_writer_is_insert_only_and_idempotent(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    row = _refused_rows(conn)[0]
    sweep._write_reads(conn, DAY, [row, row, dict(row, line="Changed text")], NOW)
    assert _refused_rows(conn) == [row], "duplicate writes must preserve the first evidence"


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE sweep_reads SET line = 'changed'",
        "DELETE FROM sweep_reads",
        "INSERT OR REPLACE INTO sweep_reads SELECT * FROM sweep_reads",
        "INSERT OR IGNORE INTO sweep_reads SELECT * FROM sweep_reads",
        "INSERT INTO sweep_reads SELECT * FROM sweep_reads WHERE true"
        " ON CONFLICT DO UPDATE SET line = 'changed'",
        "INSERT INTO sweep_reads SELECT * FROM sweep_reads WHERE true ON CONFLICT DO NOTHING",
    ],
)
def test_schema_rejects_every_existing_tuple_write(db, tmp_path, roots, statement):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    rows = sweep._read_rows(conn, DAY)
    assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match="sweep read"):
        conn.execute(statement)
    assert sweep._read_rows(conn, DAY) == rows


def test_schema_has_no_rowid_replace_collision(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    rows = _refused_rows(conn)
    # An absent tuple cannot use an explicit rowid to replace an existing tuple.
    with pytest.raises(sqlite3.OperationalError, match="rowid"):
        conn.execute(
            "INSERT OR REPLACE INTO sweep_reads"
            " (rowid, sweep_date, producer, kind, outcome, reason, record_key, source_id,"
            " evidence_identity, line, first_run_at)"
            " VALUES (1, '2026-03-05', 'triage-queue', 'triage_record', 'refused',"
            " 'new refusal', ?, '', 'evidence', 'New tuple', '2026-03-05')",
            ("f" * 64,),
        )
    assert _refused_rows(conn) == rows, "a rowid collision must not erase refusal R"


def test_parent_replace_preserves_children_and_delete_fails_at_commit(db, tmp_path, roots):
    conn, _ = db
    _ready(conn, tmp_path)
    _append_refused(roots)
    _run(conn, tmp_path, roots)
    rows = sweep._read_rows(conn, DAY)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT OR REPLACE INTO sweep_runs SELECT * FROM sweep_runs")
    conn.execute("COMMIT")
    assert sweep._read_rows(conn, DAY) == rows
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM sweep_runs")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("COMMIT")
    conn.execute("ROLLBACK")
    assert sweep._read_rows(conn, DAY) == rows
