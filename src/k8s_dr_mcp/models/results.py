"""Standardized result models for MCP tool responses."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class PreflightCheck(BaseModel):
    """A single pre-flight check result."""

    name: str
    passed: bool
    message: str


class PreflightResult(BaseModel):
    """Aggregated pre-flight check results."""

    passed: bool
    checks: list[PreflightCheck]


class ToolResult(BaseModel):
    """Standardized response from any MCP tool."""

    success: bool
    data: Any | None = None
    error: str | None = None
    hint: str | None = None
    description: str | None = None
    pre_flight_checks: PreflightResult | None = None
    backup_path: str | None = None
    warnings: list[str] = []
    node: str | None = None
    duration_ms: int | None = None
