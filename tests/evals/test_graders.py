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


def test_a_string_that_echoes_a_call_argument_cannot_back_a_quotation() -> None:
    claimed = "Los sistemas se prestarán fuera del territorio de la Unión Europea siempre"
    echoing = tc(json.dumps({"quote": claimed, "found": False}), arguments={"quote": claimed})
    result = check_quotes(f"«{claimed}»", echoing, must_quote=False)
    assert (result.spans, result.verbatim) == (1, 0)


def test_an_argument_echo_inside_a_list_is_dropped_but_other_strings_stay() -> None:
    claimed = "Los sistemas se prestarán fuera del territorio de la Unión Europea siempre"
    payload = json.dumps({"echo": [claimed], "texto": ARTICLE})
    calls = tc(payload, arguments={"nested": {"quote": [claimed]}})
    assert check_quotes(f"«{claimed}»", calls, must_quote=False).verbatim == 0
    assert check_quotes(f"«{ARTICLE}»", calls, must_quote=False).verbatim == 1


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


def test_an_unpaired_opening_straight_quote_cannot_cross_a_paragraph_break() -> None:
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


def test_number_with_two_remaining_candidates_is_ambiguous_and_incorrect() -> None:
    question = make_question(question="How many versions?", expected=["20"])
    result = grade_fact(question, make_transcript("ANSWER: 20 versions in 5 years"))
    assert (result.correct, result.reason) == (False, "ambiguous")


def test_the_same_number_twice_is_not_ambiguous() -> None:
    assert grade_fact(make_question(), make_transcript("ANSWER: 20 (veinte: 20)")).correct


def test_number_keeps_a_single_integer_even_when_the_question_has_it() -> None:
    question = make_question(question="Which article of 1978 ... in 2020?", expected=["2020"])
    assert grade_fact(question, make_transcript("ANSWER: 2020")).correct


def test_number_uses_the_question_only_to_drop_candidates_never_to_empty_them() -> None:
    question = make_question(question="Art 46 and 47?", expected=["46"])
    result = grade_fact(question, make_transcript("ANSWER: 46 y 47"))
    assert (result.correct, result.reason) == (False, "ambiguous")


def test_contains_all_matches_on_word_boundaries() -> None:
    question = make_question(match="contains_all", expected=["derogada"])
    assert grade_fact(question, make_transcript("ANSWER: Derogada.")).correct
    assert not grade_fact(question, make_transcript("ANSWER: nonderogada")).correct
    assert not grade_fact(question, make_transcript("ANSWER: derogadas")).correct


@pytest.mark.parametrize(
    "answer",
    ["no derogada", "No está derogada", "fuera de la Unión Europea", "nunca derogada, vigente"],
)
def test_contains_all_rejects_a_negated_match(answer: str) -> None:
    question = make_question(match="contains_all", expected=["derogada", "unión europea"])
    assert not grade_fact(question, make_transcript(f"ANSWER: {answer} unión europea")).correct


def test_a_negator_in_another_clause_does_not_reject() -> None:
    question = make_question(match="contains_all", expected=["derogada"])
    assert grade_fact(question, make_transcript("ANSWER: no vigente, derogada")).correct


def test_an_expected_phrase_that_itself_negates_is_matched_as_written() -> None:
    question = make_question(match="contains_all", expected=["no derogada"])
    assert grade_fact(question, make_transcript("ANSWER: La norma no derogada")).correct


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
