"""The two sources as whole items, the alias table and the counting command. Synthetic data only."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

import hub.dry_run
from hub import model_call
from hub.cli import main
from hub.dry_run import count
from hub.dry_run.aliases import Alias, AliasError, load_aliases, parse_aliases
from hub.producers import mv_analyst_candidates, week_ahead_candidates
from hub.producers.common import (
    ROW_ENDED,
    ROW_OPEN,
    ROW_UNCLEAR,
    Candidate,
    SourceUnreadable,
    candidate_evidence,
    candidate_evidence_identity,
)
from hub.producers.mv_analyst import read_episodes
from hub.producers.week_ahead import read_call_rows

FIXTURES = Path(__file__).parent / "fixtures" / "producers"
ON = date(2026, 3, 1)
MODEL = "claude-test-model"
HEADER = (
    "# Ledger\n\n"
    "| Made | Call (with threshold) | Resolves by | Status | Resolution |\n"
    "|------|------|------|------|------|\n"
)
LONG_CALL = "Buy XYZ below 40, " + "a synthetic tail that runs on and on " * 6 + "to the end"


def ledger(tmp_path: Path, *rows: str, header: str = HEADER) -> Path:
    root = tmp_path / "week-ahead"
    (root / "ledger").mkdir(parents=True, exist_ok=True)
    (root / "ledger" / "calls.md").write_text(header + "\n".join(rows) + "\n", encoding="utf-8")
    return root


def episode(
    root: Path,
    body: str,
    *,
    number: int = 901,
    day: str | None = "2026-02-20",
    spoken: str | None = None,
    spoken_number: int | None = None,
) -> Path:
    base = f"2026-02-20-mv{number}-guest"
    (root / "analysis").mkdir(parents=True, exist_ok=True)
    (root / "transcripts").mkdir(exist_ok=True)
    dated = f"date: {day}\n" if day is not None else ""
    (root / "analysis" / f"{base}-analysis.md").write_text(
        f"---\nepisode: {number}\n{dated}---\n\n{body}\n", encoding="utf-8"
    )
    if spoken is not None:
        (root / "transcripts" / f"{base}.md").write_text(
            f"---\nepisode: {spoken_number or number}\n{dated}---\n\n{spoken}\n", encoding="utf-8"
        )
    return root


# --- The sweep's candidates stay as they are ---


def test_week_ahead_candidates_are_unchanged(tmp_path):
    root = ledger(
        tmp_path,
        f"| 2026-02-10 | {LONG_CALL} | 2026-03-30 | open | |",
        "| 2026-02-11 | Settled call | 2026-02-20 | hit | done |",
        "| 2026-02-12 | Call of another status | later | watching | |",
    )
    path = str((root / "ledger" / "calls.md").resolve())
    expected = [
        Candidate(
            producer="week-ahead",
            kind="open_call",
            summary=LONG_CALL[:117] + "...",
            source_path=path,
            as_of="2026-02-10T00:00:00Z",
            source_id=f"2026-02-10 {LONG_CALL}",
            deadline="2026-03-30",
        ),
        Candidate(
            producer="week-ahead",
            kind="open_call",
            summary="Call of another status",
            source_path=path,
            as_of="2026-02-12T00:00:00Z",
            source_id="2026-02-12 Call of another status",
        ),
    ]
    found = week_ahead_candidates(root).candidates
    assert found == expected
    assert candidate_evidence(found[0]) == {
        "producer": "week-ahead",
        "kind": "open_call",
        "summary": LONG_CALL[:117] + "...",
        "source_path": path,
        "as_of": "2026-02-10T00:00:00Z",
        "deadline": "2026-03-30",
    }
    assert [candidate_evidence_identity(c) for c in found] == [
        candidate_evidence_identity(c) for c in expected
    ]


def test_an_undated_analysis_still_falls_back_for_the_sweep_only(tmp_path):
    root = tmp_path / "mv"
    shutil.copytree(FIXTURES / "mv-analyst", root)
    path = root / "analysis" / "2026-01-15-mv901-a-analysis.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("date: 2026-01-15\n", ""), encoding="utf-8")
    os.utime(path, (1_770_000_000, 1_770_000_000))  # 2026-02-02T02:40:00Z
    (themes,) = [
        c
        for c in mv_analyst_candidates(root).candidates
        if c.kind == "episode_themes" and c.source_id == "mv901"
    ]
    assert themes.as_of == "2026-02-02T02:40:00Z"
    assert themes.summary == "MV901 themes: inflation-path, long-end-yields"
    items = {item.item_id: item for item in read_episodes(root)}
    assert items["mv901"].written is None
    assert items["mv902"].written == date(2026, 1, 22)


# --- The weekly ledger ---


def test_a_row_hands_over_the_whole_call_and_its_made_date(tmp_path):
    root = ledger(tmp_path, f"| 2026-02-10 | {LONG_CALL} | 2026-03-30 | open | |")
    (item,) = read_call_rows(root, ON)
    assert item.text == LONG_CALL
    assert item.written == date(2026, 2, 10)
    assert item.problem is None


@pytest.mark.parametrize(
    ("resolves", "status", "state"),
    [
        ("2026-03-30", "open", ROW_OPEN),
        ("2026-03-01", "Open", ROW_OPEN),  # the date itself has not passed
        ("2026-02-28", "open", ROW_ENDED),
        ("", "open", ROW_OPEN),
        ("—", "open", ROW_OPEN),
        ("late spring", "open", ROW_UNCLEAR),
        ("2026-03-30", "hit", ROW_ENDED),
        ("2026-03-30", "miss", ROW_ENDED),
        ("2026-03-30", "mixed", ROW_ENDED),
        ("2026-03-30", "not-triggered", ROW_ENDED),
        ("2026-02-28", "watching", ROW_UNCLEAR),
        ("2026-03-30", "", ROW_UNCLEAR),
        ("2026-03-30", "**open**", ROW_UNCLEAR),
    ],
)
def test_what_a_row_is_on_the_day(tmp_path, resolves, status, state):
    root = ledger(tmp_path, f"| 2026-02-10 | Buy XYZ below 40 | {resolves} | {status} | |")
    (item,) = read_call_rows(root, ON)
    assert item.state == state


def test_an_escaped_pipe_is_part_of_the_cell_and_a_bare_one_makes_the_row_unclear(tmp_path):
    root = ledger(
        tmp_path,
        r"| 2026-02-10 | Buy XYZ \| below 40 | 2026-03-30 | open | |",
        "| 2026-02-11 | Buy XYZ | below 40 | 2026-03-30 | open | |",
    )
    escaped, bare = read_call_rows(root, ON)
    assert (escaped.text, escaped.state) == ("Buy XYZ | below 40", ROW_OPEN)
    assert bare.state == ROW_UNCLEAR


def test_a_row_without_a_made_date_has_no_date(tmp_path):
    root = ledger(tmp_path, "| soon | Buy XYZ below 40 | 2026-03-30 | open | |")
    (item,) = read_call_rows(root, ON)
    assert item.written is None


def test_a_ledger_that_cannot_be_read_is_said_out_loud(tmp_path):
    with pytest.raises(SourceUnreadable, match="not readable"):
        read_call_rows(tmp_path / "none", ON)
    with pytest.raises(SourceUnreadable, match="no calls table"):
        read_call_rows(ledger(tmp_path, header="# Ledger\n"), ON)
    swapped = HEADER.replace("| Resolves by | Status |", "| Status | Resolves by |")
    with pytest.raises(SourceUnreadable, match="other columns"):
        read_call_rows(ledger(tmp_path, header=swapped), ON)
    path = tmp_path / "week-ahead" / "ledger" / "calls.md"
    path.write_bytes(HEADER.encode() + b"| 2026-02-10 | \xff | | open | |\n")
    with pytest.raises(SourceUnreadable, match="not readable"):
        read_call_rows(tmp_path / "week-ahead", ON)


# --- The podcasts ---


def test_an_episode_comes_with_its_own_transcript(tmp_path):
    root = episode(tmp_path / "mv", "## Levels\n\nBuy XYZ below 40.", spoken="We buy XYZ below 40.")
    (root / "transcripts" / "latest.md").write_text(
        "---\nepisode: 901\n---\n\nA copy.\n", encoding="utf-8"
    )
    (item,) = read_episodes(root)
    assert item.item_id == "mv901"
    assert item.written == date(2026, 2, 20)
    assert item.text.strip() == "## Levels\n\nBuy XYZ below 40."
    assert item.transcript.strip() == "We buy XYZ below 40."


@pytest.mark.parametrize("spoken_number", [None, 902])
def test_a_missing_or_foreign_transcript_is_none(tmp_path, spoken_number):
    spoken = None if spoken_number is None else "We buy XYZ below 40."
    root = episode(tmp_path / "mv", "Text.", spoken=spoken, spoken_number=spoken_number)
    (root / "transcripts" / "latest.md").write_text(
        "---\nepisode: 901\n---\n\nWe buy XYZ below 40.\n", encoding="utf-8"
    )
    (item,) = read_episodes(root)
    assert item.transcript is None


def test_an_analysis_that_cannot_be_trusted_carries_its_problem(tmp_path):
    root = episode(tmp_path / "mv", "Text.")
    path = root / "analysis" / "2026-02-20-mv901-guest-analysis.md"
    path.write_text(path.read_text(encoding="utf-8").replace("901", "777"), encoding="utf-8")
    (item,) = read_episodes(root)
    assert "does not name" in item.problem
    path.write_bytes(b"---\nepisode: 901\n---\n\xff")
    (item,) = read_episodes(root)
    assert item.problem == "analysis not readable"
    with pytest.raises(SourceUnreadable, match="no analysis folder"):
        read_episodes(tmp_path / "none")


# --- The alias table ---


def entry(**changes) -> dict:
    return {"name": "Example Mining", "symbol": "XYZ", "carries_over": True, **changes}


def test_the_alias_table_is_read_from_its_file(tmp_path):
    path = tmp_path / "aliases.yaml"
    path.write_text(
        "aliases:\n  - name: Example Mining\n    symbol: XYZ\n    carries_over: true\n",
        encoding="utf-8",
    )
    assert load_aliases(path) == (Alias("Example Mining", "XYZ", True),)


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([], "one key"),
        ({"aliases": [], "other": 1}, "one key"),
        ({"aliases": "x"}, "must be a list"),
        ({"aliases": [{"name": "Example", "symbol": "XYZ"}]}, "exactly"),
        ({"aliases": [entry(note="x")]}, "exactly"),
        ({"aliases": [entry(symbol=True)]}, "must be text"),
        ({"aliases": [entry(carries_over="yes")]}, "true or false"),
        ({"aliases": [entry(name="  ")]}, "start and end"),
        ({"aliases": [entry(symbol="xyz")]}, "not a symbol"),
        ({"aliases": [entry(), entry(name="example  mining", symbol="ABC")]}, "listed twice"),
        ({"aliases": [entry(name="Gold", symbol="XYZ")]}, "never carries over"),
    ],
)
def test_a_malformed_alias_table_is_refused(document, message):
    with pytest.raises(AliasError, match=message):
        parse_aliases(document)


def test_a_commodity_may_name_a_fund_without_carrying_over_and_its_own_future_with():
    kept = [
        entry(name="Gold", symbol="XYZ", carries_over=False),
        entry(name="Silver", symbol="SI=F"),
    ]
    assert len(parse_aliases({"aliases": kept})) == 2


def test_an_alias_table_that_is_missing_or_not_yaml_is_refused(tmp_path):
    with pytest.raises(AliasError, match="not readable"):
        load_aliases(tmp_path / "none.yaml")
    path = tmp_path / "aliases.yaml"
    path.write_text("aliases: [", encoding="utf-8")
    with pytest.raises(AliasError, match="not valid YAML"):
        load_aliases(path)


# --- The count ---


def answer(*passages: dict) -> str:
    return json.dumps({"passages": list(passages)})


def proposal(quote: str, **changes) -> dict:
    return {"quote": quote, "symbol": "XYZ", "kind": "price", "side": "buy", **changes}


def stand_in(prompt: str, model: str) -> str:
    """Proposes the source text's own first line; no model runs."""
    source = prompt.split("<<<SOURCE TEXT STARTS>>>\n")[-1].split("\n<<<SOURCE TEXT ENDS>>>")[0]
    return answer(proposal(source.strip().splitlines()[-1]))


@pytest.fixture
def sources(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = ledger(
        tmp_path,
        "| 2026-02-10 | Buy XYZ below 40 | 2026-02-20 | hit | done |",
        "| 2026-02-28 | Buy XYZ below 41 | 2026-03-20 | open | |",
        "| 2026-02-27 | Buy XYZ only below 42 | 2026-03-20 | open | |",
        "| 2026-02-26 | Buy XYZ below 43 | 2026-03-20 | watching | |",
        "| 2026-01-15 | Buy XYZ below 44 | 2026-01-20 | miss | |",
        "| 2025-01-15 | Buy XYZ below 45 | 2025-01-20 | miss | |",
        "| 2026-03-02 | Buy XYZ below 46 | 2026-03-20 | open | |",
        "| soon | Buy XYZ below 47 | 2026-03-20 | open | |",
    )
    podcasts = episode(tmp_path / "mv", "Buy XYZ below 40.", spoken="We buy XYZ below 40.")
    return {"week_ahead_root": root, "mv_analyst_root": podcasts}


def tally(report: count.Report, source: str, first: date | None) -> count.Tally:
    (found,) = [t for t in report.tallies if (t.source, t.first) == (source, first)]
    return found


def test_the_count_is_per_source_and_28_days_and_includes_ended_rows(sources):
    asked = []

    def ask(prompt, model):
        asked.append(model)
        return stand_in(prompt, model)

    report = count.run_count(on=ON, periods=2, model=MODEL, ask=ask, **sources)
    latest = tally(report, "week-ahead", date(2026, 2, 2))
    assert latest.last == ON
    assert latest.outcomes == {"read": 3, "cannot-tell: status-unclear": 1}
    assert (latest.proposed, latest.matched) == (3, 2)
    assert latest.refused == {"refused-word": 1}
    assert (len(latest.distinct), latest.source_items) == (2, 2)
    earlier = tally(report, "week-ahead", date(2026, 1, 5))
    assert earlier.last == date(2026, 2, 1)
    assert earlier.matched == 1
    assert tally(report, "week-ahead", None).outcomes == {"cannot-tell: no-date": 1}
    assert tally(report, "mv-analyst", date(2026, 2, 2)).matched == 1
    assert report.outside == {"week-ahead": 2}
    assert report.problems == ()
    assert asked == [MODEL] * 5  # not for the unclear, undated and outside rows


def test_a_statement_counts_once_however_many_passages_say_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = episode(
        tmp_path / "mv",
        "Buy XYZ below 40.\n\nWe buy XYZ under 40.",
        spoken="We buy XYZ below 40.",
    )

    def ask(prompt, model):
        return answer(proposal("Buy XYZ below 40."), proposal("We buy XYZ under 40."))

    report = count.run_count(
        on=ON, periods=1, model=MODEL, ask=ask, mv_analyst_root=root, week_ahead_root=tmp_path
    )
    found = tally(report, "mv-analyst", date(2026, 2, 2))
    assert (found.matched, len(found.distinct), found.source_items) == (2, 1, 1)


def test_the_printed_count_holds_no_instrument_level_or_text(sources):
    text = count.render(count.run_count(on=ON, periods=2, model=MODEL, ask=stand_in, **sources))
    assert "distinct statements: 2 from 2 source items" in text
    assert "INCOMPLETE" not in text
    for secret in ("XYZ", "Buy", "below", "mv901"):
        assert secret not in text


def test_a_source_that_is_missing_makes_the_count_incomplete(sources, tmp_path):
    sources["mv_analyst_root"] = tmp_path / "none"
    report = count.run_count(on=ON, periods=1, model=MODEL, ask=stand_in, **sources)
    assert report.problems == ("not read: mv-analyst: no analysis folder",)
    assert "INCOMPLETE" in count.render(report)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"model": "other-model"}, "must name a Claude model"),
        ({"periods": 0}, "--periods"),
        ({"aliases_path": Path("none.yaml")}, "not readable"),
    ],
)
def test_the_count_refuses_before_any_call(sources, changes, message):
    def ask(prompt, model):
        raise AssertionError("called")

    options = {"on": ON, "periods": 1, "model": MODEL, **sources, **changes}
    with pytest.raises(ValueError, match=message):
        count.run_count(ask=ask, **options)


def test_the_command_goes_through_the_one_model_call(sources, monkeypatch, capsys):
    calls = []

    def call(prompt, model, *, timeout):
        calls.append((model, timeout))
        return subprocess.CompletedProcess([], 0, stand_in(prompt, model).encode(), b"")

    monkeypatch.setattr(model_call, "call_model", call)
    argv = ["dry-run", "count", "--model", MODEL, "--date", "2026-03-01", "--periods", "1"]
    argv += ["--week-ahead-root", str(sources["week_ahead_root"])]
    argv += ["--mv-analyst-root", str(sources["mv_analyst_root"])]
    before = sorted(Path.cwd().rglob("*"))
    assert main(argv) == 0
    assert "no alias table" in capsys.readouterr().out
    assert calls == [(MODEL, 300.0)] * 4
    assert sorted(Path.cwd().rglob("*")) == before  # it writes nothing

    monkeypatch.setattr(
        model_call,
        "call_model",
        lambda *a, **k: subprocess.CompletedProcess([], 1, b"", b"synthetic failure"),
    )
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert "INCOMPLETE" in captured.out
    assert "model-exit (exit 1)" in captured.err
    assert "synthetic failure" not in captured.err


def test_the_command_refuses_another_model_and_a_bad_date(capsys):
    assert main(["dry-run", "count", "--model", "other"]) == 1
    assert main(["dry-run", "count", "--model", MODEL, "--date", "soon"]) == 1
    assert "invalid --date" in capsys.readouterr().err


def test_the_dry_run_has_no_way_to_the_app_or_the_store():
    banned = {"ic", "ic_writes", "ic_cli", "store", "observations", "sqlite3", "urllib"}
    package = Path(hub.dry_run.__file__).parent
    for path in sorted(package.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
            parts = {part for name in names for part in name.split(".")}
            assert not parts & banned, path.name


# --- Nothing but numbers and fixed reasons is printed ---

SECRETS = ("sk-invented-key-123", "someone@example.invalid", "/home/invented-person")
SECRET_TEXT = " ".join(SECRETS)


def count_argv(sources, *extra: str) -> list[str]:
    argv = ["dry-run", "count", "--model", MODEL, "--date", "2026-03-01", "--periods", "1"]
    argv += ["--week-ahead-root", str(sources["week_ahead_root"])]
    argv += ["--mv-analyst-root", str(sources["mv_analyst_root"])]
    return [*argv, *extra]


def run_and_check(argv: list[str], capsys, *hidden: str) -> str:
    """Exit 1 with INCOMPLETE and none of the secrets anywhere; returns stderr."""
    assert main(argv) == 1
    captured = capsys.readouterr()
    everything = captured.out + captured.err
    assert "INCOMPLETE" in everything
    for secret in (*SECRETS, "invented-person", *hidden):
        assert secret not in everything
    return captured.err


@pytest.mark.parametrize(
    ("result", "line"),
    [
        (subprocess.CompletedProcess([], 2, b"", SECRET_TEXT.encode()), "model-exit (exit 2)"),
        (
            FileNotFoundError(f"command not found: {SECRET_TEXT!r}"),
            "model-not-found (the model command was not found)",
        ),
        (
            PermissionError(13, "denied", SECRET_TEXT),
            "model-cannot-start (the model command could not be started)",
        ),
        (
            subprocess.CompletedProcess([], 0, SECRET_TEXT.encode(), b""),
            "model-bad-answer (not one JSON object)",
        ),
        (RuntimeError(SECRET_TEXT), "source-unreadable (the item stopped on an unexpected error)"),
    ],
)
def test_a_failing_model_command_leaks_nothing(sources, monkeypatch, capsys, result, line):
    def call(*_args, **_kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(model_call, "call_model", call)
    assert line in run_and_check(count_argv(sources), capsys)


def test_an_unreadable_source_leaks_nothing(sources, monkeypatch, capsys, tmp_path):
    def call(prompt, model, *, timeout):
        return subprocess.CompletedProcess([], 0, b'{"passages": []}', b"")

    monkeypatch.setattr(model_call, "call_model", call)
    hidden = tmp_path / "invented-person"
    (hidden / "ledger" / "calls.md").mkdir(parents=True)
    sources = {"week_ahead_root": hidden, "mv_analyst_root": hidden}
    err = run_and_check(count_argv(sources), capsys, "calls.md")
    assert "not read: week-ahead: the calls ledger is not readable" in err
    assert "not read: mv-analyst: no analysis folder" in err


@pytest.mark.parametrize(
    ("table", "reason"),
    [
        (None, "alias table not readable"),
        (f"aliases: ['{SECRET_TEXT}", "alias table is not valid YAML in UTF-8"),
        ("aliases: 2026-13-45", "alias table is not valid YAML in UTF-8"),
        (f"aliases:\n  - name: '{SECRET_TEXT}'\n", "alias 1 must have exactly"),
    ],
)
def test_a_broken_alias_file_leaks_nothing(sources, capsys, tmp_path, table, reason):
    path = tmp_path / "invented-person-aliases.yaml"
    if table is not None:
        path.write_text(table, encoding="utf-8")
    err = run_and_check(count_argv(sources, "--aliases", str(path)), capsys, "13-45", "month")
    assert reason in err


@pytest.mark.parametrize(
    ("raised", "line"),
    [
        (RuntimeError(SECRET_TEXT), "stopped on an unexpected error"),
        (ValueError(SECRET_TEXT), "stopped on an unexpected error"),
        (KeyboardInterrupt(), "interrupted"),
    ],
)
def test_the_last_handler_leaks_nothing(sources, monkeypatch, capsys, raised, line):
    def fail(**_kwargs):
        raise raised

    monkeypatch.setattr(count, "run_count", fail)
    try:
        err = run_and_check(count_argv(sources), capsys)
    except KeyboardInterrupt:
        pytest.fail("the interrupt went through")
    assert line in err


def test_a_source_that_fails_in_another_way_leaks_nothing(sources, monkeypatch, capsys):
    def call(prompt, model, *, timeout):
        return subprocess.CompletedProcess([], 0, b'{"passages": []}', b"")

    def fail(root):
        raise RuntimeError(SECRET_TEXT)

    monkeypatch.setattr(model_call, "call_model", call)
    monkeypatch.setattr(count, "read_episodes", fail)
    err = run_and_check(count_argv(sources), capsys)
    assert "not read: mv-analyst: the source stopped on an unexpected error" in err


def test_a_refused_argument_is_not_echoed(capsys):
    assert main(["dry-run", "count", "--model", SECRET_TEXT]) == 1
    assert main(["dry-run", "count", "--model", MODEL, "--date", SECRET_TEXT]) == 1
    captured = capsys.readouterr()
    for secret in SECRETS:
        assert secret not in captured.out + captured.err


# --- One bad item, one twice-written key ---


def test_deeply_nested_bullets_cost_their_own_item_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    nested = "\n".join(f"{' ' * level}- Words" for level in range(5000))
    root = episode(tmp_path / "mv", nested, spoken="Words.")
    episode(root, "Buy XYZ below 40.", number=902, spoken="We buy XYZ below 40.")
    asked = []

    def ask(prompt, model):
        asked.append(model)
        return answer(proposal("Buy XYZ below 40."))

    report = count.run_count(
        on=ON,
        periods=1,
        model=MODEL,
        ask=ask,
        mv_analyst_root=root,
        week_ahead_root=ledger(tmp_path),
    )
    found = tally(report, "mv-analyst", date(2026, 2, 2))
    assert found.outcomes == {"read": 1, "not-read: source-unreadable": 1}
    assert (found.matched, len(asked)) == (1, 1)
    assert report.problems == (
        "mv-analyst: 1 item(s) not read: source-unreadable (bullets nested too deep)",
    )


@pytest.mark.parametrize(
    "table",
    [
        "aliases:\n  - name: One\n    name: Two\n    symbol: XYZ\n    carries_over: true\n",
        "aliases: []\naliases: []\n",
    ],
)
def test_a_key_written_twice_in_the_alias_table_is_refused(tmp_path, table):
    path = tmp_path / "aliases.yaml"
    path.write_text(table, encoding="utf-8")
    with pytest.raises(AliasError, match="written twice"):
        load_aliases(path)


def test_an_analysis_with_unknown_markup_costs_its_own_item_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    good = "Buy XYZ below 40."
    root = episode(tmp_path / "mv", f"<details>\n\n{good}\n\n</details>", spoken=f"We {good}")
    episode(root, good, number=902, spoken="We buy XYZ below 40.")
    asked = []

    def ask(prompt, model):
        asked.append(model)
        return answer(proposal(good))

    report = count.run_count(
        on=ON,
        periods=1,
        model=MODEL,
        ask=ask,
        mv_analyst_root=root,
        week_ahead_root=ledger(tmp_path),
    )
    found = tally(report, "mv-analyst", date(2026, 2, 2))
    assert found.outcomes == {"read": 1, "not-read: source-unreadable": 1}
    assert (found.matched, len(asked)) == (1, 1)
    assert report.problems == (
        "mv-analyst: 1 item(s) not read: source-unreadable (markup this reading does not know)",
    )
    assert "INCOMPLETE" in count.render(report)
