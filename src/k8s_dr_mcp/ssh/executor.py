"""High-level command execution utilities built on the SSH pool."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from k8s_dr_mcp.models.cluster import ClusterConfig

from k8s_dr_mcp.ssh.pool import CommandError, CommandResult, SSHConnectionPool

logger = logging.getLogger("k8s-dr-mcp.executor")


def parse_json_or_raw(output: str) -> dict | list | str:
    """Try to parse output as JSON, return raw string if it fails."""
    output = output.strip()
    if not output:
        return ""
    try:
        return json.loads(output)
    except (json.JSONDecodeError, ValueError):
        return output


ERROR_PATTERNS = {
    "certificate has expired": "Certificates expired. Use dr_certs_renew_all to renew.",
    "connection refused": "Service not running or port not open. Check systemd status.",
    "etcdserver: no leader": "etcd has no leader. May need quorum recovery.",
    "etcdserver: request timed out": "etcd overloaded or disk latency issues.",
    "transport: authentication handshake failed": "etcd TLS cert mismatch. Check PKI certs.",
    "permission denied": "Insufficient permissions. Ensure sudo access is configured.",
    "database space exceeded": "etcd NOSPACE alarm. Need defrag or compaction.",
    "no such file or directory": "Required file or binary not found on the node.",
    "unable to connect to the server": "API server unreachable. Check control plane status.",
}


def diagnose_error(stderr: str) -> str | None:
    """Match stderr output against common K8s error patterns and return a hint."""
    lower = stderr.lower()
    for pattern, hint in ERROR_PATTERNS.items():
        if pattern in lower:
            return hint
    return None


def build_etcdctl_cmd(
    cluster: ClusterConfig,
    node_name: str,
    extra_args: str = "",
) -> str:
    """Build an etcdctl command with TLS flags appropriate for the deployment type.

    For kubespray host-etcd with an env file, sources /etc/etcd.env which sets
    all ETCDCTL_* environment variables. For kubeadm-style deployments, builds
    explicit --cacert/--cert/--key flags. Cert filenames support a {node}
    placeholder for kubespray's per-node certs (e.g., admin-{node}.pem).
    """
    paths = cluster.paths
    # If etcd env file is configured (kubespray host mode), source it
    if paths.etcd_env_file:
        return f"source {paths.etcd_env_file} && ETCDCTL_API=3 etcdctl {extra_args}".strip()
    # Otherwise build explicit TLS flags
    cert_dir = paths.etcd_cert_dir
    ca = paths.etcd_ca_cert
    cert = paths.etcd_client_cert.replace("{node}", node_name)
    key = paths.etcd_client_key.replace("{node}", node_name)
    return (
        "ETCDCTL_API=3 etcdctl"
        f" --endpoints=https://127.0.0.1:2379"
        f" --cacert={cert_dir}/{ca}"
        f" --cert={cert_dir}/{cert}"
        f" --key={cert_dir}/{key}"
        f" {extra_args}"
    ).strip()


async def run_and_check(
    pool: SSHConnectionPool,
    node: str,
    command: str,
    sudo: bool | None = None,
    timeout: int | None = None,
) -> CommandResult | CommandError:
    """Run a command and log any errors with diagnosis."""
    result = await pool.run_on_node(node, command, sudo=sudo, timeout=timeout)
    if not result.success:
        hint = diagnose_error(result.stderr)
        if hint:
            logger.warning(f"[{node}] {hint} (cmd: {command[:80]})")
        else:
            logger.warning(f"[{node}] Command failed: {result.stderr[:200]}")
    return result
