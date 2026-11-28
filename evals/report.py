"""Aggregate grades into per-arm, per-model summaries and render them as a Markdown table.

Reads the ``Grade`` of ``evals.graders`` together with the ``Transcript`` it was computed from.
Cost is not computed here: prices belong to the runner, so only token counts are totalled.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

from evals.graders import Grade
from evals.transcript import Transcript


class GroupSummary(BaseModel):
    """Results of one (arm, model) pair. Rates are fractions between 0 and 1."""

    model_config = ConfigDict(extra="forbid")

    arm: str
    model: str
    runs: int
    questions: int  # distinct question ids; runs counts repeats too
    accuracy: float
    attribution_text_rate: float
    attribution_link_rate: float
    informational_rate: float
    # Share of the answers that contain quoted spans in which every span is verbatim.
    verbatim_rate: float | None
    # Share of the runs of must_quote questions that contain at least one quoted span.
    quoted_when_required_rate: float | None
    mean_tool_calls: float
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int


class Summary(BaseModel):
    """One ``GroupSummary`` per (arm, model), sorted by arm then model."""

    model_config = ConfigDict(extra="forbid")

    groups: list[GroupSummary]


def _rate(hits: int, total: int) -> float | None:
    """``hits / total``, or ``None`` when there is nothing to divide by."""
    return hits / total if total else None


def summarise(pairs: Iterable[tuple[Grade, Transcript]]) -> Summary:
    """Group (grade, transcript) pairs by arm and model and compute the rates and totals."""
    grouped: dict[tuple[str, str], list[tuple[Grade, Transcript]]] = defaultdict(list)
    for item in pairs:
        grouped[(item[1].arm, item[1].model)].append(item)
    return Summary(
        groups=[_group(arm, model, grouped[arm, model]) for arm, model in sorted(grouped)]
    )


def _group(arm: str, model: str, items: list[tuple[Grade, Transcript]]) -> GroupSummary:
    """Summarise the non-empty list of runs of one arm and model."""
    grades = [grade for grade, _ in items]
    transcripts = [transcript for _, transcript in items]
    runs = len(items)
    quoting = [grade for grade in grades if grade.quote_spans > 0]
    required = [grade for grade in grades if grade.quoted_when_required is not None]
    return GroupSummary(
        arm=arm,
        model=model,
        runs=runs,
        questions=len({grade.question_id for grade in grades}),
        accuracy=sum(grade.correct for grade in grades) / runs,
        attribution_text_rate=sum(grade.attribution_text for grade in grades) / runs,
        attribution_link_rate=sum(grade.attribution_link for grade in grades) / runs,
        informational_rate=sum(grade.informational_label for grade in grades) / runs,
        verbatim_rate=_rate(
            sum(grade.quote_spans_verbatim == grade.quote_spans for grade in quoting), len(quoting)
        ),
        quoted_when_required_rate=_rate(
            sum(bool(grade.quoted_when_required) for grade in required), len(required)
        ),
        mean_tool_calls=sum(len(t.tool_calls) for t in transcripts) / runs,
        input_tokens=sum(t.usage.input_tokens for t in transcripts),
        output_tokens=sum(t.usage.output_tokens for t in transcripts),
        cache_read_input_tokens=sum(t.usage.cache_read_input_tokens for t in transcripts),
        cache_creation_input_tokens=sum(t.usage.cache_creation_input_tokens for t in transcripts),
    )


def _percent(value: float | None) -> str:
    """A rate as a whole-number percentage, or ``n/a`` when it is undefined."""
    return "n/a" if value is None else f"{round(value * 100)}%"


def render_markdown(summary: Summary) -> str:
    """A compact Markdown table with one row per (arm, model)."""
    if not summary.groups:
        return "No results.\n"
    header = [
        "Arm",
        "Model",
        "Runs",
        "Accuracy",
        "Attribution",
        "Link",
        "Informational",
        "Verbatim",
        "Quoted if required",
        "Tool calls",
        "Input tok",
        "Output tok",
        "Cache read tok",
        "Cache write tok",
    ]
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join(" --- " for _ in header) + "|",
    ]
    for group in summary.groups:
        cells = [
            group.arm,
            group.model,
            str(group.runs),
            _percent(group.accuracy),
            _percent(group.attribution_text_rate),
            _percent(group.attribution_link_rate),
            _percent(group.informational_rate),
            _percent(group.verbatim_rate),
            _percent(group.quoted_when_required_rate),
            f"{group.mean_tool_calls:.1f}",
            f"{group.input_tokens:,}",
            f"{group.output_tokens:,}",
            f"{group.cache_read_input_tokens:,}",
            f"{group.cache_creation_input_tokens:,}",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
