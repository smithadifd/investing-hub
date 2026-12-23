"""Read source items: the model points at passages, code reads the level or says why it cannot.

Invariant: a level leaves this module only when code itself read instrument, side and number from
a passage that matches one accepted shape and, for a podcast, from its transcript too. Everything
else is a statement with a reason and no level.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from hub.dry_run import passages, rules, shapes
from hub.dry_run.aliases import Alias
from hub.dry_run.propose import AskFn, NotRead, Proposal, build_prompt, parse_answer
from hub.producers.common import MV_ANALYST, ROW_UNCLEAR, SourceItem

READ = "read"
CANNOT_TELL = "cannot-tell"
NOT_READ = "not-read"


@dataclass(frozen=True)
class AliasResult:
    """How the source named the instrument, and for a name whether its level carries over."""

    named_by: str  # "ticker" or "name"
    carries: str | None  # for a name: "yes", "no" or "no-entry"


@dataclass(frozen=True)
class Reading:
    """One level as code read it: exactly one of price, low with high, or function is set."""

    instrument: str
    symbol: str | None  # None for a name with no alias entry
    side: str  # "buy" or "sell"
    kind: str  # "price", "target" or "range"
    price: Decimal | None
    low: Decimal | None
    high: Decimal | None
    function: shapes.Function | None
    currency: str | None  # as the source wrote it, None when it named none
    alias: AliasResult


@dataclass(frozen=True)
class Statement:
    """One proposed passage: a reading, or one reason from the closed list."""

    source: str
    item_id: str
    item_date: date
    item_state: str
    proposal: Proposal
    passage: str
    headings: tuple[str, ...]
    window: tuple[str, ...] | None
    reading: Reading | None
    reason: str | None

    def __post_init__(self) -> None:
        if (self.reading is None) == (self.reason is None):
            raise ValueError("a statement has a reading or a reason, never both")
        if self.reason is not None and self.reason not in rules.REASONS:
            raise ValueError(f"unknown reason: {self.reason}")

    @property
    def outcome(self) -> str:
        return READ if self.reading is not None else CANNOT_TELL


@dataclass(frozen=True)
class ItemReading:
    """One source item: read with its statements, or not read, or nothing to tell from it."""

    item: SourceItem
    outcome: str
    reason: str | None = None
    detail: str = ""
    dropped: int = 0
    statements: tuple[Statement, ...] = ()

    def __post_init__(self) -> None:
        known = {
            READ: (None,),
            CANNOT_TELL: rules.ITEM_REASONS,
            NOT_READ: rules.NOT_READ_REASONS,
        }
        if self.reason not in known[self.outcome]:
            raise ValueError(f"unknown reason for {self.outcome}: {self.reason}")


Judged = tuple[shapes.Shape | None, str | None]


def judge_passage(passage: passages.Passage, aliases: Sequence[Alias]) -> Judged:
    """The one shape a written passage holds, or the reason it gives no level."""
    texts = (*passage.sentences, *passage.headings)
    # Together the sentences also show a word that a sentence's end breaks up.
    whole = (*texts, passage.text)
    reason = shapes.forbidden(whole)
    if reason is not None:
        return None, reason
    tokens = [shapes.tokenise(text, aliases) for text in texts]
    read = [
        shapes.read_shape(text, tokens[at], transcript=False)
        for at, text in enumerate(passage.sentences)
    ]
    matched = [(at, shape) for at, (shape, _) in enumerate(read) if shape is not None]
    if not matched:
        reasons = [reason for _, reason in read if reason != "no-shape"]
        return None, reasons[0] if reasons else "no-shape"
    if len(matched) > 1:
        return None, "several-shapes"
    ((place, shape),) = matched
    named = {mention.key for text in texts for mention in shapes.find_mentions(text, aliases)}
    if shape.mention is None or named != {shape.mention.key}:
        return None, "second-instrument"
    if any(shapes.broken_name(text, aliases) for text in whole):
        return None, "second-instrument"
    for at, text in enumerate(texts):
        if shapes.other_number(text, tokens[at], shape.used if at == place else (), set()):
            return None, "other-number"
    return shape, None


def judge_quote(
    units: list[passages.Unit], quote: str, aliases: Sequence[Alias]
) -> tuple[passages.Passage | None, Judged]:
    """Find the quote and judge its passage. Several places must all give the same reading."""
    found = passages.find_passages(units, quote)
    if not found:
        return None, (None, "quote-not-found")
    judged = [judge_passage(passage, aliases) for passage in found]
    readings = {
        reason
        if shape is None
        else (shape.side, shape.kind, shape.level, shape.mention.key, shape.currency)
        for shape, reason in judged
    }
    if len(readings) > 1:
        return found[0], (None, "quote-in-several-places")
    return found[0], judged[0]


def _agrees(proposal: Proposal, shape: shapes.Shape) -> bool:
    mention = shape.mention
    named = {mention.written, mention.key}
    if mention.carries == shapes.CARRIES and mention.symbol is not None:
        named.add(mention.symbol)

    def plain(text: str) -> str:
        return shapes.symbol_key(" ".join(text.split()).removeprefix("$")).casefold()

    return (
        proposal.side == shape.side
        and proposal.kind == shape.kind
        and plain(proposal.symbol) in {plain(name) for name in named}
    )


@dataclass(frozen=True)
class Transcript:
    """A transcript's sentences with their tokens, read once for all of an episode's passages."""

    sentences: tuple[str, ...]
    tokens: tuple[list[shapes.Token], ...]


def read_transcript(text: str, aliases: Sequence[Alias]) -> Transcript:
    sentences = tuple(passages.transcript_sentences(text))
    return Transcript(sentences, tuple(shapes.tokenise(s, aliases) for s in sentences))


def _level_numbers(level: shapes.Level) -> set[Decimal]:
    if isinstance(level, shapes.Function):
        return {Decimal(level.days)}
    return set(level) if isinstance(level, tuple) else {level}


@dataclass(frozen=True)
class Spoken:
    """The transcript window that says the level, and how it names instrument and currency."""

    window: tuple[str, ...]
    mention: shapes.Mention
    currency: str | None


def check_transcript(
    written: shapes.Shape, transcript: Transcript, aliases: Sequence[Alias]
) -> tuple[Spoken | None, str | None]:
    """The first window that says the same level, or the reason there is none."""
    numbers = _level_numbers(written.level)
    key = written.mention.key
    other_side = rules.SELL if written.side == rules.BUY else rules.BUY
    opposite = {*rules.ACTIONS[other_side], *rules.LEVEL_NOUNS[other_side]}
    good: Spoken | None = None
    reasons: set[str] = set()
    for at, tokens in enumerate(transcript.tokens):
        if not numbers <= {token.value for token in tokens if token.kind == "number"}:
            continue
        span = range(
            max(0, at - rules.WINDOW_SENTENCES),
            min(len(transcript.sentences), at + rules.WINDOW_SENTENCES + 1),
        )
        window = tuple(transcript.sentences[i] for i in span)
        shape, _ = shapes.read_shape(transcript.sentences[at], tokens, transcript=True)
        used = shape.used if shape is not None else ()
        named = [
            mention
            for i in span
            for mention in shapes.find_mentions(transcript.sentences[i], aliases)
            # "yen" or "dollar" straight after the price is its currency, not an instrument.
            if i != at or (mention.start, mention.end) not in used
        ]
        same = [mention for mention in named if mention.key == key]
        # Where the number's sentence states a level, no sentence around it may turn it round;
        # elsewhere the number may be a count, so only its own sentence is asked.
        near = span if shape is not None else (at,)
        said = " ".join(transcript.sentences[i] for i in near)
        names = [(mention.start, mention.end) for mention in shapes.find_mentions(said, aliases)]
        if same and shapes.holds_word(said, opposite, names=names):
            return None, "transcript-opposite-side"
        if shape is None:
            reasons.add("transcript-no-shape")
            continue
        currencies = {written.currency, shape.currency} - {None}
        if (
            (shape.mention is not None and shape.mention.key != key)
            or (shape.side, shape.kind, shape.level) != (written.side, written.kind, written.level)
            or len(currencies) > 1
        ):
            reasons.add("transcript-other-level")
            continue
        if (
            not same
            or len(same) != len(named)
            or shapes.forbidden((" ".join(window),)) is not None
            or shapes.broken_name(" ".join(window), aliases)
            or any(
                shapes.other_number(
                    transcript.sentences[i], transcript.tokens[i], used if i == at else (), numbers
                )
                for i in span
            )
        ):
            reasons.add("transcript-window-refused")
            continue
        if good is None:
            by_name = [mention for mention in same if mention.named_by == shapes.BY_NAME]
            good = Spoken(window, (by_name or same)[0], shape.currency)
    if good is not None:
        return good, None
    for reason in ("transcript-window-refused", "transcript-other-level", "transcript-no-shape"):
        if reason in reasons:
            return None, reason
    return None, "transcript-number-absent"


def _reading(shape: shapes.Shape, spoken: Spoken | None) -> Reading:
    mention = shape.mention
    # Named by name in either text is named by name: that is the stricter answer.
    if spoken is not None and spoken.mention.named_by == shapes.BY_NAME:
        mention = spoken.mention
    level = shape.level
    low, high = level if isinstance(level, tuple) else (None, None)
    return Reading(
        instrument=mention.key,
        symbol=mention.symbol,
        side=shape.side,
        kind=shape.kind,
        price=level if isinstance(level, Decimal) else None,
        low=low,
        high=high,
        function=level if isinstance(level, shapes.Function) else None,
        currency=shape.currency or (spoken.currency if spoken is not None else None),
        alias=AliasResult(named_by=mention.named_by, carries=mention.carries),
    )


def read_item(item: SourceItem, aliases: Sequence[Alias], ask: AskFn, model: str) -> ItemReading:
    """Read one source item. ``ask`` is the proposing call; a test passes a stand-in."""
    if item.problem is not None:
        return ItemReading(item, NOT_READ, "source-unreadable", detail=item.problem)
    if item.state == ROW_UNCLEAR:
        return ItemReading(item, CANNOT_TELL, "status-unclear")
    if item.written is None:
        return ItemReading(item, CANNOT_TELL, "no-date")
    podcast = item.source == MV_ANALYST
    if podcast and item.transcript is None:
        return ItemReading(item, CANNOT_TELL, "no-transcript")
    if podcast and passages.too_deep(item.text):
        return ItemReading(item, NOT_READ, "source-unreadable", detail="bullets nested too deep")
    if podcast and passages.unknown_markup(item.text, item.transcript):
        detail = "markup this reading does not know"
        return ItemReading(item, NOT_READ, "source-unreadable", detail=detail)
    try:
        proposals, dropped = parse_answer(ask(build_prompt(item.text), model))
    except NotRead as exc:
        return ItemReading(item, NOT_READ, exc.reason, detail=exc.detail)
    units = passages.markdown_units(item.text) if podcast else [passages.cell_unit(item.text)]
    transcript = read_transcript(item.transcript, aliases) if podcast else None
    statements = tuple(
        _statement(item, proposal, units, transcript, aliases) for proposal in proposals
    )
    return ItemReading(item, READ, dropped=dropped, statements=statements)


def _statement(
    item: SourceItem,
    proposal: Proposal,
    units: list[passages.Unit],
    transcript: Transcript | None,
    aliases: Sequence[Alias],
) -> Statement:
    passage, (shape, reason) = judge_quote(units, proposal.quote, aliases)
    spoken = None
    if shape is not None and not _agrees(proposal, shape):
        reason = "model-disagrees"
    elif shape is not None and transcript is not None:
        spoken, reason = check_transcript(shape, transcript, aliases)
    return Statement(
        source=item.source,
        item_id=item.item_id,
        item_date=item.written,
        item_state=item.state,
        proposal=proposal,
        passage=passage.text if passage is not None else "",
        headings=passage.headings if passage is not None else (),
        window=spoken.window if spoken is not None else None,
        reading=_reading(shape, spoken) if shape is not None and reason is None else None,
        reason=reason,
    )
