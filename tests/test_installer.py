from __future__ import annotations

import shutil
from io import StringIO
from pathlib import Path

import pytest

from amp.config import render_starter_config
from amp.errors import ConfigValidationError
from amp.installer import (
    InstallOptions,
    UninstallOptions,
    collect_install_options,
    run_installer,
    run_uninstall,
)
from amp.runtime import load_existing_config


def test_run_installer_writes_user_scoped_assets_when_api_is_enabled(
    tmp_path: Path,
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"
    data_root = tmp_path / "var" / "amp"

    payload = run_installer(
        InstallOptions(
            bootstrap_path=bootstrap_path,
            export_config_path=export_path,
            data_root=data_root,
            enable_api=True,
            api_host="127.0.0.1",
            api_port=9090,
            user_systemd_dir=user_systemd_dir,
            automation_script_path=script_path,
            automation_timer_frequency="daily",
            automation_timer_time="03:15:00",
            automation_timer_on_calendar=None,
            nginx_config_path=nginx_path,
            nginx_server_name="repo.example.com",
            nginx_protocol="both",
        )
    )

    api_service_path = user_systemd_dir / "amp-api.service"
    automation_service_path = user_systemd_dir / "amp-automation.service"
    automation_timer_path = user_systemd_dir / "amp-automation.timer"
    logrotate_service_path = user_systemd_dir / "amp-logrotate.service"
    logrotate_timer_path = user_systemd_dir / "amp-logrotate.timer"
    logrotate_config_path = tmp_path / "amp-logrotate.conf"
    logrotate_state_path = data_root / "state" / "amp-logrotate.state"

    assert bootstrap_path.exists()
    assert export_path.exists()
    assert "[backup]\nretention_count = 3" in export_path.read_text(encoding="utf-8")
    assert api_service_path.exists()
    assert automation_service_path.exists()
    assert automation_timer_path.exists()
    assert logrotate_service_path.exists()
    assert logrotate_timer_path.exists()
    assert logrotate_config_path.exists()
    assert script_path.exists()
    assert nginx_path.exists()
    assert Path(payload["database_path"]).exists()
    assert payload["api_enabled"] is True
    assert payload["api_service_unit_path"] == str(api_service_path)
    assert payload["logrotate_service_unit_path"] == str(logrotate_service_path)
    assert payload["logrotate_timer_unit_path"] == str(logrotate_timer_path)
    assert payload["logrotate_config_path"] == str(logrotate_config_path)
    api_service_text = api_service_path.read_text(encoding="utf-8")
    amp_executable = shutil.which("amp")
    assert amp_executable is not None
    assert f"ExecStart={Path(amp_executable).resolve()} api serve --config" in api_service_text
    assert str(bootstrap_path) in api_service_text
    assert "OnCalendar=*-*-* 03:15:00" in automation_timer_path.read_text(
        encoding="utf-8"
    )
    logrotate_service_text = logrotate_service_path.read_text(encoding="utf-8")
    logrotate_executable = shutil.which("logrotate")
    expected_logrotate_command = (
        str(Path(logrotate_executable).resolve())
        if logrotate_executable is not None
        else "/usr/bin/env logrotate"
    )
    assert (
        f"ExecStart={expected_logrotate_command} -s {logrotate_state_path} {logrotate_config_path}"
        in logrotate_service_text
    )
    logrotate_timer_text = logrotate_timer_path.read_text(encoding="utf-8")
    assert "OnCalendar=daily" in logrotate_timer_text
    assert "Unit=amp-logrotate.service" in logrotate_timer_text
    logrotate_config_text = logrotate_config_path.read_text(encoding="utf-8")
    assert f"{data_root / 'logs' / 'amp.log'} {{" in logrotate_config_text
    assert "rotate 14" in logrotate_config_text
    assert "copytruncate" in logrotate_config_text
    assert "dateext" in logrotate_config_text
    script_text = script_path.read_text(encoding="utf-8")
    assert "AMP automation script placeholder" in script_text
    assert f'AMP_BIN="${{AMP_BIN:-{Path(amp_executable).resolve()}}}"' in script_text
    assert 'OLD_SNAPSHOT="${OLD_SNAPSHOT:-}"' in script_text
    assert f'AMP_CONFIG_DIR="${{AMP_CONFIG_DIR:-{bootstrap_path.parent.resolve()}}}"' in script_text
    assert f'AMP_CONFIG_NAME="${{AMP_CONFIG_NAME:-{bootstrap_path.name}}}"' in script_text
    assert 'AMP_CONFIG="${AMP_CONFIG:-${AMP_CONFIG_DIR}/${AMP_CONFIG_NAME}}"' in script_text
    assert '"$AMP_BIN" mirror update debian' in script_text
    assert '"$AMP_BIN" publish cleanup debian --config "$AMP_CONFIG"' in script_text
    assert '"$AMP_BIN" snapshot drop "$OLD_SNAPSHOT" --config "$AMP_CONFIG"' in script_text
    assert '"$AMP_BIN" verify --config "$AMP_CONFIG" --progress' in script_text
    assert '"$AMP_BIN" db cleanup --config "$AMP_CONFIG" --progress' in script_text
    assert '"$AMP_BIN" db cleanup --config "$AMP_CONFIG" --scan-orphans --progress --verbose' in script_text
    assert script_path.stat().st_mode & 0o111
    nginx_text = nginx_path.read_text(encoding="utf-8")
    assert "listen 80;" in nginx_text
    assert "listen 443 ssl;" in nginx_text
    assert "http2 on;" in nginx_text
    assert "listen 443 ssl http2;" not in nginx_text
    assert "ssl_certificate /etc/letsencrypt/live/repo.example.com/fullchain.pem;" in nginx_text
    assert "location /debian {" in nginx_text
    assert "location /keys {" in nginx_text
    assert "location / {" not in nginx_text
    assert f"root {data_root / 'publish'};" in nginx_text
    assert "return 403;" in nginx_text
    assert "proxy_pass http://127.0.0.1:9090;" in nginx_text

    config = load_existing_config(bootstrap_path)
    assert config.api.enabled is True
    assert config.api.host == "127.0.0.1"
    assert config.api.port == 9090
    assert config.deployment.user_systemd_dir == user_systemd_dir.resolve()
    assert config.deployment.logrotate_config_path == logrotate_config_path.resolve()
    assert config.deployment.automation_script_path == script_path.resolve()


def test_run_installer_renders_setup_derived_paths_for_custom_layouts(tmp_path: Path) -> None:
    config_root = tmp_path / "config"
    bootstrap_path = config_root / "amp.bootstrap.toml"
    export_path = config_root / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    script_path = tmp_path / "ops" / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "ops" / "nginx" / "amp-nginx.conf"
    data_root = tmp_path / "runtime" / "amp-data"
    expected_db_path = (data_root / "state" / "amp.db").resolve()
    expected_log_file = (data_root / "logs" / "amp.log").resolve()
    expected_logrotate_config = (config_root / "amp-logrotate.conf").resolve()

    run_installer(
        InstallOptions(
            bootstrap_path=bootstrap_path,
            export_config_path=export_path,
            data_root=data_root,
            enable_api=False,
            api_host="127.0.0.1",
            api_port=8081,
            user_systemd_dir=user_systemd_dir,
            automation_script_path=script_path,
            automation_timer_frequency="daily",
            automation_timer_time="03:00:00",
            automation_timer_on_calendar=None,
            nginx_config_path=nginx_path,
            nginx_server_name="repo.example.com",
            nginx_protocol="https",
        )
    )

    export_text = export_path.read_text(encoding="utf-8")
    assert f'database_path = "{expected_db_path}"' in export_text
    assert f'file_path = "{expected_log_file}"' in export_text
    assert 'logrotate_config_path = "./amp-logrotate.conf"' in export_text
    assert f'automation_script_path = "{script_path.resolve()}"' in export_text
    assert f'nginx_example_path = "{nginx_path.resolve()}"' in export_text

    script_text = script_path.read_text(encoding="utf-8")
    assert f'AMP_CONFIG_DIR="${{AMP_CONFIG_DIR:-{config_root.resolve()}}}"' in script_text
    assert f'AMP_CONFIG_NAME="${{AMP_CONFIG_NAME:-{bootstrap_path.name}}}"' in script_text
    assert f'AMP_DATA_ROOT="${{AMP_DATA_ROOT:-{data_root.resolve()}}}"' in script_text
    assert f'AMP_DB_PATH="${{AMP_DB_PATH:-{expected_db_path}}}"' in script_text
    assert f'AMP_LOG_FILE="${{AMP_LOG_FILE:-{expected_log_file}}}"' in script_text

    config = load_existing_config(bootstrap_path)
    assert config.logging.file_path == expected_log_file
    assert config.deployment.logrotate_config_path == expected_logrotate_config
    assert expected_logrotate_config.exists()
    assert "rotate 14" in expected_logrotate_config.read_text(encoding="utf-8")


@pytest.mark.parametrize("has_logrotate", [False, True])
def test_run_installer_skips_api_service_when_api_is_disabled(
    tmp_path: Path, monkeypatch, has_logrotate: bool
) -> None:
    which = shutil.which
    logrotate_path = str(tmp_path / "logrotate") if has_logrotate else None
    monkeypatch.setattr(shutil, "which", lambda name: logrotate_path if name == "logrotate" else which(name))
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"
    data_root = tmp_path / "var" / "amp"

    payload = run_installer(
        InstallOptions(
            bootstrap_path=bootstrap_path,
            export_config_path=export_path,
            data_root=data_root,
            enable_api=False,
            api_host="127.0.0.1",
            api_port=8081,
            user_systemd_dir=user_systemd_dir,
            automation_script_path=script_path,
            automation_timer_frequency="daily",
            automation_timer_time="03:00:00",
            automation_timer_on_calendar=None,
            nginx_config_path=nginx_path,
            nginx_server_name="repo.example.com",
            nginx_protocol="http",
        )
    )

    assert payload["api_enabled"] is False
    assert payload["api_service_unit_path"] is None
    assert not (user_systemd_dir / "amp-api.service").exists()
    assert (user_systemd_dir / "amp-automation.service").exists()
    assert (user_systemd_dir / "amp-automation.timer").exists()
    assert (user_systemd_dir / "amp-logrotate.service").exists()
    assert (user_systemd_dir / "amp-logrotate.timer").exists()
    assert (tmp_path / "amp-logrotate.conf").exists()
    unit = (user_systemd_dir / "amp-logrotate.service").read_text(encoding="utf-8")
    if logrotate_path:
        assert f"ExecStart={logrotate_path} " in unit
        assert "notices" not in payload
    else:
        assert "ExecStart=/usr/bin/env logrotate " in unit
        assert "Install it before enabling" in payload["notices"][0]
    assert script_path.exists()
    nginx_text = nginx_path.read_text(encoding="utf-8")
    assert "listen 80;" in nginx_text
    assert "listen 443 ssl;" not in nginx_text
    assert "http2 on;" not in nginx_text
    assert "location /api/" not in nginx_text
    assert "location /debian {" in nginx_text
    assert "location /keys {" in nginx_text
    assert "location / {" not in nginx_text
    assert f"root {data_root / 'publish'};" in nginx_text


def test_run_installer_rejects_artifact_path_collisions(tmp_path: Path) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"

    with pytest.raises(ConfigValidationError):
        run_installer(
            InstallOptions(
                bootstrap_path=bootstrap_path,
                export_config_path=export_path,
                data_root=tmp_path / "var" / "amp",
                enable_api=False,
                api_host="127.0.0.1",
                api_port=8081,
                user_systemd_dir=tmp_path / "user-systemd",
                automation_script_path=tmp_path / "scripts" / "amp-automation.sh",
                automation_timer_frequency="daily",
                automation_timer_time="03:00:00",
                automation_timer_on_calendar=None,
                nginx_config_path=bootstrap_path,
                nginx_server_name="repo.example.com",
                nginx_protocol="https",
            )
        )


def test_collect_install_options_prompts_for_config_and_data_paths_before_filenames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_root = tmp_path / "workspace"
    responses = iter([str(config_root), *[""] * 11])
    prompts: list[str] = []
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: prompts.append(prompt) or next(responses),
    )

    options = collect_install_options(
        install_path=None,
        bootstrap_path=None,
        export_config_path=None,
        data_root=None,
        enable_api=None,
        api_host=None,
        api_port=None,
        user_systemd_dir=None,
        automation_script_path=None,
        automation_timer_frequency=None,
        automation_timer_time=None,
        automation_timer_on_calendar=None,
        nginx_config_path=None,
        nginx_server_name=None,
        nginx_protocol=None,
        interactive=True,
        input_stream=StringIO(),
        output_stream=StringIO(),
    )

    assert prompts[0].startswith("Config path [")
    assert prompts[1].startswith("AMP data root path [")
    assert prompts[2] == "Bootstrap config filename [amp.bootstrap.toml]: "
    assert prompts[3] == "Seed/export config filename [amp.toml]: "
    assert not any("Bootstrap config path" in prompt for prompt in prompts)
    assert options.bootstrap_path == (config_root / "amp.bootstrap.toml").resolve()
    assert options.export_config_path == (config_root / "amp.toml").resolve()
    assert options.data_root == (config_root / "var" / "amp").resolve()
    assert options.automation_script_path == (config_root / "amp-automation.sh").resolve()
    assert options.nginx_config_path == (config_root / "amp-nginx.conf").resolve()


def test_run_uninstall_removes_paired_bootstrap_when_started_from_export_config(
    tmp_path: Path,
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"

    run_installer(
        InstallOptions(
            bootstrap_path=bootstrap_path,
            export_config_path=export_path,
            data_root=tmp_path / "var" / "amp",
            enable_api=False,
            api_host="127.0.0.1",
            api_port=8081,
            user_systemd_dir=user_systemd_dir,
            automation_script_path=script_path,
            automation_timer_frequency="daily",
            automation_timer_time="03:00:00",
            automation_timer_on_calendar=None,
            nginx_config_path=nginx_path,
            nginx_server_name="repo.example.com",
            nginx_protocol="https",
        )
    )

    payload = run_uninstall(
        UninstallOptions(config_path=export_path, execute=True)
    )

    assert payload["planned"] is False
    assert not bootstrap_path.exists()
    assert not export_path.exists()


def test_run_uninstall_rejects_directory_targets_that_contain_config(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            'data_root = "./var/amp"',
            'data_root = "."',
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigValidationError):
        run_uninstall(UninstallOptions(config_path=config_path, execute=False))


def test_run_uninstall_includes_unit_deactivation_fields(tmp_path: Path) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"

    run_installer(
        InstallOptions(
            bootstrap_path=bootstrap_path,
            export_config_path=export_path,
            data_root=tmp_path / "var" / "amp",
            enable_api=False,
            api_host="127.0.0.1",
            api_port=8081,
            user_systemd_dir=user_systemd_dir,
            automation_script_path=script_path,
            automation_timer_frequency="daily",
            automation_timer_time="03:00:00",
            automation_timer_on_calendar=None,
            nginx_config_path=nginx_path,
            nginx_server_name="repo.example.com",
            nginx_protocol="http",
        )
    )

    preview_payload = run_uninstall(UninstallOptions(config_path=bootstrap_path, execute=False))
    assert "unit_names_to_deactivate" in preview_payload
    unit_names = preview_payload["unit_names_to_deactivate"]
    assert isinstance(unit_names, list)
    assert "amp-automation.service" in unit_names
    assert "amp-automation.timer" in unit_names
    assert "amp-logrotate.service" in unit_names
    assert "amp-logrotate.timer" in unit_names

    execute_payload = run_uninstall(UninstallOptions(config_path=bootstrap_path, execute=True))
    assert "deactivated_units" in execute_payload
    assert isinstance(execute_payload["deactivated_units"], list)
    assert not (user_systemd_dir / "amp-automation.service").exists()
    assert not (user_systemd_dir / "amp-automation.timer").exists()
    assert not (user_systemd_dir / "amp-logrotate.service").exists()
    assert not (user_systemd_dir / "amp-logrotate.timer").exists()
    assert not (tmp_path / "amp-logrotate.conf").exists()
