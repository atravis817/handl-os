"""Outbound SMS: drafts + human one-push approve → send (mock provider).

Policy auto-send is NOT here (SEND_AUTHORITY_ENABLED stays False). The only
send path is an explicit human action: approve if needed, then hand off to the
provider. Rate-limited and audited. Honest reversibility: reversible=true only
before provider handoff.

Phone cleanup mirrors the stale-pipeline rules: digits only in E.164-ish form,
reject empty/short, never the forbidden domain.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from autopilot import FORBIDDEN_SUBSTRINGS, assert_guardrails

# Conservative SMS body limits (segments awareness is out of scope).
SMS_MAX_CHARS = 480

PHONE_CLEAN_RE = re.compile(r"[^\d+]")


def clean_phone(raw: str) -> str:
    """Normalize a phone to a dialable-ish form. Empty string when unusable."""
    text = (raw or "").strip()
    if not text:
        return ""
    # Keep a single leading +, strip other punctuation.
    if text.startswith("+"):
        digits = "+" + PHONE_CLEAN_RE.sub("", text[1:])
    else:
        digits = PHONE_CLEAN_RE.sub("", text)
    # 10-digit US → +1; 11-digit starting with 1 → +1…
    if len(digits) == 10 and digits.isdigit():
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1") and digits.isdigit():
        return "+" + digits
    if digits.startswith("+") and len(digits) >= 11:
        return digits
    return ""


def valid_sms_body(body: str) -> Tuple[bool, List[str]]:
    text = (body or "").strip()
    problems: List[str] = []
    if not text:
        problems.append("empty_body")
    if len(text) > SMS_MAX_CHARS:
        problems.append("body_too_long")
    lowered = text.lower()
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in lowered:
            problems.append(f"forbidden_domain:{bad}")
    return (not problems), problems


class MockSmsProvider:
    """Deterministic mock SMS provider for tests and local demos.

    Real providers plug in behind send(). Never called unless a human approved.
    """

    name = "mock_sms"

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.fail_next = False

    def send(self, to_phone: str, body: str, *, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        phone = clean_phone(to_phone)
        if not phone:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "invalid_phone"}
        ok, problems = valid_sms_body(body)
        if not ok:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": problems[0]}
        if self.fail_next:
            self.fail_next = False
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "mock_provider_down"}
        digest = hashlib.sha256(f"{phone}:{body}:{time.time()}".encode("utf-8")).hexdigest()[:16]
        provider_id = f"sms_{digest}"
        record = {
            "provider_id": provider_id,
            "to_phone": phone,
            "body_len": len(body),
            "metadata": dict(metadata or {}),
            "ts": time.time(),
        }
        self.sent.append(record)
        return {"ok": True, "provider": self.name, "provider_id": provider_id, "error": "", "to_phone": phone}


# Process-wide mock so tests can inspect sends. Replace with a real client in prod.
MOCK_SMS = MockSmsProvider()


def sms_rate_limit_key(tenant_id: str) -> str:
    return f"sms_send:{(tenant_id or '').strip().lower()}"


class HumanSendError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> Dict[str, Any]:
        out = {"error": self.code, "message": self.message}
        out.update(self.extra)
        return out


def one_push_approve_send_sms(
    *,
    tenant_id: str,
    queue: Any,
    authority: Any,
    item_id: str,
    actor: str,
    to_phone: str = "",
    channel: str = "sms",
    provider: Optional[MockSmsProvider] = None,
    agent_id: str = "closer",
    rate_allow: Optional[Any] = None,
    chain_next: Optional[Any] = None,
) -> Dict[str, Any]:
    """Human one-push: approve the draft (if needed) then send via SMS mock.

    This is NOT policy auto-send. A human must invoke it. SEND_AUTHORITY_ENABLED
    stays False; this path is the explicit human outbound the product allows.

    Order of operations:
      1. Load + validate body (guardrails, disclaimer for proposals).
      2. Approve if still PENDING_APPROVAL (human action already in progress).
      3. Audit handoff started (reversible).
      4. Provider send (mock).
      5. On success: mark SENT + audit handed_off (NOT reversible) + optional chain.
      6. On failure: audit provider_failed (still reversible).
    """
    tid = (tenant_id or "").strip().lower()
    if not tid:
        raise HumanSendError("invalid_request", "tenant_id required")
    if not actor:
        raise HumanSendError("invalid_request", "actor required (human one-push)")
    provider = provider or MOCK_SMS

    try:
        item = queue._get(tid, item_id)
    except KeyError:
        raise HumanSendError("not_found", "Draft not found.")

    status = (item.status or "").upper()
    if status == "SENT":
        raise HumanSendError("already_sent", "This draft was already sent.")
    if status == "REJECTED":
        raise HumanSendError("rejected", "This draft was rejected and cannot be sent.")

    body = item.draft_text or ""
    # Guardrails on the actual body (forbidden domain, secrets, disclaimer).
    try:
        assert_guardrails(body, item.task_type or "")
    except ValueError as exc:
        raise HumanSendError("guardrail_blocked", str(exc))

    ok, problems = valid_sms_body(body)
    if not ok:
        raise HumanSendError("invalid_sms_body", "SMS body failed checks.", problems=problems)

    phone = clean_phone(to_phone or getattr(item, "to_phone", "") or getattr(item, "to_email", ""))
    # Queue items store to_email; SMS may pass to_phone explicitly.
    if not phone and to_phone:
        phone = clean_phone(to_phone)
    if not phone:
        # Fall back to a clearly-invalid placeholder is NOT allowed — require a phone.
        raise HumanSendError("invalid_phone", "A destination phone number is required for SMS.")

    if rate_allow is not None:
        if not rate_allow(sms_rate_limit_key(tid)):
            raise HumanSendError(
                "rate_limited",
                "SMS rate limit reached. Try again shortly.",
                authority_state="needs-you",
            )

    # Human approve if still pending (the one-push includes sign-off).
    if (item.status or "").upper() == "PENDING_APPROVAL":
        item = queue.approve(tid, item_id, autonomous=False)

    item_payload = {
        "id": item.id,
        "task_type": item.task_type,
        "draft_text": body,
        "to_email": phone,
        "to_phone": phone,
        "opportunity_id": item.opportunity_id,
        "template_id": item.task_type or "",
        "channel": channel,
        "status": item.status,
    }

    # Audit: handoff started — still reversible until provider accepts.
    handoff = authority.record_send_handoff_started(
        tenant_id=tid,
        agent_id=agent_id,
        item=item_payload,
        decision=_human_decision(item_payload),
        actor=actor,
        authority_state="human_approved",
    )

    sent = provider.send(phone, body, metadata={"item_id": item.id, "opportunity_id": item.opportunity_id})
    if not sent.get("ok"):
        authority.record_send_provider_failure(
            tenant_id=tid,
            agent_id=agent_id,
            item_id=item.id,
            to_email=phone,
            error=sent.get("error") or "send_failed",
            actor=actor,
        )
        raise HumanSendError(
            "send_failed",
            "Could not deliver this SMS. Draft remains reversible; try again.",
            provider=sent.get("provider") or provider.name,
        )

    # Provider accepted → NOT reversible after handoff.
    item = queue.mark_sent(tid, item_id, phone)
    handed = authority.record_send_handed_off(
        tenant_id=tid,
        agent_id=agent_id,
        item_id=item.id,
        to_email=phone,
        provider=sent.get("provider") or provider.name,
        provider_id=sent.get("provider_id") or "",
        actor=actor,
        authority_state="human_approved",
    )

    chained: Optional[Dict[str, Any]] = None
    if chain_next is not None:
        try:
            chained = chain_next(tid, item)
        except Exception:
            chained = None

    return {
        "ok": True,
        "id": item.id,
        "status": item.status,
        "to_phone": phone,
        "channel": channel,
        "provider": sent.get("provider") or provider.name,
        "provider_id": sent.get("provider_id") or "",
        "reversible": False,
        "reversibility": "handed_off",
        "authority_state": "human_approved",
        "audit_ids": [handoff.get("audit_id"), handed.get("audit_id")],
        "chained": chained,
        "human_approved": True,
        "policy_auto_send": False,
    }


class _HumanDecision:
    """Minimal PolicyDecision-shaped object for audit calls (human send)."""

    def __init__(self, item: Dict[str, Any]) -> None:
        self.allowed = True
        self.authority_state = "human_approved"
        self.reason = "human_one_push_approve"
        self.failed_clauses: List[str] = []
        self.matched_clauses: List[str] = [
            "human_explicit_approve",
            "channel_sms",
            "guardrails_passed",
        ]
        self.policy_snapshot = {"path": "human_one_push", "item_id": item.get("id"), "channel": item.get("channel")}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "authority_state": self.authority_state,
            "reason": self.reason,
            "failed_clauses": list(self.failed_clauses),
            "matched_clauses": list(self.matched_clauses),
            "policy_snapshot": dict(self.policy_snapshot),
        }


def _human_decision(item: Dict[str, Any]) -> _HumanDecision:
    return _HumanDecision(item)


def draft_sms(
    body: str,
    *,
    task_type: str = "",
    style_apply: Optional[Any] = None,
) -> str:
    """Prepare an SMS body: optional style pass, then guardrails."""
    text = (body or "").strip()
    if style_apply is not None:
        try:
            text = style_apply(text, task_type)
        except Exception:
            pass
    ok, problems = valid_sms_body(text)
    if not ok:
        raise ValueError("GUARDRAIL_BLOCK: " + ", ".join(problems))
    assert_guardrails(text, task_type)
    return text
