"""Tool group registry and activation logic."""

from __future__ import annotations

import logging
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger("k8s-dr-mcp.tools")

TOOL_GROUPS: dict[str, str] = {
    "diagnostics": "k8s_dr_mcp.tools.diagnostics",
    "etcd": "k8s_dr_mcp.tools.etcd",
    "certificates": "k8s_dr_mcp.tools.certificates",
    "control-plane": "k8s_dr_mcp.tools.control_plane",
    "kubelet": "k8s_dr_mcp.tools.kubelet",
    "runtime": "k8s_dr_mcp.tools.runtime",
    "network": "k8s_dr_mcp.tools.network",
    "recovery": "k8s_dr_mcp.tools.recovery",
}


def register_tools(mcp: FastMCP, enabled_groups: set[str]) -> None:
    """Register MCP tools from enabled groups.

    The 'diagnostics' group is always implicitly enabled.
    """
    # Always include diagnostics
    groups_to_load = enabled_groups | {"diagnostics"}

    for group_name, module_path in TOOL_GROUPS.items():
        if group_name not in groups_to_load:
            continue
        try:
            module = import_module(module_path)
            register_fn = getattr(module, "register", None)
            if register_fn is not None:
                register_fn(mcp)
                logger.info(f"Registered tool group: {group_name}")
            else:
                logger.warning(f"Tool group '{group_name}' has no register() function")
        except ImportError:
            logger.debug(f"Tool group '{group_name}' not yet implemented, skipping")
