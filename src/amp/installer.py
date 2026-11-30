from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from tomlkit import document, nl, table

from .config import (
    AppConfig,
    load_config,
    parse_config,
    render_starter_config,
    validate_config,
)
from .config_store import (
    import_effective_config,
    load_bootstrap_settings,
    load_effective_config,
    resolve_mutable_config_path,
)
from .deployment import (
    logrotate_state_path,
    sync_deployment_artifacts,
    validate_deployment_targets,
)
from .errors import ConfigValidationError, UsageError, ValidationIssue
from .snapshot_publish import list_publications


@dataclass(frozen=True)
class InstallOptions:
    bootstrap_path: Path
    export_config_path: Path
    data_root: Path
    enable_api: bool
    api_host: str
    api_port: int
    user_systemd_dir: Path
    automation_script_path: Path
    automation_timer_frequency: str
    automation_timer_time: str
    automation_timer_on_calendar: str | None
    nginx_config_path: Path
    nginx_server_name: str
    nginx_protocol: str


@dataclass(frozen=True)
class UninstallOptions:
    config_path: Path
    execute: bool


@dataclass(frozen=True)
class UninstallPaths:
    data_root: Path
    database_path: Path
    pool_path: Path
    publish_path: Path
    log_path: Path
    temp_path: Path
    backup_path: Path
    logging_file_path: Path | None
    api_service_unit_path: Path
    automation_service_unit_path: Path
    automation_timer_unit_path: Path
    logrotate_service_unit_path: Path
    logrotate_timer_unit_path: Path
    logrotate_config_path: Path
    logrotate_state_path: Path
    automation_script_path: Path
    nginx_example_path: Path


def run_installer(options: InstallOptions) -> dict[str, object]:
    export_path = options.export_config_path.resolve()
    bootstrap_path = options.bootstrap_path.resolve()
    data_root = options.data_root.resolve()

    export_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    export_text = render_seed_config(
        export_path,
        data_root=data_root,
        enable_api=options.enable_api,
        api_host=options.api_host,
        api_port=options.api_port,
        user_systemd_dir=options.user_systemd_dir,
        automation_script_path=options.automation_script_path,
        automation_timer_frequency=options.automation_timer_frequency,
        automation_timer_time=options.automation_timer_time,
        automation_timer_on_calendar=options.automation_timer_on_calendar,
        nginx_config_path=options.nginx_config_path,
        nginx_server_name=options.nginx_server_name,
        nginx_protocol=options.nginx_protocol,
    )
    bootstrap_text = render_bootstrap_config(
        bootstrap_path,
        database_path=(data_root / "state" / "amp.db").resolve(),
        seed_config_path=export_path,
        export_config_path=export_path,
        auto_export=False,
    )
    candidate_config = parse_config(tomllib.loads(export_text), export_path.parent)
    issues = validate_config(candidate_config)
    if issues:
        raise ConfigValidationError(issues)
    validate_deployment_targets(
        candidate_config,
        config_path=bootstrap_path,
        mutable_config_path=export_path,
    )
    export_path.write_text(export_text, encoding="utf-8")
    bootstrap_path.write_text(bootstrap_text, encoding="utf-8")

    import_payload = import_effective_config(bootstrap_path, source_path=export_path)
    config = load_effective_config(bootstrap_path)
    artifact_payload = sync_deployment_artifacts(config, config_path=bootstrap_path)

    return {
        "bootstrap_path": str(bootstrap_path),
        "export_config_path": str(export_path),
        "database_path": import_payload["database_path"],
        "api_enabled": config.api.enabled,
        "api_host": config.api.host,
        "api_port": config.api.port,
        "user_systemd_dir": str(config.deployment.user_systemd_dir),
        "api_service_unit_path": (
            str(config.deployment.api_service_unit_path) if config.api.enabled else None
        ),
        "automation_service_unit_path": str(
            config.deployment.automation_service_unit_path
        ),
        "automation_timer_unit_path": str(config.deployment.automation_timer_unit_path),
        "logrotate_service_unit_path": str(config.deployment.logrotate_service_unit_path),
        "logrotate_timer_unit_path": str(config.deployment.logrotate_timer_unit_path),
        "logrotate_config_path": str(config.deployment.logrotate_config_path),
        "automation_script_path": str(config.deployment.automation_script_path),
        "nginx_example_path": str(config.deployment.nginx_example_path),
        "written_artifacts": artifact_payload["written_artifacts"],
        "removed_artifacts": artifact_payload["removed_artifacts"],
        "next_steps": artifact_payload["next_steps"],
        **(
            {"notices": ["logrotate was not found on PATH. Install it before enabling the AMP log rotation timer."]}
            if shutil.which("logrotate") is None
            else {}
        ),
    }


def run_uninstall(options: UninstallOptions) -> dict[str, object]:
    config_path = options.config_path.resolve()
    bootstrap_settings = load_bootstrap_settings(config_path)
    mutable_config_path = resolve_mutable_config_path(config_path)
    bootstrap_path = _discover_bootstrap_path(
        config_path=config_path,
        mutable_config_path=mutable_config_path,
    )
    config = _load_uninstall_config(
        config_path=config_path,
        mutable_config_path=mutable_config_path,
        database_exists=bootstrap_settings.database_path.exists(),
    )
    uninstall_paths = _load_uninstall_paths(
        config=config,
        mutable_config_path=mutable_config_path,
    )
    _validate_uninstall_directory_safety(
        uninstall_paths=uninstall_paths,
        bootstrap_path=bootstrap_path,
        mutable_config_path=mutable_config_path,
    )

    directory_targets = _collect_uninstall_directory_targets(uninstall_paths)
    file_targets = _collect_uninstall_file_targets(
        uninstall_paths=uninstall_paths,
        bootstrap_path=bootstrap_path,
        mutable_config_path=mutable_config_path,
        directory_targets=directory_targets,
    )
    publication_names = _collect_publication_names(
        config,
        database_exists=bootstrap_settings.database_path.exists(),
    )
    publish_entries = _directory_entries(uninstall_paths.publish_path)
    existing_directories = [str(path) for path in directory_targets if path.exists()]
    existing_files = [
        str(path) for path in file_targets if path.exists() or path.is_symlink()
    ]
    requires_confirmation = bool(existing_directories or existing_files)
    unit_names_to_deactivate = _collect_managed_unit_names(uninstall_paths)
    payload: dict[str, object] = {
        "config_path": str(config_path),
        "bootstrap_path": str(bootstrap_path),
        "export_config_path": (
            str(mutable_config_path.resolve())
            if mutable_config_path.resolve() != bootstrap_path.resolve()
            else None
        ),
        "data_root": str(uninstall_paths.data_root),
        "database_path": str(uninstall_paths.database_path),
        "publication_names": publication_names,
        "publish_entries_to_remove": publish_entries,
        "directory_targets": [str(path) for path in directory_targets],
        "file_targets": [str(path) for path in file_targets],
        "existing_directory_targets": existing_directories,
        "existing_file_targets": existing_files,
        "requires_confirmation": requires_confirmation,
        "unit_names_to_deactivate": unit_names_to_deactivate,
        "planned": not options.execute,
    }
    if not options.execute:
        return payload

    deactivated_units = _deactivate_units(unit_names_to_deactivate)
    removed_publish_entries = _clear_directory_contents(uninstall_paths.publish_path)
    removed_directories = _remove_paths(directory_targets)
    removed_files = _remove_paths(file_targets)
    payload.update(
        {
            "planned": False,
            "deactivated_units": deactivated_units,
            "removed_publish_entries": removed_publish_entries,
            "removed_directory_targets": removed_directories,
            "removed_file_targets": removed_files,
            "next_steps": [],
        }
    )
    return payload


def collect_install_options(
    *,
    install_path: Path | None,
    bootstrap_path: Path | None,
    export_config_path: Path | None,
    data_root: Path | None,
    enable_api: bool | None,
    api_host: str | None,
    api_port: int | None,
    user_systemd_dir: Path | None,
    automation_script_path: Path | None,
    automation_timer_frequency: str | None,
    automation_timer_time: str | None,
    automation_timer_on_calendar: str | None,
    nginx_config_path: Path | None,
    nginx_server_name: str | None,
    nginx_protocol: str | None,
    interactive: bool,
    input_stream: TextIO,
    output_stream: TextIO,
) -> InstallOptions:
    del input_stream
    config_root_provided = install_path is not None
    config_root = _prompt_path(
        "Config path",
        _default_config_root(
            install_path=install_path,
            bootstrap_path=bootstrap_path,
            export_config_path=export_config_path,
            automation_script_path=automation_script_path,
            nginx_config_path=nginx_config_path,
        ).resolve(),
        interactive=interactive,
        output_stream=output_stream,
    ).expanduser().resolve()
    root = _resolve_path_from_base(
        config_root,
        _prompt_path(
            "AMP data root path",
            _default_install_target(
                config_root,
                data_root,
                Path("var") / "amp",
                config_root_provided=config_root_provided,
            ),
            interactive=interactive,
            output_stream=output_stream,
        ),
    )
    if interactive:
        bootstrap = _resolve_path_from_base(
            config_root,
            Path(
                _prompt_filename(
                    "Bootstrap config filename",
                    _default_config_filename(bootstrap_path, "amp.bootstrap.toml"),
                    interactive=interactive,
                    output_stream=output_stream,
                )
            ),
        )
    else:
        bootstrap = _default_install_target(
            config_root,
            bootstrap_path,
            Path("amp.bootstrap.toml"),
            config_root_provided=config_root_provided,
        )
    if interactive:
        export_path = _resolve_path_from_base(
            config_root,
            Path(
                _prompt_filename(
                    "Seed/export config filename",
                    _default_config_filename(export_config_path, "amp.toml"),
                    interactive=interactive,
                    output_stream=output_stream,
                )
            ),
        )
    else:
        export_path = _default_install_target(
            config_root,
            export_config_path,
            Path("amp.toml"),
            config_root_provided=config_root_provided,
        )
    api_enabled = _prompt_bool(
        "Enable API service",
        enable_api if enable_api is not None else False,
        interactive=interactive,
        output_stream=output_stream,
    )
    bind_host = _prompt_str(
        "API host",
        api_host or "127.0.0.1",
        interactive=interactive and api_enabled,
        output_stream=output_stream,
    )
    bind_port = _prompt_int(
        "API port",
        api_port or 8081,
        interactive=interactive and api_enabled,
        output_stream=output_stream,
    )
    systemd_dir = _resolve_path_from_base(
        config_root,
        _prompt_path(
            "User systemd directory",
            _default_install_target(
                config_root,
                user_systemd_dir,
                Path.home() / ".config" / "systemd" / "user",
                config_root_provided=config_root_provided,
            ),
            interactive=interactive,
            output_stream=output_stream,
        ),
    )
    automation_script = _resolve_path_from_base(
        config_root,
        _prompt_path(
            "Automation script path",
            _default_install_target(
                config_root,
                automation_script_path,
                Path("amp-automation.sh"),
                config_root_provided=config_root_provided,
            ),
            interactive=interactive,
            output_stream=output_stream,
        ),
    )
    automation_frequency = _prompt_str(
        "Automation timer frequency",
        automation_timer_frequency or "daily",
        interactive=interactive,
        output_stream=output_stream,
    )
    automation_time = _prompt_str(
        "Automation timer time",
        automation_timer_time or "03:00:00",
        interactive=interactive,
        output_stream=output_stream,
    )
    nginx_path = _resolve_path_from_base(
        config_root,
        _prompt_path(
            "Nginx example path",
            _default_install_target(
                config_root,
                nginx_config_path,
                Path("amp-nginx.conf"),
                config_root_provided=config_root_provided,
            ),
            interactive=interactive,
            output_stream=output_stream,
        ),
    )
    server_name = _prompt_str(
        "Nginx server_name",
        nginx_server_name or "repo.example.com",
        interactive=interactive,
        output_stream=output_stream,
    )
    nginx_protocol_mode = _prompt_str(
        "Nginx protocol mode (http, https, both)",
        nginx_protocol or "https",
        interactive=interactive,
        output_stream=output_stream,
    )

    return InstallOptions(
        bootstrap_path=bootstrap,
        export_config_path=export_path,
        data_root=root,
        enable_api=api_enabled,
        api_host=bind_host,
        api_port=bind_port,
        user_systemd_dir=systemd_dir,
        automation_script_path=automation_script,
        automation_timer_frequency=automation_frequency,
        automation_timer_time=automation_time,
        automation_timer_on_calendar=(
            automation_timer_on_calendar.strip()
            if automation_timer_on_calendar and automation_timer_on_calendar.strip()
            else None
        ),
        nginx_config_path=nginx_path,
        nginx_server_name=server_name,
        nginx_protocol=nginx_protocol_mode,
    )


def resolve_uninstall_config_path(
    config_path: Path | None,
    *,
    install_path: Path | None = None,
) -> Path:
    base_path = _default_config_root(
        install_path=install_path,
        bootstrap_path=config_path,
        export_config_path=None,
        automation_script_path=None,
        nginx_config_path=None,
    ).resolve()
    if config_path is not None:
        expanded = config_path.expanduser()
        if expanded.is_absolute() or install_path is None:
            return expanded.resolve()
        return _resolve_path_from_base(base_path, expanded)
    bootstrap_candidate = (base_path / "amp.bootstrap.toml").resolve()
    if bootstrap_candidate.exists():
        return bootstrap_candidate.resolve()
    export_candidate = (base_path / "amp.toml").resolve()
    return export_candidate.resolve()


def render_seed_config(
    config_path: Path,
    *,
    data_root: Path,
    enable_api: bool,
    api_host: str,
    api_port: int,
    user_systemd_dir: Path,
    automation_script_path: Path,
    automation_timer_frequency: str,
    automation_timer_time: str,
    automation_timer_on_calendar: str | None,
    nginx_config_path: Path,
    nginx_server_name: str,
    nginx_protocol: str,
) -> str:
    from tomlkit import parse

    doc = parse(render_starter_config(config_path))
    paths = doc["paths"]
    paths["data_root"] = _render_path(config_path.parent, data_root)
    paths["database_path"] = _render_path(config_path.parent, data_root / "state" / "amp.db")
    paths["pool_path"] = _render_path(config_path.parent, data_root / "pool")
    paths["publish_path"] = _render_path(config_path.parent, data_root / "publish")
    paths["log_path"] = _render_path(config_path.parent, data_root / "logs")
    paths["temp_path"] = _render_path(config_path.parent, data_root / "tmp")
    paths["backup_path"] = _render_path(config_path.parent, data_root / "backups")

    logging = doc["logging"]
    logging["file_path"] = _render_path(config_path.parent, data_root / "logs" / "amp.log")

    api = doc["api"]
    api["enabled"] = enable_api
    api["host"] = api_host
    api["port"] = api_port

    deployment = doc["deployment"]
    deployment["user_systemd_dir"] = _render_path(config_path.parent, user_systemd_dir)
    deployment["automation_script_path"] = _render_path(
        config_path.parent,
        automation_script_path,
    )
    deployment["automation_timer_frequency"] = automation_timer_frequency
    deployment["automation_timer_time"] = automation_timer_time
    if automation_timer_on_calendar is not None:
        deployment["automation_timer_on_calendar"] = automation_timer_on_calendar
    deployment["nginx_example_path"] = _render_path(config_path.parent, nginx_config_path)
    deployment["nginx_server_name"] = nginx_server_name
    deployment["nginx_protocol"] = nginx_protocol
    return doc.as_string()


def render_bootstrap_config(
    bootstrap_path: Path,
    *,
    database_path: Path,
    seed_config_path: Path,
    export_config_path: Path,
    auto_export: bool,
) -> str:
    doc = document()
    doc["version"] = 1
    doc.add(nl())
    bootstrap = table()
    bootstrap["database_path"] = _render_path(bootstrap_path.parent, database_path)
    bootstrap["seed_config_path"] = _render_path(bootstrap_path.parent, seed_config_path)
    bootstrap["export_config_path"] = _render_path(bootstrap_path.parent, export_config_path)
    bootstrap["auto_export"] = auto_export
    doc["bootstrap"] = bootstrap
    return doc.as_string()


def _render_path(base_path: Path, target_path: Path) -> str:
    try:
        relative = target_path.expanduser().resolve().relative_to(base_path.resolve())
        rendered = str(relative)
        return f"./{rendered}" if not rendered.startswith(".") else rendered
    except ValueError:
        return str(target_path.expanduser().resolve())


def _default_config_root(
    *,
    install_path: Path | None,
    bootstrap_path: Path | None,
    export_config_path: Path | None,
    automation_script_path: Path | None,
    nginx_config_path: Path | None,
) -> Path:
    if install_path is not None:
        return install_path.expanduser()
    for candidate in (
        bootstrap_path,
        export_config_path,
        automation_script_path,
        nginx_config_path,
    ):
        if candidate is None:
            continue
        expanded = candidate.expanduser()
        if expanded.is_absolute() or expanded.parent != Path("."):
            return expanded.parent
    return Path.cwd()


def _default_config_filename(config_path: Path | None, default_name: str) -> str:
    if config_path is None:
        return default_name
    return config_path.expanduser().name


def _default_install_target(
    config_root: Path,
    configured_path: Path | None,
    default_path: Path,
    *,
    config_root_provided: bool,
) -> Path:
    if configured_path is None:
        return _resolve_path_from_base(config_root, default_path)
    expanded = configured_path.expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    if config_root_provided:
        return _resolve_path_from_base(config_root, expanded)
    return expanded.resolve()


def _resolve_path_from_base(base_path: Path, target_path: Path) -> Path:
    expanded = target_path.expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (base_path.resolve() / expanded).resolve()


def _prompt_str(
    label: str,
    default: str,
    *,
    interactive: bool,
    output_stream: TextIO,
) -> str:
    if not interactive:
        return default
    raw = input(f"{label} [{default}]: ").strip()
    output_stream.flush()
    return raw or default


def _prompt_int(
    label: str,
    default: int,
    *,
    interactive: bool,
    output_stream: TextIO,
) -> int:
    value = _prompt_str(label, str(default), interactive=interactive, output_stream=output_stream)
    return int(value)


def _prompt_bool(
    label: str,
    default: bool,
    *,
    interactive: bool,
    output_stream: TextIO,
) -> bool:
    rendered_default = "y" if default else "n"
    raw = _prompt_str(
        label,
        rendered_default,
        interactive=interactive,
        output_stream=output_stream,
    ).strip().lower()
    return raw in {"y", "yes", "true", "1"}


def _prompt_path(
    label: str,
    default: Path,
    *,
    interactive: bool,
    output_stream: TextIO,
) -> Path:
    rendered = _prompt_str(
        label,
        str(default),
        interactive=interactive,
        output_stream=output_stream,
    )
    return Path(rendered).expanduser()


def _prompt_filename(
    label: str,
    default: str,
    *,
    interactive: bool,
    output_stream: TextIO,
) -> str:
    rendered = _prompt_str(
        label,
        default,
        interactive=interactive,
        output_stream=output_stream,
    )
    candidate = Path(rendered).expanduser()
    if candidate.is_absolute() or candidate.parent != Path("."):
        raise UsageError(f"{label.lower()} must be a filename, not a path: {rendered}")
    return candidate.name


def _load_uninstall_config(
    *,
    config_path: Path,
    mutable_config_path: Path,
    database_exists: bool,
) -> AppConfig:
    if database_exists:
        return load_effective_config(config_path)
    if mutable_config_path.exists():
        return load_config(mutable_config_path)
    if config_path.exists():
        return load_config(config_path)
    raise UsageError(f"file not found: {config_path}")


def _load_uninstall_paths(
    *,
    config: AppConfig,
    mutable_config_path: Path,
) -> UninstallPaths:
    raw_data = (
        tomllib.loads(mutable_config_path.read_text(encoding="utf-8"))
        if mutable_config_path.exists()
        else {}
    )
    base_path = mutable_config_path.parent if mutable_config_path.exists() else Path.cwd()
    paths_raw = raw_data.get("paths") if isinstance(raw_data.get("paths"), dict) else {}
    logging_raw = raw_data.get("logging") if isinstance(raw_data.get("logging"), dict) else {}
    deployment_raw = (
        raw_data.get("deployment") if isinstance(raw_data.get("deployment"), dict) else {}
    )
    return UninstallPaths(
        data_root=_raw_or_config_path(base_path, paths_raw, "data_root", config.paths.data_root),
        database_path=_raw_or_config_path(
            base_path,
            paths_raw,
            "database_path",
            config.paths.database_path,
        ),
        pool_path=_raw_or_config_path(base_path, paths_raw, "pool_path", config.paths.pool_path),
        publish_path=_raw_or_config_path(
            base_path,
            paths_raw,
            "publish_path",
            config.paths.publish_path,
        ),
        log_path=_raw_or_config_path(base_path, paths_raw, "log_path", config.paths.log_path),
        temp_path=_raw_or_config_path(base_path, paths_raw, "temp_path", config.paths.temp_path),
        backup_path=_raw_or_config_path(
            base_path,
            paths_raw,
            "backup_path",
            config.paths.backup_path,
        ),
        logging_file_path=_raw_or_optional_config_path(
            base_path,
            logging_raw,
            "file_path",
            config.logging.file_path,
        ),
        api_service_unit_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "api_service_unit_path",
            config.deployment.api_service_unit_path,
            fallback_key="user_systemd_dir",
            fallback_suffix=config.deployment.api_service_name,
        ),
        automation_service_unit_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "automation_service_unit_path",
            config.deployment.automation_service_unit_path,
            fallback_key="user_systemd_dir",
            fallback_suffix=config.deployment.automation_service_name,
        ),
        automation_timer_unit_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "automation_timer_unit_path",
            config.deployment.automation_timer_unit_path,
            fallback_key="user_systemd_dir",
            fallback_suffix=config.deployment.automation_timer_name,
        ),
        logrotate_service_unit_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "logrotate_service_unit_path",
            config.deployment.logrotate_service_unit_path,
            fallback_key="user_systemd_dir",
            fallback_suffix=config.deployment.logrotate_service_name,
        ),
        logrotate_timer_unit_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "logrotate_timer_unit_path",
            config.deployment.logrotate_timer_unit_path,
            fallback_key="user_systemd_dir",
            fallback_suffix=config.deployment.logrotate_timer_name,
        ),
        logrotate_config_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "logrotate_config_path",
            config.deployment.logrotate_config_path,
        ),
        logrotate_state_path=logrotate_state_path(config),
        automation_script_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "automation_script_path",
            config.deployment.automation_script_path,
        ),
        nginx_example_path=_raw_or_config_path(
            base_path,
            deployment_raw,
            "nginx_example_path",
            config.deployment.nginx_example_path,
        ),
    )


def _collect_managed_unit_names(uninstall_paths: UninstallPaths) -> list[str]:
    """Return names of AMP-managed user systemd unit files that currently exist on disk."""
    unit_paths = [
        uninstall_paths.api_service_unit_path,
        uninstall_paths.automation_service_unit_path,
        uninstall_paths.automation_timer_unit_path,
        uninstall_paths.logrotate_service_unit_path,
        uninstall_paths.logrotate_timer_unit_path,
    ]
    return [p.name for p in unit_paths if p.exists()]


def _deactivate_units(unit_names: list[str]) -> list[str]:
    """Stop and disable AMP-managed user systemd units, then reload the daemon.

    Individual stop/disable failures are silently ignored — the unit may not be
    active or enabled.  Returns the names passed to systemctl, or an empty list
    if systemctl is unavailable on this host.
    """
    if not unit_names:
        return []
    for unit_name in unit_names:
        for action in ("stop", "disable"):
            try:
                subprocess.run(
                    ["systemctl", "--user", action, unit_name],
                    check=False,
                    capture_output=True,
                )
            except FileNotFoundError:
                return []
    try:
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            check=False,
            capture_output=True,
        )
    except FileNotFoundError:
        pass
    return list(unit_names)


def _collect_uninstall_directory_targets(uninstall_paths: UninstallPaths) -> list[Path]:
    data_root = uninstall_paths.data_root
    targets = [data_root]
    for path in (
        uninstall_paths.pool_path,
        uninstall_paths.publish_path,
        uninstall_paths.log_path,
        uninstall_paths.temp_path,
        uninstall_paths.backup_path,
    ):
        if _is_within(path, data_root):
            continue
        targets.append(path)
    return _collapse_directory_targets(targets)


def _collect_uninstall_file_targets(
    *,
    uninstall_paths: UninstallPaths,
    bootstrap_path: Path,
    mutable_config_path: Path,
    directory_targets: list[Path],
) -> list[Path]:
    database_artifacts = [
        uninstall_paths.database_path,
        uninstall_paths.database_path.with_name(f"{uninstall_paths.database_path.name}-wal"),
        uninstall_paths.database_path.with_name(f"{uninstall_paths.database_path.name}-shm"),
    ]
    file_targets = [
        bootstrap_path.resolve(),
        mutable_config_path.resolve(),
        uninstall_paths.api_service_unit_path,
        uninstall_paths.automation_service_unit_path,
        uninstall_paths.automation_timer_unit_path,
        uninstall_paths.logrotate_service_unit_path,
        uninstall_paths.logrotate_timer_unit_path,
        uninstall_paths.logrotate_config_path,
        uninstall_paths.logrotate_state_path,
        uninstall_paths.automation_script_path,
        uninstall_paths.nginx_example_path,
        *database_artifacts,
    ]
    if uninstall_paths.logging_file_path is not None:
        file_targets.append(uninstall_paths.logging_file_path)
    filtered: list[Path] = []
    seen: set[Path] = set()
    for path in file_targets:
        if path in seen:
            continue
        seen.add(path)
        if any(_is_within(path, directory) for directory in directory_targets):
            continue
        filtered.append(path)
    return filtered


def _collect_publication_names(config: AppConfig, *, database_exists: bool) -> list[str]:
    if not database_exists:
        return []
    return [
        str(publication["name"])
        for publication in list_publications(config)
        if isinstance(publication.get("name"), str)
    ]


def _collapse_directory_targets(paths: list[Path]) -> list[Path]:
    unique_paths = sorted({path for path in paths}, key=lambda item: (len(item.parts), str(item)))
    collapsed: list[Path] = []
    for path in unique_paths:
        if any(_is_within(path, existing) for existing in collapsed):
            continue
        collapsed.append(path)
    return collapsed


def _directory_entries(path: Path) -> list[str]:
    if not path.exists():
        return []
    return sorted(child.name for child in path.iterdir())


def _remove_paths(paths: list[Path]) -> list[str]:
    removed: list[str] = []
    for path in paths:
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() or path.is_file():
            path.unlink()
        else:
            shutil.rmtree(path)
        removed.append(str(path))
    return removed


def _clear_directory_contents(path: Path) -> list[str]:
    removed: list[str] = []
    if not path.exists():
        return removed
    for child in sorted(path.iterdir(), key=lambda entry: entry.name):
        removed.append(child.name)
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    return removed


def _discover_bootstrap_path(config_path: Path, mutable_config_path: Path) -> Path:
    if _looks_like_bootstrap_config(config_path):
        return config_path.resolve()
    sibling_bootstrap = config_path.with_name("amp.bootstrap.toml")
    if sibling_bootstrap.exists() and _looks_like_bootstrap_config(sibling_bootstrap):
        sibling_mutable = resolve_mutable_config_path(sibling_bootstrap)
        if sibling_mutable.resolve() == mutable_config_path.resolve():
            return sibling_bootstrap.resolve()
    return config_path.resolve()


def _looks_like_bootstrap_config(path: Path) -> bool:
    if not path.exists():
        return False
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return isinstance(data.get("bootstrap"), dict)


def _validate_uninstall_directory_safety(
    *,
    uninstall_paths: UninstallPaths,
    bootstrap_path: Path,
    mutable_config_path: Path,
) -> None:
    issues: list[ValidationIssue] = []
    protected_files = {bootstrap_path.resolve(), mutable_config_path.resolve()}
    protected_directories = {
        Path.cwd().resolve(),
        Path.home().resolve(),
        bootstrap_path.resolve().parent,
        mutable_config_path.resolve().parent,
    }
    directory_map = {
        "paths.data_root": uninstall_paths.data_root,
        "paths.pool_path": uninstall_paths.pool_path,
        "paths.publish_path": uninstall_paths.publish_path,
        "paths.log_path": uninstall_paths.log_path,
        "paths.temp_path": uninstall_paths.temp_path,
        "paths.backup_path": uninstall_paths.backup_path,
    }
    for field_name, path in directory_map.items():
        if str(path) == path.anchor:
            issues.append(ValidationIssue(field_name, "must not be the filesystem root"))
        if path.resolve() in protected_directories:
            issues.append(
                ValidationIssue(
                    field_name,
                    "must not match the current working directory, home directory, or config directory",
                )
            )
        if any(_is_within(file_path, path) for file_path in protected_files):
            issues.append(
                ValidationIssue(
                    field_name,
                    "must not contain the bootstrap or mutable config file",
                )
            )
    if issues:
        raise ConfigValidationError(issues)


def _raw_or_config_path(
    base_path: Path,
    raw_mapping: object,
    key: str,
    fallback: Path,
    *,
    fallback_key: str | None = None,
    fallback_suffix: str | None = None,
) -> Path:
    if isinstance(raw_mapping, dict):
        raw_value = raw_mapping.get(key)
        if raw_value not in (None, ""):
            return _absolute_path_without_resolve(base_path, raw_value)
        if fallback_key is not None and fallback_suffix is not None:
            fallback_base = raw_mapping.get(fallback_key)
            if fallback_base not in (None, ""):
                return (
                    _absolute_path_without_resolve(base_path, fallback_base)
                    / fallback_suffix
                )
    return fallback.resolve()


def _raw_or_optional_config_path(
    base_path: Path,
    raw_mapping: object,
    key: str,
    fallback: Path | None,
) -> Path | None:
    if isinstance(raw_mapping, dict):
        raw_value = raw_mapping.get(key)
        if raw_value not in (None, ""):
            return _absolute_path_without_resolve(base_path, raw_value)
    return fallback.resolve() if fallback is not None else None


def _absolute_path_without_resolve(base_path: Path, raw: object) -> Path:
    path = Path(str(raw)).expanduser()
    if path.is_absolute():
        return Path(os.path.abspath(path))
    return Path(os.path.abspath(base_path / path))


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False
