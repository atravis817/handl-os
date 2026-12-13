"""TitanAdvisor-style adoption coach: setup completeness score + next-action prescriptions."""

import time
from typing import Any, Callable, Dict, List, Optional

# Six setup milestones. `prescription` is the plain-language next action shown on Mission.
SETUP_STEPS: List[Dict[str, str]] = [
    {
        "id": "oauth",
        "title": "Connect email or tech stack",
        "detail": "OAuth or browser session unlocks intake triage and live context.",
        "prescription": "Connect email to unlock intake triage",
        "cta": "Tech Stack",
        "cta_action": "showTab('plugins', document.getElementById('navPluginsBtn'))",
    },
    {
        "id": "import",
        "title": "Import your pipeline",
        "detail": "Paste a Salesforce CSV or start desktop sync so Handl can see your deals.",
        "prescription": "Import a Salesforce CSV to see deal health",
        "cta": "Open CSV",
        "cta_action": "document.getElementById('csvInput').classList.remove('hidden');document.getElementById('csvInputBox').focus();",
    },
    {
        "id": "triage",
        "title": "Run first triage",
        "detail": "Score health and surface do-first work across the pipeline.",
        "prescription": "Run Sync & Run Pipeline to surface do-first work",
        "cta": "Sync & Run",
        "cta_action": "runTriage()",
    },
    {
        "id": "approval",
        "title": "Review & approve a draft",
        "detail": "Every agent write lands in the Sign-Off Queue. Approve one to close the loop.",
        "prescription": "Approve one draft in the Sign-Off Queue",
        "cta": "Sign-Off Queue",
        "cta_action": "showTab('queue', document.querySelectorAll('.nav-btn')[1])",
    },
    {
        "id": "sandbox",
        "title": "Try sandbox mode",
        "detail": "Dry-run Miner and Triage against shadow storage before going live.",
        "prescription": "Turn on sandbox to dry-run safely",
        "cta": "Account & Billing",
        "cta_action": "showTab('account', document.querySelectorAll('.nav-btn')[9])",
    },
    {
        "id": "sequence",
        "title": "Create a follow-up sequence",
        "detail": "A cadence keeps every lead warm — email + task steps with stop-on-reply.",
        "prescription": "Create a follow-up sequence so no lead goes cold",
        "cta": "Sequences",
        "cta_action": "showTab('mission', document.querySelectorAll('.nav-btn')[0]);document.getElementById('missionSequences').scrollIntoView();",
    },
]

STEP_IDS = [s["id"] for s in SETUP_STEPS]
SETUP_STEP_COUNT = len(SETUP_STEPS)


def compute_score(done: Dict[str, bool]) -> int:
    """0-100 setup completeness score from the six milestone flags."""
    completed = sum(1 for sid in STEP_IDS if bool((done or {}).get(sid)))
    return int(round(100 * completed / SETUP_STEP_COUNT))


def next_action(done: Dict[str, bool]) -> Optional[Dict[str, str]]:
    """The first incomplete milestone, with its plain-language prescription."""
    for step in SETUP_STEPS:
        if not (done or {}).get(step["id"]):
            return {
                "id": step["id"],
                "title": step["title"],
                "detail": step["detail"],
                "prescription": step["prescription"],
                "cta": step["cta"],
                "cta_action": step["cta_action"],
            }
    return None


def build_steps(done: Dict[str, bool]) -> List[Dict[str, Any]]:
    out = []
    for step in SETUP_STEPS:
        out.append({
            "id": step["id"],
            "title": step["title"],
            "detail": step["detail"],
            "prescription": step["prescription"],
            "cta": step["cta"],
            "cta_action": step["cta_action"],
            "done": bool((done or {}).get(step["id"])),
        })
    return out


class AdoptionCoach:
    """Evaluates setup completeness from live tenant signals and persists the score."""

    def __init__(self, db_path: str = "", store: Any = None) -> None:
        if store is not None:
            self._store = store
        else:
            from entitlement import EntitlementKillSwitch  # local import avoids cycles

            self._store = EntitlementKillSwitch(db_path=db_path)

    def evaluate(self, tenant_id: str, signals: Dict[str, bool]) -> Dict[str, Any]:
        """Recompute score from live signals, persist per tenant, and return the payload."""
        tid = (tenant_id or "").strip().lower()
        done = {sid: bool((signals or {}).get(sid)) for sid in STEP_IDS}
        score = compute_score(done)
        stored = self._store.save_setup_state(tid, done, score) if tid else {"setup_score": score, "setup_updated_at": time.time()}
        return {
            "score": score,
            "max_score": 100,
            "steps": build_steps(done),
            "next_action": next_action(done),
            "done_count": sum(1 for sid in STEP_IDS if done[sid]),
            "total_steps": SETUP_STEP_COUNT,
            "updated_at": stored.get("setup_updated_at", 0),
            "persisted": bool(tid),
        }

    def cached(self, tenant_id: str) -> Dict[str, Any]:
        """Last persisted score/flags without recomputing (for admin listings)."""
        state = self._store.load_setup_state(tenant_id)
        done = state.get("done") or {}
        return {
            "score": state.get("setup_score", compute_score(done)),
            "steps": build_steps(done),
            "next_action": next_action(done),
            "updated_at": state.get("setup_updated_at", 0),
        }


def signals_from_runtime(runtime: Any, tenant_id: str, user_email: str = "") -> Dict[str, bool]:
    """Derive the six setup signals from a HandlRuntime (or test double)."""
    qmode = runtime.queue_mode(tenant_id)
    pipe = runtime.pipeline_state(tenant_id)
    brief = pipe.get("last_brief") or {}
    do_first = pipe.get("synced_opps") or []
    plugins = runtime.integrations.list_plugins(tenant_id)
    connected = [p for p in plugins if p.get("connected")]
    captured_any = runtime.queue.list_captured(tenant_id, limit=1, mode=qmode)
    captured_mail = runtime.queue.list_captured(tenant_id, source="mail", limit=1, mode=qmode)
    items = runtime.queue.list_items(tenant_id, mode=qmode)
    has_pipeline = bool(runtime.pipelines.get(tenant_id)) or bool(brief.get("total_opportunities"))
    has_triage = bool(brief) or bool(do_first)
    has_approved = any(i.get("status") in ("APPROVED", "SENT", "AUTONOMOUS_APPROVED") for i in items)
    sequences = runtime.sequences.list_sequences(tenant_id)
    try:
        sandbox_used = runtime.kill_switch.sandbox_used(tenant_id) or runtime.sandbox_on(tenant_id)
    except Exception:
        sandbox_used = runtime.sandbox_on(tenant_id)
    return {
        "oauth": bool(connected or captured_mail or captured_any),
        "import": bool(has_pipeline),
        "triage": bool(has_triage),
        "approval": bool(has_approved),
        "sandbox": bool(sandbox_used),
        "sequence": bool(sequences),
    }
