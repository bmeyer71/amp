from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from hashlib import sha256 as _sha256
from pathlib import Path
from typing import Callable, NoReturn, Protocol
from urllib.parse import unquote, urljoin, urlparse

import urllib3
import urllib3.exceptions

from .config import AppConfig, MirrorSettings, MirrorSourceSettings
from .errors import IntegrityViolation, TransientOperationError

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class FetchMetadata:
    source_url: str
    etag: str | None
    last_modified: str | None
    # Populated by transports that hash during streaming; None means fallback reread is needed.
    observed_size: int | None = field(default=None, kw_only=True)
    observed_sha256: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class FetchResponse(FetchMetadata):
    content: bytes


class DebugLogger(Protocol):
    def debug(self, stage: str, message: str, **context: object) -> None: ...


ByteProgressCallback = Callable[[int], None]


class TransportClient(Protocol):
    def fetch(self, relative_path: str) -> FetchResponse: ...

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback: ByteProgressCallback | None = None,
    ) -> FetchMetadata: ...


class HTTPTransport:
    def __init__(
        self,
        config: AppConfig,
        mirror: MirrorSettings,
        *,
        logger: DebugLogger | None = None,
        log_details: bool = False,
        pool_manager: urllib3.PoolManager | None = None,
    ):
        self._base_url = (mirror.sources[0].url if mirror.sources else "").rstrip("/") + "/"
        self._transport_name = mirror.transport
        self._timeout = mirror.read_timeout or config.network.read_timeout
        retry_count = mirror.retry_count
        if retry_count is None:
            retry_count = config.network.retry_count
        self._retry_count = retry_count
        self._backoff_seconds = config.network.backoff_seconds
        self._logger = logger
        self._log_details = log_details
        self._headers = {
            **config.network.headers,
            **mirror.headers,
            "User-Agent": config.network.user_agent,
        }
        self._pool = pool_manager if pool_manager is not None else urllib3.PoolManager(
            num_pools=1,
            maxsize=config.network.parallelism,
            block=False,
        )

    def fetch(self, relative_path: str) -> FetchResponse:
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "payload"
            metadata = self.fetch_to_path(relative_path, destination)
            return FetchResponse(
                source_url=metadata.source_url,
                content=destination.read_bytes(),
                etag=metadata.etag,
                last_modified=metadata.last_modified,
            )

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback: ByteProgressCallback | None = None,
    ) -> FetchMetadata:
        target_url = urljoin(self._base_url, relative_path)
        attempts = self._retry_count + 1
        for attempt in range(1, attempts + 1):
            resume_offset = _existing_destination_size(destination)
            headers = dict(self._headers)
            if resume_offset > 0:
                headers["Range"] = f"bytes={resume_offset}-"
            self._debug(
                "starting fetch attempt",
                relative_path=relative_path,
                source_url=target_url,
                destination=str(destination),
                attempt=attempt,
                total_attempts=attempts,
                read_timeout=self._timeout,
                resume_offset=resume_offset,
            )
            bytes_written = 0
            try:
                response = self._pool.request(
                    "GET",
                    target_url,
                    headers=headers,
                    timeout=urllib3.Timeout(connect=self._timeout, read=self._timeout),
                    preload_content=False,
                    retries=False,
                )
                with response:
                    response_status = response.status
                    open_mode = "wb"
                    if response_status in {404, 410}:
                        self._debug_failure(
                            relative_path=relative_path,
                            source=target_url,
                            attempt=attempt,
                            total_attempts=attempts,
                            error=f"HTTP {response_status}",
                        )
                        raise IntegrityViolation(
                            f"upstream resource not found: {target_url}"
                        )
                    if resume_offset > 0:
                        if response_status == 200:
                            _discard_partial_download(
                                destination,
                                progress_callback,
                                retained_bytes=resume_offset,
                            )
                            self._debug(
                                "restart fetch attempt without resume support",
                                relative_path=relative_path,
                                source_url=target_url,
                                destination=str(destination),
                                attempt=attempt,
                                total_attempts=attempts,
                                resume_offset=resume_offset,
                                response_status=response_status,
                            )
                            resume_offset = 0
                        elif response_status == 206:
                            if not _http_resume_response_matches(response, resume_offset):
                                _discard_partial_download(
                                    destination,
                                    progress_callback,
                                    retained_bytes=resume_offset,
                                )
                                raise TransientOperationError(
                                    f"failed to fetch {target_url}: "
                                    f"invalid Content-Range for resume offset {resume_offset}"
                                )
                            open_mode = "ab"
                            self._debug(
                                "resuming partial fetch",
                                relative_path=relative_path,
                                source_url=target_url,
                                destination=str(destination),
                                attempt=attempt,
                                total_attempts=attempts,
                                resume_offset=resume_offset,
                                response_status=response_status,
                            )
                        else:
                            _discard_partial_download(
                                destination,
                                progress_callback,
                                retained_bytes=resume_offset,
                            )
                            raise TransientOperationError(
                                f"failed to fetch {target_url}: "
                                f"unexpected HTTP status {response_status} while resuming"
                            )
                    elif response_status != 200:
                        raise TransientOperationError(
                            f"failed to fetch {target_url}: HTTP {response_status}"
                        )
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    digest = _sha256()
                    if open_mode == "ab":
                        _seed_digest_from_path(digest, destination)
                    with destination.open(open_mode) as handle:
                        while True:
                            chunk = response.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            handle.write(chunk)
                            digest.update(chunk)
                            chunk_size = len(chunk)
                            bytes_written += chunk_size
                            _report_progress(progress_callback, chunk_size)
                    total_size = resume_offset + bytes_written
                    self._debug(
                        "completed fetch",
                        relative_path=relative_path,
                        source_url=target_url,
                        destination=str(destination),
                        attempt=attempt,
                        total_attempts=attempts,
                        bytes_written=total_size,
                        resumed=resume_offset > 0,
                    )
                    return FetchMetadata(
                        source_url=target_url,
                        etag=response.headers.get("ETag"),
                        last_modified=response.headers.get("Last-Modified"),
                        observed_size=total_size,
                        observed_sha256=digest.hexdigest(),
                    )
            except (urllib3.exceptions.TimeoutError, TimeoutError) as exc:
                detail = str(exc) or f"timed out after {self._timeout} seconds"
                self._debug_failure(
                    relative_path=relative_path,
                    source=target_url,
                    attempt=attempt,
                    total_attempts=attempts,
                    error=detail,
                )
                if attempt >= attempts:
                    raise TransientOperationError(
                        f"failed to fetch {target_url}: {detail}"
                    ) from exc
            except urllib3.exceptions.HTTPError as exc:
                self._debug_failure(
                    relative_path=relative_path,
                    source=target_url,
                    attempt=attempt,
                    total_attempts=attempts,
                    error=str(exc),
                )
                if attempt >= attempts:
                    raise TransientOperationError(
                        f"failed to fetch {target_url}: {exc}"
                    ) from exc
            except TransientOperationError as exc:
                self._debug_failure(
                    relative_path=relative_path,
                    source=target_url,
                    attempt=attempt,
                    total_attempts=attempts,
                    error=str(exc),
                )
                if attempt >= attempts:
                    raise
            time.sleep(self._backoff_seconds * attempt)

        raise TransientOperationError(f"failed to fetch {target_url}")

    def _debug(self, message: str, **context: object) -> None:
        if self._logger is None or not self._log_details:
            return
        self._logger.debug("mirror.fetch", message, transport=self._transport_name, **context)

    def _debug_failure(
        self,
        *,
        relative_path: str,
        source: str,
        attempt: int,
        total_attempts: int,
        error: str,
    ) -> None:
        self._debug(
            "fetch attempt failed",
            relative_path=relative_path,
            source_url=source,
            attempt=attempt,
            total_attempts=total_attempts,
            error=error,
            will_retry=attempt < total_attempts,
            backoff_seconds=self._backoff_seconds * attempt if attempt < total_attempts else 0,
        )


class FileTransport:
    def __init__(
        self,
        mirror: MirrorSettings,
        *,
        logger: DebugLogger | None = None,
        log_details: bool = False,
    ):
        primary_url = mirror.sources[0].url if mirror.sources else ""
        parsed = urlparse(primary_url)
        if parsed.scheme == "file":
            self._base_path = Path(unquote(parsed.path))
        else:
            self._base_path = Path(primary_url)
        self._logger = logger
        self._log_details = log_details

    def fetch(self, relative_path: str) -> FetchResponse:
        target = (self._base_path / relative_path).resolve()
        if not target.exists():
            raise IntegrityViolation(f"upstream file not found: {target}")
        return FetchResponse(
            source_url=str(target),
            content=target.read_bytes(),
            etag=None,
            last_modified=None,
        )

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback: ByteProgressCallback | None = None,
    ) -> FetchMetadata:
        target = (self._base_path / relative_path).resolve()
        if not target.exists():
            raise IntegrityViolation(f"upstream file not found: {target}")
        self._debug(
            "copying local artifact",
            relative_path=relative_path,
            source_url=str(target),
            destination=str(destination),
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        bytes_written = 0
        digest = _sha256()
        try:
            with target.open("rb") as source_handle, destination.open("wb") as destination_handle:
                while True:
                    chunk = source_handle.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    destination_handle.write(chunk)
                    digest.update(chunk)
                    chunk_size = len(chunk)
                    bytes_written += chunk_size
                    _report_progress(progress_callback, chunk_size)
        except Exception:
            _unlink_if_exists(destination)
            _rollback_progress(progress_callback, bytes_written)
            raise
        self._debug(
            "copied local artifact",
            relative_path=relative_path,
            source_url=str(target),
            destination=str(destination),
            bytes_written=bytes_written,
        )
        return FetchMetadata(
            source_url=str(target),
            etag=None,
            last_modified=None,
            observed_size=bytes_written,
            observed_sha256=digest.hexdigest(),
        )

    def _debug(self, message: str, **context: object) -> None:
        if self._logger is None or not self._log_details:
            return
        self._logger.debug("mirror.fetch", message, transport="file", **context)


class RsyncTransport:
    def __init__(
        self,
        config: AppConfig,
        mirror: MirrorSettings,
        *,
        logger: DebugLogger | None = None,
        log_details: bool = False,
    ):
        self._base_source = _normalize_rsync_base_source(
            mirror.sources[0].url if mirror.sources else ""
        )
        self._connect_timeout = mirror.connect_timeout or config.network.connect_timeout
        self._read_timeout = mirror.read_timeout or config.network.read_timeout
        retry_count = mirror.retry_count
        if retry_count is None:
            retry_count = config.network.retry_count
        self._retry_count = retry_count
        self._backoff_seconds = config.network.backoff_seconds
        self._logger = logger
        self._log_details = log_details

    def fetch(self, relative_path: str) -> FetchResponse:
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "payload"
            metadata = self.fetch_to_path(relative_path, destination)
            return FetchResponse(
                source_url=metadata.source_url,
                content=destination.read_bytes(),
                etag=None,
                last_modified=None,
            )

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback: ByteProgressCallback | None = None,
    ) -> FetchMetadata:
        source = _build_rsync_source(self._base_source, relative_path)
        attempts = self._retry_count + 1
        for attempt in range(1, attempts + 1):
            self._debug(
                "starting fetch attempt",
                relative_path=relative_path,
                source_url=source,
                destination=str(destination),
                attempt=attempt,
                total_attempts=attempts,
                connect_timeout=self._connect_timeout,
                read_timeout=self._read_timeout,
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            result = _run_rsync(
                _build_rsync_command(
                    base_source=self._base_source,
                    source=source,
                    destination=destination,
                    connect_timeout=self._connect_timeout,
                    read_timeout=self._read_timeout,
                )
            )
            if result.returncode == 0:
                _ensure_materialized_rsync_file(destination, source)
                bytes_written = destination.stat().st_size
                _report_progress(progress_callback, bytes_written)
                self._debug(
                    "completed fetch",
                    relative_path=relative_path,
                    source_url=source,
                    destination=str(destination),
                    attempt=attempt,
                    total_attempts=attempts,
                    bytes_written=bytes_written,
                )
                return FetchMetadata(source_url=source, etag=None, last_modified=None)
            stderr = result.stderr.strip()
            self._debug(
                "fetch attempt failed",
                relative_path=relative_path,
                source_url=source,
                attempt=attempt,
                total_attempts=attempts,
                error=stderr or f"rsync exited with {result.returncode}",
                will_retry=attempt < attempts,
                backoff_seconds=self._backoff_seconds * attempt if attempt < attempts else 0,
            )
            if _rsync_missing_path(result.returncode, stderr):
                raise IntegrityViolation(f"upstream resource not found: {source}")
            if attempt >= attempts:
                raise TransientOperationError(
                    f"failed to fetch {source}: {stderr or f'rsync exited with {result.returncode}'}"
                )
            time.sleep(self._backoff_seconds * attempt)
        raise TransientOperationError(f"failed to fetch {source}")

    def _debug(self, message: str, **context: object) -> None:
        if self._logger is None or not self._log_details:
            return
        self._logger.debug("mirror.fetch", message, transport="rsync", **context)


def build_transport(
    config: AppConfig,
    mirror: MirrorSettings,
    *,
    logger: DebugLogger | None = None,
    log_details: bool = False,
) -> TransportClient:
    source_urls = mirror.source_urls
    transports = [
        _build_single_transport(
            config,
            replace(
                mirror,
                sources=(MirrorSourceSettings(url=source_url),),
            ),
            logger=logger,
            log_details=log_details,
        )
        for source_url in source_urls
    ]
    if len(transports) == 1:
        return transports[0]
    return FallbackTransport(transports)


def build_single_source_transport(
    config: AppConfig,
    mirror: MirrorSettings,
    source: MirrorSourceSettings,
    *,
    logger: DebugLogger | None = None,
    log_details: bool = False,
) -> TransportClient:
    """Build a transport for a single peer source, using that source's own URL."""
    return _build_single_transport(
        config,
        replace(mirror, sources=(source,)),
        logger=logger,
        log_details=log_details,
    )


class FallbackTransport:
    def __init__(self, transports: list[TransportClient]):
        self._transports = transports

    def fetch(self, relative_path: str) -> FetchResponse:
        failure_messages: list[str] = []
        saw_transient_error = False
        for transport in self._transports:
            try:
                return transport.fetch(relative_path)
            except TransientOperationError as exc:
                saw_transient_error = True
                failure_messages.append(str(exc))
            except IntegrityViolation as exc:
                failure_messages.append(str(exc))
        _raise_all_sources_failed(
            relative_path,
            failure_messages=failure_messages,
            saw_transient_error=saw_transient_error,
        )

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback: ByteProgressCallback | None = None,
    ) -> FetchMetadata:
        failure_messages: list[str] = []
        saw_transient_error = False
        for transport in self._transports:
            try:
                return transport.fetch_to_path(
                    relative_path,
                    destination,
                    progress_callback=progress_callback,
                )
            except TransientOperationError as exc:
                saw_transient_error = True
                failure_messages.append(str(exc))
            except IntegrityViolation as exc:
                failure_messages.append(str(exc))
        _raise_all_sources_failed(
            relative_path,
            failure_messages=failure_messages,
            saw_transient_error=saw_transient_error,
        )


def _build_single_transport(
    config: AppConfig,
    mirror: MirrorSettings,
    *,
    logger: DebugLogger | None = None,
    log_details: bool = False,
) -> TransportClient:
    if mirror.transport in {"http", "https"}:
        return HTTPTransport(config, mirror, logger=logger, log_details=log_details)
    if mirror.transport == "file":
        return FileTransport(mirror, logger=logger, log_details=log_details)
    if mirror.transport == "rsync":
        return RsyncTransport(config, mirror, logger=logger, log_details=log_details)
    raise IntegrityViolation(f"unsupported transport: {mirror.transport}")


def _build_rsync_source(base_source: str, relative_path: str) -> str:
    normalized = relative_path.lstrip("/")
    if _is_remote_rsync_source(base_source):
        return f"{base_source}/{normalized}"
    return str((Path(base_source) / normalized).resolve())


def _normalize_rsync_base_source(source: str) -> str:
    if source == "/":
        return source
    return source.rstrip("/")


def _is_remote_rsync_source(source: str) -> bool:
    return source.startswith("rsync://") or "::" in source or _looks_like_remote_shell_source(source)


def _is_rsync_daemon_source(source: str) -> bool:
    return source.startswith("rsync://") or "::" in source


def _build_rsync_command(
    *,
    base_source: str,
    source: str,
    destination: Path,
    connect_timeout: int,
    read_timeout: int,
) -> list[str]:
    command = [
        "rsync",
        "--archive",
        "--copy-links",
        "--partial",
        f"--timeout={read_timeout}",
    ]
    if _is_rsync_daemon_source(base_source):
        command.append(f"--contimeout={connect_timeout}")
    command.extend([source, str(destination)])
    return command


def _looks_like_remote_shell_source(source: str) -> bool:
    if "://" in source or source.startswith(("/", "./", "../", "~")):
        return False
    host, separator, path = source.partition(":")
    return bool(separator and host and path)


def _run_rsync(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise IntegrityViolation("rsync binary not found: rsync") from exc


def _ensure_materialized_rsync_file(destination: Path, source: str) -> None:
    if destination.is_symlink():
        raise IntegrityViolation(
            f"rsync preserved a symlink for {source}; expected materialized file content"
        )
    if not destination.exists():
        raise IntegrityViolation(f"rsync did not materialize file content for {source}")
    if destination.is_dir():
        raise IntegrityViolation(f"rsync materialized a directory for {source}; expected a file")


def _raise_all_sources_failed(
    relative_path: str, *, failure_messages: list[str], saw_transient_error: bool
) -> NoReturn:
    message = "; ".join(failure_messages) or "no mirror sources were available"
    if saw_transient_error:
        raise TransientOperationError(f"all configured sources failed for {relative_path}: {message}")
    raise IntegrityViolation(f"all configured sources failed for {relative_path}: {message}")


def _rsync_missing_path(returncode: int, stderr: str) -> bool:
    if returncode not in {3, 23, 24}:
        return False
    lowered = stderr.lower()
    return "no such file or directory" in lowered or "link_stat" in lowered


def _seed_digest_from_path(digest: object, path: Path) -> None:
    """Feed existing file bytes into digest to support resume hashing."""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)  # type: ignore[attr-defined]


def _existing_destination_size(path: Path) -> int:
    if not path.exists():
        return 0
    return path.stat().st_size


def _http_resume_response_matches(response: object, resume_offset: int) -> bool:
    headers = getattr(response, "headers", None)
    if headers is None:
        return False
    content_range = headers.get("Content-Range")
    if content_range is None:
        return False
    return content_range.lower().startswith(f"bytes {resume_offset}-")


def _discard_partial_download(
    path: Path,
    progress_callback: ByteProgressCallback | None,
    *,
    retained_bytes: int,
) -> None:
    _unlink_if_exists(path)
    _rollback_progress(progress_callback, retained_bytes)


def _unlink_if_exists(path: Path) -> None:
    if path.exists():
        path.unlink()


def _report_progress(
    progress_callback: ByteProgressCallback | None, amount: int
) -> None:
    if progress_callback is None or amount <= 0:
        return
    progress_callback(amount)


def _rollback_progress(
    progress_callback: ByteProgressCallback | None, amount: int
) -> None:
    if progress_callback is None or amount <= 0:
        return
    progress_callback(-amount)
