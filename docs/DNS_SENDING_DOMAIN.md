# Sending-domain setup — handl-os (checklist)

Owner decision 2026-12-14: product domain = **handl-os** variant. Availability
swept the same day: `handl-os.com`, `handl-os.app`, `handl-os.dev`,
`handl-os.ai`, `handl-os.io` all show no registration and no A record.
**Recommendation: register `handl-os.com`** (~$10-15/yr at any registrar).

## 1. Register (owner)

- Registrar of choice (Cloudflare, Namecheap, Google Domains successor, etc.)
- Enable auto-renew + registrar lock + whois privacy.
- Point nameservers at the registrar's defaults for now (DNS managed there
  or later at Cloudflare).

## 2. Resend sending domain (enables Gate 7 real email)

In the Resend dashboard: **Domains → Add Domain → `handl-os.com`**, then add
the records Resend shows (typical set):

| Type | Host | Value (from Resend) | Purpose |
|---|---|---|---|
| TXT | `send._domainkey` | (DKIM public key from Resend) | DKIM signing |
| TXT | `@` or `send` | `v=spf1 include:amazonses.com ~all` (as shown) | SPF |
| MX | `send` | feedback loop / inbound (as shown) | bounce/complaint routing |
| TXT | `_dmarc` | `v=DMARC1; p=none; rua=mailto:dmarc@handl-os.com` | DMARC (start with p=none) |

Wait for Resend to show **Verified**, then send a test and check the headers
(DKIM=pass, SPF=pass).

## 3. Point the app at it

- Railway env: `HANDL_EMAIL_FROM="Handl <no-reply@handl-os.com>"` (or the
  verified sender Resend shows).
- `HANDL_SMTP_HOST=smtp.resend.com`, `HANDL_SMTP_PASSWORD=<Resend API key>`
  (key handling per docs/SECRET_ROTATION.md if rotating).
- Reply-To for transactional mail: the dealer's own address where relevant.

## 4. Optional but recommended

- A/AAAA + Cloudflare proxy on `@` and `www` → marketing site or the app.
- CNAME `app.handl-os.com` → Railway target, so the demo URL is branded.
- Google Workspace (or similar) on `handl-os.com` for owner mail, so dmarc@
  and support@ exist.

## 5. Gate 7 acceptance tie-in

With the domain verified, the proposal email test (PDF attached, real
`provider_id` in the audit row) can run from a real sender instead of mock —
that is the delivery evidence the acceptance checklist wants.
