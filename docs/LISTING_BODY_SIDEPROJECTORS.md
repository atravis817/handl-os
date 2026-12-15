# SideProjectors listing body — market-ready (paste this)

handl-os closes the gap between "proposal sent" and "next touch" — where high-ticket home-services deals quietly die. It is a working multi-tenant sales follow-up OS for residential solar, roofing and HVAC teams (5–50 reps): stale-pipeline truth, disciplined follow-up, and audited send authority on top of the CRM you already use. Not a CRM replacement.

WHAT IT DOES
- Stale-pipeline truth: Last-Activity staleness, per-rep lists, roster filters, .xlsx/.pdf exports
- Disciplined follow-up: proposal composer (payment-led playbook, PDF attachment), Signoff Queue, one-push Approve+Send, chained nudges
- Audited send authority: templates-only auto-send, hash-chained audit, STOP/START opt-outs, quiet hours, CAN-SPAM footer + unsubscribe
- Multi-tenant orgs: owner/manager/rep roles, invites, industry packs (solar_residential, roofing_hvac, general_b2b)
- Integrations (code-complete, keys optional): Salesforce & HubSpot read-only sync, Stripe billing + billing portal, Resend email & Twilio SMS wiring (sends stay mock until you add keys), multi-provider LLM routing (OpenAI, Anthropic, Gemini, Grok)
- Chrome extension (MV3) included in the repo for in-browser workflow capture

LIVE SELF-SERVE DEMO
- URL: https://handl-os-production.up.railway.app
- Owner view: demo.owner@handl-os.test / DemoPassw0rd!23
- Rep view: demo.rep@handl-os.test / DemoPassw0rd!23
- Both active Pro with a seeded pipeline (60 opportunities, stale report, proposal follow-ups)
- Public signup requires 6-digit email verification (working security feature)

VERIFIED TECHNICAL CONDITION (v2.2.7)
- 490/490 automated tests passing (strict warnings-as-errors)
- Security: 0 High Bandit findings, 0 PII across the full git history (scrubbed and verified), CSP script nonces, PBKDF2 600k, secrets sealed at rest, hashed API/site tokens, brute-force lockout
- Ultra-low burn: single Docker container (~$10/mo on Railway), zero-dependency Python stdlib + SQLite WAL — no supply chain to babysit
- Clean multi-table tenant deletion; role-based access (owner/manager/rep/field-tech)

WHAT'S INCLUDED IN THE SALE
- 100% of the IP: full private git repo (backend, frontend, Chrome extension, Dockerfile, CI, 490-test suite)
- Buyer data room (17 docs): ARCHITECTURE, DEPLOY, SECURITY, FEATURES (honest matrix), VERIFICATION_REPORT (16-gate receipts), HANDOFF_FOR_ACQUIRER (accounts + secrets checklist), legal templates
- Live Railway deployment configuration + environment templates
- Demo seed script (rebuilds the synthetic demo in seconds)
- 14 days of post-close technical handoff support

FINANCIALS & REASON FOR SELLING
- Pre-revenue ($0 MRR) — built to sell-ready state and verified end to end; a clean slate for an operator who wants to own the go-to-market
- Operating cost: ~$10/mo hosting
- Moving on to another venture; a clean year-end IP transfer is the goal
- Asking $8,500 USD (open to serious offers). Seller verified on Escrow.com for a fast, safe closing.
