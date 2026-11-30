from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from .config import AppConfig, ensure_runtime_paths
from .errors import UsageError

NON_PRODUCTION_WARNING = (
    "WARNING: amp serve uses Python's standard library HTTP server for local testing only. "
    "Do not use it in production."
)


@dataclass(frozen=True)
class ServeState:
    directory: str
    host: str
    port: int
    url: str
    warning: str = NON_PRODUCTION_WARNING

    def to_dict(self) -> dict[str, object]:
        return {
            "directory": self.directory,
            "host": self.host,
            "port": self.port,
            "url": self.url,
            "warning": self.warning,
        }


class _TestRequestHandler(SimpleHTTPRequestHandler):
    server_version = "AMPTestHTTP/0.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def create_test_server(
    config: AppConfig,
    *,
    host: str,
    port: int,
) -> tuple[ThreadingHTTPServer, ServeState]:
    ensure_runtime_paths(config)
    directory = str(config.paths.publish_path.resolve())
    handler = partial(_TestRequestHandler, directory=directory)
    try:
        server = ThreadingHTTPServer((host, port), handler)
    except OSError as exc:
        raise UsageError(f"failed to start test server on {host}:{port}: {exc}") from exc
    server.daemon_threads = True
    actual_port = int(server.server_address[1])
    state = ServeState(
        directory=directory,
        host=host,
        port=actual_port,
        url=f"http://{_url_host(host)}:{actual_port}/",
    )
    return server, state


def _url_host(host: str) -> str:
    if host in {"0.0.0.0", "::"}:
        return "localhost"
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host
