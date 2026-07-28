"""Certificate inspection, renewal, and backup tools.

Expired certificates are the second most common K8s control plane failure.
Cert files live in /etc/kubernetes/pki/ and /etc/kubernetes/pki/etcd/.
"""

import logging
from typing import Optional

from fastmcp import Context, FastMCP

from k8s_dr_mcp.safety.audit import audit_log
from k8s_dr_mcp.safety.backup import backup_pki
from k8s_dr_mcp.safety.gates import run_safety_gates
from k8s_dr_mcp.safety.preflight import run_cert_renew_preflight

logger = logging.getLogger("k8s-dr-mcp.certificates")

VALID_CERT_NAMES = [
    "apiserver",
    "apiserver-kubelet-client",
    "apiserver-etcd-client",
    "front-proxy-client",
    "etcd-server",
    "etcd-peer",
    "etcd-healthcheck-client",
]


def register(mcp: FastMCP) -> None:
    """Register all certificate tools."""

    @mcp.tool
    async def dr_certs_check_expiration(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """Check expiration dates of all Kubernetes certificates.

        Runs kubeadm certs check-expiration on the node. Returns structured
        expiration data for each certificate. Read-only operation.

        Args:
            node: Control plane node to check.
        """
        pool = ctx.lifespan_context["pool"]

        cluster = ctx.lifespan_context["cluster"]

        result = await pool.run_on_node(node, "kubeadm certs check-expiration")

        if result.success:
            return {
                "success": True,
                "node": node,
                "output": result.stdout,
            }

        # Fallback: if kubeadm not available (e.g., kubespray script-managed certs),
        # iterate cert files and check expiry with openssl directly
        pki = cluster.paths.k8s_pki
        pki_etcd = cluster.paths.k8s_pki_etcd
        fallback_cmd = (
            f"for f in {pki}/*.crt {pki}/*.pem {pki_etcd}/*.crt {pki_etcd}/*.pem; do "
            f"  [ -f \"$f\" ] || continue; "
            f"  enddate=$(openssl x509 -in \"$f\" -noout -enddate 2>/dev/null | cut -d= -f2); "
            f"  echo \"$(basename $f): $enddate\"; "
            f"done"
        )
        fallback = await pool.run_on_node(node, fallback_cmd)

        if fallback.success and fallback.stdout.strip():
            return {
                "success": True,
                "node": node,
                "output": fallback.stdout,
                "note": "kubeadm not available; used openssl fallback.",
            }

        return {
            "success": False,
            "node": node,
            "error": result.stderr.strip(),
            "hint": "Ensure kubeadm or openssl is installed on the node.",
        }

    @mcp.tool
    async def dr_certs_inspect(
        node: str,
        cert_path: str,
        ctx: Context = None,
    ) -> dict:
        """Inspect a specific certificate file with openssl.

        Returns subject, issuer, validity dates, and SANs. Read-only operation.

        Args:
            node: Node where the certificate file is located.
            cert_path: Full path to the .crt file
                (e.g., "/etc/kubernetes/pki/apiserver.crt").
        """
        pool = ctx.lifespan_context["pool"]

        cmd = f"openssl x509 -in {cert_path} -text -noout 2>&1"
        result = await pool.run_on_node(node, cmd)

        if not result.success:
            return {
                "success": False,
                "node": node,
                "cert_path": cert_path,
                "error": result.stderr.strip() or result.stdout.strip(),
            }

        # Also get just the dates for easy parsing
        dates_cmd = (
            f"openssl x509 -in {cert_path} -noout "
            f"-startdate -enddate -subject -issuer 2>&1"
        )
        dates = await pool.run_on_node(node, dates_cmd)

        return {
            "success": True,
            "node": node,
            "cert_path": cert_path,
            "summary": dates.stdout.strip() if dates.success else None,
            "full_output": result.stdout,
        }

    @mcp.tool
    async def dr_certs_inspect_all(
        node: str,
        ctx: Context = None,
    ) -> dict:
        """Inspect all certificates in /etc/kubernetes/pki/ and pki/etcd/.

        Returns an expiration summary table for every .crt file. Read-only.

        Args:
            node: Control plane node to check.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        pki = cluster.paths.k8s_pki
        pki_etcd = cluster.paths.k8s_pki_etcd

        cmd = (
            f"for f in {pki}/*.crt {pki}/*.pem {pki_etcd}/*.crt {pki_etcd}/*.pem; do "
            f"  [ -f \"$f\" ] || continue; "
            f"  openssl x509 -in \"$f\" -noout -enddate >/dev/null 2>&1 || continue; "
            f"  enddate=$(openssl x509 -in \"$f\" -noout -enddate 2>/dev/null | cut -d= -f2); "
            f"  subject=$(openssl x509 -in \"$f\" -noout -subject 2>/dev/null | cut -d= -f2-); "
            f"  echo \"$(basename $f)|$enddate|$subject\"; "
            f"done"
        )
        result = await pool.run_on_node(node, cmd)

        if not result.success:
            return {
                "success": False,
                "node": node,
                "error": result.stderr.strip(),
            }

        certs = []
        for line in result.stdout.strip().splitlines():
            parts = line.split("|", 2)
            if len(parts) >= 2:
                certs.append({
                    "file": parts[0],
                    "expires": parts[1],
                    "subject": parts[2] if len(parts) > 2 else "",
                })

        return {
            "success": True,
            "node": node,
            "certificates": certs,
        }

    @mcp.tool
    async def dr_certs_check_connectivity(
        node: str,
        target_host: str = "localhost",
        target_port: int = 6443,
        ctx: Context = None,
    ) -> dict:
        """Verify TLS connectivity and certificate chain to a service.

        Uses openssl s_client to test the TLS handshake. Read-only.

        Args:
            node: Node to run the check from.
            target_host: Host to connect to. Default "localhost".
            target_port: Port to connect to. Default 6443 (API server).
        """
        pool = ctx.lifespan_context["pool"]

        cmd = (
            f"echo | openssl s_client -connect {target_host}:{target_port} "
            f"-servername {target_host} 2>&1 | head -30"
        )
        result = await pool.run_on_node(node, cmd)

        connected = False
        if result.success:
            output = result.stdout
            connected = "Verify return code: 0" in output or "SSL handshake" in output

        return {
            "success": True,
            "node": node,
            "target": f"{target_host}:{target_port}",
            "tls_connected": connected,
            "output": result.stdout if result.success else result.stderr,
        }

    @mcp.tool
    async def dr_certs_renew_all(
        node: str,
        confirm: bool = False,
        ctx: Context = None,
    ) -> dict:
        """Renew all Kubernetes certificates using kubeadm.

        DESTRUCTIVE: Replaces all certificates. Backs up the PKI directory first.
        After renewal, all control plane components must be restarted.

        For HA clusters, run on ALL control plane nodes.

        Args:
            node: Control plane node.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        # Warn if cert management is not kubeadm
        if cluster.cert_management != "kubeadm":
            return {
                "success": False,
                "error": (
                    f"Certificate management is '{cluster.cert_management}', not 'kubeadm'. "
                    "kubeadm certs renew will not work correctly. "
                    "Use the original provisioning tool (e.g., kubespray) to renew certificates."
                ),
                "hint": "For kubespray: ansible-playbook -b cluster.yml --tags=renew_certs",
            }

        description = (
            f"Renew ALL Kubernetes certificates on {node} using kubeadm. "
            f"PKI directory will be backed up first. "
            f"After renewal, restart all control plane components."
        )

        preflight = await run_cert_renew_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Backing up PKI on {node}...")
        backup_ok, backup_path = await backup_pki(pool, node, cluster.paths.k8s_pki)
        if not backup_ok:
            return {
                "success": False,
                "error": f"Failed to backup PKI on {node}",
            }

        await ctx.info(f"Renewing all certificates on {node}...")
        result = await pool.run_on_node(node, "kubeadm certs renew all")

        audit_log(
            tool="dr_certs_renew_all",
            node=node,
            mode=settings.mode,
            confirm=True,
            backup_path=backup_path,
        )

        return {
            "success": result.success,
            "node": node,
            "output": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "backup_path": backup_path,
            "next_steps": (
                "Restart all control plane components to pick up new certs: "
                "use dr_cp_restart_all or manually move manifests out and back."
            )
            if result.success
            else None,
        }

    @mcp.tool
    async def dr_certs_renew_single(
        node: str,
        cert_name: str,
        confirm: bool = False,
        ctx: Context = None,
    ) -> dict:
        """Renew a specific Kubernetes certificate.

        Valid cert names: apiserver, apiserver-kubelet-client,
        apiserver-etcd-client, front-proxy-client, etcd-server,
        etcd-peer, etcd-healthcheck-client.

        Args:
            node: Control plane node.
            cert_name: Certificate name to renew.
            confirm: Must be True to execute.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if cert_name not in VALID_CERT_NAMES:
            return {
                "success": False,
                "error": f"Invalid cert name '{cert_name}'.",
                "hint": f"Valid names: {', '.join(VALID_CERT_NAMES)}",
            }

        if cluster.cert_management != "kubeadm":
            return {
                "success": False,
                "error": (
                    f"Certificate management is '{cluster.cert_management}', not 'kubeadm'. "
                    "Use the original provisioning tool to renew certificates."
                ),
            }

        description = f"Renew certificate '{cert_name}' on {node}."

        preflight = await run_cert_renew_preflight(pool, cluster, node)
        blocked = await run_safety_gates(settings, confirm, description, preflight)
        if blocked:
            return blocked.model_dump()

        await ctx.info(f"Backing up PKI on {node}...")
        backup_ok, backup_path = await backup_pki(pool, node, cluster.paths.k8s_pki)
        if not backup_ok:
            return {"success": False, "error": f"Failed to backup PKI on {node}"}

        await ctx.info(f"Renewing {cert_name} on {node}...")
        result = await pool.run_on_node(node, f"kubeadm certs renew {cert_name}")

        audit_log(
            tool="dr_certs_renew_single",
            node=node,
            mode=settings.mode,
            confirm=True,
            params={"cert_name": cert_name},
            backup_path=backup_path,
        )

        return {
            "success": result.success,
            "node": node,
            "cert_name": cert_name,
            "output": result.stdout if result.success else None,
            "error": result.stderr.strip() if not result.success else None,
            "backup_path": backup_path,
        }

    @mcp.tool
    async def dr_certs_backup(
        node: str,
        backup_path: Optional[str] = None,
        ctx: Context = None,
    ) -> dict:
        """Create a tarball backup of the entire PKI directory.

        Args:
            node: Control plane node.
            backup_path: Target path for the backup tarball.
                Defaults to /etc/kubernetes/pki-backup-{timestamp}.tar.gz.
        """
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]
        settings = ctx.lifespan_context["settings"]

        if settings.is_readonly:
            return {
                "success": False,
                "error": "Server is in read-only mode. Set K8S_DR_MODE=readwrite.",
            }

        await ctx.info(f"Backing up PKI on {node}...")
        success, actual_path = await backup_pki(pool, node, cluster.paths.k8s_pki)

        return {
            "success": success,
            "node": node,
            "backup_path": actual_path if success else None,
            "error": "Backup failed" if not success else None,
        }
