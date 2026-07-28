"""Tests for SSH pool and command results."""


from k8s_dr_mcp.models.cluster import ClusterConfig, NodeConfig, PathsConfig
from k8s_dr_mcp.ssh.executor import build_etcdctl_cmd
from k8s_dr_mcp.ssh.pool import CommandError, CommandResult


class TestCommandResult:
    def test_success(self):
        r = CommandResult(node="cp-1", command="echo ok", returncode=0, stdout="ok\n", stderr="")
        assert r.success is True

    def test_failure(self):
        r = CommandResult(node="cp-1", command="false", returncode=1, stdout="", stderr="error")
        assert r.success is False

    def test_properties(self):
        r = CommandResult(node="cp-1", command="ls", returncode=0, stdout="file.txt\n", stderr="")
        assert r.node == "cp-1"
        assert r.command == "ls"
        assert r.stdout == "file.txt\n"


class TestCommandError:
    def test_always_false(self):
        e = CommandError(node="cp-1", command="ssh fail", error="Connection refused")
        assert e.success is False

    def test_default_returncode(self):
        e = CommandError(node="cp-1", command="cmd", error="err")
        assert e.returncode == -1

    def test_properties(self):
        e = CommandError(node="cp-1", command="cmd", error="timeout", returncode=-1)
        assert e.node == "cp-1"
        assert e.error == "timeout"


class TestClusterNodeResolution:
    def test_find_node(self, sample_cluster):
        node = sample_cluster.find_node("cp-1")
        assert node is not None
        assert node.host == "10.0.0.11"

    def test_find_worker(self, sample_cluster):
        node = sample_cluster.find_node("worker-1")
        assert node is not None
        assert node.host == "10.0.0.31"

    def test_find_missing(self, sample_cluster):
        node = sample_cluster.find_node("nonexistent")
        assert node is None

    def test_get_all_nodes(self, sample_cluster):
        all_nodes = sample_cluster.get_all_nodes()
        assert len(all_nodes) == 6  # 3 CP + 3 workers

    def test_get_etcd_nodes_stacked(self, sample_cluster):
        etcd_nodes = sample_cluster.get_etcd_nodes()
        assert len(etcd_nodes) == 3
        assert etcd_nodes[0].name == "cp-1"

    def test_is_host_etcd_false(self, sample_cluster):
        assert sample_cluster.is_host_etcd is False

    def test_is_host_etcd_true(self, kubespray_cluster):
        assert kubespray_cluster.is_host_etcd is True


class TestBuildEtcdctlCmd:
    """Test build_etcdctl_cmd with different cluster configs."""

    def test_kubeadm_default(self, sample_cluster):
        cmd = build_etcdctl_cmd(sample_cluster, "cp-1", "endpoint health")
        assert "--cacert=/etc/kubernetes/pki/etcd/ca.crt" in cmd
        assert "--cert=/etc/kubernetes/pki/etcd/server.crt" in cmd
        assert "--key=/etc/kubernetes/pki/etcd/server.key" in cmd
        assert "endpoint health" in cmd

    def test_kubespray_env_file(self, kubespray_cluster):
        cmd = build_etcdctl_cmd(kubespray_cluster, "cp-1", "endpoint health")
        assert "source /etc/etcd.env" in cmd
        assert "etcdctl" in cmd
        assert "endpoint health" in cmd
        # Should NOT have explicit cert flags when using env file
        assert "--cacert" not in cmd

    def test_kubespray_explicit_certs(self):
        """When etcd_env_file is empty, use explicit cert paths with {node} template."""
        cluster = ClusterConfig(
            name="test",
            etcd_deployment="host",
            control_plane=[NodeConfig(name="master-1", host="10.0.0.1")],
            paths=PathsConfig(
                etcd_cert_dir="/etc/ssl/etcd/ssl",
                etcd_ca_cert="ca.pem",
                etcd_client_cert="admin-{node}.pem",
                etcd_client_key="admin-{node}-key.pem",
                etcd_env_file="",
            ),
        )
        cmd = build_etcdctl_cmd(cluster, "master-1", "member list")
        assert "--cacert=/etc/ssl/etcd/ssl/ca.pem" in cmd
        assert "--cert=/etc/ssl/etcd/ssl/admin-master-1.pem" in cmd
        assert "--key=/etc/ssl/etcd/ssl/admin-master-1-key.pem" in cmd
