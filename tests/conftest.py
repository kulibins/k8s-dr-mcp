"""Shared fixtures for k8s-dr-mcp tests."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from fastmcp import FastMCP

from k8s_dr_mcp.config import Settings
from k8s_dr_mcp.models.cluster import ClusterConfig, NodeConfig, PathsConfig, SSHDefaults
from k8s_dr_mcp.ssh.pool import CommandError, CommandResult


async def get_tool_fns(mcp: FastMCP) -> dict[str, Any]:
    """Extract tool functions from a FastMCP instance as a name->fn dict."""
    tools_list = await mcp.list_tools()
    result = {}
    for t in tools_list:
        tool = await mcp.get_tool(t.name)
        result[t.name] = tool.fn
    return result


@dataclass
class MockCommandResult:
    """Pre-configured command result for testing."""

    pattern: str
    node: str | None = None
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""

    @property
    def success(self) -> bool:
        return self.returncode == 0


class MockSSHPool:
    """Mock SSH connection pool that returns predefined results based on command patterns."""

    def __init__(self, results: list[MockCommandResult] | None = None):
        self._results = results or []
        self._default_result = CommandResult(
            node="unknown", command="", returncode=0, stdout="ok\n", stderr=""
        )
        self.commands_run: list[tuple[str, str]] = []

    def add_result(
        self,
        pattern: str,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        node: str | None = None,
    ) -> None:
        self._results.append(
            MockCommandResult(
                pattern=pattern,
                node=node,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )
        )

    async def run_on_node(
        self,
        node_name: str,
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> CommandResult | CommandError:
        self.commands_run.append((node_name, command))

        for r in self._results:
            if r.node and r.node != node_name:
                continue
            if re.search(r.pattern, command):
                return CommandResult(
                    node=node_name,
                    command=command,
                    returncode=r.returncode,
                    stdout=r.stdout,
                    stderr=r.stderr,
                )

        return CommandResult(
            node=node_name, command=command, returncode=0, stdout="ok\n", stderr=""
        )

    async def run_on_nodes(
        self,
        node_names: list[str],
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> dict[str, CommandResult | CommandError]:
        results = {}
        for name in node_names:
            results[name] = await self.run_on_node(name, command, sudo=sudo, timeout=timeout)
        return results

    async def run_on_all_control_plane(
        self,
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> dict[str, CommandResult | CommandError]:
        return await self.run_on_nodes(
            ["cp-1", "cp-2", "cp-3"], command, sudo=sudo, timeout=timeout
        )

    async def run_on_all_etcd(
        self,
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> dict[str, CommandResult | CommandError]:
        return await self.run_on_nodes(
            ["cp-1", "cp-2", "cp-3"], command, sudo=sudo, timeout=timeout
        )

    async def close_all(self) -> None:
        pass


@pytest.fixture
def sample_cluster() -> ClusterConfig:
    """Create a sample cluster config with 3 CP + 3 worker nodes."""
    return ClusterConfig(
        name="test-cluster",
        etcd_deployment="stacked",
        container_runtime="containerd",
        cni_plugin="calico",
        ssh_defaults=SSHDefaults(user="root", key_path="~/.ssh/id_ed25519"),
        control_plane=[
            NodeConfig(name="cp-1", host="10.0.0.11", ip="10.0.0.11", etcd_member_name="cp-1"),
            NodeConfig(name="cp-2", host="10.0.0.12", ip="10.0.0.12", etcd_member_name="cp-2"),
            NodeConfig(name="cp-3", host="10.0.0.13", ip="10.0.0.13", etcd_member_name="cp-3"),
        ],
        workers=[
            NodeConfig(name="worker-1", host="10.0.0.31", ip="10.0.0.31"),
            NodeConfig(name="worker-2", host="10.0.0.32", ip="10.0.0.32"),
            NodeConfig(name="worker-3", host="10.0.0.33", ip="10.0.0.33"),
        ],
        paths=PathsConfig(),
    )


@pytest.fixture
def kubespray_cluster() -> ClusterConfig:
    """Create a kubespray-style cluster config with host etcd and .pem certs."""
    return ClusterConfig(
        name="kubespray-cluster",
        etcd_deployment="host",
        container_runtime="containerd",
        cni_plugin="cilium",
        cert_management="script",
        ssh_defaults=SSHDefaults(user="debian", key_path="~/.ssh/id_ed25519"),
        control_plane=[
            NodeConfig(name="cp-1", host="10.0.0.11", ip="10.0.0.11", etcd_member_name="etcd1"),
            NodeConfig(name="cp-2", host="10.0.0.12", ip="10.0.0.12", etcd_member_name="etcd2"),
            NodeConfig(name="cp-3", host="10.0.0.13", ip="10.0.0.13", etcd_member_name="etcd3"),
        ],
        workers=[
            NodeConfig(name="worker-1", host="10.0.0.31", ip="10.0.0.31"),
        ],
        paths=PathsConfig(
            k8s_pki="/etc/kubernetes/ssl",
            k8s_pki_etcd="/etc/ssl/etcd/ssl",
            kubelet_config="/etc/kubernetes/kubelet-config.yaml",
            kubelet_flags="/etc/kubernetes/kubelet.env",
            etcd_cert_dir="/etc/ssl/etcd/ssl",
            etcd_ca_cert="ca.pem",
            etcd_client_cert="admin-{node}.pem",
            etcd_client_key="admin-{node}-key.pem",
            etcd_env_file="/etc/etcd.env",
        ),
    )


@pytest.fixture
def sample_settings() -> Settings:
    """Create sample settings in readonly mode."""
    return Settings(
        mode="readonly",
        log_level="DEBUG",
        cluster_config="./cluster.yaml",
        tool_groups="diagnostics,etcd,certificates,control-plane,kubelet,runtime,network,recovery",
    )


@pytest.fixture
def readwrite_settings() -> Settings:
    """Create sample settings in readwrite mode."""
    return Settings(
        mode="readwrite",
        log_level="DEBUG",
        cluster_config="./cluster.yaml",
    )


@pytest.fixture
def mock_pool() -> MockSSHPool:
    """Create a mock SSH pool with no pre-configured results."""
    return MockSSHPool()


@pytest.fixture
def mock_context(
    mock_pool: MockSSHPool,
    sample_cluster: ClusterConfig,
    sample_settings: Settings,
) -> MagicMock:
    """Create a mock MCP Context with lifespan_context."""
    ctx = MagicMock()
    ctx.lifespan_context = {
        "pool": mock_pool,
        "cluster": sample_cluster,
        "settings": sample_settings,
    }
    ctx.info = AsyncMock()
    return ctx


@pytest.fixture
def readwrite_context(
    mock_pool: MockSSHPool,
    sample_cluster: ClusterConfig,
    readwrite_settings: Settings,
) -> MagicMock:
    """Create a mock MCP Context in readwrite mode."""
    ctx = MagicMock()
    ctx.lifespan_context = {
        "pool": mock_pool,
        "cluster": sample_cluster,
        "settings": readwrite_settings,
    }
    ctx.info = AsyncMock()
    return ctx


@pytest.fixture
def kubespray_context(
    mock_pool: MockSSHPool,
    kubespray_cluster: ClusterConfig,
    sample_settings: Settings,
) -> MagicMock:
    """Create a mock MCP Context with kubespray cluster config (readonly)."""
    ctx = MagicMock()
    ctx.lifespan_context = {
        "pool": mock_pool,
        "cluster": kubespray_cluster,
        "settings": sample_settings,
    }
    ctx.info = AsyncMock()
    return ctx


@pytest.fixture
def kubespray_readwrite_context(
    mock_pool: MockSSHPool,
    kubespray_cluster: ClusterConfig,
    readwrite_settings: Settings,
) -> MagicMock:
    """Create a mock MCP Context with kubespray cluster config (readwrite)."""
    ctx = MagicMock()
    ctx.lifespan_context = {
        "pool": mock_pool,
        "cluster": kubespray_cluster,
        "settings": readwrite_settings,
    }
    ctx.info = AsyncMock()
    return ctx
