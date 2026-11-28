"""Fixtures shared by the evaluation tests."""

from __future__ import annotations

import socket
from typing import Any

import pytest

from boe_insights_mcp.ratelimit import RateLimiter
from evals import replay


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that tries to resolve a name or open a socket.

    The recorder and the replayer are tested against mock transports only. This makes a mistake
    (a transport that falls through to the network) fail loudly instead of sending a request.
    """

    def blocked(*args: object, **kwargs: object) -> None:
        raise AssertionError("the evaluation tests must not use the network")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)


@pytest.fixture(autouse=True)
def instant_rate_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the recording client's rate limiter instant, so a test can record a cassette fast."""

    async def no_sleep(_: float) -> None:
        return None

    def limiter(*args: Any, **kwargs: Any) -> RateLimiter:
        return RateLimiter(*args, sleep=no_sleep, **kwargs)

    monkeypatch.setattr(replay, "RateLimiter", limiter)
