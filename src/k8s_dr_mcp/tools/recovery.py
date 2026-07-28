"""Multi-step disaster recovery workflow tools.

These tools orchestrate complex recovery procedures by combining
lower-level operations (certs, etcd, control plane) into cohesive
workflows with step-by-step progress reporting.
"""

import asyncio
import logging
import time
from typing import Any

from fastmcp import Context, FastMCP

from k8s_dr_mcp.safety.audit import audit_log
from k8s_dr_mcp.safety.backup import backup_etcd_data, backup_pki
from k8s_dr_mcp.safety.gates import run_safety_gates
from k8s_dr_mcp.safety.preflight import (
    run_cert_renew_preflight,
    run_etcd_restore_preflight,
    run_generic_preflight,
)
from k8s_dr_mcp.ssh.executor import build_etcdctl_cmd, diagnose_error

logger = logging.getLogger("k8s-dr-mcp.recovery")


async def _stop_etcd(pool, cluster, node: str, manifests: str) -> None:
    """Stop etcd on a node using the appropriate method for the deployment type."""
    if cluster.is_host_etcd:
        await pool.run_on_node(node, "systemctl stop etcd")
    else:
        src = f"{manifests}/etcd.yaml"
        dst = "/tmp/etcd.yaml.dr-backup"
        await pool.run_on_node(node, f"mv {src} {dst} 2>/dev/null || true")


async def _start_etcd(pool, cluster, node: str, manifests: str) -> None:
    """Start etcd on a node using the appropriate method for the deployment type."""
    if cluster.is_host_etcd:
        await pool.run_on_node(node, "systemctl start etcd")
    else:
        src = "/tmp/etcd.yaml.dr-backup"
        dst = f"{manifests}/etcd.yaml"
        await pool.run_on_node(node, f"mv {src} {dst} 2>/dev/null || true")


def register(mcp: FastMCP) -> None:
    """Register all recovery workflow tools."""

    @mcp.tool
    async def dr_recover_expired_certs(
        nodes: list[str] | None = None,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Recover from expired certificates on control plane nodes.

        Multi-step workflow for each node:
        1. Check certificate expiry
        2. Backup PKI directory
        3. Renew all certificates with kubeadm
        4. Restart all control plane components
        5. Verify API server health

        Args:
            nodes: List of control plane nodes. If None, all CP nodes.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if nodes is None:
            nodes = [n.name for n in cluster.control_plane]

        description = (
            f"Recover expired certificates on {', '.join(nodes)}. "
            "For each node: backup PKI → renew all certs → restart control plane → verify."
        )

        preflight = await run_cert_renew_preflight(pool, cluster, nodes[0])
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        node_results = {}
        manifests = cluster.paths.k8s_manifests

        for node in nodes:
            await ctx.info(f"=== Processing {node} ===")
            steps_completed = []

            # Step 1: Check current expiry
            await ctx.info(f"Step 1: Checking certificate expiry on {node}...")
            await pool.run_on_node(node, "kubeadm certs check-expiration 2>&1")
            steps_completed.append("check_expiry")

            # Step 2: Backup PKI
            await ctx.info(f"Step 2: Backing up PKI on {node}...")
            backup_ok, backup_path = await backup_pki(pool, node, cluster.paths.k8s_pki)
            if not backup_ok:
                node_results[node] = {
                    "success": False,
                    "error": "PKI backup failed",
                    "steps_completed": steps_completed,
                }
                continue
            steps_completed.append("backup_pki")

            # Step 3: Renew all certificates
            await ctx.info(f"Step 3: Renewing all certificates on {node}...")
            renew = await pool.run_on_node(node, "kubeadm certs renew all")
            if not renew.success:
                node_results[node] = {
                    "success": False,
                    "error": f"Cert renewal failed: {renew.stderr.strip()}",
                    "backup_path": backup_path,
                    "steps_completed": steps_completed,
                }
                continue
            steps_completed.append("renew_certs")

            # Step 4: Restart all control plane components
            await ctx.info(f"Step 4: Restarting control plane components on {node}...")
            restart_order = ["etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler"]
            for component in restart_order:
                if component == "etcd" and cluster.is_host_etcd:
                    await pool.run_on_node(node, "systemctl restart etcd")
                    await asyncio.sleep(5)
                    continue

                manifest_path = f"{manifests}/{component}.yaml"
                tmp_path = f"/tmp/{component}.yaml.dr-backup"

                exists = await pool.run_on_node(
                    node, f"test -f {manifest_path} && echo yes || echo no"
                )
                if "no" in exists.stdout:
                    continue

                await pool.run_on_node(node, f"mv {manifest_path} {tmp_path}")
                await asyncio.sleep(5)
                await pool.run_on_node(node, f"mv {tmp_path} {manifest_path}")
                await asyncio.sleep(5)

            steps_completed.append("restart_components")

            # Step 5: Wait for API to come up and verify
            await ctx.info(f"Step 5: Verifying API health on {node}...")
            await asyncio.sleep(15)
            api_ok = False
            for _ in range(10):
                health = await pool.run_on_node(
                    node, "curl -sk --max-time 5 https://localhost:6443/healthz"
                )
                if health.success and health.stdout.strip() == "ok":
                    api_ok = True
                    break
                await asyncio.sleep(5)
            steps_completed.append("verify_api")

            node_results[node] = {
                "success": api_ok,
                "backup_path": backup_path,
                "steps_completed": steps_completed,
                "api_healthy": api_ok,
                "renew_output": renew.stdout if renew.success else None,
            }

        audit_log(
            tool="dr_recover_expired_certs",
            mode=settings.mode,
            confirm=True,
            params={"nodes": nodes},
        )

        all_ok = all(r.get("success", False) for r in node_results.values())
        return {
            "success": all_ok,
            "nodes": node_results,
        }

    @mcp.tool
    async def dr_recover_etcd_single(
        node: str,
        snapshot_path: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Restore etcd from a snapshot on a single node.

        Multi-step workflow:
        1. Stop etcd and kube-apiserver (move manifests)
        2. Backup current etcd data directory
        3. Restore snapshot with etcdutl
        4. Move restored data to etcd data directory
        5. Start etcd and kube-apiserver (restore manifests)
        6. Verify etcd health

        Args:
            node: Node to restore on.
            snapshot_path: Path to the etcd snapshot file on the node.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]
        manifests = cluster.paths.k8s_manifests
        data_dir = cluster.paths.etcd_data_dir

        description = (
            f"Restore etcd from {snapshot_path} on {node}. "
            "This will stop etcd+apiserver, restore the snapshot, then restart."
        )

        preflight = await run_etcd_restore_preflight(pool, cluster, node, snapshot_path)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        steps_completed = []

        # Step 1: Stop etcd and apiserver
        await ctx.info("Step 1: Stopping etcd and kube-apiserver...")
        # Stop apiserver first (always via manifest move)
        await pool.run_on_node(
            node, f"mv {manifests}/kube-apiserver.yaml /tmp/kube-apiserver.yaml.dr-backup 2>/dev/null || true"
        )
        # Stop etcd (systemctl or manifest move)
        await _stop_etcd(pool, cluster, node, manifests)

        # Wait for containers to stop
        for _ in range(15):
            check = await pool.run_on_node(
                node, "crictl ps 2>/dev/null | grep -E 'etcd|kube-apiserver' || true"
            )
            if check.success and not check.stdout.strip():
                break
            await asyncio.sleep(2)
        steps_completed.append("stop_components")

        # Step 2: Backup current data
        await ctx.info("Step 2: Backing up current etcd data...")
        backup_ok, backup_path = await backup_etcd_data(
            pool, node, data_dir, cluster.paths.etcd_backup_dir
        )
        if not backup_ok:
            # Restore components before returning
            await _start_etcd(pool, cluster, node, manifests)
            await pool.run_on_node(
                node, f"mv /tmp/kube-apiserver.yaml.dr-backup {manifests}/kube-apiserver.yaml 2>/dev/null || true"
            )
            return {
                "success": False,
                "error": "Failed to backup etcd data",
                "steps_completed": steps_completed,
            }
        steps_completed.append("backup_data")

        # Step 3: Restore snapshot
        await ctx.info("Step 3: Restoring etcd snapshot...")
        # Get member name from cluster config
        node_config = cluster.find_node(node)
        member_name = (node_config.etcd_member_name if node_config and node_config.etcd_member_name
                       else node)
        node_ip = node_config.ip or node_config.host if node_config else "127.0.0.1"

        restore_dir = f"{data_dir}.restore-tmp"
        cmd = (
            f"etcdutl snapshot restore {snapshot_path}"
            f" --name={member_name}"
            f" --data-dir={restore_dir}"
            f" --initial-cluster={member_name}=https://{node_ip}:2380"
            f" --initial-advertise-peer-urls=https://{node_ip}:2380"
            f" --bump-revision=1000"
            f" --mark-compacted"
        )
        result = await pool.run_on_node(node, cmd, timeout=300)
        if not result.success:
            # Restore components before returning
            await _start_etcd(pool, cluster, node, manifests)
            await pool.run_on_node(
                node, f"mv /tmp/kube-apiserver.yaml.dr-backup {manifests}/kube-apiserver.yaml 2>/dev/null || true"
            )
            return {
                "success": False,
                "error": f"Snapshot restore failed: {result.stderr.strip()}",
                "hint": diagnose_error(result.stderr),
                "backup_path": backup_path,
                "steps_completed": steps_completed,
            }
        steps_completed.append("restore_snapshot")

        # Step 4: Move restored data
        await ctx.info("Step 4: Moving restored data to final location...")
        move_cmd = f"rm -rf {data_dir} && mv {restore_dir} {data_dir}"
        move = await pool.run_on_node(node, move_cmd)
        if not move.success:
            await _start_etcd(pool, cluster, node, manifests)
            await pool.run_on_node(
                node, f"mv /tmp/kube-apiserver.yaml.dr-backup {manifests}/kube-apiserver.yaml 2>/dev/null || true"
            )
            return {
                "success": False,
                "error": f"Failed to move restored data: {move.stderr.strip()}",
                "backup_path": backup_path,
                "steps_completed": steps_completed,
            }
        steps_completed.append("move_data")

        # Step 5: Start etcd and kube-apiserver
        await ctx.info("Step 5: Starting etcd and kube-apiserver...")
        await _start_etcd(pool, cluster, node, manifests)
        await pool.run_on_node(
            node, f"mv /tmp/kube-apiserver.yaml.dr-backup {manifests}/kube-apiserver.yaml 2>/dev/null || true"
        )
        steps_completed.append("start_components")

        # Step 6: Verify etcd health
        await ctx.info("Step 6: Verifying etcd health...")
        await asyncio.sleep(15)
        health_cmd = build_etcdctl_cmd(cluster, node, "endpoint health")
        healthy = False
        for _ in range(10):
            health = await pool.run_on_node(node, health_cmd)
            if health.success and "is healthy" in health.stdout.lower():
                healthy = True
                break
            await asyncio.sleep(5)
        steps_completed.append("verify_health")

        audit_log(
            tool="dr_recover_etcd_single",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"snapshot_path": snapshot_path},
            backup_path=backup_path,
        )

        return {
            "success": healthy,
            "node": node,
            "snapshot_path": snapshot_path,
            "backup_path": backup_path,
            "etcd_healthy": healthy,
            "steps_completed": steps_completed,
        }

    @mcp.tool
    async def dr_recover_etcd_cluster(
        snapshot_path: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Restore etcd from a snapshot on ALL control plane nodes.

        Similar to dr_recover_etcd_single but runs on all CP nodes with
        correct --initial-cluster configuration for each member.

        Args:
            snapshot_path: Path to the etcd snapshot file (must exist on all nodes).
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]
        manifests = cluster.paths.k8s_manifests
        data_dir = cluster.paths.etcd_data_dir

        etcd_nodes = cluster.get_etcd_nodes()
        node_names = [n.name for n in etcd_nodes]

        description = (
            f"Restore etcd cluster from {snapshot_path} on ALL nodes: {', '.join(node_names)}. "
            "This will stop etcd+apiserver on all nodes, restore, and restart."
        )

        preflight = await run_etcd_restore_preflight(pool, cluster, node_names[0], snapshot_path)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        # Build initial-cluster string
        initial_cluster_parts = []
        for n in etcd_nodes:
            member_name = n.etcd_member_name or n.name
            ip = n.ip or n.host
            initial_cluster_parts.append(f"{member_name}=https://{ip}:2380")
        initial_cluster = ",".join(initial_cluster_parts)

        # Step 1: Stop etcd and apiserver on all nodes
        await ctx.info("Step 1: Stopping etcd and kube-apiserver on all nodes...")
        for name in node_names:
            await pool.run_on_node(
                name, f"mv {manifests}/kube-apiserver.yaml /tmp/kube-apiserver.yaml.dr-backup 2>/dev/null || true"
            )
            await _stop_etcd(pool, cluster, name, manifests)

        await asyncio.sleep(15)

        # Step 2: Backup and restore on each node
        node_results = {}
        for n in etcd_nodes:
            name = n.name
            member_name = n.etcd_member_name or n.name
            ip = n.ip or n.host

            await ctx.info(f"Step 2: Restoring on {name}...")

            # Backup
            _backup_ok, backup_path = await backup_etcd_data(
                pool, name, data_dir, cluster.paths.etcd_backup_dir
            )

            # Restore
            restore_dir = f"{data_dir}.restore-tmp"
            cmd = (
                f"etcdutl snapshot restore {snapshot_path}"
                f" --name={member_name}"
                f" --data-dir={restore_dir}"
                f" --initial-cluster={initial_cluster}"
                f" --initial-advertise-peer-urls=https://{ip}:2380"
                f" --bump-revision=1000"
                f" --mark-compacted"
            )
            result = await pool.run_on_node(name, cmd, timeout=300)
            if not result.success:
                node_results[name] = {
                    "success": False,
                    "error": result.stderr.strip(),
                    "backup_path": backup_path,
                }
                continue

            # Move data
            move = await pool.run_on_node(name, f"rm -rf {data_dir} && mv {restore_dir} {data_dir}")
            node_results[name] = {
                "success": move.success,
                "backup_path": backup_path,
                "error": move.stderr.strip() if not move.success else None,
            }

        # Step 3: Start etcd and apiserver on all nodes
        await ctx.info("Step 3: Starting etcd and kube-apiserver on all nodes...")
        for name in node_names:
            await _start_etcd(pool, cluster, name, manifests)
            await pool.run_on_node(
                name, f"mv /tmp/kube-apiserver.yaml.dr-backup {manifests}/kube-apiserver.yaml 2>/dev/null || true"
            )

        # Step 4: Verify health
        await ctx.info("Step 4: Verifying etcd cluster health...")
        await asyncio.sleep(20)
        health_cmd = build_etcdctl_cmd(cluster, node_names[0], "endpoint health")
        health = await pool.run_on_node(node_names[0], health_cmd)

        audit_log(
            tool="dr_recover_etcd_cluster",
            mode=settings.mode,
            confirm=True,
            params={"snapshot_path": snapshot_path, "nodes": node_names},
        )

        all_restored = all(r.get("success", False) for r in node_results.values())

        return {
            "success": all_restored and health.success,
            "initial_cluster": initial_cluster,
            "nodes": node_results,
            "etcd_health": health.stdout.strip() if health.success else health.stderr,
        }

    @mcp.tool
    async def dr_recover_quorum_loss(
        surviving_node: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Recover from total etcd quorum loss using a surviving member.

        Multi-step workflow:
        1. Take snapshot of surviving member
        2. Force new single-member cluster
        3. Verify etcd health
        4. List remaining members for cleanup

        Args:
            surviving_node: The surviving etcd member node.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]
        manifests = cluster.paths.k8s_manifests

        description = (
            f"Recover etcd quorum using {surviving_node} as sole member. "
            "This will force a new single-member cluster. "
            "Other members will need to be re-added afterwards."
        )

        preflight = await run_generic_preflight(pool, surviving_node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        steps_completed = []

        # Step 1: Take safety snapshot
        await ctx.info("Step 1: Taking safety snapshot...")
        ts = int(time.time())
        snapshot_path = f"{cluster.paths.etcd_backup_dir}/snapshot-quorum-recovery-{ts}.db"
        await pool.run_on_node(surviving_node, f"mkdir -p {cluster.paths.etcd_backup_dir}")
        snap_cmd = build_etcdctl_cmd(cluster, surviving_node, f"snapshot save {snapshot_path}")
        snap = await pool.run_on_node(surviving_node, snap_cmd, timeout=300)
        if snap.success:
            steps_completed.append("snapshot")
        else:
            await ctx.info("Warning: Snapshot failed (etcd may be unhealthy). Continuing...")

        if cluster.is_host_etcd:
            # Host-mode etcd: modify /etc/etcd.env
            env_file = cluster.paths.etcd_env_file or "/etc/etcd.env"

            await ctx.info(f"Step 2: Backing up {env_file}...")
            await pool.run_on_node(surviving_node, f"cp {env_file} {env_file}.backup-quorum-recovery")
            steps_completed.append("backup_config")

            await ctx.info("Step 3: Adding ETCD_FORCE_NEW_CLUSTER=true...")
            add_flag = await pool.run_on_node(
                surviving_node, f"echo 'ETCD_FORCE_NEW_CLUSTER=true' >> {env_file}"
            )
            if not add_flag.success:
                return {
                    "success": False,
                    "error": f"Failed to modify env file: {add_flag.stderr.strip()}",
                    "steps_completed": steps_completed,
                }
            steps_completed.append("add_force_flag")

            await ctx.info("Step 4: Restarting etcd service (30s)...")
            await pool.run_on_node(surviving_node, "systemctl restart etcd")
            await asyncio.sleep(30)

            await ctx.info("Step 5: Checking etcd health...")
            health_cmd = build_etcdctl_cmd(cluster, surviving_node, "endpoint health")
            await pool.run_on_node(surviving_node, health_cmd)
            steps_completed.append("verify_health_interim")

            await ctx.info("Step 6: Removing ETCD_FORCE_NEW_CLUSTER flag...")
            await pool.run_on_node(surviving_node, f"sed -i '/ETCD_FORCE_NEW_CLUSTER/d' {env_file}")
            steps_completed.append("remove_force_flag")

            await ctx.info("Restarting etcd without the flag...")
            await pool.run_on_node(surviving_node, "systemctl restart etcd")
            await asyncio.sleep(15)
        else:
            # Static pod mode: modify manifest
            etcd_manifest = f"{manifests}/etcd.yaml"

            await ctx.info("Step 2: Backing up etcd manifest...")
            await pool.run_on_node(
                surviving_node, f"cp {etcd_manifest} {etcd_manifest}.backup-quorum-recovery"
            )
            steps_completed.append("backup_manifest")

            await ctx.info("Step 3: Adding --force-new-cluster flag...")
            add_flag = await pool.run_on_node(
                surviving_node,
                f"sed -i '/- --initial-cluster=/a\\    - --force-new-cluster' {etcd_manifest}",
            )
            if not add_flag.success:
                return {
                    "success": False,
                    "error": f"Failed to modify etcd manifest: {add_flag.stderr.strip()}",
                    "steps_completed": steps_completed,
                }
            steps_completed.append("add_force_flag")

            await ctx.info("Step 4: Waiting for etcd to restart (30s)...")
            await asyncio.sleep(30)

            await ctx.info("Step 5: Checking etcd health...")
            health_cmd = build_etcdctl_cmd(cluster, surviving_node, "endpoint health")
            await pool.run_on_node(surviving_node, health_cmd)
            steps_completed.append("verify_health_interim")

            await ctx.info("Step 6: Removing --force-new-cluster flag...")
            await pool.run_on_node(
                surviving_node, f"sed -i '/--force-new-cluster/d' {etcd_manifest}"
            )
            steps_completed.append("remove_force_flag")

            await asyncio.sleep(15)

        # Final health check
        await ctx.info("Step 7: Final health check...")
        health_cmd = build_etcdctl_cmd(cluster, surviving_node, "endpoint health")
        final_health = await pool.run_on_node(surviving_node, health_cmd)

        # List members
        members_cmd = build_etcdctl_cmd(cluster, surviving_node, "member list")
        members = await pool.run_on_node(surviving_node, members_cmd)
        steps_completed.append("final_verify")

        audit_log(
            tool="dr_recover_quorum_loss",
            node=surviving_node,
            mode=settings.mode,
            confirm=True,
        )

        return {
            "success": final_health.success,
            "surviving_node": surviving_node,
            "snapshot_path": snapshot_path if snap.success else None,
            "etcd_health": final_health.stdout.strip() if final_health.success else final_health.stderr,
            "members": members.stdout.strip() if members.success else members.stderr,
            "steps_completed": steps_completed,
            "next_steps": (
                "etcd is now a single-member cluster. "
                "Use dr_etcd_member_add to re-add other members."
                if final_health.success
                else "Recovery may have issues. Check etcd logs with dr_kubelet_logs or dr_get_logs."
            ),
        }

    @mcp.tool
    async def dr_recover_full_cluster(
        snapshot_path: str | None = None,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Attempt full cluster recovery with automatic diagnosis.

        Multi-step workflow:
        1. Diagnose all nodes (connectivity, services, certs, etcd)
        2. Fix expired certificates if detected
        3. Restore etcd if needed (requires snapshot_path)
        4. Restart control plane components
        5. Check kubelet on all nodes
        6. Final health check

        Args:
            snapshot_path: Optional etcd snapshot for restoration.
                          Only used if etcd is unhealthy.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = (
            "Full cluster recovery: diagnose → fix certs → restore etcd (if needed) → "
            "restart control plane → verify. "
            + (f"etcd snapshot: {snapshot_path}" if snapshot_path else "No etcd snapshot provided.")
        )

        preflight = await run_generic_preflight(pool, cluster.control_plane[0].name)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        report: dict[str, Any] = {"steps": {}}
        cp_nodes = [n.name for n in cluster.control_plane]

        # Step 1: Diagnose
        await ctx.info("Step 1: Diagnosing cluster state...")
        diag = {}
        for name in cp_nodes:
            ssh_check = await pool.run_on_node(name, "echo ok", sudo=False)
            diag[name] = {"reachable": ssh_check.success}
            if ssh_check.success:
                api = await pool.run_on_node(
                    name, "curl -sk --max-time 5 https://localhost:6443/healthz"
                )
                diag[name]["api_healthy"] = api.success and api.stdout.strip() == "ok"

                etcd_cmd = build_etcdctl_cmd(cluster, name, "endpoint health")
                etcd = await pool.run_on_node(name, etcd_cmd)
                diag[name]["etcd_healthy"] = etcd.success

                certs = await pool.run_on_node(name, "kubeadm certs check-expiration 2>&1")
                diag[name]["certs_output"] = certs.stdout if certs.success else certs.stderr
                diag[name]["certs_expired"] = "expired" in (certs.stdout + certs.stderr).lower()

        report["steps"]["diagnose"] = diag

        reachable_nodes = [n for n in cp_nodes if diag.get(n, {}).get("reachable")]
        if not reachable_nodes:
            return {
                "success": False,
                "error": "No control plane nodes are reachable via SSH.",
                "diagnosis": diag,
            }

        # Step 2: Fix certs if expired
        certs_expired = any(diag.get(n, {}).get("certs_expired") for n in reachable_nodes)
        if certs_expired:
            await ctx.info("Step 2: Renewing expired certificates...")
            cert_results = {}
            for name in reachable_nodes:
                if not diag.get(name, {}).get("certs_expired"):
                    continue
                backup_ok, backup_path = await backup_pki(pool, name, cluster.paths.k8s_pki)
                renew = await pool.run_on_node(name, "kubeadm certs renew all")
                cert_results[name] = {
                    "success": renew.success,
                    "backup_path": backup_path if backup_ok else None,
                }
            report["steps"]["renew_certs"] = cert_results
        else:
            await ctx.info("Step 2: Certificates OK, skipping renewal.")

        # Step 3: Restore etcd if needed
        etcd_unhealthy = all(
            not diag.get(n, {}).get("etcd_healthy") for n in reachable_nodes
        )
        if etcd_unhealthy and snapshot_path:
            await ctx.info("Step 3: etcd unhealthy, restoring from snapshot...")
            restore_node = reachable_nodes[0]
            node_config = cluster.find_node(restore_node)
            member_name = (node_config.etcd_member_name if node_config and node_config.etcd_member_name
                           else restore_node)
            ip = node_config.ip or node_config.host if node_config else "127.0.0.1"

            manifests = cluster.paths.k8s_manifests
            data_dir = cluster.paths.etcd_data_dir

            # Stop etcd
            await _stop_etcd(pool, cluster, restore_node, manifests)
            await asyncio.sleep(10)

            # Backup + restore
            await backup_etcd_data(pool, restore_node, data_dir, cluster.paths.etcd_backup_dir)
            restore_dir = f"{data_dir}.restore-tmp"
            cmd = (
                f"etcdutl snapshot restore {snapshot_path}"
                f" --name={member_name}"
                f" --data-dir={restore_dir}"
                f" --initial-cluster={member_name}=https://{ip}:2380"
                f" --initial-advertise-peer-urls=https://{ip}:2380"
            )
            restore_result = await pool.run_on_node(restore_node, cmd, timeout=300)
            if restore_result.success:
                await pool.run_on_node(restore_node, f"rm -rf {data_dir} && mv {restore_dir} {data_dir}")

            # Start etcd
            await _start_etcd(pool, cluster, restore_node, manifests)
            report["steps"]["etcd_restore"] = {
                "node": restore_node,
                "success": restore_result.success,
            }
        elif etcd_unhealthy:
            await ctx.info("Step 3: etcd unhealthy but no snapshot provided. Skipping restore.")
            report["steps"]["etcd_restore"] = {"skipped": True, "reason": "no snapshot provided"}
        else:
            await ctx.info("Step 3: etcd healthy, skipping restore.")

        # Step 4: Restart control plane
        await ctx.info("Step 4: Restarting control plane components...")
        manifests = cluster.paths.k8s_manifests
        for name in reachable_nodes:
            for component in ["etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler"]:
                if component == "etcd" and cluster.is_host_etcd:
                    await pool.run_on_node(name, "systemctl restart etcd")
                    await asyncio.sleep(3)
                    continue
                manifest_path = f"{manifests}/{component}.yaml"
                tmp_path = f"/tmp/{component}.yaml.dr-restart"
                exists = await pool.run_on_node(
                    name, f"test -f {manifest_path} && echo yes || echo no"
                )
                if "no" in exists.stdout:
                    continue
                await pool.run_on_node(name, f"mv {manifest_path} {tmp_path}")
                await asyncio.sleep(3)
                await pool.run_on_node(name, f"mv {tmp_path} {manifest_path}")
                await asyncio.sleep(3)
        report["steps"]["restart_cp"] = "completed"

        # Step 5: Check kubelet
        await ctx.info("Step 5: Checking kubelet on all reachable nodes...")
        kubelet_status = {}
        all_nodes = [n.name for n in cluster.get_all_nodes()]
        for name in all_nodes:
            status = await pool.run_on_node(name, "systemctl is-active kubelet")
            kubelet_status[name] = status.stdout.strip() if status.success else "unreachable"
        report["steps"]["kubelet"] = kubelet_status

        # Step 6: Final health check
        await ctx.info("Step 6: Final health check...")
        await asyncio.sleep(15)
        final = {}
        for name in reachable_nodes:
            api = await pool.run_on_node(
                name, "curl -sk --max-time 5 https://localhost:6443/healthz"
            )
            final[name] = {
                "api_healthy": api.success and api.stdout.strip() == "ok",
            }
        report["steps"]["final_health"] = final

        audit_log(
            tool="dr_recover_full_cluster",
            mode=settings.mode,
            confirm=True,
            params={"snapshot_path": snapshot_path},
        )

        all_healthy = all(
            r.get("api_healthy", False) for r in final.values()
        )

        return {
            "success": all_healthy,
            "report": report,
        }

    @mcp.tool
    async def dr_generate_recovery_plan(
        *,
        ctx: Context,
    ) -> dict:
        """Generate a recovery plan by diagnosing all nodes. Read-only operation.

        Connects to all nodes, collects diagnostics, analyzes the state,
        and returns a structured recovery plan with recommended actions.
        Does NOT execute any changes.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        issues = []
        recommendations = []
        node_status = {}

        # Check all nodes
        all_nodes = cluster.get_all_nodes()
        for node in all_nodes:
            name = node.name
            await ctx.info(f"Diagnosing {name}...")

            status: dict[str, Any] = {"reachable": False}

            # SSH connectivity
            ssh = await pool.run_on_node(name, "echo ok", sudo=False)
            if not ssh.success:
                status["error"] = "SSH unreachable"
                issues.append(f"{name}: Cannot connect via SSH")
                node_status[name] = status
                continue

            status["reachable"] = True

            # System health
            uptime = await pool.run_on_node(name, "uptime")
            status["uptime"] = uptime.stdout.strip() if uptime.success else "unknown"

            mem = await pool.run_on_node(name, "free -h | head -2")
            status["memory"] = mem.stdout.strip() if mem.success else "unknown"

            disk = await pool.run_on_node(name, f"df -h / {cluster.paths.etcd_data_dir} 2>/dev/null")
            status["disk"] = disk.stdout.strip() if disk.success else "unknown"

            # Kubelet
            kubelet = await pool.run_on_node(name, "systemctl is-active kubelet")
            kubelet_active = kubelet.success and "active" in kubelet.stdout
            status["kubelet_active"] = kubelet_active
            if not kubelet_active:
                issues.append(f"{name}: kubelet is not active")
                recommendations.append(f"Restart kubelet on {name}: dr_kubelet_restart(node='{name}', confirm=True)")

            # Container runtime
            runtime = cluster.container_runtime
            rt = await pool.run_on_node(name, f"systemctl is-active {runtime}")
            rt_active = rt.success and "active" in rt.stdout
            status["runtime_active"] = rt_active
            if not rt_active:
                issues.append(f"{name}: {runtime} is not active")
                recommendations.append(f"Restart {runtime} on {name}: dr_runtime_restart(node='{name}', confirm=True)")

            # Control plane checks (only for CP nodes)
            is_cp = any(n.name == name for n in cluster.control_plane)
            if is_cp:
                # API server
                api = await pool.run_on_node(
                    name, "curl -sk --max-time 5 https://localhost:6443/healthz"
                )
                api_ok = api.success and api.stdout.strip() == "ok"
                status["api_healthy"] = api_ok
                if not api_ok:
                    issues.append(f"{name}: API server unhealthy")

                # etcd
                etcd_cmd = build_etcdctl_cmd(cluster, name, "endpoint health")
                etcd = await pool.run_on_node(name, etcd_cmd)
                etcd_ok = etcd.success and "is healthy" in etcd.stdout.lower()
                status["etcd_healthy"] = etcd_ok
                if not etcd_ok:
                    issues.append(f"{name}: etcd unhealthy")
                    hint = diagnose_error(etcd.stderr) if not etcd.success else None
                    if hint:
                        status["etcd_hint"] = hint

                # Certificates
                certs = await pool.run_on_node(name, "kubeadm certs check-expiration 2>&1")
                certs_expired = "expired" in (certs.stdout + certs.stderr).lower()
                status["certs_expired"] = certs_expired
                if certs_expired:
                    issues.append(f"{name}: Certificates expired")
                    recommendations.insert(0,
                        f"Renew certificates: dr_recover_expired_certs(nodes=['{name}'], confirm=True)")

            node_status[name] = status

        # Generate overall recommendations
        cp_nodes = [n.name for n in cluster.control_plane]
        all_etcd_down = all(
            not node_status.get(n, {}).get("etcd_healthy", True) for n in cp_nodes
            if node_status.get(n, {}).get("reachable")
        )
        if all_etcd_down:
            recommendations.insert(0,
                "All etcd members are unhealthy. Consider: "
                "dr_recover_quorum_loss or dr_recover_etcd_cluster with a snapshot.")

        severity = "critical" if issues else "healthy"
        if issues and not all_etcd_down:
            severity = "degraded"

        return {
            "success": True,
            "cluster": cluster.name,
            "severity": severity,
            "issues": issues,
            "recommendations": recommendations,
            "node_status": node_status,
        }
