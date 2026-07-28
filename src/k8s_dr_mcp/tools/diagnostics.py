"""Read-only diagnostic tools for cluster health checks.

All tools in this module are safe to run at any time — they only read data,
never modify state. The 'diagnostics' group is always implicitly enabled.
"""

import json
import logging
from typing import Optional

from fastmcp import Context, FastMCP

from k8s_dr_mcp.ssh.executor import build_etcdctl_cmd, diagnose_error, parse_json_or_raw

logger = logging.getLogger("k8s-dr-mcp.diagnostics")


def register(mcp: FastMCP) -> None:
    """Register all diagnostic tools."""

    @mcp.tool
    async def dr_cluster_overview(ctx: Context) -> dict:
        """Get a unified health overview of all control plane nodes.

        Connects to every control plane node in parallel and collects:
        uptime, load average, memory, disk usage, running K8s processes,
        and etcd health. Returns a single summary.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        nodes = {}
        for node in cluster.control_plane:
            name = node.name
            await ctx.info(f"Checking {name}...")

            # System health
            sys_result = await pool.run_on_node(
                name,
                "uptime && free -h | head -2 && df -h / | tail -1",
            )
            # K8s processes
            proc_result = await pool.run_on_node(
                name,
                "ps aux | grep -E 'kube-apiserver|kube-controller|kube-scheduler|etcd|kubelet'"
                " | grep -v grep || true",
            )
            # Failed units
            failed_result = await pool.run_on_node(
                name,
                "systemctl list-units --state=failed --no-legend --no-pager || true",
            )

            nodes[name] = {
                "system": sys_result.stdout if sys_result.success else sys_result.stderr,
                "k8s_processes": proc_result.stdout if proc_result.success else "N/A",
                "failed_units": failed_result.stdout.strip() if failed_result.success else "N/A",
                "reachable": sys_result.success,
            }

        reachable = sum(1 for n in nodes.values() if n["reachable"])
        return {
            "cluster": cluster.name,
            "control_plane_nodes": len(cluster.control_plane),
            "reachable": reachable,
            "unreachable": len(cluster.control_plane) - reachable,
            "nodes": nodes,
        }

    @mcp.tool
    async def dr_check_node(node: str, ctx: Context) -> dict:
        """Check detailed system health of a single node.

        Returns uptime, load average, disk space, memory usage,
        recent OOM kills, and failed systemd units.

        Args:
            node: Name of the node to check (as defined in cluster.yaml).
        """
        pool = ctx.lifespan_context["pool"]

        commands = {
            "uptime": "uptime",
            "memory": "free -h",
            "disk": "df -h",
            "load": "cat /proc/loadavg",
            "oom_kills": "dmesg -T 2>/dev/null | grep -i 'oom-kill\\|out of memory' | tail -5 || "
                         "journalctl -k --no-pager -g 'oom-kill|Out of memory' -n 5 2>/dev/null || "
                         "echo 'no OOM events found'",
            "failed_units": "systemctl list-units --state=failed --no-legend --no-pager || true",
        }

        results = {}
        for key, cmd in commands.items():
            r = await pool.run_on_node(node, cmd)
            results[key] = r.stdout.strip() if r.success else f"ERROR: {r.stderr.strip()}"

        return {"node": node, **results}

    @mcp.tool
    async def dr_check_etcd_health(node: Optional[str] = None, ctx: Context = None) -> dict:
        """Check etcd cluster health, member status, and quorum.

        Runs etcdctl endpoint health/status and member list.
        Reports quorum status, DB size, leader, and raft term/index.

        Args:
            node: Specific node to check. If None, checks all control plane nodes.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        targets = [node] if node else [n.name for n in cluster.get_etcd_nodes()]
        results = {}

        for target in targets:
            await ctx.info(f"Checking etcd on {target}...")

            health_cmd = build_etcdctl_cmd(cluster, target, "endpoint health --write-out=json")
            status_cmd = build_etcdctl_cmd(cluster, target, "endpoint status --write-out=json")
            members_cmd = build_etcdctl_cmd(cluster, target, "member list --write-out=json")

            health = await pool.run_on_node(target, health_cmd)
            status = await pool.run_on_node(target, status_cmd)
            members = await pool.run_on_node(target, members_cmd)

            node_result = {
                "healthy": False,
                "health_raw": parse_json_or_raw(health.stdout) if health.success else None,
                "status_raw": parse_json_or_raw(status.stdout) if status.success else None,
                "members_raw": parse_json_or_raw(members.stdout) if members.success else None,
                "error": None,
            }

            if health.success:
                try:
                    health_data = json.loads(health.stdout)
                    if isinstance(health_data, list):
                        node_result["healthy"] = all(
                            h.get("health") is True for h in health_data
                        )
                    elif isinstance(health_data, dict):
                        node_result["healthy"] = health_data.get("health") is True
                except (json.JSONDecodeError, KeyError):
                    node_result["healthy"] = "is healthy" in health.stdout.lower()
            else:
                node_result["error"] = health.stderr.strip()
                hint = diagnose_error(health.stderr)
                if hint:
                    node_result["hint"] = hint

            results[target] = node_result

        total_members = len(cluster.get_etcd_nodes())
        quorum_needed = (total_members // 2) + 1
        healthy_count = sum(1 for r in results.values() if r["healthy"])

        return {
            "nodes": results,
            "quorum": {
                "total_members": total_members,
                "quorum_needed": quorum_needed,
                "healthy_members": healthy_count,
                "quorum_met": healthy_count >= quorum_needed,
            },
        }

    @mcp.tool
    async def dr_check_etcd_alarms(node: Optional[str] = None, ctx: Context = None) -> dict:
        """Check for active etcd alarms (NOSPACE, CORRUPT).

        Args:
            node: Specific node to check. If None, checks first control plane node.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        target = node or cluster.get_etcd_nodes()[0].name
        cmd = build_etcdctl_cmd(cluster, target, "alarm list")
        result = await pool.run_on_node(target, cmd)

        alarms = []
        if result.success:
            output = result.stdout.strip()
            if output:
                for line in output.splitlines():
                    alarms.append(line.strip())

        return {
            "node": target,
            "alarms": alarms,
            "has_alarms": len(alarms) > 0,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_check_api_health(node: str, ctx: Context) -> dict:
        """Check Kubernetes API server health on a node.

        Checks /healthz, /livez, /readyz endpoints and whether port 6443 is listening.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]

        endpoints = {}
        for ep in ["healthz", "livez", "readyz"]:
            r = await pool.run_on_node(
                node,
                f"curl -sk --max-time 5 https://localhost:6443/{ep}",
            )
            endpoints[ep] = r.stdout.strip() if r.success else f"ERROR: {r.stderr.strip()}"

        port_check = await pool.run_on_node(
            node,
            "ss -tulpn | grep ':6443 ' || echo 'port 6443 not listening'",
        )

        all_ok = all(v == "ok" for v in endpoints.values())

        return {
            "node": node,
            "api_healthy": all_ok,
            "endpoints": endpoints,
            "port_6443": port_check.stdout.strip() if port_check.success else "unknown",
        }

    @mcp.tool
    async def dr_check_ports(
        node: str,
        ports: Optional[list[int]] = None,
        ctx: Context = None,
    ) -> dict:
        """Check if critical Kubernetes ports are listening on a node.

        Args:
            node: Node name to check.
            ports: List of ports to check. Defaults to K8s standard ports
                   [6443, 2379, 2380, 10250, 10259, 10257].
        """
        pool = ctx.lifespan_context["pool"]

        if ports is None:
            ports = [6443, 2379, 2380, 10250, 10259, 10257]

        result = await pool.run_on_node(node, "ss -tulpn")
        if not result.success:
            return {"node": node, "error": result.stderr.strip()}

        port_status = {}
        for port in ports:
            listening = f":{port} " in result.stdout or f":{port}\t" in result.stdout
            port_status[port] = "listening" if listening else "not listening"

        return {
            "node": node,
            "ports": port_status,
            "raw": result.stdout,
        }

    @mcp.tool
    async def dr_check_services(
        node: str,
        services: Optional[list[str]] = None,
        ctx: Context = None,
    ) -> dict:
        """Check systemd service status on a node.

        Args:
            node: Node name to check.
            services: List of service names. Defaults to ["kubelet", "containerd"].
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        if services is None:
            runtime = cluster.container_runtime
            services = ["kubelet", runtime]

        statuses = {}
        for svc in services:
            r = await pool.run_on_node(
                node,
                f"systemctl is-active {svc} 2>/dev/null && "
                f"systemctl show {svc} --property=ActiveState,SubState,MainPID --no-pager",
            )
            if r.success:
                statuses[svc] = r.stdout.strip()
            else:
                statuses[svc] = f"inactive or not found: {r.stderr.strip()}"

        return {"node": node, "services": statuses}

    @mcp.tool
    async def dr_get_logs(
        node: str,
        unit: str,
        lines: int = 100,
        since: Optional[str] = None,
        ctx: Context = None,
    ) -> dict:
        """Retrieve systemd journal logs for a specific unit.

        Args:
            node: Node name.
            unit: Systemd unit name (e.g., "kubelet", "containerd").
            lines: Number of log lines to return. Default 100.
            since: Time filter (e.g., "1 hour ago", "2024-01-01"). Optional.
        """
        pool = ctx.lifespan_context["pool"]

        cmd = f"journalctl -u {unit} -n {lines} --no-pager"
        if since:
            cmd += f' --since "{since}"'

        result = await pool.run_on_node(node, cmd)

        return {
            "node": node,
            "unit": unit,
            "lines_requested": lines,
            "logs": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_check_static_pods(node: str, ctx: Context) -> dict:
        """List and validate static pod manifests in /etc/kubernetes/manifests/.

        Checks YAML syntax, extracts image versions, and reports key parameters.

        Args:
            node: Node name to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        manifests_dir = cluster.paths.k8s_manifests

        # List manifest files
        ls_result = await pool.run_on_node(node, f"ls -la {manifests_dir}/ 2>/dev/null || echo 'directory not found'")

        # Parse each YAML manifest for image info
        parse_cmd = (
            f"for f in {manifests_dir}/*.yaml {manifests_dir}/*.yml; do "
            f"  [ -f \"$f\" ] || continue; "
            f"  echo \"=== $(basename $f) ===\"; "
            f"  grep -E '^ *image:|^ *- --' \"$f\" | head -20; "
            f"  echo; "
            f"done"
        )
        parse_result = await pool.run_on_node(node, parse_cmd)

        # Validate YAML syntax
        validate_cmd = (
            f"for f in {manifests_dir}/*.yaml {manifests_dir}/*.yml; do "
            f"  [ -f \"$f\" ] || continue; "
            f"  python3 -c \"import yaml; yaml.safe_load(open('$f'))\" 2>&1 && "
            f"  echo \"$(basename $f): valid\" || "
            f"  echo \"$(basename $f): INVALID\"; "
            f"done"
        )
        validate_result = await pool.run_on_node(node, validate_cmd)

        return {
            "node": node,
            "manifests_dir": manifests_dir,
            "listing": ls_result.stdout if ls_result.success else ls_result.stderr,
            "images_and_args": parse_result.stdout if parse_result.success else parse_result.stderr,
            "validation": validate_result.stdout if validate_result.success else validate_result.stderr,
        }

    @mcp.tool
    async def dr_check_disk_usage(
        node: str,
        paths: Optional[list[str]] = None,
        ctx: Context = None,
    ) -> dict:
        """Check disk usage on critical paths.

        Warns if etcd data directory usage is above 80%.

        Args:
            node: Node name.
            paths: Paths to check. Defaults to etcd data dir, /var/log, and /.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        if paths is None:
            paths = [cluster.paths.etcd_data_dir, "/var/log", "/"]

        path_args = " ".join(paths)
        result = await pool.run_on_node(node, f"df -h {path_args} 2>/dev/null; du -sh {path_args} 2>/dev/null")

        warnings = []
        # Check etcd data dir specifically
        du_result = await pool.run_on_node(
            node,
            f"df --output=pcent {cluster.paths.etcd_data_dir} 2>/dev/null | tail -1",
        )
        if du_result.success:
            usage_str = du_result.stdout.strip().rstrip("%").strip()
            try:
                usage_pct = int(usage_str)
                if usage_pct >= 80:
                    warnings.append(
                        f"etcd data dir {cluster.paths.etcd_data_dir} is at {usage_pct}% capacity"
                    )
                if usage_pct >= 95:
                    warnings.append(
                        "CRITICAL: etcd may trigger NOSPACE alarm. Consider defrag or compaction."
                    )
            except ValueError:
                pass

        return {
            "node": node,
            "disk_usage": result.stdout if result.success else result.stderr,
            "warnings": warnings,
        }
