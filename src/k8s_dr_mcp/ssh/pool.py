"""AsyncSSH connection pool with bastion tunneling support."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import asyncssh

from k8s_dr_mcp.models.cluster import BastionConfig, ClusterConfig, NodeConfig, SSHDefaults

logger = logging.getLogger("k8s-dr-mcp.ssh")


@dataclass
class CommandResult:
    """Result of a remote command execution."""

    node: str
    command: str
    returncode: int
    stdout: str
    stderr: str

    @property
    def success(self) -> bool:
        return self.returncode == 0


@dataclass
class CommandError:
    """Error result when SSH connection or command fails."""

    node: str
    command: str
    error: str
    returncode: int = -1
    stdout: str = ""
    stderr: str = ""

    @property
    def success(self) -> bool:
        return False


class SSHConnectionPool:
    """Manages persistent SSH connections to cluster nodes."""

    def __init__(
        self,
        cluster: ClusterConfig,
        ssh_defaults: SSHDefaults,
        bastion: BastionConfig | None = None,
    ):
        self._cluster = cluster
        self._ssh_defaults = ssh_defaults
        self._bastion = bastion
        self._connections: dict[str, asyncssh.SSHClientConnection] = {}
        self._bastion_conn: asyncssh.SSHClientConnection | None = None
        self._lock = asyncio.Lock()

    def _resolve_node(self, node_name: str) -> NodeConfig:
        """Resolve a node name to its configuration."""
        node = self._cluster.find_node(node_name)
        if node is None:
            raise ValueError(
                f"Node '{node_name}' not found. "
                f"Available: {[n.name for n in self._cluster.get_all_nodes()]}"
            )
        return node

    def _expand_key_path(self, key_path: str) -> str:
        """Expand ~ and resolve key path."""
        return str(Path(key_path).expanduser())

    def _get_known_hosts(self) -> Any:
        """Get known_hosts setting. Returns None to skip verification if configured."""
        from k8s_dr_mcp.config import get_settings

        settings = get_settings()
        if settings.ssh_known_hosts.lower() == "none":
            return None
        path = Path(settings.ssh_known_hosts).expanduser()
        if path.exists():
            return str(path)
        return None

    async def _get_bastion(self) -> asyncssh.SSHClientConnection | None:
        """Get or create bastion/jump host connection."""
        if not self._bastion or not self._bastion.host:
            return None

        if self._bastion_conn is not None:
            try:
                # Test if connection is still alive
                await self._bastion_conn.run("true", check=False, timeout=5)
                return self._bastion_conn
            except Exception:  # noqa: BLE001 - liveness probe: any failure means reconnect
                self._bastion_conn = None

        logger.info(f"Connecting to bastion {self._bastion.host}:{self._bastion.port}")
        self._bastion_conn = await asyncssh.connect(
            host=self._bastion.host,
            port=self._bastion.port,
            username=self._bastion.user or self._ssh_defaults.user,
            client_keys=[self._expand_key_path(
                self._bastion.key_path or self._ssh_defaults.key_path
            )],
            known_hosts=self._get_known_hosts(),
        )
        return self._bastion_conn

    async def get_connection(self, node_name: str) -> asyncssh.SSHClientConnection:
        """Get or create an SSH connection to a node, optionally through bastion."""
        async with self._lock:
            if node_name in self._connections:
                conn = self._connections[node_name]
                try:
                    await conn.run("true", check=False, timeout=5)
                    return conn
                except Exception:  # noqa: BLE001 - liveness probe: any failure means reconnect
                    logger.debug(f"Stale connection to {node_name}, reconnecting")
                    del self._connections[node_name]

            node = self._resolve_node(node_name)
            bastion = await self._get_bastion()

            ssh_user = node.ssh_user or self._ssh_defaults.user
            ssh_key = self._expand_key_path(
                node.ssh_key_path or self._ssh_defaults.key_path
            )
            ssh_port = self._ssh_defaults.port

            connect_kwargs: dict[str, Any] = {
                "host": node.host,
                "port": ssh_port,
                "username": ssh_user,
                "client_keys": [ssh_key],
                "known_hosts": self._get_known_hosts(),
            }

            if bastion:
                connect_kwargs["tunnel"] = bastion

            logger.info(f"Connecting to {node_name} ({node.host}) as {ssh_user}")
            conn = await asyncio.wait_for(
                asyncssh.connect(**connect_kwargs),
                timeout=self._ssh_defaults.connect_timeout,
            )
            self._connections[node_name] = conn
            return conn

    async def run_on_node(
        self,
        node_name: str,
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> CommandResult | CommandError:
        """Execute a command on a node.

        Args:
            node_name: Name of the node to run the command on.
            command: Shell command to execute.
            sudo: Whether to prefix with sudo. If None, uses cluster ssh_defaults.sudo.
            timeout: Command timeout in seconds. If None, uses ssh_defaults.command_timeout.
        """
        if sudo is None:
            sudo = self._ssh_defaults.sudo
        if timeout is None:
            timeout = self._ssh_defaults.command_timeout

        if sudo:
            command = f"sudo -n {command}"

        try:
            conn = await self.get_connection(node_name)
            result = await asyncio.wait_for(
                conn.run(command, check=False),
                timeout=timeout,
            )
            return CommandResult(
                node=node_name,
                command=command,
                returncode=result.returncode or 0,
                # asyncssh returns str because the connection uses the default
                # utf-8 encoding; the bytes branch of its signature is unreachable here.
                stdout=cast(str, result.stdout or ""),
                stderr=cast(str, result.stderr or ""),
            )
        except asyncio.TimeoutError:
            return CommandError(
                node=node_name,
                command=command,
                error=f"Command timed out after {timeout}s",
            )
        except (asyncssh.Error, OSError) as e:
            return CommandError(
                node=node_name,
                command=command,
                error=str(e),
            )

    async def run_on_nodes(
        self,
        node_names: list[str],
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> dict[str, CommandResult | CommandError]:
        """Execute a command on multiple nodes in parallel."""
        tasks = {
            name: self.run_on_node(name, command, sudo=sudo, timeout=timeout)
            for name in node_names
        }
        results = {}
        for name, coro in tasks.items():
            results[name] = await coro
        return results

    async def run_on_all_control_plane(
        self,
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> dict[str, CommandResult | CommandError]:
        """Execute a command on all control plane nodes in parallel."""
        names = [n.name for n in self._cluster.control_plane]
        return await self.run_on_nodes(names, command, sudo=sudo, timeout=timeout)

    async def run_on_all_etcd(
        self,
        command: str,
        sudo: bool | None = None,
        timeout: int | None = None,
    ) -> dict[str, CommandResult | CommandError]:
        """Execute a command on all etcd nodes in parallel."""
        names = [n.name for n in self._cluster.get_etcd_nodes()]
        return await self.run_on_nodes(names, command, sudo=sudo, timeout=timeout)

    async def close_all(self) -> None:
        """Close all SSH connections."""
        for conn in self._connections.values():
            with contextlib.suppress(Exception):
                conn.close()
        self._connections.clear()

        if self._bastion_conn:
            with contextlib.suppress(Exception):
                self._bastion_conn.close()
            self._bastion_conn = None

        logger.info("All SSH connections closed")
