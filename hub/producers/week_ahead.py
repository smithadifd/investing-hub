"""week-ahead adapter — read-only against ``ledger/calls.md`` and ``beats.md``.

Open call rows in the ledger become candidates, each keeping its ``Resolves
by`` date as the candidate's ``deadline``. ``beats.md`` is read through
week-ahead's own reference reader (``scripts/read_beats.py --json``; the read
contract is that repo's ``docs/beats-schema.md``) rather than parsed here —
beats.md is hand-written prose with a convention, and two parsers of
hand-written prose disagree eventually, so the hub calls the one shipped
reader across the repo boundary. The reader's warnings and duplicate-name
ambiguities surface in the producer status line rather than being dropped.

This module writes nothing. The beats it reads are returned to the caller:
``hub.producers.consume`` records them as a silent baseline (a beat that
merely exists is not a proposal), in the transaction it owns. Week-ahead's own
``beats.md`` is never written.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

from hub.producers.common import (
    DEFAULT_WEEK_AHEAD_ROOT,
    ROW_ENDED,
    ROW_OPEN,
    ROW_UNCLEAR,
    STATUS_ABSENT,
    STATUS_DEGRADED,
    STATUS_EMPTY,
    STATUS_OK,
    WEEK_AHEAD,
    Candidate,
    ProducerReport,
    SourceItem,
    SourceUnreadable,
    as_date,
    as_iso_date,
    file_mtime_iso,
    truncate,
)

# The reader is a subprocess the hub waits on; without a cap a hung read would
# hang every `hub producers list` and every session-open with it.
_READER_TIMEOUT = 30  # seconds

# week-ahead's ``ledger/calls.md`` is the SoT the revise stage appends to; the rows follow
# the ``Made | Call | Resolves by | Status | Resolution`` shape the
# brief's scorecard grades itself against.
_RESOLVED_STATES = {"hit", "miss", "mixed", "not-triggered"}
# We need only to set ``in_table`` once on the header; any later check is on
# the resolved-status vocabulary. The header regex looks for the literal
# ``Made`` header in the first cell — anything else (column rules, data) is
# distinguished by what the cells contain.
_TABLE_HEADERS = re.compile(r"^\|\s*Made\s*\|", re.IGNORECASE)
_HEADER_SEPARATOR = re.compile(r"^\|[\s:|-]+\|\s*$")

# One beat the reader returned: ``(name, weight)``; weight is None when absent.
Beat = tuple[str, str | None]


def week_ahead_candidates(root: Path | str | None = None) -> ProducerReport:
    """Read week-ahead's open calls as candidates. Writes nothing."""
    report, _beats = read_week_ahead(root)
    return report


def read_week_ahead(root: Path | str | None = None) -> tuple[ProducerReport, list[Beat]]:
    """The open-call report plus the beats the reference reader returned. Writes nothing."""
    base = Path(root) if root is not None else DEFAULT_WEEK_AHEAD_ROOT
    if not base.is_dir():
        return ProducerReport(producer=WEEK_AHEAD, candidates=[], status=STATUS_ABSENT), []
    ledger = base / "ledger"
    if not ledger.is_dir():
        return ProducerReport(producer=WEEK_AHEAD, candidates=[], status=STATUS_EMPTY), []
    candidates: list[Candidate] = []
    calls_path = ledger / "calls.md"
    if calls_path.is_file():
        candidates.extend(_read_calls(calls_path))
    beats, notes, degraded = _read_beats(base)
    if degraded:
        status = STATUS_DEGRADED
    elif not candidates:
        status = STATUS_EMPTY
    else:
        status = STATUS_OK
    report = ProducerReport(
        producer=WEEK_AHEAD, candidates=candidates, status=status, notes=tuple(notes)
    )
    return report, beats


def _read_calls(path: Path) -> list[Candidate]:
    """Each open call row in ``ledger/calls.md`` becomes one candidate."""
    out: list[Candidate] = []
    in_table = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if _TABLE_HEADERS.match(line):
            in_table = True
            continue
        if in_table and _HEADER_SEPARATOR.match(line):
            continue
        if in_table and line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 4:
                continue
            made, call, resolves_by, status_value = cells[0], cells[1], cells[2], cells[3]
            made_iso = as_iso_date(made)
            resolves_iso = as_iso_date(resolves_by)
            if made_iso is None and resolves_iso is None:
                continue
            # Open calls are the ones the ledger says are not yet resolved.
            if status_value.strip().lower() in _RESOLVED_STATES:
                continue
            out.append(
                Candidate(
                    producer=WEEK_AHEAD,
                    kind="open_call",
                    summary=truncate(call, 120),
                    source_path=str(path.resolve()),
                    # The record's own date — the Made date, or the ledger's
                    # mtime when the row carries no date at all. Never the
                    # future ``Resolves by`` deadline.
                    as_of=made_iso or file_mtime_iso(path),
                    # A ledger row has no id: the Made date and the call text
                    # are what the ledger never rewrites.
                    source_id=f"{made.strip()} {call.strip()}".strip(),
                    deadline=resolves_by.strip() if resolves_iso is not None else None,
                )
            )
            continue
        # A blank line or non-table line ends the table block.
        if in_table and not line.startswith("|"):
            in_table = False
    return out


# The columns the ledger's rows are read by, in order; the header may say more after each.
_COLUMNS = ("made", "call", "resolves by", "status", "resolution")
_NO_DATE = {"", "-", "\u2013", "\u2014", "none", "n/a"}
# A pipe in a cell is written ``\\|``; every other pipe ends one.
_CELL_END = re.compile(r"(?<!\\)\|")


def read_call_rows(root: Path | str | None, on: date) -> list[SourceItem]:
    """Every row of the ledger with its whole Call cell and what it is on the day ``on``.

    A row is ``ended`` when its status is one of the settled words, or when it is open and its
    ``Resolves by`` date has passed; ``open`` when its status is that word and the date, if there
    is one, has not. Any other status, a ``Resolves by`` that is neither a date nor empty, and a
    row without the header's columns are ``unclear``. Raises ``SourceUnreadable``. Writes nothing.
    """
    base = Path(root) if root is not None else DEFAULT_WEEK_AHEAD_ROOT
    path = base / "ledger" / "calls.md"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise SourceUnreadable(f"{WEEK_AHEAD}: ledger/calls.md not readable") from exc
    out: list[SourceItem] = []
    in_table = found = False
    for raw in lines:
        line = raw.strip()
        if _TABLE_HEADERS.match(line):
            names = [cell.lower() for cell in _row_cells(line)]
            if len(names) != len(_COLUMNS) or not all(
                name.startswith(column) for name, column in zip(names, _COLUMNS, strict=True)
            ):
                raise SourceUnreadable(f"{WEEK_AHEAD}: ledger/calls.md has other columns")
            in_table = found = True
        elif not line.startswith("|"):
            in_table = False
        elif in_table and not _HEADER_SEPARATOR.match(line):
            out.append(_call_row(_row_cells(line), on))
    if not found:
        raise SourceUnreadable(f"{WEEK_AHEAD}: ledger/calls.md has no calls table")
    return out


def _row_cells(line: str) -> list[str]:
    line = line.removeprefix("|")
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [cell.replace("\\|", "|").strip() for cell in _CELL_END.split(line)]


def _call_row(cells: list[str], on: date) -> SourceItem:
    whole = len(cells) == len(_COLUMNS)
    made, call, resolves_by, status = (*cells, "", "", "", "")[:4]
    status = status.lower()
    ends = as_date(resolves_by)
    if not whole:
        state = ROW_UNCLEAR
    elif status in _RESOLVED_STATES:
        state = ROW_ENDED
    elif status != "open" or (ends is None and resolves_by.lower() not in _NO_DATE):
        state = ROW_UNCLEAR
    else:
        state = ROW_ENDED if ends is not None and ends < on else ROW_OPEN
    return SourceItem(
        source=WEEK_AHEAD,
        item_id=f"{made} {call}".strip(),
        written=as_date(made),
        text=call,
        state=state,
    )


def _read_beats(base: Path) -> tuple[list[Beat], list[str], bool]:
    """Read ``beats.md`` through week-ahead's reference reader.

    Returns ``(beats, notes, degraded)``: one ``(name, weight)`` per beat the
    reader parsed, its warnings as notes, and whether the read failed. The
    reader's contract defines exits 0 (read), 3 (absent — an optional
    dependency, so a note, not a failure) and 4 (malformed); a missing script,
    a timeout, invalid JSON or any other outcome is a broken read path —
    degraded and loud, no beats — and none of them may raise: the ledger
    candidates still ship.
    """
    beats_path = base / "beats.md"
    if not beats_path.is_file():
        return [], [f"beats.md absent at {beats_path} — no beats read"], False
    reader = base / "scripts" / "read_beats.py"
    if not reader.is_file():
        return [], [f"beats reader missing at {reader} — no beats read"], True
    cmd = [sys.executable, str(reader), "--json", "--quiet", "--path", str(beats_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_READER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return (
            [],
            [f"beats reader timed out after {_READER_TIMEOUT}s — no beats read"],
            True,
        )
    except OSError as exc:
        return [], [f"beats reader failed: {exc} — no beats read"], True
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or "no detail").splitlines()[0]
        return (
            [],
            [f"beats reader exit {proc.returncode}: {detail} — no beats read"],
            proc.returncode != 3,
        )
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return [], ["beats reader emitted invalid JSON — no beats read"], True
    if not isinstance(doc, dict):
        return [], ["beats reader emitted invalid JSON — no beats read"], True
    beats: list[Beat] = []
    for beat in doc.get("beats", []):
        if not isinstance(beat, dict):
            continue
        name = str(beat.get("name", "")).strip()
        if not name:
            continue
        # ``weight_raw`` is the writer's own Weight line; an out-of-vocabulary
        # or missing weight normalises to None, never to a fabricated default.
        weight = str(beat.get("weight_raw", "")).strip() or None
        beats.append((name, weight))
    notes = [f"warn: beats: {w}" for w in doc.get("warnings", []) if str(w).strip()]
    return beats, notes, False
