"""Control plane static pod management and restart tools.

These tools manage the static pod manifests in /etc/kubernetes/manifests/
and handle restarting control plane components by moving manifests.
"""

import asyncio
import logging
from typing import Optional

from fastmcp import Context, FastMCP

from k8s_dr_mcp.safety.audit import audit_log
from k8s_dr_mcp.safety.backup import backup_manifests
from k8s_dr_mcp.safety.gates import run_safety_gates
from k8s_dr_mcp.safety.preflight import run_component_restart_preflight, run_generic_preflight

logger = logging.getLogger("k8s-dr-mcp.control-plane")

VALID_COMPONENTS = ["etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler"]


def register(mcp: FastMCP) -> None:
    """Register all control plane tools."""

    @mcp.tool
    async def dr_cp_get_manifest(
        node: str,
        component: str,
        ctx: Context = None,
    ) -> dict:
        """Read a static pod manifest for a control plane component.

        Returns the full YAML content of the manifest file. Read-only operation.

        Args:
            node: Control plane node name.
            component: Component name (etcd, kube-apiserver,
                       kube-controller-manager, kube-scheduler).
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        if component not in VALID_COMPONENTS:
            return {
                "success": False,
                "error": f"Invalid component '{component}'.",
                "hint": f"Valid components: {', '.join(VALID_COMPONENTS)}",
            }

        # For host-mode etcd, return the env file instead of a static pod manifest
        if component == "etcd" and cluster.is_host_etcd:
            env_file = cluster.paths.etcd_env_file or "/etc/etcd.env"
            result = await pool.run_on_node(node, f"cat {env_file}")
            return {
                "success": result.success,
                "node": node,
                "component": component,
                "path": env_file,
                "manifest": result.stdout if result.success else None,
                "note": "etcd runs as host systemd service; showing env file.",
                "error": result.stderr.strip() if not result.success else None,
            }

        manifests = cluster.paths.k8s_manifests
        path = f"{manifests}/{component}.yaml"
        result = await pool.run_on_node(node, f"cat {path}")

        return {
            "success": result.success,
            "node": node,
            "component": component,
            "path": path,
            "manifest": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
        }

    @mcp.tool
    async def dr_cp_validate_manifests(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """Validate all static pod manifests for YAML syntax errors.

        Lists manifest files and checks each one for valid YAML. Read-only.

        Args:
            node: Control plane node name.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        manifests = cluster.paths.k8s_manifests

        ls_result = await pool.run_on_node(node, f"ls {manifests}/")
        if not ls_result.success:
            return {
                "success": False,
                "node": node,
                "error": f"Cannot list {manifests}: {ls_result.stderr.strip()}",
            }

        files = [f for f in ls_result.stdout.strip().splitlines() if f.endswith((".yaml", ".yml"))]
        # Skip etcd.yaml validation when etcd runs as a host systemd service
        if cluster.is_host_etcd:
            files = [f for f in files if not f.startswith("etcd")]
        results = {}

        for fname in files:
            path = f"{manifests}/{fname}"
            validate = await pool.run_on_node(
                node,
                f"python3 -c \"import yaml; yaml.safe_load(open('{path}'))\" 2>&1"
                f" && echo VALID || echo INVALID",
            )
            output = validate.stdout.strip()
            results[fname] = "valid" if "VALID" in output else f"invalid: {output}"

        all_valid = all(v == "valid" for v in results.values())

        return {
            "success": True,
            "node": node,
            "manifests_dir": manifests,
            "all_valid": all_valid,
            "results": results,
        }

    @mcp.tool
    async def dr_cp_backup_manifests(
        node: str,
        backup_path: Optional[str] = None,
        ctx: Context = None,
    ) -> dict:
        """Backup all static pod manifests. Requires readwrite mode.

        Args:
            node: Control plane node name.
            backup_path: Optional custom backup path.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if settings.is_readonly:
            return {
                "success": False,
                "error": "Server is in read-only mode. Set K8S_DR_MODE=readwrite.",
            }

        await ctx.info(f"Backing up manifests on {node}...")
        success, actual_path = await backup_manifests(
            pool, node, cluster.paths.k8s_manifests
        )

        return {
            "success": success,
            "node": node,
            "backup_path": actual_path if success else None,
            "error": "Backup failed" if not success else None,
        }

    @mcp.tool
    async def dr_cp_restart_component(
        node: str,
        component: str,
        confirm: bool = False,
        ctx: Context = None,
    ) -> dict:
        """Restart a single control plane component by moving its manifest.

        DESTRUCTIVE: Temporarily removes the static pod manifest, waits for
        the container to stop, then restores the manifest to trigger a restart.

        Args:
            node: Control plane node name.
            component: Component to restart (etcd, kube-apiserver,
                       kube-controller-manager, kube-scheduler).
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if component not in VALID_COMPONENTS:
            return {
                "success": False,
                "error": f"Invalid component '{component}'.",
                "hint": f"Valid components: {', '.join(VALID_COMPONENTS)}",
            }

        manifests = cluster.paths.k8s_manifests
        use_systemctl = component == "etcd" and cluster.is_host_etcd

        if use_systemctl:
            description = f"Restart etcd systemd service on {node}."
        else:
            description = (
                f"Restart {component} on {node} by moving its manifest out of "
                f"{manifests}/ and back. Container will be temporarily stopped."
            )

        preflight = await run_component_restart_preflight(pool, cluster, node, component)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        # Host etcd: use systemctl restart
        if use_systemctl:
            await ctx.info(f"Restarting etcd systemd service on {node}...")
            result = await pool.run_on_node(node, "systemctl restart etcd")
            if not result.success:
                return {
                    "success": False,
                    "node": node,
                    "component": component,
                    "error": f"systemctl restart etcd failed: {result.stderr.strip()}",
                }
            # Verify etcd is running
            await asyncio.sleep(5)
            status = await pool.run_on_node(node, "systemctl is-active etcd")
            started = status.success and "active" in status.stdout

            audit_log(
                tool="dr_cp_restart_component",
                node=node,
                mode=settings.mode,
                confirm=True,
                params={"component": component, "method": "systemctl"},
            )
            return {
                "success": started,
                "node": node,
                "component": component,
                "method": "systemctl",
                "container_stopped": True,
                "container_started": started,
                "message": (
                    f"etcd systemd service restarted on {node}."
                    if started
                    else "etcd may not have started. Check: systemctl status etcd"
                ),
            }

        # Static pod: manifest move pattern
        manifest_path = f"{manifests}/{component}.yaml"
        tmp_path = f"/tmp/{component}.yaml.dr-backup"

        # Step 1: Move manifest out to stop the component
        await ctx.info(f"Moving {component}.yaml out to stop component...")
        move_out = await pool.run_on_node(node, f"mv {manifest_path} {tmp_path}")
        if not move_out.success:
            return {
                "success": False,
                "error": f"Failed to move manifest: {move_out.stderr.strip()}",
            }

        # Step 2: Wait for container to stop (max 30s, poll every 2s)
        await ctx.info(f"Waiting for {component} container to stop...")
        stopped = False
        for _ in range(15):
            await asyncio.sleep(2)
            check = await pool.run_on_node(
                node, f"crictl ps 2>/dev/null | grep {component} || true"
            )
            if check.success and not check.stdout.strip():
                stopped = True
                break

        # Step 3: Move manifest back to start the component
        await ctx.info(f"Restoring {component}.yaml to start component...")
        move_back = await pool.run_on_node(node, f"mv {tmp_path} {manifest_path}")
        if not move_back.success:
            return {
                "success": False,
                "error": (
                    f"CRITICAL: Failed to restore manifest from {tmp_path}. "
                    f"Manually move it back: mv {tmp_path} {manifest_path}"
                ),
            }

        # Step 4: Wait for container to start (max 60s, poll every 3s)
        await ctx.info(f"Waiting for {component} container to start...")
        started = False
        for _ in range(20):
            await asyncio.sleep(3)
            check = await pool.run_on_node(
                node, f"crictl ps 2>/dev/null | grep {component} || true"
            )
            if check.success and check.stdout.strip():
                started = True
                break

        audit_log(
            tool="dr_cp_restart_component",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"component": component},
        )

        return {
            "success": started,
            "node": node,
            "component": component,
            "container_stopped": stopped,
            "container_started": started,
            "message": (
                f"{component} restarted successfully on {node}."
                if started
                else f"{component} may not have started. Check crictl ps and logs."
            ),
        }

    @mcp.tool
    async def dr_cp_restart_all(
        node: str,
        confirm: bool = False,
        ctx: Context = None,
    ) -> dict:
        """Restart all control plane components in the correct order.

        DESTRUCTIVE: Restarts components in order:
        etcd → kube-apiserver → kube-controller-manager → kube-scheduler.

        Uses the manifest move-out/move-back pattern for each component.

        Args:
            node: Control plane node name.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        description = (
            f"Restart ALL control plane components on {node} in order: "
            "etcd → kube-apiserver → kube-controller-manager → kube-scheduler."
        )

        preflight = await run_generic_preflight(pool, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        restart_order = VALID_COMPONENTS
        results = {}

        for component in restart_order:
            manifests = cluster.paths.k8s_manifests
            await ctx.info(f"Restarting {component}...")

            # Host-mode etcd: use systemctl instead of manifest move
            if component == "etcd" and cluster.is_host_etcd:
                restart = await pool.run_on_node(node, "systemctl restart etcd")
                if not restart.success:
                    results[component] = {"success": False, "error": restart.stderr.strip()}
                    continue
                await asyncio.sleep(5)
                status = await pool.run_on_node(node, "systemctl is-active etcd")
                started = status.success and "active" in status.stdout
                results[component] = {"success": started, "stopped": True, "started": started, "method": "systemctl"}
                continue

            manifest_path = f"{manifests}/{component}.yaml"
            tmp_path = f"/tmp/{component}.yaml.dr-backup"

            # Check if manifest exists (some clusters may not have all components)
            exists = await pool.run_on_node(
                node, f"test -f {manifest_path} && echo yes || echo no"
            )
            if "no" in exists.stdout:
                results[component] = {"skipped": True, "reason": "manifest not found"}
                continue

            # Move out
            move_out = await pool.run_on_node(node, f"mv {manifest_path} {tmp_path}")
            if not move_out.success:
                results[component] = {"success": False, "error": move_out.stderr.strip()}
                continue

            # Wait for stop
            stopped = False
            for _ in range(15):
                await asyncio.sleep(2)
                check = await pool.run_on_node(
                    node, f"crictl ps 2>/dev/null | grep {component} || true"
                )
                if check.success and not check.stdout.strip():
                    stopped = True
                    break

            # Move back
            move_back = await pool.run_on_node(node, f"mv {tmp_path} {manifest_path}")
            if not move_back.success:
                results[component] = {
                    "success": False,
                    "error": f"CRITICAL: restore failed. Run: mv {tmp_path} {manifest_path}",
                }
                break

            # Wait for start
            started = False
            for _ in range(20):
                await asyncio.sleep(3)
                check = await pool.run_on_node(
                    node, f"crictl ps 2>/dev/null | grep {component} || true"
                )
                if check.success and check.stdout.strip():
                    started = True
                    break

            results[component] = {"success": started, "stopped": stopped, "started": started}

        audit_log(
            tool="dr_cp_restart_all",
            node=node,
            mode=settings.mode,
            confirm=True,
        )

        all_ok = all(
            r.get("success", False) or r.get("skipped", False)
            for r in results.values()
        )

        return {
            "success": all_ok,
            "node": node,
            "components": results,
        }

    @mcp.tool
    async def dr_cp_check_images(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """Check if container images referenced in manifests are available locally.

        Extracts image references from all static pod manifests and checks
        if they exist in the local container image cache. Read-only operation.

        Args:
            node: Control plane node name.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        manifests = cluster.paths.k8s_manifests

        # Extract images from manifests
        grep_result = await pool.run_on_node(
            node,
            f"grep -h 'image:' {manifests}/*.yaml 2>/dev/null | "
            f"sed 's/.*image: *//' | sort -u",
        )

        if not grep_result.success:
            return {
                "success": False,
                "node": node,
                "error": grep_result.stderr.strip(),
            }

        images = [img.strip().strip('"').strip("'") for img in grep_result.stdout.strip().splitlines() if img.strip()]

        # Check each image against local cache
        crictl_result = await pool.run_on_node(node, "crictl images 2>/dev/null")
        local_images = crictl_result.stdout if crictl_result.success else ""

        image_status = {}
        for image in images:
            # Check if image (or a shortened version) appears in crictl output
            image_name = image.split(":")[0].split("/")[-1]
            found = image in local_images or image_name in local_images
            image_status[image] = "available" if found else "not found locally"

        all_available = all(v == "available" for v in image_status.values())

        return {
            "success": True,
            "node": node,
            "all_images_available": all_available,
            "images": image_status,
        }

    @mcp.tool
    async def dr_cp_diff_manifests(
        node_a: str,
        node_b: str,
        ctx: Context = None,
    ) -> dict:
        """Compare static pod manifests between two control plane nodes.

        Reads all manifests from both nodes and shows differences. Read-only.
        Useful for detecting configuration drift between control plane members.

        Args:
            node_a: First node name.
            node_b: Second node name.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        manifests = cluster.paths.k8s_manifests

        # Get manifest lists from both nodes
        ls_a = await pool.run_on_node(node_a, f"ls {manifests}/ 2>/dev/null")
        ls_b = await pool.run_on_node(node_b, f"ls {manifests}/ 2>/dev/null")

        if not ls_a.success or not ls_b.success:
            return {
                "success": False,
                "error": "Cannot list manifests on one or both nodes.",
                "node_a_error": ls_a.stderr.strip() if not ls_a.success else None,
                "node_b_error": ls_b.stderr.strip() if not ls_b.success else None,
            }

        files_a = set(ls_a.stdout.strip().splitlines())
        files_b = set(ls_b.stdout.strip().splitlines())

        only_a = files_a - files_b
        only_b = files_b - files_a
        common = files_a & files_b

        diffs = {}
        for fname in sorted(common):
            if not fname.endswith((".yaml", ".yml")):
                continue
            path = f"{manifests}/{fname}"
            content_a = await pool.run_on_node(node_a, f"cat {path}")
            content_b = await pool.run_on_node(node_b, f"cat {path}")

            if content_a.success and content_b.success:
                if content_a.stdout == content_b.stdout:
                    diffs[fname] = "identical"
                else:
                    # Show line count difference
                    lines_a = content_a.stdout.splitlines()
                    lines_b = content_b.stdout.splitlines()
                    diff_lines = []
                    for i, (la, lb) in enumerate(zip(lines_a, lines_b), 1):
                        if la != lb:
                            diff_lines.append(f"  line {i}: {node_a}={la.strip()!r} vs {node_b}={lb.strip()!r}")
                    if len(lines_a) != len(lines_b):
                        diff_lines.append(f"  line count: {node_a}={len(lines_a)} vs {node_b}={len(lines_b)}")
                    diffs[fname] = "different:\n" + "\n".join(diff_lines[:20])

        has_differences = (
            bool(only_a) or bool(only_b)
            or any(v != "identical" for v in diffs.values())
        )

        return {
            "success": True,
            "node_a": node_a,
            "node_b": node_b,
            "has_differences": has_differences,
            "only_on_a": sorted(only_a) if only_a else [],
            "only_on_b": sorted(only_b) if only_b else [],
            "file_diffs": diffs,
        }
