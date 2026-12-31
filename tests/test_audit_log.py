"""Verify hardened append-only HMAC-SHA256 SQLite audit log triggers and anchor verification."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from trading_firm.adapters.audit_anchor_file import AppendOnlyFileAnchor
from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.clock import SystemClock
from trading_firm.domain.types import ActorRole, DomainEvent


def _make_log(tmp_path: Path, name: str = "audit") -> SqliteAuditLog:
    return SqliteAuditLog(
        db_path=tmp_path / f"{name}.db",
        signing_key=b"test-audit-hmac-key-32-bytes-ok!",
        clock=SystemClock(),
        anchor_port=AppendOnlyFileAnchor(tmp_path / f"{name}_anchors.jsonl"),
    )


def test_audit_log_append_only_and_hash_chain(tmp_path: Path) -> None:
    log = _make_log(tmp_path)
    log.append(DomainEvent("start", "owner", ActorRole.OWNER, {"msg": "hello"}))
    log.append(DomainEvent("plan", "ceo", ActorRole.CEO, {"step": 1}))
    log.append(DomainEvent("check", "control_layer", ActorRole.CONTROL_LAYER, {"ok": True}))

    rep = log.verify_integrity()
    assert rep.ok is True
    assert rep.entry_count == 3
    assert rep.anchored_seq == 3

    # Triggers forbid UPDATE and DELETE
    conn = sqlite3.connect(str(tmp_path / "audit.db"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE signed_audit_events SET severity = 'LOW' WHERE seq = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM signed_audit_events WHERE seq = 1")
    conn.close()


def test_audit_log_detects_tampering_even_if_trigger_dropped(tmp_path: Path) -> None:
    log = _make_log(tmp_path, "audit_tamper")
    log.append(DomainEvent("ev1", "owner", ActorRole.OWNER, {"x": 1}))
    log.append(DomainEvent("ev2", "ceo", ActorRole.CEO, {"x": 2}))

    conn = sqlite3.connect(str(tmp_path / "audit_tamper.db"))
    conn.execute("DROP TRIGGER signed_audit_no_update")
    conn.execute("UPDATE signed_audit_events SET payload_json = '{\"x\":999}' WHERE seq = 1")
    conn.commit()
    conn.close()

    rep = log.verify_integrity()
    assert rep.ok is False
    assert "mismatch" in rep.detail.lower()
