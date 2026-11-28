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
# The registry's matcher needs whitespace or "-->" after the name: a trailing period is rejected.
MARKER = re.compile(r"mcp-name:\s*(\S+?)(?=\s|-->)")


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


def test_readme_ownership_marker(server: dict[str, Any]) -> None:
    """README.md carries the ownership marker, and its name is the listed name."""
    text = (REPO / "README.md").read_text(encoding="utf-8")
    found = MARKER.search(text)
    assert found, "README.md has no valid 'mcp-name:' marker"
    assert found.group(1) == server["name"]
