from __future__ import annotations

from .config import AppConfig
from .errors import ConfigValidationError, ValidationIssue


def snapshot_name_for_mirror(mirror_name: str, suffix: str) -> str:
    return f"{mirror_name}-{suffix}"


def match_mirror_selector(config: AppConfig, selector: str) -> list[str]:
    if selector in config.mirrors:
        return [selector]

    parent_matches = [
        name
        for name, mirror in config.mirrors.items()
        if mirror.parent_name == selector
    ]
    if parent_matches:
        return parent_matches

    channel_matches = [
        name
        for name, mirror in config.mirrors.items()
        if mirror.channel_name == selector
    ]
    if len(channel_matches) == 1:
        return channel_matches
    if len(channel_matches) > 1:
        matches = ", ".join(channel_matches)
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "mirror",
                    (
                        f"selector '{selector}' matches multiple channel mirrors: {matches}; "
                        "use a parent or concrete mirror name"
                    ),
                )
            ]
        )

    return []


def resolve_mirror_selector(config: AppConfig, selector: str) -> list[str]:
    matches = match_mirror_selector(config, selector)
    if matches:
        return matches
    raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{selector}'")])
