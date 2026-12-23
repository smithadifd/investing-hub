"""The proposing model call. It points at passages; it supplies no number and no decision."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from hub import model_call
from hub.dry_run import rules

PROPOSE_TIMEOUT_S = 300.0
MODEL_PREFIX = "claude-"

# From a prompt and a model id to the model's answer; raises ``NotRead``.
AskFn = Callable[[str, str], str]


class Refused(ValueError):
    """The count does not start. The text is fixed, so it may be printed."""


class NotRead(Exception):
    """An item could not be read: a reason from the closed list, and a detail for a person.

    The detail is fixed text plus at most a number: never the text of an exception, of stderr or
    of an answer, never a path and never a piece of a source.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        if reason not in rules.NOT_READ_REASONS:
            raise ValueError(f"unknown reason: {reason}")
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Proposal:
    quote: str
    symbol: str
    kind: str
    side: str


def check_model(model: str) -> str:
    """Return ``model`` when it names a Claude model; raises ``Refused`` otherwise."""
    if not model.startswith(MODEL_PREFIX) or model == MODEL_PREFIX or model.split() != [model]:
        raise Refused(f"--model must name a Claude model ({MODEL_PREFIX}...)")
    return model


def ask_model(prompt: str, model: str) -> str:
    """Ask through the hub's one call, which has every tool off; raises ``NotRead``."""
    check_model(model)
    try:
        proc = model_call.call_model(prompt, model, timeout=PROPOSE_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise NotRead("model-timeout", f"no answer after {PROPOSE_TIMEOUT_S:.0f}s") from exc
    except FileNotFoundError as exc:
        raise NotRead("model-not-found", "the model command was not found") from exc
    except OSError as exc:
        raise NotRead("model-cannot-start", "the model command could not be started") from exc
    if proc.returncode != 0:
        raise NotRead("model-exit", f"exit {proc.returncode}{model_call.refusal_hint(proc.stderr)}")
    try:
        answer = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise NotRead("model-not-utf8") from exc
    if not answer.strip():
        raise NotRead("model-empty")
    return answer


def build_prompt(text: str) -> str:
    """The prompt with the source text between its marks; refuses a text that holds a mark."""
    if rules.SOURCE_START in text or rules.SOURCE_END in text:
        raise NotRead("source-holds-mark")
    return f"{rules.PROMPT}\n{rules.SOURCE_START}\n{text}\n{rules.SOURCE_END}\n"


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key occurs twice")
    return out


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def parse_answer(answer: str) -> tuple[list[Proposal], int]:
    """The proposals in a strict JSON answer, and how many entries were dropped.

    An answer that is not the one JSON object raises ``NotRead``; an entry with another key, a
    missing one or a value outside its closed list is dropped.
    """
    try:
        document = json.loads(answer, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise NotRead("model-bad-answer", "not one JSON object") from exc
    if (
        not isinstance(document, dict)
        or set(document) != {"passages"}
        or not isinstance(document["passages"], list)
    ):
        raise NotRead("model-bad-answer", "not an object with one list, passages")
    proposals = [made for entry in document["passages"] if (made := _proposal(entry)) is not None]
    return proposals, len(document["passages"]) - len(proposals)


def _proposal(entry: object) -> Proposal | None:
    if not isinstance(entry, dict) or set(entry) != set(rules.ANSWER_KEYS):
        return None
    if not all(isinstance(value, str) and value.strip() for value in entry.values()):
        return None
    if entry["kind"] not in rules.KINDS or entry["side"] not in rules.SIDES:
        return None
    return Proposal(**entry)
