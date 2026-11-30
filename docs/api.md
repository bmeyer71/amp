# AMP API reference

AMP exposes a FastAPI service under the `/api` prefix.

## Built-in API documentation

When the service is running, these URLs are available:

1. `GET /api` — endpoint index plus documentation links
2. `GET /api/openapi.json` — OpenAPI schema
3. `GET /api/docs` — Swagger UI
4. `GET /api/redoc` — ReDoc UI

## Current endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api` | API index and documentation links |
| `GET` | `/api/version` | Service version metadata |
| `GET` | `/api/healthy` | Liveness probe |
| `GET` | `/api/ready` | Readiness probe for config + DB access |
| `GET` | `/api/config` | Redacted effective configuration |
| `GET` | `/api/deployment` | Show deployment settings, next steps, and rendered service/timer/Nginx assets |
| `PUT` | `/api/deployment` | Update deployment settings and rewrite generated assets |
| `POST` | `/api/deployment/api-service/restart` | Restart the managed API user service |
| `GET` | `/api/mirrors` | List configured mirrors and sync state |
| `GET` | `/api/mirrors/{name}` | Show one mirror or selector result |
| `GET` | `/api/repos` | List local repositories |
| `GET` | `/api/repos/{name}` | Show one local repository |
| `GET` | `/api/snapshots` | List snapshots |
| `GET` | `/api/snapshots/{name}` | Show one snapshot |
| `GET` | `/api/publications` | List publications |
| `GET` | `/api/publications/{name}` | Show one publication |
| `GET` | `/api/publications/{name}/revisions` | List publication revisions |
| `GET` | `/api/tasks` | List recorded tasks/operations |
| `GET` | `/api/tasks/{id}` | Show one task/operation |
| `GET` | `/api/tasks/{id}/events` | List task event history |

## Notes

1. The API now covers **read-only inspection**, deployment asset management, and task history.
2. Effective configuration is loaded from the **canonical DB-backed config document**, not from ad hoc TOML edits on disk.
3. `PUT /api/deployment` updates the canonical config, rewrites the generated user-systemd and Nginx assets, and records a deployment task.
4. `POST /api/deployment/api-service/restart` restarts the generated user-scoped API service with `systemctl --user`.
5. Deployment updates can set `automation_timer_frequency` plus `automation_timer_time`, or use the advanced raw `automation_timer_on_calendar` override for complex systemd schedules.
6. Deployment updates can also set `nginx_protocol` to `http`, `https`, or `both` to control which listen directives AMP renders in the Nginx example.
7. The generated API service resolves the current `amp` executable to an absolute path when it renders the unit, so it does not rely on `amp` being discoverable on the user service manager PATH.
8. The service should sit behind **Nginx or a similar reverse proxy** and should be protected with reverse-proxy auth such as `auth_basic`, an auth gateway, or another front-door control rather than being exposed directly.
9. The generated Nginx example keeps `/api/` deny-by-default until you replace the commented example block with an authenticated reverse-proxy configuration.

Inspection requests and readiness checks do not initialize, migrate, or reconcile SQLite.
Initialize AMP with `amp install` or `amp init` before starting the API, and apply upgrades with
the new CLI before restarting the service. `/api/ready` returns 503 when the effective config or
schema is not ready. A configured mirror without a stored sync record is shown as `never` synced.
