"""Pydantic models for cluster topology and configuration."""

from __future__ import annotations

from pydantic import BaseModel


class SSHDefaults(BaseModel):
    """Default SSH connection settings, can be overridden per node."""

    user: str = "root"
    key_path: str = "~/.ssh/id_ed25519"
    port: int = 22
    sudo: bool = True
    connect_timeout: int = 30
    command_timeout: int = 120


class BastionConfig(BaseModel):
    """Bastion/jump host configuration for reaching private networks."""

    host: str = ""
    user: str = ""
    key_path: str = ""
    port: int = 22


class NodeConfig(BaseModel):
    """Configuration for a single cluster node."""

    name: str
    host: str
    ip: str | None = None
    etcd_member_name: str | None = None
    ssh_user: str | None = None
    ssh_key_path: str | None = None


class PathsConfig(BaseModel):
    """File paths on cluster nodes for Kubernetes components."""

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
    # etcd cert paths (kubespray uses /etc/ssl/etcd/ssl with .pem files)
    etcd_cert_dir: str = "/etc/kubernetes/pki/etcd"
    etcd_ca_cert: str = "ca.crt"
    etcd_client_cert: str = "server.crt"  # supports {node} placeholder
    etcd_client_key: str = "server.key"  # supports {node} placeholder
    etcd_env_file: str = ""  # kubespray: /etc/etcd.env


class ClusterConfig(BaseModel):
    """Full cluster topology and configuration."""

    name: str
    etcd_deployment: str = "stacked"  # stacked | external | host
    container_runtime: str = "containerd"
    cni_plugin: str = "calico"
    cert_management: str = "kubeadm"  # kubeadm | script
    bastion: BastionConfig = BastionConfig()
    ssh_defaults: SSHDefaults = SSHDefaults()
    control_plane: list[NodeConfig]
    etcd_nodes: list[NodeConfig] = []
    workers: list[NodeConfig] = []
    paths: PathsConfig = PathsConfig()

    @property
    def is_host_etcd(self) -> bool:
        """True when etcd runs as a host systemd service (not a static pod)."""
        return self.etcd_deployment == "host"

    def get_etcd_nodes(self) -> list[NodeConfig]:
        """Return etcd nodes: external etcd_nodes if set, otherwise control_plane."""
        if self.etcd_deployment == "external" and self.etcd_nodes:
            return self.etcd_nodes
        return self.control_plane

    def get_all_nodes(self) -> list[NodeConfig]:
        """Return all nodes in the cluster."""
        nodes = list(self.control_plane)
        if self.etcd_deployment == "external":
            nodes.extend(self.etcd_nodes)
        nodes.extend(self.workers)
        return nodes

    def find_node(self, name: str) -> NodeConfig | None:
        """Find a node by name across all node groups."""
        for node in self.get_all_nodes():
            if node.name == name:
                return node
        return None
