from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlunparse

from .errors import ValidationIssue
from .redaction import redact_mapping

SUPPORTED_TRANSPORTS = ("https", "http", "file", "rsync")
VALID_LOG_FORMATS = ("text", "json")
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
VALID_LOG_DESTINATIONS = ("stderr", "stdout", "file")
VALID_NGINX_PROTOCOLS = ("http", "https", "both")
DEFAULT_REDACT_FIELDS = (
    "password",
    "token",
    "secret",
    "passphrase",
    "authorization",
    "proxy",
)
DEFAULT_AUTOMATION_TIMER_FREQUENCY = "daily"
DEFAULT_AUTOMATION_TIMER_TIME = "03:00:00"
DEFAULT_AUTOMATION_TIMER_ON_CALENDAR = "*-*-* 03:00:00"
DEFAULT_LOGROTATE_TIMER_ON_CALENDAR = "daily"
DEFAULT_LOGROTATE_RETENTION_DAYS = 14
DEFAULT_BACKUP_RETENTION_COUNT = 3
_TIMER_TIME_PATTERN = re.compile(
    r"^(?P<hour>\d{2}):(?P<minute>\d{2})(?::(?P<second>\d{2}))?$"
)


@dataclass(frozen=True)
class PathSettings:
    data_root: Path
    database_path: Path
    pool_path: Path
    publish_path: Path
    log_path: Path
    temp_path: Path
    backup_path: Path

    @property
    def dispatcher_status_dir(self) -> Path:
        return self.temp_path / "dispatcher-status"


@dataclass(frozen=True)
class BackupSettings:
    retention_count: int = DEFAULT_BACKUP_RETENTION_COUNT


@dataclass(frozen=True)
class NetworkSettings:
    connect_timeout: int = 10
    read_timeout: int = 300
    retry_count: int = 3
    artifact_integrity_retry_count: int = 0
    backoff_seconds: int = 2
    parallelism: int = 4
    verify_tls: bool = True
    proxy_url: str | None = None
    user_agent: str = "amp/0.1.0"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LoggingSettings:
    level: str = "INFO"
    format: str = "text"
    destination: str = "stderr"
    file_path: Path | None = None
    redact_fields: tuple[str, ...] = DEFAULT_REDACT_FIELDS
    correlation_ids: bool = True
    per_step_verbosity: bool = True


@dataclass(frozen=True)
class IntegritySettings:
    checksum_enforcement: bool = True
    wal_mode: bool = True
    foreign_keys: bool = True
    busy_timeout_ms: int = 5000
    lock_ttl_seconds: int = 600
    recovery_policy: str = "manual"


@dataclass(frozen=True)
class SigningSettings:
    enabled: bool = False
    key_id: str | None = None
    gpg_binary: str = "gpg"
    home_dir: Path | None = None


@dataclass(frozen=True)
class EmailAlertSettings:
    enabled: bool = False
    host: str | None = None
    port: int = 587
    from_address: str | None = None
    to_addresses: tuple[str, ...] = field(default_factory=tuple)
    username: str | None = None
    password: str | None = None
    starttls: bool = True
    subject: str = "AMP error report"


@dataclass(frozen=True)
class AlertSettings:
    email: EmailAlertSettings = field(default_factory=EmailAlertSettings)


@dataclass(frozen=True)
class ApiSettings:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8081


@dataclass(frozen=True)
class DeploymentSettings:
    user_systemd_dir: Path
    api_service_name: str = "amp-api.service"
    automation_service_name: str = "amp-automation.service"
    automation_timer_name: str = "amp-automation.timer"
    automation_timer_frequency: str | None = DEFAULT_AUTOMATION_TIMER_FREQUENCY
    automation_timer_time: str | None = DEFAULT_AUTOMATION_TIMER_TIME
    automation_timer_on_calendar: str = DEFAULT_AUTOMATION_TIMER_ON_CALENDAR
    automation_timer_persistent: bool = True
    logrotate_service_name: str = "amp-logrotate.service"
    logrotate_timer_name: str = "amp-logrotate.timer"
    logrotate_timer_on_calendar: str = DEFAULT_LOGROTATE_TIMER_ON_CALENDAR
    logrotate_timer_persistent: bool = True
    logrotate_config_path: Path = Path("./amp-logrotate.conf")
    logrotate_retention_days: int = DEFAULT_LOGROTATE_RETENTION_DAYS
    automation_script_path: Path = Path("./amp-automation.sh")
    nginx_example_path: Path = Path("./amp-nginx.conf")
    nginx_server_name: str = "repo.example.com"
    nginx_protocol: str = "https"

    @property
    def api_service_unit_path(self) -> Path:
        return self.user_systemd_dir / self.api_service_name

    @property
    def automation_service_unit_path(self) -> Path:
        return self.user_systemd_dir / self.automation_service_name

    @property
    def automation_timer_unit_path(self) -> Path:
        return self.user_systemd_dir / self.automation_timer_name

    @property
    def logrotate_service_unit_path(self) -> Path:
        return self.user_systemd_dir / self.logrotate_service_name

    @property
    def logrotate_timer_unit_path(self) -> Path:
        return self.user_systemd_dir / self.logrotate_timer_name


@dataclass(frozen=True)
class MirrorSourceSettings:
    url: str


def build_mirror_sources(
    source_urls: Iterable[str],
) -> tuple[MirrorSourceSettings, ...]:
    return tuple(MirrorSourceSettings(url=url) for url in source_urls)


def mirror_sources_payload(
    sources: tuple[MirrorSourceSettings, ...],
) -> list[dict[str, str]]:
    return [{"url": source.url} for source in sources]


@dataclass(frozen=True)
class MirrorSettings:
    sources: tuple[MirrorSourceSettings, ...]
    suite: str
    components: tuple[str, ...]
    architectures: tuple[str, ...]
    parent_name: str | None = None
    channel_name: str | None = None
    security_url: str | None = None
    leader_url: str | None = None
    verify_signatures: bool = True
    trusted_keyring: Path | None = None
    gpgv_binary: str = "gpgv"
    include_sources: bool = False
    transport: str = "https"
    connect_timeout: int | None = None
    read_timeout: int | None = None
    retry_count: int | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def source_urls(self) -> tuple[str, ...]:
        return tuple(source.url for source in self.sources)

    @property
    def url(self) -> str:
        return self.sources[0].url if self.sources else ""

    @property
    def fallback_urls(self) -> tuple[str, ...]:
        return self.source_urls[1:]


@dataclass(frozen=True)
class AppConfig:
    version: int
    paths: PathSettings
    backup: BackupSettings
    network: NetworkSettings
    logging: LoggingSettings
    integrity: IntegritySettings
    signing: SigningSettings
    alerts: AlertSettings
    api: ApiSettings
    deployment: DeploymentSettings
    mirrors: dict[str, MirrorSettings] = field(default_factory=dict)
    parse_issues: tuple[ValidationIssue, ...] = field(default_factory=tuple)


def default_config(base_path: Path) -> AppConfig:
    data_root = (base_path / "var" / "amp").resolve()
    return AppConfig(
        version=1,
        paths=PathSettings(
            data_root=data_root,
            database_path=(data_root / "state" / "amp.db").resolve(),
            pool_path=(data_root / "pool").resolve(),
            publish_path=(data_root / "publish").resolve(),
            log_path=(data_root / "logs").resolve(),
            temp_path=(data_root / "tmp").resolve(),
            backup_path=(data_root / "backups").resolve(),
        ),
        backup=BackupSettings(),
        network=NetworkSettings(),
        logging=LoggingSettings(file_path=(data_root / "logs" / "amp.log").resolve()),
        integrity=IntegritySettings(),
        signing=SigningSettings(),
        alerts=AlertSettings(),
        api=ApiSettings(),
        deployment=DeploymentSettings(
            user_systemd_dir=(Path.home() / ".config" / "systemd" / "user").resolve(),
            logrotate_config_path=(base_path / "amp-logrotate.conf").resolve(),
            automation_script_path=(base_path / "amp-automation.sh").resolve(),
            nginx_example_path=(base_path / "amp-nginx.conf").resolve(),
        ),
    )


def render_starter_config(config_path: Path) -> str:
    return """version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[backup]
retention_count = 3

[network]
connect_timeout = 10
read_timeout = 300
retry_count = 3
artifact_integrity_retry_count = 0
backoff_seconds = 2
parallelism = 4
verify_tls = true
user_agent = "amp/0.1.0"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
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

[signing]
enabled = false
key_id = ""
gpg_binary = "gpg"
# home_dir = "/path/to/gnupg"

[api]
enabled = false
host = "127.0.0.1"
port = 8081

[deployment]
user_systemd_dir = "~/.config/systemd/user"
api_service_name = "amp-api.service"
automation_service_name = "amp-automation.service"
automation_timer_name = "amp-automation.timer"
automation_timer_frequency = "daily"
automation_timer_time = "03:00:00"
# automation_timer_on_calendar = "*-*-* *:15:00"
automation_timer_persistent = true
logrotate_service_name = "amp-logrotate.service"
logrotate_timer_name = "amp-logrotate.timer"
logrotate_timer_on_calendar = "daily"
logrotate_timer_persistent = true
logrotate_config_path = "./amp-logrotate.conf"
logrotate_retention_days = 14
automation_script_path = "./amp-automation.sh"
nginx_example_path = "./amp-nginx.conf"
nginx_server_name = "repo.example.com"
nginx_protocol = "https"

# Optional email alerts on command failures:
# [alerts.email]
# enabled = true
# host = "smtp.example.com"
# port = 587
# from_address = "amp@example.com"
# to_addresses = ["ops@example.com"]
# username = "amp@example.com"
# password = "app-password"
# starttls = true
# subject = "AMP error report"
#
# Example mirror definition:
# [mirrors.debian]
# suite = "bookworm"
# components = ["main"]
# architectures = ["amd64"]
# security_url = "rsync://security.example.org/debian-security"
# leader_url = "rsync://mirror.example.org/debian"
# verify_signatures = false
# trusted_keyring = "/path/to/mirror-archive-keyring.gpg"
# include_sources = false
# transport = "rsync"
# [[mirrors.debian.sources]]
# url = "rsync://mirror.example.org/debian"
# [[mirrors.debian.sources]]
# url = "rsync://backup.example.org/debian"
"""


def load_config(config_path: Path) -> AppConfig:
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    return parse_config(data, config_path.parent)


def parse_config(data: dict[str, Any], base_path: Path) -> AppConfig:
    defaults = default_config(base_path)
    paths_raw = _mapping(data.get("paths"))
    backup_raw = data.get("backup", {})
    backup = defaults.backup
    backup_parse_issues: list[ValidationIssue] = []
    if not isinstance(backup_raw, dict):
        backup_parse_issues.append(ValidationIssue("backup", "must be a table"))
    elif "retention_count" in backup_raw:
        retention_count = backup_raw["retention_count"]
        if type(retention_count) is int:
            backup = BackupSettings(retention_count=retention_count)
        else:
            backup_parse_issues.append(
                ValidationIssue("backup.retention_count", "must be a non-negative integer")
            )
    network_raw = _mapping(data.get("network"))
    logging_raw = _mapping(data.get("logging"))
    integrity_raw = _mapping(data.get("integrity"))
    signing_raw = _mapping(data.get("signing"))
    alerts_raw = _mapping(data.get("alerts"))
    email_alert_raw = _mapping(alerts_raw.get("email"))
    api_raw = _mapping(data.get("api"))
    deployment_raw = _mapping(data.get("deployment"))
    (
        deployment_timer_frequency,
        deployment_timer_time,
        deployment_timer_on_calendar,
    ) = _parse_deployment_timer_settings(deployment_raw, defaults.deployment)

    mirrors, mirror_parse_issues = _parse_mirrors(
        data.get("mirrors"), defaults.network, base_path
    )
    config = AppConfig(
        version=int(data.get("version", defaults.version)),
        paths=PathSettings(
            data_root=_resolve_path(
                base_path, paths_raw.get("data_root", defaults.paths.data_root)
            ),
            database_path=_resolve_path(
                base_path, paths_raw.get("database_path", defaults.paths.database_path)
            ),
            pool_path=_resolve_path(
                base_path, paths_raw.get("pool_path", defaults.paths.pool_path)
            ),
            publish_path=_resolve_path(
                base_path, paths_raw.get("publish_path", defaults.paths.publish_path)
            ),
            log_path=_resolve_path(
                base_path, paths_raw.get("log_path", defaults.paths.log_path)
            ),
            temp_path=_resolve_path(
                base_path, paths_raw.get("temp_path", defaults.paths.temp_path)
            ),
            backup_path=_resolve_path(
                base_path, paths_raw.get("backup_path", defaults.paths.backup_path)
            ),
        ),
        backup=backup,
        network=NetworkSettings(
            connect_timeout=int(
                network_raw.get("connect_timeout", defaults.network.connect_timeout)
            ),
            read_timeout=int(
                network_raw.get("read_timeout", defaults.network.read_timeout)
            ),
            retry_count=int(
                network_raw.get("retry_count", defaults.network.retry_count)
            ),
            artifact_integrity_retry_count=int(
                network_raw.get(
                    "artifact_integrity_retry_count",
                    defaults.network.artifact_integrity_retry_count,
                )
            ),
            backoff_seconds=int(
                network_raw.get("backoff_seconds", defaults.network.backoff_seconds)
            ),
            parallelism=int(
                network_raw.get("parallelism", defaults.network.parallelism)
            ),
            verify_tls=bool(network_raw.get("verify_tls", defaults.network.verify_tls)),
            proxy_url=_optional_str(
                network_raw.get("proxy_url", defaults.network.proxy_url)
            ),
            user_agent=str(network_raw.get("user_agent", defaults.network.user_agent)),
            headers=_string_map(network_raw.get("headers", defaults.network.headers)),
        ),
        logging=LoggingSettings(
            level=str(logging_raw.get("level", defaults.logging.level)).upper(),
            format=str(logging_raw.get("format", defaults.logging.format)).lower(),
            destination=str(
                logging_raw.get("destination", defaults.logging.destination)
            ).lower(),
            file_path=_optional_path(
                base_path, logging_raw.get("file_path", defaults.logging.file_path)
            ),
            redact_fields=tuple(
                _string_list(
                    logging_raw.get(
                        "redact_fields", list(defaults.logging.redact_fields)
                    )
                )
            ),
            correlation_ids=bool(
                logging_raw.get("correlation_ids", defaults.logging.correlation_ids)
            ),
            per_step_verbosity=bool(
                logging_raw.get(
                    "per_step_verbosity", defaults.logging.per_step_verbosity
                )
            ),
        ),
        integrity=IntegritySettings(
            checksum_enforcement=bool(
                integrity_raw.get(
                    "checksum_enforcement", defaults.integrity.checksum_enforcement
                )
            ),
            wal_mode=bool(integrity_raw.get("wal_mode", defaults.integrity.wal_mode)),
            foreign_keys=bool(
                integrity_raw.get("foreign_keys", defaults.integrity.foreign_keys)
            ),
            busy_timeout_ms=int(
                integrity_raw.get("busy_timeout_ms", defaults.integrity.busy_timeout_ms)
            ),
            lock_ttl_seconds=int(
                integrity_raw.get(
                    "lock_ttl_seconds", defaults.integrity.lock_ttl_seconds
                )
            ),
            recovery_policy=str(
                integrity_raw.get("recovery_policy", defaults.integrity.recovery_policy)
            ),
        ),
        signing=SigningSettings(
            enabled=bool(signing_raw.get("enabled", defaults.signing.enabled)),
            key_id=_optional_str(signing_raw.get("key_id", defaults.signing.key_id)),
            gpg_binary=str(signing_raw.get("gpg_binary", defaults.signing.gpg_binary)),
            home_dir=_optional_path(
                base_path, signing_raw.get("home_dir", defaults.signing.home_dir)
            ),
        ),
        alerts=AlertSettings(
            email=EmailAlertSettings(
                enabled=bool(
                    email_alert_raw.get("enabled", defaults.alerts.email.enabled)
                ),
                host=_optional_str(
                    email_alert_raw.get("host", defaults.alerts.email.host)
                ),
                port=int(email_alert_raw.get("port", defaults.alerts.email.port)),
                from_address=_optional_str(
                    email_alert_raw.get(
                        "from_address", defaults.alerts.email.from_address
                    )
                ),
                to_addresses=tuple(
                    _string_list(
                        email_alert_raw.get(
                            "to_addresses",
                            list(defaults.alerts.email.to_addresses),
                        )
                    )
                ),
                username=_optional_str(
                    email_alert_raw.get("username", defaults.alerts.email.username)
                ),
                password=_optional_str(
                    email_alert_raw.get("password", defaults.alerts.email.password)
                ),
                starttls=bool(
                    email_alert_raw.get("starttls", defaults.alerts.email.starttls)
                ),
                subject=str(
                    email_alert_raw.get("subject", defaults.alerts.email.subject)
                ),
            )
        ),
        api=ApiSettings(
            enabled=bool(api_raw.get("enabled", defaults.api.enabled)),
            host=str(api_raw.get("host", defaults.api.host)),
            port=int(api_raw.get("port", defaults.api.port)),
        ),
        deployment=DeploymentSettings(
            user_systemd_dir=_resolve_path(
                base_path,
                deployment_raw.get(
                    "user_systemd_dir",
                    defaults.deployment.user_systemd_dir,
                ),
            ),
            api_service_name=str(
                deployment_raw.get(
                    "api_service_name",
                    defaults.deployment.api_service_name,
                )
            ),
            automation_service_name=str(
                deployment_raw.get(
                    "automation_service_name",
                    defaults.deployment.automation_service_name,
                )
            ),
            automation_timer_name=str(
                deployment_raw.get(
                    "automation_timer_name",
                    defaults.deployment.automation_timer_name,
                )
            ),
            automation_timer_frequency=deployment_timer_frequency,
            automation_timer_time=deployment_timer_time,
            automation_timer_on_calendar=deployment_timer_on_calendar,
            automation_timer_persistent=bool(
                deployment_raw.get(
                    "automation_timer_persistent",
                    defaults.deployment.automation_timer_persistent,
                )
            ),
            logrotate_service_name=str(
                deployment_raw.get(
                    "logrotate_service_name",
                    defaults.deployment.logrotate_service_name,
                )
            ),
            logrotate_timer_name=str(
                deployment_raw.get(
                    "logrotate_timer_name",
                    defaults.deployment.logrotate_timer_name,
                )
            ),
            logrotate_timer_on_calendar=str(
                deployment_raw.get(
                    "logrotate_timer_on_calendar",
                    defaults.deployment.logrotate_timer_on_calendar,
                )
            ),
            logrotate_timer_persistent=bool(
                deployment_raw.get(
                    "logrotate_timer_persistent",
                    defaults.deployment.logrotate_timer_persistent,
                )
            ),
            logrotate_config_path=_resolve_path(
                base_path,
                deployment_raw.get(
                    "logrotate_config_path",
                    defaults.deployment.logrotate_config_path,
                ),
            ),
            logrotate_retention_days=int(
                deployment_raw.get(
                    "logrotate_retention_days",
                    defaults.deployment.logrotate_retention_days,
                )
            ),
            automation_script_path=_resolve_path(
                base_path,
                deployment_raw.get(
                    "automation_script_path",
                    defaults.deployment.automation_script_path,
                ),
            ),
            nginx_example_path=_resolve_path(
                base_path,
                deployment_raw.get(
                    "nginx_example_path",
                    defaults.deployment.nginx_example_path,
                ),
            ),
            nginx_server_name=str(
                deployment_raw.get(
                    "nginx_server_name",
                    defaults.deployment.nginx_server_name,
                )
            ),
            nginx_protocol=str(
                deployment_raw.get(
                    "nginx_protocol",
                    defaults.deployment.nginx_protocol,
                )
            ).lower(),
        ),
        mirrors=mirrors,
        parse_issues=(*mirror_parse_issues, *backup_parse_issues),
    )
    return config


def validate_config(config: AppConfig) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = list(config.parse_issues)

    if config.version != 1:
        issues.append(ValidationIssue("version", "must be set to 1"))

    path_values = {
        "paths.data_root": config.paths.data_root,
        "paths.database_path": config.paths.database_path,
        "paths.pool_path": config.paths.pool_path,
        "paths.publish_path": config.paths.publish_path,
        "paths.log_path": config.paths.log_path,
        "paths.temp_path": config.paths.temp_path,
        "paths.backup_path": config.paths.backup_path,
    }
    seen_paths: dict[str, str] = {}
    for field_name, path in path_values.items():
        rendered = str(path)
        if not rendered:
            issues.append(ValidationIssue(field_name, "must not be empty"))
            continue
        if (
            field_name != "paths.database_path"
            and path == config.paths.database_path.parent
        ):
            issues.append(
                ValidationIssue(
                    field_name,
                    "must not collide with the database directory",
                )
            )
        duplicate = seen_paths.get(rendered)
        if duplicate is not None and duplicate != field_name:
            issues.append(
                ValidationIssue(field_name, f"duplicates configured path {duplicate}")
            )
        else:
            seen_paths[rendered] = field_name

    if config.paths.database_path.suffix != ".db":
        issues.append(ValidationIssue("paths.database_path", "should end with '.db'"))
    _validate_non_negative(issues, "backup.retention_count", config.backup.retention_count)
    _validate_positive(
        issues, "network.connect_timeout", config.network.connect_timeout
    )
    _validate_positive(issues, "network.read_timeout", config.network.read_timeout)
    _validate_non_negative(issues, "network.retry_count", config.network.retry_count)
    _validate_non_negative(
        issues,
        "network.artifact_integrity_retry_count",
        config.network.artifact_integrity_retry_count,
    )
    _validate_non_negative(
        issues, "network.backoff_seconds", config.network.backoff_seconds
    )
    _validate_positive(issues, "network.parallelism", config.network.parallelism)

    if not config.network.user_agent.strip():
        issues.append(ValidationIssue("network.user_agent", "must not be empty"))

    if config.logging.format not in VALID_LOG_FORMATS:
        issues.append(
            ValidationIssue(
                "logging.format",
                f"must be one of: {', '.join(VALID_LOG_FORMATS)}",
            )
        )
    if config.logging.level not in VALID_LOG_LEVELS:
        issues.append(
            ValidationIssue(
                "logging.level",
                f"must be one of: {', '.join(VALID_LOG_LEVELS)}",
            )
        )
    if config.logging.destination not in VALID_LOG_DESTINATIONS:
        issues.append(
            ValidationIssue(
                "logging.destination",
                f"must be one of: {', '.join(VALID_LOG_DESTINATIONS)}",
            )
        )
    if config.logging.destination == "file" and config.logging.file_path is None:
        issues.append(
            ValidationIssue(
                "logging.file_path",
                "must be set when logging.destination is 'file'",
            )
        )

    _validate_positive(
        issues, "integrity.busy_timeout_ms", config.integrity.busy_timeout_ms
    )
    _validate_positive(
        issues, "integrity.lock_ttl_seconds", config.integrity.lock_ttl_seconds
    )
    if not config.integrity.recovery_policy.strip():
        issues.append(ValidationIssue("integrity.recovery_policy", "must not be empty"))

    if config.signing.enabled:
        if not config.signing.key_id or not config.signing.key_id.strip():
            issues.append(
                ValidationIssue(
                    "signing.key_id", "must be set when signing.enabled is true"
                )
            )
        if not config.signing.gpg_binary.strip():
            issues.append(
                ValidationIssue(
                    "signing.gpg_binary", "must not be empty when signing is enabled"
                )
            )

    issues.extend(validate_email_alert_settings(config.alerts.email))

    if not config.api.host.strip():
        issues.append(ValidationIssue("api.host", "must not be empty"))
    if config.api.port <= 0 or config.api.port > 65535:
        issues.append(ValidationIssue("api.port", "must be between 1 and 65535"))
    if not config.deployment.nginx_server_name.strip():
        issues.append(
            ValidationIssue("deployment.nginx_server_name", "must not be empty")
        )
    if config.deployment.nginx_protocol not in VALID_NGINX_PROTOCOLS:
        issues.append(
            ValidationIssue(
                "deployment.nginx_protocol",
                f"must be one of: {', '.join(VALID_NGINX_PROTOCOLS)}",
            )
        )
    if (
        config.deployment.automation_timer_frequency is not None
        and not config.deployment.automation_timer_frequency.strip()
    ):
        issues.append(
            ValidationIssue(
                "deployment.automation_timer_frequency",
                "must not be empty",
            )
        )
    if config.deployment.automation_timer_time is not None:
        if not config.deployment.automation_timer_time.strip():
            issues.append(
                ValidationIssue(
                    "deployment.automation_timer_time",
                    "must not be empty",
                )
            )
        elif _parse_timer_time(config.deployment.automation_timer_time) is None:
            issues.append(
                ValidationIssue(
                    "deployment.automation_timer_time",
                    "must use HH:MM or HH:MM:SS with a valid 24-hour clock time",
                )
            )
    if not config.deployment.automation_timer_on_calendar.strip():
        issues.append(
            ValidationIssue(
                "deployment.automation_timer_on_calendar",
                "must not be empty",
            )
        )
    if not config.deployment.logrotate_timer_on_calendar.strip():
        issues.append(
            ValidationIssue(
                "deployment.logrotate_timer_on_calendar",
                "must not be empty",
            )
        )
    _validate_positive(
        issues,
        "deployment.logrotate_retention_days",
        config.deployment.logrotate_retention_days,
    )
    _validate_unit_name(
        issues,
        "deployment.api_service_name",
        config.deployment.api_service_name,
        suffix=".service",
    )
    _validate_unit_name(
        issues,
        "deployment.automation_service_name",
        config.deployment.automation_service_name,
        suffix=".service",
    )
    _validate_unit_name(
        issues,
        "deployment.automation_timer_name",
        config.deployment.automation_timer_name,
        suffix=".timer",
    )
    _validate_unit_name(
        issues,
        "deployment.logrotate_service_name",
        config.deployment.logrotate_service_name,
        suffix=".service",
    )
    _validate_unit_name(
        issues,
        "deployment.logrotate_timer_name",
        config.deployment.logrotate_timer_name,
        suffix=".timer",
    )

    for mirror_name, mirror in config.mirrors.items():
        prefix = f"mirrors.{mirror_name}"
        if mirror.transport not in SUPPORTED_TRANSPORTS:
            issues.append(
                ValidationIssue(
                    f"{prefix}.transport",
                    f"unsupported transport '{mirror.transport}'; supported transports: {', '.join(SUPPORTED_TRANSPORTS)}",
                )
            )
        seen_source_urls: set[str] = set()
        if not mirror.sources:
            issues.append(
                ValidationIssue(
                    f"{prefix}.sources",
                    "must contain at least one source",
                )
            )
        for index, source in enumerate(mirror.sources):
            field_path = f"{prefix}.sources[{index}].url"
            if source.url in seen_source_urls:
                issues.append(
                    ValidationIssue(
                        field_path,
                        "must not duplicate another mirror source",
                    )
                )
                continue
            seen_source_urls.add(source.url)
            _validate_mirror_source_url(
                issues,
                path=field_path,
                value=source.url,
                transport=mirror.transport,
            )
        normalized_source_references = {
            normalized_source_reference(source_url)
            for source_url in seen_source_urls
        }
        if (
            mirror.leader_url is not None
            and normalized_source_reference(mirror.leader_url)
            not in normalized_source_references
        ):
            issues.append(
                ValidationIssue(
                    f"{prefix}.leader_url",
                    "must match one of the configured mirror source urls",
                )
            )
        if mirror.security_url is not None:
            if mirror.security_url in seen_source_urls:
                issues.append(
                    ValidationIssue(
                        f"{prefix}.security_url",
                        "must not duplicate a mirror source",
                    )
                )
            else:
                seen_source_urls.add(mirror.security_url)
                _validate_mirror_source_url(
                    issues,
                    path=f"{prefix}.security_url",
                    value=mirror.security_url,
                    transport=mirror.transport,
                )

        if not mirror.suite.strip():
            issues.append(ValidationIssue(f"{prefix}.suite", "must not be empty"))
        if not mirror.components:
            issues.append(
                ValidationIssue(
                    f"{prefix}.components", "must contain at least one component"
                )
            )
        if not mirror.architectures:
            issues.append(
                ValidationIssue(
                    f"{prefix}.architectures",
                    "must contain at least one architecture",
                )
            )

        if mirror.connect_timeout is not None:
            _validate_positive(
                issues, f"{prefix}.connect_timeout", mirror.connect_timeout
            )
        if mirror.read_timeout is not None:
            _validate_positive(issues, f"{prefix}.read_timeout", mirror.read_timeout)
        if mirror.retry_count is not None:
            _validate_non_negative(issues, f"{prefix}.retry_count", mirror.retry_count)
        if mirror.verify_signatures and mirror.trusted_keyring is None:
            issues.append(
                ValidationIssue(
                    f"{prefix}.trusted_keyring",
                    "must be set when verify_signatures is true",
                )
            )
        if mirror.verify_signatures and not mirror.gpgv_binary.strip():
            issues.append(
                ValidationIssue(
                    f"{prefix}.gpgv_binary",
                    "must not be empty when verify_signatures is true",
                )
            )

    return issues


def validate_email_alert_settings(
    settings: EmailAlertSettings,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if settings.port <= 0 or settings.port > 65535:
        issues.append(
            ValidationIssue("alerts.email.port", "must be between 1 and 65535")
        )
    if not settings.subject.strip():
        issues.append(ValidationIssue("alerts.email.subject", "must not be empty"))
    for index, address in enumerate(settings.to_addresses):
        if not address.strip():
            issues.append(
                ValidationIssue(
                    f"alerts.email.to_addresses[{index}]",
                    "must not be empty",
                )
            )
    if not settings.enabled:
        return issues
    if not settings.host or not settings.host.strip():
        issues.append(
            ValidationIssue(
                "alerts.email.host", "must be set when email alerts are enabled"
            )
        )
    if not settings.from_address or not settings.from_address.strip():
        issues.append(
            ValidationIssue(
                "alerts.email.from_address",
                "must be set when email alerts are enabled",
            )
        )
    if not settings.to_addresses:
        issues.append(
            ValidationIssue(
                "alerts.email.to_addresses",
                "must contain at least one recipient when email alerts are enabled",
            )
        )
    return issues


def ensure_runtime_paths(config: AppConfig) -> list[Path]:
    targets = [
        config.paths.data_root,
        config.paths.database_path.parent,
        config.paths.pool_path,
        config.paths.publish_path,
        config.paths.log_path,
        config.paths.temp_path,
        config.paths.backup_path,
    ]
    if config.logging.file_path is not None:
        targets.append(config.logging.file_path.parent)

    created: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        if target in seen:
            continue
        seen.add(target)
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created.append(target)
    return created


def config_to_dict(config: AppConfig, *, redact: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": config.version,
        "paths": {
            "data_root": str(config.paths.data_root),
            "database_path": str(config.paths.database_path),
            "pool_path": str(config.paths.pool_path),
            "publish_path": str(config.paths.publish_path),
            "log_path": str(config.paths.log_path),
            "temp_path": str(config.paths.temp_path),
            "backup_path": str(config.paths.backup_path),
        },
        "backup": {"retention_count": config.backup.retention_count},
        "network": {
            "connect_timeout": config.network.connect_timeout,
            "read_timeout": config.network.read_timeout,
            "retry_count": config.network.retry_count,
            "artifact_integrity_retry_count": config.network.artifact_integrity_retry_count,
            "backoff_seconds": config.network.backoff_seconds,
            "parallelism": config.network.parallelism,
            "verify_tls": config.network.verify_tls,
            "proxy_url": config.network.proxy_url,
            "user_agent": config.network.user_agent,
            "headers": dict(config.network.headers),
        },
        "logging": {
            "level": config.logging.level,
            "format": config.logging.format,
            "destination": config.logging.destination,
            "file_path": str(config.logging.file_path)
            if config.logging.file_path
            else None,
            "redact_fields": list(config.logging.redact_fields),
            "correlation_ids": config.logging.correlation_ids,
            "per_step_verbosity": config.logging.per_step_verbosity,
        },
        "integrity": {
            "checksum_enforcement": config.integrity.checksum_enforcement,
            "wal_mode": config.integrity.wal_mode,
            "foreign_keys": config.integrity.foreign_keys,
            "busy_timeout_ms": config.integrity.busy_timeout_ms,
            "lock_ttl_seconds": config.integrity.lock_ttl_seconds,
            "recovery_policy": config.integrity.recovery_policy,
        },
        "signing": {
            "enabled": config.signing.enabled,
            "key_id": config.signing.key_id,
            "gpg_binary": config.signing.gpg_binary,
            "home_dir": str(config.signing.home_dir)
            if config.signing.home_dir
            else None,
        },
        "alerts": {
            "email": {
                "enabled": config.alerts.email.enabled,
                "host": config.alerts.email.host,
                "port": config.alerts.email.port,
                "from_address": config.alerts.email.from_address,
                "to_addresses": list(config.alerts.email.to_addresses),
                "username": config.alerts.email.username,
                "password": config.alerts.email.password,
                "starttls": config.alerts.email.starttls,
                "subject": config.alerts.email.subject,
            }
        },
        "api": {
            "enabled": config.api.enabled,
            "host": config.api.host,
            "port": config.api.port,
        },
        "deployment": {
            "user_systemd_dir": str(config.deployment.user_systemd_dir),
            "api_service_name": config.deployment.api_service_name,
            "api_service_unit_path": str(config.deployment.api_service_unit_path),
            "automation_service_name": config.deployment.automation_service_name,
            "automation_service_unit_path": str(
                config.deployment.automation_service_unit_path
            ),
            "automation_timer_name": config.deployment.automation_timer_name,
            "automation_timer_unit_path": str(
                config.deployment.automation_timer_unit_path
            ),
            "automation_timer_frequency": config.deployment.automation_timer_frequency,
            "automation_timer_time": config.deployment.automation_timer_time,
            "automation_timer_on_calendar": config.deployment.automation_timer_on_calendar,
            "automation_timer_persistent": config.deployment.automation_timer_persistent,
            "logrotate_service_name": config.deployment.logrotate_service_name,
            "logrotate_service_unit_path": str(
                config.deployment.logrotate_service_unit_path
            ),
            "logrotate_timer_name": config.deployment.logrotate_timer_name,
            "logrotate_timer_unit_path": str(
                config.deployment.logrotate_timer_unit_path
            ),
            "logrotate_timer_on_calendar": config.deployment.logrotate_timer_on_calendar,
            "logrotate_timer_persistent": config.deployment.logrotate_timer_persistent,
            "logrotate_config_path": str(config.deployment.logrotate_config_path),
            "logrotate_retention_days": config.deployment.logrotate_retention_days,
            "automation_script_path": str(config.deployment.automation_script_path),
            "nginx_example_path": str(config.deployment.nginx_example_path),
            "nginx_server_name": config.deployment.nginx_server_name,
            "nginx_protocol": config.deployment.nginx_protocol,
        },
        "mirrors": {
            name: {
                "sources": mirror_sources_payload(mirror.sources),
                "suite": mirror.suite,
                "components": list(mirror.components),
                "architectures": list(mirror.architectures),
                "security_url": mirror.security_url,
                "leader_url": mirror.leader_url,
                "verify_signatures": mirror.verify_signatures,
                "trusted_keyring": str(mirror.trusted_keyring)
                if mirror.trusted_keyring
                else None,
                "gpgv_binary": mirror.gpgv_binary,
                "include_sources": mirror.include_sources,
                "transport": mirror.transport,
                "connect_timeout": mirror.connect_timeout,
                "read_timeout": mirror.read_timeout,
                "retry_count": mirror.retry_count,
                "headers": dict(mirror.headers),
            }
            for name, mirror in sorted(config.mirrors.items())
        },
    }
    if not redact:
        return payload
    redacted = redact_mapping(payload, config.logging.redact_fields)
    if not isinstance(redacted, dict):
        raise TypeError("redacted configuration payload must remain a mapping")
    return redacted


def normalized_mirror_name(entry_name: str, suite: str, *, suite_is_list: bool) -> str:
    return f"{entry_name}-{suite}" if suite_is_list else entry_name


def _parse_deployment_timer_settings(
    deployment_raw: dict[str, Any],
    defaults: DeploymentSettings,
) -> tuple[str | None, str | None, str]:
    raw_frequency = deployment_raw.get("automation_timer_frequency")
    raw_time = deployment_raw.get("automation_timer_time")
    raw_on_calendar = deployment_raw.get("automation_timer_on_calendar")

    frequency = (
        str(raw_frequency).strip()
        if raw_frequency is not None
        else defaults.automation_timer_frequency
    )
    time = (
        _normalize_timer_time(str(raw_time))
        if raw_time is not None
        else defaults.automation_timer_time
    )
    on_calendar = str(raw_on_calendar).strip() if raw_on_calendar is not None else None

    if on_calendar is None:
        if frequency is None or time is None:
            return None, None, defaults.automation_timer_on_calendar
        return frequency, time, _compose_automation_timer_on_calendar(frequency, time)

    if frequency is not None and time is not None:
        composed = _compose_automation_timer_on_calendar(frequency, time)
        if composed == on_calendar:
            return frequency, time, on_calendar

    inferred_frequency, inferred_time = _infer_deployment_timer_settings(on_calendar)
    if inferred_frequency is not None and inferred_time is not None:
        return inferred_frequency, inferred_time, on_calendar
    return frequency, time, on_calendar


def _compose_automation_timer_on_calendar(frequency: str, time_value: str) -> str:
    schedule_frequency = frequency.strip()
    normalized_time = _normalize_timer_time(time_value)
    parsed_time = _parse_timer_time(normalized_time)

    if schedule_frequency == "hourly":
        if parsed_time is None:
            return f"{schedule_frequency} {normalized_time}".strip()
        _, minute, second = parsed_time
        return f"*-*-* *:{minute:02d}:{second:02d}"
    if schedule_frequency == "daily":
        return f"*-*-* {normalized_time}".strip()
    if schedule_frequency == "weekly":
        return f"Mon *-*-* {normalized_time}".strip()
    if schedule_frequency == "monthly":
        return f"*-*-01 {normalized_time}".strip()
    if schedule_frequency in {"yearly", "annually", "annual"}:
        return f"*-01-01 {normalized_time}".strip()
    return f"{schedule_frequency} {normalized_time}".strip()


def _infer_deployment_timer_settings(on_calendar: str) -> tuple[str | None, str | None]:
    value = on_calendar.strip()
    if value == "hourly":
        return "hourly", "00:00:00"
    if value == "daily":
        return "daily", "00:00:00"

    hourly_match = re.fullmatch(r"\*-\*-\* \*:(\d{2}):(\d{2})", value)
    if hourly_match is not None:
        return "hourly", f"00:{hourly_match.group(1)}:{hourly_match.group(2)}"

    daily_match = re.fullmatch(r"\*-\*-\* (?P<time>\d{2}:\d{2}(?::\d{2})?)", value)
    if daily_match is not None:
        return "daily", _normalize_timer_time(daily_match.group("time"))

    weekly_match = re.fullmatch(r"Mon \*-\*-\* (?P<time>\d{2}:\d{2}(?::\d{2})?)", value)
    if weekly_match is not None:
        return "weekly", _normalize_timer_time(weekly_match.group("time"))

    monthly_match = re.fullmatch(r"\*-\*-01 (?P<time>\d{2}:\d{2}(?::\d{2})?)", value)
    if monthly_match is not None:
        return "monthly", _normalize_timer_time(monthly_match.group("time"))

    yearly_match = re.fullmatch(r"\*-01-01 (?P<time>\d{2}:\d{2}(?::\d{2})?)", value)
    if yearly_match is not None:
        return "yearly", _normalize_timer_time(yearly_match.group("time"))

    generic_match = re.fullmatch(
        r"(?P<frequency>.+) (?P<time>\d{2}:\d{2}(?::\d{2})?)",
        value,
    )
    if generic_match is None:
        return None, None

    generic_frequency = generic_match.group("frequency")
    if generic_frequency.endswith(" *-*-*"):
        generic_frequency = generic_frequency[: -len(" *-*-*")]
    return generic_frequency, _normalize_timer_time(generic_match.group("time"))


def _parse_timer_time(value: str) -> tuple[int, int, int] | None:
    match = _TIMER_TIME_PATTERN.fullmatch(value.strip())
    if match is None:
        return None

    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    second = int(match.group("second") or "0")
    if hour > 23 or minute > 59 or second > 59:
        return None
    return hour, minute, second


def _normalize_timer_time(value: str) -> str:
    parsed = _parse_timer_time(value)
    if parsed is None:
        return value.strip()
    hour, minute, second = parsed
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def _parse_mirrors(
    raw_mirrors: Any, defaults: NetworkSettings, base_path: Path
) -> tuple[dict[str, MirrorSettings], list[ValidationIssue]]:
    mirror_map = _mapping(raw_mirrors)
    parsed: dict[str, MirrorSettings] = {}
    issues: list[ValidationIssue] = []
    for name, raw_value in mirror_map.items():
        mirror_name = str(name)
        raw = _mapping(raw_value)
        raw_channels = raw.get("channels")
        if raw_channels is not None:
            if raw.get("security_url") not in (None, ""):
                issues.append(
                    ValidationIssue(
                        f"mirrors.{mirror_name}.security_url",
                        "cannot be combined with channelized mirror config; define a dedicated 'security' channel instead",
                    )
                )
            channels, channel_issues = _parse_channel_entries(
                mirror_name=mirror_name,
                raw=raw,
                raw_channels=raw_channels,
                defaults=defaults,
                base_path=base_path,
            )
            issues.extend(channel_issues)
            for normalized_name, mirror_settings, path in channels:
                if normalized_name in parsed:
                    issues.append(
                        ValidationIssue(
                            path,
                            f"normalizes to duplicate mirror name '{normalized_name}'",
                        )
                    )
                    continue
                parsed[normalized_name] = mirror_settings
            continue

        direct_mirrors, direct_issues = _parse_direct_mirror_entry(
            mirror_name=mirror_name,
            raw=raw,
            defaults=defaults,
            base_path=base_path,
        )
        issues.extend(direct_issues)
        for normalized_name, mirror_settings, path in direct_mirrors:
            if normalized_name in parsed:
                issues.append(
                    ValidationIssue(
                        path,
                        f"normalizes to duplicate mirror name '{normalized_name}'",
                    )
                )
                continue
            parsed[normalized_name] = mirror_settings
    return parsed, issues


def _parse_direct_mirror_entry(
    *,
    mirror_name: str,
    raw: dict[str, Any],
    defaults: NetworkSettings,
    base_path: Path,
) -> tuple[list[tuple[str, MirrorSettings, str]], list[ValidationIssue]]:
    sources, source_issues = _parse_mirror_sources(raw, prefix=f"mirrors.{mirror_name}")
    source_url = sources[0].url if sources else ""
    transport = str(
        raw.get("transport", urlparse(source_url).scheme or "https")
    ).lower()
    suite_entries, suite_is_list, suite_issues = _parse_suite_entries(
        raw.get("suite", ""),
        prefix=f"mirrors.{mirror_name}",
    )
    entries = [
        (
            normalized_mirror_name(mirror_name, suite, suite_is_list=suite_is_list),
            _build_mirror_settings(
                raw=raw,
                sources=sources,
                suite=suite,
                transport=transport,
                defaults=defaults,
                base_path=base_path,
                parent_name=mirror_name,
                channel_name=None,
            ),
            suite_path,
        )
        for suite, suite_path in suite_entries
    ]
    return entries, [*source_issues, *suite_issues]


def _parse_channel_entries(
    *,
    mirror_name: str,
    raw: dict[str, Any],
    raw_channels: Any,
    defaults: NetworkSettings,
    base_path: Path,
) -> tuple[list[tuple[str, MirrorSettings, str]], list[ValidationIssue]]:
    issues: list[ValidationIssue] = []
    entries: list[tuple[str, MirrorSettings, str]] = []
    if not isinstance(raw_channels, (list, tuple)):
        return [], [
            ValidationIssue(
                f"mirrors.{mirror_name}.channels", "must be an array of channel tables"
            )
        ]
    if not raw_channels:
        return [], [
            ValidationIssue(
                f"mirrors.{mirror_name}.channels", "must contain at least one channel"
            )
        ]

    seen_channel_names: set[str] = set()
    for index, raw_channel in enumerate(raw_channels):
        channel = _mapping(raw_channel)
        prefix = f"mirrors.{mirror_name}.channels[{index}]"
        channel_name = str(channel.get("name", "")).strip()
        if not channel_name:
            issues.append(ValidationIssue(f"{prefix}.name", "must not be empty"))
            continue
        if channel_name in seen_channel_names:
            issues.append(
                ValidationIssue(
                    f"{prefix}.name", f"duplicates channel name '{channel_name}'"
                )
            )
            continue
        seen_channel_names.add(channel_name)
        channel_defines_sources = "sources" in channel
        channel_defines_legacy_sources = "url" in channel or "fallback_urls" in channel
        channel_defines_leader_url = "leader_url" in channel
        effective_raw = {
            key: value for key, value in raw.items() if key != "channels"
        } | channel
        if channel_defines_sources:
            effective_raw.pop("url", None)
            effective_raw.pop("fallback_urls", None)
        elif channel_defines_legacy_sources:
            effective_raw.pop("sources", None)
        sources, source_issues = _parse_mirror_sources(effective_raw, prefix=prefix)
        issues.extend(source_issues)
        if channel_defines_sources and not channel_defines_leader_url:
            inherited_leader_url = _optional_str(raw.get("leader_url"))
            normalized_source_references = {
                normalized_source_reference(source.url) for source in sources
            }
            if (
                inherited_leader_url is not None
                and normalized_source_reference(inherited_leader_url)
                not in normalized_source_references
            ):
                effective_raw["leader_url"] = ""
        source_url = sources[0].url if sources else ""
        transport = str(
            effective_raw.get("transport", urlparse(source_url).scheme or "https")
        ).lower()
        suite_entries, suite_is_list, suite_issues = _parse_suite_entries(
            effective_raw.get("suite", ""),
            prefix=prefix,
        )
        issues.extend(suite_issues)
        base_entry_name = f"{mirror_name}-{channel_name}"
        for suite, suite_path in suite_entries:
            entries.append(
                (
                    normalized_mirror_name(
                        base_entry_name, suite, suite_is_list=suite_is_list
                    ),
                    _build_mirror_settings(
                        raw=effective_raw,
                        sources=sources,
                        suite=suite,
                        transport=transport,
                        defaults=defaults,
                        base_path=base_path,
                        parent_name=mirror_name,
                        channel_name=channel_name,
                    ),
                    suite_path,
                )
            )
    return entries, issues


def _build_mirror_settings(
    *,
    raw: dict[str, Any],
    sources: tuple[MirrorSourceSettings, ...],
    suite: str,
    transport: str,
    defaults: NetworkSettings,
    base_path: Path,
    parent_name: str | None,
    channel_name: str | None,
) -> MirrorSettings:
    return MirrorSettings(
        sources=sources,
        suite=suite,
        components=tuple(_string_list(raw.get("components", ()))),
        architectures=tuple(_string_list(raw.get("architectures", ()))),
        parent_name=parent_name,
        channel_name=channel_name,
        security_url=_optional_str(raw.get("security_url")),
        leader_url=_optional_str(raw.get("leader_url")),
        verify_signatures=bool(raw.get("verify_signatures", True)),
        trusted_keyring=_optional_path(base_path, raw.get("trusted_keyring")),
        gpgv_binary=str(raw.get("gpgv_binary", "gpgv")),
        include_sources=bool(raw.get("include_sources", False)),
        transport=transport,
        connect_timeout=_optional_int(raw.get("connect_timeout")),
        read_timeout=_optional_int(raw.get("read_timeout")),
        retry_count=_optional_int(raw.get("retry_count")),
        headers=_string_map(raw.get("headers", defaults.headers)),
    )


def _parse_suite_entries(
    raw_suite: Any,
    *,
    prefix: str,
) -> tuple[list[tuple[str, str]], bool, list[ValidationIssue]]:
    issues: list[ValidationIssue] = []
    if isinstance(raw_suite, (list, tuple)):
        if not raw_suite:
            issues.append(
                ValidationIssue(f"{prefix}.suite", "must contain at least one suite")
            )
            return [], True, issues
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for index, raw_value in enumerate(raw_suite):
            path = f"{prefix}.suite[{index}]"
            suite = str(raw_value).strip()
            if not suite:
                issues.append(ValidationIssue(path, "must not be empty"))
                continue
            if suite in seen:
                issues.append(
                    ValidationIssue(
                        path,
                        f"duplicates suite '{suite}' within the same mirror entry",
                    )
                )
                continue
            seen.add(suite)
            entries.append((suite, path))
        return entries, True, issues
    return [(str(raw_suite).strip(), f"{prefix}.suite")], False, issues


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _resolve_path(base_path: Path, raw: str | Path) -> Path:
    path = raw if isinstance(raw, Path) else Path(str(raw))
    path = path.expanduser()
    return path if path.is_absolute() else (base_path / path).resolve()


def _optional_path(base_path: Path, raw: Any) -> Path | None:
    if raw in (None, ""):
        return None
    return _resolve_path(base_path, str(raw))


def _optional_str(raw: Any) -> str | None:
    if raw in (None, ""):
        return None
    return str(raw)


def _optional_int(raw: Any) -> int | None:
    if raw in (None, ""):
        return None
    return int(raw)


def _string_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items()}


def _string_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    if raw in (None, ""):
        return []
    return [str(raw)]


def _parse_mirror_sources(
    raw: dict[str, Any], *, prefix: str
) -> tuple[tuple[MirrorSourceSettings, ...], list[ValidationIssue]]:
    issues: list[ValidationIssue] = []
    raw_sources = raw.get("sources")
    if "url" in raw or "fallback_urls" in raw:
        issues.append(
            ValidationIssue(
                f"{prefix}.sources",
                "must be declared with [[...sources]] entries; url and fallback_urls are not supported",
            )
        )
    if raw_sources is None:
        return (), issues
    if not isinstance(raw_sources, (list, tuple)):
        issues.append(
            ValidationIssue(
                f"{prefix}.sources",
                "must be an array of source tables",
            )
        )
        return (), issues
    sources: list[MirrorSourceSettings] = []
    for index, raw_source in enumerate(raw_sources):
        if not isinstance(raw_source, dict):
            issues.append(
                ValidationIssue(
                    f"{prefix}.sources[{index}]",
                    "must be a table with a url field",
                )
            )
            sources.append(MirrorSourceSettings(url=""))
            continue
        sources.append(MirrorSourceSettings(url=str(raw_source.get("url", ""))))
    return tuple(sources), issues


def normalized_source_reference(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https", "rsync"} and parsed.netloc:
        normalized_path = parsed.path.rstrip("/")
        return urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                normalized_path,
                parsed.params,
                parsed.query,
                "",
            )
        )
    if parsed.scheme == "file":
        return _normalize_local_source_reference(unquote(parsed.path))
    return _normalize_local_source_reference(value)


def _normalize_local_source_reference(value: str) -> str:
    normalized = value.rstrip("/")
    if normalized:
        return normalized
    if value.startswith("/"):
        return "/"
    return value


def _is_valid_rsync_source(raw: str) -> bool:
    value = raw.strip()
    if not value:
        return False
    if value.startswith("rsync://"):
        parsed = urlparse(value)
        return bool(parsed.netloc and parsed.path)
    if "://" in value:
        return False
    if "::" in value:
        left, right = value.split("::", 1)
        return bool(left.strip() and right.strip())
    parsed = urlparse(value)
    if parsed.scheme == "":
        return True
    return _looks_like_rsync_remote_shell(value)


def _looks_like_rsync_remote_shell(value: str) -> bool:
    if value.startswith(("/", "./", "../", "~")):
        return False
    host, separator, path = value.partition(":")
    return bool(separator and host and path)


def _validate_mirror_source_url(
    issues: list[ValidationIssue], *, path: str, value: str, transport: str
) -> None:
    if not value.strip():
        issues.append(ValidationIssue(path, "must not be empty"))
        return
    parsed = urlparse(value)
    if transport in {"http", "https"}:
        if parsed.scheme != transport or not parsed.netloc:
            issues.append(ValidationIssue(path, f"must be a valid {transport} URL"))
        return
    if transport == "file":
        if parsed.scheme not in {"", "file"}:
            issues.append(
                ValidationIssue(
                    path,
                    "must be a filesystem path or file:// URL when transport is 'file'",
                )
            )
        return
    if transport == "rsync" and not _is_valid_rsync_source(value):
        issues.append(
            ValidationIssue(
                path,
                "must be a valid rsync source (rsync:// URL, host::module path, host:path, or local path)",
            )
        )


def _validate_positive(
    issues: list[ValidationIssue], path: str, value: int | None
) -> None:
    if value is not None and value <= 0:
        issues.append(ValidationIssue(path, "must be greater than 0"))


def _validate_non_negative(
    issues: list[ValidationIssue], path: str, value: int | None
) -> None:
    if value is not None and value < 0:
        issues.append(ValidationIssue(path, "must be greater than or equal to 0"))


def _validate_unit_name(
    issues: list[ValidationIssue],
    path: str,
    value: str,
    *,
    suffix: str,
) -> None:
    stripped = value.strip()
    if not stripped:
        issues.append(ValidationIssue(path, "must not be empty"))
        return
    if "/" in stripped or "\\" in stripped:
        issues.append(ValidationIssue(path, "must be a unit file name, not a path"))
    if not stripped.endswith(suffix):
        issues.append(ValidationIssue(path, f"must end with '{suffix}'"))
