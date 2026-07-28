"""Tests for configuration loading."""

import os

import pytest
import yaml

from k8s_dr_mcp.config import Settings, load_cluster_config


class TestSettings:
    def test_defaults(self, monkeypatch):
        # Must be hermetic: a developer following the README will have a real .env
        # and exported K8S_DR_* vars, neither of which may leak into this assertion.
        for key in list(os.environ):
            if key.startswith("K8S_DR_"):
                monkeypatch.delenv(key, raising=False)
        settings = Settings(_env_file=None)
        assert settings.mode == "readonly"
        assert settings.log_level == "INFO"
        assert settings.ssh_user == "root"
        assert settings.ssh_port == 22
        assert settings.is_readonly is True

    def test_readwrite_mode(self):
        settings = Settings(mode="readwrite")
        assert settings.is_readonly is False

    def test_enabled_groups(self):
        settings = Settings(tool_groups="diagnostics,etcd")
        assert settings.enabled_groups == {"diagnostics", "etcd"}

    def test_enabled_groups_all(self):
        settings = Settings()
        groups = settings.enabled_groups
        assert "diagnostics" in groups
        assert "etcd" in groups
        assert "certificates" in groups
        assert "control-plane" in groups
        assert "kubelet" in groups
        assert "runtime" in groups
        assert "network" in groups
        assert "recovery" in groups

    def test_env_prefix(self, monkeypatch):
        monkeypatch.setenv("K8S_DR_MODE", "readwrite")
        monkeypatch.setenv("K8S_DR_SSH_PORT", "2222")
        settings = Settings()
        assert settings.mode == "readwrite"
        assert settings.ssh_port == 2222


class TestLoadClusterConfig:
    def test_load_valid_yaml(self, tmp_path):
        config = {
            "cluster": {
                "name": "test",
                "control_plane": [
                    {"name": "cp-1", "host": "10.0.0.1"},
                ],
            }
        }
        config_file = tmp_path / "cluster.yaml"
        config_file.write_text(yaml.dump(config))

        cluster = load_cluster_config(str(config_file))
        assert cluster.name == "test"
        assert len(cluster.control_plane) == 1
        assert cluster.control_plane[0].name == "cp-1"

    def test_load_with_defaults(self, tmp_path):
        config = {
            "cluster": {
                "name": "test",
                "control_plane": [{"name": "cp-1", "host": "10.0.0.1"}],
            }
        }
        config_file = tmp_path / "cluster.yaml"
        config_file.write_text(yaml.dump(config))

        cluster = load_cluster_config(str(config_file))
        assert cluster.etcd_deployment == "stacked"
        assert cluster.container_runtime == "containerd"
        assert cluster.paths.etcd_data_dir == "/var/lib/etcd"

    def test_load_missing_file(self):
        with pytest.raises(FileNotFoundError):
            load_cluster_config("/nonexistent/cluster.yaml")

    def test_load_with_workers(self, tmp_path):
        config = {
            "cluster": {
                "name": "test",
                "control_plane": [{"name": "cp-1", "host": "10.0.0.1"}],
                "workers": [
                    {"name": "w-1", "host": "10.0.0.10"},
                    {"name": "w-2", "host": "10.0.0.11"},
                ],
            }
        }
        config_file = tmp_path / "cluster.yaml"
        config_file.write_text(yaml.dump(config))

        cluster = load_cluster_config(str(config_file))
        assert len(cluster.workers) == 2

    def test_load_external_etcd(self, tmp_path):
        config = {
            "cluster": {
                "name": "test",
                "etcd_deployment": "external",
                "control_plane": [{"name": "cp-1", "host": "10.0.0.1"}],
                "etcd_nodes": [
                    {"name": "etcd-1", "host": "10.0.0.21"},
                    {"name": "etcd-2", "host": "10.0.0.22"},
                ],
            }
        }
        config_file = tmp_path / "cluster.yaml"
        config_file.write_text(yaml.dump(config))

        cluster = load_cluster_config(str(config_file))
        assert cluster.etcd_deployment == "external"
        assert len(cluster.get_etcd_nodes()) == 2
