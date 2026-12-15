# Third-party terms & dependency inventory

## Runtime dependencies

**None.** The backend is Python 3.9+ standard library only (sqlite3,
http.server, urllib, hmac, hashlib, ssl, smtplib, zipfile). No pip packages at
runtime. That is a deliberate selling point: tiny supply-chain surface.

Dev/test tooling (optional, not shipped): `bandit` (static analysis),
`git-filter-repo` (one-time history scrub), browser automation for QA.

## Platform APIs used (by feature)

| Service | Purpose | Terms / acceptable use notes |
|---|---|---|
| Railway | Hosting | Standard PaaS terms; data processing addendum available. |
| Resend | Transactional email (proposal/follow-up sends) | AUP forbids spam/purchased lists; Handl sends are dealer-approved or template-pinned per send. Requires DKIM/SPF on a verified domain (docs/DNS_SENDING_DOMAIN.md). |
| Twilio | SMS (one-push / policy sends) | AUP + TCPA obligations sit with the dealer as sender of record; STOP/START opt-out is implemented on the inbound webhook. |
| Stripe | Billing (checkout, subscriptions, billing portal) | Standard Stripe terms; webhook signatures verified; test-mode recommended until launch. |
| Salesforce (REST/SOQL) | Optional CRM sync (read-only opportunities + contact roles) | Connected-app terms; OAuth tokens sealed at rest; dealer authorizes access. |
| HubSpot (CRM v3) | Optional CRM sync (deals + contacts) | App terms; same token handling. |
| Google (OAuth) | Optional connector (mail/calendar per scope) | API services user data policy; limited scopes; tokens sealed. |
| Microsoft (Graph) | Optional connector | Microsoft API terms; same handling. |
| Chrome extension APIs | Optional page import to Handl | Minimal host permissions (CRM/mail hosts only); Bearer-key import, no cookie auth. |

## Chrome extension

Manifest permissions are minimal (`activeTab`-style host matches for CRM and
mail hosts). No broad `<all_urls>`. Version bumped per release. Distribute via
Chrome Web Store only if the extension ships; otherwise it remains an internal
tool (mark "Not included" in FEATURES if so).

## Fonts / assets

`handl_logo*.png`, `handl_icon*.png` — owner's own assets (record origin in
AUTHORSHIP_STATEMENT).

## License position

All first-party code is proprietary (see `LICENSE`). No copyleft code is
linked into the product. Stdlib is PSF-licensed (permissive). Before sale,
confirm each platform's assignment/consent requirements (Railway project
transfer, Stripe account, OAuth app ownership) — see
docs/HANDOFF_FOR_ACQUIRER.md.
