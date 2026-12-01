# Run in a container

The container image runs the server over HTTP. It is built from the `Containerfile` in the repository root. The commands below use Podman. Docker works the same way: replace `podman` with `docker`, except where noted.

## Get the image

The image is public on GitHub Container Registry for linux/amd64 and linux/arm64. You do not need to sign in to pull it:

```bash
podman pull ghcr.io/davidbejar/boe-insights-mcp:0.1.1
```

The tags `0.1` and `latest` also exist. `0.1` follows the latest 0.1.x release and `latest` follows the newest release. Use the exact version tag, as in this page, so an update never surprises you.

### Build it yourself

To run code that is not released yet, build the image from a clone of the repository:

```bash
git clone https://github.com/davidbejar/boe-insights-mcp.git
cd boe-insights-mcp
podman build --format docker -t localhost/boe-insights-mcp:dev -f Containerfile .
```

With Docker, drop `--format docker`: `docker build -t localhost/boe-insights-mcp:dev -f Containerfile .`. With Podman the flag is required: Podman's default image format (OCI) does not keep the health check.

The `podman run` commands on this page use the published image. If you built the image yourself, use `localhost/boe-insights-mcp:dev` in them instead.

## Run it

```bash
podman run --rm --name boe-insights -p 127.0.0.1:8000:8000 \
    --read-only --tmpfs /tmp --cap-drop=all --security-opt no-new-privileges \
    -v boe-insights-data:/data ghcr.io/davidbejar/boe-insights-mcp:0.1.1
```

What each part does:

- `-p 127.0.0.1:8000:8000` publishes the port on your own machine only. This is the line that decides who can reach the server. Inside the container the server listens on `0.0.0.0`, because otherwise the published port would not work. For that reason, without GitHub login, the server logs a warning at every start saying it is reachable from other machines. With the port published on `127.0.0.1` as here, the warning is expected.
- `--read-only --tmpfs /tmp --cap-drop=all --security-opt no-new-privileges` lock the container down. The server needs nothing more than `/data` to write to.
- `-v boe-insights-data:/data` keeps your data in a named volume that survives the container.

Check it:

```bash
curl http://127.0.0.1:8000/health
```

The answer is `{"status":"ok"}`. The MCP address is `http://127.0.0.1:8000/mcp`. Connect a client as described on the [client pages](clients/generic.md).

The image defines a health check that calls `/health` from inside the container. Docker applies it, and `docker ps` shows the state. Podman does not: it ignores a health check stored in an OCI-format image such as the published one, so after a pull `podman ps` shows no state. (An image you build yourself with `--format docker` keeps it, as said above.) To get the same check with the published image under Podman, add these options to the `podman run` command:

```bash
    --health-cmd "python -c \"import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('BOE_INSIGHTS_PORT', '8000'), timeout=3)\"" \
    --health-interval 30s --health-timeout 5s --health-start-period 15s --health-retries 3 \
```

They reproduce the `HEALTHCHECK` of the `Containerfile`: the same command and the same timings. If you change `BOE_INSIGHTS_PORT`, the command follows it.

!!! warning "No sign-in by default"
    As started above, anyone who can reach the published port can use the server. Keep the `127.0.0.1:` in `-p`, or turn on [GitHub login](github-login.md). See [Security and operations](../operating.md) before publishing it more widely.

Over open HTTP the saved-search tools are not offered. See [Run over HTTP](http.md#what-is-available-over-open-http).

## The volume

The image keeps all its state under `/data`, the only place it writes:

| Path in the container | Holds | Set by |
|---|---|---|
| `/data/saved-searches` | Saved searches (`saved_searches.sqlite3`). Not safe to delete. | `BOE_INSIGHTS_DATA_DIR` |
| `/data/cache` | The response cache. Safe to delete. | `BOE_INSIGHTS_CACHE_DIR` |
| `/data/fastmcp` | With GitHub login, the server's sign-in records (registered clients and tokens, stored encrypted). Without login it stays empty. | `FASTMCP_HOME` |

The image does not include the optional `duckdb` extra, so the [local store](../operating.md#the-optional-local-store) is off in a container and nothing is written for it. An operator who wants it builds their own image: add `--extra duckdb` to the `uv sync` line of the build stage of the `Containerfile`, and set `BOE_INSIGHTS_STORE_DIR=/data/store` so the file lives on the volume (the default folder is in a home directory the image does not have). That change was checked with Podman on macOS arm64 on 2026-12-01: the image built, the store wrote its file in `/data/store` on the volume with the lock-down flags above, and the unchanged image could not import `duckdb`. The HTTP server of the changed image was not started.

The server runs as user and group `10001`, not root. A named volume inherits the right owner the first time it is used. If you use a bind mount instead, the folder must be writable by `10001`:

```bash
mkdir -p "$PWD/boe-data" && podman unshare chown 10001:10001 "$PWD/boe-data"
podman run --rm --name boe-insights -p 127.0.0.1:8000:8000 -v "$PWD/boe-data":/data ghcr.io/davidbejar/boe-insights-mcp:0.1.1
```

Give the bind mount an absolute host path, as `"$PWD/boe-data"` does: some Docker versions refuse a relative one. `podman unshare` is for rootless Podman. With Docker or rootful Podman, use `sudo chown 10001:10001 "$PWD/boe-data"`. The bind-mount commands were not run for this page.

## Environment variables

The image sets these. You can override any of them with `-e NAME=value`.

| Variable | Value in the image |
|---|---|
| `BOE_INSIGHTS_TRANSPORT` | `http` |
| `BOE_INSIGHTS_HOST` | `0.0.0.0` |
| `BOE_INSIGHTS_PORT` | `8000` |
| `BOE_INSIGHTS_DATA_DIR` | `/data/saved-searches` |
| `BOE_INSIGHTS_CACHE_DIR` | `/data/cache` |
| `FASTMCP_HOME` | `/data/fastmcp` |

All the other settings work as on the other pages, passed with `-e`: the [HTTP settings](http.md#every-http-setting) (allowed hosts and origins, call limit), the pacing settings (`BOE_INSIGHTS_MIN_INTERVAL`, `BOE_INSIGHTS_MAX_CONCURRENCY`) and the [GitHub login settings](github-login.md#settings).

If you change `BOE_INSIGHTS_PORT`, change the right side of `-p` to match. The health check follows the variable.

Put secrets (the GitHub client secret and the signing key) in an environment file rather than on the command line, so they do not appear in your shell history or in `ps`:

```bash
podman run --rm --name boe-insights -p 127.0.0.1:8000:8000 --env-file boe.env -v boe-insights-data:/data ghcr.io/davidbejar/boe-insights-mcp:0.1.1
```

Keep that file private (`chmod 600 boe.env`).

## Stop, logs, update

```bash
podman logs boe-insights     # server log
podman stop boe-insights     # clean shutdown; the server is the main process and gets the signal
```

These commands use the name given with `--name boe-insights`, as in every `podman run` command on this page.

To update, pull or build the new image and start a new container with the same volume.

## What was tested

- The image was built for linux/arm64 and linux/amd64. The arm64 image was run in open HTTP mode.
- The published `0.1.0rc1` image was pulled and run with Podman on macOS arm64 on 2026-11-26, with the lock-down flags above, and `/health` answered `{"status":"ok"}`. Podman showed no health check for it, as described above.
- The same image run with the `--health-cmd` options above under Podman, on the same day: `podman ps` showed it as healthy.

Not tested:

- The amd64 image was only built and checked to import, never run.
- The health check under Docker. That Docker applies it rests on the image configuration containing it.
- Sign-in (GitHub login) against the container image.
- The bind-mount commands above.

## See also

- [Run over HTTP](http.md)
- [GitHub login](github-login.md)
- [Security and operations](../operating.md)
