"""The tool loop: one model, one question, the real server in process over a replay cassette.

``run_question`` plays a conversation between a model and a fresh in-process copy of the server
(``create_server`` over ``evals.replay``) until the model stops, a limit is reached or the API
fails, and returns an ``evals.transcript.Transcript``. ``run_suite`` runs many questions with
bounded concurrency and a hard dollar budget. ``evals.run`` is the command line in front of it,
``evals.graders`` scores what comes out.

The loop knows nothing about Anthropic: it talks to the :class:`ModelClient` protocol, which
``evals.anthropic_client`` implements with the real SDK and the tests implement with a script.
Nothing in this module imports ``anthropic`` or touches the network.

A session runs with the optional on-disk store off (``NullStore``) unless its question asks for it
(``Question.store``); then it gets a DuckDB store of its own in a fresh temporary directory,
never the user's store.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from fastmcp import Client
from mcp_types import TextContent

from boe_insights_mcp.server import create_server
from boe_insights_mcp.store import DuckDBStore, NullStore, Store, duckdb_installed
from evals.prices import PriceTable, estimate_cost, load_prices
from evals.prompt import ARMS_DIR, ArmError, build_system_text, resolve_arm_text
from evals.questions import Question
from evals.replay import (
    DEFAULT_CASSETTE_DIR,
    ReplayTransport,
    build_replay_client,
    frozen_clock,
    frozen_instant,
)
from evals.transcript import ToolCall, Transcript, Usage

if TYPE_CHECKING:
    from mcp_types import Tool

__all__ = [
    "DEFAULT_MAX_CONSECUTIVE_ERRORS",
    "DEFAULT_MAX_TOKENS",
    "MAX_NONSTREAMING_TOKENS",
    "CostMeter",
    "ModelClient",
    "ModelResponse",
    "RunSettings",
    "Session",
    "SessionFactory",
    "StoreUnavailable",
    "SuiteResult",
    "ToolServer",
    "open_replay_session",
    "run_question",
    "run_suite",
    "tool_definitions",
]

DEFAULT_MAX_TOKENS = 16_000
"""Per response. Thinking tokens count against it, so a small value would show up as
``max_tokens`` stops that look like model failures; 16 000 also stays under
:data:`MAX_NONSTREAMING_TOKENS`."""

MAX_NONSTREAMING_TOKENS = 21_333
"""The largest ``max_tokens`` the adapter can send without streaming. The SDK refuses more, in
``anthropic._base_client.BaseClient._calculate_nonstreaming_timeout`` (anthropic 2.14): it takes
the expected time as ``3600 s * max_tokens / 128_000`` and raises "Streaming is required" when
that is over 600 s, i.e. when ``max_tokens > 21_333.33``. The rule does not depend on the model
(the per-model table ``MODEL_NONSTREAMING_TOKENS`` only lists old Opus 4 ids at 8 192). The SDK
skips that check when the client has a custom timeout, which :mod:`evals.anthropic_client` sets,
so the limit is enforced here instead: a request above it would be an unmeasured risk of
connections that outlive the ten minutes the SDK considers safe."""

DEFAULT_MAX_CONSECUTIVE_ERRORS = 3
"""Questions in a row that end with an API error before the suite stops (circuit breaker)."""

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
    store_on: bool = False
    """Whether the server runs with a store on; ``run_question`` checks it against the question."""


class SessionFactory(Protocol):
    """Opens one fresh :class:`Session`; ``store`` asks for a server with a store on."""

    def __call__(self, *, store: bool = False) -> AbstractAsyncContextManager[Session]:
        """The session, as an async context manager that closes the server on exit."""
        ...


class StoreUnavailable(RuntimeError):
    """A case asked for the store and the session cannot give it one (no duckdb, store off)."""


_STORE_DIR_PREFIX = "boe-insights-evals-store-"


@asynccontextmanager
async def _case_store(store: bool) -> AsyncIterator[Store]:
    """The ``data_store`` of one session: ``NullStore``, or a DuckDB store in a new temp dir.

    Raises :class:`StoreUnavailable` when ``store`` is asked for and duckdb is missing or the
    store turned itself off: such a case must fail, not quietly run with the store off.
    """
    if not store:
        # ``NullStore`` explicitly, not only by the injected-client default: a replay must
        # never read or write the user's on-disk store, whose answers are not in the cassette.
        yield NullStore()
        return
    if not duckdb_installed():
        raise StoreUnavailable(
            "this case runs with the store on, but duckdb is not installed; install the dev "
            "group (uv sync --all-groups) or the duckdb extra"
        )
    # One directory per session (per case and per repetition), so no case sees the days another
    # one stored. It is built directly, never through ``create_store(Settings())``, which would
    # point at the user's store directory. ``ignore_cleanup_errors``: the store's writer thread
    # is stopped by the server's shutdown, which this context outlives, but a removal that fails
    # must not turn a finished run into an error.
    with tempfile.TemporaryDirectory(prefix=_STORE_DIR_PREFIX, ignore_cleanup_errors=True) as tmp:
        data_store = DuckDBStore(Path(tmp))
        if not data_store.active:
            raise StoreUnavailable("this case runs with the store on, but the store is off")
        yield data_store


def open_replay_session(cassette_dir: Path = DEFAULT_CASSETTE_DIR) -> SessionFactory:
    """A factory of fresh sessions: each builds its own server, replay client and cache.

    A new session per question is what keeps saved searches and cached responses from leaking
    from one question into the next. Each session also runs with the server's clock frozen at the
    cassette's date (see :func:`evals.replay.frozen_clock`), so results do not depend on the day
    the suite runs. With ``store=True`` the server gets a DuckDB store of its own in a temporary
    directory that is removed afterwards (:class:`StoreUnavailable` when that is impossible);
    otherwise the store is off.
    """

    @asynccontextmanager
    async def open_session(*, store: bool = False) -> AsyncIterator[Session]:
        """Build the server over a new replay client and yield it as a :class:`Session`."""
        # A new transport (and so a new ``misses`` list) per session: a shared one would leak the
        # misses of one question into the transcript of the next.
        transport = ReplayTransport(cassette_dir)
        instant = frozen_instant(transport.recorded_on)
        # The store is outermost: the server's shutdown (inside) stops the store's writer before
        # the temporary directory is removed.
        async with _case_store(store) as data_store:
            with nullcontext() if instant is None else frozen_clock(instant):
                async with (
                    build_replay_client(cassette_dir, transport=transport) as boe,
                    Client(create_server(client=boe, data_store=data_store)) as mcp,
                ):
                    # The era-neutral properties: ``initialize_result`` is None on a modern
                    # connection.
                    info = mcp.server_info
                    yield Session(
                        server=mcp,
                        instructions=mcp.instructions,
                        server_name=info.name if info and info.name else "server",
                        misses=lambda: list(transport.misses),
                        store_on=store,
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
    """Ceiling on the tokens of a question that cost full price or more: uncached input, output
    and cache writes, summed over every turn. Cache reads are not counted (see ``_Progress``)."""
    max_tokens: int = DEFAULT_MAX_TOKENS
    arms_dir: Path = ARMS_DIR

    def __post_init__(self) -> None:
        """Refuse a ``max_tokens`` the non-streaming adapter cannot send (see the constant)."""
        if not 1 <= self.max_tokens <= MAX_NONSTREAMING_TOKENS:
            raise ValueError(
                f"max_tokens must be between 1 and {MAX_NONSTREAMING_TOKENS:,} "
                f"(the most the SDK sends without streaming), not {self.max_tokens}"
            )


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
    turn_texts: list[str] = field(default_factory=list)
    stopped_reason: str = "not_started"
    error: str | None = None

    def total_tokens(self) -> int:
        """The tokens used so far that are billed at the full rate or more.

        Cache reads are left out on purpose. Every turn re-reads the whole conversation from the
        cache, so the cumulative read count grows with turns times context and a long, legitimate
        run (25 tool calls over big articles) would hit the ceiling for doing nothing wrong, and
        be stopped as ``token_ceiling``. They cost a tenth of the plain input rate, and the
        dollar budget (``--max-usd``, checked before every request) is the real guard on them. The
        ceiling then only bounds what grows with the model's own output and with new content.
        """
        used = self.usage
        return used.input_tokens + used.output_tokens + used.cache_creation_input_tokens


def _add_usage(total: Usage, step: Usage) -> None:
    """Add one response's usage to the running sum, in place."""
    total.input_tokens += step.input_tokens
    total.output_tokens += step.output_tokens
    total.cache_read_input_tokens += step.cache_read_input_tokens
    total.cache_creation_input_tokens += step.cache_creation_input_tokens


def _text_of(content: list[dict[str, Any]]) -> str:
    """The text blocks of a response joined with newlines; thinking and tool use are left out.

    A newline, not nothing: a reply that is ``[attribution sentence, "ANSWER: 20"]`` must keep
    the answer on a line of its own, or ``Transcript.answer_line`` would never find it.
    """
    return "\n".join(str(block.get("text", "")) for block in content if block.get("type") == "text")


def _with_message_breakpoint(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy of ``messages`` whose last block carries the conversation's cache breakpoint.

    Prompt caching docs (platform.claude.com/docs/en/build-with-claude/prompt-caching): at most
    four breakpoints per request; here the system block, the last tool and this one use three.
    A breakpoint on the last block makes the whole conversation so far a cached prefix, so the
    next request (which only appends) reads it from cache. The marker is put on a copy, never on
    ``messages`` itself, because the loop re-sends the same list next turn and the old marker
    would then count as a second, third, ... breakpoint. The API's automatic top-level
    ``cache_control`` would move the marker the same way; the explicit form is used because it is
    visible in the request the tests inspect and does not depend on the SDK passing it through.

    A string message becomes one text block. A last block that cannot carry the marker (the docs:
    no ``cache_control`` directly on a thinking block) gets none: that request is simply
    cached from the earlier breakpoints only. Prompts under the model's minimum cacheable length
    (512 tokens for the 5.5 models) are not cached and cost nothing extra.
    """
    if not messages:
        return messages
    *earlier, last = messages
    content = last["content"]
    blocks: list[dict[str, Any]] = (
        [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
    )
    if not blocks or blocks[-1].get("type") in ("thinking", "redacted_thinking"):
        return messages
    blocks[-1] = {**blocks[-1], "cache_control": dict(_CACHE)}
    return [*earlier, {**last, "content": blocks}]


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
    max_usd: float | None,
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
        # Both limits are checked before EVERY request. Checking only on the tool path would let
        # a paused turn, or the first request of a question that starts at the edge, pass them.
        if progress.total_tokens() >= settings.max_question_tokens:
            progress.stopped_reason = "token_ceiling"
            return
        if max_usd is not None and meter is not None and meter.spent >= max_usd:
            progress.stopped_reason = "budget"
            return
        response = await model_client.create(
            system=system,
            tools=tools,
            messages=_with_message_breakpoint(messages),
            model=settings.model,
            max_tokens=settings.max_tokens,
        )
        progress.turns += 1
        _add_usage(progress.usage, response.usage)
        if meter is not None:
            meter.add(response.usage)
        progress.final_text = _text_of(response.content)
        if progress.final_text:
            progress.turn_texts.append(progress.final_text)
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
    max_usd: float | None = None,
) -> Transcript:
    """Run one question once on a fresh server and return what happened.

    The session is opened with the store the question asks for (``Question.store``); a session
    that cannot give it (:class:`StoreUnavailable`) ends the run as an error before any request.

    An error from the model API (or anywhere in the loop) does not propagate: it is recorded in
    ``Transcript.error`` with ``stopped_reason == "error"`` and whatever was gathered up to
    there. There is deliberately no retry layer here: the Anthropic SDK already retries 429 and
    5xx responses, and a second layer would multiply the attempts and hide the real failure
    rate. A bad arm name is a mistake of the caller and propagates as :class:`ArmError`.

    With a ``meter`` and ``max_usd`` the running budget is checked before every request, and a
    question that finds it spent ends with ``stopped_reason == "budget"``.
    """
    factory = session_factory if session_factory is not None else open_replay_session()
    progress = _Progress()
    misses: list[str] = []
    started = time.monotonic()
    wants_store = question.store == "on"
    try:
        async with factory(store=wants_store) as session:
            # A factory that ignored the flag would run a store case with the store off (or the
            # reverse) and grade it as if it had not: fail it before the model is asked anything.
            if session.store_on != wants_store:
                raise StoreUnavailable(
                    f"the session has the store {'on' if session.store_on else 'off'}, but the "
                    f"case asks for it {question.store}"
                )
            try:
                await _converse(session, question, settings, model_client, meter, progress, max_usd)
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
        assistant_text="\n".join(progress.turn_texts),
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
    circuit_broken: bool = False
    """The suite stopped because too many questions in a row ended with an API error."""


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
    max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
) -> SuiteResult:
    """Run every question ``repeats`` times, ``concurrency`` at a time, within ``max_usd``.

    The budget is checked when a run is about to start, against the running estimate that
    includes the runs still in flight; once it is spent, every run that has not started is
    reported in ``not_run`` and nothing more is sent. Runs already started finish, so the real
    spend can exceed ``max_usd`` by about ``concurrency`` times the cost of one question
    (bounded by ``max_question_tokens``). Raises ``ValueError`` for a model without a price.
    ``on_transcript`` is called as each run finishes, so a caller can save results as they come.

    A question that finds the budget spent between its requests ends with ``stopped_reason ==
    "budget"``, which also sets ``budget_exhausted``. After ``max_consecutive_errors`` runs in a
    row end with an API error (in the order they finish) the suite stops starting runs and sets
    ``circuit_broken``: an error that repeats (a 400 for a bad request, an expired key) would
    otherwise be paid for once per question.
    """
    meter = CostMeter(settings.model)
    gate = asyncio.Semaphore(max(1, concurrency))
    units = [(question, repeat) for question in questions for repeat in range(repeats)]
    finished: dict[int, Transcript] = {}
    skipped: list[tuple[int, str, int]] = []
    over_budget = False
    errors_in_a_row = 0
    tripped = False

    async def work(index: int, question: Question, repeat: int) -> None:
        """Run one unit once a slot is free, unless the budget is spent or the breaker tripped."""
        nonlocal over_budget, errors_in_a_row, tripped
        async with gate:
            if tripped:
                skipped.append((index, question.id, repeat))
                return
            if meter.spent >= max_usd:
                over_budget = True
                skipped.append((index, question.id, repeat))
                return
            transcript = await run_question(
                question,
                settings=settings,
                repeat=repeat,
                model_client=model_client,
                session_factory=session_factory,
                meter=meter,
                max_usd=max_usd,
            )
            finished[index] = transcript
            if transcript.stopped_reason == "budget":
                over_budget = True
            errors_in_a_row = errors_in_a_row + 1 if transcript.error is not None else 0
            if errors_in_a_row >= max_consecutive_errors:
                tripped = True
            if on_transcript is not None:
                on_transcript(transcript)

    await asyncio.gather(*(work(i, q, r) for i, (q, r) in enumerate(units)))
    return SuiteResult(
        transcripts=[finished[index] for index in sorted(finished)],
        not_run=[(qid, repeat) for _, qid, repeat in sorted(skipped)],
        budget_exhausted=over_budget,
        cost_usd=meter.spent,
        circuit_broken=tripped,
    )
