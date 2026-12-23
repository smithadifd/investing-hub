"""The one place the hub starts a model.

A prompt carries text that comes from outside the hub, so the model is given no way to act on
it: no built-in, MCP or other tool, no user or project settings, no hooks or plugins, no
``@``-mention that attaches a file, an empty temporary working directory and only the
environment variables named here. Every limit is on every call. A command that does not know a
limit flag exits non-zero, and no second call is made without it.

Managed (administrator) settings, and the hooks of managed plugins, still apply: the command
offers no way to switch them off.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

COMMAND = "claude"

LIMIT_ARGS = (
    # No built-in tool.
    "--tools",
    "",
    # A deny rule for every tool, whatever its source, so a new one stays off.
    "--disallowedTools",
    "*",
    # No MCP server from any configuration; none is passed with --mcp-config.
    "--strict-mcp-config",
    # Ignore user, project and local settings files.
    "--restricted",
    # No CLAUDE.md, skills, plugins, hooks, custom commands or agents.
    "--safe-mode",
    "--disable-slash-commands",
    "--no-chrome",
    # Deny whatever would otherwise ask for permission.
    "--permission-mode",
    "dontAsk",
    # Do not keep the prompt as a resumable session.
    "--no-session-persistence",
)

# The only variables the command inherits. Anything else, the app tokens included, is left out.
PASSED_ENV = (
    # Finding programs, the login (keychain or credentials file) and temporary files.
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    # The command's own ways to sign in.
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_PROFILE",
    # Reaching the API from behind a proxy.
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "NODE_EXTRA_CA_CERTS",
)

FIXED_ENV = {
    # Send an ``@path`` in the prompt as text: attaching a file needs no tool.
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
}


def call_model(
    prompt: str, model: str, *, timeout: float, command: str = COMMAND
) -> subprocess.CompletedProcess[bytes]:
    """Run ``command -p --model <model>`` under every limit, with the prompt on stdin.

    The caller reads the exit code and output. Raises ``FileNotFoundError`` when the command is
    not found, ``subprocess.TimeoutExpired`` on a timeout and ``OSError`` when it cannot start.
    """
    found = shutil.which(command)
    if found is None:
        raise FileNotFoundError(f"command not found: {command!r}")
    env = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
    env.update(FIXED_ENV)
    with tempfile.TemporaryDirectory(prefix="hub-model-call-") as empty:
        return subprocess.run(
            # Absolute, because the command runs from another directory.
            [os.path.abspath(found), "-p", "--model", model, *LIMIT_ARGS],
            input=prompt.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            cwd=empty,
            env=env,
        )


def refusal_hint(stderr: bytes) -> str:
    """What to add to a failure message when the command refused one of the flags; else ``""``."""
    if b"unknown option" not in stderr:
        return ""
    return (
        " (the installed claude command does not know a flag this call needs to switch tools"
        " off; update it. No call is made without the flag)"
    )
