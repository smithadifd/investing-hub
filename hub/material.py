"""``hub material``: what the hub already knows about one symbol, on one page.

The page has five sections: the owner's thesis, the last changes, the standing levels with their
facts, the recent firings, and the open calls that write the ticker. It proposes nothing: it reads
no level out of a source, compares no quoted number, ranks nothing and starts no model. Text from
the pack, the store and the producers is printed whole, and each of its lines is marked as quoted.

Everything here only reads. A part that was read and holds nothing says "none"; a part that could
not be read says "not read" and why, and the page then exits 1. The two are never mixed up.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub import bars, ic, ic_writes, letter, levels, observations, store, sweep
from hub.levels import printable
from hub.producers import mv_analyst, week_ahead
from hub.producers.common import Call, OpenCalls, as_iso_date

THESES = "watchlist_theses"
FIRINGS = "recent_triggers"
MAX_LISTED = 10  # firings, and open calls
MAX_WRITES = 5
MAX_REVISIONS = 3
SHORT_SYMBOL = 2  # up to this length a symbol is also a word, and counts only with ``$``

NO_PACK = f"no readable pack in {ic.PACK_DIR} (run `hub ic pull`)"
CALLS_LIMIT = (
    "Only calls that write the ticker are found."
    " Company names and the full analyses are not searched."
)
CLOSING = "Nothing here is a suggestion. A level is set only by you, with `hub ic`."

_VIEW_LINE = re.compile(r"(Watching|Confirms when|Contradicts when):", re.IGNORECASE)
_FIELD_NAME = re.compile(r"[a-z0-9_]{1,40}")
_NOTHING_STATED = ("", "-", "\u2013", "\u2014")
# The writes that are about one symbol; triggers, ratios and watchlists are not.
_SYMBOL_RESOURCES = ("alert", "item", "event", "trades", "lessons")
_OPEN = ("pending", "unknown")


@dataclass(frozen=True)
class Page:
    text: str
    exit_code: int


@dataclass
class _Section:
    title: str
    lines: list[str] = field(default_factory=list)
    failed: bool = False
    known: bool = False  # whether it holds anything about the symbol

    def part(self, label: str, lines: list[str], problems: Iterable[str] = ()) -> None:
        """One source: its lines, or "none" when all of it was read, and what was not read."""
        problems = list(problems)
        if lines:
            self.known = True
            self.lines += [f"{label}:", *lines]
        elif not problems:
            self.lines.append(f"{label}: none")
        for reason in problems:
            self.not_read(reason, label)

    def not_read(self, reason: str, label: str = "") -> None:
        self.failed = True
        self.lines.append(f"{label}: not read: {reason}" if label else f"not read: {reason}")


# --- small helpers --------------------------------------------------------------------------


def _quoted(text: str) -> list[str]:
    """Every line of a source's text, marked, so that none can pass for a line of the hub."""
    return [f"  > {printable(line)}".rstrip() for line in re.split(r"\r\n|\r|\n", text)]


def _name(value: Any) -> str:
    """A short text of a source inside a line of the hub."""
    if isinstance(value, str) and value.strip():
        return f'"{printable(value)}"'
    return "(no readable name)"


def _instant(value: Any) -> datetime | None:
    try:
        return observations.parse_time(value)
    except OverflowError:
        return None


def _day(value: Any) -> str:
    when = _instant(value)
    return "date not readable" if when is None else str(when.date())


def _more(count: int) -> list[str]:
    return [f"  and {count} more"] if count > 0 else []


def _canonical(ticker: str) -> str:
    return ticker.strip().removeprefix("$").upper().replace(".", "-")


def named_in(symbol: str) -> Callable[[str], bool]:
    """Whether a text writes ``symbol``: as a whole word in upper case, or with ``$`` before it.

    A symbol of one or two letters counts only with ``$``. A dot and a hyphen inside the symbol
    are the same. A longer ticker (``ABC-B``, ``ABC.TO``, ``ABC=F``) is another symbol.
    """
    word = "[-.]".join(re.escape(part) for part in re.split(r"[-.]", symbol))
    letter_or_digit = r"[^\W_]"
    before = rf"(?<!{letter_or_digit})(?<!{letter_or_digit}\.)"
    if len(symbol) <= SHORT_SYMBOL:
        before += r"\$"
    longer = rf"(?:-[A-Z]{{1,2}}|\.[A-Z]{{1,4}})(?!{letter_or_digit})|=[A-Z]"
    pattern = re.compile(rf"{before}{word}(?!{letter_or_digit}|{longer})")
    return lambda text: pattern.search(text) is not None


# --- 1. the thesis --------------------------------------------------------------------------


def _pack_theses(symbol: str, pack: dict) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    problems: list[str] = []
    seen: list[tuple[Any, str]] = []
    for section in (levels.TARGETS, THESES):
        if section == THESES and section not in pack:  # not every pack has this one
            continue
        rows = pack.get(section)
        if not isinstance(rows, list):
            problems.append(f"the pack's {section} is missing or not a list")
            continue
        for row in rows:
            if levels.symbol_of(row) != symbol:
                continue
            watchlist, thesis = row.get("watchlist"), row.get("thesis")
            if "thesis" not in row or not isinstance(thesis, str | None):
                problems.append(f"a row of the pack's {section} has no readable thesis")
                continue
            if thesis is None or not thesis.strip():
                continue
            if (watchlist, thesis) in seen or (
                watchlist is None and thesis in [text for _, text in seen]
            ):
                continue
            seen.append((watchlist, thesis))
            lines += [f"watchlist {_name(watchlist)}", *_quoted(thesis)]
    return lines, problems


def _blocks(body: str) -> list[list[str]]:
    """The lines of each ``### `` block, cut where the view parser cuts them."""
    blocks: list[list[str]] = []
    for raw in body.splitlines():
        line = raw.rstrip()
        if letter._VIEW_HEADING_RE.match(line):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return blocks


def _view_line_names(symbol: str, line: str, named: Callable[[str], bool]) -> bool:
    """Whether a ``Watching:`` or a condition line of a view is about the symbol."""
    watching = letter._VIEW_WATCHING_RE.match(line)
    if watching:
        tickers = letter._split_csv(watching["list"])
    else:
        condition = letter._THRESHOLD_LINE.match(line)
        tickers = (condition["ticker"],) if condition else ()
    return named(line) or any(_canonical(t) == _canonical(symbol) for t in tickers)


@dataclass(frozen=True)
class _Documents:
    lines: list[str]
    problems: list[str]
    slugs: list[str]  # the documents that the lines are from


def _documents(conn: sqlite3.Connection, symbol: str) -> _Documents:
    named = named_in(symbol)
    found = _Documents([], [], [])
    slugs = conn.execute("SELECT slug FROM documents WHERE kind = 'thesis' ORDER BY slug")
    for slug in [row["slug"] for row in slugs]:
        try:
            latest = store.get_document_revision(conn, slug)
        except store.StoreError:  # the store's own message has the slug without quotes
            found.problems.append(f"document {_name(slug)}: it has no revision")
            continue
        body = latest["body"] if isinstance(latest["body"], str) else None
        doc = letter.classify_thesis_document(slug, body)
        if doc.outcome == letter.DOC_UNAVAILABLE:
            found.problems.append(f"document {_name(slug)}: {doc.reason}")
            continue
        lines = list(_views(doc, body, symbol, named, latest["revised_at"]))
        if lines:
            found.lines.extend(lines)
            found.slugs.append(slug)
    return found


def _views(
    doc: letter.DocumentViews, body: str, symbol: str, named: Callable[[str], bool], revised: Any
) -> Iterator[str]:
    slug = _name(doc.slug)
    if not doc.blocks and named(body):
        yield f"document {slug} contains it and has no view heading; not shown"
    not_shown = {letter.VIEW_MALFORMED: 0, letter.VIEW_SKIPPED: 0}
    for block, text in zip(doc.blocks, _blocks(body), strict=True):
        stated = [line for line in text if _VIEW_LINE.match(line)]
        about = any(_view_line_names(symbol, line, named) for line in stated)
        if block.view is None:
            not_shown[block.outcome] += about or named("\n".join(text))
        elif about:
            yield f"view {_name(block.title)} (document {slug}, revised {_day(revised)})"
            yield from _quoted(f"Claim: {block.view.claim}") if block.view.claim else ["  no claim"]
            for line in stated:
                yield from _quoted(line)
    if not_shown[letter.VIEW_MALFORMED]:
        count = not_shown[letter.VIEW_MALFORMED]
        yield f"document {slug}: malformed views that contain it, not shown: {count}"
    if not_shown[letter.VIEW_SKIPPED]:
        count = not_shown[letter.VIEW_SKIPPED]
        yield f"document {slug}: views marked to be skipped that contain it, not shown: {count}"


# --- 2. the last changes --------------------------------------------------------------------


def _object(text: Any) -> dict | None:
    try:
        value = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _symbols_written(row: sqlite3.Row) -> set[str] | None:
    """The symbols a write names itself: empty when it is about none, None when it is not known."""
    resource = ic_writes.resource_of(row["path"])
    if resource not in _SYMBOL_RESOURCES:
        return set()
    request = _object(row["request"])
    found = []
    for state in (request, _object(row["before"]), _object(row["after"])):
        if state is None:
            continue
        target = state["target"] if isinstance(state.get("target"), dict) else {}
        if state.get("ratio_id") is not None or target.get("type") == "ratio":
            return set()  # a ratio may have a symbol's name
        equity = state["equity"] if isinstance(state.get("equity"), dict) else {}
        found += [state.get("equity_symbol"), state.get("symbol")]
        found += [target.get("symbol"), equity.get("symbol")]
    if row["action"] == "ADD_ALERT" and request and "watchlist_item_id" in request:
        found.append(row["target"])  # an alert on an item's zones is logged under the symbol
    symbols = {s.strip().upper() for s in found if isinstance(s, str) and s.strip()}
    if not symbols and resource == "event" and row["method"] == "POST" and request:
        return set()  # an event without a symbol
    return symbols or None


def _write_line(row: sqlite3.Row) -> str:
    word = f"{row['status']}: " if row["status"] in _OPEN else ""
    line = f"  {word}{_day(row['at'])} {printable(row['action'])}"
    if row["request"] is None:
        return line
    request = _object(row["request"])
    if request is None:
        return f"{line}: fields not readable"
    names = [name if _FIELD_NAME.fullmatch(name) else levels.HIDDEN_VALUE for name in request]
    return f"{line}: {', '.join(sorted(names)) or 'no field'}"


def _writes(conn: sqlite3.Connection, symbol: str) -> tuple[list[str], str | None]:
    """The lines of the symbol's writes, and a line on writes that may be about any symbol."""
    rows = conn.execute(
        "SELECT id, at, action, target, method, path, request, before, after, ic_id, status"
        " FROM ic_writes ORDER BY id DESC"
    ).fetchall()
    own = [(row, _symbols_written(row)) for row in rows]
    # A write that does not name its symbol (an event is changed by its id) is about the symbol
    # that another write to the same thing names.
    things: dict[tuple[str, str], set[str]] = {}
    for row, symbols in own:
        if symbols and row["ic_id"]:
            things.setdefault((ic_writes.resource_of(row["path"]), row["ic_id"]), set()).update(
                symbols
            )
    unsettled, applied, untied = [], [], []
    for row, symbols in own:
        if row["status"] == "failed":
            continue
        if symbols is None:
            symbols = things.get((ic_writes.resource_of(row["path"]), row["ic_id"]))
        if symbols is None:
            untied.append(row)
        elif symbol in symbols:
            (unsettled if row["status"] in _OPEN else applied).append(row)
    note = None
    if untied:
        still = sum(row["status"] in _OPEN for row in untied)
        note = (
            f"writes that cannot be tied to a symbol: {len(untied)} (pending or unknown: {still})"
        )
    return [_write_line(row) for row in (*unsettled, *applied[:MAX_WRITES])], note


def _revisions(conn: sqlite3.Connection, slugs: list[str]) -> list[str]:
    lines = []
    for slug in slugs:
        rows = conn.execute(
            "SELECT r.revision, r.created_at, r.source_kind, r.source_ref"
            " FROM document_revisions r JOIN documents d ON d.id = r.document_id"
            " WHERE d.slug = ? ORDER BY r.revision DESC LIMIT ?",
            (slug, MAX_REVISIONS),
        )
        lines += [
            f"  {_name(slug)} revision {row['revision']}, {_day(row['created_at'])},"
            f" {row['source_kind']} {_name(row['source_ref'])}"
            for row in rows
        ]
    return lines


def _from_store(db: Path, symbol: str, thesis: _Section, changes: _Section) -> None:
    documents, writes = "thesis documents", "writes to the app"

    def not_read(reason: str) -> None:
        thesis.not_read(reason, documents)
        changes.not_read(reason)

    if not db.is_file():  # opening a path that is not there would make the file
        not_read(f"no store at {printable(str(db))} (run `hub db init`)")
        return
    try:
        with sweep.open_readonly(db) as conn:
            found = _documents(conn, symbol)
            revisions = _revisions(conn, found.slugs)
            lines, note = _writes(conn, symbol)
    except (sqlite3.Error, OSError) as exc:
        not_read(f"the store cannot be read: {printable(str(exc))}")
        return
    thesis.part(documents, found.lines, found.problems)
    changes.part(writes, lines)
    if note is not None:
        changes.lines.append(note)
    changes.part("revisions of the documents above", revisions, found.problems)


# --- 3. the levels --------------------------------------------------------------------------


def _levels(
    symbol: str,
    pack: dict,
    meta: dict,
    db: Path,
    fetch: Callable[[str], str],
    clock: Callable[[], datetime],
) -> tuple[str, _Section]:
    """The age of the pack, and the rest of what ``hub levels SYMBOL --titles`` prints."""
    section = _Section("Levels")
    now = clock()
    closes = None
    if levels.needs_closes(symbol, pack):
        closes = bars.daily_bars(symbol, fetch=fetch, now=clock)
    report = levels.build_report(symbol, pack, meta, closes, levels.store_history(db), now)
    age, *rest = levels.render(report, titles=True).removesuffix("\n").split("\n")
    for name in report.unreadable:
        section.not_read(f"the pack's {name} is missing or not a list")
    if not report.levels and not report.unreadable:
        section.lines.append("none")
    section.lines += rest
    section.failed = report.exit_code != 0
    section.known = bool(report.items or report.alerts)
    return age, section


# --- 4. the recent firings ------------------------------------------------------------------


def _newest_first(rows: Iterable[tuple[datetime | None, Any]]) -> list[tuple[datetime | None, Any]]:
    """By time, newest first; what has no readable time comes last."""
    never = datetime.min.replace(tzinfo=UTC)
    return sorted(rows, key=lambda row: row[0] or never, reverse=True)


def _firings(symbol: str, pack: dict) -> _Section:
    section = _Section("Recent firings")
    rows = pack.get(FIRINGS)
    if not isinstance(rows, list):
        section.not_read(f"the pack's {FIRINGS} is missing or not a list")
        return section
    alerts = pack.get(levels.ALERTS)
    alerts = alerts if isinstance(alerts, list) else []
    of_this_name = [row for row in alerts if levels.symbol_of(row) == symbol]
    # On a ratio the pack puts the ratio's name at the alert, and no symbol at the firing.
    ratios = [
        row
        for row in of_this_name
        if levels.stock_or_ratio(row, symbol, pack)[0] == levels.IS_RATIO
    ]
    found, unreadable = [], 0
    for row in rows:
        named = levels.symbol_of(row)
        if named == symbol:
            alert = {"id": row.get("alert_id")}
            ratio = levels.stock_or_ratio(alert, symbol, pack)[0] == levels.IS_RATIO
        elif isinstance(row, dict) and row.get("symbol") is None:
            ratio = any(levels.same_id(row.get("alert_id"), known.get("id")) for known in ratios)
            if not ratio:
                # A null symbol is a firing on a ratio; a row without the key is not one.
                unreadable += "symbol" not in row
                continue
        else:
            unreadable += named is None
            continue
        found.append((_instant(row.get("triggered_at")), (row, ratio)))
    for when, (row, ratio) in _newest_first(found)[:MAX_LISTED]:
        at = "time not readable" if when is None else f"{when:%Y-%m-%d %H:%M} UTC"
        remark = "; this alert is on a ratio" if ratio else ""
        section.lines.append(f"  {at} {_name(row.get('alert_name'))}{remark}")
    section.lines += _more(len(found) - MAX_LISTED)
    section.known = bool(found)
    if unreadable:  # such a row may be about this symbol
        section.not_read(f"rows without a readable symbol: {unreadable}")
    elif not found:
        section.lines.append("none")
    return section


# --- 5. the open points ---------------------------------------------------------------------


def _call_head(source: str, call: Call) -> str:
    speaker = f" by {_name(call.speaker)}" if call.speaker else ""
    made = f"made {call.made}" if call.made else "date not readable"
    due = call.resolves_by
    if due in _NOTHING_STATED:
        return f"{source}{speaker}, {made}"
    return f"{source}{speaker}, {made}, resolves by {due if as_iso_date(due) else _name(due)}"


def _open_points(symbol: str, sources: Iterable[tuple[str, Callable[[], OpenCalls]]]) -> _Section:
    section = _Section("Open points")
    named = named_in(symbol)
    found: list[tuple[datetime | None, tuple[str, Call]]] = []
    for source, read in sources:
        try:
            ledger = read()
        except OSError as exc:
            section.not_read(printable(exc.strerror or type(exc).__name__), source)
            continue
        if ledger.not_read:
            section.not_read(ledger.not_read, source)
            continue
        calls = [c.call for c in ledger.candidates if c.call is not None and named(c.call.text)]
        found += [(_instant(call.made), (source, call)) for call in calls]
        odd = sum(named(row) for row in ledger.odd_rows)
        if odd:
            section.not_read(f"rows that contain it and cannot be read: {odd}", source)
        elif not calls:
            section.lines.append(f"{source}: none")
    for _, (source, call) in _newest_first(found)[:MAX_LISTED]:
        section.lines += [_call_head(source, call), *_quoted(call.text)]
    section.lines += _more(len(found) - MAX_LISTED)
    section.known = bool(found)
    section.lines.append(CALLS_LIMIT)
    return section


# --- the page -------------------------------------------------------------------------------


def build(
    symbol: str,
    *,
    db: Path,
    mv_analyst_root: Path,
    week_ahead_root: Path,
    fetch: Callable[[str], str],
    clock: Callable[[], datetime],
) -> Page:
    """The page for one covered symbol in upper case. Asks ``fetch`` once at most, only reads."""
    thesis, changes = _Section("Thesis"), _Section("Last changes")
    cached = ic.read_cached_pack()
    if cached is None:
        first = f"pack: not read: {NO_PACK}"
        thesis.not_read(NO_PACK, "watchlists")
        standing, firings = _Section("Levels"), _Section("Recent firings")
        standing.not_read(NO_PACK)
        firings.not_read(NO_PACK)
    else:
        pack, meta = cached
        thesis.part("watchlists", *_pack_theses(symbol, pack))
        first, standing = _levels(symbol, pack, meta, db, fetch, clock)
        firings = _firings(symbol, pack)
    _from_store(db, symbol, thesis, changes)
    points = _open_points(
        symbol,
        (
            ("weekly analysis (ledger/calls.md)", lambda: week_ahead.open_calls(week_ahead_root)),
            ("podcasts (index/calls.md)", lambda: mv_analyst.open_calls(mv_analyst_root)),
        ),
    )
    sections = (thesis, changes, standing, firings, points)
    lines = [first, f"material on {symbol}"]
    for number, section in enumerate(sections, start=1):
        lines += ["", f"## {number}. {section.title}", *section.lines]
    lines.append("")
    if not any(section.known for section in sections):
        lines.append(f"Nothing is known about {symbol} in what could be read.")
    lines.append(CLOSING)
    return Page("\n".join(lines) + "\n", int(any(section.failed for section in sections)))
