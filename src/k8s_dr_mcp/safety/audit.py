"""Structured JSON audit logging for all MCP tool operations."""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("k8s-dr-mcp.audit")

_audit_file_path: str | None = None


def configure_audit_log(path: str) -> None:
    """Set the audit log file path. Empty string means stderr only."""
    global _audit_file_path
    if path:
        _audit_file_path = path
        # Ensure parent directory exists
        Path(path).parent.mkdir(parents=True, exist_ok=True)


def audit_log(
    tool: str,
    node: str | None = None,
    mode: str = "readonly",
    confirm: bool | None = None,
    params: dict[str, Any] | None = None,
    result: str = "success",
    error: str | None = None,
    backup_path: str | None = None,
    duration_ms: int | None = None,
) -> None:
    """Write a structured audit log entry."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "node": node,
        "mode": mode,
        "result": result,
    }

    if confirm is not None:
        entry["confirm"] = confirm
    if params:
        entry["params"] = params
    if error:
        entry["error"] = error
    if backup_path:
        entry["backup_path"] = backup_path
    if duration_ms is not None:
        entry["duration_ms"] = duration_ms

    line = json.dumps(entry, default=str)

    # Always log to stderr via logger
    logger.info(f"AUDIT: {line}")

    # Optionally append to audit file
    if _audit_file_path:
        try:
            with open(_audit_file_path, "a") as f:
                f.write(line + "\n")
        except OSError as e:
            logger.error(f"Failed to write audit log to {_audit_file_path}: {e}")


@contextmanager
def audit_operation(
    tool: str,
    node: str | None = None,
    mode: str = "readonly",
    confirm: bool | None = None,
    params: dict[str, Any] | None = None,
):
    """Context manager that logs tool operations with timing.

    Usage:
        with audit_operation("dr_etcd_defrag", node="master-0", mode="readwrite", confirm=True):
            # do the operation
            pass
    """
    start = time.monotonic()
    try:
        yield
        duration = int((time.monotonic() - start) * 1000)
        audit_log(
            tool=tool,
            node=node,
            mode=mode,
            confirm=confirm,
            params=params,
            result="success",
            duration_ms=duration,
        )
    except Exception as e:
        duration = int((time.monotonic() - start) * 1000)
        audit_log(
            tool=tool,
            node=node,
            mode=mode,
            confirm=confirm,
            params=params,
            result="error",
            error=str(e),
            duration_ms=duration,
        )
        raise
