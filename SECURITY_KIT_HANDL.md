# HANDL Security Kit

_Prepared 2026-12-11 by Head of Security. Adapted from the MatchLatch handoff format; everything MatchLatch-specific (Supabase, Vercel preview, Neon, Slice/R-packet IDs, pilot expiry) is dropped._
_Scope: this repo only (`handl_backend/`, `extension/`, `Dockerfile`, `Procfile`, `tools/`, `oauth-apps/`, git history)._

> **Status: HOLD (source remediations through HSEC-12 applied, 2026-12-11 follow-up; 86/86 unit tests pass; not deployed, no runtime receipts).** Source-only review plus the unit suite. No live probes, no scanners installed, no exploit payloads. Nothing here is a deployment clearance.

## 1. Principles carried over
1. Non-destructive and source-first. No live probes against `handl-os-production.up.railway.app` without owner sign-off.
2. Every finding has an ID, a severity and a required remediation.
3. "Verified in source" is not "verified at runtime". Each fix needs a runtime receipt: 200 owner, 403 non-owner, 401 signed-out.
4. Nothing is cleared until independently re-tested.
5. Secrets are never printed in reports.

## 2. Findings

| ID | Sev | Issue | Required remediation |
|---|---|---|---|
| HSEC-01 | P0 | **Owner-page takeover via signup.** `/owner` is gated only by `session_user == admin_email`, and the default is `admin@handl.os`. `/auth/signup` rejects only emails that already have a user row, and the admin login never creates one. Anyone can sign up as the admin email (a session is issued before email verification) and load `/owner`. They also get `is_admin: true` from `/billing/status`. The admin APIs still need the bearer token, so this is a page and UI exposure, not full API takeover. | Reserve `admin_email` in signup and in password set. Gate `/owner` on an admin session token, not an email match. Require a non-default `HANDL_ADMIN_EMAIL`. |
| HSEC-02 | P0 | **One secret does five jobs.** `HANDL_ADMIN_TOKEN` is the static admin bearer, the universal signup and apply-override code (grants free Pro), and the fallback admin password (`admin_password or admin_token`). It is also stored in browser `localStorage` (`handl_admin_tok`). A single XSS, leaked log or shoulder-surf means permanent admin and free Pro. | Split it into distinct secrets: admin password, API bearer and override. Drop the static-token bearer in favour of short-lived admin sessions. Move the token out of `localStorage` into memory or an HttpOnly cookie. Rotate the current value. |
| HSEC-03 | P1 | **Sessions are issued before email verification.** Signup sets a session cookie while the status is `pending_payment`. Account squatting is possible, and signup returns 409 `email_already_registered`, which allows account enumeration. | Issue the session only after verification, or mark it unverified and restrict it. Return a generic response. |
| HSEC-04 | P1 | **Rate limits are bypassable and non-persistent.** `_client_key` trusts the leftmost `X-Forwarded-For` (spoofable, so the per-IP limits on signup, login, admin login and feedback are bypassable). The limiter is in-memory and resets on restart. | Take the rightmost hop trusted by Railway's proxy, or use a configured trusted-proxy count. Persist limits for auth endpoints in SQLite. |
| HSEC-05 | P1 | **No security headers.** There is no CSP, `X-Frame-Options`/`frame-ancestors`, `nosniff`, HSTS, `Referrer-Policy` or `Cache-Control: no-store` on authenticated JSON. The UI is a ~3.8k-line inline-script page, so a CSP will need nonces. `CORS Allow-Headers: *` is also overly broad. | Add a central header function. Use a nonce-based CSP. Set an explicit CORS header allowlist. |
| HSEC-06 | P1 | **CSRF depends on SameSite=Lax only.** `_origin_allowed` is checked at one call site (line ~2922). Other state-changing POSTs (admin, oauth, billing) don't check `Origin`. Cookies lack the `__Host-` prefix. | Enforce an Origin or Fetch-Metadata check on every non-GET request, except the Stripe webhook, which relies on its signature. |
| HSEC-07 | P1 | **OAuth tokens and client secrets are stored in plaintext.** `oauth_tokens` holds access and refresh tokens in the clear in `~/.handl/handl.db`. The file is world-readable (`-rw-r--r--`), as is `connections.json`. `oauth-apps/google.json` holds a real Google `client_secret` on disk (gitignored and not found in git history, but it appeared in this session's tool output, so **rotate it**). | `chmod 600` the data dir and files. Encrypt tokens at rest with a key from the environment. Store app secrets only in env or an encrypted store. Rotate the Google client secret. |
| HSEC-08 | P1 | **Browser extension over-reach.** The content script matches `<all_urls>` and has `tabs` and `scripting` permissions. It scrapes pages and posts them with `credentials: 'include'`. It only filters CRM and mail URLs in the background worker, so the script is injected everywhere. | Narrow `matches` to the CRM and mail hosts. Use `optional_host_permissions`. Pin the origin, and have the server reject requests from unexpected extension origins. |
| HSEC-09 | P2 | **Container and bind hygiene.** The Dockerfile runs as root and writes data to `/root/.handl`. The server binds `0.0.0.0` by default. There is no `--no-cache` or hash pinning (the stdlib-only backend keeps this small). | Add a non-root `USER` and a mounted volume. Bind `127.0.0.1` for local runs. |
| HSEC-10 | P2 | **Stripe webhook hardening.** The signature check is correct (HMAC, constant-time compare, 300 s tolerance). However, the body is read without the `MAX_BODY_BYTES` cap, `Content-Length` is parsed unguarded (negative or non-integer values raise), there is no event-ID replay store, and the tenant can come from unsigned-metadata fallbacks such as `customer.email`. | Apply the body cap and parse safely. Store processed event IDs. Prefer `client_reference_id` or `metadata.tenant_id` set by Handl. |
| HSEC-11 | P2 | **Weak auth parameters.** Minimum password length is 8, with no breach or complexity check. PBKDF2 uses 260k iterations, which is acceptable but below the current OWASP figure of 600k for PBKDF2-SHA256. Session IDs aren't rotated on privilege change. The 7-day session TTL has no idle timeout. Admin sessions are in-memory. | Raise the iteration count with rehash-on-login. Set a minimum length of 10-12. Rotate IDs on login and password change. |
| HSEC-12 | P2 | **Local desktop sync.** `local_sync.py` builds AppleScript through f-strings with constants only (no user input reaches `osascript` today), and it scrapes browsers via `do JavaScript`. This is acceptable today but must stay constant-only. `connections.json` is also written under a gitignored path. | Add a test asserting no user-controlled value reaches the `-e` script. |
| HSEC-13 | P3 | **Repo hygiene.** `.dockerignore` excludes `*.md` and the audit docs (fine). Git history contains a fake `whsec_test_789` fixture (not a real secret). `tools/` pulls `@hubspot/cli` and `@salesforce/cli` with `^` ranges, which are dev tools but un-audited. No CI, no `pip-audit` or SAST, and no `SECURITY.md`. | Add CI with `bandit` and `pip-audit`. Run `npm audit` in `tools/`. Add a security-contact file. |

### Verified OK in source
- Passwords use salted PBKDF2, constant-time compare, and a timing-equalising dummy hash for unknown users.
- Session cookies are HMAC-signed, `HttpOnly`, `SameSite=Lax`, and `Secure` when the origin is https.
- The server refuses to boot without `HANDL_ADMIN_TOKEN` and `HANDL_SESSION_SECRET`, and rejects the default session secret.
- OAuth uses PKCE (S256) and a server-side `state` that is single-use and bound to the tenant. The callback does not trust any client-supplied tenant.
- The admin login is rate limited per IP and globally, with constant-time compares.
- The frontend escapes dynamic values with `esc()` in all inspected `innerHTML` sites (70 usages; not exhaustively proven).
- Parameterised SQL everywhere I inspected. The one f-string query in `approval_queue.py` interpolates only a code-controlled column list.
- Verification codes are hashed, expire after 15 minutes, and are limited to 5 attempts.
- No secrets in tracked files or in the git history patterns I searched (130 commits).

## 3. Gates before anything is called cleared
1. Close HSEC-01 and HSEC-02, then rotate `HANDL_ADMIN_TOKEN`, the session secret and the Google OAuth client secret.
2. Add regression tests: signup with the admin email is rejected, and `/owner` returns 302 or 403 for a non-admin session.
3. Add runtime receipts in a **non-production** instance: owner 200, non-owner 403, signed-out 401, plus spoofed `X-Forwarded-For` still rate limited.
4. Independent re-test, then update this file's status.

## 4. Guardrails in force
- Read-only work on production. Rate limiting is best-effort until HSEC-04 is closed.
- `HANDL_DEV_MODE=1` must never be set in production (it returns verification codes to clients).
- No scanner installs and no live probes without explicit owner approval.

## 5. Open questions for the owner
1. Is `HANDL_ADMIN_EMAIL` set to something other than `admin@handl.os` in Railway? This decides how exposed HSEC-01 is right now.
2. Is the Google OAuth app in production using the secret in `oauth-apps/google.json`?
3. Is `HANDL_DEV_MODE` unset in Railway?

## 6. Remediation log (2026-12-11)

| ID | Status | What changed |
|---|---|---|
| HSEC-01 | Fixed in source | Admin email is reserved at signup and refused on normal login. Startup purges any account already registered on it. Added regression tests. |
| HSEC-02 | Fixed in source | `HANDL_ADMIN_TOKEN` is no longer the admin password (needs `HANDL_ADMIN_PASSWORD`; `HANDL_ALLOW_TOKEN_AS_PASSWORD=1` is a temporary opt-in) or the signup override (needs `HANDL_OVERRIDE_CODE`; admin-issued bound codes still work). The admin session token moved from `localStorage` to `sessionStorage`. The static admin bearer still exists for scripts. |
| HSEC-03 | Accepted, mitigated | Unverified sessions can't use Pro features (402 gate). Enumeration via 409 remains for UX. |
| HSEC-04 | Fixed in source | Rate-limit key counts from the right with `HANDL_TRUSTED_PROXIES` (default 1). The limiter is still in-memory. |
| HSEC-05 | Partly fixed | Headers added: CSP (`'unsafe-inline'` still allowed for scripts and styles because the UI is inline), `X-Frame-Options`, `nosniff`, `Referrer-Policy`, HSTS on https, `no-store` on JSON, explicit CORS headers. Nonce CSP is future work. |
| HSEC-06 | Corrected and tightened | The Origin check already ran on all POSTs. I added a `Sec-Fetch-Site: cross-site` rejection. |
| HSEC-07 | Partly fixed | Data dir is `0700` and files `0600` at startup (and applied to local `~/.handl`). Tokens are still plaintext at rest. Rotate the Google secret. |
| HSEC-08 | Fixed in source | The content script matches only CRM and mail hosts. Re-package and reload the extension to apply. |
| HSEC-09 | Partly fixed | Server binds `127.0.0.1` unless `PORT` is set. The Dockerfile non-root change was **not** made: it would orphan the existing `/root/.handl` volume. Plan a volume migration first. |
| HSEC-10 | Partly fixed | Webhook body is size-capped and `Content-Length` is parsed safely. Event-ID replay store not added (handlers are idempotent). |
| HSEC-11 to 13 | Open | PBKDF2 migration, password policy, CI, `pip-audit`, `SECURITY.md`. |

### Before deploying to Railway (required, or admin login breaks)
1. Set `HANDL_ADMIN_PASSWORD` (new, strong) and `HANDL_ADMIN_EMAIL` (private address).
2. Set `HANDL_OVERRIDE_CODE` only if you want a static override. Otherwise leave it unset.
3. Rotate `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET` (this signs out everyone) and the Google OAuth client secret.
4. Confirm `HANDL_DEV_MODE` is unset.
5. After deploy, record receipts: `/owner` 302 when signed out, admin signup 403, headers present.

## 7. Owner answers and follow-up (2026-12-11)
- `HANDL_ADMIN_EMAIL` is the default `admin@handl.os` in Railway, so **HSEC-01 was exposed in production until the redeploy**. Check the audit log for `USER_SIGNUP` or `USER_LOGIN` on that address.
- The Google OAuth secret in Railway matches the local file and has been shared in chat. **Treat it as compromised and rotate it.**
- `HANDL_DEV_MODE` is unset in production (closed).
- HSEC-11 partly fixed: PBKDF2 is now 600k iterations with a versioned hash format, and legacy hashes are upgraded on login. Password minimum length is unchanged.
- HSEC-10 now fixed: Stripe event IDs are de-duplicated (in memory, 24 h).
- HSEC-13 partly fixed: `SECURITY.md` and `.github/workflows/security.yml` (tests, bandit) added.
- Not doable from this environment: setting Railway variables and rotating the Google secret (no Railway CLI or credentials here).

## 8. Follow-up remediation (2026-12-11 second pass)

| ID | Status | What changed |
|---|---|---|
| HSEC-09 | Fixed in source | Dockerfile now runs as non-root user `handl` (uid 1000) with `HANDL_DATA_DIR=/home/handl/.handl`. **Deploy note:** migrate any existing `/root/.handl` volume once to `/home/handl/.handl`. |
| HSEC-11 | Fixed in source | Password minimum length is 12 (signup, admin set_password, client check). `AuthStore.rotate_session` drops prior session ids and issues a fresh one on login. PBKDF2 remains 600k with rehash-on-login. |
| HSEC-12 | Fixed in source | Regression test `TestHsecPasswordAndOsa` asserts AppleScript builders interpolate only module constants and int limits. |
| HSEC-07 | Still open | OAuth tokens remain plaintext at rest. Rotate the Google client secret. |
| HSEC-05 | Still open (known) | CSP allows `script-src 'unsafe-inline'` / `style-src 'unsafe-inline'` because the UI is one inline page. Nonce CSP is future work. |
| HSEC-13 | Still open | No `pip-audit` / bandit run in this pass beyond the workflow file that exists. |

**Suite:** `python3 -m unittest discover -s handl_backend` → 86 tests, OK.

**Still required before / after Railway deploy (owner):**
1. Set `HANDL_ADMIN_PASSWORD`, private `HANDL_ADMIN_EMAIL`, rotate `HANDL_ADMIN_TOKEN` and `HANDL_SESSION_SECRET`. **Done 2026-12-11 (v1.20.0).**
2. Rotate the Google OAuth client secret (treat the file copy as compromised). **Owner deferred 2026-12-11.**
3. Confirm `HANDL_DEV_MODE` unset; migrate the Docker volume path if you use Docker. **Dev mode unset; volume still `/root/.handl`.**
4. After deploy, record receipts: `/owner` 302 signed out, admin signup 403, headers present. **Done v1.20.0 + v1.21.0.**

## 9. A- track (2026-12-11 third pass, v1.21.0)

| ID | Status | What changed |
|---|---|---|
| HSEC-07 | Fixed in source + live | `token_seal.py` encrypt-then-MAC seals OAuth access/refresh tokens, raw payloads, and stored client secrets at rest (`seal1:`). Legacy plaintext rows still load; new writes are sealed. Key from `HANDL_TOKEN_KEY` or `HANDL_SESSION_SECRET`. |
| HSEC-05 scripts | Fixed in source + live | Per-response CSP script nonces; `script-src` no longer includes `'unsafe-inline'`. `style-src` keeps `'unsafe-inline'` because of many inline `style=` attributes. |
| Google OAuth secret | **Rotated 2026-12-11** | New secret set in Railway (`HANDL_OAUTH_GOOGLE_CLIENT_SECRET`) and `oauth-apps/google.json`. Old value retired from env. |

**Suite:** `python3 -m unittest discover -s handl_backend` → 89 tests, OK.
**Live (v1.21.0):** `script-src 'self' 'nonce-…'` on `/`; index scripts nonced (0 bare `<script>`); admin API 200 with rotated bearer.


## 10. Full auth pass (2026-12-14, live v2.1.6)

Runtime probes on production + source re-verification after v2.0.0-v2.1.6 feature work. Suite: 58 auth tests (TestAuthFlows, TestHardening, TestAdminAuthz, TestSsoAndSessionHardening, TestHsecPasswordAndOsa) green at a6c1040.

| Item | Status | Evidence |
|---|---|---|
| HSEC-01 admin takeover | Holds | Reserved-email guard on configured HANDL_ADMIN_EMAIL (live: owner-admin@handl.os signup 403 reserved_email). Probe account admin@handl.os signed up (it is not the configured admin) but /owner 302s and /billing/status is_admin=false — no takeover path. Probe account deleted after the test. |
| HSEC-02 secret split | Holds | Admin password separate from admin token; token-as-password only via HANDL_ALLOW_TOKEN_AS_PASSWORD=1; override code separate; admin bearer constant-time compared. |
| Password floor 12 | Holds at call sites | Signup and password-set reject <12 live (weak_password 400). NOTE: auth_store.MIN_PASSWORD_LENGTH=8 is a stale unused constant; remove or align to avoid future drift. |
| PBKDF2 600k + rehash | Holds | Versioned pbkdf2$ format, legacy 260k upgraded on login. |
| Session cookies | Holds live | HttpOnly; SameSite=Lax; Secure on https. rotate_session on login. |
| HSEC-04 rate-limit key | Holds | _client_key counts from the right per HANDL_TRUSTED_PROXIES (default 1). |
| HSEC-06 CSRF | Holds | Global _origin_allowed() at do_POST entry covers every POST; Sec-Fetch-Site cross-site rejected; empty Origin allowed for non-browser callers (Stripe webhook signature is its own auth). |
| OAuth | Holds | PKCE S256 + single-use server-side state. Live connectors configured: salesforce, hubspot, google, microsoft. |
| Verify codes | Holds | PBKDF2-hashed, attempts counter, login_attempts lockout table. |
| Headers | Holds live | CSP nonce scripts (no unsafe-inline scripts), HSTS, nosniff, XFO DENY, Referrer-Policy no-referrer. |

Open (non-blocking): 402-vs-401 label on signed-out POST /queue/send (returns KILL_SWITCH_ACTIVE for anonymous instead of sign_in_required); CSP style-src unsafe-inline (accepted, inline styles in UI); MIN_PASSWORD_LENGTH constant cleanup; HSEC-13 pip-audit/SAST gap unchanged.

Probe note: one throwaway signup was created and deleted on production during this pass (admin@handl.os, deleted via /admin/tenant/delete). No other writes.
