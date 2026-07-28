"""Pre-flight checks before destructive operations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from k8s_dr_mcp.models.results import PreflightCheck, PreflightResult

if TYPE_CHECKING:
    from k8s_dr_mcp.models.cluster import ClusterConfig
    from k8s_dr_mcp.ssh.pool import SSHConnectionPool

logger = logging.getLogger("k8s-dr-mcp.preflight")


async def check_ssh_connectivity(
    pool: SSHConnectionPool, node: str
) -> PreflightCheck:
    """Verify SSH connection to a node is working."""
    result = await pool.run_on_node(node, "echo ok", sudo=False)
    if result.success and "ok" in result.stdout:
        return PreflightCheck(name="ssh_connectivity", passed=True, message=f"SSH to {node} OK")
    return PreflightCheck(
        name="ssh_connectivity",
        passed=False,
        message=f"Cannot connect to {node}: {getattr(result, 'error', result.stderr)}",
    )


async def check_disk_space(
    pool: SSHConnectionPool, node: str, path: str, min_mb: int = 500
) -> PreflightCheck:
    """Check that a path has sufficient free disk space."""
    result = await pool.run_on_node(node, f"df -m {path} | tail -1 | awk '{{print $4}}'")
    if not result.success:
        return PreflightCheck(
            name="disk_space",
            passed=False,
            message=f"Cannot check disk space on {node}:{path}",
        )
    try:
        free_mb = int(result.stdout.strip())
        if free_mb >= min_mb:
            return PreflightCheck(
                name="disk_space",
                passed=True,
                message=f"{node}:{path} has {free_mb}MB free (need {min_mb}MB)",
            )
        return PreflightCheck(
            name="disk_space",
            passed=False,
            message=f"{node}:{path} only has {free_mb}MB free (need {min_mb}MB)",
        )
    except ValueError:
        return PreflightCheck(
            name="disk_space",
            passed=False,
            message=f"Cannot parse disk space on {node}:{path}: '{result.stdout.strip()}'",
        )


async def check_binary_exists(
    pool: SSHConnectionPool, node: str, binary: str
) -> PreflightCheck:
    """Check that a required binary exists on the node."""
    result = await pool.run_on_node(node, f"which {binary} 2>/dev/null || command -v {binary} 2>/dev/null")
    if result.success and result.stdout.strip():
        return PreflightCheck(
            name=f"binary_{binary}",
            passed=True,
            message=f"{binary} found at {result.stdout.strip()} on {node}",
        )
    return PreflightCheck(
        name=f"binary_{binary}",
        passed=False,
        message=f"{binary} not found on {node}",
    )


async def check_file_exists(
    pool: SSHConnectionPool, node: str, path: str
) -> PreflightCheck:
    """Check that a file exists on the node."""
    result = await pool.run_on_node(node, f"test -f {path} && echo exists || echo missing")
    if result.success and "exists" in result.stdout:
        return PreflightCheck(
            name="file_exists",
            passed=True,
            message=f"{path} exists on {node}",
        )
    return PreflightCheck(
        name="file_exists",
        passed=False,
        message=f"{path} not found on {node}",
    )


async def check_service_running(
    pool: SSHConnectionPool, node: str, service: str
) -> PreflightCheck:
    """Check that a systemd service is active."""
    result = await pool.run_on_node(node, f"systemctl is-active {service}")
    if result.success and "active" in result.stdout.strip():
        return PreflightCheck(
            name=f"service_{service}",
            passed=True,
            message=f"{service} is active on {node}",
        )
    return PreflightCheck(
        name=f"service_{service}",
        passed=False,
        message=f"{service} is not active on {node}: {result.stdout.strip()}",
    )


async def check_service_exists(
    pool: SSHConnectionPool, node: str, service: str
) -> PreflightCheck:
    """Check that a systemd service unit exists on the node (does not require it to be active)."""
    result = await pool.run_on_node(node, f"systemctl cat {service} >/dev/null 2>&1 && echo exists || echo missing")
    if result.success and "exists" in result.stdout:
        return PreflightCheck(
            name=f"service_{service}_exists",
            passed=True,
            message=f"{service} unit exists on {node}",
        )
    return PreflightCheck(
        name=f"service_{service}_exists",
        passed=False,
        message=f"{service} unit not found on {node}",
    )


async def check_service_stopped(
    pool: SSHConnectionPool, node: str, service: str
) -> PreflightCheck:
    """Check that a systemd service is NOT running (required before some operations)."""
    result = await pool.run_on_node(node, f"systemctl is-active {service}")
    status = result.stdout.strip() if result.success else "unknown"
    if status in ("inactive", "dead", "unknown", ""):
        return PreflightCheck(
            name=f"service_{service}_stopped",
            passed=True,
            message=f"{service} is stopped on {node}",
        )
    return PreflightCheck(
        name=f"service_{service}_stopped",
        passed=False,
        message=f"{service} is still running on {node} (status: {status}). Stop it first.",
    )


async def check_dir_writable(
    pool: SSHConnectionPool, node: str, path: str
) -> PreflightCheck:
    """Check that a directory is writable."""
    result = await pool.run_on_node(
        node,
        f"mkdir -p {path} && test -w {path} && echo writable || echo not_writable",
    )
    if result.success and "writable" in result.stdout:
        return PreflightCheck(
            name="dir_writable",
            passed=True,
            message=f"{path} is writable on {node}",
        )
    return PreflightCheck(
        name="dir_writable",
        passed=False,
        message=f"{path} is not writable on {node}",
    )


# --- Composite pre-flight check runners ---

async def run_etcd_restore_preflight(
    pool: SSHConnectionPool,
    cluster: ClusterConfig,
    node: str,
    snapshot_path: str,
) -> PreflightResult:
    """Run all pre-flight checks for an etcd restore operation."""
    checks = [
        await check_ssh_connectivity(pool, node),
        await check_binary_exists(pool, node, "etcdutl"),
        await check_file_exists(pool, node, snapshot_path),
        await check_disk_space(pool, node, cluster.paths.etcd_data_dir, min_mb=1000),
        await check_dir_writable(pool, node, cluster.paths.etcd_backup_dir),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )


async def run_etcd_operation_preflight(
    pool: SSHConnectionPool,
    cluster: ClusterConfig,
    node: str,
) -> PreflightResult:
    """Run pre-flight checks for etcd operations (defrag, compact, alarm disarm)."""
    checks = [
        await check_ssh_connectivity(pool, node),
        await check_binary_exists(pool, node, "etcdctl"),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )


async def run_cert_renew_preflight(
    pool: SSHConnectionPool,
    cluster: ClusterConfig,
    node: str,
) -> PreflightResult:
    """Run pre-flight checks for certificate renewal."""
    checks = [
        await check_ssh_connectivity(pool, node),
        await check_binary_exists(pool, node, "kubeadm"),
        await check_dir_writable(pool, node, "/etc/kubernetes"),
        await check_disk_space(pool, node, "/etc/kubernetes", min_mb=100),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )


async def run_component_restart_preflight(
    pool: SSHConnectionPool,
    cluster: ClusterConfig,
    node: str,
    component: str,
) -> PreflightResult:
    """Run pre-flight checks for control plane component restart."""
    manifest_path = f"{cluster.paths.k8s_manifests}/{component}.yaml"
    checks = [
        await check_ssh_connectivity(pool, node),
        await check_file_exists(pool, node, manifest_path),
        await check_binary_exists(pool, node, "crictl"),
        await check_service_running(pool, node, cluster.container_runtime),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )


async def run_kubelet_restart_preflight(
    pool: SSHConnectionPool,
    node: str,
) -> PreflightResult:
    """Run pre-flight checks for kubelet restart."""
    checks = [
        await check_ssh_connectivity(pool, node),
        await check_service_exists(pool, node, "kubelet"),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )


async def run_service_preflight(
    pool: SSHConnectionPool,
    node: str,
    service: str,
) -> PreflightResult:
    """Run pre-flight checks for service start/stop: SSH connectivity + service unit exists."""
    checks = [
        await check_ssh_connectivity(pool, node),
        await check_service_exists(pool, node, service),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )


async def run_generic_preflight(
    pool: SSHConnectionPool,
    node: str,
) -> PreflightResult:
    """Run basic pre-flight checks (SSH connectivity only)."""
    checks = [
        await check_ssh_connectivity(pool, node),
    ]
    return PreflightResult(
        passed=all(c.passed for c in checks),
        checks=checks,
    )
