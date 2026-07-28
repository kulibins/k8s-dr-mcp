"""Kubelet status, configuration, and restart tools.

The kubelet is the node agent that runs on every node. Unlike control plane
components (which are static pods), kubelet runs as a systemd service.
"""

import logging
import re

from fastmcp import Context, FastMCP

from k8s_dr_mcp.safety.audit import audit_log
from k8s_dr_mcp.safety.gates import run_safety_gates
from k8s_dr_mcp.safety.preflight import run_kubelet_restart_preflight, run_service_preflight

logger = logging.getLogger("k8s-dr-mcp.kubelet")

# Patterns for sensitive data to mask in kubeconfig output
SENSITIVE_PATTERNS = [
    (re.compile(r"(client-key-data:\s*)(\S+)"), r"\1<REDACTED>"),
    (re.compile(r"(token:\s*)(\S+)"), r"\1<REDACTED>"),
    (re.compile(r"(client-certificate-data:\s*)(\S+)"), r"\1<REDACTED>"),
]


def _mask_sensitive(text: str) -> str:
    """Mask sensitive fields in kubeconfig output."""
    for pattern, replacement in SENSITIVE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def register(mcp: FastMCP) -> None:
    """Register all kubelet tools."""

    @mcp.tool
    async def dr_kubelet_status(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Check kubelet systemd service status. Read-only operation.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        result = await pool.run_on_node(node, "systemctl status kubelet --no-pager")

        return {
            "success": result.success,
            "node": node,
            "status": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_kubelet_config(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Read the kubelet configuration file. Read-only operation.

        Returns the contents of /var/lib/kubelet/config.yaml.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        path = cluster.paths.kubelet_config
        result = await pool.run_on_node(node, f"cat {path}")

        return {
            "success": result.success,
            "node": node,
            "path": path,
            "config": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_kubelet_flags(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Read kubelet startup flags from kubeadm-flags.env. Read-only operation.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        path = cluster.paths.kubelet_flags
        result = await pool.run_on_node(node, f"cat {path}")

        return {
            "success": result.success,
            "node": node,
            "path": path,
            "flags": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_kubelet_kubeconfig(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Read the kubelet kubeconfig with sensitive fields masked. Read-only.

        Returns the contents of /etc/kubernetes/kubelet.conf with
        client-key-data and token fields redacted.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        path = cluster.paths.kubelet_kubeconfig
        result = await pool.run_on_node(node, f"cat {path}")

        if not result.success:
            return {
                "success": False,
                "node": node,
                "path": path,
                "error": result.stderr.strip(),
            }

        return {
            "success": True,
            "node": node,
            "path": path,
            "kubeconfig": _mask_sensitive(result.stdout),
        }

    @mcp.tool
    async def dr_kubelet_restart(
        node: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Restart the kubelet systemd service.

        DESTRUCTIVE: Runs systemctl daemon-reload && systemctl restart kubelet.
        Pods on this node may be briefly disrupted.

        Args:
            node: Node name.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        settings = ctx.lifespan_context["settings"]

        description = (
            f"Restart kubelet on {node}. "
            "This will run systemctl daemon-reload && systemctl restart kubelet."
        )

        preflight = await run_kubelet_restart_preflight(pool, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Restarting kubelet on {node}...")
        result = await pool.run_on_node(
            node, "systemctl daemon-reload && systemctl restart kubelet"
        )

        # Check status after restart
        status = await pool.run_on_node(node, "systemctl is-active kubelet")

        audit_log(
            tool="dr_kubelet_restart",
            node=node,
            mode=settings.mode,
            confirm=True,
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "status_after": status.stdout.strip() if status.success else "unknown",
        }

    @mcp.tool
    async def dr_kubelet_logs(
        node: str,
        lines: int = 100,
        since: str | None = None,
        *,
        ctx: Context,
    ) -> dict:
        """Retrieve kubelet journal logs. Read-only operation.

        Args:
            node: Node name.
            lines: Number of log lines. Default 100.
            since: Time filter (e.g., "1 hour ago", "2024-01-01"). Optional.
        """
        pool = ctx.lifespan_context["pool"]

        cmd = f"journalctl -u kubelet -n {lines} --no-pager"
        if since:
            cmd += f' --since "{since}"'

        result = await pool.run_on_node(node, cmd)

        return {
            "success": result.success,
            "node": node,
            "lines_requested": lines,
            "logs": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    # --- Service whitelist for start/stop ---
    ALLOWED_SERVICES = {"kubelet", "etcd", "containerd"}

    @mcp.tool
    async def dr_service_start(
        node: str,
        service: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Start a systemd service on a node.

        Starts a stopped systemd service. Useful when kubelet or etcd has been
        stopped and needs to be brought back up.

        Allowed services: kubelet, etcd, containerd.

        Args:
            node: Node name.
            service: Service name to start (kubelet, etcd, or containerd).
            confirm: Must be True to execute.
        """
        if service not in ALLOWED_SERVICES:
            return {
                "success": False,
                "error": f"Service '{service}' is not in the allowed list: {sorted(ALLOWED_SERVICES)}",
            }

        pool = ctx.lifespan_context["pool"]
        settings = ctx.lifespan_context["settings"]

        description = f"Start {service} on {node}. This will run systemctl start {service}."

        preflight = await run_service_preflight(pool, node, service)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Starting {service} on {node}...")
        result = await pool.run_on_node(node, f"systemctl start {service}")

        # Verify
        status = await pool.run_on_node(node, f"systemctl is-active {service}")

        audit_log(
            tool="dr_service_start",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"service": service},
        )

        return {
            "success": result.success,
            "node": node,
            "service": service,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "status_after": status.stdout.strip() if status.success else "unknown",
        }

    @mcp.tool
    async def dr_service_stop(
        node: str,
        service: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Stop a systemd service on a node.

        Stops a running systemd service. Use with caution as this will
        disrupt workloads depending on the service.

        Allowed services: kubelet, etcd, containerd.

        Args:
            node: Node name.
            service: Service name to stop (kubelet, etcd, or containerd).
            confirm: Must be True to execute.
        """
        if service not in ALLOWED_SERVICES:
            return {
                "success": False,
                "error": f"Service '{service}' is not in the allowed list: {sorted(ALLOWED_SERVICES)}",
            }

        pool = ctx.lifespan_context["pool"]
        settings = ctx.lifespan_context["settings"]

        description = f"Stop {service} on {node}. This will run systemctl stop {service}."

        preflight = await run_service_preflight(pool, node, service)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Stopping {service} on {node}...")
        result = await pool.run_on_node(node, f"systemctl stop {service}")

        # Verify
        status = await pool.run_on_node(node, f"systemctl is-active {service}")

        audit_log(
            tool="dr_service_stop",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"service": service},
        )

        return {
            "success": result.success,
            "node": node,
            "service": service,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "status_after": status.stdout.strip() if status.success else "unknown",
        }
