"""The system prompt of an evaluation run: a neutral frame plus the text of the chosen arm.

``evals.runner`` asks :func:`build_system_text` for the prompt and :func:`resolve_arm_text` for
the arm's instruction text; ``evals.run`` uses the same functions to print its plan. An *arm*
is the instruction text the model is given about the server (see ``evals/arms/README.md``):
``current`` is what the server reports itself, ``none`` is nothing, and any other name is read
from ``evals/arms/<name>.txt`` and replaces the server's text.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

__all__ = [
    "ARMS_DIR",
    "CURRENT_ARM",
    "FRAME",
    "FRAME_WITHOUT_INSTRUCTIONS",
    "NONE_ARM",
    "ArmError",
    "build_system_text",
    "resolve_arm_text",
    "text_digest",
]

ARMS_DIR = Path(__file__).with_name("arms")
CURRENT_ARM = "current"
NONE_ARM = "none"

# The frame must stay silent about attribution, quoting, the legal status of the texts and the
# reuse conditions. Whether a model passes those on is exactly what the experiment measures, so
# it may only come from the arm text. tests/evals/test_prompt.py guards the wording.
_FRAME_TEMPLATE = (
    "You are answering a question using the tools of {server}. "
    "Look things up with the tools instead of answering from memory. "
    "End your reply with a final line in exactly this form:\n"
    # No backticks around the format: a model may copy them, and the answer line must start with
    # the marker. Own line, so it reads as the format and not as a sentence to paraphrase.
    "ANSWER: <short answer>"
)
# The two frames differ only in the words that name the server: the instructions section that
# FRAME refers to is absent in the other one, so it must not promise it.
FRAME = _FRAME_TEMPLATE.format(server="the MCP server described below")
FRAME_WITHOUT_INSTRUCTIONS = _FRAME_TEMPLATE.format(server="an MCP server")

_ARM_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ArmError(ValueError):
    """The arm name is not usable: bad characters, or no text file for it."""


def resolve_arm_text(
    arm: str, server_instructions: str | None, arms_dir: Path = ARMS_DIR
) -> str | None:
    """The instruction text for ``arm``, or ``None`` when the model gets no instructions.

    ``current`` returns ``server_instructions`` unchanged; ``none`` returns ``None``; any other
    name returns the text of ``<arms_dir>/<arm>.txt`` without its final newline. Raises
    :class:`ArmError` for a name that could leave the folder or a file that does not exist.
    """
    if arm == CURRENT_ARM:
        return server_instructions
    if arm == NONE_ARM:
        return None
    # The name goes into a path, so only a plain file name is accepted.
    if not _ARM_NAME.fullmatch(arm):
        raise ArmError(f"invalid arm name {arm!r}: use lowercase letters, digits, '-' and '_'")
    path = arms_dir / f"{arm}.txt"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ArmError(
            f"arm {arm!r} needs the file {path}, which cannot be read: {error}"
        ) from error
    return text.removesuffix("\n")


def build_system_text(instructions: str | None, server_name: str) -> str:
    """The frame, then the instructions under a heading with the server's name.

    That is how an MCP client presents what a server says about itself. ``None`` gives the frame
    alone, worded so that it does not promise a description that is not there.
    """
    if instructions is None:
        return FRAME_WITHOUT_INSTRUCTIONS
    return f"{FRAME}\n\n## {server_name}\n\n{instructions}"


def text_digest(text: str | None) -> str:
    """A short SHA-256 of the text, for run records and plans; ``-`` for no text."""
    if text is None:
        return "-"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
