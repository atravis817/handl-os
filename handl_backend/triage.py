"""Deterministic pipeline triage engine for Salesforce CSV exports."""

import csv
import io
from typing import Any, Dict, List


def _get_col(row: Dict[str, str], *names: str) -> str:
    lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for n in names:
        if n.lower() in lowered and lowered[n.lower()]:
            return lowered[n.lower()]
    return ""


def triage_pipeline_csv(csv_text: str) -> Dict[str, Any]:
    """Parse a Salesforce Opportunity CSV and return a 'Do First' brief."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    do_first: List[Dict[str, Any]] = []
    total_rows = 0

    for row in reader:
        total_rows += 1
        opp_id = _get_col(row, "Opportunity ID", "Opportunity_ID", "ID")
        name = _get_col(row, "Opportunity Name", "Name", "Customer")
        stage = _get_col(row, "Stage", "Stage Name")
        days_raw = _get_col(row, "Days in Stage", "Days_in_Stage", "Days") or "0"
        days_in_stage = int(days_raw) if days_raw.isdigit() else 0
        email = _get_col(row, "Email", "Customer Email", "Contact Email", "Email Address")
        track_c = _get_col(row, "Track C", "Missing Docs", "Missing Documents")
        cases_raw = _get_col(row, "Open Cases", "Cases") or "0"
        open_cases = int(cases_raw) if cases_raw.isdigit() else 0

        reasons: List[str] = []
        if stage == "Stage 4" and days_in_stage > 14:
            reasons.append(f"Stage 4 stalled ({days_in_stage}d > 14d)")
        if track_c:
            reasons.append(f"Track C: {track_c}")
        if open_cases > 0:
            reasons.append(f"Open Cases: {open_cases}")

        if reasons:
            health_score, health_band = deal_health(days_in_stage, track_c, open_cases)
            do_first.append({
                "opportunity_id": opp_id,
                "name": name,
                "stage": stage,
                "reasons": reasons,
                "health_score": health_score,
                "health_band": health_band,
                "email": email,
            })

    return {
        "total_opportunities": total_rows,
        "do_first_count": len(do_first),
        "do_first": do_first,
    }


def deal_health(days_in_stage: int, track_c: str, open_cases: int):
    """HubSpot-style 0-100 health: stall + missing docs + open cases drive risk."""
    score = 100
    score -= min(days_in_stage * 2, 50)
    if track_c:
        score -= 20
    score -= min(open_cases * 15, 30)
    score = max(0, min(100, score))
    if score >= 70:
        band = "healthy"
    elif score >= 40:
        band = "at_risk"
    else:
        band = "critical"
    return score, band


def mine_opportunities(csv_text: str, min_days: int = 14, target_stages: List[str] = None) -> Dict[str, Any]:
    """Mine dormant/old leads matching user-defined parameters for re-engagement."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    mined: List[Dict[str, Any]] = []
    allowed = set(target_stages) if target_stages else set()
    for row in reader:
        opp_id = row.get("Opportunity ID", "").strip()
        name = row.get("Opportunity Name", "").strip()
        stage = row.get("Stage", "").strip()
        days = int(row.get("Days in Stage", "0") or 0)
        if days >= min_days and (not allowed or "Any" in allowed or stage in allowed):
            mined.append({
                "opportunity_id": opp_id,
                "name": name,
                "stage": stage,
                "days_in_stage": days,
            })
    return {"mined_count": len(mined), "mined": mined}
