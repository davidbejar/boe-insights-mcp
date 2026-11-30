"""Guards the MCP Registry listing file (``server.json``) against drifting from the package.

The registry reads ``server.json`` at the repository root. It must name the same version and PyPI
package as ``pyproject.toml``, and the README must carry the ownership marker the registry looks
for. No network: the tests only read files in the repository.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
SCHEMA_URL = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
EXPECTED_NAME = "io.github.davidbejar/boe-insights-mcp"
PYPI_URL = "https://pypi.org"


def has_ownership_marker(text: str, name: str) -> bool:
    """Return whether ``text`` carries the marker the way the MCP Registry looks for it.

    The registry (v1.8.21, ``internal/validators/registries/mcpname.go``) searches PyPI's
    description for the literal ``"mcp-name: " + name``: exactly one space after the colon. The
    name must then be followed by end of text, a character that cannot continue a name, or
    ``-->``. The boundary set below is the characters of a registry name plus ``-``; a trailing
    period therefore also counts as part of the name and is rejected, as is a longer name that
    merely starts with ours.
    """
    pattern = re.escape(f"mcp-name: {name}") + r"(?=$|[^A-Za-z0-9._/-]|-->)"
    return re.search(pattern, text) is not None


@pytest.fixture(scope="module")
def server() -> dict[str, Any]:
    """The parsed ``server.json``."""
    return json.loads((REPO / "server.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def project() -> dict[str, Any]:
    """The ``[project]`` table of pyproject.toml, read directly, not from installed metadata."""
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]


def test_server_json_parses(server: dict[str, Any]) -> None:
    """The file is valid JSON with an object at the top."""
    assert isinstance(server, dict)


def test_schema_url(server: dict[str, Any]) -> None:
    """The file declares the registry schema it was validated against."""
    assert server["$schema"] == SCHEMA_URL


def test_name_is_the_namespaced_name(server: dict[str, Any]) -> None:
    """The registry name is exactly the GitHub-namespaced one."""
    assert server["name"] == EXPECTED_NAME


def test_description_length(server: dict[str, Any]) -> None:
    """The registry accepts descriptions of 1 to 100 characters."""
    assert 1 <= len(server["description"]) <= 100


def test_version_matches_pyproject(server: dict[str, Any], project: dict[str, Any]) -> None:
    """The listing's version is the package version."""
    assert server["version"] == project["version"]


def test_package_versions_match_pyproject(server: dict[str, Any], project: dict[str, Any]) -> None:
    """Every package entry that pins a version pins the package version."""
    for package in server["packages"]:
        if "version" in package:
            assert package["version"] == project["version"], package


def test_pypi_package_over_stdio(server: dict[str, Any], project: dict[str, Any]) -> None:
    """A PyPI package named like the project is listed, and it speaks stdio."""
    matches = [
        p
        for p in server["packages"]
        if p["registryType"] == "pypi" and p["identifier"] == project["name"]
    ]
    assert matches
    assert all(p["transport"]["type"] == "stdio" for p in matches)


def test_pypi_package_has_a_version(server: dict[str, Any]) -> None:
    """The PyPI entry pins a version, so the listing names a concrete release."""
    pypi = [p for p in server["packages"] if p["registryType"] == "pypi"]
    assert pypi
    assert all(p.get("version") for p in pypi)


def test_pypi_package_uses_the_default_index(server: dict[str, Any]) -> None:
    """The PyPI entry has no registryBaseUrl other than pypi.org (absent is fine).

    The marker is read from pypi.org, so pointing the entry at another index would break the
    ownership check.
    """
    for package in server["packages"]:
        if package["registryType"] == "pypi":
            assert package.get("registryBaseUrl", PYPI_URL).rstrip("/") == PYPI_URL, package


@pytest.mark.parametrize(
    "text",
    [
        f"mcp-name: {EXPECTED_NAME}",
        f"intro\nmcp-name: {EXPECTED_NAME}\nmore",
        f"<!-- mcp-name: {EXPECTED_NAME} -->",
        f"<!-- mcp-name: {EXPECTED_NAME}-->",
        f"mcp-name: {EXPECTED_NAME}\r\n",
    ],
)
def test_marker_accepted(text: str) -> None:
    """Forms the registry accepts: end of text, whitespace or ``-->`` after the name."""
    assert has_ownership_marker(text, EXPECTED_NAME)


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("no space after the colon", f"<!-- mcp-name:{EXPECTED_NAME} -->"),
        ("two spaces after the colon", f"<!-- mcp-name:  {EXPECTED_NAME} -->"),
        ("trailing period", f"mcp-name: {EXPECTED_NAME}."),
        ("longer name with the same prefix", f"mcp-name: {EXPECTED_NAME}-extra"),
        ("longer path with the same prefix", f"mcp-name: {EXPECTED_NAME}/sub"),
        ("different owner", "mcp-name: io.github.someoneelse/boe-insights-mcp"),
    ],
)
def test_marker_rejected(label: str, text: str) -> None:
    """Forms the registry would not match are rejected here too."""
    assert not has_ownership_marker(text, EXPECTED_NAME), label


def test_readme_ownership_marker(server: dict[str, Any]) -> None:
    """README.md carries the ownership marker for the listed name."""
    text = (REPO / "README.md").read_text(encoding="utf-8")
    assert has_ownership_marker(text, server["name"]), "README.md has no valid 'mcp-name:' marker"
