"""FastMCP server instance with SSH pool lifespan management."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastmcp import FastMCP

from k8s_dr_mcp.config import get_settings, load_cluster_config
from k8s_dr_mcp.ssh.pool import SSHConnectionPool
from k8s_dr_mcp.tools import register_tools

# All logs to stderr (MCP protocol: only JSON-RPC on stdout)
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("k8s-dr-mcp")


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[dict]:
    """Initialize SSH pool on startup, close on shutdown."""
    settings = get_settings()

    logging.getLogger("k8s-dr-mcp").setLevel(settings.log_level.upper())

    cluster = load_cluster_config(settings.cluster_config)

    pool = SSHConnectionPool(
        cluster=cluster,
        ssh_defaults=cluster.ssh_defaults,
        bastion=cluster.bastion if cluster.bastion.host else None,
    )

    logger.info(f"k8s-dr-mcp started: cluster={cluster.name}, mode={settings.mode}")
    logger.info(f"Control plane nodes: {[n.name for n in cluster.control_plane]}")
    logger.info(f"Enabled tool groups: {settings.enabled_groups}")

    try:
        yield {
            "pool": pool,
            "cluster": cluster,
            "settings": settings,
        }
    finally:
        await pool.close_all()
        logger.info("k8s-dr-mcp shutdown")


def create_server() -> FastMCP:
    """Create and configure the MCP server."""
    settings = get_settings()

    mcp = FastMCP(
        "k8s-dr-mcp",
        instructions=(
            "Kubernetes Disaster Recovery over SSH. "
            "Diagnose and recover clusters when the control plane is down."
        ),
        lifespan=server_lifespan,
    )

    register_tools(mcp, settings.enabled_groups)

    return mcp
