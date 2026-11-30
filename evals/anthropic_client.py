"""The one module that talks to the Anthropic API: an adapter from the SDK to ``ModelClient``.

``evals.runner`` defines the small ``ModelClient`` protocol; :class:`AnthropicModelClient`
implements it over ``anthropic.AsyncAnthropic``. The SDK is imported inside the constructor, so
importing this module (and everything else in ``evals``) works without the ``evals`` dependency
group installed. The API key is never handled here: the SDK reads ``ANTHROPIC_API_KEY`` from the
environment by itself, and nothing in this module logs or stores it.

Deliberately not sent: ``thinking``, ``effort``, ``temperature``, ``tool_choice`` and server-side
``fallbacks``. The models run at their API defaults so a run measures the default behaviour, and a
fallback would silently swap the model under test for another one.
"""

from __future__ import annotations

from importlib import metadata
from typing import TYPE_CHECKING, Any, cast

from evals.runner import ModelResponse
from evals.transcript import Usage

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic

__all__ = ["MAX_RETRIES", "TIMEOUT_SECONDS", "AnthropicModelClient"]

MAX_RETRIES = 3
"""Few retries, set explicitly so that a new SDK default cannot change the spend silently. The SDK
retries only connection errors, 408, 409, 429 and 5xx, which are not billed; three keeps a short
outage from ending a run without multiplying a persistent failure (the runner's circuit breaker
handles that)."""

TIMEOUT_SECONDS = 900.0
"""A generous read timeout: a non-streaming response of up to ``MAX_NONSTREAMING_TOKENS`` tokens
at the slowest model speed must not be cut off and billed twice by a retry. A custom timeout also
turns off the SDK's own non-streaming size check, which :data:`evals.runner.MAX_NONSTREAMING_TOKENS`
replaces."""

# The keys of each block type that the API accepts back as part of an assistant turn. Anything
# else the SDK model carries (``caller``, ``toolset_name``, ``parsed_output``, ``display``,
# fields a newer SDK adds) is not part of the documented input and must not be echoed: the API
# rejects unknown input fields. ``caller`` is only for programmatic tool calling, which this
# suite does not use. Thinking and redacted_thinking blocks must come back complete and unmodified
# (extended-thinking docs, "Preserving thinking blocks"), so every key they define is kept.
_ECHOED_KEYS: dict[str, tuple[str, ...]] = {
    "text": ("type", "text"),
    "tool_use": ("type", "id", "name", "input"),
    "thinking": ("type", "thinking", "signature"),
    "redacted_thinking": ("type", "data"),
}


class AnthropicModelClient:
    """A ``ModelClient`` backed by the Anthropic Messages API."""

    def __init__(self, client: AsyncAnthropic | None = None) -> None:
        """Wrap ``client``, or create ``AsyncAnthropic()`` (it reads the key from the environment).

        The SDK retries connection errors, 408, 409, 429 and 5xx up to :data:`MAX_RETRIES` times;
        that is the only retry layer of the suite.
        """
        if client is None:
            import anthropic

            client = anthropic.AsyncAnthropic(max_retries=MAX_RETRIES, timeout=TIMEOUT_SECONDS)
        self._client = client

    def describe(self) -> dict[str, Any]:
        """The client settings and SDK version, for ``run.json``."""
        try:
            version = metadata.version("anthropic")
        except metadata.PackageNotFoundError:
            version = "unknown"
        return {
            "sdk_version": version,
            "max_retries": MAX_RETRIES,
            "timeout_seconds": TIMEOUT_SECONDS,
            "thinking_and_effort": "API defaults (not set by the runner)",
        }

    async def create(
        self,
        *,
        system: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        model: str,
        max_tokens: int,
    ) -> ModelResponse:
        """Send one non-streaming request and convert the response; API errors propagate."""
        # The request pieces are plain JSON dicts the runner built; the SDK's typed-dict
        # parameters describe the same shapes, so the cast only tells the type checker so.
        response = await self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=cast("Any", system),
            tools=cast("Any", tools),
            messages=cast("Any", messages),
        )
        usage = response.usage
        details = getattr(response, "stop_details", None)
        return ModelResponse(
            content=[_echoable(block) for block in response.content],
            stop_reason=response.stop_reason,
            usage=Usage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_input_tokens=usage.cache_read_input_tokens or 0,
                cache_creation_input_tokens=usage.cache_creation_input_tokens or 0,
            ),
            stop_detail=getattr(details, "category", None) if details is not None else None,
        )


def _echoable(block: Any) -> dict[str, Any]:
    """One response block as the dict the next request sends back in the assistant turn.

    Dumped to JSON-shaped dicts without ``None`` fields (the API does not accept them as input),
    then cut down to the documented keys of its type. A block type that is not in
    ``_ECHOED_KEYS`` (server tool results, compaction blocks, anything newer than this code) is
    passed through exactly as dumped: guessing its keys would risk dropping a field the API
    requires, and the API's error for a bad block is at least visible in the run.
    """
    dumped: dict[str, Any] = block.model_dump(mode="json", exclude_none=True)
    keys = _ECHOED_KEYS.get(str(dumped.get("type")))
    if keys is None:
        return dumped
    return {key: value for key, value in dumped.items() if key in keys}
