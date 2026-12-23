"""Sending the daily read once, through the operator's own sender (``hub read send``).

Every pack, document, board and address here is synthetic. The sender is a stub script in a
temporary directory that logs what it was handed; no mail is sent and no model is called.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from hub import ic, observations, read, read_send, session_open, store, sweep
from hub.cli import main

FIXTURES = Path(__file__).parent / "fixtures"
PACK_FIXTURE = FIXTURES / "pack" / "pack-1.7-read-synthetic.json"
PRODUCER_FIXTURES = FIXTURES / "producers"
DAY1, DAY2 = date(2026, 3, 4), date(2026, 3, 5)
NOW1 = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
NOW2 = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
MODEL = "claude-test-model"
DESTINATION = "reader@example.com"
CORRECTED = "corrected@example.com"
RETRY = "`hub read send --date 2026-03-05`"
SUBJECT = "Daily read [hub-read] 2026-03-05"

MAPPED_VIEW = """### Synthetic long-end view
Id: synthetic-long-end
Weight: lead
Watching: ZZHELD
Beats: long-end-yields
Claim: A synthetic claim that the long end moves on term premium.
"""

OLD_POSITION = "Long-end yields move on term premium, not inflation"
NEW_POSITION = "Long-end yields move on inflation, not term premium"


# --- a real read to send ------------------------------------------------------------------------


@pytest.fixture
def roots(tmp_path):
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
    conn = store.connect(tmp_path / "data" / "hub.db")
    store.migrate(conn)
    yield conn
    conn.close()


def _pack(now: datetime, *, events: list | None = None, firings: list | None = None) -> dict:
    pack = json.loads(PACK_FIXTURE.read_text(encoding="utf-8"))
    pack["generated_at"] = (now - timedelta(hours=1)).isoformat()
    for alert in pack["active_alerts"]:
        alert["last_checked_at"] = (now - timedelta(hours=1, minutes=5)).isoformat()
        alert["status"] = "armed"
    if events is not None:
        pack["upcoming_events"] = events
    if firings is not None:
        pack["recent_triggers"] = firings
    return pack


def _quiet_pack(now: datetime) -> dict:
    pack = _pack(now, events=[], firings=[])
    pack["triggers"] = [t for t in pack["triggers"] if t["signal"] == "armed"]
    return pack


def _sweep(conn, tmp_path, roots, on, now, pack):
    pack_dir = tmp_path / "data" / "ic"

    def cache() -> None:
        ic.store_cached_pack(pack, pack_dir, now=now - timedelta(minutes=30))

    observations.record_generation(conn, pack, write_cache=cache)
    return sweep.run_sweep(
        conn, on=on, dry_run=False, pack_dir=pack_dir, now=now, pack_warn_hours=24, **roots
    )


def _answer(prompt: str) -> str:
    numbers = re.findall(r"^F(\d+) \[", prompt, re.M)
    return "".join(
        f"F{n} meaning: Synthetic meaning {n}.\nF{n} question: Synthetic question {n}?\n"
        for n in numbers
    )


def _write(conn, tmp_path, *, drafter=None):
    return read.write_read(
        conn,
        on=DAY2,
        model=MODEL,
        out_dir=tmp_path / "out" / "reads",
        drafter=drafter or (lambda prompt, model: _answer(prompt)),
        now=NOW2 + timedelta(minutes=10),
    )


def _active_read(conn, tmp_path, roots):
    """Day one is the baseline; day two moves a mapped theme axis: a page with five findings."""
    store.insert_document_revision(
        conn,
        slug="synthetic-thesis",
        kind="thesis",
        body=MAPPED_VIEW,
        source_kind="session",
        source_ref="synthetic",
    )
    _sweep(conn, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    board = roots["mv_analyst_root"] / "index" / "themes.md"
    board.write_text(
        board.read_text(encoding="utf-8").replace(OLD_POSITION, NEW_POSITION), encoding="utf-8"
    )
    _sweep(conn, tmp_path, roots, DAY2, NOW2, _pack(NOW2))
    outcome = _write(conn, tmp_path)
    assert outcome.path is not None and outcome.queued == 5
    return outcome


@pytest.fixture
def page(db, tmp_path, roots):
    return _active_read(db, tmp_path, roots)


# --- the stub sender ----------------------------------------------------------------------------

STUB = """
import hashlib, json, os, sys, time
from pathlib import Path

here = Path(__file__).parent
mode = (here / "mode").read_text(encoding="utf-8").strip()
data = Path(sys.argv[sys.argv.index("--file") + 1]).read_bytes()
entry = {
    "argv": sys.argv[1:],
    "subject": os.environ.get("HUB_LETTER_SUBJECT"),
    "recipient": os.environ.get("HUB_LETTER_RECIPIENT"),
    "delivery_id": os.environ.get("HUB_READ_DELIVERY_ID"),
    "ic_token": os.environ.get("IC_API_TOKEN"),
    "sha256": hashlib.sha256(data).hexdigest(),
    "text": data.decode("utf-8"),
    "mode": mode,
}
with open(here / "calls.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
if mode == "fail":
    sys.stderr.write("synthetic refusal\\n")
    sys.exit(3)
if mode == "sleep":
    time.sleep(10)
if mode == "kill":
    os.kill(os.getpid(), 9)
"""


class Sender:
    """A stub sender in its own directory: ``mode`` says what it does, ``calls`` what it got."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        (root / "stub.py").write_text(STUB, encoding="utf-8")
        self.command = root / "send-read"
        self.command.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{root / "stub.py"}" "$@"\n', encoding="utf-8"
        )
        self.command.chmod(0o755)
        self.mode = "ok"

    @property
    def mode(self) -> str:
        return (self.root / "mode").read_text(encoding="utf-8")

    @mode.setter
    def mode(self, value: str) -> None:
        (self.root / "mode").write_text(value, encoding="utf-8")

    def calls(self) -> list[dict]:
        log = self.root / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def sender(tmp_path):
    return Sender(tmp_path / "sender")


def _config(sender: Sender | None, destination: str | None = DESTINATION, **kw):
    command = str(sender.command) if sender is not None else None
    return read_send.SendConfig(command=command, destination=destination, **kw)


ENV = {"PATH": os.environ.get("PATH", "")}


def _send(db, tmp_path, config, *, environ=None, timeout_s=30.0, move=False):
    return read_send.send(
        db,
        on=DAY2,
        out_dir=tmp_path / "out" / "reads",
        config=config,
        environ=ENV if environ is None else environ,
        timeout_s=timeout_s,
        to_configured_destination=move,
    )


def _row(db) -> sqlite3.Row | None:
    return read_send.delivery(db, DAY2)


def _statuses(db) -> list[str]:
    return sorted(
        r[0] for r in db.execute("SELECT status FROM findings WHERE source_identity = 'read'")
    )


def _frozen_dir(tmp_path) -> Path:
    return tmp_path / "out" / "reads" / read_send.FROZEN_DIR


# --- the seam and the destination refuse before anything happens --------------------------------


def test_an_unset_seam_refuses_and_marks_nothing_sent(db, tmp_path, page):
    with pytest.raises(read_send.SendError, match="HUB_READ_SEND_CMD is unset"):
        _send(db, tmp_path, _config(None))
    assert _row(db) is None
    assert not _frozen_dir(tmp_path).exists()
    assert _statuses(db) == ["queued"] * 5


def test_a_missing_destination_refuses_before_anything_is_frozen_or_sent(
    db, tmp_path, page, sender
):
    with pytest.raises(read_send.SendError, match="no destination"):
        _send(db, tmp_path, _config(sender, destination=None))
    assert _row(db) is None
    assert not _frozen_dir(tmp_path).exists()
    assert sender.calls() == []
    assert _statuses(db) == ["queued"] * 5


@pytest.mark.parametrize(
    "value",
    [
        "reader@example.com, other@example.com",
        "reader@example.com;other@example.com",
        "reader@example.com other@example.com",
        "Reader <reader@example.com>",
        " reader@example.com",
        "reader@example.com\n",
        "reader@example",
        "reader",
        "@example.com",
    ],
)
def test_a_destination_must_be_exactly_one_address(db, tmp_path, page, sender, value):
    with pytest.raises(read_send.SendError, match="not one address"):
        _send(db, tmp_path, _config(sender, destination=value))
    assert _row(db) is None and sender.calls() == []


def test_one_plain_address_is_accepted():
    assert read_send.check_destination("reader.name+hub@mail.example.com")


# --- one send -----------------------------------------------------------------------------------


def test_a_send_hands_over_the_frozen_page_once_and_marks_its_findings_read(
    db, tmp_path, page, sender
):
    result = _send(db, tmp_path, _config(sender))
    assert result.status == read_send.SENT and result.exit_code == 0
    row = _row(db)
    assert row["status"] == read_send.SENT and row["attempts"] == 1 and row["sent_at"]
    data = page.path.read_bytes()
    assert row["sha256"] == hashlib.sha256(data).hexdigest() and row["byte_count"] == len(data)
    frozen = Path(row["frozen_path"])
    assert frozen.parent == _frozen_dir(tmp_path).resolve()
    assert frozen.read_bytes() == data
    [call] = sender.calls()
    assert call["argv"] == ["--file", str(frozen)]
    assert call["sha256"] == row["sha256"]
    assert call["recipient"] == DESTINATION
    assert call["delivery_id"] == row["delivery_id"] == result.delivery_id
    assert _statuses(db) == ["read"] * 5 and result.moved == 5 == row["findings_moved"]
    again = _send(db, tmp_path, _config(sender))
    assert again.status == "already-sent" and again.exit_code == 0
    assert len(sender.calls()) == 1


def test_the_frozen_findings_carry_the_identity_each_was_queued_with(db, tmp_path, page, sender):
    _send(db, tmp_path, _config(sender))
    frozen = json.loads(_row(db)["findings"])
    queued = {f.key: f.identity for f in page.plan.eligible}
    assert {(f["kind"], f["subject_key"]): f["evidence_identity"] for f in frozen} == queued


def test_the_subject_holds_only_the_label_the_tag_and_the_date(db, tmp_path, page, sender):
    text = page.path.read_text(encoding="utf-8")
    assert "ZZHELD" in text and "theme_vs_thesis" in text, "the read is full of symbols"
    _send(db, tmp_path, _config(sender))
    [call] = sender.calls()
    assert call["subject"] == SUBJECT == _row(db)["subject"]
    for finding in page.plan.eligible:
        assert finding.subject not in call["subject"]
    assert "ZZHELD" not in call["subject"]


def test_a_configured_label_and_tag_make_the_subject(db, tmp_path, page, sender):
    _send(db, tmp_path, _config(sender, label="Morning page", tag="[hub-read-test]"))
    assert sender.calls()[0]["subject"] == "Morning page [hub-read-test] 2026-03-05"


@pytest.mark.parametrize(
    ("label", "tag"),
    [
        ("Daily read\nBcc: other@example.com", "[hub-read]"),
        ("", "[hub-read]"),
        (" Daily read", "[hub-read]"),
        ("Daily read", "hub-read"),
        ("Daily read", "[Hub-Read]"),
        ("Daily read", "[hub read]"),
    ],
)
def test_a_label_or_tag_outside_the_grammar_refuses(db, tmp_path, page, sender, label, tag):
    with pytest.raises(read_send.SendError, match="refusing to send"):
        _send(db, tmp_path, _config(sender, label=label, tag=tag))
    assert _row(db) is None and sender.calls() == []


def test_an_inherited_subject_or_recipient_never_wins(db, tmp_path, page, sender):
    environ = {
        **ENV,
        "HUB_LETTER_SUBJECT": "Inherited subject naming ZZHELD",
        "HUB_LETTER_RECIPIENT": "someone-else@example.com",
        "HUB_READ_DELIVERY_ID": "inherited-id",
        ic.TOKEN_ENV: "synthetic-token-value",
    }
    _send(db, tmp_path, _config(sender), environ=environ)
    [call] = sender.calls()
    assert call["subject"] == SUBJECT
    assert call["recipient"] == DESTINATION
    assert call["delivery_id"] == _row(db)["delivery_id"]
    assert call["ic_token"] is None, "the IC token is never handed to a sender"


def test_the_only_process_started_is_the_seam(db, tmp_path, page, sender, monkeypatch):
    started = []
    real = subprocess.Popen

    def recording(argv, *args, **kwargs):
        assert kwargs.get("shell", False) is False, "the sender must run without a shell"
        started.append(list(argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(read_send.subprocess, "Popen", recording)
    monkeypatch.setattr(read, "claude_drafter", lambda *a, **k: pytest.fail("model called"))
    _send(db, tmp_path, _config(sender))
    assert started == [[str(sender.command), "--file", _row(db)["frozen_path"]]]


# --- failed: retried, with the frozen bytes -----------------------------------------------------


def test_a_failing_sender_leaves_the_read_failed_and_the_next_run_sends_it_once(
    db, tmp_path, page, sender
):
    sender.mode = "fail"
    result = _send(db, tmp_path, _config(sender))
    assert result.status == read_send.FAILED and result.exit_code == 1
    assert "exited 3: synthetic refusal" in result.lines[-1]
    assert RETRY in result.lines[-1] and "next run" not in result.lines[-1]
    row = _row(db)
    assert row["status"] == read_send.FAILED and row["sent_at"] is None
    assert _statuses(db) == ["queued"] * 5, "a failed send moves no finding"
    sender.mode = "ok"
    retry = _send(db, tmp_path, _config(sender))
    assert retry.status == read_send.SENT
    assert _row(db)["attempts"] == 2
    first, second = sender.calls()
    assert first["delivery_id"] == second["delivery_id"] == row["delivery_id"]
    assert second["sha256"] == first["sha256"] == row["sha256"]
    assert _statuses(db) == ["read"] * 5
    assert _send(db, tmp_path, _config(sender)).status == "already-sent"
    assert len(sender.calls()) == 2


def test_a_retry_after_a_failure_sends_the_frozen_bytes_not_a_page_composed_again(
    db, tmp_path, page, sender
):
    frozen_text = page.path.read_text(encoding="utf-8")
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    again = _write(db, tmp_path, drafter=lambda prompt, model: "")
    assert again.text != frozen_text, "the page was composed again with other drafted lines"
    sender.mode = "ok"
    retry = _send(db, tmp_path, _config(sender))
    assert retry.status == read_send.SENT
    assert any("no longer matches frozen read" in line for line in retry.lines)
    second = sender.calls()[-1]
    assert second["text"] == frozen_text
    assert second["sha256"] == _row(db)["sha256"]


def test_a_sender_that_cannot_start_is_failed_and_retryable(db, tmp_path, page, sender):
    missing = read_send.SendConfig(
        command=str(tmp_path / "no-such-sender"), destination=DESTINATION
    )
    result = _send(db, tmp_path, missing)
    assert result.status == read_send.FAILED and "could not start" in result.lines[-1]
    assert _send(db, tmp_path, _config(sender)).status == read_send.SENT
    assert len(sender.calls()) == 1


def test_an_executable_without_a_shebang_is_failed_and_retries_the_frozen_bytes(
    db, tmp_path, page, sender
):
    executable = sender.command.read_bytes()
    sender.command.write_text("exit 0\n", encoding="utf-8")
    original = page.path.read_bytes()
    result = _send(db, tmp_path, _config(sender))
    assert result.status == read_send.FAILED
    assert _row(db)["status"] == read_send.FAILED and _row(db)["sent_at"] is None
    assert sender.calls() == [] and _statuses(db) == ["queued"] * 5
    sender.command.write_bytes(executable)
    page.path.write_text("A newly composed synthetic page\n", encoding="utf-8")
    retry = _send(db, tmp_path, _config(sender))
    assert retry.status == read_send.SENT and _row(db)["attempts"] == 2
    assert sender.calls()[0]["text"].encode("utf-8") == original
    assert _send(db, tmp_path, _config(sender)).status == "already-sent"
    assert len(sender.calls()) == 1


def test_a_retry_moves_only_frozen_findings_still_queued(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    entry = json.loads(_row(db)["findings"])[0]
    store.set_finding_status(
        db, entry["id"], "read", delivered_evidence_identity=entry["evidence_identity"]
    )
    assert _statuses(db) == ["queued"] * 4 + ["read"]
    sender.mode = "ok"
    retry = _send(db, tmp_path, _config(sender))
    assert retry.status == read_send.SENT and _row(db)["status"] == read_send.SENT
    assert retry.moved == _row(db)["findings_moved"] == 4
    assert "4 finding(s) marked read" in retry.lines[-1]
    assert _statuses(db) == ["read"] * 5


def test_a_retry_does_not_deliver_a_newer_queued_evidence_revision(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    entry = json.loads(_row(db)["findings"])[0]
    finding = db.execute("SELECT * FROM findings WHERE id = ?", (entry["id"],)).fetchone()
    newer_identity = "synthetic-newer-evidence"
    assert newer_identity != entry["evidence_identity"]
    store.record_finding(
        db,
        kind=finding["kind"],
        subject=finding["subject"],
        subject_key=finding["subject_key"],
        source_identity=finding["source_identity"],
        score=finding["score"],
        evidence={"synthetic_revision": 2},
        evidence_identity=newer_identity,
    )
    store.queue_finding(db, entry["id"], evidence_identity=newer_identity)
    sender.mode = "ok"
    retry = _send(db, tmp_path, _config(sender))
    assert retry.status == read_send.SENT and _row(db)["status"] == read_send.SENT
    current = db.execute("SELECT * FROM findings WHERE id = ?", (entry["id"],)).fetchone()
    assert current["status"] == "queued"
    assert current["evidence_identity"] == current["queued_evidence_identity"] == newer_identity
    assert retry.moved == _row(db)["findings_moved"] == 4
    assert _statuses(db) == ["queued"] + ["read"] * 4


def test_a_frozen_file_changed_after_the_retry_claim_refuses_the_hand_off(
    db, tmp_path, page, sender, monkeypatch
):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    real = read_send._claim_retry

    def claim_then_change(*args, **kwargs):
        row = real(*args, **kwargs)
        Path(row["frozen_path"]).write_text("Changed after the claim\n", encoding="utf-8")
        return row

    monkeypatch.setattr(read_send, "_claim_retry", claim_then_change)
    sender.mode = "ok"
    with pytest.raises(read_send.SendError, match="no longer matches its sha256"):
        _send(db, tmp_path, _config(sender))
    assert len(sender.calls()) == 1, "the retry never handed the changed frozen file to the sender"
    assert _row(db)["status"] == read_send.PENDING and _row(db)["sent_at"] is None
    assert _statuses(db) == ["queued"] * 5


def test_a_frozen_file_changed_after_a_failure_refuses_the_retry(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    frozen = Path(_row(db)["frozen_path"])
    frozen.write_text("A synthetic page that was never recorded\n", encoding="utf-8")
    sender.mode = "ok"
    with pytest.raises(read_send.SendError, match="no longer matches its sha256"):
        _send(db, tmp_path, _config(sender))
    assert _row(db)["status"] == read_send.FAILED and len(sender.calls()) == 1


def test_a_frozen_file_gone_after_a_failure_refuses_the_retry(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    Path(_row(db)["frozen_path"]).unlink()
    sender.mode = "ok"
    with pytest.raises(read_send.SendError, match="cannot be read"):
        _send(db, tmp_path, _config(sender))
    assert _row(db)["status"] == read_send.FAILED and len(sender.calls()) == 1


def test_a_second_run_freezing_the_same_date_refuses_and_sends_nothing(
    db, tmp_path, page, sender, monkeypatch
):
    real = read_send.recorded_page
    other_result: list[read_send.Result] = []

    def raced(conn, on, out_dir):
        found = real(conn, on, out_dir)
        monkeypatch.setattr(read_send, "recorded_page", real)
        other = store.connect(tmp_path / "data" / "hub.db")
        try:
            other_result.append(_send(other, tmp_path, _config(sender)))
        finally:
            other.close()
        return found

    monkeypatch.setattr(read_send, "recorded_page", raced)
    with pytest.raises(read_send.SendError, match="another run froze it first"):
        _send(db, tmp_path, _config(sender))
    assert other_result[0].status == read_send.SENT
    assert len(sender.calls()) == 1 and _row(db)["status"] == read_send.SENT


def test_a_retry_to_another_destination_refuses(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    sender.mode = "ok"
    before = list(db.iterdump())
    with pytest.raises(read_send.SendError, match="another destination") as refused:
        _send(db, tmp_path, _config(sender, destination=CORRECTED))
    assert "`hub read send --date 2026-03-05 --to-configured-destination`" in str(refused.value)
    assert list(db.iterdump()) == before and len(sender.calls()) == 1


# --- a failed delivery moved to the destination configured now ----------------------------------


def test_a_moved_delivery_sends_the_same_bytes_once_to_the_new_address(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    before = _row(db)
    assert before["earlier_destinations"] is None
    sender.mode = "ok"
    # A label changed since the freeze must not reach the frozen subject.
    moved = _send(
        db, tmp_path, _config(sender, destination=CORRECTED, label="Other label"), move=True
    )
    assert moved.status == read_send.SENT
    after = _row(db)
    assert after["destination"] == CORRECTED and after["attempts"] == 2
    assert json.loads(after["earlier_destinations"]) == [DESTINATION]
    for name in ("delivery_id", "sha256", "byte_count", "frozen_path", "subject", "findings"):
        assert after[name] == before[name], name
    first, second = sender.calls()
    assert (first["recipient"], second["recipient"]) == (DESTINATION, CORRECTED)
    for name in ("sha256", "text", "subject", "delivery_id", "argv"):
        assert second[name] == first[name], name
    assert _statuses(db) == ["read"] * 5
    again = _send(db, tmp_path, _config(sender, destination=CORRECTED))
    assert again.status == "already-sent" and len(sender.calls()) == 2


def test_a_second_move_appends_the_address_it_left(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    _send(db, tmp_path, _config(sender, destination=CORRECTED), move=True)
    assert json.loads(_row(db)["earlier_destinations"]) == [DESTINATION]
    sender.mode = "ok"
    third = "third@example.com"
    assert _send(db, tmp_path, _config(sender, destination=third), move=True).exit_code == 0
    assert json.loads(_row(db)["earlier_destinations"]) == [DESTINATION, CORRECTED]
    assert [c["recipient"] for c in sender.calls()] == [DESTINATION, CORRECTED, third]
    assert len({c["delivery_id"] for c in sender.calls()}) == 1


def test_the_option_with_an_unchanged_destination_is_an_ordinary_retry(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    sender.mode = "ok"
    retry = _send(db, tmp_path, _config(sender), move=True)
    assert retry.status == read_send.SENT and len(retry.lines) == 1
    assert _row(db)["destination"] == DESTINATION and _row(db)["earlier_destinations"] is None


def _put_in_state(db, tmp_path, sender, status: str) -> None:
    """One delivery in the named state, reached by the moves the store allows."""
    sender.mode = "ok" if status == read_send.SENT else "fail"
    _send(db, tmp_path, _config(sender))
    if status in (read_send.PENDING, read_send.UNKNOWN):
        db.execute("UPDATE read_deliveries SET status = 'pending'")
    if status == read_send.UNKNOWN:
        db.execute("UPDATE read_deliveries SET status = 'unknown'")
    sender.mode = "ok"
    assert _row(db)["status"] == status


NOT_FAILED = [read_send.PENDING, read_send.SENT, read_send.UNKNOWN]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("status", NOT_FAILED)
def test_the_option_refuses_a_delivery_that_is_not_failed_and_changes_nothing(
    db, tmp_path, page, sender, status, dry_run
):
    _put_in_state(db, tmp_path, sender, status)
    before = list(db.iterdump())
    config = _config(sender, destination=CORRECTED)
    with pytest.raises(read_send.SendError, match=f"is {status}; only a failed delivery"):
        if dry_run:
            read_send.preview(
                db,
                on=DAY2,
                out_dir=tmp_path / "out" / "reads",
                config=config,
                to_configured_destination=True,
            )
        else:
            _send(db, tmp_path, config, move=True)
    assert list(db.iterdump()) == before
    assert len(sender.calls()) == 1


def test_the_option_refuses_when_no_delivery_is_recorded(db, tmp_path, page, sender):
    before = list(db.iterdump())
    with pytest.raises(read_send.SendError, match="no delivery is recorded"):
        _send(db, tmp_path, _config(sender, destination=CORRECTED), move=True)
    assert list(db.iterdump()) == before
    assert sender.calls() == [] and not _frozen_dir(tmp_path).exists()


def test_a_lost_claim_moves_no_address_and_sends_nothing(db, tmp_path, page, sender, monkeypatch):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    real = read_send._claim_retry
    left: list[tuple] = []

    def raced(conn, *args, **kwargs):
        conn.execute("UPDATE read_deliveries SET attempts = attempts + 1")
        left.append(tuple(_row(conn)))
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(read_send, "_claim_retry", raced)
    sender.mode = "ok"
    with pytest.raises(read_send.SendError, match="changed as this run started"):
        _send(db, tmp_path, _config(sender, destination=CORRECTED), move=True)
    row = _row(db)
    assert row["destination"] == DESTINATION, "a lost claim moved the address"
    assert row["earlier_destinations"] is None and row["status"] == read_send.FAILED
    assert [tuple(row)] == left and len(sender.calls()) == 1


@pytest.mark.parametrize("status", NOT_FAILED)
def test_the_store_refuses_a_destination_change_unless_failed(db, tmp_path, page, sender, status):
    _put_in_state(db, tmp_path, sender, status)
    with pytest.raises(sqlite3.IntegrityError, match="only a failed delivery changes destination"):
        db.execute("UPDATE read_deliveries SET destination = ?", (CORRECTED,))
    assert _row(db)["destination"] == DESTINATION


@pytest.mark.parametrize("value", ["not json", '{"a": 1}'])
def test_the_store_takes_only_a_json_array_of_earlier_destinations(
    db, tmp_path, page, sender, value
):
    _put_in_state(db, tmp_path, sender, read_send.SENT)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        db.execute("UPDATE read_deliveries SET earlier_destinations = ?", (value,))


# --- unknown: never handed over again -----------------------------------------------------------


def test_a_timeout_leaves_the_read_unknown_and_a_second_run_does_not_send(
    db, tmp_path, page, sender
):
    sender.mode = "sleep"
    result = _send(db, tmp_path, _config(sender), timeout_s=0.5)
    assert result.status == read_send.UNKNOWN and result.exit_code == 1
    assert "timed out" in result.lines[-1]
    assert _row(db)["status"] == read_send.UNKNOWN
    assert _statuses(db) == ["queued"] * 5
    sender.mode = "ok"
    again = _send(db, tmp_path, _config(sender))
    assert again.status == read_send.UNKNOWN and again.exit_code == 1
    assert "hub read send settle 2026-03-05 --sent|--not-sent" in again.lines[-1]
    assert len(sender.calls()) == 1 and _row(db)["attempts"] == 1


def test_a_timeout_does_not_wait_for_a_descendant_holding_the_output_pipe(
    db, tmp_path, page, sender
):
    sender.command.write_text("#!/bin/sh\nsleep 5\nprintf 'finished\\n'\n", encoding="utf-8")
    started = time.monotonic()
    result = _send(db, tmp_path, _config(sender), timeout_s=0.2)
    elapsed = time.monotonic() - started

    assert elapsed < 4, f"sender timeout waited {elapsed:.2f}s for the descendant's output pipe"
    assert result.status == _row(db)["status"] == read_send.UNKNOWN


def test_a_sender_killed_by_a_signal_is_unknown(db, tmp_path, page, sender):
    sender.mode = "kill"
    result = _send(db, tmp_path, _config(sender))
    assert result.status == read_send.UNKNOWN and "signal 9" in result.lines[-1]
    sender.mode = "ok"
    assert _send(db, tmp_path, _config(sender)).status == read_send.UNKNOWN
    assert len(sender.calls()) == 1


def test_an_oserror_while_waiting_is_unknown_and_never_resent(
    db, tmp_path, page, sender, monkeypatch
):
    real = subprocess.Popen.communicate
    processes = []
    sender.mode = "sleep"

    def wait_then_error(proc, *args, **kwargs):
        processes.append(proc)
        try:
            real(proc, timeout=0.5)
        except subprocess.TimeoutExpired:
            raise OSError("synthetic wait failure") from None
        pytest.fail("the sender should still be running")

    monkeypatch.setattr(subprocess.Popen, "communicate", wait_then_error)
    with pytest.raises(OSError, match="synthetic wait failure"):
        _send(db, tmp_path, _config(sender))
    assert processes[0].returncode is not None, "the child was killed and reaped"
    assert _row(db)["status"] == read_send.UNKNOWN and _row(db)["sent_at"] is None
    monkeypatch.undo()
    sender.mode = "ok"
    assert _send(db, tmp_path, _config(sender)).status == read_send.UNKNOWN
    assert len(sender.calls()) == 1 and _statuses(db) == ["queued"] * 5


def test_an_interruption_after_the_hand_off_is_unknown_and_never_resent(
    db, tmp_path, page, sender, monkeypatch
):
    real = subprocess.Popen.communicate

    def handed_off_then_interrupted(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", handed_off_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        _send(db, tmp_path, _config(sender))
    monkeypatch.setattr(subprocess.Popen, "communicate", real)
    assert _row(db)["status"] == read_send.UNKNOWN
    assert _send(db, tmp_path, _config(sender)).status == read_send.UNKNOWN
    assert len(sender.calls()) == 1 and _statuses(db) == ["queued"] * 5


def test_a_run_stopped_after_the_hand_off_leaves_pending_which_the_next_run_makes_unknown(
    db, tmp_path, page, sender, monkeypatch
):
    real = subprocess.Popen.communicate

    def handed_off_then_killed(*args, **kwargs):
        real(*args, **kwargs)
        raise SystemExit("stopped")

    def no_record(*args, **kwargs):
        raise RuntimeError("the process died before recording anything")

    monkeypatch.setattr(subprocess.Popen, "communicate", handed_off_then_killed)
    monkeypatch.setattr(read_send, "_finish", no_record)
    with pytest.raises(SystemExit):
        _send(db, tmp_path, _config(sender))
    monkeypatch.undo()
    assert _row(db)["status"] == read_send.PENDING
    result = _send(db, tmp_path, _config(sender))
    assert result.status == read_send.UNKNOWN and "was still pending" in result.lines[-1]
    assert _row(db)["status"] == read_send.UNKNOWN
    assert len(sender.calls()) == 1


def test_a_second_run_racing_the_first_never_hands_over_twice(
    db, tmp_path, page, sender, monkeypatch
):
    real = subprocess.Popen.communicate
    second: list[read_send.Result] = []

    def race(*args, **kwargs):
        other = store.connect(tmp_path / "data" / "hub.db")
        try:
            monkeypatch.setattr(subprocess.Popen, "communicate", real)
            second.append(_send(other, tmp_path, _config(sender)))
        finally:
            other.close()
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", race)
    first = _send(db, tmp_path, _config(sender))
    assert second[0].status == read_send.UNKNOWN, "the racing run found it pending"
    assert first.status == read_send.SENT, "the hand-off's own outcome is recorded"
    assert _row(db)["status"] == read_send.SENT
    assert len(sender.calls()) == 1
    assert _statuses(db) == ["read"] * 5


def test_a_late_failure_cannot_make_a_delivery_found_pending_retryable(
    db, tmp_path, page, sender, monkeypatch
):
    real = subprocess.Popen.communicate
    second = []
    sender.mode = "fail"

    def race(proc, *args, **kwargs):
        assert proc.pid is not None and proc.returncode is None, "the sender has started"
        other = store.connect(tmp_path / "data" / "hub.db")
        try:
            monkeypatch.setattr(subprocess.Popen, "communicate", real)
            second.append(_send(other, tmp_path, _config(sender)))
        finally:
            other.close()
        return real(proc, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", race)
    first = _send(db, tmp_path, _config(sender))
    assert second[0].status == read_send.UNKNOWN
    assert first.status == "conflict" and first.exit_code == 1
    assert "(failed) was not recorded" in first.lines[-1] and "now unknown" in first.lines[-1]
    assert _row(db)["status"] == read_send.UNKNOWN
    sender.mode = "ok"
    assert _send(db, tmp_path, _config(sender)).status == read_send.UNKNOWN
    assert len(sender.calls()) == 1 and _statuses(db) == ["queued"] * 5


def test_the_store_refuses_to_hand_over_a_sent_or_unknown_delivery_again(
    db, tmp_path, page, sender
):
    sender.mode = "sleep"
    _send(db, tmp_path, _config(sender), timeout_s=0.5)
    with pytest.raises(sqlite3.IntegrityError, match="only a failed delivery"):
        db.execute("UPDATE read_deliveries SET status = 'pending'")
    read_send.settle(db, DAY2, "sent", "tester")
    with pytest.raises(sqlite3.IntegrityError, match="a sent one stays sent"):
        db.execute("UPDATE read_deliveries SET status = 'failed'")


# --- settling by hand ---------------------------------------------------------------------------


def test_settling_an_unknown_delivery_as_sent_marks_its_findings_read(db, tmp_path, page, sender):
    sender.mode = "sleep"
    _send(db, tmp_path, _config(sender), timeout_s=0.5)
    before, moved = read_send.settle(db, DAY2, "sent", "tester")
    assert before["status"] == read_send.UNKNOWN and moved == 5
    row = _row(db)
    assert row["status"] == read_send.SENT and row["settled_from"] == read_send.UNKNOWN
    assert row["settled_by"] == "tester" and row["settled_at"] and row["sent_at"]
    assert _statuses(db) == ["read"] * 5
    sender.mode = "ok"
    assert _send(db, tmp_path, _config(sender)).status == "already-sent"
    assert len(sender.calls()) == 1


def test_settling_as_not_sent_lets_the_next_run_send_the_frozen_bytes_once(
    db, tmp_path, page, sender
):
    sender.mode = "sleep"
    _send(db, tmp_path, _config(sender), timeout_s=0.5)
    read_send.settle(db, DAY2, "not-sent", "tester")
    assert _row(db)["status"] == read_send.FAILED and _statuses(db) == ["queued"] * 5
    sender.mode = "ok"
    assert _send(db, tmp_path, _config(sender)).status == read_send.SENT
    first, second = sender.calls()
    assert first["sha256"] == second["sha256"]


@pytest.mark.parametrize("mode", ["ok", "fail"])
def test_settle_refuses_a_delivery_that_is_not_pending_or_unknown(db, tmp_path, page, sender, mode):
    sender.mode = mode
    _send(db, tmp_path, _config(sender))
    with pytest.raises(read_send.SendError, match="only a pending or unknown delivery"):
        read_send.settle(db, DAY2, "sent", "tester")


def test_settle_refuses_a_date_with_no_delivery(db):
    with pytest.raises(read_send.SendError, match="no delivery is recorded for 2026-03-05"):
        read_send.settle(db, DAY2, "sent", "tester")


# --- the page must be the one the read recorded --------------------------------------------------


def test_the_read_records_its_page_bytes_and_findings(db, tmp_path, page):
    inputs = json.loads(
        db.execute("SELECT read_inputs FROM sweep_runs WHERE sweep_date = '2026-03-05'").fetchone()[
            0
        ]
    )
    recorded = inputs["page"]
    assert recorded["sha256"] == hashlib.sha256(page.path.read_bytes()).hexdigest()
    assert [(f["kind"], f["subject_key"]) for f in recorded["findings"]] == [
        f.key for f in page.plan.eligible
    ]


def test_a_page_edited_after_the_read_refuses_and_nothing_is_frozen(db, tmp_path, page, sender):
    page.path.write_text(page.path.read_text(encoding="utf-8") + "Edited.\n", encoding="utf-8")
    with pytest.raises(read_send.SendError, match="is not the one `hub read write` recorded"):
        _send(db, tmp_path, _config(sender))
    assert _row(db) is None and sender.calls() == [] and not _frozen_dir(tmp_path).exists()


def test_a_missing_page_on_a_day_not_marked_quiet_refuses(db, tmp_path, page, sender):
    page.path.unlink()
    with pytest.raises(read_send.SendError, match="no read page for 2026-03-05"):
        _send(db, tmp_path, _config(sender))
    assert _row(db) is None and sender.calls() == []


def test_a_quiet_day_sends_nothing_and_says_so(db, tmp_path, roots, sender):
    store.insert_document_revision(
        db, slug="t", kind="thesis", body=MAPPED_VIEW, source_kind="session", source_ref="s"
    )
    _sweep(db, tmp_path, roots, DAY1, NOW1, _pack(NOW1))
    _sweep(db, tmp_path, roots, DAY2, NOW2, _quiet_pack(NOW2))
    assert _write(db, tmp_path).activity == "quiet"
    result = _send(db, tmp_path, _config(sender))
    assert result.status == "quiet" and result.exit_code == 0
    assert result.lines == ["read 2026-03-05: a quiet day, no page; nothing sent"]
    assert _row(db) is None and sender.calls() == []


@pytest.mark.parametrize("below", [13, 14])
def test_a_store_below_0014_refuses_and_names_the_migration(tmp_path, sender, below):
    conn = store.connect(tmp_path / "old.db")
    store.migrate(conn, [m for m in store.load_migrations() if m.version < below])
    with pytest.raises(read_send.SendError, match="needs 0014; run `hub db migrate`"):
        _send(conn, tmp_path, _config(sender))
    with pytest.raises(read_send.SendError, match="needs 0014; run `hub db migrate`"):
        read_send.settle(conn, DAY2, "sent", "tester")
    conn.close()


def test_migration_0013_applies_to_a_0012_store_and_keeps_its_runs(tmp_path):
    conn = store.connect(tmp_path / "hub.db")
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 13])
    through_0013 = [m for m in store.load_migrations() if m.version < 14]
    assert store.migrate(conn, through_0013) == ["0013_read_delivery.sql"]
    assert store.schema_version(conn) == 13
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(read_deliveries)")]
    assert columns[:3] == ["id", "read_date", "delivery_id"]
    conn.close()


def _store_at_0013_with_a_failed_delivery(path: Path) -> sqlite3.Connection:
    conn = store.connect(path)
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 14])
    conn.execute(
        "INSERT INTO read_deliveries (read_date, delivery_id, sha256, byte_count, frozen_path,"
        " destination, subject, findings, status, attempts, frozen_at, attempted_at, error)"
        " VALUES ('2026-03-05', 'read-synthetic', ?, 1, '/synthetic/read.md', ?, ?, '[]',"
        " 'failed', 1, '2026-03-05T12:00:00Z', '2026-03-05T12:00:00Z', 'synthetic refusal')",
        ("0" * 64, DESTINATION, SUBJECT),
    )
    return conn


def test_migration_0014_applies_to_a_0013_store_and_keeps_its_delivery(tmp_path):
    conn = _store_at_0013_with_a_failed_delivery(tmp_path / "hub.db")
    before = dict(_row(conn))
    through_0014 = [m for m in store.load_migrations() if m.version < 15]
    assert store.migrate(conn, through_0014) == ["0014_read_destination.sql"]
    assert store.schema_version(conn) == 14
    assert dict(_row(conn)) == {**before, "earlier_destinations": None}
    conn.close()


# --- dry run ------------------------------------------------------------------------------------


def test_a_dry_run_prints_what_would_be_sent_and_writes_and_sends_nothing(
    db, tmp_path, page, sender
):
    before = list(db.iterdump())
    lines = read_send.preview(
        db, on=DAY2, out_dir=tmp_path / "out" / "reads", config=_config(sender)
    )
    assert list(db.iterdump()) == before
    assert not _frozen_dir(tmp_path).exists() and sender.calls() == []
    digest = hashlib.sha256(page.path.read_bytes()).hexdigest()
    assert f"  destination: {DESTINATION}" in lines
    assert f"  subject: {SUBJECT}" in lines
    assert f"  delivery id: {read_send.delivery_id_for(DAY2, digest)}" in lines
    assert f"  bytes: {len(page.path.read_bytes())}" in lines
    assert f"  sha256: {digest}" in lines


def test_a_dry_run_shows_the_destination_a_real_run_would_use(db, tmp_path, page, sender):
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    before = list(db.iterdump())
    options = {
        "on": DAY2,
        "out_dir": tmp_path / "out" / "reads",
        "config": _config(sender, destination=CORRECTED),
    }
    [line] = [ln for ln in read_send.preview(db, **options) if "destination: " in ln]
    assert line.startswith(f"  destination: {DESTINATION} (frozen; ")
    assert "a real run refuses without --to-configured-destination" in line
    lines = read_send.preview(db, **options, to_configured_destination=True)
    assert f"  destination: {CORRECTED} (configured now; moved from {DESTINATION})" in lines
    assert f"  delivery id: {_row(db)['delivery_id']}" in lines
    assert list(db.iterdump()) == before and len(sender.calls()) == 1


def test_a_dry_run_needs_the_destination_but_not_the_seam(db, tmp_path, page):
    out = tmp_path / "out" / "reads"
    lines = read_send.preview(db, on=DAY2, out_dir=out, config=_config(None))
    assert any("sender: unset" in line for line in lines)
    with pytest.raises(read_send.SendError, match="no destination"):
        read_send.preview(db, on=DAY2, out_dir=out, config=_config(None, destination=None))


# --- configuration ------------------------------------------------------------------------------


def test_the_settings_come_from_the_read_block_and_the_environment_wins(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "read:\n  send_command: /opt/sender\n  destination: reader@example.com\n"
        "  subject_label: Morning page\n",
        encoding="utf-8",
    )
    resolved = read_send.resolve_config(config, {})
    assert resolved == read_send.SendConfig(
        "/opt/sender", "reader@example.com", "Morning page", read_send.DEFAULT_TAG
    )
    environ = {"HUB_READ_SEND_CMD": "/opt/other", "HUB_READ_DESTINATION": "other@example.com"}
    resolved = read_send.resolve_config(config, environ)
    assert (resolved.command, resolved.destination) == ("/opt/other", "other@example.com")
    inherited = {"HUB_LETTER_RECIPIENT": "someone-else@example.com"}
    assert read_send.resolve_config(tmp_path / "absent.yaml", inherited).destination is None


def test_the_example_read_block_resolves_and_makes_the_default_subject(tmp_path):
    example = (Path(__file__).parent.parent / "config.example.yaml").read_text(encoding="utf-8")
    block = example[example.index("# read:\n") :].splitlines()
    config = tmp_path / "config.yaml"
    config.write_text("\n".join(line[2:] for line in block) + "\n", encoding="utf-8")
    resolved = read_send.resolve_config(config, {})
    assert read_send.check_destination(resolved.destination) == "you@example.com"
    assert read_send.subject_for(resolved, DAY2) == SUBJECT


@pytest.mark.parametrize(
    "text",
    ["read:\n  destination: [a@example.com, b@example.com]\n", "read: [\n"],
)
def test_an_unusable_config_refuses(tmp_path, text):
    config = tmp_path / "config.yaml"
    config.write_text(text, encoding="utf-8")
    with pytest.raises(read_send.SendError, match="refusing to send"):
        read_send.resolve_config(config, {})


@pytest.mark.parametrize(
    ("text", "reason"),
    [("note: 2026-13-45\n", " (bad value at note)"), ("note: [\n", "")],
    ids=["bad value", "syntax"],
)
def test_a_config_that_cannot_be_decoded_refuses_also_with_the_environment_set(
    tmp_path, text, reason
):
    config = tmp_path / "config.yaml"
    config.write_text(text, encoding="utf-8")
    environ = {"HUB_READ_SEND_CMD": "/opt/other", "HUB_READ_DESTINATION": "other@example.com"}
    with pytest.raises(read_send.SendError) as exc:
        read_send.resolve_config(config, environ)
    assert str(exc.value) == f"{config} cannot be decoded{reason}; refusing to send"
    assert exc.value.__cause__ is None and exc.value.__context__ is None


# --- session open -------------------------------------------------------------------------------


def _session_block(tmp_path, roots) -> str:
    return session_open.build_block(
        tmp_path / "data" / "hub.db",
        pack_dir=tmp_path / "data" / "ic",
        config_path=tmp_path / "config.yaml",
        environ={"TZ": "UTC"},
        **roots,
    )


def test_session_open_lists_unknown_and_pending_deliveries_without_content(
    db, tmp_path, roots, page, sender, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ic.TOKEN_ENV, "synthetic-token-value")
    monkeypatch.setattr(ic, "fetch_contract_docs", lambda *a, **k: [])
    assert "WARN read delivery" not in _session_block(tmp_path, roots)
    sender.mode = "sleep"
    _send(db, tmp_path, _config(sender), timeout_s=0.5)
    block = _session_block(tmp_path, roots)
    [line] = [ln for ln in block.splitlines() if ln.startswith("WARN read delivery")]
    row = _row(db)
    assert line.startswith(f"WARN read delivery 2026-03-05 {row['delivery_id']}: unknown since ")
    settle = "check the mailbox, then `hub read send settle 2026-03-05 --sent|--not-sent`"
    assert line.endswith(settle)
    assert "ZZHELD" not in line
    db.execute("UPDATE read_deliveries SET read_date = '2025-01-01'")
    assert "WARN read delivery 2025-01-01 " in _session_block(tmp_path, roots), "however old"
    db.execute("UPDATE read_deliveries SET read_date = '2026-03-05'")
    read_send.settle(db, DAY2, "sent", "tester")
    assert "WARN read delivery" not in _session_block(tmp_path, roots)


def test_session_open_lists_a_failed_read_with_its_command_until_it_is_sent(
    db, tmp_path, roots, page, sender, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ic.TOKEN_ENV, "synthetic-token-value")
    monkeypatch.setattr(ic, "fetch_contract_docs", lambda *a, **k: [])
    sender.mode = "fail"
    _send(db, tmp_path, _config(sender))
    db.execute("UPDATE read_deliveries SET read_date = '2025-01-01'")
    block = _session_block(tmp_path, roots)
    lines = [ln for ln in block.splitlines() if ln.startswith("WARN read delivery")]
    row = db.execute("SELECT * FROM read_deliveries").fetchone()
    assert lines == [
        f"WARN read delivery 2025-01-01 {row['delivery_id']}: failed, last attempt"
        f" {row['attempted_at']}; retry it with `hub read send --date 2025-01-01`"
    ]
    assert DESTINATION not in block and "synthetic refusal" not in block and "ZZHELD" not in block
    db.execute("UPDATE read_deliveries SET read_date = '2026-03-05'")
    sender.mode = "ok"
    assert _send(db, tmp_path, _config(sender)).status == read_send.SENT
    assert "WARN read delivery" not in _session_block(tmp_path, roots)


def test_session_open_lists_a_failed_read_on_a_0013_store(tmp_path):
    conn = _store_at_0013_with_a_failed_delivery(tmp_path / "old.db")
    [line] = session_open._read_deliveries_section(conn)
    assert line.endswith(f"retry it with {RETRY}")
    conn.close()


def test_session_open_says_nothing_about_deliveries_below_0013(tmp_path):
    conn = store.connect(tmp_path / "old.db")
    store.migrate(conn, [m for m in store.load_migrations() if m.version < 13])
    assert session_open._read_deliveries_section(conn) == []
    conn.close()


# --- the command --------------------------------------------------------------------------------


@pytest.fixture
def instance(db, tmp_path, page, sender, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HUB_READ_SEND_CMD", str(sender.command))
    monkeypatch.setenv("HUB_READ_DESTINATION", DESTINATION)
    return tmp_path


def test_the_command_sends_once(instance, sender, capsys):
    args = ["read", "send", "--date", "2026-03-05"]
    assert main(args) == 0
    assert capsys.readouterr().out.startswith("read 2026-03-05 sent: delivery read-2026-03-05-")
    assert main(args) == 0
    assert "already sent as read-2026-03-05-" in capsys.readouterr().out
    assert len(sender.calls()) == 1


def test_the_command_refuses_an_unset_seam(instance, monkeypatch, capsys, db):
    monkeypatch.delenv("HUB_READ_SEND_CMD")
    assert main(["read", "send", "--date", "2026-03-05"]) == 1
    assert "HUB_READ_SEND_CMD is unset" in capsys.readouterr().err
    assert _row(db) is None


def test_the_command_exits_non_zero_on_a_failed_send(instance, sender, capsys):
    sender.mode = "fail"
    assert main(["read", "send", "--date", "2026-03-05"]) == 1
    assert "hub read send: read 2026-03-05 not sent" in capsys.readouterr().err


def test_the_command_dry_run_and_settle(instance, sender, capsys, db):
    assert main(["read", "send", "--date", "2026-03-05", "--dry-run"]) == 0
    assert f"  subject: {SUBJECT}" in capsys.readouterr().out.splitlines()
    assert _row(db) is None and sender.calls() == []
    sender.mode = "kill"
    assert main(["read", "send", "--date", "2026-03-05"]) == 1
    capsys.readouterr()
    assert main(["read", "send", "settle", "2026-03-05", "--not-sent", "--by", "tester"]) == 0
    out = capsys.readouterr().out
    assert "settled as not-sent (was unknown; now failed)" in out
    assert "nothing was sent" in out and RETRY in out
    assert main(["read", "send", "settle", "2026-03-05", "--sent"]) == 1
    assert "only a pending or unknown delivery" in capsys.readouterr().err


def test_a_run_for_one_date_never_sends_an_earlier_failed_read(
    instance, sender, capsys, db, monkeypatch
):
    sender.mode = "fail"
    assert main(["read", "send", "--date", "2026-03-05"]) == 1
    assert RETRY in capsys.readouterr().err
    earlier = tuple(_row(db))
    # The next day has a page of its own.
    today = date(2026, 3, 6)
    data = b"# Read 2026-03-06\n\nA synthetic page.\n"
    read_send.page_path(instance / "out" / "reads", today).write_bytes(data)
    recorded = {"page": {"sha256": hashlib.sha256(data).hexdigest(), "findings": []}}
    db.execute(
        "INSERT INTO sweep_runs (name, sweep_date, coverage, activity, checks, observations,"
        " evidence, first_run_at, last_run_at, read_inputs) VALUES ('sweep-2026-03-06',"
        " '2026-03-06', 'complete', 'active', '[]', '{}', '{}', ?, ?, ?)",
        ("2026-03-06T12:00:00Z", "2026-03-06T12:00:00Z", json.dumps(recorded)),
    )
    monkeypatch.setattr("hub.cli.pulse.today_utc", lambda: today)
    sender.mode = "ok"
    assert main(["read", "send"]) == 0
    capsys.readouterr()
    assert [c["text"] for c in sender.calls()[1:]] == [data.decode()]
    assert tuple(_row(db)) == earlier, "today's run touched the earlier failed read"
    assert main(["read", "send", "--date", "2026-03-05"]) == 0
    assert _row(db)["status"] == read_send.SENT and len(sender.calls()) == 3


@pytest.mark.parametrize("option", ["--dry-run", "--to-configured-destination"])
@pytest.mark.parametrize("outcome", ["--sent", "--not-sent"])
def test_settle_refuses_an_option_of_send_and_writes_nothing(
    instance, sender, capsys, db, option, outcome
):
    sender.mode = "kill"
    assert main(["read", "send", "--date", "2026-03-05"]) == 1
    capsys.readouterr()
    before = list(db.iterdump())
    assert main(["read", "send", option, "settle", "2026-03-05", outcome, "--by", "tester"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        f"hub read send settle: {option} does not apply to settle; nothing was written"
    ]
    assert list(db.iterdump()) == before and _statuses(db) == ["queued"] * 5


def test_the_command_moves_a_failed_read_to_the_configured_destination(
    instance, sender, capsys, db, monkeypatch
):
    args = ["read", "send", "--date", "2026-03-05"]
    sender.mode = "fail"
    assert main(args) == 1
    monkeypatch.setenv("HUB_READ_DESTINATION", CORRECTED)
    sender.mode = "ok"
    assert main(args) == 1
    assert "--to-configured-destination" in capsys.readouterr().err
    assert main([*args, "--to-configured-destination", "--dry-run"]) == 0
    assert f"  destination: {CORRECTED} (configured now" in capsys.readouterr().out
    assert _row(db)["destination"] == DESTINATION and len(sender.calls()) == 1
    assert main([*args, "--to-configured-destination"]) == 0
    out = capsys.readouterr().out
    assert "moved to the configured destination" in out and "@" not in out
    assert sender.calls()[-1]["recipient"] == CORRECTED
    assert main([*args, "--to-configured-destination"]) == 1
    err = capsys.readouterr().err
    assert "is sent; only a failed delivery" in err and len(err.splitlines()) == 1
    assert len(sender.calls()) == 2
