from __future__ import annotations

import gzip
import json
import lzma
import os
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing, suppress
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, NoReturn, cast
from uuid import uuid4

from .config import (
    AppConfig,
    MirrorSettings,
    MirrorSourceSettings,
    normalized_source_reference,
)
from .errors import (
    ConfigValidationError,
    IntegrityViolation,
    LockUnavailableError,
    TransientOperationError,
    ValidationIssue,
)
from .exit_codes import ExitCode
from .logging import StructuredLogger
from .progress import ProgressBar
from .storage import (
    ArtifactProvenanceRecord,
    BlobRecord,
    CohortPeerRecord,
    LockLease,
    MirrorIndexRecord,
    MirrorPackageRecord,
    MirrorSourcePackageRecord,
    SQLiteLockManager,
    SuiteCohortRecord,
    apply_migrations,
    connect_database,
    finish_operation,
    get_pool_blob,
    record_event,
    record_operation_start,
    replace_mirror_indexes,
    replace_mirror_packages,
    replace_mirror_source_packages,
    sync_mirrors,
    update_mirror_sync_failure,
    update_mirror_sync_success,
    upsert_pool_blob,
)
from .transport import (
    FallbackTransport,
    FetchMetadata,
    TransportClient,
    build_single_source_transport,
)

_STATUS_WRITE_INTERVAL_SECONDS = 0.25


@dataclass(frozen=True)
class ReleaseChecksum:
    relative_path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class ParsedPackage:
    package_name: str
    version: str
    architecture: str
    filename: str
    size: int
    sha256: str
    control_fields: dict[str, str]


@dataclass(frozen=True)
class ParsedSourcePackage:
    source_name: str
    version: str
    component: str
    directory: str
    files: list[dict[str, object]]
    control_fields: dict[str, str]


@dataclass(frozen=True)
class PlannedBinaryIndex:
    suite: str
    stored_relative_path: str
    target: ReleaseChecksum
    packages: list[ParsedPackage]


@dataclass(frozen=True)
class PlannedSourceIndex:
    suite: str
    stored_relative_path: str
    target: ReleaseChecksum
    packages: list[ParsedSourcePackage]


@dataclass(frozen=True)
class VerifiedIndexPlan:
    primary_release_sha256: str | None
    release_metadata_count: int
    planned_binary_indexes: list[PlannedBinaryIndex]
    planned_source_indexes: list[PlannedSourceIndex]
    index_records: list[MirrorIndexRecord]
    total_index_targets: int
    total_index_bytes: int
    bytes_transferred: int


@dataclass(frozen=True)
class PendingDownloadSummary:
    file_count: int
    total_bytes: int


@dataclass(frozen=True)
class PendingArtifactDownload:
    suite: str
    artifact_relative_path: str
    expected_sha256: str
    expected_size: int
    category: str


@dataclass(frozen=True)
class PreparedPendingDownloads:
    summary: PendingDownloadSummary
    cached_blobs: dict[str, BlobRecord]
    artifacts: list[PendingArtifactDownload]
    tasks: list[PendingArtifactDownload]


@dataclass(frozen=True)
class DownloadedArtifact:
    blob: BlobRecord
    bytes_downloaded: int
    category: str
    source_url: str
    peer_name: str


@dataclass(frozen=True)
class CohortPeer:
    name: str
    source: MirrorSourceSettings
    transport: TransportClient


@dataclass(frozen=True)
class SuiteCohort:
    domain: str
    suite: str
    release_content: bytes
    release_source_url: str
    signature_bytes: int
    signature_mode: str
    admitted_peers: list[CohortPeer]
    quarantined_peers: list[tuple[str, str]]
    transport: TransportClient


@dataclass
class _ActiveDownloadState:
    task: PendingArtifactDownload
    started_at: str
    downloaded_bytes: int = 0

    def advance(self, amount: int) -> None:
        self.downloaded_bytes = max(
            0,
            min(self.task.expected_size, self.downloaded_bytes + amount),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "suite": self.task.suite,
            "category": self.task.category,
            "artifact_relative_path": self.task.artifact_relative_path,
            "expected_size": self.task.expected_size,
            "downloaded_bytes": self.downloaded_bytes,
            "started_at": self.started_at,
        }


@dataclass
class _PeerDispatcherState:
    peer_name: str
    source_url: str
    completed_files: int = 0
    active_downloads: dict[str, _ActiveDownloadState] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        active_transfers = len(self.active_downloads)
        active_expected_bytes = sum(
            active_download.task.expected_size
            for active_download in self.active_downloads.values()
        )
        active_downloaded_bytes = sum(
            active_download.downloaded_bytes
            for active_download in self.active_downloads.values()
        )
        active_remaining_bytes = max(0, active_expected_bytes - active_downloaded_bytes)
        return {
            "peer_name": self.peer_name,
            "source_url": self.source_url,
            "active_transfers": active_transfers,
            "active_expected_bytes": active_expected_bytes,
            "active_downloaded_bytes": active_downloaded_bytes,
            "inflight_bytes": active_remaining_bytes,
            "completed_files": self.completed_files,
            "active_downloads": [
                active_download.to_dict()
                for _, active_download in sorted(
                    self.active_downloads.items(),
                    key=lambda item: item[1].task.artifact_relative_path,
                )
            ],
        }


@dataclass(frozen=True)
class _SuiteDispatcherState:
    suite: str
    peer_names: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"suite": self.suite, "peers": list(self.peer_names)}


def _dispatcher_status_path(config: AppConfig, mirror_name: str) -> Path:
    return config.paths.temp_path / "dispatcher-status" / f"{mirror_name}.json"


def load_dispatcher_status(config: AppConfig, mirror_name: str) -> dict[str, object] | None:
    path = _dispatcher_status_path(config, mirror_name)
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise IntegrityViolation(f"dispatcher status payload for '{mirror_name}' is not an object")
    return cast(dict[str, object], payload)


def _dispatch_task_key(task: PendingArtifactDownload) -> str:
    return f"{task.suite}:{task.expected_sha256}:{task.artifact_relative_path}"


class _DispatcherStatusWriter:
    def __init__(
        self,
        *,
        config: AppConfig,
        mirror_name: str,
        operation_id: str,
    ) -> None:
        self._path = _dispatcher_status_path(config, mirror_name)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._mirror_name = mirror_name
        self._operation_id = operation_id
        self._lock = threading.Lock()
        self._status = "running"
        self._phase = "planning"
        self._error: str | None = None
        self._started_at = _utc_now()
        self._updated_at = self._started_at
        self._completed_at: str | None = None
        self._worker_limit = 0
        self._total_files = 0
        self._total_bytes = 0
        self._completed_files = 0
        self._completed_bytes = 0
        self._active_workers = 0
        self._peers: dict[str, _PeerDispatcherState] = {}
        self._suites: tuple[_SuiteDispatcherState, ...] = ()
        self._last_write_at = 0.0
        self._write(force=True)

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self._phase = phase
            self._updated_at = _utc_now()
        self._write(force=True)

    def configure_downloads(
        self,
        *,
        worker_limit: int,
        tasks: list[PendingArtifactDownload],
        admitted_peers_by_suite: dict[str, list[CohortPeer]],
    ) -> None:
        with self._lock:
            self._worker_limit = worker_limit
            self._total_files = len(tasks)
            self._total_bytes = sum(task.expected_size for task in tasks)
            self._suites = tuple(
                _SuiteDispatcherState(
                    suite=suite,
                    peer_names=tuple(peer.name for peer in peers),
                )
                for suite, peers in sorted(admitted_peers_by_suite.items())
            )
            for peers in admitted_peers_by_suite.values():
                for peer in peers:
                    self._peers.setdefault(
                        peer.name,
                        _PeerDispatcherState(peer_name=peer.name, source_url=peer.source.url),
                    )
            self._phase = "downloading"
            self._updated_at = _utc_now()
        self._write(force=True)

    def start_transfer(self, peer: CohortPeer, task: PendingArtifactDownload) -> None:
        with self._lock:
            peer_state = self._peers.setdefault(
                peer.name,
                _PeerDispatcherState(peer_name=peer.name, source_url=peer.source.url),
            )
            task_key = _dispatch_task_key(task)
            if task_key in peer_state.active_downloads:
                raise RuntimeError(
                    f"dispatcher status already tracks active task '{task.artifact_relative_path}' "
                    f"for peer '{peer.name}'"
                )
            peer_state.active_downloads[task_key] = _ActiveDownloadState(
                task=task,
                started_at=_utc_now(),
            )
            self._active_workers += 1
            self._updated_at = _utc_now()
        self._write(force=True)

    def advance_transfer(self, peer_name: str, task: PendingArtifactDownload, amount: int) -> None:
        with self._lock:
            peer_state = self._peers.get(peer_name)
            if peer_state is None:
                raise RuntimeError(f"dispatcher status has no peer state for '{peer_name}'")
            task_key = _dispatch_task_key(task)
            active_download = peer_state.active_downloads.get(task_key)
            if active_download is None:
                raise RuntimeError(
                    f"dispatcher status has no active task '{task.artifact_relative_path}' "
                    f"for peer '{peer_name}'"
                )
            active_download.advance(amount)
            self._updated_at = _utc_now()
        self._write(force=False)

    def finish_transfer(self, peer_name: str, task: PendingArtifactDownload, *, success: bool) -> None:
        with self._lock:
            peer_state = self._peers.get(peer_name)
            if peer_state is None:
                raise RuntimeError(f"dispatcher status has no peer state for '{peer_name}'")
            task_key = _dispatch_task_key(task)
            if task_key not in peer_state.active_downloads:
                raise RuntimeError(
                    f"dispatcher status has no active task '{task.artifact_relative_path}' "
                    f"for peer '{peer_name}'"
                )
            del peer_state.active_downloads[task_key]
            self._active_workers = max(0, self._active_workers - 1)
            if success:
                peer_state.completed_files += 1
                self._completed_files += 1
                self._completed_bytes += task.expected_size
            self._updated_at = _utc_now()
        self._write(force=True)

    def finish(self, *, status: str, phase: str, error: str | None = None) -> None:
        with self._lock:
            self._status = status
            self._phase = phase
            self._error = error
            self._completed_at = _utc_now()
            self._updated_at = self._completed_at
        self._write(force=True)

    def _snapshot_locked(self) -> dict[str, object]:
        active_expected_bytes = sum(
            active_download.task.expected_size
            for peer in self._peers.values()
            for active_download in peer.active_downloads.values()
        )
        active_downloaded_bytes = sum(
            active_download.downloaded_bytes
            for peer in self._peers.values()
            for active_download in peer.active_downloads.values()
        )
        active_remaining_bytes = max(0, active_expected_bytes - active_downloaded_bytes)
        pending_files = max(0, self._total_files - self._completed_files - self._active_workers)
        pending_bytes = max(0, self._total_bytes - self._completed_bytes - active_expected_bytes)
        remaining_files = max(0, self._total_files - self._completed_files)
        remaining_bytes = max(0, pending_bytes + active_remaining_bytes)
        return {
            "mirror": self._mirror_name,
            "operation_id": self._operation_id,
            "status": self._status,
            "phase": self._phase,
            "started_at": self._started_at,
            "updated_at": self._updated_at,
            "completed_at": self._completed_at,
            "error": self._error,
            "workers": {
                "active": self._active_workers,
                "idle": max(0, self._worker_limit - self._active_workers),
                "limit": self._worker_limit,
            },
            "queue": {
                "total_files": self._total_files,
                "total_bytes": self._total_bytes,
                "completed_files": self._completed_files,
                "completed_bytes": self._completed_bytes,
                "active_files": self._active_workers,
                "active_downloaded_bytes": active_downloaded_bytes,
                "active_bytes": active_remaining_bytes,
                "active_remaining_bytes": active_remaining_bytes,
                "pending_files": pending_files,
                "pending_bytes": pending_bytes,
                "remaining_files": remaining_files,
                "remaining_bytes": remaining_bytes,
            },
            "suites": [suite.to_dict() for suite in self._suites],
            "peers": [
                peer_state.to_dict()
                for _, peer_state in sorted(self._peers.items(), key=lambda item: item[0])
            ],
        }

    def _write(self, *, force: bool) -> None:
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last_write_at < _STATUS_WRITE_INTERVAL_SECONDS:
                return
            payload = self._snapshot_locked()
            self._last_write_at = now
        temp_path = self._path.with_name(
            f".{self._path.name}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
        )
        temp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temp_path, self._path)


def sync_mirror(
    config: AppConfig,
    mirror_name: str,
    logger: Any,
    *,
    progress: ProgressBar | None = None,
    detail_logger: Any | None = None,
) -> dict[str, object]:
    total_steps = 4
    if detail_logger is None:
        detail_logger = logger
    with closing(connect_database(config.paths.database_path, config.integrity)) as connection, ExitStack() as locks:
        apply_migrations(connection)
        mirror = config.mirrors.get(mirror_name)
        if mirror is None:
            raise ConfigValidationError(
                [ValidationIssue("mirror", f"unknown mirror '{mirror_name}'")]
            )
        lock_manager = SQLiteLockManager(connection)
        lease = locks.enter_context(lock_manager.hold(f"mirror:{mirror_name}", config, logger))
        sync_mirrors(connection, config.mirrors)
        operation_id = record_operation_start(
            connection,
            kind="mirror_sync",
            target=mirror_name,
            detail={"mirror": mirror_name},
        )
        dispatcher_status = _DispatcherStatusWriter(
            config=config,
            mirror_name=mirror_name,
            operation_id=operation_id,
        )
        catalog_committed = False
        try:
            suite_cohorts = _plan_suite_cohorts(config, mirror, logger=detail_logger)
            admitted_peers_by_suite = {
                cohort.suite: cohort.admitted_peers for cohort in suite_cohorts
            }
            if progress is not None:
                progress.start_step(
                    step=1,
                    total_steps=total_steps,
                    label="Fetching release metadata",
                    total=1,
                )
            logger.info("mirror.sync", "starting mirror sync", mirror=mirror_name)
            logger.debug(
                "mirror.sync",
                "prepared mirror transport",
                mirror=mirror_name,
                transport=mirror.transport,
                source_count=len(mirror.sources) + (1 if mirror.security_url else 0),
            )
            record_event(
                connection,
                operation_id=operation_id,
                phase="start",
                level="INFO",
                message="starting mirror sync",
                context={"mirror": mirror_name},
            )

            index_plan = _plan_verified_indexes(
                connection, mirror, mirror_name, suite_cohorts, operation_id, logger
            )
            primary_release_sha256 = index_plan.primary_release_sha256
            release_metadata_count = index_plan.release_metadata_count
            planned_binary_indexes = index_plan.planned_binary_indexes
            planned_source_indexes = index_plan.planned_source_indexes
            index_records = index_plan.index_records
            total_index_targets = index_plan.total_index_targets
            total_index_bytes = index_plan.total_index_bytes
            bytes_transferred = index_plan.bytes_transferred
            release_source_count = len(suite_cohorts)
            package_records: list[MirrorPackageRecord] = []
            source_package_records: list[MirrorSourcePackageRecord] = []
            downloaded_blob_count = 0
            downloaded_source_blob_count = 0

            if progress is not None:
                progress.complete(
                    label="Fetched release metadata",
                    detail=f"{release_metadata_count}/{release_source_count} sources",
                )
            if progress is not None:
                progress.start_step(
                    step=2,
                    total_steps=total_steps,
                    label="Fetching package indexes",
                    total=total_index_bytes,
                    unit="bytes",
                    detail=f"0/{total_index_targets} indexes",
                )
            fetched_index_count = 0

            for planned_index in planned_binary_indexes:
                fetched_index_count += 1
                if progress is not None:
                    progress.advance(
                        amount=planned_index.target.size,
                        detail=f"{fetched_index_count}/{total_index_targets} indexes",
                    )

            for planned_source_index in planned_source_indexes:
                fetched_index_count += 1
                if progress is not None:
                    progress.advance(
                        amount=planned_source_index.target.size,
                        detail=f"{fetched_index_count}/{total_index_targets} indexes",
                    )

            if progress is not None:
                progress.complete(
                    label="Fetched package indexes",
                    detail=f"{total_index_targets}/{total_index_targets} indexes",
                )

            prepared_downloads = _prepare_pending_downloads(
                connection,
                config,
                planned_binary_indexes,
                planned_source_indexes,
            )
            pending_downloads = prepared_downloads.summary
            dispatcher_status.configure_downloads(
                worker_limit=min(config.network.parallelism, len(prepared_downloads.tasks)),
                tasks=prepared_downloads.tasks,
                admitted_peers_by_suite=admitted_peers_by_suite,
            )
            if progress is not None:
                progress.start_step(
                    step=3,
                    total_steps=total_steps,
                    label="Downloading package artifacts",
                    total=pending_downloads.total_bytes,
                    unit="bytes",
                    detail=f"0/{pending_downloads.file_count} files",
                    count_total=pending_downloads.file_count,
                    count_current=0,
                )
                if pending_downloads.total_bytes == 0:
                    progress.complete(
                        label="Downloading package artifacts",
                        detail="0/0 files",
                        count_current=0,
                    )
                    if progress is not None:
                        progress.start_step(
                            step=4,
                            total_steps=total_steps,
                            label="Finalizing mirror state",
                            total=1,
                            detail="materializing package records",
                        )
                    dispatcher_status.set_phase("finalizing")
            downloaded_artifacts = _materialize_pending_pool_blobs(
                connection=connection,
                config=config,
                admitted_peers_by_suite=admitted_peers_by_suite,
                tasks=prepared_downloads.tasks,
                detail_logger=detail_logger,
                progress=progress,
                total_file_count=pending_downloads.file_count,
                dispatcher_status=dispatcher_status,
                downloads_finished_callback=(
                    lambda: _begin_finalization_phase(
                        progress=progress,
                        dispatcher_status=dispatcher_status,
                        total_file_count=pending_downloads.file_count,
                    )
                ),
                persist_pool_blobs=False,
            )
            downloaded_blob_count = sum(
                1 for artifact in downloaded_artifacts.values() if artifact.category == "binary"
            )
            downloaded_source_blob_count = sum(
                1 for artifact in downloaded_artifacts.values() if artifact.category == "source"
            )
            bytes_transferred += sum(
                artifact.bytes_downloaded for artifact in downloaded_artifacts.values()
            )
            blob_by_sha = {
                **prepared_downloads.cached_blobs,
                **{
                    sha256_hex: artifact.blob
                    for sha256_hex, artifact in downloaded_artifacts.items()
                },
            }

            for binary_index_plan in planned_binary_indexes:
                for package in binary_index_plan.packages:
                    _log_verbose_download_detail(
                        config,
                        detail_logger,
                        "processing package artifact",
                        mirror=mirror_name,
                        suite=binary_index_plan.suite,
                        package=package.package_name,
                        version=package.version,
                        architecture=package.architecture,
                        artifact_path=package.filename,
                        size=package.size,
                        sha256=package.sha256,
                        source_index_path=binary_index_plan.stored_relative_path,
                    )
                    blob = _require_blob(
                        blob_by_sha,
                        sha256_hex=package.sha256,
                        expected_size=package.size,
                        artifact_relative_path=package.filename,
                    )
                    package_records.append(
                        MirrorPackageRecord(
                            package_name=package.package_name,
                            version=package.version,
                            architecture=package.architecture,
                            component=binary_index_plan.target.relative_path.split("/", 1)[0],
                            filename=package.filename,
                            size=package.size,
                            sha256=package.sha256,
                            blob_sha256=blob.sha256,
                            source_index_path=binary_index_plan.stored_relative_path,
                            control_fields_json=json.dumps(package.control_fields, sort_keys=True),
                            created_at=_utc_now(),
                        )
                    )

            for source_index_plan in planned_source_indexes:
                for source_package in source_index_plan.packages:
                    materialized_files: list[dict[str, object]] = []
                    for file_entry in source_package.files:
                        file_size = file_entry["size"]
                        if not isinstance(file_size, int):
                            raise IntegrityViolation(
                                f"source file metadata has a non-integer size for {file_entry['filename']}"
                            )
                        artifact_relative_path = (
                            f"{source_package.directory}/{file_entry['filename']}"
                        )
                        _log_verbose_download_detail(
                            config,
                            detail_logger,
                            "processing source artifact",
                            mirror=mirror_name,
                            suite=source_index_plan.suite,
                            source_name=source_package.source_name,
                            version=source_package.version,
                            artifact_path=artifact_relative_path,
                            size=file_size,
                            sha256=str(file_entry["sha256"]),
                            source_index_path=source_index_plan.stored_relative_path,
                        )
                        blob = _require_blob(
                            blob_by_sha,
                            sha256_hex=str(file_entry["sha256"]),
                            expected_size=file_size,
                            artifact_relative_path=artifact_relative_path,
                        )
                        materialized_files.append(
                            {
                                **file_entry,
                                "blob_sha256": blob.sha256,
                            }
                        )
                    source_package_records.append(
                        MirrorSourcePackageRecord(
                            source_name=source_package.source_name,
                            version=source_package.version,
                            component=source_package.component,
                            directory=source_package.directory,
                            files_json=json.dumps(materialized_files, sort_keys=True),
                            source_index_path=source_index_plan.stored_relative_path,
                            control_fields_json=json.dumps(
                                source_package.control_fields, sort_keys=True
                            ),
                            created_at=_utc_now(),
                        )
                    )

            if progress is not None:
                progress.advance(amount=0, detail="persisting downloaded blobs")

            sync_now = _utc_now()
            persisted_cohorts = _build_suite_cohort_records(suite_cohorts, sync_now)
            suite_domain_by_suite = {cohort.suite: cohort.domain for cohort in suite_cohorts}
            artifact_provenance_list = _build_artifact_provenance(
                connection=connection,
                mirror_name=mirror_name,
                artifacts=prepared_downloads.artifacts,
                downloaded_artifacts=downloaded_artifacts,
                suite_domain_by_suite=suite_domain_by_suite,
                fetched_at=sync_now,
            )

            _commit_mirror_catalog(
                connection,
                lease=lease,
                operation_id=operation_id,
                mirror_name=mirror_name,
                blobs=[artifact.blob for artifact in downloaded_artifacts.values()],
                indexes=index_records,
                packages=package_records,
                sources=source_package_records,
                release_sha256=primary_release_sha256 or "",
                bytes_transferred=bytes_transferred,
                suite_cohorts=persisted_cohorts,
                artifact_provenance=artifact_provenance_list,
            )
            catalog_committed = True
            if progress is not None:
                progress.complete(
                    label="Finalizing mirror state",
                    detail="database and pool state updated",
                )
            dispatcher_status.finish(status="completed", phase="completed")
            logger.info(
                "mirror.sync",
                "mirror sync completed",
                mirror=mirror_name,
                package_count=len(package_records),
                source_package_count=len(source_package_records),
                downloaded_blob_count=downloaded_blob_count,
                downloaded_source_blob_count=downloaded_source_blob_count,
                bytes_transferred=bytes_transferred,
            )
            return {
                "mirror": mirror_name,
                "package_count": len(package_records),
                "source_package_count": len(source_package_records),
                "downloaded_blob_count": downloaded_blob_count,
                "downloaded_source_blob_count": downloaded_source_blob_count,
                "bytes_transferred": bytes_transferred,
                "release_sha256": primary_release_sha256,
            }
        except Exception as exc:
            if catalog_committed:
                raise
            message = str(exc)
            with suppress(LockUnavailableError), lock_manager.writing(lease):
                update_mirror_sync_failure(
                    connection, mirror_name=mirror_name, error_message=message, commit=False
                )
            record_event(
                connection,
                operation_id=operation_id,
                phase="error",
                level="ERROR",
                message="mirror sync failed",
                context={"mirror": mirror_name, "error": message},
            )
            exit_code = getattr(exc, "exit_code", ExitCode.INTERNAL_ERROR)
            finish_operation(
                connection,
                operation_id=operation_id,
                status="failed",
                exit_code=int(exit_code),
                detail={"mirror": mirror_name, "error": message},
            )
            if progress is not None:
                progress.abort(f"Step failed: {message}")
            dispatcher_status.finish(status="failed", phase="failed", error=message)
            raise

def _plan_verified_indexes(
    connection: sqlite3.Connection,
    mirror: MirrorSettings,
    mirror_name: str,
    suite_cohorts: list[SuiteCohort],
    operation_id: str,
    logger: StructuredLogger,
) -> VerifiedIndexPlan:
    bytes_transferred = 0
    primary_release_sha256: str | None = None
    release_metadata_count = 0
    planned_binary_indexes: list[PlannedBinaryIndex] = []
    planned_source_indexes: list[PlannedSourceIndex] = []
    index_records: list[MirrorIndexRecord] = []
    total_index_targets = 0
    total_index_bytes = 0

    for cohort in suite_cohorts:
        for peer_name, reason in cohort.quarantined_peers:
            logger.warning(
                "mirror.cohort",
                "peer quarantined from sync",
                mirror=mirror_name,
                suite=cohort.suite,
                peer=peer_name,
                reason=reason,
            )
        release_content = cohort.release_content
        signature_bytes = cohort.signature_bytes
        signature_mode = cohort.signature_mode
        release_source_url = cohort.release_source_url
        if primary_release_sha256 is None:
            primary_release_sha256 = _sha256_hex(release_content)
        release_relative_path = f"dists/{cohort.suite}/Release"
        bytes_transferred += signature_bytes
        release_sha256 = _sha256_hex(release_content)
        release_checksums = _parse_release(release_content)
        logger.debug(
            "mirror.sync",
            "fetched release metadata",
            mirror=mirror_name,
            release_path=release_relative_path,
            source_url=release_source_url,
            signature_mode=signature_mode,
            checksum_count=len(release_checksums),
            source=cohort.domain,
        )
        record_event(
            connection,
            operation_id=operation_id,
            phase="release",
            level="INFO",
            message="fetched Release metadata",
            context={
                "mirror": mirror_name,
                "release_path": release_relative_path,
                "release_sha256": release_sha256,
                "signature_mode": signature_mode,
                "source_url": release_source_url,
                "source": cohort.domain,
            },
        )
        release_metadata_count += 1

        binary_index_targets = _plan_binary_index_targets(mirror, release_checksums)
        source_index_targets = (
            _plan_source_index_targets(mirror, release_checksums)
            if mirror.include_sources
            else []
        )
        total_index_targets += len(binary_index_targets) + len(source_index_targets)
        total_index_bytes += sum(target.size for target in binary_index_targets) + sum(
            target.size for target in source_index_targets
        )
        logger.debug(
            "mirror.sync",
            "planned mirror indexes",
            mirror=mirror_name,
            binary_index_count=len(binary_index_targets),
            source_index_count=len(source_index_targets),
            source=cohort.domain,
        )

        for target in binary_index_targets:
            full_relative_path = f"dists/{cohort.suite}/{target.relative_path}"
            index_response = cohort.transport.fetch(full_relative_path)
            bytes_transferred += len(index_response.content)
            _verify_content(
                index_response.content,
                expected_sha256=target.sha256,
                expected_size=target.size,
                label=target.relative_path,
            )
            packages = _parse_packages_index(target.relative_path, index_response.content)
            stored_relative_path = _stored_index_path(cohort.suite, target.relative_path)
            logger.debug(
                "mirror.sync",
                "parsed package index",
                mirror=mirror_name,
                index_path=stored_relative_path,
                source_url=index_response.source_url,
                package_count=len(packages),
                source=cohort.domain,
            )
            planned_binary_indexes.append(
                PlannedBinaryIndex(
                    suite=cohort.suite,
                    stored_relative_path=stored_relative_path,
                    target=target,
                    packages=packages,
                )
            )
            index_records.append(
                MirrorIndexRecord(
                    relative_path=stored_relative_path,
                    checksum_sha256=target.sha256,
                    size=target.size,
                    compression=_compression_name(target.relative_path),
                    fetched_at=_utc_now(),
                    source_url=index_response.source_url,
                    domain=cohort.domain,
                )
            )
            record_event(
                connection,
                operation_id=operation_id,
                phase="index",
                level="INFO",
                message="fetched package index",
                context={
                    "mirror": mirror_name,
                    "index_path": stored_relative_path,
                    "package_count": len(packages),
                    "source": cohort.domain,
                },
            )

        for target in source_index_targets:
            full_relative_path = f"dists/{cohort.suite}/{target.relative_path}"
            index_response = cohort.transport.fetch(full_relative_path)
            bytes_transferred += len(index_response.content)
            _verify_content(
                index_response.content,
                expected_sha256=target.sha256,
                expected_size=target.size,
                label=target.relative_path,
            )
            source_packages = _parse_sources_index(target.relative_path, index_response.content)
            stored_relative_path = _stored_index_path(cohort.suite, target.relative_path)
            logger.debug(
                "mirror.sync",
                "parsed source index",
                mirror=mirror_name,
                index_path=stored_relative_path,
                source_url=index_response.source_url,
                source_package_count=len(source_packages),
                source=cohort.domain,
            )
            planned_source_indexes.append(
                PlannedSourceIndex(
                    suite=cohort.suite,
                    stored_relative_path=stored_relative_path,
                    target=target,
                    packages=source_packages,
                )
            )
            index_records.append(
                MirrorIndexRecord(
                    relative_path=stored_relative_path,
                    checksum_sha256=target.sha256,
                    size=target.size,
                    compression=_compression_name(target.relative_path),
                    fetched_at=_utc_now(),
                    source_url=index_response.source_url,
                    domain=cohort.domain,
                )
            )
            record_event(
                connection,
                operation_id=operation_id,
                phase="source-index",
                level="INFO",
                message="fetched source index",
                context={
                    "mirror": mirror_name,
                    "index_path": stored_relative_path,
                    "source_package_count": len(source_packages),
                    "source": cohort.domain,
                },
            )

    return VerifiedIndexPlan(
        primary_release_sha256=primary_release_sha256,
        release_metadata_count=release_metadata_count,
        planned_binary_indexes=planned_binary_indexes,
        planned_source_indexes=planned_source_indexes,
        index_records=index_records,
        total_index_targets=total_index_targets,
        total_index_bytes=total_index_bytes,
        bytes_transferred=bytes_transferred,
    )


def _commit_mirror_catalog(
    connection: sqlite3.Connection,
    *,
    lease: LockLease,
    operation_id: str,
    mirror_name: str,
    blobs: list[BlobRecord],
    indexes: list[MirrorIndexRecord],
    packages: list[MirrorPackageRecord],
    sources: list[MirrorSourcePackageRecord],
    release_sha256: str,
    bytes_transferred: int,
    suite_cohorts: list[SuiteCohortRecord],
    artifact_provenance: list[ArtifactProvenanceRecord],
) -> None:
    with SQLiteLockManager(connection).writing(lease):
        for blob in blobs:
            upsert_pool_blob(connection, blob, commit=False)
        replace_mirror_indexes(connection, mirror_name, indexes, commit=False)
        replace_mirror_packages(connection, mirror_name, packages, commit=False)
        replace_mirror_source_packages(connection, mirror_name, sources, commit=False)
        update_mirror_sync_success(
            connection,
            mirror_name=mirror_name,
            release_sha256=release_sha256,
            package_count=len(packages),
            bytes_transferred=bytes_transferred,
            suite_cohorts=suite_cohorts,
            artifact_provenance=artifact_provenance,
            commit=False,
        )
        finish_operation(
            connection,
            operation_id=operation_id,
            status="success",
            exit_code=int(ExitCode.SUCCESS),
            detail={
                "mirror": mirror_name,
                "package_count": len(packages),
                "source_package_count": len(sources),
                "bytes_transferred": bytes_transferred,
            },
            commit=False,
        )


def _prepare_pending_downloads(
    connection: sqlite3.Connection,
    config: AppConfig,
    planned_binary_indexes: list[PlannedBinaryIndex],
    planned_source_indexes: list[PlannedSourceIndex],
) -> PreparedPendingDownloads:
    seen_sizes: dict[str, int] = {}
    cached_blobs: dict[str, BlobRecord] = {}
    artifacts: list[PendingArtifactDownload] = []
    tasks: list[PendingArtifactDownload] = []

    def _append_task(
        *,
        suite: str,
        artifact_relative_path: str,
        expected_sha256: str,
        expected_size: int,
        category: str,
    ) -> None:
        existing_size = seen_sizes.get(expected_sha256)
        if existing_size is not None:
            if existing_size != expected_size:
                raise IntegrityViolation(
                    f"conflicting sizes for {artifact_relative_path}: "
                    f"expected {existing_size} and {expected_size} for {expected_sha256}"
                )
            return
        seen_sizes[expected_sha256] = expected_size
        artifact = PendingArtifactDownload(
            suite=suite,
            artifact_relative_path=artifact_relative_path,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            category=category,
        )
        artifacts.append(artifact)
        existing_blob = _materialized_pool_blob(
            connection,
            config,
            sha256_hex=expected_sha256,
            expected_size=expected_size,
        )
        if existing_blob is not None:
            cached_blobs[expected_sha256] = existing_blob
            return
        tasks.append(artifact)

    for planned_index in planned_binary_indexes:
        for package in planned_index.packages:
            _append_task(
                suite=planned_index.suite,
                artifact_relative_path=package.filename,
                expected_sha256=package.sha256,
                expected_size=package.size,
                category="binary",
            )

    for source_index_plan in planned_source_indexes:
        for source_package in source_index_plan.packages:
            for file_entry in source_package.files:
                file_size = file_entry["size"]
                if not isinstance(file_size, int):
                    raise IntegrityViolation(
                        f"source file metadata has a non-integer size for {file_entry['filename']}"
                    )
                file_sha256 = str(file_entry["sha256"])
                _append_task(
                    suite=source_index_plan.suite,
                    artifact_relative_path=f"{source_package.directory}/{file_entry['filename']}",
                    expected_sha256=file_sha256,
                    expected_size=file_size,
                    category="source",
                )

    summary = PendingDownloadSummary(
        file_count=len(tasks),
        total_bytes=sum(task.expected_size for task in tasks),
    )
    return PreparedPendingDownloads(
        summary=summary,
        cached_blobs=cached_blobs,
        artifacts=artifacts,
        tasks=tasks,
    )


class PeerLoadTracker:
    """Thread-safe tracker of in-flight work per peer for adaptive scheduling.

    Workers call ``least_loaded_first`` at task-start to derive a deterministic
    candidate order.  Each actual fetch attempt then brackets
    ``peer.transport.fetch_to_path(...)`` with ``acquire`` / ``release`` so
    the charged load always follows the peer currently serving the active
    download attempt, including cross-peer fallback. Active transfer count is
    compared before bytes so a peer with one large active download is still
    preferred over a peer already handling multiple artifacts.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, int] = {}
        self._inflight: dict[str, int] = {}

    def acquire(self, peer_name: str, bytes_count: int) -> None:
        with self._lock:
            self._active[peer_name] = self._active.get(peer_name, 0) + 1
            self._inflight[peer_name] = self._inflight.get(peer_name, 0) + bytes_count

    def release(self, peer_name: str, bytes_count: int) -> None:
        with self._lock:
            self._active[peer_name] = max(0, self._active.get(peer_name, 0) - 1)
            self._inflight[peer_name] = max(
                0, self._inflight.get(peer_name, 0) - bytes_count
            )

    def least_loaded_first(self, peers: list[CohortPeer]) -> tuple[CohortPeer, ...]:
        """Return *peers* sorted by active transfer count, then in-flight bytes."""
        with self._lock:
            return tuple(
                sorted(
                    peers,
                    key=lambda p: (
                        self._active.get(p.name, 0),
                        self._inflight.get(p.name, 0),
                    ),
                )
            )


def _materialize_pending_pool_blobs(
    *,
    connection: sqlite3.Connection,
    config: AppConfig,
    admitted_peers_by_suite: dict[str, list[CohortPeer]],
    tasks: list[PendingArtifactDownload],
    detail_logger: Any,
    progress: ProgressBar | None,
    total_file_count: int,
    dispatcher_status: _DispatcherStatusWriter | None = None,
    downloads_finished_callback: Callable[[], None] | None = None,
    persist_pool_blobs: bool = True,
) -> dict[str, DownloadedArtifact]:
    if not tasks:
        return {}

    max_workers = min(config.network.parallelism, len(tasks))
    completed_download_count = 0
    completion_lock = threading.Lock()
    downloaded_artifacts: dict[str, DownloadedArtifact] = {}
    peer_load = PeerLoadTracker()

    _log_verbose_download_detail(
        config,
        detail_logger,
        "starting artifact download batch",
        download_count=len(tasks),
        worker_count=max_workers,
    )

    def _progress_bytes(amount: int) -> None:
        if progress is None:
            return
        with completion_lock:
            detail = _progress_detail(
                completed_download_count=completed_download_count,
                total_file_count=total_file_count,
            )
        progress.advance(
            amount=amount,
            detail=detail,
            count_current=completed_download_count,
        )

    def _mark_download_complete(completed_size: int, completed_elapsed: float) -> None:
        nonlocal completed_download_count
        if progress is None:
            return
        with completion_lock:
            completed_download_count += 1
            detail = _progress_detail(
                completed_download_count=completed_download_count,
                total_file_count=total_file_count,
            )
        progress.advance(
            amount=0,
            detail=detail,
            count_current=completed_download_count,
            completed_sample_bytes=completed_size,
            completed_sample_elapsed=completed_elapsed,
        )

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="amp-mirror") as executor:
        future_to_task = {}
        downloads_finished_signaled = False
        for task in sorted(tasks, key=lambda t: t.expected_size, reverse=True):
            future = executor.submit(
                copy_context().run,
                _download_pool_blob_task,
                config,
                admitted_peers_by_suite,
                task,
                peer_load,
                detail_logger,
                _progress_bytes,
                _mark_download_complete,
                dispatcher_status,
            )
            future_to_task[future] = task

        try:
            for future in as_completed(future_to_task):
                task = future_to_task[future]
                artifact = future.result()
                if (
                    not downloads_finished_signaled
                    and downloads_finished_callback is not None
                    and all(done_future.done() for done_future in future_to_task)
                    and all(done_future.exception() is None for done_future in future_to_task)
                ):
                    downloads_finished_callback()
                    downloads_finished_signaled = True
                if persist_pool_blobs:
                    upsert_pool_blob(connection, artifact.blob)
                downloaded_artifacts[task.expected_sha256] = artifact
        except Exception:
            for pending_future in future_to_task:
                pending_future.cancel()
            raise

    return downloaded_artifacts


def _download_pool_blob_task(
    config: AppConfig,
    admitted_peers_by_suite: dict[str, list[CohortPeer]],
    task: PendingArtifactDownload,
    peer_load: PeerLoadTracker,
    detail_logger: Any,
    progress_callback: Callable[[int], None] | None,
    download_complete_callback: Callable[[int, float], None] | None,
    dispatcher_status: _DispatcherStatusWriter | None,
) -> DownloadedArtifact:
    peers = admitted_peers_by_suite.get(task.suite)
    if not peers:
        raise IntegrityViolation(f"no admitted peers available for suite '{task.suite}'")

    # Select candidate order at execution time (not submission time) so that
    # peers with less in-flight work are preferred, reducing imbalance when
    # artifact sizes vary widely across tasks.
    candidate_peers = peer_load.least_loaded_first(peers)
    relative_path = _pool_relative_path(task.expected_sha256)
    destination = config.paths.pool_path / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = config.paths.temp_path / f"{task.expected_sha256}-{uuid4().hex}.tmp"
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    if temp_path.exists():
        temp_path.unlink()

    metadata: FetchMetadata | None = None
    peer_name_used: str = ""
    dispatcher_transfer_open = False
    _log_verbose_download_detail(
        config,
        detail_logger,
        "downloading artifact",
        artifact_path=task.artifact_relative_path,
        sha256=task.expected_sha256,
        size=task.expected_size,
        temp_path=str(temp_path),
        pool_path=str(destination),
    )
    download_started_at = time.monotonic()
    try:
        metadata, peer_name_used = _fetch_verified_pool_artifact(
            config=config,
            candidate_peers=candidate_peers,
            task=task,
            temp_path=temp_path,
            peer_load=peer_load,
            detail_logger=detail_logger,
            progress_callback=progress_callback,
            dispatcher_status=dispatcher_status,
        )
        dispatcher_transfer_open = dispatcher_status is not None
        _log_verbose_download_detail(
            config,
            detail_logger,
            "fetched artifact",
            artifact_path=task.artifact_relative_path,
            sha256=task.expected_sha256,
            size=task.expected_size,
            temp_path=str(temp_path),
            source_url=metadata.source_url,
            etag=metadata.etag,
            last_modified=metadata.last_modified,
        )
        os.replace(temp_path, destination)
        _log_verbose_download_detail(
            config,
            detail_logger,
            "stored artifact",
            artifact_path=task.artifact_relative_path,
            sha256=task.expected_sha256,
            size=task.expected_size,
            pool_path=str(destination),
            source_url=metadata.source_url if metadata is not None else None,
        )
        if dispatcher_status is not None:
            dispatcher_status.finish_transfer(peer_name_used, task, success=True)
            dispatcher_transfer_open = False
        if download_complete_callback is not None:
            download_complete_callback(
                task.expected_size,
                max(0.0, time.monotonic() - download_started_at),
            )
    except Exception:
        if dispatcher_status is not None and dispatcher_transfer_open:
            dispatcher_status.finish_transfer(peer_name_used, task, success=False)
            dispatcher_transfer_open = False
        raise
    finally:
        if temp_path.exists():
            temp_path.unlink()

    blob = BlobRecord(
        sha256=task.expected_sha256,
        size=task.expected_size,
        relative_path=relative_path,
        created_at=_utc_now(),
    )
    return DownloadedArtifact(
        blob=blob,
        bytes_downloaded=task.expected_size,
        category=task.category,
        source_url=metadata.source_url,
        peer_name=peer_name_used,
    )


def _fetch_verified_pool_artifact(
    *,
    config: AppConfig,
    candidate_peers: tuple[CohortPeer, ...],
    task: PendingArtifactDownload,
    temp_path: Path,
    peer_load: PeerLoadTracker,
    detail_logger: Any,
    progress_callback: Callable[[int], None] | None,
    dispatcher_status: _DispatcherStatusWriter | None,
) -> tuple[FetchMetadata, str]:
    if not candidate_peers:
        raise IntegrityViolation(
            f"no admitted peers available for artifact {task.artifact_relative_path}"
        )

    total_integrity_attempts = config.network.artifact_integrity_retry_count + 1
    failure_messages: list[str] = []
    saw_transient_error = False
    next_peer_index = 0

    for integrity_attempt in range(1, total_integrity_attempts + 1):
        for _ in range(len(candidate_peers)):
            peer = candidate_peers[next_peer_index % len(candidate_peers)]
            next_peer_index += 1
            if temp_path.exists():
                temp_path.unlink()
            downloaded_bytes = 0

            def _attempt_progress(amount: int) -> None:
                nonlocal downloaded_bytes
                downloaded_bytes += amount
                if progress_callback is not None:
                    progress_callback(amount)
                if dispatcher_status is not None:
                    dispatcher_status.advance_transfer(peer.name, task, amount)

            peer_load.acquire(peer.name, task.expected_size)
            try:
                if dispatcher_status is not None:
                    dispatcher_status.start_transfer(peer, task)
                try:
                    metadata = peer.transport.fetch_to_path(
                        task.artifact_relative_path,
                        temp_path,
                        progress_callback=_attempt_progress,
                    )
                finally:
                    peer_load.release(peer.name, task.expected_size)
            except TransientOperationError as exc:
                saw_transient_error = True
                failure_messages.append(f"{peer.name}: {exc}")
                if progress_callback is not None and downloaded_bytes > 0:
                    progress_callback(-downloaded_bytes)
                if dispatcher_status is not None:
                    dispatcher_status.finish_transfer(peer.name, task, success=False)
                _log_verbose_download_detail(
                    config,
                    detail_logger,
                    "artifact peer fetch failed",
                    artifact_path=task.artifact_relative_path,
                    sha256=task.expected_sha256,
                    size=task.expected_size,
                    peer=peer.name,
                    source_url=peer.source.url,
                    error=str(exc),
                )
                continue
            except IntegrityViolation as exc:
                failure_messages.append(f"{peer.name}: {exc}")
                if progress_callback is not None and downloaded_bytes > 0:
                    progress_callback(-downloaded_bytes)
                if dispatcher_status is not None:
                    dispatcher_status.finish_transfer(peer.name, task, success=False)
                _log_verbose_download_detail(
                    config,
                    detail_logger,
                    "artifact peer fetch failed",
                    artifact_path=task.artifact_relative_path,
                    sha256=task.expected_sha256,
                    size=task.expected_size,
                    peer=peer.name,
                    source_url=peer.source.url,
                    error=str(exc),
                )
                continue

            try:
                _verify_artifact(temp_path, task=task, metadata=metadata)
                return metadata, peer.name
            except IntegrityViolation as exc:
                failure_messages.append(f"{peer.name}: {exc}")
                if progress_callback is not None and downloaded_bytes:
                    progress_callback(-downloaded_bytes)
                if dispatcher_status is not None and downloaded_bytes:
                    dispatcher_status.advance_transfer(peer.name, task, -downloaded_bytes)
                if temp_path.exists():
                    temp_path.unlink()
                if dispatcher_status is not None:
                    dispatcher_status.finish_transfer(peer.name, task, success=False)
                will_retry = integrity_attempt < total_integrity_attempts
                backoff_seconds = (
                    config.network.backoff_seconds * integrity_attempt if will_retry else 0
                )
                _log_verbose_download_detail(
                    config,
                    detail_logger,
                    "artifact integrity verification failed",
                    artifact_path=task.artifact_relative_path,
                    sha256=task.expected_sha256,
                    size=task.expected_size,
                    attempt=integrity_attempt,
                    total_attempts=total_integrity_attempts,
                    peer=peer.name,
                    source_url=peer.source.url,
                    error=str(exc),
                    will_retry=will_retry,
                    backoff_seconds=backoff_seconds,
                )
                if not will_retry:
                    raise
                time.sleep(backoff_seconds)
                break
        else:
            _raise_artifact_peers_failed(
                task.artifact_relative_path,
                failure_messages=failure_messages,
                saw_transient_error=saw_transient_error,
            )

    _raise_artifact_peers_failed(
        task.artifact_relative_path,
        failure_messages=failure_messages,
        saw_transient_error=saw_transient_error,
    )


def _build_suite_cohort_records(
    suite_cohorts: list[SuiteCohort],
    synced_at: str,
) -> list[SuiteCohortRecord]:
    result: list[SuiteCohortRecord] = []
    for cohort in suite_cohorts:
        admitted = tuple(
            CohortPeerRecord(
                peer_name=peer.name,
                peer_url=peer.source.url,
                status="admitted",
                reason=None,
            )
            for peer in cohort.admitted_peers
        )
        quarantined = tuple(
            CohortPeerRecord(
                peer_name=peer_name,
                peer_url="",
                status="quarantined",
                reason=reason,
            )
            for peer_name, reason in cohort.quarantined_peers
        )
        result.append(
            SuiteCohortRecord(
                domain=cohort.domain,
                suite=cohort.suite,
                release_sha256=_sha256_hex(cohort.release_content),
                release_source_url=cohort.release_source_url,
                synced_at=synced_at,
                admitted_peers=admitted,
                quarantined_peers=quarantined,
            )
        )
    return result


def _build_artifact_provenance(
    *,
    connection: sqlite3.Connection,
    mirror_name: str,
    artifacts: list[PendingArtifactDownload],
    downloaded_artifacts: dict[str, DownloadedArtifact],
    suite_domain_by_suite: dict[str, str],
    fetched_at: str,
) -> list[ArtifactProvenanceRecord]:
    existing_rows = connection.execute(
        """
        SELECT blob_sha256, source_url, peer_name, fetched_at
        FROM mirror_artifact_provenance
        WHERE mirror_name = ?
        """,
        (mirror_name,),
    ).fetchall()
    existing_by_sha256 = {
        str(row["blob_sha256"]): (
            str(row["source_url"]),
            str(row["peer_name"]),
            str(row["fetched_at"]),
        )
        for row in existing_rows
    }
    records: list[ArtifactProvenanceRecord] = []
    for artifact in artifacts:
        downloaded = downloaded_artifacts.get(artifact.expected_sha256)
        if downloaded is not None:
            source_url = downloaded.source_url
            peer_name = downloaded.peer_name
            provenance_fetched_at = fetched_at
        else:
            source_url, peer_name, provenance_fetched_at = existing_by_sha256.get(
                artifact.expected_sha256,
                ("", "", fetched_at),
            )
        records.append(
            ArtifactProvenanceRecord(
                blob_sha256=artifact.expected_sha256,
                artifact_relative_path=artifact.artifact_relative_path,
                suite=artifact.suite,
                domain=suite_domain_by_suite.get(artifact.suite, ""),
                source_url=source_url,
                peer_name=peer_name,
                fetched_at=provenance_fetched_at,
            )
        )
    return records


def _raise_artifact_peers_failed(
    relative_path: str, *, failure_messages: list[str], saw_transient_error: bool
) -> NoReturn:
    message = "; ".join(failure_messages) or "no admitted peers were available"
    if saw_transient_error:
        raise TransientOperationError(
            f"all admitted peers failed for {relative_path}: {message}"
        )
    raise IntegrityViolation(f"all admitted peers failed for {relative_path}: {message}")

def _materialized_pool_blob(
    connection: sqlite3.Connection,
    config: AppConfig,
    *,
    sha256_hex: str,
    expected_size: int,
) -> BlobRecord | None:
    existing = get_pool_blob(connection, sha256_hex)
    if existing is None:
        return None
    candidate = existing.absolute_path(config.paths.pool_path)
    if not candidate.exists() or candidate.stat().st_size != expected_size:
        return None
    return existing


def _require_blob(
    blobs_by_sha: dict[str, BlobRecord],
    *,
    sha256_hex: str,
    expected_size: int,
    artifact_relative_path: str,
) -> BlobRecord:
    blob = blobs_by_sha.get(sha256_hex)
    if blob is None:
        raise IntegrityViolation(f"pool blob missing after download planning: {artifact_relative_path}")
    if blob.size != expected_size:
        raise IntegrityViolation(
            f"pool blob size mismatch for {artifact_relative_path}: expected {expected_size}, got {blob.size}"
        )
    return blob


def _plan_binary_index_targets(
    mirror: MirrorSettings, checksums: dict[str, ReleaseChecksum]
) -> list[ReleaseChecksum]:
    targets: list[ReleaseChecksum] = []
    for component in mirror.components:
        for architecture in mirror.architectures:
            candidates = [
                f"{component}/binary-{architecture}/Packages.xz",
                f"{component}/binary-{architecture}/Packages.gz",
                f"{component}/binary-{architecture}/Packages",
            ]
            selected = next(
                (checksums[candidate] for candidate in candidates if candidate in checksums),
                None,
            )
            if selected is None:
                raise IntegrityViolation(
                    f"Release metadata does not contain a Packages index for component '{component}' and architecture '{architecture}'"
                )
            targets.append(selected)
    return targets


def _plan_source_index_targets(
    mirror: MirrorSettings, checksums: dict[str, ReleaseChecksum]
) -> list[ReleaseChecksum]:
    targets: list[ReleaseChecksum] = []
    for component in mirror.components:
        candidates = [
            f"{component}/source/Sources.xz",
            f"{component}/source/Sources.gz",
            f"{component}/source/Sources",
        ]
        selected = next(
            (checksums[candidate] for candidate in candidates if candidate in checksums),
            None,
        )
        if selected is None:
            raise IntegrityViolation(
                f"Release metadata does not contain a Sources index for component '{component}'"
            )
        targets.append(selected)
    return targets


def _parse_release(content: bytes) -> dict[str, ReleaseChecksum]:
    text = content.decode("utf-8")
    checksums: dict[str, ReleaseChecksum] = {}
    current_section: str | None = None
    for line in text.splitlines():
        if not line:
            continue
        if not line.startswith(" ") and line.endswith(":"):
            current_section = line[:-1]
            continue
        if current_section == "SHA256" and line.startswith(" "):
            parts = line.split()
            if len(parts) >= 3:
                checksum, size, relative_path = parts[0], int(parts[1]), parts[2]
                checksums[relative_path] = ReleaseChecksum(
                    relative_path=relative_path,
                    sha256=checksum,
                    size=size,
                )
    if not checksums:
        raise IntegrityViolation("Release metadata does not contain a SHA256 section")
    return checksums


def _parse_packages_index(relative_path: str, content: bytes) -> list[ParsedPackage]:
    payload = _decompress_index(relative_path, content).decode("utf-8").strip()
    if not payload:
        return []
    packages: list[ParsedPackage] = []
    for stanza in payload.split("\n\n"):
        fields = _parse_debian_fields(stanza)
        required = ("Package", "Version", "Architecture", "Filename", "Size", "SHA256")
        missing = [field for field in required if field not in fields]
        if missing:
            raise IntegrityViolation(
                f"package stanza in {relative_path} is missing required fields: {', '.join(missing)}"
            )
        packages.append(
            ParsedPackage(
                package_name=fields["Package"],
                version=fields["Version"],
                architecture=fields["Architecture"],
                filename=fields["Filename"],
                size=int(fields["Size"]),
                sha256=fields["SHA256"],
                control_fields={
                    key: value
                    for key, value in fields.items()
                    if key
                    not in {"Package", "Version", "Architecture", "Filename", "Size", "SHA256"}
                },
            )
        )
    return packages


def _parse_sources_index(relative_path: str, content: bytes) -> list[ParsedSourcePackage]:
    payload = _decompress_index(relative_path, content).decode("utf-8").strip()
    if not payload:
        return []
    source_packages: list[ParsedSourcePackage] = []
    component = relative_path.split("/", 1)[0]
    for stanza in payload.split("\n\n"):
        fields = _parse_debian_fields(stanza)
        required = ("Package", "Version", "Directory", "Files", "Checksums-Sha256")
        missing = [field for field in required if field not in fields]
        if missing:
            raise IntegrityViolation(
                f"source stanza in {relative_path} is missing required fields: {', '.join(missing)}"
            )
        files = _merge_source_file_entries(
            md5_block=fields.get("Files", ""),
            sha256_block=fields["Checksums-Sha256"],
        )
        source_packages.append(
            ParsedSourcePackage(
                source_name=fields["Package"],
                version=fields["Version"],
                component=component,
                directory=fields["Directory"],
                files=files,
                control_fields={
                    key: value
                    for key, value in fields.items()
                    if key
                    not in {
                        "Package",
                        "Version",
                        "Directory",
                        "Files",
                        "Checksums-Sha1",
                        "Checksums-Sha256",
                    }
                },
            )
        )
    return source_packages


def _parse_debian_fields(stanza: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current_key: str | None = None
    for line in stanza.splitlines():
        if not line:
            continue
        if line.startswith(" ") and current_key is not None:
            fields[current_key] = f"{fields[current_key]}\n{line[1:]}"
            continue
        key, value = line.split(":", 1)
        current_key = key.strip()
        fields[current_key] = value.strip()
    return fields


def _merge_source_file_entries(
    *, md5_block: str, sha256_block: str
) -> list[dict[str, object]]:
    entries: dict[str, dict[str, object]] = {}
    for line in md5_block.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        md5, size, filename = parts
        entries[filename] = {
            "filename": filename,
            "size": int(size),
            "md5": md5,
        }
    for line in sha256_block.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        sha256_hex, size, filename = parts
        current = entries.setdefault(
            filename,
            {
                "filename": filename,
            },
        )
        current["size"] = int(size)
        current["sha256"] = sha256_hex
    missing = [
        filename
        for filename, entry in entries.items()
        if "sha256" not in entry or "size" not in entry
    ]
    if missing:
        raise IntegrityViolation(
            "source file metadata is missing SHA256 or size for: " + ", ".join(sorted(missing))
        )
    return [entries[name] for name in sorted(entries)]


def _decompress_index(relative_path: str, content: bytes) -> bytes:
    if relative_path.endswith(".xz"):
        return lzma.decompress(content)
    if relative_path.endswith(".gz"):
        return gzip.decompress(content)
    return content


def _compression_name(relative_path: str) -> str:
    if relative_path.endswith(".xz"):
        return "xz"
    if relative_path.endswith(".gz"):
        return "gz"
    return "plain"


def _verify_content(
    content: bytes,
    *,
    expected_sha256: str,
    expected_size: int,
    label: str,
) -> None:
    actual_sha256 = _sha256_hex(content)
    actual_size = len(content)
    if actual_size != expected_size:
        raise IntegrityViolation(
            f"size mismatch for {label}: expected {expected_size}, got {actual_size}"
        )
    if actual_sha256 != expected_sha256:
        raise IntegrityViolation(
            f"checksum mismatch for {label}: expected {expected_sha256}, got {actual_sha256}"
        )


def _verify_artifact(
    temp_path: Path,
    *,
    task: PendingArtifactDownload,
    metadata: FetchMetadata,
) -> None:
    """Verify a downloaded artifact using streamed metadata when available, else reread."""
    if metadata.observed_sha256 is not None and metadata.observed_size is not None:
        if metadata.observed_size != task.expected_size:
            raise IntegrityViolation(
                f"size mismatch for {task.artifact_relative_path}: "
                f"expected {task.expected_size}, got {metadata.observed_size}"
            )
        if metadata.observed_sha256 != task.expected_sha256:
            raise IntegrityViolation(
                f"checksum mismatch for {task.artifact_relative_path}: "
                f"expected {task.expected_sha256}, got {metadata.observed_sha256}"
            )
    else:
        _verify_path_content(
            temp_path,
            expected_sha256=task.expected_sha256,
            expected_size=task.expected_size,
            label=task.artifact_relative_path,
        )


def _verify_path_content(
    path: Path,
    *,
    expected_sha256: str,
    expected_size: int,
    label: str,
) -> None:
    digest = sha256()
    actual_size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            actual_size += len(chunk)
            digest.update(chunk)
    if actual_size != expected_size:
        raise IntegrityViolation(
            f"size mismatch for {label}: expected {expected_size}, got {actual_size}"
        )
    actual_sha256 = digest.hexdigest()
    if actual_sha256 != expected_sha256:
        raise IntegrityViolation(
            f"checksum mismatch for {label}: expected {expected_sha256}, got {actual_sha256}"
        )


def _pool_relative_path(sha256_hex: str) -> str:
    return f"{sha256_hex[:2]}/{sha256_hex[2:4]}/{sha256_hex}"


def _log_verbose_download_detail(
    config: AppConfig, logger: Any, message: str, **context: object
) -> None:
    if not config.logging.per_step_verbosity:
        return
    logger.debug("mirror.sync", message, **context)


def _progress_detail(*, completed_download_count: int, total_file_count: int) -> str:
    return f"{completed_download_count}/{total_file_count} files"


def _begin_finalization_phase(
    *,
    progress: ProgressBar | None,
    dispatcher_status: _DispatcherStatusWriter,
    total_file_count: int,
) -> None:
    if progress is not None:
        progress.complete(
            label="Downloaded package artifacts",
            detail=f"{total_file_count}/{total_file_count} files",
            count_current=total_file_count,
        )
        progress.start_step(
            step=4,
            total_steps=4,
            label="Finalizing mirror state",
            total=1,
            detail="materializing package records",
        )
    dispatcher_status.set_phase("finalizing")


def _stored_index_path(suite: str, relative_path: str) -> str:
    return f"{suite}/{relative_path}"


def _sha256_hex(content: bytes) -> str:
    return sha256(content).hexdigest()


def _plan_suite_cohorts(
    config: AppConfig, mirror: MirrorSettings, *, logger: Any
) -> list[SuiteCohort]:
    cohorts: list[SuiteCohort] = []

    # Main suite coordination domain
    main_peers = _build_candidate_peers(
        config, mirror, mirror.suite, domain="primary", logger=logger
    )
    cohorts.append(
        _select_suite_cohort(
            config, mirror, mirror.suite, main_peers, domain="primary", logger=logger
        )
    )

    # Security suite coordination domain (kept separate from main)
    if mirror.security_url is not None:
        security_suite = f"{mirror.suite}-security"
        security_mirror = replace(
            mirror,
            sources=(MirrorSourceSettings(url=mirror.security_url),),
            leader_url=None,
        )
        security_peers = _build_candidate_peers(
            config, security_mirror, security_suite, domain="security", logger=logger
        )
        cohorts.append(
            _select_suite_cohort(
                config,
                security_mirror,
                security_suite,
                security_peers,
                domain="security",
                logger=logger,
            )
        )

    return cohorts


def _build_candidate_peers(
    config: AppConfig,
    mirror: MirrorSettings,
    suite: str,
    *,
    domain: str,
    logger: Any,
) -> list[CohortPeer]:
    peers: list[CohortPeer] = []
    for i, source in enumerate(mirror.sources):
        peer_name = f"{domain}[{i}]" if len(mirror.sources) > 1 else domain
        transport = build_single_source_transport(
            config,
            mirror,
            source,
            logger=logger,
            log_details=config.logging.per_step_verbosity,
        )
        peers.append(CohortPeer(name=peer_name, source=source, transport=transport))
    return peers


def _select_suite_cohort(
    config: AppConfig,
    mirror: MirrorSettings,
    suite: str,
    peers: list[CohortPeer],
    *,
    domain: str,
    logger: Any,
) -> SuiteCohort:
    if not peers:
        raise ConfigValidationError(
            [ValidationIssue("mirror.sources", f"no sources configured for suite '{suite}'")]
        )

    candidate_peers = peers
    if mirror.leader_url is not None:
        normalized_leader_url = normalized_source_reference(mirror.leader_url)
        preferred_peer = next(
            (
                peer
                for peer in peers
                if normalized_source_reference(peer.source.url) == normalized_leader_url
            ),
            None,
        )
        if preferred_peer is not None:
            candidate_peers = [
                preferred_peer,
                *(peer for peer in peers if peer is not preferred_peer),
            ]

    leader: CohortPeer | None = None
    leader_release_content: bytes | None = None
    leader_release_sha256: str | None = None
    leader_release_source_url = ""
    leader_signature_bytes = 0
    leader_signature_mode = ""
    admitted: list[CohortPeer] = []
    quarantined: list[tuple[str, str]] = []

    for peer in candidate_peers:
        try:
            release_content, signature_bytes, signature_mode, release_source_url = (
                _fetch_verified_release(
                    config=config,
                    mirror=mirror,
                    transport=peer.transport,
                    suite=suite,
                )
            )
        except Exception as exc:
            reason = f"failed to fetch/verify Release: {exc}"
            logger.warning(
                "mirror.cohort",
                "peer quarantined: release fetch failed",
                suite=suite,
                peer=peer.name,
                reason=reason,
            )
            quarantined.append((peer.name, reason))
            continue

        if leader is None:
            leader = peer
            leader_release_content = release_content
            leader_release_sha256 = _sha256_hex(release_content)
            leader_release_source_url = release_source_url
            leader_signature_bytes = signature_bytes
            leader_signature_mode = signature_mode
            admitted.append(peer)
            logger.debug(
                "mirror.cohort",
                "cohort leader selected",
                suite=suite,
                peer=peer.name,
                release_sha256=leader_release_sha256,
            )
        else:
            peer_sha256 = _sha256_hex(release_content)
            if peer_sha256 != leader_release_sha256:
                reason = (
                    f"Release sha256 {peer_sha256} does not match "
                    f"cohort leader {leader_release_sha256}"
                )
                logger.warning(
                    "mirror.cohort",
                    "peer quarantined: Release content mismatch",
                    suite=suite,
                    peer=peer.name,
                    peer_sha256=peer_sha256,
                    leader_sha256=leader_release_sha256,
                )
                quarantined.append((peer.name, reason))
            else:
                admitted.append(peer)
                logger.debug(
                    "mirror.cohort",
                    "peer admitted to cohort",
                    suite=suite,
                    peer=peer.name,
                    release_sha256=peer_sha256,
                )

    if not admitted:
        raise IntegrityViolation(
            f"no peers were admitted to the release cohort for suite '{suite}': "
            f"all {len(quarantined)} candidate(s) failed"
        )

    admitted_transports = [peer.transport for peer in admitted]
    cohort_transport: TransportClient
    if len(admitted_transports) == 1:
        cohort_transport = admitted_transports[0]
    else:
        cohort_transport = FallbackTransport(admitted_transports)

    assert leader_release_content is not None
    return SuiteCohort(
        domain=domain,
        suite=suite,
        release_content=leader_release_content,
        release_source_url=leader_release_source_url,
        signature_bytes=leader_signature_bytes,
        signature_mode=leader_signature_mode,
        admitted_peers=admitted,
        quarantined_peers=quarantined,
        transport=cohort_transport,
    )


def _fetch_verified_release(
    *,
    config: AppConfig,
    mirror: MirrorSettings,
    transport: TransportClient,
    suite: str,
) -> tuple[bytes, int, str, str]:
    release_relative_path = f"dists/{suite}/Release"
    if not mirror.verify_signatures:
        release_response = transport.fetch(release_relative_path)
        return (
            release_response.content,
            len(release_response.content),
            "disabled",
            release_response.source_url,
        )

    if mirror.trusted_keyring is None:
        raise ConfigValidationError(
            [
                ValidationIssue(
                    "mirror.trusted_keyring",
                    "trusted_keyring must be configured when verify_signatures is true",
                )
            ]
        )

    inrelease_relative_path = f"dists/{suite}/InRelease"
    try:
        inrelease_response = transport.fetch(inrelease_relative_path)
    except IntegrityViolation:
        release_response = transport.fetch(release_relative_path)
        release_gpg_response = transport.fetch(f"dists/{suite}/Release.gpg")
        _verify_detached_signature(
            mirror=mirror,
            release_content=release_response.content,
            signature_content=release_gpg_response.content,
            config=config,
        )
        return (
            release_response.content,
            len(release_response.content) + len(release_gpg_response.content),
            "release-gpg",
            release_response.source_url,
        )

    release_content = _verify_inline_signature(
        mirror=mirror,
        signed_content=inrelease_response.content,
        config=config,
    )
    return (
        release_content,
        len(inrelease_response.content),
        "inrelease",
        inrelease_response.source_url,
    )


def _verify_inline_signature(
    *,
    mirror: MirrorSettings,
    signed_content: bytes,
    config: AppConfig,
) -> bytes:
    temp_path = config.paths.temp_path / f"inrelease-{uuid4().hex}.tmp"
    try:
        temp_path.write_bytes(signed_content)
        _run_gpgv(mirror, [str(temp_path)])
        return _extract_clearsigned_payload(signed_content)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _verify_detached_signature(
    *,
    mirror: MirrorSettings,
    release_content: bytes,
    signature_content: bytes,
    config: AppConfig,
) -> None:
    release_path = config.paths.temp_path / f"release-{uuid4().hex}.tmp"
    signature_path = config.paths.temp_path / f"release-{uuid4().hex}.gpg"
    try:
        release_path.write_bytes(release_content)
        signature_path.write_bytes(signature_content)
        _run_gpgv(mirror, [str(signature_path), str(release_path)])
    finally:
        for path in (release_path, signature_path):
            if path.exists():
                path.unlink()


def _run_gpgv(mirror: MirrorSettings, extra_args: list[str]) -> None:
    command = [
        mirror.gpgv_binary,
        "--keyring",
        str(mirror.trusted_keyring),
        *extra_args,
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise IntegrityViolation(f"gpg verification binary not found: {mirror.gpgv_binary}") from exc
    if result.returncode != 0:
        stderr = result.stderr.strip() or "gpgv verification failed"
        raise IntegrityViolation(f"signature verification failed: {stderr}")


def _extract_clearsigned_payload(signed_content: bytes) -> bytes:
    text = signed_content.decode("utf-8")
    lines = text.splitlines()
    payload_lines: list[str] = []
    in_payload = False
    for line in lines:
        if line.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
            continue
        if line.startswith("Hash: "):
            continue
        if not in_payload and line == "":
            in_payload = True
            continue
        if in_payload and line.startswith("-----BEGIN PGP SIGNATURE-----"):
            break
        if in_payload:
            if line.startswith("- "):
                payload_lines.append(line[2:])
            else:
                payload_lines.append(line)
    return ("\n".join(payload_lines) + "\n").encode("utf-8")


def _utc_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()
