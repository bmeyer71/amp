from __future__ import annotations

import argparse
import json
import smtplib
import sys
import time
import tomllib
from pathlib import Path
from typing import Any, NoReturn, Sequence, TextIO, cast
from urllib.parse import urlparse

from .alerts import send_failure_email_alert
from .api import serve_api
from .backup_ops import create_backup, restore_backup, run_reconcile, run_repair
from .cli_output import (
    _mirror_selector_context_lines,
    _render_collection_list_text,
    _render_scalar,
    _render_summary_entry,
    _render_text_payload,
    _write_success,
)
from .config import (
    AppConfig,
    build_mirror_sources,
    config_to_dict,
    render_starter_config,
    validate_email_alert_settings,
)
from .config_store import (
    export_effective_config,
    load_effective_config_readonly,
    sync_effective_config,
)
from .db_ops import run_db_cleanup, run_db_reset
from .deployment import sync_imported_deployment_artifacts
from .errors import (
    AMPError,
    ConfigValidationError,
    IntegrityCheckError,
    UsageError,
    ValidationIssue,
)
from .exit_codes import ExitCode
from .installer import (
    UninstallOptions,
    collect_install_options,
    resolve_uninstall_config_path,
    run_installer,
    run_uninstall,
)
from .local_repo import (
    add_package_file,
    create_repository,
    import_mirror_packages,
    list_repositories,
    remove_repository,
    remove_repository_package,
    show_repository,
)
from .mirror_config import UNSET, MirrorDefinition, MirrorMutation
from .mirror_ops import create_mirror, drop_mirror, edit_mirror, purge_mirrors
from .mirror_sync import load_dispatcher_status, sync_mirror
from .publish_cli import register_publish_commands
from .runtime import (
    load_bootstrapped_config,
    load_existing_config,
    open_operation_runtime,
)
from .selectors import resolve_mirror_selector, snapshot_name_for_mirror
from .serve import NON_PRODUCTION_WARNING, create_test_server
from .snapshot_publish import (
    create_snapshot,
    diff_snapshots,
    drop_snapshots,
    list_snapshots,
    show_snapshot,
)
from .storage import (
    BootstrapSummary,
    apply_migrations,
    bootstrap_storage,
    connect_database,
    connect_database_readonly,
    get_mirror_state,
    get_mirror_states,
    sync_mirrors,
)
from .verify import run_verify


class AMPArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = AMPArgumentParser(prog="amp", description="AMP APT repository manager")
    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser(
        "init",
        help="write a starter configuration and bootstrap local runtime state",
    )
    init_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    init_parser.add_argument("--force", action="store_true", help="overwrite an existing config file")
    init_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    init_parser.set_defaults(handler=_handle_init)

    install_parser = subparsers.add_parser(
        "install",
        help="generate bootstrap/config artifacts and optional service deployment files",
    )
    install_parser.add_argument(
        "--path",
        help="base path for generated config files and default local artifacts",
    )
    install_parser.add_argument(
        "--bootstrap-config",
        dest="bootstrap_config",
        help="bootstrap config filename or path (relative values resolve from --path)",
    )
    install_parser.add_argument(
        "--export-config",
        dest="export_config",
        help="seed/export config filename or path (relative values resolve from --path)",
    )
    install_parser.add_argument(
        "--data-root",
        help="AMP data root path for the generated config (relative values resolve from --path)",
    )
    install_parser.add_argument("--enable-api", action="store_true", help="enable API defaults in the generated config")
    install_parser.add_argument("--api-host", help="API bind host for generated config and service assets")
    install_parser.add_argument("--api-port", type=int, help="API bind port for generated config and service assets")
    install_parser.add_argument("--user-systemd-dir", help="user systemd directory for generated service and timer units")
    install_parser.add_argument(
        "--automation-script-path",
        help="path for the generated automation script (relative values resolve from --path)",
    )
    install_parser.add_argument(
        "--automation-timer-frequency",
        help="frequency or calendar prefix for the generated automation timer",
    )
    install_parser.add_argument(
        "--automation-timer-time",
        help="time of day for the generated automation timer (HH:MM or HH:MM:SS)",
    )
    install_parser.add_argument(
        "--automation-timer-on-calendar",
        help="advanced raw OnCalendar override for the generated automation timer",
    )
    install_parser.add_argument(
        "--nginx-config-path",
        help="target path for the generated Nginx config (relative values resolve from --path)",
    )
    install_parser.add_argument("--nginx-server-name", help="server_name for the generated Nginx config")
    install_parser.add_argument(
        "--nginx-protocol",
        choices=("http", "https", "both"),
        help="listen mode for the generated Nginx example",
    )
    install_parser.add_argument("--non-interactive", action="store_true", help="accept defaults for any unspecified installer prompts")
    install_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    install_parser.set_defaults(handler=_handle_install)

    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="preview or remove AMP runtime state and generated deployment files",
    )
    uninstall_parser.add_argument(
        "--path",
        help="base path used to locate the default AMP bootstrap/export config files",
    )
    uninstall_parser.add_argument(
        "--config",
        help="path to the AMP bootstrap or export config (relative values resolve from --path when set)",
    )
    uninstall_parser.add_argument(
        "--execute",
        action="store_true",
        help="apply the uninstall plan after reviewing the destructive preview",
    )
    uninstall_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    uninstall_parser.set_defaults(handler=_handle_uninstall)

    config_parser = subparsers.add_parser("config", help="configuration workflows")
    config_subparsers = config_parser.add_subparsers(dest="config_command")

    validate_parser = config_subparsers.add_parser("validate", help="validate an AMP configuration file")
    validate_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    validate_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    validate_parser.set_defaults(handler=_handle_config_validate)

    show_parser = config_subparsers.add_parser("show", help="show the normalized effective configuration")
    show_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    show_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    show_parser.set_defaults(handler=_handle_config_show)

    import_parser = config_subparsers.add_parser(
        "import",
        help="import a full AMP config file into the canonical database-backed config store",
    )
    import_parser.add_argument("--config", default="amp.toml", help="path to the AMP bootstrap or seed config")
    import_parser.add_argument(
        "--file",
        dest="file_path",
        help="source config file to import (defaults to the bootstrap-config seed/export path)",
    )
    import_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    import_parser.set_defaults(handler=_handle_config_import)

    export_parser = config_subparsers.add_parser(
        "export",
        help="export the canonical database-backed config document to a TOML file",
    )
    export_parser.add_argument("--config", default="amp.toml", help="path to the AMP bootstrap config")
    export_parser.add_argument(
        "--file",
        dest="file_path",
        help="target TOML file to export to (defaults to the bootstrap-config export path)",
    )
    export_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    export_parser.set_defaults(handler=_handle_config_export)

    sync_parser = config_subparsers.add_parser(
        "sync",
        help="manually sync the canonical config between the database and a TOML file",
    )
    sync_parser.add_argument("--config", default="amp.toml", help="path to the AMP bootstrap config")
    sync_parser.add_argument(
        "--file",
        dest="file_path",
        help="optional source/target TOML file for the sync operation",
    )
    sync_direction = sync_parser.add_mutually_exclusive_group()
    sync_direction.add_argument(
        "--from-file",
        dest="from_file",
        action="store_true",
        help="import from a TOML file into the canonical DB-backed config store",
    )
    sync_direction.add_argument(
        "--to-file",
        dest="to_file",
        action="store_true",
        help="export the canonical DB-backed config store to a TOML file (default)",
    )
    sync_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    sync_parser.set_defaults(handler=_handle_config_sync)

    mirror_parser = subparsers.add_parser("mirror", help="mirror workflows")
    mirror_subparsers = mirror_parser.add_subparsers(dest="mirror_command")

    mirror_create_parser = mirror_subparsers.add_parser("create", help="create one or more config-backed mirrors")
    mirror_create_parser.add_argument("name", help="base mirror name")
    mirror_create_parser.add_argument(
        "--source-url",
        dest="source_urls",
        action="append",
        required=True,
        help="mirror source URL or local path (repeatable)",
    )
    mirror_create_parser.add_argument(
        "--leader-url",
        help="preferred cohort leader URL or path; must match one configured source",
    )
    mirror_create_parser.add_argument("--suite", dest="suites", action="append", required=True, help="mirror suite/distribution (repeatable)")
    mirror_create_parser.add_argument("--component", dest="components", action="append", required=True, help="mirror component (repeatable)")
    mirror_create_parser.add_argument("--architecture", dest="architectures", action="append", required=True, help="mirror architecture (repeatable)")
    mirror_create_parser.add_argument("--security-url", help="optional security archive URL; AMP mirrors `<suite>-security` from this source")
    mirror_create_parser.add_argument("--transport", help="mirror transport override")
    mirror_create_parser.add_argument("--ignore-signatures", action="store_true", help="disable Release signature verification")
    mirror_create_parser.add_argument("--keyring", "--trusted-keyring", dest="trusted_keyring", help="trusted keyring for Release verification")
    mirror_create_parser.add_argument("--gpgv-binary", default="gpgv", help="signature verification binary")
    mirror_create_parser.add_argument("--with-sources", dest="include_sources", action="store_true", help="download source packages in addition to binary packages")
    mirror_create_parser.add_argument("--connect-timeout", type=int, help="per-mirror connection timeout override")
    mirror_create_parser.add_argument("--read-timeout", type=int, help="per-mirror read timeout override")
    mirror_create_parser.add_argument("--retry-count", type=int, help="per-mirror retry override")
    mirror_create_parser.add_argument("--header", dest="headers", action="append", help="request header override as KEY=VALUE (repeatable)")
    mirror_create_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_create_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_create_parser.set_defaults(handler=_handle_mirror_create)

    mirror_list_parser = mirror_subparsers.add_parser("list", help="list configured mirrors and sync state")
    mirror_list_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_list_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_list_parser.add_argument(
        "--details",
        action="store_true",
        help="show full details for each mirror in text output",
    )
    mirror_list_parser.set_defaults(handler=_handle_mirror_list)

    mirror_show_parser = mirror_subparsers.add_parser("show", help="show a single mirror definition and sync state")
    mirror_show_parser.add_argument("name", help="mirror name")
    mirror_show_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_show_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_show_parser.set_defaults(handler=_handle_mirror_show)

    mirror_sync_parser = mirror_subparsers.add_parser("sync", help="sync one configured mirror")
    mirror_sync_parser.add_argument("name", help="mirror name")
    mirror_sync_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_sync_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_sync_parser.add_argument(
        "--progress",
        action="store_true",
        help="display stage-based progress bars on stderr while syncing",
    )
    mirror_sync_parser.set_defaults(handler=_handle_mirror_sync)

    mirror_update_parser = mirror_subparsers.add_parser("update", help="sync one configured mirror using Aptly-style naming")
    mirror_update_parser.add_argument("name", help="mirror name")
    mirror_update_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_update_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_update_parser.add_argument(
        "--progress",
        action="store_true",
        help="display stage-based progress bars on stderr while syncing",
    )
    mirror_update_parser.set_defaults(handler=_handle_mirror_update)

    mirror_edit_parser = mirror_subparsers.add_parser("edit", help="edit a config-backed mirror definition")
    mirror_edit_parser.add_argument("name", help="mirror name")
    mirror_edit_parser.add_argument(
        "--source-url",
        dest="source_urls",
        action="append",
        help="replace mirror source URLs or paths (repeatable)",
    )
    mirror_edit_parser.add_argument("--clear-sources", action="store_true", help="remove all configured mirror sources")
    mirror_edit_parser.add_argument(
        "--leader-url",
        help="set or replace the preferred cohort leader URL or path",
    )
    mirror_edit_parser.add_argument(
        "--clear-leader-url",
        action="store_true",
        help="remove the configured preferred cohort leader URL or path",
    )
    mirror_edit_parser.add_argument("--component", dest="components", action="append", help="replace mirror components (repeatable)")
    mirror_edit_parser.add_argument("--architecture", dest="architectures", action="append", help="replace mirror architectures (repeatable)")
    mirror_edit_parser.add_argument("--security-url", help="set or replace the security archive URL")
    mirror_edit_parser.add_argument("--clear-security-url", action="store_true", help="remove the configured security archive URL")
    mirror_edit_parser.add_argument("--transport", help="updated mirror transport")
    mirror_edit_parser.add_argument("--ignore-signatures", action="store_true", help="disable Release signature verification")
    mirror_edit_parser.add_argument("--verify-signatures", action="store_true", help="enable Release signature verification")
    mirror_edit_parser.add_argument("--keyring", "--trusted-keyring", dest="trusted_keyring", help="updated trusted keyring for Release verification")
    mirror_edit_parser.add_argument("--clear-keyring", action="store_true", help="remove the configured trusted keyring")
    mirror_edit_parser.add_argument("--gpgv-binary", help="updated signature verification binary")
    mirror_edit_parser.add_argument("--with-sources", dest="include_sources", action="store_true", help="download source packages in addition to binary packages")
    mirror_edit_parser.add_argument("--without-sources", dest="exclude_sources", action="store_true", help="stop downloading source packages")
    mirror_edit_parser.add_argument("--connect-timeout", type=int, help="updated per-mirror connection timeout override")
    mirror_edit_parser.add_argument("--clear-connect-timeout", action="store_true", help="remove the per-mirror connection timeout override")
    mirror_edit_parser.add_argument("--read-timeout", type=int, help="updated per-mirror read timeout override")
    mirror_edit_parser.add_argument("--clear-read-timeout", action="store_true", help="remove the per-mirror read timeout override")
    mirror_edit_parser.add_argument("--retry-count", type=int, help="updated per-mirror retry override")
    mirror_edit_parser.add_argument("--clear-retry-count", action="store_true", help="remove the per-mirror retry override")
    mirror_edit_parser.add_argument("--header", dest="headers", action="append", help="replace request headers with KEY=VALUE entries")
    mirror_edit_parser.add_argument("--clear-headers", action="store_true", help="remove all configured per-mirror request headers")
    mirror_edit_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_edit_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_edit_parser.set_defaults(handler=_handle_mirror_edit)

    mirror_drop_parser = mirror_subparsers.add_parser("drop", help="remove one config-backed mirror definition")
    mirror_drop_parser.add_argument("name", help="mirror name")
    mirror_drop_parser.add_argument("--force", action="store_true", help="drop mirror metadata even if snapshots were created from it")
    mirror_drop_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_drop_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_drop_parser.set_defaults(handler=_handle_mirror_drop)

    mirror_purge_parser = mirror_subparsers.add_parser(
        "purge",
        help="plan or execute destructive cleanup for one or more mirrors and their derived state",
    )
    mirror_purge_parser.add_argument(
        "selectors",
        nargs="+",
        help="mirror selector (concrete mirror name, channel name, or parent mirror name)",
    )
    mirror_purge_parser.add_argument(
        "--execute",
        action="store_true",
        help="apply the purge plan instead of only previewing it",
    )
    mirror_purge_parser.add_argument(
        "--switch-publications",
        action="store_true",
        help="switch dependent publications to their remaining snapshots during execution",
    )
    mirror_purge_parser.add_argument(
        "--drop-publications",
        action="store_true",
        help="drop dependent publications that would become empty during execution",
    )
    mirror_purge_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_purge_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_purge_parser.set_defaults(handler=_handle_mirror_purge)

    mirror_status_parser = mirror_subparsers.add_parser("sync-status", help="show sync status for one or all mirrors")
    mirror_status_parser.add_argument("name", nargs="?", help="optional mirror name")
    mirror_status_parser.add_argument(
        "--live",
        action="store_true",
        help="include dispatcher queue, worker, and peer activity snapshots when available",
    )
    mirror_status_parser.add_argument(
        "--verbose",
        action="store_true",
        help="expand live peer and active-download details onto separate lines",
    )
    mirror_status_parser.add_argument(
        "--watch",
        action="store_true",
        help="refresh live sync status until interrupted or the dispatcher finishes",
    )
    mirror_status_parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="watch refresh interval in seconds (default: 1.0)",
    )
    mirror_status_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    mirror_status_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    mirror_status_parser.set_defaults(handler=_handle_mirror_sync_status)

    repo_parser = subparsers.add_parser("repo", help="local repository workflows")
    repo_subparsers = repo_parser.add_subparsers(dest="repo_command")

    repo_create_parser = repo_subparsers.add_parser("create", help="create a local repository")
    repo_create_parser.add_argument("name", help="repository name")
    repo_create_parser.add_argument("--suite", required=True, help="repository suite/distribution")
    repo_create_parser.add_argument("--component", dest="components", action="append", required=True, help="repository component (repeatable)")
    repo_create_parser.add_argument("--architecture", dest="architectures", action="append", required=True, help="repository architecture (repeatable)")
    repo_create_parser.add_argument("--description", help="optional repository description")
    repo_create_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_create_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_create_parser.set_defaults(handler=_handle_repo_create)

    repo_list_parser = repo_subparsers.add_parser("list", help="list local repositories")
    repo_list_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_list_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_list_parser.add_argument(
        "--details",
        action="store_true",
        help="show full details for each repository in text output",
    )
    repo_list_parser.set_defaults(handler=_handle_repo_list)

    repo_show_parser = repo_subparsers.add_parser("show", help="show one local repository")
    repo_show_parser.add_argument("name", help="repository name")
    repo_show_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_show_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_show_parser.set_defaults(handler=_handle_repo_show)

    repo_remove_parser = repo_subparsers.add_parser("remove", help="remove a local repository when it is not referenced by snapshots")
    repo_remove_parser.add_argument("name", help="repository name")
    repo_remove_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_remove_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_remove_parser.set_defaults(handler=_handle_repo_remove)

    repo_import_parser = repo_subparsers.add_parser("import-mirror", help="import current mirror packages into a local repository")
    repo_import_parser.add_argument("name", help="repository name")
    repo_import_parser.add_argument("--from-mirror", required=True, dest="from_mirror", help="source mirror name")
    repo_import_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_import_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_import_parser.set_defaults(handler=_handle_repo_import_mirror)

    repo_add_file_parser = repo_subparsers.add_parser("add-file", help="add a local .deb file to a repository")
    repo_add_file_parser.add_argument("name", help="repository name")
    repo_add_file_parser.add_argument("file", help="path to the .deb file")
    repo_add_file_parser.add_argument("--component", help="repository component override")
    repo_add_file_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_add_file_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_add_file_parser.set_defaults(handler=_handle_repo_add_file)

    repo_remove_package_parser = repo_subparsers.add_parser("remove-package", help="remove package rows from a local repository")
    repo_remove_package_parser.add_argument("name", help="repository name")
    repo_remove_package_parser.add_argument("package_name", help="package name")
    repo_remove_package_parser.add_argument("--version", help="optional package version filter")
    repo_remove_package_parser.add_argument("--architecture", help="optional package architecture filter")
    repo_remove_package_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repo_remove_package_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repo_remove_package_parser.set_defaults(handler=_handle_repo_remove_package)

    snapshot_parser = subparsers.add_parser("snapshot", help="snapshot workflows")
    snapshot_subparsers = snapshot_parser.add_subparsers(dest="snapshot_command")

    snapshot_create_parser = snapshot_subparsers.add_parser("create", help="create an immutable snapshot from a mirror")
    snapshot_create_parser.add_argument("name", help="snapshot name")
    snapshot_create_parser.add_argument("--from-mirror", dest="from_mirror", help="source mirror name")
    snapshot_create_parser.add_argument("--from-repository", dest="from_repository", help="source repository name")
    snapshot_create_parser.add_argument("--description", help="optional snapshot description")
    snapshot_create_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    snapshot_create_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    snapshot_create_parser.set_defaults(handler=_handle_snapshot_create)

    snapshot_list_parser = snapshot_subparsers.add_parser("list", help="list known snapshots")
    snapshot_list_parser.add_argument(
        "--for-mirror",
        dest="for_mirror",
        help="filter snapshots to a mirror selector (concrete mirror name, channel name, or parent mirror name)",
    )
    snapshot_list_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    snapshot_list_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    snapshot_list_parser.add_argument(
        "--details",
        action="store_true",
        help="show full details for each snapshot in text output",
    )
    snapshot_list_parser.set_defaults(handler=_handle_snapshot_list)

    snapshot_show_parser = snapshot_subparsers.add_parser("show", help="show one snapshot")
    snapshot_show_parser.add_argument("name", help="snapshot name")
    snapshot_show_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    snapshot_show_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    snapshot_show_parser.set_defaults(handler=_handle_snapshot_show)

    snapshot_diff_parser = snapshot_subparsers.add_parser("diff", help="diff two snapshots")
    snapshot_diff_parser.add_argument("left", help="left snapshot")
    snapshot_diff_parser.add_argument("right", help="right snapshot")
    snapshot_diff_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    snapshot_diff_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    snapshot_diff_parser.set_defaults(handler=_handle_snapshot_diff)

    snapshot_drop_parser = snapshot_subparsers.add_parser(
        "drop",
        help="remove one or more snapshots when no publication references them",
    )
    snapshot_drop_parser.add_argument(
        "selectors",
        nargs="+",
        help=(
            "snapshot name or source mirror selector "
            "(concrete mirror name, channel name, or parent mirror name)"
        ),
    )
    snapshot_drop_parser.add_argument(
        "--from-mirror",
        dest="from_mirror",
        help="mirror or mirror-group selector to derive snapshot names from the provided suffixes",
    )
    snapshot_drop_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    snapshot_drop_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    snapshot_drop_parser.set_defaults(handler=_handle_snapshot_drop)

    register_publish_commands(subparsers)

    api_parser = subparsers.add_parser("api", help="FastAPI service workflows")
    api_subparsers = api_parser.add_subparsers(dest="api_command")

    api_serve_parser = api_subparsers.add_parser("serve", help="run the AMP FastAPI service")
    api_serve_parser.add_argument("--config", default="amp.toml", help="path to the AMP bootstrap config")
    api_serve_parser.add_argument("--host", help="host interface to bind (defaults to [api].host)")
    api_serve_parser.add_argument("--port", type=int, help="TCP port to bind (defaults to [api].port)")
    api_serve_parser.add_argument("--format", default="text", choices=("text", "json"), help="startup output format")
    api_serve_parser.set_defaults(handler=_handle_api_serve)

    serve_parser = subparsers.add_parser("serve", help="serve the published repository with a Python test server")
    serve_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    serve_parser.add_argument("--host", default="127.0.0.1", help="host interface to bind")
    serve_parser.add_argument("--port", type=int, default=8080, help="TCP port to bind (use 0 for an ephemeral port)")
    serve_parser.add_argument("--format", default="text", choices=("text", "json"), help="startup output format")
    serve_parser.set_defaults(handler=_handle_serve)

    backup_parser = subparsers.add_parser("backup", help="backup and restore workflows")
    backup_subparsers = backup_parser.add_subparsers(dest="backup_command")

    backup_create_parser = backup_subparsers.add_parser("create", help="create a backup of config and SQLite metadata")
    backup_create_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    backup_create_parser.add_argument("--name", help="name a backup to keep it out of automatic pruning")
    backup_create_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    backup_create_parser.set_defaults(handler=_handle_backup_create)

    backup_restore_parser = backup_subparsers.add_parser("restore", help="restore config and SQLite metadata from a backup directory")
    backup_restore_parser.add_argument("backup_dir", help="path to the backup directory")
    backup_restore_parser.add_argument("--config", default="amp.toml", help="target path for the restored AMP TOML config")
    backup_restore_parser.add_argument("--force", action="store_true", help="overwrite existing config and database paths")
    backup_restore_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    backup_restore_parser.set_defaults(handler=_handle_backup_restore)

    reconcile_parser = subparsers.add_parser("reconcile", help="report filesystem-vs-database differences")
    reconcile_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    reconcile_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    reconcile_parser.set_defaults(handler=_handle_reconcile)

    maintenance_parser = subparsers.add_parser("maintenance", help="repair and cleanup workflows")
    maintenance_subparsers = maintenance_parser.add_subparsers(dest="maintenance_command")

    repair_parser = maintenance_subparsers.add_parser("repair", help="repair publication links and clean stale maintenance artifacts")
    repair_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    repair_parser.add_argument("--publication-links", action="store_true", help="repair missing or drifted publication symlinks")
    repair_parser.add_argument("--publication-roots", action="store_true", help="rebase publication roots in the database to the current publish_path/.revisions layout")
    repair_parser.add_argument("--staging", action="store_true", help="remove stale files under publish/.staging")
    repair_parser.add_argument(
        "--temp",
        action="store_true",
        help="remove leftover files under temp_path, preserving dispatcher status reports",
    )
    repair_parser.add_argument("--orphaned-revisions", action="store_true", help="remove revision directories not referenced by publication history")
    repair_parser.add_argument("--stale-operations", action="store_true", help="mark stale running operations as failed when they exceed the lock TTL")
    repair_parser.add_argument("--all", action="store_true", help="apply all supported safe repair actions")
    repair_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    repair_parser.set_defaults(handler=_handle_maintenance_repair)

    verify_parser = subparsers.add_parser("verify", help="run read-only integrity checks")
    verify_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    verify_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    verify_parser.add_argument(
        "--progress",
        action="store_true",
        help="display stage-based progress bars on stderr while verifying",
    )
    verify_parser.set_defaults(handler=_handle_verify)

    db_parser = subparsers.add_parser("db", help="database maintenance workflows")
    db_subparsers = db_parser.add_subparsers(dest="db_command")

    db_cleanup_parser = db_subparsers.add_parser(
        "cleanup",
        help="remove unreferenced pool metadata and optionally scan for orphaned files",
    )
    db_cleanup_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    db_cleanup_parser.add_argument("--dry-run", action="store_true", help="report what would be removed without deleting anything")
    db_cleanup_parser.add_argument(
        "--scan-orphans",
        action="store_true",
        help="walk pool_path for files missing from pool_blobs (slower on large mirrors)",
    )
    db_cleanup_parser.add_argument(
        "--progress",
        action="store_true",
        help="display cleanup progress on stderr and allow responsive Ctrl-C cancellation",
    )
    db_cleanup_parser.add_argument("--verbose", action="store_true", help="include individual cleanup candidates in the output")
    db_cleanup_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    db_cleanup_parser.set_defaults(handler=_handle_db_cleanup)

    db_reset_parser = db_subparsers.add_parser(
        "reset",
        help="preview or execute a destructive database reset and metadata rebuild",
    )
    db_reset_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    db_reset_parser.add_argument(
        "--execute",
        action="store_true",
        help="delete the database and rebuild runtime metadata instead of only previewing the reset",
    )
    db_reset_parser.add_argument(
        "--skip-mirror-sync",
        action="store_true",
        help="reindex pool blobs but skip mirror resync after recreating the database",
    )
    db_reset_parser.add_argument(
        "--progress",
        action="store_true",
        help="display stage-based progress on stderr while executing the reset",
    )
    db_reset_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    db_reset_parser.set_defaults(handler=_handle_db_reset)

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    stdout_stream: TextIO = stdout if stdout is not None else sys.stdout
    stderr_stream: TextIO = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    args: argparse.Namespace | None = None
    raw_argv = list(argv) if argv is not None else sys.argv[1:]

    try:
        if not raw_argv:
            parser.print_help(stdout_stream)
            return int(ExitCode.SUCCESS)
        args = parser.parse_args(raw_argv)
        if not hasattr(args, "handler"):
            raise UsageError("a command is required")
        return int(args.handler(args, stdout=stdout_stream, stderr=stderr_stream))
    except AMPError as exc:
        output_format = getattr(args, "format", "text")
        _write_error(
            stderr_stream,
            output_format,
            exc,
            alert_error=_try_send_failure_alert(args, raw_argv, exc),
        )
        return int(exc.exit_code)
    except Exception as exc:  # pragma: no cover - top-level guard
        output_format = getattr(args, "format", "text")
        error = AMPError(str(exc))
        _write_error(
            stderr_stream,
            output_format,
            error,
            alert_error=_try_send_failure_alert(args, raw_argv, error),
        )
        return int(ExitCode.INTERNAL_ERROR)


def run() -> None:
    raise SystemExit(main())


def _handle_init(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    config_path = Path(args.config).resolve()
    if config_path.exists() and not args.force:
        raise ConfigValidationError(
            [ValidationIssue("config", f"refusing to overwrite existing file: {config_path}")]
        )

    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")

    with open_operation_runtime(
        config_path,
        command="init",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
        log_context={"config_path": str(config_path)},
    ) as runtime:
        storage_summary: BootstrapSummary = bootstrap_storage(runtime.config)
        runtime.logger.info(
            "bootstrap",
            "initialized runtime foundation",
            database_path=str(runtime.config.paths.database_path),
        )

    payload = {
        "message": f"initialized AMP at {config_path}",
        "config_path": str(config_path),
        "created_paths": storage_summary["created_paths"],
        "database": storage_summary,
    }
    text = "\n".join(
        [
            f"Initialized AMP at {config_path}",
            "Created paths:",
            *[f"- {path}" for path in storage_summary["created_paths"]],
            f"Database ready at {storage_summary['database_path']} (schema version {storage_summary['schema_version']})",
        ]
    )
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_install(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    options = collect_install_options(
        install_path=Path(args.path).expanduser() if args.path else None,
        bootstrap_path=Path(args.bootstrap_config).expanduser() if args.bootstrap_config else None,
        export_config_path=Path(args.export_config).expanduser() if args.export_config else None,
        data_root=Path(args.data_root).expanduser() if args.data_root else None,
        enable_api=True if args.enable_api else None,
        api_host=args.api_host,
        api_port=args.api_port,
        user_systemd_dir=Path(args.user_systemd_dir).expanduser() if args.user_systemd_dir else None,
        automation_script_path=(
            Path(args.automation_script_path).expanduser()
            if args.automation_script_path
            else None
        ),
        automation_timer_frequency=args.automation_timer_frequency,
        automation_timer_time=args.automation_timer_time,
        automation_timer_on_calendar=args.automation_timer_on_calendar,
        nginx_config_path=Path(args.nginx_config_path).expanduser() if args.nginx_config_path else None,
        nginx_server_name=args.nginx_server_name,
        nginx_protocol=args.nginx_protocol,
        interactive=not bool(args.non_interactive),
        input_stream=sys.stdin,
        output_stream=stdout,
    )
    payload = run_installer(options)
    payload["message"] = f"installed AMP bootstrap artifacts at {payload['bootstrap_path']}"
    text_lines = [
        f"Installed AMP bootstrap artifacts at {payload['bootstrap_path']}",
        f"Export config: {payload['export_config_path']}",
        f"Database: {payload['database_path']}",
    ]
    written_artifacts = payload.get("written_artifacts", [])
    if isinstance(written_artifacts, list) and written_artifacts:
        text_lines.extend(["Additional artifacts:"] + [f"- {artifact}" for artifact in written_artifacts])
    notices = cast(list[str], payload.get("notices", []))
    text_lines.extend(f"Notice: {notice}" for notice in notices)
    next_steps = payload.get("next_steps", [])
    if isinstance(next_steps, list) and next_steps:
        text_lines.extend(["Next steps:"] + [f"- {step}" for step in next_steps])
    _write_success(stdout, args.format, payload, "\n".join(text_lines))
    return ExitCode.SUCCESS


def _handle_uninstall(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config_path = resolve_uninstall_config_path(
        Path(args.config).expanduser() if args.config else None,
        install_path=Path(args.path).expanduser() if args.path else None,
    )
    payload = run_uninstall(
        UninstallOptions(config_path=config_path, execute=bool(args.execute))
    )
    payload["message"] = (
        f"removed AMP runtime for {config_path}"
        if args.execute
        else f"uninstall plan generated for {config_path}"
    )
    text_lines = [
        "Removed AMP runtime files"
        if args.execute
        else "Generated AMP uninstall plan",
        f"Config: {config_path}",
        f"Data root: {payload['data_root']}",
    ]
    publication_names = payload.get("publication_names", [])
    if isinstance(publication_names, list) and publication_names:
        text_lines.extend(
            ["Publications detected before removal:"] + [f"- {name}" for name in publication_names]
        )
    if not args.execute:
        existing_dirs = payload.get("existing_directory_targets", [])
        existing_files = payload.get("existing_file_targets", [])
        unit_names = payload.get("unit_names_to_deactivate", [])
        if isinstance(unit_names, list) and unit_names:
            text_lines.extend(["Units to deactivate:"] + [f"- {name}" for name in unit_names])
        if isinstance(existing_dirs, list) and existing_dirs:
            text_lines.extend(
                ["Directory targets:"] + [f"- {entry}" for entry in existing_dirs]
            )
        if isinstance(existing_files, list) and existing_files:
            text_lines.extend(["File targets:"] + [f"- {entry}" for entry in existing_files])
        if payload.get("requires_confirmation"):
            text_lines.append("Re-run with --execute to confirm this destructive uninstall.")
    else:
        removed_dirs = payload.get("removed_directory_targets", [])
        removed_files = payload.get("removed_file_targets", [])
        removed_publish_entries = payload.get("removed_publish_entries", [])
        deactivated_units = payload.get("deactivated_units", [])
        if isinstance(deactivated_units, list) and deactivated_units:
            text_lines.extend(["Deactivated units:"] + [f"- {name}" for name in deactivated_units])
        if isinstance(removed_publish_entries, list) and removed_publish_entries:
            text_lines.extend(
                ["Pre-cleaned published entries:"] + [f"- {entry}" for entry in removed_publish_entries]
            )
        if isinstance(removed_dirs, list) and removed_dirs:
            text_lines.extend(["Removed directories:"] + [f"- {entry}" for entry in removed_dirs])
        if isinstance(removed_files, list) and removed_files:
            text_lines.extend(["Removed files:"] + [f"- {entry}" for entry in removed_files])
    _write_success(stdout, args.format, payload, "\n".join(text_lines))
    return ExitCode.SUCCESS


def _handle_config_validate(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config_path = Path(args.config).resolve()
    config = load_existing_config(config_path)
    payload = {"message": "configuration is valid", "config_path": str(config_path), "mirror_count": len(config.mirrors)}
    text = f"Configuration is valid: {config_path} (mirrors: {len(config.mirrors)})"
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_config_show(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config_path = Path(args.config).resolve()
    config = load_existing_config(config_path)
    payload = config_to_dict(config, redact=True)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_config_import(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    payload = sync_imported_deployment_artifacts(
        Path(args.config).resolve(),
        source_path=Path(args.file_path).resolve() if args.file_path else None,
    )
    payload["message"] = f"imported config into {payload['database_path']}"
    text = "\n".join(
        [
            f"Imported config into {payload['database_path']}",
            f"Source file: {payload['imported_from']}",
            f"Mirrors: {payload['mirror_count']}",
            (
                "Deployment artifacts: "
                f"{len(cast(list[str], payload['written_artifacts']))} written, "
                f"{len(cast(list[str], payload['removed_artifacts']))} removed"
            ),
            "Notices:",
            *[f"- {notice}" for notice in cast(list[str], payload["deployment_notices"])],
        ]
    )
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_config_export(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    payload = export_effective_config(
        Path(args.config).resolve(),
        target_path=Path(args.file_path).resolve() if args.file_path else None,
    )
    payload["message"] = f"exported config to {payload['exported_to']}"
    text = "\n".join(
        [
            f"Exported config to {payload['exported_to']}",
            f"Database: {payload['database_path']}",
        ]
    )
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_config_sync(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    direction = "from-file" if bool(args.from_file) else "to-file"
    if direction == "from-file":
        payload = sync_imported_deployment_artifacts(
            Path(args.config).resolve(),
            source_path=Path(args.file_path).resolve() if args.file_path else None,
        )
        payload["direction"] = "from-file"
        target_description = f"Source file: {payload['imported_from']}"
        message = f"synced config from file into {payload['database_path']}"
        text_lines = [
            message[0].upper() + message[1:],
            target_description,
            (
                "Deployment artifacts: "
                f"{len(cast(list[str], payload['written_artifacts']))} written, "
                f"{len(cast(list[str], payload['removed_artifacts']))} removed"
            ),
            "Notices:",
            *[f"- {notice}" for notice in cast(list[str], payload["deployment_notices"])],
        ]
    else:
        payload = sync_effective_config(
            Path(args.config).resolve(),
            direction=direction,
            file_path=Path(args.file_path).resolve() if args.file_path else None,
        )
        target_description = f"Exported to: {payload['exported_to']}"
        message = f"synced config from {payload['database_path']} to file"
        text_lines = [
            message[0].upper() + message[1:],
            target_description,
        ]
    payload["message"] = message
    text = "\n".join(text_lines)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_mirror_create(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="mirror.create",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        payload = create_mirror(
            config_path=runtime.config_path,
            definition=_build_mirror_definition(args),
            logger=runtime.logger,
        )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_mirror_list(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        sync_mirrors(connection, config.mirrors)
        mirror_states = list(get_mirror_states(connection))
    finally:
        connection.close()

    mirrors = [_mirror_state_payload(config, mirror) for mirror in mirror_states]
    payload = {"mirrors": mirrors}
    if args.format == "text":
        text = _render_mirror_list_text(mirrors, details=args.details)
    else:
        text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_mirror_show(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        sync_mirrors(connection, config.mirrors)
        selected_names = _resolve_mirror_selector(config, args.name, allow_group=True)
        mirrors = [
            get_mirror_state(connection, mirror_name)
            for mirror_name in selected_names
        ]
    finally:
        connection.close()

    if any(mirror is None for mirror in mirrors):
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{args.name}'")])

    if len(mirrors) == 1:
        payload = _mirror_state_payload(config, mirrors[0])  # type: ignore[arg-type]
    else:
        payload = {
            "mirrors": [
                _mirror_state_payload(config, mirror)
                for mirror in mirrors
                if mirror is not None
            ]
        }
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_mirror_sync(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    return _run_mirror_sync(args, stdout=stdout, stderr=stderr, command_name="mirror.sync")


def _handle_mirror_update(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    return _run_mirror_sync(args, stdout=stdout, stderr=stderr, command_name="mirror.update")


def _handle_mirror_edit(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="mirror.edit",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
        log_context={"mirror": args.name},
    ) as runtime:
        payload = edit_mirror(
            config_path=runtime.config_path,
            mirror_name=args.name,
            mutation=_build_mirror_mutation(args),
            logger=runtime.logger,
        )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_mirror_drop(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="mirror.drop",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"mirror": args.name},
    ) as runtime:
        payload = drop_mirror(
            config_path=runtime.config_path,
            mirror_name=args.name,
            force=bool(args.force),
            logger=runtime.logger,
        )

    text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_mirror_purge(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="mirror.purge",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"mirror_selector": ",".join(args.selectors)},
    ) as runtime:
        payload = purge_mirrors(
            config_path=runtime.config_path,
            selectors=list(args.selectors),
            execute=bool(args.execute),
            switch_publications=bool(args.switch_publications),
            drop_publications_with_no_snapshots=bool(args.drop_publications),
            logger=runtime.logger,
        )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_repo_create(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="repo.create",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"repository": args.name},
    ) as runtime:
        payload = create_repository(
            runtime.config,
            name=args.name,
            suite=args.suite,
            components=args.components,
            architectures=args.architectures,
            description=args.description,
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_repo_list(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    repositories = list_repositories(config)
    payload = {"repositories": repositories}
    if args.format == "text":
        text = _render_collection_list_text(
            "repositories",
            repositories,
            details=args.details,
            summary_renderer=_render_repository_list_summary,
        )
    else:
        text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_repo_show(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    payload = show_repository(config, args.name)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_repo_remove(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="repo.remove",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"repository": args.name},
    ) as runtime:
        payload = remove_repository(runtime.config, name=args.name, logger=runtime.logger)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_repo_import_mirror(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="repo.import_mirror",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"repository": args.name},
    ) as runtime:
        payload = import_mirror_packages(
            runtime.config,
            repository_name=args.name,
            mirror_name=args.from_mirror,
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_repo_add_file(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="repo.add_file",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"repository": args.name},
    ) as runtime:
        payload = add_package_file(
            runtime.config,
            repository_name=args.name,
            file_path=Path(args.file).resolve(),
            component=args.component,
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_repo_remove_package(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="repo.remove_package",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"repository": args.name},
    ) as runtime:
        payload = remove_repository_package(
            runtime.config,
            repository_name=args.name,
            package_name=args.package_name,
            version=args.version,
            architecture=args.architecture,
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_snapshot_create(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="snapshot.create",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"snapshot": args.name},
    ) as runtime:
        if args.from_mirror and not args.from_repository:
            selected_mirrors = _resolve_mirror_selector(
                runtime.config,
                args.from_mirror,
                allow_group=True,
            )
            if len(selected_mirrors) == 1:
                payload = create_snapshot(
                    runtime.config,
                    name=args.name,
                    source_mirror=selected_mirrors[0],
                    source_repository=args.from_repository,
                    description=args.description,
                    logger=runtime.logger,
                )
            else:
                existing_snapshot_names = {
                    snapshot["name"] for snapshot in list_snapshots(runtime.config)
                }
                generated_names = [
                    snapshot_name_for_mirror(mirror_name, args.name)
                    for mirror_name in selected_mirrors
                ]
                duplicates = [
                    generated_name
                    for generated_name in generated_names
                    if generated_name in existing_snapshot_names
                ]
                if duplicates:
                    duplicate_list = ", ".join(duplicates)
                    raise ConfigValidationError(
                        [
                            ValidationIssue(
                                "snapshot.name",
                                f"generated snapshot names already exist: {duplicate_list}",
                            )
                        ]
                    )
                created = [
                    create_snapshot(
                        runtime.config,
                        name=snapshot_name_for_mirror(mirror_name, args.name),
                        source_mirror=mirror_name,
                        source_repository=None,
                        description=args.description,
                        logger=runtime.logger,
                    )
                    for mirror_name in selected_mirrors
                ]
                payload = {
                    "snapshot_suffix": args.name,
                    "snapshots_created": len(created),
                    "snapshots": created,
                }
        else:
            payload = create_snapshot(
                runtime.config,
                name=args.name,
                source_mirror=args.from_mirror,
                source_repository=args.from_repository,
                description=args.description,
                logger=runtime.logger,
            )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_snapshot_list(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    selected_mirrors = (
        _resolve_mirror_selector(config, str(args.for_mirror), allow_group=True)
        if args.for_mirror
        else None
    )
    snapshots = list_snapshots(config, mirror_names=selected_mirrors)
    payload: dict[str, object] = {"snapshots": snapshots}
    if args.for_mirror:
        payload["mirror_selector"] = str(args.for_mirror)
        payload["selected_mirrors"] = selected_mirrors or []
    if args.format == "text":
        text = _render_collection_list_text(
            "snapshots",
            snapshots,
            details=args.details,
            summary_renderer=_render_snapshot_list_summary,
            context_lines=_mirror_selector_context_lines(args.for_mirror, selected_mirrors),
            detail_payload=payload,
        )
    else:
        text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_snapshot_show(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    payload = show_snapshot(config, args.name)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_snapshot_diff(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    payload = diff_snapshots(config, args.left, args.right)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_snapshot_drop(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    config = load_bootstrapped_config(Path(args.config).resolve())
    selectors = _selected_snapshot_drop_selectors(config, args)
    with open_operation_runtime(
        Path(args.config),
        command="snapshot.drop",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"snapshot_selector": ",".join(selectors)},
    ) as runtime:
        payload = drop_snapshots(
            runtime.config,
            selectors=selectors,
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _build_mirror_sync_status_payload(
    config: AppConfig,
    *,
    name: str | None,
    include_dispatcher_status: bool,
    reconcile_config: bool = True,
) -> dict[str, object]:
    connection = (
        connect_database(config.paths.database_path, config.integrity)
        if reconcile_config
        else connect_database_readonly(config.paths.database_path, config.integrity)
    )
    try:
        if reconcile_config:
            apply_migrations(connection)
            sync_mirrors(connection, config.mirrors)
        selected_names = (
            _resolve_mirror_selector(config, name, allow_group=True)
            if name
            else sorted(config.mirrors)
        )
        state_by_name = {mirror.name: mirror for mirror in get_mirror_states(connection)}
        entries = [
            _mirror_state_payload(
                config,
                state_by_name[mirror_name]
                if mirror_name in state_by_name
                else _mirror_state_from_config(config, mirror_name),
                include_dispatcher_status=include_dispatcher_status,
            )
            for mirror_name in selected_names
        ]
        if name and len(entries) == 1:
            return entries[0]
        return {"mirrors": entries}
    finally:
        connection.close()


def _handle_mirror_sync_status(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    include_dispatcher_status = bool(args.live or args.watch or args.verbose)
    config = (
        load_existing_config(Path(args.config).resolve())
        if include_dispatcher_status
        else load_bootstrapped_config(Path(args.config).resolve())
    )
    if args.watch and args.format != "text":
        raise UsageError("--watch requires --format text")
    if args.interval <= 0:
        raise UsageError("--interval must be greater than zero")
    if not args.watch:
        payload = _build_mirror_sync_status_payload(
            config,
            name=args.name,
            include_dispatcher_status=include_dispatcher_status,
            reconcile_config=not include_dispatcher_status,
        )
        text = (
            _render_mirror_sync_status_text(payload, verbose=bool(args.verbose))
            if args.format == "text" and include_dispatcher_status
            else json.dumps(payload, indent=2, sort_keys=True)
        )
        _write_success(stdout, args.format, payload, text)
        return ExitCode.SUCCESS

    saw_dispatcher_status = False
    terminal_watch_frames = 0
    first_frame = True
    try:
        while True:
            payload = _build_mirror_sync_status_payload(
                config,
                name=args.name,
                include_dispatcher_status=True,
                reconcile_config=False,
            )
            _write_sync_status_watch_frame(
                stdout,
                _render_mirror_sync_status_text(payload, verbose=bool(args.verbose)),
                first_frame=first_frame,
            )
            first_frame = False
            dispatcher_statuses = _collect_dispatcher_statuses(payload)
            active_dispatcher_statuses = [
                status
                for status in dispatcher_statuses
                if str(status.get("status")) not in {"completed", "failed"}
            ]
            if active_dispatcher_statuses:
                saw_dispatcher_status = True
                terminal_watch_frames = 0
            elif dispatcher_statuses:
                saw_dispatcher_status = True
                terminal_watch_frames += 1
                if terminal_watch_frames >= 2:
                    break
            elif saw_dispatcher_status:
                terminal_watch_frames += 1
                if terminal_watch_frames >= 2:
                    break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        if stdout.isatty():
            stdout.write("\n")
            stdout.flush()
        return ExitCode.SUCCESS
    return ExitCode.SUCCESS


def _handle_api_serve(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    config_path = Path(args.config).resolve()
    config = load_effective_config_readonly(config_path)
    host = args.host or config.api.host
    port = int(args.port) if args.port is not None else int(config.api.port)
    payload = {
        "config_path": str(config_path),
        "host": host,
        "port": port,
        "url": f"http://{host}:{port}/api",
    }
    text = "\n".join(
        [
            f"Starting AMP API at http://{host}:{port}/api",
            f"Config: {config_path}",
            "Press Ctrl-C to stop.",
        ]
    )
    _write_success(stdout, args.format, payload, text)
    serve_api(config_path, host=host, port=port)
    return ExitCode.SUCCESS


def _handle_serve(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    server = None
    with open_operation_runtime(
        Path(args.config),
        command="serve",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        server, state = create_test_server(
            runtime.config,
            host=args.host,
            port=int(args.port),
        )
        payload = state.to_dict()
        runtime.logger.warning(
            "serve",
            "python test server is not for production use",
            host=state.host,
            port=state.port,
        )
        runtime.logger.info(
            "serve",
            "starting test server",
            directory=state.directory,
            host=state.host,
            port=state.port,
            url=state.url,
        )
        text = "\n".join(
            [
                NON_PRODUCTION_WARNING,
                f"Serving {state.directory}",
                f"URL: {state.url}",
                "Press Ctrl-C to stop.",
            ]
        )
        _write_success(stdout, args.format, payload, text)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if server is not None:
                server.server_close()
                runtime.logger.info("serve", "stopped test server")
    return ExitCode.SUCCESS


def _handle_backup_create(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    log_context = {"backup_name": args.name} if args.name else None
    with open_operation_runtime(
        Path(args.config),
        command="backup.create",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
        log_context=log_context,
    ) as runtime:
        payload = create_backup(
            runtime.config,
            config_path=runtime.config_path,
            name=args.name,
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_backup_restore(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    payload = restore_backup(
        backup_dir=Path(args.backup_dir).resolve(),
        target_config_path=Path(args.config).resolve(),
        force=args.force,
    )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_reconcile(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="reconcile",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        payload = run_reconcile(runtime.config, logger=runtime.logger)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return _payload_exit_code(payload)


def _handle_maintenance_repair(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    repair_all = bool(args.all)
    with open_operation_runtime(
        Path(args.config),
        command="maintenance.repair",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        payload = run_repair(
            runtime.config,
            repair_publication_links=repair_all or bool(args.publication_links),
            repair_publication_roots=repair_all or bool(args.publication_roots),
            clean_staging=repair_all or bool(args.staging),
            clean_temp=repair_all or bool(args.temp),
            prune_orphaned_revisions=repair_all or bool(args.orphaned_revisions),
            repair_stale_operations=repair_all or bool(args.stale_operations),
            logger=runtime.logger,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return _payload_exit_code(payload)


def _handle_verify(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="verify",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        payload = run_verify(
            runtime.config,
            logger=runtime.logger,
            progress=runtime.progress(enabled=bool(getattr(args, "progress", False))),
        )
    text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_db_cleanup(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="db.cleanup",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        payload = run_db_cleanup(
            runtime.config,
            dry_run=bool(args.dry_run),
            verbose=bool(args.verbose),
            scan_orphans=bool(args.scan_orphans),
            logger=runtime.logger,
            progress=runtime.progress(enabled=bool(getattr(args, "progress", False))),
        )
    text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_db_reset(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="db.reset",
        bootstrapped=False,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        payload = run_db_reset(
            runtime.config,
            execute=bool(args.execute),
            sync_mirror_metadata=not bool(args.skip_mirror_sync),
            logger=runtime.logger,
            progress=runtime.progress(enabled=bool(getattr(args, "progress", False))),
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _run_mirror_sync(
    args: argparse.Namespace,
    *,
    stdout: TextIO,
    stderr: TextIO,
    command_name: str,
) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command=command_name,
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"mirror": args.name},
    ) as runtime:
        selected_names = _resolve_mirror_selector(runtime.config, args.name, allow_group=True)
        progress = runtime.progress(enabled=bool(getattr(args, "progress", False)))
        detail_logger = runtime.detail_logger()
        results = [
            sync_mirror(
                runtime.config,
                mirror_name,
                runtime.logger,
                progress=progress,
                detail_logger=detail_logger,
            )
            for mirror_name in selected_names
        ]

    if len(results) == 1:
        payload = results[0]
    else:
        payload = {
            "mirror_selector": args.name,
            "mirrors_synced": len(results),
            "package_count": sum(cast(int, result["package_count"]) for result in results),
            "source_package_count": sum(
                cast(int, result["source_package_count"]) for result in results
            ),
            "downloaded_blob_count": sum(
                cast(int, result["downloaded_blob_count"]) for result in results
            ),
            "downloaded_source_blob_count": sum(
                cast(int, result["downloaded_source_blob_count"]) for result in results
            ),
            "bytes_transferred": sum(cast(int, result["bytes_transferred"]) for result in results),
            "mirrors": results,
        }
    text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _build_mirror_definition(args: argparse.Namespace) -> MirrorDefinition:
    headers = _parse_headers(args.headers, field_path="mirror.header")
    transport = args.transport
    if transport is None:
        transport = str(urlparse(args.source_urls[0]).scheme or "https").lower()
    suites = tuple(args.suites)
    return MirrorDefinition(
        name=args.name,
        sources=build_mirror_sources(args.source_urls),
        suites=suites,
        suite_is_list=len(suites) > 1,
        components=tuple(args.components),
        architectures=tuple(args.architectures),
        security_url=args.security_url,
        leader_url=args.leader_url,
        verify_signatures=not bool(args.ignore_signatures),
        trusted_keyring=Path(args.trusted_keyring) if args.trusted_keyring else None,
        gpgv_binary=args.gpgv_binary,
        include_sources=bool(args.include_sources),
        transport=transport,
        connect_timeout=args.connect_timeout,
        read_timeout=args.read_timeout,
        retry_count=args.retry_count,
        headers=headers,
    )


def _build_mirror_mutation(args: argparse.Namespace) -> MirrorMutation:
    if args.verify_signatures and args.ignore_signatures:
        raise UsageError("choose only one of --verify-signatures or --ignore-signatures")
    if args.include_sources and args.exclude_sources:
        raise UsageError("choose only one of --with-sources or --without-sources")
    if args.clear_keyring and args.trusted_keyring:
        raise UsageError("choose only one of --keyring/--trusted-keyring or --clear-keyring")
    if args.clear_leader_url and args.leader_url is not None:
        raise UsageError("choose only one of --leader-url or --clear-leader-url")
    if args.clear_security_url and args.security_url is not None:
        raise UsageError("choose only one of --security-url or --clear-security-url")
    if args.clear_headers and args.headers:
        raise UsageError("choose only one of --header or --clear-headers")
    if args.clear_connect_timeout and args.connect_timeout is not None:
        raise UsageError("choose only one of --connect-timeout or --clear-connect-timeout")
    if args.clear_read_timeout and args.read_timeout is not None:
        raise UsageError("choose only one of --read-timeout or --clear-read-timeout")
    if args.clear_retry_count and args.retry_count is not None:
        raise UsageError("choose only one of --retry-count or --clear-retry-count")

    verify_signatures: object = UNSET
    if args.verify_signatures:
        verify_signatures = True
    elif args.ignore_signatures:
        verify_signatures = False

    include_sources: object = UNSET
    if args.include_sources:
        include_sources = True
    elif args.exclude_sources:
        include_sources = False

    trusted_keyring: object = UNSET
    if args.trusted_keyring is not None:
        trusted_keyring = Path(args.trusted_keyring)
    elif args.clear_keyring:
        trusted_keyring = None

    security_url: object = UNSET
    if args.security_url is not None:
        security_url = args.security_url
    elif args.clear_security_url:
        security_url = None

    leader_url: object = UNSET
    if args.leader_url is not None:
        leader_url = args.leader_url
    elif args.clear_leader_url:
        leader_url = None

    headers: object = UNSET
    if args.headers is not None:
        headers = _parse_headers(args.headers, field_path="mirror.header")
    elif args.clear_headers:
        headers = {}

    mutation = MirrorMutation(
        sources=_build_cli_mirror_sources(args.source_urls, args.clear_sources),
        components=tuple(args.components) if args.components is not None else UNSET,
        architectures=tuple(args.architectures) if args.architectures is not None else UNSET,
        security_url=security_url,
        leader_url=leader_url,
        verify_signatures=verify_signatures,
        trusted_keyring=trusted_keyring,
        gpgv_binary=args.gpgv_binary if args.gpgv_binary is not None else UNSET,
        include_sources=include_sources,
        transport=args.transport if args.transport is not None else UNSET,
        connect_timeout=_optional_cli_int(args.connect_timeout, args.clear_connect_timeout),
        read_timeout=_optional_cli_int(args.read_timeout, args.clear_read_timeout),
        retry_count=_optional_cli_int(args.retry_count, args.clear_retry_count),
        headers=headers,
    )
    if all(value is UNSET for value in mutation.__dict__.values()):
        raise UsageError("at least one mirror setting must be changed")
    return mutation


def _optional_cli_int(value: int | None, clear: bool) -> object:
    if value is not None:
        return value
    if clear:
        return None
    return UNSET


def _build_cli_mirror_sources(
    source_urls: list[str] | None,
    clear_sources: bool,
) -> object:
    if source_urls is not None:
        return build_mirror_sources(source_urls)
    if clear_sources:
        return ()
    return UNSET


def _parse_headers(values: list[str] | None, *, field_path: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for value in values or []:
        if "=" not in value:
            raise ConfigValidationError(
                [ValidationIssue(field_path, f"expected KEY=VALUE header override, got '{value}'")]
            )
        key, header_value = value.split("=", 1)
        key = key.strip()
        if not key:
            raise ConfigValidationError(
                [ValidationIssue(field_path, "header name must not be empty")]
            )
        parsed[key] = header_value
    return parsed


def _selected_snapshot_drop_selectors(
    config: AppConfig,
    args: argparse.Namespace,
) -> list[str]:
    selectors = list(args.selectors)
    if not args.from_mirror:
        return selectors
    selected_mirrors = _resolve_mirror_selector(config, str(args.from_mirror), allow_group=True)
    derived_snapshots: list[str] = []
    seen: set[str] = set()
    for suffix in selectors:
        for mirror_name in selected_mirrors:
            snapshot_name = snapshot_name_for_mirror(mirror_name, suffix)
            if snapshot_name in seen:
                continue
            seen.add(snapshot_name)
            derived_snapshots.append(snapshot_name)
    return derived_snapshots


def _mirror_state_payload(
    config: AppConfig,
    mirror: Any,
    *,
    include_dispatcher_status: bool = False,
) -> dict[str, object]:
    entry = mirror.to_dict() if hasattr(mirror, "to_dict") else dict(mirror)
    settings = config.mirrors.get(str(entry["name"]))
    entry["parent_name"] = settings.parent_name if settings is not None else None
    entry["channel_name"] = settings.channel_name if settings is not None else None
    entry["leader_url"] = settings.leader_url if settings is not None else None
    if include_dispatcher_status:
        entry["dispatcher_status"] = load_dispatcher_status(config, str(entry["name"]))
    return entry


def _mirror_state_from_config(config: AppConfig, mirror_name: str) -> dict[str, object]:
    settings = config.mirrors.get(mirror_name)
    if settings is None:
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")])
    return {
        "name": mirror_name,
        "sources": [{"url": source.url} for source in settings.sources],
        "security_url": settings.security_url,
        "leader_url": settings.leader_url,
        "suite": settings.suite,
        "components": list(settings.components),
        "architectures": list(settings.architectures),
        "transport": settings.transport,
        "verify_signatures": settings.verify_signatures,
        "include_sources": settings.include_sources,
        "last_sync_status": "never",
        "last_synced_at": None,
        "last_failure_at": None,
        "last_error": None,
        "package_count": 0,
        "bytes_transferred": 0,
        "integrity_status": "unknown",
        "upstream_release_sha256": None,
        "suite_cohorts": [],
    }


def _mirror_sync_status_entries(payload: dict[str, object]) -> list[dict[str, object]]:
    mirrors = payload.get("mirrors")
    if isinstance(mirrors, list):
        return cast(list[dict[str, object]], mirrors)
    return [payload]


def _collect_dispatcher_statuses(payload: dict[str, object]) -> list[dict[str, object]]:
    statuses: list[dict[str, object]] = []
    for entry in _mirror_sync_status_entries(payload):
        dispatcher_status = entry.get("dispatcher_status")
        if isinstance(dispatcher_status, dict):
            statuses.append(dispatcher_status)
    return statuses


def _write_sync_status_watch_frame(
    stream: TextIO,
    text: str,
    *,
    first_frame: bool,
) -> None:
    if stream.isatty():
        stream.write("\x1b[2J\x1b[H" if first_frame else "\x1b[H\x1b[J")
        stream.write(text.rstrip() + "\n")
        stream.flush()
        return
    if not first_frame:
        stream.write("\n")
    stream.write(text.rstrip() + "\n")
    stream.flush()


def _render_mirror_sync_status_text(
    payload: dict[str, object], *, verbose: bool = False
) -> str:
    entries = _mirror_sync_status_entries(payload)
    if any(isinstance(entry.get("dispatcher_status"), dict) for entry in entries):
        return "\n\n".join(
            _render_live_dispatcher_status(entry, verbose=verbose) for entry in entries
        )
    return _render_mirror_list_details(entries)


def _render_live_dispatcher_status(
    entry: dict[str, object], *, verbose: bool = False
) -> str:
    name = str(entry["name"])
    sync_state = str(entry.get("last_sync_status") or "unknown")
    dispatcher_status = entry.get("dispatcher_status")
    if not isinstance(dispatcher_status, dict):
        return f"{name} | sync={sync_state} | dispatcher=unavailable"

    phase = str(dispatcher_status.get("phase") or "unknown")
    status = str(dispatcher_status.get("status") or "unknown")
    queue = dispatcher_status.get("queue")
    queue_dict = queue if isinstance(queue, dict) else {}
    workers = dispatcher_status.get("workers")
    workers_dict = workers if isinstance(workers, dict) else {}
    total_files = _coerce_int(queue_dict.get("total_files"))
    completed_files = _coerce_int(queue_dict.get("completed_files"))
    active_files = _coerce_int(queue_dict.get("active_files"))
    remaining_files = _coerce_int(queue_dict.get("remaining_files"))
    total_bytes = _coerce_int(queue_dict.get("total_bytes"))
    remaining_bytes = _coerce_int(queue_dict.get("remaining_bytes"))
    completed_bytes = max(0, total_bytes - remaining_bytes)
    active_workers = _coerce_int(workers_dict.get("active"))
    worker_limit = _coerce_int(workers_dict.get("limit"))
    peers = dispatcher_status.get("peers")
    peer_entries = peers if isinstance(peers, list) else []

    line_one = (
        f"{name} | sync={sync_state} dispatcher={status}/{phase} | "
        f"files {completed_files}/{total_files} done, {active_files} active, {remaining_files} left | "
        f"bytes {_format_byte_count(completed_bytes)}/{_format_byte_count(total_bytes)}, "
        f"{_format_byte_count(remaining_bytes)} left | workers {active_workers}/{worker_limit}"
    )
    line_two = (
        f"  peers {_render_live_peer_summary(peer_entries)} | "
        f"active {_render_live_active_summary(peer_entries)}"
    )
    if not verbose:
        return "\n".join((line_one, line_two))

    lines = [line_one, "  peers:"]
    lines.extend(_render_live_peer_detail_lines(peer_entries))
    lines.append("  active:")
    lines.extend(_render_live_active_detail_lines(peer_entries))
    return "\n".join(lines)


def _render_live_peer_summary(peer_entries: list[object]) -> str:
    if not peer_entries:
        return "none"
    summaries: list[str] = []
    for peer_entry in peer_entries:
        if not isinstance(peer_entry, dict):
            continue
        peer_name = str(peer_entry.get("peer_name") or "unknown")
        active_transfers = _coerce_int(peer_entry.get("active_transfers"))
        inflight_bytes = _coerce_int(peer_entry.get("inflight_bytes"))
        if active_transfers > 0:
            summaries.append(f"{peer_name} {active_transfers}/{_format_byte_count(inflight_bytes)} left")
        else:
            summaries.append(f"{peer_name} idle")
    return ", ".join(summaries) if summaries else "none"


def _render_live_active_summary(peer_entries: list[object]) -> str:
    active_entries: list[str] = []
    more_count = 0
    for peer_entry in peer_entries:
        if not isinstance(peer_entry, dict):
            continue
        peer_name = str(peer_entry.get("peer_name") or "unknown")
        active_downloads = peer_entry.get("active_downloads")
        if not isinstance(active_downloads, list):
            continue
        for active_download in active_downloads:
            if not isinstance(active_download, dict):
                continue
            remaining = max(
                0,
                _coerce_int(active_download.get("expected_size"))
                - _coerce_int(active_download.get("downloaded_bytes")),
            )
            summary = (
                f"{peer_name}:{_shorten_path(str(active_download.get('artifact_relative_path') or 'unknown'))} "
                f"{_format_byte_count(remaining)} left"
            )
            if len(active_entries) < 2:
                active_entries.append(summary)
            else:
                more_count += 1
    if not active_entries:
        return "none"
    if more_count:
        active_entries.append(f"+{more_count} more")
    return ", ".join(active_entries)


def _render_live_peer_detail_lines(peer_entries: list[object]) -> list[str]:
    lines: list[str] = []
    for peer_entry in peer_entries:
        if not isinstance(peer_entry, dict):
            continue
        peer_name = str(peer_entry.get("peer_name") or "unknown")
        active_transfers = _coerce_int(peer_entry.get("active_transfers"))
        inflight_bytes = _coerce_int(peer_entry.get("inflight_bytes"))
        completed_files = _coerce_int(peer_entry.get("completed_files"))
        lines.append(
            "    - "
            f"{peer_name} | active={active_transfers} | left={_format_byte_count(inflight_bytes)} | "
            f"completed={completed_files}"
        )
    if not lines:
        return ["    - none"]
    return lines


def _render_live_active_detail_lines(peer_entries: list[object]) -> list[str]:
    lines: list[str] = []
    for peer_entry in peer_entries:
        if not isinstance(peer_entry, dict):
            continue
        peer_name = str(peer_entry.get("peer_name") or "unknown")
        active_downloads = peer_entry.get("active_downloads")
        if not isinstance(active_downloads, list):
            continue
        for active_download in active_downloads:
            if not isinstance(active_download, dict):
                continue
            expected_size = _coerce_int(active_download.get("expected_size"))
            downloaded_bytes = _coerce_int(active_download.get("downloaded_bytes"))
            remaining = max(0, expected_size - downloaded_bytes)
            lines.append(
                "    - "
                f"{peer_name} | {str(active_download.get('artifact_relative_path') or 'unknown')} | "
                f"downloaded={_format_byte_count(downloaded_bytes)} | "
                f"left={_format_byte_count(remaining)}"
            )
    if not lines:
        return ["    - none"]
    return lines


def _shorten_path(path: str) -> str:
    if "/" not in path:
        return path
    head, tail = path.rsplit("/", 1)
    if len(head) <= 20:
        return path
    return f".../{tail}"


def _coerce_int(value: object) -> int:
    return value if isinstance(value, int) else 0


def _format_byte_count(value: int) -> str:
    if value < 1024:
        return f"{value} B"
    size = float(value)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024.0
        if size < 1024.0 or unit == "TiB":
            return f"{size:.1f} {unit}"
    return f"{value} B"


def _render_mirror_list_text(
    mirrors: list[dict[str, object]],
    *,
    details: bool,
) -> str:
    return _render_collection_list_text(
        "mirrors",
        mirrors,
        details=details,
        summary_renderer=_render_mirror_list_summary,
        detail_renderer=_render_mirror_list_details,
    )


def _render_mirror_list_summary(entry: dict[str, object]) -> str:
    return _render_summary_entry(
        str(entry["name"]),
        ("parent", entry.get("parent_name")),
        ("channel", entry.get("channel_name")),
        ("suite", entry.get("suite")),
        ("transport", entry.get("transport")),
        ("leader", entry.get("leader_url")),
        ("sync", entry.get("last_sync_status")),
        ("last_synced", entry.get("last_synced_at")),
        ("packages", entry.get("package_count")),
    )


def _render_repository_list_summary(entry: dict[str, object]) -> str:
    return _render_summary_entry(
        str(entry["name"]),
        ("suite", entry.get("suite")),
        ("created", entry.get("created_at")),
        ("packages", entry.get("package_count")),
        ("components", entry.get("components")),
        ("architectures", entry.get("architectures")),
    )


def _render_snapshot_list_summary(entry: dict[str, object]) -> str:
    source = f"{_render_scalar(entry.get('source_kind'))}:{_render_scalar(entry.get('source_name'))}"
    return _render_summary_entry(
        str(entry["name"]),
        ("source", source),
        ("suite", entry.get("suite")),
        ("created", entry.get("created_at")),
        ("packages", entry.get("package_count")),
    )


def _render_mirror_list_details(mirrors: list[dict[str, object]]) -> str:
    grouped_entries = _group_mirror_list_entries(mirrors)
    if not grouped_entries:
        return "mirrors:\n  []"
    lines = ["mirrors:"]
    lines.extend(_render_mirror_list_entries(grouped_entries, indent=2))
    return "\n".join(lines)


def _group_mirror_list_entries(mirrors: list[dict[str, object]]) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    channel_groups: dict[str, list[dict[str, object]]] = {}
    for mirror in mirrors:
        channel_name = mirror.get("channel_name")
        if channel_name is None:
            entries.append(mirror)
            continue
        parent_name = str(mirror.get("parent_name") or mirror["name"])
        channel_groups.setdefault(parent_name, []).append(mirror)
    for parent_name, channels in sorted(channel_groups.items()):
        entries.append(
            {
                "name": parent_name,
                "channels": sorted(channels, key=lambda channel: str(channel["name"])),
            }
        )
    return sorted(entries, key=lambda entry: str(entry["name"]))


def _render_mirror_list_entries(
    entries: list[dict[str, object]],
    *,
    indent: int,
) -> list[str]:
    lines: list[str] = []
    prefix = " " * indent
    for entry in entries:
        name = str(entry["name"])
        lines.append(f"{prefix}- name: {name}")
        if "channels" in entry:
            lines.append(f"{prefix}  channels:")
            lines.extend(
                _render_mirror_list_entries(
                    entry["channels"],  # type: ignore[arg-type]
                    indent=indent + 4,
                )
            )
            continue
        for key in _ordered_mirror_entry_keys(entry):
            if key == "name":
                continue
            value = entry[key]
            if isinstance(value, (dict, list)):
                lines.append(f"{prefix}  {key}:")
                rendered = _render_text_payload(value, indent=indent + 4)
                lines.append(rendered)
                continue
            lines.append(f"{prefix}  {key}: {_render_scalar(value)}")
    return lines


def _ordered_mirror_entry_keys(entry: dict[str, object]) -> list[str]:
    preferred = [
        "name",
        "parent_name",
        "channel_name",
        "sources",
        "leader_url",
        "suite",
        "components",
        "architectures",
        "transport",
        "verify_signatures",
        "include_sources",
        "security_url",
        "last_sync_status",
        "last_synced_at",
        "last_failure_at",
        "last_error",
        "dispatcher_status",
        "package_count",
        "bytes_transferred",
        "integrity_status",
        "upstream_release_sha256",
    ]
    ordered = [key for key in preferred if key in entry]
    ordered.extend(sorted(key for key in entry if key not in ordered))
    return ordered


def _write_error(
    stream: TextIO,
    output_format: str,
    error: AMPError,
    *,
    alert_error: str | None = None,
) -> None:
    payload = error.to_payload()
    if alert_error is not None:
        payload["alert_error"] = alert_error
    if output_format == "json":
        stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return

    stream.write(f"{payload['error']}: {payload['message']}\n")
    if isinstance(error, (ConfigValidationError, IntegrityCheckError)):
        for issue in error.issues:
            stream.write(f"- {issue.path}: {issue.message}\n")
    if alert_error is not None:
        stream.write(f"warning: {alert_error}\n")


def _try_send_failure_alert(
    args: argparse.Namespace | None,
    raw_argv: Sequence[str],
    error: AMPError,
) -> str | None:
    config_value = getattr(args, "config", None)
    if not isinstance(config_value, str) or not config_value.strip():
        return None

    config_path = Path(config_value).resolve()
    if not config_path.exists():
        return None

    try:
        config = load_existing_config(config_path)
    except (OSError, tomllib.TOMLDecodeError, AMPError):
        return None

    if not config.alerts.email.enabled:
        return None
    alert_issues = validate_email_alert_settings(config.alerts.email)
    if alert_issues:
        return None

    try:
        send_failure_email_alert(config, argv=raw_argv, error=error)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        return f"failed to send email alert: {exc}"
    return None


def _payload_exit_code(payload: dict[str, Any]) -> ExitCode:
    raw_exit_code = payload.get("exit_code")
    if not isinstance(raw_exit_code, int):
        raise AMPError("handler payload is missing an integer exit_code")
    return ExitCode(raw_exit_code)


def _resolve_mirror_selector(
    config: AppConfig,
    selector: str,
    *,
    allow_group: bool,
) -> list[str]:
    del allow_group
    return resolve_mirror_selector(config, selector)
