def _ingest(client, example_sources):
    r = client.post("/ingest", json={"sources": example_sources})
    assert r.status_code == 200, r.text
    return r.json()


def _by_asset(data):
    return {w["asset_id"]: w for w in data["work_orders"]}


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["inference"] == "deterministic_fallback"


def test_ingest_examples_flag(client):
    r = client.post("/ingest", json={"use_examples": True})
    assert r.status_code == 200
    assert len(r.json()["work_orders"]) == 3


def test_ingest_requires_sources(client):
    assert client.post("/ingest", json={}).status_code == 422


def test_ingest_returns_conflicts_and_drafts(client, example_sources):
    data = _ingest(client, example_sources)
    assert len(data["conflicts"]) >= 8
    wos = _by_asset(data)
    assert wos["P-104"]["status"] == "held"
    assert wos["P-104"]["risk_tier"] == "critical"
    assert wos["T-310"]["status"] == "draft"
    assert all(w["status"] in {"draft", "held"} for w in data["work_orders"])
    assert data["quarantined"][0]["source_file"] == "scada_sensor_log.csv"


def test_list_and_get_work_orders(client, example_sources):
    data = _ingest(client, example_sources)
    listed = client.get("/work-orders").json()
    assert len(listed) == 3
    held = client.get("/work-orders", params={"status": "held"}).json()
    assert {w["asset_id"] for w in held} == {"P-104", "C-201"}
    wo_id = data["work_orders"][0]["work_order_id"]
    assert client.get(f"/work-orders/{wo_id}").json()["work_order_id"] == wo_id
    assert client.get("/work-orders/WO-9999").status_code == 404


def test_approve_clean_draft(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["T-310"]
    r = client.post(f"/work-orders/{wo['work_order_id']}/decision", json={"decision": "approve", "operator_id": "op-1", "rationale": "Checked on site."})
    assert r.status_code == 200
    assert r.json()["status"] == "approved"
    assert r.json()["decision"]["operator_id"] == "op-1"


def test_double_decision_blocked(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["T-310"]
    body = {"decision": "approve", "operator_id": "op-1", "rationale": "Checked."}
    assert client.post(f"/work-orders/{wo['work_order_id']}/decision", json=body).status_code == 200
    again = client.post(f"/work-orders/{wo['work_order_id']}/decision", json=body)
    assert again.status_code == 409
    reject = client.post(f"/work-orders/{wo['work_order_id']}/decision", json={**body, "decision": "reject"})
    assert reject.status_code == 409


def test_safety_hold_blocks_approval(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["P-104"]
    r = client.post(f"/work-orders/{wo['work_order_id']}/decision", json={"decision": "approve", "operator_id": "op-1", "rationale": "Looks fine."})
    assert r.status_code == 409
    assert "safety hold" in r.json()["detail"]
    assert client.get(f"/work-orders/{wo['work_order_id']}").json()["status"] == "held"
    events = [e["event_type"] for e in client.get("/audit").json()]
    assert "approval_blocked" in events


def test_override_requires_supervisor_note(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["P-104"]
    r = client.post(
        f"/work-orders/{wo['work_order_id']}/decision",
        json={"decision": "approve", "operator_id": "sup-1", "rationale": "Override.", "supervisor_override": True},
    )
    assert r.status_code == 422


def test_override_with_note_approves(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["P-104"]
    r = client.post(
        f"/work-orders/{wo['work_order_id']}/decision",
        json={
            "decision": "approve",
            "operator_id": "sup-1",
            "rationale": "Valve verified closed and locked in person.",
            "supervisor_override": True,
            "supervisor_note": "Walked down V-12 with night shift; SCADA tag faulty.",
        },
    )
    assert r.status_code == 200
    assert r.json()["status"] == "approved"
    assert r.json()["decision"]["supervisor_override"] is True


def test_reject_held_order(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["C-201"]
    r = client.post(f"/work-orders/{wo['work_order_id']}/decision", json={"decision": "reject", "operator_id": "op-2", "rationale": "Pressure readings disagree."})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"


def test_decision_validation(client, example_sources):
    wo = _by_asset(_ingest(client, example_sources))["T-310"]
    assert client.post(f"/work-orders/{wo['work_order_id']}/decision", json={"decision": "approve", "operator_id": "", "rationale": "x"}).status_code == 422
    assert client.post(f"/work-orders/{wo['work_order_id']}/decision", json={"decision": "maybe", "operator_id": "a", "rationale": "x"}).status_code == 422
    assert client.post("/work-orders/WO-4040/decision", json={"decision": "reject", "operator_id": "a", "rationale": "x"}).status_code == 404


def test_audit_and_verify(client, example_sources):
    _ingest(client, example_sources)
    entries = client.get("/audit").json()
    assert entries[0]["event_type"] == "ingest"
    assert entries[0]["prev_hash"] == "0" * 64
    limited = client.get("/audit", params={"limit": 2}).json()
    assert len(limited) == 2
    v = client.get("/audit/verify").json()
    assert v["ok"] is True
    assert v["entries"] == len(entries)


def test_audit_verify_detects_tampering(client, example_sources):
    _ingest(client, example_sources)
    store = client.app_store
    store.conn.execute("DROP TRIGGER audit_no_update")
    store.conn.execute("UPDATE audit_log SET event_type = 'forged' WHERE seq = 3")
    v = client.get("/audit/verify").json()
    assert v["ok"] is False
    assert v["broken_at"] == 3
