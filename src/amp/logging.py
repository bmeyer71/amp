from __future__ import annotations

import json
import sys
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from .redaction import redact_mapping

_context: ContextVar[dict[str, object]] = ContextVar("amp_log_context", default={})
_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}


class LoggerLike(Protocol):
    @property
    def format(self) -> str: ...

    @property
    def level(self) -> str: ...

    @property
    def redact_fields(self) -> tuple[str, ...]: ...


class LogStream(Protocol):
    def write(self, data: str) -> int: ...

    def flush(self) -> object: ...


@dataclass(frozen=True)
class TeeStream:
    streams: tuple[LogStream, ...]

    def write(self, data: str) -> int:
        written = 0
        for stream in self.streams:
            written = stream.write(data)
        self.flush()
        return written

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


@dataclass(frozen=True)
class StructuredLogger:
    stream: LogStream = sys.stderr
    output_format: str = "text"
    level: str = "INFO"
    sensitive_fields: tuple[str, ...] = field(default_factory=tuple)
    bound_context: dict[str, object] = field(default_factory=dict)

    def bind(self, **context: object) -> "StructuredLogger":
        merged = {**self.bound_context, **context}
        return StructuredLogger(
            stream=self.stream,
            output_format=self.output_format,
            level=self.level,
            sensitive_fields=self.sensitive_fields,
            bound_context=merged,
        )

    def log(self, level: str, stage: str, message: str, **context: object) -> None:
        if _LEVELS[level] < _LEVELS[self.level]:
            return

        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": level,
            "stage": stage,
            "message": message,
            **_context.get(),
            **self.bound_context,
            **context,
        }
        redacted_payload = redact_mapping(payload, self.sensitive_fields)
        if not isinstance(redacted_payload, dict):
            raise TypeError("redacted log payload must remain a mapping")

        if self.output_format == "json":
            self.stream.write(json.dumps(redacted_payload, sort_keys=True) + "\n")
            return

        context_items = [
            f"{key}={value}"
            for key, value in redacted_payload.items()
            if key not in {"timestamp", "level", "stage", "message"}
        ]
        suffix = f" [{' '.join(context_items)}]" if context_items else ""
        self.stream.write(
            f"{redacted_payload['timestamp']} {redacted_payload['level']} "
            f"{redacted_payload['stage']}: {redacted_payload['message']}{suffix}\n"
        )

    def debug(self, stage: str, message: str, **context: object) -> None:
        self.log("DEBUG", stage, message, **context)

    def info(self, stage: str, message: str, **context: object) -> None:
        self.log("INFO", stage, message, **context)

    def warning(self, stage: str, message: str, **context: object) -> None:
        self.log("WARNING", stage, message, **context)

    def error(self, stage: str, message: str, **context: object) -> None:
        self.log("ERROR", stage, message, **context)


def configure_logger(settings: LoggerLike, stream: LogStream | None = None) -> StructuredLogger:
    return StructuredLogger(
        stream=stream or sys.stderr,
        output_format=settings.format,
        level=settings.level,
        sensitive_fields=settings.redact_fields,
    )


def push_log_context(**context: object) -> Token[dict[str, object]]:
    token = _context.set({**_context.get(), **context})
    return token


def pop_log_context(token: Token[dict[str, object]]) -> None:
    _context.reset(token)
