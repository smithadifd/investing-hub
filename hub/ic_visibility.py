"""Whether Investing Companion (IC) still shows what the hub wrote, read from a later pack.

A write's own ``ic_writes`` row records IC's reply and a fresh read made straight after it. This
module is the later, independent check: after a pull, each recent applied write to something the
context pack shows (an alert, a playbook trigger, a watchlist item's thesis, target or zones) is
compared with the pack and given one state:

- ``visible``: a pack generated after the write shows, for every field the write set that the
  pack carries, the value the write set. Nothing else produces ``visible``.
- ``not-visible-yet``: the pack was generated before the write, or a later pack still shows the
  value the field had before the write.
- ``mismatch``: a pack generated after the write shows a value that is neither the written one
  nor the one recorded before the write.
- ``not-checkable``: the thing or its fields are outside what the pack shows: inactive alerts,
  retired triggers, events, trades, lessons, ratios, watchlists, deletes, a write that set no
  field the pack carries, a thing missing from the pack (an absence proves nothing, least of all
  a removal), a key two pack rows share, an IC id that does not parse.

Only the latest write to a thing is compared, and only while it is applied and not reverted: a
later write of any status but ``failed`` supersedes it, because IC may hold either value. A write
that is not compared keeps the state it had. Pending and unknown writes are never compared, and
nothing here sends anything to IC; it reads the pack and the log and writes only the
``visibility*`` columns.

Things are matched by id when the pack's rows carry ids (pack 1.8), else by the keys
:mod:`hub.observations` uses (pack 1.7): alerts and triggers by name, watchlist items by
watchlist and symbol.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import ic_writes, observations, store

VISIBLE = "visible"
NOT_YET = "not-visible-yet"
MISMATCH = "mismatch"
NOT_CHECKABLE = "not-checkable"
STATES = (VISIBLE, NOT_YET, MISMATCH, NOT_CHECKABLE)

SCHEMA = 11  # migration 0011 adds the visibility and settle columns to ic_writes
WINDOW = timedelta(days=7)  # applied writes younger than this are checked after each pull

API = ic_writes.API
# write resource -> (pack section, the observations kind whose keys match it)
SECTIONS = {
    "alert": ("active_alerts", observations.ALERT),
    "trigger": ("triggers", observations.TRIGGER),
    "item": ("watchlist_targets", observations.WATCHLIST_ITEM),
}
# request field -> pack field. A request field not named here is not carried by the pack.
CARRIED = {
    "alert": {
        "name": "name",
        "equity_symbol": "symbol",
        "condition_type": "condition_type",
        "threshold_value": "threshold_value",
        "comparison_period": "comparison_period",
        "notes": "notes",
    },
    "trigger": {"name": "name", "rule": "rule", "action": "action", "tier": "tier"},
    "item": {"thesis": "thesis", "target_price": "target_price", "entry_zones": "entry_zones"},
}
_SEGMENT = re.compile(r"[0-9A-Za-z-]+")
# A watchlist item write's target is ``SYMBOL (Watchlist name)``; a revert's is
# ``write #N: SYMBOL (Watchlist name)``. Anything else does not parse.
_ITEM_TARGET = re.compile(r"(?:write #[0-9]+: )?(?P<symbol>[^\s()]+) \((?P<watchlist>[^\n]+)\)")
_MISSING = object()


class VisibilityError(Exception):
    """The check cannot run; the message is one line."""


@dataclass(frozen=True)
class Verdict:
    state: str
    detail: str


@dataclass
class Summary:
    generated: str
    counts: Counter = field(default_factory=Counter)
    kept: int = 0  # writes already checked against a newer pack, left as they were

    def line(self) -> str:
        """One line of counts for the pull's output: no names, no values."""
        if not sum(self.counts.values()) and not self.kept:
            return "IC writes: no recent applied write to check against this pack"
        parts = ", ".join(f"{self.counts[state]} {state}" for state in STATES)
        if self.kept:
            parts += f", {self.kept} kept from a newer pack"
        return f"IC writes checked against the pack: {parts}"


# --- one write against one pack -------------------------------------------------------------


def _resource(method: str, path: str) -> str | None:
    """The resource a create or modify writes when the pack shows that resource, else None.

    Deletes, retires and every other route (events, trades, lessons, ratios, watchlists) are
    outside what the pack can confirm.
    """
    if not path.startswith(API + "/"):
        return None
    parts = path[len(API) + 1 :].split("/")
    if not all(_SEGMENT.fullmatch(p) for p in parts):
        return None
    match parts, method:
        case ["alerts"], "POST":
            return "alert"
        case ["alerts", _], "PUT":
            return "alert"
        case ["triggers"], "POST":
            return "trigger"
        case ["triggers", _], "PUT":
            return "trigger"
        case ["watchlists", _, "items"], "POST":
            return "item"
        case ["watchlists", _, "items", _], "PUT":
            return "item"
    return None


def _pack_id(resource: str, ic_id: str | None) -> tuple[str, str | None] | None:
    """``(pack row id, watchlist id)`` for the id scheme, or None when the id does not parse."""
    if ic_id is None:
        return None
    if resource == "item":
        watchlist_id, item_id = ic_writes.split_item_id(ic_id)
        if not _SEGMENT.fullmatch(watchlist_id) or not _SEGMENT.fullmatch(item_id):
            return None
        return item_id, watchlist_id
    return (ic_id, None) if _SEGMENT.fullmatch(ic_id) else None


def _name_key(resource: str, row: sqlite3.Row, request: dict, before: Any, after: Any) -> Any:
    """The write's pack key on the name scheme, shaped like :func:`observations._name_key`."""
    if resource == "item":
        match = _ITEM_TARGET.fullmatch(row["target"])
        if match is None:
            return None
        return {"watchlist": match["watchlist"], "symbol": match["symbol"]}
    for source in (request, after, before):
        name = source.get("name") if isinstance(source, dict) else None
        if isinstance(name, str) and name:
            return {"name": name}
    return None


def _matches(
    resource: str, rows: list, row: sqlite3.Row, request: dict, before: Any, after: Any
) -> tuple[list[dict] | None, str]:
    """The pack rows that are this write's thing, or None and why no key could be formed."""
    kind = SECTIONS[resource][1]
    dict_rows = [r for r in rows if isinstance(r, dict)]
    if any(observations._row_id(r) is not None for r in dict_rows):  # the pack carries ids
        wanted = _pack_id(resource, row["ic_id"])
        if wanted is None:
            return None, "the write's IC id does not parse"
        row_id, watchlist_id = wanted
        found = [
            r
            for r in dict_rows
            if observations._row_id(r) == row_id
            and (
                watchlist_id is None
                or r.get("watchlist_id") is None
                or str(r.get("watchlist_id")) == watchlist_id
            )
        ]
        return found, "by id"
    key = _name_key(resource, row, request, before, after)
    if key is None:
        return None, "the write names no pack key"
    found = [r for r in dict_rows if observations._name_key(kind, r) == key]
    return found, "by name"


def _zones(value: Any) -> list | None:
    """Entry zones as sorted ``[tier, low, high]`` triples; None when the shape is not zones."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(z, dict) for z in value):
        return None
    triples = [
        [
            z.get("tier"),
            ic_writes._norm(z.get("low"), "low"),
            ic_writes._norm(z.get("high"), "high"),
        ]
        for z in value
    ]
    return sorted(triples, key=lambda t: json.dumps(t, default=str))


def _same(name: str, written: Any, shown: Any) -> bool:
    if name == "entry_zones":
        zones = _zones(written)
        return zones is not None and zones == _zones(shown)
    return ic_writes._norm(written, name) == ic_writes._norm(shown, name)


def _load(text: str | None) -> Any:
    try:
        return ic_writes._load(text)
    except ValueError:
        return _MISSING


def assess(row: sqlite3.Row, pack: dict, generated: datetime) -> Verdict:
    """The state of one applied write against one pack generated at ``generated``."""
    resource = _resource(row["method"], row["path"])
    if resource is None:
        return Verdict(NOT_CHECKABLE, f"the pack does not show {row['action']}")
    request, before, after = _load(row["request"]), _load(row["before"]), _load(row["after"])
    if not isinstance(request, dict):
        return Verdict(NOT_CHECKABLE, "no readable request was logged")
    if resource == "alert" and request.get("is_active") is False:
        return Verdict(NOT_CHECKABLE, "the pack leaves out inactive alerts")
    written = [f for f in request if f in CARRIED[resource]]
    if not written:
        return Verdict(NOT_CHECKABLE, "the write set no field the pack carries")
    written_at = observations.parse_time(row["at"])
    if written_at is None:
        return Verdict(NOT_CHECKABLE, "the write's time does not parse")
    if generated <= written_at:
        return Verdict(NOT_YET, "the pack was generated before the write")
    section = SECTIONS[resource][0]
    rows = pack.get(section)
    if not isinstance(rows, list):
        return Verdict(NOT_CHECKABLE, f"the pack has no {section} list")
    found, why = _matches(resource, rows, row, request, before, after)
    if found is None:
        return Verdict(NOT_CHECKABLE, why)
    if not found:
        return Verdict(NOT_CHECKABLE, "not in the pack (an absence proves nothing)")
    if len(found) > 1:
        return Verdict(NOT_CHECKABLE, f"{len(found)} pack rows share its key")
    shown = found[0]
    carried: list[str] = []
    stale: list[str] = []
    differs: list[str] = []
    for name in written:
        pack_field = CARRIED[resource][name]
        if pack_field not in shown:
            continue
        if name == "entry_zones" and _zones(shown[pack_field]) is None:
            continue
        carried.append(name)
        if _same(name, request[name], shown[pack_field]):
            continue
        old = before.get(name, _MISSING) if isinstance(before, dict) else _MISSING
        if old is not _MISSING and _same(name, old, shown[pack_field]):
            stale.append(name)
        else:
            differs.append(name)
    if not carried:
        return Verdict(NOT_CHECKABLE, "the pack row carries none of the written fields")
    if differs:
        return Verdict(MISMATCH, f"differs on: {', '.join(differs)}")
    if stale:
        return Verdict(NOT_YET, f"still shows the earlier value of: {', '.join(stale)}")
    return Verdict(VISIBLE, f"shows {', '.join(carried)}")


# --- every recent write against the pack ----------------------------------------------------


def _thing(row: sqlite3.Row) -> tuple[str, str] | None:
    """What a write changed in IC, for finding the latest write to it; None without an id."""
    if not row["ic_id"]:
        return None
    return ic_writes.resource_of(row["path"]), str(row["ic_id"])


def candidates(rows: list[sqlite3.Row], cutoff: str) -> Iterator[sqlite3.Row]:
    """Applied, unreverted writes at or after ``cutoff`` that no later write supersedes.

    A later write to the same thing supersedes an earlier one unless it failed: an unknown or
    pending later write may have changed IC too, so neither is compared.
    """
    latest: dict[tuple[str, str], int] = {}
    for row in rows:
        thing = _thing(row)
        if thing is not None and row["status"] != "failed":
            latest[thing] = row["id"]
    for row in rows:
        if row["status"] != "applied" or row["reverted_by"] is not None or row["at"] < cutoff:
            continue
        thing = _thing(row)
        if thing is not None and latest[thing] != row["id"]:
            continue
        yield row


def check_pack(conn: sqlite3.Connection, pack: Any, *, now: datetime | None = None) -> Summary:
    """Compare recent applied writes with ``pack`` and record each one's state.

    Runs under the store's writer lock. A pack older than the one a write was last checked
    against never replaces that state. Raises :class:`VisibilityError` (nothing written) when
    the pack has no usable ``generated_at`` or the store is below migration 0011.
    """
    generated = (
        observations.parse_time(pack.get("generated_at")) if isinstance(pack, dict) else None
    )
    if generated is None:
        raise VisibilityError("the pack has no usable generated_at; no write was checked")
    if store.schema_version(conn) < SCHEMA:
        raise VisibilityError(
            f"the store is below migration {SCHEMA:04d}; no write was checked"
            " (run `hub db migrate`)"
        )
    now = now or datetime.now(UTC)
    key = observations.generation_key(generated)
    checked_at = ic_writes.iso_ms(now)
    cutoff = ic_writes.iso_ms(now - WINDOW)
    summary = Summary(key)
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute("SELECT * FROM ic_writes ORDER BY id").fetchall()
        for row in candidates(rows, cutoff):
            verdict = assess(row, pack, generated)
            updated = conn.execute(
                "UPDATE ic_writes SET visibility = ?, visibility_detail = ?,"
                " visibility_generated = ?, visibility_checked_at = ?"
                " WHERE id = ? AND status = 'applied'"
                " AND (visibility_generated IS NULL OR visibility_generated <= ?)",
                (verdict.state, verdict.detail, key, checked_at, row["id"], key),
            ).rowcount
            if updated:
                summary.counts[verdict.state] += 1
            else:
                summary.kept += 1
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return summary
