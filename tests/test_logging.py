from __future__ import annotations

import json
from io import StringIO

from amp.logging import StructuredLogger
from amp.redaction import REDACTED


def test_logger_redacts_sensitive_context() -> None:
    stream = StringIO()
    logger = StructuredLogger(
        stream=stream,
        output_format="json",
        level="INFO",
        sensitive_fields=("authorization", "proxy"),
    ).bind(operation_id="op-123")

    logger.info(
        "sync",
        "starting sync",
        proxy_url="http://user:pass@example.com",
        headers={"Authorization": "Bearer token"},
    )

    payload = json.loads(stream.getvalue())
    assert payload["operation_id"] == "op-123"
    assert payload["proxy_url"] == REDACTED
    assert payload["headers"]["Authorization"] == REDACTED
