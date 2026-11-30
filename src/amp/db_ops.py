from __future__ import annotations

import json
import shutil
import signal
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig, ensure_runtime_paths
from .errors import IntegrityViolation, TransientOperationError
from .exit_codes import ExitCode
from .mirror_sync import sync_mirror
from .progress import ProgressBar
from .storage import (
    BlobRecord,
    SQLiteLockManager,
    apply_migrations,
    bootstrap_storage,
    connect_database,
    current_schema_version,
    delete_pool_blobs,
    finish_operation,
    list_known_pool_paths,
    record_event,
    record_operation_start,
    upsert_pool_blob,
)

_SQLITE_PROGRESS_HANDLER_OPS = 10_000
_HASH_BATCH_SIZE = 500


def run_db_cleanup(
    config: AppConfig,
    *,
    dry_run: bool,
    verbose: bool,
    scan_orphans: bool,
    logger: Any,
    progress: ProgressBar | None = None,
) -> dict[str, object]:
    ensure_runtime_paths(config)
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        logger.debug(
            "db.cleanup",
            "starting database cleanup",
            database_path=str(config.paths.database_path),
            dry_run=dry_run,
            scan_orphans=scan_orphans,
            verbose=verbose,
        )
        apply_migrations(connection)
        _assert_no_recent_running_operations(connection, config)
        lock_manager = SQLiteLockManager(connection)
        locks.enter_context(lock_manager.hold("db:cleanup", config, logger))
        operation_id = record_operation_start(
            connection,
            kind="db_cleanup",
            target="pool",
            detail={
                "dry_run": dry_run,
                "verbose": verbose,
                "scan_orphans": scan_orphans,
            },
        )
        try:
            total_steps = 2 + int(scan_orphans) + int(not dry_run)
            with _interruptible_sqlite_queries(connection) as cancelled:
                _prepare_cleanup_reference_table(
                    connection,
                    progress=progress,
                    step=1,
                    total_steps=total_steps,
                    is_cancelled=cancelled,
                )
                unreferenced_blob_count, planned_blob_bytes = _prepare_cleanup_blob_candidates(
                    connection,
                    progress=progress,
                    step=2,
                    total_steps=total_steps,
                )
                next_step = 3

                orphaned_files: list[str] = []
                planned_orphan_bytes = 0
                if scan_orphans:
                    known_paths = list_known_pool_paths(connection)
                    orphaned_files, planned_orphan_bytes = _scan_orphaned_pool_files(
                        config.paths.pool_path,
                        known_paths,
                        progress=progress,
                        step=next_step,
                        total_steps=total_steps,
                        is_cancelled=cancelled,
                    )
                    next_step += 1

                unreferenced_blobs = (
                    _list_cleanup_blob_candidates(connection) if verbose or dry_run else []
                )
                logger.debug(
                    "db.cleanup",
                    "planned cleanup candidates",
                    unreferenced_blob_count=unreferenced_blob_count,
                    orphaned_file_count=len(orphaned_files),
                    planned_blob_bytes=planned_blob_bytes,
                    planned_orphan_bytes=planned_orphan_bytes,
                )
                removed_blob_rows = 0
                removed_files = 0
                bytes_freed = planned_blob_bytes + planned_orphan_bytes if dry_run else 0
                if not dry_run:
                    removed_blob_rows, removed_files, bytes_freed = _remove_cleanup_candidates(
                        connection,
                        config.paths.pool_path,
                        orphaned_files=orphaned_files,
                        unreferenced_blob_count=unreferenced_blob_count,
                        progress=progress,
                        step=next_step,
                        total_steps=total_steps,
                        is_cancelled=cancelled,
                    )

            record_event(
                connection,
                operation_id=operation_id,
                phase="cleanup",
                level="INFO",
                message="completed database cleanup",
                context={
                    "dry_run": dry_run,
                    "orphaned_file_scan_performed": scan_orphans,
                    "unreferenced_blob_count": unreferenced_blob_count,
                    "orphaned_file_count": len(orphaned_files),
                    "bytes_freed": bytes_freed,
                },
            )
            payload: dict[str, object] = {
                "database_path": str(config.paths.database_path),
                "dry_run": dry_run,
                "verbose": verbose,
                "orphaned_file_scan_performed": scan_orphans,
                "unreferenced_blob_count": unreferenced_blob_count,
                "orphaned_file_count": len(orphaned_files),
                "removed_blob_row_count": 0 if dry_run else removed_blob_rows,
                "removed_file_count": 0 if dry_run else removed_files,
                "bytes_freed": bytes_freed,
            }
            if verbose or dry_run:
                payload["unreferenced_blobs"] = [
                    {
                        "sha256": blob.sha256,
                        "relative_path": blob.relative_path,
                        "size": blob.size,
                    }
                    for blob in unreferenced_blobs
                ]
                payload["orphaned_files"] = orphaned_files

            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "dry_run": dry_run,
                    "orphaned_file_scan_performed": scan_orphans,
                    "removed_blob_row_count": payload["removed_blob_row_count"],
                    "removed_file_count": payload["removed_file_count"],
                    "bytes_freed": bytes_freed,
                },
            )
            logger.info(
                "db.cleanup",
                "completed database cleanup",
                dry_run=dry_run,
                orphaned_file_scan_performed=scan_orphans,
                unreferenced_blob_count=unreferenced_blob_count,
                orphaned_file_count=len(orphaned_files),
                removed_blob_row_count=payload["removed_blob_row_count"],
                removed_file_count=payload["removed_file_count"],
                bytes_freed=bytes_freed,
            )
            return payload
        except KeyboardInterrupt as exc:
            if progress is not None:
                progress.abort("Cleanup interrupted")
            record_event(
                connection,
                operation_id=operation_id,
                phase="cleanup",
                level="WARNING",
                message="database cleanup interrupted",
                context={
                    "dry_run": dry_run,
                    "orphaned_file_scan_performed": scan_orphans,
                },
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(ExitCode.TRANSIENT_ERROR),
                detail={
                    "dry_run": dry_run,
                    "orphaned_file_scan_performed": scan_orphans,
                    "cancelled": True,
                    "error": "database cleanup interrupted",
                },
            )
            logger.warning(
                "db.cleanup",
                "database cleanup interrupted",
                dry_run=dry_run,
                orphaned_file_scan_performed=scan_orphans,
            )
            raise TransientOperationError("database cleanup interrupted") from exc
        except Exception as exc:
            if progress is not None:
                progress.abort(f"Step failed: {exc}")
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="database cleanup failed",
                context={
                    "dry_run": dry_run,
                    "orphaned_file_scan_performed": scan_orphans,
                    "error": str(exc),
                },
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={
                    "dry_run": dry_run,
                    "orphaned_file_scan_performed": scan_orphans,
                    "error": str(exc),
                },
            )
            logger.error(
                "db.cleanup",
                "database cleanup failed",
                dry_run=dry_run,
                orphaned_file_scan_performed=scan_orphans,
                error=str(exc),
            )
            raise


def run_db_reset(
    config: AppConfig,
    *,
    execute: bool,
    sync_mirror_metadata: bool,
    logger: Any,
    progress: ProgressBar | None = None,
) -> dict[str, object]:
    ensure_runtime_paths(config)
    database_artifacts = _database_artifacts(config.paths.database_path)
    existing_database_artifacts = [path for path in database_artifacts if path.exists()]
    publish_entries = _directory_entries(config.paths.publish_path)
    temp_entries = _directory_entries(config.paths.temp_path)
    pool_file_count = _pool_file_count(config.paths.pool_path)
    payload: dict[str, object] = {
        "database_path": str(config.paths.database_path),
        "database_exists": any(path.exists() for path in database_artifacts),
        "database_artifacts": [str(path) for path in existing_database_artifacts],
        "publish_entries_to_remove": publish_entries,
        "temp_entries_to_remove": temp_entries,
        "pool_file_count": pool_file_count,
        "mirror_count": len(config.mirrors),
        "mirror_names": sorted(config.mirrors),
        "metadata_dropped": ["repositories", "snapshots", "publications"],
        "sync_mirrors": sync_mirror_metadata,
        "planned": not execute,
    }
    if not execute:
        logger.info(
            "db.reset",
            "planned database reset",
            database_path=str(config.paths.database_path),
            database_artifact_count=len(existing_database_artifacts),
            publish_entry_count=len(publish_entries),
            temp_entry_count=len(temp_entries),
            pool_file_count=pool_file_count,
            sync_mirrors=sync_mirror_metadata,
        )
        return payload

    logger.debug(
        "db.reset",
        "starting database reset",
        database_path=str(config.paths.database_path),
        sync_mirrors=sync_mirror_metadata,
        pool_file_count=pool_file_count,
    )
    total_steps = 4 if sync_mirror_metadata else 3
    runtime_entry_total = len(existing_database_artifacts) + len(publish_entries) + len(temp_entries)
    removed_runtime_entry_count = 0

    def _advance_runtime_cleanup() -> None:
        nonlocal removed_runtime_entry_count
        removed_runtime_entry_count += 1
        if progress is None:
            return
        progress.advance(
            amount=1,
            detail=_progress_detail(removed_runtime_entry_count, runtime_entry_total, "entries"),
        )

    if progress is not None:
        progress.start_step(
            step=1,
            total_steps=total_steps,
            label="Removing runtime metadata",
            total=runtime_entry_total,
            detail=_progress_detail(0, runtime_entry_total, "entries"),
        )
    removed_database_artifacts = _remove_paths(
        database_artifacts,
        progress_callback=_advance_runtime_cleanup,
    )
    removed_publish_entries = _clear_directory_contents(
        config.paths.publish_path,
        progress_callback=_advance_runtime_cleanup,
    )
    removed_temp_entries = _clear_directory_contents(
        config.paths.temp_path,
        progress_callback=_advance_runtime_cleanup,
    )
    if progress is not None:
        progress.complete(
            label="Removed runtime metadata",
            detail=_progress_detail(removed_runtime_entry_count, runtime_entry_total, "entries"),
        )

    if progress is not None:
        progress.start_step(
            step=2,
            total_steps=total_steps,
            label="Bootstrapping database",
            total=1,
        )
    bootstrap_summary = bootstrap_storage(config)
    if progress is not None:
        progress.complete(
            label="Bootstrapped database",
            detail=f"schema {bootstrap_summary['schema_version']}",
        )

    pool_files = _pool_files(config.paths.pool_path)
    pool_total_files = len(pool_files)
    pool_total_bytes = sum(path.stat().st_size for path in pool_files)

    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        locks.enter_context(lock_manager.hold("db:reset", config, logger, renew=False))
        operation_id = record_operation_start(
            connection,
            kind="db_reset",
            target="state",
            detail={
                "sync_mirrors": sync_mirror_metadata,
                "removed_database_artifact_count": len(removed_database_artifacts),
                "removed_publish_entry_count": len(removed_publish_entries),
            },
        )
        try:
            reindexed_file_count = 0

            def _advance_reindex_bytes(amount: int) -> None:
                if progress is None:
                    return
                progress.advance(
                    amount=amount,
                    detail=_progress_detail(reindexed_file_count, pool_total_files, "files"),
                )

            def _mark_reindexed_file(processed_file_count: int, total_file_count: int) -> None:
                nonlocal reindexed_file_count
                reindexed_file_count = processed_file_count
                if progress is None:
                    return
                progress.advance(
                    amount=0,
                    detail=_progress_detail(processed_file_count, total_file_count, "files"),
                )

            if progress is not None:
                progress.start_step(
                    step=3,
                    total_steps=total_steps,
                    label="Reindexing pool blobs",
                    total=pool_total_bytes,
                    unit="bytes",
                    detail=_progress_detail(0, pool_total_files, "files"),
                )
            reindex_result = _reindex_pool_blobs(
                connection,
                config.paths.pool_path,
                pool_files=pool_files,
                progress_callback=_advance_reindex_bytes,
                file_complete_callback=_mark_reindexed_file,
            )
            if progress is not None:
                progress.complete(
                    label="Reindexed pool blobs",
                    detail=_progress_detail(reindexed_file_count, pool_total_files, "files"),
                )
            mirror_sync_results = (
                _sync_reset_mirrors(
                    config,
                    logger=logger,
                    progress=progress,
                )
                if sync_mirror_metadata
                else []
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "reindexed_blob_count": reindex_result["reindexed_blob_count"],
                    "ignored_pool_file_count": reindex_result["ignored_pool_file_count"],
                    "mirrors_synced": len(mirror_sync_results),
                },
            )
            result = payload | {
                "planned": False,
                "removed_database_artifacts": removed_database_artifacts,
                "removed_publish_entries": removed_publish_entries,
                "removed_temp_entries": removed_temp_entries,
                "bootstrap": bootstrap_summary,
                "schema_version": current_schema_version(connection),
                "reindexed_blob_count": reindex_result["reindexed_blob_count"],
                "reindexed_blob_bytes": reindex_result["reindexed_blob_bytes"],
                "ignored_pool_file_count": reindex_result["ignored_pool_file_count"],
                "ignored_pool_files": reindex_result["ignored_pool_files"],
                "mirrors_synced": len(mirror_sync_results),
                "mirror_sync_results": mirror_sync_results,
            }
            logger.info(
                "db.reset",
                "completed database reset",
                reindexed_blob_count=reindex_result["reindexed_blob_count"],
                ignored_pool_file_count=reindex_result["ignored_pool_file_count"],
                mirrors_synced=len(mirror_sync_results),
            )
            return result
        except Exception as exc:
            if progress is not None:
                progress.abort(f"Step failed: {exc}")
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"error": str(exc)},
            )
            logger.error("db.reset", "database reset failed", error=str(exc))
            raise


def _assert_no_recent_running_operations(connection, config: AppConfig) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=config.integrity.lock_ttl_seconds)
    running_rows = connection.execute(
        """
        SELECT id, kind, target, started_at
        FROM operations
        WHERE status = 'running'
        ORDER BY started_at
        """
    ).fetchall()
    active_rows = [
        row for row in running_rows if datetime.fromisoformat(row["started_at"]) >= cutoff
    ]
    if active_rows:
        running = ", ".join(
            f"{row['kind']}:{row['target'] or '-'} ({row['id']})" for row in active_rows
        )
        raise IntegrityViolation(
            f"recent operations are still running; stop them before cleanup: {running}"
        )


@contextmanager
def _interruptible_sqlite_queries(connection: sqlite3.Connection):
    cancellation_requested = False
    previous_handler = signal.getsignal(signal.SIGINT)

    def _handle_sigint(signum: int, frame: object) -> None:
        del signum, frame
        nonlocal cancellation_requested
        cancellation_requested = True
        connection.interrupt()

    def _sqlite_progress_handler() -> int:
        return 1 if cancellation_requested else 0

    signal.signal(signal.SIGINT, _handle_sigint)
    connection.set_progress_handler(
        _sqlite_progress_handler,
        _SQLITE_PROGRESS_HANDLER_OPS,
    )
    try:
        yield lambda: cancellation_requested
    except sqlite3.OperationalError as exc:
        if cancellation_requested and "interrupted" in str(exc).lower():
            raise KeyboardInterrupt() from exc
        raise
    finally:
        connection.set_progress_handler(None, 0)
        signal.signal(signal.SIGINT, previous_handler)


def _prepare_cleanup_reference_table(
    connection: sqlite3.Connection,
    *,
    progress: ProgressBar | None,
    step: int,
    total_steps: int,
    is_cancelled: Callable[[], bool],
) -> None:
    mirror_source_count = _count_rows(connection, "SELECT COUNT(*) FROM mirror_source_packages")
    snapshot_source_count = _count_rows(connection, "SELECT COUNT(*) FROM snapshot_source_packages")
    total_reference_tasks = max(3 + mirror_source_count + snapshot_source_count, 1)
    completed_tasks = 0

    if progress is not None:
        progress.start_step(
            step=step,
            total_steps=total_steps,
            label="Collecting referenced blobs",
            total=total_reference_tasks,
            detail="mirror packages",
        )

    connection.execute("DROP TABLE IF EXISTS temp.cleanup_referenced_blob_hashes")
    connection.execute(
        """
        CREATE TEMP TABLE cleanup_referenced_blob_hashes(
            sha256 TEXT PRIMARY KEY
        ) WITHOUT ROWID
        """
    )

    for detail, query in (
        (
            "mirror packages",
            """
            INSERT OR IGNORE INTO cleanup_referenced_blob_hashes(sha256)
            SELECT DISTINCT blob_sha256
            FROM mirror_packages
            """,
        ),
        (
            "snapshot packages",
            """
            INSERT OR IGNORE INTO cleanup_referenced_blob_hashes(sha256)
            SELECT DISTINCT blob_sha256
            FROM snapshot_packages
            """,
        ),
        (
            "repository packages",
            """
            INSERT OR IGNORE INTO cleanup_referenced_blob_hashes(sha256)
            SELECT DISTINCT blob_sha256
            FROM repository_packages
            """,
        ),
    ):
        _raise_if_cancelled(is_cancelled)
        connection.execute(query)
        completed_tasks += 1
        if progress is not None:
            progress.advance(
                amount=1,
                detail=detail,
            )

    completed_tasks = _insert_source_blob_hashes(
        connection,
        table_name="mirror_source_packages",
        label="mirror source packages",
        completed_tasks=completed_tasks,
        progress=progress,
        total_reference_tasks=total_reference_tasks,
        is_cancelled=is_cancelled,
    )
    completed_tasks = _insert_source_blob_hashes(
        connection,
        table_name="snapshot_source_packages",
        label="snapshot source packages",
        completed_tasks=completed_tasks,
        progress=progress,
        total_reference_tasks=total_reference_tasks,
        is_cancelled=is_cancelled,
    )

    if progress is not None:
        reference_hash_count = _count_rows(
            connection,
            "SELECT COUNT(*) FROM cleanup_referenced_blob_hashes",
        )
        progress.complete(
            label="Collected referenced blobs",
            detail=f"{reference_hash_count} blob hashes",
        )


def _insert_source_blob_hashes(
    connection: sqlite3.Connection,
    *,
    table_name: str,
    label: str,
    completed_tasks: int,
    progress: ProgressBar | None,
    total_reference_tasks: int,
    is_cancelled: Callable[[], bool],
) -> int:
    cursor = connection.execute(f"SELECT files_json FROM {table_name}")
    pending_rows: list[tuple[str]] = []
    try:
        while True:
            rows = cursor.fetchmany(_HASH_BATCH_SIZE)
            if not rows:
                break
            for row in rows:
                _raise_if_cancelled(is_cancelled)
                for blob_sha256 in _source_file_blob_hashes(str(row["files_json"])):
                    pending_rows.append((blob_sha256,))
                if len(pending_rows) >= _HASH_BATCH_SIZE:
                    connection.executemany(
                        """
                        INSERT OR IGNORE INTO cleanup_referenced_blob_hashes(sha256)
                        VALUES(?)
                        """,
                        pending_rows,
                    )
                    pending_rows.clear()
                completed_tasks += 1
                if progress is not None:
                    progress.advance(
                        amount=1,
                        detail=f"{label} ({completed_tasks}/{total_reference_tasks})",
                    )
        if pending_rows:
            connection.executemany(
                """
                INSERT OR IGNORE INTO cleanup_referenced_blob_hashes(sha256)
                VALUES(?)
                """,
                pending_rows,
            )
    finally:
        cursor.close()
    return completed_tasks


def _prepare_cleanup_blob_candidates(
    connection: sqlite3.Connection,
    *,
    progress: ProgressBar | None,
    step: int,
    total_steps: int,
) -> tuple[int, int]:
    if progress is not None:
        progress.start_step(
            step=step,
            total_steps=total_steps,
            label="Planning unreferenced blob cleanup",
            total=2,
            detail="matching pool blobs",
        )

    connection.execute("DROP TABLE IF EXISTS temp.cleanup_blob_candidates")
    connection.execute(
        """
        CREATE TEMP TABLE cleanup_blob_candidates AS
        SELECT
            pool_blobs.sha256 AS sha256,
            pool_blobs.size AS size,
            pool_blobs.relative_path AS relative_path,
            pool_blobs.created_at AS created_at
        FROM pool_blobs
        LEFT JOIN cleanup_referenced_blob_hashes
            ON cleanup_referenced_blob_hashes.sha256 = pool_blobs.sha256
        WHERE cleanup_referenced_blob_hashes.sha256 IS NULL
        ORDER BY pool_blobs.sha256
        """
    )
    if progress is not None:
        progress.advance(amount=1, detail="counting candidates")
    row = connection.execute(
        """
        SELECT COUNT(*) AS blob_count, COALESCE(SUM(size), 0) AS total_bytes
        FROM cleanup_blob_candidates
        """
    ).fetchone()
    blob_count = 0 if row is None else int(row["blob_count"])
    total_bytes = 0 if row is None else int(row["total_bytes"])
    if progress is not None:
        progress.complete(
            label="Planned unreferenced blob cleanup",
            detail=f"{blob_count} blobs",
        )
    return blob_count, total_bytes


def _list_cleanup_blob_candidates(connection: sqlite3.Connection) -> list[BlobRecord]:
    rows = connection.execute(
        """
        SELECT sha256, size, relative_path, created_at
        FROM cleanup_blob_candidates
        ORDER BY sha256
        """
    ).fetchall()
    return [
        BlobRecord(
            sha256=str(row["sha256"]),
            size=int(row["size"]),
            relative_path=str(row["relative_path"]),
            created_at=str(row["created_at"]),
        )
        for row in rows
    ]


def _remove_cleanup_candidates(
    connection: sqlite3.Connection,
    pool_path: Path,
    *,
    orphaned_files: list[str],
    unreferenced_blob_count: int,
    progress: ProgressBar | None,
    step: int,
    total_steps: int,
    is_cancelled: Callable[[], bool],
) -> tuple[int, int, int]:
    total_cleanup_files = unreferenced_blob_count + len(orphaned_files)
    metadata_batch_total = (
        (unreferenced_blob_count + _HASH_BATCH_SIZE - 1) // _HASH_BATCH_SIZE
        if unreferenced_blob_count
        else 0
    )
    total_cleanup_work_units = total_cleanup_files + metadata_batch_total
    processed_files = 0
    metadata_batches_completed = 0
    removed_blob_rows = 0
    removed_files = 0
    bytes_freed = 0
    pending_hashes: list[str] = []

    if progress is not None:
        progress.start_step(
            step=step,
            total_steps=total_steps,
            label="Removing cleanup candidates",
            total=max(total_cleanup_work_units, 1),
            detail=_cleanup_progress_detail(
                processed_files,
                total_cleanup_files,
                metadata_batches_completed,
                metadata_batch_total,
            ),
        )

    cursor = connection.execute(
        """
        SELECT sha256, size, relative_path
        FROM cleanup_blob_candidates
        ORDER BY sha256
        """
    )
    try:
        while True:
            rows = cursor.fetchmany(_HASH_BATCH_SIZE)
            if not rows:
                break
            for row in rows:
                _raise_if_cancelled(is_cancelled)
                blob_path = pool_path / str(row["relative_path"])
                if blob_path.exists():
                    bytes_freed += int(row["size"])
                    blob_path.unlink()
                    removed_files += 1
                    _prune_empty_parent_dirs(blob_path.parent, pool_path)
                pending_hashes.append(str(row["sha256"]))
                processed_files += 1
                if progress is not None:
                    progress.advance(
                        amount=1,
                        detail=_cleanup_progress_detail(
                            processed_files,
                            total_cleanup_files,
                            metadata_batches_completed,
                            metadata_batch_total,
                        ),
                    )
            if pending_hashes:
                removed_blob_rows += delete_pool_blobs(connection, pending_hashes)
                pending_hashes.clear()
                metadata_batches_completed += 1
                if progress is not None:
                    progress.advance(
                        amount=1,
                        detail=_cleanup_progress_detail(
                            processed_files,
                            total_cleanup_files,
                            metadata_batches_completed,
                            metadata_batch_total,
                        ),
                    )
    finally:
        cursor.close()

    for relative_path in orphaned_files:
        _raise_if_cancelled(is_cancelled)
        orphaned_path = pool_path / relative_path
        if orphaned_path.exists():
            bytes_freed += orphaned_path.stat().st_size
            orphaned_path.unlink()
            removed_files += 1
            _prune_empty_parent_dirs(orphaned_path.parent, pool_path)
        processed_files += 1
        if progress is not None:
            progress.advance(
                amount=1,
                detail=_cleanup_progress_detail(
                    processed_files,
                    total_cleanup_files,
                    metadata_batches_completed,
                    metadata_batch_total,
                ),
            )

    if progress is not None:
        progress.complete(
            label="Removed cleanup candidates",
            detail=_cleanup_progress_detail(
                processed_files,
                total_cleanup_files,
                metadata_batches_completed,
                metadata_batch_total,
            ),
        )
    return removed_blob_rows, removed_files, bytes_freed


def _scan_orphaned_pool_files(
    pool_path: Path,
    known_paths: set[str],
    *,
    progress: ProgressBar | None,
    step: int,
    total_steps: int,
    is_cancelled: Callable[[], bool],
) -> tuple[list[str], int]:
    if progress is not None:
        progress.start_step(
            step=step,
            total_steps=total_steps,
            label="Scanning pool filesystem",
            total=max(len(known_paths), 1),
            detail="walking pool_path",
        )
    if not pool_path.exists():
        if progress is not None:
            progress.complete(label="Scanned pool filesystem", detail="0 orphaned files")
        return [], 0

    orphaned_files: list[str] = []
    orphaned_bytes = 0
    scanned_files = 0
    for path in pool_path.rglob("*"):
        _raise_if_cancelled(is_cancelled)
        if not path.is_file():
            continue
        scanned_files += 1
        relative_path = str(path.relative_to(pool_path))
        if relative_path not in known_paths:
            orphaned_files.append(relative_path)
            orphaned_bytes += path.stat().st_size
        if progress is not None:
            progress.advance(
                amount=1,
                detail=f"{scanned_files} scanned, {len(orphaned_files)} orphaned",
            )
    orphaned_files.sort()
    if progress is not None:
        progress.complete(
            label="Scanned pool filesystem",
            detail=f"{len(orphaned_files)} orphaned files",
        )
    return orphaned_files, orphaned_bytes


def _orphaned_pool_files(pool_path: Path, known_paths: set[str]) -> list[str]:
    if not pool_path.exists():
        return []
    return sorted(
        str(path.relative_to(pool_path))
        for path in pool_path.rglob("*")
        if path.is_file() and str(path.relative_to(pool_path)) not in known_paths
    )


def _prune_empty_parent_dirs(path: Path, stop_at: Path) -> None:
    current = path
    while current != stop_at and current.is_dir():
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _pool_blob_bytes(pool_path: Path, relative_paths: list[str]) -> int:
    total = 0
    for relative_path in relative_paths:
        path = pool_path / relative_path
        if path.exists():
            total += path.stat().st_size
    return total


def _database_artifacts(database_path: Path) -> list[Path]:
    return [
        database_path,
        database_path.with_name(f"{database_path.name}-wal"),
        database_path.with_name(f"{database_path.name}-shm"),
    ]


def _directory_entries(path: Path) -> list[str]:
    if not path.exists():
        return []
    return sorted(child.name for child in path.iterdir())


def _pool_file_count(pool_path: Path) -> int:
    if not pool_path.exists():
        return 0
    return sum(1 for path in pool_path.rglob("*") if path.is_file())


def _remove_paths(
    paths: list[Path],
    *,
    progress_callback: Callable[[], None] | None = None,
) -> list[str]:
    removed: list[str] = []
    for path in paths:
        if not path.exists():
            continue
        path.unlink()
        removed.append(str(path))
        if progress_callback is not None:
            progress_callback()
    return removed


def _clear_directory_contents(
    path: Path,
    *,
    progress_callback: Callable[[], None] | None = None,
) -> list[str]:
    removed: list[str] = []
    if not path.exists():
        return removed
    for child in sorted(path.iterdir(), key=lambda entry: entry.name):
        removed.append(child.name)
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
        if progress_callback is not None:
            progress_callback()
    return removed


def _reindex_pool_blobs(
    connection,
    pool_path: Path,
    *,
    pool_files: list[Path] | None = None,
    progress_callback: Callable[[int], None] | None = None,
    file_complete_callback: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    reindexed_blob_count = 0
    reindexed_blob_bytes = 0
    ignored_pool_files: list[str] = []
    files = pool_files if pool_files is not None else _pool_files(pool_path)
    if not files:
        return {
            "reindexed_blob_count": 0,
            "reindexed_blob_bytes": 0,
            "ignored_pool_file_count": 0,
            "ignored_pool_files": [],
        }
    total_file_count = len(files)
    for index, path in enumerate(files, start=1):
        relative_path = str(path.relative_to(pool_path))
        blob = _blob_record_for_pool_file(
            path,
            pool_path,
            progress_callback=progress_callback,
        )
        if blob is None:
            ignored_pool_files.append(relative_path)
        else:
            upsert_pool_blob(connection, blob)
            reindexed_blob_count += 1
            reindexed_blob_bytes += blob.size
        if file_complete_callback is not None:
            file_complete_callback(index, total_file_count)
    return {
        "reindexed_blob_count": reindexed_blob_count,
        "reindexed_blob_bytes": reindexed_blob_bytes,
        "ignored_pool_file_count": len(ignored_pool_files),
        "ignored_pool_files": ignored_pool_files,
    }


def _blob_record_for_pool_file(
    path: Path,
    pool_path: Path,
    *,
    progress_callback: Callable[[int], None] | None = None,
) -> BlobRecord | None:
    digest = _sha256_path(path, progress_callback=progress_callback)
    relative_path = str(path.relative_to(pool_path))
    expected_relative_path = _pool_relative_path(digest)
    if relative_path != expected_relative_path:
        return None
    return BlobRecord(
        sha256=digest,
        size=path.stat().st_size,
        relative_path=relative_path,
        created_at=_utc_now(),
    )


def _sha256_path(path: Path, *, progress_callback: Callable[[int], None] | None = None) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)
            if progress_callback is not None:
                progress_callback(len(chunk))


def _pool_relative_path(sha256_hex: str) -> str:
    return str(Path(sha256_hex[:2]) / sha256_hex[2:4] / sha256_hex)


def _pool_files(pool_path: Path) -> list[Path]:
    if not pool_path.exists():
        return []
    return sorted(path for path in pool_path.rglob("*") if path.is_file())


def _sync_reset_mirrors(
    config: AppConfig,
    *,
    logger: Any,
    progress: ProgressBar | None,
) -> list[dict[str, object]]:
    mirror_names = sorted(config.mirrors)
    results: list[dict[str, object]] = []
    for index, mirror_name in enumerate(mirror_names, start=1):
        if progress is not None:
            progress.abort(f"Reset mirror {mirror_name} ({index}/{len(mirror_names)})")
            results.append(sync_mirror(config, mirror_name, logger, progress=progress))
        else:
            results.append(sync_mirror(config, mirror_name, logger))
    if progress is not None and mirror_names:
        progress.abort(f"Resynced {len(mirror_names)} mirror(s)")
    return results


def _progress_detail(current: int, total: int, noun: str) -> str:
    return f"{current}/{total} {noun}"


def _cleanup_progress_detail(
    processed_files: int,
    total_files: int,
    metadata_batches_completed: int,
    metadata_batch_total: int,
) -> str:
    if metadata_batch_total <= 0:
        return _progress_detail(processed_files, total_files, "files")
    return (
        f"{processed_files}/{total_files} files, "
        f"metadata {metadata_batches_completed}/{metadata_batch_total} batches"
    )


def _count_rows(connection: sqlite3.Connection, query: str) -> int:
    row = connection.execute(query).fetchone()
    if row is None:
        return 0
    return int(row[0])


def _raise_if_cancelled(is_cancelled: Callable[[], bool]) -> None:
    if is_cancelled():
        raise KeyboardInterrupt()


def _source_file_blob_hashes(files_json: str) -> set[str]:
    hashes: set[str] = set()
    for file_entry in json.loads(files_json):
        blob_sha256 = file_entry.get("blob_sha256")
        if isinstance(blob_sha256, str):
            hashes.add(blob_sha256)
    return hashes


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()
