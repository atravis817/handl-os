# Handl OS — Orca.dev Handoff

**Product:** Handl OS (*"You sell. Handl the rest."*)  
**Repo:** `/Users/at914/Desktop/Handl` (`origin/main`)  
**Live URL:** `https://handl-os-production.up.railway.app/` (version bar in-app; `/health.version`)  
**Command Center:** `https://handl-os-production.up.railway.app/owner`

## Architecture
Zero-dependency Python 3 + vanilla JS (`handl_backend/`):
- `server.py` — REST API, PWA, UI. Auth is browse-first: signup signs you in, Pro actions gate to Stripe. Owner override + Grant Pro in Command Center.
- `ai_client.py` — real OpenAI / Anthropic / Gemini / Grok via user API key (one-field connect). Templates always as fallback.
- `oauth_client.py` — OAuth2 catalog (24 apps: Salesforce, HubSpot, Google, Outlook, Zoho, ServiceTitan, finance, messaging). No API keys for end users. Admin registers client IDs once (`POST /oauth/apps`).
- `integrations.py` — no-API portal + CSV import; honest health (Connected / Needs re-auth after 14d).
- `entitlement.py` — tenants with `role` (owner/member), `member_days`, `expires_at`, delete.
- `approval_queue.py` — autonomous drafts + `followup_touch` cadence, feedback tickets.
- `triage.py` — deterministic triage + `deal_health` (HubSpot-style) + miner.

## Production (Railway)
- Project `cf50a120-8849-4641-9bed-cd4398e75647`, service `handl-os`, env `production`
- Headless deploy: Railway GraphQL `serviceInstanceDeploy(latestCommit: true)` with token at `~/.config/railway/token` (0600)
- Secrets at `~/.config/handl/secrets.env` (0600) — never print. Resend key at `~/.config/resend/api_key`.
- Bump `HANDL_VERSION` in `server.py` on every deploy.

## Billing (LIVE)
- Product Handl Pro $49/mo · Payment link `https://buy.stripe.com/28E28rg0e9hU4Eu2WT3ks00`
- Webhook `energetic-celebration` Snapshot, 7 events, secret in `HANDL_STRIPE_WEBHOOK_SECRET`

## Email (Resend, domain deferred)
- HTTP API (Railway blocks SMTP 587). Test sender only mails `sivartnala@gmail.com` until a domain is verified. Codes otherwise `delivery: admin`.

## Autonomous ops
- Triage submissions auto-approved (disclaimer lock). Follow-ups auto-queued.
- Felix (Orca bot) nightly 11pm EST: `GET /admin/feedback?status=open` → fix → redeploy → resolve tickets.

## Tests
`python3 -m unittest discover -s handl_backend` — 60 passing.

## User rules
- Never use `capitalcityroofing.net`. Simplicity/UX supersede all. No lost leads, no missed emails, no stale pipeline.
- Production DB: admin + real subscribers only.
