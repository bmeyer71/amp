from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from amp.config import load_config
from amp.exit_codes import ExitCode
from amp.storage import bootstrap_storage


@pytest.mark.parametrize(("retention_count", "pruned_count"), [(None, 1), (2, 2), (0, 0)])
def test_backup_create_prunes_only_completed_automatic_backups(
    tmp_path: Path,
    run_cli,
    retention_count: int | None,
    pruned_count: int,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_text = "version = 1\n"
    if retention_count is not None:
        config_text += f"\n[backup]\nretention_count = {retention_count}\n"
    config_path.write_text(config_text, encoding="utf-8")
    bootstrap_storage(load_config(config_path))
    command = ["backup", "create", "--config", str(config_path), "--format", "json"]
    manual = run_cli([*command, "--name", "before-upgrade"])
    assert manual.exit_code == ExitCode.SUCCESS
    manual_dir = Path(manual.stdout_json()["backup_root"])
    backup_path = manual_dir.parent

    legacy_names = ["20200101T010000Z", "20200102T010000Z", "20200103T010000Z"]
    for name in reversed(legacy_names):
        destination = backup_path / name
        shutil.copytree(manual_dir, destination)
        manifest_path = destination / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.pop("automatic")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    invalid_date = backup_path / "20201301T010000Z"
    shutil.copytree(backup_path / legacy_names[0], invalid_date)
    incomplete = backup_path / "20990101T010000Z"
    shutil.copytree(backup_path / legacy_names[0], incomplete)
    (incomplete / "amp.db").unlink()
    symlink = backup_path / "20990102T010000Z"
    symlink.symlink_to(backup_path / legacy_names[-1], target_is_directory=True)

    named_timestamp = "20191231T010000Z"
    named = run_cli([*command, "--name", named_timestamp])
    assert named.exit_code == ExitCode.SUCCESS
    assert named.stdout_json()["pruned_backups"] == []
    assert all((backup_path / name).is_dir() for name in legacy_names)

    automatic = run_cli(command)
    assert automatic.exit_code == ExitCode.SUCCESS
    payload = automatic.stdout_json()
    assert payload["pruned_backups"] == legacy_names[:pruned_count]
    assert (Path(payload["backup_root"]) / "amp.db").is_file()
    assert {path.name for path in backup_path.iterdir()} == {
        *legacy_names[pruned_count:],
        Path(payload["backup_root"]).name,
        manual_dir.name,
        named_timestamp,
        invalid_date.name,
        incomplete.name,
        symlink.name,
    }


def test_backup_create_reconcile_and_restore(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    root = tmp_path
    upstream = root / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = root / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-1",
                "--from-mirror",
                "local",
                "--config",
                str(config_path),
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            ["publish", "apply", "stable", "snap-1", "--config", str(config_path)]
        ).exit_code
        == ExitCode.SUCCESS
    )

    backup_result = run_cli(
        [
            "backup",
            "create",
            "--config",
            str(config_path),
            "--name",
            "baseline",
            "--format",
            "json",
        ]
    )
    assert backup_result.exit_code == ExitCode.SUCCESS
    backup_payload = backup_result.stdout_json()
    backup_root = Path(backup_payload["backup_root"])
    assert (backup_root / "manifest.json").exists()
    assert (backup_root / "amp.db").exists()
    assert (backup_root / "amp.toml").exists()

    staging_file = root / "var" / "amp" / "publish" / ".staging" / "stale" / "leftover.tmp"
    staging_file.parent.mkdir(parents=True, exist_ok=True)
    staging_file.write_text("stale", encoding="utf-8")
    temp_artifact = root / "var" / "amp" / "tmp" / "artifact.tmp"
    temp_artifact.write_text("tmp", encoding="utf-8")
    publication_link = root / "var" / "amp" / "publish" / "stable"
    published_package = publication_link.resolve() / "pool" / "main" / "r" / "r1" / "package.deb"
    published_package.parent.mkdir(parents=True)
    published_package.write_bytes(b"published package")
    publication_link.unlink()
    publication_link.symlink_to("missing-target")
    db_path = root / "var" / "amp" / "state" / "amp.db"
    connection = sqlite3.connect(db_path)
    try:
        stale_root = "/old/host/amp/publish/.revisions/stable/r1"
        connection.execute(
            "UPDATE publications SET active_root = ? WHERE name = 'stable'",
            (stale_root,),
        )
        connection.execute(
            "UPDATE publication_history SET publish_root = ? WHERE publication_name = 'stable'",
            (stale_root,),
        )
        started_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        connection.execute(
            """
            INSERT INTO operations(id, kind, target, status, started_at, detail_json)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                "op-stale-reconcile",
                "mirror_sync",
                "local",
                "running",
                started_at,
                json.dumps({"mirror": "local"}),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    reconcile_result = run_cli(
        ["reconcile", "--config", str(config_path), "--format", "json"]
    )
    assert reconcile_result.exit_code == ExitCode.MAINTENANCE_REQUIRED
    reconcile_payload = reconcile_result.stdout_json()
    assert reconcile_payload["status"] == "drift_detected"
    assert reconcile_payload["finding_count"] >= 5

    repair_result = run_cli(
        [
            "maintenance",
            "repair",
            "--all",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert repair_result.exit_code == ExitCode.SUCCESS
    repair_payload = repair_result.stdout_json()
    assert repair_payload["repaired_count"] >= 5
    assert repair_payload["remaining_finding_count"] == 0
    assert not staging_file.exists()
    assert not temp_artifact.exists()
    assert published_package.read_bytes() == b"published package"

    reconcile_after_result = run_cli(
        ["reconcile", "--config", str(config_path), "--format", "json"]
    )
    assert reconcile_after_result.exit_code == ExitCode.SUCCESS
    reconcile_after_payload = reconcile_after_result.stdout_json()
    assert reconcile_after_payload["finding_count"] == 0
    assert publication_link.is_symlink()
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "SELECT status, exit_code, detail_json FROM operations WHERE id = 'op-stale-reconcile'"
        ).fetchone()
        assert row[0] == "failed"
        assert row[1] == int(ExitCode.MAINTENANCE_REQUIRED)
        assert "repair_note" in json.loads(row[2])
    finally:
        connection.close()

    config_path.write_text("version = 1\n", encoding="utf-8")
    db_path.unlink()

    restore_result = run_cli(
        [
            "backup",
            "restore",
            str(backup_root),
            "--config",
            str(config_path),
            "--force",
            "--format",
            "json",
        ]
    )
    assert restore_result.exit_code == ExitCode.SUCCESS
    restore_payload = restore_result.stdout_json()
    assert Path(restore_payload["restored_config_path"]) == config_path
    assert db_path.exists()

    publication_result = run_cli(
        ["publish", "show", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert publication_result.exit_code == ExitCode.SUCCESS
    assert publication_result.stdout_json()["active_snapshot"] == "snap-1"
    log_content = (root / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "command=backup.create" in log_content
    assert "backup created" in log_content
    assert "command=reconcile" in log_content
    assert "reconcile detected drift" in log_content
    assert "reconcile found no drift" in log_content
    assert "command=maintenance.repair" in log_content
    assert "maintenance repair completed" in log_content


def test_orphaned_revision_repair_only_removes_unreferenced_revision_roots(
    tmp_path: Path, run_cli
) -> None:
    config_path = tmp_path / "amp.toml"
    assert run_cli(["init", "--config", str(config_path)]).exit_code == ExitCode.SUCCESS
    data_root = tmp_path / "var" / "amp"
    publish_root = data_root / "publish"
    revision_root = publish_root / ".revisions" / "stable"
    orphan = revision_root / "r1"
    served = revision_root / "r2"
    pending = revision_root / "r3"
    unrelated = revision_root / "report"
    external = tmp_path / "outside" / "r4"
    for path in (orphan, served, pending, unrelated, external):
        path.mkdir(parents=True)
    (publish_root / "stable").symlink_to(served.relative_to(publish_root))
    (revision_root / "r4").symlink_to(external, target_is_directory=True)
    (revision_root.parent / "redirect").symlink_to(external.parent, target_is_directory=True)
    connection = sqlite3.connect(data_root / "state" / "amp.db")
    try:
        connection.execute(
            "INSERT INTO publication_activation_intents VALUES (?, ?)", ("stable", str(pending))
        )
        connection.commit()
    finally:
        connection.close()

    flags = ["--config", str(config_path), "--format", "json"]
    reconcile = run_cli(["reconcile", *flags])
    assert reconcile.exit_code == ExitCode.MAINTENANCE_REQUIRED
    orphan_findings = [
        item["message"]
        for item in reconcile.stdout_json()["findings"]
        if item["path"] == "publish.orphaned_revision"
    ]
    assert len(orphan_findings) == 1
    assert orphan_findings[0].endswith(str(orphan))

    repair = run_cli(["maintenance", "repair", "--orphaned-revisions", *flags])
    assert repair.exit_code == ExitCode.MAINTENANCE_REQUIRED
    assert repair.stdout_json()["repaired_count"] == 1
    assert not orphan.exists()
    assert all(path.is_dir() for path in (served, pending, unrelated, external))
    assert (publish_root / "stable").resolve() == served
    assert (revision_root / "r4").is_symlink()
    assert (revision_root.parent / "redirect").is_symlink()


def test_dispatcher_status_is_not_a_reconcile_finding(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"
    assert run_cli(["init", "--config", str(config_path)]).exit_code == ExitCode.SUCCESS
    status_dir = tmp_path / "var" / "amp" / "tmp" / "dispatcher-status"
    status_dir.mkdir()
    report = status_dir / "local.json"
    report.write_text('{"status": "completed"}', encoding="utf-8")
    flags = ["--config", str(config_path), "--format", "json"]

    reconcile = run_cli(["reconcile", *flags])
    assert reconcile.exit_code == ExitCode.SUCCESS
    assert reconcile.stdout_json()["findings"] == []

    repair = run_cli(["maintenance", "repair", "--temp", *flags])
    assert repair.exit_code == ExitCode.SUCCESS
    assert repair.stdout_json()["repaired_count"] == 0
    assert report.read_text(encoding="utf-8") == '{"status": "completed"}'


def test_temp_repair_preserves_dispatcher_status_and_removes_artifacts(
    tmp_path: Path, run_cli
) -> None:
    config_path = tmp_path / "amp.toml"
    assert run_cli(["init", "--config", str(config_path)]).exit_code == ExitCode.SUCCESS
    temp_dir = tmp_path / "var" / "amp" / "tmp"
    status_dir = temp_dir / "dispatcher-status"
    status_dir.mkdir()
    report = status_dir / "local.json"
    report.write_text('{"status": "completed"}', encoding="utf-8")
    artifacts = [
        temp_dir / "fetch" / "transfer.part",
        status_dir / ".local.json.1.2.tmp",
        status_dir / "unexpected" / "nested.json",
    ]
    for artifact in artifacts:
        artifact.parent.mkdir(exist_ok=True)
        artifact.write_text("leftover", encoding="utf-8")
    external = tmp_path / "retain.json"
    external.write_text("outside temp", encoding="utf-8")
    link = status_dir / "linked.json"
    link.symlink_to(external)
    flags = ["--config", str(config_path), "--format", "json"]

    reconcile = run_cli(["reconcile", *flags])
    assert reconcile.exit_code == ExitCode.MAINTENANCE_REQUIRED

    repair = run_cli(["maintenance", "repair", "--temp", *flags])
    assert repair.exit_code == ExitCode.SUCCESS
    payload = repair.stdout_json()
    assert payload["repaired_count"] == 1
    assert payload["remaining_findings"] == []
    assert report.read_text(encoding="utf-8") == '{"status": "completed"}'
    assert external.read_text(encoding="utf-8") == "outside temp"
    assert not link.is_symlink()
    assert all(not artifact.exists() for artifact in artifacts)
    assert {item["message"] for item in reconcile.stdout_json()["findings"]} == {
        f"leftover temp artifact exists: {artifact}" for artifact in [*artifacts, link]
    }


def test_db_cleanup_uses_fast_default_and_optional_orphan_scan(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    package_sha = write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(upstream, transport="file"),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS

    pool_blob = (
        tmp_path
        / "var"
        / "amp"
        / "pool"
        / package_sha[:2]
        / package_sha[2:4]
        / package_sha
    )
    assert pool_blob.exists()

    orphaned_file = tmp_path / "var" / "amp" / "pool" / "orphaned" / "leftover.deb"
    orphaned_file.parent.mkdir(parents=True, exist_ok=True)
    orphaned_file.write_bytes(b"orphaned")

    drop_result = run_cli(
        ["mirror", "drop", "local", "--config", str(config_path), "--format", "json"]
    )
    assert drop_result.exit_code == ExitCode.SUCCESS

    dry_run_result = run_cli(
        [
            "db",
            "cleanup",
            "--config",
            str(config_path),
            "--dry-run",
            "--verbose",
            "--format",
            "json",
        ]
    )
    assert dry_run_result.exit_code == ExitCode.SUCCESS
    dry_run_payload = dry_run_result.stdout_json()
    assert dry_run_payload["unreferenced_blob_count"] == 1
    assert dry_run_payload["orphaned_file_count"] == 0
    assert dry_run_payload["orphaned_file_scan_performed"] is False
    assert pool_blob.exists()
    assert orphaned_file.exists()

    cleanup_result = run_cli(
        [
            "db",
            "cleanup",
            "--config",
            str(config_path),
            "--verbose",
            "--format",
            "json",
        ]
    )
    assert cleanup_result.exit_code == ExitCode.SUCCESS
    cleanup_payload = cleanup_result.stdout_json()
    assert cleanup_payload["removed_blob_row_count"] == 1
    assert cleanup_payload["removed_file_count"] == 1
    assert cleanup_payload["orphaned_file_count"] == 0
    assert cleanup_payload["orphaned_file_scan_performed"] is False
    assert cleanup_payload["bytes_freed"] > 0
    assert not pool_blob.exists()
    assert orphaned_file.exists()

    orphan_cleanup_result = run_cli(
        [
            "db",
            "cleanup",
            "--config",
            str(config_path),
            "--scan-orphans",
            "--verbose",
            "--format",
            "json",
        ]
    )
    assert orphan_cleanup_result.exit_code == ExitCode.SUCCESS
    orphan_cleanup_payload = orphan_cleanup_result.stdout_json()
    assert orphan_cleanup_payload["unreferenced_blob_count"] == 0
    assert orphan_cleanup_payload["orphaned_file_count"] == 1
    assert orphan_cleanup_payload["orphaned_file_scan_performed"] is True
    assert orphan_cleanup_payload["removed_blob_row_count"] == 0
    assert orphan_cleanup_payload["removed_file_count"] == 1
    assert orphan_cleanup_payload["bytes_freed"] > 0
    assert not orphaned_file.exists()

    db_path = tmp_path / "var" / "amp" / "state" / "amp.db"
    connection = sqlite3.connect(db_path)
    try:
        pool_blob_count = connection.execute("SELECT COUNT(*) FROM pool_blobs").fetchone()[0]
        assert pool_blob_count == 0
    finally:
        connection.close()
    log_content = (tmp_path / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "command=db.cleanup" in log_content
    assert "completed database cleanup" in log_content


def test_db_cleanup_progress_flag_writes_progress_bar(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            upstream,
            transport="file",
            logging_level="WARNING",
            logging_destination="file",
        ),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS
    drop_result = run_cli(
        ["mirror", "drop", "local", "--config", str(config_path), "--format", "json"]
    )
    assert drop_result.exit_code == ExitCode.SUCCESS

    cleanup_result = run_cli(
        [
            "db",
            "cleanup",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--progress",
        ]
    )

    assert cleanup_result.exit_code == ExitCode.SUCCESS
    assert "Step 1/3 Collecting referenced blobs" in cleanup_result.stderr
    assert "Step 2/3 Planned unreferenced blob cleanup" in cleanup_result.stderr
    assert "Step 3/3 Removed cleanup candidates" in cleanup_result.stderr
    assert "metadata 1/1 batches" in cleanup_result.stderr
    assert "elapsed" in cleanup_result.stderr
    assert "%" in cleanup_result.stderr
    assert "files" in cleanup_result.stderr


def test_db_cleanup_interrupted_run_marks_operation_failed(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
    monkeypatch,
) -> None:
    import amp.db_ops as db_ops

    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(upstream, transport="file"),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS
    drop_result = run_cli(
        ["mirror", "drop", "local", "--config", str(config_path), "--format", "json"]
    )
    assert drop_result.exit_code == ExitCode.SUCCESS

    def _interrupt(*args, **kwargs):
        del args, kwargs
        raise KeyboardInterrupt()

    monkeypatch.setattr(db_ops, "_prepare_cleanup_blob_candidates", _interrupt)

    cleanup_result = run_cli(
        ["db", "cleanup", "--config", str(config_path), "--format", "json"]
    )

    assert cleanup_result.exit_code == ExitCode.TRANSIENT_ERROR
    assert "database cleanup interrupted" in cleanup_result.stderr

    db_path = tmp_path / "var" / "amp" / "state" / "amp.db"
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT status, exit_code, detail_json
            FROM operations
            WHERE kind = 'db_cleanup'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        assert row is not None
        assert row[0] == "failed"
        assert row[1] == int(ExitCode.TRANSIENT_ERROR)
        assert json.loads(row[2])["cancelled"] is True
    finally:
        connection.close()


def test_db_reset_rebuilds_database_and_resyncs_mirrors(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    package_sha = write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-reset",
                "--from-mirror",
                "local",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "publish",
                "apply",
                "stable",
                "snap-reset",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    preview_result = run_cli(
        ["db", "reset", "--config", str(config_path), "--format", "json"]
    )
    assert preview_result.exit_code == ExitCode.SUCCESS
    preview_payload = preview_result.stdout_json()
    assert preview_payload["planned"] is True
    assert preview_payload["mirror_count"] == 1
    assert preview_payload["sync_mirrors"] is True
    assert preview_payload["metadata_dropped"] == ["repositories", "snapshots", "publications"]
    assert "stable" in preview_payload["publish_entries_to_remove"]

    reset_result = run_cli(
        ["db", "reset", "--config", str(config_path), "--format", "json", "--execute"]
    )
    assert reset_result.exit_code == ExitCode.SUCCESS
    reset_payload = reset_result.stdout_json()
    assert reset_payload["planned"] is False
    assert reset_payload["schema_version"] == 5
    assert reset_payload["reindexed_blob_count"] == 1
    assert reset_payload["ignored_pool_file_count"] == 0
    assert reset_payload["mirrors_synced"] == 1

    pool_blob = (
        tmp_path
        / "var"
        / "amp"
        / "pool"
        / package_sha[:2]
        / package_sha[2:4]
        / package_sha
    )
    assert pool_blob.exists()
    assert not (tmp_path / "var" / "amp" / "publish" / "stable").exists()

    mirror_result = run_cli(
        ["mirror", "show", "local", "--config", str(config_path), "--format", "json"]
    )
    assert mirror_result.exit_code == ExitCode.SUCCESS
    assert mirror_result.stdout_json()["package_count"] == 1

    snapshot_result = run_cli(
        ["snapshot", "list", "--config", str(config_path), "--format", "json"]
    )
    assert snapshot_result.exit_code == ExitCode.SUCCESS
    assert snapshot_result.stdout_json()["snapshots"] == []

    publication_result = run_cli(
        ["publish", "list", "--config", str(config_path), "--format", "json"]
    )
    assert publication_result.exit_code == ExitCode.SUCCESS
    assert publication_result.stdout_json()["publications"] == []

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )
    assert verify_result.exit_code == ExitCode.SUCCESS
    log_content = (tmp_path / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "command=db.reset" in log_content
    assert "planned database reset" in log_content
    assert "completed database reset" in log_content


def test_db_reset_progress_flag_writes_progress_bar(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            upstream,
            logging_level="WARNING",
            logging_destination="file",
        ),
        encoding="utf-8",
    )

    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )

    reset_result = run_cli(
        [
            "db",
            "reset",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--execute",
            "--progress",
        ]
    )

    assert reset_result.exit_code == ExitCode.SUCCESS
    assert "Step 1/4 Removed runtime metadata" in reset_result.stderr
    assert "Step 2/4 Bootstrapped database" in reset_result.stderr
    assert "Step 3/4 Reindexed pool blobs" in reset_result.stderr
    assert "Reset mirror local (1/1)" in reset_result.stderr
    assert "Step 1/4 Fetching release metadata" in reset_result.stderr
    assert "Step 4/4 Finalizing mirror state" in reset_result.stderr
    assert "Resynced 1 mirror(s)" in reset_result.stderr
    assert "elapsed" in reset_result.stderr
    assert "%" in reset_result.stderr
    assert "files" in reset_result.stderr
    assert "local" in reset_result.stderr


def test_legacy_database_requires_reset(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    init_result = run_cli(["init", "--config", str(config_path), "--format", "json", "--force"])
    assert init_result.exit_code == ExitCode.SUCCESS

    db_path = tmp_path / "var" / "amp" / "state" / "amp.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("DELETE FROM schema_migrations")
        connection.execute(
            "INSERT INTO schema_migrations(version, name, applied_at) VALUES(9, 'legacy', '2020-01-01T00:00:00')"
        )
        connection.commit()
    finally:
        connection.close()

    mirror_result = run_cli(
        ["mirror", "list", "--config", str(config_path), "--format", "json"]
    )
    assert mirror_result.exit_code == ExitCode.INTEGRITY_ERROR
    error_payload = mirror_result.stderr_json()
    assert error_payload["error"] == "integrity_error"
    assert "amp db reset --execute" in error_payload["message"]
