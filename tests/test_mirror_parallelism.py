from __future__ import annotations

import threading
import time
from dataclasses import replace
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from amp.config import MirrorSourceSettings, default_config
from amp.errors import IntegrityViolation, TransientOperationError
from amp.logging import StructuredLogger
from amp.mirror_sync import (
    CohortPeer,
    PeerLoadTracker,
    PendingArtifactDownload,
    _DispatcherStatusWriter,
    _materialize_pending_pool_blobs,
    _verify_path_content,
    load_dispatcher_status,
)
from amp.storage import apply_migrations, connect_database, get_pool_blob
from amp.transport import FetchMetadata


class BlockingTransport:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self._payloads = payloads
        self._barrier = threading.Barrier(len(payloads))
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0

    def fetch(self, relative_path: str):  # pragma: no cover - not used in this test
        raise AssertionError(f"unexpected fetch() call for {relative_path}")

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback=None,
    ) -> FetchMetadata:
        payload = self._payloads[relative_path]
        with self._lock:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            self._barrier.wait(timeout=5)
            destination.parent.mkdir(parents=True, exist_ok=True)
            midpoint = len(payload) // 2
            chunks = [payload[:midpoint], payload[midpoint:]]
            with destination.open("wb") as handle:
                for chunk in chunks:
                    if not chunk:
                        continue
                    handle.write(chunk)
                    if progress_callback is not None:
                        progress_callback(len(chunk))
            return FetchMetadata(
                source_url=f"test://{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(payload),
                observed_sha256=sha256(payload).hexdigest(),
            )
        finally:
            with self._lock:
                self._active -= 1


class RecordingTransport:
    def __init__(
        self,
        name: str,
        payloads: dict[str, bytes],
        *,
        missing_paths: set[str] | None = None,
        corrupt_paths: set[str] | None = None,
    ) -> None:
        self._name = name
        self._payloads = payloads
        self._missing_paths = missing_paths or set()
        self._corrupt_paths = corrupt_paths or set()
        self.calls: list[str] = []

    def fetch(self, relative_path: str):  # pragma: no cover - not used in this test
        raise AssertionError(f"unexpected fetch() call for {relative_path}")

    def fetch_to_path(
        self,
        relative_path: str,
        destination: Path,
        *,
        progress_callback=None,
    ) -> FetchMetadata:
        self.calls.append(relative_path)
        if relative_path in self._missing_paths:
            raise IntegrityViolation(f"upstream file not found: {self._name}/{relative_path}")
        payload = self._payloads[relative_path]
        if relative_path in self._corrupt_paths:
            payload = payload + b"-corrupted"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        if progress_callback is not None:
            progress_callback(len(payload))
        return FetchMetadata(
            source_url=f"test://{self._name}/{relative_path}",
            etag=None,
            last_modified=None,
            observed_size=len(payload),
            observed_sha256=sha256(payload).hexdigest(),
        )


def _cohort_peer(name: str, transport) -> CohortPeer:
    return CohortPeer(
        name=name,
        source=MirrorSourceSettings(url=f"test://{name}"),
        transport=transport,
    )


def test_materialize_pending_pool_blobs_respects_parallelism(tmp_path: Path) -> None:
    payloads = {
        "pool/pkg-a.deb": b"a" * (2 * 1024 * 1024),
        "pool/pkg-b.deb": b"b" * (2 * 1024 * 1024),
    }
    config = default_config(tmp_path)
    config = replace(config, network=replace(config.network, parallelism=2))
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    transport = BlockingTransport(payloads)

    tasks = [
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path=relative_path,
            expected_sha256=sha256(payload).hexdigest(),
            expected_size=len(payload),
            category="binary",
        )
        for relative_path, payload in payloads.items()
    ]

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        downloaded = _materialize_pending_pool_blobs(
            connection=connection,
            config=config,
            admitted_peers_by_suite={"test": [_cohort_peer("primary", transport)]},
            tasks=tasks,
            detail_logger=logger,
            progress=None,
            total_file_count=len(tasks),
        )
    finally:
        connection.close()

    assert transport.max_active == 2
    assert len(downloaded) == 2
    for task in tasks:
        pool_blob = downloaded[task.expected_sha256].blob
        assert pool_blob.sha256 == task.expected_sha256
        assert pool_blob.size == task.expected_size

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        for task in tasks:
            assert get_pool_blob(connection, task.expected_sha256) is not None
    finally:
        connection.close()


def test_peer_load_tracker_least_loaded_first_by_bytes(tmp_path: Path) -> None:
    """PeerLoadTracker orders peers by ascending in-flight bytes."""
    primary = _cohort_peer("primary", RecordingTransport("primary", {}))
    secondary = _cohort_peer("secondary", RecordingTransport("secondary", {}))
    tracker = PeerLoadTracker()

    # Tied at 0 – preserves input order (stable sort).
    assert tracker.least_loaded_first([primary, secondary]) == (primary, secondary)

    # primary acquires a large task – secondary should come first now.
    tracker.acquire("primary", 1000)
    assert tracker.least_loaded_first([primary, secondary]) == (secondary, primary)

    # secondary acquires even more – primary is lighter again.
    tracker.acquire("secondary", 2000)
    assert tracker.least_loaded_first([primary, secondary]) == (primary, secondary)

    # Releasing primary's bytes makes both equal → input order preserved.
    tracker.release("primary", 1000)
    assert tracker.least_loaded_first([primary, secondary]) == (primary, secondary)


def test_peer_load_tracker_prefers_fewer_active_transfers_before_bytes(tmp_path: Path) -> None:
    """PeerLoadTracker prefers fewer active transfers before byte counts."""
    primary = _cohort_peer("primary", RecordingTransport("primary", {}))
    secondary = _cohort_peer("secondary", RecordingTransport("secondary", {}))
    tracker = PeerLoadTracker()

    tracker.acquire("primary", 1000)  # 1 active / 1000 bytes
    tracker.acquire("secondary", 100)  # 1 active / 100 bytes
    tracker.acquire("secondary", 100)  # 2 active / 200 bytes
    assert tracker.least_loaded_first([primary, secondary]) == (primary, secondary)

    tracker.release("secondary", 100)  # 1 active / 100 bytes
    assert tracker.least_loaded_first([primary, secondary]) == (secondary, primary)


def test_peer_load_tracker_release_floors_at_zero(tmp_path: Path) -> None:
    """Release never drives in-flight bytes below zero."""
    tracker = PeerLoadTracker()
    tracker.release("peer", 9999)  # release without prior acquire
    peer = _cohort_peer("peer", RecordingTransport("peer", {}))
    # Should still return the single peer without error.
    assert tracker.least_loaded_first([peer]) == (peer,)


def test_dispatcher_status_writer_tracks_queue_and_peer_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amp.mirror_sync._STATUS_WRITE_INTERVAL_SECONDS", 0.0)
    config = default_config(tmp_path)
    writer = _DispatcherStatusWriter(
        config=config,
        mirror_name="local",
        operation_id="op-local",
    )
    primary = _cohort_peer("primary", RecordingTransport("primary", {}))
    secondary = _cohort_peer("secondary", RecordingTransport("secondary", {}))
    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path="pool/pkg-a.deb",
        expected_sha256="a" * 64,
        expected_size=16,
        category="binary",
    )

    writer.configure_downloads(
        worker_limit=2,
        tasks=[task],
        admitted_peers_by_suite={"test": [primary, secondary]},
    )
    writer.start_transfer(primary, task)
    writer.advance_transfer("primary", task, 8)

    running_snapshot = load_dispatcher_status(config, "local")
    assert running_snapshot is not None
    assert running_snapshot["status"] == "running"
    assert running_snapshot["phase"] == "downloading"
    assert running_snapshot["workers"] == {"active": 1, "idle": 1, "limit": 2}
    assert running_snapshot["queue"] == {
        "total_files": 1,
        "total_bytes": 16,
        "completed_files": 0,
        "completed_bytes": 0,
        "active_files": 1,
        "active_downloaded_bytes": 8,
        "active_bytes": 8,
        "active_remaining_bytes": 8,
        "pending_files": 0,
        "pending_bytes": 0,
        "remaining_files": 1,
        "remaining_bytes": 8,
    }
    peers = running_snapshot["peers"]
    assert isinstance(peers, list)
    primary_snapshot = next(peer for peer in peers if peer["peer_name"] == "primary")
    assert primary_snapshot["active_transfers"] == 1
    assert primary_snapshot["active_expected_bytes"] == 16
    assert primary_snapshot["active_downloaded_bytes"] == 8
    assert primary_snapshot["inflight_bytes"] == 8
    assert primary_snapshot["active_downloads"][0]["downloaded_bytes"] == 8

    writer.finish_transfer("primary", task, success=True)
    writer.finish(status="completed", phase="completed")

    completed_snapshot = load_dispatcher_status(config, "local")
    assert completed_snapshot is not None
    assert completed_snapshot["status"] == "completed"
    assert completed_snapshot["phase"] == "completed"
    assert completed_snapshot["workers"] == {"active": 0, "idle": 2, "limit": 2}
    assert completed_snapshot["queue"] == {
        "total_files": 1,
        "total_bytes": 16,
        "completed_files": 1,
        "completed_bytes": 16,
        "active_files": 0,
        "active_downloaded_bytes": 0,
        "active_bytes": 0,
        "active_remaining_bytes": 0,
        "pending_files": 0,
        "pending_bytes": 0,
        "remaining_files": 0,
        "remaining_bytes": 0,
    }


def test_scheduler_routes_pending_tasks_to_idle_peer(tmp_path: Path) -> None:
    """Tasks queued while peer0 is busy with a large artifact are routed to peer1.

    Uses a holding transport for peer0's large path so the task stays
    in-flight long enough for the subsequent small tasks to observe the
    loaded byte count and prefer peer1.  This proves scheduling is no longer
    static round-robin: under the old scheme all even-indexed tasks would
    have been assigned to peer0 at submission time regardless of in-flight
    load.
    """
    large_payload = b"X" * 1024
    small_b = b"small-b"
    small_c = b"small-c"
    small_d = b"small-d"
    hold = threading.Event()

    class HoldingTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch(self, relative_path: str) -> None:  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(
            self,
            relative_path: str,
            destination: Path,
            *,
            progress_callback=None,
        ) -> FetchMetadata:
            self.calls.append(relative_path)
            if relative_path == "pool/large.deb":
                hold.wait(timeout=10)
            payloads_local = {
                "pool/large.deb": large_payload,
                "pool/small-b.deb": small_b,
                "pool/small-c.deb": small_c,
                "pool/small-d.deb": small_d,
            }
            payload = payloads_local[relative_path]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
            if progress_callback is not None:
                progress_callback(len(payload))
            return FetchMetadata(
                source_url=f"test://hold/{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(payload),
                observed_sha256=sha256(payload).hexdigest(),
            )

    payloads = {
        "pool/large.deb": large_payload,
        "pool/small-b.deb": small_b,
        "pool/small-c.deb": small_c,
        "pool/small-d.deb": small_d,
    }
    config = default_config(tmp_path)
    config = replace(config, network=replace(config.network, parallelism=2))
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")

    holding = HoldingTransport()
    secondary = RecordingTransport("secondary", payloads)

    tasks = [
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/large.deb",
            expected_sha256=sha256(large_payload).hexdigest(),
            expected_size=1024,
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/small-b.deb",
            expected_sha256=sha256(small_b).hexdigest(),
            expected_size=len(small_b),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/small-c.deb",
            expected_sha256=sha256(small_c).hexdigest(),
            expected_size=len(small_c),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/small-d.deb",
            expected_sha256=sha256(small_d).hexdigest(),
            expected_size=len(small_d),
            category="binary",
        ),
    ]

    result: dict = {}

    def run() -> None:
        conn = connect_database(config.paths.database_path, config.integrity)
        apply_migrations(conn)
        try:
            result["downloaded"] = _materialize_pending_pool_blobs(
                connection=conn,
                config=config,
                admitted_peers_by_suite={
                    "test": [
                        _cohort_peer("holding", holding),
                        _cohort_peer("secondary", secondary),
                    ]
                },
                tasks=tasks,
                detail_logger=logger,
                progress=None,
                total_file_count=len(tasks),
            )
        finally:
            conn.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    # Wait until secondary has handled at least 2 small tasks while peer0
    # is still holding.  Once confirmed, release the hold.
    deadline = time.monotonic() + 10.0
    while len(secondary.calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)

    hold.set()
    thread.join(timeout=10)

    assert not thread.is_alive(), "materialization did not complete within timeout"
    assert len(result.get("downloaded", {})) == 4
    # At least 2 small tasks must have gone to secondary while holding was busy.
    assert len(secondary.calls) >= 2, (
        f"adaptive scheduler should have routed small tasks to the idle peer; "
        f"secondary.calls={secondary.calls}"
    )


def test_materialize_pending_pool_blobs_retries_with_next_peer(tmp_path: Path) -> None:
    payload = b"artifact payload"
    relative_path = "pool/pkg-a.deb"
    config = default_config(tmp_path)
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    primary = RecordingTransport("primary", {relative_path: payload}, missing_paths={relative_path})
    secondary = RecordingTransport("secondary", {relative_path: payload})
    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path=relative_path,
        expected_sha256=sha256(payload).hexdigest(),
        expected_size=len(payload),
        category="binary",
    )

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        downloaded = _materialize_pending_pool_blobs(
            connection=connection,
            config=config,
            admitted_peers_by_suite={
                "test": [
                    _cohort_peer("primary", primary),
                    _cohort_peer("secondary", secondary),
                ]
            },
            tasks=[task],
            detail_logger=logger,
            progress=None,
            total_file_count=1,
        )
    finally:
        connection.close()

    assert primary.calls == [relative_path]
    assert secondary.calls == [relative_path]
    assert downloaded[task.expected_sha256].blob.size == len(payload)


def test_materialize_pending_pool_blobs_rolls_back_partial_progress_on_peer_retry(
    tmp_path: Path,
) -> None:
    payload = b"complete-payload"
    partial = payload[:7]
    relative_path = "pool/pkg-a.deb"
    config = default_config(tmp_path)
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")

    class PartialFailingTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch(self, relative_path: str):  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(self, relative_path, destination, *, progress_callback=None):
            self.calls.append(relative_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(partial)
            if progress_callback is not None:
                progress_callback(len(partial))
            raise TransientOperationError("timed out after partial download")

    class SuccessfulTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch(self, relative_path: str):  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(self, relative_path, destination, *, progress_callback=None):
            self.calls.append(relative_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
            if progress_callback is not None:
                progress_callback(len(payload))
            return FetchMetadata(
                source_url=f"test://secondary/{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(payload),
                observed_sha256=sha256(payload).hexdigest(),
            )

    class RecordingProgress:
        def __init__(self) -> None:
            self.amounts: list[int] = []

        def advance(
            self,
            *,
            amount: int = 1,
            label=None,
            detail=None,
            count_current=None,
            completed_sample_bytes=None,
            completed_sample_elapsed=None,
        ) -> None:
            del count_current
            del completed_sample_bytes, completed_sample_elapsed
            del label, detail
            self.amounts.append(amount)

    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path=relative_path,
        expected_sha256=sha256(payload).hexdigest(),
        expected_size=len(payload),
        category="binary",
    )
    primary = PartialFailingTransport()
    secondary = SuccessfulTransport()
    progress = RecordingProgress()

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        downloaded = _materialize_pending_pool_blobs(
            connection=connection,
            config=config,
            admitted_peers_by_suite={
                "test": [
                    _cohort_peer("primary", primary),
                    _cohort_peer("secondary", secondary),
                ]
            },
            tasks=[task],
            detail_logger=logger,
            progress=progress,  # type: ignore[arg-type]
            total_file_count=1,
        )
    finally:
        connection.close()

    assert primary.calls == [relative_path]
    assert secondary.calls == [relative_path]
    assert downloaded[task.expected_sha256].blob.size == len(payload)
    assert progress.amounts == [len(partial), -len(partial), len(payload), 0]
    assert sum(progress.amounts) == len(payload)


def test_materialize_pending_pool_blobs_updates_file_detail_before_main_thread_upsert(
    tmp_path: Path,
) -> None:
    payload = b"artifact payload"
    relative_path = "pool/pkg-a.deb"
    config = default_config(tmp_path)
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    transport = RecordingTransport("primary", {relative_path: payload})
    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path=relative_path,
        expected_sha256=sha256(payload).hexdigest(),
        expected_size=len(payload),
        category="binary",
    )

    class RecordingProgress:
        def __init__(self) -> None:
            self.amounts: list[int] = []
            self.details: list[str] = []
            self.detail_seen = threading.Event()

        def advance(
            self,
            *,
            amount: int = 1,
            label=None,
            detail=None,
            count_current=None,
            completed_sample_bytes=None,
            completed_sample_elapsed=None,
        ) -> None:
            del count_current
            del completed_sample_bytes, completed_sample_elapsed
            del label
            self.amounts.append(amount)
            if detail is not None:
                self.details.append(detail)
                if detail == "1/1 files":
                    self.detail_seen.set()

    progress = RecordingProgress()
    upsert_entered = threading.Event()
    allow_upsert = threading.Event()
    result: dict[str, object] = {}

    def fake_upsert_pool_blob(connection, blob) -> None:
        del connection, blob
        upsert_entered.set()
        allow_upsert.wait(timeout=10)

    def run() -> None:
        connection = connect_database(config.paths.database_path, config.integrity)
        try:
            apply_migrations(connection)
            with patch("amp.mirror_sync.upsert_pool_blob", side_effect=fake_upsert_pool_blob):
                result["downloaded"] = _materialize_pending_pool_blobs(
                    connection=connection,
                    config=config,
                    admitted_peers_by_suite={"test": [_cohort_peer("primary", transport)]},
                    tasks=[task],
                    detail_logger=logger,
                    progress=progress,  # type: ignore[arg-type]
                    total_file_count=1,
                )
        finally:
            connection.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    assert upsert_entered.wait(timeout=10), "main-thread upsert did not start"
    assert progress.detail_seen.is_set(), (
        "file completion detail should be updated before the main thread drains the future"
    )

    allow_upsert.set()
    thread.join(timeout=10)

    assert not thread.is_alive(), "materialization did not complete within timeout"
    assert "downloaded" in result


def test_materialize_pending_pool_blobs_integrity_retry_switches_peers(
    tmp_path: Path,
) -> None:
    payload = b"artifact payload"
    relative_path = "pool/pkg-a.deb"
    config = default_config(tmp_path)
    config = replace(
        config,
        network=replace(config.network, artifact_integrity_retry_count=1),
    )
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    primary = RecordingTransport("primary", {relative_path: payload}, corrupt_paths={relative_path})
    secondary = RecordingTransport("secondary", {relative_path: payload})
    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path=relative_path,
        expected_sha256=sha256(payload).hexdigest(),
        expected_size=len(payload),
        category="binary",
    )

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        downloaded = _materialize_pending_pool_blobs(
            connection=connection,
            config=config,
            admitted_peers_by_suite={
                "test": [
                    _cohort_peer("primary", primary),
                    _cohort_peer("secondary", secondary),
                ]
            },
            tasks=[task],
            detail_logger=logger,
            progress=None,
            total_file_count=1,
        )
    finally:
        connection.close()

    assert primary.calls == [relative_path]
    assert secondary.calls == [relative_path]
    assert downloaded[task.expected_sha256].blob.size == len(payload)


def test_scheduler_transfers_load_to_fallback_peer(tmp_path: Path) -> None:
    """Queued work prefers the idle peer once another task falls back mid-download."""
    large_payload = b"L" * 1024
    small_payload = b"small"
    blocker_payload = b"block"
    fallback_started = threading.Event()
    release_fallback = threading.Event()

    class PrimaryTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch(self, relative_path: str) -> None:  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(
            self,
            relative_path: str,
            destination: Path,
            *,
            progress_callback=None,
        ) -> FetchMetadata:
            self.calls.append(relative_path)
            if relative_path == "pool/large.deb":
                raise TransientOperationError("primary large fetch failed")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(small_payload)
            if progress_callback is not None:
                progress_callback(len(small_payload))
            return FetchMetadata(
                source_url=f"test://primary/{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(small_payload),
                observed_sha256=sha256(small_payload).hexdigest(),
            )

    class SecondaryTransport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch(self, relative_path: str) -> None:  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(
            self,
            relative_path: str,
            destination: Path,
            *,
            progress_callback=None,
        ) -> FetchMetadata:
            self.calls.append(relative_path)
            payload = large_payload if relative_path == "pool/large.deb" else small_payload
            if relative_path == "pool/large.deb":
                fallback_started.set()
                release_fallback.wait(timeout=10)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
            if progress_callback is not None:
                progress_callback(len(payload))
            return FetchMetadata(
                source_url=f"test://secondary/{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(payload),
                observed_sha256=sha256(payload).hexdigest(),
            )

    class BlockerTransport:
        def fetch(self, relative_path: str) -> None:  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(
            self,
            relative_path: str,
            destination: Path,
            *,
            progress_callback=None,
        ) -> FetchMetadata:
            fallback_started.wait(timeout=10)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(blocker_payload)
            if progress_callback is not None:
                progress_callback(len(blocker_payload))
            return FetchMetadata(
                source_url=f"test://blocker/{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(blocker_payload),
                observed_sha256=sha256(blocker_payload).hexdigest(),
            )

    config = default_config(tmp_path)
    config = replace(config, network=replace(config.network, parallelism=2))
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    primary = PrimaryTransport()
    secondary = SecondaryTransport()
    blocker = BlockerTransport()
    tasks = [
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/large.deb",
            expected_sha256=sha256(large_payload).hexdigest(),
            expected_size=len(large_payload),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="other",
            artifact_relative_path="pool/blocker.deb",
            expected_sha256=sha256(blocker_payload).hexdigest(),
            expected_size=len(blocker_payload),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/small.deb",
            expected_sha256=sha256(small_payload).hexdigest(),
            expected_size=len(small_payload),
            category="binary",
        ),
    ]

    result: dict = {}

    def run() -> None:
        conn = connect_database(config.paths.database_path, config.integrity)
        apply_migrations(conn)
        try:
            result["downloaded"] = _materialize_pending_pool_blobs(
                connection=conn,
                config=config,
                admitted_peers_by_suite={
                    "test": [
                        _cohort_peer("primary", primary),
                        _cohort_peer("secondary", secondary),
                    ],
                    "other": [_cohort_peer("blocker", blocker)],
                },
                tasks=tasks,
                detail_logger=logger,
                progress=None,
                total_file_count=len(tasks),
            )
        finally:
            conn.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while (
        "pool/small.deb" not in primary.calls
        and "pool/small.deb" not in secondary.calls
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)

    release_fallback.set()
    thread.join(timeout=10)

    assert not thread.is_alive(), "materialization did not complete within timeout"
    assert len(result.get("downloaded", {})) == 3
    assert primary.calls == ["pool/large.deb", "pool/small.deb"]
    assert secondary.calls == ["pool/large.deb"], (
        "fallback peer should stay charged while serving the active large download"
    )


def test_materialize_pending_pool_blobs_skips_disk_reread_with_streaming_metadata(
    tmp_path: Path,
) -> None:
    """When a transport returns observed_size/observed_sha256, _verify_path_content is not called."""
    payload = b"streaming artifact payload"
    relative_path = "pool/pkg-a.deb"
    config = default_config(tmp_path)
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    transport = RecordingTransport("primary", {relative_path: payload})
    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path=relative_path,
        expected_sha256=sha256(payload).hexdigest(),
        expected_size=len(payload),
        category="binary",
    )

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        with patch("amp.mirror_sync._verify_path_content", wraps=_verify_path_content) as mock_reread:
            _materialize_pending_pool_blobs(
                connection=connection,
                config=config,
                admitted_peers_by_suite={"test": [_cohort_peer("primary", transport)]},
                tasks=[task],
                detail_logger=logger,
                progress=None,
                total_file_count=1,
            )
        mock_reread.assert_not_called()
    finally:
        connection.close()


def test_materialize_pending_pool_blobs_falls_back_to_disk_reread_without_streaming_metadata(
    tmp_path: Path,
) -> None:
    """When a transport returns no observed metadata, _verify_path_content is called as fallback."""
    payload = b"fallback reread payload"
    relative_path = "pool/pkg-a.deb"
    config = default_config(tmp_path)
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")

    class NoStreamTransport:
        def fetch(self, relative_path: str):  # pragma: no cover
            raise AssertionError("unexpected fetch()")

        def fetch_to_path(self, relative_path, destination, *, progress_callback=None):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
            if progress_callback is not None:
                progress_callback(len(payload))
            return FetchMetadata(source_url=f"test://{relative_path}", etag=None, last_modified=None)

    task = PendingArtifactDownload(
        suite="test",
        artifact_relative_path=relative_path,
        expected_sha256=sha256(payload).hexdigest(),
        expected_size=len(payload),
        category="binary",
    )

    connection = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(connection)
        with patch("amp.mirror_sync._verify_path_content", wraps=_verify_path_content) as mock_reread:
            _materialize_pending_pool_blobs(
                connection=connection,
                config=config,
                admitted_peers_by_suite={"test": [_cohort_peer("primary", NoStreamTransport())]},
                tasks=[task],
                detail_logger=logger,
                progress=None,
                total_file_count=1,
            )
        mock_reread.assert_called_once()
    finally:
        connection.close()


def test_largest_artifacts_submitted_before_smaller_ones(tmp_path: Path) -> None:
    """Tasks are submitted to the executor in descending expected_size order.

    With parallelism=1 the single worker thread drains the queue in strict
    submission order, so the recorded fetch-start sequence directly reflects
    the submission order.  The input list is deliberately ordered small →
    medium → large (discovery order) to prove the sort reverses it.
    Equal-size tasks must retain their relative discovery order (stable sort).
    """
    small = b"sm"  # 2 bytes
    medium = b"med-size"  # 8 bytes
    large = b"large-artifact-bytes"  # 20 bytes
    equal_a = b"eq-a"  # 4 bytes  (tie-break: appears before equal_b)
    equal_b = b"eq-b"  # 4 bytes  (tie-break: appears after equal_a)

    payloads: dict[str, bytes] = {
        "pool/small.deb": small,
        "pool/medium.deb": medium,
        "pool/large.deb": large,
        "pool/equal-a.deb": equal_a,
        "pool/equal-b.deb": equal_b,
    }
    start_order: list[str] = []
    order_lock = threading.Lock()

    class OrderingTransport:
        def fetch(self, relative_path: str) -> None:  # pragma: no cover
            raise AssertionError(f"unexpected fetch() call for {relative_path}")

        def fetch_to_path(
            self,
            relative_path: str,
            destination: Path,
            *,
            progress_callback=None,
        ) -> FetchMetadata:
            with order_lock:
                start_order.append(relative_path)
            payload = payloads[relative_path]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
            if progress_callback is not None:
                progress_callback(len(payload))
            return FetchMetadata(
                source_url=f"test://order/{relative_path}",
                etag=None,
                last_modified=None,
                observed_size=len(payload),
                observed_sha256=sha256(payload).hexdigest(),
            )

    config = default_config(tmp_path)
    # Force serial execution so submission order == execution order.
    config = replace(config, network=replace(config.network, parallelism=1))
    logger = StructuredLogger(stream=StringIO(), output_format="text", level="DEBUG")
    peer = _cohort_peer("solo", OrderingTransport())

    # Discovery order: small(2) → equal_a(4) → equal_b(4) → medium(8) → large(20).
    # Expected execution order after largest-first sort: large → medium → equal_a → equal_b → small.
    tasks = [
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/small.deb",
            expected_sha256=sha256(small).hexdigest(),
            expected_size=len(small),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/equal-a.deb",
            expected_sha256=sha256(equal_a).hexdigest(),
            expected_size=len(equal_a),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/equal-b.deb",
            expected_sha256=sha256(equal_b).hexdigest(),
            expected_size=len(equal_b),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/medium.deb",
            expected_sha256=sha256(medium).hexdigest(),
            expected_size=len(medium),
            category="binary",
        ),
        PendingArtifactDownload(
            suite="test",
            artifact_relative_path="pool/large.deb",
            expected_sha256=sha256(large).hexdigest(),
            expected_size=len(large),
            category="binary",
        ),
    ]

    conn = connect_database(config.paths.database_path, config.integrity)
    try:
        apply_migrations(conn)
        downloaded = _materialize_pending_pool_blobs(
            connection=conn,
            config=config,
            admitted_peers_by_suite={"test": [peer]},
            tasks=tasks,
            detail_logger=logger,
            progress=None,
            total_file_count=len(tasks),
        )
    finally:
        conn.close()

    assert len(downloaded) == 5
    assert start_order == [
        "pool/large.deb",
        "pool/medium.deb",
        "pool/equal-a.deb",  # equal size: stable → discovery order preserved
        "pool/equal-b.deb",
        "pool/small.deb",
    ], f"unexpected fetch order: {start_order}"
