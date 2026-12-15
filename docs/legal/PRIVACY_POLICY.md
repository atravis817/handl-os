# HANDL OS Privacy Policy

**Status: DRAFT for owner review.** Covers homeowner PII processed on dealers'
behalf (data-processor role).

## Roles

- **Dealer (customer) = data controller.** The sales organization using
  HANDL OS decides what homeowner/prospect data to collect and why.
- **HANDL OS = data processor.** We process personal data only on the
  dealer's instructions to provide the service (pipeline storage, drafting,
  exports, follow-up tooling).

## Data we process (per dealer)

- Contact details (name, email, phone, mailing address)
- Deal/opportunity records imported from CRM or CSV (stage, amounts, dates,
  notes)
- Voice/photo/template intake content the dealer chooses to upload
- Account data (user email, role, auth credentials)

## What we do not do

- We do **not** sell personal data.
- We do **not** train AI models on dealer or homeowner data.
- We do **not** use homeowner data for our own marketing.
- Sends never leave the system without the dealer's explicit action or a
  pinned approved template (see the send-authority model).

## Retention & deletion

- Intake media is sealed at rest and purged on a per-kind retention schedule.
- On dealer request (account closure), all tenant-scoped data is deleted,
  including every table keyed by the tenant id.
- Backups follow the documented retention window; deleted data ages out of
  backups per the DEPLOY doc.

## Security (summary)

- Secrets sealed at rest (encrypt-then-MAC); API/site tokens hashed.
- Role-based access; session cookies HttpOnly + SameSite + Secure.
- Hash-chained audit log of agent and send actions.
- Full detail: docs/SECURITY.md and SECURITY_KIT_HANDL.md.

## Subprocessors

Resend (email delivery), Twilio (SMS delivery), Stripe (billing), Salesforce /
HubSpot / Google / Microsoft (optional dealer-connected CRM/mail), Railway
(hosting). Each dealer enables only the connectors it uses.

## Contact

Owner contact to be filled before publication: ______________

_Draft 2026-12-14. Not legal advice — counsel review required, especially for
jurisdiction-specific privacy law (GDPR/CCPA) if selling into those markets._
