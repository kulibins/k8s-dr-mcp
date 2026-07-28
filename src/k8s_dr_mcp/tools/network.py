"""Network diagnostic tools for CNI, connectivity, and firewall inspection.

All tools in this module are read-only — they only inspect network state.
"""

import logging

from fastmcp import Context, FastMCP

logger = logging.getLogger("k8s-dr-mcp.network")


def register(mcp: FastMCP) -> None:
    """Register all network tools."""

    @mcp.tool
    async def dr_net_cni_config(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Inspect CNI plugin configuration files. Read-only operation.

        Lists and reads all files in the CNI config directory (/etc/cni/net.d/).

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        cni_config = cluster.paths.cni_config

        ls_result = await pool.run_on_node(node, f"ls -la {cni_config}/ 2>/dev/null")
        cat_result = await pool.run_on_node(
            node,
            f"for f in {cni_config}/*; do "
            f"  [ -f \"$f\" ] || continue; "
            f"  echo \"=== $(basename $f) ===\"; "
            f"  cat \"$f\"; echo; "
            f"done 2>/dev/null",
        )

        return {
            "success": True,
            "node": node,
            "cni_config_dir": cni_config,
            "listing": ls_result.stdout if ls_result.success else ls_result.stderr,
            "configs": cat_result.stdout if cat_result.success else cat_result.stderr,
        }

    @mcp.tool
    async def dr_net_cni_binaries(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """List installed CNI plugin binaries. Read-only operation.

        Lists all files in the CNI bin directory (/opt/cni/bin/).

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        cni_bin = cluster.paths.cni_bin

        result = await pool.run_on_node(node, f"ls -la {cni_bin}/ 2>/dev/null")

        return {
            "success": result.success,
            "node": node,
            "cni_bin_dir": cni_bin,
            "binaries": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_net_interfaces(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Show network interfaces and routing table. Read-only operation.

        Runs ip addr show and ip route show.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        addr_result = await pool.run_on_node(node, "ip addr show")
        route_result = await pool.run_on_node(node, "ip route show")

        return {
            "success": True,
            "node": node,
            "interfaces": addr_result.stdout if addr_result.success else addr_result.stderr,
            "routes": route_result.stdout if route_result.success else route_result.stderr,
        }

    @mcp.tool
    async def dr_net_connectivity(
        source_node: str,
        target_node: str,
        port: int = 6443,
        *,
        ctx: Context,
    ) -> dict:
        """Test TCP connectivity between two nodes. Read-only operation.

        Tests if source_node can reach target_node on the specified port.
        Resolves target IP from the cluster configuration.

        Args:
            source_node: Node to test from.
            target_node: Node to test connectivity to.
            port: TCP port to test. Default 6443 (API server).
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        # Resolve target IP
        target = cluster.find_node(target_node)
        if not target:
            return {
                "success": False,
                "error": f"Node '{target_node}' not found in cluster config.",
            }

        target_ip = target.ip or target.host

        cmd = (
            f"timeout 5 bash -c 'echo > /dev/tcp/{target_ip}/{port}' 2>&1 "
            f"&& echo 'CONNECTED' || echo 'FAILED'"
        )
        result = await pool.run_on_node(source_node, cmd)

        connected = "CONNECTED" in result.stdout if result.success else False

        return {
            "success": True,
            "source_node": source_node,
            "target_node": target_node,
            "target_ip": target_ip,
            "port": port,
            "connected": connected,
            "output": result.stdout.strip() if result.success else result.stderr,
        }

    @mcp.tool
    async def dr_net_firewall(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Inspect firewall rules on a node. Read-only operation.

        Checks both iptables and nftables rules.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        iptables = await pool.run_on_node(node, "iptables -L -n 2>/dev/null || echo 'iptables not available'")
        nftables = await pool.run_on_node(node, "nft list ruleset 2>/dev/null || echo 'nftables not available'")

        return {
            "success": True,
            "node": node,
            "iptables": iptables.stdout if iptables.success else iptables.stderr,
            "nftables": nftables.stdout if nftables.success else nftables.stderr,
        }

    @mcp.tool
    async def dr_net_dns(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Check DNS configuration and resolution on a node. Read-only operation.

        Reads /etc/resolv.conf and tests DNS resolution of
        kubernetes.default.svc.cluster.local.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        resolv = await pool.run_on_node(node, "cat /etc/resolv.conf")
        dns_test = await pool.run_on_node(
            node,
            "nslookup kubernetes.default.svc.cluster.local 2>/dev/null || "
            "dig kubernetes.default.svc.cluster.local 2>/dev/null || "
            "echo 'DNS lookup tools not available'",
        )

        return {
            "success": True,
            "node": node,
            "resolv_conf": resolv.stdout if resolv.success else resolv.stderr,
            "dns_lookup": dns_test.stdout if dns_test.success else dns_test.stderr,
        }

    @mcp.tool
    async def dr_net_cilium_status(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Check Cilium agent health and status. Read-only operation.

        Returns datapath mode, KVstore status, and overall agent health.
        Requires Cilium to be installed on the node.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        status = await pool.run_on_node(
            node, "cilium status --brief 2>/dev/null || echo 'cilium CLI not found'"
        )
        version = await pool.run_on_node(node, "cilium version 2>/dev/null || true")

        return {
            "success": True,
            "node": node,
            "status": status.stdout if status.success else status.stderr,
            "version": version.stdout.strip() if version.success else None,
        }

    @mcp.tool
    async def dr_net_cilium_connectivity(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """Run a quick Cilium connectivity test. Read-only operation.

        Runs cilium connectivity test in single-node mode for a fast check.
        This may take 30-60 seconds.

        Args:
            node: Node name to test.
        """
        pool = ctx.lifespan_context["pool"]

        result = await pool.run_on_node(
            node,
            "cilium connectivity test --single-node 2>&1 || echo 'connectivity test failed'",
            timeout=120,
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout if result.success else result.stderr,
        }

    @mcp.tool
    async def dr_net_hubble_status(
        node: str,
        last_flows: int = 20,
        *,
        ctx: Context,
    ) -> dict:
        """Check Hubble relay health and recent flow events. Read-only operation.

        Hubble is Cilium's observability layer. Shows relay status
        and the most recent network flow events.

        Args:
            node: Node name to check.
            last_flows: Number of recent flows to retrieve. Default 20.
        """
        pool = ctx.lifespan_context["pool"]

        status = await pool.run_on_node(
            node, "hubble status 2>/dev/null || echo 'hubble CLI not found'"
        )
        flows = await pool.run_on_node(
            node,
            f"hubble observe --last {last_flows} 2>/dev/null || echo 'hubble observe not available'",
        )

        return {
            "success": True,
            "node": node,
            "hubble_status": status.stdout if status.success else status.stderr,
            "recent_flows": flows.stdout if flows.success else flows.stderr,
        }
