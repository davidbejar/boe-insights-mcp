"""Tests of the paired comparison of two runs, with hand-computed tiny cases."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals.compare import (
    METRICS,
    Comparison,
    MetricResult,
    bootstrap_interval,
    compare,
    main,
    render_markdown,
    sign_test_p_value,
)
from evals.graders import Grade
from evals.transcript import Transcript, Usage


def pair(
    question_id: str,
    *,
    arm: str = "a",
    repeat: int = 0,
    correct: bool = True,
    attribution: bool = True,
    link: bool = True,
    label: bool = True,
    spans: int = 0,
    verbatim: int = 0,
    required: bool | None = None,
    stopped: str = "end_turn",
) -> tuple[Grade, Transcript]:
    """A grade and its transcript, with only the fields the comparison reads."""
    grade = Grade(
        question_id=question_id,
        correct=correct,
        reason="match" if correct else "mismatch",
        attribution_text=attribution,
        attribution_text_strict=attribution,
        attribution_link=link,
        informational_label=label,
        quote_spans=spans,
        quote_spans_verbatim=verbatim,
        offending_spans=[],
        quoted_when_required=required,
    )
    transcript = Transcript(
        question_id=question_id,
        arm=arm,
        model="m",
        repeat=repeat,
        final_text="",
        tool_calls=[],
        usage=Usage(),
        turns=1,
        duration_seconds=0.0,
        stopped_reason=stopped,
        error=None,
    )
    return grade, transcript


def metric(result: Comparison, name: str) -> MetricResult:
    """The result row of one metric."""
    return next(row for row in result.metrics if row.metric == name)


# ---------------------------------------------------------------- the sign test


@pytest.mark.parametrize(
    ("improved", "worse", "expected"),
    [
        (5, 0, 0.0625),  # 2 * (1/32)
        (0, 5, 0.0625),
        (3, 1, 0.625),  # 2 * (1 + 4) / 16
        (2, 2, 1.0),  # the two-sided p-value is capped at 1
        (0, 0, 1.0),
        (10, 0, 2 / 1024),
    ],
)
def test_sign_test_p_value(improved: int, worse: int, expected: float) -> None:
    assert sign_test_p_value(improved, worse) == pytest.approx(expected)


# ---------------------------------------------------------------- the paired difference


def test_paired_difference_improved_same_worse_and_means() -> None:
    a = [
        pair("q1", correct=False),
        pair("q2", correct=True),
        pair("q3", correct=True),
        pair("q4", correct=False),
    ]
    b = [
        pair("q1", arm="b", correct=True),
        pair("q2", arm="b", correct=True),
        pair("q3", arm="b", correct=False),
        pair("q4", arm="b", correct=True),
    ]
    row = metric(compare(a, b), "correct")
    assert row.n_questions == 4
    assert (row.mean_a, row.mean_b) == (0.5, 0.75)
    assert row.mean_difference == pytest.approx(0.25)  # (+1 + 0 - 1 + 1) / 4
    assert (row.improved, row.same, row.worse) == (2, 1, 1)
    assert row.p_value == pytest.approx(1.0)  # 2 * P(X <= 1), n = 3: 2 * 4/8 capped at 1


def test_the_unit_is_the_question_with_repeats_averaged() -> None:
    a = [pair("q1", repeat=0, correct=True), pair("q1", repeat=1, correct=False)]
    b = [pair("q1", arm="b", repeat=0, correct=True), pair("q1", arm="b", repeat=1, correct=True)]
    row = metric(compare(a, b), "correct")
    assert (row.n_questions, row.mean_a, row.mean_b) == (1, 0.5, 1.0)
    assert row.mean_difference == pytest.approx(0.5)


def test_questions_without_a_valid_run_in_both_arms_are_dropped() -> None:
    a = [pair("q1"), pair("q2"), pair("q3", stopped="max_turns")]
    b = [pair("q1", arm="b"), pair("q3", arm="b"), pair("q4", arm="b")]
    result = compare(a, b)
    assert result.paired_questions == ["q1"]
    assert metric(result, "correct").n_questions == 1
    assert result.unpaired == {"q2": "only in A", "q3": "no valid run in A", "q4": "only in B"}


def test_abnormal_runs_are_not_averaged_in() -> None:
    a = [pair("q1", correct=True), pair("q1", repeat=1, correct=False, stopped="max_tokens")]
    b = [pair("q1", arm="b", correct=True)]
    assert metric(compare(a, b), "correct").mean_a == 1.0


def test_verbatim_metric_only_uses_answers_that_quote() -> None:
    a = [
        pair("q1", spans=2, verbatim=1),
        pair("q2", spans=0),
        pair("q3", spans=1, verbatim=1),
    ]
    b = [
        pair("q1", arm="b", spans=2, verbatim=2),
        pair("q2", arm="b", spans=1, verbatim=1),
        pair("q3", arm="b", spans=0),
    ]
    row = metric(compare(a, b), "all_quotes_verbatim")
    assert row.n_questions == 1  # only q1 has quotes in both arms
    assert (row.mean_a, row.mean_b, row.improved) == (0.0, 1.0, 1)


def test_quoted_when_required_only_uses_required_questions() -> None:
    a = [pair("q1", required=False), pair("q2", required=None)]
    b = [pair("q1", arm="b", required=True), pair("q2", arm="b", required=None)]
    row = metric(compare(a, b), "quoted_when_required")
    assert (row.n_questions, row.mean_difference) == (1, 1.0)


def test_a_metric_with_no_common_questions_is_empty_not_an_error() -> None:
    row = metric(compare([pair("q1")], [pair("q1", arm="b")]), "quoted_when_required")
    assert row.n_questions == 0
    assert row.mean_difference is None
    assert row.ci_low is None and row.p_value is None


def test_every_named_metric_is_reported_in_order() -> None:
    result = compare([pair("q1")], [pair("q1", arm="b")])
    assert [row.metric for row in result.metrics] == list(METRICS)
    assert set(METRICS) == {
        "correct",
        "attribution_text",
        "attribution_link",
        "informational_label",
        "all_quotes_verbatim",
        "quoted_when_required",
    }


# ---------------------------------------------------------------- the bootstrap


def test_bootstrap_of_identical_differences_is_that_value() -> None:
    assert bootstrap_interval([0.5, 0.5, 0.5], resamples=200, seed=1) == (0.5, 0.5)


def test_bootstrap_is_reproducible_with_the_seed_and_differs_between_seeds() -> None:
    diffs = [1.0, 0.0, 0.0, -1.0, 1.0, 0.5, 0.0, 1.0]
    first = bootstrap_interval(diffs, resamples=2000, seed=7)
    assert first == bootstrap_interval(diffs, resamples=2000, seed=7)
    # Few resamples of few questions: the seed is visible in the result.
    assert bootstrap_interval(diffs, resamples=7, seed=1) != bootstrap_interval(
        diffs, resamples=7, seed=2
    )
    low, high = first
    assert low <= sum(diffs) / len(diffs) <= high
    assert low >= -1.0 and high <= 1.0


def test_bootstrap_interval_of_all_improved_questions_excludes_zero() -> None:
    low, high = bootstrap_interval([1.0] * 5 + [0.0], resamples=1000, seed=0)
    assert low > 0.0 and high <= 1.0


def test_compare_is_reproducible() -> None:
    a = [pair(f"q{i}", correct=i % 2 == 0) for i in range(10)]
    b = [pair(f"q{i}", arm="b", correct=i % 3 == 0) for i in range(10)]
    assert compare(a, b) == compare(a, b)


# ---------------------------------------------------------------- rendering


def test_render_markdown_has_a_row_per_metric_and_the_power_sentence() -> None:
    a = [pair(f"q{i}", correct=False) for i in range(5)]
    b = [pair(f"q{i}", arm="b", correct=True) for i in range(5)]
    text = render_markdown(compare(a, b))
    assert text.count("\n| ") >= len(METRICS) + 1
    assert "0.0625" in text
    assert "| 5 | 0 | 0 |" in text
    assert "25 points" in text
    assert "primary" in text


def test_render_names_the_dropped_questions() -> None:
    text = render_markdown(compare([pair("q1"), pair("q2")], [pair("q1", arm="b")]))
    assert "q2" in text
    assert "only in A" in text


# ---------------------------------------------------------------- the command


def write_run(folder: Path, runs: list[tuple[Grade, Transcript]]) -> Path:
    """A results folder holding only ``transcripts.jsonl``, as the runner writes it."""
    folder.mkdir()
    (folder / "transcripts.jsonl").write_text(
        "".join(t.model_dump_json() + "\n" for _, t in runs), encoding="utf-8"
    )
    return folder


def test_main_regrades_two_run_folders_and_prints_the_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from evals.questions import load_questions

    question = load_questions().questions[0]
    good = pair(question.id)[1].model_copy(update={"final_text": f"ANSWER: {question.expected[0]}"})
    bad = pair(question.id, arm="b")[1].model_copy(update={"final_text": "ANSWER: nope"})
    first = write_run(tmp_path / "a", [(pair(question.id)[0], good)])
    second = write_run(tmp_path / "b", [(pair(question.id)[0], bad)])

    assert main([str(first), str(second)]) == 0

    out = capsys.readouterr().out
    assert "correct" in out
    assert "-100.0" in out


def test_main_reports_a_missing_folder_and_unknown_questions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([str(tmp_path / "nope"), str(tmp_path / "nada")]) == 1
    assert "transcripts.jsonl" in capsys.readouterr().err

    first = write_run(tmp_path / "a", [pair("not-a-question")])
    second = write_run(tmp_path / "b", [pair("not-a-question", arm="b")])
    assert main([str(first), str(second)]) == 1
    assert "not-a-question" in capsys.readouterr().err


def test_main_ignores_blank_lines_in_the_transcript_file(tmp_path: Path) -> None:
    from evals.compare import load_graded

    folder = write_run(tmp_path / "a", [])
    transcript = pair("resolve-rd1624-iva-id")[1]
    (folder / "transcripts.jsonl").write_text(
        "\n" + transcript.model_dump_json() + "\n\n", encoding="utf-8"
    )
    assert len(load_graded(folder)) == 1
    assert json.loads(transcript.model_dump_json())["question_id"] == "resolve-rd1624-iva-id"


def test_bootstrap_with_few_resamples_is_reproducible_for_every_seed() -> None:
    diffs = [1.0, 0.0, 0.0, -1.0, 1.0, 0.5, 0.0, 1.0]
    for seed in range(8):
        assert bootstrap_interval(diffs, resamples=5, seed=seed) == bootstrap_interval(
            diffs, resamples=5, seed=seed
        )


def test_a_small_difference_still_counts_as_improved_or_worse() -> None:
    a = [pair("q1", repeat=r, correct=r < 2) for r in range(4)]  # 0.5
    b = [pair("q1", arm="b", repeat=r, correct=r < 3) for r in range(4)]  # 0.75
    row = metric(compare(a, b), "correct")
    assert (row.improved, row.same, row.worse) == (1, 0, 0)
