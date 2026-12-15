# HANDL OS — Security (current state)

Single accurate security document for the codebase as of **v2.2.7**
(`handl_backend/server.py` `HANDL_VERSION`). The historical finding log is
`/SECURITY_KIT_HANDL.md` (HSEC-01…13, dated 2026-12-11); this file supersedes it
for "what is true now". Acceptance receipts live in
[VERIFICATION_REPORT.md](VERIFICATION_REPORT.md).

## Disclosure contact

Report vulnerabilities **privately** to the Handl owner
(`HANDL_CONTACT_EMAIL` in deployment env; do not open public GitHub issues).
Include steps to reproduce and the affected endpoint. Target: acknowledge
within 3 business days. Never include live secrets or customer PII in a report.

## Threat model (short)

- Multi-tenant SaaS: tenants are org-scoped (`tenant_id`); cross-tenant reads
  are a disqualifier.
- Human-send-authority product: nothing transmits without a human one-push or a
  hash-pinned approved template. Free-form / AI text always waits in `needs-you`.
- Secrets at rest in one SQLite file on a mounted volume — protect the volume
  and the host.
- Browser SPA + optional Chrome extension (Bearer API key, no cookie auth).

## Controls (implemented)

### Auth & sessions
- Email/password signup; PBKDF2-SHA256 **600k** iterations, versioned hashes,
  rehash-on-login; password floor enforced at signup.
- 6-digit email verification (hashed codes, 15-minute expiry, 5 attempts) before
  Pro trial when `HANDL_REQUIRE_EMAIL_VERIFY=1` (production default).
- Session cookies: HMAC-signed, `HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS;
  session rotation on login; logout-all; login lockout (in-memory, trusted-proxy
  aware client key).
- Admin: separate `HANDL_ADMIN_EMAIL` + `HANDL_ADMIN_PASSWORD` login (1-hour
  scoped token) and a static `HANDL_ADMIN_TOKEN` bearer for scripts. Admin email
  is **reserved** at signup. `/owner` and `/admin/*` fail closed without admin.

### Request hardening
- CSRF: Origin allowlist (`HANDL_ALLOWED_ORIGIN`) + `Sec-Fetch-Site: cross-site`
  rejection on every POST. Stripe/Twilio/Resend webhooks authenticate by HMAC
  signature instead. Pinned `chrome-extension://` IDs (from `HANDL_EXTENSION_IDS`)
  get a narrow Bearer-import carve-out.
- GET-on-mutation routes return `405`. `/health/egress` requires admin.
- Headers: nonce-capable CSP (`script-src 'self'`, **no** `unsafe-inline` scripts,
  **no** `script-src-attr`), `frame-ancestors 'none'` / XFO `DENY`, `nosniff`,
  `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on authenticated JSON,
  HSTS on HTTPS.
- Body size caps; safe `Content-Length` parsing.

### Secrets at rest
- `token_seal` encrypt-then-MAC envelopes (`seal1:`) for OAuth tokens, AI keys,
  integration keys, intake PII. Key: `HANDL_TOKEN_KEY` (falls back to
  `HANDL_SESSION_SECRET` — set it explicitly before rotating the session secret).
- API keys and site tokens stored **hashed** (sha256 + `hmac.compare_digest`).
- Data dir `0700`, files `0600` at boot. No secrets in logs; verification codes
  never logged.

### Send authority & audit
- Graduated authority: drafts default → human one-push → policy auto-send on
  **hash-pinned templates** with typed facts only. Recipient must match the
  opportunity contact. Blast-radius caps persisted and fail-closed. Flag-cycle
  sweep revokes send grants when authority is off.
- Hash-chained `authority_audit` (verify with `authority.verify_audit_chain`).
  Provider handoff records real `provider_id` when a real provider is configured;
  mock sends are labeled `mock_email` / `mock_sms`.
- TCPA: SMS opt-outs (STOP/START) via Twilio webhook; quiet hours enforced.

### Tenancy, ops, supply chain
- Role gates (owner/manager/rep/field-tech); seat limits; last-owner demotion
  guard. Complete tenant deletion (every `tenant_id` table) with audit.
- Backup snapshots (14 kept) + optional S3/R2 upload; boot refuses a non-writable
  `HANDL_DATA_DIR`.
- **No pip runtime dependencies** (Python 3.9+ stdlib only) — tiny supply-chain
  surface. Dev tooling only: `bandit`, `git-filter-repo`, browser automation.
- Docker image runs as non-root uid 1000; local bind is `127.0.0.1` unless `PORT`
  is set (containers/Railway).

## Bandit triage

`python3 -m bandit -q -r handl_backend -x handl_backend/test_handl.py -ll`
reports **30 findings** (15 B608 / 14 B310 / 1 B104), all in the same three
triaged classes (code grew; classes did not). Each finding is frozen in
[`scripts/bandit_baseline.json`](../scripts/bandit_baseline.json) (test id +
file + code-snippet hash). CI runs `scripts/bandit_check.py`, which fails on
any medium/high finding **not** in that baseline — so the justified set stays
visible and new findings cannot slip through.

| Issue | Count | Why not exploitable here |
|---|---|---|
| B608 hardcoded SQL expressions | 15 | f-strings interpolate **code-controlled identifier fragments only**; all values use `?` placeholders. Never derive identifiers from request data. |
| B310 urlopen scheme audit | 14 | `urllib.request.urlopen` targets https provider endpoints from env config, not request input. |
| B104 bind all interfaces | 1 | `0.0.0.0` only when `PORT` is set (container requirement). |

A B608 whose identifier comes from request data, or a B310 whose URL does, is a
real finding — fix it, do not extend this table or the baseline.

## Residual risks (honest)

| Risk | Severity | Notes |
|---|---|---|
| Git history pre-scrub clones / GitHub cache | Low (D7 local history verified 0/10 hits) | Working tree, reachable history, and local reflog are verified 0/10 clean; ensure force-push to remote + GitHub cache purge if repo was ever public. |
| Owner secret rotation not yet executed | High until D8 | Checklist in [SECRET_ROTATION.md](SECRET_ROTATION.md). Any historical exposure of admin/session/token keys is live until rotated. |
| Rate limiter is in-memory | Medium | Resets on restart; trusted-proxy aware. Persistent auth rate limits are roadmap. |
| Account enumeration on signup (409) | Low | Accepted for UX; unverified sessions cannot use Pro. |
| Static admin bearer still exists | Medium | For scripts/automation only. Protect `HANDL_ADMIN_TOKEN`; prefer the scoped admin session for humans. |
| Stripe event-ID replay store absent | Low | Handlers are idempotent; tenant resolution prefers `metadata.tenant_id`. |
| `local_sync.py` AppleScript builder | Low | Constants only today; must stay constant-only (regression risk if extended). |
| `tools/` npm CLIs (`@hubspot/cli`, `@salesforce/cli`) | Low | Dev-only, not shipped; run `npm audit` before use. |
| Real delivery requires verified sending domain | Info | Until Resend domain + keys are live, sends are mock (labeled) or fail closed. |
| Trademark / name distinctiveness | Info | "Handl" is weak and crowded; see Gate 13 in VERIFICATION_REPORT. |

## Operational rules

- Never set `HANDL_DEV_MODE=1` or `HANDL_ALLOW_MOCK_PROVIDERS=1` in production.
- Set private `HANDL_ADMIN_EMAIL`, `HANDL_ADMIN_PASSWORD`, `HANDL_ADMIN_TOKEN`,
  `HANDL_SESSION_SECRET`, `HANDL_TOKEN_KEY`; rotate on any suspected exposure.
- Do not point multiple app replicas at one SQLite file.
- Never commit `.env`; never print secret values in tickets or chat.

## Related

- `/SECURITY_KIT_HANDL.md` — original HSEC finding log + remediation log
- [SECRET_ROTATION.md](SECRET_ROTATION.md) — rotation order
- [DEPLOY.md](DEPLOY.md) — env vars, volume, backups
- [VERIFICATION_REPORT.md](VERIFICATION_REPORT.md) — gate receipts
