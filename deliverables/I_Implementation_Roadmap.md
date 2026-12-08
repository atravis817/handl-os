# I. Implementation Roadmap

## Phase 1: Foundation & Ingestion (Weeks 1–3)
- **Milestones:** Project scaffold, model-agnostic LLM router, case-scoped data store, Salesforce CSV parser, and deterministic Stage-4 >14-day / Track C triage rules.
- **QA & Validation:** Unit tests on synthetic/redacted pipeline CSVs (matching 165–187 row scale).
- **Completion Criteria:** "Do First" morning brief generated deterministically in <5s with zero PII in logs.

## Phase 2: Document Extraction & Drafting (Weeks 4–6)
- **Milestones:** Vision/OCR utility bill parser (with source citations), proposal PDF parser (LightReach/Sunnova/Enfin), bilingual (EN/ES) draft engine, and Approval Queue UI.
- **QA & Validation:** Extraction accuracy benchmarks against redacted sample bills/proposals; disclaimer-preservation tests.
- **Completion Criteria:** Reps can upload a bill + proposal PDF and approve a compliant recap/Track C draft in <2 minutes.

## Phase 3: Read-Only Browser Capture & Reminders (Weeks 7–9)
- **Milestones:** User-authenticated read-only Salesforce dashboard capture (with SSO pause/resume), unified follow-up/call reminder queue.
- **QA & Validation:** Simulated SSO timeout/recovery tests; row-count verification against manual CSV.
- **Completion Criteria:** Dashboard capture matches CSV triage output 100% without storing credentials.

## Phase 4: Pilot UAT & Hardening (Weeks 10–12)
- **Milestones:** Controlled pilot with participating reps (using synthetic/redacted fixtures first, then authorized live sessions), audit log review, and V1.1 backlog refinement.
- **Completion Criteria:** Meets all Validation Plan (Deliverable J) acceptance thresholds.
