"""Tests for etcd tools."""

import pytest

from fastmcp import FastMCP

from k8s_dr_mcp.tools.etcd import register
from tests.conftest import get_tool_fns


@pytest.fixture
async def tools():
    app = FastMCP("test")
    register(app)
    return await get_tool_fns(app)


class TestDrEtcdSnapshotStatus:
    async def test_snapshot_status_success(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"etcdutl snapshot status",
            stdout='{"hash":123456,"revision":1000,"totalKey":500,"totalSize":20971520}',
        )

        result = await tools["dr_etcd_snapshot_status"](
            node="cp-1", snapshot_path="/backup/snap.db", ctx=mock_context
        )
        assert result["success"] is True
        assert result["status"]["revision"] == 1000

    async def test_snapshot_status_file_not_found(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"etcdutl snapshot status",
            returncode=1,
            stderr="no such file",
        )

        result = await tools["dr_etcd_snapshot_status"](
            node="cp-1", snapshot_path="/missing.db", ctx=mock_context
        )
        assert result["success"] is False


class TestDrEtcdSnapshot:
    async def test_snapshot_blocked_readonly(self, mock_context, tools):
        result = await tools["dr_etcd_snapshot"](node="cp-1", ctx=mock_context)
        assert result["success"] is False
        assert "read-only" in result["error"]

    async def test_snapshot_success(self, readwrite_context, mock_pool, tools):
        mock_pool.add_result(r"mkdir -p", stdout="")
        mock_pool.add_result(r"snapshot save", stdout="Snapshot saved")
        mock_pool.add_result(r"etcdutl snapshot status", stdout='{"hash":123}')
        mock_pool.add_result(r"ls -lh", stdout="50M")

        result = await tools["dr_etcd_snapshot"](node="cp-1", ctx=readwrite_context)
        assert result["success"] is True
        assert result["size"] == "50M"


class TestDrEtcdMemberList:
    async def test_member_list_success(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"member list.*json",
            stdout='{"members":[{"name":"cp-1","ID":12345}]}',
        )
        mock_pool.add_result(r"member list.*table", stdout="+---------+-------+")

        result = await tools["dr_etcd_member_list"](node="cp-1", ctx=mock_context)
        assert result["success"] is True


class TestDrEtcdRestore:
    async def test_restore_blocked_readonly(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")

        result = await tools["dr_etcd_restore"](
            node="cp-1",
            snapshot_path="/snap.db",
            name="cp-1",
            initial_cluster="cp-1=https://10.0.0.11:2380",
            initial_advertise_peer_urls="https://10.0.0.11:2380",
            ctx=mock_context,
        )
        assert result["success"] is False

    async def test_restore_blocked_no_confirm(self, readwrite_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"etcdutl", stdout="ok")
        mock_pool.add_result(r"test -f", stdout="exists")
        mock_pool.add_result(r"df -m", stdout="5000")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/etcdutl")
        mock_pool.add_result(r"mkdir -p", stdout="")
        mock_pool.add_result(r"test -w", stdout="writable")

        result = await tools["dr_etcd_restore"](
            node="cp-1",
            snapshot_path="/snap.db",
            name="cp-1",
            initial_cluster="cp-1=https://10.0.0.11:2380",
            initial_advertise_peer_urls="https://10.0.0.11:2380",
            confirm=False,
            ctx=readwrite_context,
        )
        assert result["success"] is False
        assert "confirm" in result["error"].lower()


class TestDrEtcdAlarmDisarm:
    async def test_alarm_blocked_readonly(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/etcdctl")

        result = await tools["dr_etcd_alarm_disarm"](node="cp-1", ctx=mock_context)
        assert result["success"] is False


class TestDrEtcdDefrag:
    async def test_defrag_blocked_readonly(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/etcdctl")

        result = await tools["dr_etcd_defrag"](node="cp-1", ctx=mock_context)
        assert result["success"] is False


class TestKubesprayEtcdCmdBuilding:
    """Test that etcd commands use kubespray cert paths when configured."""

    async def test_member_list_uses_env_file(self, kubespray_context, mock_pool, tools):
        """When etcd_env_file is set, etcdctl should source it."""
        mock_pool.add_result(r"source /etc/etcd.env", stdout='{"members":[]}')
        mock_pool.add_result(r"source /etc/etcd.env", stdout="+---------+")

        await tools["dr_etcd_member_list"](node="cp-1", ctx=kubespray_context)
        # Verify the command sourced the env file
        commands = [cmd for _, cmd in mock_pool.commands_run if "etcdctl" in cmd]
        assert any("source /etc/etcd.env" in cmd for cmd in commands)

    async def test_snapshot_blocked_readonly_kubespray(self, kubespray_context, tools):
        result = await tools["dr_etcd_snapshot"](node="cp-1", ctx=kubespray_context)
        assert result["success"] is False
        assert "read-only" in result["error"]
