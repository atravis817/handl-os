"""Light virtual intake agent: book a survey slot, or escalate to a human.

Not a voice stack. Guided intake takes a structured payload; when anything
required is missing or unclear (phone, zip, service type, …) it escalates into
the ApprovalQueue for a human — never a silent success. When complete it books
the survey slot on the opportunity and drafts a confirmation through the queue.
"""

from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional


REQUIRED_FIELDS = ("name", "email", "phone", "zip", "service_type", "survey_date")
OPTIONAL_FIELDS = ("survey_time", "notes", "opportunity_id", "source")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def missing_fields(payload: Dict[str, Any]) -> List[str]:
    """Required intake fields that are absent or blank."""
    out: List[str] = []
    for field in REQUIRED_FIELDS:
        val = (payload.get(field) or "")
        if isinstance(val, str):
            val = val.strip()
        if not val:
            out.append(field)
    email = (payload.get("email") or "").strip()
    if email and "@" not in email:
        out.append("email_format")
    return out


class VirtualIntakeAgent:
    """Books survey slots from complete payloads; escalates uncertainty to humans."""

    def __init__(self, queue: Any, agents: Any = None) -> None:
        self.queue = queue
        self.agents = agents

    def handle(
        self,
        tenant_id: str,
        payload: Dict[str, Any],
        sandbox: bool = False,
        draft_fn: Optional[Callable[[str, Dict[str, Any]], str]] = None,
        create_lead: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        book_survey: Optional[Callable[[str, str, str, Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """One guided intake turn.

        Complete payload  -> book survey slot + confirmation draft in the ApprovalQueue.
        Missing/uncertain -> escalation item for a human, status "escalated".
        """
        tid = (tenant_id or "").strip()
        data = dict(payload or {})
        missing = missing_fields(data)
        opp_id = (data.get("opportunity_id") or "").strip()
        contact = {
            "name": (data.get("name") or "").strip(),
            "email": (data.get("email") or "").strip(),
            "phone": (data.get("phone") or "").strip(),
            "zip": (data.get("zip") or "").strip(),
            "service_type": (data.get("service_type") or "").strip(),
            "notes": (data.get("notes") or "").strip(),
        }

        if missing:
            summary = (
                "Virtual intake needs a human: incomplete payload.\n"
                f"Missing: {', '.join(missing)}\n"
                f"Received: name={contact['name'] or '—'} email={contact['email'] or '—'} "
                f"phone={contact['phone'] or '—'} zip={contact['zip'] or '—'} "
                f"service_type={contact['service_type'] or '—'} "
                f"survey_date={(data.get('survey_date') or '').strip() or '—'}"
            )
            item = self.queue.enqueue(
                tid,
                opp_id or "INTAKE-UNASSIGNED",
                "intake_escalation",
                summary,
                to_email=contact["email"],
                sandbox=bool(sandbox),
            )
            if self.agents is not None:
                self.agents.log_action(
                    tid,
                    "intake",
                    "ESCALATED",
                    f"missing={','.join(missing)} opp={opp_id or 'none'}",
                )
            return {
                "status": "escalated",
                "ok": False,
                "missing": missing,
                "queue_item_id": item.id if item else "",
                "opportunity_id": opp_id,
                "message": "Incomplete intake — queued for a human. No survey booked.",
            }

        # Complete payload: resolve the opportunity, book the slot, draft confirmation.
        if not opp_id and create_lead is not None:
            lead = create_lead(data) or {}
            opp_id = (lead.get("opportunity_id") or "").strip()
        if not opp_id:
            raise ValueError("INVALID_OPPORTUNITY: opportunity_id is required when create_lead is not provided.")

        survey_date = (data.get("survey_date") or "").strip()
        survey_time = (data.get("survey_time") or "").strip()
        booking: Dict[str, Any] = {
            "opportunity_id": opp_id,
            "survey_date": survey_date,
            "survey_time": survey_time,
            "service_type": contact["service_type"],
            "zip": contact["zip"],
            "booked_at": _now(),
        }
        if book_survey is not None:
            applied = book_survey(opp_id, survey_date, survey_time, data) or {}
            booking.update({k: v for k, v in applied.items() if k not in booking})

        context = {
            "customer_name": contact["name"],
            "opportunity_id": opp_id,
            "survey_date": survey_date,
            "survey_time": survey_time,
            "service_type": contact["service_type"],
            "zip": contact["zip"],
            "phone": contact["phone"],
        }
        if draft_fn is not None:
            draft = draft_fn("survey_confirmation", context)
        else:
            when = f"{survey_date} {survey_time}".strip()
            draft = (
                f"Hi {contact['name']}, confirming your {contact['service_type']} survey "
                f"on {when} at {contact['zip']}. Reply to reschedule. — Handl"
            )
        item = self.queue.enqueue(
            tid,
            opp_id,
            "survey_confirmation",
            draft,
            to_email=contact["email"],
            sandbox=bool(sandbox),
        )
        if self.agents is not None:
            self.agents.log_action(
                tid,
                "intake",
                "SURVEY_BOOKED",
                f"{opp_id} {survey_date} {survey_time}".strip(),
            )
        return {
            "status": "booked",
            "ok": True,
            "missing": [],
            "opportunity_id": opp_id,
            "survey": booking,
            "queue_item_id": item.id if item else "",
            "confirmation_draft": draft,
            "message": "Survey booked. Confirmation draft is in the Sign-Off Queue.",
        }
