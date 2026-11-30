"""Tests of the transcript models."""

from __future__ import annotations

import pytest

from evals.transcript import ToolCall, Transcript, Usage


def _transcript(final_text: str = "", **overrides: object) -> Transcript:
    """A minimal transcript with the given final text."""
    fields: dict[str, object] = {
        "question_id": "q",
        "arm": "with-tools",
        "model": "m",
        "repeat": 0,
        "final_text": final_text,
        "tool_calls": [],
        "usage": Usage(),
        "turns": 1,
        "duration_seconds": 1.5,
        "stopped_reason": "end_turn",
        "error": None,
    }
    fields.update(overrides)
    return Transcript.model_validate(fields)


def test_usage_defaults_to_zero() -> None:
    usage = Usage()
    assert (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_input_tokens,
        usage.cache_creation_input_tokens,
    ) == (0, 0, 0, 0)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Texto.\nANSWER: 20", "20"),
        ("ANSWER: first\nmore words\nANSWER:   second  ", "second"),
        ("no marker here", None),
        ("", None),
        ("The ANSWER: is inline, not at the start", None),
        ("  ANSWER: indented", "indented"),
        ("**ANSWER: bold**", "bold"),
        ("ANSWER: BOE-A-2015-10566\n", "BOE-A-2015-10566"),
        ("ANSWER: one\n\nthanks", "one"),
        ("ANSWER:", ""),
        ("`ANSWER: 20`", "20"),
        ("**ANSWER**: 20", "20"),
        ("**ANSWER:** 20", "20"),
        ("Answer: 20", "20"),
        ("> ANSWER: 20", "20"),
        ("> **ANSWER:** `20`", "20"),
        ("ANSWER:\n\n20", "20"),
        ("ANSWER: **Sí**", "Sí"),
        ("ANSWER: _Sí_", "Sí"),
        ("ANSWER: 1\nANSWER:\n2", "2"),
        ("ANSWER:\nANSWER: 3", "3"),
        ("ANSWER: 4\nANSWER:", ""),
    ],
)
def test_answer_line(text: str, expected: str | None) -> None:
    assert _transcript(text).answer_line() == expected


def test_json_round_trip_keeps_everything() -> None:
    original = _transcript(
        "ANSWER: x",
        tool_calls=[
            ToolCall(
                name="read_article", arguments={"a": [1, "b"]}, result_text="{}", is_error=False
            )
        ],
        usage=Usage(input_tokens=5, output_tokens=7),
        error="boom",
    )
    restored = Transcript.model_validate_json(original.model_dump_json())
    assert restored == original
    assert restored.tool_calls[0].arguments == {"a": [1, "b"]}


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValueError, match="surprise"):
        Transcript.model_validate({**_transcript().model_dump(), "surprise": 1})


def test_replay_misses_default_to_empty_and_survive_a_round_trip() -> None:
    assert _transcript().replay_misses == []

    original = _transcript(replay_misses=["GET https://www.boe.es/x"])
    restored = Transcript.model_validate_json(original.model_dump_json())

    assert restored.replay_misses == ["GET https://www.boe.es/x"]


def test_a_transcript_written_before_replay_misses_existed_still_loads() -> None:
    fields = _transcript().model_dump()
    del fields["replay_misses"]

    assert Transcript.model_validate(fields).replay_misses == []


def test_assistant_text_defaults_to_empty_and_survives_a_round_trip() -> None:
    assert _transcript().assistant_text == ""

    restored = Transcript.model_validate_json(
        _transcript("last", assistant_text="first\nlast").model_dump_json()
    )

    assert (restored.final_text, restored.assistant_text) == ("last", "first\nlast")


@pytest.mark.parametrize(
    "line",
    ["## ANSWER: 20", "- ANSWER: 20", "* ANSWER: 20", "### Answer: 20", "  - **ANSWER:** 20"],
)
def test_answer_line_accepts_heading_and_list_prefixes(line: str) -> None:
    assert _transcript(line).answer_line() == "20"


def test_assistant_text_is_declared_once_with_its_description() -> None:
    import inspect

    import evals.transcript as module

    assert inspect.getsource(module).count("assistant_text:") == 1
    assert "newline" in (Transcript.model_fields["assistant_text"].description or "")
