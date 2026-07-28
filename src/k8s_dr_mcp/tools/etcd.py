"""etcd backup, restore, and member management tools.

These are the most critical disaster recovery tools. Destructive operations
use the three-gate safety model (mode + confirm + preflight).
"""

import logging
import time

from fastmcp import Context, FastMCP

from k8s_dr_mcp.safety.audit import audit_log
from k8s_dr_mcp.safety.backup import backup_etcd_data
from k8s_dr_mcp.safety.gates import run_safety_gates
from k8s_dr_mcp.safety.preflight import (
    run_etcd_operation_preflight,
    run_etcd_restore_preflight,
    run_generic_preflight,
)
from k8s_dr_mcp.ssh.executor import build_etcdctl_cmd, diagnose_error, parse_json_or_raw

logger = logging.getLogger("k8s-dr-mcp.etcd")


def register(mcp: FastMCP) -> None:
    """Register all etcd tools."""

    @mcp.tool
    async def dr_etcd_snapshot(
        node: str,
        output_path: str | None = None,
        *,
        ctx: Context,
    ) -> dict:
        """Take an etcd snapshot and verify its integrity.

        Creates a snapshot of the etcd database. This is a safe operation
        that does not modify etcd state, but requires readwrite mode since
        it writes a file to the node.

        Args:
            node: Node to take the snapshot on (must be an etcd member).
            output_path: Path to save the snapshot. Defaults to
                         /var/lib/etcd-backup/snapshot-{timestamp}.db.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if settings.is_readonly:
            return {
                "success": False,
                "error": "Server is in read-only mode. Set K8S_DR_MODE=readwrite.",
            }

        if output_path is None:
            ts = int(time.time())
            output_path = f"{cluster.paths.etcd_backup_dir}/snapshot-{ts}.db"

        await ctx.info(f"Taking etcd snapshot on {node}...")

        # Ensure backup dir exists
        await pool.run_on_node(node, f"mkdir -p {cluster.paths.etcd_backup_dir}")

        # Take snapshot
        cmd = build_etcdctl_cmd(cluster, node, f"snapshot save {output_path}")
        result = await pool.run_on_node(node, cmd, timeout=300)

        if not result.success:
            hint = diagnose_error(result.stderr)
            return {
                "success": False,
                "error": f"Snapshot failed: {result.stderr.strip()}",
                "hint": hint,
            }

        # Verify snapshot
        verify_cmd = f"etcdutl snapshot status {output_path} --write-out=json"
        verify = await pool.run_on_node(node, verify_cmd)

        # Get file size
        size_result = await pool.run_on_node(node, f"ls -lh {output_path} | awk '{{print $5}}'")

        audit_log(
            tool="dr_etcd_snapshot",
            node=node,
            mode=settings.mode,
            params={"output_path": output_path},
        )

        return {
            "success": True,
            "node": node,
            "snapshot_path": output_path,
            "size": size_result.stdout.strip() if size_result.success else "unknown",
            "status": parse_json_or_raw(verify.stdout) if verify.success else verify.stderr,
        }

    @mcp.tool
    async def dr_etcd_snapshot_status(
        node: str,
        snapshot_path: str,
        *,
        ctx: Context,
    ) -> dict:
        """Check the status of an existing etcd snapshot file.

        Returns hash, revision, total keys, and total size. Read-only operation.

        Args:
            node: Node where the snapshot file is located.
            snapshot_path: Full path to the snapshot file.
        """
        pool = ctx.lifespan_context["pool"]

        cmd = f"etcdutl snapshot status {snapshot_path} --write-out=json"
        result = await pool.run_on_node(node, cmd)

        if not result.success:
            return {
                "success": False,
                "error": f"Cannot read snapshot: {result.stderr.strip()}",
            }

        return {
            "success": True,
            "node": node,
            "snapshot_path": snapshot_path,
            "status": parse_json_or_raw(result.stdout),
        }

    @mcp.tool
    async def dr_etcd_restore(
        node: str,
        snapshot_path: str,
        name: str,
        initial_cluster: str,
        initial_advertise_peer_urls: str,
        initial_cluster_token: str = "etcd-cluster-1",
        data_dir: str | None = None,
        bump_revision: int = 1000,
        mark_compacted: bool = True,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Restore etcd from a snapshot using etcdutl.

        DESTRUCTIVE: Replaces the etcd data directory. Requires readwrite mode
        and confirm=True. Automatically backs up current data directory first.

        Before running: etcd and kube-apiserver must be stopped on this node
        (move their manifests out of /etc/kubernetes/manifests/).

        Args:
            node: Node to restore on.
            snapshot_path: Path to the snapshot file on the node.
            name: etcd member name (e.g., "etcd1").
            initial_cluster: Cluster member list
                (e.g., "etcd1=https://10.0.0.1:2380,etcd2=https://10.0.0.2:2380").
            initial_advertise_peer_urls: This member's peer URL
                (e.g., "https://10.0.0.1:2380").
            initial_cluster_token: Cluster token. Default "etcd-cluster-1".
            data_dir: Restore target directory. Defaults to cluster etcd_data_dir.
            bump_revision: Revisions to add to prevent stale informer caches. Default 1000.
            mark_compacted: Mark all revisions as compacted. Default True.
            confirm: Must be True to execute. When False, returns pre-flight info.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if data_dir is None:
            data_dir = cluster.paths.etcd_data_dir

        description = (
            f"Restore etcd on {node} from {snapshot_path}. "
            f"This will replace {data_dir} with data from the snapshot. "
            f"Member name: {name}, cluster: {initial_cluster}"
        )

        preflight = await run_etcd_restore_preflight(pool, cluster, node, snapshot_path)

        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Backing up current etcd data on {node}...")
        backup_ok, backup_path = await backup_etcd_data(
            pool, node, data_dir, cluster.paths.etcd_backup_dir
        )
        if not backup_ok:
            return {
                "success": False,
                "error": f"Failed to backup current etcd data on {node}",
            }

        await ctx.info(f"Restoring etcd from {snapshot_path} on {node}...")

        # Build restore command
        restore_dir = f"{data_dir}.restore-tmp"
        cmd_parts = [
            f"etcdutl snapshot restore {snapshot_path}",
            f"--name={name}",
            f"--data-dir={restore_dir}",
            f"--initial-cluster={initial_cluster}",
            f"--initial-cluster-token={initial_cluster_token}",
            f"--initial-advertise-peer-urls={initial_advertise_peer_urls}",
            f"--bump-revision={bump_revision}",
        ]
        if mark_compacted:
            cmd_parts.append("--mark-compacted")

        cmd = " ".join(cmd_parts)
        result = await pool.run_on_node(node, cmd, timeout=300)

        if not result.success:
            return {
                "success": False,
                "error": f"Restore failed: {result.stderr.strip()}",
                "hint": diagnose_error(result.stderr),
                "backup_path": backup_path,
            }

        # Move restored data to the correct location
        await ctx.info("Moving restored data to final location...")
        move_cmd = f"rm -rf {data_dir} && mv {restore_dir} {data_dir}"
        move_result = await pool.run_on_node(node, move_cmd)

        if not move_result.success:
            return {
                "success": False,
                "error": f"Failed to move restored data: {move_result.stderr.strip()}",
                "backup_path": backup_path,
                "hint": f"Restored data is at {restore_dir}, original backup at {backup_path}",
            }

        audit_log(
            tool="dr_etcd_restore",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={
                "snapshot_path": snapshot_path,
                "name": name,
                "initial_cluster": initial_cluster,
            },
            backup_path=backup_path,
        )

        return {
            "success": True,
            "node": node,
            "snapshot_path": snapshot_path,
            "data_dir": data_dir,
            "backup_path": backup_path,
            "message": (
                f"etcd restored on {node}. "
                "Move etcd.yaml back to /etc/kubernetes/manifests/ to start etcd."
            ),
        }

    @mcp.tool
    async def dr_etcd_force_new_cluster(
        node: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Force a new single-member etcd cluster for total quorum loss recovery.

        EXTREMELY DESTRUCTIVE: Use only when majority of etcd members are
        permanently lost. Modifies the etcd static pod manifest to add
        --force-new-cluster, restarts etcd, then removes the flag.

        Args:
            node: The surviving etcd node to force as new cluster.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = (
            f"Force {node} as a new single-member etcd cluster. "
            "This is for TOTAL QUORUM LOSS recovery only. "
            + ("The etcd env file will be modified." if cluster.is_host_etcd
               else "The etcd manifest will be modified with --force-new-cluster.")
        )

        preflight = await run_generic_preflight(pool, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        import asyncio

        if cluster.is_host_etcd:
            # Host-mode etcd: modify /etc/etcd.env to add ETCD_FORCE_NEW_CLUSTER=true
            env_file = cluster.paths.etcd_env_file or "/etc/etcd.env"

            await ctx.info(f"Backing up {env_file} on {node}...")
            await pool.run_on_node(node, f"cp {env_file} {env_file}.backup-force-new")

            await ctx.info("Adding ETCD_FORCE_NEW_CLUSTER=true...")
            add_flag = await pool.run_on_node(
                node,
                f"echo 'ETCD_FORCE_NEW_CLUSTER=true' >> {env_file}",
            )
            if not add_flag.success:
                return {
                    "success": False,
                    "error": f"Failed to modify env file: {add_flag.stderr.strip()}",
                }

            await ctx.info("Restarting etcd service with force-new-cluster (30s)...")
            await pool.run_on_node(node, "systemctl restart etcd")
            await asyncio.sleep(30)

            health_cmd = build_etcdctl_cmd(cluster, node, "endpoint health")
            health = await pool.run_on_node(node, health_cmd)

            await ctx.info("Removing ETCD_FORCE_NEW_CLUSTER flag...")
            await pool.run_on_node(
                node,
                f"sed -i '/ETCD_FORCE_NEW_CLUSTER/d' {env_file}",
            )

            await ctx.info("Restarting etcd without the flag...")
            await pool.run_on_node(node, "systemctl restart etcd")
            await asyncio.sleep(15)

            final_health = await pool.run_on_node(node, health_cmd)
        else:
            # Static pod mode: modify manifest
            manifests = cluster.paths.k8s_manifests
            etcd_manifest = f"{manifests}/etcd.yaml"

            await ctx.info(f"Backing up etcd manifest on {node}...")
            backup_cmd = f"cp {etcd_manifest} {etcd_manifest}.backup-force-new"
            await pool.run_on_node(node, backup_cmd)

            await ctx.info("Adding --force-new-cluster flag...")
            add_flag_cmd = (
                f"sed -i '/- --initial-cluster=/a\\    - --force-new-cluster' {etcd_manifest}"
            )
            result = await pool.run_on_node(node, add_flag_cmd)
            if not result.success:
                return {
                    "success": False,
                    "error": f"Failed to modify manifest: {result.stderr.strip()}",
                }

            await ctx.info("Waiting for etcd to restart with new flag (30s)...")
            await asyncio.sleep(30)

            health_cmd = build_etcdctl_cmd(cluster, node, "endpoint health")
            health = await pool.run_on_node(node, health_cmd)

            await ctx.info("Removing --force-new-cluster flag...")
            remove_flag_cmd = f"sed -i '/--force-new-cluster/d' {etcd_manifest}"
            await pool.run_on_node(node, remove_flag_cmd)

            await asyncio.sleep(15)
            final_health = await pool.run_on_node(node, health_cmd)

        audit_log(
            tool="dr_etcd_force_new_cluster",
            node=node,
            mode=settings.mode,
            confirm=True,
        )

        return {
            "success": final_health.success,
            "node": node,
            "health_after_force": health.stdout.strip() if health.success else health.stderr,
            "health_final": final_health.stdout.strip() if final_health.success else final_health.stderr,
            "message": (
                "Force new cluster completed. "
                "You can now add other members back with dr_etcd_member_add."
                if final_health.success
                else "Force new cluster may have issues. Check etcd logs."
            ),
        }

    @mcp.tool
    async def dr_etcd_member_list(
        node: str,
        *,
        ctx: Context,
    ) -> dict:
        """List all etcd cluster members. Read-only operation.

        Args:
            node: Node to query (must be an etcd member).
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        cmd = build_etcdctl_cmd(cluster, node, "member list --write-out=json")
        result = await pool.run_on_node(node, cmd)

        if not result.success:
            return {
                "success": False,
                "error": result.stderr.strip(),
                "hint": diagnose_error(result.stderr),
            }

        # Also get table format for readability
        table_cmd = build_etcdctl_cmd(cluster, node, "member list --write-out=table")
        table_result = await pool.run_on_node(node, table_cmd)

        return {
            "success": True,
            "node": node,
            "members": parse_json_or_raw(result.stdout),
            "table": table_result.stdout if table_result.success else None,
        }

    @mcp.tool
    async def dr_etcd_member_add(
        node: str,
        new_member_name: str,
        peer_urls: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Add a new member to the etcd cluster.

        Args:
            node: Existing etcd member to run the command on.
            new_member_name: Name for the new member.
            peer_urls: Peer URLs for the new member (e.g., "https://10.0.0.4:2380").
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = (
            f"Add etcd member '{new_member_name}' with peer URLs '{peer_urls}' "
            f"to the cluster via {node}."
        )

        preflight = await run_etcd_operation_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        cmd = build_etcdctl_cmd(cluster, node, f"member add {new_member_name} --peer-urls={peer_urls}")
        result = await pool.run_on_node(node, cmd)

        audit_log(
            tool="dr_etcd_member_add",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"new_member_name": new_member_name, "peer_urls": peer_urls},
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_etcd_member_remove(
        node: str,
        member_id: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Remove a member from the etcd cluster.

        Args:
            node: Existing etcd member to run the command on.
            member_id: Hex ID of the member to remove (from dr_etcd_member_list).
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = f"Remove etcd member {member_id} from the cluster via {node}."

        preflight = await run_etcd_operation_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        cmd = build_etcdctl_cmd(cluster, node, f"member remove {member_id}")
        result = await pool.run_on_node(node, cmd)

        audit_log(
            tool="dr_etcd_member_remove",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"member_id": member_id},
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_etcd_alarm_disarm(
        node: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Disarm all active etcd alarms (NOSPACE, CORRUPT).

        Args:
            node: etcd member node.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = f"Disarm all etcd alarms on {node}."

        preflight = await run_etcd_operation_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        cmd = build_etcdctl_cmd(cluster, node, "alarm disarm")
        result = await pool.run_on_node(node, cmd)

        # Verify alarms are cleared
        check_cmd = build_etcdctl_cmd(cluster, node, "alarm list")
        check = await pool.run_on_node(node, check_cmd)

        audit_log(
            tool="dr_etcd_alarm_disarm",
            node=node,
            mode=settings.mode,
            confirm=True,
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "remaining_alarms": check.stdout.strip() if check.success else "unknown",
        }

    @mcp.tool
    async def dr_etcd_defrag(
        node: str,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Defragment etcd storage to reclaim disk space.

        Should be run after compaction or when disk usage is high.
        Automatically backs up etcd data before defragmentation.

        Args:
            node: etcd member node.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = f"Defragment etcd storage on {node}. Backs up data first."

        preflight = await run_etcd_operation_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        # Get DB size before
        status_cmd = build_etcdctl_cmd(cluster, node, "endpoint status --write-out=json")
        before = await pool.run_on_node(node, status_cmd)

        await ctx.info(f"Defragmenting etcd on {node}...")
        cmd = build_etcdctl_cmd(cluster, node, "defrag")
        result = await pool.run_on_node(node, cmd, timeout=300)

        # Get DB size after
        after = await pool.run_on_node(node, status_cmd)

        audit_log(
            tool="dr_etcd_defrag",
            node=node,
            mode=settings.mode,
            confirm=True,
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "status_before": parse_json_or_raw(before.stdout) if before.success else None,
            "status_after": parse_json_or_raw(after.stdout) if after.success else None,
        }

    @mcp.tool
    async def dr_etcd_compact(
        node: str,
        revision: int,
        confirm: bool = False,
        *,
        ctx: Context,
    ) -> dict:
        """Compact etcd history up to a specific revision.

        Removes all key-value history before the given revision.
        Run dr_check_etcd_health first to find the current revision.

        Args:
            node: etcd member node.
            revision: Compact up to this revision number.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = f"Compact etcd history up to revision {revision} on {node}."

        preflight = await run_etcd_operation_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        cmd = build_etcdctl_cmd(cluster, node, f"compact {revision}")
        result = await pool.run_on_node(node, cmd)

        audit_log(
            tool="dr_etcd_compact",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"revision": revision},
        )

        return {
            "success": result.success,
            "node": node,
            "revision": revision,
            "output": result.stdout.strip() if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "hint": "Run dr_etcd_defrag after compaction to reclaim disk space."
            if result.success
            else diagnose_error(result.stderr),
        }
