"""The session-open status block: pack age, contract drift, open work and stale documents.

Everything here is read-only and best effort: a problem in any section becomes a ``WARN``
line, never an exception, so the caller can always print the block and exit 0.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from hub import config_file, ic, ic_writes, producers, store
from hub.producers.common import truncate

DEFAULT_STALE_DAYS = 30
DEFAULT_PACK_WARN_HOURS = 24
CONFIG_SECTION = "session_open"
CONFIG_STALE_KEY = "stale_days"
CONFIG_PACK_WARN_KEY = "pack_warn_hours"
# Which contract doc carries which pack version (IC's contract-docs response: the handoff
# schema doc is stamped with schema_version, the advisor-actions doc with its own version).
DOC_VERSION_KEY = {"handoff_schema": "schema_version", "advisor_actions": "advisor_actions_version"}
_TITLE_WIDTH = 72
FETCH_TIMEOUT_SECONDS = 5.0  # a hung IC must not hold a session open


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


LOCALTIME = Path("/etc/localtime")


def _local_zone(environ: Mapping[str, str], localtime: Path) -> tuple[tzinfo | None, str | None]:
    """The operator's zone and its IANA name, from ``TZ`` or, with ``TZ`` unset, /etc/localtime.

    ``(None, None)`` means "use the system local zone, and do not name it": the name is only
    given when it is confirmed by loading it through ``ZoneInfo``.
    """
    tz = environ.get("TZ", "").strip().lstrip(":")
    if environ.get("TZ", "").strip():
        try:
            return ZoneInfo(tz), tz
        except Exception:  # unknown or malformed TZ: fall back to the system zone, unnamed
            return None, None
    try:
        resolved = str(localtime.resolve())
        marker = "zoneinfo/"
        name = resolved[resolved.index(marker) + len(marker) :]
        return ZoneInfo(name), name
    except Exception:  # no symlink into a zoneinfo tree, or not a loadable zone
        return None, None


def local_now_line(
    now: datetime,
    environ: Mapping[str, str] | None = None,
    localtime: Path = LOCALTIME,
) -> str:
    """``now: Tue 2026-10-06 20:04 EDT (America/New_York)``: local weekday, date and time."""
    zone, name = _local_zone(os.environ if environ is None else environ, localtime)
    local = now.astimezone(zone) if zone is not None else now.astimezone()
    stamp = local.strftime("%a %Y-%m-%d %H:%M ") + (local.tzname() or local.strftime("%z"))
    return f"now: {stamp}" + (f" ({name})" if name else "")


def _age(then: datetime, now: datetime) -> str:
    seconds = max(0, int((now - then).total_seconds()))
    days, rest = divmod(seconds, 86400)
    if days:
        return f"{days}d {rest // 3600}h"
    return f"{rest // 3600}h {rest % 3600 // 60}m"


def _first_line(text: str) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line if len(line) <= _TITLE_WIDTH else line[: _TITLE_WIDTH - 3] + "..."


def resolve_stale_days(flag: int | None, config_path: Path = ic.CONFIG_FILE) -> tuple[int, str]:
    """Flag wins, then ``session_open.stale_days`` in config.yaml, then the default.

    Returns the value and, when the config value is unusable, a warning text (else "").
    """
    if flag is not None:
        return flag, ""
    config = config_file.load(config_path)
    if config.undecodable:
        return DEFAULT_STALE_DAYS, (
            f"{config_path} cannot be decoded{config.reason};"
            f" ignoring {CONFIG_SECTION}.{CONFIG_STALE_KEY} and using {DEFAULT_STALE_DAYS}"
        )
    data = config.data
    section = data.get(CONFIG_SECTION) if isinstance(data, dict) else None
    if not isinstance(section, dict) or CONFIG_STALE_KEY not in section:
        return DEFAULT_STALE_DAYS, ""
    value = section[CONFIG_STALE_KEY]
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value, ""
    return DEFAULT_STALE_DAYS, (
        f"{CONFIG_SECTION}.{CONFIG_STALE_KEY} in {config_path} must be a non-negative integer;"
        f" using {DEFAULT_STALE_DAYS}"
    )


def resolve_pack_warn_hours(config_path: Path = ic.CONFIG_FILE) -> tuple[float, str]:
    """``session_open.pack_warn_hours`` in config.yaml, else the default; plus a warning text."""
    config = config_file.load(config_path)
    if config.undecodable:
        return DEFAULT_PACK_WARN_HOURS, (
            f"{config_path} cannot be decoded{config.reason};"
            f" ignoring {CONFIG_SECTION}.{CONFIG_PACK_WARN_KEY} and using {DEFAULT_PACK_WARN_HOURS}"
        )
    data = config.data
    section = data.get(CONFIG_SECTION) if isinstance(data, dict) else None
    if not isinstance(section, dict) or CONFIG_PACK_WARN_KEY not in section:
        return DEFAULT_PACK_WARN_HOURS, ""
    value = section[CONFIG_PACK_WARN_KEY]
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 < value < 1e6:
        return value, ""
    return DEFAULT_PACK_WARN_HOURS, (
        f"{CONFIG_SECTION}.{CONFIG_PACK_WARN_KEY} in {config_path} must be a positive number;"
        f" using {DEFAULT_PACK_WARN_HOURS}"
    )


@contextmanager
def _open_readonly(db: Path) -> Iterator[sqlite3.Connection]:
    """Open without creating or changing any file next to the database.

    A WAL database opened even read-only creates ``-wal`` and ``-shm`` files. When no ``-wal``
    exists (the usual case after a clean close) there is no WAL content to miss, so the file
    is opened ``immutable`` in place. When one exists (a writer is live, or it crashed) the
    database and its WAL are copied into a private temporary directory and read there, so
    whatever SQLite creates lands in the copy and is removed with it.
    """
    wal = db.with_name(db.name + "-wal")
    with tempfile.TemporaryDirectory(prefix="hub-session-open-") as scratch:
        if wal.exists():
            copy = Path(scratch) / db.name
            shutil.copyfile(wal, copy.with_name(wal.name))
            shutil.copyfile(db, copy)
            target = copy.resolve().as_uri() + "?mode=ro"
        else:
            target = Path(db).resolve().as_uri() + "?immutable=1"
        conn = sqlite3.connect(target, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def _pack_age_warning(meta: dict, now: datetime, warn_hours: float) -> list[str]:
    """One WARN line when the cached pack is older than ``warn_hours`` or its age is unknown.

    The age runs from the older of the pack's ``generated_at`` and its ``fetched_at``.
    """
    age = ic.cached_pack_age(meta, now)
    if age is None:
        return ["WARN pack: age unknown (generated_at or fetched_at missing); run `hub ic pull`"]
    if age > timedelta(hours=warn_hours):
        return [
            f"WARN pack: older than {warn_hours:g}h (age {_age(now - age, now)}); run `hub ic pull`"
        ]
    return []


def _pack_section(meta_path: Path, now: datetime) -> tuple[list[str], dict | None]:
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [f"WARN pack: {meta_path} not found (run `hub ic pull`)"], None
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else "not valid JSON"
        return [f"WARN pack: cannot read {meta_path}: {reason}"], None
    if not isinstance(meta, dict):
        return [f"WARN pack: {meta_path} is not a JSON object"], None
    fetched = _parse_time(meta.get("fetched_at"))
    if fetched is None:
        return [f"WARN pack: {meta_path} has no usable fetched_at"], meta
    return [
        f"pack: fetched {meta['fetched_at']} (age {_age(fetched, now)});"
        f" generated {meta.get('generated_at')}; schema {meta.get('schema_version')};"
        f" advisor-actions {meta.get('advisor_actions_version')}"
    ], meta


def _drift_section(meta: dict | None) -> list[str]:
    token = None
    try:
        token = ic.read_token()
        docs = ic.fetch_contract_docs(ic.load_base_url(), token, timeout=FETCH_TIMEOUT_SECONDS)
    except ic.IcError as exc:
        return [f"WARN contract: cannot check drift: {ic.redact(str(exc), token)}"]
    problems = []
    for doc in docs:
        parts = []
        version_key = DOC_VERSION_KEY.get(doc.key)
        pack_version = meta.get(version_key) if meta and version_key else None
        if pack_version is not None and doc.stamp != pack_version:
            parts.append(f"stamp {doc.stamp} != pack {version_key} {pack_version}")
        if not doc.stamp_matches:
            parts.append(f"stamp {doc.stamp} != IC expected_stamp {doc.expected_stamp}")
        if parts:
            problems.append(f"WARN contract drift in {doc.name}: " + "; ".join(parts))
    return problems or ["contract: in sync"]


def _titled(label: str, rows: list[str]) -> list[str]:
    return [f"{label}: {len(rows)}", *(f"  {row}" for row in rows)]


def _briefs_section(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT id, body, created_at FROM briefs WHERE status = 'pending' ORDER BY id"
    ).fetchall()
    return _titled(
        "pending briefs",
        [f"#{r['id']} ({r['created_at']}) {_first_line(r['body'])}" for r in rows],
    )


def _status_note(row: sqlite3.Row, now: datetime) -> str:
    """Pending and unknown writes say so until settled; applied ones show what the pack shows."""
    if row["status"] in ("pending", "unknown"):
        then = _parse_time(row["at"])
        age = f", {_age(then, now)} ago" if then else ""
        return (
            f" [{row['status']}{age}: check IC, then"
            f" `hub ic writes settle {row['id']} --applied|--not-applied`]"
        )
    notes = []
    settled = ic_writes.settled_from(row)
    if settled:
        notes.append(f"settled by hand from {settled}")
    if row["status"] == "applied" and "visibility" in row.keys():
        state = row["visibility"] or "not checked"
        detail = row["visibility_detail"] if row["visibility"] else None
        notes.append(f"pack: {state}" + (f" ({detail})" if detail else ""))
    return f" [{'; '.join(notes)}]" if notes else ""


def _ic_writes_section(conn: sqlite3.Connection, now: datetime) -> list[str]:
    rows = ic_writes.recent_writes(conn, now)
    return _titled(
        f"recent IC writes (last {ic_writes.RECENT_HOURS}h)",
        [
            f"#{r['id']} ({r['at']}) {r['action']} {r['target']}" + _status_note(r, now)
            for r in rows
        ],
    )


def _legacy_handoffs_section(conn: sqlite3.Connection) -> list[str]:
    """Rows left in the retired ``handoffs`` table must not vanish silently."""
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM handoffs WHERE status IN ('draft', 'approved')"
        ).fetchone()[0]
    except sqlite3.Error:
        return []
    if not n:
        return []
    return [f"WARN {n} legacy handoffs unapplied (handoffs retired; apply or ignore)"]


def _read_deliveries_section(conn: sqlite3.Connection) -> list[str]:
    """Read deliveries a person must settle or retry, however old, each with its command.

    The date and delivery id only: no content, address or sender error.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'read_deliveries'"
    ).fetchone()
    if exists is None:  # a store below migration 0013
        return []
    rows = conn.execute(
        "SELECT read_date, delivery_id, status, attempted_at FROM read_deliveries"
        " WHERE status IN ('pending', 'unknown', 'failed') ORDER BY read_date"
    ).fetchall()
    lines = []
    for r in rows:
        line = f"WARN read delivery {r['read_date']} {r['delivery_id']}: {r['status']}"
        if r["status"] == "failed":
            line += (
                f", last attempt {r['attempted_at']}; retry it with"
                f" `hub read send --date {r['read_date']}`"
            )
        else:
            line += (
                f" since {r['attempted_at']}; check the mailbox, then"
                f" `hub read send settle {r['read_date']} --sent|--not-sent`"
            )
        lines.append(line)
    return lines


def _wake_section(conn: sqlite3.Connection, now: datetime, zone: tzinfo | None) -> list[str]:
    """What `hub wake` did and what is still due; nothing where it has never run."""
    from hub import wake  # hub.wake imports this module

    return wake.status_lines(conn, lock_file=wake.lock_path(), now=now, zone=zone)


def _levels_section(conn: sqlite3.Connection, now: datetime, zone: tzinfo | None) -> list[str]:
    """How many levels are noted as from before a split, and how many symbols went unchecked."""
    from hub import levels_check  # it imports this module, by way of hub.sweep

    return levels_check.status_lines(conn, now, zone)


def _owed_section(conn: sqlite3.Connection, now: datetime, zone: tzinfo | None) -> list[str]:
    """How many items call for the owner to act, how many are due, and what is unread."""
    from hub import owed  # it imports this module, by way of hub.wake

    return owed.status_lines(conn, now, zone)


def _stale_section(conn: sqlite3.Connection, now: datetime, stale_days: int) -> list[str]:
    stale = []
    for doc in store.list_documents(conn):
        revised = _parse_time(doc["revised_at"])
        if revised is not None and now - revised > timedelta(days=stale_days):
            stale.append(
                f"{doc['slug']} r{doc['revision']} revised {doc['revised_at']}"
                f" ({(now - revised).days}d ago)"
            )
    return _titled(f"documents older than {stale_days}d", stale)


def _producers_section(
    *,
    mv_analyst_root: Path | None,
    week_ahead_root: Path | None,
    triage_queue_dir: Path | None,
) -> list[str]:
    """One line per producer — name, status, candidate count or 'absent', latest as-of."""
    lines: list[str] = []
    for report in producers.status_reports(
        mv_analyst_root=mv_analyst_root,
        week_ahead_root=week_ahead_root,
        triage_queue_dir=triage_queue_dir,
    ):
        as_of = max((c.as_of for c in report.candidates), default="")
        as_of_text = f" latest {as_of}" if as_of else ""
        count_text = f"{report.count} candidate" if report.count != 1 else "1 candidate"
        notes = f" — {truncate('; '.join(report.notes))}" if report.notes else ""
        lines.append(
            f"producer {report.producer}: {report.status} — {count_text}{as_of_text}{notes}"
        )
    return lines


def _guarded(name: str, section: Callable[[], list[str]]) -> list[str]:
    try:
        return section()
    except Exception as exc:  # a session must open whatever goes wrong here
        return [f"WARN {name}: unexpected {type(exc).__name__}"]


def build_block(
    db: Path,
    stale_days: int | None = None,
    *,
    now: datetime | None = None,
    pack_dir: Path = ic.PACK_DIR,
    config_path: Path = ic.CONFIG_FILE,
    mv_analyst_root: Path | None = None,
    week_ahead_root: Path | None = None,
    triage_queue_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    localtime: Path = LOCALTIME,
) -> str:
    now = now or datetime.now(UTC)
    lines = ["== hub session-open =="]
    lines += _guarded("now", lambda: [local_now_line(now, environ, localtime)])
    days, config_warning = resolve_stale_days(stale_days, config_path)
    if config_warning:
        lines.append(f"WARN config: {config_warning}")
    warn_hours, warn_hours_warning = resolve_pack_warn_hours(config_path)
    # One undecodable config.yaml is one warning, not one per setting read from it.
    if warn_hours_warning and "cannot be decoded" not in config_warning:
        lines.append(f"WARN config: {warn_hours_warning}")
    env = os.environ if environ is None else environ
    if env.get(ic.PACK_TOKEN_ENV, "").strip():
        lines.append(
            f"WARN env: {ic.PACK_TOKEN_ENV} is set in this session; it belongs to the scheduled"
            " pull's environment only"
        )

    try:
        pack_lines, meta = _pack_section(pack_dir / ic.META_FILE, now)
        if meta is not None:
            pack_lines += _pack_age_warning(meta, now, warn_hours)
    except Exception as exc:
        pack_lines, meta = [f"WARN pack: unexpected {type(exc).__name__}"], None
    lines += pack_lines
    lines += _guarded("contract", lambda: _drift_section(meta))

    if not db.is_file():
        lines.append(f"WARN store: database not found at {db} (run `hub db init`)")
    else:
        try:
            with _open_readonly(db) as conn:
                zone, _ = _local_zone(env, localtime)
                lines += _store_sections(conn, now, days, zone)
        except (sqlite3.Error, OSError) as exc:
            lines.append(f"WARN store: cannot open {db}: {exc}")

    lines += _guarded(
        "producers",
        lambda: _producers_section(
            mv_analyst_root=mv_analyst_root,
            week_ahead_root=week_ahead_root,
            triage_queue_dir=triage_queue_dir,
        ),
    )

    # Last line of defence: nothing token-shaped or equal to a live token leaves this block.
    block = ic.redact("\n".join(lines), os.environ.get(ic.TOKEN_ENV, "").strip() or None)
    return ic.redact(block, os.environ.get(ic.PACK_TOKEN_ENV, "").strip() or None)


def _store_sections(
    conn: sqlite3.Connection, now: datetime, days: int, zone: tzinfo | None
) -> list[str]:
    lines: list[str] = []
    for name, section in (
        ("briefs", lambda: _briefs_section(conn)),
        ("ic_writes", lambda: _ic_writes_section(conn, now)),
        ("handoffs", lambda: _legacy_handoffs_section(conn)),
        ("read deliveries", lambda: _read_deliveries_section(conn)),
        ("wake", lambda: _wake_section(conn, now, zone)),
        ("levels", lambda: _levels_section(conn, now, zone)),
        ("owed", lambda: _owed_section(conn, now, zone)),
        ("documents", lambda: _stale_section(conn, now, days)),
    ):
        try:
            lines += section()
        except sqlite3.Error as exc:
            lines.append(f"WARN {name}: store query failed: {exc}")
        except Exception as exc:
            lines.append(f"WARN {name}: unexpected {type(exc).__name__}")
    return lines
