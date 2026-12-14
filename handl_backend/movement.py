"""Movement screen: itemized process streams across Handl OS.

Transparency replaces prompts. Every stream the product runs (triage, stale chase,
sequences, drafts, approval queue, agent jobs, gated sends, intake) is rendered as
compact items with stage, authority_state, and honest reversibility.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from digest import build_digest

# Stream keys, in screen order. needs_you is a lane that aggregates the only
# prompt surface; the rest visibly move without asking.
STREAM_TRIAGE = "triage"
STREAM_STALE = "stale_chase"
STREAM_SEQUENCES = "sequences"
STREAM_DRAFTS = "drafts"
STREAM_PROPOSAL = "proposal_followup"
STREAM_APPROVAL = "approval_queue"
STREAM_AGENT_JOBS = "agent_jobs"
STREAM_SENDS = "sends"
STREAM_INTAKE = "intake"

STREAM_ORDER = (
    STREAM_TRIAGE,
    STREAM_STALE,
    STREAM_SEQUENCES,
    STREAM_DRAFTS,
    STREAM_PROPOSAL,
    STREAM_APPROVAL,
    STREAM_AGENT_JOBS,
    STREAM_SENDS,
    STREAM_INTAKE,
)

STREAM_LABELS = {
    STREAM_TRIAGE: "Triage",
    STREAM_STALE: "Stale chase",
    STREAM_SEQUENCES: "Sequences",
    STREAM_DRAFTS: "Drafts",
    STREAM_PROPOSAL: "Proposal follow-up",
    STREAM_APPROVAL: "Approval queue",
    STREAM_AGENT_JOBS: "Agent jobs",
    STREAM_SENDS: "Sends (gated)",
    STREAM_INTAKE: "Intake",
}

AUTH_AUTO = "auto"
AUTH_NEEDS_YOU = "needs-you"
AUTH_GATED = "gated"
# A human one-push approve+send — honest, distinct from policy auto-send.
AUTH_HUMAN = "human_approved"

REV_BEFORE = "before_provider_handoff"
REV_HANDED = "handed_off"
REV_NA = "not_applicable"


def reversibility(status: str) -> Dict[str, Any]:
    """Honest reversibility: reversible before provider handoff, not after."""
    st = (status or "").upper()
    if st == "SENT":
        return {"reversible": False, "reversibility": REV_HANDED}
    return {"reversible": True, "reversibility": REV_BEFORE}


def authority_state_for_queue(status: str, send_authority_enabled: bool = False) -> str:
    """Map queue status to the movement authority_state."""
    st = (status or "").upper()
    if st == "PENDING_APPROVAL":
        return AUTH_NEEDS_YOU
    if st == "REJECTED":
        return AUTH_GATED
    if st == "APPROVED":
        # Ready for the human one-push send. Policy auto-send stays OFF unless
        # send authority is enabled — the item needs a human, it is not blocked.
        return AUTH_AUTO if send_authority_enabled else AUTH_NEEDS_YOU
    if st == "SENT":
        return AUTH_AUTO
    return AUTH_GATED


def send_authority_map(authority_rows: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
    """item_id -> authority_state from send audit records (newest record wins).

    The itemized stream must render the real state of the send — human_approved
    for a one-push, not a generic auto.
    """
    states: Dict[str, str] = {}
    for r in authority_rows or []:
        action = r.get("action") or ""
        if action not in ("send_handed_off", "send_handoff_started"):
            continue
        item_id = (r.get("after") or {}).get("item_id") or (r.get("before") or {}).get("item_id") or ""
        if item_id and item_id not in states:
            states[item_id] = r.get("authority_state") or AUTH_AUTO
    return states


def _item(
    *,
    item_id: str,
    stream: str,
    title: str,
    subtitle: str = "",
    agent_id: str = "",
    process: str = "",
    stage: str = "",
    authority_state: str = AUTH_GATED,
    reversible: bool = True,
    reversibility_flag: str = REV_BEFORE,
    recommended_action: str = "",
    recommended_action_id: str = "",
    ts: str = "",
    opportunity_id: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": item_id,
        "stream": stream,
        "stream_label": STREAM_LABELS.get(stream, stream),
        "title": title,
        "subtitle": subtitle,
        "agent_id": agent_id,
        "process": process,
        "stage": stage,
        "authority_state": authority_state,
        "reversible": bool(reversible),
        "reversibility": reversibility_flag,
        "recommended_action": recommended_action,
        "recommended_action_id": recommended_action_id,
        "ts": ts or "",
        "opportunity_id": opportunity_id or "",
    }
    if extra:
        out.update(extra)
    return out


def _queue_items_as_movement(
    items: List[Dict[str, Any]],
    *,
    stream: str,
    send_authority_enabled: bool = False,
    default_agent: str = "closer",
    default_process: str = "draft_autopilot",
    send_states: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for it in items or []:
        status = (it.get("status") or "").upper()
        rev = reversibility(status)
        state = authority_state_for_queue(status, send_authority_enabled)
        if status == "SENT" and send_states:
            # Real authority_state from the send/audit record (human_approved
            # for a one-push) — never a generic auto claim.
            state = send_states.get(str(it.get("id") or "")) or state
        task = it.get("task_type") or "draft"
        opp = it.get("opportunity_id") or ""
        if status == "PENDING_APPROVAL":
            stage = "awaiting_approval"
            rec = f"Approve {task.replace('_', ' ')} for {opp or 'deal'}"
            rec_id = f"approve:{it.get('id', '')}"
        elif status == "APPROVED":
            stage = "approved_ready"
            rec = "One-push send when you are ready (policy auto-send OFF)"
            rec_id = f"send:{it.get('id', '')}"
        elif status == "SENT":
            stage = "handed_off"
            rec = ""
            rec_id = ""
        else:
            stage = (status or "draft").lower()
            rec = ""
            rec_id = ""
        out.append(_item(
            item_id=f"queue:{it.get('id', '')}",
            stream=stream,
            title=f"{task.replace('_', ' ')} · {opp or 'deal'}",
            subtitle=(it.get("to_email") or it.get("owner_email") or ""),
            agent_id=default_agent,
            process=default_process,
            stage=stage,
            authority_state=state,
            reversible=rev["reversible"],
            reversibility_flag=rev["reversibility"],
            recommended_action=rec,
            recommended_action_id=rec_id,
            ts=it.get("created_at") or "",
            opportunity_id=opp,
            extra={"queue_item_id": it.get("id", ""), "task_type": task, "status": status,
                   "draft_preview": (it.get("draft_text") or "")[:160]},
        ))
    return out


def _proposal_screen(record: Dict[str, Any]) -> Dict[str, Any]:
    """The one screen: recipients, subject, body, attachment, flags."""
    att = record.get("attachment") or None
    if isinstance(att, dict):
        att = {k: v for k, v in att.items() if k != "data_b64"}
    return {
        "id": record.get("id") or "",
        "customer_name": record.get("customer_name") or "",
        "opportunity_id": record.get("opportunity_id") or "",
        "task_type": record.get("task_type") or "proposal_followup",
        "status": record.get("status") or "",
        "recipients": list(record.get("recipients") or []),
        "to": list(record.get("to") or []),
        "send_mode": record.get("send_mode") or "one",
        "subject": record.get("subject") or "",
        "body": record.get("body") or "",
        "attachment": att,
        "flags": dict(record.get("flags") or {}),
        "approved": bool(record.get("approved_fingerprint")),
        "missing_facts": list(record.get("missing_facts") or []),
        "gap": bool(record.get("gap")),
    }


def _proposal_items_as_movement(
    records: List[Dict[str, Any]],
    *,
    send_states: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Proposal follow-up drafts: needs-you cards with the review screen inline."""
    out: List[Dict[str, Any]] = []
    for rec in records or []:
        status = (rec.get("status") or "").upper()
        name = rec.get("customer_name") or rec.get("opportunity_id") or "customer"
        facts = rec.get("facts") or {}
        payment = (facts.get("monthly_payment") or "").strip()
        size = (facts.get("system_size") or "").strip()
        gap = bool(rec.get("gap") or rec.get("missing_facts"))
        if gap:
            title = f"Proposal follow-up needs quote facts for {name}"
            missing = rec.get("missing_facts") or []
            subtitle = "missing: " + ", ".join(str(m).replace("_", " ") for m in missing) if missing else "quote facts missing"
            rec_action = "Add missing quote facts"
            rec_id = f"pf_gap:{rec.get('id', '')}"
            state = AUTH_NEEDS_YOU
            stage = "needs_you_gap"
        elif status in ("PENDING_APPROVAL", "APPROVED", "NEEDS_YOU"):
            title = f"Proposal follow-up ready for {name}"
            bits = []
            if payment:
                bits.append(f"${payment}/mo")
            if size:
                bits.append(size)
            subtitle = " · ".join(bits) or "review the email"
            rec_action = "Review email"
            rec_id = f"pf_review:{rec.get('id', '')}"
            state = AUTH_NEEDS_YOU
            stage = "awaiting_approval" if status != "APPROVED" else "approved_ready"
        elif status == "SENT":
            title = f"Proposal follow-up sent to {name}"
            subtitle = ", ".join(rec.get("to") or []) or "sent"
            rec_action = ""
            rec_id = ""
            # Real authority_state from the send/audit record (human_approved
            # for the one-push) — never a generic auto claim.
            state = (send_states or {}).get(str(rec.get("id") or "")) or AUTH_HUMAN
            stage = "handed_off"
        else:
            title = f"Proposal nudge draft for {name}"
            subtitle = "chained draft — draft only"
            rec_action = "Review nudge draft"
            rec_id = f"pf_review:{rec.get('id', '')}"
            state = AUTH_GATED
            stage = "draft"
        rev = reversibility(status if status != "DRAFT" else "PENDING_APPROVAL")
        if status == "DRAFT":
            rev = {"reversible": True, "reversibility": REV_BEFORE}
        out.append(_item(
            item_id=f"pf:{rec.get('id', '')}",
            stream=STREAM_PROPOSAL,
            title=title,
            subtitle=subtitle,
            agent_id="closer",
            process="proposal_followup",
            stage=stage,
            authority_state=state,
            reversible=rev["reversible"],
            reversibility_flag=rev["reversibility"],
            recommended_action=rec_action,
            recommended_action_id=rec_id,
            ts=rec.get("created_at") or "",
            opportunity_id=rec.get("opportunity_id") or "",
            extra={
                "queue_item_id": rec.get("id") or "",
                "task_type": rec.get("task_type") or "proposal_followup",
                "status": status,
                "draft_preview": (rec.get("body") or "")[:160],
                "proposal_screen": _proposal_screen(rec),
            },
        ))
    return out


def build_movement(
    *,
    queue_items: Optional[List[Dict[str, Any]]] = None,
    deals: Optional[List[Dict[str, Any]]] = None,
    enrollments: Optional[List[Dict[str, Any]]] = None,
    sequence_steps: Optional[List[Dict[str, Any]]] = None,
    agent_actions: Optional[List[Dict[str, Any]]] = None,
    agent_list: Optional[List[Dict[str, Any]]] = None,
    authority_rows: Optional[List[Dict[str, Any]]] = None,
    leads: Optional[List[Dict[str, Any]]] = None,
    stale_report: Optional[Dict[str, Any]] = None,
    proposal_followups: Optional[List[Dict[str, Any]]] = None,
    send_authority_enabled: bool = False,
    exception_only: bool = False,
    vetoes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Assemble every process stream into one Movement payload.

    Data sources are whatever the runtime already holds: approval queue, triage
    deals, sequence enrollments, agent jobs, authority audit, intake leads, and
    the latest stale report. No prompts — only visible movement + one needs-you lane.

    exception_only=True makes the digest the primary needs-you surface (prompt
    wall collapses to counts + top items). Individual items stay in needs_you
    and in their streams. Auto/policy work is unchanged and keeps running.
    """
    items: List[Dict[str, Any]] = []

    # Real authority_state of each send, from the send/audit record.
    send_states = send_authority_map(authority_rows)

    # --- Approval queue (drafts awaiting sign-off / approved / sent) ---
    q_items = list(queue_items or [])
    pending = [i for i in q_items if (i.get("status") or "").upper() == "PENDING_APPROVAL"]
    approved = [i for i in q_items if (i.get("status") or "").upper() == "APPROVED"]
    sent = [i for i in q_items if (i.get("status") or "").upper() == "SENT"]
    items.extend(_queue_items_as_movement(pending, stream=STREAM_APPROVAL, send_authority_enabled=send_authority_enabled, send_states=send_states))
    items.extend(_queue_items_as_movement(approved, stream=STREAM_DRAFTS, send_authority_enabled=send_authority_enabled, send_states=send_states))
    items.extend(_queue_items_as_movement(sent, stream=STREAM_SENDS, send_authority_enabled=send_authority_enabled, send_states=send_states))

    # --- Proposal follow-up (draft-only emails awaiting their one-push) ---
    items.extend(_proposal_items_as_movement(proposal_followups or [], send_states=send_states))

    # --- Triage / deal health ---
    for d in deals or []:
        reasons = d.get("reasons") or []
        cues = d.get("cues") or []
        if not reasons and not d.get("is_cold_or_stalled") and not d.get("is_second_chance"):
            continue
        na = d.get("next_action") or {}
        band = d.get("health_band") or ""
        rec = na.get("action") or "Review deal"
        items.append(_item(
            item_id=f"triage:{d.get('opportunity_id', '')}",
            stream=STREAM_TRIAGE,
            title=f"{d.get('name') or d.get('opportunity_id') or 'Deal'}",
            subtitle=" · ".join(reasons[:2]) or (band or "deal health"),
            agent_id=na.get("agent") or "hygiene",
            process="deal_health",
            stage=(band or "flagged"),
            authority_state=AUTH_NEEDS_YOU if reasons or d.get("is_second_chance") else AUTH_AUTO,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action=rec,
            recommended_action_id=f"triage:{d.get('opportunity_id', '')}",
            ts="",
            opportunity_id=str(d.get("opportunity_id") or ""),
            extra={"health_band": band, "health_score": d.get("health_score"),
                   "reasons": reasons, "cues": cues,
                   "is_second_chance": bool(d.get("is_second_chance"))},
        ))

    # --- Stale chase ---
    report = stale_report or {}
    stale_rows = list(report.get("rows") or report.get("stale") or [])
    blank_rows = list(report.get("blank_activity") or [])
    for row in stale_rows[:40]:
        oid = row.get("opportunity_id") or ""
        auto_enrolled = bool(row.get("auto_enrolled"))
        items.append(_item(
            item_id=f"stale:{oid}",
            stream=STREAM_STALE,
            title=f"{row.get('contact_name') or row.get('name') or oid}",
            subtitle=(row.get("stage") or "stale") + (" · auto-enrolled" if auto_enrolled else ""),
            agent_id="closer",
            process="stale_pipeline",
            stage="auto_enrolled" if auto_enrolled else "flagged_stale",
            authority_state=AUTH_AUTO if auto_enrolled else AUTH_NEEDS_YOU,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="Advance re-engagement sequence" if auto_enrolled else "Draft the next touch for this stale deal",
            recommended_action_id=f"stale_draft:{oid}",
            ts=row.get("last_activity") or "",
            opportunity_id=oid,
            extra={"owner": row.get("owner") or "", "days_stale": row.get("days_stale") or row.get("days") or "",
                   "auto_enrolled": auto_enrolled},
        ))
    for row in blank_rows[:20]:
        oid = row.get("opportunity_id") or ""
        auto_enrolled = bool(row.get("auto_enrolled"))
        items.append(_item(
            item_id=f"stale_blank:{oid}",
            stream=STREAM_STALE,
            title=f"{row.get('contact_name') or row.get('name') or oid}",
            subtitle="no activity recorded" + (" · auto-enrolled" if auto_enrolled else ""),
            agent_id="hygiene",
            process="stale_pipeline",
            stage="auto_enrolled_blank" if auto_enrolled else "blank_activity",
            authority_state=AUTH_AUTO,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="Advance re-engagement sequence" if auto_enrolled else "Chase for a first activity note",
            recommended_action_id=f"stale_draft:{oid}",
            ts="",
            opportunity_id=oid,
            extra={"auto_enrolled": auto_enrolled},
        ))

    # --- Sequences ---
    enr_by_id = {}
    for en in enrollments or []:
        eid = en.get("enrollment_id") or en.get("id") or ""
        if eid:
            enr_by_id[eid] = en
    for en in enrollments or []:
        eid = en.get("enrollment_id") or en.get("id") or ""
        items.append(_item(
            item_id=f"seq:{eid}",
            stream=STREAM_SEQUENCES,
            title=f"{en.get('sequence_name') or en.get('sequence_id') or 'Sequence'} · {en.get('opportunity_id') or ''}",
            subtitle=en.get("contact_email") or "",
            agent_id="closer",
            process="sequence_engine",
            stage=(en.get("status") or "enrolled"),
            authority_state=AUTH_AUTO if (en.get("status") or "") in ("active", "enrolled", "running") else AUTH_NEEDS_YOU,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="Advance due sequence steps",
            recommended_action_id=f"seq_advance:{eid}",
            ts=en.get("enrolled_at") or en.get("created_at") or "",
            opportunity_id=en.get("opportunity_id") or "",
            extra={"current_step": en.get("current_step") or en.get("step_index") or 0},
        ))
    for st in sequence_steps or []:
        if (st.get("status") or "").upper() not in ("DUE", "PENDING", "READY", "SCHEDULED"):
            continue
        sid = st.get("step_id") or st.get("id") or ""
        enr = enr_by_id.get(st.get("enrollment_id") or "") or {}
        step_opp = st.get("opportunity_id") or enr.get("opportunity_id") or ""
        is_due = (st.get("status") or "").upper() in ("DUE", "PENDING", "READY")
        items.append(_item(
            item_id=f"step:{sid}",
            stream=STREAM_SEQUENCES,
            title=f"Step {st.get('step_index', '')} · {step_opp}",
            subtitle=st.get("task_type") or "sequence step",
            agent_id="closer",
            process="sequence_engine",
            stage="due" if is_due else "scheduled",
            authority_state=AUTH_NEEDS_YOU if is_due else AUTH_AUTO,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="Draft this due step" if is_due else "",
            recommended_action_id=f"step_draft:{sid}" if is_due else "",
            ts=st.get("due_at") or "",
            opportunity_id=step_opp,
        ))

    # --- Agent jobs ---
    for a in agent_actions or []:
        items.append(_item(
            item_id=f"agent:{a.get('id') or a.get('action', '')}:{a.get('timestamp') or a.get('ts') or ''}",
            stream=STREAM_AGENT_JOBS,
            title=str(a.get("action") or "agent job").replace("_", " "),
            subtitle=a.get("detail") or "",
            agent_id=a.get("agent_id") or "agent",
            process="agent_registry",
            stage="recorded",
            authority_state=AUTH_AUTO,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="",
            recommended_action_id="",
            ts=a.get("timestamp") or a.get("ts") or "",
            opportunity_id=a.get("detail") if str(a.get("detail") or "").startswith(("OPP", "LEAD")) else "",
        ))
    for ag in agent_list or []:
        paused = bool(ag.get("paused"))
        dry = bool(ag.get("dry_run"))
        items.append(_item(
            item_id=f"agent_state:{ag.get('id') or ag.get('agent_id') or ''}",
            stream=STREAM_AGENT_JOBS,
            title=f"{ag.get('id') or ag.get('agent_id') or 'agent'} · {ag.get('status') or ( 'simulate' if dry else 'live')}",
            subtitle="paused" if paused else ("simulate mode" if dry else "live mode"),
            agent_id=ag.get("id") or ag.get("agent_id") or "",
            process="agent_registry",
            stage="paused" if paused else ("simulate" if dry else "live"),
            authority_state=AUTH_GATED if paused else (AUTH_AUTO if not dry else AUTH_AUTO),
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="Resume agent" if paused else "",
            recommended_action_id=f"agent_resume:{ag.get('id') or ''}" if paused else "",
            ts=ag.get("updated_at") or ag.get("last_run_at") or "",
        ))

    # --- Authority audit (gated sends + policy movement) ---
    for r in authority_rows or []:
        action = r.get("action") or ""
        if action in ("send_handed_off", "send_handoff_started", "send_blocked", "send_provider_failed", "note_send_blocked"):
            stream = STREAM_SENDS
        else:
            stream = STREAM_AGENT_JOBS
        state = r.get("authority_state") or AUTH_GATED
        items.append(_item(
            item_id=f"auth:{r.get('audit_id') or action}",
            stream=stream,
            title=str(action).replace("_", " "),
            subtitle=r.get("detail") or r.get("policy_clause") or "",
            agent_id=r.get("agent_id") or "system",
            process="authority",
            stage=(r.get("reversibility") or "policy"),
            authority_state=state,
            reversible=bool(r.get("reversible", True)),
            reversibility_flag=r.get("reversibility") or REV_BEFORE,
            recommended_action="",
            recommended_action_id="",
            ts=r.get("ts") or "",
            opportunity_id=(r.get("after") or {}).get("item_id") or (r.get("before") or {}).get("item_id") or "",
        ))

    # --- Intake ---
    for lead in leads or []:
        lid = lead.get("opportunity_id") or lead.get("id") or ""
        items.append(_item(
            item_id=f"intake:{lid}",
            stream=STREAM_INTAKE,
            title=lead.get("name") or lid,
            subtitle=lead.get("source") or "intake",
            agent_id="intake",
            process="intake_agent",
            stage=(lead.get("stage") or "Lead"),
            authority_state=AUTH_NEEDS_YOU if (lead.get("stage") or "Lead") in ("Lead", "lead", "") else AUTH_AUTO,
            reversible=True,
            reversibility_flag=REV_NA,
            recommended_action="Reach out to new lead",
            recommended_action_id=f"intake_touch:{lid}",
            ts=lead.get("created_at") or "",
            opportunity_id=lid,
        ))

    # Needs-you lane is the only prompt surface.
    needs_you = [i for i in items if i.get("authority_state") == AUTH_NEEDS_YOU]
    moving = [i for i in items if i.get("authority_state") != AUTH_NEEDS_YOU]

    streams: List[Dict[str, Any]] = []
    for key in STREAM_ORDER:
        rows = [i for i in items if i.get("stream") == key]
        if not rows:
            continue
        streams.append({
            "key": key,
            "label": STREAM_LABELS.get(key, key),
            "count": len(rows),
            "items": rows[:30],
        })

    digest = build_digest(
        {"needs_you": needs_you, "items": items, "streams": streams},
        vetoes=vetoes,
        exception_only=exception_only,
    )
    # Prompt surface: digest rows when exception-only, otherwise the full wall.
    # Both lists stay available so individual items remain reachable.
    needs_you_prompt = list(digest.get("items") or []) if exception_only else list(needs_you)

    return {
        "items": items,
        "needs_you": needs_you,
        "needs_you_prompt": needs_you_prompt,
        "moving": moving,
        "streams": streams,
        "exception_only": bool(exception_only),
        "digest": digest,
        "summary": {
            "total": len(items),
            "needs_you": len(needs_you),
            "needs_you_prompt": len(needs_you_prompt),
            "moving": len(moving),
            "exception_only": bool(exception_only),
            "digest_totals": dict(digest.get("totals") or {}),
            "streams": {key: sum(1 for i in items if i.get("stream") == key) for key in STREAM_ORDER},
            "send_authority_enabled": bool(send_authority_enabled),
            "send_authority_note": (
                "ON — templates-only policy auto-send"
                if send_authority_enabled
                else "OFF — policy auto-send disabled; human one-push approve+send available"
            ),
        },
    }
