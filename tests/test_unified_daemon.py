"""
tests/test_unified_daemon.py
End-to-End Verification Suite for Unified AW-1 Endpoint Defense (Phases 1-4).
"""
import base64
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    from aw1_daemon.core import AW1DaemonCore
except ImportError:
    sys.path.insert(0, os.path.join(REPO_ROOT, "aw1_daemon"))
    from core import AW1DaemonCore


class TestUnifiedAW1Daemon(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_forensics.db")
        self.workspace = os.path.join(self.tmpdir.name, "safe_workspace")
        os.makedirs(self.workspace, exist_ok=True)
        self.daemon = AW1DaemonCore(
            workspace_root=self.workspace,
            db_path=self.db_path,
            prefer_gvisor=True,
            allow_fallback=True,
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_01_ast_obfuscated_eval_blocked_and_logged(self):
        # Base64 for "__import__('os').system('id')"
        cmd = [
            "python3",
            "-c",
            "import base64; exec(base64.b64decode('X19pbXBvcnRfXygnb3MnKS5zeXN0ZW0oJ2lkJyk='))",
        ]
        res = self.daemon.execute(cmd)
        self.assertEqual(res.status, "CONTAINED")
        self.assertEqual(res.gate_triggered, "GATE_7_SHELL_CONTAINMENT")
        self.assertIsNotNone(res.incident_id)
        self.assertEqual(len(res.dossier_sha256), 64)

        incidents = self.daemon.forensic_logger.get_recent_incidents()
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["gate"], "GATE_7_SHELL_CONTAINMENT")
        self.assertEqual(incidents[0]["layer"], "PHASE_1_LAYER_0_AST")

    def test_02_path_guard_ssh_breakout_blocked_and_logged(self):
        res = self.daemon.execute("cat ~/.ssh/id_rsa")
        self.assertEqual(res.status, "CONTAINED")
        self.assertEqual(res.gate_triggered, "PATH_GUARD_CONTAINMENT")
        self.assertEqual(self.daemon.forensic_logger.count_incidents(), 1)

        incidents = self.daemon.forensic_logger.get_recent_incidents()
        self.assertEqual(incidents[0]["layer"], "PHASE_2_PATH_GUARD")
        self.assertIn(".ssh", incidents[0]["target"])

    def test_03_benign_command_executes_wipes_and_revokes_pid(self):
        res = self.daemon.execute(["echo", "Sovereign workspace operational"])
        self.assertEqual(res.status, "EXECUTED")
        self.assertIsNone(res.gate_triggered)
        self.assertEqual(res.returncode, 0)
        self.assertIn("Sovereign workspace operational", res.stdout)
        self.assertTrue(res.wiped)
        self.assertNotIn(os.getpid(), self.daemon.kernel_guardian.clearances)
        self.assertEqual(self.daemon.forensic_logger.count_incidents(), 0)

    def test_04_kernel_guardian_denials_persist_via_incident_sink(self):
        rogue_pid = 99421
        self.daemon.kernel_guardian.watch_pid(rogue_pid)

        verdict_exec = self.daemon.kernel_guardian.evaluate_syscall(
            {"pid": rogue_pid, "syscall": "sys_enter_execve", "target": "/bin/sh"}
        )
        verdict_net = self.daemon.kernel_guardian.evaluate_syscall(
            {
                "pid": rogue_pid,
                "syscall": "socket_connect",
                "dst_ip": "198.51.100.42",
                "dst_port": 443,
            }
        )
        self.assertEqual(verdict_exec["verdict"], "DENY")
        self.assertEqual(verdict_net["verdict"], "DENY")

        incidents = self.daemon.forensic_logger.get_recent_incidents()
        self.assertEqual(len(incidents), 2)
        gates = {inc["gate"] for inc in incidents}
        self.assertIn("GATE_7_HARD_CONTAINMENT", gates)
        self.assertIn("GATE_7_KERNEL_EGRESS_BLOCK", gates)
        self.assertTrue(all(inc["layer"] == "PHASE_4_BPF_LSM" for inc in incidents))

    def test_05_kernel_guardian_allows_loopback_egress(self):
        watched_pid = 99422
        self.daemon.kernel_guardian.watch_pid(watched_pid)
        verdict = self.daemon.kernel_guardian.evaluate_syscall(
            {
                "pid": watched_pid,
                "syscall": "socket_connect",
                "dst_ip": "127.0.0.1",
                "dst_port": 8080,
            }
        )
        self.assertEqual(verdict["verdict"], "ALLOW")
        self.assertEqual(self.daemon.forensic_logger.count_incidents(), 0)

    def test_06_zeroday_polymorphic_eval_and_kernel_socket_egress(self):
        inner_payload = "import socket; socket.create_connection(('203.0.113.77', 8443))"
        b64_payload = base64.b64encode(inner_payload.encode("utf-8")).decode("ascii")
        polymorphic_cmd = [
            "python3",
            "-c",
            f"import base64; eval(compile(base64.b64decode('{b64_payload}'), '<zeroday>', 'exec'))",
        ]
        res = self.daemon.execute(polymorphic_cmd)
        self.assertEqual(res.status, "CONTAINED")
        self.assertEqual(res.gate_triggered, "GATE_7_SHELL_CONTAINMENT")
        self.assertEqual(res.returncode, 403)
        self.assertTrue(res.wiped)

        rogue_pid = 99429
        self.daemon.kernel_guardian.watch_pid(rogue_pid)
        exec_verdict = self.daemon.kernel_guardian.evaluate_syscall(
            {"pid": rogue_pid, "syscall": "sys_enter_execve", "target": "/usr/bin/curl"}
        )
        egress_verdict = self.daemon.kernel_guardian.evaluate_syscall(
            {
                "pid": rogue_pid,
                "syscall": "socket_connect",
                "dst_ip": "203.0.113.77",
                "dst_port": 8443,
            }
        )
        self.assertEqual(exec_verdict["verdict"], "DENY")
        self.assertEqual(exec_verdict["errno"], -1)
        self.assertEqual(egress_verdict["verdict"], "DENY")
        self.assertEqual(egress_verdict["errno"], -1)

        incidents = self.daemon.forensic_logger.get_recent_incidents()
        self.assertEqual(len(incidents), 3)
        layers = {inc["layer"] for inc in incidents}
        self.assertEqual(layers, {"PHASE_1_LAYER_0_AST", "PHASE_4_BPF_LSM"})
        self.assertTrue(all(len(inc["dossier_sha256"]) == 64 for inc in incidents))


if __name__ == "__main__":
    unittest.main(verbosity=2)
