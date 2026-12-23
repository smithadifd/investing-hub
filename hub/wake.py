"""The wake: notice a finished analysis, run the hub's steps on it once, remember what was done.

``hub wake`` is made to be run often by a scheduler. It reads the "finished" markers of the two
sources that wake the hub (week-ahead and mv-analyst), and runs the one step that exists today,
the sweep, when a landing or the daily run is due. It uses no model, no network and no token.

Invariant: a landing or a daily run is ``done`` only when its sweep was recorded, the sweep's two
files were written, its source (for a daily run: every source) was read completely and nothing
changed while reading. Everything else stays due and is shown by ``hub session-open``.

A landing is a source, a marker name and the marker's exact content (sha256). Statuses, in
``wake_steps`` (the store's triggers refuse any other change):

- a landing: ``baseline`` (there when its source started; never processed one by one), ``open``,
  ``failed``, ``done``, ``superseded`` (its marker has other content now; ``open`` again when the
  marker goes back to its content);
- a daily run (one per local date): ``open``, ``failed``, ``done``, ``lapsed`` (its date is over);
- a marker folder that cannot be read (one per source and local date): ``failed``, ``done``
  (and ``failed`` again when it goes away again on that date).

:data:`OPEN_STATUSES` with :func:`open_steps` is the only answer to "what is still due".

Order of a run, and what a stop leaves behind:

1. intake, one transaction: starting points, new and returned landings, superseded and lapsed
   rows, the day's daily run. A stop before its commit leaves nothing, and the next wake does it
   again.
2. the attempt is stored on every row it counts for (with the one attempt without quiet, when
   this is one). A stop after it uses that attempt up; the rows stay due.
3. the sweep, which commits its own transaction and then writes its files. Findings are keyed and
   a sweep replaces its own date's run, so doing it again adds nothing twice.
4. the results, one row and one transaction at a time, oldest landing first. A stop leaves the
   remaining rows due.

With ``digest.mode: preview`` the change digest (``hub/digest.py``) joins in twice: it compares
what the sweep read with its own baseline between 3 and 4, and at the end of every wake it makes
the decision of the date it is then, when that date's daily run is done. With the mode off no
digest is handed in and nothing here differs.

Concurrent writers: ``hub wake`` and ``hub sweep`` exclude each other with :func:`run_lock`. The
sources can write at any time; their files are compared before and after the sweep.

Markers are untrusted input: a name outside the source's pattern is ignored, a bounded number of
bytes is read, a symbolic link is not followed, and no marker text is stored or printed.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import re
import sqlite3
import stat
import tempfile
import time as _time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import date as _date
from datetime import time as _clock_time
from pathlib import Path
from typing import TYPE_CHECKING

from hub import session_open, store
from hub.producers.common import (
    DEFAULT_MV_ANALYST_ROOT,
    DEFAULT_WEEK_AHEAD_ROOT,
    MV_ANALYST,
    STATUS_EMPTY,
    STATUS_OK,
    WEEK_AHEAD,
)

if TYPE_CHECKING:
    from hub.digest import Digest

# The schema version that carries the wake's tables (migration 0015).
WAKE_SCHEMA_VERSION = 15
STEP = "sweep"
LANDING, DAILY, FOLDER = "landing", "daily", "folder"
# Due, both of them: seen and not attempted to an end yet, or attempted and failed.
OPEN_STATUSES = ("open", "failed")

SAME_DAY, NEXT_DAY, LATE = "same day", "next day", "late"

# In the instance directory: the one the command runs in, which also holds the output folder.
LOCK_FILE = Path("data") / "wake.lock"
SWEEP_LOCK_WAIT = 60.0  # seconds a `hub sweep` typed by hand waits for a running wake
_LOCK_POLL = 0.5

MARKER_DIR = Path("state") / "done"
MARKER_MAX_BYTES = 64 * 1024
# A marker's timestamp line, exactly: seconds and an offset are required. Any other text (no
# offset, extra spaces, a label) is not a readable time, and the landing time is then estimated.
_TIMESTAMP = re.compile(
    r"20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})", re.ASCII
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

WAIT_QUIET = "waiting until both sources are quiet"
WAIT_MARKER = "waiting for its marker"


class LockHeld(Exception):
    """Another wake or sweep holds the lock."""


@dataclass(frozen=True)
class Rules:
    """The settings of a wake."""

    quiet: timedelta = timedelta(minutes=20)
    # A landing older than this gets one attempt without quiet; also how long a marker may be
    # gone before session-open says so, and what separates "next day" from "late".
    limit: timedelta = timedelta(hours=3)
    daily_from: _clock_time = _clock_time(9, 15)
    daily_unquiet_from: _clock_time = _clock_time(12, 0)
    job_warn: timedelta = timedelta(hours=24)


DEFAULT_RULES = Rules()


def utc_now() -> datetime:
    return datetime.now(UTC)


def local_date(moment: datetime, zone: tzinfo | None = None) -> _date:
    """The date ``moment`` falls on in ``zone`` (None: the machine's own time zone)."""
    return moment.astimezone(zone).date()


def _stamp(moment: datetime, zone: tzinfo | None) -> str:
    return moment.astimezone(zone).isoformat()


def _instant(text: str) -> datetime:
    """A stored time as an instant in UTC, so that differences are never wall-clock ones."""
    return datetime.fromisoformat(text).astimezone(UTC)


def timeliness(
    landed: datetime, done: datetime, zone: tzinfo | None = None, rules: Rules = DEFAULT_RULES
) -> str:
    """``same day``, ``next day`` (a later date, within the limit) or ``late``."""
    if local_date(done, zone) == local_date(landed, zone):
        return SAME_DAY
    if done.astimezone(UTC) - landed.astimezone(UTC) <= rules.limit:
        return NEXT_DAY
    return LATE


# --- the sources ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    """One source that wakes the hub: its root, its marker names and the files the hub reads."""

    name: str
    root: Path
    marker: re.Pattern[str]
    files: tuple[str, ...]
    dated: bool = False

    def accepts(self, name: str) -> bool:
        if self.marker.fullmatch(name) is None:
            return False
        if self.dated:
            try:
                _date.fromisoformat(name)
            except ValueError:
                return False
        return True


def default_sources(
    *, mv_analyst_root: Path | None = None, week_ahead_root: Path | None = None
) -> tuple[Source, ...]:
    """The sources that wake the hub. A new one is one more entry here."""
    return (
        Source(
            WEEK_AHEAD,
            Path(week_ahead_root or DEFAULT_WEEK_AHEAD_ROOT),
            re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII),
            ("ledger/calls.md", "beats.md"),
            dated=True,
        ),
        Source(
            MV_ANALYST,
            Path(mv_analyst_root or DEFAULT_MV_ANALYST_ROOT),
            re.compile(r"mv[1-9]\d{0,5}", re.ASCII),
            (
                "index/calls.md",
                "index/attention.md",
                "index/themes.md",
                "analysis/*-analysis.md",
            ),
        ),
    )


@dataclass(frozen=True)
class Marker:
    sha256: str
    size: int
    mtime_ns: int
    # The time the marker states, or None when it states none that can be read.
    stated: datetime | None


@dataclass(frozen=True)
class Scan:
    """What one source holds at one moment. Two equal scans mean that nothing changed between."""

    # Why the markers cannot be trusted (no folder, a marker that cannot be read), or None.
    problem: str | None
    markers: dict[str, Marker]
    files: dict[str, tuple[int, int]]
    missing: tuple[str, ...]

    def quiet_at(self, now: datetime, quiet: timedelta) -> bool:
        """Nothing changed within ``quiet`` before ``now``; times later than it are ignored."""
        now_ns = (now - _EPOCH) // timedelta(microseconds=1) * 1000
        quiet_ns = quiet // timedelta(microseconds=1) * 1000
        times = [m.mtime_ns for m in self.markers.values()]
        times += [mtime_ns for _, mtime_ns in self.files.values()]
        return all(t > now_ns or now_ns - t >= quiet_ns for t in times)


def _stated_time(data: bytes) -> datetime | None:
    """The first line that is exactly a timestamp with an offset, else None."""
    for line in data.decode("utf-8", errors="replace").splitlines():
        if _TIMESTAMP.fullmatch(line) is not None:
            try:
                return datetime.fromisoformat(line)
            except ValueError:
                return None
    return None


def _read_marker(path: Path) -> Marker:
    """Read one marker; anything but a small regular file raises ``OSError``."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        data = b""
        while len(data) <= MARKER_MAX_BYTES:
            chunk = os.read(fd, MARKER_MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > MARKER_MAX_BYTES:
            raise OSError(errno.EFBIG, "too large for a marker")
    finally:
        os.close(fd)
    return Marker(hashlib.sha256(data).hexdigest(), len(data), info.st_mtime_ns, _stated_time(data))


def scan(source: Source) -> Scan:
    """The source's markers and files now. Reads only."""
    problem = None
    markers: dict[str, Marker] = {}
    folder = source.root / MARKER_DIR
    try:
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries)
    except (FileNotFoundError, NotADirectoryError):
        names, problem = [], "the marker folder is missing"
    except OSError:
        names, problem = [], "the marker folder cannot be read"
    unreadable = 0
    for name in names:
        if not source.accepts(name):
            continue
        try:
            markers[name] = _read_marker(folder / name)
        except FileNotFoundError:
            continue  # taken away since the folder was listed
        except OSError:
            unreadable += 1
    if unreadable:
        problem = f"{unreadable} marker(s) cannot be read"

    files: dict[str, tuple[int, int]] = {}
    missing = []
    for pattern in source.files:
        found = False
        for path in sorted(source.root.glob(pattern)):
            try:
                info = path.stat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                files[str(path.relative_to(source.root))] = (info.st_size, info.st_mtime_ns)
                found = True
        if not found:
            missing.append(pattern)
    return Scan(problem, markers, files, tuple(missing))


def _scan_all(sources: Sequence[Source]) -> dict[str, Scan]:
    return {source.name: scan(source) for source in sources}


# --- the lock ---------------------------------------------------------------------------------


def lock_path() -> Path:
    """The instance's one lock file, whatever database a command is given.

    Two commands run from one instance write the same output files, so they must exclude each
    other also when their databases differ.
    """
    return LOCK_FILE


@contextmanager
def run_lock(
    path: Path,
    *,
    wait: float = 0.0,
    sleep: Callable[[float], None] = _time.sleep,
    monotonic: Callable[[], float] = _time.monotonic,
) -> Iterator[int]:
    """Hold the instance's lock; yields its file descriptor. Raises :class:`LockHeld`.

    The operating system frees the lock when the process ends, however it ends. The file stays.
    Its folder is made when it is not there yet (an instance whose database is somewhere else).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        deadline = monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise LockHeld(str(path)) from None
                sleep(_LOCK_POLL)
        yield fd
    finally:
        os.close(fd)


def write_run_time(fd: int, moment: datetime, zone: tzinfo | None = None) -> None:
    """Write the time of this wake into the locked file, in place (replacing it frees the lock)."""
    data = (moment.astimezone(zone).isoformat(timespec="seconds") + "\n").encode("ascii")
    os.pwrite(fd, data, 0)
    os.ftruncate(fd, len(data))


def last_run(path: Path) -> datetime | None:
    """When a wake last held the lock; None when none ever did. ValueError when unreadable."""
    try:
        with path.open("rb") as fh:
            text = fh.read(64).decode("ascii", errors="replace").strip()
    except FileNotFoundError:
        return None
    if not text:  # made by a `hub sweep`: no wake has run
        return None
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError("no offset")
    return moment.astimezone(UTC)


# --- the store --------------------------------------------------------------------------------


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


_STEP_COLUMNS = (
    "SELECT s.id, s.kind, s.local_date, s.status, s.attempts, s.last_attempt_at, s.unquiet_at,"
    " s.done_at, s.alerted_on, s.reason, COALESCE(l.source, s.source) AS source, s.landing_id,"
    " l.item, l.sha256, l.landed_at, l.landed_estimated, l.first_seen_at, l.marker_gone_at,"
    " l.note FROM wake_steps s LEFT JOIN source_landings l ON l.id = s.landing_id"
)


def _by_landing(row: sqlite3.Row) -> tuple:
    return _instant(row["landed_at"]), row["source"], row["item"]


def open_steps(conn: sqlite3.Connection, kind: str) -> list[sqlite3.Row]:
    """The rows of ``kind`` that are still due (:data:`OPEN_STATUSES`), oldest first."""
    marks = ", ".join("?" for _ in OPEN_STATUSES)
    rows = conn.execute(
        f"{_STEP_COLUMNS} WHERE s.step = ? AND s.kind = ? AND s.status IN ({marks})"
        " ORDER BY s.local_date, s.id",
        (STEP, kind, *OPEN_STATUSES),
    ).fetchall()
    return sorted(rows, key=_by_landing) if kind == LANDING else rows


def _started(conn: sqlite3.Connection, source: str) -> str | None:
    row = conn.execute("SELECT started_at FROM wake_starts WHERE source = ?", (source,)).fetchone()
    return None if row is None else row["started_at"]


def _known(conn: sqlite3.Connection, source: str, item: str, marker: Marker) -> sqlite3.Row | None:
    """The step (id, status) of the landing with exactly this marker content, or None."""
    return conn.execute(
        "SELECT s.id, s.status FROM wake_steps s JOIN source_landings l ON l.id = s.landing_id"
        " WHERE s.step = ? AND l.source = ? AND l.item = ? AND l.sha256 = ?",
        (STEP, source, item, marker.sha256),
    ).fetchone()


def _counts_now(known: sqlite3.Row | None) -> bool:
    """Whether a marker makes its landing open: a new one, or a superseded one that is back."""
    return known is None or known["status"] == "superseded"


def _set_status(conn: sqlite3.Connection, step_id: int, status: str) -> None:
    conn.execute("UPDATE wake_steps SET status = ? WHERE id = ?", (status, step_id))


def _set_done(conn: sqlite3.Connection, step_id: int, at: str, sweep_name: str | None) -> None:
    conn.execute(
        "UPDATE wake_steps SET status = 'done', done_at = ?, reason = NULL, sweep_name = ?"
        " WHERE id = ?",
        (at, sweep_name, step_id),
    )


def _set_failed(
    conn: sqlite3.Connection, row: sqlite3.Row, reason: str, sweep_name: str | None, on: _date
) -> bool:
    """Record a failed attempt; True when it is the row's first failure on the local date ``on``.

    ``on`` is the date of the failure itself: a wake can start before midnight and fail after it.
    """
    conn.execute(
        "UPDATE wake_steps SET status = 'failed', reason = ?, sweep_name = ?, alerted_on = ?,"
        " done_at = NULL WHERE id = ?",
        (reason, sweep_name, on.isoformat(), row["id"]),
    )
    return row["alerted_on"] != on.isoformat()


def _insert_landing(
    conn: sqlite3.Connection,
    source: str,
    item: str,
    marker: Marker,
    status: str,
    now: datetime,
    zone: tzinfo | None,
) -> None:
    estimated = marker.stated is None or marker.stated > now
    seen = _stamp(now, zone)
    landing = conn.execute(
        "INSERT INTO source_landings (source, item, sha256, landed_at, landed_estimated,"
        " first_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            source,
            item,
            marker.sha256,
            seen if estimated else marker.stated.isoformat(),
            int(estimated),
            seen,
        ),
    ).lastrowid
    conn.execute(
        "INSERT INTO wake_steps (step, kind, landing_id, status) VALUES (?, ?, ?, ?)",
        (STEP, LANDING, landing, status),
    )


def _todays_daily(conn: sqlite3.Connection, today: _date) -> sqlite3.Row | None:
    return conn.execute(
        f"{_STEP_COLUMNS} WHERE s.step = ? AND s.kind = ? AND s.local_date = ?",
        (STEP, DAILY, today.isoformat()),
    ).fetchone()


# --- one wake ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """What a wake did: its exit code, what it says, and the failures it says on stderr."""

    exit_code: int
    lines: list[str]
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Plan:
    quiet: bool
    landings: list[sqlite3.Row]
    daily: sqlite3.Row | None
    waiting: list[str]

    @property
    def rows(self) -> list[sqlite3.Row]:
        """Every row the sweep counts for: the landings, oldest first, then the daily run."""
        return [*self.landings, *([self.daily] if self.daily is not None else [])]


def _label(row: sqlite3.Row) -> str:
    if row["kind"] == DAILY:
        return f"daily run {row['local_date']}"
    if row["kind"] == FOLDER:
        return f"{row['source']} markers"
    return f"{row['source']} {row['item']}"


def _marker_there(row: sqlite3.Row, scans: dict[str, Scan]) -> bool:
    found = scans.get(row["source"])
    marker = found.markers.get(row["item"]) if found is not None else None
    return marker is not None and marker.sha256 == row["sha256"]


def _has_work(
    conn: sqlite3.Connection,
    scans: dict[str, Scan],
    start: datetime,
    zone: tzinfo | None,
    rules: Rules,
) -> bool:
    for name, found in scans.items():
        if found.problem is not None or _started(conn, name) is None:
            return True
        if any(_counts_now(_known(conn, name, item, m)) for item, m in found.markers.items()):
            return True
    if open_steps(conn, LANDING) or open_steps(conn, FOLDER):
        return True
    if start.astimezone(zone).time() < rules.daily_from:
        return False
    daily = _todays_daily(conn, local_date(start, zone))
    return daily is None or daily["status"] in OPEN_STATUSES


def _intake(
    conn: sqlite3.Connection,
    scans: dict[str, Scan],
    start: datetime,
    now: datetime,
    zone: tzinfo | None,
    rules: Rules,
) -> tuple[bool, list[str]]:
    """Store what the scan shows, in one transaction. Returns (exit 1 is due, the failures)."""
    today = local_date(start, zone)
    alert = False
    problems = []
    with _transaction(conn):
        for row in open_steps(conn, DAILY):
            if row["local_date"] < today.isoformat():
                _set_status(conn, row["id"], "lapsed")
        for name, found in scans.items():
            if found.problem is not None:
                alert |= _folder_failed(conn, name, found.problem, now, zone)
                problems.append(f"{name}: {found.problem}")
            else:
                for row in open_steps(conn, FOLDER):
                    if row["source"] == name:
                        _set_done(conn, row["id"], _stamp(now, zone), None)
            if _started(conn, name) is None:
                if found.problem is None:
                    conn.execute(
                        "INSERT INTO wake_starts (source, started_at) VALUES (?, ?)",
                        (name, _stamp(now, zone)),
                    )
                    for item, marker in found.markers.items():
                        _insert_landing(conn, name, item, marker, "baseline", now, zone)
                continue
            for row in open_steps(conn, LANDING):
                marker = found.markers.get(row["item"]) if row["source"] == name else None
                if marker is not None and marker.sha256 != row["sha256"]:
                    _set_status(conn, row["id"], "superseded")
            for item, marker in found.markers.items():
                known = _known(conn, name, item, marker)
                if known is None:
                    _insert_landing(conn, name, item, marker, "open", now, zone)
                elif _counts_now(known):
                    # Back to content the hub knows: the landing goes on with its own landing
                    # time, attempts, used attempt and alert date.
                    _set_status(conn, known["id"], "open")
        for row in open_steps(conn, LANDING):
            gone = not _marker_there(row, scans)
            if gone != (row["marker_gone_at"] is not None):
                conn.execute(
                    "UPDATE source_landings SET marker_gone_at = ? WHERE id = ?",
                    (_stamp(now, zone) if gone else None, row["landing_id"]),
                )
        if start.astimezone(zone).time() >= rules.daily_from and _todays_daily(conn, today) is None:
            conn.execute(
                "INSERT INTO wake_steps (step, kind, local_date, status) VALUES (?, ?, ?, 'open')",
                (STEP, DAILY, today.isoformat()),
            )
    return alert, problems


def _folder_failed(
    conn: sqlite3.Connection,
    source: str,
    reason: str,
    now: datetime,
    zone: tzinfo | None,
) -> bool:
    """Record a marker folder that cannot be read, one row per source and local date of ``now``.

    True when it is the row's first failure. A folder that came back and is gone again on the
    same date uses the same row, so it is shown again and gives no second alert.
    """
    on = local_date(now, zone)
    key = (STEP, FOLDER, source, on.isoformat())
    conn.execute(
        "INSERT INTO wake_steps (step, kind, source, local_date, status, reason)"
        " VALUES (?, ?, ?, ?, 'failed', ?) ON CONFLICT DO NOTHING",
        (*key, reason),
    )
    row = conn.execute(
        "SELECT id, alerted_on FROM wake_steps"
        " WHERE step = ? AND kind = ? AND source = ? AND local_date = ?",
        key,
    ).fetchone()
    conn.execute(
        "UPDATE wake_steps SET attempts = attempts + 1, last_attempt_at = ? WHERE id = ?",
        (_stamp(now, zone), row["id"]),
    )
    return _set_failed(conn, row, reason, None, on)


def _plan(
    conn: sqlite3.Connection,
    scans: dict[str, Scan],
    start: datetime,
    now: datetime,
    zone: tzinfo | None,
    rules: Rules,
) -> _Plan:
    """What a sweep started now would count for, and what waits.

    Without quiet a sweep counts only for the landings past their limit and, from noon, for the
    daily run, and only for those that have not used their one attempt without quiet.
    """
    quiet = all(found.quiet_at(now, rules.quiet) for found in scans.values())
    landings, waiting = [], []
    for row in open_steps(conn, LANDING):
        if not _marker_there(row, scans):
            waiting.append(f"{_label(row)}: {WAIT_MARKER}")
            continue
        past_limit = now - _instant(row["landed_at"]) > rules.limit
        if quiet or (past_limit and row["unquiet_at"] is None):
            landings.append(row)
        else:
            waiting.append(f"{_label(row)}: {WAIT_QUIET}")
    daily = _todays_daily(conn, local_date(start, zone))
    if daily is not None and daily["status"] not in OPEN_STATUSES:
        daily = None
    if daily is not None and not quiet:
        past_noon = start.astimezone(zone).time() >= rules.daily_unquiet_from
        if not past_noon or daily["unquiet_at"] is not None:
            waiting.append(f"{_label(daily)}: {WAIT_QUIET}")
            daily = None
    return _Plan(quiet, landings, daily, waiting)


def _begin_attempt(conn: sqlite3.Connection, plan: _Plan, at: str) -> None:
    """Store the attempt on every row it counts for, before it starts."""
    with _transaction(conn):
        for row in plan.rows:
            conn.execute(
                "UPDATE wake_steps SET attempts = attempts + 1, last_attempt_at = ?,"
                " unquiet_at = COALESCE(unquiet_at, ?) WHERE id = ?",
                (at, None if plan.quiet else at, row["id"]),
            )


def _source_problem(planned: Scan, before: Scan, after: Scan, check) -> str | None:
    """Why the sweep did not read this source completely, or None when it did.

    Reasons are fixed texts and the file names of the source's own table, never source text.
    """
    for found in (before, after):
        if found.problem is not None:
            return found.problem
        if found.missing:
            return f"missing: {', '.join(found.missing)}"
    if planned != before or before != after:
        return "a file or a marker changed during the sweep"
    status = check.data.get("status") if check is not None else None
    if status not in (STATUS_OK, STATUS_EMPTY):
        return f"the sweep reports the source as {status or 'not read'}"
    return None


def run_wake(
    conn: sqlite3.Connection,
    *,
    sources: Sequence[Source],
    sweep: Callable[..., object],
    clock: Callable[[], datetime] = utc_now,
    zone: tzinfo | None = None,
    rules: Rules = DEFAULT_RULES,
    digest: Digest | None = None,
) -> Outcome:
    """One wake. The caller holds the lock.

    ``sweep(on=<local date>, now=<instant>)`` runs the sweep, files included, on its own
    connection and returns the ``hub.sweep.Sweep``; any exception is a failed attempt.
    ``digest`` is None unless the change digest is on.
    """
    store.require_schema(conn, WAKE_SCHEMA_VERSION, "wake")
    if digest is not None:
        digest.require_schema(conn)
    start = clock()
    scans = _scan_all(sources)
    # Read after the scan: a file written since `start` must count as just changed, not as later
    # than now.
    now = clock()
    if _has_work(conn, scans, start, zone, rules):
        outcome = _run_steps(conn, sources, scans, sweep, start, now, clock, zone, rules, digest)
    else:
        outcome = Outcome(0, ["nothing to do"])
    if digest is None:
        return outcome
    # The decision belongs to the date on which it is made. A wake that crossed midnight makes none
    # for the date it started on: that date's lines wait for the next daily run.
    end = clock()
    today = local_date(end, zone)
    said = digest.finish(conn, on=today, daily_done=_daily_done(conn, today), now=end, zone=zone)
    if not said.lines and not said.problems:
        return outcome
    lines = [] if outcome.lines == ["nothing to do"] else outcome.lines
    return Outcome(
        max(outcome.exit_code, int(said.alert)),
        [*lines, *said.lines],
        [*outcome.problems, *said.problems],
    )


def _daily_done(conn: sqlite3.Connection, today: _date) -> bool:
    daily = _todays_daily(conn, today)
    return daily is not None and daily["status"] == "done"


def _landing_words(plan: _Plan, now: datetime, zone: tzinfo | None, rules: Rules) -> dict[str, str]:
    """How timely each source's landing is, where it is known: one landing, with a stated time."""
    words = {}
    for name in {row["source"] for row in plan.landings}:
        rows = [row for row in plan.landings if row["source"] == name]
        if len(rows) == 1 and not rows[0]["landed_estimated"]:
            words[name] = timeliness(_instant(rows[0]["landed_at"]), now, zone, rules)
    return words


def _run_steps(
    conn: sqlite3.Connection,
    sources: Sequence[Source],
    scans: dict[str, Scan],
    sweep: Callable[..., object],
    start: datetime,
    now: datetime,
    clock: Callable[[], datetime],
    zone: tzinfo | None,
    rules: Rules,
    digest: Digest | None,
) -> Outcome:
    """Store what the scan shows, then run the sweep when something is due."""
    today = local_date(start, zone)
    alert, problems = _intake(conn, scans, start, now, zone, rules)
    plan = _plan(conn, scans, start, now, zone, rules)
    lines = [f"waits: {text}" for text in plan.waiting]
    if not plan.rows:
        if not lines and not problems:
            lines.append("nothing to run")
        return Outcome(int(alert), lines, problems)

    _begin_attempt(conn, plan, _stamp(clock(), zone))
    before = _scan_all(sources)
    result = failure = None
    try:
        result = sweep(on=today, now=clock())
    except Exception as exc:
        # The type only: a message can carry source text.
        failure = f"the sweep failed ({type(exc).__name__})"
    after = _scan_all(sources)

    trouble: dict[str, str] = {}
    refused: dict[str, int] = {}
    for name in scans:
        check = result.check(f"producer:{name}") if result is not None else None
        why = failure or _source_problem(scans[name], before[name], after[name], check)
        if why is not None:
            trouble[name] = why
        elif check.data.get("refused"):
            refused[name] = check.data["refused"]
    sweep_name = result.name if result is not None else None
    if sweep_name is not None:
        quiet_note = "" if plan.quiet else ", without waiting for quiet"
        lines.append(f"ran {sweep_name} for {len(plan.rows)} due item(s){quiet_note}")
    if digest is not None and result is not None:
        moment = clock()
        said = digest.take_in(
            conn,
            result,
            whole=[name for name in scans if name not in trouble],
            landed=_landing_words(plan, moment, zone, rules),
            now=moment,
            zone=zone,
        )
        lines += said.lines
        problems += said.problems
        alert |= said.alert

    for row in plan.rows:
        if row["kind"] == DAILY:
            why = failure or "; ".join(f"{name}: {text}" for name, text in trouble.items()) or None
            note = None
        else:
            why = trouble.get(row["source"])
            count = refused.get(row["source"])
            note = f"{count} record(s) refused by the sweep" if count else None
        moment = clock()
        with _transaction(conn):
            if why is not None:
                alert |= _set_failed(conn, row, why, sweep_name, local_date(moment, zone))
            else:
                _set_done(conn, row["id"], _stamp(moment, zone), sweep_name)
                if note is not None:
                    conn.execute(
                        "UPDATE source_landings SET note = ? WHERE id = ?",
                        (note, row["landing_id"]),
                    )
        if why is not None:
            problems.append(f"{_label(row)}: failed: {why}")
        elif row["kind"] == DAILY:
            lines.append(f"{_label(row)}: done")
        else:
            word = timeliness(_instant(row["landed_at"]), moment, zone, rules)
            lines.append(f"{_label(row)}: done, {word}" + (f"; {note}" if note else ""))
    return Outcome(int(alert), lines, problems)


def preview(
    conn: sqlite3.Connection,
    *,
    sources: Sequence[Source],
    clock: Callable[[], datetime] = utc_now,
    zone: tzinfo | None = None,
    rules: Rules = DEFAULT_RULES,
    digest: Digest | None = None,
) -> list[str]:
    """What a wake would do now. The same rules, applied to a private copy of the store."""
    store.require_schema(conn, WAKE_SCHEMA_VERSION, "wake")
    owed = []
    if digest is not None:
        digest.require_schema(conn)
    start = clock()
    scans = _scan_all(sources)
    now = clock()
    if digest is not None:
        today = local_date(start, zone)
        owed = digest.owed(conn, today, _daily_done(conn, today))
    if not _has_work(conn, scans, start, zone, rules):
        return owed or ["nothing to do"]
    with tempfile.TemporaryDirectory(prefix="hub-wake-") as scratch:
        copy = sqlite3.connect(Path(scratch) / "hub.db", isolation_level=None)
        try:
            copy.row_factory = sqlite3.Row
            conn.backup(copy)
            starting = [name for name in scans if _started(copy, name) is None]
            _, problems = _intake(copy, scans, start, now, zone, rules)
            plan = _plan(copy, scans, start, now, zone, rules)
        finally:
            copy.close()
    lines = [
        f"would store the starting point of {name}: {len(scans[name].markers)} earlier landing(s)"
        for name in starting
        if scans[name].problem is None
    ]
    lines += [f"cannot read {text}" for text in problems]
    if plan.rows:
        quiet_note = "" if plan.quiet else ", without waiting for quiet"
        lines.append(f"would run sweep-{local_date(start, zone)}{quiet_note}, for:")
        lines += [f"  {_label(row)}" for row in plan.rows]
    else:
        lines.append("would run no sweep")
    return lines + [f"waits: {text}" for text in plan.waiting] + owed


# --- what session-open shows ------------------------------------------------------------------


def status_lines(
    conn: sqlite3.Connection,
    *,
    lock_file: Path,
    now: datetime,
    zone: tzinfo | None = None,
    rules: Rules = DEFAULT_RULES,
) -> list[str]:
    """At most one line per source and one for the job. Reads only; no marker text."""
    lines = []
    daily = None
    if store.schema_version(conn) >= WAKE_SCHEMA_VERSION:
        names = [source.name for source in default_sources()]
        for row in conn.execute(
            "SELECT source FROM wake_starts UNION SELECT source FROM wake_steps"
            " WHERE source IS NOT NULL ORDER BY source"
        ).fetchall():
            if row["source"] not in names:
                names.append(row["source"])
        for name in names:
            line = _source_line(conn, name, now, zone, rules)
            if line is not None:
                lines.append(line)
        daily = _todays_daily(conn, local_date(now, zone))
    job = []
    try:
        last = last_run(lock_file)
    except (OSError, ValueError):
        job.append("the time of the last wake cannot be read")
    else:
        if last is not None and now - last > rules.job_warn:
            job.append(f"last ran {session_open._age(last, now)} ago")
    if daily is not None and daily["status"] == "failed":
        job.append(f"today's daily run failed: {daily['reason']}")
    if job:
        lines.append(f"WARN wake job: {'; '.join(job)}")
    return lines


def _source_line(
    conn: sqlite3.Connection, name: str, now: datetime, zone: tzinfo | None, rules: Rules
) -> str | None:
    folder = [row for row in open_steps(conn, FOLDER) if row["source"] == name]
    if folder:
        since = f" since {folder[0]['local_date']}" if len(folder) > 1 else ""
        return f"WARN wake {name}: {folder[-1]['reason']}{since}"
    due = [row for row in open_steps(conn, LANDING) if row["source"] == name]
    if due:
        # A failure first, then the oldest.
        row = min(due, key=lambda r: r["status"] != "failed")
        age = session_open._age(_instant(row["landed_at"]), now)
        about = " (estimated)" if row["landed_estimated"] else ""
        gone = row["marker_gone_at"]
        if row["status"] == "failed":
            text = f"WARN wake {name}: {row['item']} failed, landed {age} ago{about}"
            text += f": {row['reason']}"
        else:
            text = f"wake {name}: {row['item']} waiting, landed {age} ago{about}"
            if gone is None:
                # A reason with the status `open`: it failed, was superseded and is back.
                stopped = row["attempts"] and row["reason"] is None
                text += ": an attempt did not finish" if stopped else f": {WAIT_QUIET}"
        if gone is not None and now - _instant(gone) > rules.limit:
            text += "; its marker is gone"
        return text + (f" (and {len(due) - 1} more)" if len(due) > 1 else "")
    done = conn.execute(
        f"{_STEP_COLUMNS} WHERE s.step = ? AND s.kind = ? AND s.status = 'done' AND l.source = ?",
        (STEP, LANDING, name),
    ).fetchall()
    if done:
        row = max(done, key=_by_landing)
        landed = _instant(row["landed_at"])
        about = " (estimated)" if row["landed_estimated"] else ""
        word = timeliness(landed, _instant(row["done_at"]), zone, rules)
        return (
            f"wake {name}: {row['item']} landed"
            f" {landed.astimezone(zone).strftime('%Y-%m-%d %H:%M')}{about}, done {word}"
            + (f"; {row['note']}" if row["note"] else "")
        )
    started = _started(conn, name)
    if started is None:
        return None
    return f"wake {name}: nothing since the start on {local_date(_instant(started), zone)}"
