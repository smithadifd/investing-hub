"""session-open tests. Every store row, pack and token here is synthetic; IC is mocked at the
``hub.ic`` seam (``fetch_contract_docs``), never over the network."""

import hashlib
import json
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub import ic, session_open, store
from hub.cli import main

TOKEN = "ict_SYNTHETIC0test0token0value0000"
ROOT = Path(__file__).resolve().parent.parent


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) - delta).isoformat(timespec="seconds")


def _docs(handoff_stamp="1.7", actions_stamp="1.4", handoff_ok=None, actions_ok=None):
    def doc(key, name, stamp, expected, ok):
        return ic.ContractDoc(
            key=key,
            name=name,
            stamp=stamp,
            expected_stamp=expected,
            stamp_matches=(stamp == expected) if ok is None else ok,
            content="# synthetic\n",
        )

    return [
        doc("handoff_schema", "handoff-schema.md", handoff_stamp, "1.7", handoff_ok),
        doc("advisor_actions", "advisor-actions.md", actions_stamp, "1.4", actions_ok),
    ]


def _tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ic.TOKEN_ENV, TOKEN)
    monkeypatch.delenv(ic.PACK_TOKEN_ENV, raising=False)
    monkeypatch.setenv(ic.BASE_URL_ENV, "http://ic.invalid:8000")
    conn = store.connect(tmp_path / "data" / "hub.db")
    store.migrate(conn)
    conn.close()
    meta = {
        "fetched_at": _iso(timedelta(hours=5)),
        "generated_at": _iso(timedelta(hours=5, minutes=1)),
        "schema_version": "1.7",
        "advisor_actions_version": "1.4",
    }
    (tmp_path / "data" / "ic").mkdir()
    (tmp_path / "data" / "ic" / "pack-meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(ic, "fetch_contract_docs", lambda base, token, timeout=None: _docs())
    return tmp_path


def _run(capsys, *argv):
    assert main(["session-open", *argv]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert TOKEN not in captured.out
    return captured.out


def _sql(root, statement, params=()):
    conn = sqlite3.connect(root / "data" / "hub.db")
    conn.execute(statement, params)
    conn.commit()
    conn.close()


def test_matching_stamps_print_in_sync(env, capsys):
    out = _run(capsys)
    assert "contract: in sync" in out
    assert "WARN" not in out
    assert "pack: fetched" in out and "age 5h" in out
    assert "schema 1.7" in out and "advisor-actions 1.4" in out


def test_stamp_differs_from_pack_version_warns_naming_both(env, capsys, monkeypatch):
    monkeypatch.setattr(
        ic,
        "fetch_contract_docs",
        lambda base, token, timeout=None: _docs(handoff_stamp="1.8", handoff_ok=True),
    )
    out = _run(capsys)
    assert "contract: in sync" not in out
    warn = [ln for ln in out.splitlines() if ln.startswith("WARN contract drift")]
    assert len(warn) == 1
    assert "handoff-schema.md" in warn[0] and "1.8" in warn[0] and "1.7" in warn[0]


def test_stamp_matches_false_warns_naming_both(env, capsys, monkeypatch):
    monkeypatch.setattr(
        ic,
        "fetch_contract_docs",
        lambda base, token, timeout=None: _docs(actions_stamp="1.3"),
    )
    out = _run(capsys)
    warn = [ln for ln in out.splitlines() if ln.startswith("WARN contract drift")]
    assert len(warn) == 1
    assert "advisor-actions.md" in warn[0] and "1.3" in warn[0] and "1.4" in warn[0]
    assert "expected_stamp" in warn[0]


def test_two_mismatching_docs_give_two_warn_lines(env, capsys, monkeypatch):
    monkeypatch.setattr(
        ic,
        "fetch_contract_docs",
        lambda base, token, timeout=None: _docs(handoff_stamp="0.1", actions_stamp="0.2"),
    )
    out = _run(capsys)
    assert len([ln for ln in out.splitlines() if ln.startswith("WARN contract drift")]) == 2


def test_missing_pack_meta_warns(env, capsys):
    (env / "data" / "ic" / "pack-meta.json").unlink()
    out = _run(capsys)
    assert "WARN pack:" in out and "not found" in out
    assert "contract: in sync" in out


def test_unreadable_pack_meta_warns(env, capsys):
    (env / "data" / "ic" / "pack-meta.json").write_text("{not json")
    out = _run(capsys)
    assert "WARN pack:" in out and "not valid JSON" in out


def test_missing_token_warns_without_token(env, capsys, monkeypatch):
    monkeypatch.delenv(ic.TOKEN_ENV)
    out = _run(capsys)
    assert "WARN contract: cannot check drift" in out
    assert ic.TOKEN_ENV in out


def test_ic_unreachable_warns_and_redacts_token(env, capsys, monkeypatch):
    def boom(base, token, timeout=None):
        # An error that (wrongly) carries the token must still not reach the output.
        raise ic.IcError(f"cannot reach IC at {base}: refused with {TOKEN}")

    monkeypatch.setattr(ic, "fetch_contract_docs", boom)
    out = _run(capsys)
    assert "WARN contract: cannot check drift: cannot reach IC" in out
    assert TOKEN not in out and ic.REDACTED in out


def test_the_wake_lines_show_only_where_a_wake_has_run(env, capsys):
    assert "wake" not in _run(capsys)
    _sql(
        env,
        "INSERT INTO wake_starts (source, started_at) VALUES"
        " ('mv-analyst', '2026-03-05T12:00:00+00:00')",
    )
    (env / "data" / "wake.lock").write_text(_iso(timedelta(hours=30)) + "\n")
    lines = _run(capsys).splitlines()
    assert "wake mv-analyst: nothing since the start on 2026-03-05" in lines
    assert "WARN wake job: last ran 1d 6h ago" in lines


def test_missing_store_warns(env, capsys):
    (env / "data" / "hub.db").unlink()
    out = _run(capsys)
    assert "WARN store: database not found" in out
    assert "contract: in sync" in out


def test_store_without_tables_warns_per_section(env, capsys):
    (env / "data" / "hub.db").unlink()
    sqlite3.connect(env / "data" / "hub.db").close()
    out = _run(capsys)
    for name in ("briefs", "ic_writes", "documents"):
        assert f"WARN {name}: store query failed" in out


def test_pending_briefs_and_stale_documents_listed(env, capsys):
    _sql(env, "INSERT INTO briefs (body, status) VALUES (?, 'pending')", ("Pending brief A\nx",))
    _sql(env, "INSERT INTO briefs (body, status) VALUES (?, 'consumed')", ("Done brief B",))
    conn = store.connect(env / "data" / "hub.db")
    for slug in ("old-doc", "fresh-doc"):
        store.insert_document_revision(
            conn, slug=slug, kind="thesis", body="b", source_kind="import", source_ref="r"
        )
    conn.execute(
        "UPDATE document_revisions SET created_at = ? WHERE document_id ="
        " (SELECT id FROM documents WHERE slug = 'old-doc')",
        (_iso(timedelta(days=45)),),
    )
    conn.close()

    out = _run(capsys)
    assert "pending briefs: 1" in out and "Pending brief A" in out and "Done brief B" not in out
    assert "handoffs" not in out
    assert "documents older than 30d: 1" in out
    assert "old-doc" in out and "fresh-doc" not in out


def test_stale_days_flag_moves_the_threshold(env, capsys):
    conn = store.connect(env / "data" / "hub.db")
    store.insert_document_revision(
        conn, slug="mid-doc", kind="thesis", body="b", source_kind="import", source_ref="r"
    )
    conn.execute("UPDATE document_revisions SET created_at = ?", (_iso(timedelta(days=10)),))
    conn.close()
    assert "mid-doc" not in _run(capsys)
    out = _run(capsys, "--stale-days", "5")
    assert "documents older than 5d: 1" in out and "mid-doc" in out


def test_stale_days_from_config(env, capsys):
    conn = store.connect(env / "data" / "hub.db")
    store.insert_document_revision(
        conn, slug="mid-doc", kind="thesis", body="b", source_kind="import", source_ref="r"
    )
    conn.execute("UPDATE document_revisions SET created_at = ?", (_iso(timedelta(days=10)),))
    conn.close()
    (env / "config.yaml").write_text("session_open:\n  stale_days: 5\n")
    assert "mid-doc" in _run(capsys)
    (env / "config.yaml").write_text("session_open:\n  stale_days: soon\n")
    out = _run(capsys)
    assert "WARN config:" in out and "documents older than 30d" in out


def test_unexpected_exception_in_a_section_still_exits_0(env, capsys, monkeypatch):
    def explode(base, token, timeout=None):
        raise RuntimeError(f"boom {TOKEN}")

    monkeypatch.setattr(ic, "fetch_contract_docs", explode)
    out = _run(capsys)
    assert "WARN contract: unexpected RuntimeError" in out
    assert "pending briefs: 0" in out


def test_unexpected_exception_in_store_section_still_exits_0(env, capsys, monkeypatch):
    def explode(conn):
        raise ValueError("boom")

    monkeypatch.setattr(store, "list_documents", explode)
    out = _run(capsys)
    assert "WARN documents: unexpected ValueError" in out
    assert "pending briefs: 0" in out


def test_total_failure_of_the_builder_still_exits_0(env, capsys, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(session_open, "build_block", explode)
    out = _run(capsys)
    assert "WARN session-open failed: RuntimeError" in out


def test_nothing_is_written(env, capsys):
    _sql(env, "INSERT INTO briefs (body) VALUES ('brief')")
    before_tree = _tree(env)
    before_db = (env / "data" / "hub.db").read_bytes()
    _run(capsys)
    assert _tree(env) == before_tree
    assert (env / "data" / "hub.db").read_bytes() == before_db


def test_settings_json_has_one_session_start_hook():
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    entries = settings["hooks"]["SessionStart"]
    commands = [h["command"] for entry in entries for h in entry["hooks"]]
    assert len(entries) == 1 and len(commands) == 1
    assert "hub session-open" in commands[0]
    assert set(settings["hooks"]) == {"SessionStart"}


def test_hook_command_does_not_fail_without_hub(tmp_path):
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0


def test_live_wal_content_is_seen(env, capsys):
    writer = store.connect(env / "data" / "hub.db")  # stays open: its WAL is live
    writer.execute("INSERT INTO briefs (body) VALUES ('Live WAL brief')")
    try:
        assert (env / "data" / "hub.db-wal").exists()
        out = _run(capsys)
    finally:
        writer.close()
    assert "Live WAL brief" in out


def _doc_revised(root, created_at, slug="edge-doc"):
    conn = store.connect(root / "data" / "hub.db")
    store.insert_document_revision(
        conn, slug=slug, kind="thesis", body="b", source_kind="import", source_ref="r"
    )
    conn.execute("UPDATE document_revisions SET created_at = ?", (created_at,))
    conn.close()


def _block(root, now, stale_days=None):
    return session_open.build_block(
        root / "data" / "hub.db",
        stale_days,
        now=now,
        pack_dir=root / "data" / "ic",
        config_path=root / "config.yaml",
    )


NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


def test_wal_without_shm_writes_nothing_next_to_the_database(env, capsys, tmp_path):
    writer = store.connect(env / "data" / "hub.db")  # stays open while the files are copied
    writer.execute("INSERT INTO briefs (body) VALUES ('Crash leftover brief')")
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    try:
        for name in ("hub.db", "hub.db-wal"):
            (crashed / name).write_bytes((env / "data" / name).read_bytes())
    finally:
        writer.close()
    assert sorted(p.name for p in crashed.iterdir()) == ["hub.db", "hub.db-wal"]
    before = _tree(crashed)
    out = _run(capsys, "--db", str(crashed / "hub.db"))
    assert sorted(p.name for p in crashed.iterdir()) == ["hub.db", "hub.db-wal"]
    assert _tree(crashed) == before
    assert "Crash leftover brief" in out


def test_undecodable_config_is_one_warning_and_the_block_still_prints(env, capsys):
    (env / "config.yaml").write_bytes(b"\xff\xfe\x00bad")
    out = _run(capsys)
    warns = [ln for ln in out.splitlines() if ln.startswith("WARN config:")]
    assert len(warns) == 1 and "cannot be decoded" in warns[0]
    assert "pack: fetched" in out and "contract: in sync" in out
    assert "pending briefs: 0" in out and "documents older than 30d: 0" in out


@pytest.mark.parametrize(
    ("text", "reason"),
    [("note: 2026-13-45\n", " (bad value at note)"), ("note: [\n", "")],
    ids=["bad value", "syntax"],
)
def test_the_warning_for_a_config_that_cannot_be_decoded(tmp_path, text, reason):
    config = tmp_path / "config.yaml"
    config.write_text(text)
    assert session_open.resolve_stale_days(None, config) == (
        30,
        f"{config} cannot be decoded{reason}; ignoring session_open.stale_days and using 30",
    )
    assert session_open.resolve_pack_warn_hours(config) == (
        24,
        f"{config} cannot be decoded{reason}; ignoring session_open.pack_warn_hours and using 24",
    )


def test_without_a_config_the_defaults_come_without_a_warning(tmp_path):
    absent = tmp_path / "config.yaml"
    assert session_open.resolve_stale_days(None, absent) == (30, "")
    assert session_open.resolve_pack_warn_hours(absent) == (24, "")


def test_final_redaction_removes_a_token_carried_by_the_pack_metadata(env, capsys):
    meta_path = env / "data" / "ic" / "pack-meta.json"
    meta = json.loads(meta_path.read_text())
    meta["generated_at"] = f"leak-{TOKEN}"  # printed raw by the pack section
    meta_path.write_text(json.dumps(meta))
    out = _run(capsys)  # _run asserts the token is absent
    assert f"generated leak-{ic.REDACTED}" in out


def test_document_exactly_at_the_threshold_is_not_stale(env):
    _doc_revised(env, (NOW - timedelta(days=30)).isoformat())
    assert "documents older than 30d: 0" in _block(env, NOW)


def test_document_a_second_past_the_threshold_is_stale(env):
    _doc_revised(env, (NOW - timedelta(days=30, seconds=1)).isoformat())
    assert "documents older than 30d: 1" in _block(env, NOW)


def test_fractional_day_past_the_threshold_is_stale(env):
    _doc_revised(env, (NOW - timedelta(days=30, hours=23)).isoformat())
    block = _block(env, NOW)
    assert "documents older than 30d: 1" in block and "edge-doc" in block


def test_negative_configured_stale_days_is_refused_with_a_warning(env):
    (env / "config.yaml").write_text("session_open:\n  stale_days: -1\n")
    block = _block(env, NOW)
    assert "WARN config:" in block and "documents older than 30d" in block


def test_negative_stale_days_flag_is_refused(env, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["session-open", "--stale-days", "-1"])
    assert exc.value.code == 2
    assert "non-negative" in capsys.readouterr().err


def test_naive_timestamps_are_read_as_utc(env):
    _doc_revised(env, "2026-01-01 00:00:00")
    block = _block(env, NOW)
    assert "documents older than 30d: 1" in block and "edge-doc" in block
    assert "WARN documents" not in block


def test_pack_age_over_a_day_shows_days_and_hours(env):
    meta_path = env / "data" / "ic" / "pack-meta.json"
    meta = json.loads(meta_path.read_text())
    meta["fetched_at"] = (NOW - timedelta(days=2, hours=3, minutes=7)).isoformat()
    meta_path.write_text(json.dumps(meta))
    assert "age 2d 3h)" in _block(env, NOW)


def test_only_pending_briefs_are_listed(env, capsys):
    for status in ("pending", "accepted", "consumed"):
        _sql(
            env,
            "INSERT INTO briefs (body, status) VALUES (?, ?)",
            (f"Brief is {status}", status),
        )
    out = _run(capsys)
    assert "pending briefs: 1" in out
    assert "Brief is pending" in out
    assert "Brief is accepted" not in out and "Brief is consumed" not in out


def test_the_ic_fetch_uses_a_five_second_timeout(env, capsys, monkeypatch):
    seen = []

    def record(base, token, timeout=None):
        seen.append(timeout)
        return _docs()

    monkeypatch.setattr(ic, "fetch_contract_docs", record)
    _run(capsys)
    assert seen == [5.0]


def test_wal_copy_is_read_for_a_path_with_space_hash_and_question_mark(env, capsys, tmp_path):
    odd = tmp_path / "odd dir #1 ?x"
    odd.mkdir()
    db = odd / "my hub #2 ?.db"
    writer = store.connect(db)  # stays open: its WAL is live
    store.migrate(writer)
    writer.execute("INSERT INTO briefs (body) VALUES ('Odd path WAL brief')")
    try:
        assert db.with_name(db.name + "-wal").exists()
        out = _run(capsys, "--db", str(db))
    finally:
        writer.close()
    assert "Odd path WAL brief" in out


def test_no_wal_store_is_read_for_a_path_with_space_hash_and_question_mark(env, capsys, tmp_path):
    odd = tmp_path / "odd dir #1 ?x"
    odd.mkdir()
    db = odd / "my hub #2 ?.db"
    conn = store.connect(db)
    store.migrate(conn)
    conn.execute("INSERT INTO briefs (body) VALUES ('Odd path plain brief')")
    conn.close()
    assert not db.with_name(db.name + "-wal").exists()
    out = _run(capsys, "--db", str(db))
    assert "Odd path plain brief" in out


# --- levels from before a split ------------------------------------------------------------


def _levels_run(root, *symbols, notes=0, marked=0):
    """Two runs, the last at NOW, for these (result, last good check) pairs, and open notes."""
    _sql(root, "INSERT INTO level_check_runs (started_at) VALUES (?)", ("2026-05-01T12:00:00Z",))
    _sql(root, "INSERT INTO level_check_runs (started_at) VALUES (?)", (NOW.isoformat(),))
    row = (
        "INSERT INTO level_check_symbols (symbol, last_run, result, reason, last_asked, last_good)"
        " VALUES (?, ?, ?, ?, ?, ?)"
    )
    # Of an earlier run only: it counts for nothing.
    _sql(root, row, ("OLDSYM", 1, "not-checked", "Hidden reason", NOW.isoformat(), None))
    for n, (result, good) in enumerate(symbols):
        reason = "Hidden reason" if result == "not-checked" else None
        last_good = None if good is None else (NOW - good).isoformat()
        _sql(root, row, (f"SYM{n}", 2, result, reason, NOW.isoformat(), last_good))
    for n in range(notes + marked):
        _sql(
            root,
            "INSERT INTO level_notes (kind, key_scheme, item_key, level, split_date, split_ratio,"
            " symbol, stood_since, ratio_remark, pack_ts, created_at, missing_from)"
            " VALUES ('watchlist_item', 'id', ?, '{}', '2026-05-20', '2-for-1', 'SYM0',"
            " '2026-05-01', 0, 'then', 'then', ?)",
            (str(n), "later" if n >= notes else None),
        )


def _levels_lines(root):
    return [line for line in _block(root, NOW).splitlines() if "levels" in line]


FRESH, AGED = timedelta(hours=1), timedelta(days=14, minutes=1)
NONE_KNOWN = "levels: none known to be from before a split; last run 2026-06-01"
OVERDUE = "; a check is over 14 days old or missing (run hub levels --check)"


def _counts(notes, unchecked):
    return (
        f"levels: {notes} may be from before a split, {unchecked} symbols not checked in the last"
        " run on 2026-06-01 (run hub levels --stale)"
    )


@pytest.mark.parametrize(
    ("symbols", "notes", "line"),
    [
        ([], 0, NONE_KNOWN),
        ([("good", FRESH)], 0, NONE_KNOWN),
        ([("good", FRESH)], 2, _counts(2, 0)),
        ([("good", FRESH), ("not-checked", FRESH), ("not-asked", FRESH)], 0, _counts(0, 2)),
        ([("good", FRESH), ("not-checked", FRESH)], 1, _counts(1, 1)),
        ([("not-checked", None)], 0, f"WARN {_counts(0, 1)}{OVERDUE}"),
        ([("good", FRESH), ("not-asked", AGED)], 1, f"WARN {_counts(1, 1)}{OVERDUE}"),
        ([("not-checked", timedelta(days=14))], 0, _counts(0, 1)),
        ([("good", AGED)], 0, f"WARN {NONE_KNOWN}{OVERDUE}"),
    ],
)
def test_the_levels_line(env, symbols, notes, line):
    _levels_run(env, *symbols, notes=notes, marked=1)
    before = _tree(env)
    assert _levels_lines(env) == [line]
    assert _tree(env) == before


def test_the_levels_line_before_any_check(env):
    assert _levels_lines(env) == ["levels: never checked for splits (run hub levels --check)"]


def test_a_store_without_the_tables_has_no_levels_line(env):
    (env / "data" / "hub.db").unlink()
    conn = store.connect(env / "data" / "hub.db")
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 17])
    conn.close()
    assert _levels_lines(env) == []


# --- what is owed ---------------------------------------------------------------------------


def _owed_item(root, ident, ask_on, asks=0):
    _sql(
        root,
        "INSERT INTO owed_items (kind, key_scheme, item_key, definition, name, pack_ts, opened_at,"
        " ask_on, asks, cannot_at, cannot_reason) VALUES ('trigger', 'id', ?, ?, 'Hidden name',"
        " 'then', 'then', ?, ?, 'then', 'Hidden reason')",
        (str(ident), '{"rule": "Hidden rule"}', ask_on, asks),
    )


def test_the_owed_line_holds_counts_only_and_writes_nothing(env):
    for ident, (ask_on, asks) in enumerate(
        [("2026-06-01", 0), ("2026-06-02", 0), ("2026-05-01", 3)]
    ):
        _owed_item(env, ident, ask_on, asks)
    before = _tree(env)
    block = _block(env, NOW)
    assert [line for line in block.splitlines() if "owed" in line] == [
        "owed: 3 open, 1 due, 1 quiet, 0 packs not read (run hub owed ask)"
    ]
    assert "Hidden" not in block and _tree(env) == before


def test_a_store_without_the_owed_tables_has_no_owed_line(env):
    (env / "data" / "hub.db").unlink()
    conn = store.connect(env / "data" / "hub.db")
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 18])
    conn.close()
    block = _block(env, NOW)
    assert "owed" not in block and "levels: never checked" in block


# --- pack staleness and the scheduled token ------------------------------------------------


def _set_meta(root, **stamps):
    meta_path = root / "data" / "ic" / "pack-meta.json"
    meta = json.loads(meta_path.read_text())
    meta.update(stamps)
    meta_path.write_text(json.dumps(meta))


def test_pack_older_than_a_day_warns_by_default(env, capsys):
    _set_meta(env, fetched_at=_iso(timedelta(hours=25)), generated_at=_iso(timedelta(hours=25)))
    out = _run(capsys)
    warns = [ln for ln in out.splitlines() if ln.startswith("WARN pack: older than")]
    assert warns == ["WARN pack: older than 24h (age 1d 1h); run `hub ic pull`"]


def test_pack_just_under_a_day_does_not_warn(env, capsys):
    _set_meta(env, fetched_at=_iso(timedelta(hours=23)), generated_at=_iso(timedelta(hours=23)))
    assert "WARN pack" not in _run(capsys)


def test_an_old_generated_at_warns_even_when_fetched_recently(env, capsys):
    _set_meta(env, generated_at=_iso(timedelta(hours=30)))
    assert "WARN pack: older than 24h" in _run(capsys)


def test_pack_warn_hours_from_config(env, capsys):
    (env / "config.yaml").write_text("session_open:\n  pack_warn_hours: 4\n")
    assert "WARN pack: older than 4h (age 5h" in _run(capsys)


@pytest.mark.parametrize("value", ["0", "-3", "true", "'6'", "1e9"])
def test_unusable_pack_warn_hours_falls_back_with_a_warning(env, capsys, value):
    (env / "config.yaml").write_text(f"session_open:\n  pack_warn_hours: {value}\n")
    out = _run(capsys)
    assert "pack_warn_hours" in out and "using 24" in out
    assert "WARN pack: older than" not in out


def test_pack_age_unknown_warns(env, capsys):
    meta_path = env / "data" / "ic" / "pack-meta.json"
    meta = json.loads(meta_path.read_text())
    del meta["generated_at"]
    meta_path.write_text(json.dumps(meta))
    assert "WARN pack: age unknown" in _run(capsys)


def test_scheduled_token_in_the_session_warns_and_is_redacted(env, capsys, monkeypatch):
    pack_token = "ict_SYNTHETIC0pack0read0only0000"
    monkeypatch.setenv(ic.PACK_TOKEN_ENV, pack_token)
    _set_meta(env, generated_at=f"leak-{pack_token}")
    out = _run(capsys)
    assert f"WARN env: {ic.PACK_TOKEN_ENV} is set in this session" in out
    assert pack_token not in out
