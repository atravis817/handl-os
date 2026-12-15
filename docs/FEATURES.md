# handl-os — Feature matrix

Status per acceptance Gate 8: every row matches the code, flags, and tests.
No overclaims. "Operational" = works and is tested; "Beta" = shipped, still
settling; "Not included" = absent or hidden behind a flag.

**UI surface (v2.2.3) always shows:** Movement · Mission Control · Sign-Off
Queue · Inbox · Relay Helper · Pipeline & Stages · Opportunity Miner ·
Intake · Style · Tech Stack & Vault · Audit & Autonomy Log · Account & Billing ·
Command Center (admin only).

**Flag-gated UI:** Voice Coaching tab only when `voice_coach` is on
(`HANDL_FLAGS` or per-tenant flags; `entitlement.KNOWN_FLAGS` = `adoption_coach`,
`free_tier`, `roles_visibility`, `sso_copy`, `trial_banner`, `voice_coach`,
`whats_new`). Markers (`<!--IF:flag-->`) never reach the browser.

## Operational

| Feature | Notes |
|---|---|
| Stale-pipeline report | Last-Activity staleness (never Last Modified), blank-activity second pass, primary-contact join, cleanup rules (dupes, placeholder email, phone fallback, out-of-state flag), saved presets, roster with exclusions. Read-only — nothing written back to the CRM. |
| Per-rep export | `.xlsx` and `.pdf`, oldest-first, per-rep or all. |
| Proposal follow-up composer | Facts-only playbook email (payment-led, warranties, next-step ask, Spanish option), PDF attachment with honesty (body claims attachment only when real bytes exist), per-email approval, one-push Approve+Send, chained nudge draft. Missing core facts → `needs-you` gap with empty body (never a guess). |
| Template skeleton pinning | Typed facts + render verification; policy auto-send only on hash-pinned skeletons. Extra sentence / malicious fact blocked (tests). |
| Movement screen + daily digest | Itemized streams (needs-you, approvals, sends, stale chase) with honest `authority_state`/reversibility; digest with audited vetoes. |
| Send authority model | Draft-only default; human one-push; policy auto-send on hash-pinned templates with typed facts only. Per-agent scopes, blast-radius caps (persisted, fail-closed), flag-cycle sweep, hash-chained audit. Free-form text always `needs-you`. |
| Queue/policy send path | `POST /queue/{id}/send` → policy evaluate → caps → provider handoff. Provider resolved **fail-closed**: real Resend when `HANDL_RESEND_API_KEY` + `HANDL_EMAIL_FROM` set; mock only when `HANDL_ALLOW_MOCK_PROVIDERS=1`; otherwise `provider_not_configured` and nothing sent. |
| Delivery providers (Resend / Twilio) | Real adapters with `provider_id` recorded in audit; attachment honesty helper; SMS body caps. |
| TCPA / quiet hours | SMS opt-out registry (STOP/START webhook), quiet-hours gate (`HANDL_SMS_UTC_OFFSET_MINUTES`). |
| CAN-SPAM (commercial email) | Sequence/nurture outreach carries sender identity, physical postal address field, and a working unsubscribe (`GET/POST /unsubscribe` HMAC token → `EmailOptoutStore`; commercial sends refuse opted-out recipients; `List-Unsubscribe` header on Resend sends). **One-to-one proposal follow-up and nudge emails are transactional** (they answer a specific customer interaction) and do not carry the commercial footer. |
| Webhooks | `/webhooks/twilio`, `/webhooks/resend` — HMAC-verified bounce/complaint/STOP ingestion into existing complaint signals. Bad signatures rejected **403**. Inbound Twilio STOP/START attribute the tenant by outbound provider_id, with fallback to the phone we last messaged. |
| Auth | Email/password signup, 6-digit verification before trial, sessions (HttpOnly/SameSite/Secure), lockout, role gates (owner/manager/rep/field-tech), reserved admin email. |
| OAuth login (Sign in with Google/Microsoft) | **Operational (v2.2.6)** when client ids are configured: PKCE S256, single-use state, link/create by provider-verified email. Buttons honestly show **"Coming soon"** until ids are set. Data-connection OAuth (Salesforce/HubSpot) is separate. |
| Stale re-engagement auto-enroll | Feeds sequences; first touch holds honestly at `needs-you` unless policy allows. |
| Intake | Voice/photo/template deal context, sealed at rest (`token_seal`), retention purge, `read_pii` gate. |
| Multi-seat orgs + packs | Org tables, invites (+ accept link), last-owner lockout guard, industry packs (`solar_residential`, `roofing_hvac`, `general_b2b`). |
| CRM read-only sync | Salesforce + HubSpot: OAuth (PKCE S256) + token refresh, per-org cursors, hourly scheduler job, **Sync now**. Import is read-only; no CRM writes. Other catalog connectors are labeled **Coming soon** in the UI. |
| Chrome extension Bearer import | Manifest v3, narrow CRM/mail host matches, `chrome-extension://` IDs pinned via `HANDL_EXTENSION_IDS` (CSRF carve-out), per-tenant API key (Bearer, no cookies). Options page. Bookmarklet retired. |
| Scheduler daemon | `HANDL_SCHEDULER=1`: 60s idempotent ticks — due sequence steps, daily digest email, proposal nudge chain, hourly CRM sync. |
| Billing | Stripe checkout, subscriptions, **real billing portal** (`/billing/portal`), cancellation survives restart (tested), seat limits. |
| AI credits | Platform key (`HANDL_PLATFORM_OPENAI_KEY`) enables the credit meter (`/account/credits`); otherwise bring-your-own key with honest copy. |
| Ops | Off-box S3-compatible backup (optional), boot data-dir guard, complete tenant deletion, admin surfaces with bearer/scoped-token auth. |

## Beta (shipped, settling)

| Feature | Notes |
|---|---|
| Style learning | Learns from approved/sent drafts to shape tone and sign-off. |
| Proposal chain nudges | 3-day follow-up chain after a send (scheduler-driven when enabled). |
| Org packs UI | Backend packs landed; per-pack UI copy still polishing. |
| One-push UI provider wiring | Approve+Send (email) and one-push SMS in the **default server wiring** use the mock provider singletons (`mock_email` / `mock_sms`, labeled in audit). **UI honesty is closed:** every send response carries `test_mode` / `delivered`, and the UI shows **"Test mode — not delivered."** on mock sends. The fail-closed resolver (real Resend/Twilio) is live on the queue/policy/`_send_outreach` path; pointing the one-push handlers at that resolver is a small, planned wiring change. |

## Not included (do not claim)

| Feature | Reality |
|---|---|
| Guaranteed real email/SMS delivery end-to-end | Without Resend/Twilio keys + a verified sending domain, sends are mock (labeled) or fail closed. Nothing claims delivery without a real `provider_id`. See Beta row for one-push wiring. |
| Voice Coaching | Hidden behind the `voice_coach` flag (D6). `/voice/analyze` is not a real scorer. |
| Live CRM write-back / two-way sync | Sync is read-only. Opportunity intake for the stale report is Salesforce-style CSV (or the read-only connector sync). |
| Gmail/Graph reply detection | Not included. |
| ServiceTitan / JobNimbus / Roofr / Aurora / other catalog sync | Labeled **Coming soon** in Tech Stack & Vault. |
| SSO / SAML (`sso_copy` flag) | Copy-only staged flag; no IdP integration. |

## Pricing vs enforcement

Trial: 14 days Pro (after email verification). Free tier = read + limited
triage (`free_tier` flag / `entitlement.FREE_TRIAGE_DAILY_LIMIT`). Pro gates:
queues, Relay, sequences, agent writes, exports, policy-send. Seats enforced
per plan at invite time. The pricing page must mirror `entitlement.py` — if a
claim is not enforced there, it is not real.

## Known honesty gap (tracked)

**UI half closed (2026-12-15).** Send responses include `test_mode` /
`delivered` / `delivery_label` (see `delivery_providers.test_mode_fields`), and
the UI toast says **"Test mode — not delivered."** whenever a mock provider
handled the send. A mock send can no longer read as real delivery.

**Backend half still open.** HTTP one-push handlers pass the mock provider
instance explicitly (`handl_backend/server.py` around the `_pf_send` /
`one_push_approve_send_sms` calls). Real delivery for those two buttons requires
either (a) passing `provider=None` so `resolve_email_provider()` /
`resolve_sms_provider()` run, or (b) assigning the resolved instance onto
`runtime.email_provider` / `sms_provider` at boot. The queue/policy path already
resolves correctly.
