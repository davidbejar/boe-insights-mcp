"""The tool loop: one model, one question, the real server in process over a replay cassette.

``run_question`` plays a conversation between a model and a fresh in-process copy of the server
(``create_server`` over ``evals.replay``) until the model stops, a limit is reached or the API
fails, and returns an ``evals.transcript.Transcript``. ``run_suite`` runs many questions with
bounded concurrency and a hard dollar budget. ``evals.run`` is the command line in front of it,
``evals.graders`` scores what comes out.

The loop knows nothing about Anthropic: it talks to the :class:`ModelClient` protocol, which
``evals.anthropic_client`` implements with the real SDK and the tests implement with a script.
Nothing in this module imports ``anthropic`` or touches the network.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from fastmcp import Client
from mcp_types import TextContent

from boe_insights_mcp.server import create_server
from evals.prices import PriceTable, estimate_cost, load_prices
from evals.prompt import ARMS_DIR, ArmError, build_system_text, resolve_arm_text
from evals.questions import Question
from evals.replay import DEFAULT_CASSETTE_DIR, ReplayTransport, build_replay_client
from evals.transcript import ToolCall, Transcript, Usage

if TYPE_CHECKING:
    from mcp_types import Tool

__all__ = [
    "DEFAULT_MAX_TOKENS",
    "CostMeter",
    "ModelClient",
    "ModelResponse",
    "RunSettings",
    "Session",
    "SessionFactory",
    "SuiteResult",
    "ToolServer",
    "open_replay_session",
    "run_question",
    "run_suite",
    "tool_definitions",
]

DEFAULT_MAX_TOKENS = 16_000
"""Per response. Thinking tokens count against it, so a small value would show up as
``max_tokens`` stops that look like model failures; 16 000 also stays under the size at which the
SDK refuses a non-streaming request."""

_CACHE = {"type": "ephemeral"}


@dataclass(frozen=True)
class ModelResponse:
    """What the loop needs from one model response."""

    content: list[dict[str, Any]]
    """The content blocks as API JSON. Sent back unchanged as the assistant turn, thinking
    blocks included."""
    stop_reason: str | None
    usage: Usage
    """The usage of this one response, not a sum."""
    stop_detail: str | None = None
    """The refusal category, when the model refused and the API said which."""


class ModelClient(Protocol):
    """A model API reduced to what the loop uses; tests pass a scripted stub."""

    async def create(
        self,
        *,
        system: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        model: str,
        max_tokens: int,
    ) -> ModelResponse:
        """Send one request and return the response; raises whatever the API raises."""
        ...


class ToolServer(Protocol):
    """The part of ``fastmcp.Client`` the loop uses, so a test can pass a fake."""

    async def list_tools(self) -> list[Tool]:
        """The server's tools."""
        ...

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, *, raise_on_error: bool = True
    ) -> Any:
        """Call a tool; with ``raise_on_error=False`` a tool failure is returned, not raised."""
        ...


@dataclass(frozen=True)
class Session:
    """One fresh server as the loop sees it."""

    server: ToolServer
    instructions: str | None
    """What the server reports about itself; the ``current`` arm."""
    server_name: str
    misses: Callable[[], list[str]]
    """Requests the replay had no recording for, so far."""


SessionFactory = Callable[[], AbstractAsyncContextManager[Session]]


def open_replay_session(cassette_dir: Path = DEFAULT_CASSETTE_DIR) -> SessionFactory:
    """A factory of fresh sessions: each builds its own server, replay client and cache.

    A new session per question is what keeps saved searches and cached responses from leaking
    from one question into the next.
    """

    @asynccontextmanager
    async def open_session() -> AsyncIterator[Session]:
        """Build the server over a new replay client and yield it as a :class:`Session`."""
        transport = ReplayTransport(cassette_dir)
        async with (
            build_replay_client(cassette_dir, transport=transport) as boe,
            Client(create_server(client=boe)) as mcp,
        ):
            # The era-neutral properties: ``initialize_result`` is None on a modern connection.
            info = mcp.server_info
            yield Session(
                server=mcp,
                instructions=mcp.instructions,
                server_name=info.name if info and info.name else "server",
                misses=lambda: list(transport.misses),
            )

    return open_session


@dataclass(frozen=True)
class RunSettings:
    """Everything that shapes one run except the question and the repeat number."""

    model: str
    arm: str
    max_turns: int = 15
    max_tool_calls: int = 25
    max_question_tokens: int = 400_000
    """Ceiling on all tokens of a question (plain, cached and output, every turn)."""
    max_tokens: int = DEFAULT_MAX_TOKENS
    arms_dir: Path = ARMS_DIR


@dataclass
class CostMeter:
    """A running dollar total shared by the questions of a suite.

    The runner adds each response's cost as it arrives, so a question that is still running
    already counts when the next one asks whether the budget is spent.
    """

    model: str
    table: PriceTable = field(default_factory=load_prices)
    spent: float = 0.0

    def __post_init__(self) -> None:
        """Refuse a model without a price: a budget could not be enforced for it."""
        if estimate_cost(Usage(), self.model, self.table) is None:
            raise ValueError(f"no price for model {self.model!r} in evals/prices.json")

    def add(self, usage: Usage) -> float:
        """Add the cost of one response and return it."""
        cost = estimate_cost(usage, self.model, self.table) or 0.0
        self.spent += cost
        return cost


def tool_definitions(tools: Sequence[Tool]) -> list[dict[str, Any]]:
    """The MCP tool list as API tool definitions, names, descriptions and schemas untouched.

    The last definition carries the cache breakpoint, which caches all tools before it too.
    """
    definitions: list[dict[str, Any]] = []
    for tool in tools:
        definition: dict[str, Any] = {"name": tool.name, "input_schema": tool.input_schema}
        if tool.description is not None:
            definition["description"] = tool.description
        definitions.append(definition)
    if definitions:
        definitions[-1]["cache_control"] = dict(_CACHE)
    return definitions


@dataclass
class _Progress:
    """What the loop has gathered so far; becomes the :class:`Transcript`."""

    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    turns: int = 0
    final_text: str = ""
    stopped_reason: str = "not_started"
    error: str | None = None

    def total_tokens(self) -> int:
        """Every token used so far, whatever its price."""
        used = self.usage
        return (
            used.input_tokens
            + used.output_tokens
            + used.cache_read_input_tokens
            + used.cache_creation_input_tokens
        )


def _add_usage(total: Usage, step: Usage) -> None:
    """Add one response's usage to the running sum, in place."""
    total.input_tokens += step.input_tokens
    total.output_tokens += step.output_tokens
    total.cache_read_input_tokens += step.cache_read_input_tokens
    total.cache_creation_input_tokens += step.cache_creation_input_tokens


def _text_of(content: list[dict[str, Any]]) -> str:
    """The text blocks of a response joined; thinking and tool-use blocks are left out."""
    return "".join(str(block.get("text", "")) for block in content if block.get("type") == "text")


async def _call_tool(server: ToolServer, name: str, arguments: dict[str, Any]) -> ToolCall:
    """Run one tool call; a failure of any kind becomes an ``is_error`` result.

    ``result_text`` is the text of the result's text blocks, which is also exactly what is sent
    to the model, so the graders compare quotations against what the model really saw.
    """
    try:
        result = await server.call_tool(name, arguments, raise_on_error=False)
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        is_error = bool(result.is_error)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        text = f"{type(error).__name__}: {error}"
        is_error = True
    return ToolCall(name=name, arguments=arguments, result_text=text, is_error=is_error)


def _tool_result_block(call_id: str, call: ToolCall) -> dict[str, Any]:
    """The ``tool_result`` block for one call (the docs omit ``content`` when it is empty)."""
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id}
    if call.result_text:
        block["content"] = call.result_text
    if call.is_error:
        block["is_error"] = True
    return block


def _stop_after(response: ModelResponse) -> str | None:
    """The ``stopped_reason`` when this response ends the conversation, else ``None``.

    ``tool_use`` and ``pause_turn`` continue. ``max_tokens`` ends it even when the last block is
    a tool call: that call may be cut short, so it is never run. Anything the loop does not
    know ends it too, under the API's own word, so a new stop reason can never loop forever.
    """
    reason = response.stop_reason
    if reason in ("tool_use", "pause_turn"):
        return None
    if reason == "refusal":
        return f"refusal:{response.stop_detail}" if response.stop_detail else "refusal"
    return reason or "no_stop_reason"


async def _converse(
    session: Session,
    question: Question,
    settings: RunSettings,
    model_client: ModelClient,
    meter: CostMeter | None,
    progress: _Progress,
) -> None:
    """The loop proper; fills ``progress`` as it goes so a failure keeps what was gathered."""
    arm_text = resolve_arm_text(settings.arm, session.instructions, settings.arms_dir)
    system = [
        {
            "type": "text",
            "text": build_system_text(arm_text, session.server_name),
            "cache_control": dict(_CACHE),
        }
    ]
    tools = tool_definitions(await session.server.list_tools())
    messages: list[dict[str, Any]] = [{"role": "user", "content": question.question}]

    for _ in range(settings.max_turns):
        response = await model_client.create(
            system=system,
            tools=tools,
            messages=messages,
            model=settings.model,
            max_tokens=settings.max_tokens,
        )
        progress.turns += 1
        _add_usage(progress.usage, response.usage)
        if meter is not None:
            meter.add(response.usage)
        progress.final_text = _text_of(response.content)
        messages.append({"role": "assistant", "content": response.content})

        ended = _stop_after(response)
        if ended is not None:
            progress.stopped_reason = ended
            return
        if response.stop_reason == "pause_turn":
            # Resumed by sending the paused content back with no user message (stop-reason docs).
            # It uses a turn, so max_turns still bounds it.
            continue

        uses = [block for block in response.content if block.get("type") == "tool_use"]
        if not uses:
            progress.stopped_reason = "tool_use_without_blocks"
            return
        if len(progress.tool_calls) + len(uses) > settings.max_tool_calls:
            progress.stopped_reason = "max_tool_calls"
            return
        if progress.total_tokens() >= settings.max_question_tokens:
            progress.stopped_reason = "token_ceiling"
            return

        results: list[dict[str, Any]] = []
        for use in uses:
            arguments = use.get("input")
            call = await _call_tool(
                session.server,
                str(use.get("name", "")),
                arguments if isinstance(arguments, dict) else {},
            )
            progress.tool_calls.append(call)
            results.append(_tool_result_block(str(use.get("id", "")), call))
        # One user message holds every result of the turn, results only and in call order.
        messages.append({"role": "user", "content": results})

    progress.stopped_reason = "max_turns"


async def run_question(
    question: Question,
    *,
    settings: RunSettings,
    repeat: int,
    model_client: ModelClient,
    session_factory: SessionFactory | None = None,
    meter: CostMeter | None = None,
) -> Transcript:
    """Run one question once on a fresh server and return what happened.

    An error from the model API (or anywhere in the loop) does not propagate: it is recorded in
    ``Transcript.error`` with ``stopped_reason == "error"`` and whatever was gathered up to
    there. There is deliberately no retry layer here: the Anthropic SDK already retries 429 and
    5xx responses, and a second layer would multiply the attempts and hide the real failure
    rate. A bad arm name is a mistake of the caller and propagates as :class:`ArmError`.
    """
    factory = session_factory if session_factory is not None else open_replay_session()
    progress = _Progress()
    misses: list[str] = []
    started = time.monotonic()
    try:
        async with factory() as session:
            try:
                await _converse(session, question, settings, model_client, meter, progress)
            finally:
                misses = session.misses()
    except (asyncio.CancelledError, ArmError):
        raise
    except Exception as error:
        progress.stopped_reason = "error"
        progress.error = f"{type(error).__name__}: {error}"
    return Transcript(
        question_id=question.id,
        arm=settings.arm,
        model=settings.model,
        repeat=repeat,
        final_text=progress.final_text,
        tool_calls=progress.tool_calls,
        usage=progress.usage,
        turns=progress.turns,
        duration_seconds=time.monotonic() - started,
        stopped_reason=progress.stopped_reason,
        error=progress.error,
        replay_misses=misses,
    )


@dataclass
class SuiteResult:
    """What a suite produced."""

    transcripts: list[Transcript]
    not_run: list[tuple[str, int]]
    """``(question id, repeat)`` of every run skipped because the budget was spent."""
    budget_exhausted: bool
    cost_usd: float
    """The estimated cost of everything that ran."""


async def run_suite(
    questions: Sequence[Question],
    *,
    settings: RunSettings,
    model_client: ModelClient,
    session_factory: SessionFactory | None = None,
    repeats: int = 1,
    concurrency: int = 2,
    max_usd: float = 2.0,
    on_transcript: Callable[[Transcript], None] | None = None,
) -> SuiteResult:
    """Run every question ``repeats`` times, ``concurrency`` at a time, within ``max_usd``.

    The budget is checked when a run is about to start, against the running estimate that
    includes the runs still in flight; once it is spent, every run that has not started is
    reported in ``not_run`` and nothing more is sent. Runs already started finish, so the real
    spend can exceed ``max_usd`` by about ``concurrency`` times the cost of one question
    (bounded by ``max_question_tokens``). Raises ``ValueError`` for a model without a price.
    ``on_transcript`` is called as each run finishes, so a caller can save results as they come.
    """
    meter = CostMeter(settings.model)
    gate = asyncio.Semaphore(max(1, concurrency))
    units = [(question, repeat) for question in questions for repeat in range(repeats)]
    finished: dict[int, Transcript] = {}
    skipped: list[tuple[int, str, int]] = []

    async def work(index: int, question: Question, repeat: int) -> None:
        """Run one unit once a slot is free, unless the budget is already spent."""
        async with gate:
            if meter.spent >= max_usd:
                skipped.append((index, question.id, repeat))
                return
            transcript = await run_question(
                question,
                settings=settings,
                repeat=repeat,
                model_client=model_client,
                session_factory=session_factory,
                meter=meter,
            )
            finished[index] = transcript
            if on_transcript is not None:
                on_transcript(transcript)

    await asyncio.gather(*(work(i, q, r) for i, (q, r) in enumerate(units)))
    return SuiteResult(
        transcripts=[finished[index] for index in sorted(finished)],
        not_run=[(qid, repeat) for _, qid, repeat in sorted(skipped)],
        budget_exhausted=bool(skipped),
        cost_usd=meter.spent,
    )
