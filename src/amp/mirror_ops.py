from __future__ import annotations

from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any, TypedDict

from .config import (
    AppConfig,
    ensure_runtime_paths,
)
from .config_store import (
    load_effective_config,
    mutate_effective_config,
)
from .errors import (
    ConfigValidationError,
    IntegrityViolation,
    UsageError,
    ValidationIssue,
)
from .exit_codes import ExitCode
from .mirror_config import (
    MirrorDefinition,
    MirrorMutation,
    create_mirror_definition,
    drop_mirror_definition,
    edit_mirror_definition,
    purge_mirror_definitions,
)
from .selectors import resolve_mirror_selector
from .snapshot_publish import drop_publication, drop_snapshots, publish_snapshot
from .storage import (
    SQLiteLockManager,
    apply_migrations,
    connect_database,
    delete_mirror,
    finish_operation,
    get_mirror_snapshot_references,
    get_mirror_state,
    record_operation_start,
    sync_mirrors,
)


class SnapshotRemoval(TypedDict):
    id: int
    name: str
    source_name: str
    suite: str
    package_count: int
    created_at: str


class PublicationImpact(TypedDict):
    publication_name: str
    current_snapshots: list[str]
    removed_snapshots: list[str]
    remaining_snapshots: list[str]


class MirrorPurgePlan(TypedDict):
    snapshots_to_remove: list[SnapshotRemoval]
    publications_to_switch: list[PublicationImpact]
    publications_to_drop: list[PublicationImpact]
    db_cleanup_recommended: bool


def create_mirror(
    *,
    config_path: Path,
    definition: MirrorDefinition,
    logger: Any,
) -> dict[str, object]:
    config, created_names, notices = mutate_effective_config(
        config_path, lambda document: create_mirror_definition(document, definition),
        reconcile_mirrors=True,
    )
    ensure_runtime_paths(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        operation_id = record_operation_start(
            connection,
            kind="mirror_create",
            target=definition.name,
            detail={"created_mirrors": created_names},
        )
        finish_operation(
            connection,
            operation_id=operation_id,
            status="success",
            exit_code=int(ExitCode.SUCCESS),
            detail={"created_mirrors": created_names},
        )
        mirrors = [
            _augment_mirror_payload(
                config,
                name,
                _require_mirror_state(connection, name).to_dict(),
            )
            for name in created_names
        ]
        logger.info(
            "mirror.create",
            "mirror definition created",
            mirrors=created_names,
            config_path=str(config_path),
        )
        return {
            "config_path": str(config_path),
            "created_mirrors": mirrors,
            **_config_notices(logger, notices),
        }
    finally:
        connection.close()


def edit_mirror(
    *,
    config_path: Path,
    mirror_name: str,
    mutation: MirrorMutation,
    logger: Any,
) -> dict[str, object]:
    config = _load_valid_config(config_path)
    if mirror_name not in config.mirrors:
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")])

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        with lock_manager.hold(f"mirror:{mirror_name}", config, logger, renew=False):
            updated_config, result, notices = mutate_effective_config(
                config_path, lambda document: edit_mirror_definition(document, mirror_name, mutation),
                reconcile_mirrors=True,
            )
            ensure_runtime_paths(updated_config)
            operation_id = record_operation_start(
                connection,
                kind="mirror_edit",
                target=mirror_name,
                detail={
                    "mirror": mirror_name,
                    "materialized": result.materialized,
                    "source_entry_name": result.source_entry_name,
                },
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "mirror": mirror_name,
                    "materialized": result.materialized,
                    "source_entry_name": result.source_entry_name,
                },
            )
            mirror = _augment_mirror_payload(
                updated_config,
                mirror_name,
                _require_mirror_state(connection, mirror_name).to_dict(),
            )
            mirror["materialized"] = result.materialized
            mirror["config_path"] = str(config_path)
            logger.info(
                "mirror.edit",
                "mirror definition updated",
                mirror=mirror_name,
                materialized=result.materialized,
            )
            return mirror | _config_notices(logger, notices)
    finally:
        connection.close()


def drop_mirror(
    *,
    config_path: Path,
    mirror_name: str,
    force: bool,
    logger: Any,
) -> dict[str, object]:
    config = _load_valid_config(config_path)
    if mirror_name not in config.mirrors:
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")])

    ensure_runtime_paths(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        if not force:
            snapshot_names = get_mirror_snapshot_references(connection, mirror_name)
            if snapshot_names:
                raise IntegrityViolation(
                    f"mirror '{mirror_name}' is referenced by snapshot '{snapshot_names[0]}'"
                )
        lock_manager = SQLiteLockManager(connection)
        with lock_manager.hold(f"mirror:{mirror_name}", config, logger, renew=False):
            updated_config, dropped, notices = mutate_effective_config(
                config_path, lambda document: drop_mirror_definition(document, mirror_name),
                reconcile_mirrors=True,
            )
            ensure_runtime_paths(updated_config)
            deleted_state = _ensure_mirror_state_deleted(connection, mirror_name)
            operation_id = record_operation_start(
                connection,
                kind="mirror_drop",
                target=mirror_name,
                detail={"mirror": mirror_name, "force": force},
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={"mirror": mirror_name, "force": force},
            )
            logger.info(
                "mirror.drop",
                "mirror definition removed",
                mirror=mirror_name,
                force=force,
            )
            return {
                "config_path": str(config_path),
                "dropped_mirror": mirror_name,
                "source_entry_name": dropped.entry_name,
                "force": force,
                "deleted_state": deleted_state,
                "remaining_mirror_count": len(updated_config.mirrors),
                **_config_notices(logger, notices),
            }
    finally:
        connection.close()


def purge_mirrors(
    *,
    config_path: Path,
    selectors: list[str],
    execute: bool,
    switch_publications: bool,
    drop_publications_with_no_snapshots: bool,
    logger: Any,
) -> dict[str, object]:
    config = _load_valid_config(config_path)
    ensure_runtime_paths(config)
    selected_mirrors = _resolve_mirror_selectors(config, selectors)
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        sync_mirrors(connection, config.mirrors)
        plan = _build_mirror_purge_plan(connection, selected_mirrors)
        payload: dict[str, object] = {
            "mirror_selectors": selectors,
            "selected_mirrors": selected_mirrors,
            "snapshots_to_remove": plan["snapshots_to_remove"],
            "publications_to_switch": plan["publications_to_switch"],
            "publications_to_drop": plan["publications_to_drop"],
            "db_cleanup_recommended": plan["db_cleanup_recommended"],
            "execute": execute,
        }
        if not execute:
            payload["planned"] = True
            return payload

        _validate_purge_execution_flags(
            publications_to_switch=plan["publications_to_switch"],
            publications_to_drop=plan["publications_to_drop"],
            switch_publications=switch_publications,
            drop_publications_with_no_snapshots=drop_publications_with_no_snapshots,
        )

        lock_manager = SQLiteLockManager(connection)
        for mirror_name in selected_mirrors:
            locks.enter_context(lock_manager.hold(f"mirror:{mirror_name}", config, logger, renew=False))
        operation_id = record_operation_start(
            connection,
            kind="mirror_purge",
            target=selected_mirrors[0] if len(selected_mirrors) == 1 else "batch",
            detail={
                "selectors": selectors,
                "selected_mirrors": selected_mirrors,
                "snapshots_to_remove": [snapshot["name"] for snapshot in plan["snapshots_to_remove"]],
            },
        )
        try:
            for publication in plan["publications_to_switch"]:
                publish_snapshot(
                    config,
                    publication_name=str(publication["publication_name"]),
                    snapshot_name=None,
                    snapshot_names=list(publication["remaining_snapshots"]),
                    logger=logger,
                    require_existing=True,
                    history_action="switch",
                    operation_kind="publish_switch",
                )
            for publication in plan["publications_to_drop"]:
                drop_publication(
                    config,
                    publication_name=str(publication["publication_name"]),
                    skip_cleanup=False,
                    force_drop=False,
                    logger=logger,
                )

            snapshot_names = [snapshot["name"] for snapshot in plan["snapshots_to_remove"]]
            if snapshot_names:
                drop_snapshots(config, selectors=snapshot_names, logger=logger)

            updated_config, _, notices = mutate_effective_config(
                config_path, lambda document: purge_mirror_definitions(document, selected_mirrors),
                reconcile_mirrors=True,
            )
            ensure_runtime_paths(updated_config)
            deleted_state_count = sum(
                1
                for mirror_name in selected_mirrors
                if _ensure_mirror_state_deleted(connection, mirror_name)
            )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "selected_mirrors": selected_mirrors,
                    "deleted_state_count": deleted_state_count,
                    "remaining_mirror_count": len(updated_config.mirrors),
                    **_config_notices(logger, notices),
                },
            )
            logger.info(
                "mirror.purge",
                "purged mirrors",
                selectors=selectors,
                mirrors=selected_mirrors,
                deleted_state_count=deleted_state_count,
            )
            return payload | {
                "planned": False,
                "deleted_state_count": deleted_state_count,
                "remaining_mirror_count": len(updated_config.mirrors),
            }
        except Exception as exc:
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)),
                detail={"selected_mirrors": selected_mirrors, "error": str(exc)},
            )
            raise


def _config_notices(logger: Any, notices: list[str]) -> dict[str, object]:
    for notice in notices:
        logger.warning("config.export", notice)
    return {"config_notices": notices} if notices else {}


def _load_valid_config(config_path: Path) -> AppConfig:
    return load_effective_config(config_path)


def _augment_mirror_payload(
    config: AppConfig, mirror_name: str, payload: dict[str, object]
) -> dict[str, object]:
    settings = config.mirrors[mirror_name]
    payload["leader_url"] = settings.leader_url
    payload["parent_name"] = settings.parent_name
    payload["channel_name"] = settings.channel_name
    return payload


def _resolve_mirror_selectors(config: AppConfig, selectors: list[str]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for selector in selectors:
        for mirror_name in resolve_mirror_selector(config, selector):
            if mirror_name in seen:
                continue
            seen.add(mirror_name)
            selected.append(mirror_name)
    return selected


def _ensure_mirror_state_deleted(connection, mirror_name: str) -> bool:
    if get_mirror_state(connection, mirror_name) is None:
        return True
    return delete_mirror(connection, mirror_name)


def _build_mirror_purge_plan(connection, selected_mirrors: list[str]) -> MirrorPurgePlan:
    if not selected_mirrors:
        return {
            "snapshots_to_remove": [],
            "publications_to_switch": [],
            "publications_to_drop": [],
            "db_cleanup_recommended": False,
        }
    snapshot_names = sorted(
        {
            snapshot_name
            for mirror_name in selected_mirrors
            for snapshot_name in get_mirror_snapshot_references(connection, mirror_name)
        }
    )
    snapshot_rows: list[SnapshotRemoval] = []
    snapshot_ids: dict[str, int] = {}
    if snapshot_names:
        placeholders = ", ".join("?" for _ in snapshot_names)
        rows = connection.execute(
            f"""
            SELECT id, name, source_name, suite, package_count, created_at
            FROM snapshots
            WHERE name IN ({placeholders})
            ORDER BY source_name, name
            """,
            tuple(snapshot_names),
        ).fetchall()
        snapshot_rows = [
            SnapshotRemoval(
                id=int(row["id"]),
                name=row["name"],
                source_name=row["source_name"],
                suite=row["suite"],
                package_count=int(row["package_count"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
        snapshot_ids = {row["name"]: row["id"] for row in snapshot_rows}

    publication_rows = connection.execute(
        """
        SELECT publication_name, snapshot_name, member_order
        FROM publication_members
        ORDER BY publication_name, member_order
        """
    ).fetchall()
    snapshot_name_set = set(snapshot_names)
    publication_members: dict[str, list[str]] = {}
    for row in publication_rows:
        publication_members.setdefault(str(row["publication_name"]), []).append(str(row["snapshot_name"]))

    publications_to_switch: list[PublicationImpact] = []
    publications_to_drop: list[PublicationImpact] = []
    for publication_name, current_snapshots in publication_members.items():
        removed_snapshots = [name for name in current_snapshots if name in snapshot_name_set]
        if not removed_snapshots:
            continue
        remaining_snapshots = [name for name in current_snapshots if name not in snapshot_name_set]
        publication_payload = PublicationImpact(
            publication_name=publication_name,
            current_snapshots=current_snapshots,
            removed_snapshots=removed_snapshots,
            remaining_snapshots=remaining_snapshots,
        )
        if remaining_snapshots:
            publications_to_switch.append(publication_payload)
            continue
        publications_to_drop.append(publication_payload)

    return {
        "snapshots_to_remove": snapshot_rows,
        "publications_to_switch": publications_to_switch,
        "publications_to_drop": publications_to_drop,
        "db_cleanup_recommended": _purge_affects_pool_blobs(
            connection,
            selected_mirrors=selected_mirrors,
            snapshot_ids=list(snapshot_ids.values()),
        ),
    }


def _purge_affects_pool_blobs(
    connection,
    *,
    selected_mirrors: list[str],
    snapshot_ids: list[int],
) -> bool:
    if selected_mirrors:
        placeholders = ", ".join("?" for _ in selected_mirrors)
        mirror_rows = connection.execute(
            f"""
            SELECT 1
            FROM mirror_packages
            WHERE mirror_name IN ({placeholders})
            UNION
            SELECT 1
            FROM mirror_source_packages
            WHERE mirror_name IN ({placeholders})
            LIMIT 1
            """,
            tuple(selected_mirrors) + tuple(selected_mirrors),
        ).fetchone()
        if mirror_rows is not None:
            return True
    if not snapshot_ids:
        return False
    placeholders = ", ".join("?" for _ in snapshot_ids)
    snapshot_rows = connection.execute(
        f"""
        SELECT 1
        FROM snapshot_packages
        WHERE snapshot_id IN ({placeholders})
        UNION
        SELECT 1
        FROM snapshot_source_packages
        WHERE snapshot_id IN ({placeholders})
        LIMIT 1
        """,
        tuple(snapshot_ids) + tuple(snapshot_ids),
    ).fetchone()
    return snapshot_rows is not None


def _validate_purge_execution_flags(
    *,
    publications_to_switch: list[PublicationImpact],
    publications_to_drop: list[PublicationImpact],
    switch_publications: bool,
    drop_publications_with_no_snapshots: bool,
) -> None:
    if publications_to_switch and not switch_publications:
        names = ", ".join(str(publication["publication_name"]) for publication in publications_to_switch)
        raise UsageError(
            "purge would need to switch publications with remaining snapshots; "
            f"re-run with --switch-publications: {names}"
        )
    if publications_to_drop and not drop_publications_with_no_snapshots:
        names = ", ".join(str(publication["publication_name"]) for publication in publications_to_drop)
        raise UsageError(
            "purge would need to drop publications that would become empty; "
            f"re-run with --drop-publications: {names}"
        )


def _require_mirror_state(connection, mirror_name: str):
    state = get_mirror_state(connection, mirror_name)
    if state is None:
        raise IntegrityViolation(f"mirror '{mirror_name}' was not persisted")
    return state
