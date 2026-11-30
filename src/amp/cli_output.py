from __future__ import annotations

import json
from typing import Any, Callable, TextIO, cast


def _render_collection_list_text(
    title: str,
    items: list[dict[str, object]],
    *,
    details: bool,
    summary_renderer: Callable[[dict[str, object]], str],
    context_lines: list[str] | None = None,
    detail_payload: dict[str, object] | None = None,
    detail_renderer: Callable[[list[dict[str, object]]], str] | None = None,
) -> str:
    if details:
        if detail_renderer is not None:
            return detail_renderer(items)
        payload = detail_payload if detail_payload is not None else {title: items}
        return _render_text_payload(payload)

    lines = [f"{title}:"]
    if context_lines:
        lines.extend(f"  {line}" for line in context_lines)
    if not items:
        lines.append("  []")
        return "\n".join(lines)
    lines.extend(f"  - {summary_renderer(item)}" for item in items)
    return "\n".join(lines)


def _mirror_selector_context_lines(
    mirror_selector: object,
    selected_mirrors: list[str] | None,
) -> list[str]:
    if not isinstance(mirror_selector, str) or not mirror_selector:
        return []
    selected = ", ".join(selected_mirrors or [])
    return [f"filter: {mirror_selector} -> {selected or '[]'}"]


def _render_summary_entry(name: str, *fields: tuple[str, object | None]) -> str:
    parts = [name]
    for label, value in fields:
        if _summary_value_is_empty(value):
            continue
        parts.append(f"{label}={_render_summary_value(cast(object, value))}")
    return " | ".join(parts)


def _summary_value_is_empty(value: object | None) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _render_summary_value(value: object) -> str:
    if isinstance(value, (list, tuple)):
        return ",".join(_render_scalar(item) for item in value)
    return _render_scalar(value)


def _write_success(stream: TextIO, output_format: str, payload: dict[str, Any], text: str) -> None:
    if output_format == "json":
        stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        stream.write(_render_text_payload(payload).rstrip() + "\n")
        return
    stream.write(text.rstrip() + "\n")


def _render_text_payload(value: object, *, indent: int = 0) -> str:
    prefix = " " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for key in sorted(value):
            item = value[key]
            if isinstance(item, (dict, list)):
                lines.append(f"{prefix}{key}:")
                lines.append(_render_text_payload(item, indent=indent + 2))
            else:
                lines.append(f"{prefix}{key}: {_render_scalar(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return f"{prefix}[]"
        lines = []
        for item in value:
            if isinstance(item, (dict, list)):
                lines.append(f"{prefix}-")
                lines.append(_render_text_payload(item, indent=indent + 2))
            else:
                lines.append(f"{prefix}- {_render_scalar(item)}")
        return "\n".join(lines)
    return f"{prefix}{_render_scalar(value)}"


def _render_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
