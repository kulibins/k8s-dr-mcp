"""Configuration loading from environment variables and cluster YAML."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from k8s_dr_mcp.models.cluster import ClusterConfig


class Settings(BaseSettings):
    """Application settings loaded from K8S_DR_* environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="K8S_DR_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    mode: str = Field(default="readonly")
    log_level: str = Field(default="INFO")
    audit_log: str = Field(default="")
    tool_groups: str = Field(
        default="diagnostics,etcd,certificates,control-plane,kubelet,runtime,network,recovery"
    )
    ssh_user: str = Field(default="root")
    ssh_key_path: str = Field(default="~/.ssh/id_ed25519")
    ssh_port: int = Field(default=22)
    ssh_timeout: int = Field(default=30)
    ssh_known_hosts: str = Field(default="~/.ssh/known_hosts")
    cluster_config: str = Field(default="./cluster.yaml")
    bastion_host: str = Field(default="")
    bastion_user: str = Field(default="")
    bastion_key_path: str = Field(default="")
    bastion_port: int = Field(default=22)

    @property
    def is_readonly(self) -> bool:
        return self.mode == "readonly"

    @property
    def enabled_groups(self) -> set[str]:
        return {g.strip() for g in self.tool_groups.split(",")}


@lru_cache
def get_settings() -> Settings:
    """Get cached application settings."""
    return Settings()


def load_cluster_config(config_path: str) -> ClusterConfig:
    """Load cluster configuration from a YAML file."""
    path = Path(config_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Cluster config not found: {path}")

    with open(path) as f:
        raw = yaml.safe_load(f)

    cluster_data = raw.get("cluster", raw)
    return ClusterConfig(**cluster_data)
