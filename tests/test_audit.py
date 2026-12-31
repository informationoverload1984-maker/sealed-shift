import sqlite3

import pytest

from sealed_shift.audit import GENESIS_HASH


def test_chain_links_and_verifies(store):
    a = store.append("ingest", "B-0001", {"n": 1})
    b = store.append("reconcile", "B-0001", {"n": 2})
    assert a.prev_hash == GENESIS_HASH
    assert b.prev_hash == a.entry_hash
    check = store.verify_chain()
    assert check.ok and check.entries == 2 and check.head_hash == b.entry_hash


def test_empty_chain_is_valid(store):
    check = store.verify_chain()
    assert check.ok and check.entries == 0


def test_append_only_triggers(store):
    store.append("ingest", "B-0001", {"n": 1})
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.conn.execute("UPDATE audit_log SET entity_id = 'x' WHERE seq = 1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.conn.execute("DELETE FROM audit_log WHERE seq = 1")


def test_tamper_detected_after_content_change(store):
    for i in range(3):
        store.append("event", f"E-{i}", {"i": i})
    store.conn.execute("DROP TRIGGER audit_no_update")
    store.conn.execute("UPDATE audit_log SET payload = '{\"i\":99}' WHERE seq = 2")
    check = store.verify_chain()
    assert not check.ok
    assert check.broken_at == 2
    assert "altered" in check.detail


def test_tamper_detected_after_deletion(store):
    for i in range(3):
        store.append("event", f"E-{i}", {"i": i})
    store.conn.execute("DROP TRIGGER audit_no_delete")
    store.conn.execute("DELETE FROM audit_log WHERE seq = 2")
    check = store.verify_chain()
    assert not check.ok
    assert check.broken_at == 3


def test_chain_survives_reopen(tmp_path):
    from sealed_shift.audit import Store

    path = tmp_path / "persist.sqlite"
    s = Store(path)
    s.append("ingest", "B-0001", {})
    s.close()
    s2 = Store(path)
    s2.append("reconcile", "B-0001", {})
    assert s2.verify_chain().ok
    assert len(s2.entries()) == 2
    s2.close()
