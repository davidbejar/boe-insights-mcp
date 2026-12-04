# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[PEP 440](https://peps.python.org/pep-0440/).

## [Unreleased]

## [0.2.1] - 2026-12-04

### Fixed

- `Settings` now trims and lowercases `transport` when it is built, and raises `ValueError` for a
  value that is then not `stdio` or `http`. Until now it kept the value as given, so Python code
  that built `Settings(transport="HTTP")` itself and passed it to the server's internal factory
  (`server._build`) got a server without GitHub sign-in, even with sign-in fully configured, and
  open when served over HTTP. The sign-in check now counts anything but `stdio` as HTTP, and so
  does the launcher's warning about an open server that other machines can reach, which had the
  same comparison. Servers started with the `boe-insights-mcp` command were never affected:
  `BOE_INSIGHTS_TRANSPORT` and `--transport` have always normalised the value.
- `create_server()` now raises `ValueError` when the settings it is given, or reads from the
  environment, ask for HTTP and configure GitHub sign-in, and it is passed no sign-in provider
  (`auth`). Until now it returned a server without sign-in and said nothing, so the read-only
  tools were open to anyone who could reach it: `fastmcp run file.py:create_server` with
  `BOE_INSIGHTS_TRANSPORT=http` and the sign-in variables set built such a server, with no
  sign-in, open on the network whenever FastMCP was also told to serve HTTP. Servers
  started with the `boe-insights-mcp` command were never affected, because it makes the provider
  itself. The ways out are to pass a provider as `auth`, to start the server with the
  `boe-insights-mcp` command, or to unset the GitHub sign-in variables. The check only knows the
  settings: a server built as local (`stdio` settings, or a client and no settings) and then
  served over HTTP by other tooling (`fastmcp run file.py:create_server --transport http`, or
  this package's `launch.build_http_app`) still has no sign-in. Saved searches and
  `store_settings` stay refused there, but the read-only tools answer and there is no per-caller
  call limit.

## [0.2.0] - 2026-12-03

### Added

- An optional local store, in a DuckDB file, that keeps the catalogue (as a table) and each law's
  amendment data between sessions. `most_amended_laws` and `explore_amendment_chain` use it, so
  they finish in fewer repeated calls: a stored law needs no BOE request and, like a cached one,
  does not count against `max_laws`. It never changes a result and it is a cache, so deleting its
  folder loses nothing but time. It needs the new `duckdb` extra
  (`pip install "boe-insights-mcp[duckdb]"`) and is on by default when the extra is installed; the
  container image does not include it.
- The settings `BOE_INSIGHTS_STORE` (`on` or `off`) and `BOE_INSIGHTS_STORE_DIR`.
- The `store_settings` tool, only in local (stdio) mode: it shows the store and switches it on or
  off, and remembers the choice in `store-choice.json` in the store's folder. An explicit
  `BOE_INSIGHTS_STORE` wins over it. A local server now has 24 tools; over HTTP the tool is never
  offered, so a server with GitHub sign-in has 23 and an open one 18.
- CI runs the test suite without duckdb as well, and checks that the container image has none.

## [0.1.1] - 2026-11-30

First final release since 0.1.0. It is the same code as `0.1.1rc1`. As a final release it also adds
the image tags `latest` and `0.1`, publishes the documentation site and publishes the listing in
the MCP Registry, which a pre-release does not.

No changes to the tools.

### Added

- Listing in the official MCP Registry: `server.json`, the ownership marker in the README, and a
  release step that publishes the listing after PyPI and the image.
- Signed build provenance and a software bill of materials for the container image.
- The image carries the `io.modelcontextprotocol.server.name` label.
- Pull requests now build the container image and smoke-test it.

### Changed

- The container image is now built from the same wheel that is published to PyPI.
- Base images are pinned by digest and the uv version is fixed in the workflows.
- Dependabot keeps the pinned actions and base images up to date.
- The package status is now Beta.

## [0.1.1rc1] - 2026-11-30

No changes to the tools.

### Added

- Listing in the official MCP Registry: `server.json`, the ownership marker in the README, and a
  release step that publishes the listing after PyPI and the image.
- Signed build provenance and a software bill of materials for the container image.
- The image carries the `io.modelcontextprotocol.server.name` label.
- Pull requests now build the container image and smoke-test it.

### Changed

- The container image is now built from the same wheel that is published to PyPI.
- Base images are pinned by digest and the uv version is fixed in the workflows.
- Dependabot keeps the pinned actions and base images up to date.
- The package status is now Beta.

## [0.1.0] - 2026-11-26

First final release (not a pre-release). It is the same code as `0.1.0rc1`, apart from the documentation, which now
describes installing from PyPI and pulling the image from GHCR, and the CI and release workflows,
which are pinned to newer action versions.

As a final release it also adds the image tags `latest` and `0.1` (a pre-release only gets its exact
version tag) and publishes the documentation site, which a pre-release leaves as it is.

### Added

- 23 tools over Spain's BOE open data: law lookup, search, status overview and code lookup;
  amendment history and amendment chains; reading, comparing and tracing single articles;
  citation checks against the text; a law's table of contents; trend analytics over the
  consolidated collection; the BOE's daily gazette; and saved searches.
- Five resources and eight prompts (four, each in English and Spanish).
- stdio transport, and Streamable HTTP transport for remote use.
- Optional GitHub sign-in with an allow-list of users, and a call limit per caller.
- Container image (`ghcr.io/davidbejar/boe-insights-mcp`) for linux/amd64 and linux/arm64.
- Bilingual (English and Spanish) documentation site.
- Every result carries the BOE attribution, the informational-only notice for consolidated
  texts and the data's last-update date.

## [0.1.0rc1] - 2026-11-26

Pre-release that published the package name on PyPI and exercised the release pipeline. It has the
same code as `0.1.0`.

[0.2.1]: https://github.com/davidbejar/boe-insights-mcp/releases/tag/v0.2.1
[0.2.0]: https://github.com/davidbejar/boe-insights-mcp/releases/tag/v0.2.0
[0.1.1]: https://github.com/davidbejar/boe-insights-mcp/releases/tag/v0.1.1
[0.1.1rc1]: https://github.com/davidbejar/boe-insights-mcp/releases/tag/v0.1.1rc1
[0.1.0]: https://github.com/davidbejar/boe-insights-mcp/releases/tag/v0.1.0
[0.1.0rc1]: https://github.com/davidbejar/boe-insights-mcp/releases/tag/v0.1.0rc1
