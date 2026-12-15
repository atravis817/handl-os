# Third-party terms & dependency inventory

## Runtime dependencies

**None.** The backend is Python 3.9+ standard library only (`sqlite3`,
`http.server`, `urllib`, `hmac`, `hashlib`, `ssl`, `smtplib`, `zipfile`,
`http.cookies`, `secrets`, …). No pip packages at runtime. That is a deliberate
selling point: tiny supply-chain surface. `Dockerfile` is `python:3.11-slim` +
stdlib only.

Dev/test tooling (optional, **not shipped**): `bandit` (static analysis),
`git-filter-repo` (one-time history scrub), browser automation for QA, and
`tools/` npm CLIs (`@hubspot/cli`, `@salesforce/cli`) used only for connected-app
scaffolding — run `npm audit` there before use.

### Standard library license

Python stdlib is PSF-licensed (permissive). No copyleft code is linked into the
product. First-party code is proprietary — see `/LICENSE`.

## Platform APIs used (by feature)

| Service | Purpose | Terms / acceptable use notes |
|---|---|---|
| Railway | Hosting + volume | Standard PaaS terms; data processing addendum available. Project transfer rules apply at sale (see HANDOFF_FOR_ACQUIRER). |
| Resend | Transactional email (proposal/follow-up sends, verification codes via SMTP-compatible path) | AUP forbids spam/purchased lists; Handl sends are dealer-approved or template-pinned per send. Requires DKIM/SPF on a verified domain ([DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md)). API key stored sealed / env-only. |
| Twilio | SMS (one-push / policy sends) | AUP + TCPA obligations sit with the dealer as sender of record; STOP/START opt-out is implemented on the inbound webhook; quiet hours enforced. Auth token env-only. |
| Stripe | Billing (checkout, subscriptions, billing portal, webhooks) | Standard Stripe terms; webhook signatures verified (HMAC, 300s tolerance); test-mode recommended until launch. |
| Salesforce (REST/SOQL) | Optional **read-only** CRM sync (opportunities + contact roles) | Connected-app terms; OAuth PKCE S256, tokens sealed at rest (`seal1:`); dealer authorizes access; no write-back. |
| HubSpot (CRM v3) | Optional **read-only** CRM sync (deals + contacts) | App terms; same token handling; no write-back. |
| Google (OAuth) | Optional connector (Gmail read scope) | Google API Services User Data Policy; limited scopes; tokens sealed. **Not** Sign-in-with-Google. |
| Microsoft (Graph) | Optional connector (Mail.Read) | Microsoft API terms; same handling. **Not** Sign-in-with-Microsoft. |
| Gemini / OpenAI / Anthropic / Grok model APIs | Optional AI drafting (BYO key or platform key) | Provider terms; keys sealed at rest; platform key enables credit metering. No customer data used for provider training beyond what the provider terms allow — see privacy policy. |

## Chrome extension (`extension/`)

Manifest v3 (`extension/manifest.json`).

| Item | Value |
|---|---|
| Permissions | `activeTab`, `scripting`, `storage`, `alarms`, `tabs` |
| Host permissions | App origin only (`https://handl-os-production.up.railway.app/*`) |
| Content-script matches | Narrow CRM/mail hosts only (Salesforce, HubSpot, ServiceTitan, JobNimbus, Roofr, Pipedrive, Close, Zoho, Dynamics, Outlook, Gmail) — **no** `<all_urls>` |
| Auth | Per-tenant API key as `Authorization: Bearer …`. No cookie auth, no session reuse. |
| Server gate | `chrome-extension://<id>` origins must be pinned in `HANDL_EXTENSION_IDS` (CSRF carve-out) |

Chrome extension APIs used: standard MV3 `chrome.tabs` / `chrome.scripting` /
`chrome.storage` / `chrome.alarms`. Distribute via Chrome Web Store only if the
extension ships publicly; otherwise it remains an internal tool.

## Fonts / assets

`handl_logo*.png`, `handl_icon*.png`, `handl_apple_touch.png` — owner's own
assets (origin recorded in `docs/legal/AUTHORSHIP_STATEMENT.md`).

## License position

All first-party code is proprietary (see `/LICENSE`). No copyleft code is
linked into the product. Before sale, confirm each platform's
assignment/consent requirements (Railway project transfer, Stripe account,
OAuth app ownership/re-registration) — see
[HANDOFF_FOR_ACQUIRER.md](HANDOFF_FOR_ACQUIRER.md).
