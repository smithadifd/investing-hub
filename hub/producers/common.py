"""Shared types and constants for the producer adapters.

A ``Candidate`` is one stage-0 finding from a producer, ready to score in the
sweep. A ``ProducerReport`` is the full read of one producer — its candidates
plus a status code session-open renders as one line.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

MV_ANALYST = "mv-analyst"
WEEK_AHEAD = "week-ahead"
TRIAGE_QUEUE = "triage-queue"

# Default roots are the data homes the three producers actually write to, not the
# development checkouts; every adapter accepts an override (config or test fixture).
DEFAULT_MV_ANALYST_ROOT = Path.home() / "mv-analyst"
DEFAULT_WEEK_AHEAD_ROOT = Path.home() / "week-ahead"
DEFAULT_TRIAGE_QUEUE_DIR = Path.home() / "brief" / "investing-triage-queue"

STATUS_OK = "ok"
STATUS_ABSENT = "absent"
STATUS_EMPTY = "empty"
# One contracted source could not be read (a missing positions board, a failed
# beats reader): the other sources still yielded candidates, and the failure is
# said out loud in the status line rather than folded into "ok".
STATUS_DEGRADED = "degraded"


def as_iso_date(value: str) -> str | None:
    """Return ``YYYY-MM-DDT00:00:00Z`` for an ISO date cell, else None."""
    value = value.strip()
    if not value:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return f"{value}T00:00:00Z"


def file_mtime_iso(path: Path) -> str:
    """The file's mtime as a UTC ISO timestamp — provenance for a generated file with no date."""
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def truncate(text: str, width: int = 200) -> str:
    """Clip to ``width`` with a plain ``...`` tail."""
    return text if len(text) <= width else text[: width - 3] + "..."


@dataclass(frozen=True)
class AxisPosition:
    """One position row of a theme axis on the positions board, as the board states it."""

    guest: str
    position: str
    since: str
    episode: str


@dataclass(frozen=True)
class ThemeAxis:
    """One axis block of the positions board as structured fields, never the summary text.

    The daily read stores :meth:`state` per sweep run, keyed by ``slug``, and compares it with
    the slug's earlier state; the candidate's ``summary`` is truncated and is never parsed back.
    """

    slug: str
    title: str
    positions: tuple[AxisPosition, ...] = ()

    def state(self) -> dict:
        return {
            "title": self.title,
            "positions": [
                {
                    "guest": p.guest,
                    "position": p.position,
                    "since": p.since,
                    "episode": p.episode,
                }
                for p in self.positions
            ],
        }


@dataclass(frozen=True)
class Candidate:
    """One stage-0 finding from a producer, ready to score in the sweep.

    ``source_path`` is the file the adapter read; ``as_of`` is the timestamp the
    producer stamped it with. ``producer`` distinguishes the three adapters in
    logs and downstream scoring.

    ``identity`` is a short stable fingerprint of the source content the
    candidate was built from — empty when the summary already changes with the
    content. Stage 0 tells two reads apart by candidate equality, so a curated
    source that moved must move the candidate, not just its timestamps.

    ``source_id`` is the stable id of the thing in its source (a message id, an
    axis slug, an episode, a ledger row's date and text): it keys the finding,
    and it never changes when the content does. ``identity`` (or, when empty, a
    hash of the content) is the evidence identity instead. ``deadline`` is an
    ISO date (``YYYY-MM-DD``) the source states as a field, and ``theme`` a
    theme slug the source states as a field; both are None otherwise.
    """

    producer: str
    kind: str
    summary: str
    source_path: str
    as_of: str
    identity: str = ""
    source_id: str = ""
    deadline: str | None = None
    theme: str | None = None
    # Queue content key, including its copy number across the whole file.
    record_key: str = ""
    # A ``theme_axis`` candidate's structured board fields; not part of its evidence.
    axis: ThemeAxis | None = None


def candidate_evidence(candidate: Candidate) -> dict[str, str]:
    """The evidence a finding built from ``candidate`` carries (never empty)."""
    evidence = {
        "producer": candidate.producer,
        "kind": candidate.kind,
        "summary": candidate.summary,
        "source_path": candidate.source_path,
        "as_of": candidate.as_of,
    }
    if candidate.identity:
        evidence["identity"] = candidate.identity
    if candidate.deadline is not None:
        evidence["deadline"] = candidate.deadline
    if candidate.theme is not None:
        evidence["theme"] = candidate.theme
    return evidence


def candidate_evidence_identity(candidate: Candidate) -> str:
    """The candidate's content fingerprint: ``identity`` when the adapter set one.

    Otherwise a short hash of the content fields (summary, deadline, theme).
    ``as_of`` is left out: for some sources it is a file mtime, and touching a
    file must not reopen a dismissed finding.
    """
    if candidate.identity:
        return candidate.identity
    content = json.dumps(
        [candidate.summary, candidate.deadline, candidate.theme], ensure_ascii=True
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


# What a source item is now. Podcasts are always open: their levels do not expire yet.
ROW_OPEN = "open"
ROW_ENDED = "ended"
ROW_UNCLEAR = "unclear"


# Why a whole source could not be read. Fixed text: it names no path and no file.
SOURCE_PROBLEMS = {
    "ledger-unreadable": "the calls ledger is not readable",
    "ledger-columns": "the calls ledger has other columns",
    "ledger-no-table": "the calls ledger has no calls table",
    "no-analyses": "no analysis folder",
}


class SourceUnreadable(ValueError):
    """A whole source could not be read, so nothing can be said about any of its items."""

    def __init__(self, source: str, problem: str) -> None:
        super().__init__(f"{source}: {SOURCE_PROBLEMS[problem]}")
        self.problem = problem


@dataclass(frozen=True)
class SourceItem:
    """One thing a source wrote, whole, for a reader of its text. Not a :class:`Candidate`.

    ``written`` is the date the source itself states, or None: never a file's modification date.
    ``state`` is ``open``, ``ended`` or ``unclear``. ``transcript`` is the episode's transcript
    where there is one. ``problem`` says why the item could not be read; its text is then empty.
    """

    source: str
    item_id: str
    written: date | None
    text: str
    state: str = ROW_OPEN
    transcript: str | None = None
    problem: str | None = None


def as_date(value: str) -> date | None:
    """The date of an ISO date cell, else None."""
    iso = as_iso_date(value)
    return date.fromisoformat(iso[:10]) if iso is not None else None


@dataclass(frozen=True)
class ProducerReport:
    """The full read of one producer: its candidates plus a status for session-open.

    ``notes`` carry what a plain count cannot: a source that was missing or
    failed, or a producer-side warning worth reading (an ambiguous duplicate
    beat name). Session-open and ``hub producers list`` fold them into the one
    status line per producer instead of dropping them.
    """

    producer: str
    candidates: list[Candidate]
    status: str
    notes: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        return len(self.candidates)


def keyed_candidates(reports: list[ProducerReport]) -> Iterator[tuple[Candidate, str]]:
    """Content multiplicity per read; timestamps and cursor positions are not record keys."""
    copies: Counter[str] = Counter()
    for report in reports:
        for candidate in report.candidates:
            if candidate.record_key:
                yield candidate, candidate.record_key
                continue
            evidence = candidate_evidence(candidate)
            del evidence["as_of"]
            content = json.dumps([evidence, candidate.source_id], sort_keys=True, ensure_ascii=True)
            n = copies[content]
            copies[content] += 1
            key = hashlib.sha256(json.dumps([content, n]).encode()).hexdigest()
            yield candidate, key
