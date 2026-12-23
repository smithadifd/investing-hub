"""Observation history and the rules that read it. Every pack here is synthetic."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from hub import ic, store
from hub import observations as obs

G1 = datetime(2026, 3, 2, 14, 0, tzinfo=UTC)
G2 = G1 + timedelta(days=1)
G3 = G2 + timedelta(days=1)
G4 = G3 + timedelta(days=1)


def _z(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _alert(name="Synthetic rung", status="armed", distance="5.00", checked=None, **extra):
    row = {
        "name": name,
        "symbol": "ZZSYN",
        "condition_type": "price_below",
        "threshold_value": "10.00",
        "comparison_period": None,
        "last_checked_value": "10.50",
        "last_checked_at": checked,
        "distance_percent": distance,
        "status": status,
        "last_triggered_at": None,
        "notes": None,
    }
    row.update(extra)
    return row


def _trigger(name="Synthetic order", signal="approaching", **extra):
    row = {
        "name": name,
        "rule": "IF synthetic rung fills",
        "action": "add a starter",
        "tier": None,
        "status": "active",
        "signal": signal,
        "executed_at": None,
    }
    row.update(extra)
    return row


def _zone(tier="Starter", status="above", low="8", high="9"):
    return {"tier": tier, "low": low, "high": high, "status": status, "distance_percent": None}


def _item(symbol="ZZSYN", watchlist="Synthetic list", close="9.50", zones=None, **extra):
    row = {
        "symbol": symbol,
        "watchlist": watchlist,
        "target_price": "12",
        "latest_close": close,
        "percent_to_target": None,
        "entry_zones": [_zone()] if zones is None else zones,
        "thesis": None,
    }
    row.update(extra)
    return row


def _pack(generated: datetime, alerts=(), triggers=(), items=(), fresh=True):
    """A synthetic pack; with ``fresh`` every alert without a stamp is stamped 10 minutes old."""
    stamped = []
    for alert in alerts:
        alert = dict(alert)
        if fresh and alert.get("last_checked_at") is None and "_null" not in alert:
            alert["last_checked_at"] = _z(generated - timedelta(minutes=10))
        alert.pop("_null", None)
        stamped.append(alert)
    return {
        "schema_version": "1.7",
        "advisor_actions_version": "1.6",
        "generated_at": _z(generated),
        "positions": [],
        "active_alerts": stamped,
        "recent_triggers": [],
        "watchlist_targets": list(items),
        "upcoming_events": [],
        "triggers": list(triggers),
        "unsupported_features": [],
    }


@pytest.fixture
def conn(tmp_path):
    connection = store.connect(tmp_path / "hub.db")
    store.migrate(connection)
    yield connection
    connection.close()


def _record(conn, pack, **kwargs):
    return obs.record_generation(conn, pack, **kwargs)


def _changes(conn, *packs):
    result = None
    for pack in packs:
        result = _record(conn, pack)
    return result.comparison


# --- the spec's rules ----------------------------------------------------------------------


def test_first_pack_alone_gives_no_change_only_baselines(conn):
    comparison = _changes(
        conn, _pack(G1, alerts=[_alert()], triggers=[_trigger()], items=[_item()])
    )
    assert comparison.changes == []
    assert comparison.baselines == comparison.items == 3
    assert comparison.before_generated is None


def test_armed_to_approaching_across_two_packs_is_one_change(conn):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed", distance="5.00")]),
        _pack(G2, alerts=[_alert(status="approaching", distance="2.00")]),
    )
    assert len(comparison.changes) == 1
    change = comparison.changes[0]
    assert (change.kind, change.before, change.after) == ("alert", "armed", "approaching")
    assert json.loads(change.item_key) == {"name": "Synthetic rung"}
    assert change.before_generated == obs.generation_key(G1)
    assert change.after_generated == obs.generation_key(G2)
    assert comparison.baselines == 0


def test_a_pack_that_omits_the_alert_gives_no_change(conn):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed")]),
        _pack(G2, alerts=[]),
    )
    assert comparison.changes == [] and comparison.items == 0


def test_an_item_back_after_a_gap_is_a_baseline_not_a_change(conn):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed")]),
        _pack(G2, alerts=[]),
        _pack(G3, alerts=[_alert(status="approaching", distance="1.00")]),
    )
    assert comparison.changes == [] and comparison.baselines == 1


@pytest.mark.parametrize("side", ["before", "after"])
def test_a_null_last_checked_at_yields_no_change(conn, side):
    if side == "before":
        before = _alert(status="armed", _null=True)
        after = _alert(status="approaching", distance="1.00")
    else:
        before = _alert(status="armed")
        after = _alert(status="approaching", distance="1.00", _null=True)
    comparison = _changes(conn, _pack(G1, alerts=[before]), _pack(G2, alerts=[after]))
    assert comparison.changes == [] and comparison.unknown == 1


def test_an_old_last_checked_at_is_unknown_not_a_crossing(conn):
    old = _z(G2 - obs.ALERT_STALE_AFTER - timedelta(minutes=1))
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed")]),
        _pack(G2, alerts=[_alert(status="approaching", distance="1.00", last_checked_at=old)]),
    )
    assert comparison.changes == [] and comparison.unknown == 1


def test_a_last_checked_at_ahead_of_the_pack_is_unknown(conn):
    ahead = _z(G2 + obs.CLOCK_SKEW + timedelta(minutes=1))
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed")]),
        _pack(G2, alerts=[_alert(status="approaching", distance="1.00", last_checked_at=ahead)]),
    )
    assert comparison.changes == [] and comparison.unknown == 1


def test_armed_with_no_distance_is_unknown_not_armed(conn):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed", distance=None)]),
        _pack(G2, alerts=[_alert(status="approaching", distance="1.00")]),
    )
    assert comparison.changes == [] and comparison.unknown == 1


def test_an_unknown_status_value_is_unknown(conn):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed")]),
        _pack(G2, alerts=[_alert(status="Approaching", distance="1.00")]),
    )
    assert comparison.changes == [] and comparison.unknown == 1


def test_a_shared_alert_name_is_ambiguous_and_never_compared(conn):
    first = [_alert(status="armed"), _alert(status="armed", symbol="ZZOTH")]
    second = [_alert(status="approaching", distance="1.00"), _alert(status="armed")]
    comparison = _changes(conn, _pack(G1, alerts=first), _pack(G2, alerts=second))
    assert comparison.changes == []
    assert comparison.ambiguous == 1 and comparison.items == 1
    stored = conn.execute(
        "SELECT ambiguous, definition, state, fields FROM pack_observations WHERE generated_ts = ?",
        (obs.generation_key(G2),),
    ).fetchone()
    assert (stored["ambiguous"], stored["definition"], stored["state"]) == (1, None, None)
    assert json.loads(stored["fields"]) == {"count": 2}


def test_an_ambiguous_previous_key_is_not_compared_either(conn):
    first = [_alert(status="armed"), _alert(status="armed", symbol="ZZOTH")]
    comparison = _changes(
        conn,
        _pack(G1, alerts=first),
        _pack(G2, alerts=[_alert(status="approaching", distance="1.00")]),
    )
    assert comparison.changes == [] and comparison.ambiguous == 1


@pytest.mark.parametrize(
    "edit",
    [
        {"threshold_value": "11.00"},
        {"symbol": "ZZOTH"},
        {"condition_type": "price_above"},
        {"comparison_period": "1d"},
    ],
)
def test_a_changed_alert_definition_is_a_new_baseline(conn, edit):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed")]),
        _pack(G2, alerts=[_alert(status="approaching", distance="1.00", **edit)]),
    )
    assert comparison.changes == [] and comparison.rebaselined == 1


def test_an_equal_threshold_written_differently_is_the_same_definition(conn):
    comparison = _changes(
        conn,
        _pack(G1, alerts=[_alert(status="armed", threshold_value="10.00")]),
        _pack(G2, alerts=[_alert(status="approaching", distance="1.00", threshold_value=10)]),
    )
    assert len(comparison.changes) == 1


def test_the_first_pack_with_ids_rebaselines_once_and_then_compares_by_id(conn):
    named = _pack(G1, alerts=[_alert(status="armed")])
    with_ids = _pack(G2, alerts=[_alert(status="approaching", distance="1.00", id=7)])
    comparison = _changes(conn, named, with_ids)
    assert comparison.changes == [] and comparison.baselines == 1
    later = _pack(G3, alerts=[_alert(status="triggered_recently", distance="0.10", id=7)])
    comparison = _record(conn, later).comparison
    assert len(comparison.changes) == 1
    assert comparison.changes[0].key_scheme == "id"
    assert json.loads(comparison.changes[0].item_key) == "7"


def test_ids_make_shared_names_comparable(conn):
    first = [_alert(status="armed", id=1), _alert(status="armed", id=2)]
    second = [_alert(status="approaching", distance="1.00", id=1), _alert(status="armed", id=2)]
    comparison = _changes(conn, _pack(G1, alerts=first), _pack(G2, alerts=second))
    assert len(comparison.changes) == 1 and comparison.ambiguous == 0


def test_rows_without_a_usable_key_are_counted_not_compared(conn):
    pack = _pack(G1)
    pack["active_alerts"] = [_alert(name=""), "not a row"]
    recorded = _record(conn, pack)
    assert recorded.unkeyed == 2 and recorded.comparison.items == 0


IDENTITIES = [
    (
        "active_alerts",
        _alert(),
        ("alert", "name", '{"name":"Synthetic rung"}'),
        '{"comparison_period":null,"condition_type":"price_below","symbol":"ZZSYN",'
        '"threshold_value":"10"}',
    ),
    (
        "active_alerts",
        _alert(id=7),
        ("alert", "id", '"7"'),
        '{"comparison_period":null,"condition_type":"price_below","symbol":"ZZSYN",'
        '"threshold_value":"10"}',
    ),
    (
        "triggers",
        _trigger(),
        ("trigger", "name", '{"name":"Synthetic order"}'),
        '{"action":"add a starter","rule":"IF synthetic rung fills","status":"active","tier":null}',
    ),
    (
        "watchlist_targets",
        _item(zones=[_zone("B", low="8.0"), _zone("A", high=None)]),
        ("watchlist_item", "name", '{"symbol":"ZZSYN","watchlist":"Synthetic list"}'),
        '{"target_price":"12","zones":[["A","8",null],["B","8","9"]]}',
    ),
    (
        "watchlist_targets",
        _item(id=" x ", entry_zones="odd"),
        ("watchlist_item", "id", '"x"'),
        '{"target_price":"12","zones":null}',
    ),
]


@pytest.mark.parametrize(("section", "row", "key", "definition"), IDENTITIES)
def test_one_rule_gives_the_key_and_the_definition(section, row, key, definition):
    identity = obs.identify(section, row)
    assert (identity.kind, identity.key_scheme, identity.item_key) == key
    assert identity.definition == definition
    ((observed,), unkeyed) = obs.extract({section: [row]}, G1)
    assert (observed.kind, observed.key_scheme, observed.item_key) == key
    assert (observed.definition, observed.ambiguous, unkeyed) == (definition, False, 0)


@pytest.mark.parametrize("section", list(obs.SECTIONS))
@pytest.mark.parametrize("row", ["not a row", {}, {"name": "", "symbol": "ZZSYN"}])
def test_a_row_without_a_usable_key_has_no_identity(section, row):
    assert obs.identify(section, row) is None
    assert obs.extract({section: [row]}, G1) == ([], 1)


# --- playbook triggers ---------------------------------------------------------------------


def test_trigger_approaching_to_hit_is_a_change(conn):
    comparison = _changes(
        conn,
        _pack(G1, triggers=[_trigger(signal="approaching")]),
        _pack(G2, triggers=[_trigger(signal="hit")]),
    )
    assert [(c.kind, c.before, c.after) for c in comparison.changes] == [
        ("trigger", "approaching", "hit")
    ]


@pytest.mark.parametrize("unknown", ["armed", None, "something-new"])
def test_trigger_armed_or_missing_signal_is_unknown(conn, unknown):
    comparison = _changes(
        conn,
        _pack(G1, triggers=[_trigger(signal=unknown)]),
        _pack(G2, triggers=[_trigger(signal="hit")]),
    )
    assert comparison.changes == [] and comparison.unknown == 1


def test_trigger_rule_edit_is_a_new_baseline(conn):
    comparison = _changes(
        conn,
        _pack(G1, triggers=[_trigger(signal="approaching")]),
        _pack(G2, triggers=[_trigger(signal="hit", rule="IF a different rung fills")]),
    )
    assert comparison.changes == [] and comparison.rebaselined == 1


def test_shared_trigger_names_are_ambiguous(conn):
    comparison = _changes(
        conn,
        _pack(G1, triggers=[_trigger(signal="approaching"), _trigger(signal="disarmed")]),
        _pack(G2, triggers=[_trigger(signal="hit"), _trigger(signal="disarmed")]),
    )
    assert comparison.changes == [] and comparison.ambiguous == 1


# --- watchlist items -----------------------------------------------------------------------


def test_zone_status_move_is_one_change_per_zone(conn):
    zones_before = [_zone("Starter", "approaching"), _zone("Full", "above", "6", "7")]
    zones_after = [_zone("Starter", "in_zone"), _zone("Full", "above", "6", "7")]
    comparison = _changes(
        conn,
        _pack(G1, items=[_item(zones=zones_before)]),
        _pack(G2, items=[_item(zones=zones_after)]),
    )
    assert [(c.part, c.before, c.after) for c in comparison.changes] == [
        ("Starter", "approaching", "in_zone")
    ]
    assert json.loads(comparison.changes[0].item_key) == {
        "watchlist": "Synthetic list",
        "symbol": "ZZSYN",
    }


def test_a_missing_latest_close_is_unknown(conn):
    comparison = _changes(
        conn,
        _pack(G1, items=[_item(zones=[_zone(status="approaching")])]),
        _pack(G2, items=[_item(close=None, zones=[_zone(status="in_zone")])]),
    )
    assert comparison.changes == [] and comparison.unknown == 1


def test_an_unknown_zone_status_is_not_a_change(conn):
    comparison = _changes(
        conn,
        _pack(G1, items=[_item(zones=[_zone(status="unknown")])]),
        _pack(G2, items=[_item(zones=[_zone(status="in_zone")])]),
    )
    assert comparison.changes == []


@pytest.mark.parametrize(
    "zones_after,extra",
    [
        ([_zone(status="in_zone", low="7")], {}),
        ([_zone(tier="Renamed", status="in_zone")], {}),
        ([_zone(status="in_zone")], {"target_price": "15"}),
    ],
)
def test_a_changed_zone_or_target_is_a_new_baseline(conn, zones_after, extra):
    comparison = _changes(
        conn,
        _pack(G1, items=[_item(zones=[_zone(status="approaching")])]),
        _pack(G2, items=[_item(zones=zones_after, **extra)]),
    )
    assert comparison.changes == [] and comparison.rebaselined == 1


def test_a_symbol_on_two_watchlists_is_two_keys(conn):
    first = [_item(zones=[_zone(status="above")]), _item(watchlist="Other list")]
    second = [_item(zones=[_zone(status="approaching")]), _item(watchlist="Other list")]
    comparison = _changes(conn, _pack(G1, items=first), _pack(G2, items=second))
    assert len(comparison.changes) == 1 and comparison.ambiguous == 0


def test_a_symbol_twice_on_one_watchlist_is_ambiguous(conn):
    first = [_item(zones=[_zone(status="above")]), _item()]
    second = [_item(zones=[_zone(status="approaching")]), _item()]
    comparison = _changes(conn, _pack(G1, items=first), _pack(G2, items=second))
    assert comparison.changes == [] and comparison.ambiguous == 1


# --- generations: one coherent record per pack ---------------------------------------------


def test_the_same_pack_twice_records_nothing_the_second_time(conn):
    pack = _pack(G1, alerts=[_alert()])
    first = _record(conn, pack)
    second = _record(conn, pack)
    assert first.created and not second.created and second.comparison is None
    assert conn.execute("SELECT COUNT(*) FROM pack_generations").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM pack_observations").fetchone()[0] == 1


def test_the_same_instant_written_differently_is_the_same_generation(conn):
    pack = _pack(G1, alerts=[_alert()])
    _record(conn, pack)
    again = dict(pack, generated_at=G1.isoformat())
    assert not _record(conn, again).created


def test_same_generation_with_different_content_refuses_without_publishing(conn):
    pack = _pack(G1, alerts=[_alert()])
    _record(conn, pack)
    before = [tuple(row) for row in conn.execute("SELECT * FROM pack_observations")]
    wrote = []
    conflict = _pack(G1, alerts=[_alert(status="approaching")])
    with pytest.raises(obs.ObservationError, match="different content; nothing written"):
        _record(conn, conflict, write_cache=lambda: wrote.append(True))
    assert wrote == []
    assert [tuple(row) for row in conn.execute("SELECT * FROM pack_observations")] == before
    assert conn.execute("SELECT pack_sha256 FROM pack_generations").fetchone()[0] == (
        obs.pack_digest(pack)
    )


def test_an_older_pack_is_refused_and_nothing_is_written(conn):
    _record(conn, _pack(G2, alerts=[_alert()]))
    wrote = []
    with pytest.raises(obs.ObservationError, match="older than the newest recorded"):
        _record(conn, _pack(G1, alerts=[_alert()]), write_cache=lambda: wrote.append(1))
    assert wrote == []
    assert conn.execute("SELECT COUNT(*) FROM pack_generations").fetchone()[0] == 1


@pytest.mark.parametrize("generated_at", [None, "", "not a time"])
def test_a_pack_without_a_usable_generated_at_is_refused(conn, generated_at):
    pack = dict(_pack(G1), generated_at=generated_at)
    with pytest.raises(obs.ObservationError, match="no usable generated_at"):
        _record(conn, pack)


def test_a_failed_cache_write_keeps_the_committed_generation_for_recovery(conn):
    def crash():
        raise OSError("disk full")

    pack = _pack(G1, alerts=[_alert()])
    with pytest.raises(OSError):
        _record(conn, pack, write_cache=crash)
    assert conn.execute("SELECT COUNT(*) FROM pack_generations").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM pack_observations").fetchone()[0] == 1
    assert not _record(conn, pack).created


def test_a_crash_between_writes_never_produces_a_change_on_the_next_run(conn):
    _record(conn, _pack(G1, alerts=[_alert(status="armed")]))

    def crash():
        raise OSError("killed between the cache writes")

    second = _pack(G2, alerts=[_alert(status="approaching", distance="1.00")])
    with pytest.raises(OSError):
        _record(conn, second, write_cache=crash)
    rerun = _record(conn, second)
    assert rerun.comparison is None  # already committed before publication failed
    assert _record(conn, second).comparison is None  # and never again


def test_a_concurrent_writer_waits_and_then_records_nothing_new(tmp_path):
    db = tmp_path / "hub.db"
    first = store.connect(db)
    store.migrate(first)
    second = sqlite3.connect(db, isolation_level=None, timeout=0.05)
    second.row_factory = sqlite3.Row
    second.execute("PRAGMA foreign_keys = ON")
    pack = _pack(G1, alerts=[_alert()])
    raced = []

    def race():
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            obs.record_generation(second, pack)
        raced.append(True)

    assert obs.record_generation(first, pack, write_cache=race).created
    assert raced == [True]
    assert not obs.record_generation(second, pack).created
    assert first.execute("SELECT COUNT(*) FROM pack_generations").fetchone()[0] == 1
    first.close()
    second.close()


def test_an_older_publisher_cannot_overwrite_a_newer_concurrent_generation(tmp_path):
    db = tmp_path / "hub.db"
    first = store.connect(db)
    store.migrate(first)
    second = store.connect(db)
    cache = tmp_path / "cache"
    old_pack = _pack(G1, alerts=[_alert()])
    new_pack = _pack(G2, alerts=[_alert(status="approaching")])

    class CommitHook:
        fired = False

        def execute(self, sql, *args):
            result = first.execute(sql, *args)
            if sql == "COMMIT" and not self.fired:
                self.fired = True
                _record(second, new_pack, write_cache=lambda: ic.store_cached_pack(new_pack, cache))
            return result

        def __getattr__(self, name):
            return getattr(first, name)

    with pytest.raises(
        obs.ObservationError, match="newer generation was recorded; cache not published"
    ):
        _record(CommitHook(), old_pack, write_cache=lambda: ic.store_cached_pack(old_pack, cache))
    assert json.loads((cache / ic.PACK_FILE).read_text()) == new_pack
    assert obs.has_generation(first, new_pack)
    assert not obs.has_generation(first, old_pack)
    first.close()
    second.close()


def test_history_keeps_the_configured_days_and_drops_older_observations(conn):
    _record(conn, _pack(G1, alerts=[_alert()]))
    _record(conn, _pack(G2, alerts=[_alert()]))
    recorded = _record(conn, _pack(G1 + timedelta(days=3), alerts=[_alert()]), history_days=2)
    assert recorded.pruned == 1
    kept = [r[0] for r in conn.execute("SELECT generated_ts FROM pack_generations ORDER BY 1")]
    assert kept == [obs.generation_key(G2), obs.generation_key(G1 + timedelta(days=3))]
    orphans = conn.execute(
        "SELECT COUNT(*) FROM pack_observations WHERE generated_ts = ?",
        (obs.generation_key(G1),),
    ).fetchone()[0]
    assert orphans == 0


def test_default_history_is_sixty_days(conn):
    _record(conn, _pack(G1, alerts=[_alert()]))
    assert _record(conn, _pack(G1 + timedelta(days=60), alerts=[_alert()])).pruned == 0
    assert _record(conn, _pack(G1 + timedelta(days=60, seconds=1))).pruned == 1


def test_history_days_cannot_overflow_the_timestamp_range(conn):
    recorded = _record(conn, _pack(G1), history_days=999999)
    assert recorded.created and recorded.pruned == 0


def test_history_days_above_the_cap_is_refused_before_publication(conn):
    with pytest.raises(obs.ObservationError, match="history_days must be between 1 and 999999"):
        _record(conn, _pack(G1), history_days=10**100)
    assert conn.execute("SELECT COUNT(*) FROM pack_generations").fetchone()[0] == 0


def test_observations_keep_the_identity_and_freshness_fields(conn):
    checked = _z(G1 - timedelta(minutes=10))
    _record(conn, _pack(G1, alerts=[_alert(last_checked_at=checked)], items=[_item()]))
    rows = {
        r["kind"]: r
        for r in conn.execute("SELECT kind, definition, state, fields FROM pack_observations")
    }
    alert = rows["alert"]
    assert json.loads(alert["definition"]) == {
        "symbol": "ZZSYN",
        "condition_type": "price_below",
        "threshold_value": "10",
        "comparison_period": None,
    }
    assert json.loads(alert["fields"])["last_checked_at"] == checked
    assert json.loads(alert["state"]) == "armed"
    item = rows["watchlist_item"]
    assert json.loads(item["definition"]) == {
        "target_price": "12",
        "zones": [["Starter", "8", "9"]],
    }
    assert json.loads(item["fields"])["latest_close"] == "9.5"


def test_read_changes_compares_any_two_stored_generations(conn):
    _record(conn, _pack(G1, alerts=[_alert(status="armed")]))
    _record(conn, _pack(G2, alerts=[_alert(status="armed")]))
    _record(conn, _pack(G3, alerts=[_alert(status="approaching", distance="1.00")]))
    assert len(obs.read_changes(conn, obs.generation_key(G3)).changes) == 1
    direct = obs.read_changes(conn, obs.generation_key(G2), obs.generation_key(G1))
    assert direct.changes == [] and direct.unchanged == 1


# --- config --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected,warns",
    [
        (None, 60, False),
        ("pack_pull:\n  history_days: 14\n", 14, False),
        ("pack_pull:\n  history_days: 0\n", 60, True),
        ("pack_pull:\n  history_days: true\n", 60, True),
        ("pack_pull:\n  history_days: '30'\n", 60, True),
        ("other: 1\n", 60, False),
    ],
)
def test_history_days_setting(tmp_path, text, expected, warns):
    path = tmp_path / "config.yaml"
    if text is not None:
        path.write_text(text)
    value, warning = obs.resolve_history_days(path)
    assert value == expected and bool(warning) is warns


def test_undecodable_config_uses_the_default_with_a_warning(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(b"\xff\xfe\x00bad")
    value, warning = obs.resolve_history_days(path)
    assert value == 60 and "cannot be decoded" in warning


@pytest.mark.parametrize(
    ("text", "reason"),
    [("note: 2026-13-45\n", " (bad value at note)"), ("note: [\n", "")],
    ids=["bad value", "syntax"],
)
def test_the_warning_for_a_config_that_cannot_be_decoded(tmp_path, text, reason):
    path = tmp_path / "config.yaml"
    path.write_text(text)
    assert obs.resolve_history_days(path) == (
        60,
        f"{path} cannot be decoded{reason}; using pack_pull.history_days 60",
    )


def test_summary_line_carries_counts_only(conn):
    _record(conn, _pack(G1, alerts=[_alert(status="armed")]))
    pack = _pack(G2, alerts=[_alert(status="approaching", distance="1.00")])
    recorded = _record(conn, pack)
    line = obs.summary(recorded)
    assert line.startswith("observations: 1 items, 1 changes")
    assert "Synthetic" not in line and "ZZSYN" not in line
    assert "already recorded" in obs.summary(_record(conn, pack))
