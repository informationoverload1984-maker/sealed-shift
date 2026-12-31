"""Shared orchestration for the CLI and the API."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sealed_shift.audit import Store, utc_now, work_order_state_hash
from sealed_shift.llm_adapter import LocalInferenceAdapter
from sealed_shift.models import ApprovalDecision, IngestResult, WorkOrderDraft
from sealed_shift.parser import load_directory, parse_sources
from sealed_shift.reconciler import proposed_action, reconcile


class DecisionError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def find_examples_dir() -> Path | None:
    here = Path(__file__).resolve()
    for candidate in (Path.cwd() / "examples", here.parents[2] / "examples"):
        if candidate.is_dir():
            return candidate
    return None


def ingest_sources(
    store: Store,
    sources: list[tuple[str, str]],
    adapter: LocalInferenceAdapter | None = None,
    as_of: str | None = None,
) -> IngestResult:
    adapter = adapter or LocalInferenceAdapter()
    batch_id = f"B-{store.next_counter('batch'):04d}"
    records, quarantined = parse_sources(sources)

    manifest = [
        {"file": name, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(), "bytes": len(content.encode("utf-8"))}
        for name, content in sorted(sources)
    ]
    store.append("ingest", batch_id, {"sources": manifest, "records": len(records), "quarantined": len(quarantined)})
    for q in quarantined:
        store.append("quarantine", batch_id, q.model_dump())

    conflicts, verdicts = reconcile(records, as_of=as_of)
    store.append(
        "reconcile",
        batch_id,
        {
            "conflicts": [c.model_dump() for c in conflicts],
            "verdicts": [v.model_dump() for v in verdicts],
            "as_of": as_of,
        },
    )

    work_orders: list[WorkOrderDraft] = []
    for verdict in verdicts:
        asset_conflicts = [c for c in conflicts if c.asset_id == verdict.asset_id]
        summary, summary_source = adapter.summarise(verdict, asset_conflicts)
        citations = []
        seen = set()
        for r in records:
            if r.asset_id == verdict.asset_id and (r.source_file, r.source_line) not in seen:
                seen.add((r.source_file, r.source_line))
                citations.append(r.citation())
        wo = WorkOrderDraft(
            work_order_id=f"WO-{store.next_counter('work_order'):04d}",
            batch_id=batch_id,
            asset_id=verdict.asset_id,
            status="held" if verdict.safety_hold else "draft",
            risk_tier=verdict.risk_tier,
            disposition=verdict.disposition,
            safety_hold=verdict.safety_hold,
            title=f"{verdict.asset_id}: {verdict.disposition.replace('_', ' ')}",
            proposed_action=proposed_action(verdict),
            summary=summary,
            summary_source=summary_source,
            citations=citations,
            conflicts=asset_conflicts,
            created_at=utc_now(),
        )
        store.save_work_order(wo)
        store.append(
            "work_order_draft",
            wo.work_order_id,
            {
                "batch_id": batch_id,
                "asset_id": wo.asset_id,
                "status": wo.status,
                "risk_tier": wo.risk_tier,
                "safety_hold": wo.safety_hold,
                "summary_source": summary_source,
                "citations": [c.label() for c in citations],
                "state_hash": work_order_state_hash(wo),
            },
        )
        work_orders.append(wo)

    return IngestResult(
        batch_id=batch_id,
        records=records,
        quarantined=quarantined,
        conflicts=conflicts,
        verdicts=verdicts,
        work_orders=work_orders,
    )


def ingest_directory(store: Store, path: str | Path, adapter: LocalInferenceAdapter | None = None, as_of: str | None = None) -> IngestResult:
    return ingest_sources(store, load_directory(path), adapter=adapter, as_of=as_of)


def decide(
    store: Store,
    work_order_id: str,
    decision: str,
    operator_id: str,
    rationale: str,
    supervisor_override: bool = False,
    supervisor_note: str | None = None,
) -> WorkOrderDraft:
    check = store.verify_chain()
    if not check.ok:
        raise DecisionError(409, f"tamper detected: {check.detail}")
    wo = store.get_work_order(work_order_id)
    if wo is None:
        raise DecisionError(404, f"work order {work_order_id} not found")
    if decision not in {"approve", "reject"}:
        raise DecisionError(422, "decision must be approve or reject")
    if not operator_id.strip() or not rationale.strip():
        raise DecisionError(422, "operator_id and rationale are required")
    if wo.status in {"approved", "rejected"}:
        raise DecisionError(409, f"work order {work_order_id} is already {wo.status}")
    if decision == "approve" and wo.safety_hold:
        if not supervisor_override:
            store.append(
                "approval_blocked",
                work_order_id,
                {"operator_id": operator_id, "reason": "critical safety hold unresolved", "risk_tier": wo.risk_tier},
            )
            raise DecisionError(
                409,
                "safety hold is unresolved: approval needs supervisor_override=true and a supervisor_note",
            )
        if not (supervisor_note or "").strip():
            raise DecisionError(422, "supervisor override requires a supervisor_note")

    wo.decision = ApprovalDecision(
        decision=decision,  # type: ignore[arg-type]
        operator_id=operator_id.strip(),
        rationale=rationale.strip(),
        supervisor_override=bool(supervisor_override and decision == "approve"),
        supervisor_note=(supervisor_note or None),
        decided_at=utc_now(),
    )
    wo.status = "approved" if decision == "approve" else "rejected"
    store.save_work_order(wo)
    store.append(
        "work_order_approved" if decision == "approve" else "work_order_rejected",
        work_order_id,
        {**wo.decision.model_dump(), "state_hash": work_order_state_hash(wo)},
    )
    return wo
