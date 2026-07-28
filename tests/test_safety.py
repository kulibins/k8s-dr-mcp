"""Tests for the safety module (gates, backup, audit, preflight)."""



from k8s_dr_mcp.config import Settings
from k8s_dr_mcp.models.results import PreflightCheck, PreflightResult
from k8s_dr_mcp.safety.gates import (
    check_confirm_gate,
    check_mode_gate,
    check_preflight_gate,
    run_safety_gates,
)


class TestModeGate:
    def test_readonly_blocks(self):
        settings = Settings(mode="readonly")
        result = check_mode_gate(settings)
        assert result is not None
        assert result.success is False
        assert "read-only" in result.error

    def test_readwrite_passes(self):
        settings = Settings(mode="readwrite")
        result = check_mode_gate(settings)
        assert result is None


class TestConfirmGate:
    def test_no_confirm_blocks(self):
        result = check_confirm_gate(False, "Test operation")
        assert result is not None
        assert result.success is False
        assert "confirm" in result.error.lower()

    def test_confirm_passes(self):
        result = check_confirm_gate(True, "Test operation")
        assert result is None

    def test_preview_includes_description(self):
        result = check_confirm_gate(False, "Will delete everything")
        assert result.description == "Will delete everything"

    def test_preview_includes_preflight(self):
        preflight = PreflightResult(
            passed=True,
            checks=[PreflightCheck(name="test", passed=True, message="ok")],
        )
        result = check_confirm_gate(False, "Test op", preflight)
        assert result.pre_flight_checks is not None


class TestPreflightGate:
    def test_all_passed(self):
        preflight = PreflightResult(
            passed=True,
            checks=[
                PreflightCheck(name="ssh", passed=True, message="ok"),
                PreflightCheck(name="disk", passed=True, message="ok"),
            ],
        )
        result = check_preflight_gate(preflight)
        assert result is None

    def test_failed_check_blocks(self):
        preflight = PreflightResult(
            passed=False,
            checks=[
                PreflightCheck(name="ssh", passed=True, message="ok"),
                PreflightCheck(name="disk", passed=False, message="not enough space"),
            ],
        )
        result = check_preflight_gate(preflight)
        assert result is not None
        assert result.success is False


class TestRunSafetyGates:
    async def test_all_three_gates(self):
        settings = Settings(mode="readwrite")
        preflight = PreflightResult(
            passed=True,
            checks=[PreflightCheck(name="ssh", passed=True, message="ok")],
        )
        result = await run_safety_gates(settings, True, "Test", preflight)
        assert result is None

    async def test_mode_gate_first(self):
        settings = Settings(mode="readonly")
        result = await run_safety_gates(settings, True, "Test")
        assert result is not None
        assert "read-only" in result.error

    async def test_confirm_gate_second(self):
        settings = Settings(mode="readwrite")
        result = await run_safety_gates(settings, False, "Test")
        assert result is not None
        assert "confirm" in result.error.lower()

    async def test_preflight_gate_third(self):
        settings = Settings(mode="readwrite")
        preflight = PreflightResult(
            passed=False,
            checks=[PreflightCheck(name="ssh", passed=False, message="unreachable")],
        )
        result = await run_safety_gates(settings, True, "Test", preflight)
        assert result is not None
        assert "Pre-flight" in result.error

    async def test_no_preflight_skips_gate_3(self):
        settings = Settings(mode="readwrite")
        result = await run_safety_gates(settings, True, "Test", None)
        assert result is None


class TestAuditLog:
    def test_audit_log_writes(self, capsys):
        from k8s_dr_mcp.safety.audit import audit_log

        audit_log(
            tool="test_tool",
            node="cp-1",
            mode="readwrite",
            confirm=True,
            params={"key": "value"},
        )
        # Audit goes to logger (stderr), just verify it doesn't crash

    def test_audit_operation_context(self):
        from k8s_dr_mcp.safety.audit import audit_operation

        with audit_operation("test_tool", node="cp-1"):
            pass  # No exception = success


class TestPreflightChecks:
    async def test_ssh_connectivity(self, mock_pool):
        from k8s_dr_mcp.safety.preflight import check_ssh_connectivity

        mock_pool.add_result(r"echo ok", stdout="ok\n")
        result = await check_ssh_connectivity(mock_pool, "cp-1")
        assert result.passed is True

    async def test_disk_space_sufficient(self, mock_pool):
        from k8s_dr_mcp.safety.preflight import check_disk_space

        mock_pool.add_result(r"df -m", stdout="5000")
        result = await check_disk_space(mock_pool, "cp-1", "/var/lib/etcd")
        assert result.passed is True

    async def test_disk_space_insufficient(self, mock_pool):
        from k8s_dr_mcp.safety.preflight import check_disk_space

        mock_pool.add_result(r"df -m", stdout="100")
        result = await check_disk_space(mock_pool, "cp-1", "/var/lib/etcd")
        assert result.passed is False

    async def test_binary_exists(self, mock_pool):
        from k8s_dr_mcp.safety.preflight import check_binary_exists

        mock_pool.add_result(r"which|command", stdout="/usr/bin/etcdctl\n")
        result = await check_binary_exists(mock_pool, "cp-1", "etcdctl")
        assert result.passed is True

    async def test_binary_missing(self, mock_pool):
        from k8s_dr_mcp.safety.preflight import check_binary_exists

        mock_pool.add_result(r"which|command", stdout="", returncode=1)
        result = await check_binary_exists(mock_pool, "cp-1", "etcdctl")
        assert result.passed is False

    async def test_generic_preflight(self, mock_pool):
        from k8s_dr_mcp.safety.preflight import run_generic_preflight

        mock_pool.add_result(r"echo ok", stdout="ok\n")
        result = await run_generic_preflight(mock_pool, "cp-1")
        assert result.passed is True
        assert len(result.checks) == 1
