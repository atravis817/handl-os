# Secret rotation checklist (owner-only)

Rotate every value below after the PII scrub lands. Order matters: generate all
new values first, install them, deploy, then retire the old ones. Never print,
commit, or paste secret values into chat or tickets.

## What to rotate

| # | Secret | Where it lives | What rotation breaks |
|---|---|---|---|
| 1 | `HANDL_ADMIN_TOKEN` | Railway env + `~/.config/handl/secrets.env` | Static-bearer consumers (Felix `/admin/feedback`, nightly jobs). Update those readers immediately after deploy. |
| 2 | `HANDL_SESSION_SECRET` | Railway env | HMAC for session cookies. Every web session signs out on deploy. |
| 3 | `HANDL_TOKEN_KEY` | Railway env (falls back to `HANDL_SESSION_SECRET`) | Key for `token_seal` (OAuth tokens, AI keys, integration keys, intake PII). Re-seal or migrate sealed rows *before* removing the old key, or sealed data becomes unreadable. |
| 4 | Google OAuth client secret | Railway `HANDL_OAUTH_GOOGLE_CLIENT_SECRET` + `oauth-apps/google.json` | Google connect until the new secret is live. |
| 5 | HubSpot OAuth client secret | Railway + `oauth-apps/hubspot.json` | HubSpot connector auth. |
| 6 | Microsoft OAuth client secret | Railway + `oauth-apps/microsoft.json` | Microsoft connector auth. |
| 7 | Salesforce OAuth client secret | Railway + `oauth-apps/salesforce.json` | Salesforce connector auth. |

Optional at the same time: `HANDL_SMTP_PASSWORD` / Resend API key and Twilio
auth token once live providers are configured.

## Safe order (per secret)

1. Generate a new strong value (password manager or `openssl rand -base64 32`).
2. For OAuth apps: add a new client secret, keep the old until cutover.
3. Update `~/.config/handl/secrets.env` on this machine with the new value.
4. Deploy (Railway redeploy) so the running app picks up the new env.
5. Verify: `/health` OK, admin bearer works with the new token, sign-in works,
   `token_seal` round-trip works (save + read an AI key).
6. Retire the old value (delete old OAuth secret, drop old env backups).

## HANDL_TOKEN_KEY note

`token_seal` seals OAuth tokens, AI credentials, integration keys and intake
PII with `seal1:` envelopes derived from this key. Rotating it blindly makes
every sealed row unreadable. Two safe options:

- **Preferred:** set `HANDL_TOKEN_KEY` explicitly (stop it falling back to
  `HANDL_SESSION_SECRET`), deploy, then rotate `HANDL_SESSION_SECRET` freely.
- **Full re-seal:** keep the old key readable (env `HANDL_TOKEN_KEY_OLD` or a
  one-off script in a scratch dir), re-seal every sealed row with the new key,
  verify round-trips, then retire the old key. Take a DB backup first.

## Railway env slot note

Railway has one value per variable. For `HANDL_ADMIN_TOKEN` /
`HANDL_SESSION_SECRET` / `HANDL_TOKEN_KEY` the cutover is: put the new value
in Railway + `secrets.env`, redeploy, confirm, then destroy other copies.
Accept the one-time sign-out (session secret) and one-time reader update
(admin token).

## Verify after rotation

- `/health` → ok
- Admin bearer request to `/admin/feedback` returns 200 with the new token
- Sign-up / sign-in works; cookies carry `Secure; HttpOnly`
- AI key save + read back (sealed round-trip)
- OAuth connect for each rotated app completes
- Nightly jobs (feedback reconciliation, triage pickup) run green
