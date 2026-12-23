"""Per-item observation history from the IC context pack, and the rules that read it.

Each successful scheduled pull records one *generation*: the pack's own ``generated_at`` plus one
observation row per alert, playbook trigger and watchlist item. The reader compares the newest
generation with the one before it and reports a change only when both observations of the same
key are known and differ. Everything else is a baseline, never a change:

- a first observation of a key (nothing to compare with);
- an item missing from a pack (that is not a removal; its next sighting is a new baseline);
- a key that occurs more than once in one pack (names are not unique in IC): counted as
  ambiguous, never compared;
- a changed definition (an alert's symbol, condition, threshold or comparison period; a trigger's
  rule, action, tier or lifecycle status; a watchlist item's target or entry zones);
- a value that is unknown on either side: an alert whose ``last_checked_at`` is missing, old or
  ahead of the pack, an ``armed`` alert with no distance (IC reports ``armed`` when it cannot
  measure one), a trigger signal of ``armed`` or none, a zone with no ``latest_close``.

Keys are the pack's ``id`` when a row carries one, else the name (alerts, triggers) or the
watchlist and symbol (watchlist items). The two schemes never match each other, so the first
pack that carries ids is a baseline for every item and no change is reported across the switch.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from hub import config_file

ALERT, TRIGGER, WATCHLIST_ITEM = "alert", "trigger", "watchlist_item"
KINDS = (ALERT, TRIGGER, WATCHLIST_ITEM)
# pack section -> kind
SECTIONS = {"active_alerts": ALERT, "triggers": TRIGGER, "watchlist_targets": WATCHLIST_ITEM}

DEFAULT_HISTORY_DAYS = 60
MAX_HISTORY_DAYS = 999999
CONFIG_SECTION = "pack_pull"
CONFIG_HISTORY_KEY = "history_days"

# IC withholds an alert's distance once its last check is older than this (its STALE_AFTER).
ALERT_STALE_AFTER = timedelta(hours=24)
# A last check stamped later than the pack itself by more than this is not trusted.
CLOCK_SKEW = timedelta(minutes=5)

# Values that are evidence on their own. ``armed`` is evidence only for an alert with a distance.
ALERT_STATUSES = frozenset({"armed", "approaching", "triggered_recently"})
TRIGGER_SIGNALS_KNOWN = frozenset({"approaching", "hit", "unwatched", "disarmed"})
ZONE_STATUSES_KNOWN = frozenset({"in_zone", "approaching", "above", "below"})


class ObservationError(Exception):
    """The pack cannot be recorded; the message is one line."""


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def parse_time(value: object) -> datetime | None:
    """An ISO-8601 timestamp as an aware UTC datetime; None when missing or unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def generation_key(when: datetime) -> str:
    """The stored, sortable form of a generation time: UTC, microseconds, fixed width."""
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def _num(value: Any) -> str | None:
    """A number as a canonical decimal string so ``100``, ``100.0`` and ``"100.00"`` agree."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    if not number.is_finite():
        return str(value)
    return format(number.normalize(), "f")


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _row_id(row: dict) -> str | None:
    value = row.get("id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


@dataclass(frozen=True)
class Observation:
    kind: str
    key_scheme: str  # "id" or "name"
    item_key: str  # canonical JSON of the key parts
    ambiguous: bool
    definition: str | None  # canonical JSON; None for an ambiguous key
    state: str | None  # canonical JSON of the known value; None = unknown
    fields: str  # canonical JSON of the observed fields (or, when ambiguous, the count)


def _name_key(kind: str, row: dict) -> dict | None:
    if kind == WATCHLIST_ITEM:
        watchlist, symbol = _text(row.get("watchlist")), _text(row.get("symbol"))
        if not watchlist or not symbol:
            return None
        return {"watchlist": watchlist, "symbol": symbol}
    name = _text(row.get("name"))
    return {"name": name} if name else None


def _alert_state(row: dict, generated: datetime) -> str | None:
    checked = parse_time(row.get("last_checked_at"))
    if checked is None:
        return None
    if generated - checked > ALERT_STALE_AFTER or checked - generated > CLOCK_SKEW:
        return None
    status = row.get("status")
    if status not in ALERT_STATUSES:
        return None
    if status == "armed" and _num(row.get("distance_percent")) is None:
        return None  # IC says armed when it cannot measure a distance: unknown, not armed
    return status


def _alert_definition(row: dict) -> dict:
    return {
        "symbol": row.get("symbol"),
        "condition_type": row.get("condition_type"),
        "threshold_value": _num(row.get("threshold_value")),
        "comparison_period": row.get("comparison_period"),
    }


def _alert(row: dict, generated: datetime) -> tuple[str | None, dict]:
    fields = {
        "status": row.get("status"),
        "distance_percent": _num(row.get("distance_percent")),
        "last_checked_at": row.get("last_checked_at"),
        "last_triggered_at": row.get("last_triggered_at"),
    }
    state = _alert_state(row, generated)
    return None if state is None else _canon(state), fields


def _trigger_definition(row: dict) -> dict:
    return {
        "rule": row.get("rule"),
        "action": row.get("action"),
        "tier": row.get("tier"),
        "status": row.get("status"),
    }


def _trigger(row: dict, generated: datetime) -> tuple[str | None, dict]:
    signal = row.get("signal")
    fields = {"signal": signal, "status": row.get("status"), "executed_at": row.get("executed_at")}
    state = _canon(signal) if signal in TRIGGER_SIGNALS_KNOWN else None
    return state, fields


def _zones(row: dict) -> list[dict] | None:
    zones = row.get("entry_zones")
    if zones is None:
        return []
    if not isinstance(zones, list) or not all(isinstance(z, dict) for z in zones):
        return None
    return zones


def _watchlist_item_definition(row: dict) -> dict:
    zones = _zones(row)
    zone_defs = None
    if zones is not None:
        zone_defs = sorted(
            ([_text(z.get("tier")), _num(z.get("low")), _num(z.get("high"))] for z in zones),
            key=_canon,
        )
    return {"target_price": _num(row.get("target_price")), "zones": zone_defs}


def _watchlist_item(row: dict, generated: datetime) -> tuple[str | None, dict]:
    zones = _zones(row)
    fields = {
        "latest_close": _num(row.get("latest_close")),
        "percent_to_target": _num(row.get("percent_to_target")),
        "zone_statuses": None
        if zones is None
        else {str(z.get("tier")): z.get("status") for z in zones},
    }
    tiers = [z.get("tier") for z in zones or []]
    unusable = (
        zones is None
        or _num(row.get("latest_close")) is None
        or not all(isinstance(t, str) and t for t in tiers)
        or len(set(tiers)) != len(tiers)
    )
    if unusable:
        return None, fields
    statuses = {
        z["tier"]: z.get("status") if z.get("status") in ZONE_STATUSES_KNOWN else None
        for z in zones
    }
    return _canon(statuses), fields


_DEFINE: dict[str, Callable[[dict], dict]] = {
    ALERT: _alert_definition,
    TRIGGER: _trigger_definition,
    WATCHLIST_ITEM: _watchlist_item_definition,
}
_EXTRACT: dict[str, Callable[[dict, datetime], tuple[str | None, dict]]] = {
    ALERT: _alert,
    TRIGGER: _trigger,
    WATCHLIST_ITEM: _watchlist_item,
}


@dataclass(frozen=True)
class Identity:
    """What one pack row is recorded under. Whether its key is unique is not known here."""

    kind: str
    key_scheme: str  # "id" or "name"
    item_key: str  # canonical JSON of the key parts
    row: dict = field(repr=False)

    @property
    def definition(self) -> str:
        """Canonical JSON of the definition, in the form in which it is stored."""
        return _canon(_DEFINE[self.kind](self.row))


def identify(section: str, row: object) -> Identity | None:
    """Kind, key scheme, key and definition of one row of ``section``; None without a usable key.

    This is the one rule for keys and definitions: ``extract`` records by it.
    """
    if not isinstance(row, dict):
        return None
    kind = SECTIONS[section]
    row_id = _row_id(row)
    if row_id is not None:
        return Identity(kind, "id", _canon(row_id), row)
    name_key = _name_key(kind, row)
    return None if name_key is None else Identity(kind, "name", _canon(name_key), row)


def extract(pack: dict, generated: datetime) -> tuple[list[Observation], int]:
    """The pack's observations and the number of rows that carry no usable key."""
    observations: list[Observation] = []
    unkeyed = 0
    for section, kind in SECTIONS.items():
        rows = pack.get(section)
        if not isinstance(rows, list):
            continue
        keyed: list[Identity] = []
        for row in rows:
            identity = identify(section, row)
            if identity is None:
                unkeyed += 1
                continue
            keyed.append(identity)
        counts = Counter((item.key_scheme, item.item_key) for item in keyed)
        seen: set[tuple[str, str]] = set()
        for item in keyed:
            scheme, key = item.key_scheme, item.item_key
            if counts[(scheme, key)] > 1:
                if (scheme, key) not in seen:
                    seen.add((scheme, key))
                    fields = _canon({"count": counts[(scheme, key)]})
                    observations.append(Observation(kind, scheme, key, True, None, None, fields))
                continue
            state, fields = _EXTRACT[kind](item.row, generated)
            observations.append(
                Observation(kind, scheme, key, False, item.definition, state, _canon(fields))
            )
    return observations, unkeyed


# --- the reader ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    kind: str
    key_scheme: str
    item_key: str
    part: str | None  # the zone tier for a watchlist item, else None
    before: str
    after: str
    before_generated: str
    after_generated: str


@dataclass
class Comparison:
    """What one generation says against the one before it."""

    before_generated: str | None
    after_generated: str
    items: int = 0
    changes: list[Change] = field(default_factory=list)
    unchanged: int = 0
    baselines: int = 0  # first sighting of the key (or first after a gap)
    rebaselined: int = 0  # the definition changed
    unknown: int = 0  # a value on either side is unknown
    ambiguous: int = 0  # the key occurs more than once in this pack, or did in the previous one


def compare(before: Observation | None, after: Observation, comparison: Comparison) -> None:
    """Apply the rules to one key and tally the outcome into ``comparison``."""
    comparison.items += 1
    if after.ambiguous or (before is not None and before.ambiguous):
        comparison.ambiguous += 1
        return
    if before is None:
        comparison.baselines += 1
        return
    if before.definition != after.definition:
        comparison.rebaselined += 1
        return
    if before.state is None or after.state is None:
        comparison.unknown += 1
        return
    found = _differences(before, after, comparison)
    if found:
        comparison.changes.extend(found)
    else:
        comparison.unchanged += 1


def _differences(before: Observation, after: Observation, comparison: Comparison) -> list[Change]:
    def change(part: str | None, old: Any, new: Any) -> Change:
        return Change(
            after.kind,
            after.key_scheme,
            after.item_key,
            part,
            old,
            new,
            comparison.before_generated or "",
            comparison.after_generated,
        )

    old, new = json.loads(before.state), json.loads(after.state)
    if after.kind != WATCHLIST_ITEM:
        return [] if old == new else [change(None, old, new)]
    return [
        change(tier, old[tier], new[tier])
        for tier in sorted(new)
        if tier in old
        and old[tier] is not None
        and new[tier] is not None
        and old[tier] != new[tier]
    ]


def _load(conn: sqlite3.Connection, generated: str) -> dict[tuple[str, str, str], Observation]:
    rows = conn.execute(
        "SELECT kind, key_scheme, item_key, ambiguous, definition, state, fields"
        " FROM pack_observations WHERE generated_ts = ?",
        (generated,),
    )
    return {
        (r["kind"], r["key_scheme"], r["item_key"]): Observation(
            r["kind"],
            r["key_scheme"],
            r["item_key"],
            bool(r["ambiguous"]),
            r["definition"],
            r["state"],
            r["fields"],
        )
        for r in rows
    }


def read_changes(conn: sqlite3.Connection, after: str, before: str | None = None) -> Comparison:
    """Compare the stored generation ``after`` with ``before`` (default: the one just older).

    Every key in ``after`` is tallied once; keys only in ``before`` are ignored (not removals).
    """
    if before is None:
        row = conn.execute(
            "SELECT MAX(generated_ts) FROM pack_generations WHERE generated_ts < ?", (after,)
        ).fetchone()
        before = row[0] if row else None
    comparison = Comparison(before_generated=before, after_generated=after)
    old = _load(conn, before) if before is not None else {}
    for key, observation in sorted(_load(conn, after).items()):
        compare(old.get(key), observation, comparison)
    return comparison


# --- recording -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Recorded:
    generated: str  # the generation key
    created: bool  # False when this generation was already recorded (a no-op)
    comparison: Comparison | None  # None when nothing new was recorded
    unkeyed: int
    pruned: int


def pack_generation(pack: dict) -> datetime:
    generated = parse_time(pack.get("generated_at"))
    if generated is None:
        raise ObservationError("pack has no usable generated_at; nothing recorded")
    return generated


def pack_digest(pack: dict) -> str:
    normalized = {**pack, "generated_at": generation_key(pack_generation(pack))}
    return hashlib.sha256(_canon(normalized).encode("utf-8")).hexdigest()


def _insert(
    conn: sqlite3.Connection, pack: dict, key: str, observations: Iterable[Observation]
) -> None:
    conn.execute(
        "INSERT INTO pack_generations (generated_ts, generated_at, schema_version, pack_sha256)"
        " VALUES (?, ?, ?, ?)",
        (key, pack.get("generated_at"), str(pack.get("schema_version")), pack_digest(pack)),
    )
    conn.executemany(
        "INSERT INTO pack_observations"
        " (generated_ts, kind, key_scheme, item_key, ambiguous, definition, state, fields)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                key,
                o.kind,
                o.key_scheme,
                o.item_key,
                int(o.ambiguous),
                o.definition,
                o.state,
                o.fields,
            )
            for o in observations
        ],
    )


def _prune(conn: sqlite3.Connection, newest: datetime, history_days: int) -> int:
    oldest = datetime.min.replace(tzinfo=UTC)
    age = min(timedelta(days=history_days), newest - oldest)
    cutoff = generation_key(newest - age)
    return conn.execute("DELETE FROM pack_generations WHERE generated_ts < ?", (cutoff,)).rowcount


def record_generation(
    conn: sqlite3.Connection,
    pack: dict,
    *,
    history_days: int = DEFAULT_HISTORY_DAYS,
    write_cache: Callable[[], None] = lambda: None,
) -> Recorded:
    """Commit observations before publishing their cache; a retry never repeats a change.

    Both phases take the store's writer lock. Publication rechecks the newest generation after
    reacquiring it, so a newer concurrent pull cannot be overwritten by an older publisher.
    A crash before the first commit leaves no cache changes. A crash after it leaves committed
    observations; the same pack repairs publication without recording or reporting changes.
    Conflicting content at the same generation is refused before either phase writes anything.
    """
    _validate_history_days(history_days)
    generated = pack_generation(pack)
    key = generation_key(generated)
    observations, unkeyed = extract(pack, generated)
    conn.execute("BEGIN IMMEDIATE")
    try:
        newest = conn.execute("SELECT MAX(generated_ts) FROM pack_generations").fetchone()[0]
        if newest is not None and key < newest:
            raise ObservationError(
                f"pack generated {pack.get('generated_at')} is older than the newest recorded"
                f" generation {newest}; nothing written"
            )
        if newest == key:
            digest = conn.execute(
                "SELECT pack_sha256 FROM pack_generations WHERE generated_ts = ?", (key,)
            ).fetchone()[0]
            if digest != pack_digest(pack):
                raise ObservationError(
                    "pack has the same generated_at but different content; nothing written"
                )
            recorded = Recorded(key, False, None, unkeyed, 0)
        else:
            _insert(conn, pack, key, observations)
            comparison = read_changes(conn, key, newest)
            pruned = _prune(conn, generated, history_days)
            recorded = Recorded(key, True, comparison, unkeyed, pruned)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    conn.execute("BEGIN IMMEDIATE")
    try:
        newest = conn.execute("SELECT MAX(generated_ts) FROM pack_generations").fetchone()[0]
        if newest != key:
            raise ObservationError("a newer generation was recorded; cache not published")
        write_cache()
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return recorded


def has_generation(conn: sqlite3.Connection, pack: dict) -> bool:
    """Whether the cache matches the newest committed generation, including its content."""
    generated = parse_time(pack.get("generated_at"))
    if generated is None:
        return False
    row = conn.execute(
        "SELECT generated_ts, pack_sha256 FROM pack_generations ORDER BY generated_ts DESC LIMIT 1"
    ).fetchone()
    return row is not None and row[0] == generation_key(generated) and row[1] == pack_digest(pack)


def _validate_history_days(value: int) -> None:
    if not 1 <= value <= MAX_HISTORY_DAYS:
        raise ObservationError(f"history_days must be between 1 and {MAX_HISTORY_DAYS}")


def resolve_history_days(config_path: Path) -> tuple[int, str]:
    """``pack_pull.history_days`` from config.yaml, else the default; plus a warning text."""
    config = config_file.load(config_path)
    if config.undecodable:
        return DEFAULT_HISTORY_DAYS, (
            f"{config_path} cannot be decoded{config.reason};"
            f" using {CONFIG_SECTION}.{CONFIG_HISTORY_KEY} {DEFAULT_HISTORY_DAYS}"
        )
    data = config.data
    section = data.get(CONFIG_SECTION) if isinstance(data, dict) else None
    if not isinstance(section, dict) or CONFIG_HISTORY_KEY not in section:
        return DEFAULT_HISTORY_DAYS, ""
    value = section[CONFIG_HISTORY_KEY]
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        _validate_history_days(value)
        return value, ""
    return DEFAULT_HISTORY_DAYS, (
        f"{CONFIG_SECTION}.{CONFIG_HISTORY_KEY} in {config_path} must be a positive integer;"
        f" using {DEFAULT_HISTORY_DAYS}"
    )


def summary(recorded: Recorded) -> str:
    """One line of counts for the pull's output: no names, no values."""
    if recorded.comparison is None:
        return f"observations: generation {recorded.generated} already recorded; nothing new"
    c = recorded.comparison
    parts = [
        f"{c.items} items",
        f"{len(c.changes)} changes",
        f"{c.unchanged} unchanged",
        f"{c.baselines} baselines",
        f"{c.rebaselined} rebaselined",
        f"{c.unknown} unknown",
        f"{c.ambiguous} ambiguous",
    ]
    if recorded.unkeyed:
        parts.append(f"{recorded.unkeyed} unkeyed")
    if recorded.pruned:
        parts.append(f"{recorded.pruned} old generations pruned")
    return "observations: " + ", ".join(parts)
