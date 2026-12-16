# Acquisition listing — handl-os (full product sale)

## Demo access (self-serve)
- **URL:** https://handl-os-production.up.railway.app
- **Owner login:** demo.owner@handl-os.test / DemoPassw0rd!23
- **Rep login:** demo.rep@handl-os.test / DemoPassw0rd!23
- Both are active Handl Pro with a seeded synthetic pipeline (stale report + proposal follow-ups).
- Sign in → Movement tab → Mission → Pipeline → Stale pipeline report → Proposal follow-up → Audit.
- Public signup requires 6-digit email verification (security feature, working).


## Title

**handl-os — Sales follow-up OS for home-services teams (Python/SQLite, live SaaS, Stripe billing)**

## Tagline (60 chars)

The follow-up OS for home-services sales — nothing goes out unapproved

## Category

B2B SaaS · Sales tools · Home services / vertical SaaS · Micro-SaaS

## TL;DR

Selling **100% of handl-os**, a working multi-tenant SaaS for residential
solar / roofing / HVAC sales teams. Live production app, clean stdlib Python
codebase, Stripe subscriptions, buyer data room, and a full acquirer handoff
checklist. Priced to sell — the owner is moving on to other work.

## What it is

handl-os closes the gap between *"proposal sent"* and *"next touch"* — where
high-ticket home-services deals quietly die.

It is **not** a CRM replacement. It sits on top of Salesforce/HubSpot
(read-only sync) and gives sales managers the three things they actually need:

1. **Stale-pipeline truth** — who went quiet, why, per-rep lists, exports
2. **Disciplined follow-up** — proposal composer, sequences, one-push Approve+Send
3. **Audited send authority** — hash-chained log, quiet hours, opt-outs, TCPA/CAN-SPAM controls

## Why a buyer should care

- **Real product, not a deck.** ~36K LOC Python + vanilla JS, 490 tests green,
  zero pip dependencies (stdlib + SQLite). Cheap to run (one Railway service).
- **Honest by design.** Every claim in the UI is enforced in `entitlement.py`.
  Mock sends are labeled "Test mode — not delivered." No vapor features.
- **Vertical wedge.** Solar / roofing / HVAC sales orgs (5–50 reps) where one
  recovered deal pays for months of the tool. Industry packs:
  `solar_residential`, `roofing_hvac`, `general_b2b`.
- **Compliance as a feature.** Hash-chained audit, send fences, STOP/START,
  quiet hours, unsubscribe — the spreadsheet nobody updates, built in.
- **Transfer-ready.** Data room, verification report, acquirer handoff
  (accounts, domains, secrets checklist), demo seed script, pilot offer.

## What's included

- Full source (`main` branch) + tests + docs data room
- Production deployment (Railway project + service). Domain: none held — buyer-side acquisition (handl-os.com available)
- Stripe product / payment link / webhook wiring
- Chrome extension (Manifest v3, Bearer import)
- Demo seed script + buyer demo package
- Acquirer handoff checklist (what to rotate, what to transfer)
- Optional: pilot customer pipeline / offer templates (commercial, not shipped)

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python stdlib `ThreadingHTTPServer` + SQLite (WAL) |
| Frontend | Vanilla JS / HTML / CSS in-app (PWA) |
| Auth | Email/password + 6-digit verification, PBKDF2, lockout, roles (owner/manager/rep/field-tech) |
| Integrations | Salesforce + HubSpot OAuth (read-only), Resend email & Twilio SMS wiring (mock sends until keys are added) |
| Billing | Stripe checkout, subscriptions, billing portal |
| Infra | Railway (single service), optional S3-compatible backups |
| Tests | `python3 handl_backend/test_handl.py` — 490 OK |

## Live app

`https://handl-os-production.up.railway.app/`

Demo walkthrough: `docs/DEMO_PACKAGE.md` (seed script, ~10 minutes).

## Pricing model (current)

| Item | Amount |
|---|---|
| Pilot setup (one-time) | $1,500 |
| Pilot subscription | $1,000–1,500 / month (by seats + pack) |
| Trial | 14 days Pro after email verification |
| Free tier | Read + limited triage (enforced) |

Adjust freely — pricing is config in `entitlement.py`.

## Metrics (fill before listing)

> Replace these with real numbers from Stripe + Railway before publishing.
> Buyers discount anything unverified.

| Metric | Value |
|---|---|
| MRR | $0 (pre-revenue) |
| Paying tenants | 0 (pre-revenue) |
| Trial / free accounts | demo accounts only |
| Monthly active seats | 0 (pre-revenue) |
| MoM growth | N/A (pre-revenue) |
| Infra cost / month | ~$10 (Railway) |
| Age of product | ~2 months |
| Hours/week to maintain | ~2–4 (light support) |

## Why selling

Owner is a solo builder moving to other work. Product is complete enough to
run itself with light support; a buyer can grow it vertically or fold it into
a larger home-services suite. No fire sale story — clean exit.

## Price

**$____ OBO** (suggest: 2–4× annual profit if revenue exists; asset value if pre-revenue)

Open to: outright sale, earn-out, or transition support (30 days included).

## Deal structure

- Asset purchase (see `docs/legal/ASSET_PURCHASE_AGREEMENT.md` draft)
- Includes: code, domain, live deploy, Stripe setup, docs, extension listing (if any)
- Excludes: personal consulting history, any third-party client data (scrubbed)
- Owner available 30 days for handoff; secrets rotated before close

## Diligence package (data room, under NDA)

`docs/DATA_ROOM_INDEX.md` — architecture, features (honest matrix),
verification report, security posture, secret-rotation checklist, pilot offer,
demo package, handoff checklist.

## Contact

**Via marketplace listing inbox** (SideProjectors / AcquireBase) — fastest route
to the seller. A direct email is added to the data room at deal time; no
personal address is published. (Decision 2026-12-15: no domain registration
for the sale; Resend sends stay mock until keys + a verified sending domain
exist.)

---

## Marketplace field cheat-sheet

**Acquire.com**
- Listing type: SaaS
- Monetization: Subscription
- TTM revenue / profit: fill or "pre-revenue"
- Tech stack: Python, SQLite, Vanilla JS, Stripe, Railway
- Reason for sale: Founder moving on
- Description: use TL;DR + What it is + Why a buyer + What's included
- Attachments: 2–4 product screenshots (seeded demo, synthetic names only)

**Tiny Acquisitions / IndieMaker**
- Short version: TL;DR + price + "DM for data room"
- Tags: saas, sales, home-services, python, stripe

**Reddit (r/SaaS, r/acquisitions, r/Entrepreneur)**
- Title: "Selling handl-os — follow-up OS for home-services sales teams (live SaaS, Stripe, Python stdlib)"
- Body: TL;DR + Why selling + Price + "data room under NDA"

**X / Indie Hackers**
- Thread: 1) what it is 2) demo GIF 3) stack 4) metrics 5) price 6) DM

---

## Posting checklist (before you go live)

1. [ ] Fill the Metrics table with real Stripe/Railway numbers
2. [ ] Set a price (or "OBO / make offer")
3. [ ] Confirm PII scrub is done (item 33) — **no listing until scrub is complete**
4. [ ] Confirm OAuth secrets rotated (D8) before sharing any admin access
5. [ ] 3–6 demo screenshots, synthetic data only (`example.com`, `555-01xx`)
6. [x] Contact route chosen: marketplace inbox (no personal email published; domain skipped 2026-12-15)
7. [ ] Data room stays private until NDA — never attach the full zip publicly
