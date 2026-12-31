"""Command line interface: sealed-shift ingest | demo | verify-audit | serve."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from sealed_shift.audit import Store
from sealed_shift.llm_adapter import LocalInferenceAdapter
from sealed_shift.models import IngestResult
from sealed_shift.service import find_examples_dir, ingest_directory


def _db_default() -> str:
    return os.environ.get("SEALED_SHIFT_DB", "sealed_shift.sqlite")


def print_result(result: IngestResult, out=sys.stdout) -> None:
    print(f"Batch {result.batch_id}: {len(result.records)} records parsed, {len(result.quarantined)} quarantined", file=out)
    for q in result.quarantined:
        print(f"  QUARANTINE {q.source_file}:{q.source_line}  {q.reason}  | {q.raw}", file=out)
    print(f"\nConflicts and safety findings: {len(result.conflicts)}", file=out)
    for c in result.conflicts:
        cites = ", ".join(x.label() for x in c.citations)
        print(f"  [{c.severity.upper():8}] {c.asset_id}  {c.kind}: {c.summary}", file=out)
        print(f"             evidence: {cites}", file=out)
    print(f"\nDraft work orders: {len(result.work_orders)} (none issued; each needs a human decision)", file=out)
    for wo in result.work_orders:
        hold = "SAFETY HOLD" if wo.safety_hold else "review"
        print(f"  {wo.work_order_id}  {wo.asset_id}  status={wo.status}  risk={wo.risk_tier}  {hold}", file=out)
        print(f"             {wo.summary}  [{wo.summary_source}]", file=out)
        print(f"             action: {wo.proposed_action}", file=out)


def cmd_ingest(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if not path.exists():
        print(f"error: {path} not found", file=sys.stderr)
        return 2
    store = Store(args.db)
    result = ingest_directory(store, path, adapter=LocalInferenceAdapter(), as_of=args.as_of)
    if args.json:
        print(result.model_dump_json(indent=2))
    else:
        print_result(result)
    check = store.verify_chain()
    print(f"\nAudit chain: {'OK' if check.ok else 'BROKEN'} ({check.entries} entries), db={args.db}")
    store.close()
    return 0 if check.ok else 1


def cmd_demo(args: argparse.Namespace) -> int:
    examples = Path(args.examples) if args.examples else find_examples_dir()
    if examples is None or not examples.is_dir():
        print("error: examples directory not found; pass --examples", file=sys.stderr)
        return 2
    db = Path(args.db)
    if db.exists() and str(db) != ":memory:":
        db.unlink()
    store = Store(db)
    print("SEALED SHIFT demo: synthetic maintenance records, offline deterministic mode\n")
    for name, _ in sorted((p.name, None) for p in examples.iterdir() if p.is_file()):
        print(f"  input: {examples / name}")
    print()
    result = ingest_directory(store, examples, adapter=LocalInferenceAdapter(base_url=args.inference_url))
    print_result(result)

    clean = [w for w in result.work_orders if not w.safety_hold]
    held = [w for w in result.work_orders if w.safety_hold]
    from sealed_shift.service import DecisionError, decide

    print("\nHuman decisions")
    if held:
        wo = held[0]
        try:
            decide(store, wo.work_order_id, "approve", "operator-demo", "looks fine")
        except DecisionError as exc:
            print(f"  {wo.work_order_id} approve refused ({exc.status_code}): {exc.detail}")
        rejected = decide(store, wo.work_order_id, "reject", "operator-demo", "Findings unresolved; keep isolated until checked on site.")
        print(f"  {rejected.work_order_id} rejected by {rejected.decision.operator_id}: {rejected.decision.rationale}")
    if clean:
        wo = clean[0]
        approved = decide(store, wo.work_order_id, "approve", "operator-demo", "Sources agree; checked on site.")
        print(f"  {approved.work_order_id} approved by {approved.decision.operator_id}: {approved.decision.rationale}")

    check = store.verify_chain()
    print(f"\nAudit log ({check.entries} entries)")
    for e in store.entries():
        print(f"  #{e.seq:02d} {e.event_type:22} {e.entity_id:8} {e.entry_hash[:16]}")
    print(f"\nAudit chain: {'OK' if check.ok else 'BROKEN'} - {check.detail}; head {check.head_hash[:16]}")
    store.close()
    return 0 if check.ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    if not Path(args.db).exists() and args.db != ":memory:":
        print(f"error: database {args.db} not found", file=sys.stderr)
        return 2
    store = Store(args.db)
    check = store.verify_chain()
    if args.json:
        print(json.dumps(check.model_dump(), indent=2))
    else:
        print(f"Audit chain: {'OK' if check.ok else 'BROKEN'} ({check.entries} entries) - {check.detail}")
        if check.broken_at is not None:
            print(f"First bad entry: #{check.broken_at}")
    store.close()
    return 0 if check.ok else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    os.environ["SEALED_SHIFT_DB"] = args.db
    uvicorn.run("sealed_shift.api:app", host=args.host, port=args.port, log_level="info")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sealed-shift", description="Air-gapped maintenance reconciler")
    sub = p.add_subparsers(dest="command", required=True)

    ing = sub.add_parser("ingest", help="parse and reconcile a file or directory of records")
    ing.add_argument("path", nargs="?", default="examples")
    ing.add_argument("--db", default=_db_default())
    ing.add_argument("--as-of", default=None, help="reference date YYYY-MM-DD for expiry checks")
    ing.add_argument("--json", action="store_true")
    ing.set_defaults(func=cmd_ingest)

    demo = sub.add_parser("demo", help="run the bundled synthetic example end to end")
    demo.add_argument("--examples", default=None)
    demo.add_argument("--db", default="demo_sealed_shift.sqlite")
    demo.add_argument("--inference-url", default="", help="optional local vLLM or llama.cpp base URL")
    demo.set_defaults(func=cmd_demo)

    ver = sub.add_parser("verify-audit", help="check the audit hash chain")
    ver.add_argument("--db", default=_db_default())
    ver.add_argument("--json", action="store_true")
    ver.set_defaults(func=cmd_verify)

    srv = sub.add_parser("serve", help="start the FastAPI server")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8000)
    srv.add_argument("--db", default=_db_default())
    srv.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
