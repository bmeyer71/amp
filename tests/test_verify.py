from __future__ import annotations

from pathlib import Path

from amp.exit_codes import ExitCode


def test_verify_streams_blob_checksums(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
    monkeypatch,
) -> None:
    repo_root = tmp_path / "upstream"
    package_sha = write_simple_mirror_repo(repo_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(repo_root, transport="file"),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS

    blob_path = (
        tmp_path
        / "var"
        / "amp"
        / "pool"
        / package_sha[:2]
        / package_sha[2:4]
        / package_sha
    )
    original_read_bytes = Path.read_bytes

    def fail_on_blob(self: Path) -> bytes:
        if self == blob_path:
            raise AssertionError("verify should stream blob checksums")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_on_blob)

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )

    assert verify_result.exit_code == ExitCode.SUCCESS
    payload = verify_result.stdout_json()
    assert payload["blob_count"] == 1
    assert payload["package_count"] == 1


def test_verify_logs_completion_to_file(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
            transport="file",
            logging_destination="file",
        ),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )

    assert verify_result.exit_code == ExitCode.SUCCESS
    log_content = (tmp_path / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "command=verify" in log_content
    assert "integrity verification completed" in log_content


def test_verify_success_logs_respect_warning_level(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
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

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )

    assert verify_result.exit_code == ExitCode.SUCCESS
    log_content = (tmp_path / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "command=verify" not in log_content
    assert "integrity verification completed" not in log_content


def test_verify_progress_flag_writes_progress_bar(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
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

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json", "--progress"]
    )

    assert verify_result.exit_code == ExitCode.SUCCESS
    assert "Step 1/4 Checking database integrity" in verify_result.stderr
    assert "Step 2/4 Verifying pool blobs" in verify_result.stderr
    assert "Step 3/4 Checking package references" in verify_result.stderr
    assert "Step 4/4 Verification completed" in verify_result.stderr
    assert "elapsed" in verify_result.stderr
    assert "left" in verify_result.stderr
    assert "blobs" in verify_result.stderr
    assert "%" in verify_result.stderr


def test_verify_progress_flag_updates_during_large_blob_hash(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(
        repo_root,
        package_content=(b"x" * (3 * 1024 * 1024 + 1)),
    )

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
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

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json", "--progress"]
    )

    assert verify_result.exit_code == ExitCode.SUCCESS
    assert verify_result.stderr.count("Step 2/4 Verifying pool blobs") > 2
