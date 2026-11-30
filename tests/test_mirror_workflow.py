from __future__ import annotations

import lzma
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

import amp.transport as transport_module
from amp import mirror_sync
from amp.config import load_config
from amp.exit_codes import ExitCode
from amp.storage import connect_database


def test_failed_catalog_commit_preserves_previous_generation(
    tmp_path, run_cli, config_text_factory, write_versioned_repository, monkeypatch
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream, logging_destination="file"), encoding="utf-8")
    command = ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    write_versioned_repository(upstream, version="1.0")
    assert run_cli(command).exit_code == ExitCode.SUCCESS

    config = load_config(config_path)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        def catalog():
            return tuple(
                connection.execute(query).fetchall()
                for query in (
                    "SELECT version FROM mirror_packages",
                    "SELECT checksum_sha256 FROM mirror_index_files ORDER BY relative_path",
                    "SELECT blob_sha256 FROM mirror_artifact_provenance ORDER BY blob_sha256",
                    "SELECT last_synced_at, upstream_release_sha256 FROM mirrors",
                )
            )

        before = catalog()
        write_versioned_repository(upstream, version="2.0")

        def fail(*args, **kwargs):
            raise RuntimeError("injected late catalog failure")

        with monkeypatch.context() as patch:
            patch.setattr(mirror_sync, "replace_mirror_source_packages", fail)
            result = run_cli(command)
            assert result.exit_code == ExitCode.INTERNAL_ERROR
            assert result.stderr_json()["message"] == "injected late catalog failure"
        assert catalog() == before
        assert connection.execute(
            "SELECT status FROM operations WHERE kind = 'mirror_sync' ORDER BY started_at DESC LIMIT 1"
        ).fetchone()[0] == "failed"
        assert run_cli(command).exit_code == ExitCode.SUCCESS
        assert catalog()[0][0]["version"] == "2.0"
    finally:
        connection.close()


def _write_channelized_main_config(config_path: Path, *, main_root: Path, suite_value: str) -> None:
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.debian]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false

[[mirrors.debian.channels]]
name = "main"
suite = {suite_value}
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{main_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("transport", ["file", "rsync"])
def test_mirror_sync_and_verify(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
    transport: str,
) -> None:
    _assert_sync_and_verify(
        tmp_path,
        run_cli,
        config_text_factory,
        write_simple_mirror_repo,
        transport=transport,
    )


def test_rsync_mirror_sync_falls_back_to_secondary_source(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    primary_root = tmp_path / "upstream-primary"
    secondary_root = tmp_path / "upstream-secondary"
    write_simple_mirror_repo(primary_root)
    write_simple_mirror_repo(secondary_root)
    (primary_root / "pool" / "hello_1.0_amd64.deb").unlink()

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            primary_root,
            transport="rsync",
            additional_sources=(secondary_root,),
        ),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    payload = sync_result.stdout_json()
    assert payload["package_count"] == 1
    assert payload["downloaded_blob_count"] > 0


def test_mirror_sync_retries_artifact_integrity_mismatch(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "upstream"
    package_sha = write_simple_mirror_repo(repo_root)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
            transport="file",
            artifact_integrity_retry_count=1,
            logging_level="DEBUG",
        ),
        encoding="utf-8",
    )

    original_fetch_to_path = transport_module.FileTransport.fetch_to_path
    artifact_attempts: list[str] = []

    def flaky_fetch_to_path(self, relative_path, destination, *, progress_callback=None):
        metadata = original_fetch_to_path(
            self,
            relative_path,
            destination,
            progress_callback=progress_callback,
        )
        if relative_path == "pool/hello_1.0_amd64.deb":
            artifact_attempts.append(relative_path)
            if len(artifact_attempts) == 1:
                corrupt_bytes = b"corrupted"
                destination.write_bytes(corrupt_bytes)
                metadata = replace(
                    metadata,
                    observed_size=len(corrupt_bytes),
                    observed_sha256=sha256(corrupt_bytes).hexdigest(),
                )
        return metadata

    monkeypatch.setattr(transport_module.FileTransport, "fetch_to_path", flaky_fetch_to_path)

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    assert len(artifact_attempts) == 2
    log_path = tmp_path / "var" / "amp" / "logs" / "amp.log"
    assert "artifact integrity verification failed" in log_path.read_text(encoding="utf-8")
    stored_blob = (
        tmp_path
        / "var"
        / "amp"
        / "pool"
        / package_sha[:2]
        / package_sha[2:4]
        / package_sha
    )
    assert stored_blob.read_bytes() == (repo_root / "pool" / "hello_1.0_amd64.deb").read_bytes()


def test_mirror_sync_fails_after_exhausting_artifact_integrity_retries(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "upstream"
    package_sha = write_simple_mirror_repo(repo_root)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
            transport="file",
            artifact_integrity_retry_count=1,
            logging_level="ERROR",
        ),
        encoding="utf-8",
    )

    original_fetch_to_path = transport_module.FileTransport.fetch_to_path
    artifact_attempts: list[str] = []

    def always_corrupt_fetch(self, relative_path, destination, *, progress_callback=None):
        metadata = original_fetch_to_path(
            self,
            relative_path,
            destination,
            progress_callback=progress_callback,
        )
        if relative_path == "pool/hello_1.0_amd64.deb":
            artifact_attempts.append(relative_path)
            corrupt_bytes = b"corrupted"
            destination.write_bytes(corrupt_bytes)
            metadata = replace(
                metadata,
                observed_size=len(corrupt_bytes),
                observed_sha256=sha256(corrupt_bytes).hexdigest(),
            )
        return metadata

    monkeypatch.setattr(transport_module.FileTransport, "fetch_to_path", always_corrupt_fetch)

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.INTEGRITY_ERROR
    assert len(artifact_attempts) == 2
    payload = sync_result.stderr_json()
    assert payload["error"] == "integrity_error"
    assert "size mismatch" in payload["message"]
    stored_blob = (
        tmp_path
        / "var"
        / "amp"
        / "pool"
        / package_sha[:2]
        / package_sha[2:4]
        / package_sha
    )
    assert not stored_blob.exists()


def test_mirror_sync_debug_logs_to_stderr_and_file(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(repo_root, transport="file", logging_level="DEBUG"),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    assert "starting mirror sync" in sync_result.stderr
    assert "prepared mirror transport" in sync_result.stderr
    assert "processing package artifact" not in sync_result.stderr
    assert "starting fetch attempt" not in sync_result.stderr
    assert "stored artifact" not in sync_result.stderr

    log_path = tmp_path / "var" / "amp" / "logs" / "amp.log"
    assert log_path.exists()
    log_content = log_path.read_text(encoding="utf-8")
    assert "starting mirror sync" in log_content
    assert "prepared mirror transport" in log_content
    assert "processing package artifact" in log_content
    assert "artifact_path=pool/hello_1.0_amd64.deb" in log_content
    assert "stored artifact" in log_content


def test_mirror_update_alias_runs_sync(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(repo_root, transport="file", logging_destination="file"),
        encoding="utf-8",
    )

    update_result = run_cli(
        ["mirror", "update", "local", "--config", str(config_path), "--format", "json"]
    )

    assert update_result.exit_code == ExitCode.SUCCESS
    payload = update_result.stdout_json()
    assert payload["package_count"] == 1
    assert payload["bytes_transferred"] > 0


def test_mirror_sync_includes_security_archive_packages(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(repo_root, package_name="hello")
    write_simple_mirror_repo(
        security_root,
        package_name="hello-security",
        suite="test-security",
    )

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            repo_root,
            security_source=security_root,
            transport="file",
        ),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    sync_payload = sync_result.stdout_json()
    assert sync_payload["package_count"] == 2

    snapshot_result = run_cli(
        [
            "snapshot",
            "create",
            "snap-security",
            "--from-mirror",
            "local",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert snapshot_result.exit_code == ExitCode.SUCCESS

    publish_result = run_cli(
        [
            "publish",
            "apply",
            "stable",
            "snap-security",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS

    packages_path = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "stable"
        / "dists"
        / "test"
        / "main"
        / "binary-amd64"
        / "Packages"
    )
    packages_text = packages_path.read_text(encoding="utf-8")
    assert "Package: hello" in packages_text
    assert "Package: hello-security" in packages_text


def test_channelized_mirrors_support_mixed_transports(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(main_root, package_name="hello", suite="test")
    write_simple_mirror_repo(security_root, package_name="hello-security", suite="test-security")

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.debian]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false

[[mirrors.debian.channels]]
name = "main"
suite = "test"
transport = "rsync"

[[mirrors.debian.channels.sources]]
url = "{main_root}"

[[mirrors.debian.channels]]
name = "security"
suite = "test-security"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{security_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    main_sync = run_cli(
        ["mirror", "sync", "debian-main", "--config", str(config_path), "--format", "json"]
    )
    security_sync = run_cli(
        ["mirror", "sync", "debian-security", "--config", str(config_path), "--format", "json"]
    )

    assert main_sync.exit_code == ExitCode.SUCCESS
    assert security_sync.exit_code == ExitCode.SUCCESS
    assert main_sync.stdout_json()["package_count"] == 1
    assert security_sync.stdout_json()["package_count"] == 1


def test_mirror_sync_selector_accepts_parent_name_for_channelized_mirrors(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(main_root, package_name="hello", suite="test")
    write_simple_mirror_repo(security_root, package_name="hello-security", suite="test-security")

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.debian]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false

[[mirrors.debian.channels]]
name = "main"
suite = "test"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{main_root}"

[[mirrors.debian.channels]]
name = "security"
suite = "test-security"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{security_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "debian", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    payload = sync_result.stdout_json()
    assert payload["mirror_selector"] == "debian"
    assert payload["mirrors_synced"] == 2
    assert payload["package_count"] == 2
    assert [mirror["mirror"] for mirror in payload["mirrors"]] == [
        "debian-main",
        "debian-security",
    ]


def test_mirror_list_text_defaults_to_summaries_and_details_groups_channels(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(main_root, package_name="hello", suite="test")
    write_simple_mirror_repo(security_root, package_name="hello-security", suite="test-security")

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.debian]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false

[[mirrors.debian.channels]]
name = "main"
suite = "test"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{main_root}"

[[mirrors.debian.channels]]
name = "security"
suite = "test-security"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{security_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    list_result = run_cli(["mirror", "list", "--config", str(config_path), "--format", "text"])

    assert list_result.exit_code == ExitCode.SUCCESS
    assert "mirrors:" in list_result.stdout
    assert (
        "- debian-main | parent=debian | channel=main | suite=test | transport=file | sync=never | packages=0"
        in list_result.stdout
    )
    assert (
        "- debian-security | parent=debian | channel=security | suite=test-security | transport=file | sync=never | packages=0"
        in list_result.stdout
    )
    assert "channels:" not in list_result.stdout

    details_result = run_cli(
        ["mirror", "list", "--details", "--config", str(config_path), "--format", "text"]
    )

    assert details_result.exit_code == ExitCode.SUCCESS
    assert "name: debian" in details_result.stdout
    assert "channels:" in details_result.stdout
    assert "name: debian-main" in details_result.stdout
    assert "name: debian-security" in details_result.stdout
    assert details_result.stdout.index("name: debian") < details_result.stdout.index("channels:")


def test_mirror_list_json_includes_parent_and_channel_names(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(main_root, package_name="hello", suite="test")
    write_simple_mirror_repo(security_root, package_name="hello-security", suite="test-security")

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.debian]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false

[[mirrors.debian.channels]]
name = "main"
suite = "test"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{main_root}"

[[mirrors.debian.channels]]
name = "security"
suite = "test-security"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{security_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    list_result = run_cli(["mirror", "list", "--config", str(config_path), "--format", "json"])

    assert list_result.exit_code == ExitCode.SUCCESS
    mirrors = list_result.stdout_json()["mirrors"]
    assert [mirror["name"] for mirror in mirrors] == ["debian-main", "debian-security"]
    assert mirrors[0]["parent_name"] == "debian"
    assert mirrors[0]["channel_name"] == "main"
    assert mirrors[1]["parent_name"] == "debian"
    assert mirrors[1]["channel_name"] == "security"


def test_mirror_list_json_prunes_stale_channel_state_when_suite_expands(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    main_root = tmp_path / "main"
    write_simple_mirror_repo(main_root, package_name="hello", suite="trixie")

    config_path = tmp_path / "amp.toml"
    _write_channelized_main_config(
        config_path,
        main_root=main_root,
        suite_value='"trixie"',
    )

    initial_sync = run_cli(
        ["mirror", "sync", "debian-main", "--config", str(config_path), "--format", "json"]
    )
    assert initial_sync.exit_code == ExitCode.SUCCESS

    initial_list = run_cli(["mirror", "list", "--config", str(config_path), "--format", "json"])
    assert initial_list.exit_code == ExitCode.SUCCESS
    assert [mirror["name"] for mirror in initial_list.stdout_json()["mirrors"]] == ["debian-main"]

    _write_channelized_main_config(
        config_path,
        main_root=main_root,
        suite_value='["trixie", "forky"]',
    )
    import_result = run_cli(
        ["config", "import", "--config", str(config_path), "--format", "json"]
    )
    assert import_result.exit_code == ExitCode.SUCCESS

    expanded_list = run_cli(["mirror", "list", "--config", str(config_path), "--format", "json"])
    assert expanded_list.exit_code == ExitCode.SUCCESS
    expanded_mirrors = expanded_list.stdout_json()["mirrors"]
    assert [mirror["name"] for mirror in expanded_mirrors] == [
        "debian-main-forky",
        "debian-main-trixie",
    ]
    trixie_mirror = next(
        mirror for mirror in expanded_mirrors if mirror["name"] == "debian-main-trixie"
    )
    assert trixie_mirror["last_sync_status"] == "success"
    assert trixie_mirror["package_count"] == 1


def test_mirror_list_json_prunes_stale_channel_state_when_suite_shrinks(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    main_root = tmp_path / "main"
    write_simple_mirror_repo(main_root, package_name="hello", suite="trixie")

    config_path = tmp_path / "amp.toml"
    _write_channelized_main_config(
        config_path,
        main_root=main_root,
        suite_value='["trixie", "forky"]',
    )

    initial_sync = run_cli(
        ["mirror", "sync", "debian-main-trixie", "--config", str(config_path), "--format", "json"]
    )
    assert initial_sync.exit_code == ExitCode.SUCCESS

    initial_list = run_cli(["mirror", "list", "--config", str(config_path), "--format", "json"])
    assert initial_list.exit_code == ExitCode.SUCCESS
    assert [mirror["name"] for mirror in initial_list.stdout_json()["mirrors"]] == [
        "debian-main-forky",
        "debian-main-trixie",
    ]

    _write_channelized_main_config(
        config_path,
        main_root=main_root,
        suite_value='"trixie"',
    )
    import_result = run_cli(
        ["config", "import", "--config", str(config_path), "--format", "json"]
    )
    assert import_result.exit_code == ExitCode.SUCCESS

    shrunk_list = run_cli(["mirror", "list", "--config", str(config_path), "--format", "json"])
    assert shrunk_list.exit_code == ExitCode.SUCCESS
    shrunk_mirrors = shrunk_list.stdout_json()["mirrors"]
    assert [mirror["name"] for mirror in shrunk_mirrors] == ["debian-main"]
    assert shrunk_mirrors[0]["last_sync_status"] == "success"
    assert shrunk_mirrors[0]["package_count"] == 1


def test_mirror_sync_progress_flag_writes_progress_bar(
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
        [
            "mirror",
            "sync",
            "local",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--progress",
        ]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    assert "Step 1/4 Fetching release metadata" in sync_result.stderr
    assert "Step 3/4 Downloading package artifacts" in sync_result.stderr
    assert "Step 4/4 Finalizing mirror state" in sync_result.stderr
    assert "left" in sync_result.stderr
    assert "elapsed" in sync_result.stderr
    assert "files" in sync_result.stderr
    assert "database and pool state updated" in sync_result.stderr
    assert "%" in sync_result.stderr


def test_mirror_sync_progress_flag_stays_aggregate_with_debug_logging(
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
            logging_level="DEBUG",
            logging_destination="stderr",
        ),
        encoding="utf-8",
    )

    sync_result = run_cli(
        [
            "mirror",
            "sync",
            "local",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--progress",
        ]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    assert "downloaded pool blob" not in sync_result.stderr
    assert "reused pool blob" not in sync_result.stderr
    assert "Downloading package artifacts: hello_1.0_amd64.deb" not in sync_result.stderr
    assert "processing package artifact" not in sync_result.stderr
    assert "starting fetch attempt" not in sync_result.stderr
    assert "Step 3/4 Downloading package artifacts" in sync_result.stderr


def test_mirror_sync_progress_flag_updates_during_large_file_download(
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
        [
            "mirror",
            "sync",
            "local",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--progress",
        ]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    assert sync_result.stderr.count("Step 3/4 Downloading package artifacts") > 2
    assert "pool/hello_1.0_amd64.deb" not in sync_result.stderr


def test_rsync_daemon_mirror_sync_handles_symlinked_release(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    rsync_daemon_url_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)
    release_path = repo_root / "dists" / "test" / "Release"
    release_content = release_path.read_bytes()
    release_path.unlink()
    (repo_root / "dists" / "test" / "Release.real").write_bytes(release_content)
    release_path.symlink_to("Release.real")

    with rsync_daemon_url_factory(repo_root) as mirror_url:
        _assert_sync_and_verify(
            tmp_path,
            run_cli,
            config_text_factory,
            write_simple_mirror_repo,
            transport="rsync",
            mirror_source=mirror_url,
        )


def test_verify_reports_missing_pool_blob(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    repo_root = tmp_path / "upstream"
    package_sha = write_simple_mirror_repo(repo_root)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(repo_root, transport="file"),
        encoding="utf-8",
    )

    sync_result = run_cli(["mirror", "sync", "local", "--config", str(config_path)])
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
    pool_blob.unlink()

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )

    assert verify_result.exit_code == ExitCode.INTEGRITY_ERROR
    payload = verify_result.stderr_json()
    assert payload["error"] == "integrity_error"
    assert len(payload["issues"]) >= 1


def test_mirror_sync_allows_empty_packages_index(
    tmp_path: Path,
    run_cli,
) -> None:
    repo_root = tmp_path / "upstream"
    packages_path = repo_root / "dists" / "test" / "non-free" / "binary-amd64" / "Packages.xz"
    packages_path.parent.mkdir(parents=True, exist_ok=True)
    packages_content = lzma.compress(b"")
    packages_path.write_bytes(packages_content)

    release_content = f"""Origin: AMP Test
Label: AMP Test
Suite: test
Codename: test
Architectures: amd64
Components: non-free
SHA256:
 {sha256(packages_content).hexdigest()} {len(packages_content)} non-free/binary-amd64/Packages.xz
""".encode("utf-8")
    release_path = repo_root / "dists" / "test" / "Release"
    release_path.parent.mkdir(parents=True, exist_ok=True)
    release_path.write_bytes(release_content)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.local]
suite = "test"
components = ["non-free"]
architectures = ["amd64"]
verify_signatures = false
transport = "file"

[[mirrors.local.sources]]
url = "{repo_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    payload = sync_result.stdout_json()
    assert payload["package_count"] == 0


def _assert_sync_and_verify(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
    *,
    transport: str,
    mirror_source: Path | str | None = None,
) -> None:
    repo_root = tmp_path / "upstream"
    write_simple_mirror_repo(repo_root)
    source = repo_root if mirror_source is None else mirror_source

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(source, transport=transport),
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert sync_result.exit_code == ExitCode.SUCCESS
    sync_payload = sync_result.stdout_json()
    assert sync_payload["package_count"] == 1
    assert sync_payload["bytes_transferred"] > 0

    list_result = run_cli(
        ["mirror", "list", "--config", str(config_path), "--format", "json"]
    )
    assert list_result.exit_code == ExitCode.SUCCESS
    mirrors = list_result.stdout_json()["mirrors"]
    assert mirrors[0]["last_sync_status"] == "success"
    assert mirrors[0]["package_count"] == 1

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )
    assert verify_result.exit_code == ExitCode.SUCCESS
    verify_payload = verify_result.stdout_json()
    assert verify_payload["blob_count"] == 1
    assert verify_payload["package_count"] == 1


# ---------------------------------------------------------------------------
# Cohort selection tests
# ---------------------------------------------------------------------------


def _write_cohort_config(
    config_path: Path,
    *,
    primary_root: Path,
    secondary_root: Path,
    transport: str = "file",
    security_source: Path | str | None = None,
    leader_url: Path | str | None = None,
    artifact_integrity_retry_count: int = 0,
) -> None:
    import json

    source_lines = (
        f'[[mirrors.local.sources]]\nurl = {json.dumps(str(primary_root))}\n'
        f'[[mirrors.local.sources]]\nurl = {json.dumps(str(secondary_root))}\n'
    )
    leader_line = ""
    if leader_url is not None:
        leader_line = f"leader_url = {json.dumps(str(leader_url))}\n"
    security_line = ""
    if security_source is not None:
        security_line = f"security_url = {json.dumps(str(security_source))}\n"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
artifact_integrity_retry_count = {artifact_integrity_retry_count}
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "DEBUG"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.local]
{security_line}{leader_line}suite = "test"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "{transport}"

{source_lines}""".strip()
        + "\n",
        encoding="utf-8",
    )


def test_cohort_admits_matching_secondary_peer(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """Both peers have identical Release content → both admitted, sync succeeds."""
    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root)
    write_simple_mirror_repo(secondary_root)

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(config_path, primary_root=primary_root, secondary_root=secondary_root)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS
    payload = result.stdout_json()
    assert payload["package_count"] == 1
    assert payload["downloaded_blob_count"] > 0
    log_content = (tmp_path / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "cohort leader selected" in log_content
    assert "peer admitted to cohort" in log_content
    assert "quarantined" not in log_content


def test_cohort_quarantines_mismatched_secondary_peer(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """Secondary peer has stale/different Release → quarantined, sync still succeeds via leader."""
    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root, package_name="hello", version="1.0")
    # Write a *different* version to the secondary so its Release checksum differs
    write_simple_mirror_repo(secondary_root, package_name="hello", version="0.9")

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(config_path, primary_root=primary_root, secondary_root=secondary_root)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS
    payload = result.stdout_json()
    assert payload["package_count"] == 1
    log_content = (tmp_path / "var" / "amp" / "logs" / "amp.log").read_text(encoding="utf-8")
    assert "quarantined" in log_content
    assert "Release content mismatch" in log_content


def test_cohort_prefers_configured_leader_peer(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    from amp.storage import get_suite_cohort_provenances

    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root, package_name="hello", version="0.9")
    write_simple_mirror_repo(secondary_root, package_name="hello", version="1.0")

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(
        config_path,
        primary_root=primary_root,
        secondary_root=secondary_root,
        leader_url=secondary_root,
    )

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS

    connection = _open_test_db(tmp_path)
    try:
        cohorts = get_suite_cohort_provenances(connection, "local")
    finally:
        connection.close()

    assert len(cohorts) == 1
    cohort = cohorts[0]
    assert str(secondary_root) in cohort.release_source_url
    assert len(cohort.admitted_peers) == 1
    assert cohort.admitted_peers[0].peer_name == "primary[1]"
    assert len(cohort.quarantined_peers) == 1
    assert cohort.quarantined_peers[0].peer_name == "primary[0]"


def test_cohort_prefers_configured_leader_peer_with_trailing_slash_equivalent_source(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    from amp.storage import get_suite_cohort_provenances

    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root, package_name="hello", version="0.9")
    write_simple_mirror_repo(secondary_root, package_name="hello", version="1.0")

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(
        config_path,
        primary_root=primary_root,
        secondary_root=secondary_root,
        leader_url=secondary_root,
    )
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            f'url = "{secondary_root}"',
            f'url = "{secondary_root}/"',
            1,
        ),
        encoding="utf-8",
    )

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS

    connection = _open_test_db(tmp_path)
    try:
        cohorts = get_suite_cohort_provenances(connection, "local")
    finally:
        connection.close()

    assert len(cohorts) == 1
    cohort = cohorts[0]
    assert str(secondary_root) in cohort.release_source_url
    assert len(cohort.admitted_peers) == 1
    assert cohort.admitted_peers[0].peer_name == "primary[1]"
    assert len(cohort.quarantined_peers) == 1
    assert cohort.quarantined_peers[0].peer_name == "primary[0]"


def test_cohort_falls_back_to_secondary_for_artifacts_when_primary_missing_package(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """Peers with identical Release; primary is missing the artifact → secondary delivers it."""
    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root)
    write_simple_mirror_repo(secondary_root)
    # Remove the artifact from the primary after Release is written (Release still matches)
    (primary_root / "pool" / "hello_1.0_amd64.deb").unlink()

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(config_path, primary_root=primary_root, secondary_root=secondary_root)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS
    payload = result.stdout_json()
    assert payload["package_count"] == 1
    assert payload["downloaded_blob_count"] > 0


def test_cohort_integrity_retry_switches_to_secondary_peer(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root)
    write_simple_mirror_repo(secondary_root)

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(
        config_path,
        primary_root=primary_root,
        secondary_root=secondary_root,
        artifact_integrity_retry_count=1,
    )

    original_fetch_to_path = transport_module.FileTransport.fetch_to_path
    artifact_attempt_roots: list[Path] = []
    primary_root_resolved = primary_root.resolve()
    secondary_root_resolved = secondary_root.resolve()

    def corrupt_primary_peer(self, relative_path, destination, *, progress_callback=None):
        metadata = original_fetch_to_path(
            self,
            relative_path,
            destination,
            progress_callback=progress_callback,
        )
        if relative_path == "pool/hello_1.0_amd64.deb":
            artifact_attempt_roots.append(self._base_path)
            if self._base_path == primary_root_resolved:
                corrupt_bytes = b"corrupted"
                destination.write_bytes(corrupt_bytes)
                metadata = replace(
                    metadata,
                    observed_size=len(corrupt_bytes),
                    observed_sha256=sha256(corrupt_bytes).hexdigest(),
                )
        return metadata

    monkeypatch.setattr(transport_module.FileTransport, "fetch_to_path", corrupt_primary_peer)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS
    assert artifact_attempt_roots[:2] == [primary_root_resolved, secondary_root_resolved]


def test_cohort_fails_when_all_peers_unavailable(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """All candidate peers fail release fetch → sync fails with integrity error."""
    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    # Don't write any repo content — Release fetch will fail for both
    primary_root.mkdir()
    secondary_root.mkdir()

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(config_path, primary_root=primary_root, secondary_root=secondary_root)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.INTEGRITY_ERROR
    payload = result.stderr_json()
    assert "no peers were admitted" in payload["message"]


def test_cohort_security_domain_is_independent(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """Security suite uses its own separate cohort; both main and security sync successfully."""
    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(primary_root, package_name="hello")
    write_simple_mirror_repo(secondary_root, package_name="hello")
    write_simple_mirror_repo(security_root, package_name="hello-security", suite="test-security")

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(
        config_path,
        primary_root=primary_root,
        secondary_root=secondary_root,
        security_source=security_root,
    )

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.SUCCESS
    payload = result.stdout_json()
    assert payload["package_count"] == 2


# ---------------------------------------------------------------------------
# Provenance persistence tests
# ---------------------------------------------------------------------------


def _open_test_db(tmp_path: Path):  # type: ignore[return]
    """Open the AMP database written by the CLI under tmp_path."""
    from amp.config import IntegritySettings
    from amp.storage import connect_database

    db_path = tmp_path / "var" / "amp" / "state" / "amp.db"
    integrity = IntegritySettings(
        checksum_enforcement=True,
        wal_mode=True,
        foreign_keys=True,
        busy_timeout_ms=5000,
        lock_ttl_seconds=600,
        recovery_policy="manual",
    )
    return connect_database(db_path, integrity)


def test_provenance_cohort_persists_after_sync(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """A completed sync records the suite cohort (release hash + source URL) in the database."""
    from amp.storage import get_mirror_state, get_suite_cohort_provenances

    primary_root = tmp_path / "primary"
    write_simple_mirror_repo(primary_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = []
correlation_ids = false
per_step_verbosity = false

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.local]
suite = "test"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "file"

[[mirrors.local.sources]]
url = "{primary_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert result.exit_code == ExitCode.SUCCESS

    connection = _open_test_db(tmp_path)
    try:
        cohorts = get_suite_cohort_provenances(connection, "local")
        state = get_mirror_state(connection, "local")
    finally:
        connection.close()

    # One cohort for the single-source main suite
    assert len(cohorts) == 1
    cohort = cohorts[0]
    assert cohort.suite == "test"
    assert cohort.domain == "primary"
    assert len(cohort.release_sha256) == 64  # hex SHA-256
    assert str(primary_root) in cohort.release_source_url
    assert len(cohort.admitted_peers) == 1
    assert cohort.admitted_peers[0].status == "admitted"
    assert len(cohort.quarantined_peers) == 0

    # MirrorState exposes the same data via to_dict()
    assert state is not None
    assert len(state.suite_cohorts) == 1
    assert state.suite_cohorts[0].release_sha256 == cohort.release_sha256
    # upstream_release_sha256 (legacy) still matches
    assert state.upstream_release_sha256 == cohort.release_sha256

    # to_dict() serialises suite_cohorts correctly
    d = state.to_dict()
    assert isinstance(d["suite_cohorts"], list)
    assert d["suite_cohorts"][0]["release_sha256"] == cohort.release_sha256


def test_provenance_quarantined_peer_persisted(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """A quarantined peer is stored in the cohort peer table with reason and status."""
    from amp.storage import get_suite_cohort_provenances

    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root, package_name="hello", version="1.0")
    write_simple_mirror_repo(secondary_root, package_name="hello", version="0.9")

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(config_path, primary_root=primary_root, secondary_root=secondary_root)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert result.exit_code == ExitCode.SUCCESS

    connection = _open_test_db(tmp_path)
    try:
        cohorts = get_suite_cohort_provenances(connection, "local")
    finally:
        connection.close()

    assert len(cohorts) == 1
    cohort = cohorts[0]
    assert len(cohort.admitted_peers) == 1
    assert cohort.admitted_peers[0].status == "admitted"
    assert len(cohort.quarantined_peers) == 1
    quarantined = cohort.quarantined_peers[0]
    assert quarantined.status == "quarantined"
    assert quarantined.reason is not None and len(quarantined.reason) > 0


def test_provenance_artifact_source_tracked(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """The source URL and peer name for each downloaded artifact are persisted."""
    from amp.storage import get_mirror_state

    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    write_simple_mirror_repo(primary_root)
    write_simple_mirror_repo(secondary_root)

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(config_path, primary_root=primary_root, secondary_root=secondary_root)

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert result.exit_code == ExitCode.SUCCESS
    assert result.stdout_json()["downloaded_blob_count"] > 0

    connection = _open_test_db(tmp_path)
    try:
        state = get_mirror_state(connection, "local")
        assert state is not None
        rows = connection.execute(
            "SELECT blob_sha256, artifact_relative_path, suite, domain, source_url, peer_name "
            "FROM mirror_artifact_provenance WHERE mirror_name = 'local'"
        ).fetchall()
    finally:
        connection.close()

    assert len(rows) > 0
    row = rows[0]
    assert len(str(row["blob_sha256"])) == 64
    assert str(row["artifact_relative_path"]).startswith("pool/")
    assert row["suite"] == "test"
    assert row["domain"] == "primary"
    assert str(primary_root) in str(row["source_url"]) or str(secondary_root) in str(
        row["source_url"]
    )


def test_provenance_artifact_source_persists_across_noop_sync(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    """A no-op sync preserves artifact provenance for reused pool blobs."""
    primary_root = tmp_path / "primary"
    write_simple_mirror_repo(primary_root)

    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(primary_root), encoding="utf-8")

    first_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert first_result.exit_code == ExitCode.SUCCESS
    assert first_result.stdout_json()["downloaded_blob_count"] > 0

    connection = _open_test_db(tmp_path)
    try:
        rows_before = [
            tuple(
                row[column]
                for column in (
                    "blob_sha256",
                    "artifact_relative_path",
                    "suite",
                    "domain",
                    "source_url",
                    "peer_name",
                    "fetched_at",
                )
            )
            for row in connection.execute(
                """
                SELECT blob_sha256, artifact_relative_path, suite, domain, source_url, peer_name,
                       fetched_at
                FROM mirror_artifact_provenance
                WHERE mirror_name = ?
                ORDER BY blob_sha256
                """,
                ("local",),
            ).fetchall()
        ]
    finally:
        connection.close()

    assert rows_before

    second_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert second_result.exit_code == ExitCode.SUCCESS
    assert second_result.stdout_json()["downloaded_blob_count"] == 0

    connection = _open_test_db(tmp_path)
    try:
        rows_after = [
            tuple(
                row[column]
                for column in (
                    "blob_sha256",
                    "artifact_relative_path",
                    "suite",
                    "domain",
                    "source_url",
                    "peer_name",
                    "fetched_at",
                )
            )
            for row in connection.execute(
                """
                SELECT blob_sha256, artifact_relative_path, suite, domain, source_url, peer_name,
                       fetched_at
                FROM mirror_artifact_provenance
                WHERE mirror_name = ?
                ORDER BY blob_sha256
                """,
                ("local",),
            ).fetchall()
        ]
    finally:
        connection.close()

    assert rows_after == rows_before
    assert len(str(rows_after[0][5])) > 0


def test_provenance_security_domain_has_separate_cohort(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    """Main and security suites each produce an independent cohort record."""
    from amp.storage import get_suite_cohort_provenances

    primary_root = tmp_path / "primary"
    secondary_root = tmp_path / "secondary"
    security_root = tmp_path / "security"
    write_simple_mirror_repo(primary_root, package_name="hello")
    write_simple_mirror_repo(secondary_root, package_name="hello")
    write_simple_mirror_repo(security_root, package_name="hello-security", suite="test-security")

    config_path = tmp_path / "amp.toml"
    _write_cohort_config(
        config_path,
        primary_root=primary_root,
        secondary_root=secondary_root,
        security_source=security_root,
    )

    result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert result.exit_code == ExitCode.SUCCESS

    connection = _open_test_db(tmp_path)
    try:
        cohorts = get_suite_cohort_provenances(connection, "local")
    finally:
        connection.close()

    assert len(cohorts) == 2
    domains = {c.domain for c in cohorts}
    assert "primary" in domains
    assert "security" in domains

    main_cohort = next(c for c in cohorts if c.domain == "primary")
    sec_cohort = next(c for c in cohorts if c.domain == "security")
    assert main_cohort.suite == "test"
    assert sec_cohort.suite == "test-security"
    # Release hashes differ because they come from different repositories
    assert main_cohort.release_sha256 != sec_cohort.release_sha256
