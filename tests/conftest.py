from __future__ import annotations

import contextlib
import json
import socket
import subprocess
import tarfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import md5, sha256
from io import BytesIO, StringIO
from pathlib import Path

import pytest

from amp.cli import main


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    def stdout_json(self) -> object:
        return json.loads(self.stdout)

    def stderr_json(self) -> object:
        return json.loads(self.stderr)


@pytest.fixture
def run_cli() -> Callable[[list[str]], CliResult]:
    def _run(args: list[str]) -> CliResult:
        stdout = StringIO()
        stderr = StringIO()
        exit_code = main(args, stdout=stdout, stderr=stderr)
        return CliResult(
            exit_code=exit_code,
            stdout=stdout.getvalue(),
            stderr=stderr.getvalue(),
        )

    return _run


@pytest.fixture
def config_text_factory() -> Callable[..., str]:
    def _factory(
        mirror_source: Path | str,
        *,
        security_source: Path | str | None = None,
        transport: str = "file",
        include_sources: bool = False,
        additional_sources: tuple[Path | str, ...] = (),
        artifact_integrity_retry_count: int = 0,
        logging_level: str = "INFO",
        logging_destination: str = "stderr",
    ) -> str:
        source_lines = [
            f'[[mirrors.local.sources]]\nurl = {json.dumps(str(mirror_source))}\n'
        ]
        source_lines.extend(
            f'[[mirrors.local.sources]]\nurl = {json.dumps(str(url))}\n'
            for url in additional_sources
        )
        security_url_line = ""
        if security_source is not None:
            security_url_line = f"security_url = {json.dumps(str(security_source))}\n"
        return f"""
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[network]
connect_timeout = 10
read_timeout = 60
retry_count = 1
artifact_integrity_retry_count = {artifact_integrity_retry_count}
backoff_seconds = 0
parallelism = 2
verify_tls = true
user_agent = "amp/test"

[logging]
level = "{logging_level}"
format = "text"
destination = "{logging_destination}"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[mirrors.local]
{security_url_line}suite = "test"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
include_sources = {"true" if include_sources else "false"}
transport = "{transport}"
 
{"".join(source_lines)}""".strip() + "\n"

    return _factory


@pytest.fixture
def write_simple_mirror_repo() -> Callable[[Path], str]:
    def _write(
        repo_root: Path,
        *,
        package_name: str = "hello",
        version: str = "1.0",
        architecture: str = "amd64",
        description: str = "test package",
        suite: str = "test",
        package_content: bytes | None = None,
    ) -> str:
        package_path = repo_root / "pool" / f"{package_name}_{version}_{architecture}.deb"
        package_path.parent.mkdir(parents=True, exist_ok=True)
        if package_content is None:
            package_content = b"pretend deb payload"
        package_path.write_bytes(package_content)
        package_sha = sha256(package_content).hexdigest()

        packages_content = f"""Package: {package_name}
Version: {version}
Architecture: {architecture}
Filename: pool/{package_path.name}
Size: {len(package_content)}
SHA256: {package_sha}
Description: {description}
""".encode("utf-8")
        packages_path = repo_root / "dists" / suite / "main" / f"binary-{architecture}" / "Packages"
        packages_path.parent.mkdir(parents=True, exist_ok=True)
        packages_path.write_bytes(packages_content)
        packages_sha = sha256(packages_content).hexdigest()

        release_content = f"""Origin: AMP Test
Label: AMP Test
Suite: {suite}
Codename: {suite}
Architectures: {architecture}
Components: main
SHA256:
 {packages_sha} {len(packages_content)} main/binary-{architecture}/Packages
""".encode("utf-8")
        release_path = repo_root / "dists" / suite / "Release"
        release_path.parent.mkdir(parents=True, exist_ok=True)
        release_path.write_bytes(release_content)
        return package_sha

    return _write


@pytest.fixture
def write_versioned_repository() -> Callable[[Path], None]:
    def _write(
        repo_root: Path,
        *,
        version: str,
        include_sources: bool = False,
        suite: str = "test",
        package_name: str = "hello",
    ) -> None:
        package_path = repo_root / "pool" / f"{package_name}_{version}_amd64.deb"
        package_path.parent.mkdir(parents=True, exist_ok=True)
        package_content = f"pretend deb payload {version}".encode("utf-8")
        package_path.write_bytes(package_content)
        package_sha = sha256(package_content).hexdigest()

        packages_content = f"""Package: {package_name}
Version: {version}
Architecture: amd64
Filename: pool/{package_name}_{version}_amd64.deb
Size: {len(package_content)}
SHA256: {package_sha}
Depends: libc6
Description: {package_name} package {version}
""".encode("utf-8")
        packages_path = repo_root / "dists" / suite / "main" / "binary-amd64" / "Packages"
        packages_path.parent.mkdir(parents=True, exist_ok=True)
        packages_path.write_bytes(packages_content)
        packages_sha = sha256(packages_content).hexdigest()

        release_content = f"""Origin: AMP Test
Label: AMP Test
Suite: {suite}
Codename: {suite}
Architectures: amd64
Components: main
SHA256:
 {packages_sha} {len(packages_content)} main/binary-amd64/Packages
"""
        if include_sources:
            source_dir = repo_root / "pool" / "source" / package_name
            source_dir.mkdir(parents=True, exist_ok=True)
            dsc_content = (
                f"Format: 3.0 (native)\nSource: {package_name}\nVersion: {version}\n"
            ).encode("utf-8")
            tar_content = f"source payload {version}".encode("utf-8")
            dsc_path = source_dir / f"{package_name}_{version}.dsc"
            tar_path = source_dir / f"{package_name}_{version}.tar.xz"
            dsc_path.write_bytes(dsc_content)
            tar_path.write_bytes(tar_content)
            sources_content = f"""Package: {package_name}
Version: {version}
Binary: {package_name}
Maintainer: AMP Test
Directory: pool/source/{package_name}
Files:
 {md5(dsc_content).hexdigest()} {len(dsc_content)} {package_name}_{version}.dsc
 {md5(tar_content).hexdigest()} {len(tar_content)} {package_name}_{version}.tar.xz
Checksums-Sha256:
 {sha256(dsc_content).hexdigest()} {len(dsc_content)} {package_name}_{version}.dsc
 {sha256(tar_content).hexdigest()} {len(tar_content)} {package_name}_{version}.tar.xz
""".encode("utf-8")
            sources_path = repo_root / "dists" / suite / "main" / "source" / "Sources"
            sources_path.parent.mkdir(parents=True, exist_ok=True)
            sources_path.write_bytes(sources_content)
            sources_sha = sha256(sources_content).hexdigest()
            release_content += f" {sources_sha} {len(sources_content)} main/source/Sources\n"
        release_path = repo_root / "dists" / suite / "Release"
        release_path.parent.mkdir(parents=True, exist_ok=True)
        release_path.write_bytes(release_content.encode("utf-8"))

    return _write


@pytest.fixture
def build_deb() -> Callable[[Path], None]:
    def _build(path: Path, *, package_name: str, version: str, architecture: str) -> None:
        control_text = f"""Package: {package_name}
Version: {version}
Architecture: {architecture}
Maintainer: AMP Test
Description: local package {version}
Depends: libc6
""".encode("utf-8")
        control_tar = _tar_bytes("control", control_text, mode="w:gz")
        data_tar = _tar_bytes("data", b"", mode="w:gz")
        members = [
            ("debian-binary", b"2.0\n"),
            ("control.tar.gz", control_tar),
            ("data.tar.gz", data_tar),
        ]
        path.write_bytes(_ar_bytes(members))

    return _build


@pytest.fixture
def rsync_daemon_url_factory() -> Callable[[Path], contextlib.AbstractContextManager[str]]:
    @contextlib.contextmanager
    def _factory(repo_root: Path) -> Iterator[str]:
        port = _reserve_tcp_port()
        config_path = repo_root.parent / "rsyncd.conf"
        log_path = repo_root.parent / "rsyncd.log"
        config_path.write_text(
            "\n".join(
                [
                    "use chroot = no",
                    f"log file = {log_path}",
                    "[mirror]",
                    f"path = {repo_root}",
                    "read only = yes",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        process = subprocess.Popen(
            [
                "rsync",
                "--daemon",
                "--no-detach",
                "--config",
                str(config_path),
                "--port",
                str(port),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_rsync_daemon(process, port)
            yield f"rsync://127.0.0.1:{port}/mirror"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if process.stderr is not None:
                process.stderr.close()

    return _factory


def _wait_for_rsync_daemon(process: subprocess.Popen[str], port: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stderr = ""
            if process.stderr is not None:
                stderr = process.stderr.read().strip()
            pytest.fail(f"rsync daemon exited during startup: {stderr}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    pytest.fail(f"rsync daemon did not start on port {port}")


def _reserve_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tar_bytes(name: str, data: bytes, *, mode: str) -> bytes:
    output = BytesIO()
    with tarfile.open(fileobj=output, mode=mode) as archive:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        archive.addfile(info, BytesIO(data))
    return output.getvalue()


def _ar_bytes(members: list[tuple[str, bytes]]) -> bytes:
    chunks = [b"!<arch>\n"]
    for name, data in members:
        name_field = f"{name}/".ljust(16)
        header = (
            f"{name_field}"
            f"{0:<12}"
            f"{0:<6}"
            f"{0:<6}"
            f"{100644:<8}"
            f"{len(data):<10}"
            "`\n"
        ).encode("ascii")
        chunks.append(header)
        chunks.append(data)
        if len(data) % 2 == 1:
            chunks.append(b"\n")
    return b"".join(chunks)
