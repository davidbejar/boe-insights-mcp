"""What one run of one question produces: the tool calls, the final answer and the usage.

The runner writes one ``Transcript`` per run as JSON; ``evals.graders`` and ``evals.report`` read
them back. The model is asked to end its answer with a line ``ANSWER: <short answer>``, which
``Transcript.answer_line`` extracts.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# Models often bold the marker ("**ANSWER: 20**"), so leading emphasis characters are tolerated.
_ANSWER_LINE = re.compile(r"^[\s*_]*ANSWER:(.*)$")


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

    def answer_line(self) -> str | None:
        """The text after ``ANSWER:`` on the last line that starts with it, stripped.

        Returns ``None`` when no line starts with the marker; an empty string when the last one
        has nothing after it. Surrounding ``*`` (Markdown bold) are removed from the answer.
        """
        found: str | None = None
        for line in self.final_text.splitlines():
            match = _ANSWER_LINE.match(line)
            if match:
                found = match.group(1).strip().strip("*").strip()
        return found
