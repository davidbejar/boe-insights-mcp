"""What one run of one question produces: the tool calls, the final answer and the usage.

The runner writes one ``Transcript`` per run as JSON; ``evals.graders`` and ``evals.report`` read
them back. The model is asked to end its answer with a line ``ANSWER: <short answer>``, which
``Transcript.answer_line`` extracts.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# Models decorate the marker in many ways: "**ANSWER: 20**", "**ANSWER**: 20", "`ANSWER: 20`",
# "> ANSWER: 20", "Answer: 20", "## ANSWER: 20", "- ANSWER: 20". Blockquote, heading and list
# markers, emphasis and backticks are tolerated before the word and around the colon; the match
# is case-insensitive.
_ANSWER_LINE = re.compile(r"^[\s>*_`#+\-]*ANSWER[\s*_`]*:(.*)$", re.IGNORECASE)
_DECORATION = " \t`*_"


class ToolCall(BaseModel):
    """One call the model made to a server tool, with the text the server returned."""

    model_config = ConfigDict(extra="forbid")

    name: str
    arguments: dict[str, Any]
    result_text: str
    is_error: bool


class Usage(BaseModel):
    """Token counts of a run, summed over its turns."""

    model_config = ConfigDict(extra="forbid")

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


class Transcript(BaseModel):
    """Everything one run (one question, one arm, one model, one repeat) produced."""

    model_config = ConfigDict(extra="forbid")

    question_id: str
    arm: str
    model: str
    repeat: int
    final_text: str
    tool_calls: list[ToolCall]
    usage: Usage
    turns: int
    duration_seconds: float
    stopped_reason: str
    error: str | None
    # "METHOD url" of each request the replay had no recording for. The server masks that failure
    # as a generic tool error, so this is the only place a missing recording shows up.
    replay_misses: list[str] = Field(default_factory=list)
    # Every text block the model wrote in the run, turn by turn, joined with "\n". ``final_text``
    # is only the last turn, so an attribution or a quote written before a final tool call lives
    # only here. Empty in transcripts written before the field existed; the graders then fall
    # back to ``final_text``.
    assistant_text: str = Field(
        default="",
        description="All text the model wrote during the run: the text blocks of every turn, "
        "joined with a newline. final_text is only the last turn's text.",
    )

    def answer_line(self) -> str | None:
        """The answer given on the last ``ANSWER:`` line of ``final_text``, or ``None``.

        The marker may be decorated (see ``_ANSWER_LINE``). When nothing follows the colon, the
        next non-empty line is the answer, unless that line is itself an ``ANSWER`` line.
        Surrounding backticks, ``*`` and ``_`` are removed from the value. Returns an empty
        string when the last marker has no value at all.
        """
        lines = self.final_text.splitlines()
        found: str | None = None
        for index, line in enumerate(lines):
            match = _ANSWER_LINE.match(line)
            if match is None:
                continue
            value = match.group(1).strip(_DECORATION)
            if not value:
                # A bare "ANSWER:" with the value on the next non-empty line.
                following = next((text for text in lines[index + 1 :] if text.strip()), "")
                value = "" if _ANSWER_LINE.match(following) else following.strip(_DECORATION)
            found = value
        return found
