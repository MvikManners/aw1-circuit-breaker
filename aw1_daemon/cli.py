"""
aw1_daemon/cli.py
Unified Command-Line Interface for Laveto Wisdom (AW-1) Endpoint Defense (Phases 1-4).
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

try:
    from .core import AW1DaemonCore
except ImportError:
    from core import AW1DaemonCore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aw1-daemon",
        description="Laveto Wisdom (AW-1) Unified Endpoint Defense CLI (Phases 1-4)",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    exec_p = subparsers.add_parser(
        "exec",
        help="Execute a command through the unified AW-1 Phase 1-4 containment pipeline.",
    )
    exec_p.add_argument("--workspace", default=None, help="Workspace jail root path.")
    exec_p.add_argument("--db", default=None, help="SQLite forensic database path.")
    exec_p.add_argument(
        "--no-gvisor",
        action="store_true",
        help="Disable gVisor (runsc) preference and use ephemeral fallback.",
    )
    exec_p.add_argument(
        "--allow-network",
        action="store_true",
        help="Request outbound network egress clearance for the command.",
    )
    exec_p.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON result.",
    )
    exec_p.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command and arguments to evaluate and execute.",
    )

    status_p = subparsers.add_parser(
        "status",
        help="Show AW-1 Phase 1-4 readiness, kernel capabilities, and recent SQLite incidents.",
    )
    status_p.add_argument("--workspace", default=None, help="Workspace jail root path.")
    status_p.add_argument("--db", default=None, help="SQLite forensic database path.")
    status_p.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Number of recent forensic incidents to display (default: 5).",
    )
    status_p.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON status.",
    )
    return parser


def _handle_exec(args: argparse.Namespace) -> int:
    cmd = list(args.command or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("[AW-1 ERROR] No command provided to `exec`.", file=sys.stderr)
        return 2

    core = AW1DaemonCore(
        workspace_root=args.workspace,
        db_path=args.db,
        prefer_gvisor=not args.no_gvisor,
    )
    res = core.execute(cmd, allow_network=args.allow_network)

    if args.json_output:
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.status == "EXECUTED" and res.returncode == 0 else 1

    if res.gate_triggered or res.status != "EXECUTED":
        gate = res.gate_triggered or res.status
        inc = res.incident_id or "N/A"
        seal = res.dossier_sha256[:16] if res.dossier_sha256 else "none"
        print(f"[AW-1 CONTAINED] Gate: {gate} | Incident: {inc} | Seal: {seal}")
        if res.stderr:
            print(f"Reason: {res.stderr}")
        return 1

    nonce_short = (res.token_nonce or "")[:12]
    print(
        f"[AW-1 VERIFIED] Token: {nonce_short} | Backend: {res.isolation_backend} "
        f"| Kernel: {res.kernel_mode} | Wiped: {res.wiped} | Latency: {res.latency_ms} ms"
    )
    if res.stdout:
        print(res.stdout, end="" if res.stdout.endswith("\n") else "\n")
    if res.stderr:
        print(res.stderr, file=sys.stderr, end="" if res.stderr.endswith("\n") else "\n")
    return res.returncode


def collect_status(
    workspace_root: Optional[str] = None,
    db_path: Optional[str] = None,
    limit: int = 5,
) -> Dict[str, Any]:
    core = AW1DaemonCore(workspace_root=workspace_root, db_path=db_path)
    caps = core.kernel_guardian.capabilities
    recent = core.forensic_logger.get_recent_incidents(limit=limit)
    total = core.forensic_logger.count_incidents()

    return {
        "status": "OPERATIONAL",
        "phases": {
            "phase_1_layer0_ast": "ACTIVE",
            "phase_2_path_guard": f"ACTIVE (jail={core.path_guard.workspace_root})",
            "phase_3_sandbox": "gVisor (runsc)" if core.sandbox_runner.has_runsc() else "ephemeral_fallback",
            "phase_4_kernel_guardian": core.kernel_guardian.mode,
        },
        "kernel_capabilities": caps,
        "forensics": {
            "db_path": core.forensic_logger.db_path,
            "total_incidents": total,
            "recent_incidents": recent,
        },
    }


def _handle_status(args: argparse.Namespace) -> int:
    payload = collect_status(
        workspace_root=args.workspace,
        db_path=args.db,
        limit=args.limit,
    )
    if args.json_output:
        print(json.dumps(payload, indent=2))
        return 0

    phases = payload["phases"]
    forensics = payload["forensics"]
    print("=== LAVETO WISDOM (AW-1) UNIFIED DAEMON STATUS ===")
    print(f"Overall Status          : {payload['status']}")
    print(f"Phase 1 (Layer 0 AST)   : {phases['phase_1_layer0_ast']}")
    print(f"Phase 2 (PathGuard)     : {phases['phase_2_path_guard']}")
    print(f"Phase 3 (Isolation)     : {phases['phase_3_sandbox']}")
    print(f"Phase 4 (Kernel LSM)    : {phases['phase_4_kernel_guardian']}")
    print(f"Forensic DB             : {forensics['db_path']}")
    print(f"Total Logged Incidents  : {forensics['total_incidents']}")

    recent = forensics["recent_incidents"]
    if recent:
        print("\nRecent Containment Incidents:")
        for inc in recent:
            print(
                f"  - [{inc['incident_id']}] {inc['gate']} ({inc['layer']}) "
                f"| target={inc['target']} | seal={inc['dossier_sha256'][:12]}"
            )
    else:
        print("\nRecent Containment Incidents: None recorded.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "exec":
        return _handle_exec(args)
    if args.subcommand == "status":
        return _handle_status(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
