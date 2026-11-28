"""Tests of the question models, their loader and the check against the real tool names."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client

from boe_insights_mcp.cache import MemoryCache
from boe_insights_mcp.client import BoeClient
from boe_insights_mcp.ratelimit import RateLimiter
from boe_insights_mcp.server import create_server
from evals.questions import (
    QUESTIONS_PATH,
    Question,
    QuestionFileError,
    QuestionSet,
    load_questions,
    unknown_tools,
)


def _question(**overrides: Any) -> dict[str, Any]:
    """A valid question as a plain dict, with overrides applied."""
    base: dict[str, Any] = {
        "id": "ley-40-versions",
        "category": "history",
        "question": "How many versions has Ley 40/2015 had?",
        "expected": ["20"],
        "match": "number",
        "tools_expected": ["get_law_overview"],
        "evidence": "Checked on 2026-11-01.",
        "stable_because": "Past versions never change.",
    }
    base.update(overrides)
    return base


def _write(tmp_path: Path, questions: list[dict[str, Any]], version: int = 1) -> Path:
    """Write a question file and return its path."""
    path = tmp_path / "questions.json"
    path.write_text(json.dumps({"version": version, "questions": questions}), encoding="utf-8")
    return path


def test_loads_a_valid_file_and_defaults_must_quote_to_false(tmp_path: Path) -> None:
    loaded = load_questions(_write(tmp_path, [_question()]))
    assert isinstance(loaded, QuestionSet)
    assert loaded.questions[0].must_quote is False
    assert loaded.questions[0].match == "number"


def test_accepts_a_path_given_as_text(tmp_path: Path) -> None:
    path = _write(tmp_path, [_question()])
    assert len(load_questions(str(path)).questions) == 1


def test_duplicate_ids_are_rejected_with_the_id_in_the_message(tmp_path: Path) -> None:
    path = _write(tmp_path, [_question(), _question()])
    with pytest.raises(QuestionFileError, match=r"duplicate.*ley-40-versions"):
        load_questions(path)


def test_unknown_fields_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, [_question(difficulty="hard")])
    with pytest.raises(QuestionFileError, match="difficulty"):
        load_questions(path)


def test_unknown_top_level_field_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    path.write_text(json.dumps({"version": 1, "questions": [], "extra": 1}), encoding="utf-8")
    with pytest.raises(QuestionFileError, match="extra"):
        load_questions(path)


@pytest.mark.parametrize(
    "override",
    [
        {"id": "Not Kebab"},
        {"id": "under_score"},
        {"id": ""},
        {"category": "poetry"},
        {"match": "fuzzy"},
        {"expected": []},
        {"expected": [""]},
    ],
)
def test_invalid_field_values_are_rejected(tmp_path: Path, override: dict[str, Any]) -> None:
    with pytest.raises(QuestionFileError):
        load_questions(_write(tmp_path, [_question(**override)]))


def test_unsupported_version_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(QuestionFileError, match="version"):
        load_questions(_write(tmp_path, [], version=2))


def test_invalid_json_and_missing_file_give_a_clear_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(QuestionFileError, match="not valid JSON"):
        load_questions(broken)
    with pytest.raises(QuestionFileError, match="cannot read"):
        load_questions(tmp_path / "missing.json")


def test_error_message_names_the_file(tmp_path: Path) -> None:
    path = _write(tmp_path, [_question(id="BAD")])
    with pytest.raises(QuestionFileError, match=r"questions\.json"):
        load_questions(path)


def test_unknown_tools_reports_only_questions_with_bad_names() -> None:
    question_set = QuestionSet(
        version=1,
        questions=[
            Question.model_validate(_question(id="good", tools_expected=["read_article"])),
            Question.model_validate(
                _question(id="bad", tools_expected=["read_article", "read_artcle", "nope"])
            ),
        ],
    )
    assert unknown_tools(question_set, ["read_article"]) == {"bad": ["read_artcle", "nope"]}
    assert unknown_tools(question_set, {"read_article", "read_artcle", "nope"}) == {}


async def test_committed_questions_only_expect_real_tools(router: respx.MockRouter) -> None:
    async def no_sleep(_: float) -> None:
        return None

    async with httpx.AsyncClient() as http:
        boe_client = BoeClient(
            cache=MemoryCache(),
            limiter=RateLimiter(min_interval=0),
            http=http,
            max_retries=0,
            sleep=no_sleep,
        )
        async with Client(create_server(client=boe_client)) as mcp:
            real = {tool.name for tool in await mcp.list_tools()}
    assert real, "the server lists no tools"
    assert unknown_tools(load_questions(QUESTIONS_PATH), real) == {}
