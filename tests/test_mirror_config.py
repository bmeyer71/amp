from __future__ import annotations

from pathlib import Path

from amp.config import build_mirror_sources, load_config, render_starter_config
from amp.mirror_config import (
    MirrorDefinition,
    MirrorMutation,
    create_mirror_definition,
    edit_mirror_definition,
)


def test_create_mirror_definition_writes_sources_tables(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    primary = str(tmp_path / "upstream")
    backup = str(tmp_path / "backup")

    create_mirror_definition(
        config_path,
        MirrorDefinition(
            name="debian",
            sources=build_mirror_sources(
                (primary, backup)
            ),
            suites=("bookworm",),
            suite_is_list=False,
            components=("main",),
            architectures=("amd64",),
            leader_url=backup,
            transport="file",
            verify_signatures=False,
        ),
    )

    config_text = config_path.read_text(encoding="utf-8")
    assert "[[mirrors.debian.sources]]" in config_text
    assert "fallback_urls" not in config_text
    assert f'leader_url = "{backup}"' in config_text

    mirror = load_config(config_path).mirrors["debian"]
    assert mirror.source_urls == (
        primary,
        backup,
    )
    assert mirror.leader_url == backup


def test_edit_mirror_definition_updates_sources_from_legacy_mutation_fields(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")
    primary = str(tmp_path / "upstream")
    backup = str(tmp_path / "backup")
    backup_2 = str(tmp_path / "backup-2")
    create_mirror_definition(
        config_path,
        MirrorDefinition(
            name="debian",
            sources=build_mirror_sources(
                (primary, backup)
            ),
            suites=("bookworm",),
            suite_is_list=False,
            components=("main",),
            architectures=("amd64",),
            leader_url=backup,
            transport="file",
            verify_signatures=False,
        ),
    )

    edit_mirror_definition(
        config_path,
        "debian",
        MirrorMutation(
            sources=build_mirror_sources(
                (primary, backup_2)
            ),
            leader_url=backup_2,
        ),
    )

    mirror = load_config(config_path).mirrors["debian"]
    assert mirror.source_urls == (
        primary,
        backup_2,
    )
    assert mirror.leader_url == backup_2
