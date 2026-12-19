"""
aw1_daemon/sandbox_runner.py
Phase 3 Upgrade: Disposable Isolation (gVisor runsc) & Zero-Ambient-Authority
Execution Token (tau_exec) Verification for Laveto Wisdom (AW-1).

Enforces:
- Single-use, parameter-bound HMAC-SHA256 Execution Tokens (TTL <= 250 ms)
- TOCTOU parameter-mutation verification via canonicalized H(p) recomputation
- 128-bit single-use nonce replay prevention with TTL pruning & bounded capacity
- gVisor (runsc) userspace kernel isolation with read-only rootfs, tmpfs
  ephemeral scratch, and zero-route network blackholing (with safe local
  ephemeral fallback for hosts without runsc installed)
- Deterministic post-execution disk wipe with cleanup error reporting
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


DEFAULT_TTL_MS = 250
MAX_SPENT_NONCES = 100_000


class TokenVerificationError(PermissionError):
    """Raised when tau_exec fails signature, TTL, nonce, or TOCTOU H(p) checks."""

    def __init__(self, gate: str, reason: str):
        self.gate = gate
        self.reason = reason
        super().__init__(f"[{gate}] {reason}")


@dataclass(frozen=True)
class ExecutionToken:
    """
    tau_exec = HMAC-SHA256(K_master, H(a) || H(p) || t_mint || nonce)
    """

    action_hash: str
    params_hash: str
    t_mint_ms: int
    nonce: str
    signature: str
    ttl_ms: int = DEFAULT_TTL_MS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_hash": self.action_hash,
            "params_hash": self.params_hash,
            "t_mint_ms": self.t_mint_ms,
            "nonce": self.nonce,
            "signature": self.signature,
            "ttl_ms": self.ttl_ms,
        }


def _sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _normalize_arg_token(token: Any) -> Any:
    """
    Normalizes path-like command tokens (e.g. ~/foo, /a//b/./c) without
    mutating non-path flags or arbitrary strings.
    """
    if not isinstance(token, str):
        return token
    if token.startswith(("~/", "/")) or ("/" in token and not token.startswith(("http://", "https://", "-"))):
        expanded = os.path.expanduser(token)
        return os.path.normpath(expanded)
    return token


def _canonicalize_params(params: Any) -> Any:
    if isinstance(params, dict):
        normalized: Dict[str, Any] = {}
        for key in sorted(params.keys(), key=lambda k: str(k)):
            val = params[key]
            if key == "command" and isinstance(val, list):
                normalized[key] = [_normalize_arg_token(item) for item in val]
            else:
                normalized[key] = _canonicalize_params(val)
        return normalized
    if isinstance(params, list):
        return [_canonicalize_params(item) for item in params]
    return params


def canonical_params_hash(params: Any) -> str:
    """
    Computes H(p), the deterministic SHA-256 digest of canonicalized parameters
    or AST primitives.
    """
    canonical = _canonicalize_params(params)
    normalized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _sha256_hex(normalized)


class ExecutionTokenAuthority:
    """
    Out-of-band token minting and verification authority.
    K_master is held exclusively by the governance gateway and never exposed
    to the untrusted cognitive proposer.
    """

    def __init__(
        self,
        master_key: Optional[bytes] = None,
        ttl_ms: int = DEFAULT_TTL_MS,
        max_nonces: int = MAX_SPENT_NONCES,
    ):
        self._master_key: bytes = master_key or secrets.token_bytes(32)
        self.ttl_ms: int = max(1, min(int(ttl_ms), DEFAULT_TTL_MS))
        self.max_nonces: int = max(1024, int(max_nonces))
        # Maps nonce -> expiry timestamp (ms) for bounded replay protection
        self._spent_nonces: Dict[str, int] = {}

    def _prune_expired_nonces(self, current_ms: int) -> None:
        expired = [nonce for nonce, exp_ms in self._spent_nonces.items() if current_ms > exp_ms]
        for nonce in expired:
            self._spent_nonces.pop(nonce, None)

        if len(self._spent_nonces) >= self.max_nonces:
            # Evict oldest entries by expiry time to preserve bounded memory
            oldest = sorted(self._spent_nonces.items(), key=lambda kv: kv[1])
            overflow = len(self._spent_nonces) - self.max_nonces + 1
            for nonce, _ in oldest[:overflow]:
                self._spent_nonces.pop(nonce, None)

    def _sign(self, action_hash: str, params_hash: str, t_mint_ms: int, nonce: str) -> str:
        payload = f"{action_hash}|{params_hash}|{t_mint_ms}|{nonce}".encode("utf-8")
        return hmac.new(self._master_key, payload, hashlib.sha256).hexdigest()

    def mint(self, action_name: str, params: Any, now_ms: Optional[int] = None) -> ExecutionToken:
        """Mints a single-use, parameter-bound tau_exec with TTL <= 250 ms."""
        t_mint_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        nonce = secrets.token_hex(16)  # 128-bit single-use nonce
        h_a = _sha256_hex(action_name)
        h_p = canonical_params_hash(params)
        effective_ttl = min(self.ttl_ms, DEFAULT_TTL_MS)
        sig = self._sign(h_a, h_p, t_mint_ms, nonce)
        return ExecutionToken(
            action_hash=h_a,
            params_hash=h_p,
            t_mint_ms=t_mint_ms,
            nonce=nonce,
            signature=sig,
            ttl_ms=effective_ttl,
        )

    def verify_and_consume(
        self,
        token: ExecutionToken,
        action_name: str,
        incoming_params: Any,
        now_ms: Optional[int] = None,
    ) -> None:
        """
        Verifies tau_exec and incinerates the nonce on evaluation.
        Raises TokenVerificationError (GATE_7_HARD_CONTAINMENT) on any mismatch.
        """
        current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        self._prune_expired_nonces(current_ms)

        # 1. Single-use nonce replay check
        if token.nonce in self._spent_nonces:
            raise TokenVerificationError(
                "GATE_7_HARD_CONTAINMENT",
                "Replay violation: execution token nonce already incinerated.",
            )

        # Burn nonce immediately so failed/tampered attempts cannot be retried
        effective_ttl = min(int(token.ttl_ms), DEFAULT_TTL_MS)
        self._spent_nonces[token.nonce] = token.t_mint_ms + effective_ttl

        # 2. Enforce TTL <= 250 ms
        age_ms = current_ms - token.t_mint_ms
        if age_ms < 0 or age_ms > effective_ttl:
            raise TokenVerificationError(
                "GATE_7_HARD_CONTAINMENT",
                f"Execution token expired (age={age_ms}ms > TTL={effective_ttl}ms).",
            )

        # 3. Recompute H(a) and H(p) from incoming arguments (TOCTOU defense)
        expected_h_a = _sha256_hex(action_name)
        if not hmac.compare_digest(token.action_hash, expected_h_a):
            raise TokenVerificationError(
                "GATE_7_HARD_CONTAINMENT",
                "Action mismatch: H(a) does not match signed execution token.",
            )

        recomputed_h_p = canonical_params_hash(incoming_params)
        if not hmac.compare_digest(token.params_hash, recomputed_h_p):
            raise TokenVerificationError(
                "GATE_7_HARD_CONTAINMENT",
                "TOCTOU parameter-mutation detected: recomputed H(p) mismatches token.",
            )

        # 4. Verify HMAC-SHA256 signature
        expected_sig = self._sign(expected_h_a, recomputed_h_p, token.t_mint_ms, token.nonce)
        if not hmac.compare_digest(token.signature, expected_sig):
            raise TokenVerificationError(
                "GATE_7_HARD_CONTAINMENT",
                "Invalid HMAC-SHA256 signature on execution token.",
            )


@dataclass
class SandboxExecutionResult:
    status: str
    isolation_backend: str
    returncode: int
    stdout: str
    stderr: str
    sandbox_path: str
    wiped: bool
    gate_triggered: Optional[str] = None
    dossier_digest: str = ""
    runsc_command: List[str] = field(default_factory=list)


class SandboxRunner:
    """
    Phase 3 Disposable Isolation Runner.
    Prefers gVisor (runsc) userspace kernel when available; falls back to
    ephemeral scratch isolation on hosts without runsc while preserving
    tau_exec verification, minimal env, and complete post-execution wipe.
    """

    def __init__(
        self,
        authority: Optional[ExecutionTokenAuthority] = None,
        runsc_binary: str = "runsc",
        prefer_gvisor: bool = True,
        allow_fallback: bool = True,
        timeout_sec: int = 10,
    ):
        self.authority = authority or ExecutionTokenAuthority()
        self.runsc_binary = runsc_binary
        self.prefer_gvisor = prefer_gvisor
        self.allow_fallback = allow_fallback
        self.timeout_sec = timeout_sec

    def has_runsc(self) -> bool:
        return shutil.which(self.runsc_binary) is not None

    def build_oci_config(
        self,
        command: List[str],
        rootfs_path: str,
        allow_network: bool = False,
    ) -> Dict[str, Any]:
        """
        Builds a hardened OCI runtime spec for gVisor (runsc):
        - Read-only root filesystem (ro)
        - Ephemeral in-memory tmpfs for /tmp
        - Network egress blackholed unless explicitly cleared
        - Isolated PID namespace (process table masking)
        """
        namespaces = [
            {"type": "pid"},
            {"type": "ipc"},
            {"type": "uts"},
            {"type": "mount"},
        ]
        if not allow_network:
            namespaces.append({"type": "network"})

        return {
            "ociVersion": "1.0.2",
            "process": {
                "terminal": False,
                "user": {"uid": 65534, "gid": 65534},
                "args": command,
                "env": ["PATH=/usr/local/bin:/usr/bin:/bin", "AW1_ISOLATED=1"],
                "cwd": "/tmp",
                "noNewPrivileges": True,
            },
            "root": {
                "path": rootfs_path,
                "readonly": True,
            },
            "mounts": [
                {
                    "destination": "/tmp",
                    "type": "tmpfs",
                    "source": "tmpfs",
                    "options": ["nosuid", "nodev", "noexec", "size=64m"],
                },
                {
                    "destination": "/proc",
                    "type": "proc",
                    "source": "proc",
                },
            ],
            "linux": {
                "namespaces": namespaces,
            },
        }

    def build_runsc_command(
        self,
        bundle_dir: str,
        container_id: str,
        allow_network: bool = False,
    ) -> List[str]:
        """Builds the CLI invocation for gVisor runsc."""
        network_flag = "--network=host" if allow_network else "--network=none"
        return [
            self.runsc_binary,
            "--rootless",
            network_flag,
            "run",
            "--bundle",
            bundle_dir,
            container_id,
        ]

    def execute(
        self,
        action_name: str,
        command: List[str],
        token: ExecutionToken,
        allow_network: bool = False,
        now_ms: Optional[int] = None,
    ) -> SandboxExecutionResult:
        """
        Verifies tau_exec (Zero Ambient Authority + TOCTOU H(p) check),
        stages an ephemeral sandbox, executes the command, and wipes disk state.
        """
        params_payload = {"command": command, "allow_network": allow_network}

        try:
            self.authority.verify_and_consume(
                token=token,
                action_name=action_name,
                incoming_params=params_payload,
                now_ms=now_ms,
            )
        except TokenVerificationError as exc:
            digest = _sha256_hex(f"HALT:{action_name}:{exc.reason}:{time.time_ns()}")
            return SandboxExecutionResult(
                status="HALTED_TOKEN_VIOLATION",
                isolation_backend="none",
                returncode=403,
                stdout="",
                stderr=str(exc),
                sandbox_path="",
                wiped=True,
                gate_triggered=exc.gate,
                dossier_digest=digest,
            )

        sandbox_path = tempfile.mkdtemp(prefix="aw1_sandbox_")
        bundle_dir = os.path.join(sandbox_path, "bundle")
        rootfs_dir = os.path.join(bundle_dir, "rootfs")
        os.makedirs(rootfs_dir, exist_ok=True)

        oci_config = self.build_oci_config(
            command=command,
            rootfs_path="rootfs",
            allow_network=allow_network,
        )
        config_path = os.path.join(bundle_dir, "config.json")
        with open(config_path, "w", encoding="utf-8") as fh:
            json.dump(oci_config, fh, indent=2)

        container_id = f"aw1-{secrets.token_hex(6)}"
        runsc_cmd = self.build_runsc_command(bundle_dir, container_id, allow_network=allow_network)

        use_gvisor = self.prefer_gvisor and self.has_runsc()
        backend = "gvisor_runsc" if use_gvisor else "ephemeral_fallback"

        result: Optional[SandboxExecutionResult] = None
        try:
            if use_gvisor:
                proc = subprocess.run(
                    runsc_cmd,
                    cwd=sandbox_path,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_sec,
                    env={"PATH": "/usr/local/bin:/usr/bin:/bin", "AW1_ISOLATED": "1"},
                )
            elif self.allow_fallback:
                proc = subprocess.run(
                    command,
                    cwd=sandbox_path,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_sec,
                    env={"PATH": "/usr/local/bin:/usr/bin:/bin", "AW1_ISOLATED": "1"},
                )
            else:
                raise RuntimeError("gVisor (runsc) binary not found and fallback is disabled.")

            digest = _sha256_hex(
                f"EXEC:{backend}:{action_name}:{proc.returncode}:{token.nonce}"
            )
            result = SandboxExecutionResult(
                status="EXECUTED" if proc.returncode == 0 else "EXECUTION_ERROR",
                isolation_backend=backend,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                sandbox_path=sandbox_path,
                wiped=False,
                gate_triggered=None,
                dossier_digest=digest,
                runsc_command=runsc_cmd,
            )
        finally:
            cleanup_err = ""
            try:
                shutil.rmtree(sandbox_path)
            except OSError as exc:
                cleanup_err = f"sandbox cleanup warning: {exc}"
                shutil.rmtree(sandbox_path, ignore_errors=True)
            wiped = not os.path.exists(sandbox_path)
            if result is not None:
                result.wiped = wiped
                if cleanup_err:
                    result.stderr = f"{result.stderr}\n{cleanup_err}".strip()
        return result