"""Tests of the Anthropic adapter against a fake SDK client; nothing leaves the process."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from evals.anthropic_client import AnthropicModelClient
from evals.transcript import Usage


class FakeBlock:
    """A response content block as the SDK models it."""

    def __init__(self, **fields: Any) -> None:
        """Keep the fields, plus one that is ``None`` the way the SDK leaves unset ones."""
        self._fields = {**fields, "citations": None}

    def model_dump(self, *, mode: str, exclude_none: bool) -> dict[str, Any]:
        """Dump like a pydantic model."""
        assert mode == "json"
        return {k: v for k, v in self._fields.items() if v is not None or not exclude_none}


class FakeMessages:
    """``client.messages``: records the arguments and returns a canned response."""

    def __init__(self, response: Any) -> None:
        """Answer every call with ``response``."""
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        """Record the call."""
        self.calls.append(kwargs)
        return self.response


def fake_client(response: Any) -> Any:
    """A stand-in for ``AsyncAnthropic``."""
    return SimpleNamespace(messages=FakeMessages(response))


def response(**changes: Any) -> Any:
    """A canned SDK response."""
    fields: dict[str, Any] = {
        "content": [FakeBlock(type="text", text="hi"), FakeBlock(type="thinking", thinking="")],
        "stop_reason": "end_turn",
        "usage": SimpleNamespace(
            input_tokens=3,
            output_tokens=4,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=9,
        ),
        "stop_details": None,
    }
    fields.update(changes)
    return SimpleNamespace(**fields)


async def test_the_request_has_only_the_fields_the_runner_chose() -> None:
    sdk = fake_client(response())

    await AnthropicModelClient(sdk).create(
        system=[{"type": "text", "text": "s"}],
        tools=[{"name": "t"}],
        messages=[{"role": "user", "content": "q"}],
        model="claude-haiku-5-5",
        max_tokens=77,
    )

    assert sdk.messages.calls == [
        {
            "model": "claude-haiku-5-5",
            "max_tokens": 77,
            "system": [{"type": "text", "text": "s"}],
            "tools": [{"name": "t"}],
            "messages": [{"role": "user", "content": "q"}],
        }
    ]


async def test_the_response_becomes_json_blocks_usage_and_a_stop_reason() -> None:
    result = await AnthropicModelClient(fake_client(response())).create(
        system=[], tools=[], messages=[], model="m", max_tokens=1
    )

    assert result.content == [
        {"type": "text", "text": "hi"},
        {"type": "thinking", "thinking": ""},
    ]
    assert result.stop_reason == "end_turn"
    assert result.usage == Usage(
        input_tokens=3, output_tokens=4, cache_read_input_tokens=0, cache_creation_input_tokens=9
    )
    assert result.stop_detail is None


async def test_a_refusal_carries_its_category() -> None:
    refused = response(
        stop_reason="refusal", stop_details=SimpleNamespace(category="bio", explanation="x")
    )

    result = await AnthropicModelClient(fake_client(refused)).create(
        system=[], tools=[], messages=[], model="m", max_tokens=1
    )

    assert (result.stop_reason, result.stop_detail) == ("refusal", "bio")


async def test_an_api_error_propagates_to_the_runner() -> None:
    class Failing:
        class messages:
            @staticmethod
            async def create(**_: Any) -> Any:
                raise RuntimeError("429")

    with pytest.raises(RuntimeError, match="429"):
        await AnthropicModelClient(Failing()).create(  # type: ignore[arg-type]
            system=[], tools=[], messages=[], model="m", max_tokens=1
        )
