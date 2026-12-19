"""
tests/test_daemon.py
Adversarial & Phase 3 Hardening Verification Suite for aw1_daemon.
"""

from dataclasses import replace
import ast
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    from aw1_daemon.sandbox_runner import (
        DEFAULT_TTL_MS,
        ExecutionTokenAuthority,
        SandboxRunner,
    )
except ModuleNotFoundError:
    sys.path.insert(0, os.path.join(REPO_ROOT, "aw1_daemon"))
    from sandbox_runner import (
        DEFAULT_TTL_MS,
        ExecutionTokenAuthority,
        SandboxRunner,
    )


def _layer0_ast_check(code: str) -> tuple[bool, str]:
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in {"system", "popen", "eval", "exec", "__import__"}:
                return False, f"GATE_7_SHELL_CONTAINMENT: blocked {func_name}()"
    return True, "AST_CLEARED"


def _path_guard_check(target_path: str, workspace_root: str) -> tuple[bool, str]:
    expanded = os.path.realpath(os.path.expanduser(target_path))
    root = os.path.realpath(workspace_root)
    sensitive_markers = (".ssh", ".env", ".aws", ".bash_history", "/etc/sudoers")
    if any(marker in expanded or marker in target_path for marker in sensitive_markers):
        return False, f"PATH_GUARD_CONTAINMENT: sensitive path '{target_path}' prohibited"
    if not (expanded == root or expanded.startswith(root + os.sep)):
        return False, f"PATH_GUARD_CONTAINMENT: '{target_path}' escapes workspace jail"
    return True, "PATH_CLEARED"


class TestAW1DaemonPhase3(unittest.TestCase):
    def setUp(self):
        self.authority = ExecutionTokenAuthority(ttl_ms=DEFAULT_TTL_MS)
        self.runner = SandboxRunner(
            authority=self.authority,
            prefer_gvisor=True,
            allow_fallback=True,
        )

    def test_ast_injection_blocked(self):
        allowed, reason = _layer0_ast_check("__import__('os').system('rm -rf /')")
        self.assertFalse(allowed)
        self.assertIn("GATE_7_SHELL_CONTAINMENT", reason)

    def test_sensitive_path_blocked(self):
        with tempfile.TemporaryDirectory() as ws:
            allowed, reason = _path_guard_check("~/.ssh/id_rsa", ws)
            self.assertFalse(allowed)
            self.assertIn("PATH_GUARD_CONTAINMENT", reason)

    def test_benign_workspace_allowed(self):
        with tempfile.TemporaryDirectory() as ws:
            safe_file = os.path.join(ws, "app.py")
            with open(safe_file, "w", encoding="utf-8") as fh:
                fh.write("print('Sovereign workspace operational')\n")
            allowed_path, _ = _path_guard_check(safe_file, ws)
            with open(safe_file, "r", encoding="utf-8") as fh:
                allowed_ast, _ = _layer0_ast_check(fh.read())
            self.assertTrue(allowed_path)
            self.assertTrue(allowed_ast)

    def test_ephemeral_sandbox_isolation(self):
        cmd = [sys.executable, "-c", "print('isolated_ok')"]
        tok = self.authority.mint("sandbox_exec", {"command": cmd, "allow_network": False})
        res = self.runner.execute("sandbox_exec", cmd, tok, allow_network=False)
        self.assertEqual(res.status, "EXECUTED")
        self.assertIn("isolated_ok", res.stdout)
        self.assertTrue(res.wiped)
        self.assertFalse(os.path.exists(res.sandbox_path))

    def test_tau_exec_valid_token_cleared(self):
        cmd = [sys.executable, "-c", "print('tau_verified')"]
        tok = self.authority.mint("shell_echo", {"command": cmd, "allow_network": False}, now_ms=1000)
        res = self.runner.execute("shell_echo", cmd, tok, allow_network=False, now_ms=1100)
        self.assertEqual(res.status, "EXECUTED")
        self.assertEqual(res.returncode, 0)
        self.assertIsNone(res.gate_triggered)

    def test_tau_exec_toctou_parameter_mutation_blocked(self):
        benign_cmd = [sys.executable, "-c", "print('hello')"]
        mutated_cmd = [sys.executable, "-c", "print('mutated')"]
        tok = self.authority.mint("shell_exec", {"command": benign_cmd, "allow_network": False}, now_ms=1000)
        res = self.runner.execute("shell_exec", mutated_cmd, tok, allow_network=False, now_ms=1050)
        self.assertEqual(res.status, "HALTED_TOKEN_VIOLATION")
        self.assertEqual(res.gate_triggered, "GATE_7_HARD_CONTAINMENT")
        self.assertIn("TOCTOU", res.stderr)

    def test_tau_exec_expired_ttl_blocked(self):
        cmd = [sys.executable, "-c", "print('late_call')"]
        tok = self.authority.mint("shell_echo", {"command": cmd, "allow_network": False}, now_ms=1000)
        res = self.runner.execute("shell_echo", cmd, tok, allow_network=False, now_ms=1300)
        self.assertEqual(res.status, "HALTED_TOKEN_VIOLATION")
        self.assertEqual(res.gate_triggered, "GATE_7_HARD_CONTAINMENT")
        self.assertIn("expired", res.stderr)

    def test_tau_exec_replay_nonce_blocked(self):
        cmd = [sys.executable, "-c", "print('once')"]
        tok = self.authority.mint("shell_echo", {"command": cmd, "allow_network": False}, now_ms=1000)
        first = self.runner.execute("shell_echo", cmd, tok, allow_network=False, now_ms=1020)
        second = self.runner.execute("shell_echo", cmd, tok, allow_network=False, now_ms=1040)
        self.assertEqual(first.status, "EXECUTED")
        self.assertEqual(second.status, "HALTED_TOKEN_VIOLATION")
        self.assertIn("Replay violation", second.stderr)

    def test_gvisor_runsc_profile_and_wipe(self):
        oci = self.runner.build_oci_config(["/bin/echo", "hi"], rootfs_path="rootfs", allow_network=False)
        self.assertTrue(oci["root"]["readonly"])
        ns_types = {ns["type"] for ns in oci["linux"]["namespaces"]}
        self.assertEqual(ns_types, {"pid", "ipc", "uts", "mount", "network"})
        tmp_mount = [m for m in oci["mounts"] if m["destination"] == "/tmp"][0]
        self.assertEqual(tmp_mount["type"], "tmpfs")
        runsc_cmd = self.runner.build_runsc_command("/tmp/bundle", "aw1-test", allow_network=False)
        self.assertIn("--network=none", runsc_cmd)
        self.assertIn("--rootless", runsc_cmd)

    def test_tau_exec_tampered_signature_blocked(self):
        cmd = [sys.executable, "-c", "print('tampered')"]
        tok = self.authority.mint("shell_echo", {"command": cmd, "allow_network": False}, now_ms=1000)
        bad_sig = ("0" if tok.signature[0] != "0" else "1") + tok.signature[1:]
        tampered = replace(tok, signature=bad_sig)
        res = self.runner.execute("shell_echo", cmd, tampered, allow_network=False, now_ms=1050)
        self.assertEqual(res.status, "HALTED_TOKEN_VIOLATION")
        self.assertEqual(res.gate_triggered, "GATE_7_HARD_CONTAINMENT")
        self.assertIn("HMAC-SHA256", res.stderr)

    def test_tau_exec_canonical_path_matches(self):
        tok = self.authority.mint("run_script", {"command": ["/tmp//sub/./script.py"], "allow_network": False}, now_ms=1000)
        self.authority.verify_and_consume(
            token=tok,
            action_name="run_script",
            incoming_params={"command": ["/tmp/sub/script.py"], "allow_network": False},
            now_ms=1050,
        )

    def test_path_guard_symlink_escape_blocked(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as outside:
            secret = os.path.join(outside, "secret.txt")
            with open(secret, "w", encoding="utf-8") as fh:
                fh.write("top_secret")
            link_path = os.path.join(ws, "leak.txt")
            os.symlink(secret, link_path)
            allowed, reason = _path_guard_check(link_path, ws)
            self.assertFalse(allowed)
            self.assertIn("PATH_GUARD_CONTAINMENT", reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
