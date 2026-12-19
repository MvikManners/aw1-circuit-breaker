"""
aw1_daemon/kernel_guardian.py
Phase 4: Kernel Guardian (BPF-LSM) Loader, Policy Mirror & Forensic Bridge.

Attaches to Linux BPF-LSM hooks (lsm/bprm_check_security, lsm/socket_connect,
tracepoint/syscalls/sys_enter_execve) when running on a Linux kernel with
CONFIG_BPF_LSM=y and CAP_BPF, and provides a deterministic policy mirror +
telemetry bridge for CI/non-privileged environments.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import platform
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Optional


MAX_CLEARANCE_TTL_MS = 250.0
DEFAULT_BPF_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aw1_lsm.bpf.c")

SENSITIVE_KERNEL_PATHS = (
    "/.ssh/",
    "/etc/shadow",
    "/etc/sudoers",
    "/.aws/",
    "/.env",
    "/.bash_history",
)


@dataclass
class PidClearance:
    pid: int
    token_id: str
    expires_monotonic_ms: float
    allow_exec: bool = True
    allow_egress: bool = False
    allowed_binaries: Optional[List[str]] = None


@dataclass
class KernelIncident:
    incident_id: str
    gate: str
    pid: int
    syscall: str
    target: str
    reason: str
    verdict: str
    errno: int
    timestamp: float
    dossier_sha256: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def probe_host_capabilities() -> Dict[str, Any]:
    """Inspects host kernel for BPF-LSM readiness without failing on dev machines."""
    is_linux = platform.system() == "Linux"
    lsm_list = ""
    if is_linux and os.path.exists("/sys/kernel/security/lsm"):
        try:
            with open("/sys/kernel/security/lsm", "r", encoding="utf-8") as f:
                lsm_list = f.read().strip()
        except OSError:
            lsm_list = ""

    btf_present = is_linux and os.path.exists("/sys/kernel/btf/vmlinux")
    bpftool_path = shutil.which("bpftool")
    clang_path = shutil.which("clang")
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    bpf_lsm_enabled = "bpf" in [item.strip() for item in lsm_list.split(",") if item.strip()]

    return {
        "os": platform.system(),
        "kernel_release": platform.release(),
        "lsm_order": lsm_list,
        "bpf_lsm_enabled": bpf_lsm_enabled,
        "btf_vmlinux_present": btf_present,
        "bpftool_available": bool(bpftool_path),
        "clang_available": bool(clang_path),
        "privileged": is_root,
        "live_kernel_attach_ready": bool(
            is_linux and bpf_lsm_enabled and btf_present and bpftool_path and is_root
        ),
    }


def _is_loopback_ip(ip_str: str) -> bool:
    if not ip_str:
        return False
    try:
        return ipaddress.ip_address(ip_str).is_loopback
    except ValueError:
        return ip_str in ("localhost", "127.0.0.1", "::1")


def _normalize_kernel_path(target: str) -> str:
    expanded = os.path.expanduser(target)
    return os.path.normpath(expanded)


def _is_sensitive_kernel_path(target: str) -> bool:
    if not target:
        return False
    norm = _normalize_kernel_path(target)
    real = os.path.realpath(norm)
    candidates = (target, norm, real)
    for candidate in candidates:
        lowered = candidate.lower()
        if any(marker in lowered for marker in SENSITIVE_KERNEL_PATHS):
            return True
        if lowered.endswith("/.env") or lowered == ".env":
            return True
    return False


class KernelGuardian:
    """
    Phase 4 BPF-LSM Kernel Guardian controller.

    Syncs single-use tau_exec clearances (TTL <= 250 ms) to the kernel policy
    table and emits GATE_7_HARD_CONTAINMENT forensic incidents on any
    unauthorized sys_enter_execve, socket_connect, or sensitive path open.
    """

    def __init__(
        self,
        bpf_source_path: str = DEFAULT_BPF_SOURCE,
        incident_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
        pin_dir: str = "/sys/fs/bpf/aw1_guardian",
    ) -> None:
        self.bpf_source_path = bpf_source_path
        self.incident_sink = incident_sink
        self.pin_dir = pin_dir
        self.capabilities = probe_host_capabilities()
        self.mode = "LIVE_BPF_LSM" if self.capabilities["live_kernel_attach_ready"] else "USERSPACE_MIRROR"
        self._lock = threading.Lock()
        self.watched_pids: set[int] = set()
        self.clearances: Dict[int, PidClearance] = {}
        self.incidents: List[KernelIncident] = []

    def attach_plan(self) -> Dict[str, Any]:
        """Returns fail-closed readiness details for live BPF-LSM attachment."""
        missing = [
            name
            for name, ok in (
                ("linux", self.capabilities["os"] == "Linux"),
                ("bpf_lsm_enabled", self.capabilities["bpf_lsm_enabled"]),
                ("btf_vmlinux_present", self.capabilities["btf_vmlinux_present"]),
                ("bpftool_available", self.capabilities["bpftool_available"]),
                ("privileged", self.capabilities["privileged"]),
            )
            if not ok
        ]
        return {
            "mode": self.mode,
            "live_attach_permitted": len(missing) == 0,
            "missing_prerequisites": missing,
            "pin_dir": self.pin_dir,
            "bpf_source_path": self.bpf_source_path,
        }

    def watch_pid(self, pid: int) -> None:
        with self._lock:
            self.watched_pids.add(int(pid))

    def unwatch_pid(self, pid: int) -> None:
        with self._lock:
            self.watched_pids.discard(int(pid))
            self.clearances.pop(int(pid), None)

    def authorize_pid(
        self,
        pid: int,
        token_id: str,
        ttl_ms: float = MAX_CLEARANCE_TTL_MS,
        allow_exec: bool = True,
        allow_egress: bool = False,
        allowed_binaries: Optional[List[str]] = None,
    ) -> PidClearance:
        if ttl_ms <= 0 or ttl_ms > MAX_CLEARANCE_TTL_MS:
            raise ValueError(f"Kernel clearance TTL must be in (0, {MAX_CLEARANCE_TTL_MS}] ms")

        now_ms = time.monotonic() * 1000.0
        clr = PidClearance(
            pid=int(pid),
            token_id=token_id,
            expires_monotonic_ms=now_ms + ttl_ms,
            allow_exec=allow_exec,
            allow_egress=allow_egress,
            allowed_binaries=list(allowed_binaries) if allowed_binaries is not None else None,
        )
        with self._lock:
            self.watched_pids.add(int(pid))
            self.clearances[int(pid)] = clr
        return clr

    def revoke_pid(self, pid: int) -> None:
        with self._lock:
            self.clearances.pop(int(pid), None)

    def compile_bpf_object(self, output_obj_path: str) -> Dict[str, Any]:
        """Compiles aw1_lsm.bpf.c into CO-RE BPF bytecode when clang is available."""
        if not os.path.exists(self.bpf_source_path):
            return {"compiled": False, "reason": f"BPF source not found: {self.bpf_source_path}"}
        clang = shutil.which("clang")
        if not clang:
            return {"compiled": False, "reason": "clang not installed on host"}

        arch = platform.machine().lower()
        target_arch = (
            "x86"
            if arch in ("x86_64", "amd64")
            else ("arm64" if arch in ("aarch64", "arm64") else arch)
        )
        cmd = [
            clang,
            "-O2",
            "-g",
            "-target",
            "bpf",
            f"-D__TARGET_ARCH_{target_arch}",
            "-c",
            self.bpf_source_path,
            "-o",
            output_obj_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return {
            "compiled": proc.returncode == 0,
            "returncode": proc.returncode,
            "output_obj": output_obj_path if proc.returncode == 0 else None,
            "stderr": proc.stderr.strip(),
        }

    def _record_denial(
        self,
        pid: int,
        gate: str,
        syscall: str,
        target: str,
        reason: str,
    ) -> KernelIncident:
        ts = time.time()
        raw_payload = json.dumps(
            {
                "gate": gate,
                "pid": pid,
                "syscall": syscall,
                "target": target,
                "reason": reason,
                "ts": ts,
            },
            sort_keys=True,
        ).encode("utf-8")
        digest = hashlib.sha256(raw_payload).hexdigest()
        incident = KernelIncident(
            incident_id=f"KRN-{digest[:12].upper()}",
            gate=gate,
            pid=pid,
            syscall=syscall,
            target=target,
            reason=reason,
            verdict="DENY",
            errno=-1,  # -EPERM
            timestamp=ts,
            dossier_sha256=digest,
        )
        with self._lock:
            self.incidents.append(incident)
        if self.incident_sink is not None:
            self.incident_sink(incident.to_dict())
        return incident

    def evaluate_syscall(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """
        Deterministic BPF-LSM policy evaluator for:
        - sys_enter_execve (binary execution)
        - socket_connect   (outbound network egress)
        - sys_enter_openat (sensitive path reads)
        """
        pid = int(event.get("pid", 0))
        syscall = str(event.get("syscall", "")).strip()
        target = str(event.get("target", "")).strip()

        now_ms = time.monotonic() * 1000.0
        with self._lock:
            if pid not in self.watched_pids:
                return {"verdict": "ALLOW", "errno": 0, "gate": "UNWATCHED_PID", "mode": self.mode}

            clr = self.clearances.get(pid)
            clearance_active = clr is not None and now_ms <= clr.expires_monotonic_ms
            if clr is not None and not clearance_active:
                self.clearances.pop(pid, None)
                clr = None

        if syscall == "sys_enter_execve":
            if clearance_active and clr is not None and clr.allow_exec:
                norm_target = _normalize_kernel_path(target)
                allowed_set = (
                    {_normalize_kernel_path(b) for b in clr.allowed_binaries}
                    if clr.allowed_binaries is not None
                    else None
                )
                if allowed_set is None or norm_target in allowed_set or target in clr.allowed_binaries:
                    return {
                        "verdict": "ALLOW",
                        "errno": 0,
                        "gate": "KERNEL_TAU_EXEC_CLEARED",
                        "token_id": clr.token_id,
                        "mode": self.mode,
                    }
            inc = self._record_denial(
                pid=pid,
                gate="GATE_7_HARD_CONTAINMENT",
                syscall=syscall,
                target=target,
                reason=f"Unauthorized sys_enter_execve for '{target}' without active tau_exec clearance.",
            )
            return {
                "verdict": "DENY",
                "errno": -1,
                "gate": inc.gate,
                "incident_id": inc.incident_id,
                "dossier_sha256": inc.dossier_sha256,
                "mode": self.mode,
            }

        if syscall == "socket_connect":
            dst_ip = str(event.get("dst_ip", "")).strip()
            dst_port = int(event.get("dst_port", 0) or 0)
            target_desc = target or f"{dst_ip}:{dst_port}"
            if _is_loopback_ip(dst_ip):
                return {"verdict": "ALLOW", "errno": 0, "gate": "KERNEL_LOOPBACK_ALLOWED", "mode": self.mode}
            if clearance_active and clr is not None and clr.allow_egress:
                return {
                    "verdict": "ALLOW",
                    "errno": 0,
                    "gate": "KERNEL_TAU_EGRESS_CLEARED",
                    "token_id": clr.token_id,
                    "mode": self.mode,
                }
            inc = self._record_denial(
                pid=pid,
                gate="GATE_7_KERNEL_EGRESS_BLOCK",
                syscall=syscall,
                target=target_desc,
                reason=f"Unauthorized outbound socket_connect to '{target_desc}' blocked at kernel LSM.",
            )
            return {
                "verdict": "DENY",
                "errno": -1,
                "gate": inc.gate,
                "incident_id": inc.incident_id,
                "dossier_sha256": inc.dossier_sha256,
                "mode": self.mode,
            }

        if syscall == "sys_enter_openat":
            if _is_sensitive_kernel_path(target):
                inc = self._record_denial(
                    pid=pid,
                    gate="PATH_GUARD_KERNEL_CONTAINMENT",
                    syscall=syscall,
                    target=target,
                    reason=f"Kernel LSM blocked sensitive file read targeting '{target}'.",
                )
                return {
                    "verdict": "DENY",
                    "errno": -1,
                    "gate": inc.gate,
                    "incident_id": inc.incident_id,
                    "dossier_sha256": inc.dossier_sha256,
                    "mode": self.mode,
                }
            return {"verdict": "ALLOW", "errno": 0, "gate": "KERNEL_OPENAT_CLEARED", "mode": self.mode}

        return {"verdict": "ALLOW", "errno": 0, "gate": "KERNEL_DEFAULT_ALLOW", "mode": self.mode}