"""Industry packs for Handl. Each pack supplies copy, disclaimers, and defaults.

The default pack is solar_residential so existing behavior is unchanged.
An org's industry_pack selects which pack drives disclaimers, prompts,
outbound subjects, intake titles, proposal facts, triage stages, and delivery steps.
"""

from typing import Any, Dict, List, Optional, Tuple


PACK_SOLAR = "solar_residential"
PACK_ROOFING = "roofing_hvac"
PACK_B2B = "general_b2b"
DEFAULT_PACK = PACK_SOLAR
VALID_PACKS = (PACK_SOLAR, PACK_ROOFING, PACK_B2B)


# ---------------------------------------------------------------------------
# Disclaimers
# ---------------------------------------------------------------------------

_DISCLAIMERS: Dict[str, Tuple[str, ...]] = {
    PACK_SOLAR: (
        "subject to site survey",
        "sujetos a inspección del sitio",
    ),
    PACK_ROOFING: (
        "subject to on-site inspection",
        "estimate subject to inspection",
    ),
    PACK_B2B: (
        "subject to final scope confirmation",
    ),
}

_DISCLAIMER_SUFFIX: Dict[str, str] = {
    PACK_SOLAR: " Estimates are preliminary and subject to site survey, utility, and AHJ approval.",
    PACK_ROOFING: " Estimates are preliminary and subject to on-site inspection and material availability.",
    PACK_B2B: " Pricing is preliminary and subject to final scope confirmation.",
}

_DISCLAIMER_SUFFIX_ES: Dict[str, str] = {
    PACK_SOLAR: " Los estimados son preliminares y están sujetos a inspección del sitio y aprobación.",
    PACK_ROOFING: " Los estimados son preliminares y están sujetos a inspección en el sitio.",
    PACK_B2B: " El precio es preliminar y está sujeto a la confirmación final del alcance.",
}


# ---------------------------------------------------------------------------
# LLM system prompt
# ---------------------------------------------------------------------------

_SYSTEM_PROMPTS: Dict[str, str] = {
    PACK_SOLAR: (
        "You write short, warm solar-sales follow-up emails. "
        "Always end with: Estimates are preliminary and subject to site survey, utility, and AHJ approval."
    ),
    PACK_ROOFING: (
        "You write short, warm roofing/HVAC sales follow-up emails. "
        "Always end with: Estimates are preliminary and subject to on-site inspection and material availability."
    ),
    PACK_B2B: (
        "You write short, professional B2B follow-up emails. "
        "Always end with: Pricing is preliminary and subject to final scope confirmation."
    ),
}


# ---------------------------------------------------------------------------
# Outbound subject lines
# ---------------------------------------------------------------------------

_OUTBOUND_SUBJECTS: Dict[str, str] = {
    PACK_SOLAR: "Update on your solar project",
    PACK_ROOFING: "Update on your roofing project",
    PACK_B2B: "Update on your project",
}


# ---------------------------------------------------------------------------
# Intake page
# ---------------------------------------------------------------------------

_INTAKE_TITLES: Dict[str, str] = {
    PACK_SOLAR: "Get a solar quote",
    PACK_ROOFING: "Get a roofing estimate",
    PACK_B2B: "Request a quote",
}

_INTAKE_HEADINGS: Dict[str, str] = {
    PACK_SOLAR: "Get your solar quote",
    PACK_ROOFING: "Get your roofing estimate",
    PACK_B2B: "Request a quote",
}


# ---------------------------------------------------------------------------
# Proposal follow-up defaults
# ---------------------------------------------------------------------------

_CORE_FACTS: Dict[str, Tuple[str, ...]] = {
    PACK_SOLAR: ("monthly_payment", "system_size"),
    PACK_ROOFING: ("estimate_total", "project_type"),
    PACK_B2B: ("quote_total", "service_scope"),
}

_QUOTE_FACT_KEYS: Dict[str, Tuple[str, ...]] = {
    PACK_SOLAR: (
        "monthly_payment", "system_size", "annual_kwh", "financing_product",
        "rate", "escalator", "expiration", "quote_number", "panels", "inverter",
        "batteries", "incentives", "savings",
    ),
    PACK_ROOFING: (
        "estimate_total", "project_type", "materials", "labor", "warranty_years",
        "expiration", "quote_number", "roof_squares", "hvac_system",
    ),
    PACK_B2B: (
        "quote_total", "service_scope", "term", "rate", "expiration",
        "quote_number", "deliverables", "sla",
    ),
}

_DEFAULT_SERVICES: Dict[str, str] = {
    PACK_SOLAR: "design, permits, utility paperwork, and permission to operate",
    PACK_ROOFING: "tear-off, installation, cleanup, and permit paperwork",
    PACK_B2B: "discovery, implementation, training, and ongoing support",
}

_DEFAULT_WARRANTIES: Dict[str, List[str]] = {
    PACK_SOLAR: [
        "workmanship warranty",
        "equipment warranty",
        "roof penetration warranty",
        "production guarantee",
    ],
    PACK_ROOFING: [
        "workmanship warranty",
        "manufacturer material warranty",
        "leak warranty",
    ],
    PACK_B2B: [
        "service level agreement",
        "satisfaction guarantee",
    ],
}

_DEFAULT_SUBJECT: Dict[str, str] = {
    PACK_SOLAR: "Your solar proposal",
    PACK_ROOFING: "Your roofing estimate",
    PACK_B2B: "Your quote",
}


# ---------------------------------------------------------------------------
# Triage
# ---------------------------------------------------------------------------

_TRIAGE_STAGES: Dict[str, Dict[str, Any]] = {
    PACK_SOLAR: {
        "stall_stage": "Stage 4",
        "stall_days": 14,
        "track_c_label": "Track C",
    },
    PACK_ROOFING: {
        "stall_stage": "Stage 3",
        "stall_days": 10,
        "track_c_label": "Missing Docs",
    },
    PACK_B2B: {
        "stall_stage": "Proposal",
        "stall_days": 14,
        "track_c_label": "Blockers",
    },
}


# ---------------------------------------------------------------------------
# Stale pipeline
# ---------------------------------------------------------------------------

_DEFAULT_STATES: Dict[str, List[str]] = {
    PACK_SOLAR: ["NY", "NJ"],
    PACK_ROOFING: ["NY", "NJ", "CT"],
    PACK_B2B: [],  # no state filter by default
}

_DEFAULT_STALE_NAME: Dict[str, str] = {
    PACK_SOLAR: "Stale 90d · phases 1–3 · NY/NJ",
    PACK_ROOFING: "Stale 90d · phases 1–3 · NY/NJ/CT",
    PACK_B2B: "Stale 90d · all regions",
}


# ---------------------------------------------------------------------------
# Delivery steps
# ---------------------------------------------------------------------------

_DELIVERY_STEPS: Dict[str, List[Tuple[str, str]]] = {
    PACK_SOLAR: [("permit", "Permit"), ("survey", "Survey"), ("install", "Install"), ("pto", "PTO")],
    PACK_ROOFING: [("permit", "Permit"), ("materials", "Materials"), ("install", "Install"), ("inspection", "Inspection")],
    PACK_B2B: [("kickoff", "Kickoff"), ("implementation", "Implementation"), ("training", "Training"), ("go_live", "Go-live")],
}


# ---------------------------------------------------------------------------
# Accessors
# ---------------------------------------------------------------------------

def normalize_pack(pack: Optional[str]) -> str:
    raw = (pack or "").strip().lower()
    return raw if raw in VALID_PACKS else DEFAULT_PACK


def disclaimer_markers(pack: Optional[str] = None) -> Tuple[str, ...]:
    return _DISCLAIMERS[normalize_pack(pack)]


def disclaimer_suffix(pack: Optional[str] = None, language: str = "en") -> str:
    p = normalize_pack(pack)
    return _DISCLAIMER_SUFFIX_ES[p] if language == "es" else _DISCLAIMER_SUFFIX[p]


def system_prompt(pack: Optional[str] = None, language: str = "en") -> str:
    base = _SYSTEM_PROMPTS[normalize_pack(pack)]
    lang_line = " Reply in Spanish." if language == "es" else " Reply in English."
    return base + lang_line


def outbound_subject(pack: Optional[str] = None) -> str:
    return _OUTBOUND_SUBJECTS[normalize_pack(pack)]


def intake_title(pack: Optional[str] = None) -> str:
    return _INTAKE_TITLES[normalize_pack(pack)]


def intake_heading(pack: Optional[str] = None) -> str:
    return _INTAKE_HEADINGS[normalize_pack(pack)]


def core_facts(pack: Optional[str] = None) -> Tuple[str, ...]:
    return _CORE_FACTS[normalize_pack(pack)]


def quote_fact_keys(pack: Optional[str] = None) -> Tuple[str, ...]:
    return _QUOTE_FACT_KEYS[normalize_pack(pack)]


def default_services(pack: Optional[str] = None) -> str:
    return _DEFAULT_SERVICES[normalize_pack(pack)]


def default_warranties(pack: Optional[str] = None) -> List[str]:
    return list(_DEFAULT_WARRANTIES[normalize_pack(pack)])


def default_proposal_subject(pack: Optional[str] = None) -> str:
    return _DEFAULT_SUBJECT[normalize_pack(pack)]


def triage_config(pack: Optional[str] = None) -> Dict[str, Any]:
    return dict(_TRIAGE_STAGES[normalize_pack(pack)])


def default_states(pack: Optional[str] = None) -> List[str]:
    return list(_DEFAULT_STATES[normalize_pack(pack)])


def default_stale_name(pack: Optional[str] = None) -> str:
    return _DEFAULT_STALE_NAME[normalize_pack(pack)]


def delivery_steps(pack: Optional[str] = None) -> List[Tuple[str, str]]:
    return list(_DELIVERY_STEPS[normalize_pack(pack)])


def has_required_disclaimer(text: str, pack: Optional[str] = None) -> bool:
    """True when text contains any required disclaimer marker for the pack."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in disclaimer_markers(pack))
