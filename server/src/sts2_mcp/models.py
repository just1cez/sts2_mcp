"""Shared protocol data models and JSON helpers for sts2-mcp."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class BridgeError(BaseModel):
    """Structured error object from the STS2 bridge envelope."""

    model_config = ConfigDict(extra="allow")

    code: str = "INTERNAL_ERROR"
    message: str = ""
    details: Any = None


class BridgeEnvelope(BaseModel):
    """Canonical HTTP response envelope defined in docs/protocol.md."""

    model_config = ConfigDict(extra="allow")

    ok: bool
    data: Any = None
    state_version: int = 0
    error: BridgeError | None = None


class ActionItem(BaseModel):
    """Single action entry for POST /act."""

    model_config = ConfigDict(extra="allow")

    action: str
    params: dict[str, Any] = Field(default_factory=dict)


def to_json(payload: Any, *, indent: int | None = None) -> str:
    """Serialize payload to clean UTF-8 JSON (preserving CJK / localized text)."""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    return json.dumps(payload, ensure_ascii=False, indent=indent, default=str)


def make_error_envelope(
    code: str,
    message: str,
    *,
    details: Any = None,
    state_version: int = 0,
    data: Any = None,
) -> dict[str, Any]:
    """Build a protocol-compatible error envelope dictionary."""
    return {
        "ok": False,
        "data": data,
        "state_version": state_version,
        "error": {
            "code": code,
            "message": message,
            "details": details,
        },
    }


def make_ok_envelope(
    data: Any,
    *,
    state_version: int = 0,
) -> dict[str, Any]:
    """Build a protocol-compatible success envelope dictionary."""
    return {
        "ok": True,
        "data": data,
        "state_version": state_version,
        "error": None,
    }
