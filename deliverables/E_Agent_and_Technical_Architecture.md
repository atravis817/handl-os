# E. Agent and Technical Architecture

## 1. Recommended Architecture
Handl uses a **headless, API-first, primarily autonomous backend** decoupled from the user's **custom frontend masking** and **pluggable across any agentic model**.

1. **Custom Frontend Masking (User-Owned):** Minimalist UI layer created by the user, communicating with the Handl backend over a clean REST/WebSocket API.
2. **Entitlement & Backend Kill Switch:** Every autonomous job, API call, and agentic execution passes through a centralized subscription/entitlement gate. If a user's subscription fee is unpaid or revoked, the backend immediately suspends autonomous execution and locks write/draft endpoints.
3. **Model-Agnostic Agentic Adapter:** A unified interface allowing Handl to run alongside *any* agentic model or runtime without rewriting backend workflows.
4. **Deterministic Rules & Math Engine:** Handles Stage-4 >14-day aging flags, CSV deduplication, kWh totals, and pricing/escalation math—never delegated to an LLM.
5. **Document & Vision Extraction Worker:** Parses electric bills and proposal PDFs into typed JSON with source page/line citations.
6. **Approval & Audit Layer:** The backend executes ingestion, triage, extraction, and drafting autonomously, while holding external sends/writes in `PENDING_APPROVAL` until explicitly approved.

## 2. Model-Selection Strategy (Provider-Agnostic Router)
An abstraction layer routes tasks by capability, cost, and latency:
- **Deterministic Code (No LLM):** CSV parsing, Stage-4 aging rules, kWh/pricing math, deduplication, reminder scheduling.
- **Fast, Inexpensive Models:** Intent classification, pipeline brief formatting, simple SMS/reminder drafts.
- **Vision / Document Models:** Electric/gas bill OCR, meter read extraction, multi-page proposal PDF parsing.
- **Advanced Reasoning Models:** Complex objection handling, multi-option lease/loan comparisons (LightReach vs. Sunnova vs. cash), bilingual nuance.
- **Browser-Capable Agent:** Read-only Salesforce dashboard capture (only when sanctioned API/CSV is unavailable).

## 3. Memory, Verification & Error Recovery
- **Memory:** Case-scoped context store keyed by stable Opportunity/Deal ID and Meter/Account key—never mixing customer threads across deals.
- **Verification:** Extracted bill numbers must pass sum/sanity checks; browser captures must verify DOM/table completeness; drafts must pass disclaimer/PII leak checks before entering the Approval Queue.
- **Error Recovery:** If a browser session expires (SSO timeout), Handl pauses, notifies the rep to re-authenticate, and falls back to manual CSV/PDF upload without losing queue state.
