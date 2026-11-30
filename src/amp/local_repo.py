from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tarfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from .config import AppConfig
from .errors import ConfigValidationError, IntegrityViolation, ValidationIssue
from .exit_codes import ExitCode
from .storage import (
    BlobRecord,
    SQLiteLockManager,
    apply_migrations,
    connect_database,
    connect_database_readonly,
    finish_operation,
    get_pool_blob,
    record_event,
    record_operation_start,
    sync_mirrors,
    upsert_pool_blob,
)


@dataclass(frozen=True)
class RepositoryState:
    name: str
    suite: str
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    description: str | None
    created_at: str
    package_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "suite": self.suite,
            "components": list(self.components),
            "architectures": list(self.architectures),
            "description": self.description,
            "created_at": self.created_at,
            "package_count": self.package_count,
        }


def create_repository(
    config: AppConfig,
    *,
    name: str,
    suite: str,
    components: list[str],
    architectures: list[str],
    description: str | None,
    logger: Any,
) -> dict[str, object]:
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        existing = _get_repository_row(connection, name)
        if existing is not None:
            raise ConfigValidationError(
                [ValidationIssue("repository.name", f"repository '{name}' already exists")]
            )
        if not components:
            raise ConfigValidationError([ValidationIssue("repository.components", "must not be empty")])
        if not architectures:
            raise ConfigValidationError([ValidationIssue("repository.architectures", "must not be empty")])

        operation_id = record_operation_start(
            connection,
            kind="repository_create",
            target=name,
            detail={"repository": name},
        )
        now = _utc_now()
        with connection:
            connection.execute(
                """
                INSERT INTO repositories(
                    name,
                    suite,
                    component_list,
                    architecture_list,
                    description,
                    created_at
                ) VALUES(?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    suite,
                    json.dumps(components),
                    json.dumps(architectures),
                    description,
                    now,
                ),
            )
        record_event(
            connection,
            operation_id=operation_id,
            phase="create",
            level="INFO",
            message="repository created",
            context={"repository": name},
        )
        finish_operation(
            connection,
            operation_id=operation_id,
            status="success",
            exit_code=int(ExitCode.SUCCESS),
            detail={"repository": name},
        )
        logger.info("repo.create", "repository created", repository=name)
        repository = _get_repository_state(connection, name)
        if repository is None:
            raise IntegrityViolation(f"repository '{name}' was not persisted")
        return repository.to_dict()
    finally:
        connection.close()


def list_repositories(config: AppConfig) -> list[dict[str, object]]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        rows = connection.execute(
            """
            SELECT
                repositories.name,
                repositories.suite,
                repositories.component_list,
                repositories.architecture_list,
                repositories.description,
                repositories.created_at,
                COUNT(repository_packages.package_name) AS package_count
            FROM repositories
            LEFT JOIN repository_packages
                ON repository_packages.repository_name = repositories.name
            GROUP BY
                repositories.name,
                repositories.suite,
                repositories.component_list,
                repositories.architecture_list,
                repositories.description,
                repositories.created_at
            ORDER BY repositories.name
            """
        ).fetchall()
        return [_repository_from_row(row).to_dict() for row in rows]
    finally:
        connection.close()


def show_repository(config: AppConfig, name: str) -> dict[str, object]:
    connection = connect_database_readonly(config.paths.database_path, config.integrity)
    try:
        repository = _get_repository_state(connection, name)
        if repository is None:
            raise ConfigValidationError(
                [ValidationIssue("repository", f"unknown repository '{name}'")]
            )
        packages = connection.execute(
            """
            SELECT package_name, version, architecture, component, filename
            FROM repository_packages
            WHERE repository_name = ?
            ORDER BY package_name, version, architecture
            """,
            (name,),
        ).fetchall()
        payload = repository.to_dict()
        payload["packages"] = [
            {
                "package_name": row["package_name"],
                "version": row["version"],
                "architecture": row["architecture"],
                "component": row["component"],
                "filename": row["filename"],
            }
            for row in packages
        ]
        return payload
    finally:
        connection.close()


def remove_repository(config: AppConfig, *, name: str, logger: Any) -> dict[str, object]:
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        repository = _get_repository_state(connection, name)
        if repository is None:
            raise ConfigValidationError(
                [ValidationIssue("repository", f"unknown repository '{name}'")]
            )
        snapshot_row = connection.execute(
            """
            SELECT name
            FROM snapshots
            WHERE source_kind = 'repository' AND source_name = ?
            LIMIT 1
            """,
            (name,),
        ).fetchone()
        if snapshot_row is not None:
            raise IntegrityViolation(
                f"repository '{name}' is referenced by snapshot '{snapshot_row['name']}'"
            )

        operation_id = record_operation_start(
            connection,
            kind="repository_remove",
            target=name,
            detail={"repository": name},
        )
        with connection:
            connection.execute("DELETE FROM repositories WHERE name = ?", (name,))
        finish_operation(
            connection,
            operation_id=operation_id,
            status="success",
            exit_code=int(ExitCode.SUCCESS),
            detail={"repository": name},
        )
        logger.info("repo.remove", "repository removed", repository=name)
        return {"removed_repository": name}
    finally:
        connection.close()


def import_mirror_packages(
    config: AppConfig,
    *,
    repository_name: str,
    mirror_name: str,
    logger: Any,
) -> dict[str, object]:
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        sync_mirrors(connection, config.mirrors)
        repository = _get_repository_state(connection, repository_name)
        if repository is None:
            raise ConfigValidationError(
                [ValidationIssue("repository", f"unknown repository '{repository_name}'")]
            )
        mirror_exists = connection.execute(
            "SELECT name FROM mirrors WHERE name = ?",
            (mirror_name,),
        ).fetchone()
        if mirror_exists is None:
            raise ConfigValidationError(
                [ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")]
            )

        lock_manager = SQLiteLockManager(connection)
        with lock_manager.hold(f"repository:{repository_name}", config, logger, renew=False):
            operation_id = record_operation_start(
                connection,
                kind="repository_import_mirror",
                target=repository_name,
                detail={"repository": repository_name, "mirror": mirror_name},
            )
            rows = connection.execute(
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
                    control_fields_json,
                    created_at
                FROM mirror_packages
                WHERE mirror_name = ?
                """,
                (mirror_name,),
            ).fetchall()
            with connection:
                for row in rows:
                    connection.execute(
                        """
                        INSERT INTO repository_packages(
                            repository_name,
                            package_name,
                            version,
                            architecture,
                            component,
                            filename,
                            size,
                            sha256,
                            blob_sha256,
                            source_kind,
                            source_ref,
                            source_index_path,
                            control_fields_json,
                            created_at
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(repository_name, package_name, version, architecture, filename) DO UPDATE SET
                            component = excluded.component,
                            size = excluded.size,
                            sha256 = excluded.sha256,
                            blob_sha256 = excluded.blob_sha256,
                            source_kind = excluded.source_kind,
                            source_ref = excluded.source_ref,
                            source_index_path = excluded.source_index_path,
                            control_fields_json = excluded.control_fields_json
                        """,
                        (
                            repository_name,
                            row["package_name"],
                            row["version"],
                            row["architecture"],
                            row["component"],
                            row["filename"],
                            int(row["size"]),
                            row["sha256"],
                            row["blob_sha256"],
                            "mirror",
                            mirror_name,
                            row["source_index_path"],
                            row["control_fields_json"],
                            row["created_at"],
                        ),
                    )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={"repository": repository_name, "imported_count": len(rows)},
            )
            logger.info(
                "repo.import",
                "imported mirror packages",
                repository=repository_name,
                mirror=mirror_name,
                package_count=len(rows),
            )
            current = _get_repository_state(connection, repository_name)
            if current is None:
                raise IntegrityViolation(f"repository '{repository_name}' disappeared after import")
            return current.to_dict()
    finally:
        connection.close()


def add_package_file(
    config: AppConfig,
    *,
    repository_name: str,
    file_path: Path,
    component: str | None,
    logger: Any,
) -> dict[str, object]:
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        repository = _get_repository_state(connection, repository_name)
        if repository is None:
            raise ConfigValidationError(
                [ValidationIssue("repository", f"unknown repository '{repository_name}'")]
            )
        if not file_path.exists():
            raise ConfigValidationError(
                [ValidationIssue("file", f"package file not found: {file_path}")]
            )

        component_name = component or repository.components[0]
        if component_name not in repository.components:
            raise ConfigValidationError(
                [ValidationIssue("component", f"component '{component_name}' is not configured for repository '{repository_name}'")]
            )

        lock_manager = SQLiteLockManager(connection)
        with lock_manager.hold(f"repository:{repository_name}", config, logger, renew=False):
            operation_id = record_operation_start(
                connection,
                kind="repository_add_file",
                target=repository_name,
                detail={"repository": repository_name, "file": str(file_path)},
            )
            metadata = _read_deb_metadata(file_path)
            if metadata["Architecture"] not in repository.architectures:
                raise ConfigValidationError(
                    [ValidationIssue("architecture", f"architecture '{metadata['Architecture']}' is not configured for repository '{repository_name}'")]
                )

            blob = _materialize_local_blob(connection, config, file_path)
            filename = _repository_pool_filename(component_name, metadata["Package"], file_path.name)
            control_fields = {
                key: value
                for key, value in metadata.items()
                if key not in {"Package", "Version", "Architecture"}
            }
            with connection:
                connection.execute(
                    """
                    INSERT INTO repository_packages(
                        repository_name,
                        package_name,
                        version,
                        architecture,
                        component,
                        filename,
                        size,
                        sha256,
                        blob_sha256,
                        source_kind,
                        source_ref,
                        source_index_path,
                        control_fields_json,
                        created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(repository_name, package_name, version, architecture, filename) DO UPDATE SET
                        component = excluded.component,
                        size = excluded.size,
                        sha256 = excluded.sha256,
                        blob_sha256 = excluded.blob_sha256,
                        source_kind = excluded.source_kind,
                        source_ref = excluded.source_ref,
                        source_index_path = excluded.source_index_path,
                        control_fields_json = excluded.control_fields_json
                    """,
                    (
                        repository_name,
                        metadata["Package"],
                        metadata["Version"],
                        metadata["Architecture"],
                        component_name,
                        filename,
                        blob.size,
                        blob.sha256,
                        blob.sha256,
                        "local_file",
                        str(file_path.resolve()),
                        None,
                        json.dumps(control_fields, sort_keys=True),
                        _utc_now(),
                    ),
                )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={"repository": repository_name, "package": metadata["Package"], "version": metadata["Version"]},
            )
            logger.info(
                "repo.add_file",
                "added package file to repository",
                repository=repository_name,
                package_name=metadata["Package"],
                version=metadata["Version"],
            )
            current = _get_repository_state(connection, repository_name)
            if current is None:
                raise IntegrityViolation(f"repository '{repository_name}' disappeared after add-file")
            return current.to_dict()
    finally:
        connection.close()


def remove_repository_package(
    config: AppConfig,
    *,
    repository_name: str,
    package_name: str,
    version: str | None,
    architecture: str | None,
    logger: Any,
) -> dict[str, object]:
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        repository = _get_repository_state(connection, repository_name)
        if repository is None:
            raise ConfigValidationError(
                [ValidationIssue("repository", f"unknown repository '{repository_name}'")]
            )

        lock_manager = SQLiteLockManager(connection)
        with lock_manager.hold(f"repository:{repository_name}", config, logger, renew=False):
            operation_id = record_operation_start(
                connection,
                kind="repository_remove_package",
                target=repository_name,
                detail={"repository": repository_name, "package_name": package_name},
            )
            clauses = ["repository_name = ?", "package_name = ?"]
            params: list[object] = [repository_name, package_name]
            if version is not None:
                clauses.append("version = ?")
                params.append(version)
            if architecture is not None:
                clauses.append("architecture = ?")
                params.append(architecture)
            with connection:
                deleted = connection.execute(
                    f"DELETE FROM repository_packages WHERE {' AND '.join(clauses)}",
                    tuple(params),
                )
            if deleted.rowcount == 0:
                raise ConfigValidationError(
                    [ValidationIssue("package", f"no matching package rows found for '{package_name}'")]
                )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={"repository": repository_name, "removed_rows": deleted.rowcount},
            )
            logger.info(
                "repo.remove_package",
                "removed package rows from repository",
                repository=repository_name,
                package_name=package_name,
                removed_rows=deleted.rowcount,
            )
            return {"repository": repository_name, "removed_rows": deleted.rowcount}
    finally:
        connection.close()


def _get_repository_state(connection: sqlite3.Connection, name: str) -> RepositoryState | None:
    row = _get_repository_row(connection, name)
    return _repository_from_row(row) if row is not None else None


def _get_repository_row(connection: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT
            repositories.name,
            repositories.suite,
            repositories.component_list,
            repositories.architecture_list,
            repositories.description,
            repositories.created_at,
            COUNT(repository_packages.package_name) AS package_count
        FROM repositories
        LEFT JOIN repository_packages
            ON repository_packages.repository_name = repositories.name
        WHERE repositories.name = ?
        GROUP BY
            repositories.name,
            repositories.suite,
            repositories.component_list,
            repositories.architecture_list,
            repositories.description,
            repositories.created_at
        """,
        (name,),
    ).fetchone()


def _repository_from_row(row: sqlite3.Row) -> RepositoryState:
    return RepositoryState(
        name=row["name"],
        suite=row["suite"],
        components=tuple(json.loads(row["component_list"])),
        architectures=tuple(json.loads(row["architecture_list"])),
        description=row["description"],
        created_at=row["created_at"],
        package_count=int(row["package_count"]),
    )


def _materialize_local_blob(
    connection: sqlite3.Connection,
    config: AppConfig,
    file_path: Path,
) -> BlobRecord:
    content = file_path.read_bytes()
    blob_sha = sha256(content).hexdigest()
    existing = get_pool_blob(connection, blob_sha)
    if existing is not None:
        target = existing.absolute_path(config.paths.pool_path)
        if target.exists() and target.stat().st_size == existing.size:
            return existing

    relative_path = f"{blob_sha[:2]}/{blob_sha[2:4]}/{blob_sha}"
    destination = config.paths.pool_path / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = config.paths.temp_path / f"{blob_sha}.upload"
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(file_path, temp_path)
    os.replace(temp_path, destination)
    blob = BlobRecord(
        sha256=blob_sha,
        size=len(content),
        relative_path=relative_path,
        created_at=_utc_now(),
    )
    upsert_pool_blob(connection, blob)
    return blob


def _repository_pool_filename(component: str, package_name: str, original_name: str) -> str:
    prefix = package_name[:4] if package_name.startswith("lib") and len(package_name) > 3 else package_name[0]
    return f"pool/{component}/{prefix}/{package_name}/{original_name}"


def _read_deb_metadata(file_path: Path) -> dict[str, str]:
    members = _read_ar_members(file_path.read_bytes())
    control_member_name = next(
        (
            name
            for name in members
            if name.startswith("control.tar.")
        ),
        None,
    )
    if control_member_name is None:
        raise IntegrityViolation(f"package file does not contain control.tar archive: {file_path}")
    control_bytes = members[control_member_name]
    if control_member_name.endswith(".zst"):
        try:
            import zstandard as zstd  # type: ignore
        except ImportError as exc:  # pragma: no cover - exercised only when zstd packages are used
            raise IntegrityViolation(
                "zstd-compressed Debian packages require the 'zstandard' Python package"
            ) from exc
        control_bytes = zstd.ZstdDecompressor().decompress(control_bytes)
        tar = tarfile.open(fileobj=io.BytesIO(control_bytes), mode="r:")
    else:
        tar = tarfile.open(fileobj=io.BytesIO(control_bytes), mode="r:*")
    with tar:
        member = tar.extractfile("control") or tar.extractfile("./control")
        if member is None:
            raise IntegrityViolation(f"package file does not contain control metadata: {file_path}")
        metadata = _parse_control_fields(member.read().decode("utf-8"))
    required = ("Package", "Version", "Architecture")
    missing = [field for field in required if field not in metadata]
    if missing:
        raise IntegrityViolation(
            f"package control metadata is missing required fields: {', '.join(missing)}"
        )
    return metadata


def _read_ar_members(content: bytes) -> dict[str, bytes]:
    if not content.startswith(b"!<arch>\n"):
        raise IntegrityViolation("package file is not a valid ar archive")
    members: dict[str, bytes] = {}
    offset = 8
    while offset + 60 <= len(content):
        header = content[offset : offset + 60]
        offset += 60
        name = header[:16].decode("utf-8").strip().rstrip("/")
        size = int(header[48:58].decode("utf-8").strip())
        data = content[offset : offset + size]
        offset += size
        if size % 2 == 1:
            offset += 1
        members[name] = data
    return members


def _parse_control_fields(payload: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current_key: str | None = None
    for line in payload.splitlines():
        if not line:
            continue
        if line.startswith(" ") and current_key is not None:
            fields[current_key] = f"{fields[current_key]}\n{line[1:]}"
            continue
        key, value = line.split(":", 1)
        current_key = key.strip()
        fields[current_key] = value.strip()
    return fields


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()
