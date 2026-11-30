from __future__ import annotations

import subprocess
from dataclasses import replace
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path

import pytest

import amp.transport as transport_module
from amp.config import MirrorSettings, build_mirror_sources, default_config
from amp.errors import TransientOperationError
from amp.logging import StructuredLogger
from amp.transport import FileTransport, HTTPTransport, RsyncTransport, build_transport


class FakePoolResponse:
    """Fake urllib3.HTTPResponse for HTTPTransport tests (no live network needed)."""

    def __init__(
        self,
        payload: bytes,
        *,
        fail_after_first_read: bool = False,
        status: int = 200,
        content_range: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        self._data = BytesIO(payload)
        self._fail_after_first_read = fail_after_first_read
        self._read_calls = 0
        self.status = status
        self.headers: dict[str, str] = {}
        if content_range is not None:
            self.headers["Content-Range"] = content_range
        if etag is not None:
            self.headers["ETag"] = etag
        if last_modified is not None:
            self.headers["Last-Modified"] = last_modified

    def __enter__(self) -> FakePoolResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        self._read_calls += 1
        if self._fail_after_first_read and self._read_calls > 1:
            raise TimeoutError("The read operation timed out")
        return self._data.read(size)

    def release_conn(self) -> None:
        pass


class FakePoolManager:
    """Test seam injected via HTTPTransport(pool_manager=...) to prove connection reuse."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.requests: list[tuple[str, str | None]] = []
        self._responses: list[FakePoolResponse] = []

    def add_response(self, response: FakePoolResponse) -> None:
        self._responses.append(response)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: object = None,
        preload_content: bool = True,
        retries: object = None,
        **kw: object,
    ) -> FakePoolResponse:
        range_header = (headers or {}).get("Range")
        self.requests.append((url, range_header))
        if not self._responses:
            raise RuntimeError("FakePoolManager: no more queued responses")
        return self._responses.pop(0)


def _http_config(tmp_path: Path, *, retry_count: int, read_timeout: int = 60):
    base = default_config(tmp_path)
    return replace(
        base,
        network=replace(
            base.network,
            retry_count=retry_count,
            backoff_seconds=0,
            read_timeout=read_timeout,
        ),
    )


def _http_mirror(url: str, *, additional_sources: tuple[str, ...] = ()) -> MirrorSettings:
    return MirrorSettings(
        sources=build_mirror_sources((url, *additional_sources)),
        suite="test",
        components=("main",),
        architectures=("amd64",),
        verify_signatures=False,
        transport="https",
    )


def _rsync_mirror(url: str) -> MirrorSettings:
    return replace(_http_mirror(url), transport="rsync")


def test_http_transport_retries_read_timeout_and_raises_transient_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm = FakePoolManager()
    pm.add_response(FakePoolResponse(b"partial", fail_after_first_read=True))
    pm.add_response(FakePoolResponse(b"partial", fail_after_first_read=True))
    transport = HTTPTransport(
        _http_config(tmp_path, retry_count=1),
        _http_mirror("https://primary.example/debian"),
        pool_manager=pm,
    )
    destination = tmp_path / "download" / "test.deb"

    monkeypatch.setattr(transport_module.time, "sleep", lambda _: None)

    with pytest.raises(
        TransientOperationError,
        match=(
            r"failed to fetch https://primary\.example/debian/pool/test\.deb: "
            r"The read operation timed out"
        ),
    ):
        transport.fetch_to_path("pool/test.deb", destination)

    assert pm.requests == [
        ("https://primary.example/debian/pool/test.deb", None),
        ("https://primary.example/debian/pool/test.deb", "bytes=7-"),
    ]
    assert destination.read_bytes() == b"partial"


def test_http_transport_resumes_partial_download_after_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"complete payload"
    pm = FakePoolManager()
    pm.add_response(FakePoolResponse(payload, fail_after_first_read=True))
    pm.add_response(FakePoolResponse(
        payload[7:],
        status=206,
        content_range=f"bytes 7-{len(payload) - 1}/{len(payload)}",
        etag="etag-1",
        last_modified="Mon, 09 Jun 2026 00:00:00 GMT",
    ))
    transport = HTTPTransport(
        _http_config(tmp_path, retry_count=1),
        _http_mirror("https://primary.example/debian"),
        pool_manager=pm,
    )
    destination = tmp_path / "download" / "test.deb"
    progress: list[int] = []

    monkeypatch.setattr(transport_module, "CHUNK_SIZE", 7)
    monkeypatch.setattr(transport_module.time, "sleep", lambda _: None)

    metadata = transport.fetch_to_path(
        "pool/test.deb",
        destination,
        progress_callback=progress.append,
    )

    assert pm.requests == [
        ("https://primary.example/debian/pool/test.deb", None),
        ("https://primary.example/debian/pool/test.deb", "bytes=7-"),
    ]
    assert destination.read_bytes() == payload
    assert metadata.source_url == "https://primary.example/debian/pool/test.deb"
    assert metadata.etag == "etag-1"
    assert metadata.last_modified == "Mon, 09 Jun 2026 00:00:00 GMT"
    assert progress == [7, 7, len(payload) - 14]


def test_http_transport_timeout_falls_back_to_secondary_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_url = "https://primary.example/debian/pool/test.deb"
    secondary_url = "https://secondary.example/debian/pool/test.deb"
    stream = StringIO()
    logger = StructuredLogger(stream=stream, output_format="text", level="DEBUG")

    calls: list[tuple[str, str | None]] = []

    class FakePM:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            **kw: object,
        ) -> FakePoolResponse:
            calls.append((url, (headers or {}).get("Range")))
            if url == primary_url:
                return FakePoolResponse(b"partial", fail_after_first_read=True)
            return FakePoolResponse(
                b"complete payload",
                etag="etag-1",
                last_modified="Mon, 09 Jun 2026 00:00:00 GMT",
            )

    monkeypatch.setattr(transport_module.urllib3, "PoolManager", FakePM)
    monkeypatch.setattr(transport_module.time, "sleep", lambda _: None)

    transport = build_transport(
        _http_config(tmp_path, retry_count=0),
        _http_mirror(
            "https://primary.example/debian",
            additional_sources=("https://secondary.example/debian",),
        ),
        logger=logger,
        log_details=True,
    )
    destination = tmp_path / "download" / "test.deb"
    progress: list[int] = []

    metadata = transport.fetch_to_path(
        "pool/test.deb",
        destination,
        progress_callback=progress.append,
    )

    assert calls == [
        (primary_url, None),
        (secondary_url, "bytes=7-"),
    ]
    assert destination.read_bytes() == b"complete payload"
    assert metadata.source_url == secondary_url
    assert metadata.etag == "etag-1"
    assert metadata.last_modified == "Mon, 09 Jun 2026 00:00:00 GMT"
    assert progress == [7, -7, 16]
    log_output = stream.getvalue()
    assert "starting fetch attempt" in log_output
    assert primary_url in log_output
    assert secondary_url in log_output
    assert "fetch attempt failed" in log_output
    assert "completed fetch" in log_output


def test_rsync_transport_preserves_partial_file_between_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = RsyncTransport(
        _http_config(tmp_path, retry_count=1),
        _rsync_mirror(str(tmp_path / "upstream")),
    )
    destination = tmp_path / "download" / "test.deb"
    commands: list[list[str]] = []
    progress: list[int] = []

    def fake_run_rsync(command: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        target = Path(command[-1])
        if len(commands) == 1:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 30, "", "timed out")
        assert target.read_bytes() == b"partial"
        target.write_bytes(b"complete payload")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(transport_module, "_run_rsync", fake_run_rsync)
    monkeypatch.setattr(transport_module.time, "sleep", lambda _: None)

    metadata = transport.fetch_to_path(
        "pool/test.deb",
        destination,
        progress_callback=progress.append,
    )

    assert len(commands) == 2
    assert "--partial" in commands[0]
    assert destination.read_bytes() == b"complete payload"
    assert metadata.source_url.endswith("/pool/test.deb")
    assert progress == [16]
    # RsyncTransport does not populate streaming metadata; fallback reread is expected.
    assert metadata.observed_size is None
    assert metadata.observed_sha256 is None


def test_http_transport_fetch_to_path_returns_streaming_metadata(
    tmp_path: Path,
) -> None:
    payload = b"hello streaming world"
    pm = FakePoolManager()
    pm.add_response(FakePoolResponse(payload))
    transport = HTTPTransport(
        _http_config(tmp_path, retry_count=0),
        _http_mirror("https://primary.example/debian"),
        pool_manager=pm,
    )
    destination = tmp_path / "download" / "test.deb"

    metadata = transport.fetch_to_path("pool/test.deb", destination)

    assert metadata.observed_size == len(payload)
    assert metadata.observed_sha256 == sha256(payload).hexdigest()


def test_http_transport_fetch_to_path_streaming_metadata_correct_after_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"complete payload"
    remainder = payload[7:]
    pm = FakePoolManager()
    pm.add_response(FakePoolResponse(payload, fail_after_first_read=True))
    pm.add_response(FakePoolResponse(
        remainder,
        status=206,
        content_range=f"bytes 7-{len(payload) - 1}/{len(payload)}",
    ))
    transport = HTTPTransport(
        _http_config(tmp_path, retry_count=1),
        _http_mirror("https://primary.example/debian"),
        pool_manager=pm,
    )
    destination = tmp_path / "download" / "test.deb"

    monkeypatch.setattr(transport_module, "CHUNK_SIZE", 7)
    monkeypatch.setattr(transport_module.time, "sleep", lambda _: None)

    metadata = transport.fetch_to_path("pool/test.deb", destination)

    assert destination.read_bytes() == payload
    assert metadata.observed_size == len(payload)
    assert metadata.observed_sha256 == sha256(payload).hexdigest()


def test_file_transport_fetch_to_path_returns_streaming_metadata(tmp_path: Path) -> None:
    payload = b"local artifact content"
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "pool").mkdir()
    (upstream / "pool" / "test.deb").write_bytes(payload)

    mirror = _http_mirror(str(upstream))
    mirror = replace(mirror, transport="file")
    transport = FileTransport(mirror)

    destination = tmp_path / "dest" / "test.deb"
    metadata = transport.fetch_to_path("pool/test.deb", destination)

    assert metadata.observed_size == len(payload)
    assert metadata.observed_sha256 == sha256(payload).hexdigest()


def test_http_transport_reuses_pool_manager_across_calls(tmp_path: Path) -> None:
    """The same PoolManager instance is used for every fetch — proves connection reuse."""
    pm = FakePoolManager()
    pm.add_response(FakePoolResponse(b"first payload"))
    pm.add_response(FakePoolResponse(b"second payload"))
    transport = HTTPTransport(
        _http_config(tmp_path, retry_count=0),
        _http_mirror("https://example.com/debian"),
        pool_manager=pm,
    )

    dest1 = tmp_path / "download" / "first.deb"
    dest2 = tmp_path / "download" / "second.deb"
    transport.fetch_to_path("pool/first.deb", dest1)
    transport.fetch_to_path("pool/second.deb", dest2)

    assert pm.requests == [
        ("https://example.com/debian/pool/first.deb", None),
        ("https://example.com/debian/pool/second.deb", None),
    ]
    assert dest1.read_bytes() == b"first payload"
    assert dest2.read_bytes() == b"second payload"


def test_http_transport_configures_pool_manager_for_parallel_workers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed: list[FakePoolManager] = []

    def fake_pool_manager(**kwargs: object) -> FakePoolManager:
        manager = FakePoolManager(**kwargs)
        constructed.append(manager)
        return manager

    config = _http_config(tmp_path, retry_count=0)
    config = replace(config, network=replace(config.network, parallelism=6))

    monkeypatch.setattr(transport_module.urllib3, "PoolManager", fake_pool_manager)

    transport = HTTPTransport(
        config,
        _http_mirror("https://example.com/debian"),
    )

    assert isinstance(transport._pool, FakePoolManager)
    assert len(constructed) == 1
    assert constructed[0].kwargs == {
        "num_pools": 1,
        "maxsize": 6,
        "block": False,
    }
