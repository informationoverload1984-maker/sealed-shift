# Sealed Shift

An air-gapped maintenance reconciler. It reads contradictory shift handovers, sensor logs, technician notes and certificates, finds where they disagree, and drafts one work order per asset. Nothing is issued until a person decides, and every step is written to a hash-chained audit log.

All example data is synthetic.

**Disclaimer:** Sealed Shift is a demonstration project and is not a certified safety tool.

> **Synthetic demo disclaimer:** the bundled files in `examples/` and the deterministic offline fallback summaries are synthetic demonstration data written for this repository. They are not real plant records, and the outputs are not evidence from any real site.

## What it does

- Parses JSON, JSON Lines, CSV and semi-structured shift handover text, keeping the source file and line of every record.
- Sends rows it cannot read, such as a row with no asset tag, to a quarantine list with the original text attached.
- Converts mixed units (psi to bar, Fahrenheit to Celsius, in/s to mm/s) with fixed conversion rules.
- Detects, with fixed rules and no model in the loop:
  - pressure, temperature and vibration readings that disagree beyond a set tolerance
  - conflicting valve states and disputed lockout-tagout states
  - a "ready for restart" note that contradicts an isolation, a lockout or a high vibration reading
  - missing or expired calibration certificates and overdue safety inspections
  - missing safety inspection records
  - calibration or inspection dates that cannot be parsed, which fail closed
  - valve states that disagree on one asset when a record gives no valve id
  - high vibration at or above 7.1 mm/s
- Applies safety-first rules. An asset with any conflict, missing evidence or a single source is put on safety hold. No asset is ever cleared automatically.
- Drafts a work order per asset with a risk tier (low, medium, high, critical), a disposition (ready for review, conflict, insufficient evidence), a proposed action and citations to the source lines.
- Optionally asks a local model for a two-sentence summary. The model can only change the summary text, never the findings, holds or decisions. If the model says a held asset is safe, its text is discarded.
- Records ingest, quarantine, reconciliation, drafts, blocked approvals and decisions in a SQLite audit log where each entry hashes the one before it.

## Architecture

```mermaid
flowchart LR
    A["Records: shift handover text, SCADA CSV, JSON notes, certificates"] --> B["Parser: normalise units, keep file and line"]
    B --> Q["Quarantine: unreadable rows"]
    B --> C["Deterministic reconciler: conflicts and safety rules"]
    C --> D["Draft work orders with citations and risk tier"]
    L["Local open-weight model on vLLM or llama.cpp (optional)"] -.->|summary text only| D
    F["Offline deterministic summary"] -.->|fallback| D
    D --> G["Human decision: approve or reject"]
    G -->|safety hold| H["Blocked unless supervisor override with note"]
    B --> S["SQLite audit log, SHA-256 hash chain"]
    C --> S
    D --> S
    G --> S
    H --> S
```

## Layout

```text
sealed-shift/
  pyproject.toml
  README.md
  examples/
    night_shift_handover.txt
    scada_sensor_log.csv
    morning_technician_notes.json
    certificates_and_inspections.json
  src/sealed_shift/
    models.py        typed records, conflicts, verdicts, decisions, audit entries
    parser.py        JSON, CSV and text parsing with provenance and quarantine
    reconciler.py    deterministic conflict detection and safety rules
    llm_adapter.py   vLLM / llama.cpp HTTP chat-completions adapter with offline fallback
    audit.py         SQLite store and SHA-256 hash-chained audit log
    service.py       shared ingest and decision logic
    api.py           FastAPI application
    cli.py           command line interface
  tests/
```

## Setup

```bash
git clone https://github.com/informationoverload1984-maker/sealed-shift.git
cd sealed-shift
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

Or with plain pip: `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`.

## 60-second demo

```bash
cd sealed-shift

# 1. Run the whole flow on the synthetic examples (resets demo_sealed_shift.sqlite)
.venv/bin/sealed-shift demo

# 2. Ingest a folder into your own database
.venv/bin/sealed-shift ingest examples/ --db sealed_shift.sqlite

# 3. Check the audit chain
.venv/bin/sealed-shift verify-audit --db sealed_shift.sqlite

# 4. Serve the API on localhost
.venv/bin/sealed-shift serve --port 8000 --db sealed_shift.sqlite
```

The demo prints the parsed batch, the quarantined row, every conflict with its evidence lines, the draft work orders, a refused approval on a held order, a rejection, an approval of the clean order, and the audit chain check.

### Example story

Pump P-104: the night shift handover says valve V-12 is locked out and bearing vibration is 9.4 mm/s. The SCADA CSV says V-12 is open and vibration is 2.1 mm/s. The morning technician note says "ready for restart", and the calibration certificate expired on 2026-11-01. Sealed Shift puts P-104 on a critical safety hold.

Compressor C-201: pressure reads 8.2 bar in the handover and 12.6 bar in SCADA, temperature disagrees by 25 C, and the safety inspection due on 2026-12-01 is overdue. C-201 goes on safety hold.

Tank T-310: all sources agree and its certificates are in date. Its draft is ready for review, still not cleared, and can be approved by an operator.

## API

| Method and path | Purpose |
| --- | --- |
| `GET /health` | Service status and whether a local model endpoint is configured |
| `POST /ingest` | Parse and reconcile `{"sources": [{"filename": ..., "content": ...}]}` or `{"use_examples": true}` |
| `GET /work-orders` | List work orders, optionally filtered by `status` or `batch_id` |
| `GET /work-orders/{id}` | One work order with conflicts, citations and any decision |
| `POST /work-orders/{id}/decision` | Approve or reject with `operator_id` and `rationale` |
| `GET /audit` | Audit entries, optionally the last `limit` |
| `GET /audit/verify` | Recompute the hash chain and report whether it is intact |

Decision rules:

- A work order that is already approved or rejected cannot be decided again (409).
- A work order on safety hold cannot be approved (409) unless the request sets `supervisor_override: true` and gives a `supervisor_note` (422 if the note is missing). Blocked attempts are written to the audit log.
- A held work order can always be rejected.

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/ingest -H 'Content-Type: application/json' -d '{"use_examples": true}'
curl -s localhost:8000/work-orders
curl -s -X POST localhost:8000/work-orders/WO-0003/decision -H 'Content-Type: application/json' \
  -d '{"decision": "approve", "operator_id": "op-1", "rationale": "Checked on site"}'
curl -s localhost:8000/audit/verify
```

## Local model (optional)

By default no model is used and summaries come from the deterministic offline fallback. To use a local vLLM or llama.cpp server, set its base URL:

```bash
# vLLM serving NousResearch/Hermes-4-14B, or llama.cpp server, both on localhost
export SEALED_SHIFT_INFERENCE_URL=http://127.0.0.1:8001
export SEALED_SHIFT_MODEL=NousResearch/Hermes-4-14B
.venv/bin/sealed-shift ingest examples/
```

The adapter posts to `/v1/chat/completions` on that base URL. If the server is down or slow, or returns an unsafe clearance for a held asset, the fallback summary is used instead.

## Audit chain

Each entry stores `prev_hash` and `entry_hash`, where `entry_hash = SHA-256` of the canonical JSON of the sequence number, timestamp, event type, entity id, payload and previous hash. The first entry links to 64 zeros. SQLite triggers refuse `UPDATE` and `DELETE` on the audit table. `verify_chain()` recomputes every hash and reports the first broken entry.

Two further checks bind the rest of the database to the chain:

- **Work-order state.** Every draft, approval and rejection entry carries a SHA-256 hash of the work order's critical state: id, batch, asset, status, risk tier, disposition, safety hold, conflict count and ids, and decision. `verify_chain()` recomputes that hash for every row in `work_orders` and compares it with the latest audited state, and checks the `status` and `asset_id` columns against the stored body. Flipping `safety_hold` or `status` directly in SQLite, or deleting a work order row, is reported as broken.
- **Checkpoint.** A single-row `audit_checkpoint` table stores the chain length and head hash. It is updated in the same transaction as every append, and triggers stop it being deleted or moved by anything other than plus one. `verify_chain()` checks that the audit row count and last hash match the checkpoint, so deleting the last rows of `audit_log` is reported as broken.

## Tests

```bash
.venv/bin/python -m pytest -v
```

## Limits

- This is a minimum viable build. It does not read PDFs or scans, and it has no web cockpit.
- Tolerances and the vibration alarm level are fixed in `reconciler.py`.
- The hash chain, state hashes and checkpoint show tampering, including tail truncation and direct edits to work orders. They do not stop someone with file access who rewrites the whole chain and the checkpoint together. Keep the database on controlled storage.
