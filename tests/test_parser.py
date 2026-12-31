from sealed_shift.parser import load_directory, parse_source, parse_sources, to_bar, to_celsius


def test_text_handover_provenance_and_states(examples_dir):
    text = (examples_dir / "night_shift_handover.txt").read_text()
    records, bad = parse_source("night_shift_handover.txt", text)
    assert bad == []
    p104 = next(r for r in records if r.asset_id == "P-104")
    assert p104.source_line == 3
    assert p104.source_file == "night_shift_handover.txt"
    assert p104.valve_id == "V-12"
    assert p104.valve_state == "locked_out"
    assert p104.loto_state == "applied"
    assert p104.vibration_mm_s == 9.4
    assert p104.shift == "night"
    assert p104.author == "A. Khan"
    assert p104.claimed_status == "do_not_restart"
    assert p104.source_kind == "shift_handover"


def test_csv_provenance_and_quarantine(examples_dir):
    records, bad = parse_source("scada_sensor_log.csv", (examples_dir / "scada_sensor_log.csv").read_text())
    assert len(records) == 3
    assert records[0].source_line == 2
    assert records[0].valve_state == "open"
    assert records[0].loto_state == "removed"
    assert len(bad) == 1
    assert bad[0].source_line == 5
    assert "asset" in bad[0].reason


def test_json_provenance(examples_dir):
    records, bad = parse_source("morning_technician_notes.json", (examples_dir / "morning_technician_notes.json").read_text())
    assert bad == []
    p104 = next(r for r in records if r.asset_id == "P-104")
    assert p104.source_line == 4
    assert p104.claimed_status == "ready_for_restart"


def test_jsonl_and_invalid_json():
    content = '{"asset_id": "P-200", "note": "ok"}\nnot json\n{"note": "no asset"}\n'
    records, bad = parse_source("notes.jsonl", content)
    assert [r.asset_id for r in records] == ["P-200"]
    assert records[0].source_line == 1
    assert {b.source_line for b in bad} == {2, 3}


def test_unit_normalisation():
    assert to_bar(14.5037738, "psi") == 1.0
    assert to_celsius(212, "F") == 100.0
    records, _ = parse_source("x.csv", "asset_id,pressure,temperature\nP-1,29.0075476 psi,212 F\n")
    assert records[0].pressure_bar == 2.0
    assert records[0].temperature_c == 100.0
    text_records, _ = parse_source("x.txt", "P-1 | pressure 29.0075476 psi | temperature 212 F\n")
    assert text_records[0].pressure_bar == 2.0
    assert text_records[0].temperature_c == 100.0


def test_text_line_without_asset_is_quarantined():
    records, bad = parse_source("notes.txt", "P-101 | vibration 1.0 mm/s\nillegible scribble\n")
    assert len(records) == 1
    assert bad[0].source_line == 2


def test_directory_load_is_sorted_and_ids_unique(examples_dir):
    sources = load_directory(examples_dir)
    assert [s[0] for s in sources] == sorted(s[0] for s in sources)
    records, bad = parse_sources(sources)
    assert len(records) == 12
    assert len({r.record_id for r in records}) == 12
    assert len(bad) == 1
