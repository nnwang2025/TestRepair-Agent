"""Remove model credentials before task payloads reach SQLite or Trace.

Task data is not a credential store.  This is a conservative last line of
defence: known secret keys are replaced and common bearer/API-key strings are
masked.  Patch source content is project data and is stored separately without
rewriting; callers must not put host credentials into project files.
"""
from __future__ import annotations

import re
from typing import Any

_SECRET_KEYS = {
    "api_key", "apikey", "authorization", "password", "passwd", "secret",
    "client_secret", "access_token", "refresh_token", "id_token",
    "openai_api_key", "deepseek_api_key", "aws_secret_access_key",
    "aws_access_key_id", "private_key",
}
_SECRET_SUFFIXES = ("_api_key", "_secret", "_password", "_private_key",
                    "_access_token", "_refresh_token")
_PATTERNS = (
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|secret|token|password)\s*[:=]\s*[^\s,;\"']+"),
)


def _is_secret_key(key: str) -> bool:
    normalized = key.strip().casefold()
    return normalized in _SECRET_KEYS or normalized.endswith(_SECRET_SUFFIXES)


def _redact_string(value: str) -> str:
    result = value
    for pattern in _PATTERNS:
        if pattern.groups:
            result = pattern.sub(lambda match: f"{match.group(1)}=***", result)
        else:
            result = pattern.sub("***", result)
    return result


def redact_sensitive(value: Any, *, depth: int = 0) -> Any:
    """Return a JSON-safe copy with credential-like fields masked."""
    if depth > 50:
        return "***"
    if isinstance(value, dict):
        return {
            key: ("***" if _is_secret_key(str(key)) else redact_sensitive(item, depth=depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item, depth=depth + 1) for item in value]
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _redact_string(str(value))
