"""Verify append-only SQLite audit log triggers and SHA-256 hash chain tamper detection."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from trading_firm.control.audit_log import AuditLog
from trading_firm.models.schemas import ActorType


def test_audit_log_append_only_and_hash_chain(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    log.append(ActorType.OWNER, "start", {"msg": "hello"})
    log.append(ActorType.CEO, "plan", {"step": 1})
    log.append(ActorType.CONTROL_LAYER, "check", {"ok": True})

    ok, count, _ = log.verify_integrity()
    assert ok is True
    assert count == 3

    # Triggers forbid UPDATE and DELETE
    conn = sqlite3.connect(str(tmp_path / "audit.db"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit_events SET severity = 'LOW' WHERE seq = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit_events WHERE seq = 1")
    conn.close()


def test_audit_log_detects_tampering_even_if_trigger_dropped(tmp_path: Path) -> None:
    db = tmp_path / "audit_tamper.db"
    log = AuditLog(db)
    log.append(ActorType.OWNER, "ev1", {"x": 1})
    log.append(ActorType.CEO, "ev2", {"x": 2})

    conn = sqlite3.connect(str(db))
    conn.execute("DROP TRIGGER audit_events_no_update")
    conn.execute("UPDATE audit_events SET payload_json = '{\"x\":999}' WHERE seq = 1")
    conn.commit()
    conn.close()

    ok, _, detail = log.verify_integrity()
    assert ok is False
    assert "Tampered payload" in detail
