"""Tests of the arms and of the neutral system prompt."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.prompt import (
    FRAME,
    FRAME_WITHOUT_INSTRUCTIONS,
    ArmError,
    build_system_text,
    resolve_arm_text,
    text_digest,
)

# These are the behaviours the experiment measures; the frame must never prompt for them.
FORBIDDEN = ["attribution", "basado en datos", "verbatim", "literal", "informational", "quot"]


@pytest.mark.parametrize("frame", [FRAME, FRAME_WITHOUT_INSTRUCTIONS])
def test_the_neutral_frame_says_nothing_about_what_the_experiment_measures(frame: str) -> None:
    lowered = frame.lower()

    assert [word for word in FORBIDDEN if word in lowered] == []
    assert "official" not in lowered
    assert "boe.es" not in lowered


@pytest.mark.parametrize("frame", [FRAME, FRAME_WITHOUT_INSTRUCTIONS])
def test_the_frame_shows_the_answer_format_on_its_own_line_without_backticks(frame: str) -> None:
    # Backticks invite the model to copy them, which breaks the "line starts with ANSWER:" parse.
    assert "`" not in frame
    assert frame.endswith("in exactly this form:\nANSWER: <short answer>")
    assert frame.splitlines()[-1] == "ANSWER: <short answer>"


def test_the_two_frames_differ_only_in_how_they_name_the_server() -> None:
    assert FRAME.replace("the MCP server described below", "an MCP server") == (
        FRAME_WITHOUT_INSTRUCTIONS
    )


def test_current_returns_the_servers_text_unchanged(tmp_path: Path) -> None:
    text = "Line one.\n  Line two with trailing space \n\n"

    assert resolve_arm_text("current", text, tmp_path) == text


def test_none_gives_no_instructions_even_when_the_server_has_some(tmp_path: Path) -> None:
    assert resolve_arm_text("none", "server text", tmp_path) is None


def test_a_file_arm_replaces_the_servers_text(tmp_path: Path) -> None:
    (tmp_path / "terse.txt").write_text("Replacement text.\n", encoding="utf-8")

    assert resolve_arm_text("terse", "server text", tmp_path) == "Replacement text."


def test_a_missing_arm_file_is_an_error_that_names_the_file(tmp_path: Path) -> None:
    with pytest.raises(ArmError, match=r"missing\.txt"):
        resolve_arm_text("missing", "x", tmp_path)


@pytest.mark.parametrize("name", ["../secret", "a/b", "A", "", ".hidden", "x.txt"])
def test_an_arm_name_cannot_leave_the_folder(name: str, tmp_path: Path) -> None:
    with pytest.raises(ArmError, match="invalid arm name"):
        resolve_arm_text(name, "x", tmp_path)


def test_the_system_text_is_the_frame_then_the_instructions_under_the_server_name() -> None:
    text = build_system_text("Use the tools well.", "boe-insights")

    assert text == f"{FRAME}\n\n## boe-insights\n\nUse the tools well."


def test_without_instructions_the_system_text_is_the_frame_alone() -> None:
    assert build_system_text(None, "boe-insights") == FRAME_WITHOUT_INSTRUCTIONS


def test_the_digest_is_stable_and_marks_no_text() -> None:
    assert text_digest("a") == text_digest("a") != text_digest("b")
    assert text_digest(None) == "-"
