# handl-os — Pilot offer

**Offer:** 60-day paid pilot for one sales team (up to 10 seats).
**Product:** handl-os ([NAMING.md](NAMING.md)) ·
**DPA stub:** section below, superseded by a negotiated DPA before production
processing at scale.

## Commercial terms

| Item | Amount | When |
|---|---|---|
| Setup (one-time) | **$1,500** | On kickoff |
| Subscription | **$1,000–1,500 / month** | Monthly in advance, by seats + industry pack |
| Pilot length | **60 days** | Then month-to-month or annual |

### Setup includes

- Workspace provisioning (org, seats, industry pack)
- Stale-pipeline CSV import **or** read-only Salesforce/HubSpot connection
- Proposal follow-up templates with your company facts and signature block
- Send-authority policy configuration (human approve default; optional
  pinned-template auto-send)
- TCPA/CAN-SPAM controls check (STOP/START, quiet hours, unsubscribe footer)
- Admin walkthrough + audit log tour

### Subscription includes

- All operational features in [PRODUCT_SHEET.md](PRODUCT_SHEET.md) /
  [FEATURES.md](FEATURES.md)
- Email support (business-hours response)
- Version updates during the pilot

### Not included

- Third-party SMS/email carrier fees (your Twilio/Resend accounts)
- Custom CRM write-back, SSO, or bespoke integrations
- Guarantees of delivery volume, inbox placement, or close rates

## Success criteria (reviewed at day 60)

1. Stale-pipeline report run weekly against your real Last-Activity data
2. At least one proposal follow-up sent under send authority (approved or pinned)
3. Compliance controls exercised (opt-out or quiet-hours path observed in audit)
4. Manager visibility: per-rep export used at least once

## Data processing addendum (stub)

**Status: stub — starting point for counsel. Not legal advice. Not a signed
DPA.** Reference it from any order form or MSA as "the DPA stub in the pilot
offer, to be replaced by a negotiated DPA." Related documents:

- [../legal/PRIVACY_POLICY.md](../legal/PRIVACY_POLICY.md) — controller/processor roles
- [../legal/TERMS_OF_SERVICE.md](../legal/TERMS_OF_SERVICE.md) — service terms
- [../legal/MUTUAL_NDA.md](../legal/MUTUAL_NDA.md) — diligence NDA
- [SECRET_ROTATION.md](SECRET_ROTATION.md) / [DEPLOY.md](DEPLOY.md) — where data lives

1. **Roles.** Customer is the controller of personal data uploaded to handl-os
   (leads, contacts, proposal facts). Provider processes that data solely to
   deliver the service under this pilot.
2. **Scope.** Processing includes storage, display, CRM read-only sync,
   outbound email/SMS drafting and send through Customer-configured providers,
   and audit logging.
3. **Subprocessors.** Hosting and the Customer-configured delivery providers
   (e.g. Resend, Twilio, Stripe for billing) act as subprocessors. Provider will
   maintain a current list.
4. **Security.** Access controls, encryption in transit, sealed secrets at rest
   for integration credentials, tenant deletion on request.
5. **Deletion.** On written request after pilot end, Provider will delete or
   return Customer personal data within 30 days, except records Provider must
   keep by law (e.g. billing, audit of sends).
6. **Breach.** Provider will notify Customer without undue delay after
   confirming a personal-data breach affecting Customer data.
7. **Location / transfers.** Data is stored where the service is deployed
   (see DEPLOY.md). Cross-border transfers will be covered by an appropriate
   mechanism before production use outside that region.
8. **Term.** This stub is superseded by a negotiated DPA before any production
   processing at scale.

## Acceptance

A pilot starts on receipt of the setup payment and a countersigned copy of this
offer (or a master services agreement referencing it). Either party may end the
pilot at day 60 without further obligation beyond fees already earned.

Contact: <owner email — fill in> · Company: <legal entity — fill in>
