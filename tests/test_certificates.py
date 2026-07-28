"""Tests for certificate tools."""

import pytest

from fastmcp import FastMCP

from k8s_dr_mcp.tools.certificates import register
from tests.conftest import get_tool_fns


@pytest.fixture
async def tools():
    app = FastMCP("test")
    register(app)
    return await get_tool_fns(app)


class TestDrCertsCheckExpiration:
    async def test_check_expiration_success(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"kubeadm certs check-expiration",
            stdout="CERTIFICATE                EXPIRES\napiserver                  Jan 01, 2026",
        )

        result = await tools["dr_certs_check_expiration"](node="cp-1", ctx=mock_context)
        assert result["success"] is True
        assert "apiserver" in result["output"]

    async def test_check_expiration_failure(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"kubeadm certs check-expiration",
            returncode=1,
            stderr="kubeadm not found",
        )
        # Also fail the openssl fallback
        mock_pool.add_result(
            r"for f in",
            returncode=1,
            stdout="",
            stderr="no certs found",
        )

        result = await tools["dr_certs_check_expiration"](node="cp-1", ctx=mock_context)
        assert result["success"] is False


class TestDrCertsInspect:
    async def test_inspect_success(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"openssl x509.*-text",
            stdout="Certificate:\n  Issuer: CN=kubernetes\n  Subject: CN=kube-apiserver",
        )
        mock_pool.add_result(
            r"openssl x509.*-startdate",
            stdout="notBefore=Jan 1 00:00:00 2024\nnotAfter=Jan 1 00:00:00 2025",
        )

        result = await tools["dr_certs_inspect"](
            node="cp-1", cert_path="/etc/kubernetes/pki/apiserver.crt", ctx=mock_context
        )
        assert result["success"] is True
        assert "kubernetes" in result["full_output"]


class TestDrCertsInspectAll:
    async def test_inspect_all(self, mock_context, mock_pool, tools):
        mock_pool.add_result(
            r"for f in",
            stdout="apiserver.crt|Jan 01 2026|CN=kube-apiserver\nca.crt|Jan 01 2034|CN=kubernetes",
        )

        result = await tools["dr_certs_inspect_all"](node="cp-1", ctx=mock_context)
        assert result["success"] is True
        assert len(result["certificates"]) == 2


class TestDrCertsRenewAll:
    async def test_renew_blocked_readonly(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/kubeadm")
        mock_pool.add_result(r"mkdir -p.*test -w", stdout="writable")
        mock_pool.add_result(r"df -m", stdout="5000")

        result = await tools["dr_certs_renew_all"](node="cp-1", ctx=mock_context)
        assert result["success"] is False

    async def test_renew_blocked_no_confirm(self, readwrite_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/kubeadm")
        mock_pool.add_result(r"mkdir -p.*test -w", stdout="writable")
        mock_pool.add_result(r"df -m", stdout="5000")

        result = await tools["dr_certs_renew_all"](
            node="cp-1", confirm=False, ctx=readwrite_context
        )
        assert result["success"] is False
        assert "confirm" in result["error"].lower()


class TestDrCertsRenewSingle:
    async def test_invalid_cert_name(self, mock_context, tools):
        result = await tools["dr_certs_renew_single"](
            node="cp-1", cert_name="invalid-cert", ctx=mock_context
        )
        assert result["success"] is False
        assert "Invalid cert name" in result["error"]

    async def test_renew_blocked_readonly(self, mock_context, mock_pool, tools):
        mock_pool.add_result(r"echo ok", stdout="ok\n")
        mock_pool.add_result(r"which|command", stdout="/usr/bin/kubeadm")
        mock_pool.add_result(r"mkdir -p.*test -w", stdout="writable")
        mock_pool.add_result(r"df -m", stdout="5000")

        result = await tools["dr_certs_renew_single"](
            node="cp-1", cert_name="apiserver", ctx=mock_context
        )
        assert result["success"] is False


class TestDrCertsBackup:
    async def test_backup_blocked_readonly(self, mock_context, tools):
        result = await tools["dr_certs_backup"](node="cp-1", ctx=mock_context)
        assert result["success"] is False
        assert "read-only" in result["error"]

    async def test_backup_success(self, readwrite_context, mock_pool, tools):
        mock_pool.add_result(r"tar czf", stdout="")

        result = await tools["dr_certs_backup"](node="cp-1", ctx=readwrite_context)
        assert result["success"] is True
        assert result["backup_path"] is not None


class TestKubesprayCerts:
    """Test certificate tools with kubespray config (.pem files, script cert management)."""

    async def test_check_expiration_fallback(self, kubespray_context, mock_pool, tools):
        """When kubeadm fails, should fall back to openssl inspection."""
        mock_pool.add_result(
            r"kubeadm certs check-expiration",
            returncode=1,
            stderr="kubeadm not found",
        )
        mock_pool.add_result(
            r"for f in",
            stdout="apiserver.pem: Jan 01 2027\nca.pem: Jan 01 2034",
        )

        result = await tools["dr_certs_check_expiration"](node="cp-1", ctx=kubespray_context)
        assert result["success"] is True
        assert "openssl" in result.get("note", "").lower()

    async def test_inspect_all_finds_pem(self, kubespray_context, mock_pool, tools):
        """inspect_all should find .pem files in kubespray paths."""
        mock_pool.add_result(
            r"for f in",
            stdout="apiserver.pem|Jan 01 2027|CN=kube-apiserver\nca.pem|Jan 01 2034|CN=kubernetes",
        )

        result = await tools["dr_certs_inspect_all"](node="cp-1", ctx=kubespray_context)
        assert result["success"] is True
        assert len(result["certificates"]) == 2
        assert any("pem" in c["file"] for c in result["certificates"])

    async def test_renew_all_blocked_script_management(self, kubespray_context, tools):
        """Renew should fail with helpful message when cert_management is 'script'."""
        result = await tools["dr_certs_renew_all"](node="cp-1", ctx=kubespray_context)
        assert result["success"] is False
        assert "script" in result["error"]
        assert "kubespray" in result.get("hint", "").lower()

    async def test_renew_single_blocked_script_management(self, kubespray_context, tools):
        """Renew single should also fail for script management."""
        result = await tools["dr_certs_renew_single"](
            node="cp-1", cert_name="apiserver", ctx=kubespray_context
        )
        assert result["success"] is False
        assert "script" in result["error"]
