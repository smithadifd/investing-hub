"""What calls for the owner to act and is still open: ``hub owed``.

An item is made from a recorded pack in which the signal of an active playbook trigger becomes
``hit``, or by the owner for an alert he names. It stays open until he says that it is done or no
longer relevant, until an applied write carries ``owed:ID``, or until a newer recorded pack shows
the trigger executed or another definition. A signal that fades, a missing row, silence and
"I cannot" end nothing.

Everything is kept in three tables of the hub's own store (migration 0018). Nothing is written to
the app, nothing is sent and no model is called. The clock, the zone and the output are handed in.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation

from hub import levels, levels_check, observations, store, wake
from hub.observations import ALERT, TRIGGER

# The schema version that carries the items (migration 0018).
SCHEMA_VERSION = 18

# How rarely the hub asks. The first three numbers are proposed defaults.
FIRST_ASK_DAYS = 3  # local days from the pack that opened an item to its first ask
ASK_EVERY_DAYS = 7  # `hub owed ask` asks at most once in this many days
QUIET_AFTER_ASKS = 3  # after this many asks an item is listed and no longer asked about
CANNOT_DAYS = 7  # how far ahead `hub owed cannot` puts the next ask, without --until

OPEN = "open"
DONE, CHANGED, DROPPED = "done", "changed", "dropped"
OWNER = "owner"
DUE, QUIET, LATER = "due", "quiet", "later"

HIT = "hit"
SIGNALS = observations.TRIGGER_SIGNALS_KNOWN | {"armed"}
# The largest number a row of the store can have; a longer one names no item.
_MAX_ID = 2**63 - 1
_SECTION_OF = {kind: section for section, kind in observations.SECTIONS.items()}

Show = Callable[[str], None]


@dataclass(frozen=True)
class Row:
    """One unambiguous row of a recorded pack."""

    kind: str
    key_scheme: str
    item_key: str
    definition: str
    fields: dict

    @property
    def signal(self) -> str | None:
        """The signal as the pack sent it, or None when it is not one of the known ones.

        It is read from the observed fields: the stored ``state`` leaves out ``armed``.
        """
        signal = self.fields.get("signal")
        return signal if isinstance(signal, str) and signal in SIGNALS else None

    @property
    def status(self) -> str | None:
        status = self.fields.get("status")
        return status if isinstance(status, str) else None

    @property
    def readable(self) -> bool:
        return _readable(self.kind, self.definition)


@dataclass
class TakenIn:
    """What one take-in did."""

    packs: int = 0
    opened: list[int] = field(default_factory=list)
    ended: list[tuple[int, str]] = field(default_factory=list)  # number and outcome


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


def _loads(text: str | None) -> dict:
    try:
        value = json.loads(text) if text is not None else None
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {}


def _readable(kind: str, definition: str) -> bool:
    """Whether a definition says enough to be compared; one that does not opens and ends nothing."""
    parts = _loads(definition)
    if kind == TRIGGER:
        return all(isinstance(parts.get(key), str) for key in ("rule", "action", "status"))
    condition = parts.get("condition_type")
    if not isinstance(condition, str) or not isinstance(parts.get("symbol"), str):
        return False
    return condition == "entry_zone" or _is_number(parts.get("threshold_value"))


def _is_number(value: object) -> bool:
    try:
        return isinstance(value, str) and Decimal(value).is_finite()
    except InvalidOperation:
        return False


# --- recorded packs ---------------------------------------------------------------------------


def _unread(conn: sqlite3.Connection) -> list[str]:
    """The recorded packs a take-in reads now, oldest first; before the first one, the newest."""
    cursor = conn.execute("SELECT pack_ts FROM owed_cursor").fetchone()
    if cursor is None:
        rows = conn.execute(
            "SELECT generated_ts FROM pack_generations ORDER BY generated_ts DESC LIMIT 1"
        )
    else:
        rows = conn.execute(
            "SELECT generated_ts FROM pack_generations WHERE generated_ts > ?"
            " ORDER BY generated_ts",
            (cursor["pack_ts"],),
        )
    return [row["generated_ts"] for row in rows.fetchall()]


def _rows(conn: sqlite3.Connection, pack_ts: str) -> list[Row]:
    """The triggers and alerts of one recorded pack, without those whose key occurs twice."""
    found = conn.execute(
        "SELECT kind, key_scheme, item_key, definition, fields FROM pack_observations"
        " WHERE generated_ts = ? AND kind IN ('trigger', 'alert') AND ambiguous = 0"
        " AND definition IS NOT NULL ORDER BY id",
        (pack_ts,),
    )
    return [
        Row(r["kind"], r["key_scheme"], r["item_key"], r["definition"], _loads(r["fields"]))
        for r in found.fetchall()
    ]


def _remembered(conn: sqlite3.Connection, key_scheme: str, item_key: str) -> str | None:
    """The last known signal of a trigger in the packs read so far, also when they are deleted."""
    found = conn.execute(
        "SELECT signal FROM owed_signals WHERE key_scheme = ? AND item_key = ?",
        (key_scheme, item_key),
    ).fetchone()
    return found["signal"] if found is not None else None


def _last_known(conn: sqlite3.Connection, row: Row) -> str | None:
    """The last known signal of this trigger before the pack that is being read, None without one.

    The first pack with ids has no earlier row under the same key. The trigger is then the one
    row of the pack before it with the same definition; when that is not exactly one row, it
    cannot be told whether the trigger was at ``hit`` before, and it counts as one that was.
    """
    known = _remembered(conn, row.key_scheme, row.item_key)
    if known is not None or row.key_scheme == "name":
        return known
    first = conn.execute(
        "SELECT MIN(generated_ts) FROM pack_observations"
        " WHERE kind = 'trigger' AND key_scheme = 'id' AND item_key = ?",
        (row.item_key,),
    ).fetchone()[0]
    names = conn.execute(
        "SELECT item_key, definition FROM pack_observations"
        " WHERE kind = 'trigger' AND key_scheme = 'name' AND generated_ts ="
        " (SELECT MAX(generated_ts) FROM pack_generations WHERE generated_ts < ?)",
        (first,),
    ).fetchall()
    if not names:
        return None
    same = [name["item_key"] for name in names if name["definition"] == row.definition]
    return _remembered(conn, "name", same[0]) if len(same) == 1 else HIT


def _remember(conn: sqlite3.Connection, rows: list[Row]) -> None:
    """Keep the last known signal of each trigger: the recorded packs are deleted after a while.

    A row without a known signal changes nothing, except that a new id takes over what is known
    of its row with a name while that pack is still there.
    """
    for row in rows:
        if row.kind != TRIGGER:
            continue
        signal = row.signal or _last_known(conn, row)
        if signal is not None:
            conn.execute(
                "INSERT INTO owed_signals (key_scheme, item_key, signal) VALUES (?, ?, ?)"
                " ON CONFLICT (key_scheme, item_key) DO UPDATE SET signal = excluded.signal",
                (row.key_scheme, row.item_key, signal),
            )


# --- taking in --------------------------------------------------------------------------------


def take_in(conn: sqlite3.Connection, now: datetime, zone: tzinfo | None = None) -> TakenIn:
    """Read every recorded pack after the last one read, then the writes that carry an item.

    The items and the cursor are one transaction, so a run that is stopped loses and doubles
    nothing. A second run without a new pack or write changes nothing.
    """
    taken = TakenIn()
    with _transaction(conn):
        first = conn.execute("SELECT 1 FROM owed_cursor").fetchone() is None
        unread = _unread(conn)
        if first and unread:
            # The packs before the first one read open nothing, but what they say is known.
            for earlier in conn.execute(
                "SELECT generated_ts FROM pack_generations WHERE generated_ts < ?"
                " ORDER BY generated_ts",
                (unread[0],),
            ).fetchall():
                _remember(conn, _rows(conn, earlier["generated_ts"]))
        for pack_ts in unread:
            _read_pack(conn, pack_ts, taken, first=first, now=now, zone=zone)
        for item in _open_items(conn):
            write = _write_for(conn, item["id"])
            if write is not None:
                _end(conn, item["id"], CHANGED, f"write:{write}", now)
                taken.ended.append((item["id"], CHANGED))
        if unread:
            conn.execute(
                "INSERT INTO owed_cursor (id, pack_ts) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET pack_ts = excluded.pack_ts",
                (unread[-1],),
            )
    taken.packs = len(unread)
    return taken


def _read_pack(
    conn: sqlite3.Connection,
    pack_ts: str,
    taken: TakenIn,
    *,
    first: bool,
    now: datetime,
    zone: tzinfo | None,
) -> None:
    rows = _rows(conn, pack_ts)
    _take_new_keys(conn, rows)
    by_key = {(row.kind, row.key_scheme, row.item_key): row for row in rows}
    for item in _open_items(conn):
        if item["pack_ts"] >= pack_ts:
            continue
        ending = _ending(conn, item, by_key.get(_key(item)), pack_ts)
        if ending is not None:
            _end(conn, item["id"], *ending, now)
            taken.ended.append((item["id"], ending[0]))
    # Endings come first: a trigger with a new definition can open its next item in the same pack.
    for row in rows:
        if row.kind != TRIGGER or row.signal != HIT or row.status != "active" or not row.readable:
            continue
        if first or _last_known(conn, row) != HIT:
            _call(conn, row, pack_ts, taken, now=now, zone=zone)
    _remember(conn, rows)


def _call(
    conn: sqlite3.Connection,
    row: Row,
    pack_ts: str,
    taken: TakenIn,
    *,
    now: datetime,
    zone: tzinfo | None,
) -> None:
    """A trigger calls: open an item, or count the asks of its open one from the start."""
    again = conn.execute(
        "UPDATE owed_items SET asks = 0"
        " WHERE state = 'open' AND kind = ? AND key_scheme = ? AND item_key = ?",
        (row.kind, row.key_scheme, row.item_key),
    )
    if again.rowcount:
        return
    day = wake.local_date(observations.parse_time(pack_ts), zone)
    taken.opened.append(
        _open(
            conn,
            row.kind,
            row.key_scheme,
            row.item_key,
            row.definition,
            _trigger_name(row),
            pack_ts,
            day + timedelta(days=FIRST_ASK_DAYS),
            now,
        )
    )


def _open(
    conn: sqlite3.Connection,
    kind: str,
    key_scheme: str,
    item_key: str,
    definition: str,
    name: str | None,
    pack_ts: str,
    ask_on: date,
    now: datetime,
) -> int:
    made = conn.execute(
        "INSERT INTO owed_items (kind, key_scheme, item_key, definition, name, pack_ts,"
        " opened_at, ask_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            kind,
            key_scheme,
            item_key,
            definition,
            name,
            pack_ts,
            observations.generation_key(now),
            ask_on.isoformat(),
        ),
    )
    assert made.lastrowid is not None
    return made.lastrowid


def _trigger_name(row: Row) -> str | None:
    """The name of a trigger: a recorded id does not hold it, the cached pack may."""
    if row.key_scheme == "name":
        return _loads(row.item_key).get("name")
    try:
        triggers = levels_check.read_pack().content.get(_SECTION_OF[TRIGGER])
    except levels_check.PackError:
        return None
    names = []
    for one in triggers if isinstance(triggers, list) else ():
        identity = observations.identify(_SECTION_OF[TRIGGER], one)
        if identity is not None and (identity.key_scheme, identity.item_key) == (
            row.key_scheme,
            row.item_key,
        ):
            names.append(one.get("name"))
    if len(names) != 1 or not isinstance(names[0], str) or not names[0].strip():
        return None
    return levels.printable(names[0])


def _take_new_keys(conn: sqlite3.Connection, rows: list[Row]) -> None:
    """Move open items from names to ids when the pack does, where one row has the definition."""
    for kind in (TRIGGER, ALERT):
        ids = [row for row in rows if row.kind == kind and row.key_scheme == "id"]
        if not ids or any(row.kind == kind and row.key_scheme == "name" for row in rows):
            continue
        items = [item for item in _open_items(conn) if item["kind"] == kind]
        held = {item["item_key"] for item in items if item["key_scheme"] == "id"}
        named = [item for item in items if item["key_scheme"] == "name"]
        for item in named:
            same = [row for row in ids if row.definition == item["definition"]]
            twins = [other for other in named if other["definition"] == item["definition"]]
            if len(same) == 1 and len(twins) == 1 and same[0].item_key not in held:
                conn.execute(
                    "UPDATE owed_items SET key_scheme = 'id', item_key = ? WHERE id = ?",
                    (same[0].item_key, item["id"]),
                )


def _ending(
    conn: sqlite3.Connection, item: sqlite3.Row, row: Row | None, pack_ts: str
) -> tuple[str, str] | None:
    """How a newer pack ends an item: its outcome and by what. None when it does not.

    The definition of a trigger holds its status, so an executed trigger has another definition
    too: "executed" is looked at first. A row that cannot be read says nothing.
    """
    if row is not None and not row.readable:
        row = None
    if row is not None and row.kind == TRIGGER and row.status == "executed":
        return DONE, f"pack:{pack_ts}"
    write = _write_for(conn, item["id"], before=pack_ts)
    if write is not None:
        return CHANGED, f"write:{write}"
    if row is not None and row.definition != item["definition"]:
        return CHANGED, f"pack:{pack_ts}"
    return None


def _write_for(conn: sqlite3.Connection, ident: int, before: str | None = None) -> int | None:
    """The first applied write that carries this item and was not undone.

    With ``before``, only one made before that pack. A pending or unknown write is not applied,
    and undoing another write is no answer.
    """
    limit = observations.parse_time(before)
    for write in conn.execute(
        "SELECT id, at FROM ic_writes WHERE source_ref = ? AND status = 'applied'"
        " AND reverted_by IS NULL AND action NOT LIKE 'REVERT\\_%' ESCAPE '\\' ORDER BY id",
        (f"owed:{ident}",),
    ):
        made = observations.parse_time(write["at"])
        if limit is None or (made is not None and made < limit):
            return write["id"]
    return None


# --- the items --------------------------------------------------------------------------------


def _key(item: sqlite3.Row) -> tuple[str, str, str]:
    return (item["kind"], item["key_scheme"], item["item_key"])


def _open_items(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM owed_items WHERE state = 'open' ORDER BY id").fetchall()


def _end(conn: sqlite3.Connection, ident: int, outcome: str, by: str, now: datetime) -> None:
    conn.execute(
        "UPDATE owed_items SET state = 'ended', outcome = ?, ended_at = ?, ended_by = ?"
        " WHERE id = ?",
        (outcome, observations.generation_key(now), by, ident),
    )


def _open_item(conn: sqlite3.Connection, ident: int) -> sqlite3.Row:
    item = None
    if ident <= _MAX_ID:
        item = conn.execute("SELECT * FROM owed_items WHERE id = ?", (ident,)).fetchone()
    if item is None:
        raise store.StoreError(f"there is no item {ident}; nothing was changed")
    if item["state"] != OPEN:
        raise store.StoreError(f"item {ident} has ended ({item['outcome']}); it stays so")
    return item


def _standing(item: sqlite3.Row, today: date) -> str:
    """Whether an open item is asked about: due, quiet after its asks, or later."""
    if item["asks"] >= QUIET_AFTER_ASKS:
        return QUIET
    return DUE if date.fromisoformat(item["ask_on"]) <= today else LATER


def _last_ask(conn: sqlite3.Connection) -> date | None:
    last = conn.execute("SELECT MAX(last_asked_on) FROM owed_items").fetchone()[0]
    return None if last is None else date.fromisoformat(last)


# --- hub owed list ----------------------------------------------------------------------------


def show_list(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    titles: bool,
    show: Show,
    zone: tzinfo | None = None,
) -> int:
    """Print the open items. Names, rules, actions, symbols and reasons only with ``titles``."""
    taken = take_in(conn, now, zone)
    if taken.packs:
        show(f"packs read: {taken.packs}, items opened: {len(taken.opened)}")
    for ident, outcome in taken.ended:
        show(f"item {ident} ended: {outcome}")
    today = wake.local_date(now, zone)
    items = _open_items(conn)
    show(f"open items: {len(items)}")
    for item in items:
        standing = _standing(item, today)
        when = {
            DUE: f"due since {item['ask_on']}",
            QUIET: f"quiet after {item['asks']} asks",
            LATER: f"not asked about before {item['ask_on']}",
        }[standing]
        since = _local_day(item["opened_at"], zone)
        show(f"item {item['id']}: {item['kind']}, open since {since}, {when}")
        if item["cannot_at"] is not None:
            show(f"    you could not act on {_local_day(item['cannot_at'], zone)}")
        if titles:
            show(f"    {_title(item)}")
            for line in _definition_lines(item):
                show(f"    {line}")
            if item["cannot_reason"] is not None:
                show(f"    reason: {levels.printable(item['cannot_reason'])}")
    return 0


def _local_day(stamp: str, zone: tzinfo | None) -> date:
    return wake.local_date(observations.parse_time(stamp), zone)


def _title(item: sqlite3.Row) -> str:
    if item["name"] is not None:
        return f'{item["kind"]} "{levels.printable(item["name"])}"'
    return f"{item['kind']} with the id {_id_of(item)}"


def _id_of(item: sqlite3.Row) -> str:
    return levels.printable(str(json.loads(item["item_key"])))


def _definition_lines(item: sqlite3.Row) -> list[str]:
    parts = json.loads(item["definition"])
    if item["kind"] == TRIGGER:
        return [f"{key}: {levels.printable(parts[key])}" for key in ("rule", "action")]
    words = [parts["symbol"], parts["condition_type"]]
    if parts["condition_type"] != "entry_zone":
        words.append(parts["threshold_value"])
    return [levels.printable(" ".join(words))]


# --- hub owed add -----------------------------------------------------------------------------


def add_alert(
    conn: sqlite3.Connection, name: str, *, now: datetime, zone: tzinfo | None = None
) -> tuple[int, date]:
    """Open an item for the one alert of the cached pack with this name; its number and first ask.

    The owner's word opens it, so the days to the first ask are counted from today.
    """
    pack = levels_check.read_pack()
    section = _SECTION_OF[ALERT]
    wanted = name.strip().casefold()
    identities = [observations.identify(section, row) for row in pack.content[section]]
    found = [
        one
        for one in identities
        if one is not None
        and isinstance(one.row.get("name"), str)
        and one.row["name"].strip().casefold() == wanted
    ]
    if len(found) != 1:
        raise store.StoreError(
            f"{len(found) or 'no'} alerts in the cached pack have that name, exactly one is"
            " needed; nothing was changed"
        )
    (alert,) = found
    same_key = [
        one
        for one in identities
        if one is not None and (one.key_scheme, one.item_key) == (alert.key_scheme, alert.item_key)
    ]
    if len(same_key) != 1 or not _readable(ALERT, alert.definition):
        raise store.StoreError("that alert cannot be read in the cached pack; nothing was changed")
    ask_on = wake.local_date(now, zone) + timedelta(days=FIRST_ASK_DAYS)
    with _transaction(conn):
        for item in _open_items(conn):
            if item["kind"] != ALERT:
                continue
            # The item may still be kept by its name while the cached pack already has ids.
            same_name = (
                item["key_scheme"] != alert.key_scheme and item["name"].strip().casefold() == wanted
            )
            if same_name or _key(item) == (ALERT, alert.key_scheme, alert.item_key):
                raise store.StoreError(
                    f"that alert already has the open item {item['id']}; nothing was changed"
                )
        ident = _open(
            conn,
            ALERT,
            alert.key_scheme,
            alert.item_key,
            alert.definition,
            alert.row["name"],
            pack.generated,
            ask_on,
            now,
        )
    return ident, ask_on


# --- hub owed ask -----------------------------------------------------------------------------


def ask(conn: sqlite3.Connection, *, now: datetime, show: Show, zone: tzinfo | None = None) -> int:
    """Print one question about everything that is due, at most once in ``ASK_EVERY_DAYS`` days.

    The ask is stored before it is printed. A second run on the same day asks the same again, as
    far as it is not answered, and counts nothing.
    """
    take_in(conn, now, zone)
    today = wake.local_date(now, zone)
    with _transaction(conn):
        last = _last_ask(conn)
        items = _open_items(conn)
        due = [item for item in items if _standing(item, today) == DUE]
        if last == today:
            asked = [
                item
                for item in items
                if item["last_asked_on"] == today.isoformat()
                and date.fromisoformat(item["ask_on"]) <= today
            ]
        elif last is None or (today - last).days >= ASK_EVERY_DAYS:
            asked = due
            conn.executemany(
                "UPDATE owed_items SET asks = asks + 1, last_asked_on = ? WHERE id = ?",
                [(today.isoformat(), item["id"]) for item in due],
            )
        else:
            asked = None
    if asked is None:
        after = last + timedelta(days=ASK_EVERY_DAYS)
        show(f"nothing to ask: the last question was on {last}, the next can come on {after}")
        return 0
    if not asked:
        show("nothing to ask")
        return 0
    show("Did you act on these, can you not, or are they no longer relevant?")
    for item in asked:
        day = _local_day(item["pack_ts"], zone)
        why = f"hit in the pack of {day}" if item["kind"] == TRIGGER else "you asked to be reminded"
        show(f"item {item['id']}: {_title(item)}, {why}")
        for line in _definition_lines(item):
            show(f"    {line}")
    show(
        "record each answer: hub owed done ID | hub owed cannot ID [--reason TEXT] [--until DATE]"
        " | hub owed drop ID"
    )
    return 0


# --- his answers ------------------------------------------------------------------------------


def cannot(
    conn: sqlite3.Connection,
    ident: int,
    *,
    reason: str | None,
    until: date | None,
    now: datetime,
    show: Show,
    zone: tzinfo | None = None,
) -> int:
    """Store that he cannot act now, and print the commands that would change the order.

    The item stays open. The commands are proposals: the hub runs none of them.
    """
    today = wake.local_date(now, zone)
    until = today + timedelta(days=CANNOT_DAYS) if until is None else until
    if until <= today:
        raise store.StoreError("--until must be a day after today; nothing was changed")
    with _transaction(conn):
        item = _open_item(conn, ident)
        conn.execute(
            "UPDATE owed_items SET cannot_at = ?, cannot_reason = ?, ask_on = ?, asks = 0"
            " WHERE id = ?",
            (
                observations.generation_key(now),
                reason if reason and reason.strip() else None,
                until.isoformat(),
                ident,
            ),
        )
    show(f"item {ident} stays open; not asked about before {until}")
    commands = _proposals(item)
    if not commands:
        show(
            "its name or id cannot be printed as a command: look it up in the app, and put"
            f" --source-ref owed:{ident} on the hub ic command"
        )
        return 0
    show("to change it, settle how with him, fill in what stands in <>, then run one of these:")
    for command in commands:
        show(f"    {command}")
    if item["kind"] == ALERT:
        show("each of them needs his yes, then --yes")
    return 0


def _proposals(item: sqlite3.Row) -> list[str]:
    """The fitting ``hub ic`` commands; none when the name or id cannot be printed as it is.

    What he has to decide stays a placeholder in <>. The placeholders are not quoted on purpose:
    a command run as it stands fails in the shell.
    """
    by_id = item["kind"] == TRIGGER and item["key_scheme"] == "id"
    wanted = str(json.loads(item["item_key"])) if by_id else item["name"]
    if levels.printable(wanted) != wanted:
        return []
    ref = f"--source-ref owed:{item['id']}"
    if item["kind"] == TRIGGER:
        verbs = [("trigger update", "--rule <RULE> --action <ACTION> "), ("trigger retire", "")]
    else:
        verbs = [("alert modify", "--threshold <LEVEL> "), ("alert modify", "--inactive ")]
        if json.loads(item["definition"])["condition_type"] == "entry_zone":
            del verbs[0]
    dash, which = wanted.startswith("-"), shlex.quote(wanted)
    if by_id:
        which = f"--id={which}" if dash else f"--id {which}"
    elif dash:
        # A name that looks like a flag goes last, behind the end of the flags.
        return [f"hub ic {verb} {flags}{ref} -- {which}" for verb, flags in verbs]
    return [f"hub ic {verb} {which} {flags}{ref}" for verb, flags in verbs]


def close(conn: sqlite3.Connection, ident: int, outcome: str, *, now: datetime) -> None:
    """End one open item by the owner's word: ``done`` or ``dropped``."""
    with _transaction(conn):
        _open_item(conn, ident)
        _end(conn, ident, outcome, OWNER, now)


# --- session open -----------------------------------------------------------------------------


def status_lines(conn: sqlite3.Connection, now: datetime, zone: tzinfo | None = None) -> list[str]:
    """The one line for session open, of counts only; none on a store without the tables."""
    if store.schema_version(conn) < SCHEMA_VERSION:
        return []
    today = wake.local_date(now, zone)
    standings = [_standing(item, today) for item in _open_items(conn)]
    due, unread = standings.count(DUE), len(_unread(conn))
    line = (
        f"owed: {len(standings)} open, {due} due, {standings.count(QUIET)} quiet,"
        f" {unread} packs not read"
    )
    # Unread packs count too: nothing becomes due before they are read.
    if due or unread:
        line += " (run hub owed ask)"
    return [line]
