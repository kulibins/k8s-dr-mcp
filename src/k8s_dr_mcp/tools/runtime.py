"""Container runtime (containerd/CRI-O) diagnostic and management tools.

These tools interact with the container runtime via crictl and systemd.
The runtime type is determined from cluster.container_runtime.
"""

import logging
from typing import Optional

from fastmcp import Context, FastMCP

from k8s_dr_mcp.safety.audit import audit_log
from k8s_dr_mcp.safety.gates import run_safety_gates
from k8s_dr_mcp.safety.preflight import run_generic_preflight

logger = logging.getLogger("k8s-dr-mcp.runtime")


def register(mcp: FastMCP) -> None:
    """Register all runtime tools."""

    @mcp.tool
    async def dr_runtime_status(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """Check container runtime systemd service status. Read-only operation.

        Checks the status of containerd or CRI-O depending on cluster config.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        runtime = cluster.container_runtime

        result = await pool.run_on_node(node, f"systemctl status {runtime} --no-pager")

        return {
            "success": result.success,
            "node": node,
            "runtime": runtime,
            "status": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_runtime_config(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """Read the container runtime configuration file. Read-only operation.

        Reads /etc/containerd/config.toml or /etc/crio/crio.conf
        depending on the cluster container_runtime setting.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        runtime = cluster.container_runtime

        if runtime == "containerd":
            path = cluster.paths.containerd_config
        elif runtime == "crio" or runtime == "cri-o":
            path = cluster.paths.crio_config
        else:
            path = cluster.paths.containerd_config

        result = await pool.run_on_node(node, f"cat {path}")

        return {
            "success": result.success,
            "node": node,
            "runtime": runtime,
            "path": path,
            "config": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_runtime_containers(
        node: str,
        filter: Optional[str] = None,
        ctx: Context = None,
    ) -> dict:
        """List all containers on a node using crictl. Read-only operation.

        Args:
            node: Node name to check.
            filter: Optional string to grep for in the container list.
        """
        pool = ctx.lifespan_context["pool"]

        cmd = "crictl ps -a"
        if filter:
            cmd += f" | head -1; crictl ps -a | grep '{filter}' || true"

        result = await pool.run_on_node(node, cmd)

        return {
            "success": result.success,
            "node": node,
            "filter": filter,
            "containers": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_runtime_container_logs(
        node: str,
        container_id: str,
        tail: int = 100,
        ctx: Context = None,
    ) -> dict:
        """Get logs from a specific container using crictl. Read-only operation.

        Args:
            node: Node name.
            container_id: Container ID (from dr_runtime_containers).
            tail: Number of lines to return. Default 100.
        """
        pool = ctx.lifespan_context["pool"]

        result = await pool.run_on_node(node, f"crictl logs --tail={tail} {container_id}")

        return {
            "success": result.success,
            "node": node,
            "container_id": container_id,
            "logs": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_runtime_images(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """List all container images cached on a node. Read-only operation.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        result = await pool.run_on_node(node, "crictl images")

        return {
            "success": result.success,
            "node": node,
            "images": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_runtime_restart(
        node: str,
        confirm: bool = False,
        ctx: Context = None,
    ) -> dict:
        """Restart the container runtime service.

        DESTRUCTIVE: Restarts containerd or CRI-O. All containers on the
        node will be briefly disrupted.

        Args:
            node: Node name.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]
        runtime = cluster.container_runtime

        description = (
            f"Restart {runtime} on {node}. "
            "All containers on this node will be briefly disrupted."
        )

        preflight = await run_generic_preflight(pool, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Restarting {runtime} on {node}...")
        result = await pool.run_on_node(node, f"systemctl restart {runtime}")

        # Check status after restart
        status = await pool.run_on_node(node, f"systemctl is-active {runtime}")

        audit_log(
            tool="dr_runtime_restart",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"runtime": runtime},
        )

        return {
            "success": result.success,
            "node": node,
            "runtime": runtime,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "status_after": status.stdout.strip() if status.success else "unknown",
        }
