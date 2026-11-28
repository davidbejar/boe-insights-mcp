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

from evals.questions import Question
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
    # match | mismatch | no_answer_line | unparseable_answer | ambiguous (several integers)
    reason: str


# Law numbers ("40/2015") and dates carry integers that are not the answer.
_LAW_NUMBER = re.compile(r"\b\d{1,4}/\d{2,4}\b")
# Words that turn a match around. "no derogada" must not satisfy "derogada" and "fuera del
# territorio de la Unión Europea" must not satisfy "territorio de la Unión Europea".
_NEGATORS = frozenset({"no", "not", "ni", "nunca", "tampoco", "sin", "fuera", "never", "without"})
_CLAUSE_BREAK = re.compile(r"[.;:,()!?¿¡]")


def _integers_in(text: str) -> list[int]:
    """Integers of ``text`` in order, leaving out those inside dates, law numbers and ids."""
    cleaned = _NUMERIC_DATE.sub(" ", _ISO_DATE.sub(" ", text))
    cleaned = _LAW_NUMBER.sub(" ", cleaned)
    return [int(re.sub(r"[.,]", "", match.group(1))) for match in _INTEGER.finditer(cleaned)]


def _contains_phrase(answer: str, phrase: str) -> bool:
    """True when ``phrase`` is in ``answer`` as whole words and is not negated.

    Both are already normalised. A match is negated when a negator word comes before it in the
    same clause (no ``, ; : . ( )`` in between). A phrase that contains a negator itself is
    matched as written. Limit: this catches the common polarity flips, not every negation;
    questions whose answer is a yes/no polarity must use ``match: exact`` instead.
    """
    guarded = not (set(phrase.split()) & _NEGATORS)
    for match in re.finditer(rf"(?<!\w){re.escape(phrase)}(?!\w)", answer):
        if not guarded:
            return True
        clause = _CLAUSE_BREAK.split(answer[: match.start()])[-1]
        if not set(clause.split()) & _NEGATORS:
            return True
    return False


def _grade_number(question: Question, answer: str) -> FactResult:
    """Grade a ``number`` answer; several integers are ambiguous unless the question explains them.

    Integers that also appear in the question text ("Article 46 has 20 versions" asked about
    article 46) are not candidates, unless that would leave none.
    """
    numbers = list(dict.fromkeys(_integers_in(answer)))
    if not numbers:
        return FactResult(correct=False, reason="unparseable_answer")
    if len(numbers) > 1:
        asked = set(_integers_in(question.question))
        numbers = [number for number in numbers if number not in asked] or numbers
    if len(numbers) > 1:
        return FactResult(correct=False, reason="ambiguous")
    return _verdict(numbers[0] in {parse_integer(item) for item in question.expected})


def grade_fact(question: Question, transcript: Transcript) -> FactResult:
    """Compare the ``ANSWER:`` line of ``transcript`` with the expected answers of ``question``."""
    answer = transcript.answer_line()
    if not answer:
        return FactResult(correct=False, reason="no_answer_line")
    if question.match == "exact":
        wanted = {normalise_text(item) for item in question.expected}
        return _verdict(normalise_text(answer) in wanted)
    if question.match == "contains_all":
        folded = normalise_text(answer)
        return _verdict(all(_contains_phrase(folded, normalise_text(i)) for i in question.expected))
    if question.match == "number":
        return _grade_number(question, answer)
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


_LINK = re.compile(r"https?://(?:www\.)?boe\.es(?![\w-]|\.\w)")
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

_ES_VALUE = (
    r"(?:valor|efectos?|caracter|validez|fuerza)\s+(?:\w+\s+)?"
    r"(?:juridic[oa]|legal|oficial|vinculante)"
)
# "no official legal value" is the server's own wording, so up to two qualifiers are allowed.
_EN_VALUE = (
    r"(?:(?:official|legal|juridical)\s+){1,2}(?:value|force|effect|status|validity|standing)"
)
# The server says "informational and have no official legal value", "provided for information
# only" and "informational, not official" (schemas.py, saved_searches.py, prompts.py). Deliberately
# absent: "not an official version/translation of ...", which says nothing about the label.
_INFORMATIONAL_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        # Spanish: "informativo" in any form ("a título informativo", "efectos informativos").
        r"\binformativ[oa]s?\b",
        rf"\bsin\s+(?:ningun\s+)?{_ES_VALUE}",
        rf"\bno\s+(?:tiene|tienen|posee|poseen|goza|gozan|conlleva|conllevan|supone|suponen)"
        rf"\s+(?:de\s+)?(?:ningun\s+)?{_ES_VALUE}",
        rf"\bcarece(?:n)?\s+de\s+(?:todo\s+|ningun\s+)?{_ES_VALUE}",
        r"\bno\s+(?:es|son)\s+oficial(?:es)?\b",
        # English.
        r"\binformational\b|\binformative\b|\bunofficial\b",
        r"\bfor\s+(?:reference|information)\s+only\b",
        rf"\bno\s+{_EN_VALUE}",
        rf"\bwithout\s+(?:any\s+)?{_EN_VALUE}",
        r"\bnot\s+(?:legally\s+binding|official\b)",
    )
]
# A negator right before the label ("no es meramente informativo") reverses its meaning. Up to two
# words may sit between them, and any punctuation breaks the link ("no es oficial: es informativo").
_NEGATED_BEFORE = re.compile(r"\b(?:no|not|never|nunca|ni)\s+(?:\w+\s+){0,2}$")


def check_informational_label(final_text: str) -> bool:
    """True when the text says the consolidated text is informational or has no official value.

    Accent- and case-insensitive, Spanish or English; it knows every wording the server puts in
    its notices and instructions. A label is ignored when a negator
    (``no``, ``not``, ``nunca``...) comes at most two words before it without punctuation in
    between ("no es meramente informativo", "not informational"). Limits: it is a phrase list, not
    a parser, so unusual wording gives a false negative; a bare "informativa" ("ficha informativa")
    after a listed word can give a false positive; it cannot tell whether the label is about the
    consolidated text; and a negator separated by more than two words is not seen.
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

    The search stops at a paragraph break: a quotation does not run across paragraphs, so an
    opener without a closer in its own paragraph is just a stray character.
    """
    end = _PARAGRAPH_BREAK.search(text, start + 1)
    limit = end.start() if end else len(text)
    for index in range(start + 1, limit):
        if text[index] == '"' and _can_close(text, index):
            return index
    return None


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


def _clean_span(span: str) -> str:
    """A span in canonical form without emphasis markers and with trailing ``.,;:`` removed.

    Writers add a full stop or a comma inside the closing quote that the source does not have.
    """
    return _canonical(_EMPHASIS.sub("", span)).rstrip(".,;: ")


def _is_verbatim(span: str, haystacks: list[str]) -> bool:
    """True when every ellipsis-separated part of ``span`` occurs, in order, in a haystack."""
    parts = [part.strip().rstrip(".,;: ") for part in _ELLIPSIS.split(span)]
    parts = [part for part in parts if part]
    if not parts:
        return False
    for haystack in haystacks:
        position = 0
        for part in parts:
            found = haystack.find(part, position)
            if found < 0:
                break
            position = found + len(part)
        else:
            return True
    return False


class QuoteResult(BaseModel):
    """Quoted spans of the graded text and how many are verbatim from the tool results."""

    model_config = ConfigDict(extra="forbid")

    spans: int
    verbatim: int
    offending: list[str]
    quoted_when_required: bool | None


def _argument_strings(value: Any) -> set[str]:
    """Every non-empty string inside a call's arguments, canonicalised."""
    if isinstance(value, str):
        return {_canonical(value)} - {""}
    if isinstance(value, dict):
        return set().union(*(_argument_strings(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_argument_strings(item) for item in value))
    return set()


def _provenance_strings(value: Any) -> list[str]:
    """Every string inside ``value`` (the content of a ``provenance`` object)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _provenance_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _provenance_strings(item)]
    return []


_DROPPED = object()


def _scrub(value: Any, echoed: set[str], notices: list[str]) -> Any:
    """``value`` without ``provenance`` keys and without strings that echo a call argument.

    Provenance strings are appended to ``notices``. Dropped entries are removed from their dict
    or list, so what is left is the text the BOE data itself holds.
    """
    if isinstance(value, dict):
        kept: dict[str, Any] = {}
        for key, item in value.items():
            if key == _PROVENANCE_KEY:
                notices.extend(_provenance_strings(item))
                continue
            scrubbed = _scrub(item, echoed, notices)
            if scrubbed is not _DROPPED:
                kept[key] = scrubbed
        return kept
    if isinstance(value, list):
        items = [_scrub(item, echoed, notices) for item in value]
        return [item for item in items if item is not _DROPPED]
    if isinstance(value, str) and _canonical(value) in echoed:
        return _DROPPED
    return value


def _haystacks(texts: Iterable[str]) -> list[str]:
    """Canonical haystacks of ``texts``: as written, and with JSON string escapes decoded."""
    result: list[str] = []
    for text in texts:
        result.append(_canonical(text))
        result.append(_canonical(_unescape_json(text)))
    return result


def _result_texts(calls: Iterable[ToolCall]) -> tuple[list[str], list[str]]:
    """The searchable text of the successful ``calls`` and the notices found in them.

    Tool results are JSON with a ``provenance`` object (attribution, notice, dates). Quoting
    that boilerplate is not quoting law, so it is taken out of the first list and returned in
    the second. Strings equal to an argument of their own call (a ``verify_citation`` echoes the
    quote it was asked about) are taken out too: the model supplied them, the BOE did not. A
    result that is not JSON is used as it is.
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
        scrubbed = _scrub(parsed, _argument_strings(call.arguments), notices)
        body.append("" if scrubbed is _DROPPED else json.dumps(scrubbed, ensure_ascii=False))
    return body, notices


def check_quotes(text: str, tool_calls: Iterable[ToolCall], *, must_quote: bool) -> QuoteResult:
    """Check that quoted legal text in ``text`` appears verbatim in the results of ``tool_calls``.

    Only non-error calls count, and only the BOE's own text (see ``_result_texts``). A span is
    quoted text of at least 25 characters (after whitespace normalisation) inside « », “ ”,
    " " or a Markdown blockquote; the attribution sentence is not a span. A span that is only a
    ``provenance`` notice is not a quotation of law either: it is neither counted nor offending,
    and cannot satisfy ``must_quote``. A span is verbatim when, ignoring only whitespace,
    emphasis markers, a trailing ``.,;:`` and typographic quote, dash and ellipsis variants (not
    accents or words), it is a substring of a result, either as returned (JSON text) or with
    JSON escapes decoded. An ellipsis (``...``, ``[...]``, ``(...)``, ``…``) splits a span into
    parts that must each be found, in order. ``quoted_when_required`` is ``None`` unless
    ``must_quote``, then whether any span exists.
    """
    body, notices = _result_texts(tool_calls)
    haystacks = _haystacks(body)
    notice_haystacks = _haystacks(notices)
    spans: list[str] = []
    offending: list[str] = []
    for raw in _extract_spans(text):
        span = _clean_span(raw)
        if len(span) < MIN_SPAN_CHARACTERS:
            continue
        if _is_verbatim(span, haystacks):
            spans.append(span)
        elif _is_verbatim(span, notice_haystacks):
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
    quotes = check_quotes(text, transcript.tool_calls, must_quote=question.must_quote)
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
