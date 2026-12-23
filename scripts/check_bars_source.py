#!/usr/bin/env python3
"""Ask the live provider the questions hub/bars.py takes for granted. Run by hand, never by a test.

It sends one request each for a handful of well-known symbols of different kinds and prints whether
the client reads them, how many bars come back and what the answer says about splits. Then it reads
the closes around one known past split, to show whether they are adjusted for it, and compares them
with the provider's dividend-adjusted closes, to show that dividends are left in.

    python scripts/check_bars_source.py [SYMBOL ...]

More symbols can be given; they are only printed. Nothing is written.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from typing import Any

from hub.bars import Bars, BarsError, NoData, chart_url, daily_bars, fetch_text, parse_chart

KINDS = (
    ("AAPL", "large share"),
    ("SPY", "fund, pays dividends"),
    ("BRK-B", "share class, written with a hyphen; no split and no dividend"),
    ("BRK.B", "the same share class, written with a dot"),
    ("7203.T", "foreign listing"),
    ("CL=F", "future"),
)
# A 10-for-1 split, long past, so the year the client asks for does not hold it.
SPLIT_SYMBOL, SPLIT_DAY = "NVDA", date(2024, 6, 10)


def _window_url(symbol: str, first: date, last: date) -> str:
    start, end = (int(datetime.combine(d, time(), UTC).timestamp()) for d in (first, last))
    base = chart_url(symbol).partition("?")[0]
    return f"{base}?period1={start}&period2={end}&interval=1d&events=div%2Csplits"


def _result(text: str) -> dict[str, Any]:
    """The answer's first result as sent, or an empty one."""
    try:
        result = json.loads(text)["chart"]["result"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def _show_symbol(symbol: str, kind: str, fetch: Callable[[str], str]) -> None:
    print(f"\n{symbol} ({kind})")
    sent: list[str] = []

    def keep(url: str) -> str:
        sent.append(fetch(url))
        return sent[-1]

    data = daily_bars(symbol, fetch=keep)
    if isinstance(data, NoData):
        print(f"  no data: {data.reason} ({data.detail})")
        return
    result = _result(sent[0])
    meta = result.get("meta", {})
    print(f"  bars: {len(data.bars)}, {data.bars[0].date} to {data.bars[-1].date}")
    print(f"  currency {meta.get('currency')}, zone {meta.get('exchangeTimezoneName')}")
    _show_closes(data, result)
    events = result.get("events")
    print(f"  events in the answer: {'no such key' if events is None else sorted(events)}")
    print(f"  splits as read: {data.splits}")


def _show_closes(data: Bars, result: dict[str, Any]) -> None:
    sent = [close for close in result["indicators"]["quote"][0]["close"] if close is not None]
    print(f"  newest closes as sent {sent[-3:]}")
    print(f"  newest closes as read {[str(bar.close) for bar in data.bars[-3:]]}")


def _show_split(fetch: Callable[[str], str]) -> None:
    print(f"\nA known split: {SPLIT_SYMBOL}, {SPLIT_DAY}")
    first, last = SPLIT_DAY - timedelta(days=10), SPLIT_DAY + timedelta(days=10)
    text = fetch(_window_url(SPLIT_SYMBOL, first, last))
    bars, splits, _ = parse_chart(SPLIT_SYMBOL, text)
    print(f"  split events: {splits}")
    for bar in bars:
        print(f"  {bar.date} {bar.close}")
    moves = [abs(b.close - a.close) / a.close for a, b in pairwise(bars)]
    if not moves or not bars[0].date < SPLIT_DAY <= bars[-1].date:
        print("  the answer does not hold both sides of the split: nothing shown")
        return
    adjusted = "yes" if max(moves) < 0.4 else "NO"
    print(f"  largest one-day move {max(moves):.1%}; closes adjusted for the split: {adjusted}")


def _show_dividends(fetch: Callable[[str], str]) -> None:
    print("\nDividends: SPY, the oldest close of the year against the dividend-adjusted one")
    result = _result(fetch(chart_url("SPY")))
    try:
        close = result["indicators"]["quote"][0]["close"][0]
        adjusted = result["indicators"]["adjclose"][0]["adjclose"][0]
    except (KeyError, IndexError, TypeError):
        print("  the answer has no dividend-adjusted closes: nothing shown")
        return
    print(f"  close {close}, adjusted {adjusted}; they differ: {close != adjusted}")


def main(argv: Sequence[str], fetch: Callable[[str], str] = fetch_text) -> int:
    failed = 0
    parts: list[Callable[[], None]] = [
        lambda s=symbol, k=kind: _show_symbol(s, k, fetch)
        for symbol, kind in (*KINDS, *((extra, "asked for") for extra in argv))
    ]
    parts += [lambda: _show_split(fetch), lambda: _show_dividends(fetch)]
    for part in parts:
        try:
            part()
        except (BarsError, OSError) as exc:
            failed = 1
            print(f"  failed: {exc}")
    return failed


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
