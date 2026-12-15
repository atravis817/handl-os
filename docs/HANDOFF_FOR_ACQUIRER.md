# handl-os — Acquirer handoff checklist

Accounts to transfer or recreate, OAuth apps to **re-register**, and secrets to
rotate at transfer. Owner identifiers and secret values are intentionally NOT
in this document. Product name posture: [NAMING.md](NAMING.md).

## 1. Accounts / assets

| # | Asset | Where | Transfer notes |
|---|---|---|---|
| 1 | Source repo | GitHub (see `gh` remote) | Transfer repo or export bundle; revoke old collaborator tokens. Working tree is PII-clean; **history rewrite (D7) is owner-gated** — see VERIFICATION_REPORT Gate 1. |
| 2 | Production app | Railway project (service + volume) | Project transfer or re-create; migrate the volume (`HANDL_DATA_DIR`) once. |
| 3 | Domain | **NONE held** (owner never registered) | **BUYER/OWNER ACQUISITION**, not a transfer: register **handl-os.com** (~$15) or the final name with the owner's card, then Resend DKIM/SPF + app CNAME per [DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md). Listing runs on the Railway URL meanwhile. |
| 4 | Trademark | **Unregistered** | **BUYER/OWNER ACTION:** TESS search + counsel clearance on `handl-os` (and close variants) before paid brand investment. See [NAMING.md](NAMING.md). |
| 5 | Email sending | Resend account + verified domain | Domain verification + DKIM/SPF ([DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md)); API keys rotated. |
| 6 | SMS | Twilio account + number | Number port/transfer; auth token rotated; webhook URL updated. |
| 7 | Billing | Stripe account (or new account + data migration) | Business details, payout account, webhook endpoints + signing secrets. |
| 8 | Demo/staging | Separate Railway service or local seed | `scripts/seed_demo.py` builds a synthetic demo org ([DEMO_PACKAGE.md](DEMO_PACKAGE.md)). |
| 9 | Backup bucket (optional) | S3/R2 bucket for SQLite backups | Credentials + bucket policy. |
| 10 | Chrome Web Store listing (if shipped) | Chrome Web Store developer account | Listing transfer per Google's process. |
| 11 | Uptime monitor | External monitor on `/health` | Re-create under buyer account; alert email. |

## 2. OAuth apps — re-register (do not transfer secrets)

Each connector app must be **re-registered under the buyer's account** (new
client id/secret), then set as env vars. Old apps are deleted after cutover.
Callback/redirect URL must point at the buyer's `HANDL_PUBLIC_ORIGIN`
(`/oauth/callback`).

| Provider | Console | Env vars to replace | Notes |
|---|---|---|---|
| Salesforce connected app | Salesforce org (Setup → App Manager) | `HANDL_OAUTH_SALESFORCE_CLIENT_ID` / `_CLIENT_SECRET` (also accepts `HANDL_SF_CONSUMER_KEY` style) | Consumer key/secret per org. Read-only scopes (`api refresh_token`). |
| HubSpot app | HubSpot developer account | `HANDL_OAUTH_HUBSPOT_CLIENT_ID` / `_CLIENT_SECRET` | Redirect URIs; read scopes only. |
| Google OAuth client | Google Cloud console | `HANDL_OAUTH_GOOGLE_CLIENT_ID` / `_CLIENT_SECRET` | Consent screen ownership; Gmail readonly scope for data sync; openid/email/profile for login. |
| Microsoft Entra app | Entra ID app registration | `HANDL_OAUTH_MICROSOFT_CLIENT_ID` / `_CLIENT_SECRET` | Redirect URIs; Mail.Read for data sync; openid/email/profile for login. |

Catalog connectors without configured apps (ServiceTitan, JobNimbus, …) stay
**Coming soon** — do not claim them as live.

## 3. Secrets to rotate at transfer (never copy — generate new)

Order matters — see [SECRET_ROTATION.md](SECRET_ROTATION.md):

- `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET`, `HANDL_TOKEN_KEY`
  (re-seal order: **token key first**, then session)
- `HANDL_ADMIN_PASSWORD`
- Resend API key (`HANDL_RESEND_API_KEY` / `HANDL_SMTP_PASSWORD`)
- Twilio auth token (`HANDL_TWILIO_TOKEN`)
- Stripe secret key + webhook signing secret
- OAuth client secrets (new apps from §2)
- `HANDL_AGENT_API_KEY`, `HANDL_OVERRIDE_CODE` (if used)
- Any `HANDL_BACKUP_S3_SECRET_KEY`

## 4. Compliance / legal handoff

- `docs/legal/AUTHORSHIP_STATEMENT.md` (signed) + `docs/legal/SIGN_THIS.md`
- `docs/legal/PRIVACY_POLICY.md`, `TERMS_OF_SERVICE.md` — update contact + entity
  name to the buyer
- `docs/legal/ASSET_PURCHASE_AGREEMENT.md` + `MUTUAL_NDA.md` — executed copies
- Pilot DPA stub in [PILOT_OFFER.md](PILOT_OFFER.md) — replace with negotiated DPA
  before production processing at scale
- Third-party terms review record ([THIRD_PARTY.md](THIRD_PARTY.md))
- Name/trademark: product is **handl-os**, mark unregistered, clearance pending
  — BUYER/OWNER actions (TESS + counsel). Docs to regenerate after any name
  change: README, FEATURES, PRODUCT_SHEET, `/trust` copy, tester brief
  ([NAMING.md](NAMING.md)).

## 5. Operational cutover

1. Transfer/re-create Railway project; mount volume; set env vars from
   [DEPLOY.md](DEPLOY.md) table.
2. Migrate `HANDL_DATA_DIR` volume (legacy `/root/.handl` → `/home/handl/.handl`
   if on the non-root image).
3. Point DNS (after domain registration); verify `/health`, `/trust`, admin
   bearer, signup→verify→trial.
4. Re-register OAuth apps (§2); connect Salesforce/HubSpot; run **Sync now**.
5. Configure Resend sending domain + Twilio webhook; test one mock and one real
   send; confirm `provider_id` in the audit log.
6. Restore-drill the newest backup into a scratch data dir (Gate 5 evidence).
7. Re-create automations (feedback reconciliation, triage pickup) under the
   buyer's account.
8. Rotate secrets (§3); retire old values.

## 6. What the OWNER must still do (D7 / D8 gates)

| Gate | Action |
|---|---|
| Domain | **Register handl-os.com** with the owner's card (~$15) — see [NAMING.md](NAMING.md) / [DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md). |
| Trademark | **TESS search + counsel clearance** on `handl-os` before brand investment. |
| D7 | Approve the prepared **git history force-push** (client-identity scrub). Until then history still has pre-scrub hits — working tree is clean. |
| D8 | Execute **secret rotation** ([SECRET_ROTATION.md](SECRET_ROTATION.md)). |
| — | Sign `docs/legal/AUTHORSHIP_STATEMENT.md` / `SIGN_THIS.md`. |
| — | Set Railway env vars (Resend/Twilio keys, `HANDL_EXTENSION_IDS`, `HANDL_ALLOWED_ORIGIN`, admin secrets, Stripe). |
| — | Migrate/confirm the Railway volume. |
| — | Approve deploy of the buyer-ready build. |
