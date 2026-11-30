from enum import IntEnum


class ExitCode(IntEnum):
    SUCCESS = 0
    USAGE_ERROR = 2
    VALIDATION_ERROR = 3
    TRANSIENT_ERROR = 4
    INTEGRITY_ERROR = 5
    LOCK_ERROR = 6
    MAINTENANCE_REQUIRED = 7
    INTERNAL_ERROR = 10
