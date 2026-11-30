from __future__ import annotations

from pathlib import Path
from threading import Thread
from urllib.request import urlopen

from amp.config import load_config
from amp.exit_codes import ExitCode
from amp.serve import NON_PRODUCTION_WARNING, create_test_server


def test_create_test_server_serves_published_snapshot(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_versioned_repository,
) -> None:
    upstream = tmp_path / "upstream"
    config_path = tmp_path / "amp.toml"
    config_path.write_text(config_text_factory(upstream), encoding="utf-8")

    write_versioned_repository(upstream, version="1.0")
    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path)]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-serve",
                "--from-mirror",
                "local",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "publish",
                "apply",
                "stable",
                "snap-serve",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    config = load_config(config_path)
    server, state = create_test_server(config, host="127.0.0.1", port=0)
    assert state.warning == NON_PRODUCTION_WARNING

    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"{state.url}stable/dists/test/Release", timeout=5) as response:
            body = response.read().decode("utf-8")
        assert "Suite: test" in body
        assert "Components: main" in body
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
