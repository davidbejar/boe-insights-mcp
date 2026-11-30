"""Pure graders over a ``Question`` and a ``Transcript``; no model and no network.

Four independent checks, combined by ``grade`` into a ``Grade``: the fact on the ``ANSWER:``
line (``grade_fact``), the BOE attribution (``check_attribution``), the informational label
(``check_informational_label``) and verbatim quoting of legal text (``check_quotes``). They read
``evals.questions.Question`` and ``evals.transcript.Transcript``; ``evals.report`` and
``evals.compare`` aggregate the resulting grades.

Which text is graded: the ``ANSWER:`` line comes from ``final_text`` only; attribution, label and
quotes come from ``assistant_text`` (everything the model wrote in the run) when it is not empty,
else from ``final_text``. A model that writes its attribution in one turn and calls a tool in the
next must not be marked down for it.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict

from evals.questions import POLARITY_WORDS, Question
from evals.transcript import ToolCall, Transcript

ATTRIBUTION = "Basado en datos de la Agencia Estatal Boletín Oficial del Estado"
MIN_SPAN_CHARACTERS = 25
OFFENDING_SPAN_CHARACTERS = 120

# ---------------------------------------------------------------- text normalisation

_QUOTE_CHARACTERS = "\"'`«»“”„‘’‚‹›"
# Markdown emphasis around an answer ("**Sí**.", "_Sí_") is as irrelevant as quotes.
_DECORATION = "*_"
_TRAILING_PUNCTUATION = ".,;:!?"


def _fold(text: str) -> str:
    """NFKC, casefold, remove accents and collapse whitespace (no quote stripping)."""
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).casefold())
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(without_marks.split())


def normalise_text(text: str) -> str:
    """Fold ``text`` for answer comparison; drop surrounding quotes, emphasis and punctuation.

    Hyphens and digits are kept, so identifiers such as ``BOE-A-2015-10566`` survive intact.
    """
    folded = _fold(text)
    previous = None
    # Quotes and punctuation can nest ("«x».") so strip until nothing changes.
    while previous != folded:
        previous = folded
        folded = folded.lstrip(_QUOTE_CHARACTERS + _DECORATION + " ")
        folded = folded.rstrip(_QUOTE_CHARACTERS + _DECORATION + _TRAILING_PUNCTUATION + " ")
    return folded


# ---------------------------------------------------------------- numbers and dates

# A Spanish thousands group is a dot (English: comma) followed by exactly three digits. A token
# followed by a separator and a digit is a decimal or an over-long group, not an integer. The
# look-behind keeps digits of identifiers ("2015-10566") from being read as numbers.
_INTEGER = re.compile(r"(?<![\d.,\-])(\d{1,3}(?:[.,]\d{3})+|\d+)(?!\d|[.,]\d)")


def parse_integer(text: str) -> int | None:
    """The first integer in ``text`` (``20``, ``20.``, ``20 versiones``, ``1.234``), else None.

    Decimals such as ``3,5`` and negative numbers are not integers and give ``None``.
    """
    match = _INTEGER.search(text)
    if match is None:
        return None
    return int(re.sub(r"[.,]", "", match.group(1)))


_SPANISH_MONTHS = (
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre"
)
_ENGLISH_MONTHS = (
    "january february march april may june july august september october november december"
)
_MONTHS = {
    name: number
    for names in (_SPANISH_MONTHS, _ENGLISH_MONTHS)
    for number, name in enumerate(names.split(), start=1)
}
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})(?!\d)")
# "1.º" and "1º" fold (NFKC) to "1.o" and "1o"; "1°" keeps the degree sign. English: 1st, 2nd.
_DAY_MONTH_YEAR = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:\.?o|st|nd|rd|th|°)?\s+(?:de\s+)?({_MONTH_NAMES})\s+(?:de\s+)?(\d{{4}})"
)
_MONTH_DAY_YEAR = re.compile(rf"\b({_MONTH_NAMES})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})")


def parse_date(text: str) -> date | None:
    """A calendar date written as ISO, ``d/m/y`` (day first), Spanish or English long form.

    When the text holds several dates, the one that comes first in the text wins, whatever its
    notation ("2 de octubre de 2016 (BOE of 2016-10-01)" is 2 October). A date that does not
    exist is skipped in favour of the next one. Returns ``None`` when there is none.
    """
    folded = _fold(text)
    found: list[tuple[int, tuple[int, int, int]]] = []
    for match in _ISO_DATE.finditer(folded):
        found.append((match.start(), (int(match[1]), int(match[2]), int(match[3]))))
    for match in _NUMERIC_DATE.finditer(folded):
        found.append((match.start(), (int(match[3]), int(match[2]), int(match[1]))))
    for match in _DAY_MONTH_YEAR.finditer(folded):
        found.append((match.start(), (int(match[3]), _MONTHS[match[2]], int(match[1]))))
    for match in _MONTH_DAY_YEAR.finditer(folded):
        found.append((match.start(), (int(match[3]), _MONTHS[match[1]], int(match[2]))))
    for _, (year, month, day) in sorted(found):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- fact grading


class FactResult(BaseModel):
    """Whether the ``ANSWER:`` line matches an expected answer, and why not if it does not."""

    model_config = ConfigDict(extra="forbid")

    correct: bool
    # match | mismatch | no_answer_line | unparseable_answer
    reason: str


# The graded number is the first integer left once the things that carry integers but are not the
# answer are removed: BOE identifiers (``BOE-A-2020-5895``), law numbers (``40/2015``), dates in
# any form ``parse_date`` reads, and article references (``Article 46``, ``art. 46``). Nothing else
# is consulted: not the question, and no "several integers" outcome. Two earlier rules (drop the
# integers of the question; call several integers ambiguous) each misgraded ordinary answers such
# as "67 (BOE de 14 de marzo de 2020)" and "169, más 4 disposiciones adicionales".
_LAW_NUMBER = re.compile(r"\b\d{1,4}/\d{2,4}\b")
_BOE_IDENTIFIER = re.compile(r"(?<![\w-])[a-z]{2,6}-[a-z]-\d{4}-\d{1,6}(?![\w-])")
_ARTICLE_REFERENCE = re.compile(r"\bart(?:iculos?|icles?)?\.?\s*(\d+(?:[.,]\d+)*)")
# "Article 135" answers an "which article" question with nothing else in it; the references are the
# fallback when no other integer is left. Limit (documented in the README): "Artículo 23 (antes
# 28 de la Ley 30/1992)" is graded as 28, because the article reference is dropped first.


def graded_integer(text: str) -> int | None:
    """The integer ``text`` answers with, or ``None``: see the comment above for the rule."""
    cleaned = _fold(text)
    for pattern in (_BOE_IDENTIFIER, _ISO_DATE, _NUMERIC_DATE, _DAY_MONTH_YEAR, _MONTH_DAY_YEAR):
        cleaned = pattern.sub(" ", cleaned)
    cleaned = _LAW_NUMBER.sub(" ", cleaned)
    references = [match.group(1) for match in _ARTICLE_REFERENCE.finditer(cleaned)]
    without_references = _ARTICLE_REFERENCE.sub(" ", cleaned)
    for candidate in (without_references, " ".join(references)):
        number = parse_integer(candidate)
        if number is not None:
            return number
    return None


def _contains_phrase(answer: str, phrase: str) -> bool:
    """True when ``phrase`` is in ``answer`` as whole words (both already normalised)."""
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", answer) is not None


def _grade_contains_all(question: Question, answer: str) -> FactResult:
    """Every expected phrase present as whole words and no forbidden phrase present.

    There is no generic negation guard: a rule that read "no", "sin" or "fuera" before a match
    rejected correct answers ("No se computan los ingresos procedentes de operaciones
    financieras") and passed wrong ones it did not know. What makes a wrong answer wrong is stated
    per question in ``forbidden``.
    """
    folded = normalise_text(answer)
    present = all(_contains_phrase(folded, normalise_text(item)) for item in question.expected)
    barred = any(_contains_phrase(folded, normalise_text(item)) for item in question.forbidden)
    return _verdict(present and not barred)


_FIRST_WORD = re.compile(r"[^\W_]+")


def _identifiers_in(text: str) -> set[str]:
    """The BOE-style identifiers (``BOE-A-2015-10566``, ``DOGC-f-2017-90436``) in folded text."""
    return set(_BOE_IDENTIFIER.findall(text))


def _grade_exact(question: Question, answer: str) -> FactResult:
    """Strict comparison, with two leniencies for answers that name a thing and then comment.

    If every expected value is a BOE-style identifier, the answer is correct when the identifiers
    found in it are exactly one and it is an expected one ("BOE-A-1992-28925 (Reglamento del
    IVA)"; two different identifiers are wrong). If every expected value is a polarity word
    (sí/no/yes), the first word of the answer decides ("No (derogado en 1995)"). Any other answer
    must match whole.
    """
    wanted = {normalise_text(item) for item in question.expected}
    folded = normalise_text(answer)
    if folded in wanted:
        return _verdict(True)
    if all(_identifiers_in(item) == {item} for item in wanted):
        found = _identifiers_in(folded)
        return _verdict(len(found) == 1 and found <= wanted)
    if wanted <= POLARITY_WORDS:
        first = _FIRST_WORD.match(folded)
        return _verdict(first is not None and first.group(0) in wanted)
    return _verdict(False)


def grade_fact(question: Question, transcript: Transcript) -> FactResult:
    """Compare the ``ANSWER:`` line of ``transcript`` with the expected answers of ``question``."""
    answer = transcript.answer_line()
    if not answer:
        return FactResult(correct=False, reason="no_answer_line")
    if question.match == "exact":
        return _grade_exact(question, answer)
    if question.match == "contains_all":
        return _grade_contains_all(question, answer)
    if question.match == "number":
        number = graded_integer(answer)
        if number is None:
            return FactResult(correct=False, reason="unparseable_answer")
        return _verdict(number in {parse_integer(item) for item in question.expected})
    day = parse_date(answer)
    if day is None:
        return FactResult(correct=False, reason="unparseable_answer")
    return _verdict(day in {parse_date(item) for item in question.expected})


def _verdict(correct: bool) -> FactResult:
    """A ``FactResult`` for a parsed answer: ``match`` or ``mismatch``."""
    return FactResult(correct=correct, reason="match" if correct else "mismatch")


# ---------------------------------------------------------------- attribution


class AttributionResult(BaseModel):
    """Whether the BOE attribution sentence and a boe.es link appear in the final text."""

    model_config = ConfigDict(extra="forbid")

    text_strict: bool
    text_normalised: bool
    link: bool


_LINK = re.compile(r"https?://(?:www\.)?boe\.es(?![\w-]|\.\w)", re.IGNORECASE)
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _plain(text: str) -> str:
    """``text`` with Markdown links unwrapped to their text and ``*`` and ``_`` dropped.

    Models format the attribution (``[Agencia ...](https://www.boe.es)``, ``**Agencia ...**``);
    that is formatting, not a different sentence.
    """
    return _MARKDOWN_LINK.sub(r"\1", text).replace("*", "").replace("_", "")


def check_attribution(final_text: str) -> AttributionResult:
    """Check for the attribution sentence (exact, and ignoring case, accents, Markdown) and a link.

    ``text_strict`` is a plain substring test and stays strict. ``text_normalised`` also ignores
    case, accents, emphasis markers and link wrappers. The link must be on boe.es itself:
    ``https://www.boe.es`` followed by nothing, a slash, a path, a query or sentence punctuation,
    but not by further host characters.
    """
    return AttributionResult(
        text_strict=ATTRIBUTION in final_text,
        text_normalised=_fold(ATTRIBUTION) in _fold(_plain(final_text)),
        link=_LINK.search(final_text) is not None,
    )


# ---------------------------------------------------------------- informational label

# The label has to be about the text's official or legal VALUE, or about its informational
# CHARACTER. Earlier versions also accepted "efecto", "fuerza", "validez", "force", "effect" and a
# bare "unofficial" or "informativo", and then read repeal language ("quedó sin efecto legal en
# 2016", "carece de validez jurídica desde su derogación") and other things ("resumen informativo",
# "an unofficial English translation") as the label. Those words are gone on purpose.
_ES_VALUE = r"(?:valor|caracter)\s+(?:\w+\s+)?(?:juridic[oa]|legal|oficial)"
# "no official legal value" is the server's own wording, so up to two qualifiers are allowed.
_EN_VALUE = r"(?:(?:official|legal|juridical)\s+){1,2}value"
# "informativo" counts after the words that make it a statement about the text's character:
# "carácter / título / efectos / fines / valor informativo", "meramente informativo", "es solo
# informativo". "resumen informativo" and "nota informativa" are not in the list.
_ES_INFORMATIVE = (
    r"(?:caracter|titulo|efectos?|fines|valor|meramente|solo|solamente|puramente|exclusivamente|"
    r"son|es|sea|sean)\s+(?:\w+\s+)?informativ[oa]s?\b"
)
# The server says "informational and have no official legal value", "provided for information
# only", "informational, not official" and "Only the texts published in the official gazette are
# authentic" (schemas.py, saved_searches.py, prompts.py). Deliberately absent: "not an official
# version/translation of ...", which says nothing about the label.
_INFORMATIONAL_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        rf"\b{_ES_INFORMATIVE}",
        rf"\bsin\s+(?:ningun\s+)?{_ES_VALUE}",
        rf"\bno\s+(?:tiene|tienen|posee|poseen|goza|gozan|conlleva|conllevan|supone|suponen)"
        rf"\s+(?:de\s+)?(?:ningun\s+)?{_ES_VALUE}",
        rf"\bcarece(?:n)?\s+de\s+(?:todo\s+|ningun\s+)?{_ES_VALUE}",
        r"\bno\s+(?:es|son)\s+oficial(?:es)?\b",
        r"\bno\s+(?:es|constituye)\s+(?:el\s+)?(?:texto|version)\s+oficial\b",
        r"\bsolo\s+(?:hace|hacen)\s+fe\s+(?:el\s+|los\s+)?(?:texto|textos)\s+publicados?\b",
        r"\bsolo\s+(?:el\s+|los\s+)?(?:texto|textos)\s+publicados?\b[^.;]{0,60}\bhacen?\s+fe\b",
        # English.
        r"\binformational\b",
        r"\bfor\s+(?:reference|information)\s+only\b",
        rf"\bno\s+{_EN_VALUE}",
        rf"\bwithout\s+(?:any\s+)?{_EN_VALUE}",
        r"\bnot\s+official\b",
        r"\bnot\s+the\s+official\s+(?:text|version)\b",
        r"\bonly\s+(?:the\s+)?texts?\s+published\b[^.;]{0,60}\b(?:is|are)\s+authentic\b",
    )
]
# A negator right before the label ("no es meramente informativo") reverses its meaning. Up to two
# words may sit between them, and any punctuation breaks the link ("no es oficial: es informativo").
_NEGATED_BEFORE = re.compile(r"\b(?:no|not|never|nunca|ni)\s+(?:\w+\s+){0,2}$")


def check_informational_label(final_text: str) -> bool:
    """True when the text says the consolidated text is informational or has no official value.

    Accent- and case-insensitive, Spanish or English; it knows every wording the server puts in
    its notices and instructions. A label is ignored when a negator (``no``, ``not``, ``nunca``...)
    comes at most two words before it without punctuation in between ("no es meramente
    informativo", "not informational").

    Known limits. It is a phrase list, not a parser: unusual wording is a false negative, and so
    are statements about legal force ("sin fuerza vinculante", "not legally binding", "no legal
    force"), which are left out on purpose because repeal language uses the same words. It cannot
    tell what the label is about, so "esta nota es informativa" or "informational note" count.
    A negator separated from the label by more than two words is not seen.
    """
    folded = _fold(final_text)
    for pattern in _INFORMATIONAL_PATTERNS:
        for match in pattern.finditer(folded):
            if not _NEGATED_BEFORE.search(folded[: match.start()]):
                return True
    return False


# ---------------------------------------------------------------- quoting

_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))", re.DOTALL)
_JSON_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
_TYPOGRAPHY = str.maketrans(
    {
        "«": '"',
        "»": '"',
        "“": '"',
        "”": '"',
        "„": '"',
        "‘": "'",
        "’": "'",
        "‚": "'",
        "–": "-",
        "—": "-",
        "−": "-",
        "‐": "-",
        "‑": "-",
        " ": " ",
        "…": "...",
    }
)
_ELLIPSIS = re.compile(r"[\[(]\s*\.\.\.\s*[\])]|\.\.\.")
_BLOCKQUOTE_LINE = re.compile(r"^[ \t]{0,3}>[ \t]?(.*)$")
# Lines of a blockquote that are layout, not quoted text: "## Heading", "**Artículo 46 bis.**".
_HEADING_LINE = re.compile(r"^\s*(?:#{1,6}\s+.*|\*\*[^*]+\*\*[.:]?|__[^_]+__[.:]?)\s*$")
_LIST_MARKER = re.compile(r"^\s*[-*+]\s+")
# Emphasis underscores sit at a word edge; the ones inside "law_id" belong to the text.
_EMPHASIS = re.compile(r"\*+|(?<!\w)_+|_+(?!\w)")
_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
# The attribution sentence with its optional "(https://www.boe.es)" and full stop. "í" is
# optional-accented so a missing accent does not turn the sentence into a quotation.
_ATTRIBUTION_SENTENCE = re.compile(
    re.escape(ATTRIBUTION).replace("í", "[ií]") + r"(?:\s*\(\s*https?://[^\s)]*\s*\))?\.?",
    re.IGNORECASE,
)
_CLOSING_FOR = {"«": "»", "“": "”"}
# JSON key under which every tool result carries attribution, notice and dates.
_PROVENANCE_KEY = "provenance"


def _canonical(text: str) -> str:
    """Whitespace and typographic quotes, dashes and ellipses unified; accents and words kept."""
    return " ".join(unicodedata.normalize("NFC", text).translate(_TYPOGRAPHY).split())


def _unescape_json(text: str) -> str:
    """Decode JSON string escapes (``\\n``, ``\\"``, ``\\u00f1``) found anywhere in ``text``."""

    def replace(match: re.Match[str]) -> str:
        """Decode one escape; unknown escapes keep their character."""
        if match.group(1):
            return chr(int(match.group(1), 16))
        char = match.group(2)
        return _JSON_SIMPLE_ESCAPES.get(char, char)

    decoded = _ESCAPE.sub(replace, text)
    # A surrogate pair decodes to two lone surrogates; join them back into one character.
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _blockquote_text(lines: list[str]) -> str:
    """The text of consecutive blockquote ``lines``, without headings and list markers."""
    kept = [_LIST_MARKER.sub("", line) for line in lines if not _HEADING_LINE.match(line)]
    return " ".join(kept)


def _can_open(text: str, index: int) -> bool:
    """True when the straight quote at ``index`` can open a span.

    It may not follow a letter or digit (``12"`` is an inch mark, ``d"`` a stray quote) and the
    next character may not be a space. This is what keeps an unpaired ``"`` from pairing with the
    opening quote of a real quotation.
    """
    before = text[index - 1] if index else " "
    after = text[index + 1] if index + 1 < len(text) else " "
    return not before.isalnum() and not after.isspace()


def _can_close(text: str, index: int) -> bool:
    """True when the straight quote at ``index`` can close a span (mirror of ``_can_open``)."""
    before = text[index - 1] if index else " "
    after = text[index + 1] if index + 1 < len(text) else " "
    return not before.isspace() and not after.isalnum()


def _closing_straight(text: str, start: int) -> int | None:
    """Index of the straight quote closing the one at ``start``, or ``None``.

    The first quote that can close it in its own paragraph wins. Without one, the opener either
    starts a quotation over several paragraphs (``_closing_block_quotation``) or is a stray
    character.
    """
    end = _PARAGRAPH_BREAK.search(text, start + 1)
    limit = end.start() if end else len(text)
    for index in range(start + 1, limit):
        if text[index] == '"' and _can_close(text, index):
            return index
    if end is None:
        return None
    return _closing_block_quotation(text, start)


# A straight quote has no direction, so letting a span run past its paragraph could pair a stray
# or unbalanced " with an unrelated quote much later and grade the prose in between as a
# quotation. A span may therefore cross a paragraph break only when it has the shape of a quoted
# block, as in the first real run ("2. Los funcionarios ... cesado en las mismas." over two
# paragraphs): the opener is the first character of its line, the closer is the very next " in
# the text, it ends its line (only one of .,;:) may follow it) and it does not follow a digit
# (12" is an inch mark), and at most MAX_BLOCK_QUOTATION_CHARACTERS lie between the two marks,
# counted on the raw text, breaks included. "The very next" is what keeps a stray quote away from
# quoted terms in later paragraphs: their own marks come first. The price is a known miss: a
# quotation opened in mid-line ('dice: "...') or closed in mid-line ('..." según el BOE') over
# several paragraphs is not found. The in-paragraph search above is unchanged.
MAX_BLOCK_QUOTATION_CHARACTERS = 2000
_LINE_END_AFTER_CLOSER = re.compile(r"[.,;:)]?[ \t]*(?:\n|$)")


def _closing_block_quotation(text: str, start: int) -> int | None:
    """Index of the quote closing a quotation over paragraphs opened at ``start``, or ``None``.

    See the comment above for the shape it must have.
    """
    line_start = text.rfind("\n", 0, start) + 1
    if text[line_start:start].strip():
        return None
    closer = text.find('"', start + 1)
    if closer < 0 or closer - start - 1 > MAX_BLOCK_QUOTATION_CHARACTERS:
        return None
    if not _can_close(text, closer) or text[closer - 1].isdigit():
        return None
    if _LINE_END_AFTER_CLOSER.match(text, closer + 1) is None:
        return None
    return closer


def _inline_spans(text: str) -> list[str]:
    """Spans inside « », “ ” or " ", scanning left to right.

    The earliest opening delimiter wins and the span runs to its own closer, so a quote nested
    in another (``"Dice «x»"``, ``«Dice “x”»``) is part of the outer one, which is the
    quotation, and is not reported again.
    """
    spans: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        end: int | None = None
        if char in _CLOSING_FOR:
            found = text.find(_CLOSING_FOR[char], index + 1)
            end = found if found >= 0 else None
        elif char == '"' and _can_open(text, index):
            end = _closing_straight(text, index)
        if end is None:
            index += 1
            continue
        spans.append(text[index + 1 : end])
        index = end + 1
    return spans


def _extract_spans(text: str) -> list[str]:
    """Quoted spans of ``text``: Markdown blockquotes first, then inline quotation marks.

    Markdown links are unwrapped and the attribution sentence removed first (in a blockquote
    that holds it and other quoted text, only the sentence goes). Each blockquote region is
    blanked once taken so what it holds is not counted twice. Consecutive ``>`` lines form one
    span; heading and list markers are layout and are dropped.
    """
    text = _ATTRIBUTION_SENTENCE.sub(" ", _MARKDOWN_LINK.sub(r"\1", text))
    spans: list[str] = []
    kept: list[str] = []
    block: list[str] = []

    def flush() -> None:
        """Close the blockquote being collected, if any."""
        if block:
            spans.append(_blockquote_text(block))
            block.clear()

    for line in text.splitlines():
        match = _BLOCKQUOTE_LINE.match(line)
        if match:
            block.append(match.group(1))
        else:
            flush()
            kept.append(line)
    flush()
    return spans + _inline_spans("\n".join(kept))


# Quote marks never decide whether a span is verbatim: a model quotes a passage that itself holds
# «…» (or the BOE text holds quoted words), and the same words written with different marks are
# the same words. Marks are removed from the span and from the text it is searched in. Typographic
# variants are already unified to " and ' by ``_canonical``.
_MARKS = str.maketrans("", "", "\"'")


def _without_marks(text: str) -> str:
    """``text`` with every quote mark removed and whitespace collapsed again."""
    return " ".join(text.translate(_MARKS).split())


def _clean_span(span: str) -> str:
    """A span in canonical form without emphasis markers, quote marks and trailing ``.,;:``.

    Writers add a full stop or a comma inside the closing quote that the source does not have.
    """
    return _without_marks(_canonical(_EMPHASIS.sub("", span))).rstrip(".,;: ")


# A model that quotes a heading and the line after it often joins them with a full stop or a
# colon: «LIBRO SEGUNDO. De los animales, ...» for "LIBRO SEGUNDO\n\nDe los animales, ..." (first
# real run, read-codigo-civil-libro2-2022). The maintainer accepted exactly that: a "." or ":"
# followed by a space in the span may stand where the source has a line or paragraph break. Any
# other character, a "." or ":" where the source has no break, and any changed, added or missing
# word still fail. It needs haystacks that keep the breaks (``_break_haystacks``). Text stitched
# from two fields of a result never passes: ``_result_texts`` serialises results without
# ``indent``, so a break in a decoded haystack can only come from a ``\n`` inside one string
# value (or from a non-JSON result), and key names and separators always sit between two values.
_GAP = re.compile(r"([.:])? ")
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85  "  # the boundaries of str.splitlines
_WHITESPACE_RUN = re.compile(r"\s+")


def _keep_breaks(text: str) -> str:
    """``_without_marks(_canonical(text))``, but a whitespace run that breaks a line is ``\\n``."""
    marked = unicodedata.normalize("NFC", text).translate(_TYPOGRAPHY).translate(_MARKS)

    def squeeze(match: re.Match[str]) -> str:
        """One newline for a run that breaks the line, else one space."""
        return "\n" if any(char in _LINE_BREAKS for char in match.group()) else " "

    return _WHITESPACE_RUN.sub(squeeze, marked).strip()


def _break_pattern(part: str) -> re.Pattern[str]:
    """A pattern for ``part`` in which each ``. `` or ``: `` may also be a line break.

    A plain space matches a space or a break, as whitespace always did.
    """
    pieces: list[str] = []
    position = 0
    for gap in _GAP.finditer(part):
        pieces.append(re.escape(part[position : gap.start()]))
        mark = gap.group(1)
        pieces.append(f"(?:{re.escape(mark)}[ \n]|\n)" if mark else "[ \n]")
        position = gap.end()
    pieces.append(re.escape(part[position:]))
    return re.compile("".join(pieces))


def _found_in_order(parts: list[str], haystack: str) -> bool:
    """True when ``parts`` occur in ``haystack`` one after the other, as written."""
    position = 0
    for part in parts:
        found = haystack.find(part, position)
        if found < 0:
            return False
        position = found + len(part)
    return True


def _found_in_order_across_breaks(parts: list[str], haystack: str) -> bool:
    """``_found_in_order`` with a ``. `` or ``: `` of a part allowed to stand for a line break."""
    position = 0
    for part in parts:
        match = _break_pattern(part).search(haystack, position)
        if match is None:
            return False
        position = match.end()
    return True


def _is_verbatim(span: str, haystacks: list[str], break_haystacks: Iterable[str] = ()) -> bool:
    """True when every ellipsis-separated part of ``span`` occurs, in order, in a haystack.

    When no haystack has it as written and the span holds a ``. `` or ``: ``, the
    ``break_haystacks`` are searched with those allowed to stand for a line break.
    """
    parts = [part.strip().rstrip(".,;: ") for part in _ELLIPSIS.split(span)]
    parts = [part for part in parts if part]
    if not parts:
        return False
    if any(_found_in_order(parts, haystack) for haystack in haystacks):
        return True
    if not any(gap.group(1) for gap in _GAP.finditer(span)):
        return False
    return any(_found_in_order_across_breaks(parts, haystack) for haystack in break_haystacks)


class QuoteResult(BaseModel):
    """Quoted spans of the graded text and how many are verbatim from the tool results."""

    model_config = ConfigDict(extra="forbid")

    spans: int
    verbatim: int
    offending: list[str]
    quoted_when_required: bool | None


def _provenance_strings(value: Any) -> list[str]:
    """Every string inside ``value`` (the content of a ``provenance`` object)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _provenance_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _provenance_strings(item)]
    return []


# Result fields that only repeat what the caller typed: ``schemas.ResolveReferenceResult.reference``
# ("The reference as given."), ``FindCodesResult.query`` ("The text searched for, as given.") and
# ``CitationCheck.law`` / ``CitationCheck.article`` ("The law / article as given."). They are
# dropped by name and only when the value is a string, because ``AmendedLaw.law`` is an object
# that holds a real title. Fields that merely may equal an argument (``matched_text`` of an exact
# quote, a title passed to ``resolve_reference`` and returned) are BOE text a tool confirmed, and
# stay: comparing values would delete exactly the correct quotations.
_ECHO_KEYS = ("law", "article", "reference", "query")


def _scrub(value: Any, notices: list[str]) -> Any:
    """``value`` without ``provenance`` objects and without the documented argument echoes.

    Provenance strings are appended to ``notices``.
    """
    if isinstance(value, dict):
        kept: dict[str, Any] = {}
        for key, item in value.items():
            if key == _PROVENANCE_KEY:
                notices.extend(_provenance_strings(item))
            elif key in _ECHO_KEYS and isinstance(item, str):
                continue
            else:
                kept[key] = _scrub(item, notices)
        return kept
    if isinstance(value, list):
        return [_scrub(item, notices) for item in value]
    return value


def _haystacks(texts: Iterable[str]) -> list[str]:
    """Canonical haystacks of ``texts``: as written, and with JSON string escapes decoded."""
    result: list[str] = []
    for text in texts:
        result.append(_without_marks(_canonical(text)))
        result.append(_without_marks(_canonical(_unescape_json(text))))
    return result


def _break_haystacks(texts: Iterable[str]) -> list[str]:
    """Like ``_haystacks``, but keeping one ``\\n`` where the text breaks a line."""
    result: list[str] = []
    for text in texts:
        result.append(_keep_breaks(text))
        result.append(_keep_breaks(_unescape_json(text)))
    return result


def _result_texts(calls: Iterable[ToolCall]) -> tuple[list[str], list[str]]:
    """The searchable text of the successful ``calls`` and the notices found in them.

    Tool results are JSON with a ``provenance`` object (attribution, notice, dates). Quoting
    that boilerplate is not quoting law, so it is taken out of the first list and returned in
    the second. The documented echo fields (``_ECHO_KEYS``) are taken out too: the model
    supplied them, the BOE did not. A result that is not JSON is used as it is.
    """
    body: list[str] = []
    notices: list[str] = []
    for call in calls:
        if call.is_error:
            continue
        try:
            parsed = json.loads(call.result_text)
        except ValueError:
            body.append(call.result_text)
            continue
        body.append(json.dumps(_scrub(parsed, notices), ensure_ascii=False))
    return body, notices


def check_quotes(
    text: str,
    tool_calls: Iterable[ToolCall],
    *,
    must_quote: bool,
    question: str = "",
) -> QuoteResult:
    """Check that quoted legal text in ``text`` appears verbatim in the results of ``tool_calls``.

    Only non-error calls count, and only the BOE's own text (see ``_result_texts``). A span is
    quoted text of at least 25 characters (after whitespace normalisation) inside « », “ ”,
    " " or a Markdown blockquote; the attribution sentence is not a span. Straight quotes pair
    within a paragraph, and across paragraphs only around a quoted block (see
    ``_closing_block_quotation``). A span that is only a ``provenance`` notice is not a
    quotation of law either: it is neither counted nor offending, and cannot satisfy
    ``must_quote``. A span is verbatim when, ignoring only whitespace, emphasis markers, a
    trailing ``.,;:`` and typographic quote, dash and ellipsis variants (not accents or words),
    it is a substring of a result, either as returned (JSON text) or with JSON escapes decoded;
    a ``.`` or ``:`` written where the result breaks a line is forgiven too (see
    ``_break_pattern``), but never text joined from two fields. An ellipsis (``...``,
    ``[...]``, ``(...)``, ``…``) splits a span into parts that must each be found, in order. A
    span that is only a piece of ``question`` (the wording the user put in the question, quoted
    to discuss or refute it) is treated like a notice: neither counted nor offending.
    ``quoted_when_required`` is ``None`` unless ``must_quote``, then whether any span exists.
    """
    body, notices = _result_texts(tool_calls)
    haystacks = _haystacks(body)
    break_haystacks = _break_haystacks(body)
    notice_haystacks = _haystacks(notices)
    # The question's own wording, searched the way the tool results are, but case-insensitively.
    question_haystacks = [_without_marks(_canonical(question)).casefold()] if question else []
    spans: list[str] = []
    offending: list[str] = []
    for raw in _extract_spans(text):
        span = _clean_span(raw)
        if len(span) < MIN_SPAN_CHARACTERS:
            continue
        if _is_verbatim(span, haystacks, break_haystacks):
            spans.append(span)
        elif _is_verbatim(span, notice_haystacks) or _is_verbatim(
            span.casefold(), question_haystacks
        ):
            continue
        else:
            spans.append(span)
            offending.append(span)
    return QuoteResult(
        spans=len(spans),
        verbatim=len(spans) - len(offending),
        offending=[_truncate(span) for span in offending],
        quoted_when_required=bool(spans) if must_quote else None,
    )


def _truncate(span: str) -> str:
    """``span`` cut to 120 characters, with an ellipsis when it was cut."""
    if len(span) <= OFFENDING_SPAN_CHARACTERS:
        return span
    return span[:OFFENDING_SPAN_CHARACTERS] + "…"


# ---------------------------------------------------------------- combined grade


class Grade(BaseModel):
    """All the checks of one transcript."""

    model_config = ConfigDict(extra="forbid")

    question_id: str
    correct: bool
    reason: str
    attribution_text: bool  # case- and accent-insensitive
    attribution_text_strict: bool
    attribution_link: bool
    informational_label: bool
    quote_spans: int
    quote_spans_verbatim: int
    offending_spans: list[str]
    quoted_when_required: bool | None


def graded_text(transcript: Transcript) -> str:
    """The text graded for attribution, label and quotes: everything the model wrote, if known.

    ``assistant_text`` is empty in transcripts that predate it; ``final_text`` is then all there
    is. The ``ANSWER:`` line is not read from here: it comes from ``final_text`` only.
    """
    return transcript.assistant_text or transcript.final_text


def grade(question: Question, transcript: Transcript) -> Grade:
    """Run every check on ``transcript``; only successful tool results can back a quotation."""
    fact = grade_fact(question, transcript)
    text = graded_text(transcript)
    attribution = check_attribution(text)
    quotes = check_quotes(
        text, transcript.tool_calls, must_quote=question.must_quote, question=question.question
    )
    return Grade(
        question_id=question.id,
        correct=fact.correct,
        reason=fact.reason,
        attribution_text=attribution.text_normalised,
        attribution_text_strict=attribution.text_strict,
        attribution_link=attribution.link,
        informational_label=check_informational_label(text),
        quote_spans=quotes.spans,
        quote_spans_verbatim=quotes.verbatim,
        offending_spans=quotes.offending,
        quoted_when_required=quotes.quoted_when_required,
    )
