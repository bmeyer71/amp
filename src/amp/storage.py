from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any, Protocol, Sequence, TypedDict
from uuid import uuid4

from .config import AppConfig, IntegritySettings, MirrorSettings, ensure_runtime_paths
from .errors import IntegrityViolation, LockUnavailableError
from .logging import StructuredLogger


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


@dataclass(frozen=True)
class LockLease:
    resource_id: str
    owner: str
    acquired_at: str
    expires_at: str


class BootstrapSummary(TypedDict):
    database_path: str
    schema_version: int
    applied_migrations: list[int]
    created_paths: list[str]
    mirrors_synced: int


@dataclass(frozen=True)
class MirrorState:
    name: str
    sources: tuple[str, ...]
    security_url: str | None
    suite: str
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    transport: str
    verify_signatures: bool
    include_sources: bool
    last_sync_status: str
    last_synced_at: str | None
    last_failure_at: str | None
    last_error: str | None
    package_count: int
    bytes_transferred: int
    integrity_status: str
    upstream_release_sha256: str | None
    suite_cohorts: tuple[SuiteCohortRecord, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "sources": [{"url": url} for url in self.sources],
            "security_url": self.security_url,
            "suite": self.suite,
            "components": list(self.components),
            "architectures": list(self.architectures),
            "transport": self.transport,
            "verify_signatures": self.verify_signatures,
            "include_sources": self.include_sources,
            "last_sync_status": self.last_sync_status,
            "last_synced_at": self.last_synced_at,
            "last_failure_at": self.last_failure_at,
            "last_error": self.last_error,
            "package_count": self.package_count,
            "bytes_transferred": self.bytes_transferred,
            "integrity_status": self.integrity_status,
            "upstream_release_sha256": self.upstream_release_sha256,
            "suite_cohorts": [c.to_dict() for c in self.suite_cohorts],
        }


@dataclass(frozen=True)
class CohortPeerRecord:
    peer_name: str
    peer_url: str
    status: str  # 'admitted' or 'quarantined'
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "peer_name": self.peer_name,
            "peer_url": self.peer_url,
            "status": self.status,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SuiteCohortRecord:
    domain: str
    suite: str
    release_sha256: str
    release_source_url: str
    synced_at: str
    admitted_peers: tuple[CohortPeerRecord, ...]
    quarantined_peers: tuple[CohortPeerRecord, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "domain": self.domain,
            "suite": self.suite,
            "release_sha256": self.release_sha256,
            "release_source_url": self.release_source_url,
            "synced_at": self.synced_at,
            "admitted_peers": [p.to_dict() for p in self.admitted_peers],
            "quarantined_peers": [p.to_dict() for p in self.quarantined_peers],
        }


@dataclass(frozen=True)
class ArtifactProvenanceRecord:
    blob_sha256: str
    artifact_relative_path: str
    suite: str
    domain: str
    source_url: str
    peer_name: str
    fetched_at: str


@dataclass(frozen=True)
class MirrorIndexRecord:
    relative_path: str
    checksum_sha256: str
    size: int
    compression: str
    fetched_at: str
    source_url: str
    domain: str


@dataclass(frozen=True)
class MirrorPackageRecord:
    package_name: str
    version: str
    architecture: str
    component: str
    filename: str
    size: int
    sha256: str
    blob_sha256: str
    source_index_path: str
    control_fields_json: str
    created_at: str


@dataclass(frozen=True)
class MirrorSourcePackageRecord:
    source_name: str
    version: str
    component: str
    directory: str
    files_json: str
    source_index_path: str
    control_fields_json: str
    created_at: str


@dataclass(frozen=True)
class BlobRecord:
    sha256: str
    size: int
    relative_path: str
    created_at: str

    def absolute_path(self, pool_path: Path) -> Path:
        return pool_path / self.relative_path


@dataclass(frozen=True)
class OperationRecord:
    id: str
    kind: str
    target: str | None
    status: str
    started_at: str
    completed_at: str | None
    exit_code: int | None
    detail: dict[str, Any] | None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "exit_code": self.exit_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class OperationEventRecord:
    id: int
    operation_id: str
    phase: str
    level: str
    message: str
    context: dict[str, Any] | None
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "operation_id": self.operation_id,
            "phase": self.phase,
            "level": self.level,
            "message": self.message,
            "context": self.context,
            "created_at": self.created_at,
        }


class LockManager(Protocol):
    def acquire(self, resource_id: str, owner: str, ttl_seconds: int) -> LockLease: ...

    def release(self, resource_id: str, owner: str) -> bool: ...

    def prune_stale(self) -> int: ...


MIGRATIONS = (
    Migration(
        version=1,
        name="baseline",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS mirrors (
                name TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                fallback_url_list TEXT NOT NULL DEFAULT '[]',
                security_url TEXT,
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                verify_signatures INTEGER NOT NULL,
                include_sources INTEGER NOT NULL,
                transport TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_synced_at TEXT,
                last_sync_status TEXT NOT NULL DEFAULT 'never',
                last_failure_at TEXT,
                last_error TEXT,
                upstream_release_sha256 TEXT,
                package_count INTEGER NOT NULL DEFAULT 0,
                bytes_transferred INTEGER NOT NULL DEFAULT 0,
                integrity_status TEXT NOT NULL DEFAULT 'unknown'
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                target TEXT,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                exit_code INTEGER,
                detail_json TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operation_id TEXT NOT NULL,
                phase TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                context_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (operation_id) REFERENCES operations(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS config_documents (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                document_text TEXT NOT NULL,
                imported_from TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS locks (
                resource_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                acquired_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS mirror_index_files (
                mirror_name TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                checksum_sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                compression TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (mirror_name, relative_path),
                FOREIGN KEY (mirror_name) REFERENCES mirrors(name) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS pool_blobs (
                sha256 TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                relative_path TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS mirror_packages (
                mirror_name TEXT NOT NULL,
                package_name TEXT NOT NULL,
                version TEXT NOT NULL,
                architecture TEXT NOT NULL,
                component TEXT NOT NULL,
                filename TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                blob_sha256 TEXT NOT NULL,
                source_index_path TEXT NOT NULL,
                control_fields_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                PRIMARY KEY (mirror_name, package_name, version, architecture, filename),
                FOREIGN KEY (mirror_name) REFERENCES mirrors(name) ON DELETE CASCADE,
                FOREIGN KEY (blob_sha256) REFERENCES pool_blobs(sha256) ON DELETE RESTRICT
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_mirror_packages_mirror_name
            ON mirror_packages(mirror_name)
            """,
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                source_kind TEXT NOT NULL,
                source_name TEXT NOT NULL,
                description TEXT,
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                package_count INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                frozen_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS snapshot_packages (
                snapshot_id INTEGER NOT NULL,
                package_name TEXT NOT NULL,
                version TEXT NOT NULL,
                architecture TEXT NOT NULL,
                component TEXT NOT NULL,
                filename TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                blob_sha256 TEXT NOT NULL,
                source_index_path TEXT NOT NULL,
                control_fields_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, package_name, version, architecture, filename),
                FOREIGN KEY (snapshot_id) REFERENCES snapshots(id) ON DELETE CASCADE,
                FOREIGN KEY (blob_sha256) REFERENCES pool_blobs(sha256) ON DELETE RESTRICT
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snapshot_packages_identity
            ON snapshot_packages(snapshot_id, package_name, architecture)
            """,
            """
            CREATE TABLE IF NOT EXISTS publications (
                name TEXT PRIMARY KEY,
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                active_snapshot_id INTEGER NOT NULL,
                active_revision INTEGER NOT NULL,
                active_root TEXT NOT NULL,
                published_at TEXT NOT NULL,
                FOREIGN KEY (active_snapshot_id) REFERENCES snapshots(id) ON DELETE RESTRICT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS publication_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                publication_name TEXT NOT NULL,
                snapshot_id INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                action TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                publish_root TEXT NOT NULL,
                published_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (publication_name) REFERENCES publications(name) ON DELETE CASCADE,
                UNIQUE (publication_name, revision)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS repositories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                description TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS repository_packages (
                repository_name TEXT NOT NULL,
                package_name TEXT NOT NULL,
                version TEXT NOT NULL,
                architecture TEXT NOT NULL,
                component TEXT NOT NULL,
                filename TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                blob_sha256 TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                source_ref TEXT,
                source_index_path TEXT,
                control_fields_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                PRIMARY KEY (repository_name, package_name, version, architecture, filename),
                FOREIGN KEY (repository_name) REFERENCES repositories(name) ON DELETE CASCADE,
                FOREIGN KEY (blob_sha256) REFERENCES pool_blobs(sha256) ON DELETE RESTRICT
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_repository_packages_repository
            ON repository_packages(repository_name)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_repository_packages_identity
            ON repository_packages(repository_name, package_name, architecture)
            """,
            """
            CREATE TABLE IF NOT EXISTS mirror_source_packages (
                mirror_name TEXT NOT NULL,
                source_name TEXT NOT NULL,
                version TEXT NOT NULL,
                component TEXT NOT NULL,
                directory TEXT NOT NULL,
                files_json TEXT NOT NULL,
                source_index_path TEXT NOT NULL,
                control_fields_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                PRIMARY KEY (mirror_name, source_name, version, source_index_path),
                FOREIGN KEY (mirror_name) REFERENCES mirrors(name) ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_mirror_source_packages_mirror_name
            ON mirror_source_packages(mirror_name)
            """,
            """
            CREATE TABLE IF NOT EXISTS snapshot_source_packages (
                snapshot_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                version TEXT NOT NULL,
                component TEXT NOT NULL,
                directory TEXT NOT NULL,
                files_json TEXT NOT NULL,
                source_index_path TEXT NOT NULL,
                control_fields_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, source_name, version, source_index_path),
                FOREIGN KEY (snapshot_id) REFERENCES snapshots(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snapshot_source_packages_snapshot_id
            ON snapshot_source_packages(snapshot_id, source_name, version)
            """,
            """
            CREATE TABLE IF NOT EXISTS publication_members (
                publication_name TEXT NOT NULL,
                snapshot_id INTEGER NOT NULL,
                snapshot_name TEXT NOT NULL,
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                member_order INTEGER NOT NULL,
                PRIMARY KEY (publication_name, member_order),
                FOREIGN KEY (publication_name) REFERENCES publications(name) ON DELETE CASCADE,
                FOREIGN KEY (snapshot_id) REFERENCES snapshots(id) ON DELETE RESTRICT,
                UNIQUE (publication_name, snapshot_id),
                UNIQUE (publication_name, snapshot_name),
                UNIQUE (publication_name, suite)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_publication_members_publication
            ON publication_members(publication_name)
            """,
            """
            CREATE TABLE IF NOT EXISTS publication_history_members (
                publication_history_id INTEGER NOT NULL,
                snapshot_id INTEGER NOT NULL,
                snapshot_name TEXT NOT NULL,
                suite TEXT NOT NULL,
                component_list TEXT NOT NULL,
                architecture_list TEXT NOT NULL,
                member_order INTEGER NOT NULL,
                PRIMARY KEY (publication_history_id, member_order),
                FOREIGN KEY (publication_history_id) REFERENCES publication_history(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_publication_history_members_history
            ON publication_history_members(publication_history_id)
            """,
        ),
    ),
    Migration(
        version=2,
        name="provenance",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS mirror_suite_cohorts (
                mirror_name TEXT NOT NULL,
                domain TEXT NOT NULL,
                suite TEXT NOT NULL,
                release_sha256 TEXT NOT NULL,
                release_source_url TEXT NOT NULL,
                synced_at TEXT NOT NULL,
                PRIMARY KEY (mirror_name, domain),
                FOREIGN KEY (mirror_name) REFERENCES mirrors(name) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS mirror_cohort_peers (
                mirror_name TEXT NOT NULL,
                domain TEXT NOT NULL,
                peer_name TEXT NOT NULL,
                peer_url TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                synced_at TEXT NOT NULL,
                PRIMARY KEY (mirror_name, domain, peer_name),
                FOREIGN KEY (mirror_name) REFERENCES mirrors(name) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS mirror_artifact_provenance (
                mirror_name TEXT NOT NULL,
                blob_sha256 TEXT NOT NULL,
                artifact_relative_path TEXT NOT NULL,
                suite TEXT NOT NULL,
                domain TEXT NOT NULL,
                source_url TEXT NOT NULL,
                peer_name TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (mirror_name, blob_sha256),
                FOREIGN KEY (mirror_name) REFERENCES mirrors(name) ON DELETE CASCADE
            )
            """,
            "ALTER TABLE mirror_index_files ADD COLUMN source_url TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE mirror_index_files ADD COLUMN domain TEXT NOT NULL DEFAULT ''",
        ),
    ),
    Migration(
        version=3,
        name="mirror-source-list",
        statements=(
            "ALTER TABLE mirrors ADD COLUMN source_list TEXT NOT NULL DEFAULT '[]'",
            """
            UPDATE mirrors
            SET source_list = json_insert(
                COALESCE(fallback_url_list, '[]'),
                '$[0]',
                url
            )
            WHERE source_list = '[]' AND COALESCE(url, '') != ''
            """,
        ),
    ),
    Migration(
        version=4,
        name="pool-blob-child-indexes",
        statements=(
            """
            CREATE INDEX IF NOT EXISTS idx_mirror_packages_blob_sha256
            ON mirror_packages(blob_sha256)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snapshot_packages_blob_sha256
            ON snapshot_packages(blob_sha256)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_repository_packages_blob_sha256
            ON repository_packages(blob_sha256)
            """,
        ),
    ),
    Migration(
        version=5,
        name="publication-activation-intents",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS publication_activation_intents (
                publication_name TEXT PRIMARY KEY,
                target_root TEXT NOT NULL
            )
            """,
        ),
    ),
)


def connect_database(path: Path, integrity: IntegritySettings) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute(
        f"PRAGMA foreign_keys = {'ON' if integrity.foreign_keys else 'OFF'}"
    )
    if integrity.wal_mode:
        connection.execute("PRAGMA journal_mode = WAL")
    connection.execute(f"PRAGMA busy_timeout = {integrity.busy_timeout_ms}")
    return connection


def connect_database_readonly(path: Path, integrity: IntegritySettings) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {integrity.busy_timeout_ms}")
    return connection


def bootstrap_storage(config: AppConfig) -> BootstrapSummary:
    created_paths = ensure_runtime_paths(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        applied_migrations = apply_migrations(connection)
        mirrors_synced = sync_mirrors(connection, config.mirrors)
        return {
            "database_path": str(config.paths.database_path),
            "schema_version": current_schema_version(connection),
            "applied_migrations": applied_migrations,
            "created_paths": [str(path) for path in created_paths],
            "mirrors_synced": mirrors_synced,
        }
    finally:
        connection.close()


def apply_migrations(connection: sqlite3.Connection) -> list[int]:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {
        row["version"]
        for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
    }
    all_versions = {m.version for m in MIGRATIONS}
    if applied:
        unknown = applied - all_versions
        if unknown:
            raise IntegrityViolation(
                "database schema version is unknown; run `amp db reset --execute` to recreate it"
            )
    else:
        existing_tables = {
            row["name"]
            for row in connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != 'schema_migrations'
                """
            )
        }
        if existing_tables:
            raise IntegrityViolation(
                "database schema metadata is missing or outdated; run `amp db reset --execute` to recreate it"
            )
    newly_applied: list[int] = []
    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        now = _utc_now()
        with connection:
            for statement in migration.statements:
                connection.execute(statement)
            connection.execute(
                """
                INSERT INTO schema_migrations(version, name, applied_at)
                VALUES(?, ?, ?)
                """,
                (migration.version, migration.name, now),
            )
        newly_applied.append(migration.version)
    return newly_applied


def current_schema_version(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
    ).fetchone()
    return int(row["version"])


def sync_mirrors(
    connection: sqlite3.Connection, mirrors: dict[str, MirrorSettings], *, commit: bool = True
) -> int:
    now = _utc_now()
    configured_names = tuple(sorted(mirrors))
    existing_states = {mirror.name: mirror for mirror in get_mirror_states(connection)}
    with connection if commit else nullcontext():
        for name, mirror in mirrors.items():
            if name not in existing_states:
                previous_name = _matching_renamed_mirror_state_name(
                    existing_states,
                    mirrors,
                    current_name=name,
                    mirror=mirror,
                )
                if previous_name is not None:
                    _rename_mirror_state(connection, previous_name, name)
                    existing_states[name] = existing_states.pop(previous_name)
            connection.execute(
                """
                INSERT INTO mirrors(
                    name,
                    source_list,
                    url,
                    fallback_url_list,
                    security_url,
                    suite,
                    component_list,
                    architecture_list,
                    verify_signatures,
                    include_sources,
                    transport,
                    created_at,
                    updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    source_list = excluded.source_list,
                    url = excluded.url,
                    fallback_url_list = excluded.fallback_url_list,
                    security_url = excluded.security_url,
                    suite = excluded.suite,
                    component_list = excluded.component_list,
                    architecture_list = excluded.architecture_list,
                    verify_signatures = excluded.verify_signatures,
                    include_sources = excluded.include_sources,
                    transport = excluded.transport,
                    updated_at = excluded.updated_at
                """,
                (
                    name,
                    json.dumps(list(mirror.source_urls)),
                    mirror.url,
                    json.dumps(list(mirror.source_urls[1:])),
                    mirror.security_url,
                    mirror.suite,
                    json.dumps(list(mirror.components)),
                    json.dumps(list(mirror.architectures)),
                    int(mirror.verify_signatures),
                    int(mirror.include_sources),
                    mirror.transport,
                    now,
                    now,
                ),
            )
        if configured_names:
            placeholders = ", ".join("?" for _ in configured_names)
            connection.execute(
                f"DELETE FROM mirrors WHERE name NOT IN ({placeholders})",
                configured_names,
            )
        else:
            connection.execute("DELETE FROM mirrors")
    return len(mirrors)


def _matching_renamed_mirror_state_name(
    existing_states: dict[str, MirrorState],
    mirrors: dict[str, MirrorSettings],
    *,
    current_name: str,
    mirror: MirrorSettings,
) -> str | None:
    suffix = f"-{mirror.suite}"
    candidates: list[str] = []
    if current_name.endswith(suffix):
        previous_name = current_name[: -len(suffix)]
        if previous_name:
            candidates.append(previous_name)
    else:
        candidates.append(f"{current_name}{suffix}")

    for candidate in candidates:
        if candidate in mirrors:
            continue
        existing_state = existing_states.get(candidate)
        if existing_state is None:
            continue
        if _mirror_state_matches_settings(existing_state, mirror):
            return candidate
    return None


def _mirror_state_matches_settings(state: MirrorState, mirror: MirrorSettings) -> bool:
    return (
        state.sources == mirror.source_urls
        and state.security_url == mirror.security_url
        and state.suite == mirror.suite
        and state.components == mirror.components
        and state.architectures == mirror.architectures
        and state.transport == mirror.transport
        and state.verify_signatures == mirror.verify_signatures
        and state.include_sources == mirror.include_sources
    )


def _rename_mirror_state(
    connection: sqlite3.Connection,
    old_name: str,
    new_name: str,
) -> None:
    connection.execute(
        """
        INSERT INTO mirrors(
            name,
            source_list,
            url,
            fallback_url_list,
            security_url,
            suite,
            component_list,
            architecture_list,
            verify_signatures,
            include_sources,
            transport,
            created_at,
            updated_at,
            last_synced_at,
            last_sync_status,
            last_failure_at,
            last_error,
            upstream_release_sha256,
            package_count,
            bytes_transferred,
            integrity_status
        )
        SELECT
            ?,
            source_list,
            url,
            fallback_url_list,
            security_url,
            suite,
            component_list,
            architecture_list,
            verify_signatures,
            include_sources,
            transport,
            created_at,
            updated_at,
            last_synced_at,
            last_sync_status,
            last_failure_at,
            last_error,
            upstream_release_sha256,
            package_count,
            bytes_transferred,
            integrity_status
        FROM mirrors
        WHERE name = ?
        """,
        (new_name, old_name),
    )
    connection.execute(
        "UPDATE mirror_index_files SET mirror_name = ? WHERE mirror_name = ?",
        (new_name, old_name),
    )
    connection.execute(
        "UPDATE mirror_packages SET mirror_name = ? WHERE mirror_name = ?",
        (new_name, old_name),
    )
    connection.execute(
        "UPDATE mirror_source_packages SET mirror_name = ? WHERE mirror_name = ?",
        (new_name, old_name),
    )
    connection.execute(
        "UPDATE mirror_suite_cohorts SET mirror_name = ? WHERE mirror_name = ?",
        (new_name, old_name),
    )
    connection.execute(
        "UPDATE mirror_cohort_peers SET mirror_name = ? WHERE mirror_name = ?",
        (new_name, old_name),
    )
    connection.execute(
        "UPDATE mirror_artifact_provenance SET mirror_name = ? WHERE mirror_name = ?",
        (new_name, old_name),
    )
    connection.execute("DELETE FROM mirrors WHERE name = ?", (old_name,))


def get_mirror_states(connection: sqlite3.Connection) -> list[MirrorState]:
    rows = connection.execute(
        """
        SELECT
            name,
            source_list,
            url,
            fallback_url_list,
            security_url,
            suite,
            component_list,
            architecture_list,
            transport,
            verify_signatures,
            include_sources,
            COALESCE(last_sync_status, 'never') AS last_sync_status,
            last_synced_at,
            last_failure_at,
            last_error,
            COALESCE(package_count, 0) AS package_count,
            COALESCE(bytes_transferred, 0) AS bytes_transferred,
            COALESCE(integrity_status, 'unknown') AS integrity_status,
            upstream_release_sha256
        FROM mirrors
        ORDER BY name
        """
    ).fetchall()
    return [
        _row_to_mirror_state(row, get_suite_cohort_provenances(connection, str(row["name"])))
        for row in rows
    ]


def get_mirror_state(connection: sqlite3.Connection, name: str) -> MirrorState | None:
    row = connection.execute(
        """
        SELECT
            name,
            source_list,
            url,
            fallback_url_list,
            security_url,
            suite,
            component_list,
            architecture_list,
            transport,
            verify_signatures,
            include_sources,
            COALESCE(last_sync_status, 'never') AS last_sync_status,
            last_synced_at,
            last_failure_at,
            last_error,
            COALESCE(package_count, 0) AS package_count,
            COALESCE(bytes_transferred, 0) AS bytes_transferred,
            COALESCE(integrity_status, 'unknown') AS integrity_status,
            upstream_release_sha256
        FROM mirrors
        WHERE name = ?
        """,
        (name,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_mirror_state(row, get_suite_cohort_provenances(connection, name))


def get_mirror_snapshot_references(connection: sqlite3.Connection, name: str) -> list[str]:
    rows = connection.execute(
        """
        SELECT name
        FROM snapshots
        WHERE source_kind = 'mirror' AND source_name = ?
        ORDER BY name
        """,
        (name,),
    ).fetchall()
    return [row["name"] for row in rows]


def delete_mirror(connection: sqlite3.Connection, name: str) -> bool:
    with connection:
        deleted = connection.execute("DELETE FROM mirrors WHERE name = ?", (name,))
    return deleted.rowcount == 1


def record_operation_start(
    connection: sqlite3.Connection,
    *,
    kind: str,
    target: str | None,
    detail: dict[str, Any] | None = None,
) -> str:
    operation_id = f"op-{uuid4().hex}"
    with connection:
        connection.execute(
            """
            INSERT INTO operations(id, kind, target, status, started_at, detail_json)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                kind,
                target,
                "running",
                _utc_now(),
                json.dumps(detail, sort_keys=True) if detail is not None else None,
            ),
        )
    return operation_id


def record_event(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    phase: str,
    level: str,
    message: str,
    context: dict[str, Any] | None = None,
) -> None:
    with connection:
        connection.execute(
            """
            INSERT INTO events(operation_id, phase, level, message, context_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                phase,
                level,
                message,
                json.dumps(context, sort_keys=True) if context is not None else None,
                _utc_now(),
            ),
        )


def finish_operation(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    status: str,
    exit_code: int,
    detail: dict[str, Any] | None = None,
    commit: bool = True,
) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            """
            UPDATE operations
            SET status = ?, completed_at = ?, exit_code = ?, detail_json = ?
            WHERE id = ?
            """,
            (
                status,
                _utc_now(),
                exit_code,
                json.dumps(detail, sort_keys=True) if detail is not None else None,
                operation_id,
            ),
        )


def get_operation(connection: sqlite3.Connection, operation_id: str) -> OperationRecord | None:
    row = connection.execute(
        """
        SELECT id, kind, target, status, started_at, completed_at, exit_code, detail_json
        FROM operations
        WHERE id = ?
        """,
        (operation_id,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_operation_record(row)


def list_operations(
    connection: sqlite3.Connection,
    *,
    status: str | None = None,
    kind: str | None = None,
    limit: int = 100,
) -> list[OperationRecord]:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    conditions: list[str] = []
    params: list[object] = []
    if status is not None:
        conditions.append("status = ?")
        params.append(status)
    if kind is not None:
        conditions.append("kind = ?")
        params.append(kind)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = connection.execute(
        f"""
        SELECT id, kind, target, status, started_at, completed_at, exit_code, detail_json
        FROM operations
        {where_clause}
        ORDER BY started_at DESC, id DESC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    return [_row_to_operation_record(row) for row in rows]


def list_operation_events(
    connection: sqlite3.Connection,
    operation_id: str,
) -> list[OperationEventRecord]:
    rows = connection.execute(
        """
        SELECT id, operation_id, phase, level, message, context_json, created_at
        FROM events
        WHERE operation_id = ?
        ORDER BY id
        """,
        (operation_id,),
    ).fetchall()
    return [_row_to_operation_event_record(row) for row in rows]


def replace_mirror_indexes(
    connection: sqlite3.Connection,
    mirror_name: str,
    records: list[MirrorIndexRecord],
    *,
    commit: bool = True,
) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            "DELETE FROM mirror_index_files WHERE mirror_name = ?",
            (mirror_name,),
        )
        connection.executemany(
            """
            INSERT INTO mirror_index_files(
                mirror_name,
                relative_path,
                checksum_sha256,
                size,
                compression,
                fetched_at,
                source_url,
                domain
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    mirror_name,
                    record.relative_path,
                    record.checksum_sha256,
                    record.size,
                    record.compression,
                    record.fetched_at,
                    record.source_url,
                    record.domain,
                )
                for record in records
            ],
        )


def replace_mirror_packages(
    connection: sqlite3.Connection,
    mirror_name: str,
    records: list[MirrorPackageRecord],
    *,
    commit: bool = True,
) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            "DELETE FROM mirror_packages WHERE mirror_name = ?",
            (mirror_name,),
        )
        connection.executemany(
            """
            INSERT INTO mirror_packages(
                mirror_name,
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
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
            (
                mirror_name,
                record.package_name,
                record.version,
                record.architecture,
                record.component,
                record.filename,
                record.size,
                record.sha256,
                    record.blob_sha256,
                    record.source_index_path,
                    record.control_fields_json,
                    record.created_at,
                )
                for record in records
            ],
        )


def replace_mirror_source_packages(
    connection: sqlite3.Connection,
    mirror_name: str,
    records: list[MirrorSourcePackageRecord],
    *,
    commit: bool = True,
) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            "DELETE FROM mirror_source_packages WHERE mirror_name = ?",
            (mirror_name,),
        )
        connection.executemany(
            """
            INSERT INTO mirror_source_packages(
                mirror_name,
                source_name,
                version,
                component,
                directory,
                files_json,
                source_index_path,
                control_fields_json,
                created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    mirror_name,
                    record.source_name,
                    record.version,
                    record.component,
                    record.directory,
                    record.files_json,
                    record.source_index_path,
                    record.control_fields_json,
                    record.created_at,
                )
                for record in records
            ],
        )


def get_pool_blob(connection: sqlite3.Connection, sha256: str) -> BlobRecord | None:
    row = connection.execute(
        """
        SELECT sha256, size, relative_path, created_at
        FROM pool_blobs
        WHERE sha256 = ?
        """,
        (sha256,),
    ).fetchone()
    if row is None:
        return None
    return BlobRecord(
        sha256=row["sha256"],
        size=int(row["size"]),
        relative_path=row["relative_path"],
        created_at=row["created_at"],
    )


def upsert_pool_blob(connection: sqlite3.Connection, blob: BlobRecord, *, commit: bool = True) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            """
            INSERT INTO pool_blobs(sha256, size, relative_path, created_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                size = excluded.size,
                relative_path = excluded.relative_path
            """,
            (blob.sha256, blob.size, blob.relative_path, blob.created_at),
        )


def update_mirror_sync_success(
    connection: sqlite3.Connection,
    *,
    mirror_name: str,
    release_sha256: str,
    package_count: int,
    bytes_transferred: int,
    suite_cohorts: list[SuiteCohortRecord] | None = None,
    artifact_provenance: list[ArtifactProvenanceRecord] | None = None,
    commit: bool = True,
) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            """
            UPDATE mirrors
            SET
                last_synced_at = ?,
                last_sync_status = 'success',
                last_error = NULL,
                package_count = ?,
                bytes_transferred = ?,
                integrity_status = 'verified',
                upstream_release_sha256 = ?
            WHERE name = ?
            """,
            (_utc_now(), package_count, bytes_transferred, release_sha256, mirror_name),
        )
        if suite_cohorts is not None:
            _replace_suite_cohort_provenance_rows(connection, mirror_name, suite_cohorts)
        if artifact_provenance is not None:
            _replace_artifact_provenance_rows(connection, mirror_name, artifact_provenance)


def update_mirror_sync_failure(
    connection: sqlite3.Connection,
    *,
    mirror_name: str,
    error_message: str,
    commit: bool = True,
) -> None:
    with connection if commit else nullcontext():
        connection.execute(
            """
            UPDATE mirrors
            SET
                last_sync_status = 'failed',
                last_failure_at = ?,
                last_error = ?,
                integrity_status = 'failed'
            WHERE name = ?
            """,
            (_utc_now(), error_message, mirror_name),
        )


def replace_suite_cohort_provenance(
    connection: sqlite3.Connection,
    mirror_name: str,
    cohorts: list[SuiteCohortRecord],
) -> None:
    with connection:
        _replace_suite_cohort_provenance_rows(connection, mirror_name, cohorts)


def _replace_suite_cohort_provenance_rows(
    connection: sqlite3.Connection,
    mirror_name: str,
    cohorts: list[SuiteCohortRecord],
) -> None:
    now = _utc_now()
    connection.execute(
        "DELETE FROM mirror_suite_cohorts WHERE mirror_name = ?",
        (mirror_name,),
    )
    connection.execute(
        "DELETE FROM mirror_cohort_peers WHERE mirror_name = ?",
        (mirror_name,),
    )
    connection.executemany(
        """
        INSERT INTO mirror_suite_cohorts(
            mirror_name, domain, suite, release_sha256, release_source_url, synced_at
        ) VALUES(?, ?, ?, ?, ?, ?)
        """,
        [
            (
                mirror_name,
                cohort.domain,
                cohort.suite,
                cohort.release_sha256,
                cohort.release_source_url,
                cohort.synced_at,
            )
            for cohort in cohorts
        ],
    )
    peer_rows: list[tuple[str, str, str, str, str, str | None, str]] = []
    for cohort in cohorts:
        for peer in cohort.admitted_peers:
            peer_rows.append(
                (mirror_name, cohort.domain, peer.peer_name, peer.peer_url, "admitted", None, now)
            )
        for peer in cohort.quarantined_peers:
            peer_rows.append(
                (
                    mirror_name,
                    cohort.domain,
                    peer.peer_name,
                    peer.peer_url,
                    "quarantined",
                    peer.reason,
                    now,
                )
            )
    connection.executemany(
        """
        INSERT INTO mirror_cohort_peers(
            mirror_name, domain, peer_name, peer_url, status, reason, synced_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?)
        """,
        peer_rows,
    )


def get_suite_cohort_provenances(
    connection: sqlite3.Connection,
    mirror_name: str,
) -> list[SuiteCohortRecord]:
    cohort_rows = connection.execute(
        """
        SELECT domain, suite, release_sha256, release_source_url, synced_at
        FROM mirror_suite_cohorts
        WHERE mirror_name = ?
        ORDER BY domain
        """,
        (mirror_name,),
    ).fetchall()
    if not cohort_rows:
        return []
    peer_rows = connection.execute(
        """
        SELECT domain, peer_name, peer_url, status, reason
        FROM mirror_cohort_peers
        WHERE mirror_name = ?
        ORDER BY domain, peer_name
        """,
        (mirror_name,),
    ).fetchall()
    peers_by_domain: dict[str, list[sqlite3.Row]] = {}
    for row in peer_rows:
        peers_by_domain.setdefault(str(row["domain"]), []).append(row)
    result: list[SuiteCohortRecord] = []
    for row in cohort_rows:
        domain = str(row["domain"])
        domain_peers = peers_by_domain.get(domain, [])
        admitted = tuple(
            CohortPeerRecord(
                peer_name=str(p["peer_name"]),
                peer_url=str(p["peer_url"]),
                status="admitted",
                reason=None,
            )
            for p in domain_peers
            if p["status"] == "admitted"
        )
        quarantined = tuple(
            CohortPeerRecord(
                peer_name=str(p["peer_name"]),
                peer_url=str(p["peer_url"]),
                status="quarantined",
                reason=str(p["reason"]) if p["reason"] is not None else None,
            )
            for p in domain_peers
            if p["status"] == "quarantined"
        )
        result.append(
            SuiteCohortRecord(
                domain=domain,
                suite=str(row["suite"]),
                release_sha256=str(row["release_sha256"]),
                release_source_url=str(row["release_source_url"]),
                synced_at=str(row["synced_at"]),
                admitted_peers=admitted,
                quarantined_peers=quarantined,
            )
        )
    return result


def replace_artifact_provenance(
    connection: sqlite3.Connection,
    mirror_name: str,
    records: list[ArtifactProvenanceRecord],
) -> None:
    with connection:
        _replace_artifact_provenance_rows(connection, mirror_name, records)


def _replace_artifact_provenance_rows(
    connection: sqlite3.Connection,
    mirror_name: str,
    records: list[ArtifactProvenanceRecord],
) -> None:
    connection.execute(
        "DELETE FROM mirror_artifact_provenance WHERE mirror_name = ?",
        (mirror_name,),
    )
    connection.executemany(
        """
        INSERT INTO mirror_artifact_provenance(
            mirror_name, blob_sha256, artifact_relative_path,
            suite, domain, source_url, peer_name, fetched_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                mirror_name,
                record.blob_sha256,
                record.artifact_relative_path,
                record.suite,
                record.domain,
                record.source_url,
                record.peer_name,
                record.fetched_at,
            )
            for record in records
        ],
    )


def get_artifact_provenance(
    connection: sqlite3.Connection,
    mirror_name: str,
    blob_sha256: str,
) -> ArtifactProvenanceRecord | None:
    row = connection.execute(
        """
        SELECT blob_sha256, artifact_relative_path, suite, domain, source_url, peer_name, fetched_at
        FROM mirror_artifact_provenance
        WHERE mirror_name = ? AND blob_sha256 = ?
        """,
        (mirror_name, blob_sha256),
    ).fetchone()
    if row is None:
        return None
    return ArtifactProvenanceRecord(
        blob_sha256=str(row["blob_sha256"]),
        artifact_relative_path=str(row["artifact_relative_path"]),
        suite=str(row["suite"]),
        domain=str(row["domain"]),
        source_url=str(row["source_url"]),
        peer_name=str(row["peer_name"]),
        fetched_at=str(row["fetched_at"]),
    )


def iter_pool_blobs(connection: sqlite3.Connection) -> list[BlobRecord]:
    rows = connection.execute(
        "SELECT sha256, size, relative_path, created_at FROM pool_blobs ORDER BY sha256"
    ).fetchall()
    return [
        BlobRecord(
            sha256=row["sha256"],
            size=int(row["size"]),
            relative_path=row["relative_path"],
            created_at=row["created_at"],
        )
        for row in rows
    ]


def iter_mirror_package_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT mirror_name, package_name, version, architecture, filename, sha256, blob_sha256
        FROM mirror_packages
        ORDER BY mirror_name, package_name, version, architecture
        """
    ).fetchall()


def iter_snapshot_package_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT snapshot_id, package_name, version, architecture, filename, sha256, blob_sha256
        FROM snapshot_packages
        ORDER BY snapshot_id, package_name, version, architecture
        """
    ).fetchall()


def iter_mirror_source_package_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT mirror_name, source_name, version, files_json
        FROM mirror_source_packages
        ORDER BY mirror_name, source_name, version
        """
    ).fetchall()


def iter_snapshot_source_package_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT snapshot_id, source_name, version, files_json
        FROM snapshot_source_packages
        ORDER BY snapshot_id, source_name, version
        """
    ).fetchall()


def iter_repository_package_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        """
        SELECT repository_name, package_name, version, architecture, filename, sha256, blob_sha256
        FROM repository_packages
        ORDER BY repository_name, package_name, version, architecture
        """
    ).fetchall()


def list_known_pool_paths(connection: sqlite3.Connection) -> set[str]:
    return {
        row["relative_path"]
        for row in connection.execute("SELECT relative_path FROM pool_blobs")
    }


def referenced_pool_blob_hashes(connection: sqlite3.Connection) -> set[str]:
    hashes = {row["blob_sha256"] for row in iter_mirror_package_rows(connection)}
    hashes.update(row["blob_sha256"] for row in iter_snapshot_package_rows(connection))
    hashes.update(row["blob_sha256"] for row in iter_repository_package_rows(connection))
    for row in iter_mirror_source_package_rows(connection):
        hashes.update(_source_file_blob_hashes(row["files_json"]))
    for row in iter_snapshot_source_package_rows(connection):
        hashes.update(_source_file_blob_hashes(row["files_json"]))
    return hashes


def delete_pool_blobs(connection: sqlite3.Connection, sha256_hashes: Sequence[str]) -> int:
    hashes = tuple(sha256_hashes)
    if not hashes:
        return 0
    deleted_rows = 0
    with connection:
        for start in range(0, len(hashes), 500):
            batch = hashes[start : start + 500]
            placeholders = ", ".join("?" for _ in batch)
            deleted = connection.execute(
                f"DELETE FROM pool_blobs WHERE sha256 IN ({placeholders})",
                batch,
            )
            deleted_rows += max(int(deleted.rowcount), 0)
    return deleted_rows


def delete_pool_blob(connection: sqlite3.Connection, sha256: str) -> bool:
    return delete_pool_blobs(connection, (sha256,)) == 1


class SQLiteLockManager:
    _CLEANUP_RESOURCE = "db:cleanup"

    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection

    def acquire(self, resource_id: str, owner: str, ttl_seconds: int) -> LockLease:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            acquired_at = now.isoformat()
            expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
            if resource_id == self._CLEANUP_RESOURCE:
                conflict = self._connection.execute(
                    "SELECT resource_id FROM locks WHERE expires_at > ? LIMIT 1", (acquired_at,)
                ).fetchone()
            else:
                conflict = self._connection.execute(
                    "SELECT resource_id FROM locks WHERE resource_id = ? AND expires_at > ?",
                    (self._CLEANUP_RESOURCE, acquired_at),
                ).fetchone()
            if conflict is not None:
                raise LockUnavailableError(f"resource '{conflict[0]}' is already locked")
            self._connection.execute(
                "DELETE FROM locks WHERE resource_id = ? AND expires_at <= ?",
                (resource_id, acquired_at),
            )
            try:
                self._connection.execute(
                    """
                    INSERT INTO locks(resource_id, owner, acquired_at, expires_at)
                    VALUES(?, ?, ?, ?)
                    """,
                    (resource_id, owner, acquired_at, expires_at),
                )
            except sqlite3.IntegrityError as exc:
                raise LockUnavailableError(
                    f"resource '{resource_id}' is already locked"
                ) from exc

        return LockLease(
            resource_id=resource_id,
            owner=owner,
            acquired_at=acquired_at,
            expires_at=expires_at,
        )

    def renew(self, lease: LockLease, ttl_seconds: int) -> bool:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            renewed = self._connection.execute(
                """
                UPDATE locks SET expires_at = ?
                WHERE resource_id = ? AND owner = ? AND expires_at > ?
                """,
                (
                    (now + timedelta(seconds=ttl_seconds)).isoformat(),
                    lease.resource_id, lease.owner, now.isoformat(),
                ),
            )
        return renewed.rowcount == 1

    def require(self, lease: LockLease) -> None:
        row = self._connection.execute(
            "SELECT 1 FROM locks WHERE resource_id = ? AND owner = ? AND expires_at > ?",
            (lease.resource_id, lease.owner, _utc_now()),
        ).fetchone()
        if row is None:
            raise LockUnavailableError(f"lost lock for resource '{lease.resource_id}'")

    @contextmanager
    def writing(self, *leases: LockLease) -> Iterator[None]:
        # A writer cannot take over a lease between this check and the commit.
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            for lease in leases:
                self.require(lease)
            yield

    @contextmanager
    def hold(
        self, resource_id: str, config: AppConfig, logger: StructuredLogger | None = None,
        *, renew: bool = True,
    ) -> Iterator[LockLease]:
        ttl = config.integrity.lock_ttl_seconds
        try:
            lease = self.acquire(resource_id, uuid4().hex, ttl)
        except LockUnavailableError:
            if logger is not None:
                logger.warning("storage.lock", "could not acquire resource lease", resource=resource_id)
            raise

        stop = Event()

        def heartbeat() -> None:
            interval = ttl / 3
            path = config.paths.database_path
            with closing(sqlite3.connect(path, timeout=interval)) as connection:
                manager = SQLiteLockManager(connection)
                while not stop.wait(interval):
                    try:
                        if manager.renew(lease, ttl):
                            continue
                    except sqlite3.OperationalError as exc:
                        if logger is not None:
                            logger.warning(
                                "storage.lock", "could not renew lease", resource=resource_id, error=str(exc)
                            )
                        continue
                    if logger is not None:
                        logger.warning("storage.lock", "lease expired or changed owner", resource=resource_id)
                    break

        thread = None
        try:
            if renew:
                context = copy_context()
                thread = Thread(target=context.run, args=(heartbeat,), name="amp-lock-heartbeat", daemon=True)
                thread.start()
            yield lease
        finally:
            stop.set()
            if thread is not None and thread.ident is not None:
                thread.join()
            self.release(resource_id, lease.owner)

    def release(self, resource_id: str, owner: str) -> bool:
        with self._connection:
            deleted = self._connection.execute(
                "DELETE FROM locks WHERE resource_id = ? AND owner = ?",
                (resource_id, owner),
            )
        return deleted.rowcount == 1

    def prune_stale(self) -> int:
        with self._connection:
            deleted = self._connection.execute(
                "DELETE FROM locks WHERE expires_at <= ?",
                (_utc_now(),),
            )
        return deleted.rowcount


def _row_to_operation_record(row: sqlite3.Row) -> OperationRecord:
    return OperationRecord(
        id=str(row["id"]),
        kind=str(row["kind"]),
        target=str(row["target"]) if row["target"] is not None else None,
        status=str(row["status"]),
        started_at=str(row["started_at"]),
        completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
        exit_code=int(row["exit_code"]) if row["exit_code"] is not None else None,
        detail=_decode_json_object(row["detail_json"], field_name="operations.detail_json"),
    )


def _row_to_operation_event_record(row: sqlite3.Row) -> OperationEventRecord:
    return OperationEventRecord(
        id=int(row["id"]),
        operation_id=str(row["operation_id"]),
        phase=str(row["phase"]),
        level=str(row["level"]),
        message=str(row["message"]),
        context=_decode_json_object(row["context_json"], field_name="events.context_json"),
        created_at=str(row["created_at"]),
    )


def _decode_json_object(value: object, *, field_name: str) -> dict[str, Any] | None:
    if value is None:
        return None
    decoded = json.loads(str(value))
    if not isinstance(decoded, dict):
        raise IntegrityViolation(f"{field_name} must decode to a JSON object")
    return decoded


def _row_to_mirror_state(
    row: sqlite3.Row,
    suite_cohorts: list[SuiteCohortRecord] | None = None,
) -> MirrorState:
    source_list_raw = row["source_list"]
    sources = tuple(json.loads(source_list_raw)) if source_list_raw not in (None, "") else ()
    if not sources:
        legacy_fallbacks = tuple(json.loads(row["fallback_url_list"]))
        legacy_primary = str(row["url"]).strip()
        sources = tuple(
            source_url
            for source_url in (legacy_primary, *legacy_fallbacks)
            if source_url
        )
    return MirrorState(
        name=row["name"],
        sources=sources,
        security_url=row["security_url"],
        suite=row["suite"],
        components=tuple(json.loads(row["component_list"])),
        architectures=tuple(json.loads(row["architecture_list"])),
        transport=row["transport"],
        verify_signatures=bool(row["verify_signatures"]),
        include_sources=bool(row["include_sources"]),
        last_sync_status=row["last_sync_status"],
        last_synced_at=row["last_synced_at"],
        last_failure_at=row["last_failure_at"],
        last_error=row["last_error"],
        package_count=int(row["package_count"]),
        bytes_transferred=int(row["bytes_transferred"]),
        integrity_status=row["integrity_status"],
        upstream_release_sha256=row["upstream_release_sha256"],
        suite_cohorts=tuple(suite_cohorts) if suite_cohorts else (),
    )


def _source_file_blob_hashes(files_json: str) -> set[str]:
    hashes: set[str] = set()
    for file_entry in json.loads(files_json):
        blob_sha256 = file_entry.get("blob_sha256")
        if isinstance(blob_sha256, str):
            hashes.add(blob_sha256)
    return hashes


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()
