from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from .config import AppConfig
from .config_store import load_effective_config
from .errors import ConfigValidationError, ValidationIssue
from .logging import (
    StructuredLogger,
    TeeStream,
    configure_logger,
    pop_log_context,
    push_log_context,
)
from .progress import ProgressBar
from .storage import bootstrap_storage


@dataclass(frozen=True)
class RuntimeContext:
    config_path: Path
    config: AppConfig
    logger: StructuredLogger
    log_stream: TextIO | None
    stdout: TextIO
    stderr: TextIO

    def detail_logger(self) -> StructuredLogger:
        return build_detail_logger(self.config, logger=self.logger, log_stream=self.log_stream)

    def progress(self, *, enabled: bool) -> ProgressBar | None:
        if not enabled:
            return None
        return ProgressBar(stream=self.stderr)


def load_existing_config(config_path: Path) -> AppConfig:
    resolved_path = config_path.resolve()
    if not resolved_path.exists():
        raise ConfigValidationError([ValidationIssue("config", f"file not found: {resolved_path}")])
    return load_effective_config(resolved_path)


def load_bootstrapped_config(config_path: Path) -> AppConfig:
    config = load_existing_config(config_path)
    bootstrap_storage(config)
    return config


def open_log_stream(
    config: AppConfig,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> tuple[StructuredLogger, TextIO | None]:
    stdout_stream = stdout if stdout is not None else sys.stdout
    stderr_stream = stderr if stderr is not None else sys.stderr
    destination = config.logging.destination
    if config.logging.file_path is None:
        if destination == "stdout":
            return configure_logger(config.logging, stream=stdout_stream), None
        if destination == "stderr":
            return configure_logger(config.logging, stream=stderr_stream), None
        raise ConfigValidationError([ValidationIssue("logging.file_path", "must be set for file logging")])

    config.logging.file_path.parent.mkdir(parents=True, exist_ok=True)
    stream = config.logging.file_path.open("a", encoding="utf-8")
    if destination == "file":
        return configure_logger(config.logging, stream=stream), stream
    if destination == "stdout":
        return configure_logger(config.logging, stream=TeeStream((stdout_stream, stream))), stream
    return configure_logger(config.logging, stream=TeeStream((stderr_stream, stream))), stream


def build_detail_logger(
    config: AppConfig,
    *,
    logger: StructuredLogger,
    log_stream: TextIO | None,
) -> StructuredLogger:
    if log_stream is None or config.logging.destination == "file":
        return logger
    return configure_logger(config.logging, stream=log_stream)


@contextmanager
def open_runtime(
    config_path: Path,
    *,
    bootstrapped: bool,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> Iterator[RuntimeContext]:
    resolved_path = config_path.resolve()
    config = (
        load_bootstrapped_config(resolved_path)
        if bootstrapped
        else load_existing_config(resolved_path)
    )
    stdout_stream = stdout if stdout is not None else sys.stdout
    stderr_stream = stderr if stderr is not None else sys.stderr
    logger, log_stream = open_log_stream(config, stdout=stdout_stream, stderr=stderr_stream)
    try:
        yield RuntimeContext(
            config_path=resolved_path,
            config=config,
            logger=logger,
            log_stream=log_stream,
            stdout=stdout_stream,
            stderr=stderr_stream,
        )
    finally:
        if log_stream is not None:
            log_stream.close()


@contextmanager
def open_operation_runtime(
    config_path: Path,
    *,
    command: str,
    bootstrapped: bool,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    log_context: dict[str, object] | None = None,
) -> Iterator[RuntimeContext]:
    with open_runtime(
        config_path,
        bootstrapped=bootstrapped,
        stdout=stdout,
        stderr=stderr,
    ) as runtime:
        context: dict[str, object] = {
            "operation_id": f"op-{uuid4().hex[:12]}",
            "command": command,
        }
        if log_context is not None:
            context.update(log_context)
        token = push_log_context(**context)
        try:
            yield runtime
        finally:
            pop_log_context(token)
