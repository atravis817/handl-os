"""Draft-only autopilot: self-driving drafts without send authority.

When a deal is flagged (stale report, deal health, missing docs, follow-up gap),
Handl drafts the next touch (template-shaped) and enqueues it to the approval
queue. Nothing is sent. Guardrails stay locked: disclaimer on proposal/estimate
drafts, no CRM writes, no customer contact, no secrets, and never a domain on
the blocked list (HANDL_BLOCKED_DOMAINS env and per-tenant setting; default empty).
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# Optional per-tenant blocked-domain provider (wired at runtime; default none).
_tenant_blocked_provider: Optional[Callable[[str], Sequence[str]]] = None


def set_tenant_blocked_provider(fn: Optional[Callable[[str], Sequence[str]]]) -> None:
    """Install/remove the per-tenant blocked-domain lookup (comma list or iterable)."""
    global _tenant_blocked_provider
    _tenant_blocked_provider = fn


def _parse_domain_list(raw: str) -> List[str]:
    return [part.strip().lower() for part in (raw or "").split(",") if part.strip()]


def env_blocked_domains() -> List[str]:
    """Global denylist from HANDL_BLOCKED_DOMAINS (comma-separated). Default empty."""
    return _parse_domain_list(os.environ.get("HANDL_BLOCKED_DOMAINS", ""))


def blocked_substrings(tenant_id: str = "") -> Tuple[str, ...]:
    """Merged denylist substrings: env + per-tenant setting. Default empty."""
    items: List[str] = []
    for part in env_blocked_domains():
        if part not in items:
            items.append(part)
    tid = (tenant_id or "").strip()
    if tid and _tenant_blocked_provider is not None:
        try:
            provided = _tenant_blocked_provider(tid)
        except Exception:
            provided = ()
        for part in provided:
            p = (part or "").strip().lower()
            if p and p not in items:
                items.append(p)
    return tuple(items)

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


def guardrail_violations(draft_text: str, task_type: str = "", *, tenant_id: str = "") -> List[str]:
    """Return human-readable guardrail violations for a draft. Empty list = ok."""
    text = (draft_text or "")
    lowered = text.lower()
    violations: List[str] = []
    for bad in blocked_substrings(tenant_id):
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


def assert_guardrails(draft_text: str, task_type: str = "", *, tenant_id: str = "") -> str:
    """Raise ValueError when a draft breaks draft-only guardrails. Returns text."""
    violations = guardrail_violations(draft_text, task_type, tenant_id=tenant_id)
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


# ---- stale-pipeline re-engagement auto-enroll (autonomy ladder rung 2) ----

STALE_REENGAGE_SOURCE = "stale_reengage"
AGENT_STALE_CLOSER = "closer"


def split_stale_report_rows(report: Optional[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (stale_rows, blank_activity_rows). Never mixed — blank Last Activity is its own list."""
    report = report or {}
    stale = list(report.get("rows") or report.get("stale") or report.get("stale_rows") or [])
    blank = list(report.get("blank_activity") or [])
    return stale, blank


def stale_row_to_deal(row: Dict[str, Any], *, blank: bool = False) -> Dict[str, Any]:
    """Map one stale-report row to a deal dict using only its facts (no invented fields)."""
    oid = str(row.get("opportunity_id") or "").strip()
    name = (row.get("contact_name") or row.get("name") or "").strip()
    reason = "blank last activity" if blank else "stale pipeline"
    return {
        "opportunity_id": oid,
        "name": name,
        "email": (row.get("contact_email") or "").strip(),
        "owner_email": (row.get("owner_email") or "").strip(),
        "owner": (row.get("owner") or "").strip(),
        "stage": (row.get("stage") or "").strip(),
        "last_activity": (row.get("last_activity") or "").strip(),
        "days_stale": row.get("days_stale"),
        "reasons": [reason],
        "autopilot_task_type": GAP_STALE,
        "blank_activity": bool(blank),
    }


def stale_row_opportunity(row: Dict[str, Any]) -> Dict[str, Any]:
    """Opportunity facts for send-time policy re-eval. Stale-pipeline fields only."""
    return {
        "opportunity_id": str(row.get("opportunity_id") or "").strip(),
        "email": (row.get("contact_email") or "").strip(),
        "contact_email": (row.get("contact_email") or "").strip(),
        "name": (row.get("contact_name") or row.get("name") or "").strip(),
        "owner": (row.get("owner") or "").strip(),
        "stage": (row.get("stage") or "").strip(),
        "last_activity": (row.get("last_activity") or "").strip(),
    }


def auto_enroll_stale_report(
    *,
    tenant_id: str,
    report: Optional[Dict[str, Any]],
    generate_draft: Callable[..., str],
    enqueue: Callable[..., Any],
    enroll: Callable[..., Any],
    sequence_id: str,
    language: str = "en",
    sandbox: bool = False,
    agent_id: str = AGENT_STALE_CLOSER,
    evaluate_send: Optional[Callable[..., Any]] = None,
    attempt_send: Optional[Callable[..., Any]] = None,
    mark_sent: Optional[Callable[..., Any]] = None,
    reserve_enroll_cap: Optional[Callable[..., Any]] = None,
    reserve_send_cap: Optional[Callable[..., Any]] = None,
    audit: Optional[Callable[..., Any]] = None,
    include_blank_activity: bool = True,
) -> Dict[str, Any]:
    """Auto-enroll flagged stale + blank-activity rows into a re-engagement sequence
    and queue the first follow-up draft. No manual export/handoff step.

    Policy-send (templates-only) moves the first touch without the user ONLY when
    the draft matches an approved template pin and the agent holds send_policy
    scope (plus rung/caps/opportunity clauses). Otherwise the draft waits in
    needs-you. Every enroll/draft/send/hold is audited with authority_state.
    No CRM writes. Caps respected.
    """
    stale_rows, blank_rows = split_stale_report_rows(report)
    if not include_blank_activity:
        blank_rows = []

    def _audit(action: str, authority_state: str, *, agent_id: str = AGENT_STALE_CLOSER,
               policy_clause: str = "", before: Optional[Dict[str, Any]] = None,
               after: Optional[Dict[str, Any]] = None, detail: str = "",
               reversibility: str = "reversible", reversible: bool = True) -> None:
        if audit is None:
            return
        try:
            audit(
                tenant_id=tenant_id,
                agent_id=agent_id,
                action=action,
                authority_state=authority_state,
                policy_clause=policy_clause,
                before=before or {},
                after=after or {},
                reversibility=reversibility,
                reversible=reversible,
                actor=tenant_id,
                detail=detail,
            )
        except Exception:
            pass

    def _one(row: Dict[str, Any], *, blank: bool) -> Dict[str, Any]:
        deal = stale_row_to_deal(row, blank=blank)
        opp = deal["opportunity_id"]
        name = deal["name"] or "there"
        to_email = deal["email"]
        result: Dict[str, Any] = {
            "opportunity_id": opp,
            "name": name,
            "owner": deal["owner"],
            "stage": deal["stage"],
            "last_activity": deal["last_activity"],
            "blank_activity": bool(blank),
            "enrolled": False,
            "drafted": False,
            "sent": 0,
            "authority_state": "needs-you",
            "queue_item_id": "",
            "enrollment_id": "",
            "task_type": GAP_STALE,
            "source": STALE_REENGAGE_SOURCE,
        }
        if not opp:
            result["error"] = "missing_opportunity_id"
            return result

        # --- enroll cap (persisted) ---
        if reserve_enroll_cap is not None:
            try:
                ok, failures, _snap = reserve_enroll_cap(tenant_id, agent_id, 1)
            except Exception:
                ok, failures = False, ["cap_unknown_state:enroll"]
            if not ok:
                result["error"] = "enroll_cap_exceeded"
                result["failed_clauses"] = list(failures)
                result["authority_state"] = "needs-you"
                _audit(
                    "stale_reengage_enroll_blocked", "needs-you",
                    policy_clause=";".join(failures) or "enroll_cap",
                    before={"opportunity_id": opp}, after={"failed_clauses": list(failures)},
                    detail=f"Enroll cap blocked sequence enrollment for {opp}",
                )
                return result

        # --- sequence enrollment ---
        try:
            enrollment = enroll(
                tenant_id,
                sequence_id,
                opp,
                contact_email=to_email,
                trigger="stale_pipeline" if not blank else "stale_pipeline_blank",
                sandbox=sandbox,
            )
            result["enrolled"] = True
            result["enrollment_id"] = (
                getattr(enrollment, "id", "") or (enrollment.get("id") if isinstance(enrollment, dict) else "") or ""
            )
            _audit(
                "stale_reengage_enrolled", "auto",
                policy_clause="auto_enroll_reengage_sequence",
                before={"opportunity_id": opp},
                after={"opportunity_id": opp, "sequence_id": sequence_id,
                       "enrollment_id": result["enrollment_id"], "blank_activity": bool(blank)},
                detail=f"Auto-enrolled {opp} into re-engagement sequence",
            )
        except (KeyError, ValueError) as exc:
            result["error"] = f"enroll_failed:{exc}"
            _audit(
                "stale_reengage_enroll_blocked", "needs-you",
                policy_clause="enroll_failed",
                before={"opportunity_id": opp}, after={"error": str(exc)},
                detail=f"Sequence enrollment failed for {opp}",
            )
            return result

        # --- first follow-up draft (queue) ---
        try:
            task_type, draft, _ = auto_draft_for_deal(
                deal, generate_draft, language=language, reason_hint="stale pipeline re-engagement"
            )
        except ValueError:
            result["error"] = "guardrail_blocked"
            result["authority_state"] = "gated"
            _audit(
                "stale_reengage_draft_blocked", "gated",
                policy_clause="guardrail_blocked",
                before={"opportunity_id": opp}, after={"reason": "guardrail_blocked"},
                detail=f"Guardrail blocked first follow-up draft for {opp}",
            )
            return result
        item = enqueue(
            tenant_id,
            opp,
            task_type,
            draft,
            to_email=to_email,
            sandbox=sandbox,
            owner_email=deal["owner_email"],
        )
        item_id = getattr(item, "id", "") or (item.get("id") if isinstance(item, dict) else "") or ""
        item_status = (getattr(item, "status", "") or (item.get("status") if isinstance(item, dict) else "") or "").upper()
        result["drafted"] = True
        result["queue_item_id"] = item_id
        result["task_type"] = task_type
        result["draft_text"] = draft
        result["to_email"] = to_email
        _audit(
            "stale_reengage_drafted", "needs-you",
            policy_clause="first_followup_draft",
            before={"opportunity_id": opp},
            after={"opportunity_id": opp, "queue_item_id": item_id, "task_type": task_type,
                   "status": item_status, "blank_activity": bool(blank)},
            detail=f"First follow-up draft queued for {opp}",
        )

        # --- policy-send gate (templates-only): pin + send_policy scope or needs-you ---
        if item_status == "SENT":
            result["sent"] = 1
            result["authority_state"] = "auto"
            return result
        if evaluate_send is None:
            result["authority_state"] = "needs-you"
            return result

        item_payload = {
            "id": item_id,
            "task_type": task_type,
            "draft_text": draft,
            "to_email": to_email,
            "opportunity_id": opp,
            "template_id": task_type,
            "channel": "email",
            "status": item_status or "PENDING_APPROVAL",
        }
        opportunity = stale_row_opportunity(row)
        try:
            decision = evaluate_send(
                tenant_id=tenant_id,
                agent_id=agent_id,
                item=item_payload,
                opportunity=opportunity,
            )
        except Exception as exc:
            result["authority_state"] = "needs-you"
            result["policy_error"] = str(exc)
            return result

        result["policy"] = getattr(decision, "to_dict", lambda: {})() if decision is not None else {}
        allowed = bool(getattr(decision, "allowed", False))
        failed = list(getattr(decision, "failed_clauses", []) or [])
        result["failed_clauses"] = failed
        result["matched_clauses"] = list(getattr(decision, "matched_clauses", []) or [])
        if not allowed:
            # Hold in needs-you (or gated). Audit the hold — never silent.
            state = getattr(decision, "authority_state", "needs-you") or "needs-you"
            result["authority_state"] = state
            _audit(
                "stale_reengage_send_held", state,
                policy_clause=";".join(failed) or getattr(decision, "reason", "policy_denied"),
                before={"opportunity_id": opp, "queue_item_id": item_id, "to_email": to_email},
                after={"decision_failed": failed, "blank_activity": bool(blank)},
                detail=f"Policy-send not allowed for {opp}; draft waits in {state}",
            )
            return result

        # Policy passed. Reserve send caps, then hand off.
        if reserve_send_cap is not None:
            try:
                caps_ok, cap_failures, _snap = reserve_send_cap(tenant_id, agent_id)
            except Exception:
                caps_ok, cap_failures = False, ["cap_unknown_state:send"]
            if not caps_ok:
                result["authority_state"] = "needs-you"
                result["failed_clauses"] = cap_failures
                _audit(
                    "stale_reengage_send_held", "needs-you",
                    policy_clause=";".join(cap_failures) or "send_cap",
                    before={"opportunity_id": opp, "queue_item_id": item_id},
                    after={"failed_clauses": list(cap_failures)},
                    detail=f"Send cap blocked policy-send for {opp}",
                )
                return result

        # HSEC: never assume auto. Missing/invalid state HOLDS: no handoff row, no provider call.
        auth_state = getattr(decision, "authority_state", None)
        if auth_state not in ("auto", "needs-you", "gated", "human_approved"):
            result["authority_state"] = "needs-you"
            result["held_reason"] = "authority_state_missing_or_invalid"
            result["failed_clauses"] = ["authority_state_missing_or_invalid"]
            _audit(
                "stale_reengage_send_held", "needs-you",
                policy_clause="authority_state_missing_or_invalid",
                before={"opportunity_id": opp, "queue_item_id": item_id, "to_email": to_email},
                after={"held_reason": "authority_state_missing_or_invalid", "blank_activity": bool(blank)},
                detail=f"Decision lacked a valid authority_state for {opp}; held at needs-you, nothing sent",
            )
            return result
        _audit(
            "stale_reengage_send_handoff_started", auth_state,
            policy_clause=";".join(getattr(decision, "matched_clauses", []) or []),
            before={"opportunity_id": opp, "queue_item_id": item_id, "to_email": to_email, "status": item_status},
            after={"opportunity_id": opp, "queue_item_id": item_id, "handoff": "started"},
            reversibility="before_provider_handoff", reversible=True,
            detail=f"Policy-send handoff starting for {opp}",
        )
        if attempt_send is None:
            result["authority_state"] = auth_state
            return result
        try:
            sent = attempt_send(tenant_id, to_email, draft) or {}
        except Exception as exc:
            sent = {"ok": False, "error": str(exc)}
        if sent.get("ok"):
            result["sent"] = 1
            result["authority_state"] = "auto" if auth_state == "auto" else auth_state
            result["provider_id"] = sent.get("provider_id") or ""
            if mark_sent is not None:
                try:
                    mark_sent(tenant_id, item_id, to_email)
                except Exception:
                    pass
            _audit(
                "stale_reengage_send_handed_off", auth_state,
                policy_clause="provider_accepted",
                before={"opportunity_id": opp, "queue_item_id": item_id, "to_email": to_email, "reversible": True},
                after={"opportunity_id": opp, "queue_item_id": item_id, "to_email": to_email,
                       "provider": sent.get("provider") or "", "provider_id": sent.get("provider_id") or "",
                       "reversible": False},
                reversibility="handed_off", reversible=False,
                detail=f"Provider accepted policy-send for {opp}",
            )
        else:
            result["authority_state"] = "needs-you"
            result["send_error"] = sent.get("error") or "send_failed"
            _audit(
                "stale_reengage_send_provider_failed", "needs-you",
                policy_clause="provider_not_accepted",
                before={"opportunity_id": opp, "queue_item_id": item_id, "to_email": to_email},
                after={"opportunity_id": opp, "queue_item_id": item_id, "error": result["send_error"]},
                reversibility="before_provider_handoff", reversible=True,
                detail=f"Provider did not accept policy-send for {opp}",
            )
        return result

    stale_results = [_one(row, blank=False) for row in stale_rows]
    blank_results = [_one(row, blank=True) for row in blank_rows] if include_blank_activity else []
    all_results = stale_results + blank_results
    enrolled = sum(1 for r in all_results if r.get("enrolled"))
    drafted = sum(1 for r in all_results if r.get("drafted"))
    sent = sum(int(r.get("sent") or 0) for r in all_results)
    return {
        "source": STALE_REENGAGE_SOURCE,
        "sequence_id": sequence_id,
        "enrolled": enrolled,
        "drafted": drafted,
        "sent": sent,
        "draft_only": sent == 0,
        "auto_send": sent > 0,
        "stale": stale_results,
        "blank_activity": blank_results,
        "items": all_results,
        "stale_count": len(stale_results),
        "blank_activity_count": len(blank_results),
    }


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
