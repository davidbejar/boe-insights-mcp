"""Tests of the launcher around login: warnings, one-line exits and where secrets must not go.

``launch.run`` is driven with a recording stand-in for the server, as in ``tests/test_launch.py``;
the log lines are read with ``caplog``.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from boe_insights_mcp import launch
from boe_insights_mcp.settings import Settings

CLIENT_ID = "Iv1.0123456789abcdef"
CLIENT_SECRET = "gh-client-secret-5f2c9a7e1d"
SIGNING_KEY = "signing-key-" + "k" * 32
LOGIN_ENV = {
    "BOE_INSIGHTS_GITHUB_CLIENT_ID": CLIENT_ID,
    "BOE_INSIGHTS_GITHUB_CLIENT_SECRET": CLIENT_SECRET,
    "BOE_INSIGHTS_AUTH_SIGNING_KEY": SIGNING_KEY,
    "BOE_INSIGHTS_BASE_URL": "https://boe.example.org",
}
USERS_VAR = "BOE_INSIGHTS_ALLOWED_USERS"


class _Recorder:
    """Stands in for the server and records how ``launch.run`` started it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def run(self, transport: str | None = None, **kwargs: Any) -> None:
        self.calls.append((transport or "stdio", kwargs))


def run(
    argv: list[str], env: dict[str, str], caplog: pytest.LogCaptureFixture
) -> tuple[_Recorder, list[logging.LogRecord]]:
    """Run the launcher; return the recorder and the WARNING records of our own loggers."""
    recorder = _Recorder()
    with caplog.at_level(logging.DEBUG):
        launch.run(argv, env, lambda settings: recorder)  # type: ignore[arg-type,return-value]
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name.startswith("boe_insights_mcp")
    ]
    return recorder, warnings


def assert_no_secret_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Neither the client secret nor the signing key is in any captured record."""
    assert CLIENT_SECRET not in caplog.text
    assert SIGNING_KEY not in caplog.text
    for record in caplog.records:
        assert CLIENT_SECRET not in record.getMessage()
        assert SIGNING_KEY not in record.getMessage()


# --- Login variables with stdio ------------------------------------------------------------------


def test_login_variables_with_stdio_are_ignored_with_one_warning_and_no_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder, warnings = run(["--transport", "stdio"], LOGIN_ENV, caplog)

    assert recorder.calls == [("stdio", {"show_banner": False})]
    [warning] = warnings
    text = warning.getMessage().lower()
    assert "ignored" in text
    assert "stdio" in text
    assert_no_secret_in_logs(caplog)


def test_login_variables_with_the_default_transport_are_ignored_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder, warnings = run([], LOGIN_ENV, caplog)

    assert [call[0] for call in recorder.calls] == ["stdio"]
    assert len(warnings) == 1
    assert_no_secret_in_logs(caplog)


def test_stdio_without_login_variables_logs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    _, warnings = run([], {}, caplog)

    assert warnings == []


@pytest.mark.parametrize("argv", [[], ["--transport", "http"]])
def test_an_allow_list_without_login_stops_the_server_whatever_the_transport(
    argv: list[str], caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    # It used to start (and over HTTP, open to everybody); it must not silently do so.
    recorder = _Recorder()

    with pytest.raises(SystemExit) as exit_info:
        launch.run(argv, {USERS_VAR: "alice"}, lambda settings: recorder)  # type: ignore[arg-type,return-value]

    assert exit_info.value.code == 2
    message = capsys.readouterr().err.strip().splitlines()[-1]
    assert USERS_VAR in message
    assert "login is not configured" in message
    assert recorder.calls == []


# --- Login over HTTP -----------------------------------------------------------------------------


def test_login_with_an_allow_list_over_http_starts_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {**LOGIN_ENV, USERS_VAR: "alice,id:12"}

    recorder, warnings = run(["--transport", "http"], env, caplog)

    assert [call[0] for call in recorder.calls] == ["http"]
    assert warnings == []
    assert_no_secret_in_logs(caplog)


def test_login_with_an_empty_allow_list_warns_that_nobody_can_sign_in(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder, warnings = run(["--transport", "http"], LOGIN_ENV, caplog)

    # The server still starts: the warning is not an error.
    assert [call[0] for call in recorder.calls] == ["http"]
    [warning] = warnings
    assert USERS_VAR in warning.getMessage()
    assert_no_secret_in_logs(caplog)


def test_a_blank_allow_list_counts_as_empty(caplog: pytest.LogCaptureFixture) -> None:
    _, warnings = run(["--transport", "http"], {**LOGIN_ENV, USERS_VAR: " , "}, caplog)

    assert [USERS_VAR in w.getMessage() for w in warnings] == [True]


def test_open_http_without_login_does_not_warn_about_the_allow_list(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, warnings = run(["--transport", "http"], {}, caplog)

    assert warnings == []


# --- A half-configured login ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("missing", "names"),
    [
        (["BOE_INSIGHTS_GITHUB_CLIENT_SECRET"], ["BOE_INSIGHTS_GITHUB_CLIENT_SECRET"]),
        (
            ["BOE_INSIGHTS_AUTH_SIGNING_KEY", "BOE_INSIGHTS_BASE_URL"],
            ["BOE_INSIGHTS_AUTH_SIGNING_KEY", "BOE_INSIGHTS_BASE_URL"],
        ),
    ],
)
def test_a_half_configured_login_exits_with_a_one_line_message_naming_what_is_missing(
    missing: list[str],
    names: list[str],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {name: value for name, value in LOGIN_ENV.items() if name not in missing}
    recorder = _Recorder()

    with pytest.raises(SystemExit) as exit_info, caplog.at_level(logging.DEBUG):
        launch.run(["--transport", "http"], env, lambda settings: recorder)  # type: ignore[arg-type,return-value]

    assert exit_info.value.code == 2
    assert recorder.calls == []
    err = capsys.readouterr().err
    message = err.strip().splitlines()[-1]
    for name in names:
        assert name in message
    assert "Traceback" not in err
    assert CLIENT_SECRET not in err
    assert SIGNING_KEY not in err
    assert_no_secret_in_logs(caplog)


def test_a_short_signing_key_exits_with_a_one_line_message_without_the_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = "q9z-weak-77"
    env = {**LOGIN_ENV, "BOE_INSIGHTS_AUTH_SIGNING_KEY": key}

    with pytest.raises(SystemExit) as exit_info:
        launch.resolve_settings(["--transport", "http"], env)

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "BOE_INSIGHTS_AUTH_SIGNING_KEY" in err.strip().splitlines()[-1]
    assert key not in err


def test_a_bad_allowed_users_entry_exits_with_a_one_line_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        launch.resolve_settings([], {USERS_VAR: "alice,bad name"})

    assert exit_info.value.code == 2
    message = capsys.readouterr().err.strip().splitlines()[-1]
    assert USERS_VAR in message
    assert "bad name" in message


def test_resolve_settings_keeps_the_login_values_for_the_factory() -> None:
    settings = launch.resolve_settings(["--transport", "http"], LOGIN_ENV)

    assert settings.login_enabled is True
    assert settings.github_client_id == CLIENT_ID
    assert settings.base_url == "https://boe.example.org"


# --- Open HTTP on a reachable address ------------------------------------------------------------


def _bind_warnings(warnings: list[logging.LogRecord]) -> list[str]:
    """The messages of the warnings about serving without sign-in beyond this machine."""
    return [w.getMessage() for w in warnings if "without sign-in" in w.getMessage()]


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "203.0.113.7", "boe.example.org"])
def test_open_http_on_a_reachable_address_warns_once(
    host: str, caplog: pytest.LogCaptureFixture
) -> None:
    recorder, warnings = run(["--transport", "http", "--host", host], {}, caplog)

    assert [call[0] for call in recorder.calls] == ["http"]
    [message] = _bind_warnings(warnings)
    assert len(warnings) == 1
    assert "other machines" in message
    assert "reverse proxy" in message
    assert "GitHub sign-in" in message
    assert "loopback" in message  # the container case: publish the port on loopback


@pytest.mark.parametrize("host", ["127.0.0.1", "127.1.2.3", "::1", "localhost", "LOCALHOST"])
def test_open_http_on_loopback_does_not_warn(host: str, caplog: pytest.LogCaptureFixture) -> None:
    _, warnings = run(["--transport", "http", "--host", host], {}, caplog)

    assert warnings == []


def test_open_http_with_the_default_host_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    _, warnings = run(["--transport", "http"], {}, caplog)

    assert warnings == []


def test_stdio_does_not_warn_about_the_host(caplog: pytest.LogCaptureFixture) -> None:
    _, warnings = run(["--host", "0.0.0.0"], {}, caplog)

    assert warnings == []


def test_signed_in_http_on_a_reachable_address_does_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {**LOGIN_ENV, USERS_VAR: "alice"}

    _, warnings = run(["--transport", "http", "--host", "0.0.0.0"], env, caplog)

    assert warnings == []


# --- A settings object that carries a wrong transport ---------------------------------------------
#
# ``Settings`` normalises the transport or refuses it, so the launcher never gets such an object
# from ``resolve_settings``. These tests hand it one anyway: every check in ``run`` must then
# agree with the one that decides to serve HTTP, which is "anything but exactly stdio".

WRONG_TRANSPORTS = ["HTTP", "Http", " http ", "sse", "streamable-http", "Stdio", "", None]


def run_carrying(
    transport: object,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    **changes: Any,
) -> tuple[_Recorder, list[logging.LogRecord]]:
    """Run the launcher with settings forced to carry ``transport`` as it is."""
    settings = Settings(**changes)
    # Past the constructor's check on purpose: this is the value it would have refused.
    object.__setattr__(settings, "transport", transport)
    monkeypatch.setattr(launch, "resolve_settings", lambda argv, env: settings)
    return run([], {}, caplog)


@pytest.mark.parametrize("transport", WRONG_TRANSPORTS, ids=repr)
def test_a_wrong_transport_is_served_over_http_and_still_warns_when_open_and_reachable(
    transport: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recorder, warnings = run_carrying(transport, monkeypatch, caplog, host="0.0.0.0")

    assert [call[0] for call in recorder.calls] == ["http"]
    [message] = _bind_warnings(warnings)
    assert len(warnings) == 1
    assert "0.0.0.0" in message


@pytest.mark.parametrize("transport", WRONG_TRANSPORTS, ids=repr)
def test_a_wrong_transport_on_loopback_is_served_over_http_without_the_warning(
    transport: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recorder, warnings = run_carrying(transport, monkeypatch, caplog)

    assert [call[0] for call in recorder.calls] == ["http"]
    assert warnings == []


@pytest.mark.parametrize("transport", WRONG_TRANSPORTS, ids=repr)
def test_a_wrong_transport_with_login_is_not_told_that_login_is_ignored(
    transport: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recorder, warnings = run_carrying(
        transport,
        monkeypatch,
        caplog,
        host="0.0.0.0",
        github_client_id=CLIENT_ID,
        github_client_secret=CLIENT_SECRET,
        auth_signing_key=SIGNING_KEY,
        base_url="https://boe.example.org",
    )

    # Served over HTTP with sign-in on: the stdio message would be false, and the open-binding
    # one too. Only the empty allow-list is worth a warning.
    assert [call[0] for call in recorder.calls] == ["http"]
    [message] = [w.getMessage() for w in warnings]
    assert "nobody can sign in" in message
    assert_no_secret_in_logs(caplog)


def test_a_transport_flag_in_another_case_reaches_the_factory_normalised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[Settings] = []
    recorder = _Recorder()

    def factory(settings: Settings) -> Any:
        """Keep the settings the launcher built, then hand back the recorder to be 'run'."""
        seen.append(settings)
        return recorder

    launch.run(["--transport", "HTTP"], {"BOE_INSIGHTS_TRANSPORT": "STDIO"}, factory)

    assert [settings.transport for settings in seen] == ["http"]
    assert [call[0] for call in recorder.calls] == ["http"]
