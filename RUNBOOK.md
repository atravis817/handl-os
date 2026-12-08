# Handl OS — Operations & Production Runbook

## 1. Environments & URLs
- **Production (Railway):** `https://handl-os-production.up.railway.app/`
- **Owner Command Center:** `https://handl-os-production.up.railway.app/owner`
- **Health Check:** `https://handl-os-production.up.railway.app/health` (`200 OK` → `{"status": "ok", "service": "handl-backend"}`)
- **Local macOS App:** `/Users/at914/Desktop/Handl/Handl.app` (`http://127.0.0.1:8787/`)
- **GitHub Repository:** `https://github.com/atravis817/handl-os` (`main`)

---

## 2. Required Production Environment Variables (Railway)
Set these in **Railway → `handl-os` → Variables**:
- `HANDL_ADMIN_TOKEN`: Secret bearer token protecting `/owner`, `/admin/tenants`, and `/admin/entitlement`.
- `HANDL_SESSION_SECRET`: Random 32+ char secret for HMAC-SHA256 `handl_session` cookies.
- `HANDL_ALLOWED_ORIGIN`: `https://handl-os-production.up.railway.app` (locks down CORS).
- `HANDL_STRIPE_WEBHOOK_SECRET`: *(Optional, only if connecting Stripe)* `whsec_...` for `/billing/webhook`.

---

## 3. Owner Command Center & Kill Switch
1. Open `/owner` and enter your `HANDL_ADMIN_TOKEN`.
2. **Provision a New User/Tenant:** Enter a `Tenant ID` (e.g. `rep-ivan`) and click **+ Provision Active**.
3. **Manage Access:**
   - **Active** (Green): Full autonomous execution enabled.
   - **Past Due** (Yellow): Grace-period warning.
   - **Kill Switch** (Red): Immediately suspends all autonomous endpoints with `HTTP 402 Payment Required`.

---

## 4. Audit & Sign-In Logs
- **Where:** **📜 Audit & Autonomy Log** in the app (`GET /audit`) or `~/.handl/handl.db` (`audit_log` table).
- **Events Recorded:** `USER_LOGIN` (with email), `USER_LOGOUT`, `ENQUEUED`, `APPROVED`, `REJECTED`, `BLOCKED_MISSING_DISCLAIMER`.

---

## 5. Deploying Updates
1. Commit & push changes to `main`:
   ```bash
   cd /Users/at914/Desktop/Handl
   git add . && git commit -m "Your change" && git push origin main
   ```
2. In Railway (`https://railway.com/project/cf50a120-8849-4641-9bed-cd4398e75647`), click **Settings → Source → Check for updates → Update**.
3. Verify `https://handl-os-production.up.railway.app/health` returns `200 OK`.

---

## 6. iOS App Installation (PWA)
1. Open `https://handl-os-production.up.railway.app/` in **Safari** on iPhone/iPad.
2. Tap **Share → Add to Home Screen → Add**.

---

## 7. Troubleshooting
- **`502 Bad Gateway`:** Verify **Railway → Settings → Networking → Public networking** targets **Port `8080`** (matching `Handl headless backend listening on http://0.0.0.0:8080` in Deploy Logs).
- **`401 Unauthorized` on `/owner`:** Verify `HANDL_ADMIN_TOKEN` matches what you entered.
- **`402 Payment Required`:** Tenant is suspended by the Kill Switch; reactivate in `/owner`.
