"""Question models and the loader for ``evals/questions.json``.

A question is a prompt with a machine-checkable answer. The graders (``evals.graders``) read
``expected`` and ``match`` to score the ``ANSWER:`` line of a transcript; ``tools_expected`` is
diagnostic only and is checked against the real server by ``unknown_tools``.
"""

from __future__ import annotations

import json
import unicodedata
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

QUESTIONS_PATH = Path(__file__).with_name("questions.json")

Category = Literal["resolve", "read", "history", "amendments", "citation", "gazette", "structure"]
MatchKind = Literal["exact", "number", "date", "contains_all"]
NonEmptyText = Annotated[str, Field(min_length=1)]


class QuestionFileError(ValueError):
    """The question file cannot be read, is not JSON, or does not follow the schema."""


# Polarity answers. Substring or number matching would accept "no derogada" for "derogada".
_POLARITY_WORDS = frozenset({"si", "no", "yes"})


def _polarity_word(text: str) -> str:
    """``text`` lower-cased without accents, quotes or ``.,;:!?`` around it."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    bare = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return bare.strip(" \t\"'`«»“”.,;:!?*_")


class Question(BaseModel):
    """One evaluation question with its verifiable answer."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    category: Category
    question: str = Field(min_length=1)
    expected: list[NonEmptyText] = Field(min_length=1)
    match: MatchKind
    tools_expected: list[str]
    must_quote: bool = False
    evidence: str
    stable_because: str

    @model_validator(mode="after")
    def _polarity_uses_exact(self) -> Question:
        """Reject a yes/no expected answer that is not matched with ``exact``."""
        if self.match != "exact" and any(
            _polarity_word(item) in _POLARITY_WORDS for item in self.expected
        ):
            raise ValueError(
                f"question {self.id}: a yes/no answer (sí/si/no/yes) must use match: exact, "
                f"not {self.match}"
            )
        return self


class QuestionSet(BaseModel):
    """The whole question file: a schema version and the unique-id list of questions."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    questions: list[Question]

    @model_validator(mode="after")
    def _ids_are_unique(self) -> QuestionSet:
        """Reject two questions with the same id, naming the repeated ids."""
        counts = Counter(question.id for question in self.questions)
        repeated = sorted(name for name, count in counts.items() if count > 1)
        if repeated:
            raise ValueError(f"duplicate question ids: {', '.join(repeated)}")
        return self


def load_questions(path: Path | str = QUESTIONS_PATH) -> QuestionSet:
    """Load and validate a question file.

    Raises ``QuestionFileError`` (naming the file) when it is unreadable, not JSON, has an
    unknown field or version, an invalid value, or duplicate ids.
    """
    file = Path(path)
    try:
        raw = file.read_text(encoding="utf-8")
    except OSError as error:
        raise QuestionFileError(f"cannot read {file}: {error}") from error
    try:
        return QuestionSet.model_validate(json.loads(raw))
    except json.JSONDecodeError as error:
        raise QuestionFileError(f"{file} is not valid JSON: {error}") from error
    except ValidationError as error:
        raise QuestionFileError(f"{file} is not a valid question file:\n{error}") from error


def unknown_tools(question_set: QuestionSet, tool_names: Iterable[str]) -> dict[str, list[str]]:
    """Map the id of each question to its ``tools_expected`` names that are not in ``tool_names``.

    Questions whose names are all known are left out, so an empty result means all is well.
    """
    known = set(tool_names)
    report: dict[str, list[str]] = {}
    for question in question_set.questions:
        missing = [name for name in question.tools_expected if name not in known]
        if missing:
            report[question.id] = missing
    return report
