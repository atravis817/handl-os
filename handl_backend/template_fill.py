"""Template fill for proposals / estimates with the disclaimer lock preserved.

User-uploaded templates + intake/deal data → filled draft. Disclaimer is always
appended for proposal/estimate task types. Guardrails (forbidden domain, secrets)
are enforced. One-push approve happens in the queue — this module only drafts.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from autopilot import (
    PROPOSAL_TASK_TYPES,
    assert_guardrails,
    guardrail_violations,
)

# {{field}} and {{ field }} placeholders. Also accept ${field} (JS-style) sparingly.
PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}|\$\{\s*([a-zA-Z0-9_.]+)\s*\}")

DISCLAIMER_EN = (
    " Estimates are preliminary and subject to site survey, utility, and AHJ approval."
)
DISCLAIMER_ES = (
    " Los estimados son preliminares y están sujetos a inspección del sitio y aprobación."
)

DEFAULT_TASK_TYPE = "proposal"


def is_proposal_task(task_type: str) -> bool:
    return (task_type or "").strip().lower() in PROPOSAL_TASK_TYPES


def ensure_disclaimer(text: str, task_type: str, language: str = "en") -> str:
    """Lock the site-survey disclaimer onto proposal/estimate drafts."""
    body = (text or "").strip()
    if not body:
        return body
    if not is_proposal_task(task_type):
        return body
    lowered = body.lower()
    if "subject to site survey" in lowered or "sujetos a inspección del sitio" in lowered:
        return body
    disc = DISCLAIMER_ES if (language or "en").lower().startswith("es") else DISCLAIMER_EN
    return body + disc


def fill_template(
    template_body: str,
    context: Optional[Dict[str, Any]],
    *,
    language: str = "en",
    task_type: str = DEFAULT_TASK_TYPE,
) -> Tuple[str, List[str]]:
    """Substitute {{placeholders}} from context. Returns (filled, missing_fields).

    Missing placeholders become empty (never invented values). Facts come from
    context only.
    """
    ctx = dict(context or {})
    # Flatten dotted keys a/b.c lookups via simple map.
    flat: Dict[str, Any] = {}
    for k, v in ctx.items():
        flat[str(k)] = "" if v is None else v
        if isinstance(v, dict):
            for sk, sv in v.items():
                flat[f"{k}.{sk}"] = "" if sv is None else sv

    missing: List[str] = []

    def _sub(match: re.Match) -> str:
        key = match.group(1) or match.group(2) or ""
        key = key.strip()
        if not key:
            return ""
        if key in flat and flat[key] not in (None, ""):
            return str(flat[key])
        # Case-insensitive fallback.
        lower_map = {str(k).lower(): v for k, v in flat.items()}
        if key.lower() in lower_map and lower_map[key.lower()] not in (None, ""):
            return str(lower_map[key.lower()])
        missing.append(key)
        return ""

    filled = PLACEHOLDER_RE.sub(_sub, template_body or "")
    # Normalize double spaces left by empty fills (keep newlines).
    filled = re.sub(r"[ \t]{2,}", " ", filled)
    filled = ensure_disclaimer(filled, task_type, language)
    return filled, list(dict.fromkeys(missing))


def fill_and_guard(
    template_body: str,
    context: Optional[Dict[str, Any]],
    *,
    language: str = "en",
    task_type: str = DEFAULT_TASK_TYPE,
) -> Dict[str, Any]:
    """Fill + disclaimer lock + guardrails. Raises ValueError on violations."""
    filled, missing = fill_template(template_body, context, language=language, task_type=task_type)
    try:
        assert_guardrails(filled, task_type)
    except ValueError as exc:
        return {
            "ok": False,
            "draft_text": filled,
            "missing_fields": missing,
            "error": str(exc),
            "violations": guardrail_violations(filled, task_type),
        }
    return {
        "ok": True,
        "draft_text": filled,
        "missing_fields": missing,
        "task_type": task_type,
        "disclaimer_locked": is_proposal_task(task_type),
    }


# Built-in proposal skeleton used when the user has not uploaded a template yet.
BUILTIN_PROPOSAL_TEMPLATE = (
    "Hi {{customer_name}},\n"
    "Here is your solar proposal for {{address}}.\n"
    "System size: {{system_size}} · Estimated annual production: {{annual_kwh}} kWh\n"
    "Investment: ${{amount}}\n"
    "Next step: {{next_step}}\n"
    "We can schedule your site survey {{timeline}}.\n"
)


def builtin_proposal(context: Optional[Dict[str, Any]], language: str = "en") -> Dict[str, Any]:
    return fill_and_guard(
        BUILTIN_PROPOSAL_TEMPLATE,
        context,
        language=language,
        task_type="proposal",
    )
