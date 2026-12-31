"""Regression tests for the Checker send-back fixes."""

import json
import sqlite3

import pytest

from sealed_shift.audit import Store
from sealed_shift.llm_adapter import LocalInferenceAdapter
from sealed_shift.parser import parse_sources
from sealed_shift.reconciler import reconcile
from sealed_shift.service import decide, ingest_directory


def _verdict(records, asset):
    conflicts, verdicts = reconcile(records, as_of="2026-12-30")
    return conflicts, next(v for v in verdicts if v.asset_id == asset)


def _cert(asset, **fields):
    return json.dumps({"records": [{"asset_id": asset, "source_kind": "calibration", **fields}]})


BASE_A = "P-900 | valve V-1 CLOSED | vibration 1.0 mm/s\n"
BASE_B = "asset_id,valve_id,valve_state,vibration_mm_s\nP-900,V-1,CLOSED,1.1\n"


def test_unparseable_calibration_date_raises_safety_hold():
    records, _ = parse_sources([
        ("a.txt", BASE_A),
        ("b.csv", BASE_B),
        ("c.json", _cert("P-900", calibration_expires="2020-13-45", inspection_due="2027-02-01")),
    ])
    conflicts, v = _verdict(records, "P-900")
    bad = [c for c in conflicts if c.kind == "unparseable_calibration_date"]
    assert bad, [c.kind for c in conflicts]
    assert "calibration_expires" in bad[0].summary and "2020-13-45" in bad[0].summary
    assert v.safety_hold is True


@pytest.mark.parametrize("value", ["invalid", "not a date"])
def test_unparseable_calibration_text_raises_safety_hold(value):
    records, _ = parse_sources([
        ("a.txt", BASE_A),
        ("b.csv", BASE_B),
        ("c.json", _cert("P-900", calibration_expires=value, inspection_due="2027-02-01")),
    ])
    conflicts, v = _verdict(records, "P-900")
    assert any(c.kind == "unparseable_calibration_date" for c in conflicts)
    assert v.safety_hold is True


def test_unparseable_inspection_date_raises_safety_hold():
    records, _ = parse_sources([
        ("a.txt", BASE_A),
        ("b.csv", BASE_B),
        ("c.json", _cert("P-900", calibration_expires="2027-06-01", inspection_due="2020-13-45")),
    ])
    conflicts, v = _verdict(records, "P-900")
    bad = [c for c in conflicts if c.kind == "unparseable_inspection_date"]
    assert bad, [c.kind for c in conflicts]
    assert "inspection_due" in bad[0].summary and "2020-13-45" in bad[0].summary
    assert v.safety_hold is True


def test_valid_dates_do_not_raise_unparseable():
    records, _ = parse_sources([
        ("a.txt", BASE_A),
        ("b.csv", BASE_B),
        ("c.json", _cert("P-900", calibration_expires="2027-06-01", inspection_due="2027-02-01")),
    ])
    conflicts, v = _verdict(records, "P-900")
    assert conflicts == []
    assert v.safety_hold is False


def test_missing_inspection_record_raises_safety_hold():
    records, _ = parse_sources([
        ("a.txt", BASE_A),
        ("b.csv", BASE_B),
        ("c.json", _cert("P-900", calibration_expires="2027-06-01")),
    ])
    conflicts, v = _verdict(records, "P-900")
    assert any(c.kind == "missing_inspection" for c in conflicts)
    assert v.safety_hold is True


def test_valve_conflict_when_one_record_omits_valve_id():
    records, _ = parse_sources([
        ("night.txt", "P-104 | valve V-12 LOCKED OUT | LOTO APPLIED\n"),
        ("scada.csv", "asset_id,valve_state,vibration_mm_s\nP-104,OPEN,2.1\n"),
        ("c.json", _cert("P-104", calibration_expires="2027-06-01", inspection_due="2027-02-01")),
    ])
    assert any(r.valve_state == "open" and r.valve_id is None for r in records)
    conflicts, v = _verdict(records, "P-104")
    found = [c for c in conflicts if c.kind == "asset_valve_state_conflict"]
    assert found and found[0].severity == "critical"
    assert v.safety_hold is True


def test_same_state_with_omitted_valve_id_is_not_a_conflict():
    records, _ = parse_sources([
        ("night.txt", "P-104 | valve V-12 CLOSED\n"),
        ("scada.csv", "asset_id,valve_state\nP-104,CLOSED\n"),
        ("c.json", _cert("P-104", calibration_expires="2027-06-01", inspection_due="2027-02-01")),
    ])
    conflicts, v = _verdict(records, "P-104")
    assert not any(c.kind == "asset_valve_state_conflict" for c in conflicts)
    assert v.safety_hold is False


def _demo_store(tmp_path, examples_dir):
    store = Store(tmp_path / "audit.sqlite")
    ingest_directory(store, examples_dir, adapter=LocalInferenceAdapter(base_url=""))
    assert store.verify_chain().ok
    return store


def _mutate_body(store, wo_id, **changes):
    row = store.conn.execute("SELECT body FROM work_orders WHERE work_order_id = ?", (wo_id,)).fetchone()
    body = json.loads(row["body"])
    body.update(changes)
    store.conn.execute("UPDATE work_orders SET body = ? WHERE work_order_id = ?", (json.dumps(body), wo_id))


def test_direct_safety_hold_flip_is_caught(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    held = next(w for w in store.list_work_orders() if w.safety_hold)
    _mutate_body(store, held.work_order_id, safety_hold=False)
    check = store.verify_chain()
    assert not check.ok
    assert held.work_order_id in check.detail and "state" in check.detail
    store.close()


def test_direct_status_flip_is_caught(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    held = next(w for w in store.list_work_orders() if w.safety_hold)
    _mutate_body(store, held.work_order_id, status="approved")
    store.conn.execute("UPDATE work_orders SET status = 'approved' WHERE work_order_id = ?", (held.work_order_id,))
    check = store.verify_chain()
    assert not check.ok
    assert held.work_order_id in check.detail
    store.close()


def test_status_column_only_flip_is_caught(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    wo = store.list_work_orders()[0]
    store.conn.execute("UPDATE work_orders SET status = 'approved' WHERE work_order_id = ?", (wo.work_order_id,))
    check = store.verify_chain()
    assert not check.ok
    assert "columns" in check.detail
    store.close()


def test_legitimate_decisions_keep_chain_valid(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    wos = {w.asset_id: w for w in store.list_work_orders()}
    decide(store, wos["T-310"].work_order_id, "approve", "op-1", "Checked on site.")
    decide(store, wos["C-201"].work_order_id, "reject", "op-2", "Pressure disagrees.")
    decide(
        store, wos["P-104"].work_order_id, "approve", "sup-1", "Verified in person.",
        supervisor_override=True, supervisor_note="Walked down V-12.",
    )
    assert store.verify_chain().ok
    store.close()


def test_deleted_work_order_row_is_caught(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    wo = store.list_work_orders()[0]
    store.conn.execute("DELETE FROM work_orders WHERE work_order_id = ?", (wo.work_order_id,))
    check = store.verify_chain()
    assert not check.ok and "missing" in check.detail
    store.close()


@pytest.mark.parametrize("n", [1, 3])
def test_tail_truncation_is_caught(tmp_path, examples_dir, n):
    store = _demo_store(tmp_path, examples_dir)
    total = len(store.entries())
    store.conn.execute("DROP TRIGGER audit_no_delete")
    store.conn.execute("DELETE FROM audit_log WHERE seq > ?", (total - n,))
    assert len(store.entries()) == total - n
    check = store.verify_chain()
    assert not check.ok
    assert "checkpoint" in check.detail
    assert check.entries == total - n
    store.close()


def test_whole_log_truncation_is_caught(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    store.conn.execute("DROP TRIGGER audit_no_delete")
    store.conn.execute("DELETE FROM audit_log")
    assert not store.verify_chain().ok
    store.close()


def test_checkpoint_cannot_be_lowered_or_deleted(store):
    store.append("event", "E-1", {})
    store.append("event", "E-2", {})
    with pytest.raises(sqlite3.DatabaseError, match="advance by exactly one"):
        store.conn.execute("UPDATE audit_checkpoint SET length = 1 WHERE id = 1")
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store.conn.execute("DELETE FROM audit_checkpoint")
    assert store.verify_chain().ok


def test_truncation_plus_forged_checkpoint_still_breaks_links_or_head(tmp_path, examples_dir):
    store = _demo_store(tmp_path, examples_dir)
    total = len(store.entries())
    store.conn.execute("DROP TRIGGER audit_no_delete")
    store.conn.execute("DELETE FROM audit_log WHERE seq > ?", (total - 2,))
    # Even if an attacker drops the checkpoint guard and rewrites length, the head hash must match too.
    store.conn.execute("DROP TRIGGER checkpoint_monotonic")
    store.conn.execute("UPDATE audit_checkpoint SET length = ?", (total - 2,))
    check = store.verify_chain()
    assert not check.ok
    store.close()


@pytest.mark.parametrize(
    "request_fields",
    [
        {"decision": "approve"},
        {"decision": "reject"},
        {"decision": "approve", "supervisor_override": True, "supervisor_note": "Checked in person."},
    ],
)
def test_tampered_work_order_blocks_decision(client, example_sources, request_fields):
    from sealed_shift.service import DecisionError

    ingested = client.post("/ingest", json={"sources": example_sources})
    assert ingested.status_code == 200, ingested.text
    store = client.app_store
    wo = store.get_work_order("WO-0002")
    assert wo.asset_id == "P-104" and wo.safety_hold and wo.status == "held"
    assert client.get("/audit/verify").json()["ok"] is True

    _mutate_body(store, "WO-0002", safety_hold=False, status="draft")
    store.conn.execute("UPDATE work_orders SET status = 'draft' WHERE work_order_id = 'WO-0002'")

    before = list(store.conn.iterdump())
    check = store.verify_chain()
    assert not check.ok
    assert "WO-0002" in check.detail

    with pytest.raises(DecisionError) as exc:
        decide(store, "WO-0002", operator_id="op-1", rationale="Attempted decision.", **request_fields)
    assert exc.value.status_code == 409
    assert "tamper detected" in exc.value.detail

    response = client.post(
        "/work-orders/WO-0002/decision",
        json={"operator_id": "op-1", "rationale": "Attempted decision.", **request_fields},
    )
    assert response.status_code == 409
    assert "tamper detected" in response.json()["detail"]

    assert list(store.conn.iterdump()) == before
    verified = client.get("/audit/verify").json()
    assert verified["ok"] is False
    assert "WO-0002" in verified["detail"]
