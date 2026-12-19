"""
aw1_daemon/forensic_logger.py
Immutable Forensic Incident Logger for Laveto Wisdom (AW-1) Endpoint Defense.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = "/home/LavetoLab/lvt_backend/lvt_database.db"


class ForensicLogger:
    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or self._resolve_default_db_path()
        self._init_schema()

    @staticmethod
    def _resolve_default_db_path() -> str:
        if os.path.exists(os.path.dirname(DEFAULT_DB_PATH)):
            return DEFAULT_DB_PATH
        return os.path.join(os.path.expanduser("~"), ".aw1_forensics.db")

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daemon_security_incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id TEXT UNIQUE NOT NULL,
                    gate TEXT NOT NULL,
                    layer TEXT NOT NULL,
                    pid INTEGER DEFAULT 0,
                    syscall TEXT DEFAULT '',
                    target TEXT DEFAULT '',
                    reason TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    dossier_sha256 TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    raw_json TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _compute_seal(payload: Dict[str, Any]) -> str:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def log_incident(self, incident: Dict[str, Any]) -> Dict[str, Any]:
        ts = float(incident.get("timestamp") or time.time())
        gate = str(incident.get("gate") or "GATE_7_HARD_CONTAINMENT")
        syscall = str(incident.get("syscall") or "")
        layer = str(
            incident.get("layer")
            or ("PHASE_4_BPF_LSM" if syscall else "PHASE_2_3_DAEMON")
        )
        pid = int(incident.get("pid") or 0)
        target = str(incident.get("target") or "")
        reason = str(incident.get("reason") or "Security invariant violated.")
        verdict = str(incident.get("verdict") or "DENY")

        seal_input = {
            "gate": gate,
            "layer": layer,
            "pid": pid,
            "syscall": syscall,
            "target": target,
            "reason": reason,
            "verdict": verdict,
            "timestamp": ts,
        }
        dossier_sha256 = str(incident.get("dossier_sha256") or self._compute_seal(seal_input))
        incident_id = str(incident.get("incident_id") or f"INC-{dossier_sha256[:12].upper()}")

        record = {
            **seal_input,
            "incident_id": incident_id,
            "dossier_sha256": dossier_sha256,
        }

        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO daemon_security_incidents
                (incident_id, gate, layer, pid, syscall, target, reason, verdict, dossier_sha256, timestamp, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    incident_id,
                    gate,
                    layer,
                    pid,
                    syscall,
                    target,
                    reason,
                    verdict,
                    dossier_sha256,
                    ts,
                    json.dumps(record, sort_keys=True),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        return record

    def get_recent_incidents(self, limit: int = 50) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT incident_id, gate, layer, pid, syscall, target, reason, verdict, dossier_sha256, timestamp
                FROM daemon_security_incidents
                ORDER BY id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_incidents(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM daemon_security_incidents").fetchone()
            return int(row["cnt"]) if row else 0
        finally:
            conn.close()