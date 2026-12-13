"""Deterministic pipeline triage engine for Salesforce CSV exports."""

import csv
import io
from typing import Any, Dict, List, Optional


def _get_col(row: Dict[str, str], *names: str) -> str:
    lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for n in names:
        if n.lower() in lowered and lowered[n.lower()]:
            return lowered[n.lower()]
    return ""


def deal_health(days_in_stage: int, track_c: str, open_cases: int, prev_score: Optional[int] = None) -> Dict[str, Any]:
    """HubSpot-style 0-100 health with explainable factors and a simple trend.

    Stall + missing docs + open cases drive risk. Returns a dict:
    {score, band, factors: [{label, delta, detail}], trend: up|down|flat|new}
    """
    score = 100
    factors: List[Dict[str, Any]] = []

    stall_penalty = min(int(days_in_stage or 0) * 2, 50)
    if stall_penalty:
        score -= stall_penalty
        factors.append({
            "label": "Time in stage",
            "delta": -stall_penalty,
            "detail": f"{int(days_in_stage or 0)} days in stage (−2/day, cap −50)",
        })

    if track_c:
        score -= 20
        factors.append({
            "label": "Missing docs",
            "delta": -20,
            "detail": f"Track C: {track_c}",
        })

    open_cases = int(open_cases or 0)
    case_penalty = min(open_cases * 15, 30)
    if case_penalty:
        score -= case_penalty
        factors.append({
            "label": "Open cases",
            "delta": -case_penalty,
            "detail": f"{open_cases} open case(s) (−15 each, cap −30)",
        })

    score = max(0, min(100, score))
    if score >= 70:
        band = "healthy"
    elif score >= 40:
        band = "at_risk"
    else:
        band = "critical"

    if not factors:
        factors.append({
            "label": "On track",
            "delta": 0,
            "detail": "No stall, missing-docs, or open-case risk detected",
        })

    if prev_score is None:
        trend = "new"
    elif score > int(prev_score):
        trend = "up"
    elif score < int(prev_score):
        trend = "down"
    else:
        trend = "flat"

    return {
        "score": score,
        "band": band,
        "factors": factors,
        "trend": trend,
    }


def deal_cues(days_in_stage: int, track_c: str, open_cases: int, stage: str = "") -> List[Dict[str, str]]:
    """Visual heat cues for pipeline cards: stalled / going cold / cooling / missing docs / open cases."""
    days = int(days_in_stage or 0)
    cues: List[Dict[str, str]] = []
    stage_n = (stage or "").strip()
    if stage_n == "Stage 4" and days > 14:
        cues.append({"code": "stalled", "label": "Stalled", "detail": f"Stage 4 for {days}d (>14d)"})
    elif days >= 21:
        cues.append({"code": "cold", "label": "Going cold", "detail": f"No stage change in {days}d"})
    elif days >= 14:
        cues.append({"code": "cooling", "label": "Cooling", "detail": f"{days}d in stage"})
    if track_c:
        cues.append({"code": "missing_docs", "label": "Missing docs", "detail": str(track_c)})
    cases = int(open_cases or 0)
    if cases > 0:
        cues.append({"code": "open_cases", "label": "Open cases", "detail": f"{cases} open"})
    return cues


def next_action_for(reasons: List[str], cues: List[Dict[str, str]], name: str = "") -> Dict[str, str]:
    """Suggested next move for a deal, grounded in its flags."""
    joined = " | ".join(reasons or []).lower()
    cue_codes = {c.get("code") for c in (cues or [])}
    if "track c" in joined or "missing_docs" in cue_codes:
        action = "Request missing documents"
        agent = "closer"
    elif "stalled" in joined or "stalled" in cue_codes:
        action = "Send Stage-4 follow-up"
        agent = "closer"
    elif "open cases" in joined or "open_cases" in cue_codes:
        action = "Resolve or update open cases"
        agent = "hygiene"
    elif "cold" in cue_codes or "cooling" in cue_codes:
        action = "Re-engage with a check-in"
        agent = "closer"
    else:
        action = "Review deal and confirm next step"
        agent = "hygiene"
    return {"action": action, "agent": agent, "why": " | ".join(reasons or []) or "Pipeline hygiene"}


def _parse_opportunity(row: Dict[str, str]) -> Dict[str, Any]:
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

    health = deal_health(days_in_stage, track_c, open_cases)
    cues = deal_cues(days_in_stage, track_c, open_cases, stage)
    action = next_action_for(reasons, cues, name)

    return {
        "opportunity_id": opp_id,
        "name": name,
        "stage": stage,
        "days_in_stage": days_in_stage,
        "email": email,
        "track_c": track_c,
        "open_cases": open_cases,
        "reasons": reasons,
        "health_score": health["score"],
        "health_band": health["band"],
        "health_factors": health["factors"],
        "health_trend": health["trend"],
        "cues": cues,
        "next_action": action,
        "is_cold_or_stalled": any(c["code"] in ("stalled", "cold", "cooling") for c in cues),
    }


def triage_pipeline_csv(csv_text: str, prev_scores: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """Parse a Salesforce Opportunity CSV and return a 'Do First' brief plus cold/stalled cues."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    do_first: List[Dict[str, Any]] = []
    cold_stalled: List[Dict[str, Any]] = []
    next_actions: List[Dict[str, Any]] = []
    total_rows = 0
    prev_scores = prev_scores or {}

    for row in reader:
        total_rows += 1
        deal = _parse_opportunity(row)
        if deal["opportunity_id"] in prev_scores:
            health = deal_health(
                deal["days_in_stage"],
                deal["track_c"],
                deal["open_cases"],
                prev_score=prev_scores[deal["opportunity_id"]],
            )
            deal["health_score"] = health["score"]
            deal["health_band"] = health["band"]
            deal["health_factors"] = health["factors"]
            deal["health_trend"] = health["trend"]

        if deal["reasons"]:
            do_first.append(deal)
        if deal["is_cold_or_stalled"]:
            cold_stalled.append({
                "opportunity_id": deal["opportunity_id"],
                "name": deal["name"],
                "stage": deal["stage"],
                "days_in_stage": deal["days_in_stage"],
                "cues": deal["cues"],
                "health_score": deal["health_score"],
                "health_band": deal["health_band"],
                "next_action": deal["next_action"],
            })
        if deal["reasons"] or deal["is_cold_or_stalled"]:
            next_actions.append({
                "opportunity_id": deal["opportunity_id"],
                "name": deal["name"],
                "action": deal["next_action"]["action"],
                "agent": deal["next_action"]["agent"],
                "why": deal["next_action"]["why"],
            })

    return {
        "total_opportunities": total_rows,
        "do_first_count": len(do_first),
        "do_first": do_first,
        "cold_stalled": cold_stalled,
        "next_actions": next_actions[:8],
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


# ---------------------------------------------------------------------------
# Phase C — Second Chance Leads + deterministic deal brief ("Prep me")
# ---------------------------------------------------------------------------

SECOND_CHANCE_DAYS = 14
WON_STAGES = ("won", "closed won", "closed-won")


def is_won_stage(stage: str) -> bool:
    return (stage or "").strip().lower() in WON_STAGES


def second_chance_flag(deal: Dict[str, Any], idle_days: int = SECOND_CHANCE_DAYS) -> Optional[Dict[str, Any]]:
    """ServiceTitan-style Second Chance: dormant N+ days, or an unbooked intake lead.

    Deterministic: no activity proxy is days_in_stage; unbooked means an intake/form
    lead still sitting on stage Lead (or blank). Won/lost deals are never second-chance.
    Returns None when the deal does not qualify.
    """
    if not deal:
        return None
    stage = (deal.get("stage") or "").strip()
    if is_won_stage(stage) or stage.lower() in ("lost", "closed lost", "dead"):
        return None
    days = int(deal.get("days_in_stage") or 0)
    source = (deal.get("source") or "").strip().lower()
    stage_l = stage.strip().lower()
    unbooked_intake = source in ("intake", "form", "intake form") and stage_l in ("lead", "new", "")
    dormant = days >= int(idle_days or SECOND_CHANCE_DAYS) and not is_won_stage(stage)
    if not (unbooked_intake or dormant):
        return None
    if unbooked_intake and dormant:
        reason = f"Unbooked intake lead idle {days}d"
    elif unbooked_intake:
        reason = "Unbooked intake lead"
    else:
        reason = f"No activity for {days}d"
    return {
        "opportunity_id": deal.get("opportunity_id", ""),
        "name": deal.get("name", ""),
        "stage": stage,
        "days_in_stage": days,
        "source": deal.get("source", ""),
        "reason": reason,
        "action": "Re-engage with a second-chance cadence",
        "agent": "closer",
    }


def deal_brief(
    deal: Dict[str, Any],
    queue_items: Optional[List[Dict[str, Any]]] = None,
    delivery: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic pre-call brief ("Prep me"): health factors, next action, open items.

    Built only from known deal facts + linked queue/delivery state — no model calls.
    """
    deal = deal or {}
    reasons = list(deal.get("reasons") or [])
    cues = list(deal.get("cues") or [])
    health = {
        "score": deal.get("health_score", 0),
        "band": deal.get("health_band", "healthy"),
        "trend": deal.get("health_trend", "new"),
        "factors": list(deal.get("health_factors") or []),
    }
    next_action = dict(deal.get("next_action") or next_action_for(reasons, cues, deal.get("name", "")))

    open_items: List[Dict[str, str]] = []
    for reason in reasons:
        open_items.append({"kind": "reason", "label": reason, "detail": "Flagged by triage"})
    track_c = (deal.get("track_c") or "").strip()
    if track_c:
        open_items.append({"kind": "missing_docs", "label": "Missing documents", "detail": track_c})
    open_cases = int(deal.get("open_cases") or 0)
    if open_cases:
        open_items.append({"kind": "open_cases", "label": f"{open_cases} open case(s)", "detail": "Resolve or update"})
    for item in (queue_items or []):
        if (item.get("status") or "") in ("PENDING_APPROVAL", "SENT"):
            open_items.append({
                "kind": "queue",
                "label": f"{item.get('task_type', 'draft')} ({item.get('status', '')})",
                "detail": (item.get("draft_text") or "")[:120],
            })
    if delivery and delivery.get("steps"):
        for step in delivery["steps"]:
            if not step.get("done"):
                open_items.append({
                    "kind": "delivery",
                    "label": f"Delivery: {step.get('label', step.get('code', ''))}",
                    "detail": "Not complete",
                })

    sc = second_chance_flag(deal)
    delivery_label = ""
    if delivery:
        delivery_label = (delivery.get("label") or "").strip()
        if not delivery_label and delivery.get("steps"):
            done_n = sum(1 for s in delivery["steps"] if s.get("done"))
            total_n = len(delivery["steps"])
            delivery_label = f"Delivery: {done_n}/{total_n} complete"
    summary_bits = [
        f"{deal.get('name') or 'Deal'} is in {deal.get('stage') or 'unknown stage'} for {int(deal.get('days_in_stage') or 0)}d",
        f"health {health['score']} ({health['band']})",
    ]
    if next_action.get("action"):
        summary_bits.append(f"next: {next_action['action']}")
    if sc:
        summary_bits.append(f"second chance — {sc['reason']}")

    return {
        "opportunity_id": deal.get("opportunity_id", ""),
        "name": deal.get("name", ""),
        "stage": deal.get("stage", ""),
        "days_in_stage": int(deal.get("days_in_stage") or 0),
        "health": health,
        "next_action": next_action,
        "open_items": open_items,
        "second_chance": sc,
        "delivery": delivery_label,
        "summary": " · ".join(summary_bits),
        "deterministic": True,
    }
