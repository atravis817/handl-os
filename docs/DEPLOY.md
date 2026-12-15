# Deploying HANDL OS

Single-process Python 3.9+ stdlib server. No pip runtime dependencies. All
durable state lives in one SQLite database under `HANDL_DATA_DIR` (default
`~/.handl`). **Without a persistent volume, every deploy wipes tenants,
pipelines, sessions, and billing mappings.**

Contents: [Railway](#railway) · [Docker](#docker) · [Environment variables](#environment-variables) ·
[Volume & migrations](#volume--migrations) · [Backups & restore](#backups--restore) ·
[Ops runbook](#ops-runbook) · [Secret rotation](#secret-rotation)

---

## Railway

1. Create a Railway service from this repo (or the Docker image below).
2. Add a **Volume** and mount it at `/data`.
3. Set service variables (see the table below). Minimum to boot:
   - `HANDL_ADMIN_TOKEN` — static bearer for `/owner`, `/admin/*`
   - `HANDL_SESSION_SECRET` — HMAC key for session cookies (≥ 32 chars)
   - `HANDL_DATA_DIR=/data`
   - `HANDL_ALLOWED_ORIGIN=https://<your-app>.up.railway.app`
4. Optional off-box backup (S3/R2). Without these, local snapshots still run and
   `/owner` warns:
   - `HANDL_BACKUP_S3_BUCKET`, `HANDL_BACKUP_S3_REGION`,
     `HANDL_BACKUP_S3_ACCESS_KEY`, `HANDL_BACKUP_S3_SECRET_KEY`,
     `HANDL_BACKUP_S3_ENDPOINT` (for R2/MinIO; leave empty for AWS)
5. Keep `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET`, `HANDL_TOKEN_KEY`,
   `HANDL_STRIPE_WEBHOOK_SECRET` as Railway secrets.
6. Public networking → target port **8080** (container default; `PORT` is honored).
7. Health check URL: `/health` → `200` `{"status":"ok","service":"handl-backend",...}`.

### Boot check

On start, Handl writes a probe file into `HANDL_DATA_DIR` and **refuses to boot**
if the path is missing or read-only (typical symptom of a missing Railway volume).

### Deploying updates

1. Commit and push to `main` using **explicit paths** (never `git add .`).
2. Railway → service → **Settings → Source → Check for updates** (or connected
   GitHub auto-deploy).
3. Verify `/health` returns `200 OK`.
4. Confirm deploy logs show `Handl headless backend listening on ...`.

---

## Docker

The image is non-root (uid 1000, user `handl`) with data at
`/home/handl/.handl`. Migrate any legacy `/root/.handl` volume once (see below).

```sh
docker build -t handl-os .
docker run -p 8080:8080 \
  -e HANDL_ADMIN_TOKEN=... \
  -e HANDL_SESSION_SECRET=... \
  -e HANDL_ALLOWED_ORIGIN=http://127.0.0.1:8080 \
  -v handl-data:/home/handl/.handl \
  handl-os
```

`Procfile` (`web: python3 -u handl_backend/server.py`) is used by Railway
buildpacks if you deploy without Docker.

Local QA helper (throwaway data dir, dev mode — never production):
`./run_local_qa.sh` on port 8099.

---

## Environment variables

Values are never committed. Copy `.env.example` → `.env` for local runs.
`HANDL_ADMIN_TOKEN` and `HANDL_SESSION_SECRET` are **required** — the server
fails closed without them.

### Required

| Variable | Purpose |
|---|---|
| `HANDL_ADMIN_TOKEN` | Static bearer protecting `/owner` and `/admin/*`. No default. |
| `HANDL_SESSION_SECRET` | HMAC key for `handl_session` cookies. ≥ 32 random chars. |

### Strongly recommended

| Variable | Purpose |
|---|---|
| `HANDL_TOKEN_KEY` | Encrypt-then-MAC key for `token_seal` (`seal1:` secrets at rest: OAuth tokens, AI keys, intake PII). If unset, falls back to `HANDL_SESSION_SECRET` — set it **before** rotating the session secret. |
| `HANDL_ADMIN_EMAIL` | Private admin login email (default `admin@handl.os` warns at boot). |
| `HANDL_ADMIN_PASSWORD` | Password for `/admin/login` (1-hour scoped token). If unset, admin login is disabled. |
| `HANDL_ALLOWED_ORIGIN` | Exact Origin allowed for browser posts (CORS / CSRF Origin gate). |
| `HANDL_TRUSTED_PROXIES` | Count of trusted proxy hops for client IP (Railway: `1`). |
| `HANDL_DATA_DIR` | Durable state directory. Container default `/home/handl/.handl`. Mount a volume here. |
| `HANDL_REQUIRE_EMAIL_VERIFY` | `1` (default) = 6-digit email verification before Pro trial. `0` = local shortcut. |

### Outbound domain / contact

| Variable | Purpose |
|---|---|
| `HANDL_BLOCKED_DOMAINS` | Comma-separated denylist for outbound recipients. |
| `HANDL_CONTACT_EMAIL` | Contact address shown in owner/legal surfaces. |
| `HANDL_PUBLIC_ORIGIN` | Public base URL used in emitted links (OAuth redirects, invites). |

### Email (Resend) / SMS (Twilio)

Absent provider keys = **fail-closed** `provider_not_configured` (nothing sent).
Mock senders only when `HANDL_ALLOW_MOCK_PROVIDERS=1` or in tests.

| Variable | Purpose |
|---|---|
| `HANDL_RESEND_API_KEY` | Resend API key (real email). |
| `HANDL_RESEND_API_URL` | Override Resend endpoint (tests). Default `https://api.resend.com/emails`. |
| `HANDL_EMAIL_FROM` | Default From for Resend sends. |
| `HANDL_EMAIL_REPLY_TO` | Default Reply-To for Resend sends. |
| `HANDL_RESEND_WEBHOOK_SECRET` | HMAC secret for `/webhooks/resend` (bounce/complaint). |
| `HANDL_SMTP_HOST` | SMTP host for verification-code email (any provider). |
| `HANDL_SMTP_PORT` | SMTP port (default `587`). |
| `HANDL_SMTP_USER` / `HANDL_SMTP_PASSWORD` | SMTP credentials. |
| `HANDL_SMTP_FROM` | From address for verification-code email. |
| `HANDL_TWILIO_SID` / `HANDL_TWILIO_TOKEN` / `HANDL_TWILIO_FROM` | Twilio account, auth token, from-number (real SMS). |
| `HANDL_TWILIO_API_URL` | Override Twilio endpoint (tests). |
| `HANDL_TWILIO_WEBHOOK_SECRET` | Inbound SMS webhook auth (STOP/START opt-outs). |

### Quiet hours / TCPA (SMS)

| Variable | Purpose |
|---|---|
| `HANDL_SMS_UTC_OFFSET_MINUTES` | Local-time offset used for quiet-hours evaluation. |
| `HANDL_SMS_FORCE_LOCAL_HOUR` | Pin the evaluated local hour (tests/demos only). |

### OAuth connector apps (optional)

Prefix `HANDL_OAUTH_` (or `HANDL_`) + `<PROVIDER>_CLIENT_ID` / `_CLIENT_SECRET`.
Providers with login scopes: `SALESFORCE`, `HUBSPOT`, `GOOGLE`, `MICROSOFT`.
Data-connection OAuth only — not Sign-in-with-Google.

### Billing (Stripe)

| Variable | Purpose |
|---|---|
| `HANDL_STRIPE_SECRET_KEY` | Stripe secret key (billing portal / customers). |
| `HANDL_STRIPE_WEBHOOK_SECRET` | `whsec_...` for `/billing/webhook`. Endpoint returns `503` until set. |
| `HANDL_CHECKOUT_URL` | Payment Link / Checkout URL opened after signup. |

### AI (bring-your-own or platform)

| Variable | Purpose |
|---|---|
| `HANDL_PLATFORM_OPENAI_KEY` | Platform key: enables credit metering (`/account/credits`). |
| `HANDL_MODEL_OPENAI` / `HANDL_MODEL_ANTHROPIC` / `HANDL_MODEL_GEMINI` / `HANDL_MODEL_GROK` | Model id overrides per provider. |
| `HANDL_GEMINI_API_KEY` | Optional Gemini key (see `ai_client.py`). |

### Extension / agent / ops

| Variable | Purpose |
|---|---|
| `HANDL_EXTENSION_IDS` | Comma-separated `chrome-extension://<id>` origins allowed a CSRF carve-out for Bearer import. |
| `HANDL_AGENT_API_KEY` | Key for the local-sync agent client. |
| `HANDL_API_BASE` | Base URL used by `local_sync.py` (default production URL). |
| `HANDL_SYNC_INTERVAL` | Local-sync poll interval seconds (default `120`). |
| `HANDL_OVERRIDE_CODE` | Owner override code accepted at signup (skips checkout). |
| `HANDL_ALLOW_TOKEN_AS_PASSWORD` | `1` = allow API token as password (legacy compat). |
| `HANDL_ALLOW_MAIL_INTAKE` | `1` = enable `/mail/intake` (local Mail.app reader). Off by default. |
| `HANDL_SCHEDULER` | `1` = background daemon: due sequence steps, daily digest, nudges, hourly CRM sync. |
| `HANDL_FLAGS` | Comma/space staged-rollout flags (see `entitlement.KNOWN_FLAGS`). |
| `HANDL_ALLOW_MOCK_PROVIDERS` | **Dev only.** `1` = mock email/SMS senders. Never in production. |
| `HANDL_DEV_MODE` | **Dev only.** `1` returns verification codes in API responses. Never in production. |
| `HANDL_DEV_SESSION_SECRET` | Fallback session secret for intake-media dev seal only. |
| `HOST` / `PORT` | Bind address / port. Containers set `PORT=8080` and `HOST=0.0.0.0`. |

---

## Volume & migrations

- Mount a persistent volume at `HANDL_DATA_DIR` (Railway: `/data`;
  Docker: `/home/handl/.handl`).
- **Legacy `/root/.handl` → `/home/handl/.handl`:** stop the service, copy
  `handl.db` (and `backups/` if present) into the new volume path, restart.
  Verify `/health` and an admin bearer call.
- Schema changes are versioned in `schema_migrations` (`handl_backend/db.py`).
  They run automatically on first connection; no manual SQL on deploy.
- The app uses SQLite WAL + a single process-wide write lock
  (`db.write()` RLock). Do not run multiple replicas against one DB file.

---

## Backups & restore

Local snapshots always run into `$HANDL_DATA_DIR/backups/` (**last 14 kept**)
and upload to S3/R2 when `HANDL_BACKUP_S3_*` is set.

```sh
# Manual snapshot (Railway shell or any container with the volume)
sqlite3 "$HANDL_DATA_DIR/handl.db" ".backup '$HANDL_DATA_DIR/backups/handl-$(date +%F).db'"
```

Restore: stop the service, copy the backup over `handl.db`, restart.

Lost on redeploy (in-memory only): admin sessions issued this process, in-flight
override codes held only in RAM. Durable (SQLite): users, sessions, verify codes,
tenants, queues, audit, Stripe map, stale reports, sealed secrets.

Restore drill (disqualifier #8): restore the newest backup into a scratch
`HANDL_DATA_DIR`, boot, sign in, open a stale report and the audit log. Record
the date in `docs/VERIFICATION_REPORT.md`.

---

## Ops runbook

### URLs

| Surface | URL |
|---|---|
| App | `https://<your-app>.up.railway.app/` |
| Owner Command Center | `https://<your-app>.up.railway.app/owner` (admin only) |
| Health | `https://<your-app>.up.railway.app/health` |
| Trust / claims | `https://<your-app>.up.railway.app/trust` |

### Admin actions

Admin sign-in uses `HANDL_ADMIN_EMAIL` + `HANDL_ADMIN_PASSWORD` (returns a
**1-hour scoped token**, never the master `HANDL_ADMIN_TOKEN`). Bearer
`Authorization: Bearer $HANDL_ADMIN_TOKEN` also works.

- Provision a tenant: `/owner` → tenant id → **+ Provision Active**
- Entitlements: Active / Past Due / Kill Switch (`402` on autonomous endpoints)
- Issue a verification code (no SMTP): `POST /admin/issue_code {"email":"..."}`
- Reset a password: `POST /admin/set_password {"email":"...","password":"..."}`
- List pending signups: `GET /admin/pending_signups`
- Force a backup: `POST /admin/backup` (admin bearer)

### Audit

`GET /audit` (tenant-scoped) or `audit_log` in `handl.db`. Events include
`USER_LOGIN`, `USER_VERIFIED`, `ENQUEUED`, `APPROVED`, `send_handoff_started`,
`send_handed_off`, `send_blocked`, `COMPLAINT_SIGNAL`, `ORG_INVITE:*`,
`FLAGS_SET:*`. Hash chain verified by `authority.verify_audit_chain`.

### Sign-up / billing path

1. Sign up (email + password ≥ 12 chars) → 6-digit verify (`HANDL_DEV_MODE=1`
   returns `dev_code` locally; production emails it via SMTP/Resend).
2. Verify → 14-day Pro trial (or `pending_payment` when checkout is configured).
3. Stripe checkout / Payment Link → webhook marks tenant `active`.
4. Owner Override Code (or admin provision) activates immediately.

### PWA

Open the app URL in Safari → Share → Add to Home Screen.

### Troubleshooting

| Symptom | Fix |
|---|---|
| Refuses to start | Missing `HANDL_ADMIN_TOKEN` or `HANDL_SESSION_SECRET`; or data dir not writable (mount the volume). |
| `502 Bad Gateway` | Networking → public port must target `8080`. |
| `401` on `/owner` | Token mismatch, or `/admin/login` credentials wrong. |
| `402 Payment Required` | Tenant suspended/unpaid; reactivate in `/owner`. |
| `503 webhook_not_configured` | Set `HANDL_STRIPE_WEBHOOK_SECRET`. |
| `400 tenant_unresolved` (Stripe) | Add `metadata.tenant_id` to checkout session / payment link. |
| `provider_not_configured` on send | Expected fail-closed: set Resend/Twilio keys (or `HANDL_ALLOW_MOCK_PROVIDERS=1` in dev). |
| Legacy password sign-in fails | `POST /admin/set_password` for pre-password accounts. |

---

## Secret rotation

Full checklist and order: [SECRET_ROTATION.md](SECRET_ROTATION.md).
Summary: generate all new values first; rotate `HANDL_TOKEN_KEY` (or re-seal)
**before** `HANDL_SESSION_SECRET`; deploy; verify `/health`, admin bearer,
sign-in, sealed key round-trip; then retire old values.

Owner actions at transfer (domains, Railway project, Stripe, OAuth apps) are in
[HANDOFF_FOR_ACQUIRER.md](HANDOFF_FOR_ACQUIRER.md).
