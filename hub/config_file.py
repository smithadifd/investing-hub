"""Reading ``config.yaml``: the one place that turns the file into data.

:func:`load` never raises. The YAML reader fails in two ways: ``yaml.YAMLError`` for broken
syntax, and whatever Python raises (``ValueError``, ``KeyError``, ``IndexError``,
``AttributeError``, ``RecursionError``) for a value it cannot build, such as an impossible date.
Both are the same result here, "cannot be decoded", and for the second the result names the key
the value stands under. The value itself, and the error's text, never leave this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

# A key that may be shown. Any other key, and one that cannot be built, is written as UNSHOWN.
_SHOWN_KEY = re.compile(r"[A-Za-z0-9_.-]{1,60}")
UNSHOWN = "?"
_MERGE_TAG = "tag:yaml.org,2002:merge"  # the plain key <<
_DEFAULT_TAG = "tag:yaml.org,2002:value"  # the plain key =


@dataclass(frozen=True)
class ConfigFile:
    """What ``config.yaml`` gave: its data, no file (``missing``), or nothing (``undecodable``).

    ``reason`` is `` (bad value at KEY)`` when a value is at fault and its key was found, else
    empty. It goes directly after "cannot be decoded" in a reader's message. ``data`` is None
    unless the file was read, so a reader that treats no file as an empty one need not ask.
    """

    data: object = None
    missing: OSError | None = None
    undecodable: bool = False
    reason: str = ""


def load(path: Path) -> ConfigFile:
    """Read and parse ``path``. Every failure is a result, never an exception."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return ConfigFile(missing=exc)
    except Exception:
        return ConfigFile(undecodable=True)
    try:
        return ConfigFile(data=yaml.safe_load(text))
    except Exception:
        pass  # looked into below, outside the handler, so nothing raised there is chained to it
    try:
        key = _bad_value_key(text)
    except Exception:
        key = ""
    return ConfigFile(undecodable=True, reason=f" (bad value at {key})" if key else "")


def _bad_value_key(text: str) -> str:
    """The path of keys to the first scalar that cannot be built, or "" when there is none.

    Raises what ``yaml.compose`` raises for broken syntax. Each node is visited once, so an
    anchor used many times costs nothing and one that holds itself ends.
    """
    builder = yaml.SafeLoader("")
    todo = [(yaml.compose(text, Loader=yaml.SafeLoader), "")]
    seen = set()
    while todo:
        node, path = todo.pop()
        if node in seen:
            continue
        seen.add(node)
        if isinstance(node, yaml.ScalarNode):
            if not _builds(builder, node):
                return path
        elif isinstance(node, yaml.SequenceNode):
            todo += [(item, f"{path}[{n}]") for n, item in enumerate(node.value)][::-1]
        elif isinstance(node, yaml.MappingNode):
            todo += _entries(builder, node, path)[::-1]
    return ""


def _entries(builder: yaml.SafeLoader, node: yaml.MappingNode, path: str) -> list:
    """The keys and values of a mapping in the order of the file, each with its path."""
    entries = []
    for key, value in node.value:
        if key.tag == _MERGE_TAG:
            # The merged mapping's keys belong to this one: no step for << or for a place in
            # its list.
            merged = value.value if isinstance(value, yaml.SequenceNode) else [value]
            entries += [(item, path) for item in merged]
            continue
        if key.tag != _DEFAULT_TAG:
            entries.append((key, _join(path, UNSHOWN)))
        entries.append((value, _join(path, _key_text(builder, key))))
    return entries


def _join(path: str, step: str) -> str:
    return f"{path}.{step}" if path else step


def _key_text(builder: yaml.SafeLoader, key: yaml.Node) -> str:
    if not isinstance(key, yaml.ScalarNode) or _SHOWN_KEY.fullmatch(key.value) is None:
        return UNSHOWN
    return key.value if _builds(builder, key) else UNSHOWN


def _builds(builder: yaml.SafeLoader, node: yaml.ScalarNode) -> bool:
    try:
        builder.construct_object(node, deep=True)
    except Exception:
        return False
    return True
