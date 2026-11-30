from __future__ import annotations

from dataclasses import dataclass

from .exit_codes import ExitCode


@dataclass(frozen=True)
class ValidationIssue:
    path: str
    message: str


class AMPError(Exception):
    exit_code = ExitCode.INTERNAL_ERROR
    error_type = "internal_error"

    def to_payload(self) -> dict[str, object]:
        return {
            "error": self.error_type,
            "message": str(self),
            "exit_code": int(self.exit_code),
        }


class UsageError(AMPError):
    exit_code = ExitCode.USAGE_ERROR
    error_type = "usage_error"


class ConfigValidationError(AMPError):
    exit_code = ExitCode.VALIDATION_ERROR
    error_type = "validation_error"

    def __init__(self, issues: list[ValidationIssue]):
        self.issues = issues
        super().__init__("configuration validation failed")

    def to_payload(self) -> dict[str, object]:
        payload = super().to_payload()
        payload["issues"] = [
            {"path": issue.path, "message": issue.message} for issue in self.issues
        ]
        return payload


class IntegrityViolation(AMPError):
    exit_code = ExitCode.INTEGRITY_ERROR
    error_type = "integrity_error"


class IntegrityCheckError(IntegrityViolation):
    def __init__(self, issues: list[ValidationIssue]):
        self.issues = issues
        super().__init__("integrity verification failed")

    def to_payload(self) -> dict[str, object]:
        payload = super().to_payload()
        payload["issues"] = [
            {"path": issue.path, "message": issue.message} for issue in self.issues
        ]
        return payload


class LockUnavailableError(AMPError):
    exit_code = ExitCode.LOCK_ERROR
    error_type = "lock_error"


class TransientOperationError(AMPError):
    exit_code = ExitCode.TRANSIENT_ERROR
    error_type = "transient_error"
