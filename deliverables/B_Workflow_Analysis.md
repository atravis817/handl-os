# B. Workflow Analysis

## 1. End-to-End Sales Workflow Inventory
Synthesized from **Jose Ivan Rosario** (21 tasks/workflows) and **David Canela** (26 tasks, 14 workflows):

| Stage | Core Workflows | Trigger | Primary Tools | Human Involvement |
|---|---|---|---|---|
| **1. Lead Intake & Triage** | Lead matching, pipeline dashboard review (`T01`, `T02`, `T-001`) | New lead, morning routine, dated CSV/dashboard capture | Salesforce Opportunity Dashboard, Fielddesk, Grok/ChatGPT | Review "Do First" priority list |
| **2. Discovery & Bill Analysis** | Electric/gas bill & meter analysis, usage forecast (`T06`, `T07`) | Customer uploads bill/meter data | PDF/image bills, utility portals (O&R, ConEd, Central Hudson), ChatGPT/Fielddesk | Verify extracted kWh, rate, and planned loads |
| **3. Quoting & Proposal Prep** | Program/incentive verification, pricing/lease comparison, proposal assembly (`T09`, `T10`, `T11`, `T12`) | Qualified lead + verified usage | OneDRAW, LightReach (Palmetto), Sunnova, Enfin, proposal PDFs, NYSERDA | Approve pricing, preserve disclaimers, deliver quote |
| **4. Follow-Up & Outreach** | Post-meeting recap (`T-011`), individual follow-up (`T-014`, `T13`), bulk SMS outreach (`T-016`), call reminders (`T-015`) | Meeting logged, no-show, stalled quote, missed call | Outlook, iPhone Messages/SMS, WhatsApp, Grok/ChatGPT | **Mandatory:** User approves & sends all external messages |
| **5. Contracting & Post-Sale** | Resolve Track C items (`T-003`), chase missing docs (`T-004`), chase Stage-4 >14d stalls (`T-005`), open Salesforce cases (`T-002`), site/construction handoff (`T16`, `T-006`) | Contract signed, Track C flag, Stage-4 >14 days, new Salesforce Case | Salesforce Cases/Chatter, OneDoc, Operations channels, Post-Sale Tracker CSV | User sends customer asks, updates Salesforce, approves handoff |

## 2. Documented SOP vs. Observed Real-World Behavior

| Dimension | Documented / Idealized SOP | Observed Real-World Behavior | Root Cause of Discrepancy |
|---|---|---|---|
| **CRM & Email Integration** | Direct integration with Salesforce and Outlook | Employer blocks external connectors (VERIFIED). Reps export CSVs, take dashboard captures, and paste AI drafts into Outlook/iPhone. | Employer IT security policy + lack of Salesforce admin rights. |
| **Daily Check-Ins & Schedule** | Structured 9:14 AM / 1:14 PM weekday focus check-ins | David has not answered check-ins since mid-October (VERIFIED). Bot usage spikes 3–4 PM (42 reqs) and 10 PM–midnight (34 reqs) (OBSERVED). | Field reps work irregular hours (9 AM–7 PM+ ET, evenings, Sundays) and ignore rigid check-in prompts. |
| **AI Tooling** | Single unified assistant | David uses 4 separate Grok Bots (main, Solar Follow-ups, Post-Sale Tracker, Outreach) via voice (78) and chat (122); Ivan uses ChatGPT + Fielddesk. | Reps split contexts manually because no single workspace holds pipeline state + drafting + reminders. |
| **Compliance & Disclaimers** | Standard legal/financial disclaimers on all proposals | David requested disclaimers be removed from one customer proposal on Nov 23 (OBSERVED). | Friction in proposal formatting; lack of automated compliance guardrails. |
| **iMessage / Bulk SMS** | Automated SMS outreach | iMessage automation failed because registered device was a work PC, not Mac (VERIFIED). Bulk texting done manually. | Device mismatch + lack of sanctioned SMS platform with TCPA opt-out. |

## 3. Key Bottlenecks & Redundant Work
- **Double Data Entry:** Copying numbers from utility bill PDFs → spreadsheets/calculators → proposal tools → recap emails.
- **Context Fragmentation:** Pipeline state lives in Salesforce; drafts live in ChatGPT/Grok; actual sends happen in Outlook/iPhone; post-sale notes live in separate CSVs.
- **Unanswered Stalls:** 117 opportunities in Quote Prep (David) and 81 in Quote Prep (Ivan) create massive follow-up debt without automated aging alerts.
