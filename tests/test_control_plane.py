"""Tests for control plane tools."""

import pytest

from fastmcp import FastMCP

from k8s_dr_mcp.tools.control_plane import register
from tests.conftest import get_tool_fns


@pytest.fixture
async def tools():
    app = FastMCP("test")
    register(app)
    return await get_tool_fns(app)


class TestDrCpGetManifest:
    async def test_get_manifest_success(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"cat /etc/kubernetes/manifests/etcd.yaml",
            stdout="apiVersion: v1\nkind: Pod\nmetadata:\n  name: etcd",
        )

        result = await tools["dr_cp_get_manifest"](
            node="cp-1", component="etcd", ctx=mock_context
        )
        assert result["success"] is True
        assert "etcd" in result["manifest"]

    async def test_invalid_component(self, mock_context, tools):
        result = await tools["dr_cp_get_manifest"](
            node="cp-1", component="invalid", ctx=mock_context
        )
        assert result["success"] is False
        assert "Invalid component" in result["error"]


class TestDrCpValidateManifests:
    async def test_validate_all_valid(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"^ls /etc/kubernetes/manifests/", stdout="etcd.yaml\nkube-apiserver.yaml")
        mock_pool.add_result(r"python3 -c", stdout="VALID")

        result = await tools["dr_cp_validate_manifests"](node="cp-1", ctx=mock_context)
        assert result["success"] is True
        assert result["all_valid"] is True


class TestDrCpBackupManifests:
    async def test_backup_blocked_readonly(self, mock_context, tools):
        result = await tools["dr_cp_backup_manifests"](node="cp-1", ctx=mock_context)
        assert result["success"] is False
        assert "read-only" in result["error"]

    async def test_backup_success(self, readwrite_context, mock_pool, tools):
        mock_pool.add_result(r"cp -a", stdout="")

        result = await tools["dr_cp_backup_manifests"](node="cp-1", ctx=readwrite_context)
        assert result["success"] is True


class TestDrCpRestartComponent:
    async def test_invalid_component(self, mock_context, tools):
        result = await tools["dr_cp_restart_component"](
            node="cp-1", component="invalid", ctx=mock_context
        )
        assert result["success"] is False
        assert "Invalid component" in result["error"]

    async def test_blocked_readonly(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"test -f", stdout="exists")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/crictl")
        mock_pool.add_result(r"systemctl is-active containerd", stdout="active")

        result = await tools["dr_cp_restart_component"](
            node="cp-1", component="etcd", ctx=mock_context
        )
        assert result["success"] is False

    async def test_blocked_no_confirm(self, readwrite_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"test -f", stdout="exists")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/crictl")
        mock_pool.add_result(r"systemctl is-active containerd", stdout="active")

        result = await tools["dr_cp_restart_component"](
            node="cp-1", component="etcd", confirm=False, ctx=readwrite_context
        )
        assert result["success"] is False
        assert "confirm" in result["error"].lower()


class TestDrCpCheckImages:
    async def test_check_images(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"grep.*image:",
            stdout="registry.k8s.io/etcd:3.5.9-0\nregistry.k8s.io/kube-apiserver:v1.28.0",
        )
        mock_pool.add_result(
            r"crictl images",
            stdout="registry.k8s.io/etcd  3.5.9-0\nregistry.k8s.io/kube-apiserver  v1.28.0",
        )

        result = await tools["dr_cp_check_images"](node="cp-1", ctx=mock_context)
        assert result["success"] is True


class TestDrCpDiffManifests:
    async def test_identical_manifests(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"^ls /etc/kubernetes/manifests/", stdout="etcd.yaml\n")
        mock_pool.add_result(r"^cat /etc/kubernetes/manifests/etcd.yaml", stdout="apiVersion: v1\n")

        result = await tools["dr_cp_diff_manifests"](
            node_a="cp-1", node_b="cp-2", ctx=mock_context
        )
        assert result["success"] is True
        assert result["has_differences"] is False

    async def test_different_manifests(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"^ls ", stdout="etcd.yaml\n")
        mock_pool.add_result(
            r"^cat /etc/kubernetes/manifests/etcd.yaml",
            stdout="version: 1\n",
            node="cp-1",
        )
        mock_pool.add_result(
            r"^cat /etc/kubernetes/manifests/etcd.yaml",
            stdout="version: 2\n",
            node="cp-2",
        )

        result = await tools["dr_cp_diff_manifests"](
            node_a="cp-1", node_b="cp-2", ctx=mock_context
        )
        assert result["success"] is True
        assert result["has_differences"] is True


class TestKubesprayControlPlane:
    """Test control plane tools with kubespray host-etcd config."""

    async def test_get_manifest_etcd_returns_env_file(self, kubespray_context, mock_pool, tools):
        """When etcd is host mode, get_manifest for etcd returns env file."""
        mock_pool.add_result(r"cat /etc/etcd.env", stdout="ETCD_NAME=etcd1\nETCD_DATA_DIR=/var/lib/etcd")

        result = await tools["dr_cp_get_manifest"](
            node="cp-1", component="etcd", ctx=kubespray_context
        )
        assert result["success"] is True
        assert result["path"] == "/etc/etcd.env"
        assert "ETCD_NAME" in result["manifest"]
        assert "systemd" in result["note"]

    async def test_get_manifest_apiserver_still_works(self, kubespray_context, mock_pool, tools):
        """Non-etcd components still read from manifests dir."""
        mock_pool.add_result(
            r"cat /etc/kubernetes/manifests/kube-apiserver.yaml",
            stdout="apiVersion: v1\nkind: Pod",
        )

        result = await tools["dr_cp_get_manifest"](
            node="cp-1", component="kube-apiserver", ctx=kubespray_context
        )
        assert result["success"] is True
        assert "apiVersion" in result["manifest"]

    async def test_validate_manifests_skips_etcd(self, kubespray_context, mock_pool, tools):
        """Validation should skip etcd.yaml when etcd is host mode."""
        mock_pool.add_result(r"^ls /etc/kubernetes/manifests/", stdout="kube-apiserver.yaml\netcd.yaml")
        mock_pool.add_result(r"python3 -c", stdout="VALID")

        result = await tools["dr_cp_validate_manifests"](node="cp-1", ctx=kubespray_context)
        assert result["success"] is True
        # etcd.yaml should not be in the results
        assert "etcd.yaml" not in result["results"]
