"""Automatic backup utilities for destructive operations."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from k8s_dr_mcp.safety.audit import audit_log

if TYPE_CHECKING:
    from k8s_dr_mcp.ssh.pool import SSHConnectionPool

logger = logging.getLogger("k8s-dr-mcp.backup")


def _timestamp() -> str:
    """Generate a timestamp string for backup naming."""
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


async def backup_etcd_data(
    pool: SSHConnectionPool,
    node: str,
    etcd_data_dir: str,
    etcd_backup_dir: str,
) -> tuple[bool, str]:
    """Backup the etcd data directory before a destructive operation.

    Returns:
        Tuple of (success, backup_path).
    """
    ts = _timestamp()
    backup_path = f"{etcd_backup_dir}/etcd-data-{ts}"

    logger.info(f"Backing up etcd data on {node}: {etcd_data_dir} -> {backup_path}")

    # Ensure backup dir exists
    await pool.run_on_node(node, f"mkdir -p {etcd_backup_dir}")

    # Copy data directory
    result = await pool.run_on_node(
        node,
        f"cp -a {etcd_data_dir} {backup_path}",
        timeout=300,  # etcd dirs can be large
    )

    if result.success:
        logger.info(f"etcd data backup created: {backup_path}")
        audit_log(
            tool="backup_etcd_data",
            node=node,
            params={"source": etcd_data_dir, "backup_path": backup_path},
            backup_path=backup_path,
        )
        return True, backup_path

    logger.error(f"etcd data backup failed on {node}: {result.stderr}")
    return False, ""


async def backup_pki(
    pool: SSHConnectionPool,
    node: str,
    pki_dir: str,
) -> tuple[bool, str]:
    """Backup the PKI certificates directory.

    Returns:
        Tuple of (success, backup_path).
    """
    ts = _timestamp()
    backup_path = f"/etc/kubernetes/pki-backup-{ts}.tar.gz"

    logger.info(f"Backing up PKI on {node}: {pki_dir} -> {backup_path}")

    result = await pool.run_on_node(
        node,
        f"tar czf {backup_path} -C /etc/kubernetes pki",
    )

    if result.success:
        logger.info(f"PKI backup created: {backup_path}")
        audit_log(
            tool="backup_pki",
            node=node,
            params={"source": pki_dir, "backup_path": backup_path},
            backup_path=backup_path,
        )
        return True, backup_path

    logger.error(f"PKI backup failed on {node}: {result.stderr}")
    return False, ""


async def backup_manifests(
    pool: SSHConnectionPool,
    node: str,
    manifests_dir: str,
) -> tuple[bool, str]:
    """Backup the static pod manifests directory.

    Returns:
        Tuple of (success, backup_path).
    """
    ts = _timestamp()
    backup_path = f"{manifests_dir}-backup-{ts}"

    logger.info(f"Backing up manifests on {node}: {manifests_dir} -> {backup_path}")

    result = await pool.run_on_node(
        node,
        f"cp -a {manifests_dir} {backup_path}",
    )

    if result.success:
        logger.info(f"Manifests backup created: {backup_path}")
        audit_log(
            tool="backup_manifests",
            node=node,
            params={"source": manifests_dir, "backup_path": backup_path},
            backup_path=backup_path,
        )
        return True, backup_path

    logger.error(f"Manifests backup failed on {node}: {result.stderr}")
    return False, ""
