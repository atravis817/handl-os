# F. MVP Definition

## 1. MVP (Smallest Useful, Reliable Product)
- **Manual-First Ingestion:** Upload Salesforce Opportunity CSV exports, electric/gas bill PDFs/images, and proposal PDFs.
- **Morning "Do First" Brief:** Deterministic triage surfacing Stage-4 >14-day stalls, Track C gaps, and open cases.
- **Bill & Proposal Extractor:** Structured kWh, rate, and financing extraction with source citations.
- **Approval-Gated Draft Queue:** Auto-drafted proposal recaps and Track C/missing-doc requests (English & Spanish) with copy-to-clipboard / mailto / SMS handoff.
- **Compliance Guardrails & Audit Log:** Blocks disclaimer removal; logs all extractions and approvals.

## 2. Next Release (V1.1)
- **Read-Only Browser Capture:** Authenticated, user-initiated Salesforce dashboard reader (with SSO session pause/resume).
- **Unified Follow-Up & Call Reminder Queue:** Consolidates scattered reminders into one daily/evening queue matching rep hours.
- **Salesforce Case Triage:** Prioritizes open operations cases and drafts customer asks (`AI_ASSISTED_MANUAL`).

## 3. Future Expansion (V2+)
- **Sanctioned API Connectors:** Direct Salesforce & Outlook integration *if* employer IT grants OAuth/API access.
- **Sanctioned Bulk SMS:** Integrated SMS gateway with verified TCPA consent, opt-out handling, and per-batch approval.
- **Post-Sale Tracker (Stages 5–8):** Automated engineering/permitting/AHJ/PTO milestone tracking.

## 4. Not Recommended
- **Autonomous External Sending:** Never auto-send emails, SMS, or contracts without human approval.
- **Autonomous CRM Writes:** Never write to Salesforce without explicit employer API authorization.
- **Bypassing Employer IT / Auth:** Never circumvent SSO, MFA, or device restrictions.
