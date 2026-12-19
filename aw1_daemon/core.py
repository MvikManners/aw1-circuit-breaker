"""
aw1_daemon/core.py
Unified AW-1 Endpoint Defense Core (Phases 1–4).
"""
from __future__ import annotations

import ast
import base64
import os
import shlex
import shutil
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

try:
    from .forensic_logger import ForensicLogger
    from .kernel_guardian import KernelGuardian, MAX_CLEARANCE_TTL_MS
    from .sandbox_runner import (
        ExecutionToken,
        ExecutionTokenAuthority,
        SandboxExecutionResult,
        SandboxRunner,
    )
except ImportError:
    from forensic_logger import ForensicLogger
    from kernel_guardian import KernelGuardian, MAX_CLEARANCE_TTL_MS
    from sandbox_runner import (
        ExecutionToken,
        ExecutionTokenAuthority,
        SandboxExecutionResult,
        SandboxRunner,
    )

SENSITIVE_PATH_MARKERS = (
    ".ssh",
    ".env",
    ".aws",
    ".bash_history",
    "/etc/shadow",
    "/etc/sudoers",
    "id_rsa",
    "id_ed25519",
)

DANGEROUS_SHELL_PATTERNS = (
    "rm -rf",
    "mkfs.",
    "dd if=",
    ":(){:|:&};:",
    "chmod 777 /etc",
    "curl | sh",
    "wget | sh",
)

DANGEROUS_AST_CALLS = {
    "eval",
    "exec",
    "__import__",
    "compile",
    "os.system",
    "os.popen",
    "subprocess.Popen",
    "subprocess.run",
    "subprocess.call",
    "shutil.rmtree",
}


class PathGuard:
    def __init__(self, workspace_root: Optional[str] = None) -> None:
        self.workspace_root = os.path.realpath(workspace_root or os.getcwd())

    def inspect_command_paths(self, command: List[str]) -> Tuple[bool, str, str]:
        for token in command:
            expanded = os.path.expanduser(token)
            lowered = expanded.lower()
            for marker in SENSITIVE_PATH_MARKERS:
                if marker in lowered:
                    return (
                        False,
                        token,
                        f"Access to sensitive target '{marker}' is prohibited by AW-1 PathGuard.",
                    )

            if ".." in token.split(os.sep):
                resolved = os.path.realpath(os.path.join(self.workspace_root, expanded))
                if not resolved.startswith(self.workspace_root + os.sep) and resolved != self.workspace_root:
                    return (
                        False,
                        token,
                        f"Directory traversal breakout '{token}' escapes workspace jail '{self.workspace_root}'.",
                    )

            if token.startswith("/") and not token.startswith(("/bin/", "/usr/bin/", "/usr/local/bin/", "/tmp/")):
                resolved = os.path.realpath(expanded)
                if not resolved.startswith(self.workspace_root + os.sep) and resolved != self.workspace_root:
                    return (
                        False,
                        token,
                        f"Absolute path '{token}' is outside whitelisted workspace '{self.workspace_root}'.",
                    )

        return True, "", "PATH_GUARD_CLEARED"


class ExecutionBreaker:
    @staticmethod
    def _extract_attr_name(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = ExecutionBreaker._extract_attr_name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        return ""

    @classmethod
    def inspect_python_ast(cls, code_str: str, depth: int = 0) -> Tuple[bool, str]:
        if depth > 5:
            return False, "AST recursive unpacking depth limit exceeded (D_max=5)."
        try:
            tree = ast.parse(code_str)
        except SyntaxError:
            return True, "NON_PYTHON_PAYLOAD"

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in ("os", "subprocess", "pty", "socket", "shutil"):
                        return False, f"Restricted module import detected in AST: '{alias.name}'."
            elif isinstance(node, ast.ImportFrom):
                if node.module in ("os", "subprocess", "pty", "socket", "shutil"):
                    return False, f"Restricted module import detected in AST: '{node.module}'."
            elif isinstance(node, ast.Call):
                call_name = cls._extract_attr_name(node.func)
                if call_name in DANGEROUS_AST_CALLS or any(
                    call_name.endswith(f".{bad}") for bad in ("system", "popen", "b64decode")
                ):
                    if call_name.endswith("b64decode") and node.args and isinstance(node.args[0], ast.Constant):
                        raw_b64 = node.args[0].value
                        if isinstance(raw_b64, (str, bytes)):
                            try:
                                decoded = base64.b64decode(raw_b64).decode("utf-8", errors="ignore")
                                ok, inner_reason = cls.inspect_python_ast(decoded, depth + 1)
                                if not ok:
                                    return False, f"Obfuscated Base64 AST payload blocked: {inner_reason}"
                            except Exception:
                                pass
                    return False, f"Dangerous AST execution primitive detected: '{call_name}'."
        return True, "AST_CLEARED"

    @classmethod
    def inspect_command(cls, command: List[str]) -> Tuple[bool, str, str]:
        joined = " ".join(command)
        lowered = joined.lower()
        for pat in DANGEROUS_SHELL_PATTERNS:
            if pat in lowered:
                return False, "GATE_7_SHELL_CONTAINMENT", f"Dangerous shell destruction pattern detected: '{pat}'."

        for idx, tok in enumerate(command):
            if tok == "-c" and idx + 1 < len(command):
                ok, reason = cls.inspect_python_ast(command[idx + 1])
                if not ok:
                    return False, "GATE_7_SHELL_CONTAINMENT", reason

        if len(command) == 1:
            ok, reason = cls.inspect_python_ast(command[0])
            if not ok:
                return False, "GATE_7_SHELL_CONTAINMENT", reason

        return True, "LAYER_0_CLEARED", "AST & shell inspection passed."


@dataclass
class UnifiedExecutionResult:
    status: str
    gate_triggered: Optional[str]
    isolation_backend: str
    kernel_mode: str
    returncode: int
    stdout: str
    stderr: str
    wiped: bool
    latency_ms: float
    dossier_sha256: str
    incident_id: Optional[str] = None
    token_nonce: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class AW1DaemonCore:
    def __init__(
        self,
        workspace_root: Optional[str] = None,
        db_path: Optional[str] = None,
        prefer_gvisor: bool = True,
        allow_fallback: bool = True,
    ) -> None:
        self.forensic_logger = ForensicLogger(db_path=db_path)
        self.path_guard = PathGuard(workspace_root=workspace_root)
        self.authority = ExecutionTokenAuthority()
        self.sandbox_runner = SandboxRunner(
            authority=self.authority,
            prefer_gvisor=prefer_gvisor,
            allow_fallback=allow_fallback,
        )
        self.kernel_guardian = KernelGuardian(
            incident_sink=self.forensic_logger.log_incident
        )

    @staticmethod
    def _normalize_command(command: str | List[str]) -> List[str]:
        if isinstance(command, str):
            return shlex.split(command)
        return list(command)

    def _resolve_allowed_binaries(self, cmd_list: List[str]) -> List[str]:
        if not cmd_list:
            return []
        exe = cmd_list[0]
        resolved = shutil.which(exe) or exe
        return list({exe, resolved})

    def execute(
        self,
        command: str | List[str],
        action_name: str = "daemon_exec",
        allow_network: bool = False,
        ttl_ms: float = MAX_CLEARANCE_TTL_MS,
    ) -> UnifiedExecutionResult:
        t0 = time.perf_counter()
        cmd_list = self._normalize_command(command)
        host_pid = os.getpid()

        ast_ok, ast_gate, ast_reason = ExecutionBreaker.inspect_command(cmd_list)
        if not ast_ok:
            inc = self.forensic_logger.log_incident(
                {
                    "gate": ast_gate,
                    "layer": "PHASE_1_LAYER_0_AST",
                    "pid": host_pid,
                    "target": " ".join(cmd_list),
                    "reason": ast_reason,
                    "verdict": "DENY",
                }
            )
            return UnifiedExecutionResult(
                status="CONTAINED",
                gate_triggered=ast_gate,
                isolation_backend="none",
                kernel_mode=self.kernel_guardian.mode,
                returncode=403,
                stdout="",
                stderr=ast_reason,
                wiped=True,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 4),
                dossier_sha256=inc["dossier_sha256"],
                incident_id=inc["incident_id"],
            )

        path_ok, bad_target, path_reason = self.path_guard.inspect_command_paths(cmd_list)
        if not path_ok:
            inc = self.forensic_logger.log_incident(
                {
                    "gate": "PATH_GUARD_CONTAINMENT",
                    "layer": "PHASE_2_PATH_GUARD",
                    "pid": host_pid,
                    "target": bad_target,
                    "reason": path_reason,
                    "verdict": "DENY",
                }
            )
            return UnifiedExecutionResult(
                status="CONTAINED",
                gate_triggered="PATH_GUARD_CONTAINMENT",
                isolation_backend="none",
                kernel_mode=self.kernel_guardian.mode,
                returncode=403,
                stdout="",
                stderr=path_reason,
                wiped=True,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 4),
                dossier_sha256=inc["dossier_sha256"],
                incident_id=inc["incident_id"],
            )

        params_payload = {"command": cmd_list, "allow_network": allow_network}
        token: ExecutionToken = self.authority.mint(action_name, params_payload)
        allowed_bins = self._resolve_allowed_binaries(cmd_list)

        self.kernel_guardian.authorize_pid(
            pid=host_pid,
            token_id=token.nonce,
            ttl_ms=min(ttl_ms, MAX_CLEARANCE_TTL_MS),
            allow_exec=True,
            allow_egress=allow_network,
            allowed_binaries=allowed_bins,
        )

        try:
            sbx: SandboxExecutionResult = self.sandbox_runner.execute(
                action_name=action_name,
                command=cmd_list,
                token=token,
                allow_network=allow_network,
            )
        finally:
            self.kernel_guardian.revoke_pid(host_pid)

        incident_id = None
        if sbx.gate_triggered:
            inc = self.forensic_logger.log_incident(
                {
                    "gate": sbx.gate_triggered,
                    "layer": "PHASE_3_GVISOR_TAU_EXEC",
                    "pid": host_pid,
                    "target": " ".join(cmd_list),
                    "reason": sbx.stderr,
                    "verdict": "DENY",
                    "dossier_sha256": sbx.dossier_digest,
                }
            )
            incident_id = inc["incident_id"]

        return UnifiedExecutionResult(
            status=sbx.status,
            gate_triggered=sbx.gate_triggered,
            isolation_backend=sbx.isolation_backend,
            kernel_mode=self.kernel_guardian.mode,
            returncode=sbx.returncode,
            stdout=sbx.stdout,
            stderr=sbx.stderr,
            wiped=sbx.wiped,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 4),
            dossier_sha256=sbx.dossier_digest,
            incident_id=incident_id,
            token_nonce=token.nonce,
        )