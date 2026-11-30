# AMP improvement plan

**Status:** Implemented on `copilot/amp-improvements`; not deployed. The original review covered `main` at `481ac5e`. The accompanying `uv.lock` update aligns the lock with AMP 0.2.3 and advances the lockfile revision without changing resolved dependencies.

**Baseline:** `uv run --no-sync tox` passed all 178 tests on Python 3.13; Ruff and mypy passed. `uv lock --check --offline` passed against the working-tree lockfile. Python 3.11 was not available locally. Findings 1-4 below were reproduced with temporary local repositories or databases, without external mirrors.

The existing architecture is a good fit for a single-node operator: SQLite, a content-addressed pool, immutable snapshots, and symlink-based publication. Keep it. The priority is making those boundaries reliable when two jobs overlap or a write fails.

## P1: Protect the last known-good state

### 1. Give each writer a unique lock lease

**Finding:** [Mirror sync](../src/amp/mirror_sync.py#L462-L475) uses `sync-{mirror_name}` as the owner. The [lock manager](../src/amp/storage.py#L1658-L1714) lets the same owner reacquire a live lock. Two connections using the sync owner both acquired it; the second could release it while the first still held its lease. Publication and other writers also use deterministic owners. Separately, long operations acquire once, so a live owner can outlast the default 600-second TTL.

**Change:** Use a fresh owner token per invocation at existing lock call sites, and centralize release on all exit paths. For long-running sync and publication work, renew only a lease that is still owned and unexpired. Guard finalization against lost ownership so an expired run cannot activate stale results after a replacement starts. Keep automatic recovery after a process dies.

**Acceptance:** Two invocations for the same resource cannot both proceed; an unrelated resource still can. Test renewal, expiry and takeover with a controlled clock, and prove that the old owner can neither release the replacement's lock nor commit changes. Log conflicts and lease loss with resource and operation IDs.

### 2. Make publish/switch/rollback recoverable across SQLite and the symlink

**Finding:** [Publish/switch](../src/amp/snapshot_publish.py#L992-L1006) and [rollback](../src/amp/snapshot_publish.py#L1223-L1241) move the served symlink before updating SQLite. In a local test, an injected history-write failure made `publish switch` exit nonzero while the live link moved to revision 2 and `publish show` still reported revision 1. [Reconcile](../src/amp/backup_ops.py#L612-L637) can flag a mismatch for a recorded publication, but the operation does not restore the pointer on failure.

**Change:** Use one activation path for apply, switch, and rollback. Make SQLite's last committed revision authoritative; record a durable activation intent so interrupted operations can be reconciled, including first publish with no previous link. Restore the prior link on a pre-commit error and distinguish post-commit reporting errors from failed activation. Keep the final symlink swap atomic for APT clients and reuse the existing repair workflow for crash recovery.

**Acceptance:** Inject errors before and after the link swap and verify the link, active revision, history, and reported outcome agree. Cover first publish, switch, rollback, and recovery after interruption. Recovery must be idempotent and preserve valid rollback targets. Document what operators will see and which recovery action to take.

### 3. Commit one mirror catalog generation at a time

**Finding:** [Sync finalization](../src/amp/mirror_sync.py#L894-L939) replaces indexes, binary packages, source packages, and provenance in separate calls. The [storage helpers](../src/amp/storage.py#L1140-L1232) commit independently. When source-package persistence was made to fail, the operation reported `failed` but the stored binary package had already moved from version 1.0 to 2.0.

**Change:** Stage downloads and verification outside SQLite's write transaction. Commit the catalog, pool references, cohort/provenance, and last-success record together through a single storage entry point; don't nest helpers that commit. Keep failure reporting separate from the active catalog, and define how verified but unreferenced downloads are reused or reclaimed without touching blobs needed by another run.

**Acceptance:** An injected late failure leaves package versions, indexes, source metadata, provenance, and last-success timestamp unchanged while still recording the failed attempt. A retry advances them together. Preserve rsync fallback, retry/resume behavior, and parallelism; keep file/HTTP/HTTPS coverage.

### 4. Mutate the canonical config, not an export copy

**Finding:** [The config contract](configuration.md#bootstrap-and-sync-behavior) makes SQLite canonical. But [mirror mutations](../src/amp/mirror_ops.py#L68-L83) edit the configured TOML file and re-import it, and [deployment updates](../src/amp/deployment.py#L225-L250) do the same. Importing an alternate file and then running `mirror create` succeeded but silently reverted an unrelated mirror's suite to the stale export value. Also, [config import](../src/amp/deployment.py#L197-L216) commits before validating deployment targets.

**Change:** Read, transform, and validate the latest canonical TOML as one guarded mutation shared by CLI and API. Preserve TOML comments, relative-path resolution, and existing JSON contracts. Keep explicit import/export commands. For commands that already refresh TOML, recommend refreshing it atomically only when there are no unimported edits; otherwise report the conflict rather than overwriting either side. Preflight deployment targets before committing and report separately if generated assets still need a refresh after a successful commit.

**Acceptance:** Test import from a non-default file (including a different directory) followed by mirror CRUD and API deployment updates. Unrelated settings must survive, concurrent edits must not silently overwrite each other, and invalid input or colliding targets must leave the canonical document unchanged.

## P2: Make validation and installation repeatable

### 5. Exercise the supported Python floor and the installed package in CI

**Finding:** [`pyproject.toml`](../pyproject.toml#L5-L26) declares Python 3.11+, but [`tox.ini`](../tox.ini#L1-L22) defaults to Python 3.13 and there is no tracked CI workflow. `httpx2` also has different lower bounds in the dev extra and tox. Editable-package tests do not check the wheel entry point.

**Change:** Add a Linux CI job for Python 3.11 and 3.13, using the existing tox checks and the system tools needed by the local rsync fixtures. Use one source for test dependency requirements and check lockfile freshness. Build and install a wheel in a clean environment and smoke-test `amp --help` and `amp init` in a temporary directory. Document the same commands and prerequisites for contributors.

**Acceptance:** Both Python jobs pass from a clean checkout, lint and types run once, and the wheel smoke test does not import from the source tree. No external APT mirror or privileged systemd service is needed.

### 6. Surface a missing logrotate prerequisite during setup

**Finding:** The [installation prerequisites](installation.md#prerequisites) omit `logrotate`, but the [managed deployment steps](installation.md#option-b-generate-bootstrap-plus-deployment-assets-with-amp-install) enable its timer. If the binary is missing, [unit generation](../src/amp/deployment.py#L861-L865) falls back to `/usr/bin/env logrotate`; rendering can pass while the managed job cannot run.

**Change:** Document `logrotate` for managed log rotation, add it to the Debian/Ubuntu setup command, and emit an actionable installer notice when it cannot be resolved. Keep artifact-only installation possible on hosts that intentionally lack it.

**Acceptance:** Cover present and absent tooling in installer tests, check the rendered unit and JSON notices, and verify that the documented prerequisites match the managed-service setup.

## P3: Reduce maintenance cost after behavior is pinned

### 7. Make API inspection read-only

**Finding:** The [readiness route](../src/amp/api.py#L144-L152) runs migrations, and the mirror GET routes run [mirror reconciliation](../src/amp/api.py#L320-L350) on the request path. Reconciliation upserts mirror state, so polling a supposedly read-only endpoint can contend with writers.

**Change:** Separate canonical config lookup and schema checks from bootstrap and migration. Use the existing read-only SQLite connection path for inspection; perform mutations at explicit initialization, import, or maintenance boundaries. Define the read result for configured mirrors without runtime state and keep responses fresh after config changes.

**Acceptance:** Repeated GETs on an initialized database do not write; readiness reports unavailable when setup is incomplete rather than repairing it. Preserve the existing response contracts where the prior behavior was already well-defined.

### 8. Extract narrow workflow and command seams

**Finding:** [`sync_mirror`](../src/amp/mirror_sync.py#L442-L991) combines cohort admission, index parsing, dispatch, progress reporting, persistence, and operation history. [`build_parser`](../src/amp/cli.py#L95-L810) registers every command in one function, while `main` already provides a small, centralized dispatch and error boundary.

**Change:** After the mirror transaction is covered by regression tests, extract typed phases for verified index planning and catalog finalization; keep transport, retry, and progress policies where they are. Separately, move CLI registration and handlers one command family at a time, starting with publish, while retaining `amp.cli:run`, the existing parser behavior, and common error handling. Avoid a rewrite or a new CLI framework.

**Acceptance:** Existing rsync cohort, artifact integrity, and parallelism tests pass without network access beyond loopback. Preserve command help, flags/defaults, exit codes, JSON shapes, and progress on stderr.

## Impact on existing installs

- **Normal upgrades:** No reinstall, database reset, full mirror resync, or APT client changes are planned. Preserve existing config keys and paths, pool data, snapshots, publication URLs, and signing settings. The lockfile update itself does not change installed AMP services.
- **Database migration and rollback:** Publication recovery adds SQLite schema version 5. An in-place test upgraded a repository made by the original schema-4 CLI, kept its current served metadata and publication history, and successfully rolled back to an existing revision. Before deploying, pause scheduled and manual writers, back up SQLite and config with `amp backup create`, and preserve publication state separately. After installing the new CLI, run `amp config show --config PATH` to apply the migration, then verify `amp reconcile --config PATH` before resuming automation and restarting the API. Older AMP versions reject schema 5; downgrading requires restoring the matching pre-upgrade state, not just reinstalling the old binary.
- **Intentional behavior changes:** A second writer for the same resource will be blocked instead of sharing the lease. Config mutations may report a conflict if there are unimported TOML edits; the operator can explicitly import them before retrying. An uninitialized API will report not ready rather than repairing state during a GET. The logrotate notice adds no new requirement unless the operator uses the managed rotation timer.

## Suggested review order

Merge the lock fix first; it is a prerequisite for relying on exclusivity during mirror finalization and publication recovery. Review those two fixes separately. Canonical config, CI, and the installer prerequisite can proceed independently, with config's shared mutation guard reviewed before read-only API work. Leave the structural refactors until the behavioral regression tests are in place, and use separate PRs for independent work.

For behavior changes, extend the existing pytest fixtures with temporary repositories, keep CLI/API compatibility checks focused, and add diagnostic events through AMP's structured logger with existing redaction. Avoid changing configuration keys, release/signing formats, or transport defaults unless an individual fix explicitly requires it.
