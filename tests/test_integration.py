"""Integration tests that require real SSH access.

These tests are only run when K8S_DR_INTEGRATION_TEST=1 is set.
They require a real cluster.yaml and SSH access to cluster nodes.
"""

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("K8S_DR_INTEGRATION_TEST") != "1",
    reason="Integration tests require K8S_DR_INTEGRATION_TEST=1",
)


class TestIntegrationSSH:
    """Basic SSH connectivity tests against real nodes."""

    async def test_ssh_pool_connect(self):
        from k8s_dr_mcp.config import get_settings, load_cluster_config
        from k8s_dr_mcp.ssh.pool import SSHConnectionPool

        settings = get_settings()
        cluster = load_cluster_config(settings.cluster_config)
        pool = SSHConnectionPool(
            cluster=cluster,
            ssh_defaults=cluster.ssh_defaults,
            bastion=cluster.bastion if cluster.bastion.host else None,
        )

        try:
            first_node = cluster.control_plane[0].name
            result = await pool.run_on_node(first_node, "echo integration-test-ok")
            assert result.success
            assert "integration-test-ok" in result.stdout
        finally:
            await pool.close_all()

    async def test_diagnostics_on_real_node(self):
        from k8s_dr_mcp.config import get_settings, load_cluster_config
        from k8s_dr_mcp.ssh.pool import SSHConnectionPool

        settings = get_settings()
        cluster = load_cluster_config(settings.cluster_config)
        pool = SSHConnectionPool(
            cluster=cluster,
            ssh_defaults=cluster.ssh_defaults,
            bastion=cluster.bastion if cluster.bastion.host else None,
        )

        try:
            first_node = cluster.control_plane[0].name
            # Check uptime
            result = await pool.run_on_node(first_node, "uptime")
            assert result.success
            assert "load average" in result.stdout

            # Check kubelet
            result = await pool.run_on_node(first_node, "systemctl is-active kubelet")
            assert result.success
        finally:
            await pool.close_all()
