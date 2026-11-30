from __future__ import annotations

from collections.abc import Mapping

REDACTED = "***REDACTED***"


def redact_mapping(
    value: object,
    sensitive_fields: tuple[str, ...] | list[str] | set[str],
) -> object:
    sensitive = tuple(field.lower() for field in sensitive_fields)

    if isinstance(value, Mapping):
        return {
            str(key): _redact_value(str(key), item, sensitive)
            for key, item in value.items()
        }

    if isinstance(value, list):
        return [redact_mapping(item, sensitive) for item in value]

    return value


def _redact_value(key: str, value: object, sensitive_fields: tuple[str, ...]) -> object:
    key_lower = key.lower()
    if any(field in key_lower for field in sensitive_fields):
        return REDACTED

    if isinstance(value, Mapping) or isinstance(value, list):
        return redact_mapping(value, sensitive_fields)

    return value
