# k8s-dr-mcp: Implementation Plan

> **Historical design document.** This records the original plan and is kept for context on
> *why* things are built the way they are. It is **not** maintained and may disagree with the
> shipped code — the [README](../README.md) is the authoritative reference.

## Problem Statement

When Kubernetes control plane fails (etcd down, API server unreachable, expired certificates), Kubernetes MCP servers that communicate via the K8s API become completely useless — there's no API to talk to. There is no existing MCP server designed for Kubernetes disaster recovery over SSH.

This project fills that gap: an MCP server that connects directly to cluster nodes via SSH to diagnose problems and execute recovery procedures at the OS level.

## Technology Stack

| Component | Choice | Rationale |
|-----------|--------|-----------|
| Language | Python 3.11+ | Fast development, rich async ecosystem, user preference |
| MCP SDK | FastMCP >=2.0.0 | Decorator-based tools, auto JSON Schema, lifespan mgmt, dependency injection |
| SSH | AsyncSSH >=2.17.0 | Native asyncio, 15x faster than Paramiko for multi-host ops, bastion tunneling |
| Config | pydantic-settings + PyYAML | Type-safe env vars + cluster topology YAML |
| Models | Pydantic >=2.5.0 | Validation, serialization, JSON Schema generation |

## Project Structure

```
k8s-dr-mcp/
├── pyproject.toml                    # Build config, dependencies, entry points
├── README.md                         # User-facing docs
├── IMPLEMENTATION_PLAN.md            # This file
├── Dockerfile                        # Container image
├── .env.example                      # Environment variable template
├── config.example.yaml               # Cluster configuration template
│
├── src/
│   └── k8s_dr_mcp/
│       ├── __init__.py               # Package version
│       ├── __main__.py               # Entry point: python -m k8s_dr_mcp
│       ├── server.py                 # FastMCP server, lifespan, tool registration
│       ├── config.py                 # Pydantic settings + YAML cluster config loader
│       │
│       ├── ssh/
│       │   ├── __init__.py
│       │   ├── pool.py               # AsyncSSH connection pool + bastion tunneling
│       │   └── executor.py           # Command execution: sudo, timeout, retries, output parsing
│       │
│       ├── tools/
│       │   ├── __init__.py           # Tool group registry and activation logic
│       │   ├── diagnostics.py        # Read-only health checks (10 tools)
│       │   ├── etcd.py               # etcd backup, restore, member management (10 tools)
│       │   ├── certificates.py       # Certificate inspection, renewal, rotation (7 tools)
│       │   ├── control_plane.py      # Static pod manifests, component restart (7 tools)
│       │   ├── kubelet.py            # Kubelet service management (6 tools)
│       │   ├── runtime.py            # containerd/CRI-O troubleshooting (6 tools)
│       │   ├── network.py            # CNI diagnostics (6 tools)
│       │   └── recovery.py           # Orchestrated multi-step recovery workflows (6 tools)
│       │
│       ├── safety/
│       │   ├── __init__.py
│       │   ├── preflight.py          # Pre-flight checks before destructive operations
│       │   ├── audit.py              # Structured JSON audit logging to stderr
│       │   └── backup.py             # Automatic backup before destructive operations
│       │
│       └── models/
│           ├── __init__.py
│           ├── cluster.py            # Cluster, Node, EtcdMember pydantic models
│           └── results.py            # Standardized ToolResult model
│
└── tests/
    ├── conftest.py                   # Shared fixtures: mock SSH pool, mock cluster
    ├── test_config.py
    ├── test_ssh_pool.py
    ├── test_diagnostics.py
    ├── test_etcd.py
    ├── test_certificates.py
    ├── test_control_plane.py
    ├── test_safety.py
    └── test_integration.py           # Real SSH tests (env-gated, optional)
```

---

## Phase 1: Foundation

**Goal:** A working MCP server that can SSH into nodes and execute commands.

**Files to create:**
- `pyproject.toml`
- `src/k8s_dr_mcp/__init__.py`
- `src/k8s_dr_mcp/__main__.py`
- `src/k8s_dr_mcp/server.py`
- `src/k8s_dr_mcp/config.py`
- `src/k8s_dr_mcp/models/cluster.py`
- `src/k8s_dr_mcp/models/results.py`
- `src/k8s_dr_mcp/ssh/pool.py`
- `src/k8s_dr_mcp/ssh/executor.py`

### 1.1 pyproject.toml

```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "k8s-dr-mcp"
version = "0.1.0"
description = "Kubernetes Disaster Recovery MCP Server over SSH"
requires-python = ">=3.11"
dependencies = [
    "fastmcp>=2.0.0",
    "asyncssh>=2.17.0",
    "pydantic>=2.5.0",
    "pydantic-settings>=2.1.0",
    "pyyaml>=6.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.0",
    "pytest-asyncio>=0.24",
    "pytest-cov>=5.0",
    "ruff>=0.5.0",
    "mypy>=1.10",
]

[project.scripts]
k8s-dr-mcp = "k8s_dr_mcp.__main__:main"

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]

[tool.ruff]
target-version = "py311"
line-length = 100
```

### 1.2 Configuration System (config.py)

**Environment variables** (prefix `K8S_DR_`):

| Variable | Default | Description |
|----------|---------|-------------|
| `K8S_DR_MODE` | `readonly` | `readonly` or `readwrite` |
| `K8S_DR_LOG_LEVEL` | `INFO` | DEBUG/INFO/WARNING/ERROR |
| `K8S_DR_AUDIT_LOG` | `""` | Path to audit log file (stderr if empty) |
| `K8S_DR_TOOL_GROUPS` | `diagnostics,etcd,certificates,control-plane,kubelet,runtime,network,recovery` | Comma-separated enabled tool groups |
| `K8S_DR_SSH_USER` | `root` | Default SSH user |
| `K8S_DR_SSH_KEY_PATH` | `~/.ssh/id_ed25519` | Default SSH key |
| `K8S_DR_SSH_PORT` | `22` | Default SSH port |
| `K8S_DR_SSH_TIMEOUT` | `30` | SSH connection timeout (seconds) |
| `K8S_DR_SSH_KNOWN_HOSTS` | `~/.ssh/known_hosts` | Known hosts file (`none` to skip) |
| `K8S_DR_CLUSTER_CONFIG` | `./cluster.yaml` | Path to cluster YAML |
| `K8S_DR_BASTION_HOST` | `""` | Bastion/jump host address |
| `K8S_DR_BASTION_USER` | `""` | Bastion SSH user |
| `K8S_DR_BASTION_KEY_PATH` | `""` | Bastion SSH key |
| `K8S_DR_BASTION_PORT` | `22` | Bastion SSH port |

Use `pydantic_settings.BaseSettings` with `env_prefix="K8S_DR_"`.

### 1.3 Cluster YAML Configuration (config.example.yaml)

```yaml
cluster:
  name: example-tst
  etcd_deployment: stacked       # "stacked" (CP nodes) or "external"
  container_runtime: containerd  # "containerd" or "crio"
  cni_plugin: calico             # "calico", "cilium", "flannel", "weave"

  bastion:
    host: bastion.example.com
    user: debian
    key_path: ~/.ssh/cluster_key
    port: 22

  ssh_defaults:
    user: debian
    key_path: ~/.ssh/cluster_key
    port: 22
    sudo: true
    connect_timeout: 30
    command_timeout: 120

  control_plane:
    - name: kube-master-00
      host: 10.0.1.30
      ip: 10.0.1.30
      etcd_member_name: etcd1
    - name: kube-master-01
      host: 10.0.1.31
      ip: 10.0.1.31
      etcd_member_name: etcd2
    - name: kube-master-02
      host: 10.0.1.32
      ip: 10.0.1.32
      etcd_member_name: etcd3

  # External etcd nodes (only if etcd_deployment == "external")
  # etcd_nodes:
  #   - name: etcd-01
  #     host: 10.0.1.50

  workers:
    - name: kube-node-00
      host: 10.0.1.40
    - name: kube-node-01
      host: 10.0.1.41
    - name: kube-node-02
      host: 10.0.1.42

  paths:
    etcd_data_dir: /var/lib/etcd
    etcd_backup_dir: /var/lib/etcd-backup
    k8s_manifests: /etc/kubernetes/manifests
    k8s_pki: /etc/kubernetes/pki
    k8s_pki_etcd: /etc/kubernetes/pki/etcd
    kubelet_config: /var/lib/kubelet/config.yaml
    kubelet_kubeconfig: /etc/kubernetes/kubelet.conf
    kubelet_flags: /var/lib/kubelet/kubeadm-flags.env
    kubelet_service: /etc/systemd/system/kubelet.service
    kubelet_dropin: /etc/systemd/system/kubelet.service.d/10-kubeadm.conf
    containerd_config: /etc/containerd/config.toml
    crio_config: /etc/crio/crio.conf
    cni_bin: /opt/cni/bin
    cni_config: /etc/cni/net.d
```

### 1.4 Pydantic Models (models/cluster.py)

```python
class SSHDefaults(BaseModel):
    user: str = "root"
    key_path: str = "~/.ssh/id_ed25519"
    port: int = 22
    sudo: bool = True
    connect_timeout: int = 30
    command_timeout: int = 120

class BastionConfig(BaseModel):
    host: str = ""
    user: str = ""
    key_path: str = ""
    port: int = 22

class NodeConfig(BaseModel):
    name: str
    host: str
    ip: str | None = None
    etcd_member_name: str | None = None
    ssh_user: str | None = None        # Override ssh_defaults
    ssh_key_path: str | None = None    # Override ssh_defaults

class PathsConfig(BaseModel):
    etcd_data_dir: str = "/var/lib/etcd"
    etcd_backup_dir: str = "/var/lib/etcd-backup"
    k8s_manifests: str = "/etc/kubernetes/manifests"
    k8s_pki: str = "/etc/kubernetes/pki"
    k8s_pki_etcd: str = "/etc/kubernetes/pki/etcd"
    kubelet_config: str = "/var/lib/kubelet/config.yaml"
    kubelet_kubeconfig: str = "/etc/kubernetes/kubelet.conf"
    kubelet_flags: str = "/var/lib/kubelet/kubeadm-flags.env"
    kubelet_service: str = "/etc/systemd/system/kubelet.service"
    kubelet_dropin: str = "/etc/systemd/system/kubelet.service.d/10-kubeadm.conf"
    containerd_config: str = "/etc/containerd/config.toml"
    crio_config: str = "/etc/crio/crio.conf"
    cni_bin: str = "/opt/cni/bin"
    cni_config: str = "/etc/cni/net.d"

class ClusterConfig(BaseModel):
    name: str
    etcd_deployment: str = "stacked"
    container_runtime: str = "containerd"
    cni_plugin: str = "calico"
    bastion: BastionConfig = BastionConfig()
    ssh_defaults: SSHDefaults = SSHDefaults()
    control_plane: list[NodeConfig]
    workers: list[NodeConfig] = []
    paths: PathsConfig = PathsConfig()
```

### 1.5 Standardized Result Model (models/results.py)

```python
class PreflightCheck(BaseModel):
    name: str
    passed: bool
    message: str

class PreflightResult(BaseModel):
    passed: bool
    checks: list[PreflightCheck]

class ToolResult(BaseModel):
    success: bool
    data: Any | None = None
    error: str | None = None
    hint: str | None = None
    description: str | None = None
    pre_flight_checks: PreflightResult | None = None
    backup_path: str | None = None
    warnings: list[str] = []
    node: str | None = None
    duration_ms: int | None = None
```

### 1.6 SSH Connection Pool (ssh/pool.py)

Key design decisions:
- **Persistent connections** — reuse SSH connections across tool calls (vs. per-operation)
- **Bastion tunneling** — AsyncSSH `tunnel` parameter for jump-host proxying
- **Async lock** — prevent race conditions on connection creation
- **Auto-reconnect** — detect closed connections and reconnect transparently
- **Parallel execution** — `run_on_all_control_plane()` for simultaneous multi-node commands

```python
class SSHConnectionPool:
    def __init__(self, cluster_config, ssh_defaults, bastion_config=None): ...
    async def get_connection(self, node_name: str) -> asyncssh.SSHClientConnection: ...
    async def run_on_node(self, node_name: str, command: str, sudo=False, timeout=120) -> SSHCompletedProcess: ...
    async def run_on_all_control_plane(self, command: str, sudo=False) -> dict[str, SSHCompletedProcess]: ...
    async def close_all(self): ...
```

### 1.7 Server Entry Point (server.py)

```python
@lifespan
async def server_lifespan(server):
    settings = get_settings()
    cluster = load_cluster_config(settings.cluster_config)
    pool = SSHConnectionPool(cluster, cluster.ssh_defaults, cluster.bastion)
    try:
        yield {"pool": pool, "cluster": cluster, "settings": settings}
    finally:
        await pool.close_all()

mcp = FastMCP("k8s-dr-mcp", description="...", lifespan=server_lifespan)
register_tools(mcp, settings.enabled_groups)
```

All logs go to **stderr** (MCP protocol: only JSON-RPC on stdout).

### 1.8 Tool Group Activation (tools/__init__.py)

```python
TOOL_GROUPS = {
    "diagnostics": "tools.diagnostics",
    "etcd": "tools.etcd",
    "certificates": "tools.certificates",
    "control-plane": "tools.control_plane",
    "kubelet": "tools.kubelet",
    "runtime": "tools.runtime",
    "network": "tools.network",
    "recovery": "tools.recovery",
}

def register_tools(mcp, enabled_groups: set[str]):
    # "diagnostics" is always implicitly enabled
    for group_name, module_path in TOOL_GROUPS.items():
        if group_name in enabled_groups or group_name == "diagnostics":
            module = import_module(f"k8s_dr_mcp.{module_path}")
            module.register(mcp)
```

This allows reducing context by ~60% when only a subset of tools is needed. Set `K8S_DR_TOOL_GROUPS=diagnostics,etcd` to load only 20 tools instead of ~58.

---

## Phase 2: Diagnostics Tools (Read-Only)

**File:** `src/k8s_dr_mcp/tools/diagnostics.py`

All tools are read-only, safe to run at any time, no confirmation needed.

### Tool Catalog

| # | Tool | Parameters | What It Does |
|---|------|-----------|--------------|
| 1 | `dr_cluster_overview` | none | Parallel SSH to all CP nodes: uptime, load, disk, memory, K8s processes, etcd status. Unified summary. |
| 2 | `dr_check_node` | `node: str` | Single node health: uptime, load average, disk space, memory, OOM kills, failed systemd units. |
| 3 | `dr_check_etcd_health` | `node: str \| None` | `etcdctl endpoint health/status` + `member list`. Calculates quorum status. Uses TLS certs from configured PKI path. |
| 4 | `dr_check_etcd_alarms` | `node: str \| None` | `etcdctl alarm list` — checks for NOSPACE and CORRUPT alarms. |
| 5 | `dr_check_api_health` | `node: str` | `curl -sk https://localhost:6443/healthz`, `/livez`, `/readyz`. Check port 6443 is listening. |
| 6 | `dr_check_ports` | `node: str`, `ports: list[int]` (default: 6443, 2379, 2380, 10250, 10259, 10257) | `ss -tulpn` filtered for K8s ports. Reports which are listening and which process owns them. |
| 7 | `dr_check_services` | `node: str`, `services: list[str]` (default: kubelet, containerd) | `systemctl status` for each service. Returns active/inactive/failed state. |
| 8 | `dr_get_logs` | `node: str`, `unit: str`, `lines: int = 100`, `since: str \| None` | `journalctl -u {unit} -n {lines} [--since {since}]`. Returns log lines. |
| 9 | `dr_check_static_pods` | `node: str` | Lists files in `/etc/kubernetes/manifests/`, validates YAML syntax, extracts image versions and key parameters. |
| 10 | `dr_check_disk_usage` | `node: str`, `paths: list[str]` (default: etcd data dir, /var/log, /) | `df -h` on specified paths. Warns if etcd data dir above 80%. |

### Implementation Pattern

Every diagnostic tool follows this pattern:
```python
def register(mcp: FastMCP):
    @mcp.tool
    async def dr_check_etcd_health(node: str | None = None, ctx: Context = None) -> dict:
        """Check etcd cluster health and quorum status. Read-only."""
        pool = ctx.lifespan_context["pool"]
        cluster = ctx.lifespan_context["cluster"]

        etcdctl_base = (
            "ETCDCTL_API=3 etcdctl"
            f" --endpoints=https://127.0.0.1:2379"
            f" --cacert={cluster.paths.k8s_pki_etcd}/ca.crt"
            f" --cert={cluster.paths.k8s_pki_etcd}/server.crt"
            f" --key={cluster.paths.k8s_pki_etcd}/server.key"
        )

        targets = [node] if node else [n.name for n in cluster.control_plane]
        results = {}
        for target in targets:
            health = await pool.run_on_node(target, f"{etcdctl_base} endpoint health --write-out=json", sudo=True)
            status = await pool.run_on_node(target, f"{etcdctl_base} endpoint status --write-out=json", sudo=True)
            members = await pool.run_on_node(target, f"{etcdctl_base} member list --write-out=json", sudo=True)
            results[target] = {"health": ..., "status": ..., "members": ..., "errors": ...}

        # Compute quorum
        total = len(cluster.control_plane)
        quorum_needed = (total // 2) + 1
        healthy = sum(1 for r in results.values() if ...)
        return {"nodes": results, "quorum": {"total": total, "needed": quorum_needed, "healthy": healthy, "met": healthy >= quorum_needed}}
```

---

## Phase 3: Safety Infrastructure

**Files:** `src/k8s_dr_mcp/safety/preflight.py`, `safety/audit.py`, `safety/backup.py`

### Three-Gate Safety Model

Every destructive tool must pass three gates before executing:

**Gate 1 — Mode Gate:**
```python
if settings.is_readonly:
    return ToolResult(
        success=False,
        error="Server is in read-only mode. Set K8S_DR_MODE=readwrite to enable.",
    )
```

**Gate 2 — Confirmation Gate:**
```python
if not confirm:
    return ToolResult(
        success=False,
        error="Destructive operation. Pass confirm=True to proceed.",
        description="This will [description of what happens].",
        pre_flight_checks=await run_preflight(node, "etcd_restore"),
    )
```
When `confirm=False`, the tool returns what it **would** do plus pre-flight check results, so the LLM can present this to the user.

**Gate 3 — Pre-flight Gate:**
```python
preflight = await run_preflight(node, operation_type)
if not preflight.passed:
    return ToolResult(success=False, error="Pre-flight checks failed", pre_flight_checks=preflight)
```

### Pre-flight Checks (preflight.py)

Checks vary by operation type:

| Operation | Checks |
|-----------|--------|
| `etcd_restore` | SSH connectivity, disk space (2x snapshot size), etcdutl binary exists, snapshot file exists and valid, etcd is stopped |
| `etcd_defrag` | SSH connectivity, etcdctl binary, etcd is running and healthy |
| `cert_renew` | SSH connectivity, kubeadm binary, current certs readable, backup dir writable |
| `component_restart` | SSH connectivity, manifest file exists, crictl binary, container runtime running |
| `kubelet_restart` | SSH connectivity, kubelet service exists |

### Automatic Backup (backup.py)

Before destructive operations:
- **etcd restore/defrag**: `cp -a /var/lib/etcd /var/lib/etcd-backup-{timestamp}`
- **cert renewal**: `tar czf /etc/kubernetes/pki-backup-{timestamp}.tar.gz /etc/kubernetes/pki/`
- **manifest changes**: `cp -a /etc/kubernetes/manifests /etc/kubernetes/manifests-backup-{timestamp}`

### Audit Logging (audit.py)

Every tool call (read and write) is logged as structured JSON to stderr:

```json
{
  "timestamp": "2026-02-26T14:30:00Z",
  "tool": "dr_etcd_restore",
  "node": "kube-master-00",
  "mode": "readwrite",
  "confirm": true,
  "params": {"snapshot_path": "/var/lib/etcd-backup/snapshot.db"},
  "backup_path": "/var/lib/etcd-backup-20260226143000",
  "result": "success",
  "duration_ms": 4523
}
```

Optionally writes to file specified by `K8S_DR_AUDIT_LOG`.

### Error Diagnosis Helper

Common K8s error patterns are matched to provide actionable hints:

```python
ERROR_PATTERNS = {
    "certificate has expired": "Certificates expired. Use dr_certs_renew_all.",
    "connection refused": "Service not running or port not open. Check systemd status.",
    "etcdserver: no leader": "etcd has no leader. May need quorum recovery.",
    "etcdserver: request timed out": "etcd overloaded or disk latency issues.",
    "transport: authentication handshake failed": "etcd TLS cert mismatch. Check PKI.",
    "permission denied": "Insufficient permissions. Ensure sudo access.",
    "database space exceeded": "etcd NOSPACE alarm. Need defrag or compaction.",
}
```

---

## Phase 4: etcd Tools

**File:** `src/k8s_dr_mcp/tools/etcd.py`

The most critical disaster recovery capability.

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_etcd_snapshot` | `node`, `output_path` (default: `/var/lib/etcd-backup/snapshot-{ts}.db`) | readwrite | Take snapshot with `etcdctl snapshot save`, verify with `etcdctl snapshot status`. |
| 2 | `dr_etcd_snapshot_status` | `node`, `snapshot_path` | readonly | `etcdutl snapshot status` — hash, revision, total keys, size. |
| 3 | `dr_etcd_restore` | `node`, `snapshot_path`, `data_dir`, `initial_cluster`, `initial_cluster_token`, `name`, `initial_advertise_peer_urls`, `bump_revision=1000`, `mark_compacted=True`, `confirm=False` | 3-gate | Restore with `etcdutl snapshot restore`. Backs up current data dir first. |
| 4 | `dr_etcd_force_new_cluster` | `node`, `confirm=False` | 3-gate | For total quorum loss: modify etcd static pod manifest to add `--force-new-cluster`, then remove flag after restart. |
| 5 | `dr_etcd_member_list` | `node` | readonly | `etcdctl member list --write-out=table`. |
| 6 | `dr_etcd_member_add` | `node`, `new_member_name`, `peer_urls`, `confirm=False` | 3-gate | `etcdctl member add`. |
| 7 | `dr_etcd_member_remove` | `node`, `member_id`, `confirm=False` | 3-gate | `etcdctl member remove`. |
| 8 | `dr_etcd_alarm_disarm` | `node`, `confirm=False` | 3-gate | `etcdctl alarm disarm`. |
| 9 | `dr_etcd_defrag` | `node`, `confirm=False` | 3-gate | `etcdctl defrag` with automatic backup first. |
| 10 | `dr_etcd_compact` | `node`, `revision: int`, `confirm=False` | 3-gate | `etcdctl compact {revision}`. |

### Key etcd Implementation Notes

- **etcdctl TLS flags** are always needed:
  ```
  --cacert=/etc/kubernetes/pki/etcd/ca.crt
  --cert=/etc/kubernetes/pki/etcd/server.crt
  --key=/etc/kubernetes/pki/etcd/server.key
  ```
- Use `ETCDCTL_API=3` environment variable prefix
- Use `etcdutl` (not `etcdctl`) for snapshot restore — `etcdctl snapshot restore` is deprecated since v3.5.x
- `--bump-revision` and `--mark-compacted` flags are critical for proper restore — they prevent informer cache staleness
- Before restore: must stop kube-apiserver AND etcd (move manifests out of `/etc/kubernetes/manifests/`)
- After restore: move manifests back, kubelet auto-restarts the static pods

---

## Phase 5: Certificate Tools

**File:** `src/k8s_dr_mcp/tools/certificates.py`

Second most common failure mode after etcd.

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_certs_check_expiration` | `node` | readonly | `kubeadm certs check-expiration`. Structured output with days remaining per cert. |
| 2 | `dr_certs_inspect` | `node`, `cert_path` | readonly | `openssl x509 -in {path} -text -noout`. Subject, issuer, dates, SANs. |
| 3 | `dr_certs_inspect_all` | `node` | readonly | Inspect all `.crt` files in `/etc/kubernetes/pki/` and `pki/etcd/`. Expiration summary table. |
| 4 | `dr_certs_check_connectivity` | `node`, `target_host="localhost"`, `target_port=6443` | readonly | `openssl s_client -connect` to verify TLS handshake and chain. |
| 5 | `dr_certs_renew_all` | `node`, `confirm=False` | 3-gate | `kubeadm certs renew all`. Backs up PKI dir first. |
| 6 | `dr_certs_renew_single` | `node`, `cert_name`, `confirm=False` | 3-gate | `kubeadm certs renew {cert_name}`. Valid names: `apiserver`, `apiserver-kubelet-client`, `front-proxy-client`, `etcd-server`, `etcd-peer`, `etcd-healthcheck-client`, `apiserver-etcd-client`. |
| 7 | `dr_certs_backup` | `node`, `backup_path` | readwrite | `tar czf {backup_path} /etc/kubernetes/pki/`. |

### Certificate File Locations

```
/etc/kubernetes/pki/
├── ca.crt, ca.key                          # Root CA
├── apiserver.crt, apiserver.key            # API server
├── apiserver-kubelet-client.crt, .key      # API server -> kubelet
├── front-proxy-ca.crt, front-proxy-ca.key  # Front proxy CA
├── front-proxy-client.crt, .key            # Front proxy
├── sa.key, sa.pub                          # Service account signing
└── etcd/
    ├── ca.crt, ca.key                      # etcd CA
    ├── server.crt, server.key              # etcd server
    ├── peer.crt, peer.key                  # etcd peer
    └── healthcheck-client.crt, .key        # etcd healthcheck
```

### Post-Renewal: Must restart all control plane components
After cert renewal, kube-apiserver, kube-controller-manager, kube-scheduler, and etcd need restart to pick up new certs. For HA clusters: renew on ALL control plane nodes.

---

## Phase 6: Control Plane + Kubelet Tools

### Control Plane (tools/control_plane.py)

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_cp_get_manifest` | `node`, `component` | readonly | Read static pod manifest. Component: `etcd`, `kube-apiserver`, `kube-controller-manager`, `kube-scheduler`. |
| 2 | `dr_cp_validate_manifests` | `node` | readonly | Parse all manifests. Check YAML syntax, required fields, image references, volume mounts. |
| 3 | `dr_cp_backup_manifests` | `node`, `backup_path` | readwrite | Copy all manifests to backup dir. |
| 4 | `dr_cp_restart_component` | `node`, `component`, `confirm=False` | 3-gate | Move manifest out of dir, wait for container to stop (crictl), move back. Kubelet auto-restarts. |
| 5 | `dr_cp_restart_all` | `node`, `confirm=False` | 3-gate | Restart in order: etcd -> apiserver -> controller-manager -> scheduler. |
| 6 | `dr_cp_check_images` | `node` | readonly | Extract images from manifests, check if present locally via `crictl images`. |
| 7 | `dr_cp_diff_manifests` | `node_a`, `node_b` | readonly | Compare manifests between two CP nodes. Find configuration drift. |

**Key:** Static pods are managed by kubelet watching `/etc/kubernetes/manifests/`. Moving a manifest file out stops the pod; moving it back starts it. This works even when the API server is completely down.

### Kubelet (tools/kubelet.py)

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_kubelet_status` | `node` | readonly | `systemctl status kubelet`. |
| 2 | `dr_kubelet_config` | `node` | readonly | Read `/var/lib/kubelet/config.yaml`. |
| 3 | `dr_kubelet_flags` | `node` | readonly | Read `/var/lib/kubelet/kubeadm-flags.env`. |
| 4 | `dr_kubelet_kubeconfig` | `node` | readonly | Read `/etc/kubernetes/kubelet.conf` (masks tokens/keys). |
| 5 | `dr_kubelet_restart` | `node`, `confirm=False` | 3-gate | `systemctl daemon-reload && systemctl restart kubelet`. |
| 6 | `dr_kubelet_logs` | `node`, `lines=100`, `since=None` | readonly | `journalctl -u kubelet`. |

---

## Phase 7: Runtime + Network Tools

### Container Runtime (tools/runtime.py)

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_runtime_status` | `node` | readonly | Check containerd/CRI-O service status. |
| 2 | `dr_runtime_config` | `node` | readonly | Read runtime config file (containerd.toml or crio.conf). |
| 3 | `dr_runtime_containers` | `node`, `filter=None` | readonly | `crictl ps [-a]`. Optionally filter by name/image. |
| 4 | `dr_runtime_container_logs` | `node`, `container_id`, `tail=100` | readonly | `crictl logs --tail {tail} {id}`. |
| 5 | `dr_runtime_images` | `node` | readonly | `crictl images`. |
| 6 | `dr_runtime_restart` | `node`, `confirm=False` | 3-gate | `systemctl restart containerd` (or crio). |

### Network / CNI (tools/network.py)

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_net_cni_config` | `node` | readonly | List and read files in `/etc/cni/net.d/`. |
| 2 | `dr_net_cni_binaries` | `node` | readonly | List `/opt/cni/bin/`, verify expected plugins present. |
| 3 | `dr_net_interfaces` | `node` | readonly | `ip addr show` + `ip route show`. |
| 4 | `dr_net_connectivity` | `source_node`, `target_node`, `port=6443` | readonly | Test TCP connectivity between nodes. |
| 5 | `dr_net_firewall` | `node` | readonly | Check iptables/nftables rules for K8s ports. |
| 6 | `dr_net_dns` | `node` | readonly | Check `/etc/resolv.conf`, test DNS resolution. |

---

## Phase 8: Recovery Workflows

**File:** `src/k8s_dr_mcp/tools/recovery.py`

These orchestrate multiple lower-level tools into complete recovery procedures. They report progress at each step via `ctx.info()`.

| # | Tool | Parameters | Safety | Description |
|---|------|-----------|--------|-------------|
| 1 | `dr_recover_expired_certs` | `nodes=None`, `confirm=False` | 3-gate | Full cert recovery: check expiration -> backup -> renew all certs -> restart all CP components -> verify API health. On all CP nodes. |
| 2 | `dr_recover_etcd_single` | `node`, `snapshot_path`, `confirm=False` | 3-gate | Single-node etcd restore: pre-flight -> stop etcd+apiserver (move manifests) -> backup data dir -> etcdutl restore -> start etcd+apiserver (move manifests back) -> verify health. |
| 3 | `dr_recover_etcd_cluster` | `snapshot_path`, `confirm=False` | 3-gate | HA etcd cluster restore: pre-flight all nodes -> stop all -> backup all -> restore each with correct `--initial-cluster` -> start all simultaneously -> verify quorum -> restart API servers. |
| 4 | `dr_recover_quorum_loss` | `surviving_node`, `confirm=False` | 3-gate | Quorum loss recovery: snapshot surviving member -> `--force-new-cluster` -> verify -> re-add other members one by one. |
| 5 | `dr_recover_full_cluster` | `snapshot_path=None`, `confirm=False` | 3-gate | Complete cluster recovery: diagnose -> fix certs if expired -> restore etcd if needed -> restart CP -> verify kubelet on all nodes -> comprehensive health check. |
| 6 | `dr_generate_recovery_plan` | none | readonly | SSH to all nodes, collect full diagnostics, analyze problems, produce a structured recovery plan with prioritized steps. Does NOT execute anything. |

### Recovery Workflow: etcd Cluster Restore (Detailed)

```
dr_recover_etcd_cluster(snapshot_path="/backup/snap.db", confirm=True):

  Step 1: Pre-flight checks on all CP nodes
    - SSH connectivity to master-00, master-01, master-02
    - snapshot file exists and valid on at least one node
    - Disk space sufficient on all nodes
    - etcdutl binary exists on all nodes

  Step 2: Stop etcd and API server on all nodes (parallel)
    - Move /etc/kubernetes/manifests/etcd.yaml to /tmp/
    - Move /etc/kubernetes/manifests/kube-apiserver.yaml to /tmp/
    - Wait for containers to stop (crictl ps | grep etcd/kube-apiserver)

  Step 3: Backup current etcd data on all nodes (parallel)
    - cp -a /var/lib/etcd /var/lib/etcd-backup-{timestamp}

  Step 4: Copy snapshot to all nodes if needed
    - SCP snapshot from source to other nodes

  Step 5: Restore on each node with correct parameters
    - master-00: etcdutl snapshot restore --name=etcd1 --initial-cluster=etcd1=https://10.0.1.30:2380,etcd2=https://10.0.1.31:2380,etcd3=https://10.0.1.32:2380 ...
    - master-01: etcdutl snapshot restore --name=etcd2 --initial-cluster=... ...
    - master-02: etcdutl snapshot restore --name=etcd3 --initial-cluster=... ...

  Step 6: Move data dirs to correct location
    - mv restored-dir/* /var/lib/etcd/

  Step 7: Start etcd on all nodes (parallel)
    - Move etcd.yaml back to /etc/kubernetes/manifests/

  Step 8: Wait for etcd cluster to form (poll health)

  Step 9: Start API servers
    - Move kube-apiserver.yaml back to /etc/kubernetes/manifests/

  Step 10: Verify
    - etcdctl endpoint health (all members)
    - etcdctl member list (all members present)
    - curl localhost:6443/healthz (API server responding)
```

---

## Phase 9: Polish

### Dockerfile

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml .
COPY src/ ./src/
RUN pip install --no-cache-dir .
RUN useradd -m -u 1000 mcpuser && chown -R mcpuser:mcpuser /app
USER mcpuser
VOLUME ["/home/mcpuser/.ssh"]
ENTRYPOINT ["python", "-m", "k8s_dr_mcp"]
```

### Claude Code Integration

Add to project `.mcp.json`:

```json
{
  "mcpServers": {
    "k8s-dr": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "k8s_dr_mcp"],
      "env": {
        "K8S_DR_MODE": "readonly",
        "K8S_DR_CLUSTER_CONFIG": "./cluster.yaml",
        "K8S_DR_SSH_KEY_PATH": "~/.ssh/cluster_key",
        "K8S_DR_SSH_USER": "debian",
        "K8S_DR_BASTION_HOST": "bastion.example.com",
        "K8S_DR_BASTION_USER": "debian",
        "K8S_DR_BASTION_KEY_PATH": "~/.ssh/cluster_key",
        "K8S_DR_TOOL_GROUPS": "diagnostics,etcd,certificates,control-plane"
      }
    }
  }
}
```

For emergency readwrite mode: change `K8S_DR_MODE` to `readwrite` and enable all tool groups.

### Testing Strategy

1. **Unit tests** (no SSH): Mock SSH pool, test all tools with predefined command outputs, test safety gates, test config parsing
2. **Integration tests** (real SSH, env-gated): `K8S_DR_INTEGRATION_TEST=1 pytest tests/test_integration.py`
3. **Manual smoke test**: `python -m k8s_dr_mcp` then call `dr_cluster_overview` via Claude Code
4. **Safety verification**: Confirm destructive tools blocked in readonly mode, blocked without confirm=True, pre-flight checks work

### Verification Checklist

- [ ] `pip install -e ".[dev]"` succeeds
- [ ] `python -m k8s_dr_mcp` starts and registers tools
- [ ] `pytest tests/ -v` passes
- [ ] Readonly mode blocks all destructive operations
- [ ] `dr_cluster_overview` returns data from real nodes (manual test)
- [ ] Claude Code can discover and call tools via MCP
- [ ] Audit log captures all operations
- [ ] Bastion tunneling works for SSH connections

---

## Summary

**~58 MCP tools** across 8 categories, built with Python FastMCP + AsyncSSH, designed for Kubernetes disaster recovery when the control plane is down. Three-gate safety model ensures destructive operations require explicit mode, confirmation, and pre-flight checks. Tool group activation reduces LLM context usage by up to 60%.
