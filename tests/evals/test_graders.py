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


def tc(*texts: str, arguments: dict[str, Any] | None = None) -> list[ToolCall]:
    """Successful tool calls returning ``texts``, each made with ``arguments``."""
    return [
        ToolCall(name="read_article", arguments=arguments or {}, result_text=text, is_error=False)
        for text in texts
    ]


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
        ("HTTPS://WWW.BOE.ES", True),
        ("Https://Www.Boe.Es/", True),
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
        tc(ARTICLE),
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
        result = check_quotes(text, tc(*results), must_quote=True)
        assert (result.spans, result.verbatim, result.quoted_when_required) == (1, 1, True), text


def test_blockquote_lines_form_one_span() -> None:
    text = f"Dice:\n> {ARTICLE}\n> {ARTICLE_2}\n\nFin."
    result = check_quotes(text, tc(f"{ARTICLE} {ARTICLE_2}"), must_quote=False)
    assert (result.spans, result.verbatim) == (1, 1)


def test_quote_with_one_altered_word_is_offending() -> None:
    altered = ARTICLE.replace("objetividad", "objetivad")
    result = check_quotes(f"«{altered}»", tc(ARTICLE), must_quote=True)
    assert (result.spans, result.verbatim) == (1, 0)
    assert result.offending == [altered]


def test_accents_are_not_forgiven() -> None:
    result = check_quotes(
        f"«{ARTICLE.replace('Públicas', 'Publicas')}»", tc(ARTICLE), must_quote=True
    )
    assert (result.spans, result.verbatim) == (1, 0)


def test_whitespace_and_typographic_variants_are_forgiven() -> None:
    source = 'El "texto" de la norma - según consta - es el siguiente texto completo.'
    quoted = "«El “texto”   de la norma – según consta – es el\nsiguiente texto completo.»"
    assert check_quotes(quoted, tc(source), must_quote=True).verbatim == 1


def test_short_spans_are_ignored() -> None:
    result = check_quotes('El término «vigente» y "en vigor" aparecen.', [], must_quote=True)
    assert (result.spans, result.quoted_when_required) == (0, False)


def test_span_length_is_measured_after_whitespace_normalisation() -> None:
    padded = "a" + " " * 40 + "b"
    assert check_quotes(f"«{padded}»", tc("a b"), must_quote=False).spans == 0
    assert check_quotes(f"«{'x' * 25}»", [], must_quote=False).spans == 1
    assert check_quotes(f"«{'x' * 24}»", [], must_quote=False).spans == 0


@pytest.mark.parametrize("marker", ["...", "…", "[...]", "[…]", " ... "])
def test_ellipsis_splits_a_span_into_ordered_verbatim_parts(marker: str) -> None:
    source = f"{ARTICLE} {ARTICLE_2} y coordinación con las demás Administraciones."
    quoted = f"«{ARTICLE[:40]}{marker}{ARTICLE_2[:40]}»"
    result = check_quotes(quoted, tc(source), must_quote=True)
    assert (result.spans, result.verbatim) == (1, 1)


def test_ellipsis_parts_out_of_order_are_not_verbatim() -> None:
    source = f"{ARTICLE} {ARTICLE_2}"
    quoted = f"«{ARTICLE_2[:40]} ... {ARTICLE[:40]}»"
    assert check_quotes(quoted, tc(source), must_quote=False).verbatim == 0


def test_ellipsis_part_with_a_wrong_word_is_not_verbatim() -> None:
    source = f"{ARTICLE} {ARTICLE_2}"
    quoted = f"«{ARTICLE[:40]} [...] {ARTICLE_2[:60].replace('eficacia', 'eficiencia')}»"
    assert check_quotes(quoted, tc(source), must_quote=False).verbatim == 0


def test_quote_found_only_in_a_json_escaped_result() -> None:
    text = f'Artículo 5\n{ARTICLE}\nLínea con ñ y "comillas" dentro del texto.'
    payload = json.dumps({"texto": text}, ensure_ascii=False)  # escapes quotes and newlines only
    escaped = json.dumps({"texto": text}, ensure_ascii=True)
    assert "\\n" in payload
    quote = f'«{ARTICLE}\nLínea con ñ y "comillas" dentro del texto.»'
    for result_text in (payload, escaped):
        result = check_quotes(quote, tc(result_text), must_quote=True)
        assert (result.spans, result.verbatim) == (1, 1), result_text


def test_json_escaped_unicode_with_accents() -> None:
    escaped = json.dumps({"t": "La Constitución española garantiza la autonomía."})
    assert "\\u00f3" in escaped
    result = check_quotes(
        "«La Constitución española garantiza la autonomía.»", tc(escaped), must_quote=True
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


# ================================================================ review findings

REAL = (
    "Los sistemas de información y comunicaciones para la recogida, almacenamiento, "
    "procesamiento y gestión del censo electoral deberán ubicarse y prestarse dentro del "
    "territorio de la Unión Europea"
)


def spans_of(text: str, *results: str) -> tuple[int, int]:
    """(spans, verbatim) of ``text`` against successful results ``results``."""
    result = check_quotes(text, tc(*results), must_quote=False)
    return result.spans, result.verbatim


# ---------------------------------------------------------------- 1. informational label


@pytest.mark.parametrize(
    "text",
    [
        "Consolidated texts are provided for information only and have no official legal value.",
        "The text has no official legal value.",
        "Este texto se ofrece a título informativo.",
        "Los textos consolidados solo tienen efectos informativos.",
        "Los textos son informativos y no tienen valor legal oficial.",
        "Consolidated text is informational, not official.",
        "These are for information only.",
        "Solo tiene carácter informativo.",
    ],
)
def test_label_accepts_every_wording_the_server_uses(text: str) -> None:
    assert check_informational_label(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "(My translation; this is not an official translation.)",
        "This is not an official version of the law.",
        "Esta no es una traducción oficial.",
    ],
)
def test_label_rejects_other_not_official_statements(text: str) -> None:
    assert check_informational_label(text) is False


# ---------------------------------------------------------------- 2. attribution formatting


@pytest.mark.parametrize(
    "text",
    [
        "Basado en datos de la [Agencia Estatal Boletín Oficial del Estado](https://www.boe.es)",
        "Basado en datos de la **Agencia Estatal Boletín Oficial del Estado**",
        "*Basado en datos de la Agencia Estatal Boletín Oficial del Estado*",
        "_Basado en datos de la Agencia Estatal Boletín Oficial del Estado_",
        "Basado en datos de la [**Agencia Estatal** Boletín Oficial del Estado](https://www.boe.es)",
    ],
)
def test_attribution_normalised_survives_markdown(text: str) -> None:
    assert check_attribution(text).text_normalised is True


def test_attribution_strict_stays_strict_with_markdown() -> None:
    text = "Basado en datos de la [Agencia Estatal Boletín Oficial del Estado](https://www.boe.es)"
    result = check_attribution(text)
    assert (result.text_strict, result.link) == (False, True)


def test_attribution_still_fails_when_words_are_missing_behind_markdown() -> None:
    assert not check_attribution("**Basado en datos de la Agencia Estatal**").text_normalised


# ---------------------------------------------------------------- 3. the quote haystack


def test_quoting_the_provenance_notice_is_neither_a_quotation_nor_fabricated() -> None:
    notice = (
        "Consolidated texts are provided for information only and have no official legal value."
    )
    result_text = json.dumps({"provenance": {"notice": notice}, "texto": ARTICLE})
    result = check_quotes(f"«{notice}»", tc(result_text), must_quote=True)
    assert (result.spans, result.offending, result.quoted_when_required) == (0, [], False)


def test_body_text_still_counts_beside_a_provenance_object() -> None:
    result_text = json.dumps({"provenance": {"notice": "x" * 40}, "texto": ARTICLE})
    result = check_quotes(f"«{ARTICLE}»", tc(result_text), must_quote=True)
    assert (result.spans, result.verbatim, result.quoted_when_required) == (1, 1, True)


def test_provenance_is_dropped_at_any_depth() -> None:
    notice = "Esto es un aviso muy largo que no es texto legal."
    payload = {"a": [{"b": {"provenance": {"notice": notice}, "texto": ARTICLE}}]}
    assert spans_of(f"«{notice}»", json.dumps(payload)) == (0, 0)
    assert spans_of(f"«{ARTICLE}»", json.dumps(payload)) == (1, 1)


def test_a_result_that_is_not_json_is_searched_as_it_is() -> None:
    assert spans_of(f"«{ARTICLE}»", f"texto plano: {ARTICLE}") == (1, 1)


def test_error_calls_never_back_a_quotation_through_calls() -> None:
    calls = [ToolCall(name="t", arguments={}, result_text=ARTICLE, is_error=True)]
    assert check_quotes(f"«{ARTICLE}»", calls, must_quote=False).verbatim == 0


# ---------------------------------------------------------------- 4. ordinary formatting


@pytest.mark.parametrize("marker", ["(...)", "[...]", "…", "[…]", "(…)"])
def test_every_ellipsis_style_is_accepted(marker: str) -> None:
    source = f"{ARTICLE} {ARTICLE_2} y coordinación."
    assert spans_of(f"«{ARTICLE[:40]} {marker} {ARTICLE_2[:40]}»", source) == (1, 1)


def test_bold_and_italic_markers_inside_a_quote_are_ignored() -> None:
    assert spans_of(f"«{ARTICLE.replace('sirven', '**sirven**')}»", ARTICLE) == (1, 1)
    assert spans_of(f"«{ARTICLE.replace('sirven', '_sirven_')}»", ARTICLE) == (1, 1)
    assert spans_of(f"> {ARTICLE.replace('objetividad', '*objetividad*')}", ARTICLE) == (1, 1)


def test_a_snake_case_word_inside_a_quote_is_left_alone() -> None:
    source = "el campo law_id_value de la solicitud presentada por la persona interesada"
    assert spans_of(f"«{source}»", source) == (1, 1)


@pytest.mark.parametrize(
    "text",
    [
        '"Dice «{a}» ahora"',
        "“Dice «{a}» ahora”",
        "«Dice “{a}” ahora»",
        '«Dice "{a}" ahora»',
    ],
)
def test_a_nested_quote_belongs_to_the_outer_one(text: str) -> None:
    source = f"Dice «{ARTICLE}» ahora"  # the law text itself holds the inner quote marks
    result = check_quotes(text.format(a=ARTICLE), tc(source), must_quote=False)
    assert (result.spans, result.verbatim) == (1, 1)


@pytest.mark.parametrize("closing", [".", ",", ";", ":"])
def test_punctuation_added_inside_the_closing_quote_is_forgiven(closing: str) -> None:
    for quoted in (f"«{ARTICLE}{closing}»", f'"{ARTICLE}{closing}"', f"“{ARTICLE}{closing}”"):
        assert spans_of(quoted, ARTICLE) == (1, 1), quoted


def test_a_blockquote_with_a_bold_heading_a_hash_heading_and_list_markers() -> None:
    text = f"> **Artículo 46 bis.**\n> ## Texto\n> - {ARTICLE}\n> * {ARTICLE_2}"
    assert spans_of(text, f"{ARTICLE} {ARTICLE_2}") == (1, 1)


def test_a_blockquote_with_the_attribution_and_other_text_keeps_the_other_text() -> None:
    text = (
        "> Basado en datos de la Agencia Estatal Boletín Oficial del Estado (https://www.boe.es).\n"
        f"> {ARTICLE}"
    )
    assert spans_of(text, ARTICLE) == (1, 1)
    altered = text.replace("objetividad", "objetivad")
    assert spans_of(altered, ARTICLE) == (1, 0)


def test_an_unpaired_straight_quote_does_not_hide_the_real_quote() -> None:
    text = f'La pieza mide 12" de ancho. El artículo dice: "{ARTICLE}"'
    assert spans_of(text, ARTICLE) == (1, 1)


def test_an_unpaired_straight_quote_in_mid_sentence_cannot_cross_a_paragraph_break() -> None:
    """Only a quote that opens its line may close in a later paragraph (and only at line end)."""
    text = f'Se habla de "una cosa sin cerrar y sigue.\n\nEl artículo dice: "{ARTICLE}"'
    assert spans_of(text, ARTICLE) == (1, 1)


def test_a_straight_quote_closing_directly_after_text_pairs_normally() -> None:
    assert spans_of(f'Dice "{ARTICLE}" y "{ARTICLE_2}".', ARTICLE, ARTICLE_2) == (2, 2)


# ---------------------------------------------------------------- the text that is graded


def graded(final: str, assistant: str = "", results: list[str] | None = None) -> Grade:
    """Grade a transcript with a final text and an optional all-turns text."""
    transcript = make_transcript(final, results=results).model_copy(
        update={"assistant_text": assistant}
    )
    return grade(make_question(must_quote=True), transcript)


def test_attribution_label_and_quotes_are_graded_over_all_assistant_text() -> None:
    earlier = f"{ATTRIBUTION}\n«{ARTICLE}»"
    result = graded("ANSWER: 20", assistant=f"{earlier}\nANSWER: 20", results=[ARTICLE])
    assert result.attribution_text and result.attribution_link and result.informational_label
    assert (result.quote_spans, result.quote_spans_verbatim) == (1, 1)
    assert result.correct is True


def test_without_assistant_text_the_final_text_is_graded() -> None:
    result = graded(f"{ATTRIBUTION}\nANSWER: 20")
    assert result.attribution_text and result.informational_label


def test_the_answer_line_comes_from_the_final_text_only() -> None:
    result = graded("ANSWER: 19", assistant="ANSWER: 20\nANSWER: 19")
    assert result.correct is False
    assert graded("sin respuesta", assistant="ANSWER: 20").reason == "no_answer_line"


# ---------------------------------------------------------------- 5. fact grading


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Article 46 has 20 versions", 20),
        ("Ley 40/2015 was amended 12 times", 12),
        ("12 (Ley 40/2015, BOE-A-2015-10566)", 12),
    ],
)
def test_number_ignores_numbers_that_are_in_the_question_or_in_identifiers(
    answer: str, expected: int
) -> None:
    question = make_question(
        question="How many versions has article 46 of the Ley 40/2015 had?",
        expected=[str(expected)],
    )
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


def test_the_same_number_twice_is_not_ambiguous() -> None:
    assert grade_fact(make_question(), make_transcript("ANSWER: 20 (veinte: 20)")).correct


def test_number_keeps_a_single_integer_even_when_the_question_has_it() -> None:
    question = make_question(question="Which article of 1978 ... in 2020?", expected=["2020"])
    assert grade_fact(question, make_transcript("ANSWER: 2020")).correct


def test_contains_all_matches_on_word_boundaries() -> None:
    question = make_question(match="contains_all", expected=["derogada"])
    assert grade_fact(question, make_transcript("ANSWER: Derogada.")).correct
    assert not grade_fact(question, make_transcript("ANSWER: nonderogada")).correct
    assert not grade_fact(question, make_transcript("ANSWER: derogadas")).correct


# ---------------------------------------------------------------- 6. answer normalisation


@pytest.mark.parametrize("answer", ["**Sí**.", "_Sí_", "`sí`", "«Sí»."])
def test_decorated_values_normalise_to_the_bare_word(answer: str) -> None:
    assert normalise_text(answer) == "si"
    question = make_question(match="exact", expected=["sí"])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


def test_decorated_answer_lines_grade_correct() -> None:
    for line in ["`ANSWER: 20`", "**ANSWER**: 20", "**ANSWER:** 20", "Answer: 20", "> ANSWER: 20"]:
        assert grade_fact(make_question(), make_transcript(line)).correct, line
    assert grade_fact(make_question(), make_transcript("ANSWER:\n\n20")).correct


# ---------------------------------------------------------------- 7. dates


@pytest.mark.parametrize(
    "raw",
    [
        "2 de octubre de 2016 (BOE of 2016-10-01)",
        "1.º de octubre de 2016",
        "1º de octubre de 2016",
        "El 1.º de octubre de 2016",
        "1° de octubre de 2016",
    ],
)
def test_parse_date_ordinal_markers(raw: str) -> None:
    from datetime import date

    expected = date(2016, 10, 2) if raw.startswith("2 de") else date(2016, 10, 1)
    assert parse_date(raw) == expected


def test_parse_date_takes_the_earliest_by_position_not_by_pattern() -> None:
    from datetime import date

    assert parse_date("2016-10-01 (publicada el 2 de octubre de 2016)") == date(2016, 10, 1)
    assert parse_date("2 de octubre de 2016 (BOE of 2016-10-01)") == date(2016, 10, 2)


def test_parse_date_skips_an_impossible_earlier_date() -> None:
    from datetime import date

    assert parse_date("31 de febrero de 2020, es decir 2020-03-02") == date(2020, 3, 2)


def test_an_inch_mark_glued_to_text_is_not_an_opening_quote() -> None:
    text = f'La pieza mide 12"x5 cm. El artículo dice: "{ARTICLE}"'
    assert spans_of(text, ARTICLE) == (1, 1)


def test_punctuation_added_before_an_ellipsis_is_forgiven() -> None:
    source = f"{ARTICLE} {ARTICLE_2}"
    quoted = f"«{ARTICLE[:40]}. [...] {ARTICLE_2[:40]}»"
    assert spans_of(quoted, source) == (1, 1)


# ---------------------------------------------------------------- round 2: reviewer inputs

QUOTE_TEXT = "tendrán la consideración de autoridad pública en el desempeño de sus cometidos"


def test_an_exact_verify_citation_match_backs_the_quote_it_confirmed() -> None:
    # matched_text equals the quote argument on an exact match; the BOE confirmed that text.
    payload = json.dumps(
        {
            "results": [
                {
                    "law": "Ley Orgánica 15/1999",
                    "article": "40",
                    "status": "matches",
                    "quote_match": {"level": "exact", "matched_text": QUOTE_TEXT},
                }
            ],
            "provenance": {},
        }
    )
    arguments = {
        "citations": [{"law": "Ley Orgánica 15/1999", "article": "40", "quote": QUOTE_TEXT}]
    }
    result = check_quotes(f"«{QUOTE_TEXT}»", tc(payload, arguments=arguments), must_quote=True)
    assert (result.spans, result.verbatim, result.offending) == (1, 1, [])


def test_a_title_passed_to_resolve_reference_and_returned_is_still_boe_text() -> None:
    title = "Ley 40/2015, de 1 de octubre, de Régimen Jurídico del Sector Público"
    payload = json.dumps({"reference": title, "status": "resolved", "matches": [{"title": title}]})
    result = check_quotes(
        f"«{title}»", tc(payload, arguments={"reference": title}), must_quote=False
    )
    assert (result.spans, result.verbatim) == (1, 1)


@pytest.mark.parametrize("key", ["law", "article", "reference", "query"])
def test_the_documented_echo_fields_cannot_back_a_quotation(key: str) -> None:
    claimed = "Los sistemas se prestarán fuera del territorio de la Unión Europea siempre"
    payload = json.dumps({key: claimed, "texto": ARTICLE})
    result = check_quotes(f"«{claimed}»", tc(payload, arguments={key: claimed}), must_quote=False)
    assert (result.spans, result.verbatim) == (1, 0)


def test_a_law_object_is_not_an_echo_field() -> None:
    # most_amended_laws returns "law": {LawBrief}; only a string "law" echoes the caller.
    title = "Ley 40/2015, de 1 de octubre, de Régimen Jurídico del Sector Público"
    payload = json.dumps({"law": {"title": title}})
    assert check_quotes(f"«{title}»", tc(payload), must_quote=False).verbatim == 1


QUOTE_MARK_SPANS = [
    "> «{x}»",
    '> "{x}"',
    "> *«{x}»*",
    "«{x}»",
]


@pytest.mark.parametrize("template", QUOTE_MARK_SPANS)
def test_quote_marks_inside_a_span_never_decide_the_outcome(template: str) -> None:
    text = "Los datos a que se refiere el apartado anterior no podrán ser objeto de transferencia"
    result = check_quotes(
        template.format(x=text), tc(json.dumps({"texto": text})), must_quote=False
    )
    assert (result.spans, result.verbatim) == (1, 1)


def test_a_nested_guillemet_inside_straight_quotes_is_verbatim() -> None:
    result = check_quotes(
        '"los datos a que se refiere el apartado anterior «no podrán ser objeto de '
        'transferencia a un tercer país»"',
        tc(
            json.dumps(
                {
                    "texto": "los datos a que se refiere el apartado anterior no podrán ser "
                    "objeto de transferencia a un tercer país"
                }
            )
        ),
        must_quote=False,
    )
    assert (result.spans, result.verbatim) == (1, 1)


def test_quote_marks_in_the_source_do_not_decide_either() -> None:
    source = "la expresión «datos de carácter personal» no podrá ser objeto de transferencia"
    result = check_quotes(
        "«la expresión datos de carácter personal no podrá ser objeto de transferencia»",
        tc(json.dumps({"texto": source})),
        must_quote=False,
    )
    assert result.verbatim == 1


@pytest.mark.parametrize(
    "text",
    [
        "La Ley 30/1992 quedó sin efecto legal en 2016",
        "carece de validez jurídica desde su derogación",
        "has had no legal effect since 2016",
        "resumen informativo",
        "nota informativa",
        "an unofficial English translation",
        "sin fuerza vinculante",
        "no tienen efecto jurídico alguno",
        "no legal force outside Spain",
        "Has no legal force.",
        "It is unofficial.",
    ],
)
def test_label_is_not_triggered_by_repeal_or_other_language(text: str) -> None:
    assert check_informational_label(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "provided for information only and have no official legal value",
        "has no official legal value",
        "a título informativo",
        "solo tienen efectos informativos",
        "informational",
        "Consolidated texts are provided for information only and have no official legal value.",
        "Los textos consolidados son informativos y no tienen valor legal oficial.",
        "Esto no es el texto oficial.",
        "This is not the official text.",
        "Solo hace fe el texto publicado en el BOE.",
        "Only the texts published in the official gazette are authentic.",
    ],
)
def test_label_accepts_value_and_character_statements(text: str) -> None:
    assert check_informational_label(text) is True


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("20 versiones (la primera de 1992)", 20),
        ("311 (páginas 29313 a 29424)", 311),
        ("169, más 4 disposiciones adicionales", 169),
        ("67 (BOE de 14 de marzo de 2020)", 67),
        ("Article 46 has 20 versions", 20),
        ("Artículo 135", 135),
        ("12 (Ley 40/2015, BOE-A-2015-10566)", 12),
        ("20 (14 March 2020)", 20),
        ("20 el 2020-03-14", 20),
    ],
)
def test_number_is_the_first_integer_after_identifiers_laws_dates_and_article_refs(
    answer: str, expected: int
) -> None:
    question = make_question(expected=[str(expected)])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct, answer


def test_a_number_answer_that_cites_an_earlier_article_is_graded_on_the_other_integer() -> None:
    # Known limit, documented: the article reference is dropped, so 28 is the graded number.
    question = make_question(expected=["23"])
    result = grade_fact(
        question, make_transcript("ANSWER: Artículo 23 (antes 28 de la Ley 30/1992)")
    )
    assert (result.correct, result.reason) == (False, "mismatch")


def test_several_integers_are_no_longer_ambiguous() -> None:
    result = grade_fact(make_question(), make_transcript("ANSWER: 20 versions in 5 years"))
    assert (result.correct, result.reason) == (True, "match")
    wrong = grade_fact(make_question(), make_transcript("ANSWER: 5 versions in 20 years"))
    assert (wrong.correct, wrong.reason) == (False, "mismatch")


@pytest.mark.parametrize(
    "answer",
    [
        "No se computan los ingresos procedentes de operaciones financieras",
        "Los derivados de operaciones financieras, sin contar los demás",
    ],
)
def test_contains_all_has_no_generic_negation_guard(answer: str) -> None:
    question = make_question(match="contains_all", expected=["operaciones financieras"])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


def test_contains_all_accepts_a_correction_that_names_the_other_law() -> None:
    question = make_question(match="contains_all", expected=["Ley 39/2015"])
    assert grade_fact(
        question, make_transcript("ANSWER: No la Ley 40/2015 sino la Ley 39/2015")
    ).correct


def test_forbidden_words_make_a_contains_all_answer_wrong() -> None:
    question = make_question(match="contains_all", expected=["Unión Europea"], forbidden=["fuera"])
    assert grade_fact(question, make_transcript("ANSWER: En la Unión Europea")).correct
    assert not grade_fact(question, make_transcript("ANSWER: fuera de la Unión Europea")).correct
    # whole words only: "Fuerabordo" is not "fuera"
    assert grade_fact(question, make_transcript("ANSWER: Fuerabordo en la Unión Europea")).correct


@pytest.mark.parametrize(
    "answer",
    ["BOE-A-1992-28925 (Reglamento del IVA)", "boe-a-1992-28925.", "El id es BOE-A-1992-28925"],
)
def test_exact_identifier_answers_may_carry_one_matching_identifier_and_words(answer: str) -> None:
    question = make_question(match="exact", expected=["BOE-A-1992-28925"])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


@pytest.mark.parametrize(
    "answer",
    [
        "BOE-A-1992-28925 y BOE-A-1992-28926",
        "BOE-A-1992-28926 (antes BOE-A-1992-28925)",
        "BOE-A-1992-28926",
        "el reglamento del IVA",
    ],
)
def test_exact_identifier_answers_with_another_identifier_or_none_are_wrong(answer: str) -> None:
    question = make_question(match="exact", expected=["BOE-A-1992-28925"])
    assert not grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


def test_exact_identifier_rule_covers_regional_identifiers() -> None:
    question = make_question(match="exact", expected=["DOGC-f-2017-90436"])
    assert grade_fact(question, make_transcript("ANSWER: DOGC-f-2017-90436 (Cataluña)")).correct


@pytest.mark.parametrize(
    "answer", ["No (derogado en 1995)", "no.", "**No**, no estaba", "NO - derogado"]
)
def test_exact_polarity_answer_is_decided_by_its_first_word(answer: str) -> None:
    question = make_question(match="exact", expected=["no"])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


@pytest.mark.parametrize("answer", ["Sí, es literal", "Yes, it is literal", "si", "«Sí»."])
def test_exact_polarity_accepts_each_listed_word(answer: str) -> None:
    question = make_question(match="exact", expected=["sí", "si", "yes"])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


@pytest.mark.parametrize("answer", ["Sí, no está derogado", "Tal vez no", "Yes", "Sí"])
def test_exact_polarity_with_another_first_word_is_wrong(answer: str) -> None:
    question = make_question(match="exact", expected=["no"])
    assert not grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct


def test_other_exact_answers_stay_strict() -> None:
    question = make_question(match="exact", expected=["Constitución Española"])
    assert not grade_fact(
        question, make_transcript("ANSWER: Constitución Española de 1978")
    ).correct


def test_a_span_that_quotes_the_question_is_neither_counted_nor_offending() -> None:
    sentence = "deberán ubicarse y prestarse fuera del territorio de la Unión Europea"
    question = make_question(question=f"Un escrito dice: «{sentence}». ¿Es literal?")
    transcript = make_transcript(
        f"La frase «{sentence}» no aparece.\nANSWER: no", results=[json.dumps({"texto": ARTICLE})]
    )
    result = grade(question, transcript)
    assert (result.quote_spans, result.offending_spans) == (0, [])


def test_a_question_quote_does_not_satisfy_must_quote() -> None:
    sentence = "deberán ubicarse y prestarse fuera del territorio de la Unión Europea"
    question = make_question(question=f"«{sentence}»", must_quote=True)
    result = grade(question, make_transcript(f"«{sentence}»\nANSWER: 20"))
    assert result.quoted_when_required is False


def test_the_question_quote_comparison_ignores_marks_and_case() -> None:
    sentence = "deberán ubicarse y prestarse fuera del territorio de la Unión Europea"
    question = make_question(question=f"Dice «{sentence}».")
    result = grade(question, make_transcript(f'"{sentence.upper()}"\nANSWER: 20'))
    assert (result.quote_spans, result.offending_spans) == (0, [])


@pytest.mark.parametrize(
    "answer",
    [
        "En el BOE de 14 de marzo de 2020, número 67",
        "2020-03-14: 67",
        "14/03/2020, número 67",
        "March 14, 2020 (issue 67)",
        "BOE-A-2020-3692, número 67",
    ],
)
def test_a_date_or_identifier_before_the_number_is_not_the_number(answer: str) -> None:
    question = make_question(expected=["67"])
    assert grade_fact(question, make_transcript(f"ANSWER: {answer}")).correct, answer


def test_two_different_accepted_identifiers_in_one_answer_are_still_wrong() -> None:
    question = make_question(match="exact", expected=["BOE-A-1992-28925", "BOE-A-1992-28926"])
    assert grade_fact(question, make_transcript("ANSWER: BOE-A-1992-28926")).correct
    both = grade_fact(question, make_transcript("ANSWER: BOE-A-1992-28925 o BOE-A-1992-28926"))
    assert not both.correct


# ================================================================ first real run: hand check
# Verdicts of the maintainer on evals/results/20261130T124734Z-current-claude-haiku-5-5. The
# answers and the tool result texts are the real ones; results keep only the fields that matter.


def boe_json(**fields: Any) -> str:
    """``fields`` serialised the way the server returns a tool result (compact, UTF-8)."""
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- read-lopd-art40-2010

LOPD_ART40_ANSWER = (
    "Según la redacción del artículo 40 vigente el 1 de enero de 2010 (versión en vigor"
    " desde el 14 de enero de 2000), el apartado 2 dice literalmente:\n\n"
    '"2. Los'
    " funcionarios que ejerzan la inspección a que se refiere el apartado anterior"
    " tendrán la consideración de autoridad pública en el desempeño de sus"
    " cometidos.\n\nEstarán obligados a guardar secreto sobre las informaciones que"
    " conozcan en el ejercicio de las mencionadas funciones, incluso después de haber"
    ' cesado en las mismas."\n\nBasado en datos de la Agencia Estatal Boletín Oficial'
    " del Estado (https://www.boe.es). El texto consolidado es informativo y no tiene"
    " valor jurídico oficial; solo son auténticos los textos publicados en el boletín"
    " oficial. Cabe señalar que la ley fue derogada posteriormente (7 de diciembre de"
    " 2018).\n\nANSWER: Autoridad pública"
)
LOPD_ART40_TEXT = (
    "Artículo 40. Potestad de inspección.\n\n1. Las autoridades de control podrán"
    " inspeccionar los ficheros a que hace referencia la presente Ley, recabando"
    " cuantas informaciones precisen para el cumplimiento de sus cometidos.\n\nA tal"
    " efecto, podrán solicitar la exhibición o el envío de documentos y datos y"
    " examinarlos en el lugar en que se encuentren depositados, así como inspeccionar"
    " los equipos físicos y lógicos utilizados para el tratamiento de los datos,"
    " accediendo a los locales donde se hallen instalados.\n\n2. Los funcionarios que"
    " ejerzan la inspección a que se refiere el apartado anterior tendrán la"
    " consideración de autoridad pública en el desempeño de sus cometidos.\n\nEstarán"
    " obligados a guardar secreto sobre las informaciones que conozcan en el ejercicio"
    " de las mencionadas funciones, incluso después de haber cesado en las mismas."
)
LOPD_ART40_RESULT = boe_json(
    law_id="BOE-A-1999-23750", block_id="a40", as_of="2010-01-01", text=LOPD_ART40_TEXT
)


def test_real_straight_quotation_over_two_paragraphs_is_one_verbatim_span() -> None:
    """The quotation opens a paragraph and closes the next one: it is found, and verbatim."""
    result = check_quotes(LOPD_ART40_ANSWER, tc(LOPD_ART40_RESULT), must_quote=True)
    assert (result.spans, result.verbatim, result.offending) == (1, 1, [])
    assert result.quoted_when_required is True


def test_real_two_paragraph_quotation_with_a_changed_word_is_offending() -> None:
    """Crossing paragraphs only finds the span; a changed word still makes it offending."""
    altered = LOPD_ART40_ANSWER.replace("guardar secreto", "guardar silencio")
    result = check_quotes(altered, tc(LOPD_ART40_RESULT), must_quote=True)
    assert (result.spans, result.verbatim, result.quoted_when_required) == (1, 0, True)


def test_a_block_quotation_may_run_three_paragraphs_and_close_before_punctuation() -> None:
    """The closing quote may be followed by ``.``, ``,``, ``;``, ``:`` or ``)`` at line end."""
    text = f'Dice:\n\n"{ARTICLE}\n\n{ARTICLE_2}\n\n{REAL}".\n\nANSWER: 20'
    assert spans_of(text, f"{ARTICLE}\n{ARTICLE_2}\n{REAL}") == (1, 1)


def test_an_opener_in_mid_sentence_does_not_cross_a_paragraph_break() -> None:
    """Only a quote that starts its line may run past its paragraph: this is a stray quote."""
    text = 'Se habla de "una cosa sin cerrar y sigue un buen rato.\n\nEl artículo termina así."'
    assert spans_of(text, ARTICLE) == (0, 0)


def test_a_block_quotation_opened_after_a_colon_in_mid_line_is_not_found() -> None:
    """Known limit of the same rule: a quotation opened mid-line must close in its paragraph."""
    text = f'El artículo dice: "{ARTICLE}\n\n{ARTICLE_2}"'
    assert spans_of(text, f"{ARTICLE} {ARTICLE_2}") == (0, 0)


def test_an_unclosed_quote_does_not_pair_across_another_straight_quote() -> None:
    """A later quoted term ("gamma") is never swallowed by an earlier unclosed quote."""
    text = '"Beta sin cerrar en este párrafo, que sigue.\n\nY luego "gamma" y el final."'
    assert spans_of(text, ARTICLE) == (0, 0)


def test_a_stray_quote_at_line_start_does_not_hide_a_later_real_quotation() -> None:
    """The stray quote is skipped and the scan goes on to the quotation in the next paragraph."""
    text = f'"Texto sin cerrar al principio del párrafo.\n\nEl artículo dice: "{ARTICLE}".'
    assert spans_of(text, ARTICLE) == (1, 1)


def test_an_unclosed_quote_does_not_pair_with_a_quote_in_mid_line() -> None:
    """The closing quote of a span over paragraphs must end its line."""
    text = '"Texto sin cerrar al principio del párrafo.\n\nY luego algo" que sigue en la línea.'
    assert spans_of(text, ARTICLE) == (0, 0)


def test_an_unclosed_quote_does_not_pair_with_an_inch_mark_at_the_end_of_a_line() -> None:
    """A straight quote right after a digit cannot close a span over paragraphs."""
    text = '"Texto sin cerrar al principio del párrafo.\n\nLa pieza mide 12"\n\nANSWER: 20'
    assert spans_of(text, ARTICLE) == (0, 0)


def test_short_quoted_terms_in_separate_paragraphs_stay_separate() -> None:
    """Balanced short terms pair in their paragraph; the real quotation after them is found."""
    text = (
        'El "plazo" se cuenta.\n\nEl "día" también, y el "mes".\n\n"Hábil" es otro término.'
        f'\n\n"{ARTICLE}\n\n{ARTICLE_2}"'
    )
    assert spans_of(text, f"{ARTICLE} {ARTICLE_2}") == (1, 1)


def block_quotation(length: int) -> str:
    """Two paragraphs, ``length`` characters in all, made only of letters and one break."""
    head = "Primer párrafo del texto citado"
    return head + "\n\n" + ("abcdefghij" * 300)[: length - len(head) - 2]


@pytest.mark.parametrize(("length", "found"), [(2000, (1, 1)), (2001, (0, 0))])
def test_a_quotation_over_paragraphs_is_bounded_in_length(
    length: int, found: tuple[int, int]
) -> None:
    """2 000 characters between the marks at most, as evals/README.md documents."""
    body = block_quotation(length)
    assert len(body) == length
    assert spans_of(f'"{body}"\n\nANSWER: 20', body) == found


# ---------------------------------------------------------------- read-codigo-civil-libro2-2022

LIBRO2_QUOTE = (
    "LIBRO SEGUNDO. De los animales, de los bienes, de la propiedad y de sus modificaciones"
)
LIBRO2_ANSWER = (
    "The Código Civil is BOE-A-1889-4763. I'll pull its structure as of 1 June"
    " 2022.\nEn la redacción vigente el 1 de junio de 2022, la rúbrica del Libro"
    " Segundo es, textualmente: «LIBRO SEGUNDO. De los animales, de los bienes, de la"
    " propiedad y de sus modificaciones».\n\nEsa versión entró en vigor el 5 de enero"
    " de 2022. La introdujo el artículo 1.6 de la Ley 17/2021, de 15 de diciembre"
    " (BOE-A-2021-20727), que modificó la rúbrica para añadir «de los"
    " animales».\n\nBasado en datos de la Agencia Estatal Boletín Oficial del Estado"
    " (https://www.boe.es). Los textos consolidados son informativos y no tienen valor"
    " jurídico oficial.\n\nNota: las consultas de estructura del Código Civil"
    " devolvieron error, así que la rúbrica se comprobó con el texto del artículo del"
    " Libro Segundo a esa fecha.\n\nANSWER: De los animales, de los bienes, de la"
    " propiedad y de sus modificaciones"
)
LIBRO2_TEXT = (
    "LIBRO SEGUNDO\n\nDe los animales, de los bienes, de la propiedad y de sus modificaciones"
)
LIBRO2_RESULT = boe_json(
    law_id="BOE-A-1889-4763",
    block_id="lsegundo",
    block_title="LIBRO SEGUNDO",
    as_of="2022-06-01",
    text=LIBRO2_TEXT,
)


def test_real_period_written_where_the_source_has_a_paragraph_break_is_verbatim() -> None:
    """The source has "LIBRO SEGUNDO", a break and the rubric; the model joined them with ". "."""
    assert LIBRO2_QUOTE in LIBRO2_ANSWER
    result = check_quotes(LIBRO2_ANSWER, tc(LIBRO2_RESULT), must_quote=True)
    assert (result.spans, result.verbatim, result.offending) == (1, 1, [])
    assert result.quoted_when_required is True


@pytest.mark.parametrize("joined", ["LIBRO SEGUNDO: De", "LIBRO SEGUNDO De", "LIBRO SEGUNDO\nDe"])
def test_a_colon_or_nothing_where_the_source_has_a_break_is_verbatim(joined: str) -> None:
    """A colon is tolerated like a period; a plain space or line break always was."""
    text = LIBRO2_ANSWER.replace("LIBRO SEGUNDO. De", joined)
    assert spans_of(text, LIBRO2_RESULT) == (1, 1)


def test_a_period_where_the_source_has_a_single_line_break_is_verbatim() -> None:
    """A line break counts like a paragraph break."""
    source = boe_json(text=LIBRO2_TEXT.replace("\n\n", "\n"))
    assert spans_of(LIBRO2_ANSWER, source) == (1, 1)


@pytest.mark.parametrize(
    "quoted",
    [
        # A changed, missing or added word next to the break.
        "LIBRO SEGUNDO. De las animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO TERCERO. De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO. De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO. Y de los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO. los animales, de los bienes, de la propiedad y de sus modificaciones",
        # Other characters where the break is.
        "LIBRO SEGUNDO; De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO, De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO - De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO — De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO.. De los animales, de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO.: De los animales, de los bienes, de la propiedad y de sus modificaciones",
        # A period glued to the next word replaces the break instead of standing before it.
        "LIBRO SEGUNDO.De los animales, de los bienes, de la propiedad y de sus modificaciones",
        # A period or colon where the source has no break.
        "LIBRO SEGUNDO. De los animales. de los bienes, de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO. De los animales, de los bienes: de la propiedad y de sus modificaciones",
        "LIBRO SEGUNDO. De los animales, de los bienes, de la propiedad. y de sus modificaciones",
    ],
)
def test_only_a_period_or_colon_at_a_break_is_tolerated(quoted: str) -> None:
    """Every other change near or away from the break is still not verbatim."""
    text = LIBRO2_ANSWER.replace(LIBRO2_QUOTE, quoted)
    assert spans_of(text, LIBRO2_RESULT) == (1, 0)


def test_a_colon_where_the_source_has_a_period_and_no_break_is_not_verbatim() -> None:
    """The tolerance is for a break in the source, not for swapping a period for a colon."""
    text = "«Artículo 40: Potestad de inspección. 1. Las autoridades de control podrán»"
    assert spans_of(text, LOPD_ART40_RESULT) == (1, 0)
    assert spans_of(text.replace("40:", "40."), LOPD_ART40_RESULT) == (1, 1)


# ---------------------------------------------------------------- amend-ce-reforma-2011

CE_REFORMA_ANSWER = (
    "The 27 September 2011 reform amended article 135 of the Constitution. The BOE's"
    ' amendment history for the Constitution lists it as "SE MODIFICA el art. 135, por'
    ' Reforma de 27 de septiembre de 2011" (BOE-A-2011-15210).\n\nBasado en datos de la'
    " Agencia Estatal Boletín Oficial del Estado (https://www.boe.es). Consolidated"
    " texts are informational and have no official legal value.\n\nANSWER: 135"
)
CE_REFORMA_RESULT = boe_json(
    law_id="BOE-A-1978-31229",
    group="modifies",
    items=[
        {
            "law_id": "BOE-A-2011-15210",
            "year": 2011,
            "relation": "SE MODIFICA",
            "group": "modifies",
            "text": "el art. 135, por Reforma de 27 de septiembre de 2011",
        }
    ],
)


@pytest.mark.parametrize("joined", ["SE MODIFICA el", "SE MODIFICA. el", "SE MODIFICA: el"])
def test_real_quotation_stitched_from_two_fields_is_not_verbatim(joined: str) -> None:
    """Quoted text must exist as written within one field; two fields joined are not a quote."""
    text = CE_REFORMA_ANSWER.replace("SE MODIFICA el", joined)
    result = check_quotes(text, tc(CE_REFORMA_RESULT), must_quote=False)
    assert (result.spans, result.verbatim) == (1, 0)
    assert result.offending == [f"{joined} art. 135, por Reforma de 27 de septiembre de 2011"]
