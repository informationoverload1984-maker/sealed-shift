"""Deterministic conflict detection and safety-first reconciliation.

The rules here never clear an asset. They only decide whether a draft work order
is ready for human review or must sit behind a safety hold.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime

from sealed_shift.models import Citation, Conflict, MaintenanceRecord, SafetyVerdict

VIBRATION_TOLERANCE_MM_S = 1.0
PRESSURE_TOLERANCE_BAR = 0.5
TEMPERATURE_TOLERANCE_C = 5.0

HIGH_VIBRATION_MM_S = 7.1  # ISO 10816 zone C/D boundary for medium machines, used as a conservative flag

SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    text = value.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def reference_date(records: list[MaintenanceRecord], as_of: str | None = None) -> date:
    """Use an explicit as-of date, else the latest timestamp in the batch, else today."""
    explicit = _parse_date(as_of)
    if explicit:
        return explicit
    dates = [d for d in (_parse_date(r.timestamp) for r in records) if d]
    return max(dates) if dates else date.today()


def _cite(records: list[MaintenanceRecord]) -> list[Citation]:
    seen: set[tuple[str, int]] = set()
    out: list[Citation] = []
    for r in records:
        key = (r.source_file, r.source_line)
        if key not in seen:
            seen.add(key)
            out.append(r.citation())
    return out


class _Conflicts:
    def __init__(self) -> None:
        self.items: list[Conflict] = []

    def add(self, asset_id: str, kind: str, severity: str, summary: str, evidence: list[MaintenanceRecord]) -> None:
        self.items.append(
            Conflict(
                conflict_id=f"C-{len(self.items) + 1:04d}",
                asset_id=asset_id,
                kind=kind,
                severity=severity,  # type: ignore[arg-type]
                summary=summary,
                citations=_cite(evidence),
            )
        )


def _reading_conflicts(asset: str, records: list[MaintenanceRecord], out: _Conflicts) -> None:
    metrics = [
        ("vibration_mm_s", "vibration", "mm/s", VIBRATION_TOLERANCE_MM_S),
        ("pressure_bar", "pressure", "bar", PRESSURE_TOLERANCE_BAR),
        ("temperature_c", "temperature", "C", TEMPERATURE_TOLERANCE_C),
    ]
    for field, label, unit, tol in metrics:
        present = [r for r in records if getattr(r, field) is not None]
        if len(present) < 2:
            continue
        values = [getattr(r, field) for r in present]
        spread = max(values) - min(values)
        if spread > tol:
            lo = min(present, key=lambda r: getattr(r, field))
            hi = max(present, key=lambda r: getattr(r, field))
            severity = "high"
            out.add(
                asset,
                f"{label}_mismatch",
                severity,
                f"{label.capitalize()} readings disagree by {spread:.2f} {unit}: "
                f"{getattr(lo, field)} {unit} ({lo.citation().label()}) vs "
                f"{getattr(hi, field)} {unit} ({hi.citation().label()}).",
                [lo, hi],
            )


def _state_conflicts(asset: str, records: list[MaintenanceRecord], out: _Conflicts) -> None:
    by_valve: dict[str, list[MaintenanceRecord]] = defaultdict(list)
    for r in records:
        if r.valve_state:
            by_valve[r.valve_id or "unspecified valve"].append(r)
    for valve, group in sorted(by_valve.items()):
        states = {r.valve_state for r in group}
        if len(states) > 1:
            critical = "locked_out" in states and "open" in states
            detail = "; ".join(f"{r.valve_state} ({r.citation().label()})" for r in group)
            out.add(
                asset,
                "valve_state_conflict",
                "critical" if critical else "high",
                f"Valve {valve} is reported in conflicting states: {detail}.",
                group,
            )
    stated = [r for r in records if r.valve_state]
    if any(not r.valve_id for r in stated):
        groups = {r.valve_id or "" for r in stated}
        states = {r.valve_state for r in stated}
        if len(groups) > 1 and len(states) > 1:
            critical = "locked_out" in states and "open" in states
            detail = "; ".join(
                f"{r.valve_id or 'no valve id'} {r.valve_state} ({r.citation().label()})" for r in stated
            )
            out.add(
                asset,
                "asset_valve_state_conflict",
                "critical" if critical else "high",
                f"Valve states on this asset disagree and at least one record gives no valve id, "
                f"so they cannot be matched to separate valves: {detail}.",
                stated,
            )
    loto = [r for r in records if r.loto_state]
    if len({r.loto_state for r in loto}) > 1:
        detail = "; ".join(f"LOTO {r.loto_state} ({r.citation().label()})" for r in loto)
        out.add(asset, "loto_state_conflict", "critical", f"Lockout-tagout state is disputed: {detail}.", loto)


def _note_conflicts(asset: str, records: list[MaintenanceRecord], out: _Conflicts) -> None:
    ready = [r for r in records if r.claimed_status == "ready_for_restart"]
    if not ready:
        return
    blocking = [
        r
        for r in records
        if r.claimed_status in {"do_not_restart", "isolated"}
        or r.valve_state == "locked_out"
        or r.loto_state == "applied"
        or (r.vibration_mm_s is not None and r.vibration_mm_s >= HIGH_VIBRATION_MM_S)
    ]
    if blocking:
        out.add(
            asset,
            "shift_note_conflict",
            "critical",
            "One record says the asset is ready for restart, but other records show it isolated, locked out or faulty.",
            ready + blocking,
        )


def _compliance(asset: str, records: list[MaintenanceRecord], as_of: date, out: _Conflicts) -> list[str]:
    reasons: list[str] = []
    cals = [r for r in records if r.calibration_expires]
    if not cals:
        out.add(asset, "missing_calibration", "medium", "No calibration certificate is present for this asset.", records[:1])
        reasons.append("missing calibration")
    else:
        bad = [r for r in cals if _parse_date(r.calibration_expires) is None]
        if bad:
            vals = ", ".join(sorted({repr(r.calibration_expires) for r in bad}))
            out.add(
                asset,
                "unparseable_calibration_date",
                "high",
                f"Field calibration_expires holds a date that cannot be parsed: {vals}. Treated as unsafe.",
                bad,
            )
        expired = [r for r in cals if (d := _parse_date(r.calibration_expires)) is not None and d < as_of]
        if expired:
            dates = ", ".join(sorted({r.calibration_expires or "" for r in expired}))
            out.add(asset, "expired_calibration", "high", f"Calibration certificate expired on {dates} (as of {as_of}).", expired)
    insps = [r for r in records if r.inspection_due]
    if not insps:
        out.add(asset, "missing_inspection", "medium", "No safety inspection record is present for this asset.", records[:1])
        reasons.append("no inspection record")
    else:
        bad = [r for r in insps if _parse_date(r.inspection_due) is None]
        if bad:
            vals = ", ".join(sorted({repr(r.inspection_due) for r in bad}))
            out.add(
                asset,
                "unparseable_inspection_date",
                "high",
                f"Field inspection_due holds a date that cannot be parsed: {vals}. Treated as unsafe.",
                bad,
            )
        overdue = [r for r in insps if (d := _parse_date(r.inspection_due)) is not None and d < as_of]
        if overdue:
            dates = ", ".join(sorted({r.inspection_due or "" for r in overdue}))
            out.add(asset, "overdue_inspection", "high", f"Safety inspection was due on {dates} and is overdue (as of {as_of}).", overdue)
    high_vib = [r for r in records if r.vibration_mm_s is not None and r.vibration_mm_s >= HIGH_VIBRATION_MM_S]
    if high_vib:
        worst = max(high_vib, key=lambda r: r.vibration_mm_s or 0)
        out.add(
            asset,
            "high_vibration",
            "high",
            f"Vibration of {worst.vibration_mm_s} mm/s is at or above the {HIGH_VIBRATION_MM_S} mm/s alarm level.",
            [worst],
        )
    return reasons


def _insufficient(records: list[MaintenanceRecord]) -> bool:
    fields = ("valve_state", "loto_state", "pressure_bar", "temperature_c", "vibration_mm_s", "claimed_status", "note")
    return not any(getattr(r, f) not in (None, "") for r in records for f in fields)


def reconcile(
    records: list[MaintenanceRecord], as_of: str | None = None
) -> tuple[list[Conflict], list[SafetyVerdict]]:
    ref = reference_date(records, as_of)
    by_asset: dict[str, list[MaintenanceRecord]] = defaultdict(list)
    for r in records:
        by_asset[r.asset_id].append(r)

    all_conflicts = _Conflicts()
    verdicts: list[SafetyVerdict] = []
    for asset in sorted(by_asset):
        group = by_asset[asset]
        start = len(all_conflicts.items)
        _reading_conflicts(asset, group, all_conflicts)
        _state_conflicts(asset, group, all_conflicts)
        _note_conflicts(asset, group, all_conflicts)
        reasons = _compliance(asset, group, ref, all_conflicts)
        found = all_conflicts.items[start:]

        sources = {r.source_file for r in group}
        if _insufficient(group):
            disposition = "insufficient_evidence"
            reasons.append("no usable readings, states or notes")
        elif found:
            disposition = "conflict"
        else:
            disposition = "ready_for_review"
        if len(sources) < 2 and disposition == "ready_for_review":
            disposition = "insufficient_evidence"
            reasons.append("only one source covers this asset")

        worst = max((SEVERITY_RANK[c.severity] for c in found), default=-1)
        tier = ["low", "medium", "high", "critical"][worst] if worst >= 0 else "low"
        if disposition == "insufficient_evidence" and SEVERITY_RANK[tier] < SEVERITY_RANK["medium"]:
            tier = "medium"
        hold = disposition != "ready_for_review" or worst >= SEVERITY_RANK["medium"]
        reasons.extend(c.summary for c in found)
        verdicts.append(
            SafetyVerdict(
                asset_id=asset,
                disposition=disposition,  # type: ignore[arg-type]
                risk_tier=tier,  # type: ignore[arg-type]
                safety_hold=hold,
                auto_cleared=False,
                reasons=reasons,
            )
        )
    return all_conflicts.items, verdicts


def proposed_action(verdict: SafetyVerdict) -> str:
    if verdict.safety_hold:
        return (
            "Do not restart. Keep the asset isolated, verify valve and lockout-tagout state in person, "
            "and resolve every cited conflict before any work is authorised."
        )
    return "Review the cited evidence on site and confirm the asset state before authorising any work."
