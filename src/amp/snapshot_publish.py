from __future__ import annotations

import gzip
import json
import lzma
import os
import shutil
import sqlite3
import subprocess
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig
from .errors import ConfigValidationError, IntegrityViolation, ValidationIssue
from .exit_codes import ExitCode
from .progress import ProgressBar
from .publication_activation import activate_publication, recover_pending_publication
from .selectors import match_mirror_selector
from .storage import (
    SQLiteLockManager,
    apply_migrations,
    connect_database,
    connect_database_readonly,
    finish_operation,
    get_mirror_state,
    record_event,
    record_operation_start,
    sync_mirrors,
)


@dataclass(frozen=True)
class SnapshotState:
    id: int
    name: str
    source_kind: str
    source_name: str
    description: str | None
    suite: str
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    package_count: int
    created_at: str
    frozen_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "source_kind": self.source_kind,
            "source_name": self.source_name,
            "description": self.description,
            "suite": self.suite,
            "components": list(self.components),
            "architectures": list(self.architectures),
            "package_count": self.package_count,
            "created_at": self.created_at,
            "frozen_at": self.frozen_at,
        }


@dataclass(frozen=True)
class PublicationState:
    name: str
    suite: str
    suites: tuple[str, ...]
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    active_snapshot: str
    active_snapshots: tuple[str, ...]
    active_revision: int
    active_root: str
    published_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "suite": self.suite,
            "suites": list(self.suites),
            "components": list(self.components),
            "architectures": list(self.architectures),
            "active_snapshot": self.active_snapshot,
            "active_snapshots": list(self.active_snapshots),
            "active_revision": self.active_revision,
            "active_root": self.active_root,
            "published_at": self.published_at,
        }


@dataclass(frozen=True)
class PublicationRevisionState:
    history_id: int
    revision: int
    action: str
    status: str
    publish_root: str
    published_at: str
    snapshots: tuple[str, ...]
    suites: tuple[str, ...]
    missing_snapshots: tuple[str, ...]
    root_exists: bool
    is_active_revision: bool
    is_active_root: bool

    @property
    def rollback_target(self) -> bool:
        return (
            self.status == "success"
            and self.root_exists
            and not self.missing_snapshots
            and not self.is_active_root
        )

    @property
    def cleanup_reasons(self) -> tuple[str, ...]:
        reasons: list[str] = []
        if not self.root_exists:
            reasons.append("missing_publish_root")
        if self.missing_snapshots:
            reasons.append("missing_snapshot")
        return tuple(reasons)

    @property
    def cleanup_candidate(self) -> bool:
        return bool(self.cleanup_reasons) and not self.is_active_root

    def to_dict(self) -> dict[str, object]:
        return {
            "history_id": self.history_id,
            "revision": self.revision,
            "action": self.action,
            "status": self.status,
            "publish_root": self.publish_root,
            "published_at": self.published_at,
            "snapshots": list(self.snapshots),
            "suites": list(self.suites),
            "missing_snapshots": list(self.missing_snapshots),
            "root_exists": self.root_exists,
            "is_active_revision": self.is_active_revision,
            "is_active_root": self.is_active_root,
            "rollback_target": self.rollback_target,
            "cleanup_candidate": self.cleanup_candidate,
            "cleanup_reasons": list(self.cleanup_reasons),
        }


@dataclass(frozen=True)
class PublicationMember:
    snapshot_id: int
    snapshot_name: str
    suite: str
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    order: int


@dataclass(frozen=True)
class PreparedPublicationSnapshot:
    snapshot: SnapshotState
    snapshot_rows: list[sqlite3.Row]
    source_rows: list[sqlite3.Row]
    asset_count: int


def create_snapshot(
    config: AppConfig,
    *,
    name: str,
    source_mirror: str | None,
    source_repository: str | None,
    description: str | None,
    logger: Any,
) -> dict[str, object]:
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        sync_mirrors(connection, config.mirrors)
        if bool(source_mirror) == bool(source_repository):
            raise ConfigValidationError(
                [
                    ValidationIssue(
                        "snapshot.source",
                        "exactly one of source_mirror or source_repository must be provided",
                    )
                ]
            )

        existing = _get_snapshot_row(connection, name)
        if existing is not None:
            raise ConfigValidationError(
                [ValidationIssue("snapshot.name", f"snapshot '{name}' already exists")]
            )

        lock_manager = SQLiteLockManager(connection)
        if source_mirror:
            source_kind = "mirror"
            source_name = source_mirror
            source_row = get_mirror_state(connection, source_mirror)
            if source_row is None:
                raise ConfigValidationError(
                    [ValidationIssue("snapshot.from_mirror", f"unknown mirror '{source_mirror}'")]
                )
            if source_row.last_sync_status != "success":
                raise IntegrityViolation(
                    f"mirror '{source_mirror}' has not completed a successful sync"
                )
            suite = source_row.suite
            components = list(source_row.components)
            architectures = list(source_row.architectures)
            package_count_query = "SELECT COUNT(*) AS package_count FROM mirror_packages WHERE mirror_name = ?"
            package_count_param = source_mirror
            source_table = "mirror_packages"
            source_where = "mirror_name = ?"
            source_index_expr = "source_index_path"
            source_lock = f"mirror:{source_mirror}"
        else:
            source_kind = "repository"
            source_name = str(source_repository)
            repo_row = _get_repository_row(connection, str(source_repository))
            if repo_row is None:
                raise ConfigValidationError(
                    [ValidationIssue("snapshot.from_repository", f"unknown repository '{source_repository}'")]
                )
            suite = repo_row["suite"]
            components = json.loads(repo_row["component_list"])
            architectures = json.loads(repo_row["architecture_list"])
            package_count_query = "SELECT COUNT(*) AS package_count FROM repository_packages WHERE repository_name = ?"
            package_count_param = str(source_repository)
            source_table = "repository_packages"
            source_where = "repository_name = ?"
            source_index_expr = "COALESCE(source_index_path, component || '/local')"
            source_lock = f"repository:{source_repository}"
        locks.enter_context(lock_manager.hold(source_lock, config, logger, renew=False))
        operation_id = record_operation_start(
            connection,
            kind="snapshot_create",
            target=name,
            detail={"snapshot": name, "source_kind": source_kind, "source_name": source_name},
        )
        try:
            logger.info(
                "snapshot.create",
                "creating snapshot",
                snapshot=name,
                source_kind=source_kind,
                source_name=source_name,
            )
            record_event(
                connection,
                operation_id=operation_id,
                phase="start",
                level="INFO",
                message="creating snapshot",
                context={"snapshot": name, "source_kind": source_kind, "source_name": source_name},
            )

            now = _utc_now()
            package_count = int(
                connection.execute(package_count_query, (package_count_param,)).fetchone()["package_count"]
            )
            components_json = json.dumps(list(components))
            architectures_json = json.dumps(list(architectures))
            with connection:
                cursor = connection.execute(
                    """
                    INSERT INTO snapshots(
                        name,
                        source_kind,
                        source_name,
                        description,
                        suite,
                        component_list,
                        architecture_list,
                        package_count,
                        created_at,
                        frozen_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        source_kind,
                        source_name,
                        description,
                        suite,
                        components_json,
                        architectures_json,
                        package_count,
                        now,
                        now,
                    ),
                )
                snapshot_id = cursor.lastrowid
                if snapshot_id is None:
                    raise IntegrityViolation("failed to create snapshot row")
                connection.execute(
                    f"""
                    INSERT INTO snapshot_packages(
                        snapshot_id,
                        package_name,
                        version,
                        architecture,
                        component,
                        filename,
                        size,
                        sha256,
                        blob_sha256,
                        source_index_path,
                        control_fields_json,
                        created_at
                    )
                    SELECT
                        ?,
                        package_name,
                        version,
                        architecture,
                        component,
                        filename,
                        size,
                        sha256,
                        blob_sha256,
                        {source_index_expr},
                        control_fields_json,
                        created_at
                    FROM {source_table}
                    WHERE {source_where}
                    """,
                    (snapshot_id, package_count_param),
                )
                if source_kind == "mirror":
                    connection.execute(
                        """
                        INSERT INTO snapshot_source_packages(
                            snapshot_id,
                            source_name,
                            version,
                            component,
                            directory,
                            files_json,
                            source_index_path,
                            control_fields_json,
                            created_at
                        )
                        SELECT
                            ?,
                            source_name,
                            version,
                            component,
                            directory,
                            files_json,
                            source_index_path,
                            control_fields_json,
                            created_at
                        FROM mirror_source_packages
                        WHERE mirror_name = ?
                        """,
                        (snapshot_id, source_name),
                    )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={"snapshot": name, "package_count": package_count},
            )
            payload = _get_snapshot_state(connection, name)
            if payload is None:
                raise IntegrityViolation(f"snapshot '{name}' was not persisted")
            logger.info(
                "snapshot.create",
                "snapshot created",
                snapshot=name,
                package_count=package_count,
            )
            return payload.to_dict()
        except Exception as exc:
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="snapshot creation failed",
                context={"snapshot": name, "error": str(exc)},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"snapshot": name, "error": str(exc)},
            )
            raise


def list_snapshots(
    config: AppConfig,
    *,
    mirror_names: list[str] | None = None,
) -> list[dict[str, object]]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        if mirror_names:
            placeholders = ", ".join("?" for _ in mirror_names)
            rows = connection.execute(
                f"""
                SELECT
                    id,
                    name,
                    source_kind,
                    source_name,
                    description,
                    suite,
                    component_list,
                    architecture_list,
                    package_count,
                    created_at,
                    frozen_at
                FROM snapshots
                WHERE source_kind = 'mirror' AND source_name IN ({placeholders})
                ORDER BY created_at, id
                """,
                tuple(mirror_names),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT
                    id,
                    name,
                    source_kind,
                    source_name,
                    description,
                    suite,
                    component_list,
                    architecture_list,
                    package_count,
                    created_at,
                    frozen_at
                FROM snapshots
                ORDER BY created_at, id
                """
            ).fetchall()
        return [_snapshot_from_row(row).to_dict() for row in rows]
    finally:
        connection.close()


def show_snapshot(config: AppConfig, name: str) -> dict[str, object]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        snapshot = _get_snapshot_state(connection, name)
        if snapshot is None:
            raise ConfigValidationError(
                [ValidationIssue("snapshot", f"unknown snapshot '{name}'")]
            )
        return snapshot.to_dict()
    finally:
        connection.close()


def drop_snapshot(
    config: AppConfig,
    *,
    name: str,
    logger: Any,
) -> dict[str, object]:
    return drop_snapshots(config, selectors=[name], logger=logger)


def drop_snapshots(
    config: AppConfig,
    *,
    selectors: list[str],
    logger: Any,
) -> dict[str, object]:
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        selected_snapshots = _resolve_snapshot_drop_targets(
            connection,
            config,
            selectors=selectors,
        )
        snapshot_names = [snapshot.name for snapshot in selected_snapshots]

        lock_manager = SQLiteLockManager(connection)
        lock_names = [f"snapshot:{snapshot_name}" for snapshot_name in sorted(snapshot_names)]
        for lock_name in lock_names:
            locks.enter_context(lock_manager.hold(lock_name, config, logger, renew=False))
        revision_cleanup = _publication_revisions_for_snapshot_names(
            connection,
            snapshot_names,
        )
        publication_lock_names = [
            f"publication:{publication_name}"
            for publication_name in sorted(revision_cleanup)
        ]
        for lock_name in publication_lock_names:
            locks.enter_context(lock_manager.hold(lock_name, config, logger, renew=False))
        operation_id = record_operation_start(
            connection,
            kind="snapshot_drop",
            target=snapshot_names[0] if len(snapshot_names) == 1 else "batch",
            detail={
                "selectors": selectors,
                "snapshots": snapshot_names,
                "cleaned_publication_revisions": {
                    publication_name: [revision.revision for revision in revisions]
                    for publication_name, revisions in revision_cleanup.items()
                },
            },
        )
        try:
            publication_references = _snapshot_publication_references(
                connection,
                selected_snapshots,
            )
            if publication_references:
                raise IntegrityViolation(
                    _format_snapshot_publication_references(publication_references)
                )
            cleaned_revisions = [
                revision
                for revisions in revision_cleanup.values()
                for revision in revisions
            ]
            removed_revision_roots: list[str] = []
            with connection:
                if cleaned_revisions:
                    connection.executemany(
                        "DELETE FROM publication_history WHERE id = ?",
                        [(revision.history_id,) for revision in cleaned_revisions],
                    )
                connection.executemany(
                    "DELETE FROM snapshots WHERE id = ?",
                    [(snapshot.id,) for snapshot in selected_snapshots],
                )
                for publication_name in sorted(revision_cleanup):
                    publication = _get_publication_state(connection, publication_name)
                    preserve_root = publication.active_root if publication is not None else None
                    removed_revision_roots.extend(
                        _remove_orphaned_publication_revision_dirs(
                            connection,
                            config,
                            publication_name=publication_name,
                            preserve_root=preserve_root,
                        )
                    )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "selectors": selectors,
                    "snapshots": snapshot_names,
                    "cleaned_publication_revisions": {
                        publication_name: [revision.revision for revision in revisions]
                        for publication_name, revisions in revision_cleanup.items()
                    },
                    "removed_revision_roots": removed_revision_roots,
                },
            )
            if len(snapshot_names) == 1:
                logger.info("snapshot.drop", "snapshot dropped", snapshot=snapshot_names[0])
                return {
                    "dropped_snapshot": snapshot_names[0],
                    "cleaned_publication_revision_count": len(cleaned_revisions),
                    "cleaned_publication_revisions": [
                        revision.to_dict() for revision in cleaned_revisions
                    ],
                    "removed_revision_root_count": len(removed_revision_roots),
                    "removed_revision_roots": removed_revision_roots,
                }
            logger.info(
                "snapshot.drop",
                "snapshots dropped",
                selectors=selectors,
                snapshots=snapshot_names,
                snapshot_count=len(snapshot_names),
            )
            return {
                "dropped_snapshot_count": len(snapshot_names),
                "dropped_snapshots": snapshot_names,
                "cleaned_publication_revision_count": len(cleaned_revisions),
                "cleaned_publication_revisions": [
                    revision.to_dict() for revision in cleaned_revisions
                ],
                "removed_revision_root_count": len(removed_revision_roots),
                "removed_revision_roots": removed_revision_roots,
            }
        except Exception as exc:
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="snapshot drop failed",
                context={"selectors": selectors, "snapshots": snapshot_names, "error": str(exc)},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"selectors": selectors, "snapshots": snapshot_names, "error": str(exc)},
            )
            raise


def diff_snapshots(config: AppConfig, left_name: str, right_name: str) -> dict[str, object]:
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        left = _get_snapshot_state(connection, left_name)
        right = _get_snapshot_state(connection, right_name)
        if left is None:
            raise ConfigValidationError([ValidationIssue("left_snapshot", f"unknown snapshot '{left_name}'")])
        if right is None:
            raise ConfigValidationError([ValidationIssue("right_snapshot", f"unknown snapshot '{right_name}'")])

        left_rows = _snapshot_package_identity_map(connection, left.id)
        right_rows = _snapshot_package_identity_map(connection, right.id)
        changes: list[dict[str, object]] = []
        keys = sorted(set(left_rows) | set(right_rows))
        for key in keys:
            left_row = left_rows.get(key)
            right_row = right_rows.get(key)
            if left_row is None and right_row is not None:
                changes.append(
                    {
                        "kind": "added",
                        "package_name": right_row["package_name"],
                        "architecture": right_row["architecture"],
                        "from_version": None,
                        "to_version": right_row["version"],
                    }
                )
            elif right_row is None and left_row is not None:
                changes.append(
                    {
                        "kind": "removed",
                        "package_name": left_row["package_name"],
                        "architecture": left_row["architecture"],
                        "from_version": left_row["version"],
                        "to_version": None,
                    }
                )
            elif left_row is not None and right_row is not None and (
                left_row["version"] != right_row["version"]
                or left_row["sha256"] != right_row["sha256"]
            ):
                changes.append(
                    {
                        "kind": "changed",
                        "package_name": left_row["package_name"],
                        "architecture": left_row["architecture"],
                        "from_version": left_row["version"],
                        "to_version": right_row["version"],
                    }
                )

        return {
            "left_snapshot": left_name,
            "right_snapshot": right_name,
            "changes": changes,
        }
    finally:
        connection.close()


def list_publications(
    config: AppConfig,
    *,
    mirror_names: list[str] | None = None,
) -> list[dict[str, object]]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        if mirror_names:
            placeholders = ", ".join("?" for _ in mirror_names)
            rows = connection.execute(
                f"""
                SELECT
                    name,
                    suite,
                    component_list,
                    architecture_list,
                    active_snapshot_id,
                    active_revision,
                    active_root,
                    published_at
                FROM publications
                WHERE EXISTS (
                    SELECT 1
                    FROM publication_members
                    JOIN snapshots
                        ON snapshots.id = publication_members.snapshot_id
                    WHERE publication_members.publication_name = publications.name
                        AND snapshots.source_kind = 'mirror'
                        AND snapshots.source_name IN ({placeholders})
                )
                ORDER BY name
                """,
                tuple(mirror_names),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT
                    name,
                    suite,
                    component_list,
                    architecture_list,
                    active_snapshot_id,
                    active_revision,
                    active_root,
                    published_at
                FROM publications
                ORDER BY name
                """
            ).fetchall()
        return [_publication_from_row(connection, row).to_dict() for row in rows]
    finally:
        connection.close()


def show_publication(config: AppConfig, name: str) -> dict[str, object]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        publication = _get_publication_state(connection, name)
        if publication is None:
            raise ConfigValidationError(
                [ValidationIssue("publication", f"unknown publication '{name}'")]
            )
        payload = publication.to_dict()
        payload["history"] = [
            revision.to_dict()
            for revision in _publication_revision_entries(connection, publication)
        ]
        return payload
    finally:
        connection.close()


def list_publication_revisions(config: AppConfig, name: str) -> dict[str, object]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        publication = _get_publication_state(connection, name)
        if publication is None:
            raise ConfigValidationError(
                [ValidationIssue("publication", f"unknown publication '{name}'")]
            )
        payload = publication.to_dict()
        payload["revisions"] = [
            revision.to_dict()
            for revision in _publication_revision_entries(connection, publication)
        ]
        return payload
    finally:
        connection.close()


def publish_snapshot(
    config: AppConfig,
    *,
    publication_name: str,
    snapshot_name: str | None,
    snapshot_names: list[str] | None,
    logger: Any,
    progress: ProgressBar | None = None,
    require_existing: bool = False,
    history_action: str = "publish",
    operation_kind: str = "publish_apply",
) -> dict[str, object]:
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        lease = locks.enter_context(lock_manager.hold(f"publication:{publication_name}", config, logger))
        if require_existing and _get_publication_state(connection, publication_name) is None:
            raise ConfigValidationError(
                [ValidationIssue("publication", f"unknown publication '{publication_name}'")]
            )
        requested_snapshot_names = _requested_snapshot_names(
            snapshot_name=snapshot_name,
            snapshot_names=snapshot_names,
        )
        total_steps = 4
        if progress is not None:
            progress.start_step(
                step=1,
                total_steps=total_steps,
                label="Loading snapshots",
                total=len(requested_snapshot_names),
                detail=_progress_detail(0, len(requested_snapshot_names), "snapshots"),
            )
        snapshots = _load_publication_snapshots(connection, requested_snapshot_names)
        if progress is not None:
            progress.complete(
                label="Loaded snapshots",
                detail=_progress_detail(len(snapshots), len(requested_snapshot_names), "snapshots"),
            )
        prepared_snapshots = _prepare_publication_snapshots(connection, snapshots)

        operation_id = record_operation_start(
            connection,
            kind=operation_kind,
            target=publication_name,
            detail={"publication": publication_name, "snapshots": requested_snapshot_names},
        )
        activated = False
        staging_root: Path | None = None
        try:
            revision = _next_publication_revision(connection, config.paths.publish_path, publication_name)
            publish_root = config.paths.publish_path.resolve()
            revisions_root = publish_root / ".revisions" / publication_name
            staging_root = publish_root / ".staging" / f"{publication_name}-r{revision}-{lease.owner}"
            final_root = revisions_root / f"r{revision}"

            if staging_root.exists():
                shutil.rmtree(staging_root)
            if final_root.exists():
                raise IntegrityViolation(
                    f"publish revision path already exists: {final_root}"
                )

            same_device = publish_root.stat().st_dev == config.paths.pool_path.stat().st_dev
            link_mode = "hardlink" if same_device else "copy"

            logger.info(
                "publish.apply",
                "building staged publication",
                publication=publication_name,
                snapshot_count=len(snapshots),
                revision=revision,
                link_mode=link_mode,
            )
            record_event(
                connection,
                operation_id=operation_id,
                phase="stage",
                level="INFO",
                message="building staged publication",
                context={
                    "publication": publication_name,
                    "snapshots": requested_snapshot_names,
                    "revision": revision,
                    "link_mode": link_mode,
                },
            )
            staging_root.mkdir(parents=True, exist_ok=True)
            materialized_pool_targets: dict[str, str] = {}
            materialization_total = sum(
                prepared_snapshot.asset_count for prepared_snapshot in prepared_snapshots
            )
            materialized_asset_count = 0
            if progress is not None:
                progress.start_step(
                    step=2,
                    total_steps=total_steps,
                    label="Materializing publication assets",
                    total=materialization_total,
                    detail=_progress_detail(0, materialization_total, "assets"),
                )

            def _advance_materialized_asset() -> None:
                nonlocal materialized_asset_count
                materialized_asset_count += 1
                if progress is None:
                    return
                progress.advance(
                    amount=1,
                    detail=_progress_detail(materialized_asset_count, materialization_total, "assets"),
                )

            release_entries = 0
            for prepared_snapshot in prepared_snapshots:
                _materialize_snapshot_assets(
                    config=config,
                    staging_root=staging_root,
                    snapshot=prepared_snapshot.snapshot,
                    snapshot_rows=prepared_snapshot.snapshot_rows,
                    source_rows=prepared_snapshot.source_rows,
                    link_mode=link_mode,
                    materialized_pool_targets=materialized_pool_targets,
                    progress_callback=_advance_materialized_asset,
                )
            if progress is not None:
                progress.complete(
                    label="Materialized publication assets",
                    detail=_progress_detail(materialized_asset_count, materialization_total, "assets"),
                )
                metadata_total = len(prepared_snapshots) + (
                    len(prepared_snapshots) if config.signing.enabled else 0
                )
                progress.start_step(
                    step=3,
                    total_steps=total_steps,
                    label="Writing publication metadata",
                    total=metadata_total,
                    detail=_progress_detail(0, metadata_total, "tasks"),
                )
            metadata_count = 0
            for prepared_snapshot in prepared_snapshots:
                release_entries += _write_packages_and_release(
                    staging_root=staging_root,
                    snapshot=prepared_snapshot.snapshot,
                    snapshot_rows=prepared_snapshot.snapshot_rows,
                    source_rows=prepared_snapshot.source_rows,
                )
                metadata_count += 1
                if progress is not None:
                    progress.advance(
                        amount=1,
                        detail=_progress_detail(metadata_count, metadata_total, "tasks"),
                    )
            if config.signing.enabled:
                for prepared_snapshot in prepared_snapshots:
                    snapshot = prepared_snapshot.snapshot
                    logger.info(
                        "publish.apply",
                        "signing publication metadata",
                        publication=publication_name,
                        snapshot=snapshot.name,
                    )
                    _sign_release(
                        config=config,
                        release_path=staging_root / "dists" / snapshot.suite / "Release",
                    )
                    logger.info(
                        "publish.apply",
                        "signed publication metadata",
                        publication=publication_name,
                        snapshot=snapshot.name,
                    )
                    record_event(
                        connection,
                        operation_id=operation_id,
                        phase="sign",
                        level="INFO",
                        message="signed publication metadata",
                        context={"publication": publication_name, "snapshot": snapshot.name},
                    )
                    metadata_count += 1
                    if progress is not None:
                        progress.advance(
                            amount=1,
                            detail=_progress_detail(metadata_count, metadata_total, "tasks"),
                        )
            if progress is not None:
                progress.complete(
                    label="Wrote publication metadata",
                    detail=_progress_detail(metadata_count, metadata_total, "tasks"),
                )
                progress.start_step(
                    step=4,
                    total_steps=total_steps,
                    label="Activating publication",
                    total=4,
                    detail=_progress_detail(0, 4, "tasks"),
                )

            revisions_root.mkdir(parents=True, exist_ok=True)
            if progress is not None:
                progress.advance(amount=1, detail=_progress_detail(1, 4, "tasks"))
            if progress is not None:
                progress.advance(amount=1, detail=_progress_detail(2, 4, "tasks"))
            now = _utc_now()
            summary = _publication_summary(snapshots)
            with activate_publication(
                connection, lease, publish_root, publication_name, final_root, logger,
                staging_root=staging_root,
            ):
                connection.execute(
                    """
                    INSERT INTO publications(
                        name,
                        suite,
                        component_list,
                        architecture_list,
                        active_snapshot_id,
                        active_revision,
                        active_root,
                        published_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        suite = excluded.suite,
                        component_list = excluded.component_list,
                        architecture_list = excluded.architecture_list,
                        active_snapshot_id = excluded.active_snapshot_id,
                        active_revision = excluded.active_revision,
                        active_root = excluded.active_root,
                        published_at = excluded.published_at
                    """,
                    (
                        publication_name,
                        summary["suite"],
                        json.dumps(summary["components"]),
                        json.dumps(summary["architectures"]),
                        summary["active_snapshot_id"],
                        revision,
                        str(final_root),
                        now,
                    ),
                )
                history_cursor = connection.execute(
                    """
                    INSERT INTO publication_history(
                        publication_name,
                        snapshot_id,
                        revision,
                        action,
                        status,
                        suite,
                        component_list,
                        architecture_list,
                        publish_root,
                        published_at,
                        created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        publication_name,
                        summary["active_snapshot_id"],
                        revision,
                        history_action,
                        "success",
                        summary["suite"],
                        json.dumps(summary["components"]),
                        json.dumps(summary["architectures"]),
                        str(final_root),
                        now,
                        now,
                    ),
                )
                history_id = history_cursor.lastrowid
                if history_id is None:
                    raise IntegrityViolation("failed to record publication history")
                _replace_publication_members(connection, publication_name, snapshots)
                _record_publication_history_members(connection, history_id, snapshots)
                finish_operation(
                    connection,
                    operation_id=operation_id,
                    status="success",
                    exit_code=int(ExitCode.SUCCESS),
                    detail={
                        "publication": publication_name,
                        "snapshots": requested_snapshot_names,
                        "revision": revision,
                        "release_entries": release_entries,
                    },
                    commit=False,
                )
                publication = _get_publication_state(connection, publication_name)
                if publication is None:
                    raise IntegrityViolation(f"publication '{publication_name}' was not persisted")
            activated = True
            if progress is not None:
                progress.complete(
                    label="Activated publication",
                    detail=_progress_detail(4, 4, "tasks"),
                )
            return publication.to_dict()
        except Exception as exc:
            if activated:
                raise
            if progress is not None:
                progress.abort(f"Step failed: {exc}")
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="publish failed",
                context={"publication": publication_name, "error": str(exc)},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"publication": publication_name, "error": str(exc)},
            )
            raise
        finally:
            if staging_root is not None and staging_root.is_dir():
                shutil.rmtree(staging_root, ignore_errors=True)


def rollback_publication(
    config: AppConfig,
    *,
    publication_name: str,
    revision: int | None,
    logger: Any,
) -> dict[str, object]:
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        lease = locks.enter_context(lock_manager.hold(f"publication:{publication_name}", config, logger))
        publication = _get_publication_state(connection, publication_name)
        if publication is None:
            raise ConfigValidationError(
                [ValidationIssue("publication", f"unknown publication '{publication_name}'")]
            )
        revision_entries = _publication_revision_entries(connection, publication)
        if revision is None:
            target_revision = next(
                (
                    entry
                    for entry in reversed(revision_entries)
                    if entry.rollback_target
                ),
                None,
            )
            if target_revision is None:
                raise ConfigValidationError(
                    [
                        ValidationIssue(
                            "rollback",
                            f"no rollback target found for publication '{publication_name}'",
                        )
                    ]
                )
        else:
            target_revision = next(
                (entry for entry in revision_entries if entry.revision == revision),
                None,
            )
            if target_revision is None:
                raise ConfigValidationError(
                    [
                        ValidationIssue(
                            "rollback",
                            f"no rollback target found for publication '{publication_name}'",
                        )
                    ]
                )
            if target_revision.is_active_root:
                raise ConfigValidationError(
                    [
                        ValidationIssue(
                            "rollback",
                            (
                                f"revision {target_revision.revision} is already active for "
                                f"publication '{publication_name}'"
                            ),
                        )
                    ]
                )
            if not target_revision.root_exists:
                raise IntegrityViolation(
                    f"published revision path does not exist: {target_revision.publish_root}"
                )
            if target_revision.missing_snapshots:
                missing = ", ".join(target_revision.missing_snapshots)
                raise IntegrityViolation(
                    (
                        f"publication revision {target_revision.revision} references missing "
                        f"snapshots: {missing}"
                    )
                )

        target_root = Path(target_revision.publish_root)
        members = _history_members(connection, target_revision.history_id)
        if not members:
            raise IntegrityViolation(
                (
                    f"publication history revision {target_revision.revision} "
                    "has no member snapshots recorded"
                )
            )
        snapshots = _load_publication_snapshots(
            connection,
            [member.snapshot_name for member in members],
        )
        summary = _publication_summary(snapshots)

        operation_id = record_operation_start(
            connection,
            kind="publish_rollback",
            target=publication_name,
            detail={
                "publication": publication_name,
                "target_revision": target_revision.revision,
            },
        )
        try:
            logger.info(
                "publish.rollback",
                "rolling back publication",
                publication=publication_name,
                target_revision=target_revision.revision,
            )
            audit_revision = _next_publication_revision(connection, config.paths.publish_path, publication_name)
            now = _utc_now()
            with activate_publication(
                connection, lease, config.paths.publish_path.resolve(), publication_name, target_root, logger
            ):
                connection.execute(
                    """
                    UPDATE publications
                    SET
                        suite = ?,
                        component_list = ?,
                        architecture_list = ?,
                        active_snapshot_id = ?,
                        active_revision = ?,
                        active_root = ?,
                        published_at = ?
                    WHERE name = ?
                    """,
                    (
                        summary["suite"],
                        json.dumps(summary["components"]),
                        json.dumps(summary["architectures"]),
                        summary["active_snapshot_id"],
                        target_revision.revision,
                        str(target_root),
                        now,
                        publication_name,
                    ),
                )
                audit_cursor = connection.execute(
                    """
                    INSERT INTO publication_history(
                        publication_name,
                        snapshot_id,
                        revision,
                        action,
                        status,
                        suite,
                        component_list,
                        architecture_list,
                        publish_root,
                        published_at,
                        created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        publication_name,
                        summary["active_snapshot_id"],
                        audit_revision,
                        "rollback",
                        "success",
                        summary["suite"],
                        json.dumps(summary["components"]),
                        json.dumps(summary["architectures"]),
                        str(target_root),
                        now,
                        now,
                    ),
                )
                audit_history_id = audit_cursor.lastrowid
                if audit_history_id is None:
                    raise IntegrityViolation("failed to record rollback history")
                _replace_publication_members(connection, publication_name, snapshots)
                _record_publication_history_members(connection, audit_history_id, snapshots)
                finish_operation(
                    connection,
                    operation_id=operation_id,
                    status="success",
                    exit_code=int(ExitCode.SUCCESS),
                    detail={
                        "publication": publication_name,
                        "target_revision": target_revision.revision,
                        "audit_revision": audit_revision,
                    },
                    commit=False,
                )
                current = _get_publication_state(connection, publication_name)
                if current is None:
                    raise IntegrityViolation(f"publication '{publication_name}' disappeared during rollback")
            return current.to_dict() | {
                "rolled_back_to_revision": target_revision.revision,
                "rollback_audit_revision": audit_revision,
            }
        except Exception as exc:
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="rollback failed",
                context={"publication": publication_name, "error": str(exc)},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"publication": publication_name, "error": str(exc)},
            )
            raise


def drop_publication(
    config: AppConfig,
    *,
    publication_name: str,
    skip_cleanup: bool,
    force_drop: bool,
    logger: Any,
) -> dict[str, object]:
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        lease = locks.enter_context(lock_manager.hold(f"publication:{publication_name}", config, logger))
        with lock_manager.writing(lease):
            recovered = recover_pending_publication(connection, config.paths.publish_path, publication_name)
        if recovered:
            logger.info("publish.recovery", "restored committed publication", publication=publication_name)
        publication = _get_publication_state(connection, publication_name)
        if publication is None:
            raise ConfigValidationError(
                [ValidationIssue("publication", f"unknown publication '{publication_name}'")]
            )

        operation_id = record_operation_start(
            connection,
            kind="publish_drop",
            target=publication_name,
            detail={
                "publication": publication_name,
                "skip_cleanup": skip_cleanup,
                "force_drop": force_drop,
            },
        )
        try:
            publish_root = config.paths.publish_path.resolve()
            active_link = publish_root / publication_name
            revisions_root = publish_root / ".revisions" / publication_name
            cleanup_failures: list[str] = []

            _remove_publication_path(
                active_link,
                force_drop=force_drop,
                cleanup_failures=cleanup_failures,
            )
            if not skip_cleanup:
                _remove_publication_path(
                    revisions_root,
                    force_drop=force_drop,
                    cleanup_failures=cleanup_failures,
                )

            with connection:
                connection.execute(
                    "DELETE FROM publications WHERE name = ?",
                    (publication_name,),
                )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "publication": publication_name,
                    "skip_cleanup": skip_cleanup,
                    "force_drop": force_drop,
                    "cleanup_failures": cleanup_failures,
                },
            )
            logger.info(
                "publish.drop",
                "publication dropped",
                publication=publication_name,
                skip_cleanup=skip_cleanup,
                force_drop=force_drop,
            )
            return {
                "dropped_publication": publication_name,
                "skip_cleanup": skip_cleanup,
                "force_drop": force_drop,
                "cleanup_failures": cleanup_failures,
            }
        except Exception as exc:
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="publication drop failed",
                context={"publication": publication_name, "error": str(exc)},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"publication": publication_name, "error": str(exc)},
            )
            raise


def cleanup_publication_revisions(
    config: AppConfig,
    *,
    publication_name: str,
    revisions: list[int] | None,
    logger: Any,
) -> dict[str, object]:
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        lease = locks.enter_context(lock_manager.hold(f"publication:{publication_name}", config, logger))
        with lock_manager.writing(lease):
            recovered = recover_pending_publication(connection, config.paths.publish_path, publication_name)
        if recovered:
            logger.info("publish.recovery", "restored committed publication", publication=publication_name)
        publication = _get_publication_state(connection, publication_name)
        if publication is None:
            raise ConfigValidationError(
                [ValidationIssue("publication", f"unknown publication '{publication_name}'")]
            )

        revision_entries = _publication_revision_entries(connection, publication)
        requested_revisions = sorted(set(revisions or []))
        entries_by_revision = {entry.revision: entry for entry in revision_entries}
        for requested_revision in requested_revisions:
            entry = entries_by_revision.get(requested_revision)
            if entry is None:
                raise ConfigValidationError(
                    [
                        ValidationIssue(
                            "publish.cleanup",
                            (
                                f"unknown revision {requested_revision} for publication "
                                f"'{publication_name}'"
                            ),
                        )
                    ]
                )
            if entry.is_active_root:
                raise ConfigValidationError(
                    [
                        ValidationIssue(
                            "publish.cleanup",
                            (
                                f"revision {requested_revision} is currently active for "
                                f"publication '{publication_name}'"
                            ),
                        )
                    ]
                )

        cleaned_revisions = [
            entry
            for entry in revision_entries
            if entry.cleanup_candidate or entry.revision in requested_revisions
        ]

        operation_id = record_operation_start(
            connection,
            kind="publish_cleanup",
            target=publication_name,
            detail={
                "publication": publication_name,
                "requested_revisions": requested_revisions,
                "cleaned_revisions": [entry.revision for entry in cleaned_revisions],
            },
        )
        try:
            removed_revision_roots: list[str] = []
            with connection:
                if cleaned_revisions:
                    connection.executemany(
                        "DELETE FROM publication_history WHERE id = ?",
                        [(entry.history_id,) for entry in cleaned_revisions],
                    )
                removed_revision_roots = _remove_orphaned_publication_revision_dirs(
                    connection,
                    config,
                    publication_name=publication_name,
                    preserve_root=publication.active_root,
                )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "publication": publication_name,
                    "requested_revisions": requested_revisions,
                    "cleaned_revisions": [entry.revision for entry in cleaned_revisions],
                    "removed_revision_roots": removed_revision_roots,
                },
            )
            logger.info(
                "publish.cleanup",
                "publication revisions cleaned",
                publication=publication_name,
                cleaned_revision_count=len(cleaned_revisions),
                removed_revision_root_count=len(removed_revision_roots),
            )
            return {
                "publication": publication_name,
                "requested_revisions": requested_revisions,
                "cleaned_revision_count": len(cleaned_revisions),
                "cleaned_revisions": [entry.to_dict() for entry in cleaned_revisions],
                "removed_revision_root_count": len(removed_revision_roots),
                "removed_revision_roots": removed_revision_roots,
            }
        except Exception as exc:
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="publication cleanup failed",
                context={"publication": publication_name, "error": str(exc)},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"publication": publication_name, "error": str(exc)},
            )
            raise


def _write_packages_and_release(
    *,
    staging_root: Path,
    snapshot: SnapshotState,
    snapshot_rows: list[sqlite3.Row],
    source_rows: list[sqlite3.Row],
) -> int:
    release_entries: list[tuple[str, int, str]] = []
    grouped: dict[tuple[str, str], list[sqlite3.Row]] = {
        (component, architecture): []
        for component in snapshot.components
        for architecture in snapshot.architectures
    }
    for row in snapshot_rows:
        component = str(row["component"])
        architecture = str(row["architecture"])
        if component not in snapshot.components:
            continue
        if architecture == "all":
            for target_architecture in snapshot.architectures:
                grouped[(component, target_architecture)].append(row)
            continue
        key = (component, architecture)
        if key in grouped:
            grouped[key].append(row)

    for component in snapshot.components:
        for architecture in snapshot.architectures:
            rows = grouped.get((component, architecture), [])
            package_text = _render_packages(rows)
            packages_rel = Path("dists") / snapshot.suite / component / f"binary-{architecture}" / "Packages"
            packages_path = staging_root / packages_rel
            packages_bytes = package_text.encode("utf-8")
            for index_path in _write_compressed_index_variants(
                index_path=packages_path,
                payload=packages_bytes,
            ):
                release_entries.append(
                    _release_entry_for_path(
                        suite=snapshot.suite,
                        staging_root=staging_root,
                        path=index_path,
                    )
                )
            binary_release_path = _write_component_release_file(
                staging_root=staging_root,
                target_dir=packages_rel.parent,
                snapshot=snapshot,
                component=component,
                architecture=architecture,
            )
            release_entries.append(
                _release_entry_for_path(
                    suite=snapshot.suite,
                    staging_root=staging_root,
                    path=binary_release_path,
                )
            )

    grouped_sources: dict[str, list[sqlite3.Row]] = {}
    for row in source_rows:
        grouped_sources.setdefault(row["component"], []).append(row)
    for component in snapshot.components:
        rows = grouped_sources.get(component, [])
        source_text = _render_sources(rows)
        sources_rel = Path("dists") / snapshot.suite / component / "source" / "Sources"
        sources_path = staging_root / sources_rel
        sources_bytes = source_text.encode("utf-8")
        for index_path in _write_compressed_index_variants(
            index_path=sources_path,
            payload=sources_bytes,
        ):
            release_entries.append(
                _release_entry_for_path(
                    suite=snapshot.suite,
                    staging_root=staging_root,
                    path=index_path,
                )
            )
        source_release_path = _write_component_release_file(
            staging_root=staging_root,
            target_dir=sources_rel.parent,
            snapshot=snapshot,
            component=component,
            architecture="source",
        )
        release_entries.append(
            _release_entry_for_path(
                suite=snapshot.suite,
                staging_root=staging_root,
                path=source_release_path,
            )
        )

    release_path = staging_root / "dists" / snapshot.suite / "Release"
    release_path.parent.mkdir(parents=True, exist_ok=True)
    release_path.write_text(_render_release(snapshot, release_entries), encoding="utf-8")
    return len(release_entries)


def _write_compressed_index_variants(*, index_path: Path, payload: bytes) -> tuple[Path, Path, Path]:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_bytes(payload)
    gzip_path = index_path.with_name(f"{index_path.name}.gz")
    gzip_path.write_bytes(gzip.compress(payload))
    xz_path = index_path.with_name(f"{index_path.name}.xz")
    xz_path.write_bytes(lzma.compress(payload))
    return index_path, gzip_path, xz_path


def _write_component_release_file(
    *,
    staging_root: Path,
    target_dir: Path,
    snapshot: SnapshotState,
    component: str,
    architecture: str,
) -> Path:
    release_path = staging_root / target_dir / "Release"
    release_path.parent.mkdir(parents=True, exist_ok=True)
    release_path.write_text(
        _render_component_release(
            snapshot,
            component=component,
            architecture=architecture,
        ),
        encoding="utf-8",
    )
    return release_path


def _release_entry_for_path(*, suite: str, staging_root: Path, path: Path) -> tuple[str, int, str]:
    return (
        _relative_to_suite(suite, path.relative_to(staging_root)),
        path.stat().st_size,
        _sha256_path(path),
    )


def _render_packages(rows: list[sqlite3.Row]) -> str:
    stanzas: list[str] = []
    for row in rows:
        fields = [
            ("Package", row["package_name"]),
            ("Version", row["version"]),
            ("Architecture", row["architecture"]),
            ("Filename", row["filename"]),
            ("Size", str(row["size"])),
            ("SHA256", row["sha256"]),
        ]
        extra_fields = json.loads(row["control_fields_json"])
        for key in sorted(extra_fields):
            fields.append((key, str(extra_fields[key])))
        stanzas.append(_format_control_fields(fields))
    return "\n\n".join(stanzas) + ("\n" if stanzas else "")


def _render_sources(rows: list[sqlite3.Row]) -> str:
    stanzas: list[str] = []
    for row in rows:
        fields = [
            ("Package", row["source_name"]),
            ("Version", row["version"]),
        ]
        extra_fields = json.loads(row["control_fields_json"])
        for key in sorted(extra_fields):
            fields.append((key, str(extra_fields[key])))
        fields.append(("Directory", row["directory"]))
        file_entries = json.loads(row["files_json"])
        files_lines = []
        sha256_lines = []
        for file_entry in file_entries:
            md5_value = str(file_entry.get("md5", ""))
            files_lines.append(
                f"{md5_value} {int(file_entry['size'])} {file_entry['filename']}".rstrip()
            )
            sha256_lines.append(
                f"{file_entry['sha256']} {int(file_entry['size'])} {file_entry['filename']}"
            )
        fields.append(("Files", "\n".join(files_lines)))
        fields.append(("Checksums-Sha256", "\n".join(sha256_lines)))
        stanzas.append(_format_control_fields(fields))
    return "\n\n".join(stanzas) + ("\n" if stanzas else "")


@dataclass(frozen=True)
class ReleaseMetadata:
    label: str
    description: str
    not_automatic: bool = False
    but_automatic_upgrades: bool = False


def _release_metadata(snapshot: SnapshotState) -> ReleaseMetadata:
    if snapshot.suite.endswith("-backports"):
        base_suite = snapshot.suite[: -len("-backports")] or snapshot.suite
        return ReleaseMetadata(
            label="AMP",
            description=f"AMP {base_suite} - Backports",
            not_automatic=True,
            but_automatic_upgrades=True,
        )
    if snapshot.suite.endswith("-security"):
        base_suite = snapshot.suite[: -len("-security")] or snapshot.suite
        return ReleaseMetadata(
            label="AMP",
            description=f"AMP {base_suite} - Security Updates",
        )
    if snapshot.suite.endswith("-updates"):
        base_suite = snapshot.suite[: -len("-updates")] or snapshot.suite
        return ReleaseMetadata(
            label="AMP",
            description=f"AMP {base_suite} - Updates",
        )
    return ReleaseMetadata(
        label="AMP",
        description=f"AMP {snapshot.suite}",
    )


def _render_release(snapshot: SnapshotState, release_entries: list[tuple[str, int, str]]) -> str:
    date = format_datetime(datetime.now(UTC))
    metadata = _release_metadata(snapshot)
    lines = [
        "Origin: AMP",
        f"Label: {metadata.label}",
        f"Suite: {snapshot.suite}",
        f"Codename: {snapshot.suite}",
        f"Date: {date}",
        f"Architectures: {' '.join(snapshot.architectures)}",
        f"Components: {' '.join(snapshot.components)}",
        f"Description: {metadata.description}",
    ]
    if metadata.not_automatic:
        lines.append("NotAutomatic: yes")
    if metadata.but_automatic_upgrades:
        lines.append("ButAutomaticUpgrades: yes")
    lines.append("SHA256:")
    for relative_path, size, checksum in sorted(release_entries):
        lines.append(f" {checksum} {size} {relative_path}")
    return "\n".join(lines) + "\n"


def _render_component_release(
    snapshot: SnapshotState,
    *,
    component: str,
    architecture: str,
) -> str:
    metadata = _release_metadata(snapshot)
    lines = [
        f"Archive: {snapshot.suite}",
        "Origin: AMP",
        f"Label: {metadata.label}",
        f"Suite: {snapshot.suite}",
        f"Codename: {snapshot.suite}",
        f"Component: {component}",
        f"Architecture: {architecture}",
        f"Description: {metadata.description}",
    ]
    return "\n".join(lines) + "\n"


def _format_control_fields(fields: list[tuple[str, str]]) -> str:
    rendered: list[str] = []
    for key, value in fields:
        parts = str(value).splitlines() or [""]
        rendered.append(f"{key}: {parts[0]}")
        for part in parts[1:]:
            rendered.append(f" {part}")
    return "\n".join(rendered)


def _safe_relative_path(raw: str) -> Path:
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts:
        raise IntegrityViolation(f"unsafe publication path: {raw}")
    return path


def _link_or_copy(source: Path, destination: Path, *, link_mode: str) -> None:
    if destination.exists():
        destination.unlink()
    if link_mode == "hardlink":
        os.link(source, destination)
        return
    shutil.copy2(source, destination)


def _pool_blob_path(pool_root: Path, sha256_hex: str) -> Path:
    return pool_root / sha256_hex[:2] / sha256_hex[2:4] / sha256_hex


def _remove_publication_path(
    path: Path,
    *,
    force_drop: bool,
    cleanup_failures: list[str],
) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        else:
            shutil.rmtree(path)
    except OSError as exc:
        if force_drop:
            cleanup_failures.append(f"{path}: {exc}")
            return
        raise IntegrityViolation(f"failed to remove published path {path}: {exc}") from exc


def _paths_match(left: str, right: str) -> bool:
    left_path = Path(left)
    right_path = Path(right)
    if left_path.exists() and right_path.exists():
        return left_path.resolve() == right_path.resolve()
    return str(left_path) == str(right_path)


def _next_publication_revision(
    connection: sqlite3.Connection,
    publish_root: Path,
    publication_name: str,
) -> int:
    row = connection.execute(
        """
        SELECT COALESCE(MAX(revision), 0) AS revision
        FROM publication_history
        WHERE publication_name = ?
        """,
        (publication_name,),
    ).fetchone()
    db_revision = int(row["revision"])
    revisions_root = publish_root / ".revisions" / publication_name
    fs_revision = 0
    if revisions_root.exists():
        for child in revisions_root.iterdir():
            if child.is_dir() and child.name.startswith("r") and child.name[1:].isdigit():
                fs_revision = max(fs_revision, int(child.name[1:]))
    return max(db_revision, fs_revision) + 1


def _requested_snapshot_names(
    *,
    snapshot_name: str | None,
    snapshot_names: list[str] | None,
) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for candidate in ([snapshot_name] if snapshot_name is not None else []) + (snapshot_names or []):
        if candidate in seen:
            raise ConfigValidationError(
                [ValidationIssue("publish.snapshot", f"duplicate snapshot '{candidate}'")]
            )
        seen.add(candidate)
        names.append(candidate)
    if not names:
        raise ConfigValidationError(
            [ValidationIssue("publish.snapshot", "at least one snapshot must be provided")]
        )
    return names


def _resolve_snapshot_drop_targets(
    connection: sqlite3.Connection,
    config: AppConfig,
    *,
    selectors: list[str],
) -> list[SnapshotState]:
    snapshots: list[SnapshotState] = []
    seen: set[str] = set()
    for selector in selectors:
        exact_snapshot = _get_snapshot_state(connection, selector)
        if exact_snapshot is not None:
            if exact_snapshot.name not in seen:
                snapshots.append(exact_snapshot)
                seen.add(exact_snapshot.name)
            continue
        mirror_names = match_mirror_selector(config, selector)
        if not mirror_names:
            raise ConfigValidationError(
                [ValidationIssue("snapshot", f"unknown snapshot or mirror selector '{selector}'")]
            )
        matched_snapshots = _snapshots_for_source_mirrors(connection, mirror_names)
        if not matched_snapshots:
            raise ConfigValidationError(
                [ValidationIssue("snapshot", f"selector '{selector}' matched mirrors with no snapshots")]
            )
        for snapshot in matched_snapshots:
            if snapshot.name not in seen:
                snapshots.append(snapshot)
                seen.add(snapshot.name)
    return snapshots


def _load_publication_snapshots(
    connection: sqlite3.Connection,
    snapshot_names: list[str],
) -> list[SnapshotState]:
    snapshots: list[SnapshotState] = []
    seen_suites: set[str] = set()
    for snapshot_name in snapshot_names:
        snapshot = _get_snapshot_state(connection, snapshot_name)
        if snapshot is None:
            raise ConfigValidationError(
                [ValidationIssue("snapshot", f"unknown snapshot '{snapshot_name}'")]
            )
        if snapshot.suite in seen_suites:
            raise IntegrityViolation(
                f"cannot publish duplicate suite '{snapshot.suite}' in one publication"
            )
        seen_suites.add(snapshot.suite)
        snapshots.append(snapshot)
    return snapshots


def _snapshots_for_source_mirrors(
    connection: sqlite3.Connection,
    mirror_names: list[str],
) -> list[SnapshotState]:
    placeholders = ", ".join("?" for _ in mirror_names)
    rows = connection.execute(
        f"""
        SELECT
            id,
            name,
            source_kind,
            source_name,
            description,
            suite,
            component_list,
            architecture_list,
            package_count,
            created_at,
            frozen_at
        FROM snapshots
        WHERE source_kind = 'mirror' AND source_name IN ({placeholders})
        ORDER BY created_at, id
        """,
        tuple(mirror_names),
    ).fetchall()
    return [_snapshot_from_row(row) for row in rows]


def _publication_revisions_for_snapshot_names(
    connection: sqlite3.Connection,
    snapshot_names: list[str],
) -> dict[str, list[PublicationRevisionState]]:
    if not snapshot_names:
        return {}
    placeholders = ", ".join("?" for _ in snapshot_names)
    rows = connection.execute(
        f"""
        SELECT DISTINCT publication_history.publication_name
        FROM publication_history
        JOIN publication_history_members
            ON publication_history_members.publication_history_id = publication_history.id
        WHERE publication_history_members.snapshot_name IN ({placeholders})
        ORDER BY publication_history.publication_name
        """,
        tuple(snapshot_names),
    ).fetchall()
    snapshot_name_set = set(snapshot_names)
    revisions_by_publication: dict[str, list[PublicationRevisionState]] = {}
    for row in rows:
        publication = _get_publication_state(connection, str(row["publication_name"]))
        if publication is None:
            continue
        matching_revisions = [
            revision
            for revision in _publication_revision_entries(connection, publication)
            if any(snapshot_name in snapshot_name_set for snapshot_name in revision.snapshots)
        ]
        if matching_revisions:
            revisions_by_publication[publication.name] = matching_revisions
    return revisions_by_publication


def _remove_orphaned_publication_revision_dirs(
    connection: sqlite3.Connection,
    config: AppConfig,
    *,
    publication_name: str,
    preserve_root: str | None,
) -> list[str]:
    revisions_root = config.paths.publish_path / ".revisions" / publication_name
    if not revisions_root.exists():
        return []
    referenced_roots = {
        str(Path(row["publish_root"]))
        for row in connection.execute(
            """
            SELECT publish_root
            FROM publication_history
            WHERE publication_name = ? AND status = 'success'
            """,
            (publication_name,),
        )
    }
    removed_roots: list[str] = []
    for child in sorted(revisions_root.iterdir()):
        if not child.is_dir():
            continue
        if not child.name.startswith("r") or not child.name[1:].isdigit():
            continue
        if str(child) in referenced_roots:
            continue
        if preserve_root is not None and _paths_match(str(child), preserve_root):
            continue
        shutil.rmtree(child)
        removed_roots.append(str(child))
    return removed_roots


def _snapshot_publication_references(
    connection: sqlite3.Connection,
    snapshots: list[SnapshotState],
) -> dict[str, list[str]]:
    if not snapshots:
        return {}
    snapshot_names_by_id = {snapshot.id: snapshot.name for snapshot in snapshots}
    placeholders = ", ".join("?" for _ in snapshot_names_by_id)
    rows = connection.execute(
        f"""
        SELECT snapshot_id, publication_name
        FROM publication_members
        WHERE snapshot_id IN ({placeholders})
        ORDER BY snapshot_id, publication_name
        """,
        tuple(snapshot_names_by_id),
    ).fetchall()
    references: dict[str, list[str]] = {}
    for row in rows:
        snapshot_name = snapshot_names_by_id[int(row["snapshot_id"])]
        references.setdefault(snapshot_name, []).append(str(row["publication_name"]))
    return references


def _format_snapshot_publication_references(
    references: dict[str, list[str]],
) -> str:
    if len(references) == 1:
        snapshot_name, publications = next(iter(references.items()))
        label = "publication" if len(publications) == 1 else "publications"
        return (
            f"snapshot '{snapshot_name}' is referenced by {label} "
            f"{', '.join(publications)}"
        )
    details = "; ".join(
        f"{snapshot_name} -> {', '.join(publications)}"
        for snapshot_name, publications in references.items()
    )
    return f"snapshots are still referenced by publications: {details}"


def _prepare_publication_snapshots(
    connection: sqlite3.Connection,
    snapshots: list[SnapshotState],
) -> list[PreparedPublicationSnapshot]:
    prepared: list[PreparedPublicationSnapshot] = []
    for snapshot in snapshots:
        snapshot_rows = connection.execute(
            """
            SELECT
                package_name,
                version,
                architecture,
                component,
                filename,
                size,
                sha256,
                blob_sha256,
                source_index_path,
                control_fields_json
            FROM snapshot_packages
            WHERE snapshot_id = ?
            ORDER BY package_name, version, architecture, filename
            """,
            (snapshot.id,),
        ).fetchall()
        source_rows = connection.execute(
            """
            SELECT
                source_name,
                version,
                component,
                directory,
                files_json,
                source_index_path,
                control_fields_json
            FROM snapshot_source_packages
            WHERE snapshot_id = ?
            ORDER BY source_name, version, source_index_path
            """,
            (snapshot.id,),
        ).fetchall()
        prepared.append(
            PreparedPublicationSnapshot(
                snapshot=snapshot,
                snapshot_rows=snapshot_rows,
                source_rows=source_rows,
                asset_count=len(snapshot_rows)
                + sum(len(json.loads(row["files_json"])) for row in source_rows),
            )
        )
    return prepared


def _materialize_snapshot_assets(
    *,
    config: AppConfig,
    staging_root: Path,
    snapshot: SnapshotState,
    snapshot_rows: list[sqlite3.Row],
    source_rows: list[sqlite3.Row],
    link_mode: str,
    materialized_pool_targets: dict[str, str],
    progress_callback: Callable[[], None] | None = None,
) -> None:
    for row in snapshot_rows:
        source_path = _pool_blob_path(config.paths.pool_path, row["blob_sha256"])
        if not source_path.exists():
            raise IntegrityViolation(
                f"snapshot '{snapshot.name}' references missing blob {row['blob_sha256']}"
            )
        destination_relative = str(_safe_relative_path(row["filename"]))
        _record_pool_target(
            materialized_pool_targets,
            relative_path=destination_relative,
            blob_sha256=row["blob_sha256"],
        )
        destination = staging_root / destination_relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy(source_path, destination, link_mode=link_mode)
        if progress_callback is not None:
            progress_callback()
    for row in source_rows:
        for file_entry in json.loads(row["files_json"]):
            blob_sha256 = str(file_entry["blob_sha256"])
            source_path = _pool_blob_path(config.paths.pool_path, blob_sha256)
            if not source_path.exists():
                raise IntegrityViolation(
                    f"snapshot '{snapshot.name}' references missing source blob {blob_sha256}"
                )
            destination_relative = str(
                _safe_relative_path(f"{row['directory']}/{file_entry['filename']}")
            )
            _record_pool_target(
                materialized_pool_targets,
                relative_path=destination_relative,
                blob_sha256=blob_sha256,
            )
            destination = staging_root / destination_relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(source_path, destination, link_mode=link_mode)
            if progress_callback is not None:
                progress_callback()


def _progress_detail(current: int, total: int, noun: str) -> str:
    return f"{current}/{total} {noun}"


def _record_pool_target(
    materialized_pool_targets: dict[str, str],
    *,
    relative_path: str,
    blob_sha256: str,
) -> None:
    existing = materialized_pool_targets.get(relative_path)
    if existing is not None and existing != blob_sha256:
        raise IntegrityViolation(
            f"publication pool path conflict for {relative_path}: {existing} vs {blob_sha256}"
        )
    materialized_pool_targets[relative_path] = blob_sha256


def _publication_summary(snapshots: list[SnapshotState]) -> dict[str, object]:
    ordered_components: list[str] = []
    ordered_architectures: list[str] = []
    for snapshot in snapshots:
        for component in snapshot.components:
            if component not in ordered_components:
                ordered_components.append(component)
        for architecture in snapshot.architectures:
            if architecture not in ordered_architectures:
                ordered_architectures.append(architecture)
    primary = snapshots[0]
    return {
        "suite": primary.suite,
        "components": ordered_components,
        "architectures": ordered_architectures,
        "active_snapshot_id": primary.id,
    }


def _replace_publication_members(
    connection: sqlite3.Connection,
    publication_name: str,
    snapshots: list[SnapshotState],
) -> None:
    connection.execute(
        "DELETE FROM publication_members WHERE publication_name = ?",
        (publication_name,),
    )
    connection.executemany(
        """
        INSERT INTO publication_members(
            publication_name,
            snapshot_id,
            snapshot_name,
            suite,
            component_list,
            architecture_list,
            member_order
        ) VALUES(?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                publication_name,
                snapshot.id,
                snapshot.name,
                snapshot.suite,
                json.dumps(list(snapshot.components)),
                json.dumps(list(snapshot.architectures)),
                index,
            )
            for index, snapshot in enumerate(snapshots)
        ],
    )


def _record_publication_history_members(
    connection: sqlite3.Connection,
    publication_history_id: int,
    snapshots: list[SnapshotState],
) -> None:
    connection.executemany(
        """
        INSERT INTO publication_history_members(
            publication_history_id,
            snapshot_id,
            snapshot_name,
            suite,
            component_list,
            architecture_list,
            member_order
        ) VALUES(?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                publication_history_id,
                snapshot.id,
                snapshot.name,
                snapshot.suite,
                json.dumps(list(snapshot.components)),
                json.dumps(list(snapshot.architectures)),
                index,
            )
            for index, snapshot in enumerate(snapshots)
        ],
    )


def _snapshot_package_identity_map(
    connection: sqlite3.Connection, snapshot_id: int
) -> dict[tuple[str, str], sqlite3.Row]:
    rows = connection.execute(
        """
        SELECT package_name, architecture, version, sha256
        FROM snapshot_packages
        WHERE snapshot_id = ?
        """,
        (snapshot_id,),
    ).fetchall()
    return {(row["package_name"], row["architecture"]): row for row in rows}


def _get_snapshot_state(connection: sqlite3.Connection, name: str) -> SnapshotState | None:
    row = _get_snapshot_row(connection, name)
    return _snapshot_from_row(row) if row is not None else None


def _get_snapshot_row(connection: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT
            id,
            name,
            source_kind,
            source_name,
            description,
            suite,
            component_list,
            architecture_list,
            package_count,
            created_at,
            frozen_at
        FROM snapshots
        WHERE name = ?
        """,
        (name,),
    ).fetchone()


def _get_repository_row(connection: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT id, name, suite, component_list, architecture_list, description, created_at
        FROM repositories
        WHERE name = ?
        """,
        (name,),
    ).fetchone()


def _get_publication_state(connection: sqlite3.Connection, name: str) -> PublicationState | None:
    row = connection.execute(
        """
        SELECT
            name,
            suite,
            component_list,
            architecture_list,
            active_snapshot_id,
            active_revision,
            active_root,
            published_at
        FROM publications
        WHERE name = ?
        """,
        (name,),
    ).fetchone()
    return _publication_from_row(connection, row) if row is not None else None


def _snapshot_from_row(row: sqlite3.Row) -> SnapshotState:
    return SnapshotState(
        id=int(row["id"]),
        name=row["name"],
        source_kind=row["source_kind"],
        source_name=row["source_name"],
        description=row["description"],
        suite=row["suite"],
        components=tuple(json.loads(row["component_list"])),
        architectures=tuple(json.loads(row["architecture_list"])),
        package_count=int(row["package_count"]),
        created_at=row["created_at"],
        frozen_at=row["frozen_at"],
    )


def _publication_from_row(
    connection: sqlite3.Connection, row: sqlite3.Row
) -> PublicationState:
    members = _publication_members(connection, row["name"])
    if not members:
        raise IntegrityViolation(
            f"publication '{row['name']}' has no active member snapshots recorded"
        )
    return PublicationState(
        name=row["name"],
        suite=members[0].suite,
        suites=tuple(member.suite for member in members),
        components=tuple(json.loads(row["component_list"])),
        architectures=tuple(json.loads(row["architecture_list"])),
        active_snapshot=members[0].snapshot_name,
        active_snapshots=tuple(member.snapshot_name for member in members),
        active_revision=int(row["active_revision"]),
        active_root=row["active_root"],
        published_at=row["published_at"],
    )


def _publication_members(
    connection: sqlite3.Connection, publication_name: str
) -> list[PublicationMember]:
    rows = connection.execute(
        """
        SELECT
            snapshot_id,
            snapshot_name,
            suite,
            component_list,
            architecture_list,
            member_order
        FROM publication_members
        WHERE publication_name = ?
        ORDER BY member_order
        """,
        (publication_name,),
    ).fetchall()
    return [
        PublicationMember(
            snapshot_id=int(row["snapshot_id"]),
            snapshot_name=row["snapshot_name"],
            suite=row["suite"],
            components=tuple(json.loads(row["component_list"])),
            architectures=tuple(json.loads(row["architecture_list"])),
            order=int(row["member_order"]),
        )
        for row in rows
    ]


def _publication_revision_entries(
    connection: sqlite3.Connection,
    publication: PublicationState,
) -> list[PublicationRevisionState]:
    history_rows = connection.execute(
        """
        SELECT id, revision, action, status, publish_root, published_at
        FROM publication_history
        WHERE publication_name = ?
        ORDER BY revision
        """,
        (publication.name,),
    ).fetchall()
    existing_snapshot_names = {
        str(row["name"])
        for row in connection.execute("SELECT name FROM snapshots")
    }
    revisions: list[PublicationRevisionState] = []
    for row in history_rows:
        members = _history_members(connection, int(row["id"]))
        snapshot_names = [member.snapshot_name for member in members]
        missing_snapshots = [
            snapshot_name
            for snapshot_name in snapshot_names
            if snapshot_name not in existing_snapshot_names
        ]
        revisions.append(
            PublicationRevisionState(
                history_id=int(row["id"]),
                revision=int(row["revision"]),
                action=str(row["action"]),
                status=str(row["status"]),
                publish_root=str(row["publish_root"]),
                published_at=str(row["published_at"]),
                snapshots=tuple(snapshot_names),
                suites=tuple(member.suite for member in members),
                missing_snapshots=tuple(missing_snapshots),
                root_exists=Path(row["publish_root"]).exists(),
                is_active_revision=int(row["revision"]) == publication.active_revision,
                is_active_root=_paths_match(str(row["publish_root"]), publication.active_root),
            )
        )
    return revisions


def _history_members(
    connection: sqlite3.Connection, publication_history_id: int
) -> list[PublicationMember]:
    rows = connection.execute(
        """
        SELECT
            snapshot_id,
            snapshot_name,
            suite,
            component_list,
            architecture_list,
            member_order
        FROM publication_history_members
        WHERE publication_history_id = ?
        ORDER BY member_order
        """,
        (publication_history_id,),
    ).fetchall()
    return [
        PublicationMember(
            snapshot_id=int(row["snapshot_id"]),
            snapshot_name=row["snapshot_name"],
            suite=row["suite"],
            components=tuple(json.loads(row["component_list"])),
            architectures=tuple(json.loads(row["architecture_list"])),
            order=int(row["member_order"]),
        )
        for row in rows
    ]


def _relative_to_suite(suite: str, path: Path) -> str:
    prefix = Path("dists") / suite
    return str(path.relative_to(prefix))


def _sha256_path(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _sign_release(*, config: AppConfig, release_path: Path) -> None:
    if not release_path.exists():
        raise IntegrityViolation(f"release file does not exist for signing: {release_path}")
    if not config.signing.key_id:
        raise IntegrityViolation("signing is enabled but no signing.key_id is configured")

    env = os.environ.copy()
    if config.signing.home_dir is not None:
        env["GNUPGHOME"] = str(config.signing.home_dir)

    release_gpg_path = release_path.with_name("Release.gpg")
    inrelease_path = release_path.with_name("InRelease")
    commands = [
        [
            config.signing.gpg_binary,
            "--batch",
            "--yes",
            "--local-user",
            config.signing.key_id,
            "--output",
            str(release_gpg_path),
            "--detach-sign",
            str(release_path),
        ],
        [
            config.signing.gpg_binary,
            "--batch",
            "--yes",
            "--local-user",
            config.signing.key_id,
            "--output",
            str(inrelease_path),
            "--clearsign",
            str(release_path),
        ],
    ]
    for command in commands:
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                env=env,
            )
        except FileNotFoundError as exc:
            raise IntegrityViolation(
                f"signing binary not found: {config.signing.gpg_binary}"
            ) from exc
        if result.returncode != 0:
            stderr = result.stderr.strip() or "gpg command failed"
            raise IntegrityViolation(f"repository signing failed: {stderr}")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()
