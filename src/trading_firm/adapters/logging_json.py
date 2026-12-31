"""Structured JSON logging with regex and known-secret value redaction."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

_REDACTED = "[REDACTED]"
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{8,}", re.I),
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"ghp_[A-Za-z0-9]{12,}"),
    re.compile(r"(api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[^\s'\",}]+", re.I),
]


def redact_text(text: str, known_secrets: list[str] | None = None) -> str:
    out = text
    for secret in known_secrets or ():
        if len(secret) >= 4 and secret in out:
            out = out.replace(secret, _REDACTED)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(_REDACTED, out)
    return out


class SecretRedactingJsonFormatter(logging.Formatter):
    def __init__(self, known_secrets: list[str] | None = None) -> None:
        super().__init__()
        self._known_secrets = list(known_secrets or ())

    def update_secrets(self, secrets_list: list[str]) -> None:
        self._known_secrets = list(secrets_list)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage(), self._known_secrets),
        }
        extra = getattr(record, "structured_data", None)
        if isinstance(extra, dict):
            payload["data"] = json.loads(
                redact_text(json.dumps(extra, default=str), self._known_secrets)
            )
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info), self._known_secrets)
        return json.dumps(payload, sort_keys=True)
