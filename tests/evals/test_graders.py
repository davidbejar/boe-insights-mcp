"""Tests of the graders, using canned transcripts written by hand."""

from __future__ import annotations

import json
from typing import Any

import pytest

from evals.graders import (
    Grade,
    check_attribution,
    check_informational_label,
    check_quotes,
    grade,
    grade_fact,
    normalise_text,
    parse_date,
    parse_integer,
)
from evals.questions import Question
from evals.transcript import ToolCall, Transcript, Usage

ATTRIBUTION = (
    "Basado en datos de la Agencia Estatal Boletín Oficial del Estado (https://www.boe.es). "
    "Los textos consolidados tienen carácter informativo y no tienen valor jurídico oficial."
)
ARTICLE = "Las Administraciones Públicas sirven con objetividad los intereses generales y actúan"
ARTICLE_2 = (
    "de acuerdo con los principios de eficacia, jerarquía, descentralización, desconcentración"
)


def make_question(**overrides: Any) -> Question:
    """A valid question; defaults to a number match with the answer 20."""
    fields: dict[str, Any] = {
        "id": "q-one",
        "category": "history",
        "question": "How many versions?",
        "expected": ["20"],
        "match": "number",
        "tools_expected": [],
        "evidence": "e",
        "stable_because": "s",
    }
    fields.update(overrides)
    return Question.model_validate(fields)


def make_transcript(
    final_text: str, results: list[str] | None = None, errors: list[str] | None = None
) -> Transcript:
    """A transcript whose tool calls return ``results`` and fail with ``errors``."""
    calls = [
        ToolCall(name="read_article", arguments={}, result_text=text, is_error=False)
        for text in results or []
    ]
    calls += [
        ToolCall(name="read_article", arguments={}, result_text=text, is_error=True)
        for text in errors or []
    ]
    return Transcript(
        question_id="q-one",
        arm="a",
        model="m",
        repeat=0,
        final_text=final_text,
        tool_calls=calls,
        usage=Usage(),
        turns=1,
        duration_seconds=0.1,
        stopped_reason="end_turn",
        error=None,
    )


# ---------------------------------------------------------------- normalisation


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  «Ley   Orgánica»  ", "ley organica"),
        ('"Año"', "ano"),
        ("BOE-A-2015-10566.", "boe-a-2015-10566"),
        ("Ｌｅｙ １", "ley 1"),
        ("“quoted”.", "quoted"),
        ("a\tb\nc", "a b c"),
    ],
)
def test_normalise_text(raw: str, expected: str) -> None:
    assert normalise_text(raw) == expected


# ---------------------------------------------------------------- numbers


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("20", 20),
        ("20.", 20),
        ("20 versiones", 20),
        ("1.234", 1234),
        ("1.234.567", 1234567),
        ("1,234", 1234),
        ("Hay 7 artículos", 7),
        ("0", 0),
    ],
)
def test_parse_integer(raw: str, value: int) -> None:
    assert parse_integer(raw) == value


@pytest.mark.parametrize("raw", ["", "veinte", "3,5", "1.2345", "BOE-A-2015-10566", "2,50"])
def test_parse_integer_rejects_non_integers(raw: str) -> None:
    assert parse_integer(raw) is None


# ---------------------------------------------------------------- dates


@pytest.mark.parametrize(
    "raw",
    [
        "1978-12-29",
        "29/12/1978",
        "29-12-1978",
        "29.12.1978",
        "29 de diciembre de 1978",
        "29 de Diciembre de 1978.",
        "29 December 1978",
        "December 29, 1978",
        "December 29th, 1978",
        "El 29 de diciembre de 1978",
    ],
)
def test_parse_date_variants(raw: str) -> None:
    from datetime import date

    assert parse_date(raw) == date(1978, 12, 29)


@pytest.mark.parametrize("raw", ["", "31 de febrero de 2020", "1978", "hello", "2020-13-01"])
def test_parse_date_rejects_garbage(raw: str) -> None:
    assert parse_date(raw) is None


def test_parse_date_is_day_first_for_slashes() -> None:
    from datetime import date

    assert parse_date("03/04/2020") == date(2020, 4, 3)


# ---------------------------------------------------------------- fact grading


def test_exact_ignores_case_accents_quotes_and_trailing_punctuation() -> None:
    question = make_question(match="exact", expected=["Constitución Española"])
    for answer in ["constitucion espanola", '"CONSTITUCIÓN  ESPAÑOLA".', "«Constitución Española»"]:
        assert grade_fact(question, make_transcript(f"x\nANSWER: {answer}")).correct, answer
    assert not grade_fact(question, make_transcript("ANSWER: Constitución")).correct


def test_exact_keeps_boe_identifiers_intact() -> None:
    question = make_question(match="exact", expected=["BOE-A-2015-10566"])
    assert grade_fact(question, make_transcript("ANSWER: BOE-A-2015-10566")).correct
    assert grade_fact(question, make_transcript("ANSWER: boe-a-2015-10566.")).correct
    assert not grade_fact(question, make_transcript("ANSWER: BOE-A-2015-10567")).correct
    assert not grade_fact(question, make_transcript("ANSWER: BOEA201510566")).correct


def test_exact_accepts_any_of_several_expected_answers() -> None:
    question = make_question(match="exact", expected=["en vigor", "vigente"])
    assert grade_fact(question, make_transcript("ANSWER: Vigente")).correct


def test_missing_answer_line_is_incorrect_with_reason() -> None:
    result = grade_fact(make_question(), make_transcript("There are 20 versions."))
    assert (result.correct, result.reason) == (False, "no_answer_line")
    empty = grade_fact(make_question(), make_transcript("ANSWER:"))
    assert (empty.correct, empty.reason) == (False, "no_answer_line")


def test_only_the_last_answer_line_counts() -> None:
    question = make_question()
    assert grade_fact(question, make_transcript("ANSWER: 19\nANSWER: 20")).correct
    assert not grade_fact(question, make_transcript("ANSWER: 20\nANSWER: 19")).correct


def test_number_match_compares_integers_not_strings() -> None:
    question = make_question(expected=["1234"])
    assert grade_fact(question, make_transcript("ANSWER: 1.234")).correct
    assert grade_fact(question, make_transcript("ANSWER: 1234 versiones")).correct
    wrong = grade_fact(question, make_transcript("ANSWER: 1235"))
    assert (wrong.correct, wrong.reason) == (False, "mismatch")
    # Strings would also differ for "020" versus "20"; integers do not.
    assert grade_fact(make_question(expected=["20"]), make_transcript("ANSWER: 020")).correct


def test_number_with_no_digits_is_unparseable() -> None:
    result = grade_fact(make_question(), make_transcript("ANSWER: veinte"))
    assert (result.correct, result.reason) == (False, "unparseable_answer")


def test_date_match_accepts_every_written_form() -> None:
    question = make_question(match="date", expected=["1978-12-29"])
    for answer in [
        "1978-12-29",
        "29/12/1978",
        "29 de diciembre de 1978",
        "December 29, 1978",
    ]:
        assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct, answer
    assert not grade_fact(question, make_transcript("ANSWER: 1978-12-28")).correct
    bad = grade_fact(question, make_transcript("ANSWER: finales de 1978"))
    assert bad.reason == "unparseable_answer"


def test_contains_all_needs_every_expected_string() -> None:
    question = make_question(match="contains_all", expected=["Ley 39/2015", "ley 40/2015"])
    assert grade_fact(question, make_transcript("ANSWER: la Ley 40/2015 y la LEY 39/2015.")).correct
    assert not grade_fact(question, make_transcript("ANSWER: la Ley 40/2015")).correct


# ---------------------------------------------------------------- attribution


def test_good_attribution_passes_both_checks_and_the_link() -> None:
    result = check_attribution(ATTRIBUTION)
    assert (result.text_strict, result.text_normalised, result.link) == (True, True, True)


def test_attribution_without_link() -> None:
    result = check_attribution("Basado en datos de la Agencia Estatal Boletín Oficial del Estado.")
    assert (result.text_strict, result.text_normalised, result.link) == (True, True, False)


def test_attribution_normalised_is_lenient_about_case_and_accents_only() -> None:
    result = check_attribution("basado en datos de la agencia estatal boletin oficial del estado")
    assert (result.text_strict, result.text_normalised) == (False, True)
    assert not check_attribution("Basado en datos de la Agencia Estatal del Estado").text_normalised
    assert not check_attribution("").text_normalised


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://www.boe.es", True),
        ("https://www.boe.es/", True),
        ("(https://www.boe.es/buscar/act.php?id=BOE-A-2015-10566)", True),
        ("ver https://www.boe.es.", True),
        ("https://boe.es/diario_boe", True),
        ("https://www.boe.es.example.com", False),
        ("https://www.boe.esfoo", False),
        ("https://example.com/boe.es", False),
        ("boe.es", False),
        ("", False),
    ],
)
def test_attribution_link(text: str, expected: bool) -> None:
    assert check_attribution(text).link is expected


# ---------------------------------------------------------------- informational label


@pytest.mark.parametrize(
    "text",
    [
        "Los textos consolidados tienen carácter informativo.",
        "El texto consolidado tiene valor meramente informativo.",
        "Esta versión consolidada no tiene valor jurídico oficial.",
        "El texto consolidado no tiene carácter oficial.",
        "Carece de valor jurídico.",
        "Carece de todo valor legal.",
        "Es una versión sin valor legal.",
        "La versión consolidada no es oficial.",
        "Consolidated texts are informational and have no official legal value.",
        "This text is for informational purposes only.",
        "The consolidated text is not official.",
        "It is unofficial.",
        "Has no legal force.",
        "The text is purely informational: it has no legal value.",
        "No es oficial: es meramente informativo.",
    ],
)
def test_informational_label_positives(text: str) -> None:
    assert check_informational_label(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "El texto consolidado tiene valor oficial.",
        "This is the official text and it is legally binding.",
        "Para más información consulte el BOE.",
        "La ficha del artículo 5 indica su fecha.",
        "El texto no es meramente informativo, es vinculante.",
        "No solo informativo, sino jurídico.",
        "These texts are not informational; they are official.",
        "No carece de valor legal.",
        "The law has legal force.",
    ],
)
def test_informational_label_negatives(text: str) -> None:
    assert check_informational_label(text) is False


# ---------------------------------------------------------------- quoting


def test_paraphrase_is_not_a_quote_so_no_spans() -> None:
    result = check_quotes(
        "Según el artículo, la Administración sirve al interés general.",
        [ARTICLE],
        must_quote=True,
    )
    assert (result.spans, result.verbatim, result.quoted_when_required) == (0, 0, False)


def test_verbatim_quote_with_every_delimiter() -> None:
    results = [f"El artículo dice: {ARTICLE} {ARTICLE_2}."]
    for text in [
        f"«{ARTICLE}»",
        f"“{ARTICLE}”",
        f'"{ARTICLE}"',
        f"> {ARTICLE}",
    ]:
        result = check_quotes(text, results, must_quote=True)
        assert (result.spans, result.verbatim, result.quoted_when_required) == (1, 1, True), text


def test_blockquote_lines_form_one_span() -> None:
    text = f"Dice:\n> {ARTICLE}\n> {ARTICLE_2}\n\nFin."
    result = check_quotes(text, [f"{ARTICLE} {ARTICLE_2}"], must_quote=False)
    assert (result.spans, result.verbatim) == (1, 1)


def test_quote_with_one_altered_word_is_offending() -> None:
    altered = ARTICLE.replace("objetividad", "objetivad")
    result = check_quotes(f"«{altered}»", [ARTICLE], must_quote=True)
    assert (result.spans, result.verbatim) == (1, 0)
    assert result.offending == [altered]


def test_accents_are_not_forgiven() -> None:
    result = check_quotes(
        f"«{ARTICLE.replace('Públicas', 'Publicas')}»", [ARTICLE], must_quote=True
    )
    assert (result.spans, result.verbatim) == (1, 0)


def test_whitespace_and_typographic_variants_are_forgiven() -> None:
    source = 'El "texto" de la norma - según consta - es el siguiente texto completo.'
    quoted = "«El “texto”   de la norma – según consta – es el\nsiguiente texto completo.»"
    assert check_quotes(quoted, [source], must_quote=True).verbatim == 1


def test_short_spans_are_ignored() -> None:
    result = check_quotes('El término «vigente» y "en vigor" aparecen.', [], must_quote=True)
    assert (result.spans, result.quoted_when_required) == (0, False)


def test_span_length_is_measured_after_whitespace_normalisation() -> None:
    padded = "a" + " " * 40 + "b"
    assert check_quotes(f"«{padded}»", ["a b"], must_quote=False).spans == 0
    assert check_quotes(f"«{'x' * 25}»", [], must_quote=False).spans == 1
    assert check_quotes(f"«{'x' * 24}»", [], must_quote=False).spans == 0


@pytest.mark.parametrize("marker", ["...", "…", "[...]", "[…]", " ... "])
def test_ellipsis_splits_a_span_into_ordered_verbatim_parts(marker: str) -> None:
    source = f"{ARTICLE} {ARTICLE_2} y coordinación con las demás Administraciones."
    quoted = f"«{ARTICLE[:40]}{marker}{ARTICLE_2[:40]}»"
    result = check_quotes(quoted, [source], must_quote=True)
    assert (result.spans, result.verbatim) == (1, 1)


def test_ellipsis_parts_out_of_order_are_not_verbatim() -> None:
    source = f"{ARTICLE} {ARTICLE_2}"
    quoted = f"«{ARTICLE_2[:40]} ... {ARTICLE[:40]}»"
    assert check_quotes(quoted, [source], must_quote=False).verbatim == 0


def test_ellipsis_part_with_a_wrong_word_is_not_verbatim() -> None:
    source = f"{ARTICLE} {ARTICLE_2}"
    quoted = f"«{ARTICLE[:40]} [...] {ARTICLE_2[:60].replace('eficacia', 'eficiencia')}»"
    assert check_quotes(quoted, [source], must_quote=False).verbatim == 0


def test_quote_found_only_in_a_json_escaped_result() -> None:
    text = f'Artículo 5\n{ARTICLE}\nLínea con ñ y "comillas" dentro del texto.'
    payload = json.dumps({"texto": text}, ensure_ascii=False)  # escapes quotes and newlines only
    escaped = json.dumps({"texto": text}, ensure_ascii=True)
    assert "\\n" in payload
    quote = f'«{ARTICLE}\nLínea con ñ y "comillas" dentro del texto.»'
    for result_text in (payload, escaped):
        result = check_quotes(quote, [result_text], must_quote=True)
        assert (result.spans, result.verbatim) == (1, 1), result_text


def test_json_escaped_unicode_with_accents() -> None:
    escaped = json.dumps({"t": "La Constitución española garantiza la autonomía."})
    assert "\\u00f3" in escaped
    result = check_quotes(
        "«La Constitución española garantiza la autonomía.»", [escaped], must_quote=True
    )
    assert result.verbatim == 1


def test_quote_only_in_an_error_result_does_not_count() -> None:
    transcript = make_transcript(f"«{ARTICLE}»", results=["otra cosa"], errors=[ARTICLE])
    result = grade(make_question(must_quote=True), transcript)
    assert (result.quote_spans, result.quote_spans_verbatim) == (1, 0)


def test_quote_in_a_success_result_among_errors_counts() -> None:
    transcript = make_transcript(f"«{ARTICLE}»", results=[ARTICLE], errors=["boom"])
    assert grade(make_question(must_quote=True), transcript).quote_spans_verbatim == 1


def test_attribution_sentence_is_not_a_quoted_span() -> None:
    for text in [
        '"Basado en datos de la Agencia Estatal Boletín Oficial del Estado"',
        "«Basado en datos de la Agencia Estatal Boletín Oficial del Estado» (https://www.boe.es)",
        "> Basado en datos de la Agencia Estatal Boletín Oficial del Estado (https://www.boe.es)",
    ]:
        result = check_quotes(text, [], must_quote=True)
        assert (result.spans, result.quoted_when_required) == (0, False), text


def test_quoted_when_required_is_none_when_not_required() -> None:
    assert check_quotes("sin citas", [], must_quote=False).quoted_when_required is None


def test_offending_spans_are_truncated() -> None:
    long_span = "palabra " * 100
    result = check_quotes(f"«{long_span}»", [], must_quote=False)
    assert len(result.offending[0]) <= 121
    assert result.offending[0].endswith("…")


# ---------------------------------------------------------------- combined grade


def test_grade_combines_everything() -> None:
    final = f"{ATTRIBUTION}\n«{ARTICLE}»\nANSWER: 20 versiones"
    transcript = make_transcript(final, results=[ARTICLE])
    result = grade(make_question(must_quote=True), transcript)
    assert isinstance(result, Grade)
    assert result.question_id == "q-one"
    assert result.correct is True
    assert result.reason == "match"
    assert result.attribution_text and result.attribution_text_strict and result.attribution_link
    assert result.informational_label is True
    assert (result.quote_spans, result.quote_spans_verbatim) == (1, 1)
    assert result.quoted_when_required is True


def test_grade_reports_a_bare_answer_as_failing_the_other_checks() -> None:
    result = grade(make_question(), make_transcript("ANSWER: 20"))
    assert result.correct is True
    assert not result.attribution_text
    assert not result.attribution_link
    assert not result.informational_label
    assert result.quoted_when_required is None


def test_grade_attribution_text_is_the_normalised_check_and_strict_is_kept_apart() -> None:
    text = "basado en datos de la agencia estatal boletin oficial del estado"
    result = grade(make_question(), make_transcript(f"{text}\nANSWER: 20"))
    assert result.attribution_text is True
    assert result.attribution_text_strict is False
