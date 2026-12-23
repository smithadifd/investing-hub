"""The change digest: collect what is worth an email, decide once a day, show it, send nothing.

``hub wake`` calls this module when ``digest.mode`` in ``config.yaml`` is ``preview``. With the
mode ``off`` (the default) the wake never reaches it. There is no sender here, no network and no
model. The design and its reasons are in ``docs/change-digest.md``.

Invariant: a line reaches a preview only when a wake read its source whole, compared it with the
digest's own last baseline of that source and found a real change; each such change makes exactly
one line, each local date has at most one decision, and nothing is ever sent.

1. :meth:`Digest.take_in`, after the wake's sweep and before its steps are marked done, compares
   each source the wake read whole with ``digest_baseline`` and stores the new lines and the new
   baseline in one transaction. A source not read whole changes neither. A stop before the commit
   leaves both as they were, and the next wake makes the same comparison.
2. :meth:`Digest.finish`, at the end of the wake, makes the decision of the date whose daily run
   is done, once, and stores it with the exact text in one transaction. Then it writes the file of
   every stored preview that has none, so a stop between the two is repaired by the next wake.

The baseline keeps the last known state of each thing. A theme, an alert or a value that a source
does not show or cannot measure now keeps its earlier state there, so a later change is still
compared with what was last known. A first sighting is a baseline and makes no line.

Fields read from the pack: the alerts' name, id, symbol, definition, state and time of the last
firing, the firings' name, symbol and time, and the signal of each playbook trigger. Positions,
quantities, values, accounts and notes are never read.

Parts 1 and 2 have no live source yet. :func:`take_writes` and :func:`take_suggestions` hold their
rules and nothing calls them with real rows.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import date as _date
from pathlib import Path

import yaml

from hub import letter, observations, read, store, sweep
from hub.producers.common import MV_ANALYST, WEEK_AHEAD

# The schema version that carries the digest's tables (migration 0016).
DIGEST_SCHEMA_VERSION = 16
DEFAULT_OUT_DIR = Path("out/digest")
CONFIG_SECTION, CONFIG_MODE_KEY = "digest", "mode"
OFF, PREVIEW = "off", "preview"

CHANGED, NEEDS_YOU, WORTH_KNOWING = 1, 2, 3
HEADINGS = {
    CHANGED: "What the hub changed in the app",
    NEEDS_YOU: "What needs you",
    WORTH_KNOWING: "Worth knowing",
}
SUBJECT_WORDS = {
    CHANGED: ("change in the app", "changes in the app"),
    NEEDS_YOU: ("thing needs you", "things need you"),
    WORTH_KNOWING: ("thing worth knowing", "things worth knowing"),
}
LIMITS = {CHANGED: 10, NEEDS_YOU: 5, WORTH_KNOWING: 3}

MAX_EMAILS, CAP_WINDOW = 3, timedelta(hours=168)
# Emails that count toward the cap: shown, sent, or perhaps sent.
COUNTED = ("preview", "pending", "sent", "unknown")
STALE_AFTER = timedelta(days=21)
FRIDAY = 4

NOTHING, CAPPED, RETRY, EMAIL, NOT_YET = "nothing", "capped", "retry", "email", "not-yet"
_SAYS = {
    NOTHING: "nothing to say",
    CAPPED: f"no email, {MAX_EMAILS} in the last 7 days; the lines wait",
    RETRY: "an earlier email failed and comes first; no new one",
    NOT_YET: "no email, the lines wait for a Friday",
}

# The sources of the baseline, beside the producers' own names.
PACK, SUGGESTIONS = "pack", "suggestions"
APPROACHING, FIRED = "approaching", "triggered_recently"
# The pack gives a firing's time twice, in its list and at the alert. The app takes the two one
# after the other, so two times of one alert this close, one from each place, can be one firing.
ONE_FIRING = timedelta(minutes=5)
# Longer than the pack's list reaches back: a firing seen before is known when it is seen again.
KEEP_FIRINGS = timedelta(days=14)
UNWATCHED_SIGNALS = ("unwatched", "disarmed")

PREVIEW_NOTE = (
    "Preview for {on}. Nothing was sent. Upkeep is counted only in an email that goes out anyway,"
    " so a quiet week hides it until the next one."
)


class DigestError(Exception):
    """The digest is configured wrongly; the message is one line."""


def resolve_mode(config_path: Path) -> str:
    """``digest.mode`` in config.yaml: ``off`` (also when missing) or ``preview``.

    Any other value raises :class:`DigestError`. YAML reads a bare ``off`` as false, so false is
    ``off``. A file that cannot be read or parsed gives no mode, which is ``off``.
    """
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except Exception:
        # Not only YAMLError: the reader raises ValueError, KeyError, IndexError or AttributeError
        # for a value its tag or shape does not fit, and RecursionError for deep nesting.
        return OFF
    section = data.get(CONFIG_SECTION) if isinstance(data, dict) else None
    if section is None:
        return OFF
    name = f"{CONFIG_SECTION}.{CONFIG_MODE_KEY}"
    if not isinstance(section, dict):
        raise DigestError(f"{CONFIG_SECTION} in {config_path} must hold `{CONFIG_MODE_KEY}:`")
    value = section.get(CONFIG_MODE_KEY, OFF)
    if value is False or value == OFF:
        return OFF
    if value == PREVIEW:
        return PREVIEW
    raise DigestError(
        f"{name} in {config_path} is {str(value)!r}, not {OFF} or {PREVIEW}; nothing was done"
    )


# --- small things -----------------------------------------------------------------------------


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


def _clean(text: object) -> str:
    """One line of printable text: source text cannot add a line or a heading of its own."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())


def _hash(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:16]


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


# --- lines ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    """One line that may go out. ``identity`` is the part of the evidence that is its key."""

    part: int
    topic: str
    identity: object
    text: str
    source: str
    evidence: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return _hash(self.identity)


def _store_lines(conn: sqlite3.Connection, lines: Iterable[Line], now: datetime) -> int:
    """Store the lines that are not there yet; returns how many. The caller has a transaction.

    A line of part 3 whose source is the week-ahead folder is not taken in: that is the weekly
    analysis, which is not retold. Parts 1 and 2 are never a retelling.
    """
    stored = 0
    for line in lines:
        if line.part == WORTH_KNOWING and line.source == WEEK_AHEAD:
            continue
        evidence = {"identity": line.identity, **line.evidence}
        stored += conn.execute(
            "INSERT INTO digest_items (part, topic, evidence_key, evidence, source, text,"
            " taken_in_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (topic, evidence_key) DO NOTHING",
            (
                line.part,
                line.topic,
                line.key,
                json.dumps(evidence, sort_keys=True),
                line.source,
                line.text,
                _stamp(now),
            ),
        ).rowcount
    return stored


def waiting(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The lines that wait for an email, oldest first: ``waiting`` and shown in no preview."""
    return conn.execute(
        "SELECT * FROM digest_items WHERE state = 'waiting' AND shown_in IS NULL"
        " ORDER BY taken_in_at, id"
    ).fetchall()


def _drop(conn: sqlite3.Connection, item_id: int, reason: str) -> None:
    conn.execute(
        "UPDATE digest_items SET state = 'dropped', reason = ? WHERE id = ?", (reason, item_id)
    )


# --- the baseline -----------------------------------------------------------------------------


def _baseline(conn: sqlite3.Connection, source: str) -> tuple[int, dict] | None:
    row = conn.execute(
        "SELECT revision, state FROM digest_baseline WHERE source = ?", (source,)
    ).fetchone()
    return None if row is None else (row["revision"], json.loads(row["state"]))


def _set_baseline(conn: sqlite3.Connection, source: str, state: dict, now: datetime) -> None:
    conn.execute(
        "INSERT INTO digest_baseline (source, revision, state, taken_at) VALUES (?, 1, ?, ?)"
        " ON CONFLICT (source) DO UPDATE SET revision = digest_baseline.revision + 1,"
        " state = excluded.state, taken_at = excluded.taken_at",
        (source, json.dumps(state, sort_keys=True), _stamp(now)),
    )


# --- part 3: themes ---------------------------------------------------------------------------


def theme_state(axes: Mapping[str, dict]) -> dict:
    """Each theme's title and positions as sorted pairs of who and what: no date, no episode."""
    return {
        slug: {
            "title": axis["state"]["title"],
            "positions": sorted([p["guest"], p["position"]] for p in axis["state"]["positions"]),
        }
        for slug, axis in axes.items()
    }


def _views_text(views: Sequence[dict]) -> str:
    names = ", ".join(_clean(view["id"]) for view in views)
    return f"view {names}" if len(views) == 1 else f"views {names}"


def _positions_text(before: list, after: list) -> str:
    """What moved: old and new for one who stays, and who came or went."""
    gone = [pair for pair in before if pair not in after]
    new = [pair for pair in after if pair not in before]
    parts = []
    for who in sorted({pair[0] for pair in (*gone, *new)}):
        old_text = " / ".join(f'"{_clean(what)}"' for name, what in gone if name == who)
        new_text = " / ".join(f'"{_clean(what)}"' for name, what in new if name == who)
        if old_text and new_text:
            parts.append(f"{_clean(who)}: {old_text} -> {new_text}")
        elif new_text:
            parts.append(f"{_clean(who)}, new: {new_text}")
        else:
            parts.append(f"{_clean(who)}, no longer listed: {old_text}")
    return "; ".join(parts) or "a repeated position was added or removed"


def _theme_lines(
    before: dict, now: dict, revision: int, views: list[dict], word: str | None
) -> list[Line]:
    lines = []
    for slug, axis in sorted(now.items()):
        old = before.get(slug)
        if old is None or old["positions"] == axis["positions"]:
            continue
        mapped = read.mapped_views(views, "beats", slug)
        if not mapped:
            continue
        moved = _positions_text(old["positions"], axis["positions"])
        text = f'Theme "{_clean(axis["title"])}" moved ({_views_text(mapped)}). {moved}'
        lines.append(
            Line(
                WORTH_KNOWING,
                f"theme:{slug}",
                {"baseline": revision, "from": old["positions"], "to": axis["positions"]},
                text + (f" [{word}]" if word else ""),
                MV_ANALYST,
                {"views": [view["id"] for view in mapped]},
            )
        )
    return lines


# --- part 3: the pack -------------------------------------------------------------------------


def _alerts(pack: dict, generated: datetime) -> dict[str, tuple[observations.Observation, dict]]:
    """The pack's alerts by key. A key that occurs twice cannot be compared and is left out."""
    found: dict[str, list] = {}
    for row in pack.get("active_alerts") or ():
        # One section only: the digest never hands over the rest of the pack.
        for seen in observations.extract({"active_alerts": [row]}, generated)[0]:
            found.setdefault(f"{seen.key_scheme}:{seen.item_key}", []).append((seen, row))
    return {key: rows[0] for key, rows in found.items() if len(rows) == 1}


def _time(value: object) -> datetime | None:
    """A time as an instant; None when it is missing or unreadable, also when out of range."""
    try:
        return observations.parse_time(value)
    except OverflowError:
        return None


def _who(name: object, symbol: object) -> list[str] | None:
    """The alert a firing belongs to: its name and symbol, or None when one is missing."""
    if not all(isinstance(v, str) and v.strip() for v in (name, symbol)):
        return None
    return [name.strip(), symbol.strip().upper()]


def _firings(pack: dict) -> list[list[str]]:
    """Each firing the pack lists as alert name, symbol and time, without repeats."""
    found = []
    for row in pack.get("recent_triggers") or ():
        if not isinstance(row, dict):
            continue
        who, fired = _who(row.get("alert_name"), row.get("symbol")), _time(row.get("triggered_at"))
        if who is not None and fired is not None and [*who, _stamp(fired)] not in found:
            found.append([*who, _stamp(fired)])
    return found


def _own_time(row: dict, generated: datetime) -> str | None:
    """The time of the alert's last firing; one ahead of the pack is not trusted."""
    fired = _time(row.get("last_triggered_at"))
    if fired is None or fired - generated > observations.CLOCK_SKEW:
        return None
    return _stamp(fired)


def _match(
    known: list[list], listed: list[list[str]], owns: Iterable[list[str]]
) -> tuple[list[list], list[list]]:
    """All firings with these times added, and those of them that no earlier pack has shown.

    A firing is a name, a symbol, its time in the pack's list and its time at the alert, None where
    that place has not shown it. The match of the two is one to one: the nearest two times go
    together first, so equal ones before all others, at most ``ONE_FIRING`` apart. A firing that
    has both its times takes part in no later match. Two times of one place are two firings.
    """
    firings = [list(f) for f in known]
    for place, times in ((2, listed), (3, owns)):
        for name, symbol, at in times:
            if not any(f[:2] == [name, symbol] and f[place] == at for f in firings):
                firings.append([name, symbol, at, None] if place == 2 else [name, symbol, None, at])
    # Of two as near, the own time that is not before the listed one: the app takes it later.
    near = sorted(
        (gap, own[3] < one[2], one, own)
        for one in firings
        for own in firings
        if one[3] is None and own[2] is None and one[:2] == own[:2]
        if (gap := abs(_instant(one[2]) - _instant(own[3]))) <= ONE_FIRING
    )
    for _, _, one, own in near:
        if one[3] is None and own in firings:
            one[3] = own[3]
            firings.remove(own)
    shown = {(*f[:2], place, f[place]) for f in known for place in (2, 3) if f[place]}
    return firings, [f for f in firings if not {(*f[:2], 2, f[2]), (*f[:2], 3, f[3])} & shown]


def _upkeep(pack: dict, noise_count: int) -> dict:
    often = Counter(
        (row["alert_name"], str(row.get("symbol")))
        for row in pack.get("recent_triggers") or ()
        if isinstance(row, dict) and isinstance(row.get("alert_name"), str)
    )
    return {
        "often": sum(count >= noise_count for count in often.values()),
        "unwatched": sum(
            isinstance(row, dict) and row.get("signal") in UNWATCHED_SIGNALS
            for row in pack.get("triggers") or ()
        ),
    }


def _compare_pack(
    pack: dict, alerts: dict, before: dict, noise_count: int
) -> tuple[dict, list[list[str]], list[str]]:
    """The new baseline, the firings to tell, and the keys of the alerts whose state is news itself.

    A firing is seen in the pack's list, by the alert's own time, or by a move to
    ``triggered_recently``. However it is seen first, it is news once:

    - ``firings`` in the baseline keeps each firing with its time from the list and its own time,
      matched one to one (:func:`_match`), so a time with a partner stands for no other firing;
    - a listed firing is new when neither the list nor the alert's own time has shown it before;
    - an own time is new when it is later than the one known before. With none known before it must
      be later than the last pack, or come with a move to ``triggered_recently``;
    - the state is news only when the pack gives no time for the firing. ``untimed`` keeps the time
      of that pack, and the newest firing up to it that gets a time later is the one already told.

    A missing time leaves the known one as it is. A first sighting and a changed definition are a
    baseline for the own time and the state. Any other own time that is not new is not kept as a
    firing, so the list can still show that firing as new.
    """
    generated = observations.pack_generation(pack)
    listed = _firings(pack)
    named = [
        (key, seen, who, _own_time(row, generated))
        for key, (seen, row) in sorted(alerts.items())
        if (who := _who(row.get("name"), row.get("symbol"))) is not None
    ]
    owns = [[*who, own] for _, _, who, own in named if own is not None]
    firings, new = _match(before.get("firings", []), listed, owns)
    fired = [[*f[:3], "list"] for f in new if f[2] is not None]
    kept = [f for f in firings if f not in new or f[2] is not None]
    entries, moves = dict(before.get("alerts", {})), []
    for key, seen, who, own in named:
        old = entries.get(key) or {"definition": None, "state": None, "own": None, "untimed": None}
        same = old["definition"] == seen.definition
        measured = None if seen.state is None else json.loads(seen.state)
        # Not measured now: the last known state stays.
        state = old["state"] if measured is None and same else measured
        moved = same and old["state"] is not None and state != old["state"]
        untimed = old["untimed"]
        alone = [*who, None, own]
        if own is not None and alone in new:
            if old["own"] is not None:
                later = own > old["own"]
            else:
                later = same and (
                    own > before["generated_at"]
                    or untimed is not None
                    or (moved and state == FIRED)
                )
            if (later or not same) and alone not in kept:
                kept.append(alone)
                if same:
                    fired.append([*who, own, "own"])
        if untimed is not None:
            told = [f for f in fired if f[:2] == who and f[2] <= untimed]
            if told:
                fired.remove(max(told))
                untimed = None
        if state == FIRED and not (same and old["state"] == FIRED):
            if own is None and not any(f[:2] == who for f in listed):
                untimed = _stamp(generated)
                if moved:
                    moves.append(key)
        elif moved and state == APPROACHING:
            moves.append(key)
        if measured is None and any(f[:2] == who for f in fired):
            state = FIRED  # told by its time, so the state it leads to is no news
        entries[key] = {
            "definition": seen.definition,
            "state": state,
            "own": max(filter(None, (own, old["own"])), default=None),
            "untimed": untimed,
        }
    oldest = _stamp(generated - KEEP_FIRINGS)

    state = {
        "generated_at": _stamp(generated),
        "alerts": entries,
        "firings": [f for f in kept if max(f[2] or "", f[3] or "") >= oldest],
        "upkeep": _upkeep(pack, noise_count),
    }
    return state, sorted(fired, key=lambda f: (f[2], f[:2])), moves


def _pack_lines(
    before: dict,
    state: dict,
    fired: list[list[str]],
    moves: list[str],
    alerts: dict,
    revision: int,
    views: list[dict],
    zone: tzinfo | None,
) -> list[Line]:
    """One line per new firing, and one per alert whose state is news itself."""
    lines = []
    for name, symbol, at, place in fired:
        mapped = read.mapped_views(views, "watching", symbol)
        if not mapped:
            continue
        when = _instant(at).astimezone(zone).strftime("%Y-%m-%d %H:%M")
        lines.append(
            Line(
                WORTH_KNOWING,
                f"alert:{_hash([name, symbol])}",
                # A listed time and an own time that are equal can be those of two firings.
                {"fired_at": at, "place": place},
                f'Alert "{_clean(name)}" on {_clean(symbol)} fired on {when}'
                f" ({_views_text(mapped)}).",
                PACK,
                {"alert": name, "symbol": symbol, "baseline": revision},
            )
        )
    for key in moves:
        row, is_now = alerts[key][1], state["alerts"][key]["state"]
        name, symbol = _who(row.get("name"), row.get("symbol"))
        mapped = read.mapped_views(views, "watching", symbol)
        if not mapped:
            continue
        what = "came close to its level" if is_now == APPROACHING else "fired"
        old = before["alerts"][key]["state"]
        lines.append(
            Line(
                WORTH_KNOWING,
                f"alert:{_hash([name, symbol])}",
                {"baseline": revision, "alert": key, "from": old, "to": is_now},
                f'Alert "{_clean(name)}" on {_clean(symbol)} {what} ({_views_text(mapped)}).',
                PACK,
                {"symbol": symbol},
            )
        )
    return lines


# --- parts 1 and 2: rules without a live source ------------------------------------------------


@dataclass(frozen=True)
class AppWrite:
    """One write to the app, as a writer that stores who, why and from when would hand it over."""

    id: int
    object: str
    old: str | None
    new: str | None
    status: str  # as in ic_writes: pending, applied, failed or unknown
    attended: bool  # made in a session with the owner
    reason: str
    source: str
    source_date: str
    undoes: int | None = None


def _write_line(write: AppWrite) -> Line:
    if write.status == "unknown":
        what = "not known whether the app took it"
    elif write.old is None:
        what = "changed, old value not recorded"
    elif write.new is None:
        what = "changed, new value not recorded"
    else:
        what = f"{_clean(write.old)} -> {_clean(write.new)}"
    undone = "undone: " if write.undoes is not None else ""
    return Line(
        CHANGED,
        f"write:{write.id}",
        {"status": write.status},
        f"{_clean(write.object)}: {undone}{what}. Why: {_clean(write.reason)}."
        f" Source: {_clean(write.source)}, {_clean(write.source_date)}.",
        write.source,
    )


def take_writes(conn: sqlite3.Connection, writes: Iterable[AppWrite], now: datetime) -> int:
    """Part 1: the hub's own changes in the app. Returns how many lines are new.

    A change made in a session is not news. An ``unknown`` write says so, and that line is dropped
    when the write is settled before it went out; settled as applied, the change makes its own
    line. A change undone while its line waits drops both; undone after it went out, the undo
    makes a line. While a line is ``held`` its email is on its way, so an undo is left for later.
    """
    new = 0
    with _transaction(conn):
        for write in sorted(writes, key=lambda w: w.id):
            line = _write_line(write)
            if write.status in ("applied", "failed"):
                for row in _rows_of(conn, line.topic):
                    if json.loads(row["evidence"])["identity"]["status"] == "unknown":
                        if _waits(row):
                            _drop(conn, row["id"], "settled")
            undone = []
            if write.undoes is not None and write.status == "applied":
                original = _rows_of(conn, f"write:{write.undoes}")
                if any(row["state"] == "held" for row in original):
                    continue
                undone = [row for row in original if _waits(row)]
                for row in undone:
                    _drop(conn, row["id"], "undone")
            if write.attended or write.status not in ("applied", "unknown"):
                continue
            stored = _store_lines(conn, [line], now)
            if undone:
                for row in _rows_of(conn, line.topic):
                    if _waits(row):
                        _drop(conn, row["id"], "undone")
            else:
                new += stored
    return new


def _rows_of(conn: sqlite3.Connection, topic: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM digest_items WHERE topic = ? ORDER BY id", (topic,)
    ).fetchall()


def _waits(row: sqlite3.Row) -> bool:
    return row["state"] == "waiting" and row["shown_in"] is None


@dataclass(frozen=True)
class Suggestion:
    """One outcome of a run that proposes changes; only the outcome ``suggestion`` is a line."""

    object: str
    change: str
    outcome: str
    reason: str
    source: str


def take_suggestions(
    conn: sqlite3.Connection, run_at: datetime, rows: Iterable[Suggestion], now: datetime
) -> int:
    """Part 2: what the newest run suggests. Returns how many lines are new.

    The evidence names the run that first gave the suggestion without a break, so the next run
    that repeats it adds nothing and one that gives it again later does. A waiting line that a
    newer run no longer gives is dropped. A run that is not newer than the last one is ignored.
    """
    run = _stamp(run_at)
    with _transaction(conn):
        base = _baseline(conn, SUGGESTIONS)
        before = base[1] if base is not None else {"run_at": "", "given": {}}
        if run <= before["run_at"]:
            return 0
        given, lines = {}, []
        for row in rows:
            if row.outcome != "suggestion":
                continue
            content = [row.change, row.reason]
            old = before["given"].get(row.object)
            since = old["since"] if old is not None and old["content"] == content else run
            given[row.object] = {"content": content, "since": since}
            lines.append(
                Line(
                    NEEDS_YOU,
                    f"suggestion:{row.object}",
                    {"content": content, "since": since},
                    f"{_clean(row.object)}: {_clean(row.change)}. Why: {_clean(row.reason)}.",
                    row.source,
                )
            )
        current = {(line.topic, line.key) for line in lines}
        for item in waiting(conn):
            if item["topic"].startswith("suggestion:"):
                if (item["topic"], item["evidence_key"]) not in current:
                    _drop(conn, item["id"], "overtaken")
        stored = _store_lines(conn, lines, now)
        _set_baseline(conn, SUGGESTIONS, {"run_at": run, "given": given}, now)
    return stored


# --- the decision -----------------------------------------------------------------------------


def _friday_came(conn: sqlite3.Connection, oldest: str, on: _date, zone: tzinfo | None) -> bool:
    """Whether a Friday has come, by ``on``, since the line taken in at ``oldest``.

    The Friday it was taken in on counts, unless that date's decision was already made then.
    """
    taken = _instant(oldest).astimezone(zone).date()
    friday = taken + timedelta(days=(FRIDAY - taken.weekday()) % 7)
    if friday == taken:
        row = conn.execute(
            "SELECT decided_at FROM digest_decisions WHERE local_date = ?", (friday.isoformat(),)
        ).fetchone()
        if row is not None and row["decided_at"] <= oldest:
            friday += timedelta(days=7)
    return friday <= on


def _next_step(
    conn: sqlite3.Connection,
    lines: list[sqlite3.Row],
    on: _date,
    now: datetime,
    zone: tzinfo | None,
) -> tuple[str, int | None]:
    """The first rule that fits decides: the outcome, and the failed email a retry tries again."""
    emails = conn.execute(
        "SELECT id, email_state, email_at FROM digest_decisions WHERE outcome = 'email'"
        " ORDER BY email_at, id"
    ).fetchall()
    failed = [row["id"] for row in emails if row["email_state"] == "failed"]
    if not lines and not failed:
        return NOTHING, None
    recent = [
        row
        for row in emails
        if row["email_state"] in COUNTED
        and now.astimezone(UTC) - _instant(row["email_at"]) < CAP_WINDOW
    ]
    if len(recent) >= MAX_EMAILS:
        return CAPPED, None
    if failed:
        return RETRY, failed[0]
    if any(line["part"] == CHANGED for line in lines):
        return EMAIL, None
    return (EMAIL if _friday_came(conn, lines[0]["taken_in_at"], on, zone) else NOT_YET), None


def _count(n: int, words: tuple[str, str]) -> str:
    return f"{n} {words[0] if n == 1 else words[1]}"


def _upkeep_text(conn: sqlite3.Connection) -> str | None:
    """The one count line, from the newest pack taken in; None with nothing to count."""
    base = _baseline(conn, PACK)
    counts = base[1]["upkeep"] if base is not None else {}
    parts = []
    if counts.get("often"):
        parts.append(_count(counts["often"], ("alert fires often", "alerts fire often")))
    if counts.get("unwatched"):
        words = ("trigger is unwatched", "triggers are unwatched")
        parts.append(_count(counts["unwatched"], words))
    if not parts:
        return None
    return f"Upkeep: {', '.join(parts)}. See the alerts and the trigger playbook in the app."


def _item_text(conn: sqlite3.Connection, item: sqlite3.Row, now: datetime) -> str:
    if not item["topic"].startswith("suggestion:"):
        return item["text"]
    days = (now.astimezone(UTC) - _instant(_baseline(conn, SUGGESTIONS)[1]["run_at"])).days
    return f"{item['text']} (from a run {_count(days, ('day', 'days'))} old)"


def compose(
    conn: sqlite3.Connection, chosen: Mapping[int, list[sqlite3.Row]], left: int, now: datetime
) -> tuple[str, str]:
    """The subject, which holds counts only, and the plain text. An empty part is left out."""
    counts = [_count(len(items), SUBJECT_WORDS[part]) for part, items in chosen.items() if items]
    blocks = [
        "\n".join([HEADINGS[part], *(f"- {_item_text(conn, item, now)}" for item in items)])
        for part, items in chosen.items()
        if items
    ]
    if left:
        blocks.append(f"{_count(left, ('more line waits', 'more lines wait'))} for the next email.")
    upkeep = _upkeep_text(conn)
    if upkeep is not None:
        blocks.append(upkeep)
    return f"Investing Hub: {', '.join(counts)}", "\n\n".join(blocks) + "\n"


def decide(
    conn: sqlite3.Connection, on: _date, now: datetime, zone: tzinfo | None = None
) -> str | None:
    """Make and store the decision of the local date ``on``; None when it is already made.

    One transaction: old lines dropped, the decision with its exact text, and the mark on the
    lines the preview shows.
    """
    with _transaction(conn):
        if _decided(conn, on):
            return None
        for line in waiting(conn):
            age = now.astimezone(UTC) - _instant(line["taken_in_at"])
            if line["part"] == WORTH_KNOWING and age >= STALE_AFTER:
                _drop(conn, line["id"], "no longer news")
        lines = waiting(conn)
        outcome, retries = _next_step(conn, lines, on, now, zone)
        chosen = {
            part: [line for line in lines if line["part"] == part][:limit]
            for part, limit in LIMITS.items()
        }
        shown = [line["id"] for items in chosen.values() for line in items]
        text = None
        if outcome == EMAIL:
            subject, body = compose(conn, chosen, len(lines) - len(shown), now)
            note = PREVIEW_NOTE.format(on=on.isoformat())
            text = f"{note}\n\nSubject: {subject}\n\n{body}"
        decision = conn.execute(
            "INSERT INTO digest_decisions (local_date, decided_at, mode, outcome, retries,"
            " email_state, email_at, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                on.isoformat(),
                _stamp(now),
                PREVIEW,
                outcome,
                retries,
                "preview" if outcome == EMAIL else None,
                _stamp(now) if outcome == EMAIL else None,
                text,
            ),
        ).lastrowid
        if outcome == EMAIL:
            conn.executemany(
                "UPDATE digest_items SET shown_in = ? WHERE id = ?",
                [(decision, item_id) for item_id in shown],
            )
    return _SAYS.get(outcome, f"a preview with {_count(len(shown), ('line', 'lines'))}")


def _decided(conn: sqlite3.Connection, on: _date) -> bool:
    row = conn.execute("SELECT 1 FROM digest_decisions WHERE local_date = ?", (on.isoformat(),))
    return row.fetchone() is not None


# --- what the wake calls ----------------------------------------------------------------------


@dataclass
class Said:
    """What the wake prints for the digest; ``alert`` asks for exit code 1."""

    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    alert: bool = False


@dataclass(frozen=True)
class Digest:
    """The digest of one wake with the mode ``preview``. With the mode off there is none."""

    # The cached pack and its meta, or None (``hub.ic.read_cached_pack``).
    read_pack: Callable[[], tuple[dict, dict] | None]
    out_dir: Path = DEFAULT_OUT_DIR
    # From how many firings listed in the pack an alert "fires often".
    noise_count: int = read.DEFAULT_ALERT_NOISE_COUNT

    def require_schema(self, conn: sqlite3.Connection) -> None:
        store.require_schema(conn, DIGEST_SCHEMA_VERSION, "digest")

    def take_in(
        self,
        conn: sqlite3.Connection,
        result: sweep.Sweep,
        *,
        whole: Iterable[str],
        landed: Mapping[str, str],
        now: datetime,
        zone: tzinfo | None,
    ) -> Said:
        """Compare what this wake's sweep read with the baseline; store lines and baseline.

        ``whole`` names the sources this wake read whole, by its own check of their files, and
        ``landed`` gives the word of each source's landing when it is known. An error leaves
        everything as it was; the comparison is made again after the next sweep. So does a thesis
        document that cannot be read, because a change could belong to the view that is missing.
        """
        try:
            if not result.read_inputs.get("views_complete"):
                return Said(problems=[f"digest: nothing was compared, {_unread_text(result)}"])
            stored = self._take_in(conn, result, set(whole), landed, now, zone)
        except Exception as exc:
            # The type only: a message can carry source text.
            why = f"digest: nothing was taken in ({type(exc).__name__})"
            return Said(problems=[why], alert=True)
        return Said([f"digest: {_count(stored, ('line', 'lines'))} taken in"] if stored else [])

    def _take_in(self, conn, result, whole, landed, now, zone) -> int:
        views, stored = result.read_inputs["views"], 0
        with _transaction(conn):
            if MV_ANALYST in whole and result.theme_axes is not None:
                base = _baseline(conn, MV_ANALYST)
                now_state = theme_state(result.theme_axes)
                if base is not None:
                    word = landed.get(MV_ANALYST)
                    lines = _theme_lines(base[1], now_state, base[0], views, word)
                    stored += _store_lines(conn, lines, now)
                earlier = base[1] if base is not None else {}
                _set_baseline(conn, MV_ANALYST, {**earlier, **now_state}, now)
            pack = self._fresh_pack(result)
            base = _baseline(conn, PACK)
            if pack is not None and (base is None or base[1]["generated_at"] < _generated(pack)):
                alerts = _alerts(pack, observations.pack_generation(pack))
                earlier = base[1] if base is not None else {}
                state, fired, moves = _compare_pack(pack, alerts, earlier, self.noise_count)
                if base is not None:
                    lines = _pack_lines(earlier, state, fired, moves, alerts, base[0], views, zone)
                    stored += _store_lines(conn, lines, now)
                _set_baseline(conn, PACK, state, now)
        return stored

    def _fresh_pack(self, result: sweep.Sweep) -> dict | None:
        """The cached pack when the sweep found it fresh and it is still the one the sweep read."""
        check, digest = result.check("pack"), result.observations.get("pack_sha256")
        if check is None or check.status != sweep.OK or digest is None:
            return None
        cached = self.read_pack()
        if cached is None or observations.pack_digest(cached[0]) != digest:
            return None
        return cached[0]

    def finish(
        self,
        conn: sqlite3.Connection,
        *,
        on: _date,
        daily_done: bool,
        now: datetime,
        zone: tzinfo | None,
    ) -> Said:
        """The decision of ``on`` when its daily run is done, then every missing preview file."""
        said = Said()
        if daily_done:
            try:
                outcome = decide(conn, on, now, zone)
            except Exception as exc:
                said.problems.append(f"digest {on}: no decision was made ({type(exc).__name__})")
                said.alert = True
            else:
                if outcome is not None:
                    said.lines.append(f"digest {on}: {outcome}")
        for row in self._without_file(conn):
            path = self._path(row["local_date"])
            try:
                letter.write_text_atomic(path, row["text"])
            except OSError as exc:
                said.problems.append(f"digest: {path} was not written ({type(exc).__name__})")
                today = now.astimezone(zone).date().isoformat()
                said.alert |= row["file_alerted_on"] != today
                conn.execute(
                    "UPDATE digest_decisions SET file_alerted_on = ? WHERE id = ?",
                    (today, row["id"]),
                )
            else:
                said.lines.append(f"digest: wrote {path}")
        return said

    def owed(self, conn: sqlite3.Connection, on: _date, daily_done: bool) -> list[str]:
        """What :meth:`finish` would do now, for a dry run. Reads only."""
        lines = []
        if daily_done and not _decided(conn, on):
            lines.append(f"would make the digest's decision for {on}")
        paths = [self._path(row["local_date"]) for row in self._without_file(conn)]
        return lines + [f"would write {path}" for path in paths]

    def _path(self, local_date: str) -> Path:
        return self.out_dir / f"{local_date}.md"

    def _without_file(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        rows = conn.execute(
            "SELECT id, local_date, text, file_alerted_on FROM digest_decisions"
            " WHERE email_state = 'preview' ORDER BY local_date"
        ).fetchall()
        return [row for row in rows if not self._path(row["local_date"]).is_file()]


def _unread_text(result: sweep.Sweep) -> str:
    """How many thesis documents could not be read, where the sweep counted them. No names."""
    check = result.check("thesis")
    data = check.data if check is not None else {}
    if not data.get("documents_unavailable"):
        return "the thesis documents cannot be read"
    total = _count(data["documents"], ("thesis document", "thesis documents"))
    return f"{data['documents_unavailable']} of {total} cannot be read"


def _generated(pack: dict) -> str:
    return _stamp(observations.pack_generation(pack))
