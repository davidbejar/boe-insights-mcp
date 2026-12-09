"""Tests of the tool loop and the suite, with a scripted model and the real in-process server.

The server runs over a tiny cassette recorded in ``tmp_path`` (see ``support``); no model API and
no BOE are ever reached.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from mcp_types import TextContent

from boe_insights_mcp.server import create_server
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import DuckDBStore, NullStore
from evals.graders import grade
from evals.prompt import FRAME, build_system_text
from evals.replay import build_replay_client
from evals.runner import (
    CostMeter,
    RunSettings,
    Session,
    StoreUnavailable,
    open_replay_session,
    run_question,
    run_suite,
)
from evals.transcript import Usage
from tests.evals.support import (
    GAZETTE_FIRST,
    GAZETTE_LAST,
    LEY_40,
    READ_ARTICLE,
    Loader,
    StubModel,
    final,
    question,
    record_tiny_cassette,
    reply,
    text_block,
    tool_turn,
    use_block,
    write_gazette_cassette,
)

MODEL = "claude-haiku-5-5"


@pytest.fixture
async def cassette(tmp_path: Path, load_fixture: Loader) -> Path:
    """A cassette with ``read_article`` and ``get_law_overview`` of Ley 40/2015."""
    directory = tmp_path / "cassette"
    await record_tiny_cassette(directory, load_fixture)
    return directory


def strip_cache(value: Any) -> Any:
    """``value`` without any ``cache_control`` key, to compare what the model said and did."""
    if isinstance(value, dict):
        return {k: strip_cache(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [strip_cache(v) for v in value]
    return value


def breakpoints(messages: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """``(message index, block index)`` of every cache breakpoint in ``messages``."""
    return [
        (i, j)
        for i, message in enumerate(messages)
        if isinstance(message["content"], list)
        for j, block in enumerate(message["content"])
        if "cache_control" in block
    ]


def settings(**changes: Any) -> RunSettings:
    """Settings for the ``current`` arm of the test model, with changes applied."""
    return RunSettings(model=MODEL, arm="current", **changes)


async def server_facts(cassette: Path) -> tuple[str | None, list[Any]]:
    """The instructions and tool list a fresh server reports (the expected values of a test)."""
    async with (
        build_replay_client(cassette) as boe,
        Client(create_server(client=boe)) as mcp,
    ):
        return mcp.instructions, await mcp.list_tools()


async def test_the_eval_server_offers_no_store_settings_tool_and_does_not_name_it(
    cassette: Path,
) -> None:
    # The tool would change every eval prompt and let a run write the user's store preference.
    async with open_replay_session(cassette)() as session:
        names = {tool.name for tool in await session.server.list_tools()}
        instructions = session.instructions or ""

    assert "store_settings" not in names
    assert "store_settings" not in instructions
    assert "most_amended_laws" in names


async def test_a_two_step_tool_conversation_ends_graded_correct(cassette: Path) -> None:
    model = StubModel(tool_turn("t1", "read_article", READ_ARTICLE), final("42"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "end_turn"
    assert transcript.error is None
    assert transcript.turns == 2
    assert [call.name for call in transcript.tool_calls] == ["read_article"]
    assert transcript.tool_calls[0].is_error is False
    assert '"outcome":"found"' in transcript.tool_calls[0].result_text.replace(" ", "")
    assert transcript.answer_line() == "42"
    assert grade(question(), transcript).correct is True
    assert transcript.replay_misses == []
    assert (transcript.arm, transcript.model, transcript.repeat) == ("current", MODEL, 0)


async def test_the_model_receives_exactly_the_text_recorded_as_the_result(cassette: Path) -> None:
    model = StubModel(tool_turn("t1", "read_article", READ_ARTICLE), final("42"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    sent = model.requests[1]["messages"]
    assert sent[1]["role"] == "assistant"
    assert sent[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": transcript.tool_calls[0].result_text,
                "cache_control": {"type": "ephemeral"},
            }
        ],
    }
    assert transcript.tool_calls[0].result_text != ""


async def test_a_tool_error_is_passed_back_recorded_and_the_run_continues(cassette: Path) -> None:
    model = StubModel(tool_turn("t1", "no_such_tool", {"x": 1}), final("7"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    call = transcript.tool_calls[0]
    assert call.is_error is True
    assert call.name == "no_such_tool"
    assert call.result_text != ""
    block = model.requests[1]["messages"][2]["content"][0]
    assert block["is_error"] is True
    assert block["content"] == call.result_text
    assert transcript.stopped_reason == "end_turn"
    assert transcript.answer_line() == "7"


async def test_an_exception_from_the_tool_call_becomes_an_error_result(cassette: Path) -> None:
    class Exploding:
        async def list_tools(self) -> list[Any]:
            return []

        async def call_tool(self, name: str, arguments: Any = None, **_: Any) -> Any:
            raise RuntimeError("transport closed")

    @asynccontextmanager
    async def factory(*, store: bool = False) -> AsyncIterator[Session]:
        yield Session(Exploding(), None, "fake", lambda: [])

    model = StubModel(tool_turn("t1", "anything", {}), final("1"))

    transcript = await run_question(
        question(), settings=settings(), repeat=0, model_client=model, session_factory=factory
    )

    assert transcript.tool_calls[0].is_error is True
    assert transcript.tool_calls[0].result_text == "RuntimeError: transport closed"


async def test_every_result_of_a_turn_goes_back_in_one_user_message_in_order(
    cassette: Path,
) -> None:
    model = StubModel(
        reply(
            {"type": "tool_use", "id": "a", "name": "read_article", "input": READ_ARTICLE},
            {"type": "tool_use", "id": "b", "name": "no_such_tool", "input": {}},
            stop="tool_use",
        ),
        final("1"),
    )

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    content = model.requests[1]["messages"][2]["content"]
    assert [block["tool_use_id"] for block in content] == ["a", "b"]
    assert [call.name for call in transcript.tool_calls] == ["read_article", "no_such_tool"]


async def test_max_turns_stops_a_model_that_never_stops(cassette: Path) -> None:
    model = StubModel(tool_turn("t", "no_such_tool", {}))

    transcript = await run_question(
        question(),
        settings=settings(max_turns=3),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "max_turns"
    assert transcript.turns == 3
    assert len(model.requests) == 3
    assert len(transcript.tool_calls) == 3


async def test_max_tool_calls_stops_before_running_the_calls_over_the_limit(
    cassette: Path,
) -> None:
    three = reply(
        *(
            {"type": "tool_use", "id": str(i), "name": "no_such_tool", "input": {}}
            for i in range(3)
        ),
        stop="tool_use",
    )
    model = StubModel(three)

    transcript = await run_question(
        question(),
        settings=settings(max_tool_calls=2),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "max_tool_calls"
    assert transcript.tool_calls == []
    assert len(model.requests) == 1


async def test_the_token_ceiling_stops_the_loop_before_the_next_tool_run(cassette: Path) -> None:
    big = Usage(input_tokens=600, output_tokens=500, cache_creation_input_tokens=100)
    model = StubModel(tool_turn("t", "no_such_tool", {}, usage=big))

    transcript = await run_question(
        question(),
        settings=settings(max_question_tokens=1200),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "token_ceiling"
    assert transcript.turns == 1
    assert transcript.tool_calls == []


async def test_cache_reads_do_not_count_toward_the_token_ceiling(cassette: Path) -> None:
    # A long legitimate run re-reads its whole history from cache on every turn; those tokens cost
    # a tenth of the plain rate, and the dollar budget is what guards them.
    cached = Usage(input_tokens=10, output_tokens=10, cache_read_input_tokens=5_000_000)
    model = StubModel(tool_turn("t", "no_such_tool", {}, usage=cached), final("1"))

    transcript = await run_question(
        question(),
        settings=settings(max_question_tokens=1200),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "end_turn"


async def test_usage_is_summed_over_the_turns(cassette: Path) -> None:
    model = StubModel(
        tool_turn(
            "t1",
            "no_such_tool",
            {},
            usage=Usage(
                input_tokens=1,
                output_tokens=2,
                cache_read_input_tokens=3,
                cache_creation_input_tokens=4,
            ),
        ),
        final(
            "1",
            usage=Usage(
                input_tokens=10,
                output_tokens=20,
                cache_read_input_tokens=30,
                cache_creation_input_tokens=40,
            ),
        ),
    )

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.usage == Usage(
        input_tokens=11,
        output_tokens=22,
        cache_read_input_tokens=33,
        cache_creation_input_tokens=44,
    )


async def test_max_tokens_stops_and_never_runs_a_cut_off_tool_call(cassette: Path) -> None:
    model = StubModel(
        reply(
            text_block("I will look it up"),
            {"type": "tool_use", "id": "t", "name": "read_article", "input": {"law_id": "BO"}},
            stop="max_tokens",
        )
    )

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "max_tokens"
    assert transcript.tool_calls == []
    assert transcript.final_text == "I will look it up"
    assert transcript.error is None


async def test_a_refusal_ends_the_run_and_keeps_the_category(cassette: Path) -> None:
    model = StubModel(reply(text_block("No."), stop="refusal", detail="cyber"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "refusal:cyber"
    assert len(model.requests) == 1


async def test_pause_turn_resumes_with_the_content_and_no_user_message(cassette: Path) -> None:
    paused = reply(text_block("working"), stop="pause_turn")
    model = StubModel(paused, final("5"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    resumed = model.requests[1]["messages"]
    assert [m["role"] for m in resumed] == ["user", "assistant"]
    assert strip_cache(resumed[1]["content"]) == paused.content
    assert transcript.stopped_reason == "end_turn"
    assert transcript.turns == 2


async def test_pause_turn_counts_against_max_turns(cassette: Path) -> None:
    model = StubModel(reply(text_block("again"), stop="pause_turn"))

    transcript = await run_question(
        question(),
        settings=settings(max_turns=4),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "max_turns"
    assert transcript.turns == 4


@pytest.mark.parametrize(
    ("stop", "expected"),
    [
        ("stop_sequence", "stop_sequence"),
        ("model_context_window_exceeded", "model_context_window_exceeded"),
        ("something_new", "something_new"),
        (None, "no_stop_reason"),
    ],
)
async def test_other_stop_reasons_end_the_run_under_their_own_name(
    cassette: Path, stop: str | None, expected: str
) -> None:
    model = StubModel(reply(text_block("x"), stop=stop))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == expected
    assert len(model.requests) == 1


async def test_a_tool_use_stop_without_a_tool_block_ends_the_run(cassette: Path) -> None:
    model = StubModel(reply(text_block("hm"), stop="tool_use"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "tool_use_without_blocks"


async def test_an_api_exception_is_recorded_not_raised(cassette: Path) -> None:
    model = StubModel(tool_turn("t1", "no_such_tool", {}), RuntimeError("overloaded"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.error == "RuntimeError: overloaded"
    assert transcript.stopped_reason == "error"
    assert len(transcript.tool_calls) == 1
    assert transcript.turns == 1


async def test_a_run_cancelled_from_outside_is_not_swallowed(cassette: Path) -> None:
    async def hang() -> Any:
        await asyncio.sleep(60)

    task = asyncio.create_task(
        run_question(
            question(),
            settings=settings(),
            repeat=0,
            model_client=StubModel(hang),
            session_factory=open_replay_session(cassette),
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_call_that_needs_an_unrecorded_request_is_listed_as_a_replay_miss(
    cassette: Path,
) -> None:
    other = {"law_id": "BOE-A-1999-1", "article": "1", "as_of": "2020-01-01"}
    model = StubModel(tool_turn("t1", "read_article", other), final("1"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.tool_calls[0].is_error is True
    assert transcript.replay_misses != []
    assert all(miss.startswith("GET ") for miss in transcript.replay_misses)


# Arms and the system prompt.


async def test_the_current_arm_sends_the_servers_own_instructions_byte_for_byte(
    cassette: Path,
) -> None:
    instructions, _ = await server_facts(cassette)
    assert instructions
    model = StubModel(final("1"))

    await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    system = model.requests[0]["system"]
    assert len(system) == 1
    assert system[0]["text"] == build_system_text(instructions, "boe-insights")
    assert system[0]["text"].startswith(FRAME)
    assert instructions in system[0]["text"]


async def test_a_file_arm_replaces_the_servers_instructions(cassette: Path, tmp_path: Path) -> None:
    arms = tmp_path / "arms"
    arms.mkdir()
    (arms / "mine.txt").write_text("Only this.\n", encoding="utf-8")
    instructions, _ = await server_facts(cassette)
    assert instructions
    model = StubModel(final("1"))

    transcript = await run_question(
        question(),
        settings=RunSettings(model=MODEL, arm="mine", arms_dir=arms),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    text = model.requests[0]["system"][0]["text"]
    assert text == build_system_text("Only this.", "boe-insights")
    assert instructions not in text
    assert transcript.arm == "mine"


async def test_the_none_arm_sends_no_instructions(cassette: Path) -> None:
    instructions, _ = await server_facts(cassette)
    assert instructions
    model = StubModel(final("1"))

    await run_question(
        question(),
        settings=RunSettings(model=MODEL, arm="none"),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    text = model.requests[0]["system"][0]["text"]
    assert "boe-insights" not in text
    assert "Basado en datos" not in text
    assert instructions[:40] not in text


async def test_an_unknown_arm_is_an_error_for_the_caller_not_a_recorded_failure(
    cassette: Path,
) -> None:
    from evals.prompt import ArmError

    with pytest.raises(ArmError):
        await run_question(
            question(),
            settings=RunSettings(model=MODEL, arm="no-such-arm"),
            repeat=0,
            model_client=StubModel(final("1")),
            session_factory=open_replay_session(cassette),
        )


async def test_the_tool_definitions_are_the_servers_names_descriptions_and_schemas(
    cassette: Path,
) -> None:
    _, tools = await server_facts(cassette)
    model = StubModel(final("1"))

    await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    sent = model.requests[0]["tools"]
    assert [t["name"] for t in sent] == [t.name for t in tools]
    assert [t.get("description") for t in sent] == [t.description for t in tools]
    assert [t["input_schema"] for t in sent] == [t.input_schema for t in tools]
    assert len(sent) > 10


async def test_only_the_system_block_and_the_last_tool_carry_a_cache_breakpoint(
    cassette: Path,
) -> None:
    model = StubModel(tool_turn("t1", "no_such_tool", {}), final("1"))

    await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    for request in model.requests:
        marked = [t["name"] for t in request["tools"] if "cache_control" in t]
        assert marked == [request["tools"][-1]["name"]]
        assert request["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert model.requests[0]["tools"] == model.requests[1]["tools"]
    assert model.requests[0]["system"] == model.requests[1]["system"]


async def test_the_last_message_block_of_every_request_carries_the_only_message_breakpoint(
    cassette: Path,
) -> None:
    # System + tools + one on the conversation is three of the four breakpoints the API allows;
    # earlier ones must not pile up as the conversation grows (a fifth would be a 400).
    model = StubModel(
        tool_turn("t1", "no_such_tool", {}),
        tool_turn("t2", "no_such_tool", {}),
        final("1"),
    )

    await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    for request in model.requests:
        messages = request["messages"]
        assert breakpoints(messages) == [(len(messages) - 1, len(messages[-1]["content"]) - 1)]
    assert [len(r["messages"]) for r in model.requests] == [1, 3, 5]


async def test_no_breakpoint_goes_on_a_thinking_block(cassette: Path) -> None:
    # The docs: cache_control cannot be put directly on a thinking block.
    paused = reply({"type": "thinking", "thinking": "", "signature": "s"}, stop="pause_turn")
    model = StubModel(paused, final("1"))

    await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert breakpoints(model.requests[1]["messages"]) == []


async def test_the_request_carries_the_model_and_max_tokens(cassette: Path) -> None:
    model = StubModel(final("1"))

    await run_question(
        question(text="Which law?"),
        settings=settings(max_tokens=1234),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    request = model.requests[0]
    assert (request["model"], request["max_tokens"]) == (MODEL, 1234)
    assert strip_cache(request["messages"]) == [
        {"role": "user", "content": [{"type": "text", "text": "Which law?"}]}
    ]


def test_the_modules_that_grade_and_replay_import_without_the_anthropic_package() -> None:
    code = (
        "import sys; sys.modules['anthropic'] = None\n"
        "import evals.questions, evals.transcript, evals.graders, evals.report, evals.replay\n"
        "import evals.prices, evals.prompt, evals.runner, evals.run\n"
    )

    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)

    assert done.returncode == 0, done.stderr


# Isolation between questions.


async def test_a_saved_search_of_one_question_is_absent_in_the_next(cassette: Path) -> None:
    # The first question saves and lists; the second only lists.
    first_model = StubModel(
        tool_turn("s", "save_search", {"name": "mine", "law_id": LEY_40}),
        tool_turn("l", "list_saved_searches", {}),
        final("1"),
    )
    second_model = StubModel(tool_turn("l", "list_saved_searches", {}), final("1"))
    factory = open_replay_session(cassette)

    kwargs: dict[str, Any] = {"settings": settings(), "repeat": 0, "session_factory": factory}
    one = await run_question(question("q-one"), model_client=first_model, **kwargs)
    two = await run_question(question("q-two"), model_client=second_model, **kwargs)

    assert one.tool_calls[0].is_error is False, one.tool_calls[0].result_text
    assert "mine" in one.tool_calls[1].result_text
    assert "mine" not in two.tool_calls[0].result_text


async def test_a_replay_session_never_uses_the_on_disk_store(
    cassette: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The store's answers are not in the cassette, and a replay must not read or write the
    # user's store, so the session's server is built with the store off.
    import evals.runner

    stores: list[Any] = []

    def spy(**kwargs: Any) -> Any:
        stores.append(kwargs.get("data_store"))
        return create_server(**kwargs)

    monkeypatch.setattr(evals.runner, "create_server", spy)

    async with open_replay_session(cassette)():
        pass

    assert len(stores) == 1 and isinstance(stores[0], NullStore)


# Cases that run with the store on.


@pytest.fixture
def gazette_cassette(tmp_path: Path, load_fixture: Loader) -> Path:
    """A cassette of the 61 daily summaries of September and October 1960 (see ``support``)."""
    directory = tmp_path / "gazette"
    write_gazette_cassette(directory, load_fixture)
    return directory


def spy_on_data_stores(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record the ``data_store`` of every server the runner builds from now on."""
    import evals.runner

    stores: list[Any] = []

    def spy(**kwargs: Any) -> Any:
        stores.append(kwargs.get("data_store"))
        return create_server(**kwargs)

    monkeypatch.setattr(evals.runner, "create_server", spy)
    return stores


def long_scan() -> dict[str, Any]:
    """The arguments of a scan over all 61 days of the gazette cassette."""
    return {
        "words": "Elecciones Sindicales",
        "from_date": GAZETTE_FIRST.isoformat(),
        "to_date": GAZETTE_LAST.isoformat(),
    }


async def test_a_store_session_uses_a_duckdb_store_in_its_own_temporary_directory(
    cassette: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")  # a real store session
    stores = spy_on_data_stores(monkeypatch)
    factory = open_replay_session(cassette)
    directories: list[Path] = []

    for _ in range(2):
        async with factory(store=True) as session:
            assert session.store_on is True
            store = stores[-1]
            assert isinstance(store, DuckDBStore)
            directories.append(store.path.parent)
            assert store.path.parent.is_dir()

    first, second = directories
    assert first != second
    # Removed afterwards, and never the user's store directory.
    assert not first.exists() and not second.exists()
    # The user's store path is only computed, never resolved: resolving would touch it on disk.
    user_store = Settings().store_dir
    for directory in directories:
        assert directory.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
        assert not directory.is_relative_to(user_store)
        assert not directory.resolve().is_relative_to(user_store)


async def test_a_session_without_the_store_flag_keeps_the_store_off(
    cassette: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = spy_on_data_stores(monkeypatch)

    async with open_replay_session(cassette)(store=False) as session:
        assert session.store_on is False

    assert len(stores) == 1 and isinstance(stores[0], NullStore)


async def test_the_tools_and_instructions_are_the_same_with_the_store_on_and_off(
    cassette: Path,
) -> None:
    pytest.importorskip("duckdb")  # a real store session
    # The plan hashes the arm text from a session with the store off; a store case must be shown
    # exactly the same instructions and tools, or run.json would describe it wrongly.
    factory = open_replay_session(cassette)
    async with factory() as off:
        off_facts = (off.instructions, off.server_name, await off.server.list_tools())
    async with factory(store=True) as on:
        on_facts = (on.instructions, on.server_name, await on.server.list_tools())

    assert on_facts == off_facts


async def test_a_long_scan_continues_with_the_store_on_until_complete(
    gazette_cassette: Path,
) -> None:
    pytest.importorskip("duckdb")  # a real store session
    async with open_replay_session(gazette_cassette)(store=True) as session:
        first = json.loads(
            (await session.server.call_tool("scan_gazette", long_scan())).content[0].text
        )
        second = json.loads(
            (await session.server.call_tool("scan_gazette", long_scan())).content[0].text
        )
        misses = session.misses()

    # Newest day first: the first call reads October back to 1 October (31 requests), the
    # second reads September, whose first day holds the one match.
    assert (first["complete"], first["days_scanned"], first["matched"]) == (False, 31, 0)
    assert (second["complete"], second["days_scanned"], second["matched"]) == (True, 61, 1)
    assert second["items"][0]["identifier"] == "BOE-A-1960-12752"
    assert misses == []


async def test_a_long_scan_is_refused_with_the_store_off(gazette_cassette: Path) -> None:
    async with open_replay_session(gazette_cassette)() as session:
        result = await session.server.call_tool("scan_gazette", long_scan(), raise_on_error=False)
        text = "\n".join(b.text for b in result.content if isinstance(b, TextContent))
        halves = [
            await session.server.call_tool(
                "scan_gazette",
                {"words": "Elecciones Sindicales", "from_date": start, "to_date": end},
            )
            for start, end in (("1960-10-01", "1960-10-31"), ("1960-09-01", "1960-09-30"))
        ]

    assert result.is_error
    assert "the range may not exceed 31 days (366 with the store on" in text
    october, september = (json.loads(half.content[0].text) for half in halves)
    assert (october["complete"], october["matched"]) == (True, 0)
    assert (september["complete"], september["matched"]) == (True, 1)


async def test_a_store_case_asks_the_factory_for_the_store_and_others_do_not(
    cassette: Path,
) -> None:
    asked: list[bool] = []
    real = open_replay_session(cassette)

    @asynccontextmanager
    async def factory(*, store: bool = False) -> AsyncIterator[Session]:
        asked.append(store)
        # Store off underneath, whatever was asked: this test is about what the runner asks the
        # factory, so it must not need duckdb. The session only reports the store as on.
        async with real(store=False) as session:
            yield dataclasses.replace(session, store_on=store)

    for case in (question("q-off"), question("q-on", store=True)):
        transcript = await run_question(
            case,
            settings=settings(),
            repeat=0,
            model_client=StubModel(final("42")),
            session_factory=factory,
        )
        assert transcript.error is None

    assert asked == [False, True]


async def test_without_duckdb_a_store_case_fails_with_a_clear_message_and_calls_no_model(
    cassette: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import evals.runner

    monkeypatch.setattr(evals.runner, "duckdb_installed", lambda: False)
    model = StubModel(final("42"))

    with pytest.raises(StoreUnavailable, match="duckdb"):
        async with open_replay_session(cassette)(store=True):
            pass
    transcript = await run_question(
        question(store=True),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "error"
    assert transcript.error is not None and "duckdb" in transcript.error
    assert model.requests == []


async def test_a_store_that_switches_itself_off_fails_the_case_instead_of_running_without_it(
    cassette: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import evals.runner

    # Pretend duckdb is installed so the store itself, not the missing package, is what fails.
    monkeypatch.setattr(evals.runner, "duckdb_installed", lambda: True)
    monkeypatch.setattr(evals.runner, "DuckDBStore", lambda directory: NullStore())

    with pytest.raises(StoreUnavailable, match="off"):
        async with open_replay_session(cassette)(store=True):
            pass


async def test_a_factory_that_ignores_the_store_flag_fails_a_store_case(cassette: Path) -> None:
    real = open_replay_session(cassette)

    @asynccontextmanager
    async def deaf(*, store: bool = False) -> AsyncIterator[Session]:
        async with real() as session:
            yield session

    model = StubModel(final("42"))
    transcript = await run_question(
        question(store=True),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=deaf,
    )

    assert transcript.stopped_reason == "error"
    assert transcript.error is not None and "store" in transcript.error
    assert model.requests == []


# The suite.


def usage_costing(dollars: float) -> Usage:
    """Output usage that the haiku price turns into about ``dollars`` (0.50 per million)."""
    return Usage(output_tokens=int(dollars / 0.50 * 1_000_000))


async def test_the_budget_stops_new_questions_and_lists_the_rest_as_not_run(
    cassette: Path,
) -> None:
    questions = [question(f"q-{i}") for i in range(4)]
    model = StubModel(final("1", usage=usage_costing(0.30)))

    result = await run_suite(
        questions,
        settings=settings(),
        model_client=model,
        session_factory=open_replay_session(cassette),
        concurrency=1,
        max_usd=0.50,
    )

    assert [t.question_id for t in result.transcripts] == ["q-0", "q-1"]
    assert result.not_run == [("q-2", 0), ("q-3", 0)]
    assert result.budget_exhausted is True
    assert result.cost_usd == pytest.approx(0.60)
    assert len(model.requests) == 2


async def test_a_suite_within_budget_runs_everything(cassette: Path) -> None:
    result = await run_suite(
        [question("a"), question("b")],
        settings=settings(),
        model_client=StubModel(final("1")),
        session_factory=open_replay_session(cassette),
        max_usd=1.0,
    )

    assert len(result.transcripts) == 2
    assert result.not_run == []
    assert result.budget_exhausted is False


async def test_the_budget_counts_runs_still_in_flight(cassette: Path) -> None:
    # Two slots: the second question starts while the first is still answering. Its cost is
    # added the moment the response arrives, so the third question sees the spend of both.
    questions = [question(f"q-{i}") for i in range(3)]
    model = StubModel(final("1", usage=usage_costing(0.30)))

    result = await run_suite(
        questions,
        settings=settings(),
        model_client=model,
        session_factory=open_replay_session(cassette),
        concurrency=2,
        max_usd=0.50,
    )

    assert result.not_run == [("q-2", 0)]


async def test_repeats_run_each_question_that_many_times(cassette: Path) -> None:
    result = await run_suite(
        [question("a"), question("b")],
        settings=settings(),
        model_client=StubModel(final("1")),
        session_factory=open_replay_session(cassette),
        repeats=3,
    )

    assert [(t.question_id, t.repeat) for t in result.transcripts] == [
        ("a", 0),
        ("a", 1),
        ("a", 2),
        ("b", 0),
        ("b", 1),
        ("b", 2),
    ]


async def test_an_api_error_in_one_run_does_not_stop_the_suite(cassette: Path) -> None:
    model = StubModel(RuntimeError("boom"), final("1"))

    result = await run_suite(
        [question("a"), question("b")],
        settings=settings(),
        model_client=model,
        session_factory=open_replay_session(cassette),
        concurrency=1,
    )

    assert [t.error for t in result.transcripts] == ["RuntimeError: boom", None]
    assert result.not_run == []


async def test_at_most_the_given_number_of_questions_run_at_once(cassette: Path) -> None:
    running = 0
    peak = 0

    async def slow() -> Any:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return final("1")

    result = await run_suite(
        [question(f"q-{i}") for i in range(6)],
        settings=settings(),
        model_client=StubModel(slow),
        session_factory=open_replay_session(cassette),
        concurrency=2,
    )

    assert len(result.transcripts) == 6
    assert peak == 2


async def test_each_finished_transcript_is_reported_as_it_completes(cassette: Path) -> None:
    seen: list[str] = []

    await run_suite(
        [question("a"), question("b")],
        settings=settings(),
        model_client=StubModel(final("1")),
        session_factory=open_replay_session(cassette),
        concurrency=1,
        on_transcript=lambda t: seen.append(t.question_id),
    )

    assert seen == ["a", "b"]


async def test_a_model_without_a_price_cannot_run_a_suite(cassette: Path) -> None:
    with pytest.raises(ValueError, match="no price"):
        await run_suite(
            [question()],
            settings=RunSettings(model="claude-unknown", arm="current"),
            model_client=StubModel(final("1")),
            session_factory=open_replay_session(cassette),
        )


def test_the_cost_meter_prices_each_response_on_its_own() -> None:
    meter = CostMeter(MODEL)

    meter.add(Usage(output_tokens=1_000_000))  # 0.50 at the normal tier
    meter.add(Usage(input_tokens=200_000))  # a prompt over 100k: the whole request is long tier

    assert meter.spent == pytest.approx(0.50 + 200_000 * 0.50 / 1_000_000)


async def test_the_default_session_is_fresh_every_time(cassette: Path) -> None:
    factory: Callable[..., Any] = open_replay_session(cassette)

    async with factory() as first, factory() as second:
        assert first.server is not second.server
        assert first.instructions == second.instructions


def without_timestamp(text: str) -> dict[str, Any]:
    """A tool result parsed from its text, minus the assembly time, which differs per call."""
    document = json.loads(text)
    document["provenance"].pop("generated_at", None)
    return document


async def test_the_recorded_result_text_is_what_the_server_itself_returned(cassette: Path) -> None:
    async with (
        build_replay_client(cassette) as boe,
        Client(create_server(client=boe)) as mcp,
    ):
        direct = await mcp.call_tool("read_article", READ_ARTICLE)
    expected = "\n".join(b.text for b in direct.content if isinstance(b, TextContent))
    model = StubModel(tool_turn("t1", "read_article", READ_ARTICLE), final("42"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    recorded = transcript.tool_calls[0].result_text
    assert without_timestamp(recorded) == without_timestamp(expected)


# The clock of a replay is the cassette's date.


def set_recorded_on(cassette: Path, day: str) -> None:
    """Rewrite the cassette's one date, as if it had been recorded on ``day``."""
    path = cassette / "cassette.json"
    index = json.loads(path.read_text("utf-8"))
    index["recorded_on"] = day
    path.write_text(json.dumps(index), encoding="utf-8")


async def overview_text(cassette: Path) -> str:
    """The result text of ``get_law_overview`` for one question run."""
    model = StubModel(tool_turn("t1", "get_law_overview", {"law_id": LEY_40}), final("1"))
    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )
    assert transcript.tool_calls[0].is_error is False
    return transcript.tool_calls[0].result_text


async def test_generated_at_is_the_cassette_date_and_identical_between_runs(
    cassette: Path,
) -> None:
    set_recorded_on(cassette, "2020-06-15")

    first = await overview_text(cassette)
    second = await overview_text(cassette)

    assert json.loads(first)["provenance"]["generated_at"].startswith("2020-06-15T12:00:00")
    assert first == second


async def test_a_default_date_tool_call_asks_for_the_cassette_date_and_not_for_today(
    cassette: Path,
) -> None:
    set_recorded_on(cassette, "2020-06-15")
    model = StubModel(tool_turn("t1", "get_daily_summary", {}), final("1"))

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    # Nothing is recorded for that day, so it misses; the point is which day it asked for.
    assert transcript.replay_misses != []
    assert all("20200615" in miss or "2020-06-15" in miss for miss in transcript.replay_misses), (
        transcript.replay_misses
    )


async def test_the_real_clock_is_back_after_the_session_and_overlapping_sessions_share_it(
    cassette: Path,
) -> None:
    from boe_insights_mcp import clock

    set_recorded_on(cassette, "2020-06-15")
    factory = open_replay_session(cassette)

    async with factory(), factory():
        assert clock.utc_now().year == 2020
    assert clock.utc_now().year >= 2026


async def test_a_cassette_without_a_date_leaves_the_real_clock_alone(tmp_path: Path) -> None:
    from boe_insights_mcp import clock

    async with open_replay_session(tmp_path / "empty")():
        assert clock.utc_now().year >= 2026


# What the graders read: every text block, and only what the model wrote.


async def test_the_text_blocks_of_a_response_are_joined_with_a_newline(cassette: Path) -> None:
    model = StubModel(
        reply(
            text_block("Basado en datos de la AEBOE (https://www.boe.es)."),
            text_block("ANSWER: 20"),
        )
    )

    transcript = await run_question(
        question(expected="20"),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.final_text == "Basado en datos de la AEBOE (https://www.boe.es).\nANSWER: 20"
    assert transcript.answer_line() == "20"


async def test_assistant_text_has_the_text_of_every_turn_and_final_text_only_the_last(
    cassette: Path,
) -> None:
    model = StubModel(
        reply(
            text_block("first a"),
            text_block("first b"),
            use_block("t1", "no_such_tool", {}),
            stop="tool_use",
        ),
        reply(use_block("t2", "no_such_tool", {}), stop="tool_use"),  # no text at all
        reply(text_block("last"), text_block("ANSWER: 1")),
    )

    transcript = await run_question(
        question(),
        settings=settings(),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.assistant_text == "first a\nfirst b\nlast\nANSWER: 1"
    assert transcript.final_text == "last\nANSWER: 1"


# Spending: every request is checked, not only the ones after a tool call.


async def test_the_token_ceiling_also_stops_a_paused_conversation_before_the_next_request(
    cassette: Path,
) -> None:
    big = Usage(input_tokens=800, output_tokens=500)
    model = StubModel(reply(text_block("again"), stop="pause_turn", usage=big), final("1"))

    transcript = await run_question(
        question(),
        settings=settings(max_question_tokens=1200),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
    )

    assert transcript.stopped_reason == "token_ceiling"
    assert len(model.requests) == 1


async def test_the_running_budget_is_checked_before_every_request_of_a_question(
    cassette: Path,
) -> None:
    meter = CostMeter(MODEL)
    model = StubModel(tool_turn("t", "no_such_tool", {}, usage=usage_costing(0.30)))

    transcript = await run_question(
        question(),
        settings=settings(max_question_tokens=10_000_000),
        repeat=0,
        model_client=model,
        session_factory=open_replay_session(cassette),
        meter=meter,
        max_usd=0.50,
    )

    # 0.30 is under the budget, 0.60 is over it: the third request is never sent.
    assert transcript.stopped_reason == "budget"
    assert len(model.requests) == 2
    assert transcript.error is None


async def test_a_budget_stop_inside_a_question_marks_the_suite_as_stopped_by_the_budget(
    cassette: Path,
) -> None:
    model = StubModel(tool_turn("t", "no_such_tool", {}, usage=usage_costing(0.30)))

    result = await run_suite(
        [question("a"), question("b")],
        settings=settings(max_question_tokens=10_000_000),
        model_client=model,
        session_factory=open_replay_session(cassette),
        concurrency=1,
        max_usd=0.50,
    )

    assert result.budget_exhausted is True
    assert [t.stopped_reason for t in result.transcripts] == ["budget"]
    assert result.not_run == [("b", 0)]


# The circuit breaker: a deterministic API error must not be paid once per question.


async def test_consecutive_api_errors_stop_the_suite(cassette: Path) -> None:
    model = StubModel(RuntimeError("400"))

    result = await run_suite(
        [question(f"q-{i}") for i in range(6)],
        settings=settings(),
        model_client=model,
        session_factory=open_replay_session(cassette),
        concurrency=1,
    )

    assert [t.question_id for t in result.transcripts] == ["q-0", "q-1", "q-2"]
    assert result.circuit_broken is True
    assert result.budget_exhausted is False
    assert result.not_run == [("q-3", 0), ("q-4", 0), ("q-5", 0)]
    assert len(model.requests) == 3


async def test_a_success_resets_the_count_of_consecutive_errors(cassette: Path) -> None:
    boom = RuntimeError("500")
    model = StubModel(boom, boom, final("1"), boom, boom, final("1"))

    result = await run_suite(
        [question(f"q-{i}") for i in range(6)],
        settings=settings(),
        model_client=model,
        session_factory=open_replay_session(cassette),
        concurrency=1,
    )

    assert len(result.transcripts) == 6
    assert result.circuit_broken is False


async def test_the_breaker_limit_can_be_changed(cassette: Path) -> None:
    result = await run_suite(
        [question(f"q-{i}") for i in range(4)],
        settings=settings(),
        model_client=StubModel(RuntimeError("400")),
        session_factory=open_replay_session(cassette),
        concurrency=1,
        max_consecutive_errors=1,
    )

    assert len(result.transcripts) == 1
    assert result.circuit_broken is True


def test_max_tokens_above_what_the_sdk_sends_without_streaming_is_refused() -> None:
    assert RunSettings(model=MODEL, arm="current", max_tokens=21_333).max_tokens == 21_333
    with pytest.raises(ValueError, match=r"21,333"):
        RunSettings(model=MODEL, arm="current", max_tokens=21_334)
    with pytest.raises(ValueError):
        RunSettings(model=MODEL, arm="current", max_tokens=0)


# Isolation of the replay: one transport per session.


async def test_the_misses_of_one_question_do_not_appear_in_the_next_questions_transcript(
    cassette: Path,
) -> None:
    unrecorded = {"law_id": "BOE-A-1999-1", "article": "1", "as_of": "2020-01-01"}
    factory = open_replay_session(cassette)
    kwargs: dict[str, Any] = {"settings": settings(), "repeat": 0, "session_factory": factory}

    one = await run_question(
        question("q-one"),
        model_client=StubModel(tool_turn("t", "read_article", unrecorded), final("1")),
        **kwargs,
    )
    two = await run_question(question("q-two"), model_client=StubModel(final("1")), **kwargs)

    assert one.replay_misses != []
    assert two.replay_misses == []
