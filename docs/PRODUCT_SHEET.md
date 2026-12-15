# handl-os — Product sheet

**One line:** handl-os is the follow-up operating system for home-services
sales teams — stale-pipeline truth, one-push proposal follow-ups, and audited
send authority so nothing goes out that a human did not approve.

## Problem

Deals die in the gap between "proposal sent" and "next touch." Reps lose track
of who went stale, managers cannot see what was actually said to a customer,
and compliance (TCPA, CAN-SPAM, quiet hours) lives in a spreadsheet nobody
updates. handl-os closes that gap without pretending to replace the CRM.

## Who it is for

| Buyer | Why they care |
|---|---|
| Residential solar sales orgs (5–50 reps) | High-ticket proposals go quiet; one recovered deal pays for months of the tool |
| Home-services / roofing / HVAC teams | Quote follow-up discipline without a new CRM |
| Sales managers & owners | Per-rep stale lists, audit trail of every send, quiet-hours and opt-out control |
| Compliance-aware operators | CAN-SPAM footer + unsubscribe on commercial mail; TCPA STOP/START; hash-chained send log |

Not aimed at: enterprise CRM replacement, marketing automation suites, or
teams that want unattended blast email.

## ROI math (illustrative — replace with your numbers)

Assumptions for a 5-rep residential solar team:

- 40 open opportunities per rep, 25% go stale each month → **50 stale deals/mo**
- 20% of a rescued stale deal close → **10 extra closes/mo**
- Average gross profit per close: **$2,500**
- Monthly recovered profit: **10 × $2,500 = $25,000**
- handl-os pilot cost: **$1,000–1,500/mo** + one-time $1,500 setup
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

## Included

- Stale-pipeline report (Last-Activity staleness, blank-activity pass, cleanup rules)
- Per-rep `.xlsx` / `.pdf` exports
- Proposal follow-up composer + one-push Approve+Send (send authority)
- Send-authority policy (human approve default; hash-pinned auto-send optional)
- TCPA / CAN-SPAM controls (STOP/START, quiet hours, unsubscribe footer)
- Sequences / nurture with stop-on-reply
- Read-only Salesforce + HubSpot OAuth sync (no CRM writes)
- Multi-seat orgs (owner / manager / rep), invites, industry packs
  (`solar_residential`, `roofing_hvac`, `general_b2b`)
- Hash-chained audit log; mock sends labeled **"Test mode — not delivered."**
- Email/password auth + OAuth login (Google/Microsoft) when client ids are configured
- Email support during the pilot

## Not included (do not claim)

- Guaranteed inbox placement or SMS delivery (needs your Resend/Twilio keys
  and a verified sending domain; otherwise sends are labeled mock)
- CRM write-back / two-way sync (read-only by design)
- Gmail/Graph reply detection
- Voice coaching scoring (flagged off)
- Catalog connectors beyond Salesforce/HubSpot (labeled **Coming soon**)
- SSO/SAML (copy-only staged flag)
- Custom integrations and SLAs beyond the pilot support line

## Screenshots (placeholders)

Capture against a seeded demo org before any buyer walkthrough — see
[DEMO_PACKAGE.md](DEMO_PACKAGE.md). Keep every name synthetic
(`example.com` / `555-01xx`).

| Placeholder | Screen | What to show |
|---|---|---|
| `docs/screenshots/01-movement.png` | Movement | Trust surface: needs-you lane, approvals, sends, honest `authority_state` |
| `docs/screenshots/02-mission.png` | Mission (calm surface) | One daily prompt lane, one-push actions inline |
| `docs/screenshots/03-stale-report.png` | Stale pipeline | Last-Activity list, filters, roster exclusions |
| `docs/screenshots/04-stale-export.png` | Stale export | Per-rep `.xlsx` / `.pdf` download |
| `docs/screenshots/05-proposal-draft.png` | Proposal follow-up | Facts-only draft, attachment honesty, Approve+Send |
| `docs/screenshots/06-digest.png` | Daily digest | Single surface, audited vetoes |
| `docs/screenshots/07-owner.png` | Command Center (`/owner`, admin only) | Tenant / entitlement controls |

## Next step (CTA)

1. **Run the demo yourself** — [DEMO_PACKAGE.md](DEMO_PACKAGE.md) (`scripts/seed_demo.py`, ~10 minutes).
2. **Book the pilot** — commercial terms in [PILOT_OFFER.md](PILOT_OFFER.md)
   (60-day paid pilot, $1,500 setup + $1,000–1,500/mo).
3. **Diligence** — evidence in
   [VERIFICATION_REPORT.md](VERIFICATION_REPORT.md), posture in
   [NAMING.md](NAMING.md), transfer list in
   [HANDOFF_FOR_ACQUIRER.md](HANDOFF_FOR_ACQUIRER.md).

Contact: <owner email — fill in> · Company: <legal entity — fill in>
