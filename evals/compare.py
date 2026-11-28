"""Paired comparison of two runs (two arms) of the evaluation, question by question.

Reads two results folders (``transcripts.jsonl`` of each, as ``evals.run`` writes them), grades
them again with the current ``evals.graders`` and ``evals.questions``, and compares them on the
metrics of ``METRICS``. The unit of analysis is the question, not the run: repeats of one
question are not independent samples, so each question gets one score per arm (the mean over its
repeats) and the arms are compared on the questions both have. Runs that did not end normally
(``evals.report.ended_normally``) are not used. Only the standard library does the statistics.

Usage: ``uv run python -m evals.compare RUN_DIR_A RUN_DIR_B``.
"""

from __future__ import annotations

import argparse
import math
import random
import sys
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from evals.graders import Grade, grade
from evals.questions import QuestionFileError, load_questions
from evals.report import ended_normally
from evals.transcript import Transcript

RESAMPLES = 10_000
SEED = 0
CONFIDENCE_TAIL = 0.025  # 95% interval: 2.5% in each tail
_TOLERANCE = (
    1e-12  # scores are means of fractions; this keeps float noise from counting as a change
)

Run = tuple[Grade, Transcript]


def _bool(value: bool) -> float:
    """1.0 or 0.0."""
    return 1.0 if value else 0.0


def _all_quotes_verbatim(item: Run) -> float | None:
    """1.0 when every quoted span is verbatim; ``None`` for an answer with no quotes."""
    grade_ = item[0]
    if grade_.quote_spans == 0:
        return None
    return _bool(grade_.quote_spans_verbatim == grade_.quote_spans)


def _quoted_when_required(item: Run) -> float | None:
    """1.0 when a required quote is present; ``None`` for a question that does not need one."""
    required = item[0].quoted_when_required
    return None if required is None else _bool(required)


# The metrics, in the order of the report. A run scores ``None`` where the metric does not apply
# to it; it then does not count for its question.
METRICS: dict[str, Callable[[Run], float | None]] = {
    "correct": lambda item: _bool(item[0].correct),
    "attribution_text": lambda item: _bool(item[0].attribution_text),
    "attribution_link": lambda item: _bool(item[0].attribution_link),
    "informational_label": lambda item: _bool(item[0].informational_label),
    "all_quotes_verbatim": _all_quotes_verbatim,
    "quoted_when_required": _quoted_when_required,
}


class MetricResult(BaseModel):
    """The paired comparison of one metric over the questions both arms have scores for.

    Differences are B minus A: positive means B is better.
    """

    model_config = ConfigDict(extra="forbid")

    metric: str
    n_questions: int
    mean_a: float | None
    mean_b: float | None
    mean_difference: float | None
    ci_low: float | None  # bootstrap 95% interval of the mean difference, over questions
    ci_high: float | None
    p_value: float | None  # exact two-sided sign test, ties dropped
    improved: int
    same: int
    worse: int


class Comparison(BaseModel):
    """Everything ``compare`` found: the paired questions, the dropped ones and each metric."""

    model_config = ConfigDict(extra="forbid")

    label_a: str
    label_b: str
    paired_questions: list[str]
    unpaired: dict[str, str]  # question id -> why it is not in the comparison
    metrics: list[MetricResult]


def sign_test_p_value(improved: int, worse: int) -> float:
    """Exact two-sided sign test: ``2 * P(X <= min)`` for X ~ Binomial(n, 1/2), capped at 1.

    ``n`` is ``improved + worse``; ties are not passed in. With no non-tied question the test
    says nothing and the p-value is 1.
    """
    n = improved + worse
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(improved, worse) + 1)) / 2**n
    return min(1.0, 2 * tail)


def bootstrap_interval(
    differences: Sequence[float], *, resamples: int = RESAMPLES, seed: int = SEED
) -> tuple[float, float]:
    """Percentile 95% bootstrap interval of the mean of ``differences``.

    Resamples the questions with replacement. A ``random.Random(seed)`` of its own makes the
    result the same on every run. ``differences`` must not be empty.
    """
    rng = random.Random(seed)
    size = len(differences)
    means = sorted(sum(rng.choices(differences, k=size)) / size for _ in range(resamples))
    low = means[round(CONFIDENCE_TAIL * (resamples - 1))]
    high = means[round((1 - CONFIDENCE_TAIL) * (resamples - 1))]
    return low, high


def _scores(runs: Sequence[Run], metric: Callable[[Run], float | None]) -> dict[str, float]:
    """The score of each question: the mean of ``metric`` over its valid runs where it applies."""
    values: dict[str, list[float]] = defaultdict(list)
    for item in runs:
        value = metric(item)
        if value is not None:
            values[item[1].question_id].append(value)
    return {question: sum(found) / len(found) for question, found in values.items()}


def _label(runs: Sequence[Run], fallback: str) -> str:
    """``arm/model`` of the runs (several joined with ``+``), or ``fallback`` when empty."""
    names = sorted({f"{t.arm}/{t.model}" for _, t in runs})
    return "+".join(names) if names else fallback


def _metric_result(
    name: str,
    scores_a: dict[str, float],
    scores_b: dict[str, float],
    *,
    resamples: int,
    seed: int,
) -> MetricResult:
    """Compare the per-question scores of one metric on the questions scored in both arms."""
    common = sorted(scores_a.keys() & scores_b.keys())
    if not common:
        return MetricResult(
            metric=name,
            n_questions=0,
            mean_a=None,
            mean_b=None,
            mean_difference=None,
            ci_low=None,
            ci_high=None,
            p_value=None,
            improved=0,
            same=0,
            worse=0,
        )
    differences = [scores_b[q] - scores_a[q] for q in common]
    improved = sum(d > _TOLERANCE for d in differences)
    worse = sum(d < -_TOLERANCE for d in differences)
    low, high = bootstrap_interval(differences, resamples=resamples, seed=seed)
    return MetricResult(
        metric=name,
        n_questions=len(common),
        mean_a=sum(scores_a[q] for q in common) / len(common),
        mean_b=sum(scores_b[q] for q in common) / len(common),
        mean_difference=sum(differences) / len(differences),
        ci_low=low,
        ci_high=high,
        p_value=sign_test_p_value(improved, worse),
        improved=improved,
        same=len(common) - improved - worse,
        worse=worse,
    )


def compare(
    runs_a: Sequence[Run],
    runs_b: Sequence[Run],
    *,
    resamples: int = RESAMPLES,
    seed: int = SEED,
) -> Comparison:
    """Paired comparison of arm A and arm B over the questions that have valid runs in both.

    A run is valid when it ``ended_normally``; the others are ignored, so an infrastructure
    failure never reads as a model difference. Differences are B minus A.
    """
    valid_a = [item for item in runs_a if ended_normally(item[1])]
    valid_b = [item for item in runs_b if ended_normally(item[1])]
    questions_a = {t.question_id for _, t in runs_a}
    questions_b = {t.question_id for _, t in runs_b}
    valid_questions_a = {t.question_id for _, t in valid_a}
    valid_questions_b = {t.question_id for _, t in valid_b}
    paired = sorted(valid_questions_a & valid_questions_b)
    unpaired: dict[str, str] = {}
    for question in sorted(questions_a | questions_b):
        if question in paired:
            continue
        if question not in questions_b:
            unpaired[question] = "only in A"
        elif question not in questions_a:
            unpaired[question] = "only in B"
        elif question not in valid_questions_a:
            unpaired[question] = "no valid run in A"
        else:
            unpaired[question] = "no valid run in B"
    keep = set(paired)
    kept_a = [item for item in valid_a if item[1].question_id in keep]
    kept_b = [item for item in valid_b if item[1].question_id in keep]
    return Comparison(
        label_a=_label(runs_a, "A"),
        label_b=_label(runs_b, "B"),
        paired_questions=paired,
        unpaired=unpaired,
        metrics=[
            _metric_result(
                name,
                _scores(kept_a, metric),
                _scores(kept_b, metric),
                resamples=resamples,
                seed=seed,
            )
            for name, metric in METRICS.items()
        ],
    )


def _points(value: float | None, *, sign: bool = False) -> str:
    """A fraction as percentage points with one decimal (``+25.0``), or ``n/a``."""
    if value is None:
        return "n/a"
    return f"{value * 100:+.1f}" if sign else f"{value * 100:.1f}"


def render_markdown(comparison: Comparison) -> str:
    """The comparison as a Markdown table, the questions left out, and a note on power.

    Means are percentages; the difference and its interval are in percentage points, B minus A.
    """
    lines = [
        f"A = {comparison.label_a}; B = {comparison.label_b}; "
        f"{len(comparison.paired_questions)} paired questions. Difference = B minus A, "
        "in percentage points.",
        "",
        "| Metric | Questions | A (%) | B (%) | Difference | 95% CI (bootstrap) "
        "| Improved | Same | Worse | Sign test p |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in comparison.metrics:
        interval = (
            "n/a"
            if row.ci_low is None
            else f"{_points(row.ci_low, sign=True)} to {_points(row.ci_high, sign=True)}"
        )
        p_value = "n/a" if row.p_value is None else f"{row.p_value:.4f}"
        lines.append(
            f"| {row.metric} | {row.n_questions} | {_points(row.mean_a)} | {_points(row.mean_b)} "
            f"| {_points(row.mean_difference, sign=True)} | {interval} "
            f"| {row.improved} | {row.same} | {row.worse} | {p_value} |"
        )
    lines += [
        "",
        "With about 30 questions only large differences (roughly 25 points or more) can be "
        "detected, and one metric must be named as primary before running; the others are "
        "descriptive.",
    ]
    if comparison.unpaired:
        dropped = ", ".join(f"{q} ({why})" for q, why in comparison.unpaired.items())
        lines += ["", f"Questions left out of the comparison: {dropped}."]
    return "\n".join(lines) + "\n"


class CompareError(ValueError):
    """A results folder cannot be read or holds a question the question file does not know."""


def load_graded(folder: Path) -> list[Run]:
    """Read ``transcripts.jsonl`` of a run folder and grade every transcript again.

    Grading again, with today's graders and question file, makes two runs comparable even when
    they were graded by different versions. Raises ``CompareError``.
    """
    path = folder / "transcripts.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise CompareError(f"cannot read {path}: {error}") from error
    try:
        questions = {q.id: q for q in load_questions().questions}
    except QuestionFileError as error:
        raise CompareError(str(error)) from error
    runs: list[Run] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            transcript = Transcript.model_validate_json(line)
        except ValidationError as error:
            raise CompareError(f"{path} line {number} is not a transcript: {error}") from error
        question = questions.get(transcript.question_id)
        if question is None:
            raise CompareError(
                f"{path} line {number}: question {transcript.question_id!r} is not in the "
                "question file"
            )
        runs.append((grade(question, transcript), transcript))
    return runs


def main(argv: Sequence[str] | None = None) -> int:
    """The command. Exit codes: 0 done; 1 a folder or a transcript could not be used."""
    parser = argparse.ArgumentParser(
        prog="python -m evals.compare",
        description="Paired comparison of two evaluation runs, question by question.",
    )
    parser.add_argument("run_dir_a", type=Path, help="results folder of arm A")
    parser.add_argument("run_dir_b", type=Path, help="results folder of arm B")
    args = parser.parse_args(argv)
    try:
        runs_a = load_graded(args.run_dir_a)
        runs_b = load_graded(args.run_dir_b)
    except CompareError as error:
        print(error, file=sys.stderr)
        return 1
    print(render_markdown(compare(runs_a, runs_b)), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
