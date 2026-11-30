from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from threading import Barrier

import pytest

import amp.cli as cli_module
from amp.cli import build_parser, main
from amp.config import render_starter_config
from amp.config_store import mutate_effective_config
from amp.exit_codes import ExitCode
from amp.runtime import load_bootstrapped_config, load_existing_config


@pytest.mark.parametrize("alternate_directory", [False, True])
def test_mirror_commands_preserve_imported_config_and_local_edits(
    tmp_path, run_cli, config_text_factory, alternate_directory
) -> None:
    config = tmp_path / "amp.toml"
    local = config_text_factory(tmp_path / "upstream", logging_destination="file")
    config.write_text(local, encoding="utf-8")
    base = tmp_path / "import" if alternate_directory else tmp_path
    base.mkdir(exist_ok=True)
    imported = base / "alternate.toml"
    document = local.replace('suite = "test"', 'suite = "alternate"').replace(
        'file_path = "./var/amp/logs/amp.log"', 'file_path = "./relative.log"'
    )
    if alternate_directory:
        document = document.replace('"./var/', '"../var/')
    imported.write_text(f"# imported comment\n{document}", encoding="utf-8")

    def cli(*args):
        return run_cli([*args, "--config", str(config), "--format", "json"])

    assert cli("config", "import", "--file", str(imported)).exit_code == ExitCode.SUCCESS
    manual = local + "\n# unimported edit\n"
    config.write_text(manual, encoding="utf-8")
    create = cli(
        "mirror", "create", "added", "--source-url", str(tmp_path / "other"), "--suite", "testing",
        "--component", "main", "--architecture", "amd64", "--transport", "file",
        "--ignore-signatures",
    )
    assert create.exit_code == ExitCode.SUCCESS
    assert create.stdout_json()["config_notices"]
    assert cli("mirror", "edit", "added", "--component", "contrib").exit_code == ExitCode.SUCCESS
    assert cli("mirror", "drop", "added").exit_code == ExitCode.SUCCESS
    effective = cli("config", "show").stdout_json()
    assert set(effective["mirrors"]) == {"local"}
    assert effective["mirrors"]["local"]["suite"] == "alternate"
    assert effective["logging"]["file_path"] == str(base / "relative.log")
    assert config.read_text(encoding="utf-8") == manual
    assert cli("config", "export", "--file", str(base / "copy.toml")).exit_code == ExitCode.SUCCESS
    assert "# imported comment" in (base / "copy.toml").read_text(encoding="utf-8")


def test_config_import_rejects_artifact_collision_before_commit(tmp_path, run_cli) -> None:
    config = tmp_path / "amp.toml"
    alternate = tmp_path / "alternate.toml"

    def cli(*args):
        return run_cli([*args, "--config", str(config), "--format", "json"])

    assert cli("init").exit_code == ExitCode.SUCCESS
    before = cli("config", "show").stdout_json()
    text = config.read_text(encoding="utf-8")
    text = text.replace('nginx_example_path = "./amp-nginx.conf"', f'nginx_example_path = "{alternate}"')
    alternate.write_text(text, encoding="utf-8")
    result = cli("config", "import", "--file", str(alternate))
    assert result.exit_code == ExitCode.VALIDATION_ERROR
    assert "nginx_example_path" in result.stderr
    assert cli("config", "show").stdout_json() == before


def test_overlapping_canonical_mutations_preserve_both_updates(tmp_path, run_cli) -> None:
    config = tmp_path / "amp.toml"
    assert run_cli(["init", "--config", str(config), "--format", "json"]).exit_code == ExitCode.SUCCESS
    start = Barrier(2)

    def update(key, value):
        start.wait(timeout=5)
        mutate_effective_config(config, lambda document: document["network"].__setitem__(key, value))

    with ThreadPoolExecutor(max_workers=2) as pool:
        connect = pool.submit(update, "connect_timeout", 17)
        read = pool.submit(update, "read_timeout", 73)
        connect.result(timeout=10)
        read.result(timeout=10)

    shown = run_cli(["config", "show", "--config", str(config), "--format", "json"])
    assert shown.exit_code == ExitCode.SUCCESS
    assert shown.stdout_json()["network"]["connect_timeout"] == 17
    assert shown.stdout_json()["network"]["read_timeout"] == 73


def test_init_and_validate_config(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"

    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])

    assert init_result.exit_code == ExitCode.SUCCESS
    payload = init_result.stdout_json()
    assert payload["database"]["schema_version"] == 5
    assert config_path.exists()
    assert (tmp_path / "var" / "amp" / "state" / "amp.db").exists()

    validate_result = run_cli(
        ["config", "validate", "--config", str(config_path), "--format", "json"]
    )

    assert validate_result.exit_code == ExitCode.SUCCESS
    assert validate_result.stdout_json()["mirror_count"] == 0


def test_validate_reports_multiple_issues(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "bad.toml"
    config_path.write_text(
        """
version = 2

[network]
connect_timeout = 0
retry_count = -1

[mirrors.bad]
suite = ""
components = []
architectures = []
transport = "ftp"

[[mirrors.bad.sources]]
url = "https://deb.debian.org/debian"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    result = run_cli(
        ["config", "validate", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.VALIDATION_ERROR
    payload = result.stderr_json()
    assert payload["error"] == "validation_error"
    assert len(payload["issues"]) >= 5


def test_mirror_create_supports_multiple_suites(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"

    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    create_result = run_cli(
        [
            "mirror",
            "create",
            "debian",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "trixie",
            "--suite",
            "forky",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert create_result.exit_code == ExitCode.SUCCESS
    payload = create_result.stdout_json()
    assert [mirror["name"] for mirror in payload["created_mirrors"]] == [
        "debian-trixie",
        "debian-forky",
    ]
    assert payload["created_mirrors"][0]["sources"] == [
        {"url": str(tmp_path / "upstream")}
    ]
    assert "url" not in payload["created_mirrors"][0]

    show_result = run_cli(
        ["config", "show", "--config", str(config_path), "--format", "json"]
    )
    assert show_result.exit_code == ExitCode.SUCCESS
    mirrors = show_result.stdout_json()["mirrors"]
    assert sorted(mirrors) == ["debian-forky", "debian-trixie"]
    assert 'suite = ["trixie", "forky"]' in config_path.read_text(encoding="utf-8")
    assert "[[mirrors.debian.sources]]" in config_path.read_text(encoding="utf-8")


def test_mirror_edit_materializes_one_suite_from_a_suite_list(
    tmp_path: Path, run_cli
) -> None:
    config_path = tmp_path / "amp.toml"
    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    create_result = run_cli(
        [
            "mirror",
            "create",
            "debian",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "trixie",
            "--suite",
            "forky",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert create_result.exit_code == ExitCode.SUCCESS

    edit_result = run_cli(
        [
            "mirror",
            "edit",
            "debian-trixie",
            "--transport",
            "rsync",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert edit_result.exit_code == ExitCode.SUCCESS
    payload = edit_result.stdout_json()
    assert payload["name"] == "debian-trixie"
    assert payload["transport"] == "rsync"
    assert payload["materialized"] is True

    config_text = config_path.read_text(encoding="utf-8")
    assert "[mirrors.debian-trixie]" in config_text
    assert 'suite = "trixie"' in config_text
    assert 'suite = ["forky"]' in config_text
    assert "[[mirrors.debian.sources]]" in config_text
    assert "[[mirrors.debian-trixie.sources]]" in config_text


def test_mirror_create_persists_security_url(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"

    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    create_result = run_cli(
        [
            "mirror",
            "create",
            "debian",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "trixie",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--security-url",
            str(tmp_path / "security"),
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert create_result.exit_code == ExitCode.SUCCESS
    payload = create_result.stdout_json()
    assert payload["created_mirrors"][0]["sources"] == [
        {"url": str(tmp_path / "upstream")}
    ]
    assert payload["created_mirrors"][0]["security_url"] == str(tmp_path / "security")
    assert "url" not in payload["created_mirrors"][0]


def test_mirror_create_persists_leader_url(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"

    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    primary = str(tmp_path / "upstream")
    secondary = str(tmp_path / "backup")
    create_result = run_cli(
        [
            "mirror",
            "create",
            "debian",
            "--source-url",
            primary,
            "--source-url",
            secondary,
            "--leader-url",
            secondary,
            "--suite",
            "trixie",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert create_result.exit_code == ExitCode.SUCCESS
    payload = create_result.stdout_json()
    assert payload["created_mirrors"][0]["leader_url"] == secondary

    show_result = run_cli(["mirror", "show", "debian", "--config", str(config_path), "--format", "json"])
    assert show_result.exit_code == ExitCode.SUCCESS
    assert show_result.stdout_json()["leader_url"] == secondary


def test_config_show_text_format_is_not_json(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"

    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    text_result = run_cli(
        ["config", "show", "--config", str(config_path), "--format", "text"]
    )
    json_result = run_cli(
        ["config", "show", "--config", str(config_path), "--format", "json"]
    )

    assert text_result.exit_code == ExitCode.SUCCESS
    assert json_result.exit_code == ExitCode.SUCCESS
    assert not text_result.stdout.lstrip().startswith("{")
    assert "version: 1" in text_result.stdout
    assert json_result.stdout.lstrip().startswith("{")


def test_config_show_uses_db_backed_effective_config_until_import(
    tmp_path: Path, run_cli
) -> None:
    config_path = tmp_path / "amp.toml"
    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "read_timeout = 300",
            "read_timeout = 30",
        ),
        encoding="utf-8",
    )

    show_before_import = run_cli(
        ["config", "show", "--config", str(config_path), "--format", "json"]
    )
    assert show_before_import.exit_code == ExitCode.SUCCESS
    assert show_before_import.stdout_json()["network"]["read_timeout"] == 300

    import_result = run_cli(
        ["config", "import", "--config", str(config_path), "--format", "json"]
    )
    assert import_result.exit_code == ExitCode.SUCCESS
    assert import_result.stdout_json()["mirror_count"] == 0

    show_after_import = run_cli(
        ["config", "show", "--config", str(config_path), "--format", "json"]
    )
    assert show_after_import.exit_code == ExitCode.SUCCESS
    assert show_after_import.stdout_json()["network"]["read_timeout"] == 30


def test_config_import_syncs_deployment_artifacts_and_notices(
    tmp_path: Path, run_cli
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    automation_script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "nginx" / "amp-nginx.conf"
    logrotate_path = tmp_path / "amp-logrotate.conf"

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(tmp_path / "var" / "amp"),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--automation-script-path",
            str(automation_script_path),
            "--automation-timer-frequency",
            "daily",
            "--automation-timer-time",
            "03:00:00",
            "--nginx-config-path",
            str(nginx_path),
            "--nginx-server-name",
            "repo.example.com",
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    export_path.write_text(
        export_path.read_text(encoding="utf-8")
        .replace("[api]\nenabled = false", "[api]\nenabled = true", 1)
        .replace(
            '"automation_timer_time" = "03:00:00"',
            '"automation_timer_time" = "05:45:00"',
        )
        .replace(
            'automation_timer_time = "03:00:00"', 'automation_timer_time = "05:45:00"'
        )
        .replace(
            '"automation_timer_on_calendar" = "*-*-* 03:00:00"',
            '"automation_timer_on_calendar" = "*-*-* 05:45:00"',
        )
        .replace(
            'automation_timer_on_calendar = "*-*-* 03:00:00"',
            'automation_timer_on_calendar = "*-*-* 05:45:00"',
        )
        .replace(
            'logrotate_timer_on_calendar = "daily"',
            'logrotate_timer_on_calendar = "Mon..Fri 00:30:00"',
        )
        .replace("logrotate_retention_days = 14", "logrotate_retention_days = 21")
        .replace(
            'nginx_server_name = "repo.example.com"',
            'nginx_server_name = "packages.example.test"',
        ),
        encoding="utf-8",
    )

    import_result = run_cli(
        [
            "config",
            "import",
            "--config",
            str(bootstrap_path),
            "--file",
            str(export_path),
            "--format",
            "json",
        ]
    )

    assert import_result.exit_code == ExitCode.SUCCESS
    payload = import_result.stdout_json()
    assert Path(user_systemd_dir / "amp-api.service").exists()
    assert "OnCalendar=*-*-* 05:45:00" in (
        user_systemd_dir / "amp-automation.timer"
    ).read_text(encoding="utf-8")
    assert "OnCalendar=Mon..Fri 00:30:00" in (
        user_systemd_dir / "amp-logrotate.timer"
    ).read_text(encoding="utf-8")
    assert "rotate 21" in logrotate_path.read_text(encoding="utf-8")
    assert "server_name packages.example.test;" in nginx_path.read_text(
        encoding="utf-8"
    )
    assert str(user_systemd_dir / "amp-api.service") in payload["written_artifacts"]
    assert str(logrotate_path) in payload["written_artifacts"]
    assert any("daemon-reload" in notice for notice in payload["deployment_notices"])
    assert any("Nginx" in notice for notice in payload["deployment_notices"])


def test_config_import_returns_updated_leader_url_from_bootstrap_export(
    tmp_path: Path, run_cli
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    automation_script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "nginx" / "amp-nginx.conf"
    primary = (tmp_path / "primary").resolve()
    secondary = (tmp_path / "secondary").resolve()

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(tmp_path / "var" / "amp"),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--automation-script-path",
            str(automation_script_path),
            "--nginx-config-path",
            str(nginx_path),
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    export_path.write_text(
        export_path.read_text(encoding="utf-8")
        + f"""

[mirrors.local]
leader_url = "{primary}"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "file"

[[mirrors.local.sources]]
url = "{primary}"

[[mirrors.local.sources]]
url = "{secondary}"
""",
        encoding="utf-8",
    )

    first_import = run_cli(
        [
            "config",
            "import",
            "--config",
            str(bootstrap_path),
            "--file",
            str(export_path),
            "--format",
            "json",
        ]
    )
    assert first_import.exit_code == ExitCode.SUCCESS
    assert first_import.stdout_json()["mirrors"]["local"]["leader_url"] == str(primary)

    export_path.write_text(
        export_path.read_text(encoding="utf-8").replace(
            f'leader_url = "{primary}"',
            f'leader_url = "{secondary}"',
            1,
        ),
        encoding="utf-8",
    )

    second_import = run_cli(
        [
            "config",
            "import",
            "--config",
            str(bootstrap_path),
            "--file",
            str(export_path),
            "--format",
            "json",
        ]
    )
    assert second_import.exit_code == ExitCode.SUCCESS
    assert second_import.stdout_json()["mirrors"]["local"]["leader_url"] == str(secondary)

    show_result = run_cli(
        ["config", "show", "--config", str(bootstrap_path), "--format", "json"]
    )
    assert show_result.exit_code == ExitCode.SUCCESS
    assert show_result.stdout_json()["mirrors"]["local"]["leader_url"] == str(secondary)


def test_config_import_shows_inherited_parent_leader_url_for_channel_sources(
    tmp_path: Path, run_cli
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    automation_script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "nginx" / "amp-nginx.conf"

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(tmp_path / "var" / "amp"),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--automation-script-path",
            str(automation_script_path),
            "--nginx-config-path",
            str(nginx_path),
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    export_path.write_text(
        export_path.read_text(encoding="utf-8")
        + """

[mirrors.debian]
leader_url = "https://deb.debian.org/debian"
components = ["main", "contrib"]
architectures = ["amd64"]
verify_signatures = false
transport = "https"

[[mirrors.debian.channels]]
name = "main"
suite = "bookworm"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://mirror.example.org/debian/"

[[mirrors.debian.channels.sources]]
url = "https://deb.debian.org/debian/"

[[mirrors.debian.channels]]
name = "updates"
suite = "bookworm-updates"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://deb.debian.org/debian/"

[[mirrors.debian.channels]]
name = "security"
suite = "bookworm-security"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://security.example.org/debian-security"
""",
        encoding="utf-8",
    )

    import_result = run_cli(
        [
            "config",
            "import",
            "--config",
            str(bootstrap_path),
            "--file",
            str(export_path),
            "--format",
            "json",
        ]
    )
    assert import_result.exit_code == ExitCode.SUCCESS
    imported_mirrors = import_result.stdout_json()["mirrors"]
    assert imported_mirrors["debian-main"]["leader_url"] == "https://deb.debian.org/debian"
    assert imported_mirrors["debian-updates"]["leader_url"] == "https://deb.debian.org/debian"
    assert imported_mirrors["debian-security"]["leader_url"] is None

    show_result = run_cli(
        ["config", "show", "--config", str(bootstrap_path), "--format", "json"]
    )
    assert show_result.exit_code == ExitCode.SUCCESS
    mirrors = show_result.stdout_json()["mirrors"]
    assert mirrors["debian-main"]["leader_url"] == "https://deb.debian.org/debian"
    assert mirrors["debian-updates"]["leader_url"] == "https://deb.debian.org/debian"
    assert mirrors["debian-security"]["leader_url"] is None


def test_config_export_rewrites_file_from_canonical_db_state(
    tmp_path: Path, run_cli
) -> None:
    config_path = tmp_path / "amp.toml"
    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    updated_text = config_path.read_text(encoding="utf-8").replace(
        'user_agent = "amp/0.1.0"',
        'user_agent = "amp/export-test"',
    )
    config_path.write_text(updated_text, encoding="utf-8")
    import_result = run_cli(
        ["config", "import", "--config", str(config_path), "--format", "json"]
    )
    assert import_result.exit_code == ExitCode.SUCCESS

    config_path.write_text("version = 1\n", encoding="utf-8")
    export_result = run_cli(
        ["config", "export", "--config", str(config_path), "--format", "json"]
    )
    assert export_result.exit_code == ExitCode.SUCCESS
    assert export_result.stdout_json()["exported_to"] == str(config_path.resolve())
    assert 'user_agent = "amp/export-test"' in config_path.read_text(encoding="utf-8")


def test_bootstrap_config_can_load_seed_file_and_export_db_config(
    tmp_path: Path, run_cli
) -> None:
    seed_path = tmp_path / "seed.toml"
    seed_path.write_text(
        render_starter_config(seed_path).replace(
            "parallelism = 4",
            "parallelism = 7",
        ),
        encoding="utf-8",
    )
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    bootstrap_path.write_text(
        "\n".join(
            [
                "version = 1",
                "",
                "[bootstrap]",
                'database_path = "./var/amp/state/amp.db"',
                'seed_config_path = "./seed.toml"',
                'export_config_path = "./amp.toml"',
                "auto_export = false",
                "",
            ]
        ),
        encoding="utf-8",
    )

    show_result = run_cli(
        ["config", "show", "--config", str(bootstrap_path), "--format", "json"]
    )
    assert show_result.exit_code == ExitCode.SUCCESS
    assert show_result.stdout_json()["network"]["parallelism"] == 7

    export_result = run_cli(
        [
            "config",
            "sync",
            "--config",
            str(bootstrap_path),
            "--to-file",
            "--format",
            "json",
        ]
    )
    assert export_result.exit_code == ExitCode.SUCCESS
    assert export_result.stdout_json()["exported_to"] == str(export_path.resolve())
    assert "parallelism = 7" in export_path.read_text(encoding="utf-8")


def test_install_command_writes_bootstrap_and_export_artifacts(
    tmp_path: Path, run_cli
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    automation_script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"
    logrotate_path = tmp_path / "amp-logrotate.conf"

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(tmp_path / "var" / "amp"),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--automation-script-path",
            str(automation_script_path),
            "--automation-timer-frequency",
            "Mon..Fri",
            "--automation-timer-time",
            "03:15:00",
            "--nginx-config-path",
            str(nginx_path),
            "--nginx-server-name",
            "repo.example.com",
            "--nginx-protocol",
            "both",
            "--non-interactive",
            "--format",
            "json",
        ]
    )

    assert install_result.exit_code == ExitCode.SUCCESS
    payload = install_result.stdout_json()
    assert payload["api_enabled"] is False
    assert payload["api_service_unit_path"] is None
    assert bootstrap_path.exists()
    assert export_path.exists()
    assert Path(payload["automation_service_unit_path"]).exists()
    assert Path(payload["automation_timer_unit_path"]).exists()
    assert Path(payload["logrotate_service_unit_path"]).exists()
    assert Path(payload["logrotate_timer_unit_path"]).exists()
    assert Path(payload["logrotate_config_path"]).exists()
    assert Path(payload["automation_script_path"]).exists()
    assert nginx_path.exists()
    assert logrotate_path.exists()
    assert payload["next_steps"]


def test_install_command_path_option_sets_workspace_defaults(
    tmp_path: Path,
    run_cli,
) -> None:
    install_root = tmp_path / "workspace"
    user_systemd_dir = tmp_path / "user-systemd"

    install_result = run_cli(
        [
            "install",
            "--path",
            str(install_root),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--non-interactive",
            "--format",
            "json",
        ]
    )

    assert install_result.exit_code == ExitCode.SUCCESS
    payload = install_result.stdout_json()
    bootstrap_path = install_root / "amp.bootstrap.toml"
    export_path = install_root / "amp.toml"
    data_root = install_root / "var" / "amp"
    automation_script_path = install_root / "amp-automation.sh"
    nginx_path = install_root / "amp-nginx.conf"
    logrotate_path = install_root / "amp-logrotate.conf"

    assert payload["bootstrap_path"] == str(bootstrap_path.resolve())
    assert payload["export_config_path"] == str(export_path.resolve())
    assert payload["automation_script_path"] == str(automation_script_path.resolve())
    assert payload["nginx_example_path"] == str(nginx_path.resolve())
    assert payload["logrotate_config_path"] == str(logrotate_path.resolve())
    assert bootstrap_path.exists()
    assert export_path.exists()
    assert automation_script_path.exists()
    assert nginx_path.exists()
    assert logrotate_path.exists()
    assert (data_root / "state" / "amp.db").exists()
    assert 'data_root = "./var/amp"' in export_path.read_text(encoding="utf-8")


def test_uninstall_command_previews_then_removes_installed_workspace(
    tmp_path: Path,
    run_cli,
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    automation_script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"
    logrotate_path = tmp_path / "amp-logrotate.conf"
    data_root = tmp_path / "var" / "amp"

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(data_root),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--automation-script-path",
            str(automation_script_path),
            "--nginx-config-path",
            str(nginx_path),
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    preview_result = run_cli(
        ["uninstall", "--config", str(bootstrap_path), "--format", "json"]
    )
    assert preview_result.exit_code == ExitCode.SUCCESS
    preview_payload = preview_result.stdout_json()
    assert preview_payload["planned"] is True
    assert preview_payload["requires_confirmation"] is True
    assert isinstance(preview_payload["unit_names_to_deactivate"], list)
    assert "amp-logrotate.service" in preview_payload["unit_names_to_deactivate"]
    assert "amp-logrotate.timer" in preview_payload["unit_names_to_deactivate"]
    assert bootstrap_path.exists()
    assert export_path.exists()
    assert data_root.exists()

    uninstall_result = run_cli(
        [
            "uninstall",
            "--config",
            str(bootstrap_path),
            "--execute",
            "--format",
            "json",
        ]
    )
    assert uninstall_result.exit_code == ExitCode.SUCCESS
    uninstall_payload = uninstall_result.stdout_json()
    assert uninstall_payload["planned"] is False
    assert isinstance(uninstall_payload["deactivated_units"], list)
    assert not bootstrap_path.exists()
    assert not export_path.exists()
    assert not data_root.exists()
    assert not (user_systemd_dir / "amp-automation.service").exists()
    assert not (user_systemd_dir / "amp-automation.timer").exists()
    assert not (user_systemd_dir / "amp-logrotate.service").exists()
    assert not (user_systemd_dir / "amp-logrotate.timer").exists()
    assert not automation_script_path.exists()
    assert not nginx_path.exists()
    assert not logrotate_path.exists()


def test_uninstall_command_path_option_locates_installed_workspace(
    tmp_path: Path,
    run_cli,
) -> None:
    install_root = tmp_path / "workspace"
    user_systemd_dir = tmp_path / "user-systemd"
    data_root = install_root / "var" / "amp"
    bootstrap_path = install_root / "amp.bootstrap.toml"
    export_path = install_root / "amp.toml"
    automation_script_path = install_root / "amp-automation.sh"
    nginx_path = install_root / "amp-nginx.conf"
    logrotate_path = install_root / "amp-logrotate.conf"

    install_result = run_cli(
        [
            "install",
            "--path",
            str(install_root),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    preview_result = run_cli(
        ["uninstall", "--path", str(install_root), "--format", "json"]
    )
    assert preview_result.exit_code == ExitCode.SUCCESS
    preview_payload = preview_result.stdout_json()
    assert preview_payload["bootstrap_path"] == str(bootstrap_path.resolve())
    assert preview_payload["export_config_path"] == str(export_path.resolve())
    assert preview_payload["data_root"] == str(data_root.resolve())

    uninstall_result = run_cli(
        [
            "uninstall",
            "--path",
            str(install_root),
            "--execute",
            "--format",
            "json",
        ]
    )
    assert uninstall_result.exit_code == ExitCode.SUCCESS
    assert not bootstrap_path.exists()
    assert not export_path.exists()
    assert not data_root.exists()
    assert not automation_script_path.exists()
    assert not nginx_path.exists()
    assert not logrotate_path.exists()


def test_uninstall_command_precleans_publications_before_removing_data_root(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    export_path = tmp_path / "amp.toml"
    export_path.write_text(
        config_text_factory(upstream, transport="file"),
        encoding="utf-8",
    )
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    bootstrap_path.write_text(
        "\n".join(
            [
                "version = 1",
                "",
                "[bootstrap]",
                'database_path = "./var/amp/state/amp.db"',
                'seed_config_path = "./amp.toml"',
                'export_config_path = "./amp.toml"',
                "auto_export = false",
                "",
            ]
        ),
        encoding="utf-8",
    )

    assert (
        run_cli(
            [
                "mirror",
                "sync",
                "local",
                "--config",
                str(bootstrap_path),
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
                "snap-1",
                "--from-mirror",
                "local",
                "--config",
                str(bootstrap_path),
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
                str(bootstrap_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    preview_result = run_cli(
        ["uninstall", "--config", str(bootstrap_path), "--format", "json"]
    )
    assert preview_result.exit_code == ExitCode.SUCCESS
    preview_payload = preview_result.stdout_json()
    assert preview_payload["publication_names"] == ["stable"]
    assert "stable" in preview_payload["publish_entries_to_remove"]
    assert ".revisions" in preview_payload["publish_entries_to_remove"]

    uninstall_result = run_cli(
        [
            "uninstall",
            "--config",
            str(bootstrap_path),
            "--execute",
            "--format",
            "json",
        ]
    )
    assert uninstall_result.exit_code == ExitCode.SUCCESS
    uninstall_payload = uninstall_result.stdout_json()
    assert "stable" in uninstall_payload["removed_publish_entries"]
    assert ".revisions" in uninstall_payload["removed_publish_entries"]
    assert not (tmp_path / "var" / "amp").exists()


def test_main_without_command_prints_help(capsys) -> None:
    exit_code = main([])

    captured = capsys.readouterr()
    assert exit_code == ExitCode.SUCCESS
    assert "usage: amp" in captured.out
    assert "snapshot" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize(
    ("command", "expected_usage"),
    [
        (
            "revisions",
            "usage: amp publish revisions [-h] name [--config CONFIG] [--format {text,json}]",
        ),
        (
            "cleanup",
            "usage: amp publish cleanup [-h] name [--revision REVISIONS] [--config CONFIG] [--format {text,json}]",
        ),
    ],
)
def test_publish_help_keeps_name_before_options(
    command: str, expected_usage: str
) -> None:
    parser = build_parser()
    publish_parser = next(
        action.choices["publish"]
        for action in parser._actions
        if action.__class__.__name__ == "_SubParsersAction"
    )
    command_parser = next(
        action.choices[command]
        for action in publish_parser._actions
        if action.__class__.__name__ == "_SubParsersAction"
    )

    assert command_parser.format_usage().strip() == expected_usage


def test_failed_command_sends_email_alert(tmp_path: Path, run_cli, monkeypatch) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[alerts.email]
enabled = true
host = "smtp.example.com"
port = 587
from_address = "amp@example.com"
to_addresses = ["ops@example.com", "repo@example.com"]
username = "amp-alerts"
password = "smtp-secret"
starttls = true
subject = "AMP error report"
""",
        encoding="utf-8",
    )

    sessions: list[FakeSMTP] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, *, timeout: int) -> None:
            self.host = host
            self.port = port
            self.timeout = timeout
            self.started_tls = False
            self.login_args: tuple[str, str] | None = None
            self.messages = []
            sessions.append(self)

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

        def starttls(self) -> None:
            self.started_tls = True

        def login(self, username: str, password: str) -> None:
            self.login_args = (username, password)

        def send_message(self, message) -> None:
            self.messages.append(message)

    monkeypatch.setattr("amp.alerts.smtplib.SMTP", FakeSMTP)

    result = run_cli(
        ["mirror", "show", "missing", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.VALIDATION_ERROR
    assert result.stderr_json()["error"] == "validation_error"
    assert len(sessions) == 1
    assert sessions[0].host == "smtp.example.com"
    assert sessions[0].port == 587
    assert sessions[0].timeout == 10
    assert sessions[0].started_tls is True
    assert sessions[0].login_args == ("amp-alerts", "smtp-secret")
    assert len(sessions[0].messages) == 1
    assert (
        sessions[0].messages[0]["Subject"]
        == "AMP error report: amp mirror show missing ..."
    )
    assert sessions[0].messages[0]["From"] == "amp@example.com"
    assert sessions[0].messages[0]["To"] == "ops@example.com, repo@example.com"
    body = sessions[0].messages[0].get_content()
    assert "mirror show missing" in body
    assert "unknown mirror 'missing'" in body


def test_failed_command_preserves_json_when_email_alert_send_fails(
    tmp_path: Path, run_cli, monkeypatch
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[alerts.email]
enabled = true
host = "smtp.example.com"
port = 587
from_address = "amp@example.com"
to_addresses = ["ops@example.com"]
starttls = true
subject = "AMP error report"
""",
        encoding="utf-8",
    )

    class FailingSMTP:
        def __init__(self, host: str, port: int, *, timeout: int) -> None:
            del host, port, timeout

        def __enter__(self) -> FailingSMTP:
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            return None

        def starttls(self) -> None:
            return None

        def send_message(self, message) -> None:
            del message
            raise OSError("smtp down")

    monkeypatch.setattr("amp.alerts.smtplib.SMTP", FailingSMTP)

    result = run_cli(
        ["mirror", "show", "missing", "--config", str(config_path), "--format", "json"]
    )

    assert result.exit_code == ExitCode.VALIDATION_ERROR
    payload = result.stderr_json()
    assert payload["error"] == "validation_error"
    assert payload["alert_error"] == "failed to send email alert: smtp down"


def test_mirror_edit_replaces_sources(tmp_path: Path, run_cli) -> None:
    """mirror edit --source-url replaces all configured sources."""
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    edit_result = run_cli(
        [
            "mirror",
            "edit",
            "local",
            "--source-url",
            str(tmp_path / "primary"),
            "--source-url",
            str(tmp_path / "secondary"),
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert edit_result.exit_code == ExitCode.SUCCESS
    payload = edit_result.stdout_json()
    assert payload["sources"] == [
        {"url": str(tmp_path / "primary")},
        {"url": str(tmp_path / "secondary")},
    ]
    config_text = config_path.read_text(encoding="utf-8")
    assert str(tmp_path / "primary") in config_text
    assert str(tmp_path / "secondary") in config_text
    assert str(tmp_path / "upstream") not in config_text


def test_mirror_edit_updates_and_clears_leader_url(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    primary = str(tmp_path / "primary")
    secondary = str(tmp_path / "secondary")
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            primary,
            "--source-url",
            secondary,
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    set_result = run_cli(
        [
            "mirror",
            "edit",
            "local",
            "--leader-url",
            secondary,
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert set_result.exit_code == ExitCode.SUCCESS
    assert set_result.stdout_json()["leader_url"] == secondary

    clear_result = run_cli(
        [
            "mirror",
            "edit",
            "local",
            "--clear-leader-url",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )
    assert clear_result.exit_code == ExitCode.SUCCESS
    assert clear_result.stdout_json()["leader_url"] is None


def test_mirror_edit_clear_sources_rejected_when_no_sources_remain(
    tmp_path: Path, run_cli
) -> None:
    """mirror edit --clear-sources is rejected when it would leave a mirror with no sources."""
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    edit_result = run_cli(
        [
            "mirror",
            "edit",
            "local",
            "--clear-sources",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert edit_result.exit_code == ExitCode.VALIDATION_ERROR
    payload = edit_result.stderr_json()
    assert payload["error"] == "validation_error"
    assert any(
        issue["path"] == "mirrors.local.sources"
        and "at least one source" in issue["message"]
        for issue in payload["issues"]
    )


def test_mirror_sync_status_live_includes_dispatcher_status(
    tmp_path: Path, run_cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    dispatcher_status = {
        "status": "running",
        "phase": "downloading",
        "workers": {"active": 1, "idle": 1, "limit": 2},
        "queue": {
            "total_files": 10,
            "total_bytes": 1024,
            "completed_files": 4,
            "completed_bytes": 512,
            "active_files": 1,
            "active_downloaded_bytes": 128,
            "active_bytes": 256,
            "active_remaining_bytes": 256,
            "pending_files": 5,
            "pending_bytes": 256,
            "remaining_files": 6,
            "remaining_bytes": 512,
        },
        "peers": [
            {
                "peer_name": "primary",
                "source_url": str(tmp_path / "upstream"),
                "active_transfers": 1,
                "active_expected_bytes": 256,
                "active_downloaded_bytes": 128,
                "inflight_bytes": 256,
                "completed_files": 4,
                "active_downloads": [
                    {
                        "suite": "bookworm",
                        "category": "binary",
                        "artifact_relative_path": "pool/main/h/hello.deb",
                        "expected_size": 256,
                        "downloaded_bytes": 128,
                        "started_at": "2026-06-16T00:00:00Z",
                    }
                ],
            }
        ],
        "suites": [{"suite": "bookworm", "peers": ["primary"]}],
    }
    monkeypatch.setattr(
        "amp.cli.load_dispatcher_status",
        lambda config, mirror_name: (
            dispatcher_status if mirror_name == "local" else None
        ),
    )

    result = run_cli(
        [
            "mirror",
            "sync-status",
            "local",
            "--live",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    assert result.exit_code == ExitCode.SUCCESS
    payload = result.stdout_json()
    assert payload["name"] == "local"
    assert payload["dispatcher_status"] == dispatcher_status


def test_mirror_sync_status_live_text_is_compact(
    tmp_path: Path, run_cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    dispatcher_status = {
        "status": "running",
        "phase": "downloading",
        "workers": {"active": 2, "idle": 2, "limit": 4},
        "queue": {
            "total_files": 12,
            "total_bytes": 4096,
            "completed_files": 5,
            "completed_bytes": 1536,
            "active_files": 2,
            "active_downloaded_bytes": 512,
            "active_bytes": 1024,
            "active_remaining_bytes": 1024,
            "pending_files": 5,
            "pending_bytes": 1536,
            "remaining_files": 7,
            "remaining_bytes": 2560,
        },
        "peers": [
            {
                "peer_name": "primary",
                "source_url": str(tmp_path / "upstream-a"),
                "active_transfers": 1,
                "active_expected_bytes": 1024,
                "active_downloaded_bytes": 512,
                "inflight_bytes": 512,
                "completed_files": 3,
                "active_downloads": [
                    {
                        "suite": "bookworm",
                        "category": "binary",
                        "artifact_relative_path": "pool/main/p/pkg-a.deb",
                        "expected_size": 1024,
                        "downloaded_bytes": 512,
                        "started_at": "2026-06-16T00:00:00Z",
                    }
                ],
            },
            {
                "peer_name": "secondary",
                "source_url": str(tmp_path / "upstream-b"),
                "active_transfers": 1,
                "active_expected_bytes": 1024,
                "active_downloaded_bytes": 0,
                "inflight_bytes": 1024,
                "completed_files": 2,
                "active_downloads": [
                    {
                        "suite": "bookworm",
                        "category": "binary",
                        "artifact_relative_path": "pool/main/p/pkg-b.deb",
                        "expected_size": 1024,
                        "downloaded_bytes": 0,
                        "started_at": "2026-06-16T00:00:00Z",
                    }
                ],
            },
        ],
        "suites": [{"suite": "bookworm", "peers": ["primary", "secondary"]}],
    }
    monkeypatch.setattr(
        "amp.cli.load_dispatcher_status",
        lambda config, mirror_name: (
            dispatcher_status if mirror_name == "local" else None
        ),
    )

    result = run_cli(
        [
            "mirror",
            "sync-status",
            "local",
            "--live",
            "--config",
            str(config_path),
            "--format",
            "text",
        ]
    )

    assert result.exit_code == ExitCode.SUCCESS
    lines = [line for line in result.stdout.strip().splitlines() if line]
    assert len(lines) == 2
    assert "files 5/12 done, 2 active, 7 left" in lines[0]
    assert "bytes 1.5 KiB/4.0 KiB, 2.5 KiB left" in lines[0]
    assert "peers primary 1/512 B left, secondary 1/1.0 KiB left" in lines[1]
    assert "active primary:pool/main/p/pkg-a.deb 512 B left" in lines[1]
    assert "dispatcher_status:" not in result.stdout


def test_mirror_sync_status_live_text_verbose_lists_all_active_entries(
    tmp_path: Path, run_cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    dispatcher_status = {
        "status": "running",
        "phase": "downloading",
        "workers": {"active": 3, "idle": 1, "limit": 4},
        "queue": {
            "total_files": 12,
            "total_bytes": 4096,
            "completed_files": 5,
            "completed_bytes": 1536,
            "active_files": 3,
            "active_downloaded_bytes": 768,
            "active_bytes": 1024,
            "active_remaining_bytes": 1024,
            "pending_files": 4,
            "pending_bytes": 1536,
            "remaining_files": 7,
            "remaining_bytes": 2560,
        },
        "peers": [
            {
                "peer_name": "primary[0]",
                "source_url": str(tmp_path / "upstream-a"),
                "active_transfers": 2,
                "active_expected_bytes": 1536,
                "active_downloaded_bytes": 768,
                "inflight_bytes": 768,
                "completed_files": 3,
                "active_downloads": [
                    {
                        "suite": "bookworm",
                        "category": "binary",
                        "artifact_relative_path": "pool/main/p/pkg-a.deb",
                        "expected_size": 1024,
                        "downloaded_bytes": 512,
                        "started_at": "2026-06-16T00:00:00Z",
                    },
                    {
                        "suite": "bookworm",
                        "category": "binary",
                        "artifact_relative_path": "pool/main/p/pkg-b.deb",
                        "expected_size": 512,
                        "downloaded_bytes": 256,
                        "started_at": "2026-06-16T00:00:00Z",
                    },
                ],
            },
            {
                "peer_name": "primary[1]",
                "source_url": str(tmp_path / "upstream-b"),
                "active_transfers": 1,
                "active_expected_bytes": 256,
                "active_downloaded_bytes": 0,
                "inflight_bytes": 256,
                "completed_files": 2,
                "active_downloads": [
                    {
                        "suite": "bookworm",
                        "category": "binary",
                        "artifact_relative_path": "pool/main/p/pkg-c.deb",
                        "expected_size": 256,
                        "downloaded_bytes": 0,
                        "started_at": "2026-06-16T00:00:00Z",
                    }
                ],
            },
        ],
        "suites": [{"suite": "bookworm", "peers": ["primary[0]", "primary[1]"]}],
    }
    monkeypatch.setattr(
        "amp.cli.load_dispatcher_status",
        lambda config, mirror_name: (
            dispatcher_status if mirror_name == "local" else None
        ),
    )

    result = run_cli(
        [
            "mirror",
            "sync-status",
            "local",
            "--live",
            "--verbose",
            "--config",
            str(config_path),
            "--format",
            "text",
        ]
    )

    assert result.exit_code == ExitCode.SUCCESS
    assert "  peers:" in result.stdout
    assert "    - primary[0] | active=2 | left=768 B | completed=3" in result.stdout
    assert "    - primary[1] | active=1 | left=256 B | completed=2" in result.stdout
    assert "  active:" in result.stdout
    assert (
        "    - primary[0] | pool/main/p/pkg-a.deb | downloaded=512 B | left=512 B"
        in result.stdout
    )
    assert (
        "    - primary[0] | pool/main/p/pkg-b.deb | downloaded=256 B | left=256 B"
        in result.stdout
    )
    assert (
        "    - primary[1] | pool/main/p/pkg-c.deb | downloaded=0 B | left=256 B"
        in result.stdout
    )
    assert "+1 more" not in result.stdout


def test_mirror_sync_status_payload_readonly_mode_skips_reconcile_writes(
    tmp_path: Path, run_cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"

    run_cli(["init", "--config", str(config_path), "--format", "json"])
    run_cli(
        [
            "mirror",
            "create",
            "local",
            "--source-url",
            str(tmp_path / "upstream"),
            "--suite",
            "bookworm",
            "--component",
            "main",
            "--architecture",
            "amd64",
            "--transport",
            "file",
            "--ignore-signatures",
            "--config",
            str(config_path),
            "--format",
            "json",
        ]
    )

    config = load_bootstrapped_config(config_path.resolve())
    monkeypatch.setattr(
        "amp.cli.sync_mirrors",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("sync_mirrors should not be called")
        ),
    )

    payload = cli_module._build_mirror_sync_status_payload(
        config,
        name="local",
        include_dispatcher_status=False,
        reconcile_config=False,
    )

    assert payload["name"] == "local"


def test_mirror_sync_status_watch_uses_existing_config_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_existing_config(config_path.resolve())

    monkeypatch.setattr(
        "amp.cli.load_bootstrapped_config",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("load_bootstrapped_config should not be used for live watch")
        ),
    )
    monkeypatch.setattr(
        "amp.cli.load_existing_config", lambda *_args, **_kwargs: config
    )
    monkeypatch.setattr(
        "amp.cli._build_mirror_sync_status_payload",
        lambda *_args, **_kwargs: {
            "name": "local",
            "dispatcher_status": {
                "status": "completed",
                "phase": "completed",
                "workers": {"active": 0, "idle": 0, "limit": 0},
                "queue": {
                    "total_files": 0,
                    "total_bytes": 0,
                    "completed_files": 0,
                    "completed_bytes": 0,
                    "active_files": 0,
                    "active_downloaded_bytes": 0,
                    "active_bytes": 0,
                    "active_remaining_bytes": 0,
                    "pending_files": 0,
                    "pending_bytes": 0,
                    "remaining_files": 0,
                    "remaining_bytes": 0,
                },
                "peers": [],
            },
        },
    )
    monkeypatch.setattr("amp.cli.time.sleep", lambda *_args, **_kwargs: None)

    stdout = StringIO()
    stderr = StringIO()
    exit_code = main(
        [
            "mirror",
            "sync-status",
            "local",
            "--live",
            "--watch",
            "--interval",
            "1",
            "--config",
            str(config_path),
            "--format",
            "text",
        ],
        stdout=stdout,
        stderr=stderr,
    )

    assert exit_code == ExitCode.SUCCESS


def test_mirror_sync_status_watch_waits_for_next_selected_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    config = load_existing_config(config_path.resolve())

    def dispatcher_status(*, status: str, phase: str) -> dict[str, object]:
        return {
            "status": status,
            "phase": phase,
            "workers": {
                "active": 1 if status == "running" else 0,
                "idle": 0,
                "limit": 1,
            },
            "queue": {
                "total_files": 1,
                "total_bytes": 1024,
                "completed_files": 1 if status == "completed" else 0,
                "completed_bytes": 1024 if status == "completed" else 0,
                "active_files": 1 if status == "running" else 0,
                "active_downloaded_bytes": 0,
                "active_bytes": 1024 if status == "running" else 0,
                "active_remaining_bytes": 1024 if status == "running" else 0,
                "pending_files": 0,
                "pending_bytes": 0,
                "remaining_files": 0 if status == "completed" else 1,
                "remaining_bytes": 0 if status == "completed" else 1024,
            },
            "peers": [],
        }

    payloads = iter(
        (
            {
                "mirrors": [
                    {
                        "name": "debian-main-trixie",
                        "last_sync_status": "never",
                        "dispatcher_status": dispatcher_status(
                            status="running", phase="downloading"
                        ),
                    },
                    {"name": "debian-updates-trixie", "last_sync_status": "never"},
                ]
            },
            {
                "mirrors": [
                    {
                        "name": "debian-main-trixie",
                        "last_sync_status": "never",
                        "dispatcher_status": dispatcher_status(
                            status="completed", phase="completed"
                        ),
                    },
                    {"name": "debian-updates-trixie", "last_sync_status": "never"},
                ]
            },
            {
                "mirrors": [
                    {
                        "name": "debian-main-trixie",
                        "last_sync_status": "success",
                        "dispatcher_status": dispatcher_status(
                            status="completed", phase="completed"
                        ),
                    },
                    {
                        "name": "debian-updates-trixie",
                        "last_sync_status": "never",
                        "dispatcher_status": dispatcher_status(
                            status="running", phase="downloading"
                        ),
                    },
                ]
            },
            {
                "mirrors": [
                    {
                        "name": "debian-main-trixie",
                        "last_sync_status": "success",
                        "dispatcher_status": dispatcher_status(
                            status="completed", phase="completed"
                        ),
                    },
                    {
                        "name": "debian-updates-trixie",
                        "last_sync_status": "success",
                        "dispatcher_status": dispatcher_status(
                            status="completed", phase="completed"
                        ),
                    },
                ]
            },
            {
                "mirrors": [
                    {
                        "name": "debian-main-trixie",
                        "last_sync_status": "success",
                        "dispatcher_status": dispatcher_status(
                            status="completed", phase="completed"
                        ),
                    },
                    {
                        "name": "debian-updates-trixie",
                        "last_sync_status": "success",
                        "dispatcher_status": dispatcher_status(
                            status="completed", phase="completed"
                        ),
                    },
                ]
            },
        )
    )

    monkeypatch.setattr(
        "amp.cli.load_existing_config", lambda *_args, **_kwargs: config
    )
    monkeypatch.setattr(
        "amp.cli.load_bootstrapped_config",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("load_bootstrapped_config should not be used for live watch")
        ),
    )
    monkeypatch.setattr(
        "amp.cli._build_mirror_sync_status_payload",
        lambda *_args, **_kwargs: next(payloads),
    )
    monkeypatch.setattr("amp.cli.time.sleep", lambda *_args, **_kwargs: None)

    stdout = StringIO()
    stderr = StringIO()
    exit_code = main(
        [
            "mirror",
            "sync-status",
            "debian",
            "--live",
            "--watch",
            "--interval",
            "1",
            "--config",
            str(config_path),
            "--format",
            "text",
        ],
        stdout=stdout,
        stderr=stderr,
    )

    assert exit_code == ExitCode.SUCCESS
    assert (
        "debian-updates-trixie | sync=never dispatcher=running/downloading"
        in stdout.getvalue()
    )
