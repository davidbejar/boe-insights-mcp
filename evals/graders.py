"""Pure graders over a ``Question`` and a ``Transcript``; no model and no network.

Four independent checks, combined by ``grade`` into a ``Grade``: the fact on the ``ANSWER:``
line (``grade_fact``), the BOE attribution (``check_attribution``), the informational label
(``check_informational_label``) and verbatim quoting of legal text (``check_quotes``). They read
``evals.questions.Question`` and ``evals.transcript.Transcript``; ``evals.report`` aggregates
the resulting grades.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from datetime import date

from pydantic import BaseModel, ConfigDict

from evals.questions import Question
from evals.transcript import Transcript

ATTRIBUTION = "Basado en datos de la Agencia Estatal Boletín Oficial del Estado"
MIN_SPAN_CHARACTERS = 25
OFFENDING_SPAN_CHARACTERS = 120

# ---------------------------------------------------------------- text normalisation

_QUOTE_CHARACTERS = "\"'`«»“”„‘’‚‹›"
_TRAILING_PUNCTUATION = ".,;:!?"


def _fold(text: str) -> str:
    """NFKC, casefold, remove accents and collapse whitespace (no quote stripping)."""
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).casefold())
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(without_marks.split())


def normalise_text(text: str) -> str:
    """Fold ``text`` for answer comparison and drop surrounding quotes and trailing punctuation.

    Hyphens and digits are kept, so identifiers such as ``BOE-A-2015-10566`` survive intact.
    """
    folded = _fold(text)
    previous = None
    # Quotes and punctuation can nest ("«x».") so strip until nothing changes.
    while previous != folded:
        previous = folded
        folded = folded.lstrip(_QUOTE_CHARACTERS + " ")
        folded = folded.rstrip(_QUOTE_CHARACTERS + _TRAILING_PUNCTUATION + " ")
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
_DAY_MONTH_YEAR = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:o|st|nd|rd|th)?\s+(?:de\s+)?({_MONTH_NAMES})\s+(?:de\s+)?(\d{{4}})"
)
_MONTH_DAY_YEAR = re.compile(rf"\b({_MONTH_NAMES})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})")


def parse_date(text: str) -> date | None:
    """A calendar date written as ISO, ``d/m/y`` (day first), Spanish or English long form.

    Returns ``None`` when no date is found or the date does not exist.
    """
    folded = _fold(text)
    candidates: list[tuple[int, int, int]] = []
    if match := _ISO_DATE.search(folded):
        candidates.append((int(match[1]), int(match[2]), int(match[3])))
    if match := _NUMERIC_DATE.search(folded):
        candidates.append((int(match[3]), int(match[2]), int(match[1])))
    if match := _DAY_MONTH_YEAR.search(folded):
        candidates.append((int(match[3]), _MONTHS[match[2]], int(match[1])))
    if match := _MONTH_DAY_YEAR.search(folded):
        candidates.append((int(match[3]), _MONTHS[match[1]], int(match[2])))
    for year, month, day in candidates:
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
    reason: str  # match | mismatch | no_answer_line | unparseable_answer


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
        return _verdict(all(normalise_text(item) in folded for item in question.expected))
    if question.match == "number":
        number = parse_integer(answer)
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


_LINK = re.compile(r"https?://(?:www\.)?boe\.es(?![\w-]|\.\w)")


def check_attribution(final_text: str) -> AttributionResult:
    """Check for the attribution sentence (exact, and ignoring case and accents) and a link.

    The link must be on boe.es itself: ``https://www.boe.es`` followed by nothing, a slash, a
    path, a query or sentence punctuation, but not by further host characters.
    """
    return AttributionResult(
        text_strict=ATTRIBUTION in final_text,
        text_normalised=_fold(ATTRIBUTION) in _fold(final_text),
        link=_LINK.search(final_text) is not None,
    )


# ---------------------------------------------------------------- informational label

_ES_VALUE = (
    r"(?:valor|efectos?|caracter|validez|fuerza)\s+(?:\w+\s+)?"
    r"(?:juridic[oa]|legal|oficial|vinculante)"
)
_EN_VALUE = r"(?:official|legal|juridical)\s+(?:value|force|effect|status|validity|standing)"
_INFORMATIONAL_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        # Spanish: "carácter/valor (meramente) informativo", "solo informativo", "es informativo".
        r"\b(?:valor|caracter|naturaleza|meramente|solo|solamente|unicamente|puramente|"
        r"estrictamente|es|son|texto|textos|consolidad[oa]s?|versiones?)\s+(?:\w+\s+)?informativ[oa]s?\b",
        rf"\bsin\s+(?:ningun\s+)?{_ES_VALUE}",
        rf"\bno\s+(?:tiene|tienen|posee|poseen|goza|gozan|conlleva|conllevan|supone|suponen)"
        rf"\s+(?:de\s+)?(?:ningun\s+)?{_ES_VALUE}",
        rf"\bcarece(?:n)?\s+de\s+(?:todo\s+|ningun\s+)?{_ES_VALUE}",
        r"\bno\s+(?:es|son|constituye|constituyen)\s+(?:un\s+|el\s+|los\s+|la\s+)?"
        r"(?:texto\s+|textos\s+|version\s+|versiones\s+|publicacion\s+)?(?:\w+\s+)?oficial(?:es)?\b",
        # English.
        r"\binformational\b|\binformative\b|\bfor\s+reference\s+only\b|\bunofficial\b",
        rf"\bno\s+{_EN_VALUE}",
        rf"\bwithout\s+(?:any\s+)?{_EN_VALUE}",
        r"\bnot\s+(?:legally\s+binding|(?:an?\s+|the\s+)?(?:\w+\s+)?official\b)",
    )
]
# A negator right before the label ("no es meramente informativo") reverses its meaning. Up to two
# words may sit between them, and any punctuation breaks the link ("no es oficial: es informativo").
_NEGATED_BEFORE = re.compile(r"\b(?:no|not|never|nunca|ni)\s+(?:\w+\s+){0,2}$")


def check_informational_label(final_text: str) -> bool:
    """True when the text says the consolidated text is informational or has no official value.

    Accent- and case-insensitive, Spanish or English. A label is ignored when a negator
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
_ELLIPSIS = re.compile(r"\[\s*\.\.\.\s*\]|\.\.\.")
_BLOCKQUOTE_LINE = re.compile(r"^[ \t]{0,3}>[ \t]?(.*)$")
_INLINE_QUOTES = [
    re.compile(r"«([^»]*)»"),
    re.compile(r"“([^”]*)”"),
    re.compile(r'"([^"]*)"'),
]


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
    # A 😀 pair decodes to two lone surrogates; join them back into one character.
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _extract_spans(text: str) -> list[str]:
    """Quoted spans of ``text``: blockquotes first, then « », “ ”, and " " pairs.

    Each region is blanked once taken so a quote nested in a quote (or in a blockquote) is not
    counted twice. Consecutive ``>`` lines form one span.
    """
    spans: list[str] = []
    kept: list[str] = []
    block: list[str] = []

    def flush() -> None:
        """Close the blockquote being collected, if any."""
        if block:
            spans.append(" ".join(block))
            block.clear()

    for line in text.splitlines():
        match = _BLOCKQUOTE_LINE.match(line)
        if match:
            block.append(match.group(1))
        else:
            flush()
            kept.append(line)
    flush()
    remaining = "\n".join(kept)
    for pattern in _INLINE_QUOTES:
        spans.extend(match.group(1) for match in pattern.finditer(remaining))
        remaining = pattern.sub(" ", remaining)
    return spans


def _is_verbatim(span: str, haystacks: list[str]) -> bool:
    """True when every ellipsis-separated part of ``span`` occurs, in order, in a haystack."""
    parts = [part.strip() for part in _ELLIPSIS.split(span)]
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
    """Quoted spans of the final text and how many are verbatim from the tool results."""

    model_config = ConfigDict(extra="forbid")

    spans: int
    verbatim: int
    offending: list[str]
    quoted_when_required: bool | None


def check_quotes(final_text: str, tool_results: Iterable[str], *, must_quote: bool) -> QuoteResult:
    """Check that quoted legal text in ``final_text`` appears verbatim in ``tool_results``.

    ``tool_results`` are the texts of the non-error tool results. A span is quoted text of at
    least 25 characters (after whitespace normalisation) inside « », “ ”, " " or a Markdown
    blockquote; the attribution sentence is not a span. It is verbatim when, ignoring only
    whitespace and typographic quote, dash and ellipsis variants (not accents or words), it is a
    substring of the results, either as returned (JSON text) or with JSON escapes decoded. An
    ellipsis inside a span splits it into parts that must each be found, in order.
    ``quoted_when_required`` is ``None`` unless ``must_quote``, then whether any span exists.
    """
    raw = "\n".join(tool_results)
    haystacks = [_canonical(raw), _canonical(_unescape_json(raw))]
    folded_attribution = _fold(ATTRIBUTION)
    spans = [
        canonical
        for canonical in (_canonical(span) for span in _extract_spans(final_text))
        if len(canonical) >= MIN_SPAN_CHARACTERS and folded_attribution not in _fold(canonical)
    ]
    offending = [span for span in spans if not _is_verbatim(span, haystacks)]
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


def grade(question: Question, transcript: Transcript) -> Grade:
    """Run every check on ``transcript``; only successful tool results can back a quotation."""
    fact = grade_fact(question, transcript)
    attribution = check_attribution(transcript.final_text)
    quotes = check_quotes(
        transcript.final_text,
        [call.result_text for call in transcript.tool_calls if not call.is_error],
        must_quote=question.must_quote,
    )
    return Grade(
        question_id=question.id,
        correct=fact.correct,
        reason=fact.reason,
        attribution_text=attribution.text_normalised,
        attribution_text_strict=attribution.text_strict,
        attribution_link=attribution.link,
        informational_label=check_informational_label(transcript.final_text),
        quote_spans=quotes.spans,
        quote_spans_verbatim=quotes.verbatim,
        offending_spans=quotes.offending,
        quoted_when_required=quotes.quoted_when_required,
    )
