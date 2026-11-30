from __future__ import annotations

from pathlib import Path

from amp.exit_codes import ExitCode


def test_repo_add_file_snapshot_publish_and_verify(
    tmp_path: Path,
    run_cli,
    build_deb,
    config_text_factory,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(tmp_path / "upstream"),
        encoding="utf-8",
    )

    deb_path = tmp_path / "localpkg_1.0_amd64.deb"
    build_deb(
        deb_path,
        package_name="localpkg",
        version="1.0",
        architecture="amd64",
    )

    create_result = run_cli(
        [
            "repo",
            "create",
            "internal",
            "--suite",
            "test",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--config",
            str(config_path),
        ]
    )
    assert create_result.exit_code == ExitCode.SUCCESS

    add_result = run_cli(
        [
            "repo",
            "add-file",
            "internal",
            str(deb_path),
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert add_result.exit_code == ExitCode.SUCCESS

    repo_result = run_cli(
        ["repo", "show", "internal", "--config", str(config_path), "--format", "json"]
    )
    assert repo_result.exit_code == ExitCode.SUCCESS
    repo_payload = repo_result.stdout_json()
    assert repo_payload["package_count"] == 1
    assert repo_payload["packages"][0]["package_name"] == "localpkg"

    snapshot_result = run_cli(
        [
            "snapshot",
            "create",
            "repo-snap",
            "--from-repository",
            "internal",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert snapshot_result.exit_code == ExitCode.SUCCESS

    publish_result = run_cli(
        ["publish", "apply", "repo-feed", "repo-snap", "--config", str(config_path)]
    )
    assert publish_result.exit_code == ExitCode.SUCCESS

    packages_path = (
        tmp_path
        / "var"
        / "amp"
        / "publish"
        / "repo-feed"
        / "dists"
        / "test"
        / "main"
        / "binary-amd64"
        / "Packages"
    )
    packages_text = packages_path.read_text(encoding="utf-8")
    assert "Package: localpkg" in packages_text
    assert "Filename: pool/main/l/localpkg/localpkg_1.0_amd64.deb" in packages_text

    verify_result = run_cli(
        ["verify", "--config", str(config_path), "--format", "json"]
    )
    assert verify_result.exit_code == ExitCode.SUCCESS
    assert verify_result.stdout_json()["repository_package_count"] == 1

    remove_result = run_cli(
        ["repo", "remove", "internal", "--config", str(config_path), "--format", "json"]
    )
    assert remove_result.exit_code == ExitCode.INTEGRITY_ERROR
    assert remove_result.stderr_json()["error"] == "integrity_error"


def test_repo_import_mirror(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    sync_result = run_cli(["mirror", "sync", "local", "--config", str(config_path)])
    assert sync_result.exit_code == ExitCode.SUCCESS

    create_result = run_cli(
        [
            "repo",
            "create",
            "mirror-copy",
            "--suite",
            "test",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--config",
            str(config_path),
        ]
    )
    assert create_result.exit_code == ExitCode.SUCCESS

    import_result = run_cli(
        [
            "repo",
            "import-mirror",
            "mirror-copy",
            "--from-mirror",
            "local",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert import_result.exit_code == ExitCode.SUCCESS
    assert import_result.stdout_json()["package_count"] == 1


def test_repo_list_text_defaults_to_summaries_and_details_show_full_entries(
    tmp_path: Path,
    run_cli,
    config_text_factory,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(tmp_path / "upstream"), encoding="utf-8")

    create_result = run_cli(
        [
            "repo",
            "create",
            "internal",
            "--suite",
            "test",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--config",
            str(config_path),
        ]
    )
    assert create_result.exit_code == ExitCode.SUCCESS

    list_result = run_cli(["repo", "list", "--config", str(config_path), "--format", "text"])
    assert list_result.exit_code == ExitCode.SUCCESS
    assert "repositories:" in list_result.stdout
    assert "- internal | suite=test | created=" in list_result.stdout
    assert "| packages=0 | components=main | architectures=amd64" in list_result.stdout

    details_result = run_cli(
        ["repo", "list", "--details", "--config", str(config_path), "--format", "text"]
    )
    assert details_result.exit_code == ExitCode.SUCCESS
    assert "repositories:" in details_result.stdout
    assert "name: internal" in details_result.stdout
    assert "created_at:" in details_result.stdout
    assert "package_count: 0" in details_result.stdout
