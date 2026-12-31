from sealed_shift.parser import load_directory, parse_source, parse_sources
from sealed_shift.reconciler import reconcile


def _example(examples_dir):
    records, _ = parse_sources(load_directory(examples_dir))
    return records


def test_example_conflicts(examples_dir):
    conflicts, verdicts = reconcile(_example(examples_dir))
    kinds = {(c.asset_id, c.kind) for c in conflicts}
    assert ("P-104", "vibration_mismatch") in kinds
    assert ("P-104", "valve_state_conflict") in kinds
    assert ("P-104", "loto_state_conflict") in kinds
    assert ("P-104", "shift_note_conflict") in kinds
    assert ("P-104", "expired_calibration") in kinds
    assert ("C-201", "pressure_mismatch") in kinds
    assert ("C-201", "temperature_mismatch") in kinds
    assert ("C-201", "overdue_inspection") in kinds
    assert not any(c.asset_id == "T-310" for c in conflicts)


def test_citations_point_at_real_lines(examples_dir):
    sources = dict(load_directory(examples_dir))
    conflicts, _ = reconcile(_example(examples_dir))
    for c in conflicts:
        assert c.citations, c.kind
        for cite in c.citations:
            lines = sources[cite.source_file].splitlines()
            assert 1 <= cite.source_line <= len(lines)
            if cite.source_file.endswith(".json"):
                # Pretty-printed JSON: the cited line opens the record, the excerpt holds the whole record.
                assert '"record_id"' in lines[cite.source_line - 1]
                assert c.asset_id in cite.excerpt
            else:
                assert lines[cite.source_line - 1].strip() == cite.excerpt


def test_verdicts_never_auto_clear(examples_dir):
    _, verdicts = reconcile(_example(examples_dir))
    by_asset = {v.asset_id: v for v in verdicts}
    assert all(v.auto_cleared is False for v in verdicts)
    assert by_asset["P-104"].risk_tier == "critical" and by_asset["P-104"].safety_hold
    assert by_asset["C-201"].safety_hold
    assert by_asset["P-104"].disposition == "conflict"
    t = by_asset["T-310"]
    assert t.disposition == "ready_for_review"
    assert t.safety_hold is False
    assert t.auto_cleared is False


def test_missing_calibration_holds_asset():
    records, _ = parse_sources([
        ("a.txt", "P-500 | valve V-1 CLOSED | vibration 1.0 mm/s\n"),
        ("b.csv", "asset_id,valve_id,valve_state,vibration_mm_s\nP-500,V-1,CLOSED,1.1\n"),
    ])
    conflicts, verdicts = reconcile(records, as_of="2026-12-30")
    assert any(c.kind == "missing_calibration" for c in conflicts)
    assert verdicts[0].safety_hold


def test_single_source_is_insufficient_evidence():
    records, _ = parse_source("only.txt", "P-600 | valve V-1 CLOSED | vibration 1.0 mm/s | calibration expires 2027-01-01\n")
    _, verdicts = reconcile(records, as_of="2026-12-30")
    assert verdicts[0].disposition == "conflict"  # missing inspection is now a finding
    assert verdicts[0].safety_hold


def test_valve_closed_vs_open_is_high_not_critical():
    records, _ = parse_sources([
        ("a.txt", "P-700 | valve V-1 CLOSED\n"),
        ("b.txt", "P-700 | valve V-1 OPEN\n"),
    ])
    conflicts, _ = reconcile(records, as_of="2026-12-30")
    valve = next(c for c in conflicts if c.kind == "valve_state_conflict")
    assert valve.severity == "high"


def test_deterministic():
    src = [("a.txt", "P-800 | valve V-1 LOCKED OUT | vibration 9 mm/s\n"), ("b.txt", "P-800 | valve V-1 OPEN | vibration 2 mm/s\n")]
    a, _ = parse_sources(src)
    b, _ = parse_sources(src)
    assert [c.model_dump() for c in reconcile(a, "2026-12-30")[0]] == [c.model_dump() for c in reconcile(b, "2026-12-30")[0]]
