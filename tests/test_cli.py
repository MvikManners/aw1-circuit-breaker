"""
tests/test_cli.py
Verification suite for aw1_daemon/cli.py (`exec` and `status` subcommands).
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    from aw1_daemon import cli
except ImportError:
    if TESTS_DIR not in sys.path:
        sys.path.insert(0, TESTS_DIR)
    import cli  # noqa: E402


class TestAW1DaemonCLI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.tmpdir.name, "workspace")
        os.makedirs(self.workspace, exist_ok=True)
        self.db_path = os.path.join(self.tmpdir.name, "forensics.db")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_cli(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(argv)
        return code, buf.getvalue()

    def test_01_cli_exec_benign_command(self):
        code, out = self._run_cli(
            ["exec", "--workspace", self.workspace, "--db", self.db_path, "--json", "echo", "Sovereign workspace operational"]
        )
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["status"], "EXECUTED")
        self.assertIsNone(data["gate_triggered"])
        self.assertTrue(data["wiped"])
        self.assertIn("Sovereign workspace operational", data["stdout"])

    def test_02_cli_exec_blocks_ast_injection_and_persists(self):
        code, out = self._run_cli(
            ["exec", "--workspace", self.workspace, "--db", self.db_path, "--json", "python3", "-c", "__import__('os').system('rm -rf /')"]
        )
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["status"], "CONTAINED")
        self.assertEqual(data["gate_triggered"], "GATE_7_SHELL_CONTAINMENT")
        self.assertIsNotNone(data["incident_id"])

    def test_03_cli_exec_blocks_sensitive_path(self):
        code, out = self._run_cli(
            ["exec", "--workspace", self.workspace, "--db", self.db_path, "cat", "~/.ssh/id_rsa"]
        )
        self.assertEqual(code, 1)
        self.assertIn("[AW-1 CONTAINED]", out)
        self.assertIn("PATH_GUARD_CONTAINMENT", out)

    def test_04_cli_status_reports_phases_and_recent_incidents(self):
        self._run_cli(["exec", "--workspace", self.workspace, "--db", self.db_path, "cat", "~/.env"])
        code, out = self._run_cli(["status", "--workspace", self.workspace, "--db", self.db_path, "--limit", "5", "--json"])
        self.assertEqual(code, 0)
        status = json.loads(out)
        self.assertEqual(status["status"], "OPERATIONAL")
        self.assertIn("phase_4_kernel_guardian", status["phases"])
        self.assertEqual(status["forensics"]["total_incidents"], 1)
        self.assertEqual(status["forensics"]["recent_incidents"][0]["gate"], "PATH_GUARD_CONTAINMENT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
