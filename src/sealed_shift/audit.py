"""SQLite append-only audit log with SHA-256 hash chaining, plus work-order storage."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sealed_shift.models import AuditEntry, ChainVerification, WorkOrderDraft

GENESIS_HASH = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TABLE IF NOT EXISTS work_orders (
    work_order_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    status TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_checkpoint (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    length INTEGER NOT NULL,
    head_hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS checkpoint_no_delete BEFORE DELETE ON audit_checkpoint
BEGIN SELECT RAISE(ABORT, 'audit checkpoint cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS checkpoint_monotonic BEFORE UPDATE ON audit_checkpoint
WHEN NEW.length != OLD.length + 1
BEGIN SELECT RAISE(ABORT, 'audit checkpoint must advance by exactly one'); END;
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


WO_STATE_EVENTS = {"work_order_draft", "work_order_approved", "work_order_rejected"}


def work_order_state(wo: WorkOrderDraft) -> dict[str, Any]:
    """Critical work-order state that is bound into the audit chain."""
    return {
        "work_order_id": wo.work_order_id,
        "batch_id": wo.batch_id,
        "asset_id": wo.asset_id,
        "status": wo.status,
        "risk_tier": wo.risk_tier,
        "disposition": wo.disposition,
        "safety_hold": wo.safety_hold,
        "conflict_count": len(wo.conflicts),
        "conflict_ids": sorted(c.conflict_id for c in wo.conflicts),
        "decision": wo.decision.model_dump() if wo.decision else None,
    }


def work_order_state_hash(wo: WorkOrderDraft) -> str:
    return hashlib.sha256(canonical(work_order_state(wo)).encode("utf-8")).hexdigest()


def compute_hash(seq: int, ts: str, event_type: str, entity_id: str, payload: dict[str, Any], prev_hash: str) -> str:
    material = canonical(
        {"seq": seq, "ts": ts, "event_type": event_type, "entity_id": entity_id, "payload": payload, "prev_hash": prev_hash}
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class Store:
    """One SQLite file holding the audit chain and the current work orders."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # A fresh database starts with a genesis checkpoint. A database that already has
        # audit rows but no checkpoint is left alone, so verify_chain() reports it.
        if self.conn.execute("SELECT 1 FROM audit_checkpoint WHERE id = 1").fetchone() is None:
            if self.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0:
                self.conn.execute(
                    "INSERT INTO audit_checkpoint (id, length, head_hash) VALUES (1, 0, ?)", (GENESIS_HASH,)
                )

    def close(self) -> None:
        self.conn.close()

    # ----- audit chain -----

    def append(self, event_type: str, entity_id: str, payload: dict[str, Any]) -> AuditEntry:
        cur = self.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            row = cur.execute("SELECT seq, entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = row["entry_hash"] if row else GENESIS_HASH
            seq = (row["seq"] + 1) if row else 1
            ts = utc_now()
            entry_hash = compute_hash(seq, ts, event_type, entity_id, payload, prev_hash)
            cur.execute(
                "INSERT INTO audit_log (seq, ts, event_type, entity_id, payload, prev_hash, entry_hash) VALUES (?,?,?,?,?,?,?)",
                (seq, ts, event_type, entity_id, canonical(payload), prev_hash, entry_hash),
            )
            cp = cur.execute("SELECT length FROM audit_checkpoint WHERE id = 1").fetchone()
            if cp is None:
                raise sqlite3.DatabaseError("audit checkpoint missing; refusing to append")
            if cp["length"] + 1 != seq:
                raise sqlite3.DatabaseError("audit log length does not match checkpoint; refusing to append")
            cur.execute("UPDATE audit_checkpoint SET length = ?, head_hash = ? WHERE id = 1", (seq, entry_hash))
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return AuditEntry(
            seq=seq, ts=ts, event_type=event_type, entity_id=entity_id, payload=payload, prev_hash=prev_hash, entry_hash=entry_hash
        )

    def entries(self, limit: int | None = None) -> list[AuditEntry]:
        sql = "SELECT * FROM audit_log ORDER BY seq"
        rows = self.conn.execute(sql).fetchall()
        if limit is not None:
            rows = rows[-limit:]
        return [
            AuditEntry(
                seq=r["seq"],
                ts=r["ts"],
                event_type=r["event_type"],
                entity_id=r["entity_id"],
                payload=json.loads(r["payload"]),
                prev_hash=r["prev_hash"],
                entry_hash=r["entry_hash"],
            )
            for r in rows
        ]

    def verify_chain(self) -> ChainVerification:
        prev = GENESIS_HASH
        expected_seq = 1
        count = 0
        for e in self.entries():
            if e.seq != expected_seq:
                return ChainVerification(ok=False, entries=count, head_hash=prev, broken_at=e.seq, detail="sequence gap or deletion")
            if e.prev_hash != prev:
                return ChainVerification(ok=False, entries=count, head_hash=prev, broken_at=e.seq, detail="previous hash mismatch")
            if compute_hash(e.seq, e.ts, e.event_type, e.entity_id, e.payload, e.prev_hash) != e.entry_hash:
                return ChainVerification(ok=False, entries=count, head_hash=prev, broken_at=e.seq, detail="entry content was altered")
            prev = e.entry_hash
            expected_seq += 1
            count += 1

        cp = self.conn.execute("SELECT length, head_hash FROM audit_checkpoint WHERE id = 1").fetchone()
        if cp is None:
            return ChainVerification(ok=False, entries=count, head_hash=prev, detail="audit checkpoint missing")
        if count != cp["length"] or prev != cp["head_hash"]:
            return ChainVerification(
                ok=False,
                entries=count,
                head_hash=prev,
                broken_at=count + 1 if count < cp["length"] else None,
                detail=(
                    f"audit log does not match checkpoint: log has {count} entries, "
                    f"checkpoint records {cp['length']} (tail truncation or checkpoint tampering)"
                ),
            )

        problem = self._verify_work_orders()
        if problem:
            return ChainVerification(ok=False, entries=count, head_hash=prev, detail=problem)
        return ChainVerification(ok=True, entries=count, head_hash=prev, detail="chain intact")

    def _verify_work_orders(self) -> str | None:
        latest: dict[str, str] = {}
        for e in self.entries():
            if e.event_type in WO_STATE_EVENTS and "state_hash" in e.payload:
                latest[e.entity_id] = e.payload["state_hash"]
        rows = self.conn.execute("SELECT work_order_id, asset_id, status, body FROM work_orders").fetchall()
        present = set()
        for row in rows:
            wo_id = row["work_order_id"]
            present.add(wo_id)
            try:
                wo = WorkOrderDraft.model_validate_json(row["body"])
            except ValueError:
                return f"work order {wo_id} body is unreadable"
            if wo.status != row["status"] or wo.asset_id != row["asset_id"] or wo.work_order_id != wo_id:
                return f"work order {wo_id} columns do not match its stored body"
            if wo_id not in latest:
                return f"work order {wo_id} has no audited state in the chain"
            if work_order_state_hash(wo) != latest[wo_id]:
                return f"work order {wo_id} state does not match the latest audited state hash"
        for wo_id in latest:
            if wo_id not in present:
                return f"work order {wo_id} is audited in the chain but missing from the work_orders table"
        return None

    # ----- work orders -----

    def next_counter(self, name: str) -> int:
        cur = self.conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()
        value = (row["value"] if row else 0) + 1
        cur.execute("INSERT INTO counters (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value", (name, value))
        cur.execute("COMMIT")
        return value

    def save_work_order(self, wo: WorkOrderDraft) -> None:
        self.conn.execute(
            "INSERT INTO work_orders (work_order_id, batch_id, asset_id, status, body) VALUES (?,?,?,?,?) "
            "ON CONFLICT(work_order_id) DO UPDATE SET status = excluded.status, body = excluded.body",
            (wo.work_order_id, wo.batch_id, wo.asset_id, wo.status, wo.model_dump_json()),
        )

    def get_work_order(self, work_order_id: str) -> WorkOrderDraft | None:
        row = self.conn.execute("SELECT body FROM work_orders WHERE work_order_id = ?", (work_order_id,)).fetchone()
        return WorkOrderDraft.model_validate_json(row["body"]) if row else None

    def list_work_orders(self, status: str | None = None, batch_id: str | None = None) -> list[WorkOrderDraft]:
        sql = "SELECT body FROM work_orders"
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if batch_id:
            clauses.append("batch_id = ?")
            params.append(batch_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY work_order_id"
        return [WorkOrderDraft.model_validate_json(r["body"]) for r in self.conn.execute(sql, params).fetchall()]
