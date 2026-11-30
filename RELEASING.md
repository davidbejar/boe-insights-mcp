# Releasing

How a release of `boe-insights-mcp` is made. Pushing a tag that starts with `v` runs
`.github/workflows/release.yml`, which builds the package, publishes it to PyPI, pushes the
container image to GHCR, creates the GitHub release and, for final versions only, deploys the
documentation site and publishes the server to the official MCP Registry.

The image is built from the wheel that goes to PyPI, not from source. It carries a build
provenance attestation and an SBOM.

## One-time setup

Do steps 1 and 2 before the first tag (including the `0.1.0rc1` pre-release). Steps 3 and 4 are
needed only before the first final version (`0.1.0`), because pre-releases do not deploy the site.

1. **GitHub environment `pypi`. Create it BEFORE the first tag.** GitHub creates a missing
   environment automatically, with no protection, so a tag pushed first would publish to PyPI
   without any review. In the repository open Settings -> Environments -> New environment, named
   `pypi`, then:
   - Tick "Required reviewers" and add the repository owner. Leave "Prevent self-review"
     UNTICKED: the owner is the only collaborator and could otherwise never approve a release.
   - Under "Deployment branches and tags" choose "Selected branches and tags" and add a rule of
     ref type Tag with the pattern `v*`, so only release tags can use the environment.
2. **PyPI trusted publisher.** On pypi.org, go to Your account -> Publishing and add a pending
   publisher with these values: project name `boe-insights-mcp`, owner `davidbejar`, repository
   `boe-insights-mcp`, workflow `release.yml`, environment `pypi`. No API token is used anywhere.
3. **Pages source** (before the first final release). Settings -> Pages -> "Build and
   deployment": set Source to "GitHub Actions".
4. **Let release tags deploy the site** (before the first final release). The `github-pages`
   environment restricts which refs may deploy. Open Settings -> Environments -> `github-pages`
   -> "Deployment branches and tags" (the "Deployment branches" dropdown, option "Selected
   branches and tags"), click "Add deployment branch or tag rule", set ref type to Tag and the
   name pattern to `v*`. Keep the existing rule for `main`. Without this, the site job is
   rejected.
5. **GHCR visibility** (after the first image push). The first push creates the package as
   private. Open the package (repository page -> Packages -> `boe-insights-mcp` -> Package
   settings) and change its visibility to Public so the image can be pulled without signing in.
   This cannot be undone: a public package cannot be made private again.
6. **Protect the release tags** (one-time, after this release process has been rehearsed). Create
   a tag ruleset: Settings -> Rules -> Rulesets -> New ruleset -> New tag ruleset.
   - Name: `protect-release-tags`.
   - Enforcement status: Active.
   - Target: include the pattern `refs/tags/v*`.
   - Rules: restrict deletions, restrict updates and block force pushes. In the API these are
     `deletion`, `update` and `non_fast_forward`.

   Creating a tag is still allowed. A released tag can no longer be moved or removed. To recover
   from a bad tag, see "If a release fails".
7. **MCP Registry login.** Nothing to create. The `registry` job logs in with GitHub OIDC, which
   proves that the repository belongs to `davidbejar`, so the name `io.github.davidbejar/...` is
   allowed. The PyPI README must contain the line `mcp-name: io.github.davidbejar/boe-insights-mcp`
   (it does, as an HTML comment): the registry reads it from PyPI to check that the package
   belongs to this server.

## For each release

1. Create a branch and bump `version` in `pyproject.toml`, then run `uv lock` so `uv.lock`
   matches. Bump `server.json` to the same version: the top-level `version` and the `version` of
   every entry in `packages`. Write the version in its normalised PEP 440 form (`0.1.0rc1`, not
   `0.1.0-rc1`); the workflow refuses anything else.
2. Update `CHANGELOG.md`: give the new version a section with its release date. The date is set
   in this pull request, because the tag goes on the merged commit.
3. Open a pull request and merge it once the checks pass. Besides the tests, lint and docs build,
   CI has a "Container image build" job: it builds the wheel, builds the image the way the
   release does (`WHEEL_STAGE=release-wheel`, without pushing), starts it with the lock-down
   flags and requires `/health` to answer, and also builds the default source path once.
4. Update `main`, then tag the merge commit and push the tag. The tag is the version with a `v`
   in front, for example `v0.1.0rc1` or `v0.1.0`:

   ```bash
   git switch main && git pull
   git tag v0.1.0
   git push origin v0.1.0
   ```

   The build job fails if the tag does not equal the version in `pyproject.toml`, if
   `server.json` has a different version, or if the tagged commit is not on `main`. All of this is
   checked before anything is published.
5. In the Actions tab, open the Release run and check that the build job is green. Before you
   approve the `pypi` environment, confirm that the commit the run shows is the head of `main`
   and that CI is green on it. Then approve.
6. Wait for the remaining jobs (image, GitHub release and, for a final version, the site and the
   registry job). The registry job runs last, after both PyPI and the image are done.

A version with an `a`, `b`, `rc` or `dev` part (for example `0.1.0rc1`) is a pre-release: the
GitHub release is marked as such, the image gets only its exact version tag (no `latest`, no
`MAJOR.MINOR`), the documentation site is not deployed, and nothing is published to the MCP
Registry. Post-releases (`0.1.0.post1`) are
not supported by the workflow yet; release a new patch version instead.

## After the release, check

- Package: `uvx boe-insights-mcp@<version> --help` runs from PyPI. (`uvx` ignores pre-releases
  unless the version is given exactly, as here.) Check the PyPI project page shows the README
  with its logo.
- Image: `podman pull ghcr.io/davidbejar/boe-insights-mcp:<version>`, then run it as described in
  the `Containerfile` header and request `http://127.0.0.1:8000/health`. Inside the container,
  `python -c "import importlib.metadata as m; print(m.version('boe-insights-mcp'))"` prints the
  version.
- Image attestation: verify that the image was built by this repository's release workflow:

  ```bash
  gh attestation verify oci://ghcr.io/davidbejar/boe-insights-mcp:<version> -R davidbejar/boe-insights-mcp
  ```

  The command fails if there is no valid attestation for the image digest. Exit status 0 means it
  verified. It may print nothing when it is not run in a terminal (in a script or a CI step), so
  check the exit status; add `--format json` to see what was verified: the source repository, the
  signer workflow (`release.yml@refs/tags/<tag>`), the SLSA provenance predicate and the image
  digest. The SBOM and the provenance are also stored in the registry next to the image.
- GitHub release: it exists for the tag, lists the sdist and wheel, and is marked pre-release when
  it should be.
- Site (final versions only): https://davidbejar.github.io/boe-insights-mcp/ shows the new build.
- MCP Registry (final versions only): open
  `https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.davidbejar/boe-insights-mcp`
  and check that the entry lists the new version.

## If a release fails

PyPI version numbers can never be reused, even after deleting a release or a file.

- If the `pypi` job did not start publishing (the build failed, or you rejected the review), fix
  the problem and delete the tag (`git push origin :refs/tags/vX.Y.Z`), then tag again. Once the
  ruleset from setup step 6 exists, `protect-release-tags` blocks this: first open Settings ->
  Rules -> Rulesets -> `protect-release-tags`, set Enforcement status to Disabled and save.
  Delete and re-push the tag, then set the status back to Active. Never leave it disabled. Until
  that ruleset exists, the tag can be deleted directly.
- If the PyPI upload fails part-way (some files uploaded, some not), that version is burned:
  release a new version.
- If the package was published and a later job (image, GitHub release, site, registry) failed, use
  "Re-run failed jobs" in the Actions tab. Never use "Re-run all jobs": it runs the publish step again and
  fails with "File already exists".
- A re-run uses the workflow file and `Containerfile` as they were at the tag, so it can only
  recover transient failures (a network error, a registry outage). A bug in the image job or the
  `Containerfile` needs a fix and a new version, because the image tag is already public. A bug
  in the `registry` job does not: see "The MCP Registry entry".

## The MCP Registry entry

A version entry in the MCP Registry cannot be changed once it is published. If `server.json` was wrong, fix it and release a new version. The build job checks
that `server.json` matches the release version before anything is published, to keep this from
happening.

If only the registry job failed (for example a network error), "Re-run failed jobs" is safe: the
registry checks that the package belongs to this server before it stores anything, and a version
that is already listed is rejected without changing the entry. Its "Wait until PyPI serves this
version" step may time out if PyPI or its CDN is slow; re-running is the fix.

If the job itself is broken (a bug in the workflow, or `mcp-publisher` failing), the listing can
be published by hand, so no new version is needed: PyPI and the image are already correct. From a
checkout of the tag (`git switch --detach vX.Y.Z`), with `mcp-publisher` installed at the version
pinned in `release.yml`:

```bash
mcp-publisher login github
mcp-publisher publish
```

`login github` asks you to authorise in the browser as `davidbejar`, the owner of the namespace.
Check the listing afterwards, as described above.

## Hardening in place, and what is not done

In place:

- Every action is pinned by full commit SHA; Dependabot proposes updates weekly
  (`.github/dependabot.yml`).
- uv is pinned in all workflows and its download is checked against a bundled checksum.
- Every pull request builds the container image the way the release does and starts it
  ("Container image build" in `ci.yml`).
- The release build fails if the wheel lacks the registry ownership marker, and the registry job
  waits until PyPI serves it.
- The base images in the `Containerfile` are pinned by digest, and so is the SBOM generator.
- The image is built from the same wheel that is published to PyPI.
- The image has a build provenance attestation (verify it as described above) and an SBOM.
- `mcp-publisher` is pinned to one release and verified with cosign before it runs.
- Release tags are protected by the `protect-release-tags` ruleset (once step 6 is done; the
  ruleset does not exist yet).

Not done:

- The image is not signed with a key or with cosign; only the GitHub attestation exists.
- There is no vulnerability scan of the image in the release workflow.
- The SBOM generator digest is not updated by Dependabot; refresh it by hand.

## Raising the uv version

uv is pinned by hand in the `Containerfile` and in three workflows, which must always agree. Dependabot is told to ignore the uv
image (`.github/dependabot.yml`), because it cannot update the workflows' `version:` input, and
setup-uv must bundle the SHA-256 for the version (`require-checksums: true`). To raise it:

1. Check that the setup-uv release pinned in the workflows lists the new version in its
   `known-checksums.json`; if not, raise setup-uv first.
2. Change `version:` in `.github/workflows/ci.yml` (the `test`, `docs` and `image` jobs),
   `.github/workflows/docs.yml` and `.github/workflows/release.yml`, and the comments next to them.
3. Change the `ghcr.io/astral-sh/uv:<version>@sha256:...` line in the `Containerfile`. Get the
   digest of the multi-architecture index as described in its header.
4. Run the "Container image build" job (open a pull request) before releasing.
