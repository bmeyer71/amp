from __future__ import annotations

import sqlite3
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig
from .errors import IntegrityCheckError, ValidationIssue
from .progress import ProgressBar
from .storage import (
    connect_database,
    iter_mirror_package_rows,
    iter_mirror_source_package_rows,
    iter_pool_blobs,
    iter_repository_package_rows,
    iter_snapshot_package_rows,
    iter_snapshot_source_package_rows,
    list_known_pool_paths,
)

HASH_CHUNK_SIZE = 1024 * 1024


def run_verify(
    config: AppConfig,
    *,
    logger: Any,
    progress: ProgressBar | None = None,
) -> dict[str, object]:
    issues: list[ValidationIssue] = []
    if not config.paths.database_path.exists():
        logger.debug(
            "verify",
            "database file not found before verification",
            database_path=str(config.paths.database_path),
        )
        issues.append(
            ValidationIssue(
                "database",
                f"database file not found: {config.paths.database_path}",
            )
        )
        raise IntegrityCheckError(issues)

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        logger.debug(
            "verify",
            "starting integrity verification",
            database_path=str(config.paths.database_path),
        )
        total_steps = 4
        if progress is not None:
            progress.start_step(
                step=1,
                total_steps=total_steps,
                label="Checking database integrity",
                total=2,
                detail=_progress_detail(0, 2, "checks"),
            )
        integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        integrity_issue_count = 0
        for row in integrity_rows:
            if row[0] != "ok":
                integrity_issue_count += 1
                issues.append(ValidationIssue("database.integrity_check", str(row[0])))
        if progress is not None:
            progress.advance(amount=1, detail=_progress_detail(1, 2, "checks"))

        fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
        foreign_key_issue_count = 0
        for row in fk_rows:
            foreign_key_issue_count += 1
            issues.append(
                ValidationIssue(
                    "database.foreign_key_check",
                    f"{row[0]} row {row[1]} violates foreign key {row[3]}",
                )
            )
        if progress is not None:
            progress.complete(
                label="Checked database integrity",
                detail=_progress_detail(2, 2, "checks"),
            )
        logger.debug(
            "verify",
            "checked database integrity",
            integrity_issue_count=integrity_issue_count,
            foreign_key_issue_count=foreign_key_issue_count,
        )

        blob_total_count, blob_total_bytes = _pool_blob_totals(connection)
        blob_count = 0
        known_blobs: set[str] = set()
        if progress is not None:
            progress.start_step(
                step=2,
                total_steps=total_steps,
                label="Verifying pool blobs",
                total=blob_total_bytes,
                unit="bytes",
                detail=_progress_detail(0, blob_total_count, "blobs"),
            )

        def _advance_blob_bytes(amount: int) -> None:
            if progress is None:
                return
            progress.advance(
                amount=amount,
                detail=_progress_detail(blob_count, blob_total_count, "blobs"),
            )

        for blob in iter_pool_blobs(connection):
            known_blobs.add(blob.sha256)
            path = blob.absolute_path(config.paths.pool_path)
            if not path.exists():
                issues.append(
                    ValidationIssue(
                        f"pool_blobs.{blob.sha256}",
                        f"missing pool blob file: {path}",
                    )
                )
            else:
                actual_size = path.stat().st_size
                if actual_size != blob.size:
                    issues.append(
                        ValidationIssue(
                            f"pool_blobs.{blob.sha256}",
                            f"size mismatch: expected {blob.size}, got {actual_size}",
                        )
                    )
                else:
                    actual_sha = _sha256_path(path, progress_callback=_advance_blob_bytes)
                    if actual_sha != blob.sha256:
                        issues.append(
                            ValidationIssue(
                                f"pool_blobs.{blob.sha256}",
                                f"checksum mismatch: expected {blob.sha256}, got {actual_sha}",
                            )
                        )
            blob_count += 1
            if progress is not None:
                progress.advance(
                    amount=0,
                    detail=_progress_detail(blob_count, blob_total_count, "blobs"),
                )
        if progress is not None:
            progress.complete(
                label="Verified pool blobs",
                detail=_progress_detail(blob_count, blob_total_count, "blobs"),
            )
        logger.debug(
            "verify",
            "verified pool blobs",
            blob_count=blob_count,
            blob_total_bytes=blob_total_bytes,
        )

        reference_total = _reference_row_total(connection)
        if progress is not None:
            progress.start_step(
                step=3,
                total_steps=total_steps,
                label="Checking package references",
                total=reference_total,
                detail=_progress_detail(0, reference_total, "rows"),
            )

        reference_count = 0

        def _advance_reference(category: str) -> None:
            nonlocal reference_count
            reference_count += 1
            if progress is not None:
                progress.advance(
                    amount=1,
                    detail=f"{reference_count}/{reference_total} rows, {category}",
                )

        mirror_package_count = 0
        for row in iter_mirror_package_rows(connection):
            mirror_package_count += 1
            if row["blob_sha256"] not in known_blobs:
                issues.append(
                    ValidationIssue(
                        f"mirror_packages.{row['mirror_name']}.{row['package_name']}",
                        f"references missing blob {row['blob_sha256']}",
                    )
                )
            _advance_reference("mirror packages")

        snapshot_package_count = 0
        for row in iter_snapshot_package_rows(connection):
            snapshot_package_count += 1
            if row["blob_sha256"] not in known_blobs:
                issues.append(
                    ValidationIssue(
                        f"snapshot_packages.{row['snapshot_id']}.{row['package_name']}",
                        f"references missing blob {row['blob_sha256']}",
                    )
                )
            _advance_reference("snapshot packages")

        mirror_source_package_count = 0
        for row in iter_mirror_source_package_rows(connection):
            mirror_source_package_count += 1
            for file_entry in _source_files(row["files_json"]):
                if file_entry["blob_sha256"] not in known_blobs:
                    issues.append(
                        ValidationIssue(
                            f"mirror_source_packages.{row['mirror_name']}.{row['source_name']}",
                            f"references missing blob {file_entry['blob_sha256']}",
                        )
                    )
            _advance_reference("mirror source packages")

        snapshot_source_package_count = 0
        for row in iter_snapshot_source_package_rows(connection):
            snapshot_source_package_count += 1
            for file_entry in _source_files(row["files_json"]):
                if file_entry["blob_sha256"] not in known_blobs:
                    issues.append(
                        ValidationIssue(
                            f"snapshot_source_packages.{row['snapshot_id']}.{row['source_name']}",
                            f"references missing blob {file_entry['blob_sha256']}",
                        )
                    )
            _advance_reference("snapshot source packages")

        repository_package_count = 0
        for row in iter_repository_package_rows(connection):
            repository_package_count += 1
            if row["blob_sha256"] not in known_blobs:
                issues.append(
                    ValidationIssue(
                        f"repository_packages.{row['repository_name']}.{row['package_name']}",
                        f"references missing blob {row['blob_sha256']}",
                    )
                )
            _advance_reference("repository packages")
        if progress is not None:
            progress.complete(
                label="Checked package references",
                detail=_progress_detail(reference_count, reference_total, "rows"),
            )
        logger.debug(
            "verify",
            "checked package references",
            mirror_package_count=mirror_package_count,
            mirror_source_package_count=mirror_source_package_count,
            repository_package_count=repository_package_count,
            snapshot_package_count=snapshot_package_count,
            snapshot_source_package_count=snapshot_source_package_count,
        )

        publication_total = _count_rows(connection, "SELECT COUNT(*) FROM publications")
        final_check_total = publication_total + 1
        if progress is not None:
            progress.start_step(
                step=4,
                total_steps=total_steps,
                label="Checking publications and pool filesystem",
                total=final_check_total,
                detail=_progress_detail(0, final_check_total, "checks"),
            )

        final_check_count = 0
        known_paths = list_known_pool_paths(connection)
        orphaned_paths = [
            str(path.relative_to(config.paths.pool_path))
            for path in config.paths.pool_path.rglob("*")
            if path.is_file()
            and str(path.relative_to(config.paths.pool_path)) not in known_paths
        ]
        final_check_count += 1
        if progress is not None:
            progress.advance(
                amount=1,
                detail=_progress_detail(final_check_count, final_check_total, "checks"),
            )
        for orphaned_path in orphaned_paths:
            issues.append(
                ValidationIssue("pool.orphaned_blob", f"orphaned pool blob: {orphaned_path}")
            )

        publication_rows = connection.execute(
            "SELECT name, active_root FROM publications ORDER BY name"
        ).fetchall()
        for row in publication_rows:
            active_root = Path(row["active_root"])
            if not active_root.exists():
                issues.append(
                    ValidationIssue(
                        f"publications.{row['name']}",
                        f"active publication root is missing: {active_root}",
                    )
                )
            active_link = config.paths.publish_path / row["name"]
            if not active_link.exists():
                issues.append(
                    ValidationIssue(
                        f"publications.{row['name']}",
                        f"active publication link is missing: {active_link}",
                    )
                )
            final_check_count += 1
            if progress is not None:
                progress.advance(
                    amount=1,
                    detail=_progress_detail(final_check_count, final_check_total, "checks"),
                )
        logger.debug(
            "verify",
            "checked publications and pool filesystem",
            orphaned_file_count=len(orphaned_paths),
            publication_count=publication_total,
        )

        summary = {
            "database_path": str(config.paths.database_path),
            "blob_count": blob_count,
            "package_count": mirror_package_count + snapshot_package_count + repository_package_count,
            "mirror_package_count": mirror_package_count,
            "mirror_source_package_count": mirror_source_package_count,
            "repository_package_count": repository_package_count,
            "snapshot_package_count": snapshot_package_count,
            "snapshot_source_package_count": snapshot_source_package_count,
            "issue_count": len(issues),
        }
        if issues:
            logger.debug(
                "verify",
                "integrity verification found issues",
                issue_count=len(issues),
                blob_count=blob_count,
                package_count=summary["package_count"],
            )
            raise IntegrityCheckError(issues)
        if progress is not None:
            progress.complete(
                label="Verification completed",
                detail=_progress_detail(final_check_count, final_check_total, "checks"),
            )
        logger.info(
            "verify",
            "integrity verification completed",
            blob_count=blob_count,
            package_count=summary["package_count"],
            issue_count=0,
        )
        return summary
    except Exception as exc:
        if progress is not None:
            progress.abort(f"Step failed: {exc}")
        if not isinstance(exc, IntegrityCheckError):
            logger.error(
                "verify",
                "integrity verification failed",
                database_path=str(config.paths.database_path),
                error=str(exc),
            )
        raise
    finally:
        connection.close()


def _source_files(files_json: str) -> list[dict[str, str]]:
    import json

    return json.loads(files_json)


def _count_rows(connection: sqlite3.Connection, query: str) -> int:
    row = connection.execute(query).fetchone()
    if row is None:
        return 0
    return int(row[0])


def _pool_blob_totals(connection: sqlite3.Connection) -> tuple[int, int]:
    row = connection.execute(
        "SELECT COUNT(*) AS blob_count, COALESCE(SUM(size), 0) AS total_bytes FROM pool_blobs"
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["blob_count"]), int(row["total_bytes"])


def _reference_row_total(connection: sqlite3.Connection) -> int:
    return (
        _count_rows(connection, "SELECT COUNT(*) FROM mirror_packages")
        + _count_rows(connection, "SELECT COUNT(*) FROM snapshot_packages")
        + _count_rows(connection, "SELECT COUNT(*) FROM mirror_source_packages")
        + _count_rows(connection, "SELECT COUNT(*) FROM snapshot_source_packages")
        + _count_rows(connection, "SELECT COUNT(*) FROM repository_packages")
    )


def _progress_detail(current: int, total: int, noun: str) -> str:
    return f"{current}/{total} {noun}"


def _sha256_path(
    path: Path,
    *,
    progress_callback: Callable[[int], None] | None = None,
) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            if progress_callback is not None:
                progress_callback(len(chunk))
    return digest.hexdigest()
