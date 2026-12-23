"""The alias table: names, their symbols, and whether a level quoted for a name carries over.

A YAML file in the instance directory, never in the repository::

    aliases:
      - name: Example Mining
        symbol: XYZ
        carries_over: true

Any other key, a missing one, a value of another type, a name listed twice or a key written twice
in one mapping refuses the file. An error's text is fixed and holds no path and nothing from the
file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from hub.dry_run import rules

DEFAULT_ALIASES_PATH = Path("data") / "aliases.yaml"
_KEYS = {"name", "symbol", "carries_over"}
_SYMBOL = re.compile(r"[A-Z0-9^][A-Z0-9.^=\-]{0,14}")
# A plain listed symbol: what a fund or a company has, and a future, spot or index has not.
_LISTED = re.compile(r"[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?")


class AliasError(ValueError):
    """The alias table cannot be used."""


@dataclass(frozen=True)
class Alias:
    name: str
    symbol: str
    carries_over: bool


class _Loader(yaml.SafeLoader):
    """The safe loader, refusing a mapping that writes one key twice instead of keeping the last."""

    def construct_mapping(self, node, deep=False):
        keys = [(key.tag, key.value) for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
        if len(keys) != len(set(keys)):
            raise AliasError("a key is written twice in one mapping of the alias table")
        return super().construct_mapping(node, deep=deep)


def fixed_names() -> frozenset[str]:
    """The commodities, currencies and indices, in lower case."""
    return frozenset((*rules.COMMODITIES, *rules.CURRENCIES, *rules.INDICES))


def parse_aliases(document: object) -> tuple[Alias, ...]:
    """The table in a loaded YAML document; raises ``AliasError`` on anything unexpected."""
    if document is None:
        return ()
    if not isinstance(document, dict) or set(document) != {"aliases"}:
        raise AliasError("the alias table must hold one key, 'aliases'")
    entries = document["aliases"]
    if entries is None:
        return ()
    if not isinstance(entries, list):
        raise AliasError("'aliases' must be a list")
    out: list[Alias] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or set(entry) != _KEYS:
            raise AliasError(f"alias {number} must have exactly name, symbol and carries_over")
        name, symbol, carries = entry["name"], entry["symbol"], entry["carries_over"]
        if not isinstance(name, str) or not isinstance(symbol, str):
            raise AliasError(f"alias {number}: name and symbol must be text (quote them)")
        if not isinstance(carries, bool):
            raise AliasError(f"alias {number}: carries_over must be true or false")
        name = " ".join(name.split())
        if not name or not name[0].isalnum() or not name[-1].isalnum():
            raise AliasError(f"alias {number}: name must start and end with a letter or digit")
        if _SYMBOL.fullmatch(symbol) is None:
            raise AliasError(f"alias {number}: symbol is not a symbol in capitals")
        key = name.casefold()
        if key in seen:
            raise AliasError(f"alias {number}: name is listed twice")
        seen.add(key)
        if carries and key in fixed_names() and _LISTED.fullmatch(symbol):
            raise AliasError(
                f"alias {number}: a futures, spot or index level never carries over to a fund or"
                " company"
            )
        out.append(Alias(name=name, symbol=symbol, carries_over=carries))
    return tuple(out)


def load_aliases(path: Path) -> tuple[Alias, ...]:
    """Read the table at ``path``; raises ``AliasError`` when it is missing or malformed."""
    try:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
    except AliasError:
        raise
    except OSError as exc:
        raise AliasError("alias table not readable") from exc
    except Exception as exc:  # the loader also raises plain errors that quote the file
        raise AliasError("alias table is not valid YAML in UTF-8") from exc
    return parse_aliases(document)
