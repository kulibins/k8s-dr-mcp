# Kubespray Adoption Plan for k8s-dr-mcp

> **Historical design document.** This records the original plan and is kept for context on
> *why* things are built the way they are. It is **not** maintained and may disagree with the
> shipped code — the [README](../README.md) is the authoritative reference.

## Cluster Profile

| Property | Value |
|----------|-------|
| Kubernetes | 1.34.3 |
| etcd | Host systemd service (`etcd_deployment_type: host`) |
| Container runtime | containerd |
| CNI | Cilium (VXLAN, kube-proxy replacement via eBPF) |
| Cloud provider | OpenStack CCM (external) + Cinder CSI |
| Cert management | Script-generated (`.pem` format) |
| Nodes | 3 CP + 10 workers (baremetal REGION1 + cloud VA) |
| SSH | `debian` user via bastion `bastion.example.com`, key `~/.ssh/cluster_key` |

## Gap Analysis

### What works as-is (just needs correct cluster.yaml)

- `dr_cluster_overview`, `dr_check_node`, `dr_check_ports`, `dr_check_services`
- `dr_check_api_health`, `dr_check_disk_usage`, `dr_get_logs`, `dr_check_static_pods`
- `dr_kubelet_status`, `dr_kubelet_restart`, `dr_kubelet_logs`
- `dr_runtime_status`, `dr_runtime_containers`, `dr_runtime_images`, `dr_runtime_restart`
- `dr_net_interfaces`, `dr_net_connectivity`, `dr_net_firewall`, `dr_net_dns`

### What breaks and needs code changes

| # | Issue | Root Cause | Affected Tools |
|---|-------|-----------|----------------|
| 1 | **etcd cert paths & filenames** | Kubespray uses `/etc/ssl/etcd/ssl/{ca,admin-<host>,member-<host>}.pem`, code hardcodes `ca.crt/server.crt/server.key` | All etcd tools, all recovery tools, diagnostics (`dr_check_etcd_*`) |
| 2 | **etcd is systemd service, not static pod** | `dr_cp_restart_component("etcd")` moves manifest out — no manifest exists for etcd | `dr_cp_restart_component`, `dr_cp_restart_all`, all recovery workflows |
| 3 | **K8s cert path** | Kubespray uses `/etc/kubernetes/ssl/` with `.pem` files, code defaults to `/etc/kubernetes/pki/` with `.crt` | `dr_certs_inspect_all`, `dr_certs_check_expiration`, backup/restore |
| 4 | **kubelet config path** | Kubespray uses `/etc/kubernetes/kubelet-config.yaml`, code defaults to `/var/lib/kubelet/config.yaml` | `dr_kubelet_config` |
| 5 | **kubelet flags path** | Kubespray uses `/etc/kubernetes/kubelet.env`, code defaults to `/var/lib/kubelet/kubeadm-flags.env` | `dr_kubelet_flags` |
| 6 | **`kubeadm certs` commands** | With `cert_management: script`, kubeadm may not manage certs — `kubeadm certs renew all` may fail | `dr_certs_renew_all`, `dr_certs_renew_single`, `dr_recover_expired_certs` |
| 7 | **force-new-cluster** | `dr_etcd_force_new_cluster` modifies etcd static pod manifest — no manifest for host etcd | `dr_etcd_force_new_cluster`, `dr_recover_quorum_loss` |
| 8 | **Cilium replaces kube-proxy** | No kube-proxy pods/process; Cilium-specific diagnostics missing | `dr_net_cni_config` (minimal CNI files), no Cilium health tools |

---

## Implementation Steps

### Step 1: Extend `ClusterConfig` model with etcd deployment config (~1.5K tokens)

**File:** `src/k8s_dr_mcp/models/cluster.py`

Add etcd-specific cert path fields to `PathsConfig`:

```python
# New fields in PathsConfig
etcd_cert_dir: str = "/etc/kubernetes/pki/etcd"     # kubespray: /etc/ssl/etcd/ssl
etcd_ca_cert: str = "ca.crt"                         # kubespray: ca.pem
etcd_client_cert: str = "server.crt"                 # kubespray: admin-{node}.pem
etcd_client_key: str = "server.key"                  # kubespray: admin-{node}-key.pem
etcd_env_file: str = ""                              # kubespray: /etc/etcd.env
```

Add `etcd_deployment` field to `ClusterConfig`:

```python
etcd_deployment: str = "stacked"  # stacked | external | host
```

When `etcd_deployment: host`, etcd is managed via `systemctl` not manifests.

Add per-node etcd cert template support since kubespray embeds hostname in cert filenames.

---

### Step 2: Make `build_etcdctl_cmd` configurable (~1.5K tokens)

**File:** `src/k8s_dr_mcp/ssh/executor.py`

Current hardcoded:
```python
f"--cacert={pki_etcd_path}/ca.crt"
f"--cert={pki_etcd_path}/server.crt"
f"--key={pki_etcd_path}/server.key"
```

Change to accept cert filenames or use env file:

```python
def build_etcdctl_cmd(
    cluster: ClusterConfig,
    node_name: str,
    extra_args: str = "",
) -> str:
    paths = cluster.paths
    # If etcd env file is configured (kubespray host mode), source it
    if paths.etcd_env_file:
        return f"source {paths.etcd_env_file} && ETCDCTL_API=3 etcdctl {extra_args}".strip()
    # Otherwise build explicit flags
    cert_dir = paths.etcd_cert_dir
    ca = paths.etcd_ca_cert
    # Resolve per-node cert names (replace {node} placeholder)
    cert = paths.etcd_client_cert.replace("{node}", node_name)
    key = paths.etcd_client_key.replace("{node}", node_name)
    return (
        f"ETCDCTL_API=3 etcdctl"
        f" --endpoints=https://127.0.0.1:2379"
        f" --cacert={cert_dir}/{ca}"
        f" --cert={cert_dir}/{cert}"
        f" --key={cert_dir}/{key}"
        f" {extra_args}"
    ).strip()
```

**Impact:** Signature changes from `build_etcdctl_cmd(pki_path, args)` to `build_etcdctl_cmd(cluster, node, args)`. All callers need updating.

---

### Step 3: Update all `build_etcdctl_cmd` callers (~3K tokens)

**Files:** `tools/diagnostics.py`, `tools/etcd.py`, `tools/recovery.py`

Every call currently looks like:
```python
cmd = build_etcdctl_cmd(cluster.paths.k8s_pki_etcd, "endpoint health")
```

Change to:
```python
cmd = build_etcdctl_cmd(cluster, node, "endpoint health")
```

~15 call sites across 3 files.

---

### Step 4: etcd systemd support in control plane tools (~3K tokens)

**File:** `src/k8s_dr_mcp/tools/control_plane.py`

**4a.** `dr_cp_restart_component`: When component is `etcd` and `cluster.etcd_deployment == "host"`, use `systemctl restart etcd` instead of manifest move pattern.

**4b.** `dr_cp_restart_all`: Skip manifest-based etcd restart when host mode; use `systemctl restart etcd` first, then manifest-move for apiserver/controller-manager/scheduler.

**4c.** `dr_cp_get_manifest`: When component is `etcd` and host mode, return `/etc/etcd.env` content instead (the equivalent config).

**4d.** `dr_cp_validate_manifests`: Skip etcd.yaml validation when host mode.

---

### Step 5: etcd systemd support in etcd tools (~2K tokens)

**File:** `src/k8s_dr_mcp/tools/etcd.py`

**5a.** `dr_etcd_force_new_cluster`: When host mode, modify `/etc/etcd.env` to add `ETCD_FORCE_NEW_CLUSTER=true`, restart via `systemctl restart etcd`, wait, remove flag, restart again.

---

### Step 6: etcd systemd support in recovery workflows (~5K tokens)

**File:** `src/k8s_dr_mcp/tools/recovery.py`

All 5 destructive recovery tools stop/start etcd by moving manifests. Add conditional logic:

```python
async def _stop_etcd(pool, cluster, node):
    if cluster.etcd_deployment == "host":
        await pool.run_on_node(node, "systemctl stop etcd")
    else:
        await pool.run_on_node(node, f"mv {manifests}/etcd.yaml /tmp/etcd.yaml.dr-backup")

async def _start_etcd(pool, cluster, node):
    if cluster.etcd_deployment == "host":
        await pool.run_on_node(node, "systemctl start etcd")
    else:
        await pool.run_on_node(node, f"mv /tmp/etcd.yaml.dr-backup {manifests}/etcd.yaml")
```

Apply to: `dr_recover_expired_certs`, `dr_recover_etcd_single`, `dr_recover_etcd_cluster`, `dr_recover_quorum_loss`, `dr_recover_full_cluster`.

---

### Step 7: Certificate inspection for `.pem` files (~1.5K tokens)

**File:** `src/k8s_dr_mcp/tools/certificates.py`

**7a.** `dr_certs_inspect_all`: Currently iterates `{pki}/*.crt` and `{pki_etcd}/*.crt`. Change to also iterate `*.pem` files, or make the glob pattern configurable.

**7b.** `dr_certs_check_expiration`: When `cert_management != kubeadm`, the `kubeadm certs check-expiration` command won't work. Add fallback: iterate all cert files and use `openssl x509 -enddate` directly.

**7c.** `dr_certs_renew_all` / `dr_certs_renew_single`: When `cert_management: script`, `kubeadm certs renew` won't work. Add a warning and suggest running the kubespray cert renewal playbook instead.

---

### Step 8: Update PathsConfig defaults and kubelet paths (~1K tokens)

**File:** `src/k8s_dr_mcp/models/cluster.py`

No default changes needed (defaults stay kubeadm-compatible), but the cluster.yaml for this deployment will override:

```yaml
paths:
  k8s_pki: /etc/kubernetes/ssl
  k8s_pki_etcd: /etc/ssl/etcd/ssl
  kubelet_config: /etc/kubernetes/kubelet-config.yaml
  kubelet_flags: /etc/kubernetes/kubelet.env
  kubelet_kubeconfig: /etc/kubernetes/kubelet.conf  # same
  etcd_cert_dir: /etc/ssl/etcd/ssl
  etcd_ca_cert: ca.pem
  etcd_client_cert: admin-{node}.pem
  etcd_client_key: admin-{node}-key.pem
  etcd_env_file: /etc/etcd.env
```

---

### Step 9: Add Cilium network diagnostics (~3K tokens)

**File:** `src/k8s_dr_mcp/tools/network.py`

Add 3 new tools:

| Tool | Command | Description |
|------|---------|-------------|
| `dr_net_cilium_status(node)` | `cilium status --brief` | Cilium agent health, datapath mode, KVstore |
| `dr_net_cilium_connectivity(node)` | `cilium connectivity test --single-node` | Quick connectivity validation |
| `dr_net_hubble_status(node)` | `hubble status` + `hubble observe --last 20` | Hubble relay health + recent flow events |

These are read-only and complement existing network tools.

---

### Step 10: Create production cluster.yaml (~1.5K tokens)

**File:** `cluster.yaml` (or `cluster.prod.yaml`)

```yaml
cluster:
  name: example-prod
  etcd_deployment: host
  container_runtime: containerd
  cni_plugin: cilium

  ssh_defaults:
    user: debian
    key_path: ~/.ssh/cluster_key
    port: 22
    sudo: true
    connect_timeout: 30
    command_timeout: 120

  bastion:
    host: bastion.example.com
    user: debian
    key_path: ~/.ssh/cluster_key
    port: 22

  control_plane:
    - name: example-prod-kube-master-00
      host: 10.0.2.30
      ip: 10.0.2.30
      etcd_member_name: etcd1
    - name: example-prod-kube-master-01
      host: 10.0.2.31
      ip: 10.0.2.31
      etcd_member_name: etcd2
    - name: example-prod-kube-master-02
      host: 10.0.2.32
      ip: 10.0.2.32
      etcd_member_name: etcd3

  workers:
    - { name: example-prod-kube-node-00, host: 10.0.2.40, ip: 10.0.2.40 }
    - { name: example-prod-kube-node-01, host: 10.0.2.41, ip: 10.0.2.41 }
    - { name: example-prod-kube-node-02, host: 10.0.2.42, ip: 10.0.2.42 }
    - { name: example-prod-kube-node-03, host: 10.0.2.43, ip: 10.0.2.43 }
    - { name: example-prod-kube-node-04, host: 10.0.2.44, ip: 10.0.2.44 }
    - { name: example-prod-kube-node-05, host: 10.0.2.45, ip: 10.0.2.45 }
    - { name: example-prod-kube-node-06, host: 10.0.2.46, ip: 10.0.2.46 }
    - { name: example-prod-kube-node-07, host: 10.0.2.47, ip: 10.0.2.47 }
    - { name: example-prod-kube-node-i-08, host: 10.0.2.48, ip: 10.0.2.48 }
    - { name: example-prod-kube-node-i-09, host: 10.0.2.49, ip: 10.0.2.49 }

  paths:
    etcd_data_dir: /var/lib/etcd
    etcd_backup_dir: /var/lib/etcd-backup
    k8s_manifests: /etc/kubernetes/manifests
    k8s_pki: /etc/kubernetes/ssl
    k8s_pki_etcd: /etc/ssl/etcd/ssl
    kubelet_config: /etc/kubernetes/kubelet-config.yaml
    kubelet_kubeconfig: /etc/kubernetes/kubelet.conf
    kubelet_flags: /etc/kubernetes/kubelet.env
    containerd_config: /etc/containerd/config.toml
    cni_bin: /opt/cni/bin
    cni_config: /etc/cni/net.d
    # Kubespray host-etcd specific
    etcd_cert_dir: /etc/ssl/etcd/ssl
    etcd_ca_cert: ca.pem
    etcd_client_cert: "admin-{node}.pem"
    etcd_client_key: "admin-{node}-key.pem"
    etcd_env_file: /etc/etcd.env
```

---

### Step 11: Update tests (~3K tokens)

**Files:** `tests/test_etcd.py`, `tests/test_control_plane.py`, `tests/test_certificates.py`, `tests/conftest.py`

- Add `kubespray_cluster` fixture with `etcd_deployment: "host"` and kubespray paths
- Add `kubespray_context` fixture combining kubespray cluster + readwrite settings
- Test etcd tools with kubespray config (systemd restart, env file sourcing)
- Test certificate inspection with `.pem` files
- Test control plane restart with host etcd

---

## Token Estimates Summary

| Step | Description | Files Changed | Est. Tokens |
|------|-------------|---------------|-------------|
| 1 | Extend ClusterConfig model | `models/cluster.py` | ~1,500 |
| 2 | Make `build_etcdctl_cmd` configurable | `ssh/executor.py` | ~1,500 |
| 3 | Update all `build_etcdctl_cmd` callers | `diagnostics.py`, `etcd.py`, `recovery.py` | ~3,000 |
| 4 | etcd systemd in control plane tools | `control_plane.py` | ~3,000 |
| 5 | etcd systemd in etcd tools | `etcd.py` | ~2,000 |
| 6 | etcd systemd in recovery workflows | `recovery.py` | ~5,000 |
| 7 | Certificate `.pem` support | `certificates.py` | ~1,500 |
| 8 | PathsConfig + kubelet paths | `models/cluster.py` | ~1,000 |
| 9 | Cilium network diagnostics | `network.py` | ~3,000 |
| 10 | Production cluster.yaml | `cluster.prod.yaml` | ~1,500 |
| 11 | Test updates | `tests/*.py` | ~3,000 |
| | **Total** | **11 files** | **~26,500** |

---

## Execution Order

```
Step 1 + 8 → Step 2 → Step 3 → Steps 4,5,6,7 (parallel) → Step 9 → Step 10 → Step 11
```

Steps 1+8 and 2 are foundational (model + executor changes). Step 3 updates all callers. Steps 4-7 can be done in parallel since they modify different files. Step 9 adds new tools. Step 10 creates config. Step 11 validates everything.

---

## Risk Assessment

| Risk | Impact | Mitigation |
|------|--------|------------|
| `kubeadm certs renew` fails on kubespray | Cert renewal tools unusable | Step 7c: detect and suggest kubespray playbook |
| etcd cert filename has hostname | Wrong node gets wrong cert | Step 2: `{node}` template in cert filenames |
| Cilium tools not available on nodes | `cilium` CLI may not be in PATH | Use `cilium` from Cilium agent pod or check PATH |
| Bastion SSH tunneling latency | Parallel SSH commands slower | Already handled by AsyncSSH tunnel support |
| `/etc/etcd.env` format changes | `source` may break | Validate env file exists before sourcing |

---

## Validation Checklist

After implementation, verify on the live cluster:

1. `dr_cluster_overview()` — all 3 CP nodes reachable via bastion
2. `dr_check_etcd_health()` — etcd healthy using kubespray cert paths
3. `dr_kubelet_config(node="example-prod-kube-master-00")` — reads `/etc/kubernetes/kubelet-config.yaml`
4. `dr_certs_inspect_all(node="example-prod-kube-master-00")` — finds `.pem` certs
5. `dr_net_cilium_status(node="example-prod-kube-master-00")` — Cilium agent healthy
6. `dr_cp_get_manifest(node="...", component="kube-apiserver")` — returns manifest
7. `dr_cp_get_manifest(node="...", component="etcd")` — returns `/etc/etcd.env` (host mode)
8. `dr_etcd_member_list(node="...")` — lists 3 members using admin certs
9. `dr_generate_recovery_plan()` — full diagnostic completes without errors
