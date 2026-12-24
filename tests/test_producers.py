"""Producer adapter tests. Every fixture here is synthetic — no live producer paths.

Fixtures ship in ``tests/fixtures/producers/`` as read-only templates; each test
copies the directory tree into a tmp_path so a destructive edit cannot leak into
the next test or into a committed fixture.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
from dataclasses import replace
from pathlib import Path

import pytest

from hub import producers, store, sweep
from hub.cli import main
from hub.producers import triage_queue
from hub.producers.common import (
    Candidate,
    ProducerReport,
    candidate_evidence,
    candidate_evidence_identity,
    keyed_candidates,
)

FIXTURES = Path(__file__).parent / "fixtures" / "producers"
MV_TEMPLATE = FIXTURES / "mv-analyst"
WA_TEMPLATE = FIXTURES / "week-ahead"
TQ_TEMPLATE = FIXTURES / "triage-queue"


def test_a_row_with_too_many_cells_gives_the_candidates_it_gave(tmp_path):
    """What the sweep and `hub producers list` get, for odd rows too, in the order of the file."""
    (tmp_path / "ledger").mkdir()
    rows = [
        "2026-06-01 | QQA rises | 2026-07-01 | open | -",
        "2026-06-02 | QQB over 5 | or under 4 | miss | 2026-07-01 | open | -",
        "2026-06-03 | QQC over 5 | or under 4 | 2026-07-01 | open | -",
        "2026-06-04 | QQD falls | 2026-07-01 | hit | -",
        "2026-06-05 | QQE rises | 2026-07-01 | open | -",
    ]
    head = "| Made | Call | Resolves by | Status | Resolution |\n|---|---|---|---|---|\n"
    text = head + "".join(f"| {row} |\n" for row in rows)
    (tmp_path / "ledger" / "calls.md").write_text(text, encoding="utf-8")
    found = producers.week_ahead_candidates(tmp_path).candidates
    assert [(c.source_id, c.call is None) for c in found] == [
        ("2026-06-01 QQA rises", False),
        ("2026-06-03 QQC over 5", True),
        ("2026-06-05 QQE rises", False),
    ]


def test_an_index_that_lacks_a_section_still_gives_its_candidates(tmp_path):
    (tmp_path / "index").mkdir()
    text = (
        "## Past due\n\nNone.\n\n## Open, with a resolution date\n\n"
        "| Resolves by | Guest | Call | Made | Where it stands |\n|---|---|---|---|---|\n"
        "| 2026-08-01 | Guest | QQA over 5 | or under 4 | 2026-06-08 | - |\n"
        "| 2026-08-01 | Guest | QQB rises | 2026-06-08 | - |\n"
    )
    (tmp_path / "index" / "calls.md").write_text(text, encoding="utf-8")
    found = producers.mv_analyst_candidates(tmp_path).candidates
    assert [c.source_id for c in found] == ["Guest \u2014 QQA over 5", "Guest \u2014 QQB rises"]


def test_a_row_with_a_cell_that_reads_made_changes_no_candidate(tmp_path):
    """It gives none, as before, and the rows after it are still measured by the real header."""
    (tmp_path / "index").mkdir()
    text = (
        "## Overdue\n\nNone.\n\n## Open, with a resolution date\n\n"
        "| Resolves by | Guest | Call | Made | Where it stands |\n|---|---|---|---|---|\n"
        "| 2026-08-01 | Guest | QQA rises | 2026-06-08 | - |\n"
        "| 2026-08-01 | Guest | QQB over 5 | made | 2026-06-08 | x | y |\n"
        "| 2026-08-01 | Guest | QQC over 5 | or under 4 | 2026-06-08 | - |\n"
        "| 2026-08-01 | Guest | QQD falls | 2026-06-08 | - |\n"
        "\n## Open, with no resolution date\n\n"
        "| Guest | Call | Made | Where it stands |\n|---|---|---|---|\n"
    )
    (tmp_path / "index" / "calls.md").write_text(text, encoding="utf-8")
    found = producers.mv_analyst_candidates(tmp_path).candidates
    assert [(c.source_id, c.call is None) for c in found] == [
        ("Guest \u2014 QQA rises", False),
        ("Guest \u2014 QQC over 5", True),
        ("Guest \u2014 QQD falls", False),
    ]


@pytest.fixture
def fresh_db(tmp_path):
    """A migrated hub.db in a temp directory the tests own."""
    db_path = tmp_path / "data" / "hub.db"
    conn = store.connect(db_path)
    store.migrate(conn)
    yield conn, db_path
    conn.close()


@pytest.fixture
def copy_fixtures(tmp_path):
    """Copy the three fixture roots into ``tmp_path/...`` so tests can mutate them."""
    roots = {
        "mv_analyst_root": tmp_path / "mv-analyst",
        "week_ahead_root": tmp_path / "week-ahead",
        "triage_queue_dir": tmp_path / "triage-queue",
    }
    shutil.copytree(MV_TEMPLATE, roots["mv_analyst_root"])
    shutil.copytree(WA_TEMPLATE, roots["week_ahead_root"])
    shutil.copytree(TQ_TEMPLATE, roots["triage_queue_dir"])
    return roots


def _flat_score(_candidate) -> float:
    return 0.5


def _consume_tq(queue_dir: Path, conn):
    """The stateful read with only the triage queue present; returns the queue's report."""
    absent = Path(queue_dir).parent / "absent-producer"
    result = producers.consume(
        conn,
        scorer=_flat_score,
        mv_analyst_root=absent,
        week_ahead_root=absent,
        triage_queue_dir=queue_dir,
    )
    return result.reports[2]


def _consume_wa(root: Path, conn):
    """The stateful read with only week-ahead present."""
    absent = Path(root).parent / "absent-producer"
    return producers.consume(
        conn,
        scorer=_flat_score,
        mv_analyst_root=absent,
        week_ahead_root=root,
        triage_queue_dir=absent,
    )


def _write_records(path: Path, records: list[dict]) -> None:
    """Append one JSON line per record to ``path``."""
    with open(path, "a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=True) + "\n")


# --- shared candidate contract ---------------------------------------------------------------


def test_every_candidate_carries_provenance(copy_fixtures):
    """Provenance: producer + source_path + as_of, plus summary and kind for the sweep."""
    mv_report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    wa_report = producers.week_ahead_candidates(copy_fixtures["week_ahead_root"])
    tq_report = producers.triage_queue_candidates(copy_fixtures["triage_queue_dir"])
    for report in (mv_report, wa_report, tq_report):
        for candidate in report.candidates:
            assert candidate.producer == report.producer
            assert candidate.source_path and Path(candidate.source_path).is_file()
            assert candidate.as_of
            assert candidate.summary
            assert candidate.kind


@pytest.mark.parametrize("field", ["deadline", "theme"])
def test_candidate_empty_optional_field_is_evidence_and_changes_identity(field):
    absent = Candidate(
        producer="mv-analyst",
        kind="open_call",
        summary="Synthetic call",
        source_path="/synthetic/calls.md",
        as_of="2026-01-20T00:00:00Z",
        source_id="synthetic-call",
    )
    empty = replace(absent, **{field: ""})
    evidence = candidate_evidence(empty)
    assert field in evidence, f"empty {field} missing from candidate evidence"
    assert evidence[field] == ""
    assert field not in candidate_evidence(absent)
    assert candidate_evidence_identity(empty) != candidate_evidence_identity(absent)
    absent_key = next(keyed_candidates([ProducerReport(absent.producer, [absent], "ok")]))[1]
    empty_key = next(keyed_candidates([ProducerReport(empty.producer, [empty], "ok")]))[1]
    assert empty_key != absent_key, f"empty {field} missing from sweep record identity"


# --- mv-analyst -------------------------------------------------------------------------------


def test_mv_analyst_one_candidate_per_done_marker(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    assert report.producer == producers.MV_ANALYST
    assert report.status == producers.STATUS_OK
    done = [c for c in report.candidates if c.kind == "episode_done"]
    assert len(done) == 2
    summaries = sorted(c.summary for c in done)
    assert summaries == ["MV901 analysis ready", "MV902 analysis ready"]
    for candidate in done:
        assert candidate.as_of.endswith("Z")


def test_mv_analyst_uses_analysis_file_as_source_path_when_present(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    paths = sorted(c.source_path for c in report.candidates if c.kind == "episode_done")
    # mv901 and mv902 each have a matching analysis file in the fixture.
    assert any(p.endswith("2026-01-15-mv901-a-analysis.md") for p in paths)
    assert any(p.endswith("2026-01-22-mv902-b-analysis.md") for p in paths)


def test_mv_analyst_missing_root_is_absent_not_exception(tmp_path):
    report = producers.mv_analyst_candidates(tmp_path / "does-not-exist")
    assert report.producer == producers.MV_ANALYST
    assert report.status == producers.STATUS_ABSENT
    assert report.candidates == []


def test_mv_analyst_empty_done_dir_is_empty(tmp_path):
    empty = tmp_path / "mv-analyst-empty"
    (empty / "state" / "done").mkdir(parents=True)
    # A present-but-empty positions board: the root is complete, it just has
    # nothing to say. A root WITHOUT the board is degraded, tested below.
    (empty / "index").mkdir()
    (empty / "index" / "themes.md").write_text("# synthetic board\n")
    report = producers.mv_analyst_candidates(empty)
    assert report.status == producers.STATUS_EMPTY
    assert report.candidates == []


def test_mv_analyst_malformed_marker_is_skipped_not_a_failure(tmp_path):
    broken = tmp_path / "mv-analyst-broken"
    done = broken / "state" / "done"
    done.mkdir(parents=True)
    (done / "mv903").write_text("2026-02-05T10:00:00+0000")  # valid
    (done / "garbage").write_text("not a marker")  # name rejected
    (done / "mv000").write_text("2026-02-05T10:00:00+0000")  # episode 0 rejected
    (done / "mv904").write_text("not a timestamp")  # content rejected
    (broken / "index").mkdir()
    (broken / "index" / "themes.md").write_text("# synthetic board, no axis blocks\n")
    report = producers.mv_analyst_candidates(broken)
    assert report.status == producers.STATUS_OK
    assert [c.summary for c in report.candidates] == ["MV903 analysis ready"]


def test_mv_analyst_calls_index_yields_open_call_candidates(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    calls = [c for c in report.candidates if c.kind == "open_call"]
    # One overdue, one dated open and one undated open; the Scorecard and
    # Resolved sections are history and yield nothing.
    assert sorted((c.kind, c.summary) for c in calls) == [
        (
            "open_call",
            "Fixture Guest A — Synthetic overdue call — threshold for fixture (was due 2026-02-10)",
        ),
        (
            "open_call",
            "Fixture Guest B — Synthetic upcoming call — threshold for fixture"
            " (resolves 2026-11-15)",
        ),
        (
            "open_call",
            "Fixture Guest C — Synthetic undated call — threshold for fixture",
        ),
    ]
    for candidate in calls:
        assert candidate.source_path.endswith("index/calls.md")


def test_mv_analyst_calls_index_as_of_is_the_made_date_not_the_deadline(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    overdue = next(c for c in report.candidates if "was due" in c.summary)
    # Made 2026-01-02; the 2026-02-10 due date is a deadline, not provenance.
    assert overdue.as_of == "2026-01-02T00:00:00Z"
    upcoming = next(
        c for c in report.candidates if c.kind == "open_call" and "Fixture Guest B" in c.summary
    )
    assert upcoming.as_of == "2026-01-20T00:00:00Z"


def test_mv_analyst_attention_index_yields_one_candidate_per_beat(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    beats = [c for c in report.candidates if c.kind == "attention_beat"]
    assert sorted(c.summary for c in beats) == [
        "lead: Synthetic lead beat",
        "standing: Synthetic standing beat",
        "watch: Synthetic watch beat",
    ]
    for candidate in beats:
        assert candidate.source_path.endswith("index/attention.md")
        assert candidate.as_of  # the view carries no dates, so the file mtime


def test_mv_analyst_analysis_themes_yield_candidates(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    themes = [c for c in report.candidates if c.kind == "episode_themes"]
    assert sorted((c.summary, c.as_of) for c in themes) == [
        ("MV901 themes: inflation-path, long-end-yields", "2026-01-15T00:00:00Z"),
        ("MV902 themes: oil-price-formation", "2026-01-22T00:00:00Z"),
    ]
    for candidate in themes:
        assert candidate.source_path.endswith("-analysis.md")


def test_mv_analyst_themes_board_yields_one_candidate_per_axis(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    board = [c for c in report.candidates if c.kind == "theme_axis"]
    assert sorted(c.summary for c in board) == [
        # An axis block with no rows is a real board state, still one candidate.
        "Gold as reserve asset (gold-reserve-asset): no readable position rows",
        (
            "The inflation path (inflation-path): 1 position(s) — "
            "Fixture Guest B: Inflation is a sticky-services story, not a broad one"
        ),
        (
            "The long end (long-end-yields): 2 position(s) — "
            "Fixture Guest A: Long-end yields move on term premium, not inflation; "
            "Fixture Guest C: The long end is priced for scarcity, not default"
        ),
    ]
    # as_of is the newest date on the block's own rows, not the file's mtime.
    long_end = next(c for c in board if "long-end" in c.summary)
    inflation = next(c for c in board if "inflation-path" in c.summary)
    assert long_end.as_of == "2026-01-22T00:00:00Z"
    assert inflation.as_of == "2026-01-22T00:00:00Z"
    # No date on the gold block, so the board file's mtime is the provenance.
    gold = next(c for c in board if "gold-reserve-asset" in c.summary)
    assert gold.as_of
    for candidate in board:
        assert candidate.source_path.endswith("index/themes.md")
        assert candidate.identity  # the block fingerprint rides in the identity


def test_mv_analyst_changed_board_position_yields_a_changed_candidate(copy_fixtures):
    """A guest's stated position moving on the board moves a candidate, not silence."""
    root = copy_fixtures["mv_analyst_root"]
    board_path = root / "index" / "themes.md"

    def long_end(report):
        return next(
            c for c in report.candidates if c.kind == "theme_axis" and "long-end" in c.summary
        )

    # Two reads of an unchanged board yield identical candidates.
    first = producers.mv_analyst_candidates(root)
    assert producers.mv_analyst_candidates(root).candidates == first.candidates
    before = long_end(first)

    # Same rows, same dates, same guests: only one guest's stated position moves.
    board_path.write_text(
        board_path.read_text(encoding="utf-8").replace(
            "Fixture Guest C | The long end is priced for scarcity, not default",
            "Fixture Guest C | The long end now prices a scarcity bid, stance revised",
        )
    )
    after = long_end(producers.mv_analyst_candidates(root))
    assert after.as_of == before.as_of  # the rows' dates never moved
    assert after.summary != before.summary
    assert after.identity != before.identity
    # The stated position itself is carried, not just a moved fingerprint.
    assert "stance revised" in after.summary
    # The front-matter tags alone say nothing about who stands where; the
    # board is the source that moved.
    report = producers.mv_analyst_candidates(root)
    assert any(c.kind == "episode_themes" for c in report.candidates)


def test_mv_analyst_missing_themes_board_is_degraded_not_a_crash(tmp_path):
    root = tmp_path / "mv-analyst-no-board"
    (root / "state" / "done").mkdir(parents=True)
    (root / "index").mkdir()
    (root / "index" / "calls.md").write_text(
        "## Overdue\n\nNone.\n\n## Open, with a resolution date\n\n"
        "| Resolves by | Guest | Call | Made | Where it stands |\n|---|---|---|---|---|\n"
        "\n## Open, with no resolution date\n\n"
        "| Guest | Call | Made | Where it stands |\n|---|---|---|---|\n"
    )
    report = producers.mv_analyst_candidates(root)
    assert report.status == producers.STATUS_DEGRADED
    assert report.candidates == []
    assert len(report.notes) == 1
    assert "index/themes.md missing" in report.notes[0]


def _change_calls_index(root: Path, old: str, new: str) -> None:
    path = root / "index" / "calls.md"
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1
    path.write_text(text.replace(old, new), encoding="utf-8")


def _call_guests(report: ProducerReport) -> list[str]:
    return [c.source_id.split(" — ")[0] for c in report.candidates if c.kind == "open_call"]


@pytest.mark.parametrize(
    ("heading", "still_read"),
    [
        ("Overdue", ["Fixture Guest B", "Fixture Guest C"]),
        ("Open, with a resolution date", ["Fixture Guest A", "Fixture Guest C"]),
        ("Open, with no resolution date", ["Fixture Guest A", "Fixture Guest B"]),
    ],
)
def test_mv_analyst_renamed_calls_heading_is_degraded_and_keeps_the_other_calls(
    copy_fixtures, heading, still_read
):
    root = copy_fixtures["mv_analyst_root"]
    _change_calls_index(root, f"## {heading}\n", "## Something else\n")
    report = producers.mv_analyst_candidates(root)
    assert report.status == producers.STATUS_DEGRADED
    assert report.notes == (f'index/calls.md has no section "{heading}"',)
    assert _call_guests(report) == still_read


def test_mv_analyst_calls_section_without_its_table_header_is_degraded(copy_fixtures):
    root = copy_fixtures["mv_analyst_root"]
    _change_calls_index(root, "| Resolves by | Guest | Call | Made | Where it stands |\n", "")
    report = producers.mv_analyst_candidates(root)
    assert report.status == producers.STATUS_DEGRADED
    assert report.notes == ('index/calls.md has no table header in "Open, with a resolution date"',)


def test_mv_analyst_missing_board_and_partial_calls_index_give_two_notes(copy_fixtures):
    root = copy_fixtures["mv_analyst_root"]
    (root / "index" / "themes.md").unlink()
    _change_calls_index(root, "## Overdue\n", "## Past due\n")
    report = producers.mv_analyst_candidates(root)
    assert report.status == producers.STATUS_DEGRADED
    assert len(report.notes) == 2
    assert report.notes[0] == 'index/calls.md has no section "Overdue"'
    assert "index/themes.md missing" in report.notes[1]


def test_mv_analyst_missing_calls_index_changes_neither_status_nor_notes(copy_fixtures):
    root = copy_fixtures["mv_analyst_root"]
    (root / "index" / "calls.md").unlink()
    report = producers.mv_analyst_candidates(root)
    assert (report.status, report.notes) == (producers.STATUS_OK, ())
    assert _call_guests(report) == []


def test_mv_analyst_whole_calls_index_is_ok(copy_fixtures):
    report = producers.mv_analyst_candidates(copy_fixtures["mv_analyst_root"])
    assert (report.status, report.notes) == (producers.STATUS_OK, ())
    assert _call_guests(report) == ["Fixture Guest A", "Fixture Guest B", "Fixture Guest C"]


def test_a_partial_calls_index_is_a_sweep_check_that_did_not_run(copy_fixtures):
    root = copy_fixtures["mv_analyst_root"]

    def check():
        reports = [producers.mv_analyst_candidates(root)]
        checks = sweep.producer_checks(reports, {producers.MV_ANALYST: root})
        return next(c for c in checks if c.name == "producer:mv-analyst")

    assert check().status == sweep.OK
    _change_calls_index(root, "## Overdue\n", "## Past due\n")
    assert check().status == sweep.NOT_RUN
    assert check().titled == ('index/calls.md has no section "Overdue"',)


# --- week-ahead --------------------------------------------------------------------------------


def test_week_ahead_open_call_rows_become_candidates(copy_fixtures):
    report = producers.week_ahead_candidates(copy_fixtures["week_ahead_root"])
    assert report.producer == producers.WEEK_AHEAD
    assert report.status == producers.STATUS_OK
    # Two of the four fixture rows are 'open'; the others are resolved.
    assert {c.summary for c in report.candidates} == {
        "Synthetic call A — threshold for fixture",
        "Synthetic call C — also open",
    }
    for candidate in report.candidates:
        assert candidate.kind == "open_call"
        assert candidate.source_path.endswith("calls.md")
        assert candidate.as_of.startswith("2026-")


def test_week_ahead_open_call_as_of_is_the_made_date(copy_fixtures):
    report = producers.week_ahead_candidates(copy_fixtures["week_ahead_root"])
    by_summary = {c.summary: c.as_of for c in report.candidates}
    # Made 2026-01-12 resolves 2026-01-20: provenance is the record's own date,
    # never the future deadline it resolves by.
    assert by_summary["Synthetic call A — threshold for fixture"] == "2026-01-12T00:00:00Z"
    assert by_summary["Synthetic call C — also open"] == "2026-01-14T00:00:00Z"


def test_week_ahead_call_keeps_its_resolve_by_date(copy_fixtures):
    report = producers.week_ahead_candidates(copy_fixtures["week_ahead_root"])
    by_summary = {c.summary: c for c in report.candidates}
    call_a = by_summary["Synthetic call A — threshold for fixture"]
    assert call_a.deadline == "2026-01-20"
    assert call_a.as_of == "2026-01-12T00:00:00Z"  # the deadline is not the provenance
    assert by_summary["Synthetic call C — also open"].deadline == "2026-01-30"
    assert call_a.source_id == "2026-01-12 Synthetic call A — threshold for fixture"


def test_week_ahead_call_with_an_undated_resolve_by_has_no_deadline(copy_fixtures):
    calls = copy_fixtures["week_ahead_root"] / "ledger" / "calls.md"
    calls.write_text(
        calls.read_text(encoding="utf-8").replace(
            "| 2026-01-14 | Synthetic call C — also open | 2026-01-30 |",
            "| 2026-01-14 | Synthetic call C — also open | late Q1 |",
        )
    )
    report = producers.week_ahead_candidates(copy_fixtures["week_ahead_root"])
    by_summary = {c.summary: c for c in report.candidates}
    assert by_summary["Synthetic call C — also open"].deadline is None


def test_week_ahead_beats_become_a_silent_baseline_not_proposals(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    result = _consume_wa(copy_fixtures["week_ahead_root"], conn)
    assert result.reports[1].status == producers.STATUS_OK
    assert result.beats_baselined == 3
    rows = list(conn.execute("SELECT name, weight FROM beat_baseline ORDER BY name"))
    assert [tuple(r) for r in rows] == [
        ("Energy", "standing"),
        ("Rates and the curve", "lead"),
        ("Volatility", "watch"),
    ]
    assert list(conn.execute("SELECT * FROM beats_proposals")) == []
    # A beat is not a finding either: only the two open calls are.
    assert {r[0] for r in conn.execute("SELECT kind FROM findings")} == {"open_call"}


def test_week_ahead_repeat_consume_does_not_duplicate_the_baseline(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    _consume_wa(copy_fixtures["week_ahead_root"], conn)
    again = _consume_wa(copy_fixtures["week_ahead_root"], conn)
    assert again.beats_baselined == 0
    rows = list(conn.execute("SELECT name FROM beat_baseline ORDER BY name"))
    assert [r[0] for r in rows] == ["Energy", "Rates and the curve", "Volatility"]


def test_week_ahead_beat_without_weight_baselines_once_across_two_reads(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    beats_path = copy_fixtures["week_ahead_root"] / "beats.md"
    beats_path.write_text(
        beats_path.read_text(encoding="utf-8") + "\n### Unweighted fixture beat\n"
        "What I care about: a synthetic beat with no Weight line.\n"
    )
    _consume_wa(copy_fixtures["week_ahead_root"], conn)
    _consume_wa(copy_fixtures["week_ahead_root"], conn)
    rows = list(
        conn.execute("SELECT weight FROM beat_baseline WHERE name = 'Unweighted fixture beat'")
    )
    assert [r[0] for r in rows] == [""]


def test_week_ahead_beats_are_read_via_the_reference_reader_not_parsed_locally(copy_fixtures):
    """The beats come from ``scripts/read_beats.py`` output across the boundary.

    The stub reader emits a beat that exists nowhere in ``beats.md``: only a
    hub that consumes the reader's output can return it, and a hub with its
    own parser cannot.
    """
    root = copy_fixtures["week_ahead_root"]
    reader = root / "scripts" / "read_beats.py"
    reader.write_text(
        "import json\n"
        'print(json.dumps({"beats": [{"name": "Reader-side beat",'
        ' "weight_raw": "watch"}], "warnings": []}))\n',
        encoding="utf-8",
    )
    report, beats = producers.week_ahead.read_week_ahead(root)
    assert report.status == producers.STATUS_OK
    assert beats == [("Reader-side beat", "watch")]


def test_week_ahead_reader_warnings_surface_in_the_status_notes(copy_fixtures):
    report = producers.week_ahead_candidates(copy_fixtures["week_ahead_root"])
    assert report.status == producers.STATUS_OK
    # The fixture beats.md duplicates all three names; the reference reader
    # keeps both and warns, and the hub passes the warning through instead of
    # quietly collapsing the collision into one stored row.
    assert sum("duplicate name" in note for note in report.notes) == 3


def test_week_ahead_missing_reader_script_is_degraded_with_no_beats(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    root = copy_fixtures["week_ahead_root"]
    (root / "scripts" / "read_beats.py").unlink()
    result = _consume_wa(root, conn)
    report = result.reports[1]
    assert report.status == producers.STATUS_DEGRADED
    assert report.notes and "reader missing" in report.notes[0]
    # The ledger candidates still ship; only the beats read failed.
    assert {c.summary for c in report.candidates} == {
        "Synthetic call A — threshold for fixture",
        "Synthetic call C — also open",
    }
    assert list(conn.execute("SELECT name FROM beat_baseline")) == []


def test_week_ahead_failing_reader_is_degraded_with_no_beats(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    root = copy_fixtures["week_ahead_root"]
    (root / "scripts" / "read_beats.py").write_text(
        "import sys\nsys.stderr.write('beats: MALFORMED - synthetic failure\\n')\nsys.exit(4)\n",
        encoding="utf-8",
    )
    result = _consume_wa(root, conn)
    report = result.reports[1]
    assert report.status == producers.STATUS_DEGRADED
    assert "beats reader exit 4" in report.notes[0]
    assert "synthetic failure" in report.notes[0]
    assert list(conn.execute("SELECT name FROM beat_baseline")) == []


def test_week_ahead_does_not_write_beats_md(tmp_path):
    """Neither a browse nor a consume writes week-ahead's ``beats.md``."""
    beats_path = WA_TEMPLATE / "beats.md"
    before = beats_path.read_bytes()
    before_mtime = beats_path.stat().st_mtime_ns
    conn = store.connect(":memory:")
    store.migrate(conn)
    try:
        producers.week_ahead_candidates(WA_TEMPLATE)
        producers.consume(
            conn,
            scorer=_flat_score,
            mv_analyst_root=tmp_path / "absent",
            week_ahead_root=WA_TEMPLATE,
            triage_queue_dir=tmp_path / "absent",
        )
    finally:
        conn.close()
    assert beats_path.read_bytes() == before
    assert beats_path.stat().st_mtime_ns == before_mtime


def test_week_ahead_missing_root_is_absent(tmp_path):
    report = producers.week_ahead_candidates(tmp_path / "does-not-exist")
    assert report.status == producers.STATUS_ABSENT
    assert report.candidates == []


def test_week_ahead_root_with_no_ledger_is_empty(tmp_path):
    wa_no_ledger = tmp_path / "week-ahead-empty"
    wa_no_ledger.mkdir()
    report = producers.week_ahead_candidates(wa_no_ledger)
    assert report.status == producers.STATUS_EMPTY
    assert report.candidates == []


# --- triage-queue ------------------------------------------------------------------------------


def test_triage_queue_first_read_returns_every_record(copy_fixtures):
    report = producers.triage_queue_candidates(copy_fixtures["triage_queue_dir"])
    assert report.producer == producers.TRIAGE_QUEUE
    assert report.status == producers.STATUS_OK
    assert len(report.candidates) == 3
    for candidate in report.candidates:
        assert candidate.kind == "triage_record"
        assert candidate.source_path.endswith("primary.jsonl")
        assert candidate.as_of


def test_triage_queue_second_read_without_new_lines_yields_no_repeats(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    first = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert len(first.candidates) == 3
    second = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert second.candidates == []


def test_triage_queue_advances_after_appending_new_lines(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    path = copy_fixtures["triage_queue_dir"] / "primary.jsonl"
    initial = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert len(initial.candidates) == 3
    _write_records(
        path,
        [
            {
                "queued": "2026-02-04T11:00:00+00:00",
                "account": "primary",
                "message_id": "msg-004",
                "sender": "Fixture Sender D",
                "subject": "Synthetic triage record D",
                "source_rule": "fixture-rule-d",
            }
        ],
    )
    after = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert len(after.candidates) == 1
    assert after.candidates[0].summary == "primary — Synthetic triage record D"


def test_triage_queue_partial_final_line_is_read_once_completed(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    path = copy_fixtures["triage_queue_dir"] / "primary.jsonl"
    _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    # Append a record without its newline — the writer is mid-append.
    with open(path, "ab") as fh:
        fh.write(
            json.dumps(
                {
                    "queued": "2026-02-05T09:30:00+00:00",
                    "account": "primary",
                    "message_id": "msg-005",
                    "sender": "Fixture Sender E",
                    "subject": "Synthetic partial record",
                    "source_rule": "fixture-rule-e",
                }
            ).encode()
        )
    mid_append = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert mid_append.candidates == []  # a partial line is never consumed
    # The newline lands; the completed record is read exactly once.
    with open(path, "ab") as fh:
        fh.write(b"\n")
    completed = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert [c.summary for c in completed.candidates] == ["primary — Synthetic partial record"]
    again = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert again.candidates == []


def test_triage_queue_same_size_rotation_yields_new_records(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    path = copy_fixtures["triage_queue_dir"] / "primary.jsonl"
    _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    # Rewrite the file in place to the exact same byte size — a rotation that
    # neither grows nor shrinks the file. Only a content identity catches it.
    size = path.stat().st_size
    line = json.dumps(
        {
            "queued": "2026-03-02T00:00:00+00:00",
            "account": "primary",
            "message_id": "msg-rotated",
            "sender": "Fixture Sender Rotation",
            "subject": "Rotated record",
            "source_rule": None,
        }
    ).encode()
    padding = size - len(line) - 1  # json tolerates trailing spaces on the line
    assert padding >= 0
    path.write_bytes(line + b" " * padding + b"\n")
    assert path.stat().st_size == size
    second = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert [c.summary for c in second.candidates] == ["primary — Rotated record"]


def test_triage_queue_same_size_rewrite_keeping_line_1_yields_changed_records(
    copy_fixtures, fresh_db
):
    """An in-place rewrite that keeps line 1 and the size is still a replacement.

    The first-line hash alone cannot see it — line 1 is untouched — so the
    cursor must also treat a same-size mtime change as a rewrite and restart
    from zero rather than resuming past the changed records.
    """
    conn, _db_path = fresh_db
    path = copy_fixtures["triage_queue_dir"] / "primary.jsonl"
    first = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert len(first.candidates) == 3
    lines = path.read_bytes().splitlines(keepends=True)
    replacement = json.dumps(
        {
            "queued": "2026-02-02T09:30:00+00:00",
            "account": "primary",
            "message_id": "msg-002",
            "sender": "Fixture Sender B",
            "subject": "Rewritten record B",
            "source_rule": "fixture-rule-b",
        }
    ).encode()
    padding = len(lines[1]) - len(replacement) - 1  # trailing spaces keep the size
    assert padding >= 0
    path.write_bytes(lines[0] + replacement + b" " * padding + b"\n" + lines[2])
    assert path.stat().st_size == sum(len(line) for line in lines)
    # Same inode, same size, same first line: force the mtime to move the way
    # any real rewrite does, deterministically rather than at ns resolution.
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    second = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert [c.summary for c in second.candidates] == [
        "primary — Synthetic triage record A",
        "primary — Rewritten record B",
        "primary — Synthetic triage record C",
    ]


def test_triage_queue_never_modifies_the_jsonl_files(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    path = copy_fixtures["triage_queue_dir"] / "primary.jsonl"
    before_bytes = path.read_bytes()
    before_mtime = path.stat().st_mtime_ns
    _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert path.read_bytes() == before_bytes
    assert path.stat().st_mtime_ns == before_mtime


def test_triage_queue_missing_dir_is_absent(tmp_path):
    report = producers.triage_queue_candidates(tmp_path / "does-not-exist")
    assert report.status == producers.STATUS_ABSENT
    assert report.candidates == []


def test_triage_queue_empty_dir_is_empty(tmp_path):
    tq_empty = tmp_path / "triage-queue-empty"
    tq_empty.mkdir()
    report = producers.triage_queue_candidates(tq_empty)
    assert report.status == producers.STATUS_EMPTY
    assert report.candidates == []


def test_triage_queue_reset_when_file_shrinks(copy_fixtures, fresh_db):
    conn, _db_path = fresh_db
    path = copy_fixtures["triage_queue_dir"] / "primary.jsonl"
    _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    # Truncate the file to one line and rewrite — simulates a rolled-over file.
    new_text = (
        json.dumps(
            {
                "queued": "2026-03-01T00:00:00+00:00",
                "account": "primary",
                "message_id": "msg-rollover",
                "sender": "Fixture Sender Rollover",
                "subject": "Rollover record",
                "source_rule": None,
            }
        )
        + "\n"
    )
    path.write_text(new_text)
    second = _consume_tq(copy_fixtures["triage_queue_dir"], conn)
    assert [c.summary for c in second.candidates] == ["primary — Rollover record"]


def test_triage_queue_truncated_during_prefix_scan_replays_before_deadline(
    copy_fixtures, fresh_db, monkeypatch
):
    conn, _db_path = fresh_db
    queue_dir = copy_fixtures["triage_queue_dir"]
    path = queue_dir / "primary.jsonl"
    first = _consume_tq(queue_dir, conn)
    first_line = path.read_bytes().splitlines(keepends=True)[0]
    saved_offset = conn.execute(
        "SELECT last_read_size FROM producer_cursors WHERE source_path = ?", (str(path.resolve()),)
    ).fetchone()[0]
    assert saved_offset > len(first_line)
    original_identity = triage_queue._file_identity

    def truncate_after_stat(fh, stat):
        # Keep the inode and first line; stat still describes the pre-truncation file.
        path.write_bytes(first_line)
        return original_identity(fh, stat)

    monkeypatch.setattr(triage_queue, "_file_identity", truncate_after_stat)

    def deadline_expired(_signum, _frame):
        pytest.fail("queue prefix scan exceeded its deadline after truncation")

    previous_handler = signal.signal(signal.SIGALRM, deadline_expired)
    signal.setitimer(signal.ITIMER_REAL, 2)
    try:
        replay = _consume_tq(queue_dir, conn)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)

    assert [c.summary for c in replay.candidates] == [first.candidates[0].summary]
    assert replay.candidates[0].record_key == first.candidates[0].record_key
    cursor = conn.execute(
        "SELECT last_read_size FROM producer_cursors WHERE source_path = ?", (str(path.resolve()),)
    ).fetchone()
    assert cursor["last_read_size"] == len(first_line)
    assert not conn.in_transaction


# --- session-open integration ------------------------------------------------------------------


def test_status_reports_returns_one_per_producer(copy_fixtures):
    reports = producers.status_reports(
        mv_analyst_root=copy_fixtures["mv_analyst_root"],
        week_ahead_root=copy_fixtures["week_ahead_root"],
        triage_queue_dir=copy_fixtures["triage_queue_dir"],
    )
    assert [r.producer for r in reports] == [
        producers.MV_ANALYST,
        producers.WEEK_AHEAD,
        producers.TRIAGE_QUEUE,
    ]
    assert all(r.status == producers.STATUS_OK for r in reports)


def test_status_reports_handles_all_missing_roots(tmp_path):
    reports = producers.status_reports(
        mv_analyst_root=tmp_path / "nope-mv",
        week_ahead_root=tmp_path / "nope-wa",
        triage_queue_dir=tmp_path / "nope-tq",
    )
    assert [r.status for r in reports] == [
        producers.STATUS_ABSENT,
        producers.STATUS_ABSENT,
        producers.STATUS_ABSENT,
    ]


# --- CLI surface -------------------------------------------------------------------------------


def test_hub_producers_list_prints_every_candidate(copy_fixtures, fresh_db, capsys):
    conn, db_path = fresh_db
    conn.close()
    rc = main(
        [
            "producers",
            "list",
            "--db",
            str(db_path),
            "--mv-analyst-root",
            str(copy_fixtures["mv_analyst_root"]),
            "--week-ahead-root",
            str(copy_fixtures["week_ahead_root"]),
            "--triage-queue-dir",
            str(copy_fixtures["triage_queue_dir"]),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "mv-analyst: ok — 13 candidate(s)" in out
    assert "week-ahead: ok — 2 candidate(s)" in out
    assert "triage-queue: ok — 3 candidate(s)" in out
    assert "MV901 analysis ready" in out
    assert "primary — Synthetic triage record A" in out


def test_hub_producers_list_is_a_browse_that_writes_nothing(copy_fixtures, fresh_db, capsys):
    """Two runs print the same items; no cursor, finding, beat or proposal is written."""
    conn, db_path = fresh_db
    argv = [
        "producers",
        "list",
        "--db",
        str(db_path),
        "--mv-analyst-root",
        str(copy_fixtures["mv_analyst_root"]),
        "--week-ahead-root",
        str(copy_fixtures["week_ahead_root"]),
        "--triage-queue-dir",
        str(copy_fixtures["triage_queue_dir"]),
    ]
    assert main(argv) == 0
    first = capsys.readouterr().out
    assert "triage-queue: ok — 3 candidate(s)" in first
    assert main(argv) == 0
    second = capsys.readouterr().out
    assert second == first
    for table in ("producer_cursors", "findings", "beats_proposals", "beat_baseline"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_hub_producers_list_reports_absent_producers(tmp_path, capsys, fresh_db):
    conn, db_path = fresh_db
    conn.close()
    rc = main(
        [
            "producers",
            "list",
            "--db",
            str(db_path),
            "--mv-analyst-root",
            str(tmp_path / "nope-mv"),
            "--week-ahead-root",
            str(tmp_path / "nope-wa"),
            "--triage-queue-dir",
            str(tmp_path / "nope-tq"),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "mv-analyst: absent" in out
    assert "week-ahead: absent" in out
    assert "triage-queue: absent" in out


# --- helpers -----------------------------------------------------------------------------------


def test_producers_list_arg_defaults_are_the_home_paths():
    """The default roots are the producer home directories; an explicit override wins."""
    import argparse

    from hub.cli import _producers_list_args

    parser = argparse.ArgumentParser()
    _producers_list_args(parser)
    ns = parser.parse_args([])
    # Pin the literal producer data homes, not the module constants: pointing a
    # default back at a ~/code checkout must fail here, not ship.
    assert ns.mv_analyst_root == Path.home() / "mv-analyst"
    assert ns.week_ahead_root == Path.home() / "week-ahead"
    assert ns.triage_queue_dir == Path.home() / "brief" / "investing-triage-queue"
