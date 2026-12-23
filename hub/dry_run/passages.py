"""From a source text to passages: the sentence, bullet or cell a quote stands in, with everything
that governs it (every heading above it, the line that introduces its list, the bullets it hangs
under and those under it, a cell's column and row heading).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from hub.dry_run import rules

_QUOTE_MARKS = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u00b4": "'", "\u201c": '"', "\u201d": '"'}
)
# Stands where something was taken out. It is no allowed character, so what holds it refuses.
MARK = "\ufffd"
# Characters that cleaning would lose: every control character but the line break and the tab,
# the other line separators, and two that Unicode turns into a plain semicolon and a plain K.
_LOST = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\u037e\u212a]")
# Markup that can hide or change what another line says; see unknown_markup.
_COMMENT_MARK = "<!--"
_FENCE_INSIDE = re.compile(r"(?:(?:[-*+]|[0-9]{1,9}[.)])\s+|>\s*)+(?:`{3}|~{3})")
_HTML_TAG = re.compile(r"<(?!br ?/?>)[A-Za-z/!?]", re.I)
_STRUCK_PAIR = re.compile(r"~~.*?~~")
_STRUCK = re.compile(r"~~.*?(?:~~|\Z)", re.S)
_LINK = re.compile(r"\[([^\[\]]*)\]\([^()\s]*\)")
_EMPHASIS = (
    re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"),
    re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)"),
    re.compile(r"\*(?=\S)([^*]+?)(?<=\S)\*"),
    re.compile(r"(?<!\w)_(?=\S)([^_]+?)(?<=\S)_(?!\w)"),
)
CODE_INDENT = 4  # a line indented this far, after a blank one and outside a list, is code
_LIST_NUMBER = re.compile(r"\(?[0-9]{1,3}[.)]\s+")
_BULLET = re.compile(r"(?:[-*+]|[0-9]{1,3}[.)])\s+")
_HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*")
_ITEM = re.compile(r"(?:[-*+]|[0-9]{1,3}[.)])\s+(.*)")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
_RULE = re.compile(r"([-*_])(?:\s*\1){2,}")
_BOLD_LINE = re.compile(r"(?:\*\*[^*]+\*\*|__[^_]+__):?")
_TABLE_RULE = re.compile(r"\|?[\s:|-]*-[\s:|-]*")
_CELL_END = re.compile(r"(?<!\\)\|")
_SENTENCE_END = re.compile(r"([.!?]+)[\"')\]]*\s+")
_INITIALS = re.compile(r"(?:[^\W\d_]\.)*[^\W\d_]")
_SPEAKER = re.compile(r"([A-Z][\w.'-]*(?: [A-Z][\w.'-]*){1,3}): +")


def clean(text: str) -> str:
    """One line of plain text: straight quote marks and no paired emphasis.

    Struck-out words and control characters leave a mark. Backticks stay, so that code is
    refused and never read as ordinary text.
    """
    text = _LOST.sub(MARK, text)
    text = unicodedata.normalize("NFC", text).translate(_QUOTE_MARKS)
    text = _STRUCK.sub(MARK, text)
    text = _LINK.sub(r"\1", text)
    for pattern in _EMPHASIS:
        text = pattern.sub(r"\1", text)
    return " ".join(text.split())


def _lines(text: str) -> list[str]:
    """The lines, with a mark for each lost character."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _LOST.sub(MARK, text).splitlines()


def _kept(line: str, start: int, end: int, code: bool) -> str:
    """A part of a line; a mark outside the part, or a line of code, marks the part."""
    before = MARK if code or MARK in line[:start] else ""
    return before + line[start:end] + (MARK if MARK in line[end:] else "")


def split_cells(line: str) -> list[str]:
    r"""The cells of one Markdown table row. ``\|`` is a pipe inside a cell."""
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [cell.replace("\\|", "|").strip() for cell in _CELL_END.split(line)]


def split_sentences(text: str) -> list[str]:
    """The sentences of one cleaned text. In doubt it does not split: more text refuses more."""
    out: list[str] = []
    start = 0
    for match in _SENTENCE_END.finditer(text):
        following = text[match.end() : match.end() + 1]
        if not following or following.islower() or ".." in match.group(1):
            continue
        if match.group(1) == ".":
            words = text[start : match.start()].split()
            last = words[-1].lstrip("\"'([").lower() if words else ""
            if last in rules.NO_SENTENCE_END or _INITIALS.fullmatch(last):
                continue
        out.append(text[start : match.end()].strip())
        start = match.end()
    rest = text[start:].strip()
    if rest:
        out.append(rest)
    return out


@dataclass(frozen=True)
class Passage:
    """What is judged: the sentences the quote touches (all of a bullet or cell) and headings."""

    sentences: tuple[str, ...]
    headings: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        return " ".join(self.sentences)


@dataclass(frozen=True)
class Unit:
    """A paragraph, bullet or cell. ``whole`` makes all of it the passage, not one sentence."""

    sentences: tuple[str, ...]
    headings: tuple[str, ...]
    whole: bool


@dataclass
class _Block:
    kind: str  # heading, paragraph, item, cell, break, unknown
    parts: list[str]
    level: int = 0
    parent: _Block | None = None
    children: list[_Block] = field(default_factory=list)
    labels: tuple[str, ...] = ()
    depth: int = 0  # how deep a bullet is nested, 1 for an outermost one
    code: bool = False  # an indented code block

    @property
    def raw(self) -> str:
        return " ".join(self.parts).strip()

    @property
    def text(self) -> str:
        return _LIST_NUMBER.sub("", clean(self.raw), count=1) if self.numbered else clean(self.raw)

    @property
    def numbered(self) -> bool:
        return _LIST_NUMBER.match(clean(self.raw)) is not None


def _blocks(text: str) -> list[_Block]:
    out: list[_Block] = []
    paragraph: _Block | None = None
    items: list[_Block] = []  # the open bullets, outermost first; ``level`` is the indent
    columns: list[str] | None = None
    fence = ""  # the marks that opened the code block we are in
    opened = 0  # and how far they are indented
    quoted = blank = code = listed = False
    for raw in _lines(text):
        line = raw.expandtabs(4)
        # What a line is, is judged without its marks; its text keeps them.
        bare = line.replace(MARK, " ")
        stripped = bare.strip()
        indent = len(bare) - len(bare.lstrip())
        end = indent + len(stripped)
        if not fence:
            # A bullet in a code block is no list: what is indented under it is code too.
            listed = not code and bool(items) and items[0].level < indent
        far = indent >= CODE_INDENT and not listed
        # Indented that far a fence mark is text, and so is one after another character.
        marks = None
        if not far and MARK not in line[:indent]:
            marks = _FENCE.fullmatch(line[indent:].strip())
        if fence:
            # A line further out ends the list, and the code block in it was never closed.
            if listed and line.strip() and indent < opened:
                out.append(_Block("unknown", []))
            # Only the same mark, at least as long and alone on its line, ends a code block.
            if marks and marks.group(1).startswith(fence) and not marks.group(2).strip():
                fence = ""
            continue
        # Backticks with more backticks on the line are code within a line, not a block.
        if marks and not (marks.group(1)[0] == "`" and "`" in marks.group(2)):
            fence, opened = marks.group(1), indent
            paragraph, items, columns, quoted, code = None, [], None, False, False
            continue
        if (
            _FENCE_INSIDE.match(stripped)
            or _HTML_TAG.search(line)
            or "~~" in _STRUCK_PAIR.sub("", line)
        ):
            out.append(_Block("unknown", []))
        if not line.strip():
            paragraph, columns, quoted, blank = None, None, False, True
            continue
        after_blank, blank = blank, False
        was_code = code
        opens = after_blank or (paragraph is None and not items)
        code = far and (was_code or opens)
        if was_code and not code:
            items, columns = [], None
        if paragraph is not None and re.fullmatch(r"=+|-{2,}", stripped):
            paragraph.kind = "heading"
            paragraph.level = 1 if stripped[0] == "=" else 2
            paragraph.parts.append(_kept(line, indent, indent, code))
            paragraph = None
            continue
        if _RULE.fullmatch(stripped) and not code and MARK not in line:
            out.append(_Block("break", []))
            paragraph, items, columns, quoted = None, [], None, False
            continue
        heading = _HEADING.fullmatch(stripped)
        if heading:
            title = _kept(line, indent + heading.start(2), indent + heading.end(2), code)
            out.append(_Block("heading", [title], level=len(heading.group(1))))
            paragraph, items, columns, quoted = None, [], None, False
            continue
        if stripped.startswith("|"):
            paragraph, items, quoted = None, [], False
            cells = split_cells(line[indent:end])
            if code or MARK in line[:indent] + line[end:]:
                cells = [MARK + cell for cell in cells]
            if columns is None:
                columns = cells
            elif not _TABLE_RULE.fullmatch(stripped):
                for number, cell in enumerate(cells):
                    labels = (*columns[number : number + 1], *(cells[:1] if number else ()))
                    out.append(_Block("cell", [cell], labels=tuple(labels)))
            continue
        # A block quote is somebody's words: nothing in it can be read, nor what runs on from it.
        if stripped.startswith(">") or quoted:
            quoted = True
            paragraph, items, columns = None, [], None
            continue
        columns = None
        item = _ITEM.fullmatch(stripped)
        if item:
            while items and items[-1].level >= indent:
                items.pop()
            said = _kept(line, indent + item.start(1), indent + item.end(1), code)
            block = _Block("item", [said], level=indent, parent=items[-1] if items else None)
            if items:
                items[-1].children.append(block)
            items.append(block)
            block.depth = len(items)
            out.append(block)
            paragraph = None
            continue
        if items and after_blank:
            while items and items[-1].level >= indent:
                items.pop()
        said = _kept(line, indent, end, code)
        if items:
            items[-1].parts.append(said)
        elif paragraph is not None:
            paragraph.parts.append(said)
        else:
            paragraph = _Block("paragraph", [said], code=code)
            out.append(paragraph)
    if fence:
        out.append(_Block("unknown", []))
    return out


def _below(block: _Block) -> list[str]:
    out: list[str] = []
    for child in block.children:
        out += [child.text, *_below(child)]
    return out


def too_deep(text: str) -> bool:
    """Whether bullets are nested deeper than the rules allow. Walks without recursion."""
    return any(block.depth > rules.MAX_BULLET_DEPTH for block in _blocks(text))


def unknown_markup(text: str, transcript: str) -> bool:
    """Whether an analysis uses markup that can hide or change what another line says.

    A comment anywhere, in the transcript too; a fence mark after a list or quote mark, or a
    code block that is never closed; an HTML tag other than a line break; struck-out text that
    is not closed on its line. The block walk finds the last three, as it knows what is code.
    """
    if _COMMENT_MARK in text or _COMMENT_MARK in transcript:
        return True
    return any(block.kind == "unknown" for block in _blocks(text))


def markdown_units(text: str) -> list[Unit]:
    """Every paragraph, bullet and table cell of a Markdown text, each with what governs it."""
    units: list[Unit] = []
    headings: list[tuple[int, str]] = []
    intro: str | None = None  # the paragraph before a list or table, in the same section
    for block in _blocks(text):
        if block.kind == "unknown":  # such an item is not read at all
            continue
        if block.kind == "break":
            intro = None
            continue
        if block.kind == "heading":
            headings = [(level, title) for level, title in headings if level < block.level]
            headings.append((block.level, block.text))
            intro = None
            continue
        above = [title for _, title in headings]
        if block.kind == "paragraph":
            # A line in bold alone is used as a heading.
            if _BOLD_LINE.fullmatch(block.raw.replace(MARK, " ").strip()):
                headings = [(level, title) for level, title in headings if level < 7]
                headings.append((7, block.text))
                intro = None
                continue
            if intro is not None and intro.rstrip(f"{MARK} ").endswith(":"):
                above.append(intro)
            intro = block.text
            # A code span may run over several sentences: then all of them are the passage.
            code = block.code or "`" in block.text
            units.append(Unit(tuple(split_sentences(block.text)), tuple(above), whole=code))
            continue
        if intro is not None:
            above.append(intro)
        if block.kind == "cell":
            above += [clean(label) for label in block.labels]
        else:
            parents: list[str] = []
            parent = block.parent
            while parent is not None:
                parents.insert(0, parent.text)
                parent = parent.parent
            above += [*parents, *_below(block)]
        units.append(Unit(tuple(split_sentences(block.text)), tuple(above), whole=True))
    return units


def cell_unit(cell: str) -> Unit:
    """The whole text as one unit with nothing above it: a ledger's Call cell."""
    text = _LIST_NUMBER.sub("", clean(cell), count=1) if _LIST_NUMBER.match(clean(cell)) else cell
    return Unit(tuple(split_sentences(clean(text))), (), whole=True)


def find_passages(units: list[Unit], quote: str) -> list[Passage]:
    """The distinct passages the quote stands in; empty when code cannot find it."""
    wanted = clean(_BULLET.sub("", quote.strip(), count=1) if _BULLET.match(quote) else quote)
    if not wanted:
        return []
    out: list[Passage] = []
    for unit in units:
        text = " ".join(unit.sentences)
        at = text.find(wanted)
        while at != -1:
            if unit.whole:
                chosen = unit.sentences
            else:
                chosen, start = (), 0
                for sentence in unit.sentences:
                    if start < at + len(wanted) and at < start + len(sentence):
                        chosen = (*chosen, sentence)
                    start += len(sentence) + 1
            passage = Passage(chosen, unit.headings)
            if passage not in out:
                out.append(passage)
            at = text.find(wanted, at + 1)
    return out


def transcript_sentences(text: str) -> list[str]:
    """A transcript's sentences in order, without its headings and speaker names.

    A speaker name is two to four capitalised words and a colon that open at least two
    paragraphs. Any other label stays, and a sentence that starts with one matches no shape.
    """
    paragraphs: list[str] = []
    lines: list[str] = []
    for raw in [*_lines(text), ""]:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            lines.append(stripped)
            continue
        if lines:
            paragraphs.append(clean(" ".join(lines)))
            lines = []
    labels = [match.group(1) if (match := _SPEAKER.match(p)) else None for p in paragraphs]
    out: list[str] = []
    for paragraph, label in zip(paragraphs, labels, strict=True):
        if label is not None and labels.count(label) > 1:
            paragraph = paragraph[len(label) + 1 :].strip()
        # A paragraph with code in it stays whole, so no sentence inside a code span stands alone.
        out += [paragraph] if "`" in paragraph else split_sentences(paragraph)
    return out
