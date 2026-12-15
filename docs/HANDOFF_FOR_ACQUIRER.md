# HANDL OS — Acquirer handoff checklist

Accounts to transfer or recreate, and secrets to rotate at transfer. Owner
identifiers and secret values are intentionally NOT in this document.

## Accounts / assets

| # | Asset | Where | Transfer notes |
|---|---|---|---|
| 1 | Source repo | GitHub `handl-os` | Transfer repo or export bundle; revoke old collaborator tokens. History is sanitized (see VERIFICATION_REPORT Gate 1). |
| 2 | Production app | Railway project (service + volume) | Project transfer or re-create; migrate the volume (`HANDL_DATA_DIR`) once. |
| 3 | Domain | **handl-os.com (to be registered by owner)** | Transfer registrar lock + auth code; update DNS for Resend + app CNAME. |
| 4 | Email sending | Resend account + verified `handl-os.com` domain | Domain verification + DKIM keys; API keys rotated. |
| 5 | SMS | Twilio account + number | Number port/transfer; auth token rotated; webhook URL updated. |
| 6 | Billing | Stripe account (or new account + data migration) | Business details, payout account, webhook endpoints + signing secrets. |
| 7 | Salesforce connected app | Salesforce org (developer/production) | Consumer key/secret per OAuth apps; callback URL update. |
| 8 | HubSpot app | HubSpot developer account | Client id/secret; redirect URIs. |
| 9 | Google OAuth app | Google Cloud console | OAuth client id/secret; consent screen ownership. |
| 10 | Microsoft OAuth app | Entra ID app registration | Client id/secret/tenant; redirect URIs. |
| 11 | Chrome Web Store listing (if shipped) | Chrome Web Store developer account | Listing transfer per Google's process. |
| 12 | Demo/staging | Separate Railway service or local seed | `scripts/seed_demo.py` builds a synthetic demo org. |
| 13 | Backup bucket (optional) | S3/R2 bucket for SQLite backups | Credentials + bucket policy. |

## Secrets to rotate at transfer (never copy — generate new)

- `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET`, `HANDL_TOKEN_KEY`
  (re-seal order: see docs/SECRET_ROTATION.md — token key first, then session)
- `HANDL_ADMIN_PASSWORD`
- Resend API key (`HANDL_SMTP_PASSWORD` / `HANDL_RESEND_API_KEY`)
- Twilio auth token (`HANDL_TWILIO_TOKEN`)
- Stripe secret key + webhook signing secret
- OAuth client secrets (Salesforce, HubSpot, Google, Microsoft)
- Any `HANDL_BACKUP_S3_SECRET`

## Compliance / legal handoff

- `docs/legal/AUTHORSHIP_STATEMENT.md` (signed)
- `docs/legal/PRIVACY_POLICY.md`, `TERMS_OF_SERVICE.md` — update contact + entity
  name to the buyer
- `docs/legal/ASSET_PURCHASE_AGREEMENT.md` + `MUTUAL_NDA.md` — executed copies
- Third-party terms review record (`docs/THIRD_PARTY.md`)

## Operational

- Uptime monitor on `/health` (set up + alert email)
- Nightly jobs: feedback reconciliation + triage pickup automations
  (re-create under the buyer's account)
- Docs to regenerate after any name change: README, FEATURES, /trust copy,
  tester brief
