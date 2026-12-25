"""The daily read: at most one short page a day that ties a change to a thesis view.

``hub read write`` composes ``out/reads/<date>.md`` from one named sweep run, ``sweep-<date>``,
and never from files that changed later: the sweep stores the read's inputs with its run (the
thesis views, the fresh pack's rows and the structured theme-axis state, migration 0012), and the
read compares the run's pack generation with its baseline run's through the stored observations.
The design page is ``docs/design/daily-read.md``.

Finding kinds, all deterministic and written through ``store.record_finding``:

- thesis changes: ``theme_vs_thesis`` (a theme axis whose position rows changed, named by a view's
  ``Beats:``) and ``status_change_on_thesis`` (an alert with a symbol that moved to
  ``approaching`` or ``triggered_recently``, named by a view's ``Watching:``);
- calendar: ``event_window`` (an event for a held symbol within ``read.event_window_days``);
- dashboard upkeep: ``alert_noise`` (one alert listed ``read.alert_noise_count`` or more times in
  the pack's firings, a lower bound) and ``nothing_watching`` (a playbook trigger whose signal is
  ``unwatched`` or ``disarmed``).

A change nothing maps is not a finding. A first sighting is a baseline. Trigger and zone changes
wait for pack 1.8; ``call_resolving`` is not built.

A page is written when the read's coverage is incomplete or a thesis-change or calendar finding is
eligible (``new`` or ``queued``); otherwise the day is quiet: no page, no model call, ``activity``
``quiet``. Composing a page queues its findings and records the page's sha256 with the run;
only a sent delivery (``hub read send``, :mod:`hub.read_send`) marks them read. The drafter (a
Claude model named by ``--model``) writes two lines per qualifying finding, between deterministic
lines, in a fixed grammar (:func:`parse_draft`).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date as _date
from datetime import datetime
from pathlib import Path

from hub import config_file, ic, letter, model_call, observations, store, sweep

# The schema version that carries theme-axis state and the run's read inputs (migration 0012).
READ_SCHEMA_VERSION = 12
DEFAULT_OUT_DIR = Path("out/reads")
# The source identity of every finding the read records.
SOURCE_IDENTITY = "read"

THEME_VS_THESIS = "theme_vs_thesis"
STATUS_CHANGE_ON_THESIS = "status_change_on_thesis"
EVENT_WINDOW = "event_window"
ALERT_NOISE = "alert_noise"
NOTHING_WATCHING = "nothing_watching"

THESIS, CALENDAR, UPKEEP = "thesis changes", "calendar", "dashboard upkeep"
GROUPS = (THESIS, CALENDAR, UPKEEP)
GROUP_OF = {
    THEME_VS_THESIS: THESIS,
    STATUS_CHANGE_ON_THESIS: THESIS,
    EVENT_WINDOW: CALENDAR,
    ALERT_NOISE: UPKEEP,
    NOTHING_WATCHING: UPKEEP,
}
# Groups whose findings make a page and get drafted lines. Upkeep rides along, never alone.
PAGE_GROUPS = (THESIS, CALENDAR)
SCORES = {THESIS: 0.8, CALENDAR: 0.5, UPKEEP: 0.2}
# The ask bar a kind meets (ROADMAP P4). Calendar and upkeep findings meet none, ever.
ASK_BAR = {
    THEME_VS_THESIS: "thesis or position invalidation risk: a theme axis the view maps moved",
    STATUS_CHANGE_ON_THESIS: "a level on a thesis name firing or near",
}
# Evidence fields left out of the evidence identity: they move every day without new evidence.
VOLATILE = {EVENT_WINDOW: ("days_out", "pack_generated_at")}

ALERT_STATES_OF_NOTE = ("approaching", "triggered_recently")
UNWATCHED_SIGNALS = ("unwatched", "disarmed")

CONFIG_SECTION = "read"
CONFIG_EVENT_DAYS_KEY = "event_window_days"
CONFIG_NOISE_KEY = "alert_noise_count"
DEFAULT_EVENT_WINDOW_DAYS = 7
MAX_EVENT_WINDOW_DAYS = 365
DEFAULT_ALERT_NOISE_COUNT = 3
MIN_ALERT_NOISE_COUNT = 2

# The production drafter is hub.model_call's own command, never one named by the environment.
DRAFTER_TIMEOUT_S = 180.0
DRAFT_MAX_CHARS = 300
NOT_DRAFTED = "(not drafted)"

_MODEL = re.compile(r"claude-[a-z0-9]+(?:[.-][a-z0-9]+)*")
_DRAFT_LINE = re.compile(r"F(?P<n>[1-9][0-9]*) (?P<part>meaning|question): (?P<text>\S(?:.*\S)?)")
_DRAFT_LOOSE = re.compile(
    r"\s*F\s*(?P<n>[0-9]+)\s+(?P<part>meaning|question)\s*:\s*(?P<text>.*)", re.IGNORECASE
)
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# A drafter takes the prompt and the model id and returns the drafted text.
DrafterFn = Callable[[str, str], str]


class ReadError(Exception):
    """The read could not run or was refused; the message is one line."""


def check_model(model: object) -> str:
    """The model id, if it names a Claude model (``claude-`` and more); else ``ReadError``."""
    if not isinstance(model, str) or _MODEL.fullmatch(model) is None:
        raise ReadError(
            f"--model {model!r} does not name a Claude model (an id that starts with 'claude-');"
            " nothing was run"
        )
    return model


# --- settings --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    event_window_days: int = DEFAULT_EVENT_WINDOW_DAYS
    alert_noise_count: int = DEFAULT_ALERT_NOISE_COUNT


def resolve_settings(config_path: Path = ic.CONFIG_FILE) -> tuple[Settings, list[str]]:
    """The ``read:`` block of config.yaml, else the defaults; plus one warning per bad value."""
    config = config_file.load(config_path)
    if config.undecodable:
        return Settings(), [
            f"{config_path} cannot be decoded{config.reason}; using the {CONFIG_SECTION} defaults"
        ]
    data = config.data
    section = data.get(CONFIG_SECTION) if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return Settings(), []
    warnings: list[str] = []

    def pick(key: str, default: int, low: int, high: int) -> int:
        if key not in section:
            return default
        value = section[key]
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            return value
        warnings.append(
            f"{CONFIG_SECTION}.{key} in {config_path} must be an integer from {low} to {high};"
            f" using {default}"
        )
        return default

    settings = Settings(
        event_window_days=pick(
            CONFIG_EVENT_DAYS_KEY, DEFAULT_EVENT_WINDOW_DAYS, 0, MAX_EVENT_WINDOW_DAYS
        ),
        alert_noise_count=pick(
            CONFIG_NOISE_KEY, DEFAULT_ALERT_NOISE_COUNT, MIN_ALERT_NOISE_COUNT, 1_000_000
        ),
    )
    return settings, warnings


# --- the run ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """One stored sweep run, as the read uses it."""

    name: str
    date: _date
    coverage: str
    checks: tuple[dict, ...]
    pack_generation: str | None
    baseline_name: str | None
    last_run_at: str
    runs: int
    inputs: dict
    theme_axes: dict | None

    def check(self, name: str) -> dict | None:
        return next((c for c in self.checks if c.get("name") == name), None)

    @property
    def unchecked(self) -> list[str]:
        checks = [
            sweep.Check(c["name"], c["status"], c.get("summary", ""))
            for c in self.checks
            if c.get("status") in sweep.CHECK_STATUSES
        ]
        return sweep.unchecked(checks)


def load_run(conn: sqlite3.Connection, on: _date) -> Run:
    """The run ``sweep-<on>``; a missing run, or one with no read inputs, refuses by name."""
    row = conn.execute(
        "SELECT name, sweep_date, coverage, checks, pack_generation, baseline_name, last_run_at,"
        " runs, theme_axes, read_inputs FROM sweep_runs WHERE sweep_date = ?",
        (on.isoformat(),),
    ).fetchone()
    if row is None:
        raise ReadError(f"no sweep-{on} is recorded; run `hub sweep --date {on}` first")
    if row["read_inputs"] is None:
        raise ReadError(
            f"sweep-{on} was recorded without the read's inputs; run `hub sweep --date {on}` again"
        )
    inputs = json.loads(row["read_inputs"])
    checks = json.loads(row["checks"])
    axes = json.loads(row["theme_axes"]) if row["theme_axes"] is not None else None
    return Run(
        name=row["name"],
        date=on,
        coverage=row["coverage"],
        checks=tuple(c for c in checks if isinstance(c, dict)),
        pack_generation=row["pack_generation"],
        baseline_name=row["baseline_name"],
        last_run_at=row["last_run_at"],
        runs=row["runs"],
        inputs=inputs if isinstance(inputs, dict) else {},
        theme_axes=axes if isinstance(axes, dict) else None,
    )


def _run_stamp(conn: sqlite3.Connection, name: str) -> tuple | None:
    row = conn.execute(
        "SELECT last_run_at, runs FROM sweep_runs WHERE name = ?", (name,)
    ).fetchone()
    return None if row is None else (row["last_run_at"], row["runs"])


# --- findings --------------------------------------------------------------------------------


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _change_key(subject: str, prior: object, current: object, on: _date) -> str:
    """Separate transitions on different run dates, but not rereads of one transition."""
    transition = hashlib.sha256(_canon([prior, current]).encode("utf-8")).hexdigest()[:12]
    return f"{subject}|{on.isoformat()}|{transition}"


@dataclass(frozen=True)
class ReadFinding:
    """One finding the read derived from its run."""

    kind: str
    subject_key: str
    subject: str
    evidence: dict
    theme: str | None = None
    deadline: str | None = None

    @property
    def group(self) -> str:
        return GROUP_OF[self.kind]

    @property
    def score(self) -> float:
        return SCORES[self.group]

    @property
    def ask_bar(self) -> str | None:
        """The ask bar this finding's kind meets (ROADMAP P4); thesis-change kinds only."""
        return ASK_BAR.get(self.kind)

    @property
    def identity(self) -> str:
        volatile = (*VOLATILE.get(self.kind, ()), "sweep_date")
        stable = {k: v for k, v in self.evidence.items() if k not in volatile}
        return hashlib.sha256(_canon(stable).encode("utf-8")).hexdigest()[:12]

    @property
    def key(self) -> tuple[str, str]:
        return self.kind, self.subject_key


def _upper(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().upper()


def _views(run: Run) -> list[dict]:
    views = run.inputs.get("views")
    if not isinstance(views, list):
        return []
    return [v for v in views if isinstance(v, dict) and isinstance(v.get("id"), str)]


def mapped_views(views: list[dict], field_name: str, value: str) -> list[dict]:
    """The views that expressly map ``value``: the one mapped-view condition.

    ``beats`` for a theme slug, ``watching`` for an alert's symbol; compared without case. A
    thesis-changes finding exists only through this: a change no view maps yields nothing.
    """
    want = value.strip().casefold()
    return [
        v
        for v in views
        if want in {x.strip().casefold() for x in v.get(field_name) or () if isinstance(x, str)}
    ]


def _check(name: str, status: str, summary: str, lines: tuple[str, ...] = ()) -> sweep.Check:
    return sweep.Check(name, status, summary, lines)


def _themes_not_seen(conn: sqlite3.Connection, run: Run, views: list[dict]) -> str | None:
    """Why a read of this run does not see the positions board; None when it does.

    One reason is that a read of a later date already saw a board. A date counts as read when its
    run holds ``read_inputs.themes_seen``, the one mark that a rerun of its sweep keeps.
    """
    producer = run.check(f"producer:{sweep.MV_ANALYST}")
    if producer is None or producer.get("status") != sweep.OK:
        why = producer.get("summary") if producer else "no check recorded"
        return f"mv-analyst was not read cleanly ({why})"
    if not views:
        return "no thesis view to map a theme to"
    if run.theme_axes is None:
        return f"{run.name} stored no theme state"
    later = conn.execute(
        "SELECT MAX(sweep_date) FROM sweep_runs"
        " WHERE sweep_date > ? AND json_extract(read_inputs, '$.themes_seen') IS NOT NULL",
        (run.date.isoformat(),),
    ).fetchone()[0]
    if later is not None:
        return (
            f"the read of {later} already saw a later positions board, so this date was not"
            " checked for theme changes"
        )
    return None


def derive_themes(
    conn: sqlite3.Connection, run: Run, views: list[dict]
) -> tuple[sweep.Check, list[ReadFinding]]:
    """``theme_vs_thesis``: an axis whose position rows changed, on a slug a view maps.

    A slug is compared with the state that the last read of the newest earlier date saw for it
    (``read_inputs.themes_seen``), which no sweep replaces. Only a slug that no earlier read saw is
    compared with the newest state that an earlier date's sweep stored. The check does not run for
    a date older than one whose board a read already saw: that read was compared across this date,
    so a change could be found twice.
    """
    why = _themes_not_seen(conn, run, views)
    if why is not None:
        return _check("themes", sweep.NOT_RUN, f"not run: {why}"), []
    on = run.date.isoformat()
    current = run.theme_axes
    # The states to compare with, best first: a slug's prior state is the first one that has it.
    earlier = [
        (row["sweep_date"], json.loads(row["state"]))
        for state in ("json_extract(read_inputs, '$.themes_seen')", "theme_axes")
        for row in conn.execute(
            f"SELECT sweep_date, {state} AS state FROM sweep_runs"
            f" WHERE sweep_date < ? AND {state} IS NOT NULL ORDER BY sweep_date DESC",
            (on,),
        )
    ]
    if not earlier:
        return _check(
            "themes",
            sweep.NOT_RUN,
            "not run: no earlier run stored theme state, so this run is the baseline",
        ), []
    found: list[ReadFinding] = []
    changed = unmapped = unchanged = baselines = 0
    for slug in sorted(current):
        axis = current[slug]
        prior_date, prior = next(
            ((date, axes[slug]) for date, axes in earlier if slug in axes), (None, None)
        )
        if prior is None:
            baselines += 1
            continue
        now_state, then_state = axis.get("state") or {}, prior.get("state") or {}
        if now_state.get("positions") == then_state.get("positions"):
            unchanged += 1
            continue
        changed += 1
        mapped = mapped_views(views, "beats", slug)
        if not mapped:
            unmapped += 1
            continue
        for view in mapped:
            evidence = {
                "view_id": view["id"],
                "view": view,
                "slug": slug,
                "axis": now_state.get("title") or slug,
                "prior": {
                    "positions": then_state.get("positions"),
                    "sweep_date": prior_date,
                    "as_of": prior.get("as_of"),
                },
                "new": {"positions": now_state.get("positions"), "sweep_date": on},
                "source_path": axis.get("source_path"),
                "as_of": axis.get("as_of"),
            }
            theme = slug if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) else None
            found.append(
                ReadFinding(
                    THEME_VS_THESIS,
                    _change_key(f"{slug}|{view['id']}", then_state, now_state, run.date),
                    f"theme {slug} moved; view {view['id']} maps it",
                    evidence,
                    theme=theme,
                )
            )
    summary = (
        f"{len(current)} axis(es): {changed} changed ({changed - unmapped} on a mapped view,"
        f" {unmapped} on no view: not findings), {unchanged} unchanged, {baselines} first seen"
    )
    return _check("themes", sweep.OK, summary), found


def _definition(conn: sqlite3.Connection, generated: str, change: observations.Change) -> dict:
    row = conn.execute(
        "SELECT definition FROM pack_observations WHERE generated_ts = ? AND kind = ?"
        " AND key_scheme = ? AND item_key = ?",
        (generated, change.kind, change.key_scheme, change.item_key),
    ).fetchone()
    if row is None or row["definition"] is None:
        return {}
    value = json.loads(row["definition"])
    return value if isinstance(value, dict) else {}


def _alert_label(change: observations.Change) -> str:
    key = json.loads(change.item_key)
    if change.key_scheme == "name" and isinstance(key, dict):
        return str(key.get("name"))
    return f"id {key}"


def derive_status_changes(
    conn: sqlite3.Connection, run: Run, views: list[dict]
) -> tuple[sweep.Check, list[ReadFinding]]:
    """``status_change_on_thesis``: a watched symbol's alert moved to approaching or triggered."""
    name = "status-changes"
    if not views:
        return _check(name, sweep.NOT_RUN, "not run: no thesis view to map a name to"), []
    current = run.pack_generation
    if current is None:
        return _check(
            name,
            sweep.NOT_RUN,
            f"not run: {run.name} used no recorded pack generation"
            " (pull with `hub ic pull --scheduled`)",
        ), []
    if run.baseline_name is None:
        return _check(name, sweep.NOT_RUN, "not run: no earlier sweep to compare with"), []
    base = conn.execute(
        "SELECT pack_generation FROM sweep_runs WHERE name = ?", (run.baseline_name,)
    ).fetchone()
    before = base["pack_generation"] if base is not None else None
    if before is None:
        return _check(
            name, sweep.NOT_RUN, f"not run: {run.baseline_name} used no recorded pack generation"
        ), []
    for generated in (current, before):
        stored = conn.execute(
            "SELECT 1 FROM pack_generations WHERE generated_ts = ?", (generated,)
        ).fetchone()
        if stored is None:
            return _check(
                name, sweep.NOT_RUN, f"not run: pack generation {generated} is no longer stored"
            ), []
    comparison = observations.read_changes(conn, current, before)
    found: list[ReadFinding] = []
    waiting = other = no_symbol = unmapped = 0
    for change in comparison.changes:
        if change.kind != observations.ALERT:
            waiting += 1
            continue
        if change.after not in ALERT_STATES_OF_NOTE:
            other += 1
            continue
        symbol = _upper(_definition(conn, current, change).get("symbol"))
        if symbol is None:
            no_symbol += 1
            continue
        watching = mapped_views(views, "watching", symbol)
        if not watching:
            unmapped += 1
            continue
        label = _alert_label(change)
        for view in watching:
            evidence = {
                "view_id": view["id"],
                "view": view,
                "alert": label,
                "symbol": symbol,
                "prior": {"state": change.before, "generation": change.before_generated},
                "new": {"state": change.after, "generation": change.after_generated},
            }
            found.append(
                ReadFinding(
                    STATUS_CHANGE_ON_THESIS,
                    _change_key(
                        f"alert:{change.key_scheme}:{change.item_key}|{view['id']}",
                        change.before,
                        change.after,
                        run.date,
                    ),
                    f"alert {label} on {symbol} is {change.after}; view {view['id']} watches it",
                    evidence,
                )
            )
    lines = (
        "alerts only: trigger and zone changes are not tied to a thesis until pack 1.8"
        f" ({waiting} such change(s) not considered)",
        f"never changes: {comparison.baselines} first seen, {comparison.rebaselined} redefined,"
        f" {comparison.unknown} unknown (stale or unmeasured), {comparison.ambiguous} ambiguous",
    )
    summary = (
        f"{len(comparison.changes)} change(s) since {run.baseline_name}:"
        f" {len(found)} finding(s) on a watched name, {unmapped} on a name no view watches"
        f" (not findings), {no_symbol} without a symbol, {other} to another state"
    )
    return _check(name, sweep.LIMITED, summary, lines), found


def _pack_inputs(run: Run) -> tuple[dict | None, str]:
    pack = run.inputs.get("pack")
    if isinstance(pack, dict):
        return pack, ""
    note = run.inputs.get("pack_note") or "no fresh pack"
    return None, f"not run: the run's pack was not fresh ({note})"


def _iso_date(value: object) -> _date | None:
    if not isinstance(value, str) or _ISO_DATE.fullmatch(value.strip()[:10]) is None:
        return None
    try:
        return _date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def derive_calendar(run: Run, settings: Settings) -> tuple[sweep.Check, list[ReadFinding]]:
    """``event_window``: an upcoming event for a held symbol within the window."""
    name = "calendar"
    pack, why = _pack_inputs(run)
    if pack is None:
        return _check(name, sweep.NOT_RUN, why), []
    held, events = pack.get("held"), pack.get("events")
    if not isinstance(held, list) or not isinstance(events, list):
        return _check(name, sweep.NOT_RUN, "not run: the pack had no positions or events list"), []
    held_set = {s for s in (_upper(h) for h in held) if s}
    window = settings.event_window_days
    found: list[ReadFinding] = []
    unreadable = 0
    for event in events:
        if not isinstance(event, dict):
            unreadable += 1
            continue
        symbol = _upper(event.get("symbol"))
        if symbol is None or symbol not in held_set:
            continue
        when = _iso_date(event.get("event_date"))
        title = event.get("title") if isinstance(event.get("title"), str) else ""
        if when is None or not title.strip():
            unreadable += 1
            continue
        days = (when - run.date).days
        if not 0 <= days <= window:
            continue
        evidence = {
            "symbol": symbol,
            "event": title.strip(),
            "event_type": event.get("event_type"),
            "date": when.isoformat(),
            "days_out": days,
            "importance": event.get("importance"),
            "pack_generated_at": pack.get("generated_at"),
        }
        found.append(
            ReadFinding(
                EVENT_WINDOW,
                f"{symbol}|{when.isoformat()}|{title.strip()}",
                f"{symbol}: {title.strip()} on {when.isoformat()}",
                evidence,
                deadline=when.isoformat(),
            )
        )
    lines = [
        f"the pack lists events for the next {sweep.EVENTS_DAYS} days, at most {sweep.EVENTS_CAP},"
        f" and held means the positions IC's trade log shows; the window is {window} day(s)"
    ]
    if unreadable:
        lines.append(f"{unreadable} event(s) for a held symbol had no readable date or title")
    summary = (
        f"{len(events)} event(s) listed: {len(found)} for a held symbol within {window} day(s)"
    )
    return _check(name, sweep.LIMITED, summary, tuple(lines)), found


def derive_upkeep(run: Run, settings: Settings) -> tuple[sweep.Check, list[ReadFinding]]:
    """``alert_noise`` (a lower bound) and ``nothing_watching``."""
    name = "upkeep"
    pack, why = _pack_inputs(run)
    if pack is None:
        return _check(name, sweep.NOT_RUN, why), []
    firings, playbook = pack.get("firings"), pack.get("playbook")
    if not isinstance(firings, list) or not isinstance(playbook, list):
        return _check(name, sweep.NOT_RUN, "not run: the pack had no firings or triggers list"), []
    found: list[ReadFinding] = []
    counts: Counter[tuple[str, str]] = Counter()
    for row in firings:
        if isinstance(row, dict) and isinstance(row.get("alert_name"), str):
            counts[(row["alert_name"].strip(), _upper(row.get("symbol")) or "")] += 1
    capped = len(firings) >= sweep.FIRINGS_CAP
    for (alert, symbol), n in sorted(counts.items()):
        if n < settings.alert_noise_count:
            continue
        evidence = {
            "alert": alert,
            "symbol": symbol or None,
            "at_least": n,
            "days": sweep.FIRINGS_DAYS,
            "listed_firings": len(firings),
            "cap": sweep.FIRINGS_CAP,
        }
        found.append(
            ReadFinding(
                ALERT_NOISE,
                f"{alert}|{symbol}",
                f"alert {alert} fired at least {n} times in {sweep.FIRINGS_DAYS} days",
                evidence,
            )
        )
    names = Counter(
        row["name"].strip()
        for row in playbook
        if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"].strip()
    )
    repeated = 0
    for row in playbook:
        if not isinstance(row, dict) or row.get("signal") not in UNWATCHED_SIGNALS:
            continue
        trigger = row.get("name").strip() if isinstance(row.get("name"), str) else ""
        if not trigger or names[trigger] > 1:
            repeated += 1
            continue
        evidence = {
            "trigger": trigger,
            "signal": row["signal"],
            "status": row.get("status"),
            "tier": row.get("tier"),
        }
        found.append(
            ReadFinding(
                NOTHING_WATCHING,
                trigger,
                f"playbook trigger {trigger} is {row['signal']}",
                evidence,
            )
        )
    lines = [
        f"firings: the pack lists at most {sweep.FIRINGS_CAP} across all alerts over"
        f" {sweep.FIRINGS_DAYS} days, so every count is a lower bound"
        + (" (the cap was reached)" if capped else "")
    ]
    if repeated:
        lines.append(f"{repeated} unwatched trigger(s) without a unique name were not compared")
    summary = (
        f"{len(firings)} firing(s), {len(playbook)} playbook trigger(s):"
        f" {sum(f.kind == ALERT_NOISE for f in found)} noisy alert(s),"
        f" {sum(f.kind == NOTHING_WATCHING for f in found)} trigger(s) nothing watches"
    )
    return _check(name, sweep.LIMITED, summary, tuple(lines)), found


# --- the plan --------------------------------------------------------------------------------


@dataclass
class Plan:
    """What a read of one run would say, before anything is written."""

    run: Run
    settings: Settings
    checks: list[sweep.Check]
    findings: list[ReadFinding]
    statuses: dict[tuple[str, str], str] = field(default_factory=dict)

    @property
    def unchecked(self) -> list[str]:
        own = [f"{c.name} ({c.summary})" for c in self.checks if c.status == sweep.NOT_RUN]
        return [*self.run.unchecked, *own]

    @property
    def coverage(self) -> str:
        if self.run.coverage == sweep.COMPLETE and not self.unchecked:
            return sweep.COMPLETE
        return sweep.INCOMPLETE

    @property
    def eligible(self) -> list[ReadFinding]:
        return [f for f in self.findings if self.statuses.get(f.key) in store.ELIGIBLE_STATUSES]

    @property
    def drafted(self) -> list[ReadFinding]:
        """The findings on the page that qualify it and get drafted lines, in page order."""
        return [f for f in self.eligible if f.group in PAGE_GROUPS]

    @property
    def writes_page(self) -> bool:
        return self.coverage != sweep.COMPLETE or bool(self.drafted)

    @property
    def activity(self) -> str:
        return "active" if self.writes_page else "quiet"

    @property
    def shadow_asks(self) -> list[ReadFinding]:
        """The findings listed under "Would have asked about": thesis changes on the page only.

        Calendar and dashboard-upkeep findings never meet the ask bar.
        """
        return [f for f in self.eligible if f.group == THESIS]


def _order(finding: ReadFinding) -> tuple:
    return GROUPS.index(finding.group), finding.kind, finding.subject_key


def _predicted_status(conn: sqlite3.Connection, finding: ReadFinding) -> str:
    row = conn.execute(
        "SELECT status, evidence_identity FROM findings"
        " WHERE kind = ? AND subject_key = ? AND source_identity = ?",
        (finding.kind, finding.subject_key, SOURCE_IDENTITY),
    ).fetchone()
    if row is None:
        return "new"
    if row["status"] in store.REOPENABLE_STATUSES and row["evidence_identity"] != finding.identity:
        return "new"
    return row["status"]


def _carried_findings(conn: sqlite3.Connection, run: Run, settings: Settings) -> list[ReadFinding]:
    """Recover queued revisions from their run snapshots, never from a later read."""
    queued = {}
    for row in conn.execute(
        "SELECT kind, subject_key, subject, evidence, deadline, theme FROM findings"
        " WHERE source_identity = ? AND status = 'queued'",
        (SOURCE_IDENTITY,),
    ):
        if row["kind"] in GROUP_OF:
            queued[(row["kind"], row["subject_key"])] = ReadFinding(
                row["kind"],
                row["subject_key"],
                row["subject"],
                json.loads(row["evidence"]),
                theme=row["theme"],
                deadline=row["deadline"],
            )
    if not queued:
        return []
    revisions = {}
    for row in conn.execute(
        "SELECT read_inputs FROM sweep_runs WHERE sweep_date <= ?"
        " AND read_inputs IS NOT NULL ORDER BY sweep_date",
        (run.date.isoformat(),),
    ):
        for saved in json.loads(row["read_inputs"]).get("read_findings", []):
            finding = ReadFinding(**saved)
            if finding.key in queued:
                revisions[finding.key] = finding
    # A sweep rerun replaces read_inputs. Its queued evidence still names the originating run.
    for key, finding in queued.items():
        recorded = _iso_date(finding.evidence.get("sweep_date"))
        if recorded is not None and recorded <= run.date:
            revisions.setdefault(key, finding)
    current = []
    for finding in revisions.values():
        if finding.kind == EVENT_WINDOW:
            when = _iso_date(finding.evidence.get("date"))
            if when is None or not 0 <= (when - run.date).days <= settings.event_window_days:
                continue
            finding = replace(
                finding, evidence={**finding.evidence, "days_out": (when - run.date).days}
            )
        elif finding.group == UPKEEP:
            # Upkeep must qualify in this run's fresh pack; current derivation supplies it.
            continue
        current.append(finding)
    return current


def build_plan(conn: sqlite3.Connection, on: _date, settings: Settings) -> Plan:
    """Read the run and the store and work out the page. Writes nothing."""
    run = load_run(conn, on)
    views = _views(run)
    checks: list[sweep.Check] = []
    findings: list[ReadFinding] = []
    for derive in (
        lambda: derive_themes(conn, run, views),
        lambda: derive_status_changes(conn, run, views),
        lambda: derive_calendar(run, settings),
        lambda: derive_upkeep(run, settings),
    ):
        check, found = derive()
        found = [replace(f, evidence={**f.evidence, "sweep_date": on.isoformat()}) for f in found]
        unique: dict[tuple[str, str], ReadFinding] = {}
        conflicts = set()
        for finding in sorted(found, key=lambda f: _canon(f.evidence)):
            prior = unique.setdefault(finding.key, finding)
            if prior.identity != finding.identity:
                conflicts.add(finding.key)
        if conflicts:
            check = _check(
                check.name,
                sweep.NOT_RUN,
                f"{check.summary}; {len(conflicts)} conflicting duplicate finding key(s)",
                check.lines,
            )
        checks.append(check)
        findings.extend(unique.values())
    # Current derivation wins; historical carry-over comes only from this or earlier runs.
    by_key = {finding.key: finding for finding in findings}
    for finding in _carried_findings(conn, run, settings):
        by_key.setdefault(finding.key, finding)
    findings = sorted(by_key.values(), key=_order)
    plan = Plan(run, settings, checks, findings)
    plan.statuses = {f.key: _predicted_status(conn, f) for f in findings}
    return plan


# --- the drafter -----------------------------------------------------------------------------


@dataclass
class Draft:
    """The drafter's lines by ``(finding number, part)``, the refused lines and a failure note."""

    texts: dict[tuple[int, str], str] = field(default_factory=dict)
    refused: list[tuple[str, str]] = field(default_factory=list)
    note: str | None = None


def _near_miss(line: str) -> str:
    """Name the way a refused line misses the grammar."""
    if line.strip().startswith(("```", "~~~")):
        return "fence"
    if re.match(r"\s*(?:[-*+]|\d+[.)])\s", line):
        return "bullet"
    loose = _DRAFT_LOOSE.fullmatch(line)
    if loose is None:
        return "not a draft line"
    if re.fullmatch(r"[1-9][0-9]*", loose.group("n")) is None:
        return "unknown finding"
    if not loose.group("text").strip():
        return "empty text"
    canonical = f"F{loose.group('n')} {loose.group('part')}: {loose.group('text').strip()}"
    if line.casefold() == canonical.casefold():
        return "case"
    return "spacing"


def parse_draft(text: str, numbers: set[int]) -> Draft:
    """Accept only ``F<n> meaning: <text>`` and ``F<n> question: <text>`` lines, exactly.

    Blank lines are ignored. Every other line is refused by name: ``fence``, ``bullet``,
    ``case``, ``spacing``, ``empty text``, ``too long``, ``unknown finding``, ``repeated`` or
    ``not a draft line``.
    """
    draft = Draft()
    for raw in text.splitlines():
        line = raw[:-1] if raw.endswith("\r") else raw
        if not line.strip():
            continue
        match = _DRAFT_LINE.fullmatch(line)
        if match is None:
            draft.refused.append((line, _near_miss(line)))
            continue
        number, part, body = int(match.group("n")), match.group("part"), match.group("text")
        if number not in numbers:
            draft.refused.append((line, "unknown finding"))
        elif (number, part) in draft.texts:
            draft.refused.append((line, "repeated"))
        elif len(body) > DRAFT_MAX_CHARS:
            draft.refused.append((line, "too long"))
        else:
            draft.texts[(number, part)] = body
    return draft


def claude_drafter(prompt: str, model: str, *, timeout: float = DRAFTER_TIMEOUT_S) -> str:
    """Ask ``claude`` through :func:`hub.model_call.call_model`; return its answer.

    The executable is always ``claude``: no environment variable can name another one. A
    non-zero exit, a timeout or a missing command raises ``ReadError``.
    """
    check_model(model)
    try:
        proc = model_call.call_model(prompt, model, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ReadError(f"the drafter timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise ReadError(f"the drafter could not start: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise ReadError(
            f"the drafter exited {proc.returncode}: {detail[0] if detail else '<no stderr>'}"
            f"{model_call.refusal_hint(proc.stderr)}"
        )
    return proc.stdout.decode("utf-8", errors="replace")


def build_prompt(plan: Plan) -> str:
    """The drafter's prompt: the qualifying findings, numbered as on the page, and the grammar."""
    lines = [
        "You draft two short lines for each finding on a daily investing read for one person.",
        "The page already states each finding's source, prior view and evidence. Add only:",
        "F<n> meaning: what the change may mean for the view, in one sentence.",
        "F<n> question: one open question it raises for the reader, in one sentence.",
        "Answer with exactly those lines for every finding below and nothing else: no bullets,"
        " no headings, no code fences, no other text. Do not state prices, sizes or levels that"
        " are not in the evidence, and do not recommend a trade.",
        "",
        f"Date: {plan.run.date.isoformat()}",
    ]
    for number, finding in enumerate(plan.drafted, start=1):
        lines.append(f"F{number} [{finding.kind}] {finding.subject}")
        view = _view_for(plan, finding)
        if view is not None:
            lines.append(f"  prior view: {view.get('title') or view['id']}: {view.get('claim')}")
        lines.append(f"  evidence: {_canon(finding.evidence)}")
    return "\n".join(lines) + "\n"


def run_drafter(plan: Plan, model: str, drafter: DrafterFn | None) -> Draft:
    """Call the drafter once for the page's qualifying findings; a failure becomes a note."""
    if not plan.drafted:
        return Draft()
    fn = drafter or claude_drafter
    try:
        answer = fn(build_prompt(plan), model)
    except Exception as exc:  # the page is written without drafted lines, never dropped
        return Draft(note=f"the drafter failed: {type(exc).__name__}: {exc}")
    if not isinstance(answer, str) or not answer.strip():
        return Draft(note="the drafter returned nothing")
    return parse_draft(answer, set(range(1, len(plan.drafted) + 1)))


# --- the page --------------------------------------------------------------------------------


def _view_for(plan: Plan, finding: ReadFinding) -> dict | None:
    return finding.evidence.get("view")


def _positions_text(positions: object) -> str:
    if not isinstance(positions, list) or not positions:
        return "no position rows"
    parts = []
    for row in positions:
        if isinstance(row, dict):
            parts.append(f"{row.get('guest') or '?'}: {row.get('position') or '?'}")
    return "; ".join(parts) or "no position rows"


def _evidence_line(finding: ReadFinding) -> str:
    e = finding.evidence
    if finding.kind == THEME_VS_THESIS:
        return (
            f"- new evidence: {e['axis']} ({e['slug']}) was"
            f" {_positions_text(e['prior']['positions'])} (sweep-{e['prior']['sweep_date']});"
            f" now {_positions_text(e['new']['positions'])}"
            f" (sweep-{e['new']['sweep_date']})"
        )
    if finding.kind == STATUS_CHANGE_ON_THESIS:
        return (
            f"- new evidence: alert {e['alert']} on {e['symbol']} went from {e['prior']['state']}"
            f" to {e['new']['state']}"
        )
    return (
        f'- new evidence: {e.get("event_type") or "event"} "{e["event"]}" for held {e["symbol"]}'
        f" on {e['date']}, {e['days_out']} day(s) out (importance {e.get('importance') or '?'})"
    )


def _source_line(plan: Plan, finding: ReadFinding) -> str:
    e = finding.evidence
    if finding.kind == THEME_VS_THESIS:
        return f"- source: {e['source_path']}, as of {e['as_of']}"
    if finding.kind == STATUS_CHANGE_ON_THESIS:
        return (
            f"- source: IC context pack observations, generation {e['prior']['generation']}"
            f" to {e['new']['generation']}"
        )
    return f"- source: IC context pack generated {e.get('pack_generated_at')}"


def _finding_block(plan: Plan, number: int, finding: ReadFinding, draft: Draft) -> list[str]:
    lines = [f"### F{number} {finding.kind}: {finding.subject}", "", _source_line(plan, finding)]
    if finding.group == THESIS:
        view = _view_for(plan, finding)
        if view is None:
            lines.append(f"- prior view: {finding.evidence.get('view_id')}")
        else:
            claim = view.get("claim") or "(no claim stated)"
            lines.append(f"- prior view: {view.get('title') or view['id']} ({view['id']}): {claim}")
    lines.append(_evidence_line(finding))
    meaning = draft.texts.get((number, "meaning"), NOT_DRAFTED)
    question = draft.texts.get((number, "question"), NOT_DRAFTED)
    lines.append(f"- what it may mean (drafted): {meaning}")
    lines.append(f"- open question (drafted): {question}")
    lines.append(f"- evidence {finding.identity}, recorded as {finding.kind} {finding.subject_key}")
    lines.append("")
    return lines


def _label(numbered: dict, finding: ReadFinding) -> str:
    return f"F{numbered[finding.key]}" if finding.key in numbered else finding.subject


def _upkeep_line(finding: ReadFinding) -> str:
    e = finding.evidence
    if finding.kind == ALERT_NOISE:
        symbol = f" ({e['symbol']})" if e.get("symbol") else ""
        return (
            f"- alert_noise: alert {e['alert']}{symbol} fired at least {e['at_least']} times in"
            f" the last {e['days']} days (the pack lists at most {e['cap']} firings)"
        )
    return (
        f"- nothing_watching: playbook trigger {e['trigger']} is {e['signal']}:"
        " nothing is watching it"
    )


def render_page(plan: Plan, draft: Draft, model: str, *, header_note: str) -> str:
    """The page: every line deterministic except the drafted slots."""
    on = plan.run.date.isoformat()
    generation = plan.run.pack_generation or "none recorded"
    lines = [
        f"# Read {on}",
        "",
        f"Composed from {plan.run.name} (pack generation {generation}). {header_note}",
    ]
    if draft.note:
        lines.append(f"Drafter: {draft.note}; every drafted slot says {NOT_DRAFTED}.")
    if draft.refused:
        reasons = Counter(reason for _, reason in draft.refused)
        shown = ", ".join(f"{reason} {n}" for reason, n in sorted(reasons.items()))
        lines.append(f"Drafter: {len(draft.refused)} line(s) refused ({shown}).")
    lines += ["", "## Coverage", ""]
    missing = plan.unchecked
    if missing:
        lines.append(f"coverage: {sweep.INCOMPLETE} (not checked: {'; '.join(missing)})")
    else:
        lines.append(f"coverage: {sweep.COMPLETE} (every check ran)")
    for check in plan.checks:
        lines.append(f"- {check.name} [{check.status}]: {check.summary}")
        lines += [f"  - {line}" for line in check.lines]
    numbered = {f.key: n for n, f in enumerate(plan.drafted, start=1)}
    for group, heading in ((THESIS, "## Thesis changes"), (CALENDAR, "## Calendar")):
        lines += ["", heading, ""]
        group_findings = [f for f in plan.drafted if f.group == group]
        if not group_findings:
            lines.append("- none")
            continue
        for finding in group_findings:
            lines += _finding_block(plan, numbered[finding.key], finding, draft)
        if lines[-1] == "":
            lines.pop()
    lines += ["", "## Dashboard upkeep", ""]
    upkeep = [f for f in plan.eligible if f.group == UPKEEP]
    lines += [_upkeep_line(f) for f in upkeep] or ["- none"]
    lines += ["", "## Would have asked about", "", "Shadow asks: listed here, never sent."]
    lines += [
        f"- {_label(numbered, f)} {f.kind}: {f.ask_bar or 'meets no ask bar'}"
        for f in plan.shadow_asks
    ] or ["- none: no finding on this page meets the ask bar"]
    if not plan.drafted:
        lines += [
            "",
            f"No finding qualified on {on}. This is not an all-clear: the coverage above says"
            " what was not checked.",
        ]
    closed = len(plan.findings) - len(plan.eligible)
    if closed:
        lines += ["", f"{closed} finding(s) already read, raised or closed are not repeated."]
    return "\n".join(lines) + "\n"


# --- writing ---------------------------------------------------------------------------------


@dataclass
class Outcome:
    """What one read did."""

    plan: Plan
    activity: str
    text: str | None  # the page, or None on a quiet day
    path: Path | None  # the page written, or None
    draft: Draft
    removed: Path | None = None  # an earlier page removed on a quiet day
    queued: int = 0
    dry_run: bool = False


def _queue(conn: sqlite3.Connection, finding: ReadFinding, now: datetime | None) -> bool:
    row = conn.execute(
        "SELECT id, status, queued_evidence_identity FROM findings"
        " WHERE kind = ? AND subject_key = ? AND source_identity = ?",
        (finding.kind, finding.subject_key, SOURCE_IDENTITY),
    ).fetchone()
    if row["status"] == "queued" and row["queued_evidence_identity"] == finding.identity:
        return False
    store.queue_finding(conn, row["id"], evidence_identity=finding.identity, now=now)
    return True


def page_record(plan: Plan, text: str | None) -> dict | None:
    """What the run records about its page: the sha256 of its bytes and the findings on it,
    each with the evidence identity it is queued with. None on a quiet day.

    ``hub read send`` freezes a page only when its bytes have this sha256.
    """
    if text is None:
        return None
    return {
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "findings": [
            {"kind": f.kind, "subject_key": f.subject_key, "evidence_identity": f.identity}
            for f in plan.eligible
        ],
    }


def write_read(
    conn: sqlite3.Connection,
    *,
    on: _date,
    model: str,
    out_dir: Path = DEFAULT_OUT_DIR,
    settings: Settings | None = None,
    drafter: DrafterFn | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> Outcome:
    """Compose the read of ``sweep-<on>``; unless ``dry_run``, record, queue and write it.

    The model id is checked before anything else. A dry run writes nothing and calls no
    drafter. A real run drafts outside any transaction, then in one transaction refuses if the
    run changed since it was read, records the findings, queues the page's findings, stores the
    theme state it saw, if its themes check could run (later reads compare with it), and sets
    the run's activity; the page is written (or a stale one removed) after the commit.
    """
    check_model(model)
    settings = settings or Settings()
    try:
        store.require_schema(conn, READ_SCHEMA_VERSION, "read")
    except store.StoreError as exc:
        raise ReadError(str(exc)) from None
    if not dry_run and conn.in_transaction:
        raise ReadError("read: owns its transaction; the caller has one open")
    plan = build_plan(conn, on, settings)
    path = Path(out_dir) / f"{on.isoformat()}.md"
    if dry_run:
        text = None
        if plan.writes_page:
            text = render_page(plan, Draft(), model, header_note="Dry run: no model call.")
        return Outcome(plan, plan.activity, text, None, Draft(), dry_run=True)

    # The run as the plan read it: a sweep rerun moves last_run_at and runs.
    stamp = (plan.run.last_run_at, plan.run.runs)
    draft = run_drafter(plan, model, drafter)
    eligible = {f.key for f in plan.eligible}
    queued = 0
    historical = set()
    # The page is fixed before the commit, so the run records the sha256 of exactly the bytes
    # written after it.
    text = None
    if plan.writes_page:
        if plan.drafted:
            note = f"Model {model} drafted only the lines marked (drafted)."
        else:
            note = "No model call: no finding qualified for drafted lines."
        text = render_page(plan, draft, model, header_note=note)
    page = page_record(plan, text)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _run_stamp(conn, plan.run.name) != stamp:
            raise ReadError(f"{plan.run.name} changed while the read was composed; run it again")
        for finding in plan.findings:
            current = conn.execute(
                "SELECT evidence, status FROM findings"
                " WHERE kind = ? AND subject_key = ? AND source_identity = ?",
                (finding.kind, finding.subject_key, SOURCE_IDENTITY),
            ).fetchone()
            if current is not None and (
                json.loads(current["evidence"]).get("sweep_date", "") > on.isoformat()
            ):
                if (current["status"] in store.ELIGIBLE_STATUSES) != (finding.key in eligible):
                    raise ReadError(
                        "a finding's status changed while the read was composed; run it again"
                    )
                historical.add(finding.key)
                continue
            write = store.record_finding(
                conn,
                kind=finding.kind,
                subject_key=finding.subject_key,
                source_identity=SOURCE_IDENTITY,
                subject=finding.subject,
                score=finding.score,
                evidence=finding.evidence,
                evidence_identity=finding.identity,
                deadline=finding.deadline,
                theme=finding.theme,
                now=now,
            )
            if (write.status in store.ELIGIBLE_STATUSES) != (finding.key in eligible):
                raise ReadError(
                    "a finding's status changed while the read was composed; run it again"
                )
        if plan.writes_page:
            for finding in plan.eligible:
                if finding.key not in historical:
                    queued += _queue(conn, finding, now)
        inputs = {
            **plan.run.inputs,
            "read_findings": [asdict(f) for f in plan.findings],
            "page": page,
        }
        if _themes_not_seen(conn, plan.run, _views(plan.run)) is None:
            # A slug that is not on this board keeps what an earlier read of the date saw.
            seen = inputs.get("themes_seen") or {}
            inputs["themes_seen"] = {**seen, **plan.run.theme_axes}
        conn.execute(
            "UPDATE sweep_runs SET read_inputs = ? WHERE name = ?",
            (_canon(inputs), plan.run.name),
        )
        conn.execute(
            "UPDATE sweep_runs SET activity = ? WHERE name = ?", (plan.activity, plan.run.name)
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    if not plan.writes_page:
        removed = None
        if path.is_file():
            path.unlink()
            removed = path
        return Outcome(plan, plan.activity, None, None, draft, removed=removed)
    try:
        letter.write_text_atomic(path, text)
    except OSError as exc:
        raise ReadError(
            f"the read is recorded but its page was not written ({exc}); run it again"
        ) from None
    return Outcome(plan, plan.activity, text, path, draft, queued=queued)


def summary_line(outcome: Outcome) -> str:
    """One line for the command's output: counts and the verdict, never names."""
    plan = outcome.plan
    counts = Counter(f.group for f in plan.eligible)
    parts = ", ".join(f"{group} {counts[group]}" for group in GROUPS)
    return (
        f"read {plan.run.date.isoformat()}: coverage {plan.coverage}; activity {outcome.activity};"
        f" findings on the page: {parts}"
    )
