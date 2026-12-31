"""Typed models for records, conflicts, verdicts, decisions and audit entries."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

SourceKind = Literal[
    "shift_handover",
    "sensor_log",
    "technician_note",
    "calibration",
    "inspection",
    "unknown",
]
Severity = Literal["critical", "high", "medium", "low"]
RiskTier = Literal["critical", "high", "medium", "low"]
Disposition = Literal["ready_for_review", "conflict", "insufficient_evidence"]
WorkOrderStatus = Literal["draft", "held", "approved", "rejected"]


class Citation(BaseModel):
    """Points at the exact source passage behind a finding."""

    source_file: str
    source_line: int
    excerpt: str

    def label(self) -> str:
        return f"{self.source_file}:{self.source_line}"


class MaintenanceRecord(BaseModel):
    """One normalised observation about one asset, with provenance."""

    record_id: str
    source_file: str
    source_line: int
    source_kind: SourceKind = "unknown"
    asset_id: str
    timestamp: str | None = None
    shift: str | None = None
    author: str | None = None
    valve_id: str | None = None
    valve_state: str | None = None
    loto_state: str | None = None
    pressure_bar: float | None = None
    temperature_c: float | None = None
    vibration_mm_s: float | None = None
    calibration_expires: str | None = None
    inspection_due: str | None = None
    claimed_status: str | None = None
    note: str | None = None
    raw: str = ""

    def citation(self) -> Citation:
        excerpt = self.raw.strip() or (self.note or "")
        return Citation(source_file=self.source_file, source_line=self.source_line, excerpt=excerpt[:240])


class QuarantineItem(BaseModel):
    """A row that could not be normalised, kept with its original text."""

    source_file: str
    source_line: int
    reason: str
    raw: str


class Conflict(BaseModel):
    conflict_id: str
    asset_id: str
    kind: str
    severity: Severity
    summary: str
    citations: list[Citation] = Field(default_factory=list)


class SafetyVerdict(BaseModel):
    asset_id: str
    disposition: Disposition
    risk_tier: RiskTier
    safety_hold: bool
    auto_cleared: bool = False
    reasons: list[str] = Field(default_factory=list)


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    operator_id: str
    rationale: str
    supervisor_override: bool = False
    supervisor_note: str | None = None
    decided_at: str


class WorkOrderDraft(BaseModel):
    work_order_id: str
    batch_id: str
    asset_id: str
    status: WorkOrderStatus
    risk_tier: RiskTier
    disposition: Disposition
    safety_hold: bool
    title: str
    proposed_action: str
    summary: str
    summary_source: str
    citations: list[Citation] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    created_at: str
    decision: ApprovalDecision | None = None


class AuditEntry(BaseModel):
    seq: int
    ts: str
    event_type: str
    entity_id: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str


class ChainVerification(BaseModel):
    ok: bool
    entries: int
    head_hash: str
    broken_at: int | None = None
    detail: str


class IngestResult(BaseModel):
    batch_id: str
    records: list[MaintenanceRecord]
    quarantined: list[QuarantineItem]
    conflicts: list[Conflict]
    verdicts: list[SafetyVerdict]
    work_orders: list[WorkOrderDraft]
