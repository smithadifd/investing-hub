"""Notes on levels that a split has made stale: ``hub levels --check``, ``--stale``, ``--leave``.

A check asks the price source for the split events of every symbol whose levels the report would
compare. A note is made only when the report's own rule (``hub.levels.judge_splits``) says that a
level is proven to have stood, with this value, before a split. A symbol counts as checked only
after an answer whose split events were read and a pack that was made after each of them; anything
else is "not checked", never "no split".

Everything is written to three tables of the hub's own store (migration 0017). Nothing is written
to the app, and no level is ever proposed. The clock, the pause, the fetch and the output are
handed in.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path

from hub import bars, ic, levels, observations, store, wake
from hub.bars import UNKNOWN, Bars, NoData, Reason

# The schema version that carries the notes (migration 0017).
SCHEMA_VERSION = 17
DEFAULT_LIMIT, MAX_LIMIT = 40, 100
PAUSE_SECONDS = 1.0
# After this many requests in a row with one of these reasons the run stops.
GIVE_UP_AFTER = 3
NO_ANSWER = (Reason.REFUSED, Reason.TIMEOUT, Reason.UNREACHABLE)
# A good check older than this is warned about at session open.
GOOD_FOR = timedelta(days=14)
LOCK_NAME = "levels.lock"
# The largest number a row of the store can have; a longer one names no note.
_MAX_ID = 2**63 - 1

_SECTION_OF = {kind: section for section, kind in observations.SECTIONS.items()}

SPLITS_UNREADABLE = "the split events could not be read"
NOT_STORED = "it is not stored whether the level was set before it"
NO_DATE_SENT = "the app does not send the date on which a level was set"
NEVER_CHECKED = "never checked for splits (run hub levels --check)"

Show = Callable[[str], None]


class PackError(Exception):
    """There is no cached pack to compare with; the message is one line."""


@dataclass(frozen=True)
class Pack:
    content: dict
    generated: str  # in the stored, sortable form

    @property
    def day(self) -> date:
        """The earliest date anywhere at which it was made, as in the report."""
        return levels.pack_day(self.generated)


def read_pack() -> Pack:
    """The cached pack, when both sections with levels and its date can be read."""
    try:
        cached = ic.read_cached_pack()
    except RecursionError:
        cached = None
    if cached is None:
        raise PackError(f"no readable pack in {ic.PACK_DIR} (run `hub ic pull`)")
    content, _ = cached
    for section in (levels.TARGETS, levels.ALERTS):
        if not isinstance(content.get(section), list):
            raise PackError(f"{section}: that section of the pack cannot be read")
    try:
        generated = observations.parse_time(content.get("generated_at"))
    except OverflowError:
        generated = None
    if generated is None or levels.pack_day(content["generated_at"]) is None:
        raise PackError("the date of the pack cannot be read")
    return Pack(content, observations.generation_key(generated))


def lock_path(db: Path) -> Path:
    """The lock of a check, beside the store itself also when ``db`` is a link to it."""
    return db.resolve().with_name(LOCK_NAME)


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


# --- open notes against the pack --------------------------------------------------------------


def _keyed_rows(pack: Pack) -> dict[levels.Key, list[dict]]:
    """The rows of the pack that can hold a level, under the keys they are recorded by."""
    rows: dict[levels.Key, list[dict]] = {}
    for section in (levels.TARGETS, levels.ALERTS):
        for row in pack.content[section]:
            identity = observations.identify(section, row)
            if identity is not None:
                key = (identity.kind, identity.key_scheme, identity.item_key)
                rows.setdefault(key, []).append(row)
    return rows


def _key(note: sqlite3.Row) -> levels.Key:
    return (note["kind"], note["key_scheme"], note["item_key"])


def _compare_notes(conn: sqlite3.Connection, pack: Pack, now: datetime) -> int:
    """End or mark each open note that the pack is newer than; how many ended.

    Runs inside the caller's transaction, over all open notes.
    """
    rows = _keyed_rows(pack)
    ended = 0
    for note in conn.execute(
        "SELECT * FROM level_notes WHERE state = 'open' AND pack_ts < ? ORDER BY id",
        (pack.generated,),
    ).fetchall():
        held = rows.get(_key(note), [])
        # Several rows under one key do not say which of them the level is on: that ends nothing.
        if len(held) == 1 and _value_is_gone(note, held[0]):
            conn.execute(
                "UPDATE level_notes SET state = 'ended', closed_at = ?, missing_from = NULL"
                " WHERE id = ?",
                (observations.generation_key(now), note["id"]),
            )
            ended += 1
        else:
            conn.execute(
                "UPDATE level_notes SET missing_from = ? WHERE id = ?",
                (None if held else pack.generated, note["id"]),
            )
    return ended


def _value_is_gone(note: sqlite3.Row, row: dict) -> bool:
    level = json.loads(note["level"])
    values = levels.values_held(_SECTION_OF[note["kind"]], row, level["level"])
    return values is not None and level["value"] not in values


# --- the check --------------------------------------------------------------------------------


def check(
    conn: sqlite3.Connection,
    pack: Pack,
    *,
    limit: int,
    fetch: Callable[[str], str],
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    show: Show,
) -> int:
    """Ask about the splits of every symbol with a level to compare; the exit code.

    The caller holds the lock. Each symbol's result is one transaction together with its notes, so
    a run that is stopped keeps what it has found.
    """
    order, ended = _start(conn, pack, clock())
    if ended:
        show(f"notes ended, because the pack no longer holds their value: {ended}")
    if not order:
        show("no symbol with a level to compare; nothing was asked")
        return 0
    asked = good = without_answer = 0
    stopped = None
    for symbol in order:
        if without_answer == GIVE_UP_AFTER:
            stopped = (
                f"stopped after {GIVE_UP_AFTER} requests in a row that were refused or got no"
                " answer"
            )
            break
        if asked == limit:
            stopped = f"stopped at the limit of {limit} requests"
            break
        if asked:
            sleep(PAUSE_SECONDS)
        answer = bars.daily_bars(symbol, fetch=fetch, now=clock)
        asked += 1
        failed = isinstance(answer, NoData) and answer.reason in NO_ANSWER
        without_answer = without_answer + 1 if failed else 0
        good += _take_in(conn, pack, symbol, answer, show)
    not_asked = len(order) - asked
    if stopped is not None:
        show(f"{stopped}; {not_asked} symbols not asked, run it again to go on")
    show(f"symbols: {good} checked, {asked - good} not checked, {not_asked} not asked")
    count = _open_unmarked(conn)
    show(f"open notes: {count}" + (" (run hub levels --stale)" if count else ""))
    return 0 if good == len(order) else 1


def _start(conn: sqlite3.Connection, pack: Pack, now: datetime) -> tuple[list[str], int]:
    """Compare the open notes, write the run and its symbols; the order to ask in."""
    covered = levels.symbols_compared(pack.content)
    with _transaction(conn):
        ended = _compare_notes(conn, pack, now)
        run = conn.execute(
            "INSERT INTO level_check_runs (started_at) VALUES (?)",
            (observations.generation_key(now),),
        ).lastrowid
        conn.executemany(
            "INSERT INTO level_check_symbols (symbol, last_run, result)"
            " VALUES (?, ?, 'not-asked') ON CONFLICT (symbol) DO UPDATE"
            " SET last_run = excluded.last_run, result = 'not-asked', reason = NULL",
            [(symbol, run) for symbol in covered],
        )
    rows = conn.execute(
        "SELECT symbol FROM level_check_symbols WHERE last_run = ?"
        " ORDER BY last_asked IS NOT NULL, last_asked, symbol",
        (run,),
    )
    return [row["symbol"] for row in rows], ended


def _take_in(
    conn: sqlite3.Connection, pack: Pack, symbol: str, answer: Bars | NoData, show: Show
) -> bool:
    """Store one answer with the notes it proves, then say what it was; whether it was good."""
    lines = []
    asked = observations.generation_key(answer.requested_at)
    with _transaction(conn):
        if isinstance(answer, NoData):
            reason = f"{answer.reason.value}: {levels.printable(answer.detail)}"
        elif answer.splits == UNKNOWN:
            reason = SPLITS_UNREADABLE
        else:
            lines = _judge(conn, pack, symbol, answer, asked)
            reason = _pack_too_old(pack, answer)
        good = reason is None
        conn.execute(
            "UPDATE level_check_symbols SET result = ?, reason = ?, last_asked = ?,"
            " last_good = COALESCE(?, last_good) WHERE symbol = ?",
            ("good" if good else "not-checked", reason, asked, asked if good else None, symbol),
        )
    if good:
        dates = ", ".join(str(split.date) for split in answer.splits)
        show(f"{symbol}: checked, " + (f"split on {dates}" if dates else "no split in the year"))
    else:
        show(f"{symbol}: not checked: {reason}")
    for line in lines:
        show(f"  {symbol}: {line}")
    return good


def _pack_too_old(pack: Pack, answer: Bars) -> str | None:
    """Why the pack does not settle every split of the answer, if it does not."""
    late = [s.date for s in answer.splits if levels.pack_may_be_older(pack.day, s)]
    if not late:
        return None
    return (
        f"the pack may be older than the split on {max(late)}; pull again after 12:00 UTC on the"
        " day after it"
    )


def _judge(
    conn: sqlite3.Connection, pack: Pack, symbol: str, answer: Bars, asked: str
) -> list[str]:
    """Make the notes that are proven; a line for each, and for each split without proof."""
    history = levels.recorded_in(conn)
    lines = []
    for judged in levels.judge_splits(symbol, pack.content, answer.splits, history):
        for mark in judged.marks:
            split = mark.split
            if mark.state == "not-stored":
                lines.append(f"split on {split.date}: {NOT_STORED}")
            elif mark.state == "stale":
                ident = _make_note(conn, pack, symbol, judged, split, asked)
                if ident is not None:
                    before = _before(split.date.isoformat(), levels.ratio(split))
                    lines.append(f"note {ident}: {before}")
    return lines


def _before(split_date: str, ratio: str) -> str:
    return f"may be from before the split on {split_date}, {ratio}"


def _make_note(
    conn: sqlite3.Connection,
    pack: Pack,
    symbol: str,
    judged: levels.Judged,
    split: bars.Split,
    created: str,
) -> int | None:
    """The number of the new note, or None when this level, value and split already has one."""
    level = judged.level
    # Sorted keys and nothing between them, so one value has one text.
    text = json.dumps(
        {"level": level.kind, "value": level.trace.value}, sort_keys=True, separators=(",", ":")
    )
    made = conn.execute(
        "INSERT INTO level_notes (kind, key_scheme, item_key, level, split_date, split_ratio,"
        " symbol, stood_since, ratio_remark, pack_ts, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (kind, key_scheme, item_key, level, split_date) DO NOTHING",
        (
            *level.trace.key,
            text,
            split.date.isoformat(),
            levels.ratio(split),
            symbol,
            judged.stood_since.isoformat(),
            int(level.remark is not None),
            pack.generated,
            created,
        ),
    )
    return made.lastrowid if made.rowcount == 1 else None


# --- what is stored ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LastRun:
    started: str
    symbols: tuple[sqlite3.Row, ...]  # those it covered

    @property
    def not_checked(self) -> tuple[sqlite3.Row, ...]:
        return tuple(row for row in self.symbols if row["result"] != "good")


def _last_run(conn: sqlite3.Connection) -> LastRun | None:
    run = conn.execute(
        "SELECT id, started_at FROM level_check_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if run is None:
        return None
    symbols = conn.execute(
        "SELECT symbol, result, reason, last_good FROM level_check_symbols"
        " WHERE last_run = ? ORDER BY symbol",
        (run["id"],),
    )
    return LastRun(run["started_at"], tuple(symbols))


def _open_unmarked(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM level_notes WHERE state = 'open' AND missing_from IS NULL"
    ).fetchone()[0]


def _local_day(stamp: str, zone: tzinfo | None) -> date:
    return wake.local_date(observations.parse_time(stamp), zone)


def status_lines(conn: sqlite3.Connection, now: datetime, zone: tzinfo | None = None) -> list[str]:
    """The one line for session open, of counts and a date; none on a store without the tables."""
    if store.schema_version(conn) < SCHEMA_VERSION:
        return []
    run = _last_run(conn)
    if run is None:
        return [f"levels: {NEVER_CHECKED}"]
    day = _local_day(run.started, zone)
    notes, unchecked = _open_unmarked(conn), len(run.not_checked)
    if notes or unchecked:
        line = (
            f"levels: {notes} may be from before a split, {unchecked} symbols not checked in the"
            f" last run on {day} (run hub levels --stale)"
        )
    else:
        line = f"levels: none known to be from before a split; last run {day}"
    if any(_overdue(row["last_good"], now) for row in run.symbols):
        line = f"WARN {line}; a check is over 14 days old or missing (run hub levels --check)"
    return [line]


def _overdue(last_good: str | None, now: datetime) -> bool:
    then = observations.parse_time(last_good)
    return then is None or now - then > GOOD_FOR


# --- the list of notes ------------------------------------------------------------------------


def show_stale(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    titles: bool,
    show: Show,
    zone: tzinfo | None = None,
) -> int:
    """Print the open notes and the symbols the last run did not check. Always exit code 0.

    The notes are first compared with the cached pack; without a usable one they are printed as
    they are stored. Watchlist names and zone tiers are shown only with ``titles``.
    """
    watchlists: dict[levels.Key, str] = {}
    try:
        pack = read_pack()
    except PackError as exc:
        show(f"not compared with a pack: {exc}")
    else:
        with _transaction(conn):
            ended = _compare_notes(conn, pack, now)
        if ended:
            show(f"notes ended, because the pack no longer holds their value: {ended}")
        watchlists = {
            key: rows[0]["watchlist"]
            for key, rows in _keyed_rows(pack).items()
            if isinstance(rows[0].get("watchlist"), str)
        }
    notes = conn.execute("SELECT * FROM level_notes WHERE state = 'open' ORDER BY id").fetchall()
    show(f"open notes: {len(notes)}")
    if notes:
        show(NO_DATE_SENT)
    for note in notes:
        for line in _note_lines(note, titles, watchlists.get(_key(note))):
            show(line)
    for line in _run_lines(_last_run(conn), zone):
        show(line)
    return 0


def _note_lines(note: sqlite3.Row, titles: bool, watchlist: str | None) -> Iterator[str]:
    where = f' in "{levels.printable(watchlist)}"' if titles and watchlist else ""
    yield f"note {note['id']}: {note['symbol']}, {_level_text(note, titles)}{where}"
    yield f"    {_before(note['split_date'], note['split_ratio'])}"
    yield f"    the pack history shows this value on {note['stood_since']}"
    if note["ratio_remark"]:
        yield f"    {levels.NOT_PROVEN}"
    if note["missing_from"] is not None:
        yield (
            f"    not in the pack of {levels.pack_day(note['missing_from'])}; if you removed it,"
            f" `hub levels --leave {note['id']}` closes this note"
        )


def _level_text(note: sqlite3.Row, titles: bool) -> str:
    """The level as it is stored; the tier of a zone only with ``titles``."""
    level = json.loads(note["level"])
    value = level["value"]
    if level["level"] == "target":
        return f"target {value}"
    if level["level"] == "alert":
        _, condition, threshold = value
        return f"alert {condition} {threshold}"
    tier, low, high = value
    name = f'zone "{levels.printable(tier)}"' if titles and tier else "zone"
    if low is None:
        return f"{name} up to {high}"
    return f"{name} from {low}" if high is None else f"{name} {low} to {high}"


def _run_lines(run: LastRun | None, zone: tzinfo | None) -> Iterator[str]:
    if run is None:
        yield NEVER_CHECKED
        return
    day = _local_day(run.started, zone)
    if not run.symbols:
        yield f"the last run on {day} had no symbol to ask about"
        return
    yield f"symbols not checked in the last run on {day}: {len(run.not_checked)}"
    for row in run.not_checked:
        last = "never" if row["last_good"] is None else _local_day(row["last_good"], zone)
        yield f"  {row['symbol']}: {row['reason'] or 'not asked'}; last good check: {last}"


# --- leaving a level as it is -----------------------------------------------------------------


def leave(conn: sqlite3.Connection, ident: int, *, now: datetime, who: str | None) -> None:
    """Close one open note because its owner leaves the level as it is. Reads no pack."""
    with _transaction(conn):
        note = None
        if ident <= _MAX_ID:
            note = conn.execute("SELECT state FROM level_notes WHERE id = ?", (ident,)).fetchone()
        if note is None:
            raise store.StoreError(f"there is no note {ident}; nothing was changed")
        if note["state"] != "open":
            raise store.StoreError(f"note {ident} is {note['state']}, not open; it stays so")
        conn.execute(
            "UPDATE level_notes SET state = 'left', closed_at = ?, left_by = ? WHERE id = ?",
            (observations.generation_key(now), who or "unknown", ident),
        )
