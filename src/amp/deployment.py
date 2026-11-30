from __future__ import annotations

import getpass
import os
import shlex
import shutil
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from tomlkit import table
from tomlkit.items import Table
from tomlkit.toml_document import TOMLDocument

from .config import AppConfig, config_to_dict
from .config_store import (
    import_effective_config,
    load_bootstrap_settings,
    load_effective_config,
    mutate_effective_config,
)
from .errors import (
    ConfigValidationError,
    TransientOperationError,
    UsageError,
    ValidationIssue,
)
from .exit_codes import ExitCode
from .storage import (
    SQLiteLockManager,
    apply_migrations,
    connect_database,
    finish_operation,
    record_event,
    record_operation_start,
)

UNSET = object()


@dataclass(frozen=True)
class DeploymentMutation:
    api_enabled: object = UNSET
    api_host: object = UNSET
    api_port: object = UNSET
    user_systemd_dir: object = UNSET
    api_service_name: object = UNSET
    automation_service_name: object = UNSET
    automation_timer_name: object = UNSET
    automation_timer_frequency: object = UNSET
    automation_timer_time: object = UNSET
    automation_timer_on_calendar: object = UNSET
    automation_timer_persistent: object = UNSET
    logrotate_service_name: object = UNSET
    logrotate_timer_name: object = UNSET
    logrotate_timer_on_calendar: object = UNSET
    logrotate_timer_persistent: object = UNSET
    logrotate_config_path: object = UNSET
    logrotate_retention_days: object = UNSET
    automation_script_path: object = UNSET
    nginx_example_path: object = UNSET
    nginx_server_name: object = UNSET
    nginx_protocol: object = UNSET


def deployment_payload(
    config: AppConfig,
    *,
    config_path: Path,
) -> dict[str, object]:
    full_payload = config_to_dict(config, redact=False)
    return {
        "config_path": str(config_path.resolve()),
        "api": full_payload["api"],
        "deployment": full_payload["deployment"],
        "rendered_artifacts": render_deployment_artifacts(
            config,
            config_path=config_path,
        ),
        "next_steps": deployment_next_steps(config),
    }


def render_deployment_artifacts(
    config: AppConfig,
    *,
    config_path: Path,
) -> dict[str, dict[str, str] | None]:
    resolved_config_path = config_path.resolve()
    working_directory = resolved_config_path.parent
    artifacts: dict[str, dict[str, str] | None] = {
        "api_service": None,
        "automation_service": {
            "path": str(config.deployment.automation_service_unit_path),
            "content": render_automation_service_unit(
                config_path=resolved_config_path,
                script_path=config.deployment.automation_script_path,
                working_directory=working_directory,
            ),
        },
        "automation_timer": {
            "path": str(config.deployment.automation_timer_unit_path),
            "content": render_automation_timer_unit(
                service_name=config.deployment.automation_service_name,
                on_calendar=config.deployment.automation_timer_on_calendar,
                persistent=config.deployment.automation_timer_persistent,
            ),
        },
        "logrotate_service": {
            "path": str(config.deployment.logrotate_service_unit_path),
            "content": render_logrotate_service_unit(
                logrotate_config_path=config.deployment.logrotate_config_path,
                state_path=logrotate_state_path(config),
                working_directory=working_directory,
            ),
        },
        "logrotate_timer": {
            "path": str(config.deployment.logrotate_timer_unit_path),
            "content": render_logrotate_timer_unit(
                service_name=config.deployment.logrotate_service_name,
                on_calendar=config.deployment.logrotate_timer_on_calendar,
                persistent=config.deployment.logrotate_timer_persistent,
            ),
        },
        "logrotate_config": {
            "path": str(config.deployment.logrotate_config_path),
            "content": render_logrotate_config(
                log_file_path=_deployment_log_file_path(config),
                retention_days=config.deployment.logrotate_retention_days,
            ),
        },
        "automation_script": {
            "path": str(config.deployment.automation_script_path),
            "content": render_automation_script(config=config, config_path=resolved_config_path),
        },
        "nginx_example": {
            "path": str(config.deployment.nginx_example_path),
            "content": render_nginx_example(
                publish_path=config.paths.publish_path,
                server_name=config.deployment.nginx_server_name,
                protocol=config.deployment.nginx_protocol,
                api_enabled=config.api.enabled,
                upstream_host=config.api.host,
                upstream_port=config.api.port,
            ),
        },
    }
    if config.api.enabled:
        artifacts["api_service"] = {
            "path": str(config.deployment.api_service_unit_path),
            "content": render_api_service_unit(
                config_path=resolved_config_path,
                working_directory=working_directory,
            ),
        }
    return artifacts


def sync_deployment_artifacts(
    config: AppConfig,
    *,
    config_path: Path,
    previous_config: AppConfig | None = None,
) -> dict[str, object]:
    artifacts = render_deployment_artifacts(config, config_path=config_path)
    written_artifacts: list[str] = []
    removed_artifacts: list[str] = []
    for artifact in artifacts.values():
        if artifact is None:
            continue
        path = Path(artifact["path"]).resolve()
        _write_artifact(
            path,
            artifact["content"],
            executable=path == config.deployment.automation_script_path.resolve(),
        )
        written_artifacts.append(str(path))

    if previous_config is not None:
        current_paths = _artifact_paths(config)
        previous_paths = _artifact_paths(previous_config)
        for obsolete in sorted(previous_paths - current_paths):
            if obsolete.exists():
                obsolete.unlink()
                removed_artifacts.append(str(obsolete))

    return {
        "written_artifacts": written_artifacts,
        "removed_artifacts": removed_artifacts,
        "next_steps": deployment_next_steps(config),
        "rendered_artifacts": artifacts,
    }


def sync_imported_deployment_artifacts(
    config_path: Path,
    *,
    source_path: Path | None = None,
) -> dict[str, object]:
    resolved_config_path = config_path.resolve()
    previous_config = load_effective_config(resolved_config_path)
    with closing(connect_database(previous_config.paths.database_path, previous_config.integrity)) as connection:
        locks = SQLiteLockManager(connection)
        with locks.hold("deployment", previous_config):
            previous_config = load_effective_config(resolved_config_path)
            export_path = load_bootstrap_settings(resolved_config_path).export_config_path

            def preflight(config: AppConfig, import_path: Path) -> None:
                for path in {import_path, export_path}:
                    validate_deployment_targets(config, config_path=resolved_config_path, mutable_config_path=path)

            payload = import_effective_config(
                resolved_config_path, source_path=source_path, preflight=preflight
            )
            updated_config = load_effective_config(resolved_config_path)
            artifact_result, notices = _refresh_committed_artifacts(
                updated_config, config_path=resolved_config_path, previous_config=previous_config
            )
            payload.update(artifact_result)
            payload["mirrors"] = config_to_dict(updated_config, redact=True)["mirrors"]
            payload["deployment_notices"] = [*notices, *deployment_import_notices(updated_config)]
            return payload


def update_deployment(
    *,
    config_path: Path,
    mutation: DeploymentMutation,
) -> dict[str, object]:
    resolved_config_path = config_path.resolve()
    previous_config = load_effective_config(resolved_config_path)
    connection = connect_database(previous_config.paths.database_path, previous_config.integrity)
    try:
        apply_migrations(connection)
        lock_manager = SQLiteLockManager(connection)
        with lock_manager.hold("deployment", previous_config):
            previous_config = load_effective_config(resolved_config_path)

            def preflight(config: AppConfig, paths: set[Path | None]) -> None:
                for path in paths:
                    validate_deployment_targets(config, config_path=resolved_config_path, mutable_config_path=path)

            updated_config, _, notices = mutate_effective_config(
                resolved_config_path,
                lambda document: _edit_deployment_document(document, mutation),
                preflight=preflight,
            )
            artifact_result, refresh_notices = _refresh_committed_artifacts(
                updated_config,
                config_path=resolved_config_path,
                previous_config=previous_config,
            )
            written_artifacts = cast(list[str], artifact_result["written_artifacts"])
            removed_artifacts = cast(list[str], artifact_result["removed_artifacts"])

            operation_id = record_operation_start(
                connection,
                kind="deployment_update",
                target="deployment",
                detail={
                    "api_enabled": updated_config.api.enabled,
                    "automation_timer": updated_config.deployment.automation_timer_on_calendar,
                },
            )
            record_event(
                connection,
                operation_id=operation_id,
                phase="deployment.update",
                level="info",
                message="deployment assets updated",
                context={
                    "written_artifact_count": len(written_artifacts),
                    "removed_artifact_count": len(removed_artifacts),
                },
            )
            for notice in [*notices, *refresh_notices]:
                record_event(
                    connection, operation_id=operation_id, phase="deployment.update",
                    level="warning", message=notice,
                )
            finish_operation(
                connection,
                operation_id=operation_id,
                status="success",
                exit_code=int(ExitCode.SUCCESS),
                detail={
                    "api_enabled": updated_config.api.enabled,
                    "written_artifacts": written_artifacts,
                    "removed_artifacts": removed_artifacts,
                },
            )
    finally:
        connection.close()

    payload = deployment_payload(updated_config, config_path=resolved_config_path)
    payload.update(artifact_result)
    if notices or refresh_notices:
        payload["deployment_notices"] = [*notices, *refresh_notices]
    return payload


def _refresh_committed_artifacts(
    config: AppConfig, *, config_path: Path, previous_config: AppConfig
) -> tuple[dict[str, object], list[str]]:
    try:
        return sync_deployment_artifacts(
            config, config_path=config_path, previous_config=previous_config
        ), []
    except OSError as exc:
        return {
            "written_artifacts": [],
            "removed_artifacts": [],
            "next_steps": deployment_next_steps(config),
            "artifact_refresh_pending": True,
        }, [f"Canonical config saved, but deployment artifacts may need a refresh: {exc}"]


def restart_api_service(*, config_path: Path) -> dict[str, object]:
    resolved_config_path = config_path.resolve()
    config = load_effective_config(resolved_config_path)
    if not config.api.enabled:
        raise UsageError("API service restart requires api.enabled to be true")

    unit_name = config.deployment.api_service_name
    unit_path = config.deployment.api_service_unit_path.resolve()
    if not unit_path.exists():
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "deployment.api_service_unit_path",
                    f"service unit not found: {unit_path}",
                )
            ]
        )

    connection = connect_database(config.paths.database_path, config.integrity)
    operation_id = ""
    try:
        apply_migrations(connection)
        operation_id = record_operation_start(
            connection,
            kind="deployment_restart",
            target=unit_name,
            detail={"unit_path": str(unit_path)},
        )
        record_event(
            connection,
            operation_id=operation_id,
            phase="deployment.restart",
            level="info",
            message="restarting API user service",
            context={"unit_name": unit_name},
        )
        try:
            subprocess.run(
                ["systemctl", "--user", "restart", unit_name],
                check=True,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as exc:
            raise TransientOperationError("systemctl is not available on this host") from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip()
            stdout = exc.stdout.strip()
            detail = stderr or stdout or f"exit status {exc.returncode}"
            raise TransientOperationError(
                f"failed to restart user service '{unit_name}': {detail}"
            ) from exc
        finish_operation(
            connection,
            operation_id=operation_id,
            status="success",
            exit_code=int(ExitCode.SUCCESS),
            detail={"unit_name": unit_name},
        )
    except TransientOperationError:
        if operation_id:
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(ExitCode.TRANSIENT_ERROR),
                detail={"unit_name": unit_name},
            )
        raise
    finally:
        connection.close()

    return {
        "config_path": str(resolved_config_path),
        "unit_name": unit_name,
        "unit_path": str(unit_path),
        "status": "restarted",
    }


def validate_deployment_targets(
    config: AppConfig,
    *,
    config_path: Path,
    mutable_config_path: Path | None = None,
) -> None:
    forbidden_paths = {config_path.resolve()}
    if mutable_config_path is not None:
        forbidden_paths.add(mutable_config_path.resolve())
    managed_runtime_paths = {
        config.paths.data_root.resolve(),
        config.paths.database_path.resolve(),
        config.paths.pool_path.resolve(),
        config.paths.publish_path.resolve(),
        config.paths.log_path.resolve(),
        config.paths.temp_path.resolve(),
        config.paths.backup_path.resolve(),
    }
    if config.logging.file_path is not None:
        managed_runtime_paths.add(config.logging.file_path.resolve())

    path_map = {
        "deployment.api_service_unit_path": config.deployment.api_service_unit_path.resolve(),
        "deployment.automation_service_unit_path": config.deployment.automation_service_unit_path.resolve(),
        "deployment.automation_timer_unit_path": config.deployment.automation_timer_unit_path.resolve(),
        "deployment.logrotate_service_unit_path": config.deployment.logrotate_service_unit_path.resolve(),
        "deployment.logrotate_timer_unit_path": config.deployment.logrotate_timer_unit_path.resolve(),
        "deployment.logrotate_config_path": config.deployment.logrotate_config_path.resolve(),
        "deployment.automation_script_path": config.deployment.automation_script_path.resolve(),
        "deployment.nginx_example_path": config.deployment.nginx_example_path.resolve(),
    }
    issues: list[ValidationIssue] = []
    seen_paths: dict[Path, str] = {}
    for field_name, target_path in path_map.items():
        duplicate = seen_paths.get(target_path)
        if duplicate is not None and duplicate != field_name:
            issues.append(
                ValidationIssue(field_name, f"duplicates deployment path {duplicate}")
            )
        else:
            seen_paths[target_path] = field_name
        if target_path in forbidden_paths:
            issues.append(
                ValidationIssue(
                    field_name,
                    "must not overwrite the bootstrap or mutable config file",
                )
            )
        if target_path in managed_runtime_paths:
            issues.append(
                ValidationIssue(
                    field_name,
                    "must not overwrite AMP-managed runtime files or directories",
                )
            )
        if target_path.exists() and target_path.is_dir():
            issues.append(ValidationIssue(field_name, "must be a file path, not a directory"))
        parent = _nearest_existing_parent(target_path.parent)
        if parent is not None and not os.access(parent, os.W_OK | os.X_OK):
            issues.append(
                ValidationIssue(
                    field_name,
                    f"parent directory is not writable: {parent}",
                )
            )

    if issues:
        raise ConfigValidationError(issues)


def _edit_deployment_document(document: TOMLDocument, mutation: DeploymentMutation) -> None:
    api_table = _ensure_table(document, "api")
    deployment_table = _ensure_table(document, "deployment")

    if mutation.api_enabled is not UNSET:
        api_table["enabled"] = bool(mutation.api_enabled)
    if mutation.api_host is not UNSET:
        api_table["host"] = str(mutation.api_host)
    if mutation.api_port is not UNSET:
        api_table["port"] = int(str(mutation.api_port))

    if mutation.user_systemd_dir is not UNSET:
        deployment_table["user_systemd_dir"] = str(mutation.user_systemd_dir)
    if mutation.api_service_name is not UNSET:
        deployment_table["api_service_name"] = str(mutation.api_service_name)
    if mutation.automation_service_name is not UNSET:
        deployment_table["automation_service_name"] = str(mutation.automation_service_name)
    if mutation.automation_timer_name is not UNSET:
        deployment_table["automation_timer_name"] = str(mutation.automation_timer_name)
    timer_schedule_updated = False
    if mutation.automation_timer_frequency is not UNSET:
        deployment_table["automation_timer_frequency"] = str(
            mutation.automation_timer_frequency
        )
        timer_schedule_updated = True
    if mutation.automation_timer_time is not UNSET:
        deployment_table["automation_timer_time"] = str(mutation.automation_timer_time)
        timer_schedule_updated = True
    if timer_schedule_updated and mutation.automation_timer_on_calendar is UNSET:
        deployment_table.pop("automation_timer_on_calendar", None)
    if mutation.automation_timer_on_calendar is not UNSET:
        deployment_table["automation_timer_on_calendar"] = str(
            mutation.automation_timer_on_calendar
        )
    if mutation.automation_timer_persistent is not UNSET:
        deployment_table["automation_timer_persistent"] = bool(
            mutation.automation_timer_persistent
        )
    if mutation.logrotate_service_name is not UNSET:
        deployment_table["logrotate_service_name"] = str(mutation.logrotate_service_name)
    if mutation.logrotate_timer_name is not UNSET:
        deployment_table["logrotate_timer_name"] = str(mutation.logrotate_timer_name)
    if mutation.logrotate_timer_on_calendar is not UNSET:
        deployment_table["logrotate_timer_on_calendar"] = str(
            mutation.logrotate_timer_on_calendar
        )
    if mutation.logrotate_timer_persistent is not UNSET:
        deployment_table["logrotate_timer_persistent"] = bool(
            mutation.logrotate_timer_persistent
        )
    if mutation.logrotate_config_path is not UNSET:
        deployment_table["logrotate_config_path"] = str(mutation.logrotate_config_path)
    if mutation.logrotate_retention_days is not UNSET:
        deployment_table["logrotate_retention_days"] = int(
            str(mutation.logrotate_retention_days)
        )
    if mutation.automation_script_path is not UNSET:
        deployment_table["automation_script_path"] = str(mutation.automation_script_path)
    if mutation.nginx_example_path is not UNSET:
        deployment_table["nginx_example_path"] = str(mutation.nginx_example_path)
    if mutation.nginx_server_name is not UNSET:
        deployment_table["nginx_server_name"] = str(mutation.nginx_server_name)
    if mutation.nginx_protocol is not UNSET:
        deployment_table["nginx_protocol"] = str(mutation.nginx_protocol)

def render_api_service_unit(*, config_path: Path, working_directory: Path) -> str:
    command = shlex.join(
        [*_resolve_amp_entrypoint(), "api", "serve", "--config", str(config_path)]
    )
    return "\n".join(
        [
            "[Unit]",
            "Description=AMP FastAPI service",
            "After=network.target",
            "",
            "[Service]",
            f"WorkingDirectory={working_directory}",
            f"ExecStart={command}",
            "Restart=on-failure",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def render_automation_service_unit(
    *,
    config_path: Path,
    script_path: Path,
    working_directory: Path,
) -> str:
    command = shlex.join(["/usr/bin/env", "bash", str(script_path.resolve())])
    return "\n".join(
        [
            "[Unit]",
            "Description=AMP automation workflow",
            "After=network.target",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={working_directory}",
            f"Environment=AMP_CONFIG={config_path}",
            f"ExecStart={command}",
            "",
        ]
    )


def render_automation_timer_unit(
    *,
    service_name: str,
    on_calendar: str,
    persistent: bool,
) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Run AMP automation workflow",
            "",
            "[Timer]",
            f"OnCalendar={on_calendar}",
            f"Persistent={'true' if persistent else 'false'}",
            f"Unit={service_name}",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )


def render_logrotate_service_unit(
    *,
    logrotate_config_path: Path,
    state_path: Path,
    working_directory: Path,
) -> str:
    command = shlex.join(
        [
            *_resolve_logrotate_entrypoint(),
            "-s",
            str(state_path.resolve()),
            str(logrotate_config_path.resolve()),
        ]
    )
    return "\n".join(
        [
            "[Unit]",
            "Description=Rotate AMP log files",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={working_directory}",
            f"ExecStart={command}",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def render_logrotate_timer_unit(
    *,
    service_name: str,
    on_calendar: str,
    persistent: bool,
) -> str:
    return "\n".join(
        [
            "[Unit]",
            "Description=Run AMP log rotation",
            "",
            "[Timer]",
            f"OnCalendar={on_calendar}",
            f"Persistent={'true' if persistent else 'false'}",
            f"Unit={service_name}",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ]
    )


def render_automation_script(*, config: AppConfig, config_path: Path) -> str:
    amp_binary = shlex.join(_resolve_amp_entrypoint())
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            "",
            "# Use the bootstrap config so AMP can always resolve the canonical DB-backed",
            "# config plus the mutable export path that `amp config sync` writes.",
            "# These defaults mirror the paths chosen during `amp install`; override them",
            "# in the environment if you relocate the config or runtime directories later.",
            'AMP_SCRIPT_DIR="${AMP_SCRIPT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)}"',
            f'AMP_CONFIG_DIR="${{AMP_CONFIG_DIR:-{_shell_double_quoted_literal(config_path.parent.resolve())}}}"',
            f'AMP_CONFIG_NAME="${{AMP_CONFIG_NAME:-{_shell_double_quoted_literal(config_path.name)}}}"',
            f'AMP_DATA_ROOT="${{AMP_DATA_ROOT:-{_shell_double_quoted_literal(config.paths.data_root.resolve())}}}"',
            f'AMP_DB_PATH="${{AMP_DB_PATH:-{_shell_double_quoted_literal(config.paths.database_path.resolve())}}}"',
            f'AMP_LOG_FILE="${{AMP_LOG_FILE:-{_shell_double_quoted_literal(_deployment_log_file_path(config))}}}"',
            'AMP_CONFIG="${AMP_CONFIG:-${AMP_CONFIG_DIR}/${AMP_CONFIG_NAME}}"',
            f'AMP_BIN="${{AMP_BIN:-{amp_binary}}}"',
            'STAMP="${STAMP:-$(date +%Y%m%d)}"',
            'OLD_SNAPSHOT="${OLD_SNAPSHOT:-}"',
            "",
            "# Customize this workflow for your mirrors, snapshots, publications,",
            "# cleanup, and verification. `mirror update` currently uses the same",
            "# sync flow as `mirror sync`, but the update name reads more naturally",
            "# in recurring scheduled automation.",
            "# Example commands:",
            '# "$AMP_BIN" mirror update debian --config "$AMP_CONFIG" --progress',
            '# "$AMP_BIN" snapshot create "debian-${STAMP}" --from-mirror debian --config "$AMP_CONFIG"',
            '# "$AMP_BIN" publish switch debian "debian-${STAMP}" --config "$AMP_CONFIG" --progress',
            '# "$AMP_BIN" publish cleanup debian --config "$AMP_CONFIG"',
            '# if [[ -n "$OLD_SNAPSHOT" ]]; then',
            '#   "$AMP_BIN" snapshot drop "$OLD_SNAPSHOT" --config "$AMP_CONFIG"',
            "# fi",
            '# "$AMP_BIN" verify --config "$AMP_CONFIG" --progress',
            '# "$AMP_BIN" db cleanup --config "$AMP_CONFIG" --progress',
            '# "$AMP_BIN" db cleanup --config "$AMP_CONFIG" --scan-orphans --progress --verbose',
            "",
            'echo "AMP automation script placeholder. Update this file with your workflow."',
            "",
        ]
    )


def render_logrotate_config(*, log_file_path: Path, retention_days: int) -> str:
    return "\n".join(
        [
            f"{log_file_path.resolve()} {{",
            "    daily",
            f"    rotate {retention_days}",
            "    missingok",
            "    notifempty",
            "    compress",
            "    delaycompress",
            "    copytruncate",
            "    dateext",
            "}",
            "",
        ]
    )


def _shell_double_quoted_literal(value: Path | str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )


def render_nginx_example(
    *,
    publish_path: Path,
    server_name: str,
    protocol: str,
    api_enabled: bool,
    upstream_host: str,
    upstream_port: int,
) -> str:
    lines = ["server {"]
    if protocol == "http":
        lines.append("    listen 80;")
    elif protocol == "https":
        lines.extend(["    listen 443 ssl;", "    http2 on;"])
    elif protocol == "both":
        lines.extend(["    listen 80;", "    listen 443 ssl;", "    http2 on;"])

    lines.extend(
        [
            f"    server_name {server_name};",
            "",
        ]
    )
    if protocol in {"https", "both"}:
        lines.extend(
            [
                f"    ssl_certificate /etc/letsencrypt/live/{server_name}/fullchain.pem;",
                f"    ssl_certificate_key /etc/letsencrypt/live/{server_name}/privkey.pem;",
                "",
            ]
        )
    lines.extend(
        [
            "    # Replace /debian with your publication name if you serve a different root.",
            "    location /debian {",
            f"        root {publish_path};",
            "        autoindex on;",
            "        try_files $uri $uri/ =404;",
            "    }",
            "",
            "    # Place exported signing keys under publish_path/keys/.",
            "    location /keys {",
            f"        root {publish_path};",
            "        autoindex on;",
            "        try_files $uri $uri/ =404;",
            "    }",
        ]
    )
    if api_enabled:
        lines.extend(
            [
                "",
                "    # The generated API block stays deny-by-default until you add auth/ACL controls.",
                "    location /api/ {",
                "        return 403;",
                "    }",
                "",
                "    # Example authenticated API proxy:",
                '    # location /api/ {',
                '    #     auth_basic "AMP API";',
                "    #     auth_basic_user_file /etc/nginx/.htpasswd;",
                f"    #     proxy_pass http://{upstream_host}:{upstream_port};",
                "    #     proxy_set_header Host $host;",
                "    #     proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
                "    #     proxy_set_header X-Forwarded-Proto $scheme;",
                "    #     proxy_set_header X-Real-IP $remote_addr;",
                "    # }",
            ]
        )
    lines.extend(["}", ""])
    return "\n".join(lines)


def deployment_next_steps(config: AppConfig) -> list[str]:
    user_name = getpass.getuser()
    steps = [
        f"sudo loginctl enable-linger {user_name}",
        "systemctl --user daemon-reload",
        f"systemctl --user enable --now {config.deployment.logrotate_timer_name}",
        f"systemctl --user enable --now {config.deployment.automation_timer_name}",
    ]
    if config.api.enabled:
        steps.append(f"systemctl --user enable --now {config.deployment.api_service_name}")
    return steps


def deployment_import_notices(config: AppConfig) -> list[str]:
    notices = [
        "Run `systemctl --user daemon-reload` after replacing the generated user units.",
        (
            f"Enable/start or restart `{config.deployment.logrotate_timer_name}` "
            "so log rotation schedule changes take effect."
        ),
        (
            f"Enable/start or restart `{config.deployment.automation_timer_name}` "
            "so timer schedule changes take effect."
        ),
        (
            f"Copy `{config.deployment.nginx_example_path}` into your active Nginx "
            "configuration location and reload Nginx."
        ),
    ]
    if config.api.enabled:
        notices.insert(
            2,
            (
                f"Enable/start or restart `{config.deployment.api_service_name}` "
                "so API unit or config changes take effect."
            ),
        )
    return notices


def _resolve_amp_entrypoint() -> list[str]:
    argv0 = sys.argv[0].strip() if sys.argv and sys.argv[0] else ""
    if argv0:
        argv0_path = Path(argv0).expanduser()
        if argv0_path.name == "amp" and argv0_path.is_file():
            return [str(argv0_path.resolve())]
        argv0_match = shutil.which(argv0)
        if argv0_match is not None and Path(argv0_match).name == "amp":
            return [str(Path(argv0_match).resolve())]

    amp_on_path = shutil.which("amp")
    if amp_on_path is not None:
        return [str(Path(amp_on_path).resolve())]

    return [str(Path(sys.executable).resolve()), "-m", "amp"]


def _resolve_logrotate_entrypoint() -> list[str]:
    logrotate_on_path = shutil.which("logrotate")
    if logrotate_on_path is not None:
        return [str(Path(logrotate_on_path).resolve())]
    return ["/usr/bin/env", "logrotate"]


def _ensure_table(document: Any, key: str) -> Table:
    existing = document.get(key)
    if existing is None:
        existing = table()
        document[key] = existing
    if not isinstance(existing, Table):
        raise ConfigValidationError([ValidationIssue(key, "must be a TOML table")])
    return existing


def _artifact_paths(config: AppConfig) -> set[Path]:
    paths = {
        config.deployment.automation_service_unit_path.resolve(),
        config.deployment.automation_timer_unit_path.resolve(),
        config.deployment.logrotate_service_unit_path.resolve(),
        config.deployment.logrotate_timer_unit_path.resolve(),
        config.deployment.logrotate_config_path.resolve(),
        config.deployment.automation_script_path.resolve(),
        config.deployment.nginx_example_path.resolve(),
    }
    if config.api.enabled:
        paths.add(config.deployment.api_service_unit_path.resolve())
    return paths


def _deployment_log_file_path(config: AppConfig) -> Path:
    return (
        config.logging.file_path.resolve()
        if config.logging.file_path is not None
        else (config.paths.log_path / "amp.log").resolve()
    )


def logrotate_state_path(config: AppConfig) -> Path:
    return (config.paths.database_path.parent / "amp-logrotate.state").resolve()


def _write_artifact(path: Path, content: str, *, executable: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if executable:
        path.chmod(0o755)


def _nearest_existing_parent(path: Path) -> Path | None:
    current = path.resolve()
    while True:
        if current.exists():
            return current
        if current.parent == current:
            return None
        current = current.parent
