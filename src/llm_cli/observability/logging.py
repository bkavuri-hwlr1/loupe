"""Small structured logger that never accepts prompt/source payload fields."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from llm_cli.paths import reject_symlink_components

_FORBIDDEN_KEYS = {
    "prompt",
    "source",
    "source_text",
    "diff",
    "patch",
    "token",
    "secret",
    "embedding",
    "provider_body",
}


def _sanitize_log_value(value: Any, *, depth: int = 0) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if depth >= 4:
        return None
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.casefold() in _FORBIDDEN_KEYS:
                continue
            sanitized = _sanitize_log_value(item, depth=depth + 1)
            if sanitized is not None or item is None:
                result[key_text] = sanitized
        return result
    if isinstance(value, (list, tuple)):
        return [
            sanitized
            for item in value
            if (sanitized := _sanitize_log_value(item, depth=depth + 1)) is not None
            or item is None
        ]
    return None


class JsonLogger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, event: str, **fields: Any) -> None:
        safe = _sanitize_log_value(fields)
        assert isinstance(safe, dict)
        record = {
            "timestamp_ms": time.time_ns() // 1_000_000,
            "event": event,
            **safe,
        }
        reject_symlink_components(self.path)
        descriptor = os.open(
            self.path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
        )
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")))
            handle.write("\n")


__all__ = ["JsonLogger"]
