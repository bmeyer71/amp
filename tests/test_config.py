from __future__ import annotations

from pathlib import Path

import pytest

from amp.config import (
    config_to_dict,
    load_config,
    render_starter_config,
    validate_config,
)
from amp.redaction import REDACTED


@pytest.mark.parametrize("value", ["-1", "true", "1.5", '"3"'])
def test_backup_retention_rejects_invalid_counts(tmp_path: Path, value: str) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(f"[backup]\nretention_count = {value}\n", encoding="utf-8")
    issues = validate_config(load_config(config_path))
    assert any(issue.path == "backup.retention_count" for issue in issues)


def test_load_config_resolves_relative_paths(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(render_starter_config(config_path), encoding="utf-8")

    config = load_config(config_path)

    assert config.paths.data_root.is_absolute()
    assert config.paths.data_root == (tmp_path / "var" / "amp").resolve()
    assert (
        config.paths.database_path
        == (tmp_path / "var" / "amp" / "state" / "amp.db").resolve()
    )
    assert config.network.read_timeout == 300
    assert config.network.artifact_integrity_retry_count == 0


def test_network_artifact_integrity_retry_settings_are_loaded_and_rendered(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            '[network]\nconnect_timeout = 10\nread_timeout = 300\nretry_count = 3\nartifact_integrity_retry_count = 0\nbackoff_seconds = 2\nparallelism = 4\nverify_tls = true\nuser_agent = "amp/0.1.0"\n',
            '[network]\nconnect_timeout = 10\nread_timeout = 300\nretry_count = 3\nartifact_integrity_retry_count = 2\nbackoff_seconds = 5\nparallelism = 4\nverify_tls = true\nuser_agent = "amp/0.1.0"\n',
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.network.artifact_integrity_retry_count == 2
    assert config.network.backoff_seconds == 5
    assert payload["network"]["artifact_integrity_retry_count"] == 2
    assert payload["network"]["backoff_seconds"] == 5


def test_network_artifact_integrity_retry_count_must_be_non_negative(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            "artifact_integrity_retry_count = 0",
            "artifact_integrity_retry_count = -1",
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(
        issue.path == "network.artifact_integrity_retry_count" for issue in issues
    )


def test_show_output_redacts_sensitive_values(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[network.headers]
Authorization = "Bearer secret-value"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=True)

    assert payload["network"]["headers"]["Authorization"] == REDACTED


def test_email_alert_settings_are_loaded_and_redacted(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[alerts.email]
enabled = true
host = "smtp.example.com"
port = 587
from_address = "amp@example.com"
to_addresses = ["ops@example.com", "repo@example.com"]
username = "amp-alerts"
password = "smtp-secret"
starttls = true
subject = "AMP failure"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=True)

    assert config.alerts.email.enabled is True
    assert config.alerts.email.host == "smtp.example.com"
    assert config.alerts.email.to_addresses == (
        "ops@example.com",
        "repo@example.com",
    )
    assert payload["alerts"]["email"]["password"] == REDACTED
    assert payload["alerts"]["email"]["host"] == "smtp.example.com"


def test_api_settings_are_loaded_and_rendered(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            '[api]\nenabled = false\nhost = "127.0.0.1"\nport = 8081\n',
            '[api]\nenabled = true\nhost = "0.0.0.0"\nport = 9000\n',
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.api.enabled is True
    assert config.api.host == "0.0.0.0"
    assert config.api.port == 9000
    assert payload["api"] == {
        "enabled": True,
        "host": "0.0.0.0",
        "port": 9000,
    }


def test_deployment_settings_are_loaded_and_rendered(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            """[deployment]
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
""",
            """[deployment]
user_systemd_dir = "./systemd-user"
api_service_name = "custom-api.service"
automation_service_name = "custom-automation.service"
automation_timer_name = "custom-automation.timer"
automation_timer_frequency = "Mon..Fri"
automation_timer_time = "03:15"
# automation_timer_on_calendar = "*-*-* *:15:00"
automation_timer_persistent = false
logrotate_service_name = "custom-logrotate.service"
logrotate_timer_name = "custom-logrotate.timer"
logrotate_timer_on_calendar = "Mon..Fri 00:30:00"
logrotate_timer_persistent = false
logrotate_config_path = "./config/logrotate.conf"
logrotate_retention_days = 21
automation_script_path = "./scripts/automation.sh"
nginx_example_path = "./nginx/amp.conf"
nginx_server_name = "mirror.example.com"
nginx_protocol = "both"
""",
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.deployment.user_systemd_dir == (tmp_path / "systemd-user").resolve()
    assert config.deployment.api_service_name == "custom-api.service"
    assert config.deployment.automation_service_name == "custom-automation.service"
    assert config.deployment.automation_timer_name == "custom-automation.timer"
    assert config.deployment.automation_timer_frequency == "Mon..Fri"
    assert config.deployment.automation_timer_time == "03:15:00"
    assert config.deployment.automation_timer_on_calendar == "Mon..Fri 03:15:00"
    assert config.deployment.automation_timer_persistent is False
    assert config.deployment.logrotate_service_name == "custom-logrotate.service"
    assert config.deployment.logrotate_timer_name == "custom-logrotate.timer"
    assert config.deployment.logrotate_timer_on_calendar == "Mon..Fri 00:30:00"
    assert config.deployment.logrotate_timer_persistent is False
    assert (
        config.deployment.logrotate_config_path
        == (tmp_path / "config" / "logrotate.conf").resolve()
    )
    assert config.deployment.logrotate_retention_days == 21
    assert (
        config.deployment.automation_script_path
        == (tmp_path / "scripts" / "automation.sh").resolve()
    )
    assert (
        config.deployment.nginx_example_path
        == (tmp_path / "nginx" / "amp.conf").resolve()
    )
    assert config.deployment.nginx_protocol == "both"
    assert payload["deployment"]["api_service_unit_path"] == str(
        (tmp_path / "systemd-user" / "custom-api.service").resolve()
    )
    assert payload["deployment"]["nginx_server_name"] == "mirror.example.com"
    assert payload["deployment"]["automation_timer_frequency"] == "Mon..Fri"
    assert payload["deployment"]["automation_timer_time"] == "03:15:00"
    assert payload["deployment"]["logrotate_service_unit_path"] == str(
        (tmp_path / "systemd-user" / "custom-logrotate.service").resolve()
    )
    assert payload["deployment"]["logrotate_timer_unit_path"] == str(
        (tmp_path / "systemd-user" / "custom-logrotate.timer").resolve()
    )
    assert payload["deployment"]["logrotate_config_path"] == str(
        (tmp_path / "config" / "logrotate.conf").resolve()
    )
    assert payload["deployment"]["logrotate_retention_days"] == 21
    assert payload["deployment"]["nginx_protocol"] == "both"


def test_deployment_timer_on_calendar_override_is_loaded_and_rendered(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            '# automation_timer_on_calendar = "*-*-* *:15:00"\n',
            'automation_timer_on_calendar = "*-*-* *:15:00"\n',
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.deployment.automation_timer_frequency == "hourly"
    assert config.deployment.automation_timer_time == "00:15:00"
    assert config.deployment.automation_timer_on_calendar == "*-*-* *:15:00"
    assert payload["deployment"]["automation_timer_on_calendar"] == "*-*-* *:15:00"


def test_deployment_timer_time_must_be_a_valid_clock_time(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            'automation_timer_time = "03:00:00"',
            'automation_timer_time = "24:15"',
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(issue.path == "deployment.automation_timer_time" for issue in issues)


def test_nginx_protocol_must_be_supported(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            'nginx_protocol = "https"',
            'nginx_protocol = "smtp"',
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(issue.path == "deployment.nginx_protocol" for issue in issues)


def test_logrotate_retention_days_must_be_positive(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            "logrotate_retention_days = 14",
            "logrotate_retention_days = 0",
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(issue.path == "deployment.logrotate_retention_days" for issue in issues)


def test_enabled_email_alert_requires_sender_host_and_recipients(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[alerts.email]
enabled = true
host = ""
port = 587
from_address = ""
to_addresses = []
starttls = true
subject = ""
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(issue.path == "alerts.email.host" for issue in issues)
    assert any(issue.path == "alerts.email.from_address" for issue in issues)
    assert any(issue.path == "alerts.email.to_addresses" for issue in issues)
    assert any(issue.path == "alerts.email.subject" for issue in issues)


def test_signing_requires_key_when_enabled(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path).replace(
            '[signing]\nenabled = false\nkey_id = ""\ngpg_binary = "gpg"\n# home_dir = "/path/to/gnupg"\n',
            '[signing]\nenabled = true\nkey_id = ""\ngpg_binary = "gpg"\n# home_dir = "/path/to/gnupg"\n',
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(issue.path == "signing.key_id" for issue in issues)


def test_trusted_mirror_requires_keyring(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """
[mirrors.secure]
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = true
transport = "https"

[[mirrors.secure.sources]]
url = "https://deb.debian.org/debian"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(issue.path == "mirrors.secure.trusted_keyring" for issue in issues)


def test_rsync_transport_accepts_local_source(tmp_path: Path) -> None:
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.local.sources]]
url = "{repo_root}"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert not any(
        issue.path in {"mirrors.local.transport", "mirrors.local.sources"}
        for issue in issues
    )


def test_mirror_sources_are_loaded_and_rendered(tmp_path: Path) -> None:
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    fallback_root = (tmp_path / "upstream-backup").resolve()
    fallback_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.local.sources]]
url = "{repo_root}"

[[mirrors.local.sources]]
url = "{fallback_root}"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.mirrors["local"].source_urls == (
        str(repo_root),
        str(fallback_root),
    )
    assert payload["mirrors"]["local"]["sources"] == [
        {"url": str(repo_root)},
        {"url": str(fallback_root)},
    ]
    assert "url" not in payload["mirrors"]["local"]
    assert "fallback_urls" not in payload["mirrors"]["local"]


def test_mirror_leader_url_is_loaded_and_rendered(tmp_path: Path) -> None:
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    fallback_root = (tmp_path / "upstream-backup").resolve()
    fallback_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
leader_url = "{fallback_root}"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.local.sources]]
url = "{repo_root}"

[[mirrors.local.sources]]
url = "{fallback_root}"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.mirrors["local"].leader_url == str(fallback_root)
    assert payload["mirrors"]["local"]["leader_url"] == str(fallback_root)


def test_mirror_leader_url_must_match_configured_source(tmp_path: Path) -> None:
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    fallback_root = (tmp_path / "upstream-backup").resolve()
    fallback_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
leader_url = "{fallback_root}"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.local.sources]]
url = "{repo_root}"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(
        issue.path == "mirrors.local.leader_url"
        and "must match one of the configured mirror source urls" in issue.message
        for issue in issues
    )


def test_mirror_leader_url_allows_trailing_slash_equivalent_source(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[mirrors.local]
leader_url = "https://deb.debian.org/debian"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "https"

[[mirrors.local.sources]]
url = "https://mirror.example.org/debian/"

[[mirrors.local.sources]]
url = "https://deb.debian.org/debian/"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert not any(issue.path == "mirrors.local.leader_url" for issue in issues)


def test_legacy_mirror_url_alone_is_rejected(tmp_path: Path) -> None:
    """A mirror entry with only a legacy `url` field (no [[sources]]) is also rejected."""
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
url = "{repo_root}"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(
        issue.path == "mirrors.local.sources"
        and "url and fallback_urls are not supported" in issue.message
        for issue in issues
    )


def test_legacy_mirror_url_and_fallback_urls_are_rejected(tmp_path: Path) -> None:
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    fallback_root = (tmp_path / "upstream-backup").resolve()
    fallback_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
url = "{repo_root}"
fallback_urls = ["{fallback_root}"]
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(
        issue.path == "mirrors.local.sources"
        and "url and fallback_urls are not supported" in issue.message
        for issue in issues
    )
    assert any(
        issue.path == "mirrors.local.sources"
        and "must contain at least one source" in issue.message
        for issue in issues
    )


def test_mirror_security_url_is_loaded_and_rendered(tmp_path: Path) -> None:
    repo_root = (tmp_path / "upstream").resolve()
    repo_root.mkdir()
    security_root = (tmp_path / "security").resolve()
    security_root.mkdir()
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + f"""

[mirrors.local]
security_url = "{security_root}"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "file"

[[mirrors.local.sources]]
url = "{repo_root}"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert config.mirrors["local"].security_url == str(security_root)
    assert payload["mirrors"]["local"]["security_url"] == str(security_root)


def test_suite_list_expands_to_derived_mirror_names(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[mirrors.debian]
suite = ["trixie", "forky"]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "https"

[[mirrors.debian.sources]]
url = "https://deb.debian.org/debian"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert sorted(config.mirrors) == ["debian-forky", "debian-trixie"]
    assert config.mirrors["debian-trixie"].suite == "trixie"
    assert config.mirrors["debian-forky"].suite == "forky"
    assert sorted(payload["mirrors"]) == ["debian-forky", "debian-trixie"]


def test_suite_list_collision_is_reported(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[mirrors.debian]
suite = ["trixie"]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "https"

[[mirrors.debian.sources]]
url = "https://deb.debian.org/debian"

[mirrors.debian-trixie]
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "https"

[[mirrors.debian-trixie.sources]]
url = "https://deb.debian.org/debian"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    issues = validate_config(config)

    assert any(
        "duplicate mirror name 'debian-trixie'" in issue.message for issue in issues
    )


def test_channelized_mirror_expands_to_isolated_concrete_mirrors(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[mirrors.debian]
suite = "bookworm"
components = ["main", "contrib"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.debian.sources]]
url = "rsync://mirror.example.org/debian"

[[mirrors.debian.channels]]
name = "main"

[[mirrors.debian.channels]]
name = "security"
suite = "bookworm-security"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://security.example.org/debian-security"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)
    payload = config_to_dict(config, redact=False)

    assert sorted(config.mirrors) == ["debian-main", "debian-security"]
    assert config.mirrors["debian-main"].source_urls == (
        "rsync://mirror.example.org/debian",
    )
    assert config.mirrors["debian-main"].suite == "bookworm"
    assert config.mirrors["debian-main"].transport == "rsync"
    assert config.mirrors["debian-security"].source_urls == (
        "https://security.example.org/debian-security",
    )
    assert config.mirrors["debian-security"].suite == "bookworm-security"
    assert config.mirrors["debian-security"].transport == "https"
    assert sorted(payload["mirrors"]) == ["debian-main", "debian-security"]


def test_channel_sources_do_not_inherit_parent_leader_url(tmp_path: Path) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[mirrors.debian]
leader_url = "rsync://mirror.example.org/debian"
suite = "bookworm"
components = ["main", "contrib"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.debian.sources]]
url = "rsync://mirror.example.org/debian"

[[mirrors.debian.channels]]
name = "main"

[[mirrors.debian.channels]]
name = "security"
suite = "bookworm-security"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://security.example.org/debian-security"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.mirrors["debian-main"].leader_url == "rsync://mirror.example.org/debian"
    assert config.mirrors["debian-security"].leader_url is None


def test_channel_sources_inherit_parent_leader_url_when_source_matches(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "amp.toml"
    config_path.write_text(
        render_starter_config(config_path)
        + """

[mirrors.debian]
leader_url = "rsync://deb.debian.org/debian"
components = ["main", "contrib"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.debian.channels]]
name = "main"
suite = "bookworm"
transport = "rsync"

[[mirrors.debian.channels.sources]]
url = "rsync://mirror.example.org/debian/"

[[mirrors.debian.channels.sources]]
url = "rsync://deb.debian.org/debian/"

[[mirrors.debian.channels]]
name = "updates"
suite = "bookworm-updates"
transport = "rsync"

[[mirrors.debian.channels.sources]]
url = "rsync://deb.debian.org/debian/"

[[mirrors.debian.channels]]
name = "security"
suite = "bookworm-security"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://security.example.org/debian-security"
""",
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.mirrors["debian-main"].leader_url == "rsync://deb.debian.org/debian"
    assert config.mirrors["debian-updates"].leader_url == "rsync://deb.debian.org/debian"
    assert config.mirrors["debian-security"].leader_url is None
