"""SQLite knowledge store: connection, migrations, documents, findings and backups."""

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from pathlib import Path

# Defaults are relative to the current working directory, which is the repo root when the
# `hub` command is run from a checkout. Every command accepts an explicit path instead.
DEFAULT_DB_PATH = Path("data/hub.db")
DEFAULT_BACKUP_DIR = Path("backups")
BACKUP_KEEP = 7

SOURCE_KINDS = ("receipt", "digest", "session", "import")

_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_BACKUP_NAME = re.compile(r"^hub-\d{8}T\d{12}Z\.db$")
_BACKUP_TS_FORMAT = "%Y%m%dT%H%M%S%fZ"


class StoreError(Exception):
    """A store operation failed in a way the operator must see."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database with WAL journaling and foreign keys enforced."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def load_migrations() -> list[Migration]:
    """Read the packaged `hub/migrations/NNNN_name.sql` files in version order."""
    found: dict[int, Migration] = {}
    for entry in resources.files("hub").joinpath("migrations").iterdir():
        match = _MIGRATION_NAME.match(entry.name)
        if match is None:
            continue
        version = int(match.group(1))
        if version in found:
            raise StoreError(f"duplicate migration version {version:04d}: {entry.name}")
        found[version] = Migration(version, entry.name, entry.read_text(encoding="utf-8"))
    return [found[v] for v in sorted(found)]


def applied_versions(conn: sqlite3.Connection) -> set[int]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY,"
        " name TEXT NOT NULL,"
        " applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))"
    )
    return {row[0] for row in conn.execute("SELECT version FROM schema_version")}


def migrate(conn: sqlite3.Connection, migrations: list[Migration] | None = None) -> list[str]:
    """Apply every migration not yet recorded in `schema_version`; return the names applied.

    Each migration and its `schema_version` row commit in one transaction, so a failing
    migration leaves the database at the previous version.
    """
    if migrations is None:
        migrations = load_migrations()
    done = applied_versions(conn)
    applied: list[str] = []
    for migration in migrations:
        if migration.version in done:
            continue
        try:
            conn.executescript(
                "BEGIN;\n"
                f"{migration.sql}\n;\n"
                "INSERT INTO schema_version (version, name) "
                f"VALUES ({migration.version}, '{migration.name}');\n"
                "COMMIT;"
            )
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise StoreError(f"migration {migration.name} failed: {exc}") from exc
        applied.append(migration.name)
    return applied


def insert_document_revision(
    conn: sqlite3.Connection,
    *,
    slug: str,
    kind: str,
    body: str,
    source_kind: str,
    source_ref: str,
    title: str | None = None,
) -> int:
    """Append a revision to the document `slug`, creating the document if needed.

    Returns the new revision number (1 for a new document).
    """
    if source_kind not in SOURCE_KINDS:
        raise StoreError(f"unknown source_kind {source_kind!r}; expected one of {SOURCE_KINDS}")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT id FROM documents WHERE slug = ?", (slug,)).fetchone()
        if row is None:
            document_id = conn.execute(
                "INSERT INTO documents (slug, kind, title) VALUES (?, ?, ?)",
                (slug, kind, title),
            ).lastrowid
        else:
            document_id = row["id"]
        revision = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 FROM document_revisions WHERE document_id = ?",
            (document_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO document_revisions"
            " (document_id, revision, body, source_kind, source_ref)"
            " VALUES (?, ?, ?, ?, ?)",
            (document_id, revision, body, source_kind, source_ref),
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return revision


def list_documents(conn: sqlite3.Connection) -> list[dict]:
    """Every document with its latest revision's number, source and timestamp, by slug."""
    rows = conn.execute(
        "SELECT d.slug, d.kind, d.title, r.revision, r.source_kind, r.source_ref,"
        " r.created_at AS revised_at"
        " FROM documents d"
        " JOIN document_revisions r ON r.document_id = d.id"
        " WHERE r.revision = (SELECT MAX(revision) FROM document_revisions"
        "                     WHERE document_id = d.id)"
        " ORDER BY d.slug"
    )
    return [dict(row) for row in rows]


def get_document_revision(conn: sqlite3.Connection, slug: str, revision: int | None = None) -> dict:
    """One revision of the document `slug` (the latest when `revision` is None).

    Raises StoreError for an unknown slug or an unknown revision number.
    """
    doc = conn.execute("SELECT id, kind, title FROM documents WHERE slug = ?", (slug,)).fetchone()
    if doc is None:
        raise StoreError(f"unknown document: {slug}")
    query = (
        "SELECT revision, body, source_kind, source_ref, created_at AS revised_at"
        " FROM document_revisions WHERE document_id = ?"
    )
    if revision is None:
        row = conn.execute(query + " ORDER BY revision DESC LIMIT 1", (doc["id"],)).fetchone()
    else:
        row = conn.execute(query + " AND revision = ?", (doc["id"], revision)).fetchone()
    if row is None:
        raise StoreError(f"unknown revision {revision} of document: {slug}")
    return {"slug": slug, "kind": doc["kind"], "title": doc["title"], **dict(row)}


def insert_custodian_snapshot(
    conn: sqlite3.Connection,
    *,
    custodian: str,
    kind: str,
    as_of: str,
    source_ref: str,
    raw: str,
    mapping: str | None = None,
    account: str | None = None,
) -> tuple[int, bool]:
    """Write one custodian snapshot unless `(custodian, kind, as_of, source_ref)` is stored.

    Returns `(id, created)`; an existing snapshot is left untouched and `created` is False.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT id FROM custodian_snapshots"
            " WHERE custodian = ? AND kind = ? AND as_of = ? AND source_ref = ?",
            (custodian, kind, as_of, source_ref),
        ).fetchone()
        if row is not None:
            snapshot_id, created = row["id"], False
        else:
            snapshot_id = conn.execute(
                "INSERT INTO custodian_snapshots"
                " (custodian, kind, as_of, source_ref, raw, mapping, account)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (custodian, kind, as_of, source_ref, raw, mapping, account),
            ).lastrowid
            created = True
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return snapshot_id, created


def get_custodian_snapshot_raw(
    conn: sqlite3.Connection, custodian: str, kind: str, as_of: str, source_ref: str
) -> str | None:
    """The stored file text for a snapshot key, or None."""
    row = conn.execute(
        "SELECT raw FROM custodian_snapshots"
        " WHERE custodian = ? AND kind = ? AND as_of = ? AND source_ref = ?",
        (custodian, kind, as_of, source_ref),
    ).fetchone()
    return None if row is None else row["raw"]


def list_custodian_snapshots(conn: sqlite3.Connection) -> list[dict]:
    """Every snapshot (including `raw` and `mapping`), oldest `as_of` first."""
    rows = conn.execute(
        "SELECT id, custodian, account, kind, as_of, source_ref, raw, mapping, imported_at"
        " FROM custodian_snapshots ORDER BY as_of, custodian, account, kind, id"
    )
    return [dict(row) for row in rows]


# --- findings -------------------------------------------------------------------------------

# The lifecycle, in order: new (recorded, not yet surfaced), queued (composed into a read, with
# the evidence identity it was composed with), read (delivered), raised (became an ask), and
# the three closed states.
FINDING_STATUSES = ("new", "queued", "read", "raised", "settled", "dismissed", "expired")
# Statuses eligible for the next read: not yet surfaced, or composed into a read that has not
# been delivered (a failed delivery leaves a finding queued; so does evidence that changed while
# it was queued).
ELIGIBLE_STATUSES = ("new", "queued")
# Closed states a finding leaves only when its evidence identity changes.
REOPENABLE_STATUSES = ("settled", "dismissed", "expired")
# The schema version that carries the finding identity and lifecycle (migration 0008).
FINDINGS_SCHEMA_VERSION = 8

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_THEME_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class FindingWrite:
    """What `record_finding` did: the row id, whether it was new, reopened, and its status."""

    id: int
    created: bool
    reopened: bool
    status: str


def schema_version(conn: sqlite3.Connection) -> int:
    """The highest applied migration version (0 for an empty store). Reads only."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if exists is None:
        return 0
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()
    return int(row[0])


def require_schema(conn: sqlite3.Connection, version: int, what: str) -> None:
    """Refuse with one clear line when the store predates `version` (nothing is migrated here)."""
    current = schema_version(conn)
    if current < version:
        raise StoreError(
            f"{what}: store is at schema {current:04d}, needs {version:04d}; run `hub db migrate`"
        )


def _timestamp(now: datetime | None) -> str:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond:06d}Z"


def _refuse(reason: str) -> StoreError:
    return StoreError(f"finding refused: {reason}")


def _is_iso_date(value: str) -> bool:
    if _ISO_DATE.fullmatch(value) is None:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _canonical_evidence(evidence: object) -> str:
    if not isinstance(evidence, Mapping):
        raise _refuse("evidence not a JSON object")
    if not evidence:
        raise _refuse("empty evidence")
    try:
        return json.dumps(dict(evidence), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise _refuse("evidence not a JSON object") from exc


class _Txn:
    """BEGIN IMMEDIATE ... COMMIT unless the caller already holds a transaction it owns."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.owned = False

    def __enter__(self) -> sqlite3.Connection:
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            self.owned = True
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.owned:
            return
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")


def validate_finding(
    *,
    kind: str,
    subject_key: str,
    source_identity: str,
    score: float,
    evidence: Mapping,
    evidence_identity: str,
    deadline: str | None = None,
    theme: str | None = None,
) -> str:
    """Validate without writing; return the canonical evidence used by the writer."""
    parts = (kind, subject_key, source_identity)
    if any(not isinstance(p, str) or not p.strip() for p in parts):
        raise _refuse("incomplete key")
    body = _canonical_evidence(evidence)
    if not isinstance(evidence_identity, str) or not evidence_identity.strip():
        raise _refuse("empty evidence identity")
    if deadline is not None and (not isinstance(deadline, str) or not _is_iso_date(deadline)):
        raise _refuse("deadline not an ISO date")
    if theme is not None and (not isinstance(theme, str) or _THEME_SLUG.fullmatch(theme) is None):
        raise _refuse("theme not a slug")
    if isinstance(score, bool) or not isinstance(score, int | float) or score != score:
        raise _refuse("score not a number")
    return body


def record_finding(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subject_key: str,
    source_identity: str,
    subject: str,
    score: float,
    evidence: Mapping,
    evidence_identity: str,
    deadline: str | None = None,
    theme: str | None = None,
    now: datetime | None = None,
) -> FindingWrite:
    """Write one finding: the one store function that does.

    The key is `(kind, subject_key, source_identity)`; the same key updates its row (evidence,
    score, subject, deadline, theme and `last_seen_at`) and never adds a second one. A settled,
    dismissed or expired finding reopens as `new` only when `evidence_identity` changes; every
    other status is left as it is. A key that cannot be formed, empty evidence, a deadline that
    is not an ISO date or a theme that is not a slug refuses the write: no row, a `StoreError`.

    Runs in the caller's transaction when one is open, else in its own.
    """
    parts = (kind, subject_key, source_identity)
    body = validate_finding(
        kind=kind,
        subject_key=subject_key,
        source_identity=source_identity,
        score=score,
        evidence=evidence,
        evidence_identity=evidence_identity,
        deadline=deadline,
        theme=theme,
    )
    require_schema(conn, FINDINGS_SCHEMA_VERSION, "record finding")
    stamp = _timestamp(now)
    with _Txn(conn):
        row = conn.execute(
            "SELECT id, status, evidence_identity FROM findings"
            " WHERE kind = ? AND subject_key = ? AND source_identity = ?",
            parts,
        ).fetchone()
        if row is None:
            finding_id = conn.execute(
                "INSERT INTO findings (kind, subject, subject_key, source_identity, score,"
                " evidence, evidence_identity, deadline, theme, status, created_at,"
                " first_seen_at, last_seen_at, status_changed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?)",
                (
                    kind,
                    subject,
                    subject_key,
                    source_identity,
                    float(score),
                    body,
                    evidence_identity,
                    deadline,
                    theme,
                    stamp,
                    stamp,
                    stamp,
                    stamp,
                ),
            ).lastrowid
            return FindingWrite(finding_id, True, False, "new")
        status = row["status"]
        reopened = status in REOPENABLE_STATUSES and row["evidence_identity"] != evidence_identity
        new_status = "new" if reopened else status
        conn.execute(
            "UPDATE findings SET subject = ?, score = ?, evidence = ?, evidence_identity = ?,"
            " deadline = ?, theme = ?, last_seen_at = ?, status = ?,"
            " status_changed_at = CASE WHEN ? THEN ? ELSE status_changed_at END"
            " WHERE id = ?",
            (
                subject,
                float(score),
                body,
                evidence_identity,
                deadline,
                theme,
                stamp,
                new_status,
                reopened,
                stamp,
                row["id"],
            ),
        )
        return FindingWrite(row["id"], False, reopened, new_status)


def queue_finding(
    conn: sqlite3.Connection,
    finding_id: int,
    *,
    evidence_identity: str,
    now: datetime | None = None,
) -> None:
    """Mark a finding `queued`, recording the evidence identity it was composed with.

    Allowed from `new`, and again from `queued`: a failed delivery leaves a finding queued and
    the next read composes it again, with whatever evidence it then holds. Refused unless
    `evidence_identity` is the finding's current one, so a read can never claim evidence the
    store no longer holds.
    """
    require_schema(conn, FINDINGS_SCHEMA_VERSION, "queue finding")
    stamp = _timestamp(now)
    with _Txn(conn):
        row = conn.execute(
            "SELECT status, evidence_identity FROM findings WHERE id = ?", (finding_id,)
        ).fetchone()
        if row is None:
            raise _refuse("no such finding")
        if row["status"] not in ELIGIBLE_STATUSES:
            raise _refuse("queue needs status new or queued")
        if row["evidence_identity"] != evidence_identity:
            raise _refuse("stale evidence")
        conn.execute(
            "UPDATE findings SET status = 'queued', queued_evidence_identity = ?,"
            " status_changed_at = ? WHERE id = ?",
            (evidence_identity, stamp, finding_id),
        )


def set_finding_status(
    conn: sqlite3.Connection,
    finding_id: int,
    status: str,
    *,
    delivered_evidence_identity: str | None = None,
    now: datetime | None = None,
) -> None:
    """Move a finding along its lifecycle.

    `status` must be one of `FINDING_STATUSES`, exactly. `queued` goes through `queue_finding`
    and `new` only through a reopen in `record_finding`; `read` needs the finding to be
    `queued` and names `delivered_evidence_identity`. Only delivery of the current, queued
    evidence revision marks it `read`. Delivery of an older revision leaves it queued and
    eligible, without replacing a newer queued revision.
    """
    if status not in FINDING_STATUSES:
        raise _refuse("unknown status")
    if status in ("new", "queued"):
        raise _refuse(f"status {status} is set by the store, not directly")
    require_schema(conn, FINDINGS_SCHEMA_VERSION, "set finding status")
    stamp = _timestamp(now)
    with _Txn(conn):
        row = conn.execute(
            "SELECT status, evidence_identity, queued_evidence_identity FROM findings WHERE id = ?",
            (finding_id,),
        ).fetchone()
        if row is None:
            raise _refuse("no such finding")
        if status == "read":
            if row["status"] != "queued":
                raise _refuse("read needs status queued")
            if delivered_evidence_identity is None or not delivered_evidence_identity.strip():
                raise _refuse("read needs a delivered evidence identity")
            if (
                row["evidence_identity"] != delivered_evidence_identity
                or row["queued_evidence_identity"] != delivered_evidence_identity
            ):
                return
        conn.execute(
            "UPDATE findings SET status = ?, status_changed_at = ? WHERE id = ?",
            (status, stamp, finding_id),
        )


def record_beat_baseline(
    conn: sqlite3.Connection,
    name: str,
    weight: str | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Record a beat the producer already has, silently; returns True when it was new.

    The same `(name, weight)` only moves `last_seen_at`. No proposal and no finding is written.
    Runs in the caller's transaction when one is open, else in its own.
    """
    if not isinstance(name, str) or not name.strip():
        raise StoreError("beat refused: empty name")
    require_schema(conn, FINDINGS_SCHEMA_VERSION, "record beat baseline")
    stamp = _timestamp(now)
    with _Txn(conn):
        row = conn.execute(
            "SELECT id FROM beat_baseline WHERE name = ? AND weight = ?", (name, weight or "")
        ).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE beat_baseline SET last_seen_at = ? WHERE id = ?", (stamp, row["id"])
            )
            return False
        conn.execute(
            "INSERT INTO beat_baseline (name, weight, first_seen_at, last_seen_at)"
            " VALUES (?, ?, ?, ?)",
            (name, weight or "", stamp, stamp),
        )
        return True


def integrity_check(path: Path) -> str:
    """Run `PRAGMA integrity_check` on the database file at `path`; return its verdict."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    return "\n".join(str(row[0]) for row in rows)


def _backup_path(backup_dir: Path, now: datetime) -> Path:
    # Microsecond UTC stamps sort lexically; on a collision step forward one microsecond.
    stamp = now.astimezone(UTC)
    while True:
        candidate = backup_dir / f"hub-{stamp.strftime(_BACKUP_TS_FORMAT)}.db"
        partial = candidate.with_name(candidate.name + ".partial")
        if not candidate.exists() and not partial.exists():
            return candidate
        stamp += timedelta(microseconds=1)


def list_backups(backup_dir: Path) -> list[Path]:
    """Backups written by `backup`, oldest first. Other files in the directory are ignored."""
    if not backup_dir.is_dir():
        return []
    return sorted(p for p in backup_dir.iterdir() if _BACKUP_NAME.match(p.name))


def prune_backups(backup_dir: Path, keep: int = BACKUP_KEEP) -> list[Path]:
    """Keep backups from the newest `keep` UTC days; return the paths removed.

    The newest day keeps every copy (so same-day manual backups survive); each older kept day
    keeps only its newest copy. Retention counts days, so extra same-day backups never push an
    older day out of the window.
    """
    by_day: dict[str, list[Path]] = {}
    for path in list_backups(backup_dir):
        by_day.setdefault(path.name[4:12], []).append(path)
    days = sorted(by_day, reverse=True)
    kept: set[Path] = set()
    if keep > 0 and days:
        kept.update(by_day[days[0]])
        kept.update(by_day[day][-1] for day in days[1:keep])
    doomed = [p for day in sorted(by_day) for p in by_day[day] if p not in kept]
    for path in doomed:
        path.unlink()
    return doomed


@dataclass(frozen=True)
class BackupResult:
    path: Path
    pruned: list[Path]


def backup(
    db_path: Path | str,
    backup_dir: Path | str = DEFAULT_BACKUP_DIR,
    *,
    keep: int = BACKUP_KEEP,
    now: datetime | None = None,
) -> BackupResult:
    """Copy the live database with the online backup API, verify the copy, then prune.

    The copy is written as `<name>.partial`, checked with `PRAGMA integrity_check`, and only
    renamed to its final `hub-<UTC timestamp>.db` name when the check returns `ok`. If the
    copy or the check fails, the `.partial` file is deleted, the error is raised (a failed check
    as a one-line `StoreError`) and nothing is pruned.
    """
    db_path = Path(db_path)
    backup_dir = Path(backup_dir)
    if not db_path.is_file():
        raise StoreError(f"database not found: {db_path}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    final = _backup_path(backup_dir, now or datetime.now(UTC))
    partial = final.with_name(final.name + ".partial")

    try:
        source = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(partial)
            try:
                source.backup(dest)
                # A standalone file: no -wal/-shm companions next to the copy.
                dest.execute("PRAGMA journal_mode = DELETE")
            finally:
                dest.close()
        finally:
            source.close()

        verdict = integrity_check(partial)
        if verdict != "ok":
            lines = verdict.splitlines() or [verdict]
            more = f" (+{len(lines) - 1} more)" if len(lines) > 1 else ""
            raise StoreError(f"backup failed integrity_check: {lines[0]}{more}")
        partial.rename(final)
    except BaseException:
        # Never leave a failed copy behind: repeated failures would accumulate partials.
        partial.unlink(missing_ok=True)
        raise
    return BackupResult(final, prune_backups(backup_dir, keep))
