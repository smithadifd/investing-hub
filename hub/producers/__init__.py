"""Read-only adapters that turn producer files into stage-0 candidates.

Each adapter reads the producer's files in place and returns candidates carrying
at least ``producer``, ``kind``, ``summary``, ``source_path``, ``as_of`` and a
stable ``source_id``, plus a ``deadline`` (ISO date) and ``theme`` slug where the
source has them as structured fields. None of them write, rename, move or delete
anything in the producer's tree: the hub is a consumer of mv-analyst, week-ahead
and the morning brief's investing-triage queue, and the contract with all three
is one-directional. None of them write to the hub store either.

Two entry points:

* ``status_reports`` is the browse, used by ``hub session-open`` and
  ``hub producers list``. It writes nothing: given a connection it reads the
  triage cursor to show what has not been consumed, and that is all.
* ``consume`` is the stateful read, for the sweep to call. It owns one
  transaction in which it stores every candidate as a finding (through
  ``hub.store.record_finding``), records the producer's beats as a silent
  baseline, advances the triage cursor and calls an optional pre-commit hook.
  Either all of it commits or none.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from hub import store
from hub.producers.common import (
    DEFAULT_MV_ANALYST_ROOT,
    DEFAULT_TRIAGE_QUEUE_DIR,
    DEFAULT_WEEK_AHEAD_ROOT,
    MV_ANALYST,
    STATUS_ABSENT,
    STATUS_DEGRADED,
    STATUS_EMPTY,
    STATUS_OK,
    TRIAGE_QUEUE,
    WEEK_AHEAD,
    Candidate,
    ProducerReport,
    candidate_evidence,
    candidate_evidence_identity,
    keyed_candidates,
)
from hub.producers.mv_analyst import mv_analyst_candidates
from hub.producers.triage_queue import read_triage_queue, triage_queue_candidates, write_cursor
from hub.producers.week_ahead import read_week_ahead, week_ahead_candidates

__all__ = [
    "Candidate",
    "ConsumeResult",
    "ProducerReport",
    "DEFAULT_MV_ANALYST_ROOT",
    "DEFAULT_WEEK_AHEAD_ROOT",
    "DEFAULT_TRIAGE_QUEUE_DIR",
    "MV_ANALYST",
    "WEEK_AHEAD",
    "TRIAGE_QUEUE",
    "STATUS_OK",
    "STATUS_ABSENT",
    "STATUS_EMPTY",
    "STATUS_DEGRADED",
    "consume",
    "mv_analyst_candidates",
    "triage_queue_candidates",
    "week_ahead_candidates",
    "status_reports",
]

# Scores one candidate for the findings table; the sweep supplies it.
Scorer = Callable[[Candidate], float]


def status_reports(
    *,
    mv_analyst_root: Path | str | None = None,
    week_ahead_root: Path | str | None = None,
    triage_queue_dir: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[ProducerReport]:
    """Browse the three producers against their (overridable) roots. Writes nothing.

    With ``conn`` the triage queue shows only the records past the stored
    cursor; the cursor itself is never moved here, and no beat or finding is
    written. Without it (the session-open path) every record is shown.
    """
    return [
        mv_analyst_candidates(mv_analyst_root),
        week_ahead_candidates(week_ahead_root),
        triage_queue_candidates(triage_queue_dir, conn=conn),
    ]


class Refusal(NamedTuple):
    """A refused content copy; the reason is part of its append-only sweep identity."""

    producer: str
    kind: str
    key: str
    reason: str
    line: str


def finding_fields(candidate: Candidate, score: float) -> dict:
    """The same non-writing validation inputs for consume and sweep previews."""
    return dict(
        kind=candidate.kind,
        subject_key=candidate.source_id,
        source_identity=candidate.producer,
        score=score,
        evidence=candidate_evidence(candidate),
        evidence_identity=candidate_evidence_identity(candidate),
        deadline=candidate.deadline,
        theme=candidate.theme,
    )


def validate_candidate(candidate: Candidate, key: str, score: float) -> Refusal | None:
    """Return the refusal, if any, without opening a transaction or writing a finding."""
    if not candidate.source_id.strip():
        reason = "no source id"
    else:
        try:
            store.validate_finding(**finding_fields(candidate, score))
        except store.StoreError as exc:
            reason = str(exc)
        else:
            return None
    return refusal(candidate, key, reason)


def refusal(candidate: Candidate, key: str, reason: str) -> Refusal:
    return Refusal(
        candidate.producer,
        candidate.kind,
        key,
        reason,
        f"{candidate.producer} {candidate.kind}: {reason} — {candidate.summary}",
    )


@dataclass(frozen=True)
class ConsumeResult:
    """What one ``consume`` stored."""

    reports: list[ProducerReport]
    findings_created: int
    findings_updated: int
    findings_reopened: int
    beats_baselined: int
    # Refused candidates write no finding; the sweep records these in its pre-commit hook.
    refused: tuple[Refusal, ...]


def consume(
    conn: sqlite3.Connection,
    *,
    scorer: Scorer,
    mv_analyst_root: Path | str | None = None,
    week_ahead_root: Path | str | None = None,
    triage_queue_dir: Path | str | None = None,
    now: datetime | None = None,
    before_commit: Callable[[sqlite3.Connection, ConsumeResult], None] | None = None,
) -> ConsumeResult:
    """The stateful producer read: candidates, beats and the triage cursor in one transaction.

    mv-analyst and week-ahead are read before the transaction (they touch no
    hub state). Then ``BEGIN IMMEDIATE`` takes the store's write lock, so a
    second consumer waits rather than reading the same cursor; the triage
    queue is read against the cursor, every candidate is recorded as a
    finding, the beats are recorded as a baseline and the cursor moves.
    ``before_commit(conn, result)``, if supplied, runs after those writes and
    before the one ``COMMIT``, so a caller can record the result atomically.
    Any exception, including ``BaseException`` from the hook, rolls all of it
    back, and a rerun reads the same records again; recording is keyed, so a
    rerun after a commit never duplicates a finding. The store must be at
    schema 0008 (``hub db migrate``); nothing is migrated here.

    The cursor also advances past refused triage candidates: they are not
    re-read. Callers must treat ``ConsumeResult.refused`` as needing attention.
    """
    store.require_schema(conn, store.FINDINGS_SCHEMA_VERSION, "producers consume")
    if conn.in_transaction:
        raise store.StoreError("producers consume: owns its transaction; caller has one open")
    mv_report = mv_analyst_candidates(mv_analyst_root)
    wa_report, beats = read_week_ahead(week_ahead_root)
    created = updated = reopened = baselined = 0
    refused: list[Refusal] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        tq_report, cursor_updates = read_triage_queue(triage_queue_dir, conn)
        reports = [mv_report, wa_report, tq_report]
        for candidate, key in keyed_candidates(reports):
            score = scorer(candidate)
            rejected = validate_candidate(candidate, key, score)
            if rejected is not None:
                refused.append(rejected)
                continue
            try:
                write = store.record_finding(
                    conn,
                    subject=candidate.summary,
                    now=now,
                    **finding_fields(candidate, score),
                )
            except store.StoreError as exc:
                refused.append(refusal(candidate, key, str(exc)))
                continue
            if write.created:
                created += 1
            else:
                updated += 1
            if write.reopened:
                reopened += 1
        for name, weight in beats:
            if store.record_beat_baseline(conn, name, weight, now=now):
                baselined += 1
        for update in cursor_updates:
            write_cursor(conn, update)
        result = ConsumeResult(
            reports=reports,
            findings_created=created,
            findings_updated=updated,
            findings_reopened=reopened,
            beats_baselined=baselined,
            refused=tuple(refused),
        )
        if before_commit is not None:
            before_commit(conn, result)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return result
