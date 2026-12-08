# A. Executive Product Assessment

## 1. What Handl Should Become
**Handl** (*"You sell. Handl the rest."*) should be an **intelligent, human-in-the-loop sales execution layer** that sits alongside a salesperson's existing tools (Salesforce, Outlook/email, SMS/WhatsApp, proposal PDFs, and utility/finance portals). It is **not** a replacement CRM, email client, or generic chatbot.

Based on the Trinity Solar operational audits for **Jose Ivan Rosario** and **David Canela**, field sales reps already rely heavily on ad-hoc AI workarounds (ChatGPT Work Mode, Trinity Solar Fielddesk, and four separate Grok Bot assistants) to draft messages, parse electric bills, and triage pipelines. Handl should productize and harden this exact behavior into a **unified, verifiable, compliance-aware workspace** that prepares work, tracks state, and requires explicit human approval before any consequential external action.

## 2. Primary User and Target Customer
- **Primary User:** High-volume, consultative field/residential sales representatives (e.g., residential solar, battery/Powerwall 3, and roofing reps) who manage 150+ active opportunities across pre-sale (prospecting, bill analysis, quoting, follow-up) and post-sale (Track C/missing docs, engineering, permitting, installation, AHJ inspection, PTO).
- **Target Customer:** Revenue-producing sales professionals operating in environments where **employer IT restricts third-party API connectors** (e.g., blocked Salesforce/Outlook OAuth) and where reps must coordinate across fragmented portals, PDFs, and mobile messaging.

## 3. Most Important Problems Identified (Evidence-Based)
1. **Manual Pipeline Triage & Stalled-Deal Blindness (VERIFIED):** Both reps manage massive active queues (Ivan: 187 rows, 81 in Quote Prep, 41 in Operations; David: 165 active opportunities, 117 in Quote Prep, 11 open cases) without automated daily prioritization.
2. **Repetitive Document & Bill Parsing (VERIFIED / OBSERVED):** Analyzing electric/gas bills, meter data, and utility rates to feed load forecasts and quote comparisons is frequent, manual, and error-prone.
3. **Fragmented, Copy-Paste Follow-Up & Outreach (VERIFIED / OBSERVED):** Because employer policy blocks Outlook and Salesforce connectors, reps use AI to draft emails, SMS, and proposal recaps, then manually copy-paste them into Outlook or iPhone Messages.
4. **Post-Sale Administrative Drag (VERIFIED):** Chasing Track C requirements (most commonly missing electric bills), missing documents, and deals stuck in Stage 4 (>14 days) consumes hours that should go to selling.
5. **Compliance & Unverified Execution Risks (OBSERVED):** Ad-hoc AI usage creates compliance hazards (e.g., David requesting proposal disclaimers be removed on Nov 23) and lacks audit trails or state verification.

## 4. Strongest Product Opportunities
1. **Read-Only Morning Pipeline Brief ("Do First" Queue):** Automated triage of Salesforce Opportunity Dashboards (via sanctioned export or read-only authenticated browser session) surfacing Track C gaps, >14-day Stage 4 stalls, and open cases.
2. **Structured Utility Bill & Proposal PDF Extraction:** Deterministic + vision/document parsing of electric bills and quote PDFs (LightReach/Palmetto, Sunnova, Enfin) with source-linked citations.
3. **Approval-Gated Drafting & Recap Engine:** Auto-drafted proposal recaps, Track C document requests, and bilingual (English/Spanish) follow-ups queued for one-click user review and send.
4. **Unified Follow-Up & Reminder Queue:** Consolidating scattered reminders (voice-called bots, iPhone reminders, calendar gaps) into one actionable queue.

## 5. Biggest Risks
- **Employer IT / Security Blocks:** Unauthorized scraping or credential sharing violates employer policy; Handl must use sanctioned exports, user-initiated uploads, or strictly read-only, user-authenticated browser sessions.
- **Compliance & Legal Liability:** Removing proposal disclaimers, misquoting utility/incentive terms (e.g., NYSERDA, O&R, ConEd, Central Hudson), or sending bulk SMS without TCPA consent/opt-out.
- **PII & Financial Data Exposure:** Electric bills, IDs, deeds, and ACH details require strict tenant/case-scoped isolation and zero-retention/redaction options.
- **Silent Automation Failures:** Assuming a UI click succeeded without verifying the resulting state.

## 6. Recommended Initial Product Scope (MVP)
Start with a **read-only + draft-and-approve** workflow:
1. **Pipeline & Queue Triage** (CSV/export upload + read-only browser capture → "Do First" brief).
2. **Utility Bill & Quote PDF Parser** (structured extraction with source-linked verification).
3. **Approval-Gated Draft Queue** (proposal recaps, Track C/missing-doc requests, bilingual English/Spanish support; user executes final send).
4. **Immutable Audit Log & Compliance Guardrails** (blocks disclaimer removal, flags missing consent).
