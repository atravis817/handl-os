"""Deterministic pipeline triage engine for Salesforce CSV exports."""

import csv
import io
from typing import Any, Dict, List


def triage_pipeline_csv(csv_text: str) -> Dict[str, Any]:
    """Parse a Salesforce Opportunity CSV and return a 'Do First' brief."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    do_first: List[Dict[str, Any]] = []
    total_rows = 0

    for row in reader:
        total_rows += 1
        opp_id = row.get("Opportunity ID", "").strip()
        name = row.get("Opportunity Name", "").strip()
        stage = row.get("Stage", "").strip()
        days_in_stage = int(row.get("Days in Stage", "0") or 0)
        track_c = row.get("Track C", "").strip()
        open_cases = int(row.get("Open Cases", "0") or 0)

        reasons: List[str] = []
        if stage == "Stage 4" and days_in_stage > 14:
            reasons.append(f"Stage 4 stalled ({days_in_stage}d > 14d)")
        if track_c:
            reasons.append(f"Track C: {track_c}")
        if open_cases > 0:
            reasons.append(f"Open Cases: {open_cases}")

        if reasons:
            do_first.append({
                "opportunity_id": opp_id,
                "name": name,
                "stage": stage,
                "reasons": reasons,
            })

    return {
        "total_opportunities": total_rows,
        "do_first_count": len(do_first),
        "do_first": do_first,
    }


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
