"""Question models and the loader for ``evals/questions.json``.

A question is a prompt with a machine-checkable answer. The graders (``evals.graders``) read
``expected`` and ``match`` to score the ``ANSWER:`` line of a transcript; ``tools_expected`` is
diagnostic only and is checked against the real server by ``unknown_tools``. ``store`` tells the
runner (``evals.runner``) whether the case runs with the optional DuckDB store on.
"""

from __future__ import annotations

import json
import re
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
POLARITY_WORDS = frozenset({"si", "no", "yes"})


def _polarity_word(text: str) -> str:
    """``text`` lower-cased without accents, quotes or ``.,;:!?`` around it."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    bare = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return bare.strip(" \t\"'`«»“”.,;:!?*_")


def _words(text: str) -> str:
    """The words of ``text`` lower-cased, without accents or punctuation, joined by one space."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    bare = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(re.findall(r"\w+", bare))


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
    # Normalised whole-word phrases that make a ``contains_all`` answer wrong even when every
    # expected phrase is present ("fuera" for "territorio de la Unión Europea").
    forbidden: list[NonEmptyText] = Field(default_factory=list)
    evidence: str
    stable_because: str
    # "on": the runner gives this case a DuckDB store of its own, in a fresh temporary directory
    # (``evals.runner.open_replay_session``). "off", the default, is the ``NullStore`` every case
    # had before the store existed, so cases that do not name it replay exactly as they did.
    store: Literal["off", "on"] = "off"

    @model_validator(mode="after")
    def _polarity_uses_exact(self) -> Question:
        """Reject a yes/no expected answer that is not matched with ``exact``."""
        if self.match != "exact" and any(
            _polarity_word(item) in POLARITY_WORDS for item in self.expected
        ):
            raise ValueError(
                f"question {self.id}: a yes/no answer (sí/si/no/yes) must use match: exact, "
                f"not {self.match}"
            )
        return self

    @model_validator(mode="after")
    def _forbidden_fits_contains_all(self) -> Question:
        """Reject ``forbidden`` on other match kinds and one that no expected answer can meet."""
        if self.forbidden and self.match != "contains_all":
            raise ValueError(f"question {self.id}: forbidden only applies to match: contains_all")
        for bad in self.forbidden:
            if any(f" {_words(bad)} " in f" {_words(item)} " for item in self.expected):
                raise ValueError(
                    f"question {self.id}: forbidden {bad!r} occurs inside an expected answer"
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
