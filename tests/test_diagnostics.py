"""Tests for diagnostic tools."""

import pytest

from fastmcp import FastMCP

from k8s_dr_mcp.tools.diagnostics import register
from tests.conftest import get_tool_fns


@pytest.fixture
async def tools():
    app = FastMCP("test")
    register(app)
    return await get_tool_fns(app)


class TestDrClusterOverview:
    async def test_overview_all_reachable(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"uptime && free", stdout="up 5 days\nMem: 16G\n/dev/sda1 50G")
        mock_pool.add_result(r"ps aux", stdout="kube-apiserver\netcd\nkubelet")
        mock_pool.add_result(r"systemctl list-units --state=failed", stdout="")

        result = await tools["dr_cluster_overview"](ctx=mock_context)

        assert result["cluster"] == "test-cluster"
        assert result["reachable"] == 3
        assert result["unreachable"] == 0

    async def test_overview_node_unreachable(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"uptime", stdout="up 5 days", node="cp-1")
        mock_pool.add_result(r"uptime", stdout="", stderr="ssh error", returncode=1, node="cp-2")
        mock_pool.add_result(r"uptime", stdout="up 5 days", node="cp-3")

        result = await tools["dr_cluster_overview"](ctx=mock_context)

        assert result["control_plane_nodes"] == 3


class TestDrCheckNode:
    async def test_node_health(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"^uptime$", stdout="up 5 days, load average: 0.5, 0.3, 0.2")
        mock_pool.add_result(r"^free -h$", stdout="Mem: 16G 8G 4G")
        mock_pool.add_result(r"^df -h$", stdout="/dev/sda1 50G 20G 30G 40%")
        mock_pool.add_result(r"loadavg", stdout="0.5 0.3 0.2 1/100 12345")
        mock_pool.add_result(r"oom-kill", stdout="no OOM events found")
        mock_pool.add_result(r"systemctl list-units --state=failed", stdout="")

        result = await tools["dr_check_node"](node="cp-1", ctx=mock_context)

        assert result["node"] == "cp-1"
        assert "uptime" in result


class TestDrCheckApiHealth:
    async def test_api_healthy(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"healthz", stdout="ok")
        mock_pool.add_result(r"livez", stdout="ok")
        mock_pool.add_result(r"readyz", stdout="ok")
        mock_pool.add_result(r"ss -tulpn", stdout=":6443 LISTEN")

        result = await tools["dr_check_api_health"](node="cp-1", ctx=mock_context)

        assert result["api_healthy"] is True

    async def test_api_unhealthy(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"healthz", stdout="error", returncode=1)
        mock_pool.add_result(r"livez", stdout="error", returncode=1)
        mock_pool.add_result(r"readyz", stdout="error", returncode=1)
        mock_pool.add_result(r"ss -tulpn", stdout="")

        result = await tools["dr_check_api_health"](node="cp-1", ctx=mock_context)

        assert result["api_healthy"] is False


class TestDrCheckPorts:
    async def test_ports_listening(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"ss -tulpn",
            stdout="tcp LISTEN :6443 \ntcp LISTEN :2379 \ntcp LISTEN :10250 ",
        )

        result = await tools["dr_check_ports"](node="cp-1", ctx=mock_context)

        assert result["ports"][6443] == "listening"
        assert result["ports"][2379] == "listening"


class TestDrCheckDiskUsage:
    async def test_disk_normal(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"df -h", stdout="/dev/sda1 50G 20G 30G 40% /")
        mock_pool.add_result(r"df --output=pcent", stdout="Use%\n 40%")

        result = await tools["dr_check_disk_usage"](node="cp-1", ctx=mock_context)

        assert result["warnings"] == []
