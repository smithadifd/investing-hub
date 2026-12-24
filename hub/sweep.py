"""The sweep: what it checked, then what it found.

``hub sweep`` is deterministic: no model and no network. It reads the cached IC context pack, the
store and the producers' files. Before it says what it found it says what it checked, in a
coverage block that comes first in the output and is stored with the run:

- ``pack``: fresh, stale (with its age) or missing;
- ``thesis``: how many thesis documents gave views, and how many gave none and why: skipped on
  purpose (every view ``Weight: skip``), malformed (no view headings, or views with no id or no
  weight) or unavailable (the document could not be read); by slug, titles only with ``--titles``;
- ``holdings``: symbols held in the pack that no view watches (symbols only with ``--titles``);
- ``views``: views with no visible held or watched item. The pack lists a watchlist item only when
  it has a target price or entry zones, so this check is always ``limited``;
- ``pack-limits``: the pack's own limits (at most twenty firings over seven days, at most thirty
  events over the next fourteen days) and the names its observations could not compare;
- ``producer:<name>``: each producer reached or not, with the date of its newest artifact;
- ``ic-writes``: IC writes left ``unknown`` (and any still ``pending``).

Grammar. Each check is ``ok``, ``limited`` (it ran within a stated limit of the pack) or
``not-run`` (with the reason). Coverage is ``complete`` only when every check in
``REQUIRED_CHECKS`` ran (``ok`` or ``limited``); a missing or ``not-run`` check makes it
``incomplete``, and so does a check that raised. A sweep that cannot open the store or write its
run record is ``failed`` and exits non-zero. An unexpected producer read or hook exception rolls
back consume, then records an incomplete run with every producer ``not-run``. Store failures
still fail the sweep, and process interruptions propagate after rollback without a run record.
Activity (``active`` or ``quiet``) is not the sweep's to set: the read sets it, and the store
refuses ``quiet`` beside anything but complete coverage. A missing pack is never read as
"nothing held".

Coverage gaps are findings too: an unmapped holding, a thesis document that gave no view or has
malformed views, or one that could not be read, and an IC write left ``unknown``. They go through
``store.record_finding`` (the one writer) with a low score, keyed by the symbol, the slug or the
write id, so a rerun updates them and never adds a second row.

Writes, in order (a real run; a dry run writes nothing at all):

1. ``hub.producers.consume`` stores the producers' candidates as findings, the beats as a
   baseline and moves the triage cursor. Its pre-commit hook appends candidate outcomes to
   ``sweep_reads`` and stores the coverage findings and run record (``sweep_runs``, named
   ``sweep-<date>``) with the theme-axis state from the positions board's structured fields
   (``theme_axes``) and the daily read's inputs (``read_inputs``: the views, and the fresh
   pack's rows). All these writes commit in the one transaction consume owns.
2. ``out/sweep/<date>.json`` and ``out/sweep/<date>.md`` are written atomically after the commit.

A failure or crash before step 1 commits rolls back the findings, beats, cursor and run record;
the rerun reads the same queue records and reports their refusals again. A stop after the commit
leaves the run recorded without its files; the rerun replaces the record and writes them.
For each date, every distinct (producer, outcome, reason, content-copy key) is retained in
append-only ``sweep_reads``. Counts measure content multiplicity, not arrivals: the highest
number of identical copies seen in a committed read. Queue keys use inbox name, raw line bytes
and whole-file copy number, never inode or offset. Re-read producers use evidence without its
timestamp, source id and copy number. Refusals keep a date incomplete even after a same-day fix;
summaries separate earlier refusals from this run. Previews merge by the same tuple in memory.
A second sweep waits on the store's writer lock or fails; no writer can overwrite prior reads.

The comparison baseline of a run is the newest stored run with an earlier date. A rerun for the
same date replaces its own row and keeps that baseline, and a dry run stores nothing, so neither
consumes it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import date as _date
from pathlib import Path

from hub import ic, letter, observations, producers, session_open, store
from hub.producers.common import (
    DEFAULT_MV_ANALYST_ROOT,
    DEFAULT_TRIAGE_QUEUE_DIR,
    DEFAULT_WEEK_AHEAD_ROOT,
    MV_ANALYST,
    STATUS_ABSENT,
    STATUS_DEGRADED,
    TRIAGE_QUEUE,
    WEEK_AHEAD,
    Candidate,
    ProducerReport,
    candidate_evidence_identity,
    file_mtime_iso,
    keyed_candidates,
)

SCHEMA = "investing-hub.sweep.v1"
# The schema version that carries the run record (migration 0010) with the theme-axis state and
# the daily read's inputs (migration 0012).
SWEEP_SCHEMA_VERSION = 12
DEFAULT_OUT_DIR = Path("out/sweep")
# The source identity of every coverage finding the sweep records.
SOURCE_IDENTITY = "sweep"
# Deterministic scores. Deciding what is worth reading is the read's job, not the sweep's: every
# producer candidate gets the same neutral score and every coverage gap a low one.
PRODUCER_SCORE = 0.5
COVERAGE_SCORE = 0.1

OK, LIMITED, NOT_RUN = "ok", "limited", "not-run"
CHECK_STATUSES = (OK, LIMITED, NOT_RUN)
COMPLETE, INCOMPLETE, FAILED = "complete", "incomplete", "failed"
COVERAGES = (COMPLETE, INCOMPLETE, FAILED)
ACTIVITIES = ("active", "quiet")

# The pack's own limits, as IC's context pack builder sets them.
FIRINGS_CAP, FIRINGS_DAYS = 20, 7
EVENTS_CAP, EVENTS_DAYS = 30, 14

KIND_THESIS = "coverage_thesis"
KIND_HOLDING = "coverage_unmapped_holding"
KIND_WRITE = "coverage_unknown_write"

PRODUCER_NAMES = (MV_ANALYST, WEEK_AHEAD, TRIAGE_QUEUE)
REQUIRED_CHECKS = (
    "pack",
    "thesis",
    "holdings",
    "views",
    "pack-limits",
    *(f"producer:{name}" for name in PRODUCER_NAMES),
    "ic-writes",
)

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class SweepError(Exception):
    """The sweep could not run: its coverage is ``failed``. The message is one line."""


def parse_date(text: str) -> _date:
    """``YYYY-MM-DD`` exactly; anything else (other widths, a time, spaces) raises ValueError."""
    if not isinstance(text, str) or _ISO_DATE.fullmatch(text) is None:
        raise ValueError(f"not a YYYY-MM-DD date: {text!r}")
    return _date.fromisoformat(text)


@dataclass(frozen=True)
class Check:
    """One line of the coverage block.

    ``summary`` and ``lines`` carry counts and slugs only; ``titled`` carries the lines that name
    titles, view ids or symbols, shown only with ``--titles`` and never stored.
    """

    name: str
    status: str
    summary: str
    lines: tuple[str, ...] = ()
    titled: tuple[str, ...] = ()
    data: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in CHECK_STATUSES:
            raise ValueError(f"check {self.name}: status {self.status!r} not in {CHECK_STATUSES}")


@dataclass(frozen=True)
class Gap:
    """A coverage gap the sweep records as a finding."""

    kind: str
    subject_key: str
    subject: str
    evidence: dict

    @property
    def evidence_identity(self) -> str:
        text = json.dumps(self.evidence, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass
class Sweep:
    """What one sweep checked and found."""

    date: _date
    dry_run: bool
    checks: list[Check]
    gaps: list[Gap]
    found: dict
    observations: dict
    candidates: list[dict]
    baseline: dict = field(default_factory=dict)
    read_inputs: dict = field(default_factory=dict)
    # None until a run reads the producers (and when mv-analyst was not read at all).
    theme_axes: dict | None = None

    @property
    def name(self) -> str:
        return f"sweep-{self.date.isoformat()}"

    @property
    def coverage(self) -> str:
        return coverage_of(self.checks)

    def check(self, name: str) -> Check | None:
        return next((c for c in self.checks if c.name == name), None)


def coverage_of(checks: list[Check]) -> str:
    """``complete`` only when every required check is present and ran; else ``incomplete``."""
    return INCOMPLETE if unchecked(checks) else COMPLETE


def unchecked(checks: list[Check]) -> list[str]:
    """One phrase per required check that is missing or did not run."""
    by_name = {c.name: c for c in checks}
    out = [f"{name} (missing)" for name in REQUIRED_CHECKS if name not in by_name]
    out += [f"{c.name} ({c.summary})" for c in checks if c.status == NOT_RUN]
    return out


def _age_text(age: timedelta) -> str:
    seconds = max(0, int(age.total_seconds()))
    days, rest = divmod(seconds, 86400)
    if days:
        return f"{days}d {rest // 3600}h"
    return f"{rest // 3600}h {rest % 3600 // 60}m"


def _symbol(row: object) -> str | None:
    if not isinstance(row, dict):
        return None
    value = row.get("symbol")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().upper()


# --- the checks ------------------------------------------------------------------------------


def check_pack(pack_dir: Path, now: datetime, warn_hours: float) -> tuple[Check, dict | None]:
    """The cached pack: fresh (``ok``), else ``not-run`` as stale, missing or of unknown age.

    The pack counts only when it and its meta agree on ``generated_at``; the age runs from the
    older of ``generated_at`` and ``fetched_at``. A stale pack is still returned (its contents
    are shown), but the check did not see the current book, so coverage is incomplete.
    """
    cached = ic.read_cached_pack(pack_dir)
    if cached is None:
        present = (pack_dir / ic.META_FILE).exists() or (pack_dir / ic.PACK_FILE).exists()
        reason = (
            "missing: the cached pack is unreadable or out of step with its meta"
            if present
            else "missing: no cached pack"
        )
        return Check(
            "pack", NOT_RUN, f"{reason} (run `hub ic pull`)", data={"state": "missing"}
        ), None
    pack, meta = cached
    generated = meta.get("generated_at")
    age = ic.cached_pack_age(meta, now)
    if age is None or age < -observations.CLOCK_SKEW:
        why = "generated_at or fetched_at missing" if age is None else "stamped later than now"
        return (
            Check(
                "pack",
                NOT_RUN,
                f"age unknown: {why} (run `hub ic pull`)",
                data={"state": "unknown", "generated_at": generated},
            ),
            pack,
        )
    data = {
        "generated_at": generated,
        "age_seconds": max(0, int(age.total_seconds())),
        "warn_hours": warn_hours,
    }
    if age > timedelta(hours=warn_hours):
        summary = f"stale: age {_age_text(age)}, older than {warn_hours:g}h (run `hub ic pull`)"
        return Check("pack", NOT_RUN, summary, data={"state": "stale", **data}), pack
    summary = f"fresh: age {_age_text(age)}, generated {generated}"
    return Check("pack", OK, summary, data={"state": "fresh", **data}), pack


def check_thesis(conn: sqlite3.Connection) -> tuple[Check, list[letter.View], list[Gap]]:
    """Every thesis document, classified: gave views, skipped on purpose, malformed, unavailable."""
    rows = conn.execute(
        "SELECT slug, title FROM documents WHERE kind = 'thesis' ORDER BY id"
    ).fetchall()
    docs: list[tuple[str | None, letter.DocumentViews]] = []
    for row in rows:
        try:
            body = store.get_document_revision(conn, row["slug"])["body"]
        except (store.StoreError, sqlite3.Error):
            body = None
        if not isinstance(body, str):
            body = None
        docs.append((row["title"], letter.classify_thesis_document(row["slug"], body)))

    views = [view for _, doc in docs for view in doc.views]
    counts = {outcome: 0 for outcome in letter.DOC_OUTCOMES}
    for _, doc in docs:
        counts[doc.outcome] += 1
    malformed_views = sum(len(doc.malformed) for _, doc in docs)
    skipped_views = sum(len(doc.skipped) for _, doc in docs)
    lines: list[str] = []
    titled: list[str] = []
    gaps: list[Gap] = []
    for title, doc in docs:
        if doc.outcome == letter.DOC_SKIPPED:
            lines.append(f"skipped on purpose: {doc.slug} ({doc.reason})")
        elif doc.outcome in (letter.DOC_MALFORMED, letter.DOC_UNAVAILABLE):
            lines.append(f"{doc.outcome}: {doc.slug} ({doc.reason})")
        for block in doc.malformed:
            if doc.outcome == letter.DOC_PARSED:
                lines.append(
                    f"malformed view in {doc.slug}: view {block.position} ({block.reason})"
                )
        if doc.outcome != letter.DOC_PARSED and title:
            titled.append(f"{doc.slug}: {title}")
        gap = _thesis_gap(doc)
        if gap is not None:
            gaps.append(gap)

    gave_none = len(docs) - counts[letter.DOC_PARSED]
    summary = (
        f"{len(docs)} thesis document(s): {counts[letter.DOC_PARSED]} gave {len(views)} view(s);"
        f" {gave_none} gave none ({counts[letter.DOC_SKIPPED]} skipped on purpose,"
        f" {counts[letter.DOC_MALFORMED]} malformed, {counts[letter.DOC_UNAVAILABLE]} unavailable)"
    )
    if malformed_views or skipped_views:
        summary += f"; views skipped on purpose {skipped_views}, malformed views {malformed_views}"
    data = {
        "documents": len(docs),
        "views": len(views),
        "documents_parsed": counts[letter.DOC_PARSED],
        "documents_skipped": counts[letter.DOC_SKIPPED],
        "documents_malformed": counts[letter.DOC_MALFORMED],
        "documents_unavailable": counts[letter.DOC_UNAVAILABLE],
        "views_skipped": skipped_views,
        "views_malformed": malformed_views,
    }
    # A document that could not be read was not checked at all.
    status = NOT_RUN if counts[letter.DOC_UNAVAILABLE] else OK
    if status == NOT_RUN:
        summary = f"{counts[letter.DOC_UNAVAILABLE]} could not be read; " + summary
    return Check("thesis", status, summary, tuple(lines), tuple(titled), data), views, gaps


def _thesis_gap(doc: letter.DocumentViews) -> Gap | None:
    blocks = [
        {"position": b.position, "outcome": b.outcome, "reason": b.reason} for b in doc.malformed
    ]
    if doc.outcome == letter.DOC_UNAVAILABLE:
        subject = f"thesis document {doc.slug} could not be read"
    elif doc.outcome == letter.DOC_MALFORMED:
        subject = f"thesis document {doc.slug} gives no view: {doc.reason}"
    elif doc.outcome == letter.DOC_PARSED and blocks:
        subject = f"thesis document {doc.slug} has {len(blocks)} malformed view(s)"
    else:
        return None
    evidence = {"slug": doc.slug, "outcome": doc.outcome, "reason": doc.reason}
    if blocks:
        evidence["malformed_views"] = blocks
    return Gap(KIND_THESIS, doc.slug, subject, evidence)


def check_holdings(
    pack: dict | None, views: list[letter.View], views_complete: bool = True
) -> tuple[Check, list[Gap], set[str] | None]:
    """Symbols held in the pack that no view watches. No pack: not run, never "nothing held".

    With ``views_complete`` false (a thesis document could not be read, or the thesis check
    failed) a holding's view may be the one that is missing: not run, and no gap is recorded.
    """
    if pack is None:
        summary = "not checked: no pack, so what is held is unknown (not 'nothing held')"
        return Check("holdings", NOT_RUN, summary), [], None
    rows = pack.get("positions")
    if not isinstance(rows, list):
        return Check("holdings", NOT_RUN, "not checked: the pack has no positions list"), [], None
    held: set[str] = set()
    unreadable = 0
    for row in rows:
        symbol = _symbol(row)
        if symbol is None:
            unreadable += 1
        else:
            held.add(symbol)
    if not views_complete:
        summary = (
            f"not checked: {len(held)} held symbol(s), but not every thesis document was read,"
            " so a holding's view may be the one missing"
        )
        return Check("holdings", NOT_RUN, summary, data={"held": len(held)}), [], held
    watched = {ticker.strip().upper() for view in views for ticker in view.watching}
    unmapped = sorted(held - watched)
    lines = ["held means the positions IC's trade log shows, which may not be the whole book"]
    if unreadable:
        lines.append(f"{unreadable} position row(s) without a symbol were not comparable")
    titled = (f"no mapped view: {', '.join(unmapped)}",) if unmapped else ()
    summary = f"{len(held)} held symbol(s) in the pack; {len(unmapped)} with no mapped view"
    data = {"held": len(held), "unmapped": len(unmapped), "unreadable_rows": unreadable}
    gaps = [
        Gap(KIND_HOLDING, s, f"held symbol {s} has no mapped view", {"symbol": s}) for s in unmapped
    ]
    status = LIMITED if unreadable else OK
    return Check("holdings", status, summary, tuple(lines), titled, data), gaps, held


def check_views(pack: dict | None, views: list[letter.View], held: set[str] | None) -> Check:
    """Views with no visible held or watched item: always limited by the pack's watchlist filter."""
    if pack is None or held is None:
        reason = "no pack" if pack is None else "the pack has no positions list"
        return Check("views", NOT_RUN, f"not checked: {reason}")
    targets = pack.get("watchlist_targets")
    if not isinstance(targets, list):
        return Check("views", NOT_RUN, "not checked: the pack has no watchlist_targets list")
    lines = [
        "limited: the pack lists a watchlist item only when it has a target price or entry"
        " zones, so a view can watch something the pack does not show"
    ]
    visible = {s for s in (_symbol(row) for row in targets) if s is not None}
    seen = held | visible
    lonely = [v for v in views if not ({t.strip().upper() for t in v.watching} & seen)]
    summary = f"{len(views)} view(s); {len(lonely)} with no visible held or watched item"
    titled = (
        (f"no visible held or watched item: {', '.join(v.id for v in lonely)}",) if lonely else ()
    )
    data = {"views": len(views), "no_visible_item": len(lonely), "visible_watched": len(visible)}
    return Check("views", LIMITED, summary, tuple(lines), titled, data)


def check_pack_limits(pack: dict | None) -> tuple[Check, dict]:
    """The pack's caps and windows, and the names its observations could not compare."""
    if pack is None:
        return Check("pack-limits", NOT_RUN, "not checked: no pack"), {}
    required = (*observations.SECTIONS, "recent_triggers", "upcoming_events")
    missing = [key for key in required if not isinstance(pack.get(key), list)]
    if missing:
        summary = f"not checked: the pack has no required list(s): {', '.join(missing)}"
        return Check("pack-limits", NOT_RUN, summary), {}
    try:
        generated = observations.pack_generation(pack)
        found, unkeyed = observations.extract(pack, generated)
    except observations.ObservationError as exc:
        return Check("pack-limits", NOT_RUN, f"not checked: {exc}"), {}
    ambiguous = sum(1 for o in found if o.ambiguous)
    comparable = len(found) - ambiguous
    not_comparable = ambiguous + unkeyed
    lines = [
        f"firings cover the last {FIRINGS_DAYS} days, at most {FIRINGS_CAP}",
        f"events cover the next {EVENTS_DAYS} days, at most {EVENTS_CAP}",
    ]
    counts: dict[str, int] = {}
    for key, label, cap in (
        ("recent_triggers", "firings", FIRINGS_CAP),
        ("upcoming_events", "events", EVENTS_CAP),
    ):
        counts[label] = len(pack[key])
        if counts[label] >= cap:
            lines.append(f"{label} capped: the pack lists {counts[label]}, its cap is {cap}")
    if not_comparable:
        lines.append(
            f"{not_comparable} name(s) not comparable: {ambiguous} repeated in the pack,"
            f" {unkeyed} without a key"
        )
    shown = {k: str(v) for k, v in counts.items()}
    summary = (
        f"firings {shown['firings']}, events {shown['events']};"
        f" names {comparable} comparable, {not_comparable} not comparable"
    )
    obs = {
        "generated_at": pack.get("generated_at"),
        "generation": observations.generation_key(generated),
        "pack_sha256": observations.pack_digest(pack),
        "items": len(found),
        "comparable": comparable,
        "ambiguous": ambiguous,
        "unkeyed": unkeyed,
    }
    data = {**counts, "comparable": comparable, "not_comparable": not_comparable}
    return Check("pack-limits", LIMITED, summary, tuple(lines), (), data), obs


def check_ic_writes(conn: sqlite3.Connection) -> tuple[Check, list[Gap]]:
    """IC writes left ``unknown`` (IC may have applied them) and any still ``pending``."""
    rows = conn.execute(
        "SELECT id, at, action, target, status FROM ic_writes"
        " WHERE status IN ('unknown', 'pending') ORDER BY id"
    ).fetchall()
    unknown = [r for r in rows if r["status"] == "unknown"]
    pending = [r for r in rows if r["status"] == "pending"]
    summary = f"{len(unknown)} left unknown, {len(pending)} still pending"
    if rows:
        summary += " (check IC before retrying)"
    lines = tuple(f"#{r['id']} {r['action']} ({r['status']}, {r['at']})" for r in rows)
    titled = tuple(f"#{r['id']} target {r['target']}" for r in rows)
    gaps = [
        Gap(
            KIND_WRITE,
            str(r["id"]),
            f"IC write #{r['id']} ({r['action']}) left unknown: check IC",
            {"ic_write_id": r["id"], "action": r["action"], "at": r["at"], "status": "unknown"},
        )
        for r in unknown
    ]
    data = {"unknown": len(unknown), "pending": len(pending)}
    return Check("ic-writes", OK, summary, lines, titled, data), gaps


def _newest_artifact(report: ProducerReport, root: Path | None) -> str | None:
    """Newest source-file modification date, independent of eligible candidates."""
    defaults = {
        MV_ANALYST: DEFAULT_MV_ANALYST_ROOT,
        WEEK_AHEAD: DEFAULT_WEEK_AHEAD_ROOT,
        TRIAGE_QUEUE: DEFAULT_TRIAGE_QUEUE_DIR,
    }
    patterns = {
        MV_ANALYST: (
            "index/calls.md",
            "index/attention.md",
            "index/themes.md",
            "analysis/*-analysis.md",
            "state/done/mv*",
        ),
        WEEK_AHEAD: ("ledger/calls.md", "beats.md"),
        TRIAGE_QUEUE: ("*.jsonl",),
    }
    base = root if root is not None else defaults[report.producer]
    return max(
        (
            file_mtime_iso(path)[:10]
            for pattern in patterns[report.producer]
            for path in base.glob(pattern)
            if path.is_file()
        ),
        default=None,
    )


def producer_checks(
    reports: list[ProducerReport],
    roots: dict[str, Path | None],
) -> list[Check]:
    """One check per producer: reached or not, and the date of its newest artifact.

    Refusal history is applied from ``sweep_reads`` after the current read's checks are built.
    """
    by_name = {r.producer: r for r in reports}
    out: list[Check] = []
    for name in PRODUCER_NAMES:
        check_name = f"producer:{name}"
        report = by_name.get(name)
        if report is None:
            out.append(Check(check_name, NOT_RUN, "not read"))
            continue
        newest = _newest_artifact(report, roots.get(name))
        data = {
            "status": report.status,
            "candidates": report.count,
            "newest_artifact": newest,
        }
        notes = tuple(report.notes)
        if report.status == STATUS_ABSENT:
            out.append(Check(check_name, NOT_RUN, "not reached: its root is absent", data=data))
        elif report.status == STATUS_DEGRADED:
            summary = (
                f"reached but degraded: {len(notes)} source note(s); newest artifact"
                f" {newest or 'none'}"
            )
            out.append(Check(check_name, NOT_RUN, summary, titled=notes, data=data))
        else:
            summary = f"reached: {report.count} candidate(s); newest artifact {newest or 'none'}"
            out.append(Check(check_name, OK, summary, titled=notes, data=data))
    return out


# --- what the daily read needs from this run ---------------------------------------------------


def read_inputs(
    pack_check: Check, pack: dict | None, views: list[letter.View], thesis: Check
) -> dict:
    """The daily read's inputs, stored with the run so the read never reads newer files.

    The views the run read, always; the pack rows the read uses only when the pack was fresh
    (``pack`` is None otherwise and ``pack_note`` says why).
    """
    out: dict = {
        "views": [
            {
                "id": v.id,
                "title": v.title,
                "weight": v.weight,
                "watching": list(v.watching),
                "beats": list(v.beats),
                "claim": v.claim,
            }
            for v in views
        ],
        "views_complete": thesis.status != NOT_RUN,
        "pack": None,
    }
    if pack is None or pack_check.status != OK:
        out["pack_note"] = pack_check.summary
        return out

    def rows(key: str, fields: tuple[str, ...]) -> list | None:
        value = pack.get(key)
        if not isinstance(value, list):
            return None
        return [{f: r.get(f) for f in fields} if isinstance(r, dict) else None for r in value]

    positions = pack.get("positions")
    held = (
        sorted({s for s in (_symbol(r) for r in positions) if s is not None})
        if isinstance(positions, list)
        else None
    )
    out["pack"] = {
        "generated_at": pack.get("generated_at"),
        "held": held,
        "events": rows(
            "upcoming_events", ("title", "event_type", "event_date", "symbol", "importance")
        ),
        "firings": rows("recent_triggers", ("alert_name", "symbol", "triggered_at")),
        "playbook": rows("triggers", ("name", "signal", "status", "tier")),
    }
    return out


def theme_axes(reports: list[ProducerReport]) -> dict | None:
    """This run's theme-axis state by slug, from the board's structured fields (never the summary).

    None when mv-analyst was not read, or not read whole: the daily read finds no theme change in
    such a run, so its board must not be the state that a later run is compared with. A slug that
    occurs twice on one board is left out, so it reads as a first sighting next time rather than as
    a change.
    """
    read = [r for r in reports if r.producer == MV_ANALYST]
    if not read or any(r.status == STATUS_DEGRADED for r in read):
        return None
    axes = [c for r in read for c in r.candidates if c.kind == "theme_axis" and c.axis is not None]
    slugs = Counter(c.axis.slug for c in axes)
    return {
        c.axis.slug: {
            "state": c.axis.state(),
            "identity": c.identity,
            "as_of": c.as_of,
            "source_path": c.source_path,
        }
        for c in axes
        if slugs[c.axis.slug] == 1
    }


# --- the run ---------------------------------------------------------------------------------


def _score(_candidate: Candidate) -> float:
    return PRODUCER_SCORE


def _outcome_rows(
    reports: list[ProducerReport], refused: tuple[producers.Refusal, ...]
) -> list[dict]:
    rejected = {(r.producer, r.key): r for r in refused}
    rows = []
    for candidate, key in keyed_candidates(reports):
        refusal = rejected.get((candidate.producer, key))
        rows.append(
            {
                "producer": candidate.producer,
                "kind": candidate.kind,
                "outcome": "refused" if refusal else "recorded",
                "reason": refusal.reason if refusal else "",
                "record_key": key,
                "source_id": candidate.source_id,
                "evidence_identity": candidate_evidence_identity(candidate),
                "line": refusal.line if refusal else "",
            }
        )
    return rows


def _guarded(name: str, run: Callable[[], tuple], fallback: tuple) -> tuple:
    """Run one check; a check that raises is ``not-run``, never a silent pass."""
    try:
        return run()
    except Exception as exc:
        check = Check(name, NOT_RUN, f"not run: {type(exc).__name__}: {exc}")
        return (check, *fallback)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def run_sweep(
    conn: sqlite3.Connection,
    *,
    on: _date,
    dry_run: bool,
    pack_dir: Path,
    now: datetime,
    pack_warn_hours: float,
    mv_analyst_root: Path | None = None,
    week_ahead_root: Path | None = None,
    triage_queue_dir: Path | None = None,
) -> Sweep:
    """Run every check, then (unless ``dry_run``) consume the producers and record the run.

    Raises :class:`SweepError` when the sweep fails: a store below schema 0010, a consume or a
    run record the store refuses (a locked store included). A dry run calls neither
    ``producers.consume`` nor ``store.record_finding`` and writes nothing.
    """
    if not dry_run:
        try:
            store.require_schema(conn, SWEEP_SCHEMA_VERSION, "sweep")
        except store.StoreError as exc:
            raise SweepError(str(exc)) from None
        if conn.in_transaction:
            raise SweepError("sweep: owns its transactions; the caller has one open")

    pack_check, pack = _guarded("pack", lambda: check_pack(pack_dir, now, pack_warn_hours), (None,))
    thesis, views, thesis_gaps = _guarded("thesis", lambda: check_thesis(conn), ([], []))
    holdings, holding_gaps, held = _guarded(
        "holdings", lambda: check_holdings(pack, views, thesis.status != NOT_RUN), ([], None)
    )
    (views_check,) = _guarded("views", lambda: (check_views(pack, views, held),), ())
    limits, obs = _guarded("pack-limits", lambda: check_pack_limits(pack), ({},))
    writes, write_gaps = _guarded("ic-writes", lambda: check_ic_writes(conn), ([],))
    inputs = read_inputs(pack_check, pack, views, thesis)

    roots = {
        MV_ANALYST: mv_analyst_root,
        WEEK_AHEAD: week_ahead_root,
        TRIAGE_QUEUE: triage_queue_dir,
    }
    reader = dict(
        mv_analyst_root=mv_analyst_root,
        week_ahead_root=week_ahead_root,
        triage_queue_dir=triage_queue_dir,
    )

    def build_sweep(reports: list[ProducerReport], found: dict) -> Sweep:
        found["candidates"] = sum(r.count for r in reports)
        result = Sweep(
            date=on,
            dry_run=dry_run,
            checks=[
                pack_check,
                thesis,
                holdings,
                views_check,
                limits,
                *producer_checks(reports, roots),
                writes,
            ],
            gaps=[*thesis_gaps, *holding_gaps, *write_gaps],
            found=found,
            observations=dict(obs),
            candidates=[],
            read_inputs=inputs,
        )
        if pack is not None and obs:
            try:
                recorded = _has_table(conn, "pack_generations") and observations.has_generation(
                    conn, pack
                )
            except sqlite3.Error:
                recorded = False
            result.observations["recorded"] = recorded
        return result

    def unread_sweep(exc: Exception) -> Sweep:
        result = build_sweep([], {"consumed": False})
        result.checks = [
            Check(c.name, NOT_RUN, f"not read: {type(exc).__name__}: {exc}")
            if c.name.startswith("producer:")
            else c
            for c in result.checks
        ]
        return result

    if dry_run:
        try:
            reports = producers.status_reports(conn=conn, **reader)
            refused = tuple(
                refusal
                for candidate, key in keyed_candidates(reports)
                if (refusal := producers.validate_candidate(candidate, key, _score(candidate)))
                is not None
            )
            preview = _outcome_rows(reports, refused)
            sweep = build_sweep(reports, {"consumed": False})
        except Exception as exc:
            sweep = unread_sweep(exc)
            preview, refused = [], ()
        sweep.found["coverage_findings"] = {"would_record": len(sweep.gaps)}
        try:
            prior = _read_rows(conn, on)
            merged = {_read_identity(row): row for row in prior}
            for row in preview:
                merged.setdefault(_read_identity(row), row)
            _apply_reads(sweep, list(merged.values()), prior, refused)
            if _has_table(conn, "sweep_runs"):
                sweep.baseline = _baseline(conn, sweep)
            else:
                sweep.baseline = {
                    "sweep": None,
                    "note": "no sweep_runs table (run `hub db migrate`)",
                }
        except sqlite3.Error as exc:
            sweep.baseline = {"sweep": None, "note": f"baseline not read: {exc}"}
        return sweep

    def record_run(connection: sqlite3.Connection, consumed: producers.ConsumeResult) -> None:
        nonlocal sweep
        found = {
            "consumed": True,
            "created": consumed.findings_created,
            "updated": consumed.findings_updated,
            "reopened": consumed.findings_reopened,
            "beats_baselined": consumed.beats_baselined,
        }
        sweep = build_sweep(consumed.reports, found)
        persist(
            connection,
            _outcome_rows(consumed.reports, consumed.refused),
            consumed.refused,
            consumed.reports,
        )

    def persist(
        connection: sqlite3.Connection,
        rows: list[dict],
        refused: tuple[producers.Refusal, ...],
        reports: list[ProducerReport],
    ) -> None:
        try:
            prior = _read_rows(connection, on)
            _write_reads(connection, on, rows, now)
            _apply_reads(sweep, _read_rows(connection, on), prior, refused)
            sweep.baseline = _baseline(connection, sweep)
            sweep.found["coverage_findings"] = _record_gaps(connection, sweep.gaps, now)
            sweep.theme_axes = theme_axes(reports)
            _write_run(connection, sweep, now)
        except (sqlite3.Error, store.StoreError) as exc:
            raise SweepError(f"run record not written: {exc}") from None

    try:
        producers.consume(conn, scorer=_score, now=now, before_commit=record_run, **reader)
    except (sqlite3.Error, store.StoreError) as exc:
        raise SweepError(f"producers consume not recorded: {exc}") from None
    except SweepError:
        raise
    except Exception as exc:
        # consume rolled back its findings, beats and cursor before returning the error.
        sweep = unread_sweep(exc)
        try:
            conn.execute("BEGIN IMMEDIATE")
            persist(conn, [], (), [])
            conn.execute("COMMIT")
        except BaseException as error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(error, SweepError) or not isinstance(error, Exception):
                raise
            raise SweepError(f"run record not written: {error}") from None
    return sweep


def _record_gaps(conn: sqlite3.Connection, gaps: list[Gap], now: datetime) -> dict:
    counts = {"recorded": 0, "created": 0, "updated": 0, "reopened": 0}
    for gap in gaps:
        write = store.record_finding(
            conn,
            kind=gap.kind,
            subject_key=gap.subject_key,
            source_identity=SOURCE_IDENTITY,
            subject=gap.subject,
            score=COVERAGE_SCORE,
            evidence=gap.evidence,
            evidence_identity=gap.evidence_identity,
            now=now,
        )
        counts["recorded"] += 1
        counts["created" if write.created else "updated"] += 1
        counts["reopened"] += int(write.reopened)
    return counts


def _baseline(conn: sqlite3.Connection, sweep: Sweep) -> dict:
    """The newest stored run with an earlier date, and the pack changes since its generation."""
    row = conn.execute(
        "SELECT name, sweep_date, pack_generation FROM sweep_runs WHERE sweep_date < ?"
        " ORDER BY sweep_date DESC LIMIT 1",
        (sweep.date.isoformat(),),
    ).fetchone()
    if row is None:
        return {"sweep": None, "note": "no earlier sweep"}
    out: dict = {"sweep": row["name"], "pack_generation": row["pack_generation"]}
    current = sweep.observations.get("generation") if sweep.observations.get("recorded") else None
    before = row["pack_generation"]
    if current is None:
        out["note"] = "this pack has no recorded generation (pull with --scheduled)"
    elif before is None:
        out["note"] = "the baseline sweep used no recorded pack generation"
    elif not conn.execute(
        "SELECT 1 FROM pack_generations WHERE generated_ts = ?", (before,)
    ).fetchone():
        out["note"] = "the baseline's pack generation is no longer stored"
    else:
        c = observations.read_changes(conn, current, before)
        out["comparison"] = {
            "items": c.items,
            "changes": len(c.changes),
            "unchanged": c.unchanged,
            "baselines": c.baselines,
            "rebaselined": c.rebaselined,
            "unknown": c.unknown,
            "ambiguous": c.ambiguous,
        }
    return out


def _check_record(check: Check) -> dict:
    return {
        "name": check.name,
        "status": check.status,
        "summary": check.summary,
        "lines": list(check.lines),
        "data": check.data,
    }


def _read_identity(row: dict) -> tuple[str, str, str, str]:
    return row["producer"], row["outcome"], row["reason"], row["record_key"]


def _read_rows(conn: sqlite3.Connection, on: _date) -> list[dict]:
    if not _has_table(conn, "sweep_reads"):
        return []
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM sweep_reads WHERE sweep_date = ?"
            " ORDER BY first_run_at, producer, outcome, reason, record_key",
            (on.isoformat(),),
        )
    ]


def _write_reads(conn: sqlite3.Connection, on: _date, rows: list[dict], now: datetime) -> None:
    """Plain conditional inserts under consume's write lock; existing tuples are untouched."""
    stamp = now.astimezone(UTC).isoformat()
    for row in rows:
        conn.execute(
            "INSERT INTO sweep_reads (sweep_date, producer, kind, outcome, reason, record_key,"
            " source_id, evidence_identity, line, first_run_at)"
            " SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS ("
            " SELECT 1 FROM sweep_reads WHERE sweep_date = ? AND producer = ?"
            " AND outcome = ? AND reason = ? AND record_key = ?)",
            (
                on.isoformat(),
                row["producer"],
                row["kind"],
                row["outcome"],
                row["reason"],
                row["record_key"],
                row["source_id"],
                row["evidence_identity"],
                row["line"],
                stamp,
                on.isoformat(),
                *_read_identity(row),
            ),
        )


def _apply_reads(
    sweep: Sweep,
    rows: list[dict],
    prior: list[dict],
    refused: tuple[producers.Refusal, ...],
) -> None:
    """Derive all refusal counts and accepted evidence from date-scoped outcome rows."""
    refusals = [row for row in rows if row["outcome"] == "refused"]
    totals = Counter(row["producer"] for row in refusals)
    earlier = Counter(row["producer"] for row in prior if row["outcome"] == "refused")
    current = Counter(row.producer for row in refused)
    sweep.found["refused"] = len(refusals)
    sweep.found["refused_lines"] = [row["line"] for row in refusals]
    sweep.candidates = [
        {key: row[key] for key in ("producer", "kind", "source_id", "evidence_identity")}
        for row in rows
        if row["outcome"] == "recorded"
    ]
    for i, check in enumerate(sweep.checks):
        if not check.name.startswith("producer:"):
            continue
        name = check.name.removeprefix("producer:")
        data = {**check.data, "refused": totals[name]}
        summary = check.summary
        if totals[name]:
            summary += (
                f"; refused earlier on {sweep.date}: {earlier[name]}"
                f"; refusing in this run: {current[name]}"
            )
        sweep.checks[i] = Check(
            check.name,
            NOT_RUN if totals[name] else check.status,
            summary,
            check.lines,
            check.titled,
            data,
        )


def _write_run(conn: sqlite3.Connection, sweep: Sweep, now: datetime) -> None:
    """Store the run; a rerun of the date replaces it.

    One thing stays: when the rerun has no theme state and a read was already made from the
    earlier run (``activity``), that run's state is kept, so its changes are not found again.
    """
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    evidence = {
        # Candidate outcomes live only in the append-only sweep_reads table.
        "gaps": [
            {"kind": g.kind, "subject_key": g.subject_key, "evidence_identity": g.evidence_identity}
            for g in sweep.gaps
        ],
    }
    generation = (
        sweep.observations.get("generation") if sweep.observations.get("recorded") else None
    )
    conn.execute(
        "INSERT INTO sweep_runs (name, sweep_date, coverage, activity, checks, observations,"
        " evidence, baseline_name, pack_generation, first_run_at, last_run_at, runs,"
        " theme_axes, read_inputs)"
        " VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)"
        " ON CONFLICT (sweep_date) DO UPDATE SET coverage = excluded.coverage, activity = NULL,"
        " checks = excluded.checks, observations = excluded.observations,"
        " evidence = excluded.evidence, baseline_name = excluded.baseline_name,"
        " pack_generation = excluded.pack_generation, last_run_at = excluded.last_run_at,"
        " runs = sweep_runs.runs + 1, theme_axes = COALESCE(excluded.theme_axes,"
        " CASE WHEN sweep_runs.activity IS NOT NULL THEN sweep_runs.theme_axes END),"
        " read_inputs = excluded.read_inputs",
        (
            sweep.name,
            sweep.date.isoformat(),
            sweep.coverage,
            json.dumps([_check_record(c) for c in sweep.checks], sort_keys=True),
            json.dumps({**sweep.observations, "baseline": sweep.baseline}, sort_keys=True),
            json.dumps(evidence, sort_keys=True),
            sweep.baseline.get("sweep"),
            generation,
            stamp,
            stamp,
            None if sweep.theme_axes is None else json.dumps(sweep.theme_axes, sort_keys=True),
            json.dumps(sweep.read_inputs, sort_keys=True),
        ),
    )


def open_readonly(db: Path) -> AbstractContextManager[sqlite3.Connection]:
    """The store opened for reading only, without creating any file beside it (dry runs)."""
    return session_open._open_readonly(db)


# --- output ----------------------------------------------------------------------------------


def _found_lines(sweep: Sweep, titles: bool) -> Iterator[str]:
    found = sweep.found
    if sweep.dry_run:
        yield (
            f"- producer candidates: {found.get('candidates', 0)} read (browsed, not consumed:"
            f" the triage cursor did not move); {found.get('refused', 0)} refused"
        )
        yield (
            f"- coverage findings: {found['coverage_findings']['would_record']} would be recorded"
        )
        if titles:
            yield from (f"  - refused: {line}" for line in found.get("refused_lines", ()))
    else:
        yield (
            f"- producer candidates: {found.get('candidates', 0)} read;"
            f" {found.get('created', 0)} new, {found.get('updated', 0)} updated,"
            f" {found.get('reopened', 0)} reopened; {found.get('refused', 0)} refused"
        )
        if titles:
            yield from (f"  - refused: {line}" for line in found.get("refused_lines", ()))
        gaps = found.get("coverage_findings", {})
        yield (
            f"- coverage findings: {gaps.get('recorded', 0)} recorded;"
            f" {gaps.get('created', 0)} new, {gaps.get('updated', 0)} updated,"
            f" {gaps.get('reopened', 0)} reopened"
        )
    base = sweep.baseline
    if base.get("sweep") is None:
        yield f"- pack observations: no baseline ({base.get('note', 'no earlier sweep')})"
    elif "comparison" in base:
        c = base["comparison"]
        yield (
            f"- pack observations since {base['sweep']}: {c['items']} items, {c['changes']}"
            f" changes, {c['unchanged']} unchanged, {c['baselines']} baselines,"
            f" {c['rebaselined']} rebaselined, {c['unknown']} unknown, {c['ambiguous']} ambiguous"
        )
    else:
        yield f"- pack observations since {base['sweep']}: not compared ({base.get('note')})"


def render(sweep: Sweep, *, titles: bool = False) -> str:
    """The sweep as Markdown: the coverage block first, then what it found."""
    on = sweep.date.isoformat()
    lines = [f"# Sweep {on}", ""]
    if sweep.dry_run:
        lines += ["Dry run: nothing was written and the producers were not consumed.", ""]
    lines += ["## Coverage", ""]
    missing = unchecked(sweep.checks)
    if missing:
        lines.append(f"coverage: {INCOMPLETE} (not checked: {'; '.join(missing)})")
    else:
        lines.append(f"coverage: {COMPLETE} (every check ran)")
    lines.append("activity: unset (the read sets it)")
    lines.append("")
    hidden = False
    for check in sweep.checks:
        lines.append(f"- {check.name} [{check.status}]: {check.summary}")
        lines += [f"  - {line}" for line in check.lines]
        if titles:
            lines += [f"  - {line}" for line in check.titled]
        elif check.titled:
            hidden = True
    if hidden:
        lines += ["", "Titles, view ids and symbols are hidden; pass --titles to show them."]
    lines += ["", "## Found", ""]
    lines += list(_found_lines(sweep, titles))
    return "\n".join(lines) + "\n"


def to_json(sweep: Sweep, *, titles: bool = False) -> dict:
    """The JSON twin of :func:`render`: the same content, the same rule for titles."""
    checks = []
    for check in sweep.checks:
        record = _check_record(check)
        if titles:
            record["titled"] = list(check.titled)
        checks.append(record)
    found = {k: v for k, v in sweep.found.items() if titles or k != "refused_lines"}
    return {
        "schema": SCHEMA,
        "name": sweep.name,
        "date": sweep.date.isoformat(),
        "dry_run": sweep.dry_run,
        "coverage": sweep.coverage,
        "unchecked": unchecked(sweep.checks),
        "activity": None,
        "titles": titles,
        "checks": checks,
        "found": found,
        "observations": sweep.observations,
        "baseline": sweep.baseline,
    }


def write_outputs(sweep: Sweep, out_dir: Path, *, titles: bool = False) -> tuple[Path, Path]:
    """Write ``<date>.json`` then ``<date>.md`` atomically, replacing any earlier pair."""
    if sweep.dry_run:
        raise ValueError("write_outputs: a dry run writes nothing")
    on = sweep.date.isoformat()
    json_path = Path(out_dir) / f"{on}.json"
    md_path = Path(out_dir) / f"{on}.md"
    payload = json.dumps(to_json(sweep, titles=titles), indent=2, sort_keys=True) + "\n"
    letter.write_text_atomic(json_path, payload)
    letter.write_text_atomic(md_path, render(sweep, titles=titles))
    return md_path, json_path
