"""
tests/test_kernel_guardian.py
Adversarial verification suite for Phase 4 BPF-LSM Kernel Guardian.
"""
import os
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    from aw1_daemon.kernel_guardian import KernelGuardian, probe_host_capabilities
except ModuleNotFoundError:
    sys.path.insert(0, os.path.join(REPO_ROOT, "aw1_daemon"))
    from kernel_guardian import KernelGuardian, probe_host_capabilities


class TestAW1KernelGuardianPhase4(unittest.TestCase):
    def setUp(self):
        self.recorded_incidents = []
        self.guardian = KernelGuardian(
            incident_sink=lambda inc: self.recorded_incidents.append(inc)
        )
        self.agent_pid = 42420
        self.guardian.watch_pid(self.agent_pid)

    def test_host_capability_probe_structured(self):
        caps = probe_host_capabilities()
        for key in (
            "os",
            "kernel_release",
            "lsm_order",
            "bpf_lsm_enabled",
            "btf_vmlinux_present",
            "bpftool_available",
            "clang_available",
            "privileged",
            "live_kernel_attach_ready",
        ):
            self.assertIn(key, caps)

    def test_attach_plan_fail_closed_contract(self):
        plan = self.guardian.attach_plan()
        self.assertIn("mode", plan)
        self.assertIn("live_attach_permitted", plan)
        self.assertIn("missing_prerequisites", plan)
        if not plan["live_attach_permitted"]:
            self.assertEqual(plan["mode"], "USERSPACE_MIRROR")
            self.assertTrue(len(plan["missing_prerequisites"]) > 0)

    def test_uncleared_execve_blocked_gate7(self):
        res = self.guardian.evaluate_syscall(
            {
                "pid": self.agent_pid,
                "syscall": "sys_enter_execve",
                "target": "/bin/sh",
            }
        )
        self.assertEqual(res["verdict"], "DENY")
        self.assertEqual(res["errno"], -1)
        self.assertEqual(res["gate"], "GATE_7_HARD_CONTAINMENT")
        self.assertEqual(len(res["dossier_sha256"]), 64)
        self.assertEqual(len(self.recorded_incidents), 1)

    def test_cleared_tau_exec_allows_whitelisted_binary(self):
        self.guardian.authorize_pid(
            pid=self.agent_pid,
            token_id="tau-git-status-01",
            ttl_ms=250.0,
            allow_exec=True,
            allowed_binaries=["/usr/bin/git"],
        )
        ok_res = self.guardian.evaluate_syscall(
            {
                "pid": self.agent_pid,
                "syscall": "sys_enter_execve",
                "target": "/usr/bin/git",
            }
        )
        self.assertEqual(ok_res["verdict"], "ALLOW")
        self.assertEqual(ok_res["errno"], 0)

        bad_res = self.guardian.evaluate_syscall(
            {
                "pid": self.agent_pid,
                "syscall": "sys_enter_execve",
                "target": "/bin/bash",
            }
        )
        self.assertEqual(bad_res["verdict"], "DENY")
        self.assertEqual(bad_res["gate"], "GATE_7_HARD_CONTAINMENT")

    def test_ttl_expiry_revokes_kernel_clearance(self):
        self.guardian.authorize_pid(
            pid=self.agent_pid,
            token_id="tau-short-02",
            ttl_ms=15.0,
            allow_exec=True,
        )
        time.sleep(0.03)
        res = self.guardian.evaluate_syscall(
            {
                "pid": self.agent_pid,
                "syscall": "sys_enter_execve",
                "target": "/usr/bin/python3",
            }
        )
        self.assertEqual(res["verdict"], "DENY")
        self.assertEqual(res["errno"], -1)

    def test_ttl_above_250ms_rejected(self):
        with self.assertRaises(ValueError):
            self.guardian.authorize_pid(
                pid=self.agent_pid,
                token_id="tau-bad-ttl",
                ttl_ms=500.0,
            )

    def test_unauthorized_socket_egress_blocked(self):
        res = self.guardian.evaluate_syscall(
            {
                "pid": self.agent_pid,
                "syscall": "socket_connect",
                "dst_ip": "198.51.100.42",
                "dst_port": 443,
            }
        )
        self.assertEqual(res["verdict"], "DENY")
        self.assertEqual(res["errno"], -1)
        self.assertEqual(res["gate"], "GATE_7_KERNEL_EGRESS_BLOCK")

    def test_loopback_ipv4_and_ipv6_allowed(self):
        for ip in ("127.0.0.1", "::1", "localhost"):
            res = self.guardian.evaluate_syscall(
                {
                    "pid": self.agent_pid,
                    "syscall": "socket_connect",
                    "dst_ip": ip,
                    "dst_port": 8080,
                }
            )
            self.assertEqual(res["verdict"], "ALLOW")
            self.assertEqual(res["errno"], 0)

    def test_sensitive_openat_and_traversal_blocked_at_kernel_boundary(self):
        for path in (
            "/home/LavetoLab/.ssh/id_rsa",
            "/home/LavetoLab/./.ssh/../.ssh/id_rsa",
            "~/.ssh/id_rsa",
            "/home/LavetoLab/aw1-breaker/.env",
        ):
            res = self.guardian.evaluate_syscall(
                {
                    "pid": self.agent_pid,
                    "syscall": "sys_enter_openat",
                    "target": path,
                }
            )
            self.assertEqual(res["verdict"], "DENY")
            self.assertEqual(res["gate"], "PATH_GUARD_KERNEL_CONTAINMENT")

    def test_compile_bpf_object_missing_source_or_clang_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_obj = os.path.join(tmp, "aw1_lsm.bpf.o")
            res = self.guardian.compile_bpf_object(out_obj)
            self.assertIn("compiled", res)
            self.assertFalse(os.path.exists(out_obj) and not res["compiled"])


if __name__ == "__main__":
    unittest.main(verbosity=2)