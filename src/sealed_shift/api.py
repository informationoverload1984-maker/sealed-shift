"""FastAPI application for Sealed Shift."""

from __future__ import annotations

import os
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from sealed_shift import __version__
from sealed_shift.audit import Store
from sealed_shift.llm_adapter import LocalInferenceAdapter
from sealed_shift.models import AuditEntry, ChainVerification, IngestResult, WorkOrderDraft
from sealed_shift.parser import load_directory
from sealed_shift.service import DecisionError, decide, find_examples_dir, ingest_sources


class SourcePayload(BaseModel):
    filename: str = Field(min_length=1)
    content: str


class IngestRequest(BaseModel):
    sources: list[SourcePayload] | None = None
    use_examples: bool = False
    as_of: str | None = None


class DecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    operator_id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    supervisor_override: bool = False
    supervisor_note: str | None = None


def default_db_path() -> str:
    return os.environ.get("SEALED_SHIFT_DB", "sealed_shift.sqlite")


def create_app(db_path: str | None = None, adapter: LocalInferenceAdapter | None = None) -> FastAPI:
    store = Store(db_path or default_db_path())
    adapter = adapter or LocalInferenceAdapter()
    app = FastAPI(title="Sealed Shift", version=__version__, description="Air-gapped maintenance reconciler")
    app.state.store = store

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "inference": "local_model_endpoint" if adapter.enabled else "deterministic_fallback",
        }

    @app.post("/ingest", response_model=IngestResult)
    def ingest(req: IngestRequest) -> IngestResult:
        if req.sources:
            sources = [(s.filename, s.content) for s in req.sources]
        elif req.use_examples:
            examples = find_examples_dir()
            if examples is None:
                raise HTTPException(404, "examples directory not found")
            sources = load_directory(examples)
        else:
            raise HTTPException(422, "provide sources or set use_examples=true")
        return ingest_sources(store, sources, adapter=adapter, as_of=req.as_of)

    @app.get("/work-orders", response_model=list[WorkOrderDraft])
    def list_work_orders(status: str | None = None, batch_id: str | None = None) -> list[WorkOrderDraft]:
        return store.list_work_orders(status=status, batch_id=batch_id)

    @app.get("/work-orders/{work_order_id}", response_model=WorkOrderDraft)
    def get_work_order(work_order_id: str) -> WorkOrderDraft:
        wo = store.get_work_order(work_order_id)
        if wo is None:
            raise HTTPException(404, f"work order {work_order_id} not found")
        return wo

    @app.post("/work-orders/{work_order_id}/decision", response_model=WorkOrderDraft)
    def post_decision(work_order_id: str, req: DecisionRequest) -> WorkOrderDraft:
        try:
            return decide(
                store,
                work_order_id,
                req.decision,
                req.operator_id,
                req.rationale,
                supervisor_override=req.supervisor_override,
                supervisor_note=req.supervisor_note,
            )
        except DecisionError as exc:
            raise HTTPException(exc.status_code, exc.detail) from exc

    @app.get("/audit", response_model=list[AuditEntry])
    def audit(limit: int | None = Query(default=None, ge=1)) -> list[AuditEntry]:
        return store.entries(limit=limit)

    @app.get("/audit/verify", response_model=ChainVerification)
    def audit_verify() -> ChainVerification:
        return store.verify_chain()

    return app


app = create_app()
