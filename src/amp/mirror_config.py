from __future__ import annotations

import os
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from tomlkit import item, parse, table
from tomlkit.items import Array, Table
from tomlkit.toml_document import TOMLDocument

from .config import (
    MirrorSourceSettings,
    load_config,
    normalized_mirror_name,
    validate_config,
)
from .errors import ConfigValidationError, ValidationIssue

UNSET = object()


@dataclass(frozen=True)
class MirrorDefinition:
    name: str
    sources: tuple[MirrorSourceSettings, ...]
    suites: tuple[str, ...]
    suite_is_list: bool
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    security_url: str | None = None
    leader_url: str | None = None
    verify_signatures: bool = True
    trusted_keyring: Path | None = None
    gpgv_binary: str = "gpgv"
    include_sources: bool = False
    transport: str = "https"
    connect_timeout: int | None = None
    read_timeout: int | None = None
    retry_count: int | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def normalized_names(self) -> list[str]:
        return [
            normalized_mirror_name(self.name, suite, suite_is_list=self.suite_is_list)
            for suite in self.suites
        ]


@dataclass(frozen=True)
class MirrorMutation:
    sources: object = UNSET
    components: object = UNSET
    architectures: object = UNSET
    security_url: object = UNSET
    leader_url: object = UNSET
    verify_signatures: object = UNSET
    trusted_keyring: object = UNSET
    gpgv_binary: object = UNSET
    include_sources: object = UNSET
    transport: object = UNSET
    connect_timeout: object = UNSET
    read_timeout: object = UNSET
    retry_count: object = UNSET
    headers: object = UNSET


@dataclass(frozen=True)
class MirrorConfigTarget:
    requested_name: str
    entry_name: str
    suite: str
    suites: tuple[str, ...]
    suite_is_list: bool


@dataclass(frozen=True)
class MirrorEditResult:
    mirror_name: str
    source_entry_name: str
    materialized: bool


def create_mirror_definition(
    config_source: Path | TOMLDocument, definition: MirrorDefinition
) -> list[str]:
    document, mirrors_table = _load_document(config_source)
    if definition.name in mirrors_table:
        raise ConfigValidationError(
            [ValidationIssue("mirror.name", f"mirror '{definition.name}' already exists")]
        )
    mirrors_table[definition.name] = _build_mirror_table(definition)
    if isinstance(config_source, Path):
        _write_document(config_source, document)
    return definition.normalized_names()


def edit_mirror_definition(
    config_source: Path | TOMLDocument,
    mirror_name: str,
    mutation: MirrorMutation,
) -> MirrorEditResult:
    document, mirrors_table = _load_document(config_source)
    target = _resolve_target(mirrors_table, mirror_name)
    if target is None:
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")])

    source_entry = mirrors_table[target.entry_name]
    materialized = False
    entry_to_update = source_entry
    if target.suite_is_list and len(target.suites) > 1:
        if mirror_name in mirrors_table:
            raise ConfigValidationError(
                [
                    ValidationIssue(
                        "mirror",
                        f"cannot materialize derived mirror '{mirror_name}' because a raw mirror entry already uses that name",
                    )
                ]
            )
        materialized = True
        entry_to_update = deepcopy(source_entry)
        entry_to_update["suite"] = target.suite
        remaining_suites = [suite for suite in target.suites if suite != target.suite]
        source_entry["suite"] = item(remaining_suites)
        mirrors_table[mirror_name] = entry_to_update

    _apply_mutation(entry_to_update, mutation)
    if isinstance(config_source, Path):
        _write_document(config_source, document)
    return MirrorEditResult(
        mirror_name=mirror_name,
        source_entry_name=target.entry_name,
        materialized=materialized,
    )


def drop_mirror_definition(
    config_source: Path | TOMLDocument, mirror_name: str
) -> MirrorConfigTarget:
    document, mirrors_table = _load_document(config_source)
    target = _resolve_target(mirrors_table, mirror_name)
    if target is None:
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")])

    if target.suite_is_list and len(target.suites) > 1:
        source_entry = mirrors_table[target.entry_name]
        remaining_suites = [suite for suite in target.suites if suite != target.suite]
        source_entry["suite"] = item(remaining_suites)
    else:
        del mirrors_table[target.entry_name]
        if len(mirrors_table) == 0:
            del document["mirrors"]
    if isinstance(config_source, Path):
        _write_document(config_source, document)
    return target


def purge_mirror_definitions(
    config_source: Path | TOMLDocument, mirror_names: list[str]
) -> list[str]:
    document, mirrors_table = _load_document(config_source)
    remaining = set(mirror_names)

    for entry_name, raw_entry in list(mirrors_table.items()):
        if not isinstance(raw_entry, Table):
            continue
        raw_channels = raw_entry.get("channels")
        if isinstance(raw_channels, list):
            _purge_channelized_entry(
                mirrors_table=mirrors_table,
                entry_name=entry_name,
                raw_entry=raw_entry,
                remaining=remaining,
            )
            continue
        _purge_direct_entry(
            mirrors_table=mirrors_table,
            entry_name=entry_name,
            raw_entry=raw_entry,
            remaining=remaining,
        )

    if remaining:
        missing = ", ".join(sorted(remaining))
        raise ConfigValidationError(
            [ValidationIssue("mirror", f"unknown mirror '{missing}'")]
        )
    if len(mirrors_table) == 0 and "mirrors" in document:
        del document["mirrors"]
    if isinstance(config_source, Path):
        _write_document(config_source, document)
    return sorted(mirror_names)


def _load_document(config_source: Path | TOMLDocument) -> tuple[TOMLDocument, Table]:
    if isinstance(config_source, Path):
        if not config_source.exists():
            raise ConfigValidationError([ValidationIssue("config", f"file not found: {config_source}")])
        document = parse(config_source.read_text(encoding="utf-8"))
    else:
        document = config_source
    existing = document.get("mirrors")
    if existing is None:
        existing = table()
        document["mirrors"] = existing
    if not isinstance(existing, Table):
        raise ConfigValidationError(
            [ValidationIssue("mirrors", "must be a TOML table of mirror definitions")]
        )
    return document, existing


def _resolve_target(mirrors_table: Table, requested_name: str) -> MirrorConfigTarget | None:
    for entry_name, raw_entry in mirrors_table.items():
        if not isinstance(raw_entry, Table):
            continue
        suites, suite_is_list = _suite_entries(raw_entry)
        for suite in suites:
            normalized_name = normalized_mirror_name(
                entry_name,
                suite,
                suite_is_list=suite_is_list,
            )
            if normalized_name == requested_name:
                return MirrorConfigTarget(
                    requested_name=requested_name,
                    entry_name=entry_name,
                    suite=suite,
                    suites=tuple(suites),
                    suite_is_list=suite_is_list,
                )
    return None


def _suite_entries(entry: Table) -> tuple[list[str], bool]:
    raw_suite = entry.get("suite", "")
    if isinstance(raw_suite, Array):
        return [str(value).strip() for value in raw_suite if str(value).strip()], True
    return [str(raw_suite).strip()], False


def _purge_direct_entry(
    *,
    mirrors_table: Table,
    entry_name: str,
    raw_entry: Table,
    remaining: set[str],
) -> None:
    suites, suite_is_list = _suite_entries(raw_entry)
    if suite_is_list:
        kept_suites = [
            suite
            for suite in suites
            if normalized_mirror_name(entry_name, suite, suite_is_list=True) not in remaining
        ]
        removed_names = {
            normalized_mirror_name(entry_name, suite, suite_is_list=True)
            for suite in suites
            if suite not in kept_suites
        }
        remaining.difference_update(removed_names)
        if len(kept_suites) == len(suites):
            return
        if kept_suites:
            raw_entry["suite"] = item(kept_suites)
            return
        del mirrors_table[entry_name]
        return

    if entry_name in remaining:
        remaining.remove(entry_name)
        del mirrors_table[entry_name]


def _purge_channelized_entry(
    *,
    mirrors_table: Table,
    entry_name: str,
    raw_entry: Table,
    remaining: set[str],
) -> None:
    raw_channels = raw_entry.get("channels")
    if not isinstance(raw_channels, list):
        return
    for index in range(len(raw_channels) - 1, -1, -1):
        raw_channel = raw_channels[index]
        if not isinstance(raw_channel, Table):
            continue
        channel_name = str(raw_channel.get("name", "")).strip()
        if not channel_name:
            continue
        suites, suite_is_list = _suite_entries(raw_channel)
        base_entry_name = f"{entry_name}-{channel_name}"
        kept_suites = [
            suite
            for suite in suites
            if normalized_mirror_name(base_entry_name, suite, suite_is_list=suite_is_list)
            not in remaining
        ]
        removed_names = {
            normalized_mirror_name(base_entry_name, suite, suite_is_list=suite_is_list)
            for suite in suites
            if suite not in kept_suites
        }
        remaining.difference_update(removed_names)
        if len(kept_suites) == len(suites):
            continue
        if suite_is_list and kept_suites:
            raw_channel["suite"] = item(kept_suites)
            continue
        del raw_channels[index]
    if not raw_channels:
        del mirrors_table[entry_name]


def _build_mirror_table(definition: MirrorDefinition) -> Table:
    entry = table()
    entry["suite"] = (
        item(list(definition.suites))
        if definition.suite_is_list
        else definition.suites[0]
    )
    entry["components"] = item(list(definition.components))
    entry["architectures"] = item(list(definition.architectures))
    if definition.security_url is not None:
        entry["security_url"] = definition.security_url
    if definition.leader_url is not None:
        entry["leader_url"] = definition.leader_url
    entry["verify_signatures"] = definition.verify_signatures
    if definition.trusted_keyring is not None:
        entry["trusted_keyring"] = str(definition.trusted_keyring)
    entry["gpgv_binary"] = definition.gpgv_binary
    entry["include_sources"] = definition.include_sources
    entry["transport"] = definition.transport
    if definition.connect_timeout is not None:
        entry["connect_timeout"] = definition.connect_timeout
    if definition.read_timeout is not None:
        entry["read_timeout"] = definition.read_timeout
    if definition.retry_count is not None:
        entry["retry_count"] = definition.retry_count
    if definition.headers:
        headers = table()
        for key, value in definition.headers.items():
            headers[key] = value
        entry["headers"] = headers
    _assign_sources(entry, definition.sources)
    return entry


def _apply_mutation(entry: Table, mutation: MirrorMutation) -> None:
    if mutation.sources is not UNSET:
        _assign_sources(entry, cast(tuple[MirrorSourceSettings, ...], mutation.sources))
    if mutation.components is not UNSET:
        entry["components"] = item(list(cast(tuple[str, ...], mutation.components)))
    if mutation.architectures is not UNSET:
        entry["architectures"] = item(list(cast(tuple[str, ...], mutation.architectures)))
    if mutation.security_url is not UNSET:
        _assign_optional_value(entry, "security_url", mutation.security_url)
    if mutation.leader_url is not UNSET:
        _assign_optional_value(entry, "leader_url", mutation.leader_url)
    if mutation.verify_signatures is not UNSET:
        entry["verify_signatures"] = mutation.verify_signatures
    if mutation.trusted_keyring is not UNSET:
        _assign_optional_path(
            entry,
            "trusted_keyring",
            cast(Path | None, mutation.trusted_keyring),
        )
    if mutation.gpgv_binary is not UNSET:
        entry["gpgv_binary"] = mutation.gpgv_binary
    if mutation.include_sources is not UNSET:
        entry["include_sources"] = mutation.include_sources
    if mutation.transport is not UNSET:
        entry["transport"] = mutation.transport
    if mutation.connect_timeout is not UNSET:
        _assign_optional_value(entry, "connect_timeout", mutation.connect_timeout)
    if mutation.read_timeout is not UNSET:
        _assign_optional_value(entry, "read_timeout", mutation.read_timeout)
    if mutation.retry_count is not UNSET:
        _assign_optional_value(entry, "retry_count", mutation.retry_count)
    if mutation.headers is not UNSET:
        headers_mapping = cast(dict[str, str], mutation.headers)
        if headers_mapping:
            headers = table()
            for key, value in headers_mapping.items():
                headers[key] = value
            entry["headers"] = headers
        elif "headers" in entry:
            del entry["headers"]


def _source_entries(entry: Table) -> tuple[MirrorSourceSettings, ...]:
    raw_sources = entry.get("sources")
    if isinstance(raw_sources, list):
        sources: list[MirrorSourceSettings] = []
        for raw_source in raw_sources:
            if isinstance(raw_source, (Table, dict)):
                sources.append(MirrorSourceSettings(url=str(raw_source.get("url", ""))))
        return tuple(sources)
    return ()


def _assign_sources(entry: Table, sources: tuple[MirrorSourceSettings, ...]) -> None:
    if "url" in entry:
        del entry["url"]
    if "fallback_urls" in entry:
        del entry["fallback_urls"]
    if "sources" in entry:
        del entry["sources"]
    if not sources:
        return
    source_tables = []
    for source in sources:
        source_table = table()
        source_table["url"] = source.url
        source_tables.append(source_table)
    entry["sources"] = item(source_tables)


def _assign_optional_list(entry: Table, key: str, values: tuple[str, ...]) -> None:
    if values:
        entry[key] = item(list(values))
    elif key in entry:
        del entry[key]


def _assign_optional_path(entry: Table, key: str, value: Path | None) -> None:
    if value is None:
        if key in entry:
            del entry[key]
        return
    entry[key] = str(value)


def _assign_optional_value(entry: Table, key: str, value: Any) -> None:
    if value is None:
        if key in entry:
            del entry[key]
        return
    entry[key] = value


def _list_values(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple, Array)):
        return list(value)
    if value in (None, ""):
        return []
    return [value]


def _write_document(config_path: Path, document: Any) -> None:
    rendered = document.as_string()
    temp_path = config_path.with_name(f".{config_path.name}.tmp")
    try:
        temp_path.write_text(rendered, encoding="utf-8")
        config = load_config(temp_path)
        issues = validate_config(config)
        if issues:
            raise ConfigValidationError(issues)
        os.replace(temp_path, config_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
