from __future__ import annotations

import os
import sqlite3
import tomllib
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypeVar

from tomlkit import parse
from tomlkit.toml_document import TOMLDocument

from .config import (
    AppConfig,
    IntegritySettings,
    default_config,
    parse_config,
    validate_config,
)
from .errors import ConfigValidationError, TransientOperationError, ValidationIssue
from .storage import (
    MIGRATIONS,
    apply_migrations,
    connect_database,
    connect_database_readonly,
    sync_mirrors,
)

T = TypeVar("T")

_BOOTSTRAP_INTEGRITY = IntegritySettings()


@dataclass(frozen=True)
class BootstrapSettings:
    bootstrap_path: Path
    database_path: Path
    seed_config_path: Path | None
    export_config_path: Path | None
    auto_export: bool


@dataclass(frozen=True)
class StoredConfigDocument:
    document_text: str
    imported_from: Path | None
    updated_at: str


def load_bootstrap_settings(config_path: Path) -> BootstrapSettings:
    resolved_path = config_path.resolve()
    if not resolved_path.exists():
        raise ConfigValidationError([ValidationIssue("config", f"file not found: {resolved_path}")])

    text = resolved_path.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    base_path = resolved_path.parent
    bootstrap = _mapping(data.get("bootstrap"))
    if bootstrap:
        database_path_raw = bootstrap.get("database_path")
        if database_path_raw in (None, ""):
            raise ConfigValidationError(
                [ValidationIssue("bootstrap.database_path", "must be set when [bootstrap] is present")]
            )
        return BootstrapSettings(
            bootstrap_path=resolved_path,
            database_path=_resolve_path(base_path, database_path_raw),
            seed_config_path=_optional_path(base_path, bootstrap.get("seed_config_path")),
            export_config_path=_optional_path(base_path, bootstrap.get("export_config_path")),
            auto_export=bool(bootstrap.get("auto_export", False)),
        )

    defaults = default_config(base_path)
    paths = _mapping(data.get("paths"))
    return BootstrapSettings(
        bootstrap_path=resolved_path,
        database_path=_resolve_path(
            base_path,
            paths.get("database_path", defaults.paths.database_path),
        ),
        seed_config_path=resolved_path,
        export_config_path=resolved_path,
        auto_export=False,
    )


def load_effective_config(config_path: Path) -> AppConfig:
    bootstrap = load_bootstrap_settings(config_path)
    connection = connect_database(bootstrap.database_path, _BOOTSTRAP_INTEGRITY)
    try:
        apply_migrations(connection)
        ensure_config_document_table(connection)
        document = get_config_document(connection)
        if document is None:
            seed_path = _default_seed_config_path(bootstrap)
            if seed_path is None:
                raise ConfigValidationError(
                    [
                        ValidationIssue(
                            "bootstrap.seed_config_path",
                            "must be set before the canonical config can be imported into the database",
                        )
                    ]
                )
            config_text, config = _load_valid_config_document(seed_path)
            _validate_database_path(config, bootstrap)
            with connection:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO config_documents(id, document_text, imported_from, updated_at)
                    VALUES(1, ?, ?, ?)
                    """,
                    (config_text, str(seed_path), _utc_now()),
                )
            document = get_config_document(connection)
            if document is None:
                raise RuntimeError("canonical config could not be initialized")

        config = _parse_valid_config_document(
            document.document_text,
            base_path=_stored_config_base_path(bootstrap, document),
        )
        _validate_database_path(config, bootstrap)
        return config
    finally:
        connection.close()


def load_effective_config_readonly(config_path: Path) -> AppConfig:
    try:
        bootstrap = load_bootstrap_settings(config_path)
        with closing(connect_database_readonly(bootstrap.database_path, _BOOTSTRAP_INTEGRITY)) as connection:
            versions = {row["version"] for row in connection.execute("SELECT version FROM schema_migrations")}
            if versions != {migration.version for migration in MIGRATIONS}:
                raise TransientOperationError("database needs an AMP schema upgrade before API inspection")
            document = get_config_document(connection)
    except (OSError, sqlite3.Error, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise TransientOperationError("canonical configuration database is unavailable") from exc
    if document is None:
        raise TransientOperationError("canonical configuration is not initialized; run `amp init` or `amp config import`")
    try:
        config = _parse_valid_config_document(
            document.document_text, base_path=_stored_config_base_path(bootstrap, document)
        )
    except tomllib.TOMLDecodeError as exc:
        raise TransientOperationError("canonical configuration document is invalid") from exc
    _validate_database_path(config, bootstrap)
    return config


def import_effective_config(
    config_path: Path,
    *,
    source_path: Path | None = None,
    preflight: Callable[[AppConfig, Path], None] | None = None,
) -> dict[str, object]:
    bootstrap = load_bootstrap_settings(config_path)
    import_path = _resolve_import_path(bootstrap, source_path)
    config_text, config = _load_valid_config_document(import_path)
    _validate_database_path(config, bootstrap)
    if preflight is not None:
        preflight(config, import_path)

    connection = connect_database(bootstrap.database_path, config.integrity)
    try:
        apply_migrations(connection)
        ensure_config_document_table(connection)
        put_config_document(connection, document_text=config_text, imported_from=import_path)
    finally:
        connection.close()

    return {
        "database_path": str(bootstrap.database_path),
        "imported_from": str(import_path),
        "mirror_count": len(config.mirrors),
    }


def mutate_effective_config(
    config_path: Path,
    transform: Callable[[TOMLDocument], T],
    *,
    preflight: Callable[[AppConfig, set[Path | None]], None] | None = None,
    reconcile_mirrors: bool = False,
) -> tuple[AppConfig, T, list[str]]:
    load_effective_config(config_path)
    bootstrap = load_bootstrap_settings(config_path)
    target = bootstrap.export_config_path or bootstrap.seed_config_path
    with closing(connect_database(bootstrap.database_path, _BOOTSTRAP_INTEGRITY)) as connection:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = get_config_document(connection)
            if previous is None:
                raise RuntimeError("canonical config is missing")
            base_path = _stored_config_base_path(bootstrap, previous)
            document = parse(previous.document_text)
            result = transform(document)
            rendered = document.as_string()
            updated = _parse_valid_config_document(rendered, base_path=base_path)
            _validate_database_path(updated, bootstrap)
            if preflight is not None:
                preflight(updated, {target, previous.imported_from})
            put_config_document(
                connection, document_text=rendered, imported_from=previous.imported_from, commit=False
            )
            if reconcile_mirrors:
                sync_mirrors(connection, updated.mirrors, commit=False)
            committed = get_config_document(connection)

        notices = []
        if target is not None:
            try:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    current = get_config_document(connection)
                    if current != committed:
                        notices.append("Config file not refreshed because a newer change was committed.")
                    elif target.parent.resolve() != base_path.resolve():
                        notices.append(
                            f"Config file not refreshed at {target}: relative paths use {base_path}."
                        )
                    else:
                        file_text = target.read_text(encoding="utf-8") if target.exists() else None
                        if file_text == rendered:
                            pass
                        elif file_text in (previous.document_text, None):
                            target.parent.mkdir(parents=True, exist_ok=True)
                            _write_text_atomic(target, rendered)
                        else:
                            notices.append(
                                f"Config file not refreshed at {target}: it differs from the previous "
                                "canonical config. Review the differences before importing or exporting."
                            )
            except (OSError, UnicodeError, sqlite3.Error) as exc:
                notices.append(f"Canonical config saved, but {target} could not be refreshed: {exc}")
        return updated, result, notices


def export_effective_config(
    config_path: Path,
    *,
    target_path: Path | None = None,
) -> dict[str, object]:
    bootstrap = load_bootstrap_settings(config_path)
    export_path = _resolve_export_path(bootstrap, target_path)
    document_text = _load_effective_document_text(bootstrap)
    export_path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(export_path, document_text)
    return {
        "database_path": str(bootstrap.database_path),
        "exported_to": str(export_path),
    }


def sync_effective_config(
    config_path: Path,
    *,
    direction: str,
    file_path: Path | None = None,
) -> dict[str, object]:
    if direction == "from-file":
        payload = import_effective_config(config_path, source_path=file_path)
        payload["direction"] = "from-file"
        return payload
    if direction == "to-file":
        payload = export_effective_config(config_path, target_path=file_path)
        payload["direction"] = "to-file"
        return payload
    raise ValueError("direction must be either 'from-file' or 'to-file'")


def resolve_mutable_config_path(config_path: Path) -> Path:
    bootstrap = load_bootstrap_settings(config_path)
    mutable_path = bootstrap.export_config_path or bootstrap.seed_config_path
    if mutable_path is None:
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "bootstrap.export_config_path",
                    "must be set before config-backed mirror definitions can be edited",
                )
            ]
        )
    return mutable_path


def ensure_config_document_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS config_documents (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            document_text TEXT NOT NULL,
            imported_from TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )


def get_config_document(connection: sqlite3.Connection) -> StoredConfigDocument | None:
    row = connection.execute(
        """
        SELECT document_text, imported_from, updated_at
        FROM config_documents
        WHERE id = 1
        """
    ).fetchone()
    if row is None:
        return None
    imported_from = row["imported_from"]
    return StoredConfigDocument(
        document_text=str(row["document_text"]),
        imported_from=Path(str(imported_from)).resolve() if imported_from is not None else None,
        updated_at=str(row["updated_at"]),
    )


def put_config_document(
    connection: sqlite3.Connection,
    *,
    document_text: str,
    imported_from: Path | None,
    commit: bool = True,
) -> None:
    timestamp = _utc_now()
    with connection if commit else nullcontext():
        connection.execute(
            """
            INSERT INTO config_documents(id, document_text, imported_from, updated_at)
            VALUES(1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                document_text = excluded.document_text,
                imported_from = excluded.imported_from,
                updated_at = excluded.updated_at
            """,
            (
                document_text,
                str(imported_from) if imported_from is not None else None,
                timestamp,
            ),
        )


def _load_effective_document_text(bootstrap: BootstrapSettings) -> str:
    connection = connect_database(bootstrap.database_path, _BOOTSTRAP_INTEGRITY)
    try:
        apply_migrations(connection)
        ensure_config_document_table(connection)
        document = get_config_document(connection)
        if document is not None:
            return document.document_text
    finally:
        connection.close()

    import_effective_config(
        bootstrap.bootstrap_path,
        source_path=_default_seed_config_path(bootstrap),
    )
    connection = connect_database(bootstrap.database_path, _BOOTSTRAP_INTEGRITY)
    try:
        apply_migrations(connection)
        ensure_config_document_table(connection)
        document = get_config_document(connection)
        if document is None:
            raise ConfigValidationError(
                [ValidationIssue("bootstrap.seed_config_path", "failed to populate the canonical config document")]
            )
        return document.document_text
    finally:
        connection.close()


def _load_valid_config_document(config_path: Path) -> tuple[str, AppConfig]:
    resolved_path = config_path.resolve()
    if not resolved_path.exists():
        raise ConfigValidationError([ValidationIssue("config", f"file not found: {resolved_path}")])
    text = resolved_path.read_text(encoding="utf-8")
    config = _parse_valid_config_document(text, base_path=resolved_path.parent)
    return text, config


def _parse_valid_config_document(document_text: str, *, base_path: Path) -> AppConfig:
    data = tomllib.loads(document_text)
    config = parse_config(data, base_path)
    issues = validate_config(config)
    if issues:
        raise ConfigValidationError(issues)
    return config


def _validate_database_path(config: AppConfig, bootstrap: BootstrapSettings) -> None:
    if config.paths.database_path != bootstrap.database_path:
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "paths.database_path",
                    (
                        "must match the bootstrap database_path "
                        f"({bootstrap.database_path})"
                    ),
                )
            ]
        )


def _default_seed_config_path(bootstrap: BootstrapSettings) -> Path | None:
    if bootstrap.seed_config_path is not None:
        return bootstrap.seed_config_path
    if bootstrap.export_config_path is not None and bootstrap.export_config_path.exists():
        return bootstrap.export_config_path
    return None


def _resolve_import_path(
    bootstrap: BootstrapSettings,
    source_path: Path | None,
) -> Path:
    if source_path is not None:
        return source_path.resolve()
    default_path = _default_seed_config_path(bootstrap)
    if default_path is None:
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "bootstrap.seed_config_path",
                    "must be set before config can be imported from file",
                )
            ]
        )
    return default_path.resolve()


def _resolve_export_path(
    bootstrap: BootstrapSettings,
    target_path: Path | None,
) -> Path:
    if target_path is not None:
        return target_path.resolve()
    if bootstrap.export_config_path is None:
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "bootstrap.export_config_path",
                    "must be set before config can be exported to file",
                )
            ]
        )
    return bootstrap.export_config_path.resolve()


def _stored_config_base_path(
    bootstrap: BootstrapSettings,
    document: StoredConfigDocument,
) -> Path:
    if document.imported_from is not None:
        return document.imported_from.parent
    export_path = bootstrap.export_config_path
    if export_path is not None:
        return export_path.resolve().parent
    seed_path = bootstrap.seed_config_path
    if seed_path is not None:
        return seed_path.resolve().parent
    return bootstrap.bootstrap_path.parent


def _write_text_atomic(path: Path, text: str) -> None:
    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(text)
        if path.exists():
            temp_path.chmod(path.stat().st_mode & 0o777)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _mapping(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    return {}


def _resolve_path(base_path: Path, raw: object) -> Path:
    raw_path = raw if isinstance(raw, Path) else Path(str(raw))
    raw_path = raw_path.expanduser()
    return raw_path if raw_path.is_absolute() else (base_path / raw_path).resolve()


def _optional_path(base_path: Path, raw: object) -> Path | None:
    if raw in (None, ""):
        return None
    return _resolve_path(base_path, raw)


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()
