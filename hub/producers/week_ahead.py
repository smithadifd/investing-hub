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
from pathlib import Path

from hub.producers.common import (
    DEFAULT_WEEK_AHEAD_ROOT,
    STATUS_ABSENT,
    STATUS_DEGRADED,
    STATUS_EMPTY,
    STATUS_OK,
    WEEK_AHEAD,
    Call,
    Candidate,
    OpenCalls,
    ProducerReport,
    as_iso_date,
    file_mtime_iso,
    ledger_date,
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
        candidates.extend(_read_calls(calls_path).candidates)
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


def open_calls(root: Path | str | None = None) -> OpenCalls:
    """The ledger's open calls alone, for ``hub material``.

    Reads one file and writes nothing. The beats are left out: their reader is a script of
    week-ahead's own, and a page on one symbol has no use for them.
    """
    base = Path(root) if root is not None else DEFAULT_WEEK_AHEAD_ROOT
    if not base.is_dir():
        return OpenCalls([], not_read="the week-ahead folder is missing")
    path = base / "ledger" / "calls.md"
    if not path.is_file():
        return OpenCalls([], not_read="ledger/calls.md is missing")
    return _read_calls(path)


def _resolved(cells: list[str]) -> bool:
    return len(cells) > 3 and cells[3].lower() in _RESOLVED_STATES


def _is_separator(line: str) -> bool:
    """Whether ``line`` is the rule under a table's header; a row of empty cells is not."""
    if not line.startswith("|"):
        return False
    return all(re.fullmatch(r"\s*:?-+:?\s*", cell) for cell in line.strip("|").split("|"))


def _read_calls(path: Path) -> OpenCalls:
    """Each open call row in ``ledger/calls.md`` becomes one candidate.

    A line after the end of the table that starts with a bar is a stray row of it, unless it
    belongs to another table: a header, a separator, then lines that start with a bar, no gap.
    """
    out: list[Candidate] = []
    odd: list[str] = []
    columns = 0
    in_table = False
    in_other = False  # in another table, after the end of the table of calls
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = [raw.strip() for raw in text.splitlines()]
    # An empty file has no line, and then the added one has no partner.
    for line, following in zip(lines, [*lines[1:], ""], strict=False):
        if _TABLE_HEADERS.match(line):
            in_table = True
            columns = len(line.strip("|").split("|"))
            continue
        if in_table and _HEADER_SEPARATOR.match(line):
            continue
        if in_table and line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 4:
                odd.append(line)
                continue
            # The shape before the status: with too many cells the fourth may be part of the call.
            whole = len(cells) <= columns
            if not whole:
                odd.append(line)
            made, call, resolves_by = cells[0], cells[1], cells[2]
            made_iso = as_iso_date(made)
            resolves_iso = as_iso_date(resolves_by)
            if made_iso is None and resolves_iso is None:
                if whole and not _resolved(cells):
                    odd.append(line)
                continue
            # Open calls are the ones the ledger says are not yet resolved.
            if _resolved(cells):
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
                    call=Call(call, ledger_date(made), resolves_by) if whole else None,
                )
            )
            continue
        # A blank line or non-table line ends the table block, and any other table.
        if not line.startswith("|"):
            in_table = in_other = False
        elif columns:  # after the block's end
            in_other = in_other or _is_separator(following)
            cells = [c.strip() for c in line.strip("|").split("|")]
            # A line of another table is only taken for a call when it starts with a date.
            like_a_call = not in_other or as_iso_date(cells[0]) is not None
            if like_a_call and (len(cells) > columns or not _resolved(cells)):
                odd.append(line)
    return OpenCalls(out, tuple(odd), "" if columns else "ledger/calls.md has no table of calls")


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
