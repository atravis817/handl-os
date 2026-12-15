# Handl OS — Product sheet

**One line:** Handl OS is the follow-up operating system for home-services sales
teams — stale-pipeline truth, one-push proposal follow-ups, and audited send
authority so nothing goes out that a human did not approve.

## Problem

Deals die in the gap between "proposal sent" and "next touch." Reps lose track
of who went stale, managers cannot see what was actually said to a customer, and
compliance (TCPA, CAN-SPAM, quiet hours) lives in a spreadsheet nobody updates.
Handl OS closes that gap without pretending to replace the CRM.

## What it does (operational today)

| Capability | Reality |
|---|---|
| Stale-pipeline report | Last-Activity staleness, cleanup rules, per-rep export (.xlsx/.pdf) |
| Proposal follow-up composer | Facts-only email, PDF honesty, per-email approval, one-push Approve+Send |
| Send authority | Draft-only default; policy auto-send only on hash-pinned templates with typed facts |
| Sequences / nurture | Due steps into Sign-Off Queue; stop-on-reply; CAN-SPAM footer on commercial sends |
| TCPA / quiet hours | STOP/START opt-out webhook, quiet-hours gate, email unsubscribe |
| CRM read-only sync | Salesforce + HubSpot OAuth sync (no CRM writes) |
| Multi-seat orgs | Owners / managers / reps, invites, industry packs (solar, roofing/HVAC, general B2B) |
| Audit | Hash-chained send authority log; mock sends labeled **"Test mode — not delivered."** |

## ROI math (illustrative — replace with your numbers)

Assumptions for a 5-rep residential solar team:

- 40 open opportunities per rep, 25% go stale each month → **50 stale deals/mo**
- 20% of a rescued stale deal close → **10 extra closes/mo**
- Average gross profit per close: **$2,500**
- Monthly recovered profit: **10 × $2,500 = $25,000**
- Handl OS pilot cost: **$1,000–1,500/mo** + one-time $1,500 setup
- **Payback: first month**, if even half the rescued volume lands

Even at 25% of that recovery the tool pays for itself. The honest claim is
*visibility and disciplined follow-up* — not guaranteed closes.

## Pricing

| Item | Amount |
|---|---|
| Pilot setup (one-time) | **$1,500** |
| Pilot subscription | **$1,000–1,500 / month** (by seats and pack) |
| Trial | 14 days Pro after email verification |

Enforcement lives in `entitlement.py` (seats, trial clock, free-tier triage
limit). If a claim is not enforced there, it is not real.

## Included in the pilot

- Onboarding call + industry-pack configuration
- Stale-pipeline import (CSV) or read-only Salesforce/HubSpot sync
- Proposal follow-up templates with your facts and signature
- Send-authority policy (human approve, or pinned-template auto-send)
- TCPA/CAN-SPAM controls (STOP/START, quiet hours, unsubscribe)
- Multi-seat org (owner/manager/rep) and audit log
- Email support during the pilot

## Not included (do not claim)

- Guaranteed inbox placement or SMS delivery (needs your Resend/Twilio keys
  and a verified sending domain; otherwise sends are labeled mock)
- CRM write-back / two-way sync (read-only by design)
- OAuth login (Google/Microsoft) — login is email + password
- Gmail/Graph reply detection
- Voice coaching scoring (flagged off)
- Catalog connectors beyond Salesforce/HubSpot (labeled **Coming soon**)
- SSO/SAML (copy-only staged flag)

## Next step

See `PILOT_OFFER.md` for the commercial terms and the data processing addendum
stub. Ask for the demo package (`scripts/seed_demo.py`) or a live walkthrough.
