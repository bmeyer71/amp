from __future__ import annotations

import json
import shlex
import smtplib
from collections.abc import Sequence
from email.message import EmailMessage

from .config import AppConfig, EmailAlertSettings
from .errors import AMPError, ConfigValidationError, IntegrityCheckError


def send_email_alert(
    settings: EmailAlertSettings,
    *,
    subject: str,
    message: str,
    timeout: int,
) -> None:
    if settings.host is None:
        raise ValueError("alerts.email.host must be configured")
    if settings.from_address is None:
        raise ValueError("alerts.email.from_address must be configured")
    if not settings.to_addresses:
        raise ValueError("alerts.email.to_addresses must include at least one recipient")

    email = EmailMessage()
    email["Subject"] = subject
    email["From"] = settings.from_address
    email["To"] = ", ".join(settings.to_addresses)
    email.set_content(message)

    with smtplib.SMTP(settings.host, settings.port, timeout=timeout) as server:
        if settings.starttls:
            server.starttls()
        if settings.password is not None:
            server.login(settings.username or settings.from_address, settings.password)
        server.send_message(email)


def send_failure_email_alert(
    config: AppConfig,
    *,
    argv: Sequence[str],
    error: AMPError,
) -> None:
    settings = config.alerts.email
    send_email_alert(
        settings,
        subject=_failure_alert_subject(settings, argv),
        message=_failure_alert_message(argv=argv, error=error),
        timeout=config.network.connect_timeout,
    )


def _failure_alert_subject(settings: EmailAlertSettings, argv: Sequence[str]) -> str:
    if not argv:
        return settings.subject
    preview = ["amp", *list(argv[:3])]
    if len(argv) > 3:
        preview.append("...")
    return f"{settings.subject}: {' '.join(preview)}"


def _failure_alert_message(*, argv: Sequence[str], error: AMPError) -> str:
    payload = error.to_payload()
    lines = [
        "AMP reported a command failure.",
        "",
        f"Command: amp {shlex.join(list(argv))}" if argv else "Command: amp",
        f"Error type: {payload['error']}",
        f"Exit code: {payload['exit_code']}",
        f"Message: {payload['message']}",
    ]
    if isinstance(error, (ConfigValidationError, IntegrityCheckError)):
        lines.append("")
        lines.append("Issues:")
        lines.extend(f"- {issue.path}: {issue.message}" for issue in error.issues)
    lines.append("")
    lines.append("Payload:")
    lines.append(json.dumps(payload, indent=2, sort_keys=True))
    return "\n".join(lines)
