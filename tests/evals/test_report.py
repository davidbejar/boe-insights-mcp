"""Tests of the report summary and its Markdown rendering."""

from __future__ import annotations

from evals.graders import Grade
from evals.report import GroupSummary, Summary, render_markdown, summarise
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
        stopped_reason="end_turn",
        error=None,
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
    lines = text.strip().splitlines()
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
