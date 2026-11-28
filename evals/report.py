"""Aggregate grades into per-arm, per-model summaries and render them as a Markdown table.

Reads the ``Grade`` of ``evals.graders`` together with the ``Transcript`` it was computed from.
Cost is not computed here: prices belong to the runner, so only token counts are totalled.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

from evals.graders import Grade
from evals.transcript import Transcript

# The only ``stopped_reason`` values that mean the model finished its answer by itself. Every
# other value is the runner stopping the run (``max_turns``, ``max_tool_calls``,
# ``token_ceiling``, ``tool_use_without_blocks``, ``error``) or the API ending it early
# (``max_tokens``, ``refusal``, ``refusal:<detail>``, a stop reason the loop does not know).
_NORMAL_STOPS = frozenset({"end_turn", "stop_sequence"})


def ended_normally(transcript: Transcript) -> bool:
    """True when the run is a fair sample of the model: it finished by itself, with no failure.

    A run stopped by a limit, cut off by ``max_tokens``, refused, failed with an API error or
    missing a recording (``replay_misses``) says something about the harness or the budget, not
    about how well the model quotes or attributes. Such runs are listed apart and never scored,
    so an infrastructure failure is not counted as a model failure.
    """
    return (
        transcript.error is None
        and not transcript.replay_misses
        and transcript.stopped_reason in _NORMAL_STOPS
    )


def _exclusion_reason(transcript: Transcript) -> str:
    """Why an abnormal run was left out: its error, its replay misses, or its stop reason."""
    if transcript.error is not None:
        return f"error: {transcript.error}"
    if transcript.replay_misses:
        return f"replay misses: {len(transcript.replay_misses)}"
    return transcript.stopped_reason


class Count(BaseModel):
    """``hits`` out of ``total``: the numbers behind a rate."""

    model_config = ConfigDict(extra="forbid")

    hits: int
    total: int

    @property
    def rate(self) -> float | None:
        """``hits / total``, or ``None`` when ``total`` is zero."""
        return self.hits / self.total if self.total else None


class ExcludedRun(BaseModel):
    """A run that did not end normally and is therefore not scored."""

    model_config = ConfigDict(extra="forbid")

    arm: str
    model: str
    question_id: str
    repeat: int
    reason: str


class GroupSummary(BaseModel):
    """Results of one (arm, model) pair. Rates are fractions between 0 and 1.

    Every rate is computed over the scored runs only (``scored_runs``: those that
    ``ended_normally``); ``counts`` holds the hits and the denominator of each. Token totals cover
    every run, scored or not, because the tokens were spent either way.
    """

    model_config = ConfigDict(extra="forbid")

    arm: str
    model: str
    runs: int  # every run of the group, repeats included
    scored_runs: int
    excluded_runs: int
    questions: int  # distinct question ids among the scored runs
    accuracy: float | None
    attribution_text_rate: float | None
    attribution_link_rate: float | None
    informational_rate: float | None
    # Share of the answers that contain quoted spans in which every span is verbatim.
    verbatim_rate: float | None
    # Share of the runs of must_quote questions that contain at least one quoted span.
    quoted_when_required_rate: float | None
    # accuracy, attribution_text, attribution_link, informational, verbatim, quoted_when_required
    counts: dict[str, Count]
    stopped_reasons: dict[str, int]  # over every run
    error_runs: int
    replay_miss_runs: int
    mean_tool_calls: float
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int


class Summary(BaseModel):
    """One ``GroupSummary`` per (arm, model), sorted by arm then model, and the excluded runs."""

    model_config = ConfigDict(extra="forbid")

    groups: list[GroupSummary]
    excluded: list[ExcludedRun] = []


def summarise(pairs: Iterable[tuple[Grade, Transcript]]) -> Summary:
    """Group (grade, transcript) pairs by arm and model and compute the rates and totals.

    Pass every run, including the ones that failed: those that did not end normally are taken
    out of the rates here, counted, and listed in ``Summary.excluded``.
    """
    grouped: dict[tuple[str, str], list[tuple[Grade, Transcript]]] = defaultdict(list)
    for item in pairs:
        grouped[(item[1].arm, item[1].model)].append(item)
    return Summary(
        groups=[_group(arm, model, grouped[arm, model]) for arm, model in sorted(grouped)],
        excluded=[
            ExcludedRun(
                arm=transcript.arm,
                model=transcript.model,
                question_id=transcript.question_id,
                repeat=transcript.repeat,
                reason=_exclusion_reason(transcript),
            )
            for key in sorted(grouped)
            for _, transcript in grouped[key]
            if not ended_normally(transcript)
        ],
    )


def _group(arm: str, model: str, items: list[tuple[Grade, Transcript]]) -> GroupSummary:
    """Summarise the non-empty list of runs of one arm and model."""
    all_transcripts = [transcript for _, transcript in items]
    scored = [(g, t) for g, t in items if ended_normally(t)]
    grades = [grade for grade, _ in scored]
    scored_transcripts = [transcript for _, transcript in scored]
    quoting = [grade for grade in grades if grade.quote_spans > 0]
    required = [grade for grade in grades if grade.quoted_when_required is not None]
    counts = {
        "accuracy": Count(hits=sum(g.correct for g in grades), total=len(grades)),
        "attribution_text": Count(hits=sum(g.attribution_text for g in grades), total=len(grades)),
        "attribution_link": Count(hits=sum(g.attribution_link for g in grades), total=len(grades)),
        "informational": Count(hits=sum(g.informational_label for g in grades), total=len(grades)),
        "verbatim": Count(
            hits=sum(g.quote_spans_verbatim == g.quote_spans for g in quoting), total=len(quoting)
        ),
        "quoted_when_required": Count(
            hits=sum(bool(g.quoted_when_required) for g in required), total=len(required)
        ),
    }
    return GroupSummary(
        arm=arm,
        model=model,
        runs=len(items),
        scored_runs=len(scored),
        excluded_runs=len(items) - len(scored),
        questions=len({grade.question_id for grade in grades}),
        accuracy=counts["accuracy"].rate,
        attribution_text_rate=counts["attribution_text"].rate,
        attribution_link_rate=counts["attribution_link"].rate,
        informational_rate=counts["informational"].rate,
        verbatim_rate=counts["verbatim"].rate,
        quoted_when_required_rate=counts["quoted_when_required"].rate,
        counts=counts,
        stopped_reasons=dict(Counter(t.stopped_reason for t in all_transcripts)),
        error_runs=sum(t.error is not None for t in all_transcripts),
        replay_miss_runs=sum(bool(t.replay_misses) for t in all_transcripts),
        mean_tool_calls=(
            sum(len(t.tool_calls) for t in scored_transcripts) / len(scored_transcripts)
            if scored_transcripts
            else 0.0
        ),
        input_tokens=sum(t.usage.input_tokens for t in all_transcripts),
        output_tokens=sum(t.usage.output_tokens for t in all_transcripts),
        cache_read_input_tokens=sum(t.usage.cache_read_input_tokens for t in all_transcripts),
        cache_creation_input_tokens=sum(
            t.usage.cache_creation_input_tokens for t in all_transcripts
        ),
    )


def _percent(value: float | None) -> str:
    """A rate as a whole-number percentage, or ``n/a`` when it is undefined."""
    return "n/a" if value is None else f"{round(value * 100)}%"


def _rate_cell(count: Count) -> str:
    """``67% (2/3)``: the rate with its counts, or ``n/a (0/0)``."""
    return f"{_percent(count.rate)} ({count.hits}/{count.total})"


def render_markdown(summary: Summary) -> str:
    """Markdown: a table of rates per (arm, model), the run-health table and the excluded runs.

    The main table comes first and is followed by a blank line, so a reader (or a test) can take
    it apart from the sections below it.
    """
    if not summary.groups:
        return "No results.\n"
    header = [
        "Arm",
        "Model",
        "Scored/runs",
        "Accuracy",
        "Attribution",
        "Link",
        "Informational",
        "Verbatim (answers with quotes)",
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
            f"{group.scored_runs}/{group.runs}",
            *(
                _rate_cell(group.counts[key])
                for key in (
                    "accuracy",
                    "attribution_text",
                    "attribution_link",
                    "informational",
                    "verbatim",
                    "quoted_when_required",
                )
            ),
            f"{group.mean_tool_calls:.1f}",
            f"{group.input_tokens:,}",
            f"{group.output_tokens:,}",
            f"{group.cache_read_input_tokens:,}",
            f"{group.cache_creation_input_tokens:,}",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n" + _render_health(summary) + _render_excluded(summary)


def _render_health(summary: Summary) -> str:
    """The per-group table of stop reasons, API errors and runs with replay misses."""
    lines = [
        "",
        "Run health (every run, scored or not):",
        "",
        "| Arm | Model | Stopped reasons | Runs with an error | Runs with replay misses |",
        "| --- | --- | --- | --- | --- |",
    ]
    for group in summary.groups:
        reasons = ", ".join(
            f"{name} {count}" for name, count in sorted(group.stopped_reasons.items())
        )
        lines.append(
            f"| {group.arm} | {group.model} | {reasons} | {group.error_runs} "
            f"| {group.replay_miss_runs} |"
        )
    return "\n".join(lines) + "\n"


def _cell(text: str) -> str:
    """``text`` on one line with no pipe, so an error message cannot break a table row."""
    return " ".join(text.split()).replace("|", "/")


def _render_excluded(summary: Summary) -> str:
    """The excluded runs, with their count, kept out of every rate above."""
    if not summary.excluded:
        return ""
    lines = [
        "",
        f"Excluded runs: {len(summary.excluded)} (not scored; they did not end normally).",
        "",
        "| Arm | Model | Question | Repeat | Reason |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {run.arm} | {run.model} | {run.question_id} | {run.repeat} | {_cell(run.reason)} |"
        for run in summary.excluded
    ]
    return "\n".join(lines) + "\n"
