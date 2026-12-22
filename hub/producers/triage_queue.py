"""triage-queue adapter — read-only against ``<queue_dir>/*.jsonl``.

The morning brief writes one ``<account>.jsonl`` per inbox with one JSON object
per ``[[mode]]`` newsletter routing; ``append_records`` dedups by ``message_id``
so a record never appears twice in the file. The hub's contract with the queue
is read-only: we never modify, move or truncate the jsonl files, and a smoke
test in ``tests/test_producers.py`` asserts those bytes and mtime are unchanged
after a read.

Browsing is observational. ``triage_queue_candidates`` reads the stored cursor
(when given a connection) so it shows what has not been consumed yet, but it
never writes it. ``read_triage_queue`` returns the candidates together with the
cursor updates a consume would make; only ``hub.producers.consume`` applies
them, with ``write_cursor``, in the one transaction that also stores the
candidates as findings. Nothing here opens or commits a transaction.

The cursor is keyed by the absolute source path and stores four things: the
byte offset of the last complete newline consumed, the file's size, its mtime,
and a content identity — the file's inode and device plus a hash of its first
line. Only complete lines are consumed, so a final line still being appended
is read once, when its newline lands. The file is treated as replaced — and
the read restarts from zero — when the identity changes (a rotation, or any
rewrite that moved the file), when the file shrinks below the offset
(truncation), or when the size is unchanged but the mtime moved (an in-place
rewrite that kept line 1). A pure append — same inode, size grown, line 1
untouched — resumes from the offset, exactly as before.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from hub.producers.common import (
    DEFAULT_TRIAGE_QUEUE_DIR,
    STATUS_ABSENT,
    STATUS_EMPTY,
    STATUS_OK,
    TRIAGE_QUEUE,
    Candidate,
    ProducerReport,
    truncate,
)


@dataclass(frozen=True)
class CursorUpdate:
    """The cursor row a consume would write for one queue file."""

    source_path: str
    last_read_size: int
    file_size: int
    file_mtime: int
    file_identity: str


def triage_queue_candidates(
    queue_dir: Path | str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> ProducerReport:
    """Browse ``<queue_dir>/*.jsonl``: the records past the stored cursor, writing nothing.

    With ``conn`` the stored cursor is read (never written), so a browse shows
    what the last consume left; without it every complete record is shown.
    """
    report, _updates = read_triage_queue(queue_dir, conn)
    return report


def read_triage_queue(
    queue_dir: Path | str | None,
    conn: sqlite3.Connection | None,
) -> tuple[ProducerReport, list[CursorUpdate]]:
    """The records past the stored cursor plus the cursor updates that would consume them."""
    base = Path(queue_dir) if queue_dir is not None else DEFAULT_TRIAGE_QUEUE_DIR
    if not base.is_dir():
        return ProducerReport(producer=TRIAGE_QUEUE, candidates=[], status=STATUS_ABSENT), []
    jsonl_files = sorted(p for p in base.iterdir() if p.suffix == ".jsonl" and p.is_file())
    if not jsonl_files:
        return ProducerReport(producer=TRIAGE_QUEUE, candidates=[], status=STATUS_EMPTY), []
    candidates: list[Candidate] = []
    updates: list[CursorUpdate] = []
    for path in jsonl_files:
        found, update = _read_one(path, conn)
        candidates.extend(found)
        updates.append(update)
    status = STATUS_EMPTY if not candidates else STATUS_OK
    report = ProducerReport(producer=TRIAGE_QUEUE, candidates=candidates, status=status)
    return report, updates


def _read_one(path: Path, conn: sqlite3.Connection | None) -> tuple[list[Candidate], CursorUpdate]:
    """One jsonl file's worth of new candidates, cursor-aware, plus its next cursor.

    The cursor holds the byte offset of the last complete newline consumed plus
    the file's identity. The offset never advances past an incomplete final
    line, so a record being appended right now is read exactly once, when its
    newline lands. A replaced file (a rotation, a truncation below the offset,
    or an in-place rewrite that kept line 1 and the size) restarts from zero.
    """
    stat = path.stat()
    size = stat.st_size
    mtime = stat.st_mtime_ns
    key = str(path.resolve())
    with open(path, "rb") as fh:
        identity = _file_identity(fh, stat)
        cursor = _read_cursor(conn, key) if conn is not None else None
        offset = 0 if _is_replacement(cursor, size, mtime, identity) else cursor[0]
        fh.seek(0)
        copies: Counter[bytes] = Counter()
        while fh.tell() < offset:
            raw = fh.readline()
            if not raw:
                # A writer truncated the file after stat: replay as a replacement.
                fh.seek(0)
                offset = 0
                copies.clear()
                break
            copies[raw.removesuffix(b"\n")] += 1
        tail = fh.read()
    # Only complete lines count: a final line without its newline is a record
    # still being written, and it is read next time once it completes.
    last_newline = tail.rfind(b"\n")
    complete = b"" if last_newline < 0 else tail[: last_newline + 1]
    update = CursorUpdate(
        source_path=key,
        last_read_size=offset + len(complete),
        file_size=size,
        file_mtime=mtime,
        file_identity=identity,
    )
    return _parse_records(complete, path, copies), update


def _is_replacement(
    cursor: tuple[int, str | None, int, int] | None,
    size: int,
    mtime: int,
    identity: str,
) -> bool:
    """True when the stored cursor cannot be trusted to resume from its offset.

    Three replacement signals, each covering a case the others cannot see:

    * the offset is past the end of the file — it was truncated or rolled over
      to something smaller, so the offset points into a different file's bytes;
    * the identity moved — a rotation or any rewrite that replaced the file
      (new inode), or one that changed line 1;
    * the size is unchanged but the mtime moved — an in-place rewrite that kept
      line 1 and the byte count; the first-line hash alone cannot see it, which
      is exactly the rewrite a positions board or a queue editor produces.
    """
    if cursor is None:
        return True
    offset, stored_identity, stored_size, stored_mtime = cursor
    if offset > size:
        return True
    if stored_identity != identity:
        return True
    return size == stored_size and mtime != stored_mtime


def _file_identity(fh: BinaryIO, stat: os.stat_result) -> str:
    """The file's inode and device, plus a hash of its first line.

    The first line, not the first N bytes: an append grows the file, and a
    fixed-size window eventually swallows the appended records, which would
    flip the identity on every append and replay the whole file. The inode and
    device separate a rewrite that replaced the file from an append to it even
    when line 1 survives byte-for-byte; the same-size, same-inode rewrite is
    left to the mtime check in ``_is_replacement``.
    """
    fh.seek(0)
    return f"{stat.st_dev}:{stat.st_ino}:{hashlib.sha256(fh.readline()).hexdigest()}"


def _parse_records(data: bytes, path: Path, copies: Counter[bytes]) -> list[Candidate]:
    """Keys hash inbox name, complete line bytes and copy number across the whole file."""
    out: list[Candidate] = []
    for raw in data.split(b"\n")[:-1]:
        n = copies[raw]
        copies[raw] += 1
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        queued = str(rec.get("queued", "")).strip()
        account = str(rec.get("account", "")).strip()
        subject = str(rec.get("subject", "")).strip()
        message_id = rec.get("message_id")
        if not queued:
            continue
        summary = f"{account} — {subject}".strip(" —") or account or subject
        out.append(
            Candidate(
                producer=TRIAGE_QUEUE,
                kind="triage_record",
                summary=truncate(summary),
                source_path=str(path.resolve()),
                as_of=queued,
                source_id=str(message_id).strip() if message_id is not None else "",
                record_key=hashlib.sha256(
                    json.dumps(
                        [TRIAGE_QUEUE, path.name, hashlib.sha256(raw).hexdigest(), n]
                    ).encode()
                ).hexdigest(),
            )
        )
    return out


def _read_cursor(
    conn: sqlite3.Connection, source_path: str
) -> tuple[int, str | None, int, int] | None:
    """The stored ``(offset, identity, size, mtime)`` for one source file, or None."""
    row = conn.execute(
        "SELECT last_read_size, file_identity, file_size, file_mtime"
        " FROM producer_cursors WHERE source_path = ?",
        (source_path,),
    ).fetchone()
    if row is None:
        return None
    return int(row[0]), row[1], int(row[2]), int(row[3])


def write_cursor(conn: sqlite3.Connection, update: CursorUpdate) -> None:
    """Store one cursor row, in the caller's transaction (this opens none of its own)."""
    conn.execute(
        "INSERT INTO producer_cursors"
        " (source_path, last_read_size, file_size, file_mtime, file_identity)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(source_path) DO UPDATE SET"
        " last_read_size = excluded.last_read_size,"
        " file_size = excluded.file_size,"
        " file_mtime = excluded.file_mtime,"
        " file_identity = excluded.file_identity,"
        " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
        (
            update.source_path,
            update.last_read_size,
            update.file_size,
            update.file_mtime,
            update.file_identity,
        ),
    )
