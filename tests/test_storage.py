from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from amp import storage
from amp.config import (
    MirrorSettings,
    build_mirror_sources,
    load_config,
    render_starter_config,
)
from amp.errors import LockUnavailableError
from amp.storage import (
    ArtifactProvenanceRecord,
    CohortPeerRecord,
    SQLiteLockManager,
    SuiteCohortRecord,
    apply_migrations,
    bootstrap_storage,
    connect_database,
    finish_operation,
    get_artifact_provenance,
    get_operation,
    get_suite_cohort_provenances,
    list_operation_events,
    list_operations,
    record_event,
    record_operation_start,
    replace_artifact_provenance,
    replace_suite_cohort_provenance,
    sync_mirrors,
    update_mirror_sync_success,
)


def test_bootstrap_creates_foundation_schema(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)

    summary = bootstrap_storage(config)

    assert summary["schema_version"] == 5
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "schema_migrations" in tables
        assert "operations" in tables
        assert "events" in tables
        assert "config_documents" in tables
        assert "locks" in tables
        assert "mirror_index_files" in tables
        assert "pool_blobs" in tables
        assert "mirror_packages" in tables
        assert "snapshots" in tables
        assert "snapshot_packages" in tables
        assert "publications" in tables
        assert "publication_history" in tables
        assert "repositories" in tables
        assert "repository_packages" in tables
        assert "mirror_source_packages" in tables
        assert "snapshot_source_packages" in tables
        assert "mirror_suite_cohorts" in tables
        assert "mirror_cohort_peers" in tables
        assert "mirror_artifact_provenance" in tables
        mirror_package_indexes = {
            row["name"] for row in connection.execute("PRAGMA index_list('mirror_packages')")
        }
        snapshot_package_indexes = {
            row["name"] for row in connection.execute("PRAGMA index_list('snapshot_packages')")
        }
        repository_package_indexes = {
            row["name"] for row in connection.execute("PRAGMA index_list('repository_packages')")
        }
        assert "idx_mirror_packages_blob_sha256" in mirror_package_indexes
        assert "idx_snapshot_packages_blob_sha256" in snapshot_package_indexes
        assert "idx_repository_packages_blob_sha256" in repository_package_indexes
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal_mode.lower() == "wal"
    finally:
        connection.close()


def test_sqlite_lock_manager_blocks_conflicts(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)
    bootstrap_storage(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        manager = SQLiteLockManager(connection)
        lease = manager.acquire("mirror:debian", "worker-a", 60)

        assert lease.owner == "worker-a"
        with pytest.raises(LockUnavailableError):
            manager.acquire("mirror:debian", "worker-b", 60)
        with pytest.raises(LockUnavailableError):
            manager.acquire("mirror:debian", "worker-a", 60)

        assert manager.release("mirror:debian", "worker-a")
        replacement = manager.acquire("mirror:debian", "worker-b", 60)
        assert replacement.owner == "worker-b"
    finally:
        connection.close()


def test_lease_renewal_and_expired_writer_fencing(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)
    bootstrap_storage(config)
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(storage, "datetime", Clock)
    first = connect_database(config.paths.database_path, config.integrity)
    second = connect_database(config.paths.database_path, config.integrity)
    try:
        old, successor = SQLiteLockManager(first), SQLiteLockManager(second)
        previous = old.acquire("mirror:debian", "old", 10)
        successor.acquire("mirror:ubuntu", "new", 10)
        now += timedelta(seconds=7)
        assert old.renew(previous, 10)
        now += timedelta(seconds=4)
        with pytest.raises(LockUnavailableError):
            successor.acquire("mirror:debian", "new", 10)
        now += timedelta(seconds=7)
        assert not old.renew(previous, 10)
        current = successor.acquire("mirror:debian", "new", 10)
        with pytest.raises(LockUnavailableError), old.writing(previous):
            pytest.fail("the expired owner was allowed to write")
        assert not old.release(previous.resource_id, previous.owner)
        with successor.writing(current):
            successor.require(current)
        with pytest.raises(LockUnavailableError):
            old.acquire("db:cleanup", "maintenance", 10)
        assert successor.release(current.resource_id, current.owner)
        with old.hold("db:cleanup", config, renew=False):
            with pytest.raises(LockUnavailableError):
                successor.acquire("mirror:debian", "new", 10)
        assert successor.acquire("mirror:debian", "new", 10).owner == "new"
    finally:
        first.close()
        second.close()


def test_partial_batch_acquisition_releases_its_earlier_lease(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)
    bootstrap_storage(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        locks = SQLiteLockManager(connection)
        with locks.hold("snapshot:busy", config, renew=False):
            with (
                pytest.raises(LockUnavailableError),
                locks.hold("snapshot:first", config, renew=False),
                locks.hold("snapshot:busy", config, renew=False),
            ):
                pytest.fail("the conflicting lease was acquired")
            with locks.hold("snapshot:first", config, renew=False):
                pass
    finally:
        connection.close()


def test_apply_migrations_restores_pool_blob_child_indexes(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)
    bootstrap_storage(config)

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        with connection:
            connection.execute("DROP INDEX idx_mirror_packages_blob_sha256")
            connection.execute("DROP INDEX idx_snapshot_packages_blob_sha256")
            connection.execute("DROP INDEX idx_repository_packages_blob_sha256")
            connection.execute("DELETE FROM schema_migrations WHERE version = 4")
        newly_applied = apply_migrations(connection)
        assert newly_applied == [4]
        mirror_package_indexes = {
            row["name"] for row in connection.execute("PRAGMA index_list('mirror_packages')")
        }
        snapshot_package_indexes = {
            row["name"] for row in connection.execute("PRAGMA index_list('snapshot_packages')")
        }
        repository_package_indexes = {
            row["name"] for row in connection.execute("PRAGMA index_list('repository_packages')")
        }
        assert "idx_mirror_packages_blob_sha256" in mirror_package_indexes
        assert "idx_snapshot_packages_blob_sha256" in snapshot_package_indexes
        assert "idx_repository_packages_blob_sha256" in repository_package_indexes
    finally:
        connection.close()


def test_storage_exposes_operations_and_events(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)
    bootstrap_storage(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        operation_id = record_operation_start(
            connection,
            kind="mirror_sync",
            target="local",
            detail={"mirror": "local"},
        )
        record_event(
            connection,
            operation_id=operation_id,
            phase="download",
            level="INFO",
            message="downloading release indexes",
            context={"mirror": "local", "step": 1},
        )
        finish_operation(
            connection,
            operation_id=operation_id,
            status="success",
            exit_code=0,
            detail={"mirror": "local", "package_count": 1},
        )

        operation = get_operation(connection, operation_id)
        assert operation is not None
        assert operation.to_dict()["detail"] == {"mirror": "local", "package_count": 1}
        assert operation.status == "success"
        assert operation.exit_code == 0

        operations = list_operations(connection, status="success", kind="mirror_sync")
        assert [entry.id for entry in operations] == [operation_id]

        events = list_operation_events(connection, operation_id)
        assert len(events) == 1
        assert events[0].context == {"mirror": "local", "step": 1}
        assert events[0].message == "downloading release indexes"
    finally:
        connection.close()


def test_update_mirror_sync_success_is_atomic_for_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_config(config_path)
    bootstrap_storage(config)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        sync_mirrors(
            connection,
            {
                "local": MirrorSettings(
                    sources=build_mirror_sources(("file:///mirror",)),
                    suite="test",
                    components=("main",),
                    architectures=("amd64",),
                    verify_signatures=False,
                    transport="file",
                )
            },
        )
        original_cohort = SuiteCohortRecord(
            domain="primary",
            suite="test",
            release_sha256="a" * 64,
            release_source_url="file:///mirror/dists/test/Release",
            synced_at="2026-06-15T00:00:00Z",
            admitted_peers=(
                CohortPeerRecord(
                    peer_name="primary",
                    peer_url="file:///mirror",
                    status="admitted",
                    reason=None,
                ),
            ),
            quarantined_peers=(),
        )
        original_artifact = ArtifactProvenanceRecord(
            blob_sha256="b" * 64,
            artifact_relative_path="pool/hello_1.0_amd64.deb",
            suite="test",
            domain="primary",
            source_url="file:///mirror/pool/hello_1.0_amd64.deb",
            peer_name="primary",
            fetched_at="2026-06-15T00:00:00Z",
        )
        replace_suite_cohort_provenance(connection, "local", [original_cohort])
        replace_artifact_provenance(connection, "local", [original_artifact])

        def fail_artifact_replace(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("amp.storage._replace_artifact_provenance_rows", fail_artifact_replace)

        with pytest.raises(RuntimeError, match="boom"):
            update_mirror_sync_success(
                connection,
                mirror_name="local",
                release_sha256="c" * 64,
                package_count=7,
                bytes_transferred=4096,
                suite_cohorts=[
                    SuiteCohortRecord(
                        domain="primary",
                        suite="test",
                        release_sha256="c" * 64,
                        release_source_url="file:///replacement/dists/test/Release",
                        synced_at="2026-06-15T01:00:00Z",
                        admitted_peers=(
                            CohortPeerRecord(
                                peer_name="replacement",
                                peer_url="file:///replacement",
                                status="admitted",
                                reason=None,
                            ),
                        ),
                        quarantined_peers=(),
                    )
                ],
                artifact_provenance=[
                    ArtifactProvenanceRecord(
                        blob_sha256="d" * 64,
                        artifact_relative_path="pool/replacement_1.0_amd64.deb",
                        suite="test",
                        domain="primary",
                        source_url="file:///replacement/pool/replacement_1.0_amd64.deb",
                        peer_name="replacement",
                        fetched_at="2026-06-15T01:00:00Z",
                    )
                ],
            )

        mirror_row = connection.execute(
            """
            SELECT last_sync_status, package_count, bytes_transferred, upstream_release_sha256
            FROM mirrors
            WHERE name = ?
            """,
            ("local",),
        ).fetchone()
        assert mirror_row is not None
        assert mirror_row["last_sync_status"] == "never"
        assert mirror_row["package_count"] == 0
        assert mirror_row["bytes_transferred"] == 0
        assert mirror_row["upstream_release_sha256"] is None
        assert get_suite_cohort_provenances(connection, "local") == [original_cohort]
        assert get_artifact_provenance(connection, "local", original_artifact.blob_sha256) == (
            original_artifact
        )
    finally:
        connection.close()
