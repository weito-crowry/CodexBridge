from __future__ import annotations


def _safe_text(value: object, limit: int | None = 16_384) -> str:
    return value[:limit] if isinstance(value, str) else ""
