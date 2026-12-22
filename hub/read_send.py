"""Send the daily read through the operator's own sender, once (``hub read send``).

The repository ships no sender. The seam is a command the instance names (``HUB_READ_SEND_CMD``,
else ``read.send_command`` in config.yaml). It is run with ``--file <frozen page>``, no shell, and
three variables this command sets over anything inherited: ``HUB_LETTER_SUBJECT`` (the configured
label, the tag and the date, nothing from the read), ``HUB_LETTER_RECIPIENT`` (the one configured
destination) and ``HUB_READ_DELIVERY_ID`` (stable per read, so a sender can drop a duplicate:
the same delivery id and the same recipient).
Mail, Readwise or anything else is another command on the same seam, chosen in the instance.

A delivery is one row per read date in ``read_deliveries`` (migration 0013):

- The first send of a date freezes the page: its bytes are copied to
  ``<out-dir>/frozen/<delivery id>.md`` and the row records the date, the delivery id, the sha256,
  the destination, the subject and the page's findings with the evidence identity each was queued
  with. The page must be the one ``hub read write`` recorded for that date (its sha256 is stored
  with the run). Every attempt hands over the frozen file, never a page composed again.
- Each delivery is exactly one of ``pending``, ``sent``, ``failed``, ``unknown``. ``pending`` is
  recorded before the hand-off. It becomes ``sent`` on a zero exit (and the frozen findings move
  from ``queued`` to ``read`` in the same transaction), ``failed`` on a non-zero exit or a sender
  that could not start, and ``unknown`` on a timeout, a sender killed by a signal, an
  interruption during the hand-off, or when a later run finds it still ``pending``. Once
  ``unknown``, a late failure cannot make it retryable; only a person's settlement can.
- Only ``failed`` is handed over again. ``sent`` and ``unknown`` never are, by any command
  (the store refuses it too). ``pending`` and ``unknown`` are listed by ``hub session-open`` until
  a person settles them with ``hub read send settle DATE --sent|--not-sent``, which changes only
  this record and sends nothing.
- A failed delivery is retried by ``hub read send --date DATE``; a run for one date never sends
  another date's read, and ``hub session-open`` lists every failed delivery with that command.
- The destination is frozen too. ``--to-configured-destination`` moves a failed delivery (and no
  other) to the address configured now, in the update that claims the retry; the bytes, subject
  and delivery id stay, and the earlier address is appended to ``earlier_destinations``
  (migration 0014).

A sender must exit non-zero only when the mail was certainly not accepted, because a failed read
is handed over again; one that cannot tell must drop a duplicate, which is the same delivery id
and the same recipient. A read moved to a corrected address keeps its delivery id, so matching on
the id alone would drop it and the hub would record it as sent.

Nothing here posts to Discord or calls a model.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as _date
from pathlib import Path

import yaml

from hub import ic, read, store

# The schema version that carries read_deliveries.earlier_destinations (migration 0014).
SEND_SCHEMA_VERSION = 14

SEND_CMD_ENV = "HUB_READ_SEND_CMD"
DESTINATION_ENV = "HUB_READ_DESTINATION"
SUBJECT_ENV = "HUB_LETTER_SUBJECT"
RECIPIENT_ENV = "HUB_LETTER_RECIPIENT"
DELIVERY_ID_ENV = "HUB_READ_DELIVERY_ID"
# Never handed to a sender: a mailer has no use for the IC tokens.
WITHHELD_ENV = (ic.TOKEN_ENV, ic.PACK_TOKEN_ENV)

CONFIG_SECTION = read.CONFIG_SECTION
CONFIG_SEND_CMD_KEY = "send_command"
CONFIG_DESTINATION_KEY = "destination"
CONFIG_LABEL_KEY = "subject_label"
CONFIG_TAG_KEY = "subject_tag"
DEFAULT_LABEL = "Daily read"
DEFAULT_TAG = "[hub-read]"
DEFAULT_SEND_TIMEOUT_S = 60.0
FROZEN_DIR = "frozen"

PENDING, SENT, FAILED, UNKNOWN = "pending", "sent", "failed", "unknown"
STATUSES = (PENDING, SENT, FAILED, UNKNOWN)
SETTLEABLE = (PENDING, UNKNOWN)
SETTLED_STATUS = {"sent": SENT, "not-sent": FAILED}

# One address, nothing else: no list, no display name, no surrounding space.
_DESTINATION = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 .:()_-]{0,62}[A-Za-z0-9.)])?")
_TAG = re.compile(r"\[[a-z0-9]+(?:-[a-z0-9]+)*\]")
_ERROR_CHARS = 300


class SendError(Exception):
    """The send was refused or could not run; the message is one line."""


# --- configuration ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SendConfig:
    """Where a read goes and how it is labelled; checked when used, never defaulted to a sender."""

    command: str | None
    destination: str | None
    label: str = DEFAULT_LABEL
    tag: str = DEFAULT_TAG


def _config_value(section: dict, key: str, config_path: Path) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise SendError(
            f"{CONFIG_SECTION}.{key} in {config_path} must be a string; refusing to send"
        )
    return value


def resolve_config(config_path: Path = ic.CONFIG_FILE, environ=None) -> SendConfig:
    """The ``read:`` block of config.yaml, with ``HUB_READ_SEND_CMD`` and
    ``HUB_READ_DESTINATION`` winning when set. An undecodable file refuses."""
    environ = os.environ if environ is None else environ
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except OSError:
        data = None
    except (UnicodeDecodeError, yaml.YAMLError):
        raise SendError(f"{config_path} cannot be decoded; refusing to send") from None
    section = data.get(CONFIG_SECTION) if isinstance(data, dict) else None
    section = section if isinstance(section, dict) else {}
    command = environ.get(SEND_CMD_ENV, "").strip()
    if not command:
        command = (_config_value(section, CONFIG_SEND_CMD_KEY, config_path) or "").strip()
    destination = environ.get(DESTINATION_ENV, "")
    if not destination:
        destination = _config_value(section, CONFIG_DESTINATION_KEY, config_path) or ""
    label = _config_value(section, CONFIG_LABEL_KEY, config_path)
    tag = _config_value(section, CONFIG_TAG_KEY, config_path)
    return SendConfig(
        command=command or None,
        destination=destination or None,
        label=DEFAULT_LABEL if label is None else label,
        tag=DEFAULT_TAG if tag is None else tag,
    )


def check_destination(value: str | None) -> str:
    """The one destination, or a refusal before anything is frozen or sent."""
    if not value:
        raise SendError(
            f"no destination: set {CONFIG_SECTION}.{CONFIG_DESTINATION_KEY} in config.yaml or"
            f" {DESTINATION_ENV}; refusing before anything is frozen or sent"
        )
    if _DESTINATION.fullmatch(value) is None:
        raise SendError(
            "the destination is not one address (local@domain and nothing else: no list, no"
            " name, no spaces); refusing before anything is frozen or sent"
        )
    return value


def check_command(value: str | None) -> str:
    """The sender command, or a refusal: there is no default that sends anything."""
    if not value:
        raise SendError(
            f"{SEND_CMD_ENV} is unset and {CONFIG_SECTION}.{CONFIG_SEND_CMD_KEY} is not set;"
            " refusing to send. Point it at a sender command, e.g. a script that sends mail"
        )
    return value


def subject_for(config: SendConfig, on: _date) -> str:
    """The subject: the configured label, the tag and the date. Nothing from the read."""
    if not isinstance(config.label, str) or _LABEL.fullmatch(config.label) is None:
        raise SendError(
            f"{CONFIG_SECTION}.{CONFIG_LABEL_KEY} must be 1 to 64 letters, digits, spaces and"
            " .:()_- (starting with a letter or digit); refusing to send"
        )
    if not isinstance(config.tag, str) or _TAG.fullmatch(config.tag) is None:
        raise SendError(
            f"{CONFIG_SECTION}.{CONFIG_TAG_KEY} must be lower-case words joined by hyphens in"
            f" square brackets, like {DEFAULT_TAG}; refusing to send"
        )
    return f"{config.label} {config.tag} {on.isoformat()}"


def login_name() -> str | None:
    try:
        return getpass.getuser() or None
    except Exception:  # no login name in this environment: the caller asks for --by
        return None


# --- the record ------------------------------------------------------------------------------


@dataclass
class Result:
    """What one ``hub read send`` did."""

    status: str  # sent, failed, unknown, already-sent, quiet, conflict
    lines: list[str] = field(default_factory=list)
    delivery_id: str | None = None
    moved: int = 0

    @property
    def exit_code(self) -> int:
        return 0 if self.status in (SENT, "already-sent", "quiet") else 1


def _stamp(now: datetime | None) -> str:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond:06d}Z"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_schema(conn: sqlite3.Connection) -> None:
    try:
        store.require_schema(conn, SEND_SCHEMA_VERSION, "read send")
    except store.StoreError as exc:
        raise SendError(str(exc)) from None


def delivery(conn: sqlite3.Connection, on: _date) -> sqlite3.Row | None:
    """The delivery recorded for a read date, or None."""
    return conn.execute(
        "SELECT * FROM read_deliveries WHERE read_date = ?", (on.isoformat(),)
    ).fetchone()


def retry_command(on: _date | str) -> str:
    """The command that hands a failed read over again; the date is always named."""
    return f"hub read send --date {on}"


def _require_movable(row: sqlite3.Row | None, on: _date) -> None:
    """``--to-configured-destination`` acts on a failed delivery only; refuse anything else."""
    if row is None:
        raise SendError(
            f"read {on}: no delivery is recorded, so there is none to move to the configured"
            " destination; nothing was sent"
        )
    if row["status"] != FAILED:
        raise SendError(
            f"read {on}: delivery {row['delivery_id']} is {row['status']}; only a failed delivery"
            " can be moved to the configured destination; nothing was sent"
        )


def _first_line(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace").strip()
    line = text.splitlines()[0] if text else "<no stderr>"
    return line[:_ERROR_CHARS]


# --- freezing --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Page:
    """The page ``hub read write`` recorded for a date, bound to its bytes."""

    path: Path
    data: bytes
    sha256: str
    findings: list[dict]


def page_path(out_dir: Path, on: _date) -> Path:
    return Path(out_dir) / f"{on.isoformat()}.md"


def recorded_page(conn: sqlite3.Connection, on: _date, out_dir: Path) -> Page | None:
    """The day's page, if ``hub read write`` recorded exactly these bytes; None on a quiet day.

    A page whose sha256 is not the one stored with ``sweep-<date>`` (rewritten by hand, left by
    an earlier composition, or written before this check existed) refuses: compose it again.
    """
    path = page_path(out_dir, on)
    run = conn.execute(
        "SELECT activity, read_inputs FROM sweep_runs WHERE sweep_date = ?", (on.isoformat(),)
    ).fetchone()
    if not path.is_file():
        if run is not None and run["activity"] == "quiet":
            return None
        raise SendError(f"no read page for {on} at {path}; run `hub read write --date {on}` first")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SendError(f"cannot read {path}: {exc.strerror}") from None
    digest = _sha256(data)
    inputs = json.loads(run["read_inputs"]) if run is not None and run["read_inputs"] else {}
    page = inputs.get("page") if isinstance(inputs, dict) else None
    if not isinstance(page, dict) or page.get("sha256") != digest:
        raise SendError(
            f"the page at {path} is not the one `hub read write` recorded for sweep-{on};"
            f" run `hub read write --date {on}` again"
        )
    findings = []
    for entry in page.get("findings") or []:
        try:
            kind, key, identity = entry["kind"], entry["subject_key"], entry["evidence_identity"]
        except (KeyError, TypeError):
            raise SendError(f"the read recorded for {on} lists a malformed finding") from None
        row = conn.execute(
            "SELECT id FROM findings WHERE kind = ? AND subject_key = ? AND source_identity = ?",
            (kind, key, read.SOURCE_IDENTITY),
        ).fetchone()
        if row is None:
            raise SendError(
                f"a finding on the page for {on} is not in the store; run"
                f" `hub read write --date {on}` again"
            )
        findings.append(
            {"id": row["id"], "kind": kind, "subject_key": key, "evidence_identity": identity}
        )
    return Page(path, data, digest, findings)


def delivery_id_for(on: _date, sha256: str) -> str:
    """Stable for the frozen bytes of one read date."""
    return f"read-{on.isoformat()}-{sha256[:16]}"


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _freeze(
    conn: sqlite3.Connection,
    on: _date,
    out_dir: Path,
    page: Page,
    destination: str,
    subject: str,
    now: datetime | None,
) -> sqlite3.Row:
    """Copy the page's bytes to the frozen file, then record the delivery as pending (attempt 1)."""
    delivery_id = delivery_id_for(on, page.sha256)
    frozen = (Path(out_dir) / FROZEN_DIR / f"{delivery_id}.md").resolve()
    _write_bytes_atomic(frozen, page.data)
    if _sha256(frozen.read_bytes()) != page.sha256:
        raise SendError(f"the frozen copy of read {on} does not match the page; nothing was sent")
    stamp = _stamp(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if delivery(conn, on) is not None:
            raise SendError(
                f"read {on}: another run froze it first; nothing was sent by this run"
                " (run again to see its state)"
            )
        conn.execute(
            "INSERT INTO read_deliveries (read_date, delivery_id, sha256, byte_count,"
            " frozen_path, destination, subject, findings, status, attempts, frozen_at,"
            " attempted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1, ?, ?)",
            (
                on.isoformat(),
                delivery_id,
                page.sha256,
                len(page.data),
                str(frozen),
                destination,
                subject,
                json.dumps(page.findings, sort_keys=True),
                stamp,
                stamp,
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return delivery(conn, on)


def _check_frozen(row: sqlite3.Row) -> Path:
    """The frozen file, if it still holds the recorded bytes; else a refusal."""
    path = Path(row["frozen_path"])
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SendError(
            f"the frozen read {row['delivery_id']} cannot be read ({exc.strerror});"
            " nothing was sent"
        ) from None
    if _sha256(data) != row["sha256"]:
        raise SendError(
            f"the frozen read {row['delivery_id']} no longer matches its sha256; nothing was sent"
        )
    return path


def _page_drift(row: sqlite3.Row, out_dir: Path, on: _date) -> list[str]:
    path = page_path(out_dir, on)
    try:
        current = _sha256(path.read_bytes())
    except OSError:
        current = None
    if current == row["sha256"]:
        return []
    return [
        f"note: the page at {path} no longer matches frozen read {row['delivery_id']};"
        " sending the frozen bytes"
    ]


# --- state changes ---------------------------------------------------------------------------


def _txn(conn: sqlite3.Connection, work):
    conn.execute("BEGIN IMMEDIATE")
    try:
        value = work()
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return value


def _claim_retry(
    conn: sqlite3.Connection, row: sqlite3.Row, destination: str, now: datetime | None
) -> sqlite3.Row:
    """failed -> pending, one more attempt, recorded before the hand-off.

    A destination other than the row's moves the delivery in the same update and keeps the earlier
    address, so a claim lost to another run moves nothing.
    """
    earlier = row["earlier_destinations"]
    if destination != row["destination"]:
        earlier = json.dumps([*json.loads(earlier or "[]"), row["destination"]])

    def work() -> None:
        cur = conn.execute(
            "UPDATE read_deliveries SET status = 'pending', attempts = attempts + 1,"
            " attempted_at = ?, finished_at = NULL, error = NULL,"
            " destination = ?, earlier_destinations = ?"
            " WHERE id = ? AND status = 'failed' AND attempts = ?",
            (_stamp(now), destination, earlier, row["id"], row["attempts"]),
        )
        if cur.rowcount != 1:
            raise SendError(
                f"read {row['read_date']}: delivery {row['delivery_id']} changed as this run"
                " started; nothing was sent (run again to see its state)"
            )

    _txn(conn, work)
    return conn.execute("SELECT * FROM read_deliveries WHERE id = ?", (row["id"],)).fetchone()


def _mark_found_pending(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime | None) -> None:
    """A pending delivery found by a later run: the hand-off may have happened. Never resent."""
    _txn(
        conn,
        lambda: conn.execute(
            "UPDATE read_deliveries SET status = 'unknown', finished_at = ?, error = ?"
            " WHERE id = ? AND status = 'pending' AND attempts = ?",
            (
                _stamp(now),
                "found pending by a later run: an earlier run stopped after the hand-off began,"
                " or is still running",
                row["id"],
                row["attempts"],
            ),
        ),
    )


def _move_findings(conn: sqlite3.Connection, row: sqlite3.Row, now: datetime | None) -> int:
    """Queued -> read for each frozen finding still queued with the frozen evidence identity.

    Runs inside the caller's transaction. A finding no longer queued (closed, or read by another
    delivery) is left alone; the store leaves one queued with a newer revision queued.
    """
    moved = 0
    for entry in json.loads(row["findings"]):
        current = conn.execute(
            "SELECT status FROM findings WHERE id = ?", (entry["id"],)
        ).fetchone()
        if current is None or current["status"] != "queued":
            continue
        store.set_finding_status(
            conn,
            entry["id"],
            "read",
            delivered_evidence_identity=entry["evidence_identity"],
            now=now,
        )
        after = conn.execute("SELECT status FROM findings WHERE id = ?", (entry["id"],)).fetchone()
        moved += after["status"] == "read"
    conn.execute("UPDATE read_deliveries SET findings_moved = ? WHERE id = ?", (moved, row["id"]))
    return moved


def _finish(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    status: str,
    error: str | None,
    now: datetime | None,
) -> tuple[bool, int]:
    """Record this attempt's outcome; on sent, move the findings in the same transaction.

    Only this attempt's row, while pending or marked unknown by a later run, is changed.
    A failed outcome requires pending: it cannot make an unknown delivery retryable. A row a
    person settled meanwhile, or a newer attempt, is left as it is. Conflicts return ``(False, 0)``.
    """

    def work() -> tuple[bool, int]:
        stamp = _stamp(now)
        cur = conn.execute(
            "UPDATE read_deliveries SET status = ?, error = ?, finished_at = ?,"
            " sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END"
            " WHERE id = ? AND attempts = ? AND"
            " (status = 'pending' OR (status = 'unknown' AND ? <> 'failed'))",
            (status, error, stamp, status, stamp, row["id"], row["attempts"], status),
        )
        if cur.rowcount != 1:
            return False, 0
        return True, _move_findings(conn, row, now) if status == SENT else 0

    return _txn(conn, work)


def _hand_off(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    command: str,
    environ,
    timeout_s: float,
    now: datetime | None,
    notes: list[str],
) -> Result:
    frozen = _check_frozen(row)
    env = {k: v for k, v in environ.items() if k not in WITHHELD_ENV}
    env[SUBJECT_ENV] = row["subject"]
    env[RECIPIENT_ENV] = row["destination"]
    env[DELIVERY_ID_ENV] = row["delivery_id"]
    try:
        try:
            proc = subprocess.Popen(
                [command, "--file", str(frozen)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            status = FAILED
            error = f"the sender could not start ({exc.strerror}): {command}"
        else:
            with proc:
                try:
                    _, stderr = proc.communicate(timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    status = UNKNOWN
                    error = f"the sender timed out after {timeout_s:g}s; the read may have gone"
                except BaseException:
                    proc.kill()
                    proc.wait()
                    raise
                else:
                    if proc.returncode == 0:
                        status, error = SENT, None
                    elif proc.returncode < 0:
                        status = UNKNOWN
                        error = (
                            f"the sender was killed by signal {-proc.returncode};"
                            " the read may have gone"
                        )
                    else:
                        status = FAILED
                        error = f"the sender exited {proc.returncode}: {_first_line(stderr)}"
    except BaseException:
        try:
            _finish(
                conn, row, UNKNOWN, "interrupted during the hand-off; the read may have gone", now
            )
        except Exception:  # left pending: the next run records it unknown
            pass
        raise
    recorded, moved = _finish(conn, row, status, error, now)
    on, delivery_id = row["read_date"], row["delivery_id"]
    if not recorded:
        current = conn.execute(
            "SELECT status FROM read_deliveries WHERE id = ?", (row["id"],)
        ).fetchone()
        return Result(
            "conflict",
            [
                *notes,
                f"read {on}: the sender's outcome ({status}) was not recorded: delivery"
                f" {delivery_id} changed while it ran (now {current['status']})",
            ],
            delivery_id,
        )
    if status == SENT:
        line = (
            f"read {on} sent: delivery {delivery_id}, {row['byte_count']} bytes, sha256"
            f" {row['sha256'][:12]}; {moved} finding(s) marked read"
        )
    elif status == FAILED:
        line = (
            f"read {on} not sent: {error}; delivery {delivery_id} is failed:"
            f" `{retry_command(on)}` sends the same frozen bytes again"
        )
    else:
        line = (
            f"read {on} unknown: {error}; delivery {delivery_id} is never sent again by a"
            f" command: check the mailbox, then `hub read send settle {on} --sent|--not-sent`"
        )
    return Result(status, [*notes, line], delivery_id, moved)


# --- the command -----------------------------------------------------------------------------


def send(
    conn: sqlite3.Connection,
    *,
    on: _date,
    out_dir: Path,
    config: SendConfig,
    environ=None,
    timeout_s: float = DEFAULT_SEND_TIMEOUT_S,
    now: datetime | None = None,
    to_configured_destination: bool = False,
) -> Result:
    """Send the read of ``on`` once. See the module docstring for the states.

    ``to_configured_destination`` retries a failed delivery at the destination configured now and
    refuses anything else before any state changes.
    """
    environ = os.environ if environ is None else environ
    _require_schema(conn)
    if conn.in_transaction:
        raise SendError("read send: owns its transactions; the caller has one open")
    destination = check_destination(config.destination)
    command = check_command(config.command)
    subject = subject_for(config, on)
    row = delivery(conn, on)
    if to_configured_destination:
        _require_movable(row, on)
    notes: list[str] = []
    if row is None:
        page = recorded_page(conn, on, out_dir)
        if page is None:
            return Result("quiet", [f"read {on}: a quiet day, no page; nothing sent"])
        row = _freeze(conn, on, out_dir, page, destination, subject, now)
    elif row["status"] == SENT:
        return Result(
            "already-sent",
            [f"read {on}: already sent as {row['delivery_id']} at {row['sent_at']}; nothing sent"],
            row["delivery_id"],
        )
    elif row["status"] == UNKNOWN:
        return Result(
            UNKNOWN,
            [
                f"read {on}: delivery {row['delivery_id']} is unknown (the read may have gone);"
                " it is never sent again by a command: check the mailbox, then"
                f" `hub read send settle {on} --sent|--not-sent`"
            ],
            row["delivery_id"],
        )
    elif row["status"] == PENDING:
        _mark_found_pending(conn, row, now)
        return Result(
            UNKNOWN,
            [
                f"read {on}: delivery {row['delivery_id']} was still pending (an earlier run"
                " stopped after the hand-off began, or is still running); it is now unknown and"
                " is never sent again by a command: check the mailbox, then"
                f" `hub read send settle {on} --sent|--not-sent`"
            ],
            row["delivery_id"],
        )
    else:
        moving = row["destination"] != destination
        if moving and not to_configured_destination:
            raise SendError(
                f"read {on}: delivery {row['delivery_id']} was frozen for another destination"
                " than the one configured now; nothing was sent (to send it to the configured"
                f" one: `{retry_command(on)} --to-configured-destination`)"
            )
        notes = _page_drift(row, out_dir, on)
        _check_frozen(row)
        row = _claim_retry(conn, row, destination, now)
        if moving:
            notes.append(
                f"note: delivery {row['delivery_id']} moved to the configured destination; the"
                " earlier one is kept on its record"
            )
    return _hand_off(conn, row, command, environ, timeout_s, now, notes)


def preview(
    conn: sqlite3.Connection,
    *,
    on: _date,
    out_dir: Path,
    config: SendConfig,
    to_configured_destination: bool = False,
) -> list[str]:
    """What a real run would send, read-only: nothing is frozen, written or sent."""
    _require_schema(conn)
    destination = check_destination(config.destination)
    subject = subject_for(config, on)
    sender = config.command or f"unset ({SEND_CMD_ENV}); a real run refuses"
    row = delivery(conn, on)
    if to_configured_destination:
        _require_movable(row, on)
    if row is None:
        page = recorded_page(conn, on, out_dir)
        if page is None:
            return [f"dry run: read {on}: a quiet day, no page; nothing would be sent"]
        delivery_id, size, digest = delivery_id_for(on, page.sha256), len(page.data), page.sha256
        state = "not frozen yet: a real run freezes these bytes and sends them once"
    else:
        if row["destination"] != destination and to_configured_destination:
            destination = f"{destination} (configured now; moved from {row['destination']})"
        elif row["destination"] != destination:
            hint = " without --to-configured-destination" if row["status"] == FAILED else ""
            destination = (
                f"{row['destination']} (frozen; the configured one differs: a real run refuses"
                f"{hint})"
            )
        else:
            destination = row["destination"]
        subject, delivery_id = row["subject"], row["delivery_id"]
        size, digest = row["byte_count"], row["sha256"]
        state = {
            SENT: "sent: nothing would be sent",
            FAILED: "failed: a real run sends the frozen bytes again",
            UNKNOWN: "unknown: never sent again by a command; settle it by hand",
            PENDING: "pending: a real run records it unknown and sends nothing",
        }[row["status"]]
    return [
        f"dry run: read {on}; nothing written, nothing sent",
        f"  destination: {destination}",
        f"  subject: {subject}",
        f"  delivery id: {delivery_id}",
        f"  bytes: {size}",
        f"  sha256: {digest}",
        f"  sender: {sender}",
        f"  state: {state}",
    ]


def settle(
    conn: sqlite3.Connection, on: _date, outcome: str, by: str, now: datetime | None = None
) -> tuple[sqlite3.Row, int]:
    """Record a person's finding that a pending or unknown delivery did or did not arrive.

    Only the local record changes: ``--sent`` makes it sent and moves its findings to read,
    ``--not-sent`` makes it failed, so ``hub read send --date DATE`` can send the frozen bytes
    again. Any other status is refused. Returns the row as it was before, and the findings moved.
    """
    if outcome not in SETTLED_STATUS:
        raise SendError(f"settle needs --sent or --not-sent (got {outcome!r})")
    if not isinstance(by, str) or not by.strip():
        raise SendError("settle needs a name: pass --by NAME")
    _require_schema(conn)
    status = SETTLED_STATUS[outcome]

    def work() -> tuple[sqlite3.Row, int]:
        row = delivery(conn, on)
        if row is None:
            raise SendError(f"no delivery is recorded for {on}")
        if row["status"] not in SETTLEABLE:
            raise SendError(
                f"delivery {row['delivery_id']} for {on} is {row['status']}; only a pending or"
                " unknown delivery can be settled"
            )
        stamp = _stamp(now)
        conn.execute(
            "UPDATE read_deliveries SET status = ?, settled_from = ?, settled_by = ?,"
            " settled_at = ?, finished_at = ?,"
            " sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END"
            " WHERE id = ? AND status IN ('pending', 'unknown')",
            (status, row["status"], by.strip(), stamp, stamp, status, stamp, row["id"]),
        )
        moved = _move_findings(conn, row, now) if status == SENT else 0
        return row, moved

    return _txn(conn, work)
