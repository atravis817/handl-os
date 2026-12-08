# D. Automation Opportunity Matrix

> [!NOTE]
> Time-burden estimates below are taken directly from the source audits (`ESTIMATE` — not measured). No ROI or revenue-lift claims are invented.

| ID | Description | Frequency | Est. Time Burden (Source) | Business Value | Feasibility | Classification | Required Integrations | Approval Req. | Failure Consequence | Priority |
|---|---|---|---|---|---|---|---|---|---|---|
| **T-001 / T02** | Pipeline dashboard review & "Do First" triage | Daily (weekdays) | 45–90 min/wk (David); 8–18 min/use (Ivan) | High | High | `AUTOMATION_WITH_APPROVAL` | Salesforce CSV or read-only browser | User reviews brief | Missed urgent deal or stale data | **P0 (MVP)** |
| **T06** | Electric/gas bill & meter analysis | Per quote | 7–18 min/use (Ivan) | High | High | `AUTOMATION_WITH_APPROVAL` | PDF/image upload, vision/OCR | User verifies extracted kWh/rate | Wrong system size or quote | **P0 (MVP)** |
| **T-003 / T-004** | Draft Track C & missing-doc requests | Daily / Weekly | 1–2 h/wk + 20–30 min/wk (David) | High | High | `AUTOMATION_WITH_APPROVAL` | Salesforce status + Outlook/SMS | User approves & sends | Wrong customer contacted | **P0 (MVP)** |
| **T-011 / T11** | Post-meeting proposal recap & assembly | Per meeting | 1–2 h/wk (David); 15–35 min/use (Ivan) | High | High | `AUTOMATION_WITH_APPROVAL` | Proposal PDF, Outlook/SMS | User approves & preserves disclaimers | Compliance/pricing error | **P0 (MVP)** |
| **T-005** | Flag Stage-4 deals stuck >14 days | Daily | 30 min/wk (David) | Medium | High | `FULL_AUTOMATION` (flag only) | Salesforce CSV / read-only | None (internal flag only) | False-positive alert | **P0 (MVP)** |
| **T-015** | Follow-up call reminders & queue | Daily | 30–60 min/wk (David) | Medium | High | `FULL_AUTOMATION` | Internal queue / Calendar | User sets/snoozes | Missed follow-up call | **P1 (Next)** |
| **T-014 / T13** | Individual prospect follow-up & objection drafts | Daily | 30–60 min/wk (David); 4–12 min/use (Ivan) | High | High | `AUTOMATION_WITH_APPROVAL` | Thread context, latest PDF | User approves & sends | Off-tone or inaccurate claim | **P1 (Next)** |
| **T-002** | Open Salesforce case triage & draft asks | Daily | 20–40 min/wk (David) | Medium | Medium | `AI_ASSISTED_MANUAL` | Salesforce Cases (read-only) | User responds in Salesforce | Delayed operations resolution | **P1 (Next)** |
| **T-006 / T16** | Post-sale project tracking (Stages 5–8) & handoff | Weekly | 1 h/wk (David); 5–15 min/use (Ivan) | Medium | Medium | `AUTOMATION_WITH_APPROVAL` | Salesforce + Operations channel | User confirms handoff | Incomplete site/AHJ package | **P2 (Future)** |
| **T-016** | Bulk SMS outreach campaigns | Per campaign | 3–5 h/campaign (David) | High | Low-Med | `AUTOMATION_WITH_APPROVAL` | Sanctioned SMS gateway + TCPA opt-out | Per-batch user approval | **High:** TCPA / spam violation | **P2 (Future)** |
| **N/A** | Contract signing, pricing overrides, CRM writes | As needed | N/A | N/A | N/A | `MANUAL_ONLY` | N/A | Direct human execution | Legal/financial liability | **Never Automate** |
