"""Fixtures shared by the evaluation tests."""

from __future__ import annotations

import socket

import pytest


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
