"""Tests for ``boe_insights_mcp.settings``."""

from __future__ import annotations

import dataclasses
import enum
from pathlib import Path
from typing import Any

import pytest

from boe_insights_mcp.cache import default_cache_dir
from boe_insights_mcp.settings import Settings, platform_data_dir, platform_store_dir


def test_defaults_without_environment() -> None:
    settings = Settings.from_env({})

    assert settings.cache_backend == "disk"
    # The empty mapping given to from_env, not the process environment, decides the default.
    assert settings.cache_dir == default_cache_dir({})
    assert settings.min_interval == 1.0
    assert settings.max_concurrency == 2


def test_variables_override_every_setting(tmp_path: Path) -> None:
    settings = Settings.from_env(
        {
            "BOE_INSIGHTS_CACHE": "memory",
            "BOE_INSIGHTS_CACHE_DIR": str(tmp_path),
            "BOE_INSIGHTS_DATA_DIR": str(tmp_path / "data"),
            "BOE_INSIGHTS_MIN_INTERVAL": "0.25",
            "BOE_INSIGHTS_MAX_CONCURRENCY": "4",
        }
    )

    assert settings == Settings(
        cache_backend="memory",
        cache_dir=tmp_path,
        data_dir=tmp_path / "data",
        min_interval=0.25,
        max_concurrency=4,
    )


def test_empty_variables_keep_the_defaults() -> None:
    env = {
        "BOE_INSIGHTS_CACHE": "",
        "BOE_INSIGHTS_CACHE_DIR": "",
        "BOE_INSIGHTS_MIN_INTERVAL": "",
        "BOE_INSIGHTS_MAX_CONCURRENCY": "",
    }

    assert Settings.from_env(env) == Settings.from_env({})


def test_backend_is_case_insensitive() -> None:
    assert Settings.from_env({"BOE_INSIGHTS_CACHE": " Memory "}).cache_backend == "memory"


def test_zero_interval_is_allowed() -> None:
    assert Settings.from_env({"BOE_INSIGHTS_MIN_INTERVAL": "0"}).min_interval == 0.0


def test_default_cache_dir_follows_the_environment_at_call_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOE_INSIGHTS_CACHE_DIR", str(tmp_path))

    assert Settings().cache_dir == tmp_path


def test_from_env_with_a_mapping_ignores_the_process_environment_for_the_cache_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOE_INSIGHTS_CACHE_DIR", str(tmp_path / "from-process-env"))

    settings = Settings.from_env({})

    assert settings.cache_dir == default_cache_dir({})
    assert "from-process-env" not in str(settings.cache_dir)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("BOE_INSIGHTS_CACHE", "redis"),
        ("BOE_INSIGHTS_MIN_INTERVAL", "soon"),
        ("BOE_INSIGHTS_MIN_INTERVAL", "-1"),
        ("BOE_INSIGHTS_MIN_INTERVAL", "nan"),
        ("BOE_INSIGHTS_MIN_INTERVAL", "inf"),
        ("BOE_INSIGHTS_MAX_CONCURRENCY", "two"),
        ("BOE_INSIGHTS_MAX_CONCURRENCY", "0"),
        ("BOE_INSIGHTS_MAX_CONCURRENCY", "1.5"),
    ],
)
def test_invalid_value_raises_naming_the_variable(variable: str, value: str) -> None:
    with pytest.raises(ValueError, match=variable):
        Settings.from_env({variable: value})


def test_settings_are_immutable() -> None:
    with pytest.raises(AttributeError):
        Settings().min_interval = 5.0  # type: ignore[misc]


def test_data_dir_defaults_to_the_platform_data_dir() -> None:
    settings = Settings.from_env({})

    assert settings.data_dir is None
    assert settings.saved_searches_dir == platform_data_dir()
    assert settings.saved_searches_dir != settings.cache_dir


def test_data_dir_variable_overrides_it(tmp_path: Path) -> None:
    settings = Settings.from_env({"BOE_INSIGHTS_DATA_DIR": str(tmp_path)})

    assert settings.data_dir == tmp_path
    assert settings.saved_searches_dir == tmp_path


def test_empty_data_dir_variable_keeps_the_default() -> None:
    settings = Settings.from_env({"BOE_INSIGHTS_DATA_DIR": ""})

    assert settings.saved_searches_dir == platform_data_dir()


def test_disk_backend_stores_searches_in_the_data_dir() -> None:
    settings = Settings.from_env({})

    assert settings.saved_searches_dir == platform_data_dir()


def test_default_data_dir_follows_the_environment_at_call_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOE_INSIGHTS_DATA_DIR", str(tmp_path))

    assert Settings().saved_searches_dir == tmp_path


def test_memory_backend_without_a_data_dir_keeps_searches_in_memory() -> None:
    assert Settings.from_env({"BOE_INSIGHTS_CACHE": "memory"}).saved_searches_dir is None


def test_memory_backend_with_a_data_dir_still_persists_searches(tmp_path: Path) -> None:
    settings = Settings.from_env(
        {"BOE_INSIGHTS_CACHE": "memory", "BOE_INSIGHTS_DATA_DIR": str(tmp_path)}
    )

    assert settings.saved_searches_dir == tmp_path


def test_a_settings_built_directly_and_from_env_agree_about_the_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BOE_INSIGHTS_DATA_DIR", raising=False)
    assert Settings().data_dir is None
    assert Settings.from_env().data_dir is None

    monkeypatch.setenv("BOE_INSIGHTS_DATA_DIR", str(tmp_path))
    assert Settings().data_dir is not None
    assert Settings().data_dir == Settings.from_env().data_dir == tmp_path


def test_an_explicit_data_dir_is_set_whatever_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("BOE_INSIGHTS_DATA_DIR", raising=False)

    settings = Settings(cache_backend="memory", data_dir=tmp_path)

    assert settings.saved_searches_dir == tmp_path


def test_the_memory_backend_without_any_data_dir_keeps_searches_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BOE_INSIGHTS_DATA_DIR", raising=False)

    assert Settings(cache_backend="memory").saved_searches_dir is None


# --- Transport settings -----------------------------------------------------------------------


def test_transport_defaults_are_stdio_on_loopback() -> None:
    settings = Settings.from_env({})

    assert settings.transport == "stdio"
    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.allowed_hosts == ()
    assert settings.allowed_origins == ()


def test_transport_variables_are_read() -> None:
    settings = Settings.from_env(
        {
            "BOE_INSIGHTS_TRANSPORT": " HTTP ",
            "BOE_INSIGHTS_HOST": "0.0.0.0",
            "BOE_INSIGHTS_PORT": "9001",
            "BOE_INSIGHTS_ALLOWED_HOSTS": "boe.example.org, ,other.example.org,",
            "BOE_INSIGHTS_ALLOWED_ORIGINS": "https://boe.example.org",
        }
    )

    assert settings.transport == "http"
    assert settings.host == "0.0.0.0"
    assert settings.port == 9001
    assert settings.allowed_hosts == ("boe.example.org", "other.example.org")
    assert settings.allowed_origins == ("https://boe.example.org",)


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("boe.example.org", "boe.example.org"),
        ("192.0.2.10", "192.0.2.10"),
        ("localhost", "localhost"),
        ("my_host", "my_host"),
        ("::1", "::1"),
        ("[::1]", "::1"),
        ("[2001:DB8::5]", "2001:DB8::5"),
    ],
)
def test_an_allowed_host_is_a_bare_name_or_ip_and_ipv6_is_unbracketed(
    given: str, kept: str
) -> None:
    # FastMCP's matcher strips the brackets of a Host header and of a pattern alike
    # (fastmcp/server/http.py, ``_normalize_host``), so the bare form is the one that matches.
    settings = Settings.from_env({"BOE_INSIGHTS_ALLOWED_HOSTS": f"a.example.org,{given}"})

    assert settings.allowed_hosts == ("a.example.org", kept)


@pytest.mark.parametrize(
    "bad",
    [
        "*",
        "*.example.org",
        "boe.*",
        "boe?.example.org",
        "boe[1].example.org",
        "https://boe.example.org",
        "boe.example.org:8000",
        "boe.example.org/",
        "boe.example.org/path",
        "boe example.org",
        "[::1]:8000",
        "[::1",
        "[boe.example.org]",
        "1:2",
        "-boe.example.org",
        "boe..example.org",
        "user@boe.example.org",
        # An IPv6 zone id is not part of a Host header and FastMCP's fnmatch matcher would read the
        # ``*`` after ``%`` as a pattern.
        "::%*",
        "[fe80::1%*]",
        "fe80::1%eth0",
        "fe80::1%25eth0",
    ],
)
def test_a_bad_allowed_host_is_refused_naming_the_variable_and_the_entry(bad: str) -> None:
    with pytest.raises(ValueError) as caught:
        Settings.from_env({"BOE_INSIGHTS_ALLOWED_HOSTS": f"ok.example.org,{bad}"})

    assert "BOE_INSIGHTS_ALLOWED_HOSTS" in str(caught.value)
    assert bad in str(caught.value)


@pytest.mark.parametrize(
    "good",
    [
        "https://boe.example.org",
        "http://boe.example.org:8080",
        "https://192.0.2.10",
        "http://[::1]:3000",
    ],
)
def test_an_allowed_origin_is_a_scheme_host_and_optional_port(good: str) -> None:
    settings = Settings.from_env({"BOE_INSIGHTS_ALLOWED_ORIGINS": good})

    assert settings.allowed_origins == (good,)


@pytest.mark.parametrize(
    "bad",
    [
        "*",
        "https://*.example.org",
        "https://boe.example.org/",
        "https://boe.example.org/path",
        "https://boe.example.org?x=1",
        "https://boe.example.org#x",
        "https://user@boe.example.org",
        "boe.example.org",
        "ftp://boe.example.org",
        "https://",
        "https://boe.example.org:99999",
        "https://boe.example.org:abc",
        "https://boe example.org",
        "https://boe.example.org:",
        "https://boe?.example.org",
    ],
)
def test_a_bad_allowed_origin_is_refused_naming_the_variable_and_the_entry(bad: str) -> None:
    with pytest.raises(ValueError) as caught:
        Settings.from_env({"BOE_INSIGHTS_ALLOWED_ORIGINS": f"https://ok.example.org,{bad}"})

    assert "BOE_INSIGHTS_ALLOWED_ORIGINS" in str(caught.value)
    assert bad in str(caught.value)


def test_empty_transport_variables_keep_the_defaults() -> None:
    env = {
        "BOE_INSIGHTS_TRANSPORT": "",
        "BOE_INSIGHTS_HOST": "",
        "BOE_INSIGHTS_PORT": "",
        "BOE_INSIGHTS_ALLOWED_HOSTS": "",
        "BOE_INSIGHTS_ALLOWED_ORIGINS": " , ",
    }

    assert Settings.from_env(env) == Settings.from_env({})


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("BOE_INSIGHTS_TRANSPORT", "sse"),
        ("BOE_INSIGHTS_PORT", "0"),
        ("BOE_INSIGHTS_PORT", "65536"),
        ("BOE_INSIGHTS_PORT", "http"),
        ("BOE_INSIGHTS_PORT", "80.5"),
    ],
)
def test_invalid_transport_values_name_the_variable(variable: str, value: str) -> None:
    with pytest.raises(ValueError, match=variable):
        Settings.from_env({variable: value})


def test_port_bounds_are_accepted() -> None:
    assert Settings.from_env({"BOE_INSIGHTS_PORT": "1"}).port == 1
    assert Settings.from_env({"BOE_INSIGHTS_PORT": "65535"}).port == 65535


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        (
            "BOE_INSIGHTS_MAX_CONCURRENCY",
            "0",
            "BOE_INSIGHTS_MAX_CONCURRENCY must be an integer >= 1, got '0'",
        ),
        ("BOE_INSIGHTS_PORT", "x", "BOE_INSIGHTS_PORT must be an integer from 1 to 65535, got 'x'"),
        (
            "BOE_INSIGHTS_PORT",
            "65536",
            "BOE_INSIGHTS_PORT must be an integer from 1 to 65535, got '65536'",
        ),
        (
            "BOE_INSIGHTS_CALLS_PER_MINUTE",
            "-1",
            "BOE_INSIGHTS_CALLS_PER_MINUTE must be an integer >= 0, got '-1'",
        ),
        (
            "BOE_INSIGHTS_CALLS_PER_MINUTE",
            "many",
            "BOE_INSIGHTS_CALLS_PER_MINUTE must be an integer >= 0, got 'many'",
        ),
        (
            "BOE_INSIGHTS_CALLS_BURST",
            "0",
            "BOE_INSIGHTS_CALLS_BURST must be an integer >= 1, got '0'",
        ),
    ],
)
def test_integer_variable_errors_read_exactly(variable: str, value: str, message: str) -> None:
    with pytest.raises(ValueError) as caught:
        Settings.from_env({variable: value})
    assert str(caught.value) == message


# --- The transport of a Settings built directly ---------------------------------------------------
#
# ``from_env`` and ``--transport`` always normalised the value; these tests are about Python code
# that calls ``Settings(...)`` itself. A value in another case used to be kept as written, and the
# launcher then served HTTP while the sign-in check, which compared with "http", saw no HTTP.


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("HTTP", "http"),
        (" http ", "http"),
        ("Http", "http"),
        ("http", "http"),
        ("STDIO", "stdio"),
        ("\tStdio\n", "stdio"),
        ("stdio", "stdio"),
    ],
)
def test_a_transport_given_directly_is_trimmed_and_lowercased(given: Any, expected: str) -> None:
    assert Settings(transport=given).transport == expected


def test_the_transport_default_is_still_stdio() -> None:
    assert Settings().transport == "stdio"


@pytest.mark.parametrize(
    "bad",
    ["sse", "streamable-http", "https", "http stdio", "", "   ", None, 1, True, b"http", ["http"]],
    ids=repr,
)
def test_a_transport_that_is_not_stdio_or_http_is_refused_naming_both(bad: Any) -> None:
    with pytest.raises(ValueError) as caught:
        Settings(transport=bad)

    assert str(caught.value) == f"transport must be 'stdio' or 'http', got {bad!r}"


def test_a_transport_changed_with_replace_is_normalised_too() -> None:
    # ``launch.resolve_settings`` builds its final settings with ``dataclasses.replace``.
    settings = Settings(transport="stdio")

    changed: Any = {"transport": " HTTP "}

    assert dataclasses.replace(settings, **changed).transport == "http"
    assert settings.transport == "stdio"


def test_a_bad_transport_given_to_replace_is_refused() -> None:
    changed: Any = {"transport": "sse"}

    with pytest.raises(ValueError, match="'stdio' or 'http'"):
        dataclasses.replace(Settings(), **changed)


def test_a_transport_given_as_a_string_enum_member_is_stored_as_a_plain_string() -> None:
    class Choice(enum.StrEnum):
        """What calling code may well use for the transport: a string, but not a plain one."""

        HTTP = "http"

    member: Any = Choice.HTTP

    assert type(Settings(transport=member).transport) is str


def test_settings_that_differ_only_in_how_the_transport_was_written_are_equal() -> None:
    upper: Any = "HTTP"

    assert Settings(transport=upper) == Settings(transport="http")


@pytest.mark.parametrize("value", ["stdio", "STDIO", " Stdio ", "http", "HTTP", " Http\t"])
def test_the_transport_variable_is_accepted_in_any_case(value: str) -> None:
    settings = Settings.from_env({"BOE_INSIGHTS_TRANSPORT": value})

    assert settings.transport == value.strip().lower()


@pytest.mark.parametrize("value", ["sse", "carrier-pigeon", "https", "   "])
def test_a_bad_transport_variable_reads_exactly_as_before(value: str) -> None:
    with pytest.raises(ValueError) as caught:
        Settings.from_env({"BOE_INSIGHTS_TRANSPORT": value})

    assert str(caught.value) == f"BOE_INSIGHTS_TRANSPORT must be 'stdio' or 'http', got {value!r}"


def test_an_unset_or_empty_transport_variable_gives_the_default() -> None:
    assert Settings.from_env({}).transport == "stdio"
    assert Settings.from_env({"BOE_INSIGHTS_TRANSPORT": ""}).transport == "stdio"


def test_store_choice_is_unstated_by_default() -> None:
    assert Settings().store is None
    assert Settings.from_env({}).store is None
    assert Settings.from_env({"BOE_INSIGHTS_STORE": ""}).store is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("on", "on"), ("off", "off"), (" ON ", "on"), ("Off", "off"), ("\toN\n", "on")],
)
def test_store_choice_is_case_and_whitespace_insensitive(value: str, expected: str) -> None:
    assert Settings.from_env({"BOE_INSIGHTS_STORE": value}).store == expected


@pytest.mark.parametrize("value", ["yes", "true", "1", "auto", "onn", "  "])
def test_a_bad_store_choice_names_the_variable_and_the_accepted_values(value: str) -> None:
    with pytest.raises(ValueError, match="BOE_INSIGHTS_STORE") as error:
        Settings.from_env({"BOE_INSIGHTS_STORE": value})

    assert "'on'" in str(error.value)
    assert "'off'" in str(error.value)


def test_store_dir_variable_overrides_the_default(tmp_path: Path) -> None:
    settings = Settings.from_env({"BOE_INSIGHTS_STORE_DIR": str(tmp_path / "store")})

    assert settings.store_dir == tmp_path / "store"


def test_store_dir_defaults_to_a_sibling_application_folder() -> None:
    expected = platform_store_dir()

    assert Settings.from_env({}).store_dir == expected
    assert Settings.from_env({"BOE_INSIGHTS_STORE_DIR": ""}).store_dir == expected
    assert Settings().store_dir == expected
    assert expected.name == "boe-insights-mcp-store"
    assert expected.parent == platform_data_dir().parent


def test_the_default_store_dir_is_never_inside_the_cache_or_data_dir() -> None:
    store = platform_store_dir()

    for other in (default_cache_dir({}), platform_data_dir()):
        assert store != other
        assert other not in store.parents
        assert store not in other.parents


def test_settings_creates_no_store_directory(tmp_path: Path) -> None:
    target = tmp_path / "store"

    Settings.from_env({"BOE_INSIGHTS_STORE_DIR": str(target)})

    assert not target.exists()
