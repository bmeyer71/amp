from __future__ import annotations

import lzma
from hashlib import sha256
from pathlib import Path

import pytest

from amp import publication_activation, snapshot_publish
from amp.config import load_config
from amp.exit_codes import ExitCode
from amp.storage import connect_database


@pytest.mark.parametrize("operation", ["first", "before_swap", "switch", "rollback"])
def test_activation_failure_keeps_committed_publication(
    tmp_path, run_cli, config_text_factory, write_versioned_repository, monkeypatch, operation
) -> None:
    config_path = tmp_path / "amp.toml"
    upstream = tmp_path / "upstream"
    config_path.write_text(config_text_factory(upstream, logging_destination="file"), encoding="utf-8")

    def cli(*args):
        return run_cli([*args, "--config", str(config_path), "--format", "json"])

    for version in (1, 2):
        write_versioned_repository(upstream, version=f"{version}.0")
        assert cli("mirror", "sync", "local").exit_code == ExitCode.SUCCESS
        assert cli("snapshot", "create", f"snap-{version}", "--from-mirror", "local").exit_code == ExitCode.SUCCESS
    if operation != "first":
        assert cli("publish", "apply", "stable", "snap-1").exit_code == ExitCode.SUCCESS
    if operation == "rollback":
        assert cli("publish", "switch", "stable", "snap-2").exit_code == ExitCode.SUCCESS
    link = load_config(config_path).paths.publish_path / "stable"
    before = link.resolve() if link.is_symlink() else None
    history = cli("publish", "revisions", "stable").stdout_json() if before else None

    def fail(*args, **kwargs):
        raise RuntimeError("injected activation failure")

    if operation == "before_swap":
        monkeypatch.setattr(publication_activation, "swap_publication_link", fail)
    else:
        monkeypatch.setattr(snapshot_publish, "_record_publication_history_members", fail)
    if operation == "first":
        result = cli("publish", "apply", "stable", "snap-1")
    elif operation in ("before_swap", "switch"):
        result = cli("publish", "switch", "stable", "snap-2")
    else:
        result = cli("publish", "rollback", "stable")
    assert result.exit_code == ExitCode.INTERNAL_ERROR
    assert result.stderr_json()["message"] == "injected activation failure"
    if before is None:
        assert not link.is_symlink()
    else:
        assert link.resolve() == before
        assert cli("publish", "revisions", "stable").stdout_json() == history


def test_upgrade_preserves_publication_and_repair_recovers_interrupted_activation(
    tmp_path, run_cli, config_text_factory, write_versioned_repository
) -> None:
    config_path = tmp_path / "amp.toml"
    upstream = tmp_path / "upstream"
    config_path.write_text(config_text_factory(upstream, logging_destination="file"), encoding="utf-8")
    write_versioned_repository(upstream, version="1.0")

    def cli(*args):
        return run_cli([*args, "--config", str(config_path), "--format", "json"])

    assert cli("mirror", "sync", "local").exit_code == ExitCode.SUCCESS
    assert cli("snapshot", "create", "snap-1", "--from-mirror", "local").exit_code == ExitCode.SUCCESS
    assert cli("publish", "apply", "stable", "snap-1").exit_code == ExitCode.SUCCESS
    before = cli("publish", "revisions", "stable").stdout_json()
    config = load_config(config_path)
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        with connection:
            connection.execute("DROP TABLE publication_activation_intents")
            connection.execute("DELETE FROM schema_migrations WHERE version = 5")
        assert cli("publish", "revisions", "stable").stdout_json() == before
        publish = config.paths.publish_path
        link = publish / "stable"
        committed = link.resolve()
        pending = committed.with_name("r2")
        pending.mkdir()
        first_pending = publish / ".revisions" / "first" / "r1"
        first_pending.mkdir(parents=True)
        with connection:
            connection.executemany(
                "INSERT INTO publication_activation_intents VALUES (?, ?)",
                [("stable", str(pending)), ("first", str(first_pending))],
            )
        link.unlink()
        link.symlink_to(pending)
        first_link = publish / "first"
        first_link.symlink_to(first_pending)
        assert cli("reconcile").exit_code == ExitCode.MAINTENANCE_REQUIRED
        repaired = cli("maintenance", "repair", "--publication-links").stdout_json()
        assert repaired["repaired_count"] == 2
        assert not any(
            finding["path"].endswith((".activation", ".symlink_target_mismatch"))
            for finding in repaired["remaining_findings"]
        )
        assert link.resolve() == committed
        assert not first_link.is_symlink()
        assert cli("publish", "revisions", "stable").stdout_json() == before
        assert cli("maintenance", "repair", "--publication-links").stdout_json()["repaired_count"] == 0
    finally:
        connection.close()


def _release_fields(path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith(" ") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields[key] = value.strip()
    return fields


def test_snapshot_diff_publish_and_rollback(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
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
                "snap-1",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    write_versioned_repository(upstream, version="1.1")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-2",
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

    diff_result = run_cli(
        ["snapshot", "diff", "snap-1", "snap-2", "--config", str(config_path), "--format", "json"]
    )
    assert diff_result.exit_code == ExitCode.SUCCESS
    diff_payload = diff_result.stdout_json()
    assert diff_payload["changes"][0]["kind"] == "changed"
    assert diff_payload["changes"][0]["from_version"] == "1.0"
    assert diff_payload["changes"][0]["to_version"] == "1.1"

    publish_result = run_cli(
        ["publish", "apply", "stable", "snap-2", "--config", str(config_path), "--format", "json"]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS
    publish_payload = publish_result.stdout_json()
    assert publish_payload["active_snapshot"] == "snap-2"
    assert publish_payload["active_revision"] == 2

    release_path = (
        tmp_path / "var" / "amp" / "publish" / "stable" / "dists" / "test" / "Release"
    )
    assert release_path.exists()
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
    assert "Version: 1.1" in packages_path.read_text(encoding="utf-8")

    rollback_result = run_cli(
        ["publish", "rollback", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert rollback_result.exit_code == ExitCode.SUCCESS
    rollback_payload = rollback_result.stdout_json()
    assert rollback_payload["active_snapshot"] == "snap-1"
    assert rollback_payload["rolled_back_to_revision"] == 1
    assert "Version: 1.0" in packages_path.read_text(encoding="utf-8")

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )
    assert verify_result.exit_code == ExitCode.SUCCESS
    verify_payload = verify_result.stdout_json()
    assert verify_payload["blob_count"] == 2
    assert verify_payload["snapshot_package_count"] == 2


def test_publish_includes_arch_all_packages_and_component_release_metadata(
    tmp_path: Path,
    run_cli,
    config_text_factory,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    aptitude_payload = b"aptitude amd64 payload"
    aptitude_common_payload = b"aptitude-common all payload"
    aptitude_path = upstream / "pool" / "aptitude_1.0_amd64.deb"
    aptitude_common_path = upstream / "pool" / "aptitude-common_1.0_all.deb"
    aptitude_path.parent.mkdir(parents=True, exist_ok=True)
    aptitude_path.write_bytes(aptitude_payload)
    aptitude_common_path.write_bytes(aptitude_common_payload)

    packages_content = (
        f"""Package: aptitude
Version: 1.0
Architecture: amd64
Filename: pool/{aptitude_path.name}
Size: {len(aptitude_payload)}
SHA256: {sha256(aptitude_payload).hexdigest()}
Depends: aptitude-common
Description: aptitude package

Package: aptitude-common
Version: 1.0
Architecture: all
Filename: pool/{aptitude_common_path.name}
Size: {len(aptitude_common_payload)}
SHA256: {sha256(aptitude_common_payload).hexdigest()}
Description: shared data package
"""
    ).encode("utf-8")
    packages_path = upstream / "dists" / "test" / "main" / "binary-amd64" / "Packages"
    packages_path.parent.mkdir(parents=True, exist_ok=True)
    packages_path.write_bytes(packages_content)
    packages_sha = sha256(packages_content).hexdigest()

    release_path = upstream / "dists" / "test" / "Release"
    release_path.parent.mkdir(parents=True, exist_ok=True)
    release_path.write_text(
        "\n".join(
            (
                "Origin: AMP Test",
                "Label: AMP Test",
                "Suite: test",
                "Codename: test",
                "Architectures: amd64",
                "Components: main",
                "SHA256:",
                f" {packages_sha} {len(packages_content)} main/binary-amd64/Packages",
                "",
            )
        ),
        encoding="utf-8",
    )

    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-all",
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

    publish_result = run_cli(
        [
            "publish",
            "apply",
            "stable",
            "snap-all",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS

    published_packages = (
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
    packages_text = published_packages.read_text(encoding="utf-8")
    assert "Package: aptitude\n" in packages_text
    assert "Package: aptitude-common\n" in packages_text

    packages_xz = published_packages.with_name("Packages.xz")
    assert packages_xz.exists()
    assert lzma.decompress(packages_xz.read_bytes()).decode("utf-8") == packages_text

    binary_release = published_packages.with_name("Release")
    binary_release_fields = _release_fields(binary_release)
    assert binary_release_fields["Archive"] == "test"
    assert binary_release_fields["Component"] == "main"
    assert binary_release_fields["Architecture"] == "amd64"

    suite_release_text = (
        tmp_path / "var" / "amp" / "publish" / "stable" / "dists" / "test" / "Release"
    ).read_text(encoding="utf-8")
    assert "main/binary-amd64/Packages.xz" in suite_release_text
    assert "main/binary-amd64/Release" in suite_release_text


def test_source_sync_snapshot_and_publish(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(upstream, include_sources=True),
        encoding="utf-8",
    )

    write_versioned_repository(upstream, version="1.0", include_sources=True)
    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS

    snapshot_result = run_cli(
        [
            "snapshot",
            "create",
            "snap-src",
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
            "src-feed",
            "snap-src",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS

    sources_path = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "src-feed"
        / "dists"
        / "test"
        / "main"
        / "source"
        / "Sources"
    )
    assert sources_path.exists()
    sources_text = sources_path.read_text(encoding="utf-8")
    assert "Package: hello" in sources_text
    assert "hello_1.0.dsc" in sources_text
    sources_xz_path = sources_path.with_name("Sources.xz")
    assert sources_xz_path.exists()
    assert lzma.decompress(sources_xz_path.read_bytes()).decode("utf-8") == sources_text
    source_release_fields = _release_fields(sources_path.with_name("Release"))
    assert source_release_fields["Archive"] == "test"
    assert source_release_fields["Component"] == "main"
    assert source_release_fields["Architecture"] == "source"
    suite_release_text = (
        tmp_path / "var" / "amp" / "publish" / "src-feed" / "dists" / "test" / "Release"
    ).read_text(encoding="utf-8")
    assert "main/source/Sources.xz" in suite_release_text
    assert "main/source/Release" in suite_release_text

    source_file = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "src-feed"
        / "pool"
        / "source"
        / "hello"
        / "hello_1.0.dsc"
    )
    assert source_file.exists()


def test_snapshot_list_filters_by_mirror_selector(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "20260610",
                "--from-mirror",
                "debian",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    snapshot_list = run_cli(
        [
            "snapshot",
            "list",
            "--for-mirror",
            "security",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert snapshot_list.exit_code == ExitCode.SUCCESS
    payload = snapshot_list.stdout_json()
    assert payload["mirror_selector"] == "security"
    assert payload["selected_mirrors"] == ["debian-security"]
    assert [snapshot["name"] for snapshot in payload["snapshots"]] == ["debian-security-20260610"]

    snapshot_text = run_cli(
        [
            "snapshot",
            "list",
            "--for-mirror",
            "security",
            "--config",
            str(config_path),
            "--format",
            "text",
        ]
    )

    assert snapshot_text.exit_code == ExitCode.SUCCESS
    assert "snapshots:" in snapshot_text.stdout
    assert "filter: security -> debian-security" in snapshot_text.stdout
    assert (
        "- debian-security-20260610 | source=mirror:debian-security | suite=test-security | created="
        in snapshot_text.stdout
    )
    assert "| packages=1" in snapshot_text.stdout


def test_snapshot_drop_requires_publication_to_be_removed_first(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-drop",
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
                "snap-drop",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    blocked_drop = run_cli(
        [
            "snapshot",
            "drop",
            "snap-drop",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert blocked_drop.exit_code == ExitCode.INTEGRITY_ERROR
    error_payload = blocked_drop.stderr_json()
    assert error_payload["error"] == "integrity_error"
    assert error_payload["message"] == "snapshot 'snap-drop' is referenced by publication stable"

    publish_drop = run_cli(
        [
            "publish",
            "drop",
            "stable",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_drop.exit_code == ExitCode.SUCCESS
    assert publish_drop.stdout_json()["dropped_publication"] == "stable"

    publication_link = tmp_path / "var" / "amp" / "publish" / "stable"
    revisions_root = tmp_path / "var" / "amp" / "publish" / ".revisions" / "stable"
    assert not publication_link.exists()
    assert not publication_link.is_symlink()
    assert not revisions_root.exists()

    snapshot_drop = run_cli(
        [
            "snapshot",
            "drop",
            "snap-drop",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert snapshot_drop.exit_code == ExitCode.SUCCESS
    assert snapshot_drop.stdout_json()["dropped_snapshot"] == "snap-drop"

    list_result = run_cli(
        ["snapshot", "list", "--config", str(config_path), "--format", "json"]
    )
    assert list_result.exit_code == ExitCode.SUCCESS
    assert list_result.stdout_json()["snapshots"] == []


def test_publish_switch_replaces_snapshots_and_old_snapshot_can_be_dropped(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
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
                "snap-1",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    write_versioned_repository(upstream, version="1.1")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-2",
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

    switch_result = run_cli(
        [
            "publish",
            "switch",
            "stable",
            "snap-2",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert switch_result.exit_code == ExitCode.SUCCESS
    switch_payload = switch_result.stdout_json()
    assert switch_payload["active_snapshot"] == "snap-2"
    assert switch_payload["active_revision"] == 2

    publication_result = run_cli(
        ["publish", "show", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert publication_result.exit_code == ExitCode.SUCCESS
    history = publication_result.stdout_json()["history"]
    assert history[-1]["action"] == "switch"

    snapshot_drop = run_cli(
        [
            "snapshot",
            "drop",
            "snap-1",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert snapshot_drop.exit_code == ExitCode.SUCCESS
    assert snapshot_drop.stdout_json()["dropped_snapshot"] == "snap-1"


def test_publish_switch_requires_existing_publication(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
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
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    switch_result = run_cli(
        [
            "publish",
            "switch",
            "stable",
            "snap-1",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert switch_result.exit_code == ExitCode.VALIDATION_ERROR
    error_payload = switch_result.stderr_json()
    assert error_payload["error"] == "validation_error"
    assert error_payload["issues"][0]["message"] == "unknown publication 'stable'"


def test_snapshot_drop_lists_all_publications_using_a_snapshot(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-shared",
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
                "snap-shared",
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
                "preview",
                "snap-shared",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    blocked_drop = run_cli(
        [
            "snapshot",
            "drop",
            "snap-shared",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert blocked_drop.exit_code == ExitCode.INTEGRITY_ERROR
    error_payload = blocked_drop.stderr_json()
    assert error_payload["error"] == "integrity_error"
    assert error_payload["message"] == (
        "snapshot 'snap-shared' is referenced by publications preview, stable"
    )


def test_mirror_purge_previews_and_drops_single_snapshot_publication(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-purge",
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
                "snap-purge",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    preview_result = run_cli(
        [
            "mirror",
            "purge",
            "local",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert preview_result.exit_code == ExitCode.SUCCESS
    preview_payload = preview_result.stdout_json()
    assert preview_payload["planned"] is True
    assert preview_payload["selected_mirrors"] == ["local"]
    assert [snapshot["name"] for snapshot in preview_payload["snapshots_to_remove"]] == ["snap-purge"]
    assert preview_payload["publications_to_drop"][0]["publication_name"] == "stable"
    assert preview_payload["db_cleanup_recommended"] is True

    blocked_execute = run_cli(
        [
            "mirror",
            "purge",
            "local",
            "--execute",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert blocked_execute.exit_code == ExitCode.USAGE_ERROR
    assert blocked_execute.stderr_json()["error"] == "usage_error"

    purge_result = run_cli(
        [
            "mirror",
            "purge",
            "local",
            "--execute",
            "--drop-publications",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert purge_result.exit_code == ExitCode.SUCCESS
    purge_payload = purge_result.stdout_json()
    assert purge_payload["planned"] is False
    assert purge_payload["selected_mirrors"] == ["local"]
    assert purge_payload["remaining_mirror_count"] == 0

    publication_list = run_cli(
        ["publish", "list", "--config", str(config_path), "--format", "json"]
    )
    assert publication_list.exit_code == ExitCode.SUCCESS
    assert publication_list.stdout_json()["publications"] == []

    snapshot_list = run_cli(
        ["snapshot", "list", "--config", str(config_path), "--format", "json"]
    )
    assert snapshot_list.exit_code == ExitCode.SUCCESS
    assert snapshot_list.stdout_json()["snapshots"] == []

    mirror_list = run_cli(
        ["mirror", "list", "--config", str(config_path), "--format", "json"]
    )
    assert mirror_list.exit_code == ExitCode.SUCCESS
    assert mirror_list.stdout_json()["mirrors"] == []


def test_snapshot_drop_accepts_multiple_snapshot_names(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    for snapshot_name in ("snap-a", "snap-b"):
        assert (
            run_cli(
                [
                    "snapshot",
                    "create",
                    snapshot_name,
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

    drop_result = run_cli(
        [
            "snapshot",
            "drop",
            "snap-a",
            "snap-b",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert drop_result.exit_code == ExitCode.SUCCESS
    payload = drop_result.stdout_json()
    assert payload["dropped_snapshot_count"] == 2
    assert payload["dropped_snapshots"] == ["snap-a", "snap-b"]


def test_snapshot_drop_accepts_channel_and_parent_selectors(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "20260607",
                "--from-mirror",
                "debian",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    channel_drop = run_cli(
        [
            "snapshot",
            "drop",
            "main",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert channel_drop.exit_code == ExitCode.SUCCESS
    assert channel_drop.stdout_json()["dropped_snapshot"] == "debian-main-20260607"

    parent_drop = run_cli(
        [
            "snapshot",
            "drop",
            "debian",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert parent_drop.exit_code == ExitCode.SUCCESS
    assert parent_drop.stdout_json()["dropped_snapshot"] == "debian-security-20260607"

    list_result = run_cli(
        ["snapshot", "list", "--config", str(config_path), "--format", "json"]
    )
    assert list_result.exit_code == ExitCode.SUCCESS
    assert list_result.stdout_json()["snapshots"] == []


def test_mirror_purge_switches_publication_to_remaining_snapshots(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "20260607",
                "--from-mirror",
                "debian",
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
                "debian",
                "--from-mirror",
                "debian",
                "--snapshot-suffix",
                "20260607",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    preview_result = run_cli(
        [
            "mirror",
            "purge",
            "security",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert preview_result.exit_code == ExitCode.SUCCESS
    preview_payload = preview_result.stdout_json()
    assert preview_payload["planned"] is True
    assert preview_payload["selected_mirrors"] == ["debian-security"]
    assert [snapshot["name"] for snapshot in preview_payload["snapshots_to_remove"]] == [
        "debian-security-20260607"
    ]
    assert preview_payload["publications_to_switch"][0]["publication_name"] == "debian"
    assert preview_payload["publications_to_switch"][0]["remaining_snapshots"] == [
        "debian-main-20260607"
    ]

    purge_result = run_cli(
        [
            "mirror",
            "purge",
            "security",
            "--execute",
            "--switch-publications",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert purge_result.exit_code == ExitCode.SUCCESS
    assert purge_result.stdout_json()["planned"] is False

    publication_result = run_cli(
        ["publish", "show", "debian", "--config", str(config_path), "--format", "json"]
    )
    assert publication_result.exit_code == ExitCode.SUCCESS
    assert publication_result.stdout_json()["active_snapshots"] == ["debian-main-20260607"]

    snapshot_list = run_cli(
        ["snapshot", "list", "--config", str(config_path), "--format", "json"]
    )
    assert snapshot_list.exit_code == ExitCode.SUCCESS
    assert [snapshot["name"] for snapshot in snapshot_list.stdout_json()["snapshots"]] == [
        "debian-main-20260607"
    ]

    mirror_list = run_cli(
        ["mirror", "list", "--config", str(config_path), "--format", "json"]
    )
    assert mirror_list.exit_code == ExitCode.SUCCESS
    assert [mirror["name"] for mirror in mirror_list.stdout_json()["mirrors"]] == ["debian-main"]


def test_publish_list_filters_by_mirror_selector(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "20260610",
                "--from-mirror",
                "debian",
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
                "debian",
                "--from-mirror",
                "debian",
                "--snapshot-suffix",
                "20260610",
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
                "main-only",
                "debian-main-20260610",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    publication_list = run_cli(
        [
            "publish",
            "list",
            "--for-mirror",
            "security",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert publication_list.exit_code == ExitCode.SUCCESS
    payload = publication_list.stdout_json()
    assert payload["mirror_selector"] == "security"
    assert payload["selected_mirrors"] == ["debian-security"]
    assert [publication["name"] for publication in payload["publications"]] == ["debian"]

    publication_text = run_cli(
        [
            "publish",
            "list",
            "--for-mirror",
            "security",
            "--config",
            str(config_path),
            "--format",
            "text",
        ]
    )

    assert publication_text.exit_code == ExitCode.SUCCESS
    assert "publications:" in publication_text.stdout
    assert "filter: security -> debian-security" in publication_text.stdout
    assert "- debian | suite=test,test-security | published=" in publication_text.stdout
    assert "| revision=1 | snapshots=debian-main-20260610,debian-security-20260610" in publication_text.stdout


def test_publish_drop_skip_cleanup_leaves_revision_tree(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-skip",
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
                "stable-skip",
                "snap-skip",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    drop_result = run_cli(
        [
            "publish",
            "drop",
            "stable-skip",
            "--skip-cleanup",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert drop_result.exit_code == ExitCode.SUCCESS
    payload = drop_result.stdout_json()
    assert payload["dropped_publication"] == "stable-skip"
    assert payload["skip_cleanup"] is True

    publication_link = tmp_path / "var" / "amp" / "publish" / "stable-skip"
    revisions_root = tmp_path / "var" / "amp" / "publish" / ".revisions" / "stable-skip"
    assert not publication_link.exists()
    assert not publication_link.is_symlink()
    assert revisions_root.exists()


def test_publish_apply_supports_multi_suite_root_and_rollback(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian-main", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(["mirror", "sync", "debian-security", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-main-v1",
                "--from-mirror",
                "debian-main",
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
                "snapshot",
                "create",
                "snap-security-v1",
                "--from-mirror",
                "debian-security",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    publish_v1 = run_cli(
        [
            "publish",
            "apply",
            "debian",
            "--snapshot",
            "snap-main-v1",
            "--snapshot",
            "snap-security-v1",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_v1.exit_code == ExitCode.SUCCESS
    publish_payload = publish_v1.stdout_json()
    assert publish_payload["active_snapshots"] == ["snap-main-v1", "snap-security-v1"]
    assert publish_payload["suites"] == ["test", "test-security"]

    release_main = (
        tmp_path / "var" / "amp" / "publish" / "debian" / "dists" / "test" / "Release"
    )
    release_security = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "debian"
        / "dists"
        / "test-security"
        / "Release"
    )
    assert release_main.exists()
    assert release_security.exists()

    main_packages = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "debian"
        / "dists"
        / "test"
        / "main"
        / "binary-amd64"
        / "Packages"
    )
    security_packages = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "debian"
        / "dists"
        / "test-security"
        / "main"
        / "binary-amd64"
        / "Packages"
    )
    assert "Version: 1.0" in main_packages.read_text(encoding="utf-8")
    assert "Package: hello-security" in security_packages.read_text(encoding="utf-8")

    write_versioned_repository(main_root, version="1.1", suite="test", package_name="hello")
    assert (
        run_cli(["mirror", "sync", "debian-main", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-main-v2",
                "--from-mirror",
                "debian-main",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    publish_v2 = run_cli(
        [
            "publish",
            "apply",
            "debian",
            "--snapshot",
            "snap-main-v2",
            "--snapshot",
            "snap-security-v1",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_v2.exit_code == ExitCode.SUCCESS
    assert publish_v2.stdout_json()["active_revision"] == 2
    assert "Version: 1.1" in main_packages.read_text(encoding="utf-8")
    assert "Package: hello-security" in security_packages.read_text(encoding="utf-8")

    rollback_result = run_cli(
        ["publish", "rollback", "debian", "--config", str(config_path), "--format", "json"]
    )
    assert rollback_result.exit_code == ExitCode.SUCCESS
    rollback_payload = rollback_result.stdout_json()
    assert rollback_payload["active_snapshots"] == ["snap-main-v1", "snap-security-v1"]
    assert rollback_payload["rolled_back_to_revision"] == 1
    assert "Version: 1.0" in main_packages.read_text(encoding="utf-8")
    assert "Package: hello-security" in security_packages.read_text(encoding="utf-8")


def test_publish_release_metadata_matches_standard_suite_behaviors(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    updates_root = tmp_path / "updates"
    security_root = tmp_path / "security"
    backports_root = tmp_path / "backports"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        updates_root,
        version="1.0",
        suite="test-updates",
        package_name="hello-updates",
    )
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )
    write_versioned_repository(
        backports_root,
        version="1.0",
        suite="test-backports",
        package_name="hello-backports",
    )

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
name = "updates"
suite = "test-updates"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{updates_root}"

[[mirrors.debian.channels]]
name = "security"
suite = "test-security"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{security_root}"

[[mirrors.debian.channels]]
name = "backports"
suite = "test-backports"
transport = "file"

[[mirrors.debian.channels.sources]]
url = "{backports_root}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "20260611",
                "--from-mirror",
                "debian",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    publish_result = run_cli(
        [
            "publish",
            "apply",
            "debian",
            "--from-mirror",
            "debian",
            "--snapshot-suffix",
            "20260611",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS

    publish_dists = tmp_path / "var" / "amp" / "publish" / "debian" / "dists"
    main_release = _release_fields(publish_dists / "test" / "Release")
    updates_release = _release_fields(publish_dists / "test-updates" / "Release")
    security_release = _release_fields(publish_dists / "test-security" / "Release")
    backports_release = _release_fields(publish_dists / "test-backports" / "Release")

    for fields, suite_name, description in [
        (main_release, "test", "AMP test"),
        (updates_release, "test-updates", "AMP test - Updates"),
        (security_release, "test-security", "AMP test - Security Updates"),
        (backports_release, "test-backports", "AMP test - Backports"),
    ]:
        assert fields["Origin"] == "AMP"
        assert fields["Label"] == "AMP"
        assert fields["Suite"] == suite_name
        assert fields["Codename"] == suite_name
        assert fields["Architectures"] == "amd64"
        assert fields["Components"] == "main"
        assert fields["Description"] == description

    assert "NotAutomatic" not in main_release
    assert "ButAutomaticUpgrades" not in main_release
    assert "NotAutomatic" not in updates_release
    assert "ButAutomaticUpgrades" not in updates_release
    assert "NotAutomatic" not in security_release
    assert "ButAutomaticUpgrades" not in security_release
    assert backports_release["NotAutomatic"] == "yes"
    assert backports_release["ButAutomaticUpgrades"] == "yes"


def test_snapshot_create_and_publish_can_derive_names_from_parent_mirror(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )

    snapshot_result = run_cli(
        [
            "snapshot",
            "create",
            "20260607",
            "--from-mirror",
            "debian",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert snapshot_result.exit_code == ExitCode.SUCCESS
    snapshot_payload = snapshot_result.stdout_json()
    assert snapshot_payload["snapshots_created"] == 2
    assert [snapshot["name"] for snapshot in snapshot_payload["snapshots"]] == [
        "debian-main-20260607",
        "debian-security-20260607",
    ]

    publish_result = run_cli(
        [
            "publish",
            "apply",
            "debian",
            "--from-mirror",
            "debian",
            "--snapshot-suffix",
            "20260607",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS
    publish_payload = publish_result.stdout_json()
    assert publish_payload["active_snapshots"] == [
        "debian-main-20260607",
        "debian-security-20260607",
    ]


def test_publish_apply_progress_flag_writes_progress_bar(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(
            upstream,
            logging_level="WARNING",
            logging_destination="file",
        ),
        encoding="utf-8",
    )

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-progress",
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

    publish_result = run_cli(
        [
            "publish",
            "apply",
            "stable",
            "snap-progress",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--progress",
        ]
    )

    assert publish_result.exit_code == ExitCode.SUCCESS
    assert "Step 1/4 Loaded snapshots" in publish_result.stderr
    assert "Step 2/4 Materialized publication assets" in publish_result.stderr
    assert "Step 3/4 Wrote publication metadata" in publish_result.stderr
    assert "Step 4/4 Activated publication" in publish_result.stderr
    assert "elapsed" in publish_result.stderr
    assert "left" in publish_result.stderr
    assert "assets" in publish_result.stderr
    assert "%" in publish_result.stderr


def test_publish_revisions_lists_targets_and_default_rollback_skips_current_root_alias(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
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
                "snap-1",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    write_versioned_repository(upstream, version="1.1")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-2",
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
                "snap-2",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    first_rollback = run_cli(
        ["publish", "rollback", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert first_rollback.exit_code == ExitCode.SUCCESS
    assert first_rollback.stdout_json()["rolled_back_to_revision"] == 1

    revisions_result = run_cli(
        ["publish", "revisions", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert revisions_result.exit_code == ExitCode.SUCCESS
    revisions_payload = revisions_result.stdout_json()
    revisions = {
        entry["revision"]: entry
        for entry in revisions_payload["revisions"]
    }
    assert revisions[1]["is_active_revision"] is True
    assert revisions[1]["is_active_root"] is True
    assert revisions[1]["rollback_target"] is False
    assert revisions[2]["rollback_target"] is True
    assert revisions[3]["is_active_root"] is True
    assert revisions[3]["rollback_target"] is False

    second_rollback = run_cli(
        ["publish", "rollback", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert second_rollback.exit_code == ExitCode.SUCCESS
    second_payload = second_rollback.stdout_json()
    assert second_payload["active_snapshot"] == "snap-2"
    assert second_payload["rolled_back_to_revision"] == 2


def test_publish_cleanup_removes_selected_inactive_revision(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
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
                "snap-1",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    write_versioned_repository(upstream, version="1.1")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-2",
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
                "snap-2",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    revision_root = (
        tmp_path / "var" / "amp" / "publish" / ".revisions" / "stable" / "r1"
    )
    assert revision_root.exists()

    cleanup_result = run_cli(
        [
            "publish",
            "cleanup",
            "stable",
            "--revision",
            "1",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert cleanup_result.exit_code == ExitCode.SUCCESS
    cleanup_payload = cleanup_result.stdout_json()
    assert cleanup_payload["cleaned_revision_count"] == 1
    assert cleanup_payload["cleaned_revisions"][0]["revision"] == 1
    assert cleanup_payload["removed_revision_root_count"] == 1
    assert not revision_root.exists()

    revisions_result = run_cli(
        ["publish", "revisions", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert revisions_result.exit_code == ExitCode.SUCCESS
    assert [
        entry["revision"] for entry in revisions_result.stdout_json()["revisions"]
    ] == [2]


def test_snapshot_drop_accepts_suffix_and_from_mirror_selector(
    tmp_path: Path,
    run_cli,
    write_versioned_repository,
) -> None:
    main_root = tmp_path / "main"
    security_root = tmp_path / "security"
    write_versioned_repository(main_root, version="1.0", suite="test", package_name="hello")
    write_versioned_repository(
        security_root,
        version="1.0",
        suite="test-security",
        package_name="hello-security",
    )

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

    assert (
        run_cli(["mirror", "sync", "debian", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "20260607",
                "--from-mirror",
                "debian",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    drop_result = run_cli(
        [
            "snapshot",
            "drop",
            "20260607",
            "--from-mirror",
            "debian",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert drop_result.exit_code == ExitCode.SUCCESS
    payload = drop_result.stdout_json()
    assert payload["dropped_snapshot_count"] == 2
    assert payload["dropped_snapshots"] == [
        "debian-main-20260607",
        "debian-security-20260607",
    ]

    list_result = run_cli(
        ["snapshot", "list", "--config", str(config_path), "--format", "json"]
    )
    assert list_result.exit_code == ExitCode.SUCCESS
    assert list_result.stdout_json()["snapshots"] == []


def test_snapshot_drop_cleans_publication_revisions_for_removed_snapshots(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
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
                "snap-1",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    write_versioned_repository(upstream, version="1.1")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-2",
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
                "snap-2",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    revision_root = (
        tmp_path / "var" / "amp" / "publish" / ".revisions" / "stable" / "r1"
    )
    assert revision_root.exists()

    drop_result = run_cli(
        [
            "snapshot",
            "drop",
            "snap-1",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert drop_result.exit_code == ExitCode.SUCCESS
    drop_payload = drop_result.stdout_json()
    assert drop_payload["dropped_snapshot"] == "snap-1"
    assert drop_payload["cleaned_publication_revision_count"] == 1
    assert drop_payload["cleaned_publication_revisions"][0]["revision"] == 1
    assert drop_payload["removed_revision_root_count"] == 1
    assert not revision_root.exists()

    revisions_result = run_cli(
        ["publish", "revisions", "stable", "--config", str(config_path), "--format", "json"]
    )
    assert revisions_result.exit_code == ExitCode.SUCCESS
    assert [
        entry["revision"] for entry in revisions_result.stdout_json()["revisions"]
    ] == [2]
