"""Tests of the report summary and its Markdown rendering."""

from __future__ import annotations

import pytest

from evals.graders import Grade
from evals.report import (
    GroupSummary,
    Summary,
    exclusion_reason,
    is_scored,
    render_markdown,
    summarise,
)
from evals.transcript import ToolCall, Transcript, Usage


def make_pair(
    question_id: str = "q1",
    *,
    arm: str = "tools",
    model: str = "m1",
    correct: bool = True,
    attribution_text: bool = True,
    attribution_link: bool = True,
    informational: bool = True,
    spans: int = 0,
    verbatim: int = 0,
    required: bool | None = None,
    calls: int = 0,
    usage: Usage | None = None,
    repeat: int = 0,
    stopped: str = "end_turn",
    error: str | None = None,
    misses: list[str] | None = None,
) -> tuple[Grade, Transcript]:
    """A grade and its transcript with the fields the report reads."""
    grade = Grade(
        question_id=question_id,
        correct=correct,
        reason="match" if correct else "mismatch",
        attribution_text=attribution_text,
        attribution_text_strict=attribution_text,
        attribution_link=attribution_link,
        informational_label=informational,
        quote_spans=spans,
        quote_spans_verbatim=verbatim,
        offending_spans=[],
        quoted_when_required=required,
    )
    transcript = Transcript(
        question_id=question_id,
        arm=arm,
        model=model,
        repeat=repeat,
        final_text="",
        tool_calls=[
            ToolCall(name="t", arguments={}, result_text="", is_error=False) for _ in range(calls)
        ],
        usage=usage or Usage(),
        turns=1,
        duration_seconds=1.0,
        stopped_reason=stopped,
        error=error,
        replay_misses=misses or [],
    )
    return grade, transcript


def test_groups_by_arm_and_model_in_sorted_order() -> None:
    summary = summarise(
        [
            make_pair(arm="tools", model="b"),
            make_pair(arm="none", model="z"),
            make_pair(arm="tools", model="a"),
        ]
    )
    assert [(g.arm, g.model) for g in summary.groups] == [
        ("none", "z"),
        ("tools", "a"),
        ("tools", "b"),
    ]


def test_rates_and_means() -> None:
    summary = summarise(
        [
            make_pair("q1", correct=True, calls=2, usage=Usage(input_tokens=10, output_tokens=5)),
            make_pair(
                "q2",
                correct=False,
                attribution_text=False,
                attribution_link=False,
                informational=False,
                calls=4,
                usage=Usage(
                    input_tokens=1, cache_read_input_tokens=7, cache_creation_input_tokens=3
                ),
            ),
            make_pair("q1", repeat=1, correct=True, calls=0),
            make_pair("q3", correct=False, calls=2),
        ]
    )
    (group,) = summary.groups
    assert group.runs == 4
    assert group.questions == 3
    assert group.accuracy == 0.5
    assert group.attribution_text_rate == 0.75
    assert group.attribution_link_rate == 0.75
    assert group.informational_rate == 0.75
    assert group.mean_tool_calls == 2.0
    assert (
        group.input_tokens,
        group.output_tokens,
        group.cache_read_input_tokens,
        group.cache_creation_input_tokens,
    ) == (11, 5, 7, 3)


def test_verbatim_rate_counts_answers_with_quotes_where_every_span_is_verbatim() -> None:
    summary = summarise(
        [
            make_pair("q1", spans=2, verbatim=2),
            make_pair("q2", spans=2, verbatim=1),
            make_pair("q3", spans=0, verbatim=0),
        ]
    )
    assert summary.groups[0].verbatim_rate == 0.5


def test_verbatim_rate_is_none_without_quotes() -> None:
    assert summarise([make_pair()]).groups[0].verbatim_rate is None


def test_quoted_when_required_rate_ignores_questions_that_do_not_require_it() -> None:
    summary = summarise(
        [
            make_pair("q1", required=True, spans=1, verbatim=1),
            make_pair("q2", required=False),
            make_pair("q3", required=None),
        ]
    )
    assert summary.groups[0].quoted_when_required_rate == 0.5
    assert summarise([make_pair(required=None)]).groups[0].quoted_when_required_rate is None


def test_empty_input_gives_no_groups() -> None:
    assert summarise([]) == Summary(groups=[])


def test_render_markdown_has_one_row_per_group_and_dashes_for_missing_rates() -> None:
    summary = summarise(
        [
            make_pair("q1", correct=True, usage=Usage(input_tokens=1200, output_tokens=30)),
            make_pair("q2", arm="none", model="m2", correct=False),
        ]
    )
    text = render_markdown(summary)
    lines = text.split("\n\n")[0].strip().splitlines()  # the main table, before the sections
    assert lines[0].startswith("| Arm | Model |")
    assert set(lines[1]) <= {"|", "-", " ", ":"}
    assert len(lines) == 2 + 2
    assert "| none | m2 |" in lines[2]
    assert "| tools | m1 |" in lines[3]
    assert "100%" in lines[3]
    assert "0%" in lines[2]
    assert "n/a" in lines[3]
    assert "1,200" in lines[3]


def test_render_markdown_of_nothing_is_a_notice() -> None:
    assert "no results" in render_markdown(Summary(groups=[])).lower()


def test_group_summary_is_a_model() -> None:
    assert GroupSummary.model_fields["arm"].annotation is str


# ---------------------------------------------------------------- counts and denominators


def test_every_rate_carries_its_counts() -> None:
    summary = summarise(
        [
            make_pair("q1", correct=True, spans=1, verbatim=1, required=True),
            make_pair("q2", correct=False, spans=2, verbatim=1, required=True),
            make_pair("q3", correct=True, spans=0, required=False),
            make_pair("q4", correct=True),
        ]
    )
    counts = summary.groups[0].counts
    assert (counts["accuracy"].hits, counts["accuracy"].total) == (3, 4)
    assert (counts["verbatim"].hits, counts["verbatim"].total) == (1, 2)
    assert (counts["quoted_when_required"].hits, counts["quoted_when_required"].total) == (2, 3)
    assert (counts["attribution_text"].hits, counts["attribution_text"].total) == (4, 4)


def test_render_shows_k_over_n_and_names_the_verbatim_denominator() -> None:
    summary = summarise(
        [
            make_pair("q1", correct=True, spans=1, verbatim=1),
            make_pair("q2", correct=False, spans=2, verbatim=1),
            make_pair("q3", correct=True),
        ]
    )
    text = render_markdown(summary)
    assert "67% (2/3)" in text
    assert "50% (1/2)" in text
    assert "answers with quotes" in text.lower()


# ---------------------------------------------------------------- runs that did not end normally


@pytest.mark.parametrize(
    ("stopped", "error", "misses", "excluded"),
    [
        ("end_turn", None, [], None),
        ("stop_sequence", None, [], None),
        # Model outcomes: scored.
        ("max_tokens", None, [], None),
        ("max_turns", None, [], None),
        ("max_tool_calls", None, [], None),
        ("token_ceiling", None, [], None),
        ("refusal", None, [], None),
        ("refusal:cyber", None, [], None),
        ("tool_use_without_blocks", None, [], None),
        ("no_stop_reason", None, [], None),
        # Replay misses alone never exclude a run: the model saw them as ordinary tool errors.
        ("end_turn", None, ["GET https://x"], None),
        ("max_turns", None, ["GET https://x"], None),
        # Infrastructure: excluded, with or without misses on top.
        ("error", "boom", [], "error"),
        ("end_turn", "boom", [], "error"),
        ("end_turn", "boom", ["GET https://x"], "error"),
        ("budget", None, [], "budget"),
        ("budget", None, ["GET https://x"], "budget"),
    ],
)
def test_only_an_api_error_or_a_budget_stop_excludes_a_run(
    stopped: str, error: str | None, misses: list[str], excluded: str | None
) -> None:
    _, transcript = make_pair(stopped=stopped, error=error, misses=misses)
    assert exclusion_reason(transcript) == excluded
    assert is_scored(transcript) is (excluded is None)


def test_model_outcomes_are_scored_as_graded_and_infrastructure_failures_are_not() -> None:
    summary = summarise(
        [
            make_pair("q1", correct=True),
            make_pair("q2", correct=False, stopped="max_turns", attribution_text=False),
            make_pair("q3", correct=False, stopped="refusal", informational=False),
            make_pair("q4", correct=False, stopped="error", error="500"),
            make_pair("q5", correct=False, misses=["GET https://x"]),
            make_pair("q6", correct=False, stopped="budget"),
        ]
    )
    (group,) = summary.groups
    assert (group.runs, group.scored_runs, group.excluded_runs) == (6, 4, 2)
    assert (group.counts["accuracy"].hits, group.counts["accuracy"].total) == (1, 4)
    assert (group.counts["attribution_text"].hits, group.counts["attribution_text"].total) == (3, 4)
    assert (group.counts["informational"].hits, group.counts["informational"].total) == (3, 4)
    assert group.excluded_by_reason == {"error": 1, "budget": 1}
    assert group.non_normal_by_reason == {"max_turns": 1, "refusal": 1}
    assert {(run.question_id, run.reason) for run in summary.excluded} == {
        ("q4", "error"),
        ("q6", "budget"),
    }


def test_a_run_with_misses_and_a_correct_answer_counts_in_the_rates() -> None:
    summary = summarise([make_pair("q1", misses=["GET https://x"]), make_pair("q2")])
    (group,) = summary.groups
    assert (group.scored_runs, group.excluded_runs, group.excluded_by_reason) == (2, 0, {})
    assert (group.counts["accuracy"].hits, group.counts["accuracy"].total) == (2, 2)
    assert group.accuracy == 1.0
    assert summary.excluded == []


def test_a_run_with_misses_and_a_wrong_answer_counts_as_wrong() -> None:
    summary = summarise([make_pair("q1", correct=False, misses=["GET https://x"]), make_pair("q2")])
    (group,) = summary.groups
    assert group.scored_runs == 2
    assert (group.counts["accuracy"].hits, group.counts["accuracy"].total) == (1, 2)


def test_a_run_with_an_error_and_misses_is_excluded_as_an_error_not_scored() -> None:
    summary = summarise(
        [make_pair("q1", stopped="error", error="500", misses=["GET https://x"]), make_pair("q2")]
    )
    (group,) = summary.groups
    assert (group.scored_runs, group.excluded_by_reason) == (1, {"error": 1})
    (excluded,) = summary.excluded
    assert (excluded.question_id, excluded.reason, excluded.detail) == ("q1", "error", "500")


def test_a_run_with_misses_and_a_budget_stop_is_still_excluded() -> None:
    summary = summarise([make_pair("q1", stopped="budget", misses=["GET https://x"])])
    assert summary.groups[0].excluded_by_reason == {"budget": 1}


def test_runs_with_misses_are_listed_apart_with_their_grade() -> None:
    summary = summarise(
        [
            make_pair("q1"),
            make_pair("q2", repeat=1, misses=["GET https://x", "GET https://y"]),
            make_pair("q3", correct=False, misses=["GET https://z"]),
            make_pair("q4", stopped="error", error="500", misses=["GET https://w"]),
        ]
    )
    listed = {
        (run.question_id, run.repeat, run.unrecorded_requests, run.correct)
        for run in summary.miss_runs
    }
    assert listed == {("q2", 1, 2, True), ("q3", 0, 1, False), ("q4", 0, 1, None)}
    assert {run.question_id for run in summary.excluded} == {"q4"}


def test_a_summary_without_misses_lists_no_miss_runs() -> None:
    assert summarise([make_pair("q1")]).miss_runs == []
    assert "Runs with replay misses:" not in render_markdown(summarise([make_pair("q1")]))


def test_excluded_runs_keep_their_detail() -> None:
    summary = summarise([make_pair("q1", stopped="error", error="HTTP 500\nboom")])
    (run,) = summary.excluded
    assert (run.reason, run.detail) == ("error", "HTTP 500\nboom")


def test_the_main_table_shows_excluded_and_non_normal_counts_by_reason() -> None:
    text = render_markdown(
        summarise(
            [
                make_pair("q1"),
                make_pair("q2", stopped="max_turns"),
                make_pair("q3", stopped="max_turns"),
                make_pair("q4", stopped="refusal"),
                make_pair("q5", stopped="error", error="x"),
                make_pair("q6", stopped="budget"),
            ]
        )
    )
    table = text.split("\n\n")[0]
    header = table.splitlines()[0]
    row = table.splitlines()[2]
    assert "Excluded" in header
    assert "Scored, not normal" in header
    assert "budget 1, error 1" in row
    assert "max_turns 2, refusal 1" in row


def test_group_counts_stopped_reasons_errors_and_replay_misses() -> None:
    summary = summarise(
        [
            make_pair("q1"),
            make_pair("q2"),
            make_pair("q3", stopped="max_turns"),
            make_pair("q4", stopped="error", error="x"),
            make_pair("q5", misses=["a", "b"]),
        ]
    )
    (group,) = summary.groups
    assert group.stopped_reasons == {"end_turn": 3, "max_turns": 1, "error": 1}
    assert (group.error_runs, group.replay_miss_runs) == (1, 1)
    assert group.unrecorded_requests == 2  # requests, not runs


def test_a_group_with_nothing_scored_has_undefined_rates() -> None:
    summary = summarise([make_pair(stopped="budget")])
    (group,) = summary.groups
    assert group.scored_runs == 0
    assert group.accuracy is None
    assert "n/a" in render_markdown(summary)


def test_render_lists_excluded_runs_apart_with_their_count() -> None:
    text = render_markdown(
        summarise([make_pair("q1"), make_pair("q2", stopped="budget"), make_pair("q3", error="e")])
    )
    assert "Excluded runs: 2" in text
    assert "q2" in text.split("Excluded runs")[1]
    assert "budget" in text
    assert "Run health" in text


def test_render_reports_runs_with_misses_in_their_own_section_not_as_excluded() -> None:
    text = render_markdown(
        summarise(
            [
                make_pair("q1"),
                make_pair("q2", repeat=1, misses=["GET https://x", "GET https://y"]),
                make_pair("q3", correct=False, misses=["GET https://z"]),
            ]
        )
    )
    assert "Excluded runs" not in text
    section = text.split("Runs with replay misses: 2")[1]
    assert "q2" in section and "q3" in section and "q1" not in section
    assert "less information" in section
    assert "| tools | m1 | q2 | 1 | 2 | correct |" in section
    assert "| tools | m1 | q3 | 0 | 1 | wrong |" in section
    table = text.split("\n\n")[0]
    assert "| 3/3 |" in table  # all three runs are scored
    assert "67% (2/3)" in table  # and the wrong one counts


def test_an_excluded_run_with_misses_is_listed_in_both_sections() -> None:
    text = render_markdown(
        summarise([make_pair("q1", stopped="error", error="500", misses=["GET https://x"])])
    )
    assert "Excluded runs: 1" in text
    assert "| tools | m1 | q1 | 0 | 1 | not scored |" in text.split("Runs with replay misses: 1")[1]


def test_the_health_table_counts_unrecorded_requests() -> None:
    text = render_markdown(
        summarise([make_pair("q1", misses=["a", "b", "c"]), make_pair("q2", misses=["d"])])
    )
    health = text.split("Run health")[1].split("\n\n")[1]
    header = health.splitlines()[0]
    assert "Runs with replay misses" in header
    assert "Unrecorded requests" in header
    assert health.splitlines()[2].endswith("| 2 | 4 |")


def test_tokens_still_count_excluded_runs_because_they_were_spent() -> None:
    summary = summarise(
        [
            make_pair("q1", usage=Usage(input_tokens=5)),
            make_pair("q2", stopped="budget", usage=Usage(input_tokens=7)),
        ]
    )
    assert summary.groups[0].input_tokens == 12
