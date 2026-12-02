# Releases

How a Keyladder release is cut, what the release pipeline does, and how anyone can verify what it
published. The workflows are `.github/workflows/release.yml` (runs on version tags) and
`.github/workflows/publish-pypi.yml` (manual, optional).

> **Status.** `ci.yml` runs on every push and pull request and is green. Both release workflows are linted
> (`actionlint` with `shellcheck`, and the GitHub workflow JSON schema), and `release.yml` reuses `ci.yml`,
> but the first real release is still the release jobs' first run: read its logs.

The PyPI project page shows `README.md` with its relative links and images rewritten to absolute GitHub
URLs at build time (`hatch-fancy-pypi-readme`, configured in `pyproject.toml`). Check the result with
`uv build` and `uvx twine check dist/*` before a release.

## Cutting a release

1. **Start from a green `main`.** CI (`ci.yml`) must pass: tests on Linux and Windows, PostgreSQL, the
   dashboard, Playwright, audits, the Docker smoke test and the secret scan.
2. **Pick the version** ([semantic versioning](https://semver.org/); before 1.0 a minor bump may break
   things). Pre-releases use Python's spelling: `0.2.0rc1`, tag `v0.2.0rc1`.
3. **Update the files in one pull request**:
   - `pyproject.toml`: `version = "0.2.0"`, then `uv lock` (the lock records the project version);
   - `CHANGELOG.md`: rename `## [Unreleased]` to `## [0.2.0] - YYYY-MM-DD` and start a new empty
     `## [Unreleased]` above it. The release notes are this section, word for word; the release fails
     if it is missing.
4. **Merge, then tag the merge commit.** Either click **Actions → Release → Run workflow**, keep the branch
   on `main` and enter the tag (`v0.2.0`): the workflow checks it equals `v` + the version in
   `pyproject.toml`, builds, tests and scans `main`'s latest commit, and creates the tag with the release. Or tag locally and push the tag:

   ```bash
   git switch main && git pull --ff-only
   git tag -s v0.2.0 -m "Keyladder 0.2.0"     # -s signs the tag; use -a if you have no signing key
   git push origin v0.2.0
   ```

5. **Watch the "Release" workflow.** When it is green, the GitHub Release, the image and the
   attestations exist. If a job fails, nothing has been tagged in the registry (see below). Fix the
   problem on `main`, then move the tag (`git tag -f`, `git push -f origin v0.2.0`) or, better, cut
   `0.2.1`.
6. **Optional: publish to PyPI** with the manual workflow (below).

## What the pipeline does

`release.yml` runs for pushed tags that start with `v`, and from the Actions tab ("Run workflow" on `main`).

| Job | What it does | Fails when |
|---|---|---|
| `ci` | Runs all of `ci.yml` on the tag (it is a reusable workflow): ruff, mypy, pytest with the coverage floor, OpenAPI drift, PostgreSQL tests, dashboard lint/type/test/build, Playwright, `pip-audit`, `bandit`, `npm audit`, the Docker smoke test and gitleaks. | Any check fails. |
| `tag` | Uses the pushed tag; a manual run checks the requested tag; the `release` job creates it on the tested commit, together with the GitHub Release, so a failed run leaves no tag. | A manual run is not on `main`, the tag is not `v` + the `pyproject.toml` version, or the tag exists. |
| `dist` | Checks that the tag equals `v` + the version in `pyproject.toml`, builds the dashboard, runs `uv build` (sdist and wheel) and checks the wheel contains the dashboard. | The version does not match the tag, or the build fails. |
| `image` | Builds the image for `linux/amd64` with **digest-pinned base images** (build args, see below) and `KEYLADDER_BUILD_SHA` set to the tagged commit (shown by `GET /version`). Pushes it to `ghcr.io/<owner>/keyladder` **by digest only**: no tag points at it yet. | The build fails. |
| `scan` | Trivy scans that exact digest (OS packages and Python libraries). Runs with a read-only token. | Any HIGH or CRITICAL vulnerability that has a fixed version. Unfixed ones are reported, not fatal. |
| `publish` | Tags the scanned digest `X.Y.Z`, plus `X.Y` and `latest` for final (non-pre-) releases. Generates an SPDX SBOM with syft (`anchore/sbom-action`). Attaches a SLSA build-provenance attestation and an SBOM attestation to the image (stored in GHCR next to it) and a provenance attestation to the sdist and wheel. | |
| `release` | Creates the GitHub Release with the sdist, the wheel and `keyladder-X.Y.Z.spdx.json`, using the CHANGELOG section as notes plus the image reference and digest. Marks pre-releases. | The CHANGELOG section is missing. |

Because the image is tagged only after the scan, a vulnerable build never gets a version tag. The
untagged digest stays in GHCR; delete it from the package page if you like.

Nothing is published to PyPI automatically.

Third-party actions in the release workflows are pinned by commit SHA, with the version in a comment.
Dependabot (`.github/dependabot.yml`) proposes updates weekly for Python, npm, GitHub Actions and Docker.

## Base images

`Dockerfile` names its bases with build args whose defaults are tags (`python:3.12-slim-bookworm`, …).
Local builds, compose and the CI smoke test use those tags. `release.yml` overrides them with the
digest-pinned values in its `env:` block, so every published image is built from bases that were
reviewed in a pull request:

```yaml
env:
  NODE_IMAGE: node:22.12-bookworm-slim@sha256:…
  PYTHON_IMAGE: python:3.12-slim-bookworm@sha256:…
  UV_IMAGE: ghcr.io/astral-sh/uv:0.11.32@sha256:…
```

The digests are the multi-architecture index digests. To refresh them (for example after a Trivy
failure that a newer base image fixes), look them up and update the three lines in one pull request:

```bash
docker buildx imagetools inspect python:3.12-slim-bookworm --format '{{json .Manifest.Digest}}'
docker buildx imagetools inspect node:22.12-bookworm-slim --format '{{json .Manifest.Digest}}'
docker buildx imagetools inspect ghcr.io/astral-sh/uv:0.11.32 --format '{{json .Manifest.Digest}}'
```

When you change a tag (a newer Node or uv), change the Dockerfile default in the same pull request, so
local builds and releases use the same version.

To reproduce a release build locally, pass the same values:

```bash
docker build \
  --build-arg NODE_IMAGE='node:22.12-bookworm-slim@sha256:…' \
  --build-arg PYTHON_IMAGE='python:3.12-slim-bookworm@sha256:…' \
  --build-arg UV_IMAGE='ghcr.io/astral-sh/uv:0.11.32@sha256:…' \
  --build-arg KEYLADDER_BUILD_SHA="$(git rev-parse v0.2.0^{commit})" \
  -t keyladder:verify .
```

## Verifying a release

You need the [GitHub CLI](https://cli.github.com/) (`gh` 2.49 or newer) for attestations. Replace
`OWNER` with the repository owner and `0.2.0` with the version.

**Image provenance.** This proves the image was built by `release.yml` in this repository, from the
tagged commit:

```bash
gh attestation verify oci://ghcr.io/OWNER/keyladder:0.2.0 \
  --repo OWNER/keyladder \
  --signer-workflow OWNER/keyladder/.github/workflows/release.yml
```

Check that the output shows the expected source ref (`refs/tags/v0.2.0`) and commit. Then always run
the image by digest, not by tag:

```bash
docker buildx imagetools inspect ghcr.io/OWNER/keyladder:0.2.0 --format '{{json .Manifest.Digest}}'
docker run … ghcr.io/OWNER/keyladder@sha256:<that digest>
```

The digest is also in the release notes.

**Image SBOM.** The SBOM attestation binds the SBOM to the image digest:

```bash
gh attestation verify oci://ghcr.io/OWNER/keyladder:0.2.0 \
  --repo OWNER/keyladder \
  --predicate-type https://spdx.dev/Document/v2.3
```

The same SBOM is attached to the GitHub Release as `keyladder-0.2.0.spdx.json`. To scan it yourself
(for example, again after a new advisory):

```bash
gh release download v0.2.0 --repo OWNER/keyladder --pattern '*.spdx.json'
grype sbom:keyladder-0.2.0.spdx.json        # or: trivy sbom keyladder-0.2.0.spdx.json
```

**Python packages.** The sdist and wheel on the release (and on PyPI, when published from them) have
their own provenance attestations:

```bash
gh release download v0.2.0 --repo OWNER/keyladder --pattern '*.whl' --pattern '*.tar.gz'
for f in keyladder-0.2.0*; do
  gh attestation verify "$f" --repo OWNER/keyladder \
    --signer-workflow OWNER/keyladder/.github/workflows/release.yml
done
```

**`/version`.** A running container reports the commit it was built from:

```bash
curl -s http://127.0.0.1:8787/version
```

`git_sha` must equal the tagged commit.

## Publishing to PyPI

PyPI publishing is optional and manual. `publish-pypi.yml` runs only from **Actions → Publish to PyPI
(manual) → Run workflow**, with the tag as input. It downloads the sdist and wheel from that GitHub
Release, checks their build-provenance attestations, and uploads exactly those files with
[trusted publishing](https://docs.pypi.org/trusted-publishers/) (OIDC; no API token is stored).

It **will fail until the repository owner has set it up**, once:

1. On PyPI, add a trusted publisher (or a "pending publisher" for a new project) for project
   `keyladder` with this repository, workflow file `publish-pypi.yml` and environment `pypi`.
2. In the repository settings, create the environment `pypi`, preferably with required reviewers, so
   each publish waits for an approval.

A version on PyPI cannot be replaced, only yanked; check the GitHub Release first.

## Coverage floor

CI measures line coverage of `src/keyladder` on one matrix entry (Ubuntu, Python 3.12) and fails under
the `--cov-fail-under` value in `ci.yml` (85 %). The floor is set a few points under the value measured when
it was introduced (88.4 % on 2026-11-30, with the PostgreSQL-only tests skipped), so normal changes do not trip it but a large untested addition does. Raise it when
coverage rises. Do not lower it to get a pull request through; add tests instead. To measure locally:

```bash
uv run pytest -q --cov=keyladder --cov-report=term-missing:skip-covered
```

## Secret scanning

The `secrets` job runs gitleaks (`gitleaks/gitleaks-action`, gitleaks 8.24.3) with `.gitleaks.toml`.
That file keeps the default rules and allowlists only fake fixture values (values that contain `FAKE`,
`NOT-A-REAL`, `DEMO-`, `EXAMPLE` or obvious sequences such as `0123456789`/`abcdef`) and the
`generic-api-key` heuristic inside test code. To run the same scan locally over the whole history:

```bash
gitleaks git --redact --config .gitleaks.toml .
```

If it finds a real secret, the commit is not the problem to fix first: revoke and rotate the secret
(`docs/operations.md`, "Runbook: leaked provider key"), then clean up.
