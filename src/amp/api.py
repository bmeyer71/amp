from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .config import AppConfig, MirrorSettings, config_to_dict
from .config_store import load_effective_config_readonly
from .deployment import (
    UNSET,
    DeploymentMutation,
    deployment_payload,
    restart_api_service,
    update_deployment,
)
from .errors import (
    AMPError,
    ConfigValidationError,
    IntegrityViolation,
    LockUnavailableError,
    TransientOperationError,
    UsageError,
    ValidationIssue,
)
from .local_repo import list_repositories, show_repository
from .selectors import resolve_mirror_selector
from .snapshot_publish import (
    list_publication_revisions,
    list_publications,
    list_snapshots,
    show_publication,
    show_snapshot,
)
from .storage import (
    MirrorState,
    connect_database_readonly,
    get_mirror_state,
    get_mirror_states,
    get_operation,
    list_operation_events,
    list_operations,
)

_API_ENDPOINTS = [
    {"method": "GET", "path": "/api", "description": "API index and documentation links"},
    {"method": "GET", "path": "/api/version", "description": "service version metadata"},
    {"method": "GET", "path": "/api/healthy", "description": "basic liveness probe"},
    {"method": "GET", "path": "/api/ready", "description": "config/database readiness probe"},
    {"method": "GET", "path": "/api/config", "description": "redacted effective configuration"},
    {"method": "GET", "path": "/api/deployment", "description": "show deployment settings and rendered assets"},
    {"method": "PUT", "path": "/api/deployment", "description": "update deployment settings and rewrite generated assets"},
    {"method": "POST", "path": "/api/deployment/api-service/restart", "description": "restart the managed API user service"},
    {"method": "GET", "path": "/api/mirrors", "description": "list configured mirrors and sync state"},
    {"method": "GET", "path": "/api/mirrors/{name}", "description": "show one mirror or selector result"},
    {"method": "GET", "path": "/api/repos", "description": "list local repositories"},
    {"method": "GET", "path": "/api/repos/{name}", "description": "show one local repository"},
    {"method": "GET", "path": "/api/snapshots", "description": "list snapshots"},
    {"method": "GET", "path": "/api/snapshots/{name}", "description": "show one snapshot"},
    {"method": "GET", "path": "/api/publications", "description": "list publications"},
    {"method": "GET", "path": "/api/publications/{name}", "description": "show one publication"},
    {
        "method": "GET",
        "path": "/api/publications/{name}/revisions",
        "description": "list publication revisions",
    },
    {"method": "GET", "path": "/api/tasks", "description": "list recorded tasks/operations"},
    {"method": "GET", "path": "/api/tasks/{id}", "description": "show one recorded task"},
    {"method": "GET", "path": "/api/tasks/{id}/events", "description": "list task event history"},
]


@dataclass(frozen=True)
class ApiSettings:
    config_path: Path


class DeploymentUpdateRequest(BaseModel):
    api_enabled: bool | None = None
    api_host: str | None = None
    api_port: int | None = None
    user_systemd_dir: str | None = None
    api_service_name: str | None = None
    automation_service_name: str | None = None
    automation_timer_name: str | None = None
    automation_timer_frequency: str | None = None
    automation_timer_time: str | None = None
    automation_timer_on_calendar: str | None = None
    automation_timer_persistent: bool | None = None
    logrotate_service_name: str | None = None
    logrotate_timer_name: str | None = None
    logrotate_timer_on_calendar: str | None = None
    logrotate_timer_persistent: bool | None = None
    logrotate_config_path: str | None = None
    logrotate_retention_days: int | None = None
    automation_script_path: str | None = None
    nginx_example_path: str | None = None
    nginx_server_name: str | None = None
    nginx_protocol: str | None = None


def create_app(config_path: Path) -> FastAPI:
    app = FastAPI(
        title="AMP API",
        version=_package_version(),
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )
    app.state.api_settings = ApiSettings(config_path=config_path.resolve())

    @app.exception_handler(AMPError)
    async def _handle_amp_error(request: Request, exc: AMPError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=_http_status_for_error(exc),
            content=exc.to_payload(),
        )

    @app.get("/api")
    def api_index() -> dict[str, object]:
        return {
            "service": "amp",
            "version": _package_version(),
            "docs_url": "/api/docs",
            "redoc_url": "/api/redoc",
            "openapi_url": "/api/openapi.json",
            "endpoints": _API_ENDPOINTS,
        }

    @app.get("/api/version")
    def api_version() -> dict[str, object]:
        return {"service": "amp", "version": _package_version()}

    @app.get("/api/healthy")
    def api_healthy() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/ready")
    def api_ready() -> dict[str, object]:
        try:
            config = _load_config(app)
        except ConfigValidationError as exc:
            raise TransientOperationError(f"AMP configuration is not ready: {exc}") from exc
        return {"status": "ready", "database_path": str(config.paths.database_path)}

    @app.get("/api/config")
    def api_config() -> dict[str, object]:
        config = _load_config(app)
        return config_to_dict(config, redact=True)

    @app.get("/api/deployment")
    def api_deployment() -> dict[str, object]:
        config = _load_config(app)
        return deployment_payload(config, config_path=_settings(app).config_path)

    @app.put("/api/deployment")
    def api_update_deployment(payload: DeploymentUpdateRequest) -> dict[str, object]:
        return update_deployment(
            config_path=_settings(app).config_path,
            mutation=_deployment_mutation(payload),
        )

    @app.post("/api/deployment/api-service/restart")
    def api_restart_service() -> dict[str, object]:
        return restart_api_service(config_path=_settings(app).config_path)

    @app.get("/api/mirrors")
    def api_mirrors() -> dict[str, object]:
        config = _load_config(app)
        return {"mirrors": _list_mirror_payloads(config)}

    @app.get("/api/mirrors/{name}")
    def api_mirror(name: str) -> dict[str, object]:
        config = _load_config(app)
        return _show_mirror_payload(config, name)

    @app.get("/api/repos")
    def api_repos() -> dict[str, object]:
        config = _load_config(app)
        return {"repositories": list_repositories(config)}

    @app.get("/api/repos/{name}")
    def api_repo(name: str) -> dict[str, object]:
        config = _load_config(app)
        return show_repository(config, name)

    @app.get("/api/snapshots")
    def api_snapshots(
        for_mirror: str | None = Query(default=None),
    ) -> dict[str, object]:
        config = _load_config(app)
        selected_mirrors = (
            resolve_mirror_selector(config, for_mirror)
            if for_mirror is not None
            else None
        )
        payload: dict[str, object] = {
            "snapshots": list_snapshots(config, mirror_names=selected_mirrors)
        }
        if for_mirror is not None:
            payload["mirror_selector"] = for_mirror
            payload["selected_mirrors"] = selected_mirrors or []
        return payload

    @app.get("/api/snapshots/{name}")
    def api_snapshot(name: str) -> dict[str, object]:
        config = _load_config(app)
        return show_snapshot(config, name)

    @app.get("/api/publications")
    def api_publications(
        for_mirror: str | None = Query(default=None),
    ) -> dict[str, object]:
        config = _load_config(app)
        selected_mirrors = (
            resolve_mirror_selector(config, for_mirror)
            if for_mirror is not None
            else None
        )
        payload: dict[str, object] = {
            "publications": list_publications(config, mirror_names=selected_mirrors)
        }
        if for_mirror is not None:
            payload["mirror_selector"] = for_mirror
            payload["selected_mirrors"] = selected_mirrors or []
        return payload

    @app.get("/api/publications/{name}")
    def api_publication(name: str) -> dict[str, object]:
        config = _load_config(app)
        return show_publication(config, name)

    @app.get("/api/publications/{name}/revisions")
    def api_publication_revisions(name: str) -> dict[str, object]:
        config = _load_config(app)
        return list_publication_revisions(config, name)

    @app.get("/api/tasks")
    def api_tasks(
        status: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, object]:
        config = _load_config(app)
        with closing(connect_database_readonly(config.paths.database_path, config.integrity)) as connection:
            tasks = list_operations(connection, status=status, kind=kind, limit=limit)
        return {
            "tasks": [
                {
                    **task.to_dict(),
                    "events_url": f"/api/tasks/{task.id}/events",
                }
                for task in tasks
            ]
        }

    @app.get("/api/tasks/{task_id}")
    def api_task(task_id: str) -> dict[str, object]:
        config = _load_config(app)
        with closing(connect_database_readonly(config.paths.database_path, config.integrity)) as connection:
            task = get_operation(connection, task_id)
        if task is None:
            raise ConfigValidationError([ValidationIssue("task", f"unknown task '{task_id}'")])
        return task.to_dict()

    @app.get("/api/tasks/{task_id}/events")
    def api_task_events(task_id: str) -> dict[str, object]:
        config = _load_config(app)
        with closing(connect_database_readonly(config.paths.database_path, config.integrity)) as connection:
            task = get_operation(connection, task_id)
            if task is None:
                raise ConfigValidationError([ValidationIssue("task", f"unknown task '{task_id}'")])
            events = list_operation_events(connection, task_id)
        return {
            "task": task.to_dict(),
            "events": [event.to_dict() for event in events],
        }

    return app


def serve_api(config_path: Path, *, host: str | None = None, port: int | None = None) -> None:
    import asyncio

    from granian.server.common import Interfaces
    from granian.server.embed import Server

    config = load_effective_config_readonly(config_path.resolve())
    resolved_host = host or config.api.host
    resolved_port = port if port is not None else config.api.port
    server = Server(
        create_app(config_path),
        address=resolved_host,
        port=resolved_port,
        interface=Interfaces.ASGI,
    )
    asyncio.run(server.serve())


def _load_config(app: FastAPI) -> AppConfig:
    settings = _settings(app)
    return load_effective_config_readonly(settings.config_path)


def _settings(app: FastAPI) -> ApiSettings:
    settings = getattr(app.state, "api_settings", None)
    if not isinstance(settings, ApiSettings):
        raise RuntimeError("FastAPI app is missing API settings")
    return settings


def _list_mirror_payloads(config: AppConfig) -> list[dict[str, object]]:
    with closing(connect_database_readonly(config.paths.database_path, config.integrity)) as connection:
        states = {mirror.name: mirror for mirror in get_mirror_states(connection)}
    return [
        _mirror_state_payload(name, config.mirrors[name], states.get(name))
        for name in sorted(config.mirrors)
    ]


def _show_mirror_payload(config: AppConfig, name: str) -> dict[str, object]:
    selected_names = resolve_mirror_selector(config, name)
    if not selected_names:
        raise ConfigValidationError([ValidationIssue("mirror", f"unknown mirror '{name}'")])
    with closing(connect_database_readonly(config.paths.database_path, config.integrity)) as connection:
        mirrors = [
            _mirror_state_payload(
                mirror_name, config.mirrors[mirror_name], get_mirror_state(connection, mirror_name)
            )
            for mirror_name in selected_names
        ]
    if len(mirrors) == 1:
        return mirrors[0]
    return {
        "mirror_selector": name,
        "selected_mirrors": selected_names,
        "mirrors": mirrors,
    }


def _mirror_state_payload(
    name: str, settings: MirrorSettings, state: MirrorState | None
) -> dict[str, object]:
    entry = state.to_dict() if state is not None else {
        "last_sync_status": "never",
        "last_synced_at": None,
        "last_failure_at": None,
        "last_error": None,
        "package_count": 0,
        "bytes_transferred": 0,
        "integrity_status": "unknown",
        "upstream_release_sha256": None,
        "suite_cohorts": [],
    }
    return entry | {
        "name": name,
        "sources": [{"url": url} for url in settings.source_urls],
        "security_url": settings.security_url,
        "suite": settings.suite,
        "components": list(settings.components),
        "architectures": list(settings.architectures),
        "transport": settings.transport,
        "verify_signatures": settings.verify_signatures,
        "include_sources": settings.include_sources,
        "parent_name": settings.parent_name,
        "channel_name": settings.channel_name,
        "leader_url": settings.leader_url,
    }


def _http_status_for_error(error: AMPError) -> int:
    if isinstance(error, UsageError):
        return 400
    if isinstance(error, ConfigValidationError):
        issue_paths = {issue.path for issue in error.issues}
        if issue_paths & {"mirror", "repository", "snapshot", "publication", "task"}:
            return 404
        return 422
    if isinstance(error, LockUnavailableError):
        return 423
    if isinstance(error, TransientOperationError):
        return 503
    if isinstance(error, IntegrityViolation):
        return 409
    return 500


def _package_version() -> str:
    try:
        return version("amp")
    except PackageNotFoundError:
        return "0.0.0"


def _deployment_mutation(payload: DeploymentUpdateRequest) -> DeploymentMutation:
    fields = payload.model_dump(exclude_unset=True)
    return DeploymentMutation(
        api_enabled=_field_or_unset(fields, "api_enabled"),
        api_host=_field_or_unset(fields, "api_host"),
        api_port=_field_or_unset(fields, "api_port"),
        user_systemd_dir=_field_or_unset(fields, "user_systemd_dir"),
        api_service_name=_field_or_unset(fields, "api_service_name"),
        automation_service_name=_field_or_unset(fields, "automation_service_name"),
        automation_timer_name=_field_or_unset(fields, "automation_timer_name"),
        automation_timer_frequency=_field_or_unset(fields, "automation_timer_frequency"),
        automation_timer_time=_field_or_unset(fields, "automation_timer_time"),
        automation_timer_on_calendar=_field_or_unset(fields, "automation_timer_on_calendar"),
        automation_timer_persistent=_field_or_unset(fields, "automation_timer_persistent"),
        logrotate_service_name=_field_or_unset(fields, "logrotate_service_name"),
        logrotate_timer_name=_field_or_unset(fields, "logrotate_timer_name"),
        logrotate_timer_on_calendar=_field_or_unset(fields, "logrotate_timer_on_calendar"),
        logrotate_timer_persistent=_field_or_unset(fields, "logrotate_timer_persistent"),
        logrotate_config_path=_field_or_unset(fields, "logrotate_config_path"),
        logrotate_retention_days=_field_or_unset(fields, "logrotate_retention_days"),
        automation_script_path=_field_or_unset(fields, "automation_script_path"),
        nginx_example_path=_field_or_unset(fields, "nginx_example_path"),
        nginx_server_name=_field_or_unset(fields, "nginx_server_name"),
        nginx_protocol=_field_or_unset(fields, "nginx_protocol"),
    )


def _field_or_unset(fields: dict[str, object], name: str) -> object:
    value = fields.get(name, UNSET)
    return UNSET if value is None else value
