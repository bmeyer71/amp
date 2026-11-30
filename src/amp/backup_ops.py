from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tomllib
from collections.abc import Generator, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import AppConfig, PathSettings, ensure_runtime_paths, parse_config
from .errors import (
    ConfigValidationError,
    IntegrityCheckError,
    IntegrityViolation,
    LockUnavailableError,
    TransientOperationError,
    ValidationIssue,
)
from .exit_codes import ExitCode
from .publication_activation import recover_pending_publication, swap_publication_link
from .storage import MIGRATIONS, SQLiteLockManager, apply_migrations, connect_database

_BACKUP_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_BACKUP_TIMESTAMP_PATTERN = re.compile(r"[0-9]{8}T[0-9]{6}Z")


def create_backup(
    config: AppConfig,
    *,
    config_path: Path,
    name: str | None = None,
    logger: Any,
) -> dict[str, object]:
    ensure_runtime_paths(config)
    automatic = name is None
    backup_name = name or datetime.now(UTC).strftime(_BACKUP_TIMESTAMP_FORMAT)
    backup_root = config.paths.backup_path / backup_name
    try:
        logger.debug(
            "backup.create",
            "creating backup",
            config_path=str(config_path),
            backup_name=backup_name,
        )
        if backup_root.exists():
            raise ConfigValidationError(
                [ValidationIssue("backup.name", f"backup directory already exists: {backup_root}")]
            )
        backup_root.mkdir(parents=True, exist_ok=False)

        live_connection = connect_database(config.paths.database_path, config.integrity)
        try:
            schema_version = int(
                live_connection.execute(
                    "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
                ).fetchone()["version"]
            )
            pool_inventory = [
                {
                    "sha256": row["sha256"],
                    "size": int(row["size"]),
                    "relative_path": row["relative_path"],
                }
                for row in live_connection.execute(
                    "SELECT sha256, size, relative_path FROM pool_blobs ORDER BY sha256"
                )
            ]
            publications = [
                {
                    "name": row["name"],
                    "active_root": row["active_root"],
                    "active_revision": int(row["active_revision"]),
                }
                for row in live_connection.execute(
                    "SELECT name, active_root, active_revision FROM publications ORDER BY name"
                )
            ]
            backup_db_path = backup_root / "amp.db"
            target_connection = sqlite3.connect(backup_db_path)
            try:
                live_connection.backup(target_connection)
            finally:
                target_connection.close()
        finally:
            live_connection.close()

        backup_config_path = backup_root / config_path.name
        shutil.copy2(config_path, backup_config_path)
        manifest = {
            "automatic": automatic,
            "created_at": _utc_now(),
            "config_file": backup_config_path.name,
            "database_file": backup_db_path.name,
            "schema_version": schema_version,
            "pool_blob_count": len(pool_inventory),
            "pool_blobs": pool_inventory,
            "publications": publications,
        }
        (backup_root / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        payload: dict[str, object] = {
            "backup_root": str(backup_root),
            "schema_version": schema_version,
            "pool_blob_count": len(pool_inventory),
            "pruned_backups": [],
        }
        logger.info(
            "backup.create",
            "backup created",
            backup_name=backup_name,
            backup_root=str(backup_root),
            schema_version=schema_version,
            pool_blob_count=len(pool_inventory),
            publication_count=len(publications),
        )
    except Exception as exc:
        if not isinstance(exc, ConfigValidationError):
            logger.error(
                "backup.create",
                "backup creation failed",
                config_path=str(config_path),
                backup_name=backup_name,
                error=str(exc),
            )
        raise

    if automatic and config.backup.retention_count > 0:
        try:
            payload["pruned_backups"] = _prune_automatic_backups(
                backup_root, config.backup.retention_count, logger=logger
            )
        except OSError as exc:
            logger.error(
                "backup.create",
                "backup saved but pruning failed",
                backup_root=str(backup_root),
                error=str(exc),
            )
            raise TransientOperationError(
                f"backup saved at {backup_root}, but pruning failed: {exc}"
            ) from exc
    return payload


def _prune_automatic_backups(backup_root: Path, retention_count: int, *, logger: Any) -> list[str]:
    candidates = sorted(path for path in backup_root.parent.iterdir() if _is_automatic_backup(path))
    if backup_root not in candidates[-retention_count:]:
        logger.warning(
            "backup.create",
            "skipping pruning because the new backup is not among the newest eligible backups",
            backup_root=str(backup_root),
        )
        return []
    pruned = []
    for path in candidates[:-retention_count]:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            if path.exists():
                raise
            continue
        pruned.append(path.name)
        logger.info("backup.create", "pruned automatic backup", backup_root=str(path))
    logger.debug(
        "backup.create",
        "automatic backup retention applied",
        eligible_count=len(candidates),
        retention_count=retention_count,
        pruned_count=len(pruned),
    )
    return pruned


def _is_automatic_backup(path: Path) -> bool:
    if not _BACKUP_TIMESTAMP_PATTERN.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
        return False
    manifest_path = path / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return False
    try:
        datetime.strptime(path.name, _BACKUP_TIMESTAMP_FORMAT)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (ValueError, FileNotFoundError, IsADirectoryError):
        return False
    # Older manifests do not record whether the name was supplied explicitly.
    if not isinstance(manifest, dict) or manifest.get("automatic", True) is not True:
        return False
    config_name = manifest.get("config_file")
    if (
        manifest.get("database_file") != "amp.db"
        or type(manifest.get("schema_version")) is not int
        or not isinstance(config_name, str)
        or Path(config_name).name != config_name
        or config_name in ("", "..", "amp.db", "manifest.json")
    ):
        return False
    return all(
        not artifact.is_symlink() and artifact.is_file()
        for artifact in (path / "amp.db", path / config_name)
    )


def restore_backup(
    *,
    backup_dir: Path,
    target_config_path: Path,
    force: bool,
) -> dict[str, object]:
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    max_schema_version = max(migration.version for migration in MIGRATIONS)
    if int(manifest["schema_version"]) > max_schema_version:
        raise IntegrityViolation(
            f"backup schema version {manifest['schema_version']} is newer than this build supports ({max_schema_version})"
        )

    backup_config_path = backup_dir / manifest["config_file"]
    backup_db_path = backup_dir / manifest["database_file"]
    if not backup_config_path.exists() or not backup_db_path.exists():
        raise ConfigValidationError(
            [ValidationIssue("backup", f"backup directory is missing required files: {backup_dir}")]
        )

    backup_data = tomllib.loads(backup_config_path.read_text(encoding="utf-8"))
    restored_config = parse_config(backup_data, target_config_path.parent)
    ensure_runtime_paths(restored_config)

    if (target_config_path.exists() or restored_config.paths.database_path.exists()) and not force:
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "restore.force",
                    "target config or database already exists; rerun with --force to overwrite",
                )
            ]
        )

    _assert_database_idle(restored_config.paths.database_path)

    temp_restore_path = restored_config.paths.temp_path / f"restore-{uuid4().hex}.db"
    shutil.copy2(backup_db_path, temp_restore_path)
    _assert_integrity(temp_restore_path)

    wal_path = restored_config.paths.database_path.with_name(
        restored_config.paths.database_path.name + "-wal"
    )
    shm_path = restored_config.paths.database_path.with_name(
        restored_config.paths.database_path.name + "-shm"
    )
    for sibling in (wal_path, shm_path):
        if sibling.exists():
            sibling.unlink()

    restored_config.paths.database_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temp_restore_path, restored_config.paths.database_path)
    target_config_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_config_path, target_config_path)

    warnings: list[str] = []
    publish_root = restored_config.paths.publish_path.resolve()
    for publication in manifest.get("publications", []):
        active_root = Path(publication["active_root"])
        if publish_root not in active_root.parents and active_root != publish_root:
            warnings.append(
                f"publication '{publication['name']}' points at {active_root}, which is outside the restored publish path {publish_root}"
            )

    return {
        "restored_config_path": str(target_config_path),
        "restored_database_path": str(restored_config.paths.database_path),
        "warnings": warnings,
    }


def run_reconcile(config: AppConfig, *, logger: Any) -> dict[str, object]:
    try:
        if not config.paths.database_path.exists():
            raise IntegrityCheckError(
                [ValidationIssue("database", f"database file not found: {config.paths.database_path}")]
            )

        logger.debug(
            "reconcile",
            "starting drift reconciliation",
            database_path=str(config.paths.database_path),
        )
        connection = connect_database(config.paths.database_path, config.integrity)
        try:
            apply_migrations(connection)
            findings = _collect_reconcile_findings(connection, config)
            payload: dict[str, object] = {
                "status": "clean" if not findings else "drift_detected",
                "exit_code": int(
                    ExitCode.SUCCESS if not findings else ExitCode.MAINTENANCE_REQUIRED
                ),
                "finding_count": len(findings),
                "findings": findings,
            }
            if findings:
                logger.warning(
                    "reconcile",
                    "reconcile detected drift",
                    finding_count=len(findings),
                )
            else:
                logger.info("reconcile", "reconcile found no drift", finding_count=0)
            return payload
        finally:
            connection.close()
    except Exception as exc:
        if not isinstance(exc, IntegrityCheckError):
            logger.error(
                "reconcile",
                "reconcile failed",
                database_path=str(config.paths.database_path),
                error=str(exc),
            )
        raise


def run_repair(
    config: AppConfig,
    *,
    repair_publication_links: bool,
    repair_publication_roots: bool,
    clean_staging: bool,
    clean_temp: bool,
    prune_orphaned_revisions: bool,
    repair_stale_operations: bool,
    logger: Any,
) -> dict[str, object]:
    selected_targets = [
        target
        for target, enabled in (
            ("publication_links", repair_publication_links),
            ("publication_roots", repair_publication_roots),
            ("staging", clean_staging),
            ("temp", clean_temp),
            ("orphaned_revisions", prune_orphaned_revisions),
            ("stale_operations", repair_stale_operations),
        )
        if enabled
    ]
    try:
        if not selected_targets:
            raise ConfigValidationError(
                [
                    ValidationIssue(
                        "repair.targets",
                        "select at least one repair target or use --all",
                    )
                ]
            )

        if not config.paths.database_path.exists():
            raise IntegrityCheckError(
                [ValidationIssue("database", f"database file not found: {config.paths.database_path}")]
            )

        logger.debug(
            "maintenance.repair",
            "starting maintenance repair",
            database_path=str(config.paths.database_path),
            target_count=len(selected_targets),
            targets=selected_targets,
        )

        connection = connect_database(config.paths.database_path, config.integrity)
        try:
            apply_migrations(connection)
            _assert_no_recent_running_operations(connection, config)

            repaired: list[dict[str, str]] = []
            skipped: list[dict[str, str]] = []

            if repair_publication_roots:
                publication_rows = connection.execute(
                    """
                    SELECT name, active_root, active_revision
                    FROM publications
                    ORDER BY name
                    """
                ).fetchall()
                for row in publication_rows:
                    expected_root = (
                        config.paths.publish_path
                        / ".revisions"
                        / row["name"]
                        / f"r{int(row['active_revision'])}"
                    ).resolve()
                    if not expected_root.exists():
                        skipped.append(
                            {
                                "path": f"publications.{row['name']}.active_root",
                                "message": f"skipped because expected revision path is missing: {expected_root}",
                            }
                        )
                        continue
                    current_root = Path(row["active_root"]).resolve()
                    if current_root != expected_root:
                        with connection:
                            connection.execute(
                                """
                                UPDATE publications
                                SET active_root = ?
                                WHERE name = ?
                                """,
                                (str(expected_root), row["name"]),
                            )
                        repaired.append(
                            {
                                "path": f"publications.{row['name']}.active_root",
                                "message": f"rebased active_root to {expected_root}",
                            }
                        )
                    history_rows = connection.execute(
                        """
                        SELECT id, revision, publish_root
                        FROM publication_history
                        WHERE publication_name = ?
                        ORDER BY revision
                        """,
                        (row["name"],),
                    ).fetchall()
                    for history_row in history_rows:
                        expected_history_root = (
                            config.paths.publish_path
                            / ".revisions"
                            / row["name"]
                            / f"r{int(history_row['revision'])}"
                        ).resolve()
                        if not expected_history_root.exists():
                            continue
                        current_history_root = Path(history_row["publish_root"]).resolve()
                        if current_history_root != expected_history_root:
                            with connection:
                                connection.execute(
                                    """
                                    UPDATE publication_history
                                    SET publish_root = ?
                                    WHERE id = ?
                                    """,
                                    (str(expected_history_root), int(history_row["id"])),
                                )
                            repaired.append(
                                {
                                    "path": f"publication_history.{row['name']}.r{int(history_row['revision'])}",
                                    "message": f"rebased publish_root to {expected_history_root}",
                                }
                            )

            if repair_publication_links:
                names = connection.execute(
                    """
                    SELECT name FROM publications
                    UNION SELECT publication_name FROM publication_activation_intents
                    ORDER BY name
                    """
                ).fetchall()
                publish_root = config.paths.publish_path
                locks = SQLiteLockManager(connection)
                for entry in names:
                    name = entry["name"]
                    path = f"publications.{name}.symlink"
                    try:
                        with locks.hold(f"publication:{name}", config, logger) as lease, locks.writing(lease):
                            if recover_pending_publication(connection, publish_root, name):
                                repaired.append({"path": path, "message": "recovered interrupted activation"})
                                continue
                            row = connection.execute(
                                "SELECT active_root FROM publications WHERE name = ?", (name,)
                            ).fetchone()
                            if row is None:
                                continue
                            active_root = Path(row["active_root"])
                            if not active_root.is_dir():
                                raise IntegrityViolation(f"active root is missing: {active_root}")
                            symlink = publish_root / name
                            if symlink.is_symlink() and symlink.resolve() == active_root.resolve():
                                continue
                            publish_root.mkdir(parents=True, exist_ok=True)
                            swap_publication_link(publish_root, name, active_root)
                            repaired.append({"path": path, "message": f"repaired symlink to {active_root}"})
                    except (IntegrityViolation, LockUnavailableError) as exc:
                        skipped.append(
                            {"path": path, "message": f"skipped because {exc}"}
                        )

            if repair_stale_operations:
                cutoff = datetime.now(UTC) - timedelta(seconds=config.integrity.lock_ttl_seconds)
                stale_rows = connection.execute(
                    """
                    SELECT id, kind, target, started_at, detail_json
                    FROM operations
                    WHERE status = 'running'
                    ORDER BY started_at
                    """
                ).fetchall()
                for row in stale_rows:
                    started_at = datetime.fromisoformat(row["started_at"])
                    if started_at >= cutoff:
                        continue
                    detail = (
                        json.loads(row["detail_json"])
                        if row["detail_json"] is not None
                        else {}
                    )
                    detail["repair_note"] = (
                        "marked failed by maintenance repair due to stale running state"
                    )
                    with connection:
                        connection.execute(
                            """
                            UPDATE operations
                            SET status = ?, completed_at = ?, exit_code = ?, detail_json = ?
                            WHERE id = ?
                            """,
                            (
                                "failed",
                                _utc_now(),
                                int(ExitCode.MAINTENANCE_REQUIRED),
                                json.dumps(detail, sort_keys=True),
                                row["id"],
                            ),
                        )
                    repaired.append(
                        {
                            "path": f"operations.{row['id']}",
                            "message": f"marked stale running operation {row['kind']}:{row['target'] or '-'} as failed",
                        }
                    )

            if clean_staging:
                staging_root = config.paths.publish_path / ".staging"
                if staging_root.exists():
                    shutil.rmtree(staging_root)
                    repaired.append(
                        {
                            "path": "publish.stale_staging",
                            "message": f"removed staging tree {staging_root}",
                        }
                    )

            if clean_temp and _remove_temp_artifacts(config.paths):
                repaired.append(
                    {
                        "path": "temp.leftover_artifacts",
                        "message": f"removed temp artifacts under {config.paths.temp_path}",
                    }
                )

            if prune_orphaned_revisions:
                # Exclude publication activation between checking references and removing a root.
                with SQLiteLockManager(connection).writing():
                    for child in _iter_orphaned_revision_roots(connection, config.paths.publish_path):
                        shutil.rmtree(child)
                        repaired.append(
                            {
                                "path": "publish.orphaned_revision",
                                "message": f"removed orphaned revision directory {child}",
                            }
                        )

            remaining = _collect_reconcile_findings(connection, config)
            payload = {
                "repaired_count": len(repaired),
                "repaired": repaired,
                "skipped_count": len(skipped),
                "skipped": skipped,
                "remaining_finding_count": len(remaining),
                "remaining_findings": remaining,
                "exit_code": int(
                    ExitCode.SUCCESS if not remaining else ExitCode.MAINTENANCE_REQUIRED
                ),
            }
            if remaining:
                logger.warning(
                    "maintenance.repair",
                    "maintenance repair completed with remaining findings",
                    repaired_count=len(repaired),
                    skipped_count=len(skipped),
                    remaining_finding_count=len(remaining),
                )
            else:
                logger.info(
                    "maintenance.repair",
                    "maintenance repair completed",
                    repaired_count=len(repaired),
                    skipped_count=len(skipped),
                    remaining_finding_count=0,
                )
            return payload
        finally:
            connection.close()
    except Exception as exc:
        if not isinstance(exc, (ConfigValidationError, IntegrityCheckError, IntegrityViolation)):
            logger.error(
                "maintenance.repair",
                "maintenance repair failed",
                database_path=str(config.paths.database_path),
                target_count=len(selected_targets),
                targets=selected_targets,
                error=str(exc),
            )
        raise


def _assert_database_idle(database_path: Path) -> None:
    if not database_path.exists():
        return
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA busy_timeout = 1")
        running_rows = connection.execute(
            "SELECT id, kind, target FROM operations WHERE status = 'running'"
        ).fetchall()
        if running_rows:
            running = ", ".join(
                f"{row[1]}:{row[2] or '-'} ({row[0]})" for row in running_rows
            )
            raise IntegrityViolation(
                f"database has running AMP operations; stop them before restoring: {running}"
            )
        connection.execute("BEGIN EXCLUSIVE")
        connection.rollback()
    except sqlite3.OperationalError as exc:
        raise IntegrityViolation(
            "database is locked by another process; stop all AMP operations before restoring"
        ) from exc
    finally:
        connection.close()


def _assert_no_recent_running_operations(
    connection: sqlite3.Connection, config: AppConfig
) -> None:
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
        row
        for row in running_rows
        if datetime.fromisoformat(row["started_at"]) >= cutoff
    ]
    if active_rows:
        running = ", ".join(
            f"{row['kind']}:{row['target'] or '-'} ({row['id']})" for row in active_rows
        )
        raise IntegrityViolation(
            f"recent operations are still running; stop them before repairing: {running}"
        )


def _assert_integrity(database_path: Path) -> None:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute("PRAGMA integrity_check").fetchall()
        failures = [row[0] for row in rows if row[0] != "ok"]
        if failures:
            raise IntegrityViolation(
                "restored database failed integrity_check: " + "; ".join(failures)
            )
    finally:
        connection.close()


def _iter_orphaned_revision_roots(
    connection: sqlite3.Connection, publish_root: Path
) -> Iterator[Path]:
    revisions_root = publish_root / ".revisions"
    if revisions_root.is_symlink() or not revisions_root.is_dir():
        return

    retained_roots = {
        Path(row["root"]).resolve()
        for row in connection.execute(
            """
            SELECT publish_root AS root FROM publication_history WHERE status = 'success'
            UNION SELECT active_root FROM publications
            UNION SELECT target_root FROM publication_activation_intents
            """
        )
    }
    retained_roots.update(link.resolve() for link in publish_root.iterdir() if link.is_symlink())
    for publication_dir in sorted(revisions_root.iterdir()):
        if publication_dir.is_symlink() or not publication_dir.is_dir():
            continue
        for revision_dir in sorted(publication_dir.iterdir()):
            if (
                re.fullmatch(r"r[1-9][0-9]*", revision_dir.name)
                and not revision_dir.is_symlink()
                and revision_dir.is_dir()
                and revision_dir.resolve() not in retained_roots
            ):
                yield revision_dir


@contextmanager
def _scan_temp_directory(
    path: Path, *, anchor: bool, parent_fd: int | None = None
) -> Iterator[tuple[Iterator[os.DirEntry[str]], int | None]]:
    if not anchor or not shutil.rmtree.avoids_symlink_attacks:
        with os.scandir(path) as entries:
            yield entries, None
        return

    # Keep deletions relative to the directory we scanned, even if its path has changed.
    fd = os.open(
        path if parent_fd is None else path.name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=parent_fd,
    )
    try:
        with os.scandir(fd) as entries:
            yield entries, fd
    finally:
        os.close(fd)


def _iter_temp_artifacts(
    paths: PathSettings, *, anchor: bool = False
) -> Generator[tuple[Path, bool, int | None], None, None]:
    if not paths.temp_path.exists():
        return
    status_dir = paths.dispatcher_status_dir
    with _scan_temp_directory(paths.temp_path, anchor=anchor) as (entries, temp_fd):
        for entry in entries:
            path = paths.temp_path / entry.name
            is_dir = entry.is_dir(follow_symlinks=False)
            if path != status_dir or not is_dir:
                yield path, is_dir, temp_fd
                continue
            with _scan_temp_directory(status_dir, anchor=anchor, parent_fd=temp_fd) as (
                status_entries,
                status_fd,
            ):
                for child in status_entries:
                    child_path = status_dir / child.name
                    if child_path.suffix != ".json" or not child.is_file(follow_symlinks=False):
                        yield child_path, child.is_dir(follow_symlinks=False), status_fd


def _remove_temp_artifacts(paths: PathSettings) -> bool:
    if paths.temp_path.is_symlink():
        raise IntegrityCheckError(
            [ValidationIssue("paths.temp_path", f"refusing to clean symlink: {paths.temp_path}")]
        )
    removed = False
    with closing(_iter_temp_artifacts(paths, anchor=True)) as artifacts:
        for entry, is_dir, dir_fd in artifacts:
            target = entry if dir_fd is None else entry.name
            if is_dir:
                shutil.rmtree(target, dir_fd=dir_fd)
            else:
                os.unlink(target, dir_fd=dir_fd)
            removed = True
    return removed


def _collect_reconcile_findings(
    connection: sqlite3.Connection, config: AppConfig
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []

    for row in connection.execute(
        "SELECT publication_name FROM publication_activation_intents ORDER BY publication_name"
    ):
        findings.append(
            {
                "path": f"publications.{row['publication_name']}.activation",
                "message": "pending publication activation; repair publication links after writers are idle",
            }
        )

    publication_rows = connection.execute(
        "SELECT name, active_root FROM publications ORDER BY name"
    ).fetchall()
    for row in publication_rows:
        active_root = Path(row["active_root"])
        if not active_root.exists():
            findings.append(
                {
                    "path": f"publications.{row['name']}.active_root_missing",
                    "message": f"database expects missing publication root: {active_root}",
                }
            )
        symlink = config.paths.publish_path / row["name"]
        if symlink.is_symlink():
            resolved = symlink.resolve()
            if resolved != active_root.resolve():
                findings.append(
                    {
                        "path": f"publications.{row['name']}.symlink_target_mismatch",
                        "message": f"symlink points to {resolved} but database expects {row['active_root']}",
                    }
                )
        else:
            findings.append(
                {
                    "path": f"publications.{row['name']}.symlink_missing",
                    "message": f"publication symlink is missing: {symlink}",
                }
            )

    for child in _iter_orphaned_revision_roots(connection, config.paths.publish_path):
        findings.append(
            {
                "path": "publish.orphaned_revision",
                "message": f"revision directory is not referenced or served: {child}",
            }
        )

    staging_root = config.paths.publish_path / ".staging"
    if staging_root.exists():
        for child in staging_root.rglob("*"):
            if child.is_file():
                findings.append(
                    {
                        "path": "publish.stale_staging",
                        "message": f"stale staged file exists: {child}",
                    }
                )

    cutoff = datetime.now(UTC) - timedelta(seconds=config.integrity.lock_ttl_seconds)
    running_rows = connection.execute(
        """
        SELECT id, kind, target, started_at
        FROM operations
        WHERE status = 'running'
        ORDER BY started_at
        """
    ).fetchall()
    for row in running_rows:
        started_at = datetime.fromisoformat(row["started_at"])
        if started_at < cutoff:
            findings.append(
                {
                    "path": f"operations.{row['id']}",
                    "message": f"operation {row['kind']} for {row['target']} has been running since {row['started_at']}",
                }
            )

    for entry, is_dir, _ in _iter_temp_artifacts(config.paths):
        children = entry.rglob("*") if is_dir else (entry,)
        for child in children:
            if child.is_file():
                findings.append(
                    {
                        "path": "temp.leftover_artifacts",
                        "message": f"leftover temp artifact exists: {child}",
                    }
                )
    return findings


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()
