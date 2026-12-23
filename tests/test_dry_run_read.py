"""From a passage to one level, or a reason. Every passage and symbol here is invented."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal

import pytest

from hub import model_call
from hub.dry_run import propose, rules, shapes
from hub.dry_run.aliases import Alias
from hub.dry_run.propose import NotRead, Proposal, ask_model, build_prompt, parse_answer
from hub.dry_run.reading import (
    CANNOT_TELL,
    NOT_READ,
    READ,
    AliasResult,
    ItemReading,
    Statement,
    read_item,
)
from hub.dry_run.shapes import Function
from hub.producers.common import MV_ANALYST, ROW_ENDED, ROW_UNCLEAR, WEEK_AHEAD, SourceItem

MODEL = "claude-test-model"
DAY = date(2026, 2, 20)
ALIASES = (
    Alias("Example Mining", "XYZ", True),
    Alias("Sample Metal Trust", "SMT", False),
    Alias("Gold", "GGG", False),
    Alias("Single Letter Corp", "F", True),
)


def read(
    text: str,
    quote: str | None = None,
    *,
    symbol: str = "XYZ",
    kind: str = "price",
    side: str = "buy",
    transcript: str | None = None,
    source: str | None = None,
) -> Statement:
    """Read ``text`` with a stand-in that proposes ``quote`` (default: the whole text)."""
    entry = {"quote": quote or text, "symbol": symbol, "kind": kind, "side": side}
    item = SourceItem(
        source=source or (WEEK_AHEAD if transcript is None else MV_ANALYST),
        item_id="item",
        written=DAY,
        text=text,
        transcript=transcript,
    )
    result = read_item(item, ALIASES, lambda *_: json.dumps({"passages": [entry]}), MODEL)
    (statement,) = result.statements
    return statement


def written(text: str, quote: str, **changes) -> Statement:
    """Read an analysis whose transcript says the level plainly, so the written passage decides."""
    return read(text, quote, transcript="We buy XYZ below 40.", **changes)


# --- The accepted shapes ---


@pytest.mark.parametrize(
    ("text", "side", "kind", "level"),
    [
        ("Buy XYZ below 40", "buy", "price", "40"),
        ("Buy XYZ at 40", "buy", "price", "40"),
        ("Accumulate XYZ near $40.50.", "buy", "price", "40.50"),
        ("Add XYZ around 1,250", "buy", "price", "1250"),
        ("Buy XYZ under 40 a share", "buy", "price", "40"),
        ("Trim XYZ above 60", "sell", "price", "60"),
        ("Sell the XYZ at a price level 60", "sell", "price", "60"),
        ("The target for XYZ is 60", "sell", "target", "60"),
        ("Target on XYZ of 60", "sell", "target", "60"),
        ("Resistance in XYZ is at 60", "sell", "price", "60"),
        ("Entry for XYZ at 40", "buy", "price", "40"),
        ("XYZ support is at 38", "buy", "price", "38"),
        ("XYZ target of 60", "sell", "target", "60"),
        ("1) Buy XYZ at 40", "buy", "price", "40"),
        ("2026-02-10: We buy XYZ at 40", "buy", "price", "40"),
        ("10 February 2026, buy XYZ at 40", "buy", "price", "40"),
        ("Buy XYZ at 40 area or better. As in 2025", "buy", "price", "40"),
        ("Buy XYZ at 40 or lower. It fell 12% by 3 March 2026", "buy", "price", "40"),
        ("Sell XYZ at 60 or higher", "sell", "price", "60"),
    ],
)
def test_an_accepted_shape_gives_its_level(text, side, kind, level):
    statement = read(text, side=side, kind=kind)
    assert statement.reason is None
    reading = statement.reading
    assert (reading.instrument, reading.side, reading.kind) == ("XYZ", side, kind)
    assert reading.price == Decimal(level)
    assert (reading.low, reading.high, reading.function) == (None, None, None)


@pytest.mark.parametrize("words", ["between 40 and 44", "from $40 to $44"])
def test_a_range_gives_both_bounds(words):
    reading = read(f"Add XYZ {words}", kind="range").reading
    assert (reading.kind, reading.low, reading.high) == ("range", Decimal(40), Decimal(44))
    assert reading.price is None


@pytest.mark.parametrize(
    ("text", "side", "kind", "function"),
    [
        ("Buy XYZ at the 200-day average", "buy", "price", Function("average", 200)),
        ("Trim XYZ near the 50 day high", "sell", "price", Function("high", 50)),
        ("XYZ support is the 20-day low", "buy", "price", Function("low", 20)),
        ("The target for XYZ is the 90-day high", "sell", "target", Function("high", 90)),
    ],
)
def test_a_function_may_stand_for_the_price(text, side, kind, function):
    reading = read(text, side=side, kind=kind).reading
    assert (reading.function, reading.price, reading.kind) == (function, None, kind)


def test_the_record_carries_what_the_later_steps_need():
    text = "# Notes\n\n## XYZ levels\n\nWorth a look:\n\n- Buy XYZ below $40\n"
    statement = read(
        text, "Buy XYZ below $40", transcript="Some words. So we buy XYZ below 40 dollars."
    )
    assert statement.reason is None
    assert (statement.source, statement.item_id, statement.item_date) == ("mv-analyst", "item", DAY)
    assert statement.passage == "Buy XYZ below $40"
    assert statement.headings == ("Notes", "XYZ levels", "Worth a look:")
    assert statement.window == ("Some words.", "So we buy XYZ below 40 dollars.")
    assert statement.reading.alias == AliasResult("ticker", None)
    assert statement.reading.currency == "dollar"


# --- What refuses a passage ---


@pytest.mark.parametrize(
    ("text", "side", "reason"),
    [
        # the direction word does not fit the side
        ("Buy XYZ above 50", "buy", "no-shape"),
        ("Sell XYZ under 38", "sell", "no-shape"),
        # the shape does not start its sentence
        ("Here is an idea: buy XYZ at 40", "buy", "no-shape"),
        ("Nobody is going to buy XYZ below 40", "buy", "no-shape"),
        ("XYZ here at 52 and we buy", "buy", "no-shape"),
        ("Add to the XYZ 40 contracts", "buy", "no-shape"),
        ("The number of buy recommendations for XYZ is 40", "buy", "no-shape"),
        ("The number of analysts with a target for XYZ is 40", "sell", "no-shape"),
        ("The price XYZ support is at 38", "buy", "no-shape"),
        ("So buy XYZ at 40", "buy", "no-shape"),  # a transcript's easement only
        ("Buy it at 40", "buy", "no-shape"),  # a transcript's easement only
        ("Buy XYZ at forty", "buy", "no-shape"),  # a transcript's easement only
        ("Buy ON at 40", "buy", "no-shape"),  # a common word, not in the alias table
        ("Buy K at 40", "buy", "no-shape"),  # one letter, not in the alias table
        # what follows the price
        ("Buy XYZ at 40 dollars", "buy", "word-after-price"),
        ("Buy XYZ at 40%", "buy", "word-after-price"),
        ("Buy XYZ at 40-44", "buy", "word-after-price"),
        ("Buy XYZ at 40 million", "buy", "bad-price"),
        ("Buy XYZ at 40k", "buy", "bad-price"),
        ("Buy XYZ at 40,5", "buy", "bad-price"),
        ("Buy XYZ at 0", "buy", "bad-price"),
        ("Buy XYZ at 10 March", "buy", "word-after-price"),
        ("Buy XYZ at 40 area area", "buy", "word-after-price"),
        ("Buy XYZ at 40 or higher", "buy", "turned-side"),
        ("Buy XYZ at 40, or higher", "buy", "turned-side"),
        ("Buy XYZ at 40 a share or higher", "buy", "turned-side"),
        ("Buy XYZ at 40; more later", "buy", "turned-side"),
        ("Buy XYZ at 40, or hig-her", "buy", "turned-side"),
        ("Sell XYZ at 60 or lo wer", "sell", "turned-side"),
        ("Sell XYZ at 60 or lower", "sell", "turned-side"),
        ("Sell XYZ at 60, or lower", "sell", "turned-side"),
        ("A target for XYZ of 40 above here", "sell", "word-after-price"),
        ("Add XYZ between 44 and 40", "buy", "bad-range"),
        ("Buy XYZ around 2027", "buy", "maybe-a-year"),
        ("Buy XYZ at 40. Buy XYZ at 40.", "buy", "several-shapes"),
        # a second instrument
        ("Buy XYZ below 40. Like ABC", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like $abc", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like BRK.B", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like Sample Metal Trust", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like copper", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like the S&P 500", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like F", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like K", "buy", "second-instrument"),
        # the same names in pieces
        ("Buy XYZ below 40. Like cop-per", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like natural-gas", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like naturalgas", "buy", "second-instrument"),
        ("Buy XYZ below 40. Like Sam-ple Metal Trust", "buy", "second-instrument"),
        # another number
        ("Buy XYZ below 40. Then 35", "buy", "other-number"),
        ("Buy XYZ below 40. Then thirty-five", "buy", "other-number"),
        ("Buy XYZ below 40, then 35½", "buy", "odd-character"),
        ("Buy XYZ below 40, then ½", "buy", "odd-character"),
        ("Buy XYZ below 40. Then 2000", "buy", "other-number"),
        # a question, however it is written
        ("Buy XYZ at 40?", "buy", "question"),
        ("Buy XYZ at 40, right？", "buy", "question"),
        # characters that hide a word or a digit
        ("Buy XYZ at 40\u200b, fine", "buy", "odd-character"),
        ("Buy XYZ at 40, n\u043et now", "buy", "odd-character"),
    ],
)
def test_a_passage_that_fits_no_shape_or_says_more_is_refused(text, side, reason):
    kind = "target" if "target" in text else "range" if "between" in text else "price"
    statement = read(text, side=side, kind=kind)
    assert (statement.reading, statement.reason) == (None, reason)


# Written out on purpose: a word dropped from the list is a mismatch.
WORDS = (
    "not never no nor without avoid stop stopped unless until if when once after before only but"
    " too would could might instead rather except unlike was were had ago old previous said says"
    " case call calls put puts strike option options cannot"
).split()


@pytest.mark.parametrize(
    "word",
    [*WORDS, "don't", "don\u2019t", "mustn't", "mustn-t", "dont", "should have", "shouldhave"],
)
def test_every_refused_word_refuses_wherever_it_stands(word):
    after = read(f"Buy XYZ at 40, {word} so")
    assert (after.reading, after.reason) == (None, "refused-word")
    above = written(f"## Levels {word} here\n\nBuy XYZ below 40.", "Buy XYZ below 40.")
    assert (above.reading, above.reason) == (None, "refused-word")


@pytest.mark.parametrize(
    "text",
    [
        "Never buy XYZ at 40",
        "Buy the XYZ 40 calls",
        "Buy XYZ at the 40 strike",
        "We had bought XYZ at 40",
        "If the central bank cuts, buy XYZ at 40",
        "Once the central bank cuts, buy XYZ at 40",
        "It is too late to buy XYZ at 40",
        "Add XYZ if it drops to 40",
    ],
)
def test_hostile_sentences_are_refused_by_a_word(text):
    assert read(text).reason == "refused-word"


# What stands inside "unless", and the reason: a character that is not allowed speaks first.
BROKEN_UP = [
    pytest.param("\u2800", "odd-character", id="braille-blank"),
    pytest.param("-", "refused-word", id="hyphen"),
    pytest.param("\u2013", "refused-word", id="en-dash"),
    pytest.param("/", "refused-word", id="slash"),
    pytest.param(".", "refused-word", id="full-stop"),
    pytest.param("*", "refused-word", id="star"),
    pytest.param("_", "refused-word", id="underscore"),
    pytest.param("\\", "odd-character", id="backslash"),
    pytest.param("'", "refused-word", id="apostrophe"),
    pytest.param("|", "odd-character", id="pipe"),
    pytest.param("\t", "refused-word", id="tab"),
    pytest.param("\x0b", "odd-character", id="vertical-tab"),
    pytest.param("<!-- x -->", "odd-character", id="html-comment"),
    pytest.param("<b></b>", "odd-character", id="html-tag"),
    pytest.param("~~x~~", "odd-character", id="struck-out"),
]


@pytest.mark.parametrize(("inside", "reason"), BROKEN_UP)
def test_a_broken_up_word_refuses_in_the_sentence(inside, reason):
    statement = read(f"Buy XYZ at 40, un{inside}less it falls.")
    assert (statement.reading, statement.reason) == (None, reason)


# A comment or a tag in an analysis makes the whole item not read; see the last section.
@pytest.mark.parametrize(
    ("inside", "reason"), [p for p in BROKEN_UP if not p.id.startswith("html-")]
)
def test_a_broken_up_word_refuses_in_a_heading(inside, reason):
    text = f"## Levels un{inside}less it falls\n\nBuy XYZ below 40."
    statement = written(text, "Buy XYZ below 40.")
    assert (statement.reading, statement.reason) == (None, reason)


@pytest.mark.parametrize(
    "after",
    [", should hold", "; should hold", " - should hold", " \u2013 fine", " (fine)", ", fine."],
)
def test_more_text_after_the_price_gives_no_level(after):
    statement = read(f"Buy XYZ at 40{after}")
    assert (statement.reading, statement.reason) == (None, "word-after-price")


@pytest.mark.parametrize("words", ["n o t so", "Fine, un! Less it falls", "un&shy;less"])
def test_letters_apart_refuse_in_another_sentence_and_in_a_heading(words):
    reason = "odd-character" if "&" in words else "refused-word"
    beside = read(f"Buy XYZ at 40. So {words}")
    assert (beside.reading, beside.reason) == (None, reason)
    above = written(f"## Levels {words}\n\nBuy XYZ below 40.", "Buy XYZ below 40.")
    assert (above.reading, above.reason) == (None, reason)


def test_neighbouring_words_that_join_to_nothing_still_read():
    statement = read("Buy XYZ at 40. A good level so far, and it is on the list")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


def test_a_name_of_two_words_is_no_name_in_pieces():
    reading = read("Buy crude oil at 40", symbol="crude oil").reading
    assert (reading.instrument, reading.price) == ("crude oil", Decimal(40))


@pytest.mark.parametrize(
    "text", ["b-uy XYZ at 40", "Buy XYZ a-t 40", "Buy cop-per at 40", "XYZ sup-port is at 38"]
)
def test_a_word_of_a_shape_in_pieces_is_never_joined(text):
    assert read(text).reason == "no-shape"


def test_the_joined_reading_is_linear_in_the_text():
    words, longest = 200_000, 10
    line = "so " * words
    pieces = 0
    for piece in shapes.joined(line, longest):
        assert len(piece.letters) <= longest
        pieces += 1
    assert words < pieces <= words * longest
    assert shapes.forbidden((line,)) is None


# --- What governs a passage ---


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("# What not to do\n\n## Levels\n\nBuy XYZ below 40.", "refused-word"),
        ("What not to do\n---\n\nBuy XYZ below 40.", "refused-word"),
        ("**What not to do**\n\nSome words.\n\nBuy XYZ below 40.", "refused-word"),
        ("We would skip these:\n\n- Buy XYZ below 40", "refused-word"),
        ("We would skip these:\n\nBuy XYZ below 40", "refused-word"),
        ("- We would skip these\n  - Buy XYZ below 40", "refused-word"),
        ("- Buy XYZ below 40\n  - but later", "refused-word"),
        ("- Buy XYZ below 40\n  but later", "refused-word"),
        ("- Buy XYZ below 40. But later.", "refused-word"),
        ("| Rejected calls |\n|---|\n| Buy XYZ below 40 |", "refused-word"),
        ("| Kind | Idea |\n|---|---|\n| old | Buy XYZ below 40 |", "refused-word"),
        ("## Levels for ABC\n\nBuy XYZ below 40.", "second-instrument"),
        ("## The 35 level\n\nBuy XYZ below 40.", "other-number"),
        ("## Is it time?\n\nBuy XYZ below 40.", "question"),
        ("> Some words. Buy XYZ below 40.", "quote-not-found"),
        ("~~Some words. Buy XYZ below 40. More.~~", "quote-not-found"),
        ("```\nBuy XYZ below 40.\n```", "quote-not-found"),
        ("Buy XYZ below 40.\n\n## Not these\n\nBuy XYZ below 40.", "quote-in-several-places"),
    ],
)
def test_what_stands_around_the_quote_counts(text, reason):
    statement = written(text, "Buy XYZ below 40")
    assert (statement.reading, statement.reason) == (None, reason)


@pytest.mark.parametrize(
    "text",
    [
        "# What not to do\n\nWords.\n\n# Levels\n\nBuy XYZ below 40.",
        "This is no advice. Buy XYZ below 40. Other names had 12 good weeks.",
        "It would rain.\n\n## Levels\n\n1. Buy XYZ below 40\n2. Not this one",
        "| Idea |\n|---|\n| **Buy XYZ** below 40 |",
        "Buy XYZ below 40.\n\n## Again\n\nBuy XYZ below 40.",
        "## 2. Levels in 2026\n\nBuy XYZ\nbelow 40.",
    ],
)
def test_what_does_not_govern_the_quote_does_not_refuse_it(text):
    statement = written(text, "XYZ below 40" if "**" not in text else "below 40")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


def test_the_passage_is_the_whole_sentence_and_not_the_quote():
    statement = read("Nobody will buy XYZ below 40", "buy XYZ below 40")
    assert statement.passage == "Nobody will buy XYZ below 40"
    assert statement.reason == "no-shape"


@pytest.mark.parametrize(
    "text", ["We agree with Dr. Buy XYZ below 40.", "Late to... Buy XYZ at 40"]
)
def test_an_abbreviation_or_an_ellipsis_does_not_start_a_sentence(text):
    assert read(text).reason == "no-shape"


# --- The model decides nothing ---


@pytest.mark.parametrize(
    "changes", [{"symbol": "ABC"}, {"side": "sell"}, {"kind": "target"}, {"kind": "range"}]
)
def test_a_model_that_disagrees_with_the_code_gives_nothing(changes):
    statement = read("Buy XYZ below 40", **changes)
    assert (statement.reading, statement.reason) == (None, "model-disagrees")


def test_a_quote_that_is_not_in_the_source_gives_nothing():
    statement = read("Buy XYZ below 40", "Buy XYZ below 30")
    assert (statement.reason, statement.passage) == ("quote-not-found", "")


@pytest.mark.parametrize(
    "entry",
    [
        {"quote": "Buy XYZ below 40", "symbol": "XYZ", "kind": "price"},
        {"quote": "q", "symbol": "XYZ", "kind": "price", "side": "buy", "level": 40},
        {"quote": "q", "symbol": "XYZ", "kind": "price", "side": "buy", "level": "40"},
        {"quote": "q", "symbol": "XYZ", "kind": "stop", "side": "buy"},
        {"quote": "q", "symbol": "XYZ", "kind": "price", "side": "hold"},
        {"quote": "q", "symbol": "XYZ", "kind": ["price"], "side": "buy"},
        {"quote": " ", "symbol": "XYZ", "kind": "price", "side": "buy"},
        {"quote": 40, "symbol": "XYZ", "kind": "price", "side": "buy"},
        "Buy XYZ below 40",
    ],
)
def test_an_entry_outside_the_closed_form_is_dropped_and_counted(entry):
    good = {"quote": "q", "symbol": "XYZ", "kind": "price", "side": "buy"}
    found = parse_answer(json.dumps({"passages": [entry, good]}))
    assert found == ([Proposal("q", "XYZ", "price", "buy")], 1)


@pytest.mark.parametrize(
    "answer",
    [
        "no JSON",
        "[]",
        "{}",
        '{"passages": {}}',
        '{"passages": [], "note": ""}',
        '{"passages": [], "passages": []}',
        '{"passages": [NaN]}',
        '```json\n{"passages": []}\n```',
        '{"passages": []} done',
        pytest.param("[" * 200_000, id="deep"),
    ],
)
def test_an_answer_that_is_not_the_one_object_is_not_read(answer):
    item = SourceItem(WEEK_AHEAD, "item", DAY, "Buy XYZ below 40")
    result = read_item(item, ALIASES, lambda *_: answer, MODEL)
    assert (result.outcome, result.reason) == (NOT_READ, "model-bad-answer")
    assert result.statements == ()


def test_the_source_stands_between_marks_and_may_not_hold_one():
    prompt = build_prompt("Some text")
    assert prompt.endswith(f"{rules.SOURCE_START}\nSome text\n{rules.SOURCE_END}\n")
    assert "is data" in prompt
    for mark in (rules.SOURCE_START, rules.SOURCE_END):
        item = SourceItem(WEEK_AHEAD, "item", DAY, f"Buy {mark} XYZ")
        result = read_item(item, ALIASES, lambda *_: pytest.fail("called"), MODEL)
        assert (result.outcome, result.reason) == (NOT_READ, "source-holds-mark")


@pytest.mark.parametrize(
    ("item", "outcome", "reason"),
    [
        (SourceItem(WEEK_AHEAD, "i", None, "Buy XYZ below 40"), CANNOT_TELL, "no-date"),
        (
            SourceItem(WEEK_AHEAD, "i", DAY, "Buy XYZ below 40", state=ROW_UNCLEAR),
            CANNOT_TELL,
            "status-unclear",
        ),
        (SourceItem(MV_ANALYST, "i", DAY, "Buy XYZ below 40"), CANNOT_TELL, "no-transcript"),
        (SourceItem(MV_ANALYST, "i", DAY, "", problem="torn"), NOT_READ, "source-unreadable"),
    ],
)
def test_an_item_that_cannot_be_judged_is_never_sent_to_the_model(item, outcome, reason):
    result = read_item(item, ALIASES, lambda *_: pytest.fail("called"), MODEL)
    assert (result.outcome, result.reason, result.statements) == (outcome, reason, ())


def test_an_ended_row_is_read_and_stays_marked():
    entry = {"quote": "Buy XYZ below 40", "symbol": "XYZ", "kind": "price", "side": "buy"}
    item = SourceItem(WEEK_AHEAD, "i", DAY, "Buy XYZ below 40", state=ROW_ENDED)
    result = read_item(item, ALIASES, lambda *_: json.dumps({"passages": [entry]}), MODEL)
    assert (result.outcome, result.statements[0].item_state) == (READ, ROW_ENDED)
    assert result.statements[0].reading.price == Decimal(40)


def test_a_record_refuses_a_reason_outside_the_closed_list():
    good = read("Buy XYZ below 40")
    fields = {**good.__dict__, "reading": None}
    with pytest.raises(ValueError, match="unknown reason"):
        Statement(**{**fields, "reason": "because"})
    with pytest.raises(ValueError, match="a reading or a reason"):
        Statement(**{**fields, "reason": None})
    with pytest.raises(ValueError, match="unknown reason"):
        ItemReading(SourceItem(WEEK_AHEAD, "i", DAY, ""), NOT_READ, "because")


# --- Names and tickers ---


@pytest.mark.parametrize(
    ("text", "symbol", "instrument", "listed", "alias"),
    [
        ("Buy XYZ at 40", "$XYZ", "XYZ", "XYZ", AliasResult("ticker", None)),
        ("Buy $QRS at 40", "QRS", "QRS", "QRS", AliasResult("ticker", None)),
        ("Buy QRS-B at 40", "QRS.B", "QRS.B", "QRS-B", AliasResult("ticker", None)),
        ("Buy F at 40", "F", "F", "F", AliasResult("ticker", None)),
        ("Buy Example Mining at 40", "XYZ", "XYZ", "XYZ", AliasResult("name", "yes")),
        ("Buy gold at 40", "gold", "gold", "GGG", AliasResult("name", "no")),
        ("Buy copper at 40", "Copper", "copper", None, AliasResult("name", "no-entry")),
    ],
)
def test_the_alias_result_says_how_the_source_named_it(text, symbol, instrument, listed, alias):
    reading = read(text, symbol=symbol).reading
    assert (reading.instrument, reading.symbol, reading.alias) == (instrument, listed, alias)


def test_a_name_that_does_not_carry_over_is_another_instrument_than_its_symbol():
    assert read("Buy GGG at 40. Like gold", symbol="GGG").reason == "second-instrument"
    assert read("Buy XYZ at 40. Like Example Mining").reason is None


# --- The transcript ---


@pytest.mark.parametrize(
    "spoken",
    [
        "So we buy XYZ below 40 dollars.",
        "Well, I buy XYZ below forty.",
        "XYZ looks good. We buy it under 40 dollars a share.",
        "XYZ looks good. We buy the stock below 40.",
        "We buy Example Mining below 40. As in 2025.",
        "Words of 90 pages. More words. More words. We buy XYZ below 40. Words. Words. Not 12.",
        "## Not a heading that counts\n\nJane Doe: We buy XYZ below 40.\n\nJane Doe: Fine.",
    ],
)
def test_a_transcript_window_that_says_the_level_confirms_it(spoken):
    statement = read("Buy XYZ below 40", transcript=spoken)
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))
    assert any("40" in sentence or "forty" in sentence for sentence in statement.window)


@pytest.mark.parametrize(
    ("spoken", "reason"),
    [
        ("We like XYZ.", "transcript-number-absent"),
        ("We buy XYZ below 41.", "transcript-number-absent"),
        ("There are 40 people here and XYZ is fine.", "transcript-no-shape"),
        ("The number of buy recommendations for XYZ is 40.", "transcript-no-shape"),
        ("Nobody is going to buy XYZ below 40.", "transcript-no-shape"),
        ("We buy XYZ below 40 dollars above here.", "transcript-no-shape"),
        ("We buy XYZ below 40 million pounds.", "transcript-number-absent"),
        ("We buy XYZ below forty two fifty.", "transcript-number-absent"),
        ("Only once: we buy XYZ below 40.", "transcript-no-shape"),
        ("We do not like it. We buy XYZ below 40.", "transcript-window-refused"),
        ("We buy XYZ below 40. Not now.", "transcript-window-refused"),
        ("We buy XYZ below 40. Right?", "transcript-window-refused"),
        ("We buy XYZ below 40. Or 35.", "transcript-window-refused"),
        ("We buy XYZ below 40. Like ABC.", "transcript-window-refused"),
        ("We buy XYZ below 40. Like cop-per.", "transcript-window-refused"),
        ("We buy XYZ below 40, should hold.", "transcript-no-shape"),
        ("Fine company. We buy it below 40.", "transcript-window-refused"),
        ("We buy ABC below 40. Like XYZ.", "transcript-other-level"),
        ("XYZ support is at the 40-day low.", "transcript-other-level"),
        ("We sell XYZ above 40.", "transcript-opposite-side"),
        ("We buy XYZ below 40. Others sell it.", "transcript-opposite-side"),
        ("We buy XYZ below 40. Others se-ll it.", "transcript-opposite-side"),
        (
            "We buy XYZ below 40. Fine. Good. Nice. Sure. We sell XYZ at 40.",
            "transcript-opposite-side",
        ),
        ("Jane Doe: We buy XYZ below 40.", "transcript-no-shape"),  # a label seen once
    ],
)
def test_a_transcript_that_does_not_say_it_refuses(spoken, reason):
    statement = read("Buy XYZ below 40", transcript=spoken)
    assert (statement.reading, statement.window, statement.reason) == (None, None, reason)


@pytest.mark.parametrize(
    ("spoken", "reason"),
    [
        ("My target for XYZ is 60.", None),
        ("The target for XYZ is sixty dollars.", None),
        ("The number of analysts with a target for XYZ is 60.", "transcript-no-shape"),
        ("The target for XYZ is 60 dollars above here.", "transcript-no-shape"),
        ("The target for XYZ is 60 pounds.", "transcript-other-level"),
    ],
)
def test_a_spoken_target(spoken, reason):
    statement = read("The target for XYZ is $60", transcript=spoken, kind="target", side="sell")
    assert statement.reason == reason


@pytest.mark.parametrize(
    ("text", "kind", "spoken", "reason"),
    [
        ("Add XYZ between 40 and 44", "range", "We add XYZ between forty and forty-four.", None),
        ("Add XYZ between 40 and 44", "range", "We add XYZ at 40.", "transcript-number-absent"),
        (
            "Buy XYZ at the 200-day average",
            "price",
            "We buy it at the two hundred day average. XYZ, that is.",
            None,
        ),
        (
            "Buy XYZ at the 200-day average",
            "price",
            "We buy XYZ at the 200-day low.",
            "transcript-other-level",
        ),
    ],
)
def test_a_range_or_function_must_be_spoken_whole(text, kind, spoken, reason):
    assert read(text, kind=kind, transcript=spoken).reason == reason


@pytest.mark.parametrize(
    ("spoken", "value"),
    [
        ("forty-two", "42"),
        ("forty point five", "40.5"),
        ("a hundred and five", "105"),
        ("one hundred twenty", "120"),
        ("fourteen hundred", "1400"),
        ("two thousand five hundred", "2500"),
    ],
)
def test_a_spelled_number_is_read(spoken, value):
    statement = read(f"Buy XYZ at {Decimal(value):,}", transcript=f"We buy XYZ at {spoken}.")
    assert (statement.reason, statement.reading.price) == (None, Decimal(value))


def test_a_name_in_the_transcript_counts_as_named_by_name():
    reading = read("Buy XYZ below 40", transcript="We buy Example Mining below 40.").reading
    assert reading.alias == AliasResult("name", "yes")


# --- The rules digest ---


def test_changing_one_word_changes_the_digest(monkeypatch):
    before = rules.rules_digest()
    assert before == rules.rules_digest()
    monkeypatch.setattr(rules, "REFUSED_WORDS", rules.REFUSED_WORDS[:-1])
    shorter = rules.rules_digest()
    monkeypatch.setattr(rules, "TURNING_WORDS", {**rules.TURNING_WORDS, "buy": ("higher",)})
    assert len({before, shorter, rules.rules_digest()}) == 3


# --- The adapter to the one model call ---


def completed(code: int = 0, out: bytes = b"answer", err: bytes = b""):
    return subprocess.CompletedProcess([], code, out, err)


def test_the_adapter_passes_its_timeout_and_returns_text(monkeypatch):
    calls = []

    def call(prompt, model, *, timeout):
        calls.append((prompt, model, timeout))
        return completed(out="é".encode())

    monkeypatch.setattr(model_call, "call_model", call)
    assert ask_model("prompt", MODEL) == "é"
    assert calls == [("prompt", MODEL, propose.PROPOSE_TIMEOUT_S)]


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (subprocess.TimeoutExpired("x", 1), "model-timeout"),
        (FileNotFoundError("command not found"), "model-not-found"),
        (PermissionError("denied"), "model-cannot-start"),
        (completed(code=2, err=b"synthetic"), "model-exit"),
        (completed(out=b" \n"), "model-empty"),
        (completed(out=b"\xff"), "model-not-utf8"),
    ],
)
def test_every_failed_call_is_not_read_with_its_reason(monkeypatch, result, reason):
    def call(*_args, **_kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(model_call, "call_model", call)
    item = SourceItem(WEEK_AHEAD, "item", DAY, "Buy XYZ below 40")
    found = read_item(item, ALIASES, ask_model, MODEL)
    assert (found.outcome, found.reason, found.statements) == (NOT_READ, reason, ())


def test_the_adapter_adds_the_hint_for_a_refused_flag(monkeypatch):
    refused = completed(code=1, err=b"error: unknown option '--restricted'")
    monkeypatch.setattr(model_call, "call_model", lambda *a, **k: refused)
    with pytest.raises(NotRead, match="No call is made without the flag"):
        ask_model("prompt", MODEL)


@pytest.mark.parametrize("model", ["other-model", "claude-", "claude-x y", ""])
def test_only_a_claude_model_is_asked(monkeypatch, model):
    monkeypatch.setattr(model_call, "call_model", lambda *a, **k: pytest.fail("called"))
    with pytest.raises(ValueError, match="must name a Claude model"):
        ask_model("prompt", model)


# --- Only plain letters and digits, and no code ---


@pytest.mark.parametrize(
    "hidden",
    [
        "n\u1d0ft",  # a small capital o
        "\u0131f",  # a dotless i
        "n\u00f3t",  # an accent
        "\uff14",  # a full-width digit
        "fine\x01",  # an ASCII control character
    ],
)
def test_a_character_outside_plain_ascii_refuses_in_a_sentence_and_a_heading(hidden):
    after = read(f"Buy XYZ at 40, {hidden} so")
    assert (after.reading, after.reason) == (None, "odd-character")
    above = written(f"## Levels {hidden} here\n\nBuy XYZ below 40.", "Buy XYZ below 40.")
    assert (above.reading, above.reason) == (None, "odd-character")


@pytest.mark.parametrize(
    "hidden",
    [
        "un\u2800less",  # a Braille blank
        "un\U0001d159less",  # an unseen musical symbol
        "no\u0332t",  # a combining mark that does not compose
        "n\u24det",  # a circled o
        "fine\u037e",  # a question mark that looks like a semicolon
    ],
)
def test_a_symbol_or_a_mark_outside_the_list_refuses(hidden):
    beside = read(f"Buy XYZ at 40. So {hidden} now")
    assert (beside.reading, beside.reason) == (None, "odd-character")
    above = written(f"## Levels {hidden} here\n\nBuy XYZ below 40.", "Buy XYZ below 40.")
    assert (above.reading, above.reason) == (None, "odd-character")


QUESTION_MARKS = "?\uff1f"


@pytest.mark.parametrize("mark", sorted(set(rules.ALLOWED_PUNCTUATION) - set(QUESTION_MARKS)))
def test_an_allowed_character_reads_in_a_harmless_place(mark):
    statement = read(f"Buy XYZ at 40. Fine {mark} here")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


@pytest.mark.parametrize("mark", QUESTION_MARKS)
def test_a_question_mark_has_its_own_reason(mark):
    assert read(f"Buy XYZ at 40. Fine {mark} here").reason == "question"


def test_every_other_ascii_character_is_odd():
    plain = {ch for ch in map(chr, range(128)) if not shapes.odd_character(ch)}
    letters = "abcdefghijklmnopqrstuvwxyz"
    listed = ".,;:!?'\"()[]/%$&+-=#*_"
    assert plain == {*letters, *letters.upper(), *"0123456789", " ", *listed}


# --- What cleaning takes out leaves a mark ---


@pytest.mark.parametrize("lost", ["\x0b", "\x0c", "\x1c", "\x85", "~~x~~"])
def test_what_is_taken_out_of_a_sentence_refuses_it(lost):
    cell = read(f"Buy XYZ below 40{lost}.", "Buy XYZ below 40")
    assert (cell.reading, cell.reason) == (None, "odd-character")
    for text in (
        f"Buy XYZ below 40{lost}.",
        f"{lost}Buy XYZ below 40.",
        f"- Buy XYZ below 40{lost}.",
        f"| Idea |\n|---|\n| Buy XYZ below 40{lost}. |",
    ):
        statement = written(text, "Buy XYZ below 40")
        assert (statement.reading, statement.reason) == (None, "odd-character"), text


@pytest.mark.parametrize("lost", ["\x0b", "\x0c", "\x1c"])
@pytest.mark.parametrize(
    "above", ["{}## Fine", "## Fine{}", "**Fine**{}", "Fine\n---{}", "Fine:{}", "- Fine{}\n  - So"]
)
def test_what_is_taken_out_of_a_governing_line_keeps_it_governing(above, lost):
    bullet = "\n    - " if above.startswith("- ") else "\n\n"
    text = f"{above.format(lost)}{bullet}Buy XYZ below 40."
    statement = written(text, "Buy XYZ below 40.")
    assert (statement.reading, statement.reason) == (None, "odd-character")


def test_a_tab_and_a_line_break_leave_no_mark():
    statement = written("Buy XYZ\tbelow 40.\r\n\r\nFine.", "Buy XYZ below 40.")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


# --- Indented code ---


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Words.\n\n    Buy XYZ below 40.", "odd-character"),
        ("Words.\n\n\tBuy XYZ below 40.", "odd-character"),
        ("Words.\n\n    Fine. Buy XYZ below 40.", "odd-character"),
        ("Words.\n\n    Fine\n\n    Buy XYZ below 40.", "odd-character"),
        ("Words.\n\n    - Fine\n    - Buy XYZ below 40.", "odd-character"),
        ("Words.\n\n    - Fine\n      Buy XYZ below 40.", "odd-character"),
        ("Words.\n\n    - Fine\n\n      Buy XYZ below 40.", "odd-character"),
        ("Words.\n\n    | Idea |\n    |---|\n    | Buy XYZ below 40. |", "odd-character"),
        # its text still counts for what it governs
        ("Words.\n\n    ## Fine\n\nBuy XYZ below 40.", "odd-character"),
        ("Words.\n\n    We skip these:\n\n- Buy XYZ below 40.", "odd-character"),
        # an indented mark opens no code block and ends none
        (
            "    ```\n\n## What not to do\n\n    ```\n\nBuy XYZ below 40.",
            "refused-word",
        ),
        ("```\n    ```\nBuy XYZ below 40.\n```", "quote-not-found"),
    ],
)
def test_indented_code_is_never_a_passage(text, reason):
    statement = written(text, "Buy XYZ below 40.")
    assert (statement.reading, statement.reason) == (None, reason)


@pytest.mark.parametrize(
    "text",
    [
        "- Buy XYZ below 40.\n\n    Fine so far.",
        "- Buy XYZ below 40.\n    Fine so far.",
        "- Fine\n\n    - Buy XYZ below 40.",
        "Fine\n    so far. Buy XYZ below 40.",
        "Words.\n\n    Fine\n\nBuy XYZ below 40.",
    ],
)
def test_an_indented_line_that_is_no_code_reads(text):
    statement = written(text, "Buy XYZ below 40.")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


@pytest.mark.parametrize(
    "block", ["```\n~~~\nNot this\n```", "````\n```\nNot this\n````", "~~~ text\nNot this\n~~~"]
)
def test_the_text_after_a_code_block_that_ended_reads(block):
    statement = written(f"{block}\n\nBuy XYZ below 40.", "Buy XYZ below 40.")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


def test_curly_quote_marks_and_dashes_stay_fine():
    statement = written(
        "## The \u201clevels\u201d \u2013 XYZ\u2019s \u2014 now\n\nBuy XYZ below 40.",
        "Buy XYZ below 40.",
    )
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


@pytest.mark.parametrize(
    "text",
    [
        "`Buy XYZ below 40.`",
        "We `buy` XYZ below 40.",
        "## The `levels`\n\n- Buy XYZ below 40.",
        "We ran `this. Buy XYZ below 40. Then that` today.",
    ],
)
def test_code_is_never_a_passage(text):
    quote = "XYZ below 40." if "`buy`" in text else "Buy XYZ below 40."
    statement = written(text, quote)
    assert (statement.reading, statement.reason) == (None, "odd-character")


@pytest.mark.parametrize(
    "text",
    [
        "```\n~~~\nBuy XYZ below 40.\n~~~\n```",
        "````\n```\nBuy XYZ below 40.\n```\n````",
        "```\n``` not the end\nBuy XYZ below 40.\n```",
        "```a``` here\n\n```\nBuy XYZ below 40.\n```",
    ],
)
def test_only_its_own_mark_ends_a_code_block(text):
    assert written(text, "Buy XYZ below 40.").reason == "quote-not-found"


def test_a_quote_copied_without_its_backticks_is_not_found():
    statement = written("We buy `XYZ` below 40.", "We buy XYZ below 40.")
    assert statement.reason == "quote-not-found"


@pytest.mark.parametrize(
    ("spoken", "reason"),
    [
        ("We buy XYZ below 40.\n\n`Fine`.", "transcript-window-refused"),
        (
            "We ran `code. Fine. Good. Nice. We buy XYZ below 40. Fine. Good. Nice` today.",
            "transcript-no-shape",
        ),
    ],
)
def test_code_in_a_transcript_does_not_confirm(spoken, reason):
    assert read("Buy XYZ below 40", transcript=spoken).reason == reason


# --- A date before a shape, two currencies, titles ---


@pytest.mark.parametrize("month", ["May", "March", "Sept."])
def test_a_bare_month_is_no_date(month):
    statement = read(f"{month} buy XYZ at $40.")
    assert (statement.reading, statement.reason) == (None, "no-shape")


@pytest.mark.parametrize(
    "date_text", ["May 5:", "5 May,", "May 2026", "March 5", "March 2026:", "5th of March"]
)
def test_a_month_with_a_day_or_a_year_is_a_date(date_text):
    statement = read(f"{date_text} buy XYZ at $40.")
    assert (statement.reason, statement.reading.price) == (None, Decimal(40))


def spoken_shape(text: str):
    return shapes.read_shape(text, shapes.tokenise(text, ALIASES), transcript=True)


@pytest.mark.parametrize(
    "text",
    [
        "We buy XYZ at $40 euros.",
        "We add XYZ between $40 and $44 euros.",
        "We add XYZ between 40 dollars and 44 euros.",
    ],
)
def test_two_currencies_in_one_shape_refuse(text):
    assert spoken_shape(text) == (None, "bad-price")


def test_a_sign_and_a_word_that_agree_are_one_currency():
    shape, reason = spoken_shape("We buy XYZ at $40 dollars.")
    assert (reason, shape.currency, shape.level) == (None, "dollar", Decimal(40))


@pytest.mark.parametrize("title", "Gov Sen Rep Gen Pres Lt Col Capt Sgt Hon Rev No".split())
def test_a_title_does_not_end_the_sentence(title):
    statement = written(f"Buy XYZ below 40, {title}. Not so.", "Buy XYZ below 40,")
    assert (statement.reading, statement.reason) == (None, "refused-word")


# --- The digest ---


def test_a_rule_of_a_type_the_digest_does_not_cover_is_an_error(monkeypatch):
    monkeypatch.setattr(rules, "EXTRA_WORDS", frozenset({"x"}), raising=False)
    with pytest.raises(TypeError, match="EXTRA_WORDS"):
        rules.rules_digest()


def test_the_answer_keys_are_in_the_digest(monkeypatch):
    before = rules.rules_digest()
    monkeypatch.setattr(rules, "ANSWER_KEYS", rules.ANSWER_KEYS[:-1])
    assert rules.rules_digest() != before


def test_bullets_nested_past_the_limit_are_refused_before_any_call():
    def nested(depth: int) -> str:
        return "\n".join(f"{' ' * level}- Words" for level in range(depth))

    limit = rules.MAX_BULLET_DEPTH
    for depth, outcome in ((limit, READ), (limit + 1, NOT_READ)):
        item = SourceItem(MV_ANALYST, "i", DAY, nested(depth), transcript="Words.")
        result = read_item(item, ALIASES, lambda *_: '{"passages": []}', MODEL)
        assert result.outcome == outcome


# --- Markup this reading does not know ---

NOT_KNOWN = "markup this reading does not know"
AVOID = "\n\n## What not to do\n\n"


def analysed(text: str, spoken: str = "We buy XYZ at 40.") -> tuple[ItemReading, int]:
    """An analysis read with a stand-in that finds "Buy XYZ at 40", and how often it was asked."""
    entry = {"quote": "Buy XYZ at 40", "symbol": "XYZ", "kind": "price", "side": "buy"}
    asked = []

    def ask(*_args):
        asked.append(1)
        return json.dumps({"passages": [entry]})

    item = SourceItem(MV_ANALYST, "item", DAY, text, transcript=spoken)
    return read_item(item, ALIASES, ask, MODEL), len(asked)


def check_not_read(result: ItemReading, asked: int) -> None:
    assert [s.reading for s in result.statements if s.reading is not None] == []
    found = (result.outcome, result.reason, result.detail, asked)
    assert found == (NOT_READ, "source-unreadable", NOT_KNOWN, 0)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            f"- ```\n  a\n  ```{AVOID}- ```\n  b\n  ```\n\nBuy XYZ at 40.", id="block-in-a-bullet"
        ),
        pytest.param(
            f"```\n<!--\n```{AVOID}```\n-->\n```\n\nBuy XYZ at 40.", id="comment-over-code-blocks"
        ),
        pytest.param("Buy XYZ at 40\n<!-- x -->\nunless it falls.", id="comment-on-its-line"),
        pytest.param("Buy XYZ at 40\n<!-- x\nunless it falls.", id="comment-never-closed"),
        pytest.param(
            "<details>\n<summary>What not to do</summary>\n\nBuy XYZ at 40.\n\n</details>",
            id="html-block",
        ),
        pytest.param("~~We thought:\n\nBuy XYZ at 40.\n\nSo far~~", id="struck-paragraphs"),
        pytest.param("- ~~Fine\n- Buy XYZ at 40\n- So far~~", id="struck-bullets"),
    ],
)
def test_markup_that_hides_a_meaning_makes_the_item_not_read(text):
    check_not_read(*analysed(text))


@pytest.mark.parametrize("text", ["```\n<!-- x -->\n```\n\nBuy XYZ at 40.", "Buy XYZ at 40. <!--"])
def test_a_comment_anywhere_makes_the_item_not_read(text):
    check_not_read(*analysed(text))


def test_a_comment_in_the_transcript_makes_the_item_not_read():
    check_not_read(*analysed("Buy XYZ at 40.", "We buy XYZ at 40.\n\n<!-- x -->\n\nFine."))


@pytest.mark.parametrize("opens", ["- ```", "* ~~~", "12) ````", "> ```", ">~~~", "- 1. ```"])
def test_a_fence_mark_after_a_list_or_quote_mark_makes_the_item_not_read(opens):
    check_not_read(*analysed(f"Buy XYZ at 40.\n\n{opens}"))


@pytest.mark.parametrize(
    "text",
    [
        "Buy XYZ at 40.\n\n```\na",
        "Buy XYZ at 40.\n\n```\na\n~~~",
        # a list that ends ends its code block too, which was never closed
        f"- Fine\n  ```\n  a{AVOID}- Fine\n  ```\n  b\n\nBuy XYZ at 40.",
        f"- Fine\n  ```\n  a{AVOID}- Fine\n  ```\n\nBuy XYZ at 40.",
    ],
)
def test_a_code_block_that_is_never_closed_makes_the_item_not_read(text):
    check_not_read(*analysed(text))


@pytest.mark.parametrize(
    "line",
    [
        "<p>",
        "</p>",
        "<!DOCTYPE html>",
        "<?x ?>",
        "    <p>",
        "- <details>",
        "So <b>far</b>.",
        "## Un<b></b>less it falls",
        "<brx>",
    ],
)
def test_a_tag_other_than_a_line_break_makes_the_item_not_read(line):
    check_not_read(*analysed(f"Buy XYZ at 40.\n\n{line}"))


def test_a_tag_over_several_paragraphs_makes_the_item_not_read():
    check_not_read(*analysed("So far <s>\n\nBuy XYZ at 40.\n\nWe thought </s>"))


@pytest.mark.parametrize("line", ["We ~~thought", "~~So~~ far ~~and", "| a | ~~b |", "So ~~~"])
def test_struck_out_text_left_open_on_its_line_makes_the_item_not_read(line):
    check_not_read(*analysed(f"Buy XYZ at 40.\n\n{line}"))


@pytest.mark.parametrize(
    "beside",
    [
        "```\n<b>\n~~\n- ~~~\n```",
        "~~~ text\n<b>\n~~~",
        "- Fine\n  ```\n  <b>\n\n    a\n  ```",
        "Fine<br>so <BR/> far <br />",
        "Fine ~~so~~ far &amp; 3 < 4.",
        "< 4 and <3",
    ],
)
def test_markup_the_reading_knows_leaves_the_rest_readable(beside):
    for text in (f"- Buy XYZ at 40\n\n## So\n\n{beside}", f"{beside}\n\n## So\n\n- Buy XYZ at 40"):
        result, asked = analysed(text)
        assert (result.outcome, asked) == (READ, 1)
        (statement,) = result.statements
        assert (statement.reason, statement.reading.price) == (None, Decimal(40))
