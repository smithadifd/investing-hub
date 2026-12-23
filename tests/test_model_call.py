"""The one model call: every limit is on it, and nothing else in the package starts a model.

The ``claude`` here is a stand-in on ``PATH`` that records what it was given. No model is called.
"""

from __future__ import annotations

import ast
import shlex
from collections import Counter
from pathlib import Path

import pytest

from hub import letter, model_call, pulse, read

MODEL = "claude-test-model"
PACKAGE = Path(model_call.__file__).parent

# Written out here on purpose: a limit dropped from the module, or a tool allowed, is a mismatch.
EXPECTED_ARGV = [
    "-p",
    "--model",
    MODEL,
    "--tools",
    "",
    "--disallowedTools",
    "*",
    "--strict-mcp-config",
    "--restricted",
    "--safe-mode",
    "--disable-slash-commands",
    "--no-chrome",
    "--permission-mode",
    "dontAsk",
    "--no-session-persistence",
]
SIGN_IN = {
    "CLAUDE_CONFIG_DIR": "/synthetic/config",
    "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-oauth",
    "ANTHROPIC_API_KEY": "synthetic-key",
}
WITHHELD = ("IC_API_TOKEN", "IC_PACK_TOKEN", "MASSIVE_API_KEY", "SYNTHETIC_UNLISTED")
# Variables the stand-in's shell or the platform adds by itself.
SET_BY_THE_PLATFORM = {"PWD", "OLDPWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING"}

# A shell script, so that it starts in the reduced environment whatever built this Python.
STUB = """#!/bin/sh
call=$(mktemp -d {records}/call.XXXXXX)
printf '%s\\0' "$@" > "$call/argv"
env -0 > "$call/env"
pwd -P > "$call/cwd"
ls -A > "$call/files"
cat > "$call/stdin"
printf '%s\\n' {stderr} >&2
echo drafted
exit {code}
"""


def _read_call(call: Path) -> dict:
    def text(name: str) -> str:
        return (call / name).read_text(encoding="utf-8")

    return {
        "argv": text("argv").split("\0")[:-1],
        "env": dict(item.split("=", 1) for item in text("env").split("\0") if item),
        "cwd": text("cwd").rstrip("\n"),
        "files": text("files").split(),
        "stdin": text("stdin"),
    }


@pytest.fixture
def instance(tmp_path, monkeypatch):
    """A working directory with the project files a session there would load."""
    path = tmp_path / "instance"
    (path / ".claude").mkdir(parents=True)
    (path / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (path / "CLAUDE.md").write_text("synthetic instructions", encoding="utf-8")
    (path / ".mcp.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """Put a recording ``claude`` first on PATH; returns a function that reads its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    records = tmp_path / "calls"
    records.mkdir()

    def install(*, code: int = 0, stderr: str = ""):
        script = bin_dir / "claude"
        script.write_text(
            STUB.format(records=shlex.quote(str(records)), stderr=shlex.quote(stderr), code=code),
            encoding="utf-8",
        )
        script.chmod(0o755)

        def calls() -> list[dict]:
            return [_read_call(call) for call in sorted(records.iterdir())]

        return calls

    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.delenv("HUB_PULSE_DRAFT_CMD", raising=False)
    monkeypatch.delenv("HUB_LETTER_DRAFT_CMD", raising=False)
    return install


@pytest.mark.parametrize(
    "drafter",
    [read.claude_drafter, pulse.default_drafter, letter.default_drafter],
    ids=["read", "pulse", "letter"],
)
def test_every_drafter_calls_with_every_limit_and_no_allowed_tool(drafter, instance, stand_in):
    calls = stand_in()
    assert drafter("synthetic prompt", MODEL).strip() == "drafted"
    (call,) = calls()
    assert call["argv"] == EXPECTED_ARGV
    assert call["stdin"] == "synthetic prompt"


def test_the_call_runs_in_an_empty_directory_that_is_removed(instance, stand_in):
    calls = stand_in()
    model_call.call_model("synthetic prompt", MODEL, timeout=30)
    (call,) = calls()
    cwd = Path(call["cwd"])
    assert call["files"] == []
    assert not cwd.resolve().is_relative_to(instance.resolve())
    assert not cwd.exists()


def test_the_environment_is_only_what_is_named(instance, stand_in, monkeypatch):
    calls = stand_in()
    for name in WITHHELD:
        monkeypatch.setenv(name, "synthetic-secret")
    for name, value in SIGN_IN.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HOME", str(instance.parent))
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_ATTACHMENTS", "0")
    model_call.call_model("synthetic prompt", MODEL, timeout=30)
    (call,) = calls()
    env = call["env"]
    assert [name for name in WITHHELD if name in env] == []
    assert {name: env.get(name) for name in SIGN_IN} == SIGN_IN
    assert env["HOME"] == str(instance.parent)
    assert env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    named = set(model_call.PASSED_ENV) | set(model_call.FIXED_ENV)
    assert set(env) - named - SET_BY_THE_PLATFORM == set()


@pytest.mark.parametrize(
    ("drafter", "error"),
    [
        (read.claude_drafter, read.ReadError),
        (pulse.default_drafter, pulse.PulseError),
        (letter.default_drafter, letter.LetterError),
    ],
    ids=["read", "pulse", "letter"],
)
def test_an_unknown_flag_fails_and_is_not_retried(drafter, error, instance, stand_in):
    calls = stand_in(code=1, stderr="error: unknown option '--restricted'")
    with pytest.raises(error, match="unknown option.*No call is made without the flag"):
        drafter("synthetic prompt", MODEL)
    assert len(calls()) == 1


def test_a_relative_command_is_found_from_the_callers_directory(instance, stand_in, tmp_path):
    calls = stand_in()
    model_call.call_model("synthetic prompt", MODEL, timeout=30, command="../bin/claude")
    assert len(calls()) == 1


def test_a_missing_command_raises_before_anything_runs(instance):
    with pytest.raises(FileNotFoundError, match="command not found"):
        model_call.call_model("synthetic prompt", MODEL, timeout=30, command="/synthetic/none")


def _trees():
    for path in sorted(PACKAGE.rglob("*.py")):
        yield path.relative_to(PACKAGE).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def test_only_the_model_call_names_claude_or_its_print_flag():
    named = {
        name
        for name, tree in _trees()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in ("claude", "-p")
    }
    assert named == {"model_call.py"}


def test_the_places_that_start_a_program_are_the_known_ones():
    starters = {"run", "Popen", "call", "check_call", "check_output", "getoutput"}
    found: Counter[str] = Counter()
    for name, tree in _trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "subprocess", name
            if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
                continue
            module, attr = node.value.id, node.attr
            if (module == "subprocess" and attr in starters) or (
                module == "os" and attr.startswith(("system", "exec", "spawn", "posix_spawn"))
            ):
                found[name] += 1
    # The other three are the two senders and a producer's reader; none of them is a model.
    assert found == {
        "letter.py": 1,
        "model_call.py": 1,
        "producers/week_ahead.py": 1,
        "read_send.py": 1,
    }
