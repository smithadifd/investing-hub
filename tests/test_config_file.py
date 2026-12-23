"""The one reader of ``config.yaml``. Every file here is made up."""

from __future__ import annotations

import functools
from pathlib import Path

import pytest

from hub import config_file, ic, session_open
from hub.cli import main

BAD = "2026-13-45"  # valid syntax, and no date


def _load(tmp_path: Path, text: str | bytes) -> config_file.ConfigFile:
    path = tmp_path / "config.yaml"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return config_file.load(path)


# --- the three results --------------------------------------------------------------------------


def test_a_good_file_gives_its_data(tmp_path):
    assert _load(tmp_path, "read:\n  days: 3\n") == config_file.ConfigFile({"read": {"days": 3}})
    assert _load(tmp_path, "") == config_file.ConfigFile()


def test_no_file_carries_the_error_of_the_system(tmp_path):
    absent = config_file.load(tmp_path / "absent.yaml")
    assert isinstance(absent.missing, FileNotFoundError)
    folder = config_file.load(tmp_path)
    assert isinstance(folder.missing, IsADirectoryError)
    assert (absent.undecodable, folder.undecodable) == (False, False)


def test_any_other_failure_of_the_read_is_undecodable(tmp_path):
    assert config_file.load(tmp_path / "a\0b") == config_file.ConfigFile(undecodable=True)


@pytest.mark.parametrize(
    "text",
    [
        "note: [",
        "a: 1\n---\nb: 2",
        "note: *nowhere",
        b"note: \xff",
        b"note: \x00",
        "note: " + "[" * 5000,
        "note: " + "[" * 5000 + BAD + "]" * 5000,
        BAD,
        "? [a]\n: 1",
        "note: !foo {a: 1}",
        "a: &x [*x]\nnote: !foo {a: 1}",
    ],
    ids=[
        "syntax",
        "two documents",
        "no such anchor",
        "not UTF-8",
        "nul",
        "deep and open",
        "deep",
        "the whole document",
        "unhashable key",
        "tag on a mapping",
        "a list that holds itself",
    ],
)
def test_without_a_key_to_name_there_is_no_reason(tmp_path, text):
    assert _load(tmp_path, text) == config_file.ConfigFile(undecodable=True)


def test_a_failure_while_looking_for_the_key_gives_no_reason(tmp_path, monkeypatch):
    def broken(_text):
        raise RuntimeError(BAD)

    monkeypatch.setattr(config_file, "_bad_value_key", broken)
    assert _load(tmp_path, f"note: {BAD}") == config_file.ConfigFile(undecodable=True)


# --- the key ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "key"),
    [
        pytest.param(f"note: {BAD}", "note", id="top"),
        pytest.param(f"read:\n  since: {BAD}", "read.since", id="nested"),
        pytest.param(
            f"views:\n  - until: 2026-01-01\n  - {{}}\n  - until: {BAD}",
            "views[2].until",
            id="in a list",
        ),
        pytest.param(f"- 1\n- {BAD}", "[1]", id="a list at the top"),
        pytest.param(f"a:\n  b: {BAD}\nc: {BAD}", "a.b", id="twice"),
        pytest.param(f"note: [{BAD}, {BAD}]", "note[0]", id="twice in a list"),
        pytest.param(f"a: {{b: [1, {BAD}]}}\n{BAD}: 1", "a.b[1]", id="a value before a key"),
        pytest.param(f"note: {'[' * 60}{BAD}{']' * 60}", "note" + "[0]" * 60, id="deep"),
        # The key's own text
        pytest.param(f"{'k' * 60}: {BAD}", "k" * 60, id="60 characters"),
        pytest.param(f"{'k' * 61}: {BAD}", "?", id="61 characters"),
        pytest.param(f'"note-1.x_": {BAD}', "note-1.x_", id="quoted"),
        pytest.param(f"010: {BAD}", "010", id="as written"),
        pytest.param(f"2026-10-01: {BAD}", "2026-10-01", id="a key that is a date"),
        pytest.param(f"a:\n  my key: {BAD}", "a.?", id="a space"),
        pytest.param(f"n\u00f6te: {BAD}", "?", id="not ASCII"),
        pytest.param(f'a:\n  "": {BAD}', "a.?", id="empty"),
        pytest.param(f"!foo name: {BAD}", "?", id="a key that cannot be built"),
        pytest.param(f"{BAD}: 1", "?", id="a bad key"),
        pytest.param(f"read:\n  {BAD}: {{a: {BAD}}}", "read.?", id="a bad key, nested"),
        pytest.param(f"? [1, {BAD}]\n: 1", "?[1]", id="inside a key that is a list"),
        # Other values that cannot be built
        pytest.param("note: !foo 2026-13", "note", id="unknown tag"),
        pytest.param("note: !!int ''", "note", id="IndexError"),
        pytest.param("note: !!bool maybe", "note", id="KeyError"),
        pytest.param("note: !!timestamp soon", "note", id="AttributeError"),
        pytest.param("note: !!map text", "note", id="a scalar tagged as a mapping"),
        pytest.param("note: <<", "note", id="<< as a value"),
        # << and = as keys
        pytest.param(f"a:\n  <<: {{until: {BAD}}}", "a.until", id="merge"),
        pytest.param(f"a:\n  <<: [{{b: 1}}, {{until: {BAD}}}]", "a.until", id="merge of a list"),
        pytest.param(f"<<: {{a: 1}}\nnote: {BAD}", "note", id="after a merge"),
        pytest.param(f"=: 1\nnote: {BAD}", "note", id="after ="),
        pytest.param(f"a:\n  =: {BAD}", "a.?", id="under ="),
        pytest.param(f"a:\n  !!value name: {BAD}", "a.?", id="a key tagged as ="),
        # Anchors
        pytest.param(f"a: &x {{d: {BAD}}}\nb:\n  <<: *x\nc: *x", "a.d", id="an anchor used twice"),
        pytest.param(f"a: &k key\nb:\n  *k : {BAD}", "b.key", id="a key that is an anchor"),
    ],
)
def test_the_reason_names_the_key(tmp_path, text, key):
    found = _load(tmp_path, text)
    assert found == config_file.ConfigFile(undecodable=True, reason=f" (bad value at {key})")
    assert BAD not in repr(found)


@pytest.mark.parametrize(
    "text",
    [
        "a: &x [1, *x]\n",
        "a0: &a0 [1]\n" + "".join(f"a{n}: &a{n} [*a{n - 1}, *a{n - 1}]\n" for n in range(1, 13)),
    ],
    ids=["a list that holds itself", "anchors of anchors"],
)
def test_each_node_is_visited_once(tmp_path, monkeypatch, text):
    real, left = config_file._builds, [100]

    def counted(builder, node):
        left[0] -= 1
        if left[0] < 0:
            raise RuntimeError("too many")
        return real(builder, node)

    monkeypatch.setattr(config_file, "_builds", counted)
    assert _load(tmp_path, f"{text}note: {BAD}").reason == " (bad value at note)"


# --- the commands -------------------------------------------------------------------------------

SENTINEL = "zzvalue"
CONFIG = f"""
note: {BAD}
ic: {{base_url: "http://{SENTINEL}.invalid"}}
read:
  destination: {SENTINEL}@example.com
  send_command: /opt/{SENTINEL}
  alert_noise_count: 7531
pack_pull: {{history_days: 7531}}
session_open: {{stale_days: 7531, pack_warn_hours: 7531}}
other: !foo {SENTINEL}
"""


@pytest.mark.parametrize(
    ("argv", "token", "code", "lines"),
    [
        (["session-open"], ic.TOKEN_ENV, 0, 2),
        (["session-open", "--stale-days", "5"], ic.TOKEN_ENV, 0, 2),
        (["sweep"], None, 0, 1),
        (["ic", "pull"], ic.TOKEN_ENV, 1, 1),
        (["ic", "pull", "--scheduled"], ic.PACK_TOKEN_ENV, 1, 2),
        (["read", "write", "--date", "2026-03-05", "--model", "claude-synthetic"], None, 1, 1),
        (["read", "send", "--date", "2026-03-05"], None, 1, 1),
    ],
    ids=["stale days", "pack warn hours", "sweep", "address", "history", "read", "send"],
)
def test_no_value_of_the_file_reaches_the_output(
    tmp_path, monkeypatch, capsys, argv, token, code, lines
):
    """``lines`` counts the readers the command asks; session-open also asks for the address."""
    monkeypatch.chdir(tmp_path)
    for name in (ic.TOKEN_ENV, ic.PACK_TOKEN_ENV, ic.BASE_URL_ENV):
        monkeypatch.delenv(name, raising=False)
    if token is not None:
        monkeypatch.setenv(token, "ict_SYNTHETIC0")
    roots = {
        "mv_analyst_root": tmp_path / "mv",
        "week_ahead_root": tmp_path / "wa",
        "triage_queue_dir": tmp_path / "tq",
    }
    monkeypatch.setattr(
        session_open, "build_block", functools.partial(session_open.build_block, **roots)
    )
    if argv == ["sweep"]:
        for name, root in roots.items():
            argv = [*argv, f"--{name.replace('_', '-')}", str(root)]
    assert main(["db", "init"]) == 0
    capsys.readouterr()
    Path("config.yaml").write_text(CONFIG, encoding="utf-8")
    assert main(argv) == code
    said = "".join(capsys.readouterr())
    assert said.count("config.yaml") == said.count("(bad value at note)") == lines
    assert [text for text in (BAD, SENTINEL, "7531") if text in said] == []
