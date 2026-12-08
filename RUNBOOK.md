# Handl OS — Operations & Production Runbook

## 1. Environments & URLs
- **Production (Railway):** `https://handl-os-production.up.railway.app/`
- **Owner Command Center:** `https://handl-os-production.up.railway.app/owner`
- **Health Check:** `https://handl-os-production.up.railway.app/health` (`200 OK` → `{"status": "ok", "service": "handl-backend"}`)
- **Local macOS App:** `/Users/at914/Desktop/Handl/Handl.app` (`http://127.0.0.1:8787/`)
- **GitHub Repository:** `https://github.com/atravis817/handl-os` (`main`)

---

## 2. Required Production Environment Variables (Railway)
The server **refuses to boot** unless the first two are set to real values. Set these in **Railway → `handl-os` → Variables**:

| Variable | Required | Purpose |
|---|---|---|
| `HANDL_ADMIN_TOKEN` | **Yes** | Bearer token protecting `/owner`, `/admin/*`. No default. |
| `HANDL_SESSION_SECRET` | **Yes** | HMAC key for `handl_session` cookies. Must not be the old dev default. |
| `HANDL_ALLOWED_ORIGIN` | Yes | `https://handl-os-production.up.railway.app` (locks down CORS / Origin checks). |
| `HANDL_STRIPE_WEBHOOK_SECRET` | **Yes for billing** | `whsec_...` from the Stripe webhook signing secret. `/billing/webhook` returns `503` until set. |
| `HANDL_ADMIN_PASSWORD` | Optional | Password for `/admin/login`. Defaults to `HANDL_ADMIN_TOKEN` if unset. |
| `HANDL_DATA_DIR` | Optional | Data directory. Defaults to `~/.handl` (i.e. `/root/.handl` in the container). |
| `HANDL_SMTP_HOST` / `HANDL_SMTP_PORT` / `HANDL_SMTP_USER` / `HANDL_SMTP_PASSWORD` / `HANDL_SMTP_FROM` | Optional | Enables real email delivery of verification codes. |
| `HANDL_DEV_MODE` | **Never in prod** | `1` returns verification codes in API responses. Local testing only. |
| `HANDL_ALLOW_MAIL_INTAKE` | Optional | `1` enables `/mail/intake` (local Mail.app reader). Off by default. |

**Rotate** `HANDL_ADMIN_TOKEN` and `HANDL_SESSION_SECRET` regularly. Setting `HANDL_DEV_MODE=1` in production disables email-code privacy.

### Setup: email verification codes
Verification codes are delivered by SMTP when configured. Without SMTP the code is
not emailed; issue it manually via `POST /admin/issue_code {"email": "..."}`.

Set these five variables in Railway (any SMTP provider works: SendGrid, Postmark,
Amazon SES, Mailgun, or a Google app password):

| Variable | Example |
|---|---|
| `HANDL_SMTP_HOST` | `smtp.sendgrid.net` |
| `HANDL_SMTP_PORT` | `587` |
| `HANDL_SMTP_USER` | `apikey` (SendGrid) or your SMTP username |
| `HANDL_SMTP_PASSWORD` | the SMTP password / API key |
| `HANDL_SMTP_FROM` | `Handl <no-reply@yourdomain.com>` |

Codes are never written to logs. They expire in 15 minutes with a 5-attempt limit.

### Setup: Stripe webhook
1. Stripe Dashboard → Developers → Webhooks → `we_1UkDDIDdmpbdczjMOsmYp1RS`.
2. Copy the **Signing secret** (`whsec_...`) into `HANDL_STRIPE_WEBHOOK_SECRET`.
3. The webhook resolves the tenant from `data.object.metadata.tenant_id` (preferred), `client_reference_id`, or `customer_email`. Configure your Payment Link / Checkout Session to pass `metadata.tenant_id`. A webhook whose event does not identify a tenant is rejected with `400 tenant_unresolved`.

---

## 3. User Accounts & Access

### Sign-up, verification, and checkout
1. **Sign Up** requires email + password (8+ chars) + optional Owner Override Code.
2. A 6-digit verification code is issued. Delivery:
   - SMTP configured → emailed (the code is never written to logs).
   - No SMTP → retrieve via the owner flow below.
3. **Verify** confirms the email. The account becomes `pending_payment` and checkout opens.
4. Payment (Stripe) fires the webhook → `active`. Then the user signs in with email + password.
5. **Owner Override Code** (or `HANDL_ADMIN_TOKEN` at signup) activates immediately and skips checkout.

Signing in with an unverified/unpaid account returns `402` with a plain-language message.

### Owner / admin actions (`/owner` or in-app Command Center)
Admin sign-in uses `HANDL_ADMIN_EMAIL` (default `admin@handl.os`) and `HANDL_ADMIN_PASSWORD` (or the admin token). It returns a **1-hour scoped token**, never the master `HANDL_ADMIN_TOKEN`.

- **Provision a User/Tenant:** Tenant ID → **+ Provision Active**.
- **Manage Access:** Active (green) · Past Due (yellow) · Kill Switch (red, `402 Payment Required` on autonomous endpoints).
- **Issue a verification code** (when SMTP is not configured):
  `POST /admin/issue_code {"email": "rep@example.com"}` → returns a fresh code valid 15 minutes.
- **Reset a user password:**
  `POST /admin/set_password {"email": "rep@example.com", "password": "newpass123"}`
  Required for accounts created before the password requirement was added.
- **List pending signups:** `GET /admin/pending_signups`.

---

## 4. Audit & Sign-In Logs
- **Where:** **📜 Audit & Autonomy Log** (`GET /audit`) or `~/.handl/handl.db` (`audit_log` table). Each tenant sees only its own entries.
- **Events:** `USER_LOGIN`, `USER_LOGOUT`, `USER_SIGNUP_OVERRIDE`, `USER_VERIFIED`, `VERIFY_CODE_SENT`, `VERIFY_CODE_ISSUED`, `PASSWORD_RESET`, `ENQUEUED`, `APPROVED`, `REJECTED`, `BLOCKED_MISSING_DISCLAIMER`, `BILLING_EVENT`, `ENTITLEMENT_SET:*`, `FEEDBACK: …`.

---

## 5. Deploying Updates
1. Commit & push changes to `main` (use explicit paths, never `git add .`):
   ```bash
   cd /Users/at914/Desktop/Handl
   git add handl_backend Dockerfile Procfile .gitignore .dockerignore RUNBOOK.md
   git commit -m "Your change" && git push origin main
   ```
2. In Railway (`https://railway.com/project/cf50a120-8849-4641-9bed-cd4398e75647`), click **Settings → Source → Check for updates → Update**.
3. Verify `https://handl-os-production.up.railway.app/health` returns `200 OK`.
4. Confirm deploy logs show `Handl headless backend listening on http://0.0.0.0:8080`. The app now defaults to port 8080 (`PORT` is still honored).

---

## 6. Data Backup & Restore (REQUIRED)
The persistent volume at `/root/.handl` holds `handl.db` (tenants, queue, audit, users, sessions) and `connections.json`. **There is no automatic backup.**

- **Backup (run at least weekly):**
  ```bash
  # from a Railway shell or a container with the volume mounted
  sqlite3 /root/.handl/handl.db ".backup '/root/.handl/backups/handl-$(date +%F).db'"
  ```
- **Restore:** stop the service, copy the backup over `handl.db`, restart.
- **Lost on redeploy:** in-memory state (admin sessions, override codes). Verification codes now live in SQLite and survive restarts.

---

## 7. iOS App Installation (PWA)
1. Open `https://handl-os-production.up.railway.app/` in **Safari** on iPhone/iPad.
2. Tap **Share → Add to Home Screen → Add**.

---

## 8. Troubleshooting
- **Server refuses to start:** missing `HANDL_ADMIN_TOKEN` or `HANDL_SESSION_SECRET` (the app fails closed). Set both in Railway Variables.
- **`502 Bad Gateway`:** verify **Railway → Settings → Networking → Public networking** targets **Port `8080`**.
- **`401 Unauthorized` on `/owner`:** the admin token does not match `HANDL_ADMIN_TOKEN`, or `/admin/login` credentials are wrong.
- **`402 Payment Required`:** tenant is suspended or unpaid; reactivate in `/owner`, or complete checkout.
- **`503 webhook_not_configured`:** set `HANDL_STRIPE_WEBHOOK_SECRET`.
- **`400 tenant_unresolved` from Stripe:** the webhook event carries no tenant; add `metadata.tenant_id` to the checkout session / payment link.
- **User cannot sign in after the password upgrade:** accounts created before passwords existed need `POST /admin/set_password`.
