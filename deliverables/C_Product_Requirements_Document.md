# C. Product Requirements Document (PRD)

## 1. Product Vision
**Handl** (*"You sell. Handl the rest."*) is a focused, AI-powered sales execution workspace that eliminates administrative drag for field and residential sales professionals while keeping the salesperson in full control of customer communications, pricing commitments, and CRM state.

## 2. User Personas
1. **Field Solar & Battery Sales Rep (Primary — e.g., Jose Ivan Rosario, David Canela):** Manages 150+ active deals from lead intake through post-sale PTO. Works irregular hours (mornings, evenings, weekends), uses mobile voice/chat heavily, speaks English and/or Spanish with clients, and operates under strict employer IT restrictions (no direct Salesforce/Outlook API access).
2. **Sales Manager / Operations Lead (Secondary — Future):** Needs visibility into compliance adherence, approval queues, and stalled-deal metrics without micromanaging rep workflows.

## 3. Core Use Cases
- **UC-01: Morning "Do First" Pipeline Brief:** Rep uploads a Salesforce CSV or triggers a read-only authenticated dashboard capture; Handl surfaces Stage-4 >14-day stalls, Track C gaps, and open cases.
- **UC-02: Utility Bill & Quote PDF Extraction:** Rep uploads an electric/gas bill or quote PDF; Handl extracts kWh usage, meter/rate details, and financing terms (LightReach, Sunnova, Enfin) with source-linked citations.
- **UC-03: Approval-Gated Follow-Up & Recap Drafting:** Handl drafts proposal recaps, Track C document requests, and bilingual (EN/ES) objection responses; rep reviews, edits, and approves before sending.
- **UC-04: Unified Reminder & Post-Sale Tracker:** Consolidates call reminders and Stage 5–8 (Engineering, Permitting, Install, AHJ, PTO) status updates into one queue.

## 4. Functional Requirements
- **FR-01:** Support manual file ingestion (Salesforce CSVs, utility bill PDFs/images, quote PDFs) as a first-class path alongside optional read-only browser capture.
- **FR-02:** Provide a **Human Approval Queue** separating *Drafted*, *Approved*, and *Sent/Executed* states.
- **FR-03:** Enforce **Compliance Guardrails** (e.g., prevent removal of mandatory proposal disclaimers; require opt-in/opt-out verification for bulk SMS).
- **FR-04:** Support **Bilingual (English/Spanish)** drafting with language-QA checks.
- **FR-05:** Maintain an **Immutable Audit Log** of every extraction, draft, approval, and state change.

## 5. Nonfunctional Requirements
- **Simplicity & Custom Frontend Masking:** The backend exposes a clean, headless API so the user's custom frontend masking can remain as simple as possible (focused on Brief, Ingestion, and Approval Queue).
- **Autonomous Backend + Kill Switch:** Background ingestion, triage, extraction, and drafting run autonomously, gated by a **backend subscription kill switch** that immediately suspends execution for unpaid/inactive accounts.
- **Security:** Case-scoped data isolation; PII/financial docs (bills, IDs, ACH) encrypted at rest and in transit; zero secrets in logs.
- **Reliability:** Deterministic calculations for pricing/kWh totals; state verification after any browser action.
- **Latency:** <5s for brief/draft generation; async background processing for multi-page PDF parsing.
- **Model Agnosticism:** Pluggable adapter supporting *any* agentic model without app rewrites.

## 6. Out-of-Scope (MVP)
- Direct write-back to Salesforce without explicit admin/API authorization.
- Autonomous sending of emails, SMS, or contracts without human approval.
- Replacing Salesforce, Outlook, or OneDRAW.

## 7. Open Questions
1. What are the reps' exact working hours, appointment volumes, and reporting SLAs? (Currently **UNKNOWN**.)
2. Will employer IT sanction a read-only Salesforce report feed or approved SMS gateway?
3. What are the exact legal/compliance rules for proposal disclaimers and TCPA SMS consent?
