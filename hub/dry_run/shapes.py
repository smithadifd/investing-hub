"""Code's own reading of one sentence: the instrument, the side and the level, or a reason.

A sentence is read left to right against the accepted shapes in :mod:`hub.dry_run.rules`. There is
no guess and no repair: the first token that fits no shape refuses the sentence.
"""

from __future__ import annotations

import re
import string
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from itertools import pairwise

from hub.dry_run import rules
from hub.dry_run.aliases import Alias, fixed_names

BY_TICKER = "ticker"
BY_NAME = "name"
CARRIES = "yes"
CARRIES_NOT = "no"
NO_ENTRY = "no-entry"

_NUMBER = re.compile(r"(\$)?((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)(?![.,]?[0-9])(?!\w)")
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*(?!\w)")
_RUN = re.compile(r"\w+")
_LETTERS = re.compile(r"[^\W\d_]+")
# Two characters at least, so that "M&A;" is none.
_ENTITY = re.compile(r"&(?:#\w+|\w{2,});")
_CAPITALS = re.compile(r"(?<![\w$])[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?(?!\w)")
_DOLLAR_TICKER = re.compile(r"\$[A-Za-z]{1,5}(?:[.\-][A-Za-z]{1,2})?(?!\w)")
_QUESTION_MARKS = "?\u00bf\u037e\u061f\u203d\uff1f"


@dataclass(frozen=True)
class Mention:
    """One place an instrument is named. ``key`` is what makes two mentions the same instrument.

    A name whose level does not carry over to its symbol is another instrument than the symbol.
    ``readable`` is false for a single capital that no table explains: it is counted, never read.
    """

    start: int
    end: int
    written: str
    key: str
    symbol: str | None
    named_by: str
    carries: str | None = None
    readable: bool = True


@dataclass(frozen=True)
class Function:
    """An N-day low, high or average of daily closes, by name; its value is worked out later."""

    name: str
    days: int


Level = Decimal | tuple[Decimal, Decimal] | Function


@dataclass(frozen=True)
class Token:
    kind: str  # number, bad-number, word, instrument, mark
    text: str
    start: int
    end: int
    value: Decimal | None = None
    money: bool = False
    spelled: bool = False
    mention: Mention | None = None

    @property
    def word(self) -> str | None:
        return self.text if self.kind == "word" else None


@dataclass(frozen=True)
class Shape:
    """One accepted shape. ``mention`` is None when a stand-in ("it") took its place."""

    side: str
    kind: str
    level: Level
    mention: Mention | None
    currency: str | None
    used: tuple[tuple[int, int], ...]


class _No(Exception):
    """This sentence matches no shape; ``args[0]`` is the reason."""


def symbol_key(symbol: str) -> str:
    return symbol.replace("-", ".")


@cache
def _bounded(text: str, *, ignore_case: bool) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$]){re.escape(text)}(?!\w)", re.I if ignore_case else 0)


def find_mentions(text: str, aliases: Sequence[Alias]) -> list[Mention]:
    """Every instrument the text names, in order. The longest name at a place wins."""
    found: list[tuple[int, int, int, Mention | None]] = []

    def add(match: re.Match[str], rank: int, mention: dict | None) -> None:
        start, end = match.span()
        made = None
        if mention is not None:
            made = Mention(start=start, end=end, written=match.group(), **mention)
        found.append((start - end, rank, start, made))

    for alias in aliases:
        key = symbol_key(alias.symbol) if alias.carries_over else alias.name.casefold()
        name = {
            "key": key,
            "symbol": alias.symbol,
            "named_by": BY_NAME,
            "carries": CARRIES if alias.carries_over else CARRIES_NOT,
        }
        ticker = {
            "key": symbol_key(alias.symbol),
            "symbol": alias.symbol,
            "named_by": BY_TICKER,
        }
        for match in _bounded(alias.name, ignore_case=True).finditer(text):
            add(match, 0, name)
        for match in _bounded(alias.symbol, ignore_case=False).finditer(text):
            add(match, 1, ticker)
    for fixed in fixed_names():
        for match in _bounded(fixed, ignore_case=True).finditer(text):
            add(match, 2, dict(key=fixed, symbol=None, named_by=BY_NAME, carries=NO_ENTRY))
    for match in _DOLLAR_TICKER.finditer(text):
        symbol = match.group()[1:].upper()
        add(match, 3, dict(key=symbol_key(symbol), symbol=symbol, named_by=BY_TICKER))
    for short in rules.ABBREVIATIONS:
        if not short.isalpha():
            for match in _bounded(short, ignore_case=False).finditer(text):
                add(match, 4, None)
    for match in _CAPITALS.finditer(text):
        symbol = match.group()
        if (
            symbol in rules.ABBREVIATIONS
            or symbol in rules.COMMON_WORDS
            or symbol in rules.SINGLE_CAPITAL_WORDS
        ):
            add(match, 5, None)
            continue
        ticker = dict(key=symbol_key(symbol), symbol=symbol, named_by=BY_TICKER)
        add(match, 5, {**ticker, "readable": len(symbol) > 1})

    taken: list[tuple[int, int]] = []
    out: list[Mention] = []
    for length, _, start, mention in sorted(found, key=lambda item: item[:3]):
        end = start - length
        if any(start < b and a < end for a, b in taken):
            continue
        taken.append((start, end))
        if mention is not None:
            out.append(mention)
    return sorted(out, key=lambda mention: mention.start)


def tokenise(text: str, aliases: Sequence[Alias]) -> list[Token]:
    """The sentence as numbers, words, instruments and marks, spelled-out numbers included."""
    mentions = {mention.start: mention for mention in find_mentions(text, aliases)}
    tokens: list[Token] = []
    at = 0
    while at < len(text):
        if text[at].isspace():
            at += 1
            continue
        mention = mentions.get(at)
        if mention is not None:
            token = Token("instrument", mention.written, at, mention.end, mention=mention)
        elif match := _NUMBER.match(text, at):
            digits = match.group(2)
            token = Token(
                "number",
                digits,
                at,
                match.end(),
                value=Decimal(digits.replace(",", "")),
                money=match.group(1) is not None,
            )
        elif match := _WORD.match(text, at):
            # A fraction sign counts as a letter for the pattern; it is a number.
            kind = "bad-number" if any(ch.isnumeric() for ch in match.group()) else "word"
            token = Token(kind, match.group().casefold(), at, match.end())
        elif match := _RUN.match(text, at):
            numeric = any(ch.isnumeric() for ch in match.group())
            token = Token("bad-number" if numeric else "mark", match.group(), at, match.end())
        else:
            token = Token("mark", text[at], at, at + 1)
        tokens.append(token)
        at = token.end
    return _join_spelled(text, tokens)


def _join_spelled(text: str, tokens: list[Token]) -> list[Token]:
    ones, tens, scales = rules.NUMBER_ONES, rules.NUMBER_TENS, rules.NUMBER_SCALES
    numeric = {"zero", *ones, *tens, *scales}

    def word(at: int) -> str | None:
        return tokens[at].word if at < len(tokens) else None

    def mark(at: int) -> str | None:
        return tokens[at].text if at < len(tokens) and tokens[at].kind == "mark" else None

    def below_hundred(at: int) -> tuple[int, int] | None:
        first = word(at)
        if first in ones:
            return ones.index(first) + 1, at + 1
        if first not in tens:
            return None
        value = (tens.index(first) + 2) * 10
        unit = at + 2 if mark(at + 1) == "-" else at + 1
        if word(unit) in ones[:9]:
            return value + ones.index(word(unit)) + 1, unit + 1
        return value, at + 1

    def with_rest(value: int, at: int, reader) -> tuple[int, int]:
        rest = reader(at + 1) if word(at) == "and" else reader(at)
        return (value + rest[0], rest[1]) if rest else (value, at)

    def below_thousand(at: int) -> tuple[int, int] | None:
        head = (1, at + 1) if word(at) == "a" and word(at + 1) == "hundred" else below_hundred(at)
        if head is None or word(head[1]) != "hundred":
            return head
        return with_rest(head[0] * 100, head[1] + 1, below_hundred)

    def whole(at: int) -> tuple[int, int] | None:
        head = (1, at + 1) if word(at) == "a" and word(at + 1) == "thousand" else below_thousand(at)
        if head is None or word(head[1]) != "thousand":
            return head
        return with_rest(head[0] * 1000, head[1] + 1, below_thousand)

    def spelled(at: int) -> tuple[Decimal | None, int]:
        if word(at) == "zero":
            read = (0, at + 1)
        else:
            read = whole(at)
        if read is None:
            return None, at + 1
        value, end = str(read[0]), read[1]
        digits = ("zero", *ones[:9])
        if word(end) == "point" and word(end + 1) in digits:
            value, end = value + ".", end + 1
            while word(end) in digits:
                value, end = value + str(digits.index(word(end))), end + 1
        return Decimal(value), end

    def number_at(at: int) -> bool:
        return at < len(tokens) and (
            tokens[at].kind in ("number", "bad-number") or word(at) in numeric
        )

    out: list[Token] = []
    at = 0
    while at < len(tokens):
        token = tokens[at]
        if token.word in numeric or (token.word == "a" and word(at + 1) in scales):
            value, end = spelled(at)
        elif token.kind == "number" and word(at + 1) in numeric:
            value, end = None, at + 1
        else:
            out.append(token)
            at += 1
            continue
        # A number word that runs on ("forty two fifty") has no one reading.
        while number_at(end) or (mark(end) == "-" and number_at(end + 1)):
            value = None
            end += 1 if number_at(end) else 2
        stop = tokens[end - 1].end
        kind = "bad-number" if value is None else "number"
        out.append(
            Token(kind, text[token.start : stop].casefold(), token.start, stop, value, spelled=True)
        )
        at = end
    return out


# --- What may not stand anywhere in a passage ---


def odd_character(text: str) -> bool:
    """Anything but ASCII letters, digits, the space and the listed punctuation.

    An HTML entity is such a character written out ("&shy;"), so it is odd too.
    """
    allowed = {*string.ascii_letters, *string.digits, " ", *rules.ALLOWED_PUNCTUATION}
    for ch in text:
        if ch not in allowed:
            return True
    return _ENTITY.search(text) is not None


@dataclass(frozen=True)
class Piece:
    """One or more neighbouring runs of letters, written together in lower case."""

    letters: str
    runs: int
    start: int
    end: int


def joined(text: str, longest: int, start: int = 0) -> Iterator[Piece]:
    """Every run of letters from ``start`` on, and it with the runs after it, whatever is between.

    No piece is longer than ``longest`` letters, so a run opens at most that many pieces and the
    walk is linear in the text. Only lists that refuse may read this: a word of a shape is whole.
    """
    runs = [(m.start(), m.end(), m.group().casefold()) for m in _LETTERS.finditer(text, start)]
    for first in range(len(runs)):
        letters = ""
        for last in range(first, len(runs)):
            letters_after = len(letters) + len(runs[last][2])
            if letters_after > longest:
                break
            letters += runs[last][2]
            yield Piece(letters, last - first + 1, runs[first][0], runs[last][1])


Span = tuple[int, int]


def _inside(piece: Piece, spans: Sequence[Span]) -> bool:
    return any(start <= piece.start and piece.end <= end for start, end in spans)


def holds_word(
    text: str, words: Collection[str], *, start: int = 0, names: Sequence[Span] = ()
) -> bool:
    """Whether a listed word stands in the text, whole or broken up, outside the ``names``."""
    longest = max(len(word) for word in words)
    return any(
        piece.letters in words and not _inside(piece, names)
        for piece in joined(text, longest, start)
    )


def refused_word(text: str) -> bool:
    runs = _LETTERS.findall(text.casefold())
    before, last = rules.REFUSED_SUFFIX.split("'")
    if any(left.endswith(before) and right == last for left, right in pairwise(runs)):
        return True
    phrases = ("".join(phrase) for phrase in rules.REFUSED_PHRASES)
    return holds_word(text, {*rules.REFUSED_WORDS, *rules.REFUSED_WITHOUT_APOSTROPHE, *phrases})


def broken_name(text: str, aliases: Sequence[Alias]) -> bool:
    """Whether a listed instrument name stands here in pieces, or as one word when it is several."""
    names = [_LETTERS.findall(name.casefold()) for name in fixed_names()]
    names += [_LETTERS.findall(alias.name.casefold()) for alias in aliases]
    every = {"".join(name) for name in names if name}
    several = {"".join(name) for name in names if len(name) > 1}
    # What is found as a name is one already, spaces and marks included.
    found = [(mention.start, mention.end) for mention in find_mentions(text, aliases)]
    return any(
        piece.letters in (every if piece.runs > 1 else several) and not _inside(piece, found)
        for piece in joined(text, max(map(len, every)))
    )


def forbidden(texts: Iterable[str]) -> str | None:
    """The first reason in rule order that some text gives, or None."""
    texts = list(texts)
    if any(odd_character(text) for text in texts):
        return "odd-character"
    if any(ch in _QUESTION_MARKS for text in texts for ch in text):
        return "question"
    if any(refused_word(text) for text in texts):
        return "refused-word"
    return None


def _date_pattern() -> re.Pattern[str]:
    months = "|".join(sorted(rules.MONTHS, key=len, reverse=True))
    month = rf"\b(?:{months})\b\.?"
    day = r"(?:0?[1-9]|[12][0-9]|3[01])(?:st|nd|rd|th)?"
    year = r"(?:19|20)[0-9]{2}"
    end = r"(?![.,]?[0-9])(?!\w)"
    return re.compile(
        rf"(?<![\w$.,/-])[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}{end}"
        rf"|(?<![\w$.,/-])[0-9]{{1,2}}/[0-9]{{1,2}}/(?:{year}|[0-9]{{2}}){end}"
        rf"|(?:(?<![\w$.,/-]){day} (?:of )?)?{month}(?: {day}{end})?(?:,? {year}{end})?"
        rf"|\b[QH][1-4](?: {year}{end})?(?!\w)"
    )


def other_number(
    text: str, tokens: Sequence[Token], used: Sequence[tuple[int, int]], same: set[Decimal]
) -> bool:
    """Whether a number stands here that could be a price and is not the level's own.

    Dates, years after a time word and percentages are none. ``same`` holds values allowed again.
    """
    dates = [match.span() for match in _date_pattern().finditer(text)]

    def word(at: int) -> str | None:
        return tokens[at].word if 0 <= at < len(tokens) else None

    for at, token in enumerate(tokens):
        if token.kind not in ("number", "bad-number") or (token.start, token.end) in used:
            continue
        if any(start <= token.start and token.end <= end for start, end in dates):
            continue
        following = tokens[at + 1] if at + 1 < len(tokens) else None
        if following is not None and (
            (following.kind == "mark" and following.text == "%")
            or following.word in ("percent", "percentage")
            or (following.word == "per" and word(at + 2) == "cent")
        ):
            continue
        if token.kind == "number":
            if token.text == rules.IGNORED_LONE_NUMBER_WORD or token.value in same:
                continue
            before = at - 1
            if before >= 0 and tokens[before].kind == "mark" and tokens[before].text == "-":
                before -= 1
            if _bare_year(token) and word(before) in rules.YEAR_LEADS:
                continue
        return True
    return False


def _bare_year(token: Token) -> bool:
    return (
        not token.money
        and token.text.isdigit()
        and rules.FIRST_YEAR <= int(token.text) <= rules.LAST_YEAR
    )


# --- The shapes ---


class _Sentence:
    """A cursor over one sentence's tokens. Every step takes one part of a shape or refuses."""

    def __init__(self, text: str, tokens: list[Token], transcript: bool) -> None:
        self.text = text
        self.tokens = tokens
        self.transcript = transcript
        self.at = 0
        self.used: list[tuple[int, int]] = []
        self.currency: str | None = None
        self._skip_leads(text)

    def token(self, ahead: int = 0) -> Token | None:
        at = self.at + ahead
        return self.tokens[at] if at < len(self.tokens) else None

    def word(self, ahead: int = 0) -> str | None:
        token = self.token(ahead)
        return token.word if token is not None else None

    def mark(self, ahead: int = 0) -> str | None:
        token = self.token(ahead)
        return token.text if token is not None and token.kind == "mark" else None

    def take(self, words: Iterable[str]) -> str:
        word = self.word()
        if word is None or word not in words:
            raise _No("no-shape")
        self.at += 1
        return word

    def _skip_leads(self, text: str) -> None:
        date = _date_pattern().match(text)
        # A month on its own is no date: "May buy" says something else.
        if date is not None and any(ch.isdigit() for ch in date.group()):
            while (token := self.token()) is not None and token.end <= date.end():
                self.at += 1
            if self.mark() in (",", ":"):
                self.at += 1
        if self.transcript:
            while self.word() in rules.TRANSCRIPT_LEADS and not self.stand_in_noun():
                self.at += 1
                if self.mark() == ",":
                    self.at += 1
        elif self.word() in rules.WRITTEN_LEADS:
            self.at += 1

    def stand_in_noun(self) -> bool:
        return self.word() == "the" and self.word(1) in rules.STAND_IN_NOUNS

    def fillers(self) -> None:
        while self.word() in rules.FILLERS:
            self.at += 1

    def instrument(self, *, first: bool = False) -> Mention | None:
        """The instrument, or None for a stand-in. Nothing is skipped when it opens the shape."""
        while True:
            token = self.token()
            if token is not None and token.mention is not None and token.mention.readable:
                self.at += 1
                return token.mention
            if self.transcript:
                if self.word() in rules.STAND_INS:
                    self.at += 1
                    return None
                if self.stand_in_noun():
                    self.at += 2
                    return None
            if first or self.word() not in rules.FILLERS:
                raise _No("no-shape")
            self.at += 1

    def price(self) -> Decimal:
        token = self.token()
        if token is not None and token.kind == "bad-number":
            raise _No("bad-price")
        if token is None or token.kind != "number" or (token.spelled and not self.transcript):
            raise _No("no-shape")
        self.at += 1
        self.used.append((token.start, token.end))
        currency = None
        if self.transcript:
            following = self.token()
            if following is not None and following.text.casefold() in rules.CURRENCY_WORDS:
                currency = following.text.casefold()
                self.used.append((following.start, following.end))
                self.at += 1
        if not token.value or (token.text[0] == "0" and not token.text.startswith("0.")):
            raise _No("bad-price")
        if _bare_year(token) and currency is None:
            raise _No("maybe-a-year")
        if token.money and currency not in (None, "dollar", "dollars"):
            raise _No("bad-price")
        currency = "dollar" if token.money else (currency or "").removesuffix("s") or None
        if self.currency is not None and currency is not None and self.currency != currency:
            raise _No("bad-price")
        self.currency = self.currency or currency
        return token.value

    def function(self) -> Function | None:
        token = self.token()
        if token is None or token.kind != "number" or (token.spelled and not self.transcript):
            return None
        name_at = 3 if self.mark(1) == "-" else 2
        if self.word(name_at - 1) != "day" or self.word(name_at) not in rules.FUNCTIONS:
            return None
        days = token.value
        if token.money or days != int(days) or not 1 <= days <= rules.MAX_FUNCTION_DAYS:
            raise _No("bad-price")
        name = self.word(name_at)
        self.used.append((token.start, token.end))
        self.at += name_at + 1
        return Function(name=name, days=int(days))

    def level(self) -> Level:
        self.fillers()
        return self.function() or self.price()

    def end(self, side: str) -> None:
        """What may follow the price, then the sentence's end: no other text stands after it."""
        after = self.token()
        names = [(token.start, token.end) for token in self.tokens if token.mention is not None]
        if after is not None and holds_word(
            self.text, rules.TURNING_WORDS[side], start=after.start, names=names
        ):
            raise _No("turned-side")
        if self.word() == "a" and self.word(1) == "share":
            self.at += 2
        elif self.word() == rules.AFTER_PRICE_NOUN:
            self.at += 1
        if self.word() == "or" and self.word(1) in rules.AFTER_PRICE_OR[side]:
            self.at += 2
        last = self.at == len(self.tokens) - 1 and self.mark() in (".", "!")
        if self.token() is not None and not last:
            raise _No("word-after-price")

    def read(self) -> Shape:
        for side in rules.SIDES:
            if self.word() in rules.ACTIONS[side]:
                self.at += 1
                return self._action(side)
            if self.word() in rules.LEVEL_NOUNS[side]:
                noun = self.take(rules.LEVEL_NOUNS[side])
                self.fillers()
                self.take(rules.NOUN_PREPOSITIONS)
                mention = self.instrument()
                self.fillers()
                return self._linked(side, noun, mention)
        mention = self.instrument(first=True)
        self.fillers()
        for side in rules.SIDES:
            if self.word() in rules.LEVEL_NOUNS[side]:
                noun = self.take(rules.LEVEL_NOUNS[side])
                self.fillers()
                return self._linked(side, noun, mention)
        raise _No("no-shape")

    def _action(self, side: str) -> Shape:
        mention = self.instrument()
        self.fillers()
        if self.word() in rules.RANGE_OPENERS:
            self.at += 1
            self.fillers()
            low = self.price()
            self.fillers()
            self.take(rules.RANGE_JOINERS)
            self.fillers()
            high = self.price()
            self.end(side)
            if low >= high:
                raise _No("bad-range")
            return self._shape(side, rules.RANGE, (low, high), mention)
        self.take(rules.DIRECTIONS[side])
        level = self.level()
        self.end(side)
        return self._shape(side, rules.PRICE, level, mention)

    def _linked(self, side: str, noun: str, mention: Mention | None) -> Shape:
        if self.take(rules.LINK_WORDS) == "is":
            self.fillers()
            if self.word() == "at":
                self.at += 1
        level = self.level()
        self.end(side)
        kind = rules.TARGET if noun == rules.TARGET_NOUN else rules.PRICE
        return self._shape(side, kind, level, mention)

    def _shape(self, side: str, kind: str, level: Level, mention: Mention | None) -> Shape:
        return Shape(side, kind, level, mention, self.currency, tuple(self.used))


def read_shape(
    text: str, tokens: list[Token], *, transcript: bool = False
) -> tuple[Shape | None, str | None]:
    """The one shape this sentence matches, or why it matches none."""
    try:
        return _Sentence(text, tokens, transcript).read(), None
    except _No as exc:
        return None, exc.args[0]
