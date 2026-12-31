"""Parse messy maintenance records (JSON, CSV, shift handover text) with provenance."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

from sealed_shift.models import MaintenanceRecord, QuarantineItem, SourceKind

PSI_PER_BAR = 14.5037738
IN_S_PER_MM_S = 1 / 25.4

ASSET_RE = re.compile(r"\b([A-Z]{1,3}-\d{1,4})\b")
VALVE_RE = re.compile(r"\bvalve\s+([A-Z]{1,3}-\d{1,4})\b", re.I)
TIMESTAMP_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?)\b")
SHIFT_RE = re.compile(r"\b(night|day|morning|evening|afternoon)\s+shift\b", re.I)
AUTHOR_RE = re.compile(r"\b(?:operator|technician|author|engineer)\s*:\s*([^|\n]+)", re.I)

VIBRATION_RE = re.compile(r"vibration\s*(?:of\s*)?[:=]?\s*(-?\d+(?:\.\d+)?)\s*(mm/s|in/s)?", re.I)
PRESSURE_RE = re.compile(r"pressure\s*(?:of\s*)?[:=]?\s*(-?\d+(?:\.\d+)?)\s*(bar|psi|kpa)?", re.I)
TEMPERATURE_RE = re.compile(r"temp(?:erature)?\s*(?:of\s*)?[:=]?\s*(-?\d+(?:\.\d+)?)\s*(c|f|degc|degf|°c|°f)?\b", re.I)
CAL_RE = re.compile(r"calibration\s*(?:expires|expiry|due|valid until)\s*[:=]?\s*(\d{4}-\d{2}-\d{2})", re.I)
INSP_RE = re.compile(r"inspection\s*(?:due|expires)\s*[:=]?\s*(\d{4}-\d{2}-\d{2})", re.I)
NOTE_RE = re.compile(r"\bnote\s*:\s*(.+)$", re.I)

SOURCE_KINDS = {"shift_handover", "sensor_log", "technician_note", "calibration", "inspection", "unknown"}


def _num(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(m.group(0)) if m else None


def to_bar(value: float | None, unit: str | None) -> float | None:
    if value is None:
        return None
    u = (unit or "bar").lower()
    if u == "psi":
        return round(value / PSI_PER_BAR, 3)
    if u == "kpa":
        return round(value / 100.0, 3)
    return value


def to_celsius(value: float | None, unit: str | None) -> float | None:
    if value is None:
        return None
    u = (unit or "c").lower().replace("deg", "").replace("°", "")
    if u == "f":
        return round((value - 32.0) * 5.0 / 9.0, 2)
    return value


def to_mm_s(value: float | None, unit: str | None) -> float | None:
    if value is None:
        return None
    if (unit or "mm/s").lower() == "in/s":
        return round(value / IN_S_PER_MM_S, 3)
    return value


def normalise_valve_state(text: str | None) -> str | None:
    if not text:
        return None
    t = text.lower().replace("-", " ").replace("_", " ")
    if "locked out" in t or "lockout" in t or "isolated" in t:
        return "locked_out"
    if re.search(r"\bopen\b", t):
        return "open"
    if re.search(r"\b(closed|shut)\b", t):
        return "closed"
    return None


def normalise_loto(text: str | None) -> str | None:
    if not text:
        return None
    t = text.lower().replace("-", " ").replace("_", " ")
    if re.search(r"\b(removed|released|cleared|off)\b", t):
        return "removed"
    if re.search(r"\b(applied|in place|on|active|locked)\b", t):
        return "applied"
    return None


def normalise_claimed_status(text: str | None) -> str | None:
    if not text:
        return None
    t = text.lower()
    if re.search(r"do not restart|not ready|keep isolated|must not", t):
        return "do_not_restart"
    if "ready for restart" in t or "ready to restart" in t or "cleared for restart" in t:
        return "ready_for_restart"
    if "standby" in t:
        return "standby"
    if "isolated" in t:
        return "isolated"
    return None


def _kind(value: str | None, default: SourceKind) -> SourceKind:
    v = (value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return v if v in SOURCE_KINDS else default  # type: ignore[return-value]


def _split_value_unit(text: str) -> tuple[float | None, str | None]:
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*([a-zA-Z/°]+)?", text or "")
    if not m:
        return None, None
    return float(m.group(1)), (m.group(2) or None)


class _Counter:
    def __init__(self) -> None:
        self.n = 0

    def next(self) -> str:
        self.n += 1
        return f"R-{self.n:04d}"


def parse_text(content: str, filename: str, counter: _Counter) -> tuple[list[MaintenanceRecord], list[QuarantineItem]]:
    records: list[MaintenanceRecord] = []
    quarantine: list[QuarantineItem] = []
    shift: str | None = None
    author: str | None = None
    header_ts: str | None = None
    default_kind: SourceKind = "shift_handover" if "handover" in content.lower() else "technician_note"
    for lineno, line in enumerate(content.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        sm = SHIFT_RE.search(stripped)
        am = AUTHOR_RE.search(stripped)
        assets = [a for a in ASSET_RE.findall(stripped)]
        if (sm or am or "handover" in stripped.lower()) and not _line_has_asset_subject(stripped):
            if sm:
                shift = sm.group(1).lower()
            if am:
                author = am.group(1).strip()
            tm = TIMESTAMP_RE.search(stripped)
            if tm:
                header_ts = tm.group(1)
            continue
        if not assets:
            quarantine.append(QuarantineItem(source_file=filename, source_line=lineno, reason="no asset id found", raw=stripped))
            continue
        asset_id = assets[0]
        valve_id = None
        vm = VALVE_RE.search(stripped)
        if vm:
            valve_id = vm.group(1).upper()
        valve_state = None
        if valve_id:
            after = stripped[vm.end():]  # type: ignore[union-attr]
            segment = re.split(r"[|;]", after, maxsplit=1)[0]
            valve_state = normalise_valve_state(segment)
        loto_state = None
        lm = re.search(r"\b(?:loto|lockout tagout|lock out tag out)\b\s*[:=]?\s*([a-z ]+)", stripped, re.I)
        if lm:
            loto_state = normalise_loto(lm.group(1))
        vib = _reading(VIBRATION_RE, stripped, to_mm_s)
        pres = _reading(PRESSURE_RE, stripped, to_bar)
        temp = _reading(TEMPERATURE_RE, stripped, to_celsius)
        cal = CAL_RE.search(stripped)
        insp = INSP_RE.search(stripped)
        note_m = NOTE_RE.search(stripped)
        note = note_m.group(1).strip() if note_m else None
        tm = TIMESTAMP_RE.search(stripped)
        records.append(
            MaintenanceRecord(
                record_id=counter.next(),
                source_file=filename,
                source_line=lineno,
                source_kind=default_kind,
                asset_id=asset_id,
                timestamp=tm.group(1) if tm else header_ts,
                shift=shift,
                author=author,
                valve_id=valve_id,
                valve_state=valve_state,
                loto_state=loto_state,
                vibration_mm_s=vib,
                pressure_bar=pres,
                temperature_c=temp,
                calibration_expires=cal.group(1) if cal else None,
                inspection_due=insp.group(1) if insp else None,
                claimed_status=normalise_claimed_status(stripped),
                note=note,
                raw=stripped,
            )
        )
    return records, quarantine


def _line_has_asset_subject(line: str) -> bool:
    first = re.split(r"[|:]", line, maxsplit=1)[0].strip()
    return bool(re.fullmatch(r"(?:ASSET\s+)?[A-Z]{1,3}-\d{1,4}", first))


def _reading(rx: re.Pattern[str], line: str, convert) -> float | None:
    m = rx.search(line)
    if not m:
        return None
    return convert(float(m.group(1)), m.group(2))


CSV_ALIASES = {
    "asset_id": {"asset_id", "asset", "equipment", "tag"},
    "timestamp": {"timestamp", "time", "datetime", "date"},
    "source_kind": {"source_kind", "source", "kind"},
    "valve_id": {"valve_id", "valve"},
    "valve_state": {"valve_state", "valve_status"},
    "loto_state": {"loto_state", "loto", "lockout"},
    "vibration": {"vibration_mm_s", "vibration", "vib"},
    "pressure": {"pressure_bar", "pressure", "press"},
    "temperature": {"temperature_c", "temperature", "temp"},
    "calibration_expires": {"calibration_expires", "calibration_expiry", "cal_expires"},
    "inspection_due": {"inspection_due", "inspection_expiry"},
    "claimed_status": {"claimed_status", "status"},
    "note": {"note", "notes", "comment"},
    "author": {"author", "operator", "technician"},
    "shift": {"shift"},
}


def _column_map(fieldnames: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for field in fieldnames:
        key = (field or "").strip().lower()
        for canon, aliases in CSV_ALIASES.items():
            if key in aliases and canon not in mapping:
                mapping[canon] = field
    return mapping


def parse_csv(content: str, filename: str, counter: _Counter) -> tuple[list[MaintenanceRecord], list[QuarantineItem]]:
    records: list[MaintenanceRecord] = []
    quarantine: list[QuarantineItem] = []
    reader = csv.DictReader(io.StringIO(content))
    if not reader.fieldnames:
        return records, [QuarantineItem(source_file=filename, source_line=1, reason="empty CSV", raw="")]
    cols = _column_map(list(reader.fieldnames))
    raw_lines = content.splitlines()
    for row in reader:
        lineno = reader.line_num
        raw = raw_lines[lineno - 1].strip() if lineno - 1 < len(raw_lines) else ""

        def get(key: str) -> str:
            col = cols.get(key)
            return (row.get(col) or "").strip() if col else ""

        asset = get("asset_id").upper()
        if not asset or not ASSET_RE.fullmatch(asset):
            quarantine.append(QuarantineItem(source_file=filename, source_line=lineno, reason="missing or invalid asset id", raw=raw))
            continue
        vib_v, vib_u = _split_value_unit(get("vibration"))
        if vib_u is None and cols.get("vibration", "").lower().endswith("in_s"):
            vib_u = "in/s"
        pres_v, pres_u = _split_value_unit(get("pressure"))
        if pres_u is None and cols.get("pressure", "").lower().endswith("psi"):
            pres_u = "psi"
        temp_v, temp_u = _split_value_unit(get("temperature"))
        if temp_u is None and cols.get("temperature", "").lower().endswith("_f"):
            temp_u = "f"
        valve_id = get("valve_id").upper() or None
        records.append(
            MaintenanceRecord(
                record_id=counter.next(),
                source_file=filename,
                source_line=lineno,
                source_kind=_kind(get("source_kind"), "sensor_log"),
                asset_id=asset,
                timestamp=get("timestamp") or None,
                shift=get("shift").lower() or None,
                author=get("author") or None,
                valve_id=valve_id,
                valve_state=normalise_valve_state(get("valve_state")),
                loto_state=normalise_loto(get("loto_state")),
                vibration_mm_s=to_mm_s(vib_v, vib_u),
                pressure_bar=to_bar(pres_v, pres_u),
                temperature_c=to_celsius(temp_v, temp_u),
                calibration_expires=get("calibration_expires") or None,
                inspection_due=get("inspection_due") or None,
                claimed_status=normalise_claimed_status(get("claimed_status") + " " + get("note")),
                note=get("note") or None,
                raw=raw,
            )
        )
    return records, quarantine


def _json_line(lines: list[str], record_id: str | None, asset_id: str, used: set[int]) -> int:
    needles = []
    if record_id:
        needles.append(f'"{record_id}"')
    needles.append(f'"{asset_id}"')
    for needle in needles:
        for i, line in enumerate(lines, 1):
            if needle in line and i not in used:
                used.add(i)
                return i
    for needle in needles:
        for i, line in enumerate(lines, 1):
            if needle in line:
                return i
    return 1


def parse_json(content: str, filename: str, counter: _Counter) -> tuple[list[MaintenanceRecord], list[QuarantineItem]]:
    records: list[MaintenanceRecord] = []
    quarantine: list[QuarantineItem] = []
    lines = content.splitlines()
    items: list[tuple[int | None, object]]
    jsonl = False
    try:
        data = json.loads(content)
        if isinstance(data, dict):
            items = [(None, x) for x in data.get("records", [])]
        elif isinstance(data, list):
            items = [(None, x) for x in data]
        else:
            return records, [QuarantineItem(source_file=filename, source_line=1, reason="JSON root is not a list or object", raw=content[:200])]
    except json.JSONDecodeError:
        jsonl = True
        items = []
        for lineno, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                items.append((lineno, json.loads(line)))
            except json.JSONDecodeError:
                quarantine.append(QuarantineItem(source_file=filename, source_line=lineno, reason="invalid JSON", raw=line.strip()))
        if not items and not quarantine:
            quarantine.append(QuarantineItem(source_file=filename, source_line=1, reason="invalid JSON", raw=content[:200]))
    used: set[int] = set()
    for line_hint, item in items:
        if not isinstance(item, dict):
            quarantine.append(QuarantineItem(source_file=filename, source_line=1, reason="record is not an object", raw=str(item)[:200]))
            continue
        asset = str(item.get("asset_id") or item.get("asset") or "").strip().upper()
        rid = str(item.get("record_id")) if item.get("record_id") else None
        if jsonl and line_hint is not None:
            lineno = line_hint
        else:
            lineno = _json_line(lines, rid, asset, used)
        raw = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else json.dumps(item)
        if not jsonl and not (raw.startswith("{") and raw.endswith("}")):
            raw = json.dumps(item, ensure_ascii=False)
        if not asset or not ASSET_RE.fullmatch(asset):
            quarantine.append(QuarantineItem(source_file=filename, source_line=lineno, reason="missing or invalid asset id", raw=raw))
            continue
        vib_v, vib_u = _split_value_unit(str(item.get("vibration_mm_s", item.get("vibration", "")) or ""))
        pres_v, pres_u = _split_value_unit(str(item.get("pressure_bar", item.get("pressure", "")) or ""))
        temp_v, temp_u = _split_value_unit(str(item.get("temperature_c", item.get("temperature", "")) or ""))
        note = str(item.get("note") or "") or None
        claimed = str(item.get("claimed_status") or "")
        valve_text = str(item.get("valve_state") or "")
        records.append(
            MaintenanceRecord(
                record_id=counter.next(),
                source_file=filename,
                source_line=lineno,
                source_kind=_kind(str(item.get("source_kind") or ""), "technician_note"),
                asset_id=asset,
                timestamp=str(item["timestamp"]) if item.get("timestamp") else None,
                shift=str(item["shift"]).lower() if item.get("shift") else None,
                author=str(item["author"]) if item.get("author") else None,
                valve_id=str(item["valve_id"]).upper() if item.get("valve_id") else None,
                valve_state=normalise_valve_state(valve_text),
                loto_state=normalise_loto(str(item.get("loto_state") or "")),
                vibration_mm_s=to_mm_s(vib_v, vib_u or item.get("vibration_unit")),
                pressure_bar=to_bar(pres_v, pres_u or item.get("pressure_unit")),
                temperature_c=to_celsius(temp_v, temp_u or item.get("temperature_unit")),
                calibration_expires=str(item["calibration_expires"]) if item.get("calibration_expires") else None,
                inspection_due=str(item["inspection_due"]) if item.get("inspection_due") else None,
                claimed_status=normalise_claimed_status(f"{claimed} {note or ''}"),
                note=note,
                raw=raw if raw.startswith("{") or '"' in raw else json.dumps(item),
            )
        )
    return records, quarantine


def parse_source(filename: str, content: str, counter: _Counter | None = None) -> tuple[list[MaintenanceRecord], list[QuarantineItem]]:
    counter = counter or _Counter()
    suffix = Path(filename).suffix.lower()
    stripped = content.lstrip()
    if suffix == ".csv":
        return parse_csv(content, filename, counter)
    if suffix in {".json", ".jsonl"} or stripped.startswith(("{", "[")):
        return parse_json(content, filename, counter)
    return parse_text(content, filename, counter)


def parse_sources(sources: list[tuple[str, str]]) -> tuple[list[MaintenanceRecord], list[QuarantineItem]]:
    counter = _Counter()
    records: list[MaintenanceRecord] = []
    quarantine: list[QuarantineItem] = []
    for filename, content in sorted(sources, key=lambda s: s[0]):
        recs, bad = parse_source(filename, content, counter)
        records.extend(recs)
        quarantine.extend(bad)
    return records, quarantine


def load_directory(path: str | Path) -> list[tuple[str, str]]:
    root = Path(path)
    if root.is_file():
        return [(root.name, root.read_text(encoding="utf-8"))]
    files = sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in {".txt", ".log", ".csv", ".json", ".jsonl", ".md"})
    return [(p.name, p.read_text(encoding="utf-8")) for p in files]
