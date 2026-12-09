"""Helpers shared by the runner tests: a scripted model, response builders and a tiny cassette.

The cassette is recorded in ``tmp_path`` by the project's own recorder from a mock upstream that
serves files of ``tests/fixtures/boe``, so the runner is tested against the real server code with
no network and no model.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from boe_insights_mcp.client import BASE_URL
from evals.questions import Question
from evals.record import ToolCall, record_calls
from evals.replay import Cassette
from evals.runner import ModelResponse
from evals.transcript import Usage

LEY_40 = "BOE-A-2015-10566"
PREFIX = f"{BASE_URL}legislacion-consolidada/id/{LEY_40}"
XML = {"Content-Type": "application/xml;charset=UTF-8"}
JSON = {"Content-Type": "application/json;charset=UTF-8"}
READ_ARTICLE = {"law_id": LEY_40, "article": "46 bis", "as_of": "2020-01-01"}
Loader = Callable[[str], bytes]
Step = ModelResponse | Exception | Callable[[], Awaitable[ModelResponse]]


def text_block(text: str) -> dict[str, Any]:
    """A text content block."""
    return {"type": "text", "text": text}


def use_block(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A ``tool_use`` content block."""
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


def reply(
    *content: dict[str, Any],
    stop: str | None = "end_turn",
    usage: Usage | None = None,
    detail: str | None = None,
) -> ModelResponse:
    """A scripted model response."""
    return ModelResponse(
        content=list(content),
        stop_reason=stop,
        usage=usage if usage is not None else Usage(input_tokens=10, output_tokens=5),
        stop_detail=detail,
    )


def tool_turn(call_id: str, name: str, arguments: dict[str, Any], **kwargs: Any) -> ModelResponse:
    """A response that calls one tool."""
    return reply(use_block(call_id, name, arguments), stop="tool_use", **kwargs)


def final(answer: str, **kwargs: Any) -> ModelResponse:
    """A response that ends the conversation with an ``ANSWER:`` line."""
    return reply(text_block(f"Done.\nANSWER: {answer}"), **kwargs)


class StubModel:
    """A ``ModelClient`` that plays a script and remembers every request it received.

    Each step is a response, an exception to raise, or an async callable producing a response.
    When the script runs out the last response repeats, which is how a test makes a model that
    never stops.
    """

    def __init__(self, *steps: Step) -> None:
        """Start with the scripted ``steps``."""
        self.steps = list(steps)
        self.requests: list[dict[str, Any]] = []

    async def create(
        self,
        *,
        system: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        model: str,
        max_tokens: int,
    ) -> ModelResponse:
        """Record a deep copy of the request (the loop keeps mutating its lists), then answer."""
        self.requests.append(
            copy.deepcopy(
                {
                    "system": system,
                    "tools": tools,
                    "messages": messages,
                    "model": model,
                    "max_tokens": max_tokens,
                }
            )
        )
        step = self.steps[min(len(self.requests), len(self.steps)) - 1]
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ModelResponse):
            return step
        return await step()


def question(
    question_id: str = "q-one",
    *,
    expected: str = "42",
    text: str = "How many?",
    store: bool = False,
) -> Question:
    """A minimal exact-match question; ``store`` makes it a case that runs with the store on."""
    return Question(
        id=question_id,
        category="read",
        question=text,
        expected=[expected],
        match="exact",
        tools_expected=[],
        evidence="test",
        stable_because="test",
        store="on" if store else "off",
    )


def write_questions(path: Path, questions: list[Question]) -> Path:
    """Write a question file the loader accepts."""
    document = {"version": 1, "questions": [q.model_dump() for q in questions]}
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class FakeBoe:
    """The upstream of the recording: serves Ley 40/2015 fixtures."""

    def __init__(self, load_fixture: Loader) -> None:
        """Serve files through ``load_fixture``."""
        self._load = load_fixture

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer a request from the fixture table, or with a 404."""
        url = str(request.url.copy_with(query=None))
        routes: dict[str, tuple[str, int, dict[str, str]]] = {
            f"{PREFIX}/metadatos": ("metadatos_in_force_ley40_2015.json", 200, JSON),
            f"{PREFIX}/analisis": ("analisis_ley40_2015.json", 200, JSON),
            f"{PREFIX}/texto/indice": ("texto_indice_ley40_2015_trimmed.json", 200, JSON),
            f"{PREFIX}/texto/bloque/a4-2": ("texto_bloque_a4-2_articulo46bis.xml", 200, XML),
            f"{PREFIX}/texto/bloque/no": ("error_404_bloque_no_in_force_law.xml", 404, XML),
        }
        if url not in routes:
            return httpx.Response(404, content=b"<status/>", headers=XML)
        name, status, headers = routes[url]
        return httpx.Response(status, content=self._load(name), headers=headers)


async def record_tiny_cassette(directory: Path, load_fixture: Loader) -> None:
    """Record ``read_article`` and ``get_law_overview`` for Ley 40/2015 into ``directory``."""
    await record_calls(
        [
            ToolCall(tool="read_article", arguments=READ_ARTICLE),
            ToolCall(tool="get_law_overview", arguments={"law_id": LEY_40}),
        ],
        directory,
        inner=httpx.MockTransport(FakeBoe(load_fixture)),
        out=lambda _: None,
    )


GAZETTE_FIRST = date(1960, 9, 1)
GAZETTE_LAST = date(1960, 10, 31)
"""The 61 days of the gazette cassette: longer than a scan with the store off may cover."""


def write_gazette_cassette(directory: Path, load_fixture: Loader) -> None:
    """Write a cassette of the daily summaries of ``GAZETTE_FIRST`` to ``GAZETTE_LAST``.

    The first day is the trimmed real summary of 1960-09-01 (it holds BOE-A-1960-12752, the
    "Elecciones Sindicales" order); every other day answers 404. The entries are added directly,
    not through the recorder, whose politeness delay would make 61 requests take a minute. A scan
    runs newest day first, so its one match is in the last day it reads.
    """
    cassette = Cassette.load(directory)
    day = GAZETTE_FIRST
    while day <= GAZETTE_LAST:
        found = day == GAZETTE_FIRST
        cassette.add(
            method="GET",
            url=f"{BASE_URL}boe/sumario/{day:%Y%m%d}",
            accept="application/xml",
            status=200 if found else 404,
            content_type=XML["Content-Type"],
            body=load_fixture("sumario_boe_19600901_trimmed.xml") if found else b"<status/>",
        )
        day += timedelta(days=1)
