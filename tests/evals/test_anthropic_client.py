"""Tests of the Anthropic adapter against a fake SDK client; nothing leaves the process."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from evals.anthropic_client import (
    MAX_RETRIES,
    TIMEOUT_SECONDS,
    AnthropicModelClient,
)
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


# What is echoed back as the assistant turn: a whitelist of keys per block type.


async def echoed(*blocks: FakeBlock) -> list[dict[str, Any]]:
    """The content the adapter returns for these SDK blocks."""
    result = await AnthropicModelClient(fake_client(response(content=list(blocks)))).create(
        system=[], tools=[], messages=[], model="m", max_tokens=1
    )
    return result.content


async def test_known_blocks_are_echoed_with_only_the_documented_keys() -> None:
    blocks = await echoed(
        FakeBlock(type="text", text="hi", parsed_output={"x": 1}),
        FakeBlock(
            type="tool_use",
            id="t1",
            name="read_article",
            input={"a": 1},
            caller={"type": "direct"},
            toolset_name="x",
        ),
        FakeBlock(type="thinking", thinking="", signature="sig", display="omitted"),
        FakeBlock(type="redacted_thinking", data="blob", extra="x"),
    )

    assert blocks == [
        {"type": "text", "text": "hi"},
        {"type": "tool_use", "id": "t1", "name": "read_article", "input": {"a": 1}},
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "redacted_thinking", "data": "blob"},
    ]


async def test_a_block_type_the_adapter_does_not_know_is_passed_through_as_dumped() -> None:
    blocks = await echoed(FakeBlock(type="server_tool_use", id="s", name="web_search", extra=1))

    assert blocks == [{"type": "server_tool_use", "id": "s", "name": "web_search", "extra": 1}]


# The client settings: few retries, a generous timeout, both recorded.


def test_the_sdk_client_gets_explicit_retries_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dummy value: no request is ever sent, the SDK only wants a key to exist.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-not-a-key")

    client = AnthropicModelClient()

    assert client._client.max_retries == MAX_RETRIES  # pyright: ignore[reportPrivateUsage]
    assert client._client.timeout == TIMEOUT_SECONDS  # pyright: ignore[reportPrivateUsage]


def test_describe_reports_the_sdk_version_and_the_client_settings() -> None:
    described = AnthropicModelClient(fake_client(response())).describe()

    assert described["max_retries"] == MAX_RETRIES
    assert described["timeout_seconds"] == TIMEOUT_SECONDS
    assert described["sdk_version"] not in ("", None)
    assert described["thinking_and_effort"] == "API defaults (not set by the runner)"
