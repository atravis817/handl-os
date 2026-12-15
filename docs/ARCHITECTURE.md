# HANDL OS — Architecture

Single-process Python 3.9+ stdlib server. No runtime pip dependencies.

## Shape

```
Browser (inline INDEX_HTML, nonced CSP)
   │  HTTPS, session cookie / admin bearer
   ▼
handl_backend/server.py        HTTP router + UI + policy send path
   │
   ├── authority.py            scopes, policy engine, caps, hash-chained audit
   ├── auth_store.py           PBKDF2 600k creds, sessions, lockout, verify codes
   ├── entitlement.py          tenants, plans, roles, API/site tokens (hashed)
   ├── approval_queue.py       draft → approve → send queue (human one-push)
   ├── proposal_followup.py    playbook composer, one-push email, nudge chain
   ├── stale_pipeline.py       CSV → stale report, exports (xlsx/pdf)
   ├── autopilot.py            stale auto-enroll, draft-only chains
   ├── movement.py / digest.py trust-surface streams + exception digest
   ├── sequences.py            enrollment + steps (drafts; sends only via policy)
   ├── intake_media.py         sealed media (token_seal) + retention purge
   ├── style_profile.py        tone learning from approved drafts
   ├── templates/template_fill.py  fact fill + disclaimer lock
   ├── delivery_providers / outbound  send adapters (mock default; Resend/Twilio via env)
   ├── token_seal.py           encrypt-then-MAC sealing (seal1:) for secrets at rest
   ├── integrations.py / oauth_client.py   connector OAuth (PKCE S256)
   ├── crm_sync.py             read-only Salesforce/HubSpot sync (cursors, hourly job)
   ├── triage.py / agents.py / sequences   agent registry, runs, dry-run
   └── db.py (shared SQLite)   one connection, WAL, write lock, migrations
```

## Data model (SQLite, tenant-scoped)

Every business table carries `tenant_id` (the org id; legacy rows migrated
from email keys). Core tables:

| Area | Tables |
|---|---|
| Auth | `users`, `sessions`, `verify_codes`, `login_attempts` |
| Tenancy/plan | `tenants`, `entitlements`, `api_keys` (hashed), `site_tokens` (hashed), `organizations`, `org_members`, `org_invites` |
| Work | `queue` (approval queue), `captured_rows`, `pipeline_snapshots`, `stale_reports`, `delivery_checklists`, `delivery_steps` |
| Sends/authority | `agent_scopes`, `agent_freeze`, `agent_rung`, `template_pins`, `cap_counters`, `policy_config`, `authority_audit` (hash-chained), `sequence_*`, `proposal_followups`, `media_intake`, `style_profiles`, `sms_optouts` |
| Billing | `billing_customers` (Stripe map), `webhook_events` (dedup) |
| Integrations | `integration_plugins`, `integration_state`, `integration_keys` (sealed), `oauth_pending`, `crm_sync_cursors` |
| Ops | `schema_migrations`, `admin_sessions`, `override_codes`, backup snapshots (file), `digest_veto_*` |

**Write discipline:** single writer via `db.write()` RLock; `PRAGMA
journal_mode=WAL`, `busy_timeout`, `foreign_keys=ON`. Background tasks
(scheduler ticks, media purge, backups) take the same lock.

## Request flow (example: policy send)

1. `POST /queue/{id}/send` — CSRF gate (Origin + Sec-Fetch-Site), session → tenant.
2. `evaluate_send_policy` at send time: flag, agent rung, scopes (no dual
   send), channel, **template pin (hash of skeleton+facts)**, recipient ==
   opportunity contact, caps.
3. Fail → `needs-you`/`gated`, audited `send_blocked`, no provider call.
4. Pass → `check_and_reserve_send_caps` (persisted, fail-closed) → audit
   `send_handoff_started` (reversible) → provider → audit `send_handed_off`
   (not reversible) → `mark_sent`.

Human one-push (`/queue/{id}/send_sms`, proposal Approve+Send) is the same
audit shape with `authority_state=human_approved` and no policy clause
requirement — the human is the authority. Nothing sends on any other path.

## Threading & state

- `ThreadingHTTPServer`, daemon threads; SQLite guarded by the write lock.
- Durable state (pipelines, stale reports, sessions, Stripe map, PKCE
  pending) lives in SQLite; in-memory caches are read-through.
- Scheduler (optional, `HANDL_SCHEDULER=1`): 60s idempotent ticks advance due
  sequence steps, send the digest at the org hour, run proposal nudges, and run
  the hourly read-only CRM sync. Same write lock as request handlers.

## Security invariants

- Secrets sealed at rest (`seal1:`); API/site tokens hashed; CSP nonces; CSRF
  on every POST; 401/403 fail-closed; complete tenant deletion; per-agent
  scopes + caps + flag-cycle sweep; hash-chained audit (verify tool in
  `authority.verify_audit_chain`).
- Full controls record: `SECURITY_KIT_HANDL.md` + `docs/VERIFICATION_REPORT.md`.
