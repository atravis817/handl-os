"""Model-agnostic agentic adapter for Handl."""

from abc import ABC, abstractmethod
from typing import Any, Dict


class AgenticModelAdapter(ABC):
    """Interface allowing Handl to run alongside any agentic model."""

    @abstractmethod
    def generate_draft(self, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        """Generate a draft message or summary from structured context."""


class DefaultTemplateAdapter(AgenticModelAdapter):
    """Deterministic fallback adapter for offline/test execution."""

    def __init__(self, pack: str = "") -> None:
        self.pack = pack or ""

    def _suffix(self, language: str) -> str:
        try:
            from industry_packs import disclaimer_suffix
            return disclaimer_suffix(self.pack, language)
        except ImportError:
            if language == "es":
                return " Los estimados son preliminares y están sujetos a inspección del sitio y aprobación."
            return " Estimates are preliminary and subject to site survey, utility, and AHJ approval."

    def _project_word(self) -> str:
        try:
            from industry_packs import normalize_pack
            p = normalize_pack(self.pack)
            if p == "roofing_hvac":
                return "roofing project"
            if p == "general_b2b":
                return "project"
            return "solar project"
        except ImportError:
            return "solar project"

    def generate_draft(self, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        name = context.get("customer_name", "Homeowner")
        suffix = self._suffix(language)
        proj = self._project_word()
        if task_type == "track_c_bill":
            if language == "es":
                return f"Hola {name}, para avanzar con su {proj} necesitamos una copia de su factura eléctrica más reciente.{suffix}"
            return f"Hi {name}, to keep your {proj} moving forward, please send a copy of your most recent bill.{suffix}"
        if task_type == "stage4_followup":
            if language == "es":
                return f"Hola {name}, le escribimos para dar seguimiento a su {proj} en etapa de ingeniería/permisos.{suffix}"
            return f"Hi {name}, checking in on your {proj} in engineering/permitting to keep everything on track.{suffix}"
        if task_type == "proposal_recap":
            if language == "es":
                return f"Hola {name}, aquí tiene el resumen de su propuesta.{suffix}"
            return f"Hi {name}, here is the recap of your proposal.{suffix}"
        if task_type == "followup_touch":
            if language == "es":
                return f"Hola {name}, queríamos dar seguimiento a su {proj}. ¿Tiene alguna duda que podamos aclarar?{suffix}"
            return f"Hi {name}, following up on your {proj}. Any questions we can clear up before the next step?{suffix}"
        if task_type == "survey_confirmation":
            when = f"{context.get('survey_date', '')} {context.get('survey_time', '')}".strip() or "the scheduled time"
            svc = context.get("service_type", "site survey")
            if language == "es":
                return f"Hola {name}, confirmamos su inspección de {svc} el {when}. Responda para reprogramar.{suffix}"
            return f"Hi {name}, confirming your {svc} survey on {when}. Reply here to reschedule.{suffix}"
        if task_type == "intake_escalation":
            return (
                f"Intake needs a human touch for {name}. "
                f"Missing or unclear details: {context.get('missing', 'see intake payload')}."
            )
        return f"Hi {name}, following up on your {proj}.{suffix}"
