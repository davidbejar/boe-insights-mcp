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

from typing import TYPE_CHECKING, Any, cast

from evals.runner import ModelResponse
from evals.transcript import Usage

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic

__all__ = ["AnthropicModelClient"]


class AnthropicModelClient:
    """A ``ModelClient`` backed by the Anthropic Messages API."""

    def __init__(self, client: AsyncAnthropic | None = None) -> None:
        """Wrap ``client``, or create ``AsyncAnthropic()`` (it reads the key from the environment).

        The SDK retries connection errors, 408, 409, 429 and 5xx twice by default; that is the
        only retry layer of the suite.
        """
        if client is None:
            import anthropic

            client = anthropic.AsyncAnthropic()
        self._client = client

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
            # Dumped to JSON-shaped dicts so the next request can send them back unchanged; the
            # None fields are left out because the API does not accept them as input.
            content=[
                block.model_dump(mode="json", exclude_none=True) for block in response.content
            ],
            stop_reason=response.stop_reason,
            usage=Usage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_input_tokens=usage.cache_read_input_tokens or 0,
                cache_creation_input_tokens=usage.cache_creation_input_tokens or 0,
            ),
            stop_detail=getattr(details, "category", None) if details is not None else None,
        )
