from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from amp.api import create_app
from amp.config import render_starter_config
from amp.exit_codes import ExitCode


def test_api_inspection_neither_bootstraps_nor_updates_mirror_rows(
    tmp_path, run_cli, config_text_factory
) -> None:
    config = tmp_path / "amp.toml"
    alternate = tmp_path / "alternate.toml"
    raw = config_text_factory(tmp_path / "upstream")
    config.write_text(raw, encoding="utf-8")
    alternate.write_text(raw.replace('suite = "test"', 'suite = "imported"'), encoding="utf-8")
    database = tmp_path / "var" / "amp" / "state" / "amp.db"
    client = TestClient(create_app(config))
    assert client.get("/api/healthy").status_code == 200
    ready = client.get("/api/ready")
    assert ready.status_code == 503
    assert ready.json()["error"] == "transient_error"
    assert not database.exists()
    config.write_text("[invalid", encoding="utf-8")
    assert client.get("/api/ready").status_code == 503
    config.write_text(raw, encoding="utf-8")

    assert run_cli([
        "config", "import", "--config", str(config), "--file", str(alternate), "--format", "json",
    ]).exit_code == ExitCode.SUCCESS
    with closing(sqlite3.connect(database)) as connection:
        before = connection.execute("PRAGMA data_version").fetchone()[0]
        for _ in range(2):
            assert client.get("/api/ready").json()["status"] == "ready"
            mirror = client.get("/api/mirrors").json()["mirrors"][0]
            assert mirror["last_sync_status"] == "never"
            assert mirror["suite"] == "imported"
            assert client.get("/api/mirrors/local").json() == mirror
            for path in ("/api/repos", "/api/snapshots", "/api/publications", "/api/tasks"):
                assert client.get(path).status_code == 200
        assert connection.execute("PRAGMA data_version").fetchone()[0] == before
        assert connection.execute("SELECT COUNT(*) FROM mirrors").fetchone()[0] == 0

    response = client.put("/api/deployment", json={"api_port": 8091})
    assert response.status_code == 200
    assert response.json()["api"]["port"] == 8091
    assert response.json()["deployment_notices"]
    assert client.get("/api/mirrors/local").json()["suite"] == "imported"
    assert config.read_text(encoding="utf-8") == raw


def test_api_exposes_health_and_effective_config(tmp_path: Path, run_cli) -> None:
    config_path = tmp_path / "amp.toml"
    init_result = run_cli(["init", "--config", str(config_path), "--format", "json"])
    assert init_result.exit_code == ExitCode.SUCCESS

    client = TestClient(create_app(config_path))

    index_payload = client.get("/api").json()
    assert index_payload["docs_url"] == "/api/docs"
    assert index_payload["openapi_url"] == "/api/openapi.json"
    assert any(endpoint["path"] == "/api/mirrors" for endpoint in index_payload["endpoints"])
    assert any(endpoint["path"] == "/api/deployment" for endpoint in index_payload["endpoints"])
    assert client.get("/api/docs").status_code == 200
    assert client.get("/api/openapi.json").status_code == 200
    assert client.get("/api/version").status_code == 200
    assert client.get("/api/version").json()["service"] == "amp"
    assert client.get("/api/healthy").json() == {"status": "ok"}
    ready_payload = client.get("/api/ready").json()
    assert ready_payload["status"] == "ready"
    assert ready_payload["database_path"].endswith("amp.db")
    config_payload = client.get("/api/config").json()
    assert config_payload["api"]["host"] == "127.0.0.1"
    assert config_payload["api"]["port"] == 8081
    deployment_payload = client.get("/api/deployment").json()
    assert deployment_payload["api"]["enabled"] is False
    assert deployment_payload["rendered_artifacts"]["api_service"] is None
    assert deployment_payload["rendered_artifacts"]["logrotate_service"] is not None
    assert deployment_payload["rendered_artifacts"]["logrotate_timer"] is not None
    assert deployment_payload["rendered_artifacts"]["logrotate_config"] is not None
    logrotate_text = deployment_payload["rendered_artifacts"]["logrotate_config"]["content"]
    assert "rotate 14" in logrotate_text
    nginx_text = deployment_payload["rendered_artifacts"]["nginx_example"]["content"]
    assert "listen 443 ssl;" in nginx_text
    assert "http2 on;" in nginx_text
    assert "listen 443 ssl http2;" not in nginx_text
    assert "location /debian {" in nginx_text
    assert "location /keys {" in nginx_text
    assert "location /api/" not in nginx_text
    assert client.get("/api/repos").json() == {"repositories": []}
    assert client.get("/api/snapshots").json() == {"snapshots": []}
    assert client.get("/api/publications").json() == {"publications": []}


def test_api_lists_mirrors_snapshots_publications_and_tasks(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(upstream, transport="file"),
        encoding="utf-8",
    )

    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]).exit_code
        == ExitCode.SUCCESS
    )
    assert (
        run_cli(
            [
                "snapshot",
                "create",
                "snap-1",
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
                "snap-1",
                "--config",
                str(config_path),
                "--format",
                "json",
            ]
        ).exit_code
        == ExitCode.SUCCESS
    )

    client = TestClient(create_app(config_path))

    mirrors_payload = client.get("/api/mirrors").json()["mirrors"]
    assert [mirror["name"] for mirror in mirrors_payload] == ["local"]
    assert mirrors_payload[0]["last_sync_status"] == "success"
    assert mirrors_payload[0]["sources"] == [{"url": str(upstream.resolve())}]
    assert "url" not in mirrors_payload[0]
    assert "fallback_urls" not in mirrors_payload[0]

    mirror_payload = client.get("/api/mirrors/local").json()
    assert mirror_payload["name"] == "local"
    assert mirror_payload["sources"] == [{"url": str(upstream.resolve())}]
    assert "url" not in mirror_payload
    assert "fallback_urls" not in mirror_payload

    snapshots_payload = client.get("/api/snapshots").json()["snapshots"]
    assert [snapshot["name"] for snapshot in snapshots_payload] == ["snap-1"]

    publications_payload = client.get("/api/publications").json()["publications"]
    assert [publication["name"] for publication in publications_payload] == ["stable"]

    publication_payload = client.get("/api/publications/stable").json()
    assert publication_payload["active_snapshot"] == "snap-1"

    revisions_payload = client.get("/api/publications/stable/revisions").json()
    assert revisions_payload["name"] == "stable"
    assert len(revisions_payload["revisions"]) == 1

    tasks_payload = client.get("/api/tasks?kind=mirror_sync").json()["tasks"]
    assert tasks_payload
    task_id = tasks_payload[0]["id"]
    task_payload = client.get(f"/api/tasks/{task_id}").json()
    assert task_payload["kind"] == "mirror_sync"
    events_payload = client.get(f"/api/tasks/{task_id}/events").json()
    assert events_payload["task"]["id"] == task_id
    assert events_payload["events"]


def test_api_mirror_payloads_include_leader_url(
    tmp_path: Path,
    run_cli,
    write_simple_mirror_repo,
) -> None:
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    write_simple_mirror_repo(primary)
    write_simple_mirror_repo(secondary)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
leader_url = "{secondary.resolve()}"
suite = "test"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "file"

[[mirrors.local.sources]]
url = "{primary.resolve()}"

[[mirrors.local.sources]]
url = "{secondary.resolve()}"
""",
        encoding="utf-8",
    )

    sync_result = run_cli(
        ["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]
    )
    assert sync_result.exit_code == ExitCode.SUCCESS

    client = TestClient(create_app(config_path))

    mirrors_payload = client.get("/api/mirrors").json()["mirrors"]
    assert mirrors_payload[0]["leader_url"] == str(secondary.resolve())

    mirror_payload = client.get("/api/mirrors/local").json()
    assert mirror_payload["leader_url"] == str(secondary.resolve())


def test_api_updates_deployment_assets_and_restarts_service(
    tmp_path: Path,
    monkeypatch,
    run_cli,
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"
    user_systemd_dir = tmp_path / "user-systemd"
    script_path = tmp_path / "scripts" / "amp-automation.sh"
    nginx_path = tmp_path / "amp-nginx.conf"
    logrotate_config_path = tmp_path / "amp-logrotate.conf"

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(tmp_path / "var" / "amp"),
            "--user-systemd-dir",
            str(user_systemd_dir),
            "--automation-script-path",
            str(script_path),
            "--nginx-config-path",
            str(nginx_path),
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    client = TestClient(create_app(bootstrap_path))
    update_response = client.put(
        "/api/deployment",
        json={
            "api_enabled": True,
            "api_port": 9090,
            "automation_timer_frequency": "Mon..Fri",
            "automation_timer_time": "03:15:00",
            "logrotate_timer_on_calendar": "Mon..Fri 00:30:00",
            "logrotate_retention_days": 21,
            "nginx_server_name": "repo.example.com",
            "nginx_protocol": "both",
        },
    )
    assert update_response.status_code == 200
    update_payload = update_response.json()
    assert update_payload["api"]["enabled"] is True
    assert update_payload["deployment"]["automation_timer_frequency"] == "Mon..Fri"
    assert update_payload["deployment"]["automation_timer_time"] == "03:15:00"
    assert (
        update_payload["deployment"]["automation_timer_on_calendar"]
        == "Mon..Fri 03:15:00"
    )
    assert update_payload["deployment"]["logrotate_timer_on_calendar"] == "Mon..Fri 00:30:00"
    assert update_payload["deployment"]["logrotate_retention_days"] == 21
    assert update_payload["rendered_artifacts"]["api_service"] is not None
    assert (user_systemd_dir / "amp-api.service").exists()
    assert "OnCalendar=Mon..Fri 00:30:00" in (
        user_systemd_dir / "amp-logrotate.timer"
    ).read_text(encoding="utf-8")
    assert "rotate 21" in logrotate_config_path.read_text(encoding="utf-8")
    assert (
        "amp api serve --config"
        in (user_systemd_dir / "amp-api.service").read_text(encoding="utf-8")
    )
    nginx_text = nginx_path.read_text(encoding="utf-8")
    assert "listen 80;" in nginx_text
    assert "listen 443 ssl;" in nginx_text
    assert "http2 on;" in nginx_text
    assert "proxy_pass http://127.0.0.1:9090;" in nginx_text

    calls: list[list[str]] = []

    def _fake_run(command: list[str], **_: object) -> object:
        calls.append(command)

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Result()

    monkeypatch.setattr("amp.deployment.subprocess.run", _fake_run)

    restart_response = client.post("/api/deployment/api-service/restart")
    assert restart_response.status_code == 200
    assert restart_response.json()["status"] == "restarted"
    assert calls == [["systemctl", "--user", "restart", "amp-api.service"]]


def test_api_deployment_update_ignores_nulls_and_rejects_config_collisions(
    tmp_path: Path,
    run_cli,
) -> None:
    bootstrap_path = tmp_path / "amp.bootstrap.toml"
    export_path = tmp_path / "amp.toml"

    install_result = run_cli(
        [
            "install",
            "--bootstrap-config",
            str(bootstrap_path),
            "--export-config",
            str(export_path),
            "--data-root",
            str(tmp_path / "var" / "amp"),
            "--user-systemd-dir",
            str(tmp_path / "user-systemd"),
            "--automation-script-path",
            str(tmp_path / "scripts" / "amp-automation.sh"),
            "--nginx-config-path",
            str(tmp_path / "amp-nginx.conf"),
            "--non-interactive",
            "--format",
            "json",
        ]
    )
    assert install_result.exit_code == ExitCode.SUCCESS

    client = TestClient(create_app(bootstrap_path))
    null_response = client.put(
        "/api/deployment",
        json={"api_port": None, "nginx_server_name": None},
    )
    assert null_response.status_code == 200
    assert null_response.json()["deployment"]["nginx_server_name"] == "repo.example.com"
    assert null_response.json()["deployment"]["nginx_protocol"] == "https"

    invalid_response = client.put(
        "/api/deployment",
        json={"nginx_example_path": install_result.stdout_json()["database_path"]},
    )
    assert invalid_response.status_code == 422
    assert invalid_response.json()["error"] == "validation_error"
    assert client.get("/api/ready").status_code == 200


def test_api_mirror_state_exposes_suite_cohorts_after_sync(
    tmp_path: Path,
    run_cli,
    config_text_factory,
    write_simple_mirror_repo,
) -> None:
    """After a sync the API mirror payload includes suite_cohorts provenance."""
    upstream = tmp_path / "upstream"
    write_simple_mirror_repo(upstream)
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        config_text_factory(upstream, transport="file"),
        encoding="utf-8",
    )

    assert (
        run_cli(["mirror", "sync", "local", "--config", str(config_path), "--format", "json"]).exit_code
        == ExitCode.SUCCESS
    )

    client = TestClient(create_app(config_path))

    mirror_payload = client.get("/api/mirrors/local").json()
    assert "suite_cohorts" in mirror_payload
    suite_cohorts = mirror_payload["suite_cohorts"]
    assert isinstance(suite_cohorts, list)
    assert len(suite_cohorts) >= 1

    cohort = suite_cohorts[0]
    assert cohort["domain"] == "primary"
    assert len(cohort["release_sha256"]) == 64
    assert "release_source_url" in cohort
    assert isinstance(cohort["admitted_peers"], list)
    assert isinstance(cohort["quarantined_peers"], list)
    assert len(cohort["admitted_peers"]) == 1

    mirrors_list = client.get("/api/mirrors").json()["mirrors"]
    assert mirrors_list[0]["suite_cohorts"] == suite_cohorts
