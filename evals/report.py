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

# ``stopped_reason`` values that mean the model finished its answer by itself. Every other value
# that is not an infrastructure failure (see ``exclusion_reason``) is a model outcome that is
# scored but reported apart: ``max_turns``, ``max_tool_calls``, ``token_ceiling``,
# ``tool_use_without_blocks``, the API's ``max_tokens``, ``refusal`` and ``refusal:<detail>``, or a
# stop reason the loop does not know. A model that never stops calling tools, writes until it is
# cut off or refuses is behaving, and leaving those runs out would make every arm look better by
# hiding its worst runs (and an arm that causes more of them would look better still).
_NORMAL_STOPS = frozenset({"end_turn", "stop_sequence"})
# What stops a run for a reason that is not the model's: the API failed (``error``), the dollar
# budget ran out (``budget``), or recordings were missing (``replay_misses``). A run the circuit
# breaker or the budget never started has no transcript at all, so it cannot appear here.
INFRASTRUCTURE_REASONS = ("error", "budget", "replay_misses")


def exclusion_reason(transcript: Transcript) -> str | None:
    """Why ``transcript`` is left out of every rate, or ``None`` when it is scored.

    This is the one rule. A run is excluded only when the failure is infrastructure: an API
    error (``error`` is set), a budget stop (``stopped_reason == "budget"``) or replay misses
    (the server could not answer a request, so the model saw a failure that real data would not
    have caused). Everything else is scored over whatever text exists: no ``ANSWER:`` line is an
    incorrect answer, and missing attribution, label or quote count against the run.
    """
    if transcript.error is not None:
        return "error"
    if transcript.replay_misses:
        return "replay_misses"
    if transcript.stopped_reason == "budget":
        return "budget"
    return None


def is_scored(transcript: Transcript) -> bool:
    """True when ``transcript`` counts in the rates (see ``exclusion_reason``)."""
    return exclusion_reason(transcript) is None


def non_normal_reason(transcript: Transcript) -> str | None:
    """The stop reason of a scored run that did not end by itself, else ``None``."""
    if is_scored(transcript) and transcript.stopped_reason not in _NORMAL_STOPS:
        return transcript.stopped_reason
    return None


class RunHealth(BaseModel):
    """How many runs were left out, and how many were scored although the model did not finish."""

    model_config = ConfigDict(extra="forbid")

    runs: int
    scored: int
    excluded: dict[str, int]  # by reason: error, budget, replay_misses
    non_normal: dict[str, int]  # scored, by stop reason: max_turns, refusal, ...


def run_health(transcripts: Iterable[Transcript]) -> RunHealth:
    """Count the runs of ``transcripts`` by exclusion reason and by non-normal stop reason."""
    runs = list(transcripts)
    excluded: Counter[str] = Counter()
    non_normal: Counter[str] = Counter()
    for transcript in runs:
        if (reason := exclusion_reason(transcript)) is not None:
            excluded[reason] += 1
        if (stop := non_normal_reason(transcript)) is not None:
            non_normal[stop] += 1
    return RunHealth(
        runs=len(runs),
        scored=sum(is_scored(t) for t in runs),
        excluded=dict(sorted(excluded.items())),
        non_normal=dict(sorted(non_normal.items())),
    )


def counts_text(counts: dict[str, int]) -> str:
    """``budget 1, error 2`` (reasons sorted), or ``-`` when there are none."""
    return ", ".join(f"{name} {count}" for name, count in sorted(counts.items())) or "-"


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
    """A run that failed for an infrastructure reason and is therefore not scored."""

    model_config = ConfigDict(extra="forbid")

    arm: str
    model: str
    question_id: str
    repeat: int
    reason: str  # error | budget | replay_misses
    detail: str = ""  # the error message, or the number of replay misses


class GroupSummary(BaseModel):
    """Results of one (arm, model) pair. Rates are fractions between 0 and 1.

    Every rate is computed over the scored runs only (``scored_runs``: those that
    ``is_scored``); ``counts`` holds the hits and the denominator of each. Token totals cover
    every run, scored or not, because the tokens were spent either way.
    """

    model_config = ConfigDict(extra="forbid")

    arm: str
    model: str
    runs: int  # every run of the group, repeats included
    scored_runs: int
    excluded_runs: int
    excluded_by_reason: dict[str, int]  # infrastructure failures: error, budget, replay_misses
    # Scored runs whose model did not end by itself (max_turns, refusal, max_tokens, ...). They are
    # in every rate, as graded; this shows how many they are.
    non_normal_by_reason: dict[str, int]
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

    Pass every run, including the ones that failed: infrastructure failures are taken out of the
    rates here, counted, and listed in ``Summary.excluded``; model outcomes such as a refusal or a
    turn limit stay in, as graded.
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
                reason=reason,
                detail=_detail(transcript),
            )
            for key in sorted(grouped)
            for _, transcript in grouped[key]
            if (reason := exclusion_reason(transcript)) is not None
        ],
    )


def _detail(transcript: Transcript) -> str:
    """The error message of an excluded run, or its count of replay misses."""
    if transcript.error is not None:
        return transcript.error
    if transcript.replay_misses:
        return str(len(transcript.replay_misses))
    return ""


def _group(arm: str, model: str, items: list[tuple[Grade, Transcript]]) -> GroupSummary:
    """Summarise the non-empty list of runs of one arm and model."""
    all_transcripts = [transcript for _, transcript in items]
    scored = [(g, t) for g, t in items if is_scored(t)]
    grades = [grade for grade, _ in scored]
    scored_transcripts = [transcript for _, transcript in scored]
    health = run_health(all_transcripts)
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
        excluded_by_reason=health.excluded,
        non_normal_by_reason=health.non_normal,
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

    The main table already shows, per arm, how many runs were excluded (infrastructure failures)
    and how many were scored although the model did not end by itself, each by reason.

    The main table comes first and is followed by a blank line, so a reader (or a test) can take
    it apart from the sections below it.
    """
    if not summary.groups:
        return "No results.\n"
    header = [
        "Arm",
        "Model",
        "Scored/runs",
        "Excluded (infrastructure)",
        "Scored, not normal",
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
            counts_text(group.excluded_by_reason),
            counts_text(group.non_normal_by_reason),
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
        f"Excluded runs: {len(summary.excluded)} (not scored: an API error, the budget, or missing "
        "recordings, not something the model did).",
        "",
        "| Arm | Model | Question | Repeat | Reason | Detail |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| {run.arm} | {run.model} | {run.question_id} | {run.repeat} | {run.reason} "
        f"| {_cell(run.detail)} |"
        for run in summary.excluded
    ]
    return "\n".join(lines) + "\n"
