# HANDL OS — Feature matrix

Status per acceptance Gate 8: every row matches the code and the tests. No
overclaims. "Operational" = works and is tested; "Beta" = shipped, still
settling; "Not included" = absent or hidden behind a flag.

## Operational

| Feature | Notes |
|---|---|
| Stale-pipeline report | Last-Activity staleness, blank-activity second pass, contact join, cleanup rules (dupes, placeholder email, phone fallback, out-of-state flag), saved presets, roster with exclusions. Read-only. |
| Per-rep export | .xlsx and .pdf, oldest-first, per-rep or all. |
| Proposal follow-up composer | Facts-only playbook email, payment-led, PDF attachment with honesty (body claims attachment only when present), per-email approval, one-push Approve+Send, chained nudge draft. |
| Movement screen + daily digest | Itemized streams (needs-you, approvals, sends, stale chase), honest `authority_state`/reversibility, digest with audited vetoes. |
| Send authority model | Draft-only default; human one-push; policy auto-send on hash-pinned templates with typed facts only. Per-agent scopes, blast-radius caps (persisted, fail-closed), flag-cycle sweep, hash-chained audit. Free-form text always needs-you. |
| Auth | Email/password signup with 6-digit verification before trial, sessions (HttpOnly/SameSite/Secure), lockout, role gates (owner/manager/rep/field-tech). |
| Stale re-engagement auto-enroll | Feeds sequences; first touch holds honestly at needs-you unless policy allows. |
| Intake | Voice/photo/template deal context, sealed at rest (`token_seal`), retention purge, `read_pii` gate. |
| Multi-seat orgs + packs | Org tables, invites, last-owner lockout guard, industry packs (`solar_residential`, `roofing_hvac`, `general_b2b`). |
| Billing | Stripe checkout, subscriptions, cancellation survives restart (tested), seat limits. |
| Ops | Off-box S3-compatible backup (optional), boot data-dir guard, complete tenant deletion, admin surfaces with bearer auth. |

## Beta (shipped, settling)

| Feature | Notes |
|---|---|
| Style learning | Learns from approved/sent drafts to shape tone. |
| Proposal chain nudges | 3-day follow-up chain after a send. |
| Org packs UI | Backend packs landed; UI copy per pack still polishing. |
| Scheduler-driven ticks | Sequence advance / digest hour / nudges (`HANDL_SCHEDULER`). |

## Not included (do not claim)

| Feature | Reality |
|---|---|
| Real email/SMS delivery | Mock senders until provider keys + a verified sending domain exist (Resend/Twilio wiring is designed and gated; `HANDL_RESEND_API_KEY`/`HANDL_TWILIO_*` absent = mock). UI/audit label mock sends; nothing claims delivery without a real `provider_id`. |
| OAuth login (Sign in with Google/Microsoft) | Not implemented. The 4 configured connectors (Salesforce, HubSpot, Google, Microsoft) are **data-connection** OAuth only. Login is email+password. |
| Voice Coaching tab | Hidden behind a flag (D6). `/voice/analyze` is not a real scorer. |
| CRM auto-sync (Salesforce/HubSpot import) | Connectors authorize; opportunity import is CSV-driven (the stale report accepts Salesforce exports). Live SOQL/CRM-v3 sync is roadmap, not shipped. |
| AI credits metering | Stub unless `HANDL_PLATFORM_OPENAI_KEY` is set; otherwise bring-your-own-key. |
| Chrome extension Bearer import | Extension exists (narrow host matches); Bearer-key import is roadmap. Current import is in-app CSV/paste. |
| Gmail/Graph reply detection | Not included. |

## Pricing vs enforcement

Trial: 14 days Pro (after email verification). Free tier = read + limited
triage. Pro gates: queues, Relay, sequences, agent writes, exports,
policy-send. Seats enforced per plan at invite time. The pricing page must
mirror `entitlement.py` — if a claim is not enforced there, it is not real.
