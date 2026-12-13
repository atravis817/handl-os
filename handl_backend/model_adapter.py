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

    DISCLAIMER_EN = " Estimates are preliminary and subject to site survey, utility, and AHJ approval."
    DISCLAIMER_ES = " Los estimados son preliminares y están sujetos a inspección del sitio y aprobación."

    def generate_draft(self, task_type: str, context: Dict[str, Any], language: str = "en") -> str:
        name = context.get("customer_name", "Homeowner")
        if task_type == "track_c_bill":
            if language == "es":
                return f"Hola {name}, para avanzar con su proyecto solar necesitamos una copia de su factura eléctrica más reciente.{self.DISCLAIMER_ES}"
            return f"Hi {name}, to keep your solar project moving forward, please send a copy of your most recent electric bill.{self.DISCLAIMER_EN}"
        if task_type == "stage4_followup":
            if language == "es":
                return f"Hola {name}, le escribimos para dar seguimiento a su proyecto solar en etapa de ingeniería/permisos.{self.DISCLAIMER_ES}"
            return f"Hi {name}, checking in on your solar project in engineering/permitting to keep everything on track.{self.DISCLAIMER_EN}"
        if task_type == "proposal_recap":
            if language == "es":
                return f"Hola {name}, aquí tiene el resumen de su propuesta solar.{self.DISCLAIMER_ES}"
            return f"Hi {name}, here is the recap of your solar proposal.{self.DISCLAIMER_EN}"
        if task_type == "followup_touch":
            if language == "es":
                return f"Hola {name}, queríamos dar seguimiento a su proyecto solar. ¿Tiene alguna duda que podamos aclarar?{self.DISCLAIMER_ES}"
            return f"Hi {name}, following up on your solar project. Any questions we can clear up before the next step?{self.DISCLAIMER_EN}"
        if task_type == "followup_touch":
            if language == "es":
                return f"Hola {name}, damos seguimiento a su proyecto solar. ¿Le gustaría agendar el siguiente paso?{self.DISCLAIMER_ES}"
            return f"Hi {name}, circling back on your solar project. Ready to lock in the next step?{self.DISCLAIMER_EN}"
        if task_type == "survey_confirmation":
            when = f"{context.get('survey_date', '')} {context.get('survey_time', '')}".strip() or "the scheduled time"
            svc = context.get("service_type", "site survey")
            if language == "es":
                return f"Hola {name}, confirmamos su inspección de {svc} el {when}. Responda para reprogramar.{self.DISCLAIMER_ES}"
            return f"Hi {name}, confirming your {svc} survey on {when}. Reply here to reschedule.{self.DISCLAIMER_EN}"
        if task_type == "intake_escalation":
            return (
                f"Intake needs a human touch for {name}. "
                f"Missing or unclear details: {context.get('missing', 'see intake payload')}."
            )
        return f"Hi {name}, following up on your solar project.{self.DISCLAIMER_EN}"
