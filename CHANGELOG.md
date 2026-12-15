# Changelog

All notable changes from v2.1.6 onward. Version marker: `HANDL_VERSION` in
`handl_backend/server.py`.

## v2.2.7 (2026-12-15)
- Complete tenant deletion (`purge_tenant_everywhere`) now purges `organizations`,
  `org_members`, `org_invites`, and orphaned single-org user/session/identity rows.
- Svix/Resend webhook signature verification (`verify_svix_signature`) now
  Base64-decodes standard `whsec_<base64>` signing keys and parses space-delimited
  multi-signature headers per the Svix spec.
- One-push Proposal Email, one-push SMS, and Scheduler daily digest now resolve
  live `ResendEmailProvider` / `TwilioSmsProvider` via `active_email_provider()` /
  `active_sms_provider()` whenever credentials are configured.
- CRM-synced pipelines (`ingest_pipeline_csv`) now persist via
  `save_pipeline_snapshot` across restarts; `Scheduler.tick()` releases the DB
  write lock before outbound network sync/digest calls; `SmsOptoutStore` and
  `HandlRuntime._conn` share `db.connection()`.
- Added `can_spam.py` env vars to `.env.example` and aligned Intake/Security/Handoff
  documentation with verified `v2.2.7` state.

## v2.2.6 (2026-12-15)
- Full OAuth login (Google/Microsoft) in the auth modal: PKCE S256 + single-use
  state (replay bug fixed), account link/create by provider-verified email,
  personal org + trial for new accounts. Email/password path unchanged.
- Account security controls: list login methods, disconnect OAuth login
  (requires a password first if it is the only method), self-service set
  password, sign-out-all.
- Honest UI: Google/Microsoft sign-in buttons show "Coming soon" until client
  ids are configured; "Sign in with ..." only when real.
- Independent marketability verification (gates 0-15) with evidence in
  docs/VERIFICATION_REPORT.md.
- Buyer/market package: docs/NAMING.md (handl-os name posture), drop-ready
  PRODUCT_SHEET.md, finalized PILOT_OFFER.md (+ DPA stub refs), DEMO_PACKAGE.md,
  DATA_ROOM_INDEX.md, acquirer handoff refresh.

## v2.2.5 (2026-12-15)
- CAN-SPAM for commercial (sequence/nurture) email: sender identity, physical
  postal address field, working unsubscribe (`GET/POST /unsubscribe` with HMAC
  token, `EmailOptoutStore` refuse-on-send, `List-Unsubscribe` header).
  One-to-one proposal follow-ups and nudges stay transactional (no commercial
  footer).
- Twilio inbound STOP/START tenant attribution falls back to the phone we last
  messaged (inbound MessageSid is not our outbound provider_id).
- Bad Twilio/Resend webhook signatures now reject with **403** (checklist).
- Template pin render checks strip a recognized commercial footer so auto-send
  still matches the pinned skeleton.

## v2.2.4 (2026-12-15)
- Mission Control becomes one calm daily surface (UI-12): single needs-you
  lane as the only prompt surface, one-push actions inline, calmer hero chips.

## v2.2.3 (2026-12-14)
- Honest UI pass: flag-gated Voice Coaching tab (`voice_coach`; `/voice/analyze`
  is not a real scorer), real Stripe billing portal.
- Integration catalog honesty: Salesforce/HubSpot show **OAuth · read-only sync**;
  every other connector is labeled **Coming soon** (no fake "connected" claims).

## v2.2.2 (2026-12-14)
- AI credits honesty: platform-key meter enforced when
  `HANDL_PLATFORM_OPENAI_KEY` is set; bring-your-own-key copy; Gemini header.
- Scheduler daemon (`HANDL_SCHEDULER=1`): due sequence steps, daily digest
  email, proposal nudge chain (60s idempotent ticks).
- Read-only Salesforce/HubSpot CRM sync: OAuth token refresh, per-org cursors,
  hourly scheduler job, **Sync now**. No CRM writes.
- Extension Bearer-key import shipped: CSRF carve-out for pinned
  `chrome-extension://` IDs (`HANDL_EXTENSION_IDS`), options page, bookmarklet
  retired. Manifest v3, narrow CRM/mail host matches.

## v2.2.1 (2026-12-14)
- Session context (user_email, org_id, role) + org invites + industry-pack API.
- Multi-seat orgs store + tenant migration (email→org_id, with backup file).
- Industry packs + org tables + last-owner self-lockout guard.
- Shared SQLite db layer with migrations, durable runtime state, threaded HTTP.
- IntegrationManager JSON sidecars → SQLite (one-time import).
- Optional S3-compatible off-box backup (stdlib SigV4).
- Phase 4 residual org-key mismatches fixed (8 failures → green).
- `delivery_providers` (Resend/Twilio) fail-closed + attachment honesty
  (`provider_not_configured` never silently falls back to mock in production).
- Twilio/Resend webhooks, SMS opt-outs (TCPA), quiet hours.
- Template skeleton pinning (typed facts, render verification; extra-sentence
  and malicious-fact blocks).
- Phase 5 delivery/provider/template tests + version marker 2.2.1.

## v2.2.0 (2026-12-14)
- Marketability Phase 1+2: PII scrub (client artifacts out of tree and
  history), sealed AI/integration keys at rest, hashed API/site tokens,
  email verification before trial (`HANDL_REQUIRE_EMAIL_VERIFY`),
  `/health/egress` locked, GET mutation routes 405, complete tenant purge,
  401 for signed-out posts, CSP delegated handlers (no `script-src-attr`),
  password-constant cleanup, bandit triage in SECURITY.md.
- Git history sanitized (client-identity terms removed; verified 0 hits).
- Verification report + Gate 13 legal drafts + sending-domain checklist.

## v2.1.6 (2026-12-14)
- Real hold on missing `authority_state` in stale re-engagement (no send
  without a valid decision state) + regression test.

## v2.1.5 (2026-12-14)
- Exception-only daily digest with audited vetoes.

## v2.1.4
- Movement mini-render polish: honest hero chips, needs-you lane, light/dark.

## v2.1.3
- Intake PII/media sealed at rest, per-tenant retention purge + audit,
  `read_pii` gate.

## v2.1.2
- Stale-pipeline re-engagement auto-enroll feeds sequences automatically
  (draft-only holds).

## v2.1.1
- Version marker for the send-authority sweep family (live `/health`).

## v2.1.0 (2026-12-13)
- Policy send authority enabled (templates-only): pinned templates send under
  `authority_state=auto`; free-form refused; caps fail-closed; complaint
  demotion; flag-cycle sweep revokes send grants when authority is off.

## v2.0.0 (2026-12-13)
- Vision end-scope: sealed intake, style learning, template fill, human
  one-push SMS, continuous inflow; Movement screen + draft-only autopilot;
  authority layer foundation (scopes, policy, caps, audit).

## v1.27.0
- Movement screen + draft-only autopilot.

## v1.26.0
- Stale pipeline report (vertical home-services procedures productized):
  Last-Activity staleness, blank split, contact join, cleanup rules,
  presets + roster, per-rep xlsx/PDF, draft-only outreach handoff, voice
  filters.

## v1.25.1
- Enterprise upgrade (Phases A-C) + security P1 fixes (site-token intake-only,
  free-tier gates).

## v1.21.x
- Token seal at rest, CSP script nonces, non-root Docker, password floor 12,
  session rotation, security hardening HSEC-01..12.
