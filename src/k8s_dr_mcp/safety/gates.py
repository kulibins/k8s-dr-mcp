"""Three-gate safety model for destructive operations.

Every destructive tool calls check_safety_gates() before executing.
The three gates are:
1. Mode gate: K8S_DR_MODE must be "readwrite"
2. Confirmation gate: confirm=True must be passed
3. Pre-flight gate: automated checks must pass
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from k8s_dr_mcp.models.results import PreflightResult, ToolResult

if TYPE_CHECKING:
    from k8s_dr_mcp.config import Settings


def check_mode_gate(settings: Settings) -> ToolResult | None:
    """Gate 1: Check that server is in readwrite mode.

    Returns a ToolResult if blocked, None if passed.
    """
    if settings.is_readonly:
        return ToolResult(
            success=False,
            error="Server is in read-only mode. Set K8S_DR_MODE=readwrite to enable destructive operations.",
            hint="Re-launch the MCP server with K8S_DR_MODE=readwrite",
        )
    return None


def check_confirm_gate(
    confirm: bool,
    operation_description: str,
    preflight: PreflightResult | None = None,
) -> ToolResult | None:
    """Gate 2: Check that the user explicitly confirmed the operation.

    When confirm=False, returns a preview of what would happen.
    Returns a ToolResult if blocked, None if passed.
    """
    if not confirm:
        return ToolResult(
            success=False,
            error="Destructive operation. Pass confirm=True to proceed.",
            description=operation_description,
            pre_flight_checks=preflight,
        )
    return None


def check_preflight_gate(preflight: PreflightResult) -> ToolResult | None:
    """Gate 3: Check that all pre-flight checks passed.

    Returns a ToolResult if blocked, None if passed.
    """
    if not preflight.passed:
        return ToolResult(
            success=False,
            error="Pre-flight checks failed. Fix the issues below before retrying.",
            pre_flight_checks=preflight,
        )
    return None


async def run_safety_gates(
    settings: Settings,
    confirm: bool,
    operation_description: str,
    preflight: PreflightResult | None = None,
) -> ToolResult | None:
    """Run all three safety gates in order.

    Returns a ToolResult if any gate blocks, None if all gates pass.

    Usage in a tool:
        blocked = await run_safety_gates(settings, confirm, "This will restore etcd.", preflight)
        if blocked:
            return blocked.model_dump()
        # ... proceed with operation
    """
    # Gate 1: Mode
    blocked = check_mode_gate(settings)
    if blocked:
        return blocked

    # Gate 2: Confirmation (include preflight preview if available)
    blocked = check_confirm_gate(confirm, operation_description, preflight)
    if blocked:
        return blocked

    # Gate 3: Pre-flight
    if preflight:
        blocked = check_preflight_gate(preflight)
        if blocked:
            return blocked

    return None
