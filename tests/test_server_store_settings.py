"""Tests of the ``store_settings`` tool and of where it exists.

The tool exists only on a local (stdio) server that builds its own store from settings. Over
HTTP, open or signed in, it is neither listed nor callable, the instructions do not name it, and
the preference file is neither read nor written: there the operator's ``BOE_INSIGHTS_STORE``
decides. Those gating tests build the servers the same way in every mode, from settings and
without an injected client, so that the transport is the only difference. Behaviour tests run the
tool through an in-memory MCP client on a server built from settings, with HTTP mocked by respx;
the ones that need ``duckdb`` skip without it. Every directory is under ``tmp_path``.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import respx
from fastmcp import Client, Context, FastMCP
from fastmcp.exceptions import ToolError

from boe_insights_mcp import launch, server, storechoice
from boe_insights_mcp.server import _lifespan, create_server  # pyright: ignore[reportPrivateUsage]
from boe_insights_mcp.settings import Settings
from boe_insights_mcp.store import NullStore, duckdb_installed
from boe_insights_mcp.storechoice import CHOICE_FILE_NAME, StoreSwitch, read_remembered, remember
from boe_insights_mcp.storework import StoreHolder
from evals.replay import frozen_clock

from . import auth_support as auth

TOOL = "store_settings"
INSTALL = 'pip install "boe-insights-mcp[duckdb]"'
# The lifespan never looks at the server it is given.
NO_SERVER = cast(FastMCP[Any], None)

not_as_root = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for this user",
)


@pytest.fixture
def no_duckdb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import duckdb`` fail in this process, as on an install without the extra."""
    monkeypatch.setitem(sys.modules, "duckdb", None)


@pytest.fixture
def store_dir(tmp_path: Path) -> Path:
    """The store directory of the servers in a test (not created)."""
    return tmp_path / "store"


def local_settings(store_dir: Path, **changes: Any) -> Settings:
    """A local (stdio) server's settings: memory cache, the store in ``store_dir``."""
    return Settings(cache_backend="memory", store_dir=store_dir, min_interval=0, **changes)


def http_settings(store_dir: Path, **changes: Any) -> Settings:
    """The same settings served over HTTP."""
    return local_settings(store_dir, transport="http", **changes)


async def structured(client: Client[Any], tool: str, **arguments: Any) -> dict[str, Any]:
    """Call ``tool`` and return its structured result."""
    result = await client.call_tool(tool, arguments)
    assert isinstance(result.structured_content, dict)
    return result.structured_content


# --- where the tool exists ------------------------------------------------------------------------


async def test_a_local_server_lists_the_tool_and_names_it_in_the_instructions(
    store_dir: Path,
) -> None:
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        instructions = client.instructions or ""

    assert TOOL in tools
    assert TOOL in instructions
    annotations = tools[TOOL].annotations
    assert annotations is not None
    assert annotations.read_only_hint is False
    # It can delete stored gazette days (after a preview, with ``confirm``).
    assert annotations.destructive_hint is True
    assert annotations.idempotent_hint is True
    assert annotations.open_world_hint is False
    assert tools[TOOL].title == "Show, switch or trim the local store"


async def test_the_tool_takes_a_cut_off_date_and_a_confirm_flag(store_dir: Path) -> None:
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        tool = {tool.name: tool for tool in await client.list_tools()}[TOOL]

    properties = tool.input_schema["properties"]
    assert set(properties) == {"switch", "delete_gazette_read_before", "confirm"}
    cut_off = properties["delete_gazette_read_before"]
    assert {"type": "string", "format": "date"} in cut_off["anyOf"]
    assert properties["confirm"]["type"] == "boolean"
    assert properties["confirm"]["default"] is False
    assert tool.input_schema.get("required", []) == []
    description = " ".join((tool.description or "").split())
    assert "only when the user asks" in description
    assert "confirm" in description


async def test_the_instruction_sentence_is_the_only_difference_between_the_modes(
    store_dir: Path,
) -> None:
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        local = client.instructions or ""
    # A server that does not build its own store (tests, evals) is local but has no tool.
    async with Client(create_server(client=cast(Any, object()))) as client:
        without = client.instructions or ""

    start = local.index("store_settings")
    end = local.index(". ", start) + 2
    assert local[:start] + local[end:] == without
    assert local[start:end].count(".") == 1  # one short sentence


async def test_an_open_http_server_neither_lists_nor_runs_the_tool(store_dir: Path) -> None:
    async with Client(create_server(settings=http_settings(store_dir))) as client:
        names = {tool.name for tool in await client.list_tools()}
        instructions = client.instructions or ""
        # Valid arguments, so the only reason left to refuse is that the tool is not there.
        with pytest.raises(ToolError, match="Unknown tool"):
            await client.call_tool(TOOL, {"switch": "off"})

    assert TOOL not in names
    assert "get_law_overview" in names  # the server itself works
    assert TOOL not in instructions
    assert not store_dir.exists()


async def test_over_real_http_without_a_token_the_tool_does_not_exist(store_dir: Path) -> None:
    settings = http_settings(store_dir)
    built = create_server(settings=settings)

    async with auth.session(built, settings) as client:
        names = {tool.name for tool in await client.list_tools()}
        with pytest.raises(ToolError, match="Unknown tool"):
            await client.call_tool(TOOL, {"switch": "on"})

    assert TOOL not in names
    assert not store_dir.exists()


async def test_a_signed_in_allowed_user_neither_sees_nor_runs_the_tool(store_dir: Path) -> None:
    keys = auth.new_keys()
    settings = http_settings(store_dir, allowed_users=("alice",))
    built = create_server(settings=settings, auth=auth.verifier_for(keys))

    async with auth.session(built, settings, auth.token(keys, sub="1001", login="alice")) as client:
        names = {tool.name for tool in await client.list_tools()}
        instructions = client.instructions or ""
        # Behind the allow-list middleware a missing tool and a forbidden one get one answer;
        # it is the same answer a name that never existed gets.
        with pytest.raises(ToolError) as refused:
            await client.call_tool(TOOL, {"switch": "off"})
        with pytest.raises(ToolError) as unknown:
            await client.call_tool("no_such_tool", {})
        listed = {
            "resources": [str(r.uri) for r in await client.list_resources()],
            "templates": [t.uri_template for t in await client.list_resource_templates()],
            "prompts": [p.name for p in await client.list_prompts()],
        }

    assert "save_search" in names  # the token works: this user sees the signed-in tools
    assert TOOL not in names
    assert "not found" in str(refused.value)
    assert str(refused.value) == str(unknown.value).replace("no_such_tool", TOOL)
    assert TOOL not in instructions
    # No resource or prompt reads or changes the store either.
    assert not any("store" in entry.lower() for entries in listed.values() for entry in entries)
    assert not store_dir.exists()


@pytest.mark.parametrize(("argv", "present"), [([], True), (["--transport", "http"], False)])
async def test_the_launcher_path_decides_by_the_final_transport(
    store_dir: Path, argv: list[str], present: bool
) -> None:
    # The production path: the flag overrides the environment before the server is built.
    env = {"BOE_INSIGHTS_CACHE": "memory", "BOE_INSIGHTS_STORE_DIR": str(store_dir)}
    settings = launch.resolve_settings(argv, env)

    async with Client(server._build(settings)) as client:  # pyright: ignore[reportPrivateUsage]
        names = {tool.name for tool in await client.list_tools()}

    assert (TOOL in names) is present


async def test_a_local_server_served_over_http_anyway_refuses_and_touches_nothing(
    store_dir: Path,
) -> None:
    # What ``fastmcp run module:create_server`` over HTTP would do: built as local (so the tool
    # is listed), yet every request arrives over HTTP. The transport has the last word.
    settings = local_settings(store_dir)
    built = create_server(settings=settings)

    async with auth.session(built, http_settings(store_dir)) as client:
        names = {tool.name for tool in await client.list_tools()}
        with pytest.raises(ToolError, match="unavailable") as refused:
            await client.call_tool(TOOL, {"switch": "off"})
        with pytest.raises(ToolError, match="unavailable"):
            await client.call_tool(TOOL, {})
        # The deletion too, and before its arguments are even checked.
        for arguments in (
            {"delete_gazette_read_before": "2099-01-01", "confirm": True},
            {"delete_gazette_read_before": "2099-01-01"},
            {"confirm": True},
        ):
            with pytest.raises(ToolError, match="unavailable"):
                await client.call_tool(TOOL, arguments)

    # Not listed over HTTP either (a listing filter), and refused in the tool body all the same.
    assert TOOL not in names
    assert "save_search" in names  # only this one tool is hidden
    assert "local server" in str(refused.value)
    assert not store_dir.exists()  # nothing remembered, nothing created


async def test_a_local_server_served_over_stateless_http_does_not_list_the_tool(
    store_dir: Path,
) -> None:
    built = create_server(settings=local_settings(store_dir))

    names = await list_over_asgi(built.http_app(path="/mcp", stateless_http=True), "/mcp")

    assert TOOL not in names
    assert "get_law_overview" in names


async def test_a_local_server_served_over_sse_does_not_list_the_tool(store_dir: Path) -> None:
    # An SSE stream never ends inside the in-process transport, so this one binds 127.0.0.1 on a
    # free port, as ``tests/test_request_limits.py`` does. It takes well under a second.
    import asyncio
    import socket

    import uvicorn
    from fastmcp.client.transports import SSETransport

    app = create_server(settings=local_settings(store_dir)).http_app(path="/sse", transport="sse")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    served = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    task = asyncio.create_task(served.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(20):
            while not served.started:
                await asyncio.sleep(0.01)
            async with Client(SSETransport(f"http://127.0.0.1:{port}/sse")) as client:
                names = {tool.name for tool in await client.list_tools()}
                with pytest.raises(ToolError, match="unavailable"):
                    await client.call_tool(TOOL, {"switch": "off"})
    finally:
        served.should_exit = True
        await task

    assert TOOL not in names
    assert "get_law_overview" in names
    assert not store_dir.exists()


async def list_over_asgi(app: Any, path: str) -> set[str]:
    """The tool names a client lists from ``app`` served in process (no socket)."""
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **extra: Any,
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            headers=headers,
            timeout=timeout,
            auth=auth,
            **extra,
        )

    transport = StreamableHttpTransport(f"http://localhost{path}", httpx_client_factory=factory)
    async with app.lifespan(app), Client(transport) as client:
        return {tool.name for tool in await client.list_tools()}


async def test_the_listing_filter_is_absent_where_the_tool_is(store_dir: Path) -> None:
    # The local in-memory client (stdio-like) still sees the tool, filter or not.
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        assert TOOL in {tool.name for tool in await client.list_tools()}


async def test_a_server_with_an_injected_store_has_no_tool(store_dir: Path) -> None:
    # The evals inject their client and a ``NullStore``; nobody may switch a store they own.
    built = create_server(settings=local_settings(store_dir), data_store=NullStore())

    async with Client(built) as client:
        names = {tool.name for tool in await client.list_tools()}

    assert TOOL not in names


@pytest.mark.parametrize(
    "context",
    [
        {"remote": True, "store_switch": "a switch"},
        {"remote": False, "store_switch": None},
    ],
    ids=["remote", "no-switch"],
)
async def test_the_tool_body_refuses_when_the_server_is_remote_or_has_no_switch(
    store_dir: Path, context: dict[str, Any]
) -> None:
    # Defence in depth: even called directly, the tool must not act for a remote server.
    holder = StoreHolder(NullStore())
    switch = StoreSwitch(local_settings(store_dir), holder, remembered=None)
    lifespan_context = {**context, "data_store": holder}
    if lifespan_context["store_switch"] is not None:
        lifespan_context["store_switch"] = switch
    ctx = SimpleNamespace(lifespan_context=lifespan_context)

    with pytest.raises(ToolError, match="only on a local server"):
        await server.store_settings(cast(Any, ctx), switch="off")

    assert not store_dir.exists()
    await holder.aclose()


async def test_the_tool_body_refuses_inside_an_http_request_even_with_a_local_context(
    store_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Independent of the served-over-HTTP test: the body asks the transport itself.
    holder = StoreHolder(NullStore())
    switch = StoreSwitch(local_settings(store_dir), holder, remembered=None)
    ctx = SimpleNamespace(
        lifespan_context={"remote": False, "store_switch": switch, "data_store": holder}
    )
    monkeypatch.setattr(server, "in_http_request", lambda: True)

    with pytest.raises(ToolError, match="only on a local server"):
        await server.store_settings(cast(Any, ctx), switch="off")

    assert isinstance(holder.current, NullStore)
    assert not store_dir.exists()
    await holder.aclose()


async def test_the_tool_body_refuses_a_real_lifespan_that_says_remote(store_dir: Path) -> None:
    # Independent of the stand-in context above: the lifespan's own ``remote`` flag, with a
    # switch present (stdio settings), is enough to refuse.
    lifespan = _lifespan(None, local_settings(store_dir), None, True, None, True)

    async with lifespan(NO_SERVER) as context:
        assert context["store_switch"] is not None  # the premise: only ``remote`` stops it
        with pytest.raises(ToolError, match="only on a local server"):
            await server.store_settings(
                cast(Any, SimpleNamespace(lifespan_context=context)), switch="off"
            )

    assert not store_dir.exists()


# --- servers built without settings, and odd transports -------------------------------------------


def with_switch_probe(built: FastMCP) -> FastMCP:
    """Add a tool that says whether the lifespan provided a store switch."""

    async def probe_store_switch(ctx: Context) -> bool:
        """Whether a store switch is in the lifespan context."""
        return ctx.lifespan_context.get("store_switch") is not None

    built.tool(probe_store_switch)
    return built


async def test_a_server_built_without_arguments_follows_the_transport_in_the_environment(
    store_dir: Path, monkeypatch: pytest.MonkeyPatch, reads: list[Path]
) -> None:
    monkeypatch.setenv("BOE_INSIGHTS_TRANSPORT", "http")
    monkeypatch.setenv("BOE_INSIGHTS_CACHE", "memory")
    monkeypatch.setenv("BOE_INSIGHTS_STORE_DIR", str(store_dir))
    # This is the open HTTP server. A developer's shell may export the sign-in variables to run
    # the real one, and with them ``create_server`` refuses HTTP without a provider (see
    # ``tests/test_login_modes.py``); the two lists go too, because alone they are an error.
    for variable in (
        "BOE_INSIGHTS_GITHUB_CLIENT_ID",
        "BOE_INSIGHTS_GITHUB_CLIENT_SECRET",
        "BOE_INSIGHTS_AUTH_SIGNING_KEY",
        "BOE_INSIGHTS_BASE_URL",
        "BOE_INSIGHTS_ALLOWED_USERS",
        "BOE_INSIGHTS_ALLOWED_REDIRECT_URIS",
    ):
        monkeypatch.delenv(variable, raising=False)

    async with Client(with_switch_probe(create_server())) as client:
        names = {tool.name for tool in await client.list_tools()}
        instructions = client.instructions or ""
        has_switch = (await client.call_tool("probe_store_switch", {})).data

    assert TOOL not in names
    assert TOOL not in instructions
    assert "save_search" not in names  # open HTTP: the saved searches follow the variable too
    assert reads == []
    assert has_switch is False


async def test_a_server_built_without_arguments_is_local_by_default(
    store_dir: Path, monkeypatch: pytest.MonkeyPatch, reads: list[Path]
) -> None:
    monkeypatch.delenv("BOE_INSIGHTS_TRANSPORT", raising=False)
    monkeypatch.setenv("BOE_INSIGHTS_CACHE", "memory")
    monkeypatch.setenv("BOE_INSIGHTS_STORE_DIR", str(store_dir))

    async with Client(with_switch_probe(create_server())) as client:
        names = {tool.name for tool in await client.list_tools()}
        has_switch = (await client.call_tool("probe_store_switch", {})).data

    assert TOOL in names
    assert reads == [store_dir]
    assert has_switch is True


def test_a_server_built_without_arguments_rejects_a_bad_variable_when_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOE_INSIGHTS_TRANSPORT", "carrier-pigeon")
    expected = "BOE_INSIGHTS_TRANSPORT must be 'stdio' or 'http', got 'carrier-pigeon'"

    with pytest.raises(ValueError) as from_env:
        Settings.from_env()
    with pytest.raises(ValueError) as built:
        create_server()

    assert str(built.value) == str(from_env.value) == expected


@pytest.mark.parametrize(
    "transport", ["HTTP", "Http", " http ", "sse", "streamable-http", "Stdio", "", None]
)
async def test_any_transport_but_exactly_stdio_counts_as_remote(
    store_dir: Path, transport: object
) -> None:
    settings = local_settings(store_dir)
    # ``Settings`` normalises the transport or refuses it, so none of these can be given to it;
    # the value is set past that check, because the mode must fail closed for an object that
    # carries one anyway.
    object.__setattr__(settings, "transport", transport)

    async with Client(create_server(settings=settings)) as client:
        names = {tool.name for tool in await client.list_tools()}
        instructions = client.instructions or ""

    assert TOOL not in names
    assert TOOL not in instructions
    assert "save_search" not in names  # remote without sign-in: no saved searches either
    assert not store_dir.exists()


async def test_the_docs_build_lists_the_full_local_server_whatever_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docs_build import reference

    monkeypatch.setenv("BOE_INSIGHTS_TRANSPORT", "http")

    names = {c.name for c in await reference.collect_components_async() if c.kind == "tools"}

    assert {TOOL, "save_search"} <= names


# --- the preference at startup --------------------------------------------------------------------


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Path]]:
    """Record every directory the preference file is read from."""
    seen: list[Path] = []
    real = storechoice.read_remembered

    def recording(directory: Path) -> bool | None:
        seen.append(directory)
        return real(directory)

    monkeypatch.setattr(storechoice, "read_remembered", recording)
    yield seen


async def test_a_local_server_reads_the_preference_at_start(
    store_dir: Path, reads: list[Path]
) -> None:
    async with Client(create_server(settings=local_settings(store_dir))):
        pass

    assert reads == [store_dir]


async def test_an_http_server_never_reads_the_preference(
    store_dir: Path, reads: list[Path]
) -> None:
    async with Client(create_server(settings=http_settings(store_dir))):
        pass

    assert reads == []


async def test_an_http_server_ignores_a_remembered_off(store_dir: Path) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    remember(store_dir, False)
    lifespan = _lifespan(None, http_settings(store_dir), None, True)

    async with lifespan(NO_SERVER) as context:
        assert isinstance(context["data_store"].current, DuckDBStore)
        assert context["store_switch"] is None


async def test_the_lifespan_itself_refuses_a_switch_for_http_settings(
    store_dir: Path, reads: list[Path]
) -> None:
    # Defence in depth below ``_Mode``: even asked for a switch, a lifespan running with HTTP
    # settings neither reads the preference nor provides one.
    remember(store_dir, False)
    lifespan = _lifespan(None, http_settings(store_dir), None, False, None, True)

    async with lifespan(NO_SERVER) as context:
        assert context["store_switch"] is None

    assert reads == []


async def test_a_remembered_off_starts_a_local_server_with_the_store_off(store_dir: Path) -> None:
    remember(store_dir, False)
    lifespan = _lifespan(None, local_settings(store_dir), None, False, None, True)

    async with lifespan(NO_SERVER) as context:
        current = context["data_store"].current
        assert isinstance(current, NullStore)
        assert (await current.status()).reason == "switched off by the remembered choice"
        assert isinstance(context["store_switch"], StoreSwitch)


async def test_an_explicit_off_wins_over_a_remembered_on(store_dir: Path) -> None:
    remember(store_dir, True)
    lifespan = _lifespan(None, local_settings(store_dir, store="off"), None, False, None, True)

    async with lifespan(NO_SERVER) as context:
        current = context["data_store"].current
        assert isinstance(current, NullStore)
        assert (await current.status()).reason == "switched off by BOE_INSIGHTS_STORE=off"


async def test_an_explicit_on_wins_over_a_remembered_off(store_dir: Path) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    remember(store_dir, False)
    lifespan = _lifespan(None, local_settings(store_dir, store="on"), None, False, None, True)

    async with lifespan(NO_SERVER) as context:
        assert isinstance(context["data_store"].current, DuckDBStore)


async def test_a_remembered_on_starts_the_store_when_duckdb_is_installed(store_dir: Path) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp.store import DuckDBStore

    remember(store_dir, True)
    lifespan = _lifespan(None, local_settings(store_dir), None, False, None, True)

    async with lifespan(NO_SERVER) as context:
        assert isinstance(context["data_store"].current, DuckDBStore)
        switch = context["store_switch"]
        result = await storechoice.store_settings(switch, None)
        assert result.reason == "switched on by the remembered choice"


async def test_a_corrupt_preference_starts_as_if_there_were_none(store_dir: Path) -> None:
    store_dir.mkdir()
    (store_dir / CHOICE_FILE_NAME).write_text('{"format": 99, "store": "off"}', encoding="utf-8")

    async with Client(create_server(settings=local_settings(store_dir))) as client:
        result = await structured(client, TOOL)

    assert result["remembered"] is None
    assert result["reason"] in (
        "on because the duckdb extra is installed",
        "the duckdb extra is not installed",
    )


# --- the tool, locally ----------------------------------------------------------------------------


async def test_a_report_only_call_changes_and_creates_nothing(store_dir: Path) -> None:
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        result = await structured(client, TOOL)

    assert result["changed"] is False
    assert result["path"] == str(store_dir / "store.duckdb")
    assert result["environment"] is None
    assert result["remembered"] is None
    assert set(result["provenance"]) >= {"attribution", "source_url", "generated_at"}
    assert not store_dir.exists()


async def test_an_explicit_setting_overrides_the_request_and_says_so(store_dir: Path) -> None:
    settings = local_settings(store_dir, store="off")

    async with Client(create_server(settings=settings)) as client:
        result = await structured(client, TOOL, switch="on")

    assert result["active"] is False
    assert result["changed"] is False
    assert "BOE_INSIGHTS_STORE=off" in result["note"]
    assert not store_dir.exists()


@pytest.mark.usefixtures("no_duckdb")
async def test_on_without_duckdb_explains_how_to_install_it(store_dir: Path) -> None:
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        result = await structured(client, TOOL, switch="on")

    assert result["active"] is False
    assert result["duckdb_installed"] is False
    assert INSTALL in result["note"]
    assert read_remembered(store_dir) is True


@not_as_root
async def test_an_unwritable_directory_still_switches_and_says_it_was_not_remembered(
    store_dir: Path,
) -> None:
    store_dir.mkdir()
    store_dir.chmod(0o500)
    try:
        async with Client(create_server(settings=local_settings(store_dir))) as client:
            result = await structured(client, TOOL, switch="off")
            again = await structured(client, TOOL)
    finally:
        store_dir.chmod(0o700)

    assert result["active"] is False
    # Without the extra the store was off already; with it, this call switched it.
    assert result["changed"] is duckdb_installed()
    assert "could not be remembered" in result["note"]
    assert again["active"] is False  # this server stays switched
    assert read_remembered(store_dir) is None


async def test_switching_takes_effect_for_later_calls_and_persists_across_processes(
    store_dir: Path,
    router: respx.MockRouter,
    json_response: Any,
    load_fixture: Any,
) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp import store as store_module
    from tests.test_store_tools import NOW, PAST, Sample

    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]
    sample = Sample(router, json_response, load_fixture)
    settings = local_settings(store_dir)
    arguments = {"title": "ley", **PAST}

    with frozen_clock(NOW):
        # A first process fills the store (on by default with the extra installed).
        async with Client(create_server(settings=settings)) as client:
            first = await structured(client, "most_amended_laws", **arguments)
        assert sample.total() == 3

        # A second process switches it off: the next call reads nothing from the store.
        async with Client(create_server(settings=settings)) as client:
            off = await structured(client, TOOL, switch="off")
            assert off["laws_with_amendment_data"] is None
            assert await structured(client, "most_amended_laws", **arguments) == first
        assert sample.total() == 6

        # A third process starts off (remembered); switched on, the next call reads the store.
        async with Client(create_server(settings=settings)) as client:
            start = await structured(client, TOOL)
            on = await structured(client, TOOL, switch="on")
            assert await structured(client, "most_amended_laws", **arguments) == first
        assert sample.total() == 6

    assert (off["active"], off["changed"], off["remembered"]) == (False, True, "off")
    assert "nothing was deleted" in off["note"]
    assert (start["active"], start["reason"]) == (False, "switched off by the remembered choice")
    assert (on["active"], on["changed"], on["remembered"]) == (True, True, "on")
    assert on["laws_with_amendment_data"] == 3
    assert on["catalogue_rows"] == 8
    assert on["skipped"] == {
        "reads_skipped": 0,
        "writes_dropped": 0,
        "queue_full": 0,
        "timed_out": 0,
        "failed": 0,
    }
    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]


# --- the gazette days: report and deletion --------------------------------------------------------


async def test_bad_combinations_are_refused_as_invalid_arguments(store_dir: Path) -> None:
    async with Client(create_server(settings=local_settings(store_dir))) as client:
        with pytest.raises(ToolError, match="invalid_argument") as no_date:
            await client.call_tool(TOOL, {"confirm": True})
        with pytest.raises(ToolError, match="invalid_argument") as with_switch:
            await client.call_tool(
                TOOL, {"switch": "off", "delete_gazette_read_before": "2026-01-01"}
            )

    assert "confirm needs delete_gazette_read_before" in str(no_date.value)
    assert "separate calls" in str(with_switch.value)
    assert not store_dir.exists()  # refused before anything was read, written or remembered


async def test_previewing_then_confirming_deletes_only_gazette_days_over_a_real_file(
    store_dir: Path,
) -> None:
    pytest.importorskip("duckdb")
    from datetime import UTC, date, datetime

    from boe_insights_mcp import store as store_module
    from boe_insights_mcp.models import DailySummary, GazetteIssue
    from boe_insights_mcp.store import DuckDBStore
    from tests.test_store import small_analysis

    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]
    old, recent = date(2024, 5, 6), date(2024, 5, 7)
    seeded = DuckDBStore(store_dir)
    issue = DailySummary(
        day=old, issues=(GazetteIssue(number="1", identifier="BOE-S-2024-1"),), items=()
    )
    assert await seeded.write_gazette_day(
        old, issue, fetched_at=datetime(2025, 1, 10, 9, 0, tzinfo=UTC)
    )
    assert await seeded.write_gazette_day(recent, None, fetched_at=datetime.now(UTC))
    assert await seeded.write_analysis(
        "BOE-A-2015-10566",
        datetime(2026, 11, 30, 10, 41, 19, tzinfo=UTC),
        small_analysis(),
        fetched_at=datetime(2025, 1, 10, tzinfo=UTC),
    )
    cut = {"delete_gazette_read_before": "2026-01-01"}

    async with Client(create_server(settings=local_settings(store_dir))) as client:
        report = await structured(client, TOOL)
        preview = await structured(client, TOOL, **cut)
        deleted = await structured(client, TOOL, **cut, confirm=True)
        again = await structured(client, TOOL, **cut)

    assert report["gazette"] == {
        "days": 2,
        "items": 0,
        "first_day": "2024-05-06",
        "last_day": "2024-05-07",
        "oldest_read_on": "2025-01-10",
    }
    assert report["file_bytes"] > 0
    expected = {
        "read_before": "2026-01-01",
        "days": 1,
        "items": 0,
        "first_day": "2024-05-06",
        "last_day": "2024-05-06",
    }
    assert preview["gazette_deletion"] == {**expected, "deleted": False}
    assert preview["gazette"]["days"] == 2
    assert deleted["gazette_deletion"] == {**expected, "deleted": True}
    assert deleted["gazette"]["days"] == 1
    assert deleted["gazette"]["first_day"] == "2024-05-07"
    assert deleted["laws_with_amendment_data"] == report["laws_with_amendment_data"] == 1
    assert deleted["file_bytes"] == (store_dir / "store.duckdb").stat().st_size
    assert again["gazette_deletion"]["days"] == 0
    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]


async def test_a_file_of_an_earlier_version_is_reported_as_such_and_left_alone(
    store_dir: Path,
) -> None:
    pytest.importorskip("duckdb")
    from boe_insights_mcp import store as store_module
    from tests.test_store import file_digest
    from tests.test_store_gazette import write_v1_file

    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]
    path = write_v1_file(store_dir.parent)
    assert path == store_dir / "store.duckdb"
    digest = file_digest(path)

    async with Client(create_server(settings=local_settings(store_dir))) as client:
        result = await structured(client, TOOL)
        preview = await structured(client, TOOL, delete_gazette_read_before="2026-01-01")

    assert result["active"] is True
    assert result["laws_with_amendment_data"] is None
    assert result["catalogue_rows"] is None
    assert result["gazette"] is None
    assert "earlier version" in result["note"]
    assert preview["gazette_deletion"]["days"] == 0  # a version 1 file holds no gazette days
    assert file_digest(path) == digest
    store_module._LANE.reset()  # pyright: ignore[reportPrivateUsage]
