# AMP

AMP is a Python-native APT repository manager aimed at single-node, self-hosted use cases. This repository now includes the foundation slice, mirror ingestion, local repositories, immutable snapshots, filesystem publish/rollback, and integrity verification: packaging, CLI scaffolding, configuration-first workflows, structured logging primitives, SQLite bootstrap with migrations/locks, config-defined mirror persistence with ordered fallback sources, file/http/https/rsync transport abstraction, mirror sync into a content-addressed pool, local `.deb` ingestion and mirror import, snapshot creation/diffing, and atomic publication switching through symlink swaps.

## Installation and configuration

1. Install AMP with **uv** and configure client hosts by following [`docs/installation.md`](docs/installation.md).
2. Review the bootstrap/effective config flow, the difference between `amp init` and `amp install`, the default `amp.toml`, and the optional sections in [`docs/configuration.md`](docs/configuration.md).
3. For trusted upstream mirrors, import the upstream archive keys into a dedicated keyring and set `trusted_keyring` on the mirror definition.
4. For signed publications, create or select a GPG signing key, enable `[signing]` in `amp.toml`, and distribute the public key plus `sources.list.d` entry to clients.

## Implemented commands

1. `amp init` is the minimal/manual bootstrap path: it writes a starter TOML configuration, imports it into the canonical database-backed config store on first use, creates runtime directories, and bootstraps the SQLite database.
2. `amp install` is the scaffolded/operator path: it covers the same core bootstrap/import work as `init`, but also creates bootstrap/config artifacts and generates current-user deployment assets such as the automation service/timer, log rotation service/timer plus config, a starter automation script, an Nginx example for the published repository, and an optional user-scoped API service. Those generated long-lived assets intentionally point at the bootstrap config because it is the stable locator for the canonical DB-backed config.
3. `amp uninstall` previews or removes AMP runtime state and generated deployment files, requires an explicit `--execute` confirmation before destructive cleanup, and pre-cleans published output before deleting the runtime tree.
4. `amp config validate` loads the effective configuration and returns aggregated validation errors.
5. `amp config show` renders the normalized effective configuration with sensitive values redacted, and `amp config import`, `amp config export`, and `amp config sync` reconcile between the canonical DB-backed config document and TOML files.
6. `amp mirror create`, `amp mirror edit`, `amp mirror list`, `amp mirror show`, `amp mirror sync`, `amp mirror update`, `amp mirror drop`, `amp mirror purge`, and `amp mirror sync-status` manage config-backed mirrors, including suite-list expansion into derived mirror names such as `debian-trixie`, optional `security_url` support for merging `<suite>-security` content from a separate archive, channelized mirror config for isolated `main` / `updates` / `security` / `backports` mirrors with different transports, grouped parent/channel text output in `mirror list`, preview-first destructive cleanup in `mirror purge`, and Aptly-style step progress with `step x/y`, byte-aware download tracking, remaining bytes, and per-step elapsed time for long-running sync phases.
7. `amp repo create`, `amp repo list`, `amp repo show`, `amp repo remove`, `amp repo import-mirror`, `amp repo add-file`, and `amp repo remove-package` manage local repositories on the shared content-addressed pool.
8. `amp snapshot create`, `amp snapshot list`, `amp snapshot show`, `amp snapshot diff`, and `amp snapshot drop` create immutable snapshot points from mirrored or local repository state, compare them by package/version, list snapshots globally or for a mirror selector with `--for-mirror`, remove snapshot metadata when no publication still references it, can drop one or more snapshots by exact name or by concrete/channel/parent mirror selector, and can also reuse the shorthand naming flow with commands such as `amp snapshot drop 20260609 --from-mirror debian`.
9. `amp publish apply`, `amp publish switch`, `amp publish list`, `amp publish show`, `amp publish revisions`, `amp publish rollback`, `amp publish cleanup`, and `amp publish drop` generate filesystem-backed APT output from one or more snapshots, so Debian-style roots can publish `bookworm`, `bookworm-updates`, `bookworm-security`, and `bookworm-backports` side by side under one shared `pool/`; `publish apply` can create or replace a publication, writes Debian-style `Packages` / `Sources` metadata with `.gz` and `.xz` variants plus component-level `Release` files under each `binary-*` / `source` directory, `publish switch` explicitly replaces the snapshots attached to an existing publication in place, `publish list --for-mirror` filters active publications by the mirrors that back their current snapshots, `publish revisions` shows which history entries are still valid rollback targets, `publish cleanup` prunes broken or explicitly selected inactive revisions, `publish apply` can also derive the matching snapshot set from a parent mirror plus suffix, snapshot drops automatically clean stale publication revision history that references removed snapshots, `--progress` shows staged publish progress on stderr, and signing still emits `InRelease` / `Release.gpg` when enabled.
10. `amp api serve` runs the Granian-hosted FastAPI service, exposing version/health/readiness, effective config, deployment settings/assets, mirrors, repos, snapshots, publications, and task/event history over HTTP.
11. `amp serve` runs a simple Python HTTP server rooted at `publish_path` so published repositories can be tested quickly; it is explicitly for local testing only and not for production use.
12. `amp backup create`, `amp backup restore`, and `amp reconcile` cover metadata backup/restore and filesystem-vs-database drift detection. Unnamed backups retain the newest three by default; named backups are exempt.
13. `amp maintenance repair` safely repairs publication root/path drift, publication symlink drift, stale running operations, stale staging/temp artifacts, and optionally prunes orphaned revision directories.
14. `amp db cleanup` removes unreferenced package-pool metadata and files with a fast DB-driven default path, optional `--scan-orphans` full pool walk for stray on-disk files, `--progress` for long-running cleanup visibility, responsive Ctrl-C cancellation, and `--dry-run` / `--verbose` support for review-first cleanup passes; `amp db reset` provides a preview-first destructive reset that recreates the SQLite metadata, reindexes valid pool blobs from disk, resyncs configured mirrors, and can show stage-based stderr progress with `--progress`.
15. `amp verify` checks SQLite integrity, foreign keys, pool blob checksums, mirror/repository/snapshot package references, publication roots, and orphaned pool files; `amp verify --progress` adds stage-based stderr progress, including byte-aware blob checksum progress for large pool artifacts.

## Current architecture decisions

1. Python 3.11+ is required so AMP can rely on the standard-library `tomllib`.
2. `argparse` is used for the initial CLI to keep the runtime dependency-free.
3. SQLite is initialized with WAL mode, foreign keys, migration tracking, operations/events tables, and a SQLite-backed lock manager seam.
4. Logging is implemented as a structured abstraction with bound context and key-based redaction so future workflows can add richer operational events without replacing the interface.

## Near-term roadmap

1. Large-mirror sync hardening, including more incremental transport behavior and lower memory pressure during planning
2. Higher-level restore/reconcile repair automation beyond the current explicit maintenance actions
3. Longer-term enhancements from the PRD backlog such as remote storage and richer service interfaces

## Automation notes

1. `amp reconcile` exits `0` when the runtime is clean.
2. `amp reconcile` exits `7` (`MAINTENANCE_REQUIRED`) when drift is detected.
3. `amp maintenance repair` exits `0` when all selected repairs succeed and no actionable findings remain.

## Additional documentation

1. [`docs/installation.md`](docs/installation.md) - installing AMP with uv, creating trusted mirror keyrings, enabling publication signing, and configuring client APT keyrings/sources.
2. [`docs/configuration.md`](docs/configuration.md) - the default `amp.toml`, every default section, and the optional mirror keys that can be added.
3. [`docs/api.md`](docs/api.md) - current FastAPI endpoints plus the built-in `/api`, `/api/docs`, `/api/redoc`, and `/api/openapi.json` entrypoints.
4. [`docs/usage.md`](docs/usage.md) - command-by-command CLI reference, examples, and common usage scenarios.
5. [`docs/transport-support.md`](docs/transport-support.md) - supported source transports and current transport limitations.

## Cutting a release

Install a release GitHub App on this repository with write access to contents and pull requests.
Set the `RELEASE_APP_ID` Actions variable and the `RELEASE_APP_PRIVATE_KEY` Actions secret.
The app opens the release PR so it triggers the normal CI checks without a branch protection bypass.

1. In **Actions > Release**, run the workflow from `main` and choose `patch`, `minor`, or `major`.
2. Review the `release-bump/vX.Y.Z` PR, which updates `pyproject.toml` and `uv.lock`. Merge it after CI passes.
3. The workflow tags the merged commit and creates a GitHub Release with a wheel and source distribution. It does not publish to PyPI or upgrade existing installations.

If dispatch pushes a branch but fails to open the PR, open a PR from that branch into `main`. If publishing fails after merge, rerun the failed release job; it will reuse a tag that points at the same commit.

## Running checks

Install Python 3.11 and 3.13 (for example with `uv python install 3.11 3.13`) and
the system tools in the [installation prerequisites](docs/installation.md#prerequisites).
The test suite starts an rsync daemon on loopback; it does not require an external mirror.

```bash
uv sync --locked --extra dev
uv run tox
```

Target specific environments with:

```bash
uv run tox -e py313
uv run tox -e ruff,mypy
```
