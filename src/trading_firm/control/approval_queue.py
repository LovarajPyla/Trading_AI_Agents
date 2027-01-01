"""Persistent Owner Approval Queue. Timeout / no answer strictly means REJECT."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from trading_firm.adapters.clock import SystemClock
from trading_firm.domain.types import ActorRole, DomainEvent
from trading_firm.models.permissions import PermissionAction, require_permission
from trading_firm.models.schemas import (
    ActorType,
    ApprovalItem,
    FillReport,
    OrderCheckResult,
    OrderRequest,
    SourceCitation,
)
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.clock import ClockPort


class ApprovalQueue:
    def __init__(
        self,
        db_path: Path,
        audit_log: AuditLogPort,
        timeout_hours: int = 24,
        *,
        clock: ClockPort | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_log = audit_log
        self.timeout_hours = timeout_hours
        self._clock: ClockPort = clock or SystemClock()
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    order_json TEXT,
                    sources_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by TEXT,
                    decision_note TEXT NOT NULL DEFAULT '',
                    gate_result_json TEXT,
                    fill_json TEXT,
                    run_id TEXT
                )
                """
            )

    def _row_to_item(self, row: sqlite3.Row) -> ApprovalItem:
        return ApprovalItem(
            approval_id=row["approval_id"],
            kind=row["kind"],
            status=row["status"],
            title=row["title"],
            reason=row["reason"],
            order=OrderRequest.model_validate_json(row["order_json"]) if row["order_json"] else None,
            sources=[SourceCitation.model_validate(s) for s in json.loads(row["sources_json"])],
            created_at=datetime.fromisoformat(row["created_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
            decided_by=row["decided_by"],
            decision_note=row["decision_note"],
            gate_result=OrderCheckResult.model_validate_json(row["gate_result_json"]) if row["gate_result_json"] else None,
            fill=FillReport.model_validate_json(row["fill_json"]) if row["fill_json"] else None,
            run_id=row["run_id"],
        )

    ALLOWED_APPROVAL_TRANSITIONS: dict[str, frozenset[str]] = {
        "PENDING": frozenset({"APPROVED", "REJECTED", "EXPIRED", "BLOCKED"}),
        "APPROVED": frozenset({"IN_FLIGHT", "UNKNOWN_EXECUTION", "EXECUTED", "BLOCKED"}),
        "IN_FLIGHT": frozenset({"UNKNOWN_EXECUTION", "EXECUTED", "BLOCKED"}),
        "UNKNOWN_EXECUTION": frozenset({"UNKNOWN_EXECUTION", "EXECUTED", "BLOCKED"}),
    }

    def expire_stale(self) -> int:
        now = self._clock.now_utc()
        expired_ids: list[str] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT approval_id, expires_at FROM approvals WHERE status = 'PENDING'"
            ).fetchall()
            for r in rows:
                if datetime.fromisoformat(r["expires_at"]) <= now:
                    cur = conn.execute(
                        """
                        UPDATE approvals
                        SET status = 'EXPIRED', decided_at = ?, decided_by = 'system',
                            decision_note = 'Auto-rejected: no Owner response before timeout'
                        WHERE approval_id = ? AND status = 'PENDING'
                        """,
                        (now.isoformat(), r["approval_id"]),
                    )
                    if (cur.rowcount or 0) == 1:
                        expired_ids.append(r["approval_id"])
        for aid in expired_ids:
            self.audit_log.append(
                DomainEvent(
                    event_type="approval_expired_rejected",
                    actor_id=ActorRole.CONTROL_LAYER.value,
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={"approval_id": aid},
                    severity="WARNING",
                )
            )
        return len(expired_ids)

    def enqueue(
        self,
        *,
        title: str,
        reason: str,
        kind: str = "order",
        order: OrderRequest | None = None,
        sources: list[SourceCitation] | None = None,
        gate_result: OrderCheckResult | None = None,
        run_id: str | None = None,
        timeout_hours: int | None = None,
    ) -> ApprovalItem:
        now = self._clock.now_utc()
        expires = now + timedelta(hours=timeout_hours or self.timeout_hours)
        item = ApprovalItem(
            kind=kind,
            status="PENDING",
            title=title,
            reason=reason,
            order=order,
            sources=sources or (order.sources if order else []),
            created_at=now,
            expires_at=expires,
            gate_result=gate_result,
            run_id=run_id,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, kind, status, title, reason, order_json, sources_json,
                    created_at, expires_at, gate_result_json, run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.approval_id,
                    item.kind,
                    item.status,
                    item.title,
                    item.reason,
                    item.order.model_dump_json() if item.order else None,
                    json.dumps([s.model_dump() for s in item.sources]),
                    item.created_at.isoformat(),
                    item.expires_at.isoformat(),
                    item.gate_result.model_dump_json() if item.gate_result else None,
                    item.run_id,
                ),
            )
        enq_role = ActorRole.EXECUTION_DEPT if kind == "order" else ActorRole.CEO
        self.audit_log.append(
            DomainEvent(
                event_type="approval_enqueued",
                actor_id=enq_role.value,
                actor_role=enq_role,
                payload={
                    "approval_id": item.approval_id,
                    "kind": kind,
                    "title": title,
                    "symbol": order.symbol if order else None,
                    "side": order.side.value if order else None,
                    "quantity": order.quantity if order else None,
                },
                run_id=run_id,
            )
        )
        return item

    def get(self, approval_id: str) -> ApprovalItem | None:
        self.expire_stale()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        return self._row_to_item(row) if row else None

    def list_items(self, status: str | None = None, limit: int = 100) -> list[ApprovalItem]:
        self.expire_stale()
        query = "SELECT * FROM approvals"
        params: list[Any] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_item(r) for r in rows]

    def list_non_terminal(self, limit: int = 200) -> list[ApprovalItem]:
        """Return approvals still awaiting or recovering from execution."""
        self.expire_stale()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM approvals
                WHERE status IN ('APPROVED', 'IN_FLIGHT', 'UNKNOWN_EXECUTION')
                ORDER BY created_at ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def decide(
        self,
        approval_id: str,
        actor: ActorType,
        *,
        approve: bool,
        note: str = "",
    ) -> ApprovalItem:
        if approve:
            try:
                require_permission(actor, PermissionAction.APPROVE_ORDERS)
            except PermissionError as exc:
                role = ActorRole(actor.value)
                self.audit_log.append(
                    DomainEvent(
                        event_type="permission_denied",
                        actor_id=role.value,
                        actor_role=role,
                        payload={"action": "approve_order", "approval_id": approval_id, "error": str(exc)},
                        severity="CRITICAL",
                    )
                )
                raise

        item = self.get(approval_id)
        if item is None:
            raise KeyError(f"Approval item '{approval_id}' not found")
        if item.status != "PENDING":
            raise ValueError(f"Approval item '{approval_id}' is already {item.status}")

        new_status = "APPROVED" if approve else "REJECTED"
        now = self._clock.now_utc()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE approvals
                SET status = ?, decided_at = ?, decided_by = ?, decision_note = ?
                WHERE approval_id = ? AND status = 'PENDING'
                """,
                (new_status, now.isoformat(), actor.value, note, approval_id),
            )
            if (cur.rowcount or 0) != 1:
                row = conn.execute(
                    "SELECT status FROM approvals WHERE approval_id = ?", (approval_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Approval item '{approval_id}' not found")
                raise ValueError(
                    f"Approval item '{approval_id}' is already {row['status']} (concurrent update rejected)"
                )
        role = ActorRole(actor.value)
        self.audit_log.append(
            DomainEvent(
                event_type="approval_decided",
                actor_id=role.value,
                actor_role=role,
                payload={"approval_id": approval_id, "decision": new_status, "note": note},
                run_id=item.run_id,
            )
        )
        updated = self.get(approval_id)
        if updated is None:
            raise RuntimeError(f"Approval item '{approval_id}' disappeared after decide()")
        return updated

    def mark_execution_outcome(
        self,
        approval_id: str,
        *,
        status: str,
        gate_result: OrderCheckResult | None = None,
        fill: FillReport | None = None,
        note: str = "",
    ) -> ApprovalItem:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Approval item '{approval_id}' not found")
            current_status = str(row["status"])
            if status not in self.ALLOWED_APPROVAL_TRANSITIONS.get(current_status, frozenset()):
                raise ValueError(
                    f"Invalid approval transition for '{approval_id}': {current_status} -> {status}"
                )
            cur = conn.execute(
                """
                UPDATE approvals
                SET status = ?,
                    gate_result_json = COALESCE(?, gate_result_json),
                    fill_json = COALESCE(?, fill_json),
                    decision_note = CASE WHEN ? != '' THEN ? ELSE decision_note END
                WHERE approval_id = ? AND status = ?
                """,
                (
                    status,
                    gate_result.model_dump_json() if gate_result else None,
                    fill.model_dump_json() if fill else None,
                    note,
                    note,
                    approval_id,
                    current_status,
                ),
            )
            if (cur.rowcount or 0) != 1:
                raise ValueError(
                    f"Concurrent approval update conflict for '{approval_id}': {current_status} -> {status}"
                )
        updated = self.get(approval_id)
        if updated is None:
            raise RuntimeError(
                f"Approval item '{approval_id}' disappeared after mark_execution_outcome()"
            )
        return updated

    def cancel_all_pending(self, reason: str = "Kill switch triggered") -> int:
        now = self._clock.now_utc()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE approvals
                SET status = 'BLOCKED', decided_at = ?, decided_by = 'kill_switch', decision_note = ?
                WHERE status = 'PENDING'
                """,
                (now.isoformat(), reason),
            )
            return cur.rowcount or 0
