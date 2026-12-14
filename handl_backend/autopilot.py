"""Draft-only autopilot: self-driving drafts without send authority.

When a deal is flagged (stale report, deal health, missing docs, follow-up gap),
Handl drafts the next touch (template-shaped) and enqueues it to the approval
queue. Nothing is sent. Guardrails stay locked: disclaimer on proposal/estimate
drafts, no CRM writes, no customer contact, no secrets, and never the
REDACTED_CLIENT.net domain.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# Hard denylist: never address or reference this domain.
FORBIDDEN_DOMAIN = "REDACTED_CLIENT.net"
FORBIDDEN_SUBSTRINGS = (
    FORBIDDEN_DOMAIN,
    "REDACTED_CLIENT.com",
    "REDACTED_CLIENT",
)

# Proposal/estimate drafts must carry the site-survey disclaimer (locked).
PROPOSAL_TASK_TYPES = frozenset({
    "proposal_recap",
    "proposal",
    "estimate",
    "estimate_followup",
    "quote_recap",
    "proposal_followup",
    "proposal_nudge",
})

# Known gap types already produced by triage / deal health.
GAP_TRACK_C = "track_c_bill"
GAP_STALLED = "stage4_followup"
GAP_OPEN_CASES = "case_followup"
GAP_FOLLOWUP = "followup_touch"
GAP_STALE = "stale_pipeline_followup"
GAP_SECOND_CHANCE = "second_chance_reengage"
GAP_PROPOSAL_FOLLOWUP = "proposal_followup"

DISCLAIMER_MARKERS = (
    "subject to site survey",
    "sujetos a inspección del sitio",
)


def guardrail_violations(draft_text: str, task_type: str = "") -> List[str]:
    """Return human-readable guardrail violations for a draft. Empty list = ok."""
    text = (draft_text or "")
    lowered = text.lower()
    violations: List[str] = []
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in lowered:
            violations.append(f"forbidden_domain:{bad}")
    # Secrets: refuse obvious key-shaped tokens in drafts.
    for needle in ("api_key", "secret_key", "private key", "aws_secret", "bearer "):
        if needle in lowered:
            violations.append(f"secret_like_content:{needle.strip()}")
    tt = (task_type or "").lower()
    if tt in PROPOSAL_TASK_TYPES:
        if not any(marker in lowered for marker in DISCLAIMER_MARKERS):
            violations.append("missing_disclaimer")
    return violations


def assert_guardrails(draft_text: str, task_type: str = "") -> str:
    """Raise ValueError when a draft breaks draft-only guardrails. Returns text."""
    violations = guardrail_violations(draft_text, task_type)
    if violations:
        raise ValueError("GUARDRAIL_BLOCK: " + ", ".join(violations))
    return draft_text


def task_type_for_reasons(reasons: Sequence[str], cues: Optional[Sequence[Dict[str, Any]]] = None) -> str:
    """Map triage/deal-health gap flags to the template-shaped next-touch type."""
    joined = " | ".join(reasons or []).lower()
    cue_codes = {c.get("code") for c in (cues or [])}
    if "unsold proposal" in joined or "proposal follow" in joined or "proposal_unsold" in cue_codes:
        return GAP_PROPOSAL_FOLLOWUP
    if "track c" in joined or "missing_docs" in cue_codes or "missing" in joined:
        return GAP_TRACK_C
    if "stalled" in joined or "stalled" in cue_codes:
        return GAP_STALLED
    if "open cases" in joined or "open_cases" in cue_codes:
        return GAP_OPEN_CASES
    if "second chance" in joined or "unbooked" in joined or "dormant" in joined:
        return GAP_SECOND_CHANCE
    return GAP_FOLLOWUP


def task_type_for_stale_row(row: Dict[str, Any]) -> str:
    """Stale-chase rows always draft the next touch (template-shaped)."""
    return GAP_STALE


def one_line_recommendation(action: str, opportunity_id: str = "") -> str:
    """Short recommended next action the user can one-push approve or edit."""
    a = (action or "").strip()
    if not a:
        return "Review this item"
    if opportunity_id and opportunity_id not in a:
        return f"{a} · {opportunity_id}"
    return a


def _deal_name(deal: Dict[str, Any]) -> str:
    return (deal.get("name") or deal.get("customer_name") or deal.get("contact_name") or "there").strip() or "there"


def auto_draft_for_deal(
    deal: Dict[str, Any],
    generate_draft: Callable[..., str],
    *,
    language: str = "en",
    reason_hint: str = "",
) -> Tuple[str, str, str]:
    """Build (task_type, draft_text, opportunity_id) for a flagged deal. No send."""
    opp = str(deal.get("opportunity_id") or "").strip()
    name = _deal_name(deal)
    reasons = list(deal.get("reasons") or [])
    if reason_hint:
        reasons = reasons + [reason_hint]
    task_type = deal.get("autopilot_task_type") or task_type_for_reasons(reasons, deal.get("cues") or [])
    draft = generate_draft(task_type, {"customer_name": name}, language)
    assert_guardrails(draft, task_type)
    return task_type, draft, opp


def auto_draft_stale_row(
    row: Dict[str, Any],
    generate_draft: Callable[..., str],
    *,
    language: str = "en",
) -> Tuple[str, str, str]:
    """Build the next-touch draft for one stale-report row. No send."""
    opp = str(row.get("opportunity_id") or "").strip()
    name = (row.get("contact_name") or row.get("name") or "there").strip() or "there"
    task_type = task_type_for_stale_row(row)
    # Template-shaped next touch (follow-up voice); queue type is the stale chase.
    draft = generate_draft(GAP_FOLLOWUP, {"customer_name": name}, language)
    assert_guardrails(draft, GAP_FOLLOWUP)
    return task_type, draft, opp


def enroll_deals_draft_only(
    *,
    tenant_id: str,
    deals: Iterable[Dict[str, Any]],
    generate_draft: Callable[..., str],
    enqueue: Callable[..., Any],
    language: str = "en",
    sandbox: bool = False,
    source: str = "autopilot",
) -> List[Dict[str, Any]]:
    """Auto-enroll flagged deals as PENDING_APPROVAL drafts. Never sends.

    enqueue(tenant, opp_id, task_type, draft, to_email=..., sandbox=..., owner_email=...)
    must be the existing draft path (approval queue).
    """
    results: List[Dict[str, Any]] = []
    for deal in deals or []:
        opp = str(deal.get("opportunity_id") or "").strip()
        if not opp:
            continue
        try:
            task_type, draft, _ = auto_draft_for_deal(deal, generate_draft, language=language)
        except ValueError:
            # Guardrail blocked this draft — skip, never enqueue a bad draft.
            results.append({
                "opportunity_id": opp,
                "enqueued": False,
                "error": "guardrail_blocked",
                "source": source,
            })
            continue
        item = enqueue(
            tenant_id,
            opp,
            task_type,
            draft,
            to_email=deal.get("email") or deal.get("contact_email") or "",
            sandbox=sandbox,
            owner_email=deal.get("owner_email") or "",
        )
        results.append({
            "opportunity_id": opp,
            "queue_item_id": getattr(item, "id", "") or (item.get("id") if isinstance(item, dict) else ""),
            "task_type": task_type,
            "status": getattr(item, "status", "") or (item.get("status") if isinstance(item, dict) else ""),
            "enqueued": True,
            "sent": 0,
            "draft_only": True,
            "source": source,
        })
    return results


def enroll_stale_report_draft_only(
    *,
    tenant_id: str,
    report: Optional[Dict[str, Any]],
    generate_draft: Callable[..., str],
    enqueue: Callable[..., Any],
    language: str = "en",
    sandbox: bool = False,
    include_blank_activity: bool = True,
) -> List[Dict[str, Any]]:
    """When a stale report flags deals, auto-draft the next touch into the queue."""
    report = report or {}
    rows: List[Dict[str, Any]] = []
    for key in ("rows", "stale", "stale_rows"):
        chunk = report.get(key) or []
        if isinstance(chunk, list):
            rows.extend(chunk)
    blank = report.get("blank_activity") or []
    if include_blank_activity and isinstance(blank, list):
        rows.extend(blank)
    deals = []
    for row in rows:
        oid = str(row.get("opportunity_id") or "").strip()
        if not oid:
            continue
        deals.append({
            "opportunity_id": oid,
            "name": row.get("contact_name") or row.get("name") or "",
            "email": row.get("contact_email") or "",
            "owner_email": row.get("owner_email") or "",
            "reasons": ["stale pipeline"],
            "autopilot_task_type": GAP_STALE,
        })
    return enroll_deals_draft_only(
        tenant_id=tenant_id,
        deals=deals,
        generate_draft=generate_draft,
        enqueue=enqueue,
        language=language,
        sandbox=sandbox,
        source="stale_pipeline",
    )


# ---- continuous inflow: chain the next recommended touch after approve ----

CHAIN_TEMPLATES = {
    # After a first touch, the next recommended action by task type.
    GAP_FOLLOWUP: "followup_touch",
    GAP_STALE: "followup_touch",
    GAP_TRACK_C: "followup_touch",
    GAP_STALLED: "stage4_followup",
    GAP_OPEN_CASES: "followup_touch",
    GAP_SECOND_CHANCE: "followup_touch",
    "proposal": "followup_touch",
    "proposal_recap": "followup_touch",
    "proposal_followup": "proposal_nudge",
    "proposal_nudge": "followup_touch",
    "estimate": "estimate_followup",
    "estimate_followup": "followup_touch",
    "sms_touch": "followup_touch",
}


def next_chain_task_type(current_task_type: str) -> str:
    """Recommended next touch type after the current one is approved/sent."""
    tt = (current_task_type or "").strip()
    return CHAIN_TEMPLATES.get(tt, GAP_FOLLOWUP)


def chain_next_after_approve(
    *,
    tenant_id: str,
    queue_item: Any,
    generate_draft: Callable[..., str],
    enqueue: Callable[..., Any],
    language: str = "en",
    sandbox: bool = False,
) -> Optional[Dict[str, Any]]:
    """After a human approves/sends, enqueue the next recommended draft.

    The stream never idles: a sent or approved touch produces the next
    PENDING_APPROVAL draft (never auto-sent). Returns the chain result or None
    when the queue already has that next touch pending.
    """
    if queue_item is None:
        return None
    opp = str(getattr(queue_item, "opportunity_id", "") or "").strip()
    if not opp and isinstance(queue_item, dict):
        opp = str(queue_item.get("opportunity_id") or "").strip()
    if not opp:
        return None
    current_tt = ""
    name = ""
    to_email = ""
    owner_email = ""
    if isinstance(queue_item, dict):
        current_tt = queue_item.get("task_type") or ""
        to_email = queue_item.get("to_email") or ""
        owner_email = queue_item.get("owner_email") or ""
    else:
        current_tt = getattr(queue_item, "task_type", "") or ""
        to_email = getattr(queue_item, "to_email", "") or ""
        owner_email = getattr(queue_item, "owner_email", "") or ""
    next_tt = next_chain_task_type(current_tt)
    # Do not chain a duplicate of the same pending type for this opp.
    try:
        existing = enqueue.__self__.list_items(tenant_id) if hasattr(enqueue, "__self__") else []
    except Exception:
        existing = []
    for row in existing or []:
        rid = (row.get("id") if isinstance(row, dict) else "") or ""
        rtt = (row.get("task_type") if isinstance(row, dict) else "") or ""
        ropp = (row.get("opportunity_id") if isinstance(row, dict) else "") or ""
        rst = ((row.get("status") if isinstance(row, dict) else "") or "").upper()
        if ropp == opp and rtt == next_tt and rst == "PENDING_APPROVAL":
            return {
                "opportunity_id": opp,
                "task_type": next_tt,
                "enqueued": False,
                "reason": "already_pending",
                "draft_only": True,
            }
    try:
        draft = generate_draft(next_tt, {"customer_name": name or "there"}, language)
        assert_guardrails(draft, next_tt)
    except ValueError:
        return {
            "opportunity_id": opp,
            "task_type": next_tt,
            "enqueued": False,
            "error": "guardrail_blocked",
            "draft_only": True,
        }
    item = enqueue(
        tenant_id,
        opp,
        next_tt,
        draft,
        to_email=to_email,
        sandbox=sandbox,
        owner_email=owner_email,
    )
    item_id = getattr(item, "id", "") or (item.get("id") if isinstance(item, dict) else "")
    return {
        "opportunity_id": opp,
        "task_type": next_tt,
        "queue_item_id": item_id,
        "enqueued": True,
        "draft_only": True,
        "sent": 0,
    }
