# handl-os

**Stale-pipeline recovery and compliant proposal follow-up for residential
solar and home-services sales teams.** A single workbench: import Salesforce
opportunity exports, find stalled deals, draft proposal follow-ups in the
team's own words, approve and send, and keep every open deal moving — with a
send-authority model that never lets a message leave without explicit human
action or a pinned approved template.

Product name: **handl-os** (see `docs/NAMING.md`). Domain `handl-os.com`
pending owner registration; trademark clearance pending.

## What it does

- **Stale-pipeline report** — Last-Activity staleness (never Last Modified),
  blank-activity second pass, primary-contact join, cleanup rules
  (duplicates, placeholder emails, phone fallback, out-of-state flags),
  saved filter presets, team roster with exclusions, per-rep `.xlsx` / `.pdf`
  exports, read-only throughout.
- **Proposal follow-up composer** — facts-only playbook email (payment-led,
  warranties, next-step ask, Spanish option), PDF attachment with honesty
  (the body only claims an attachment when one exists), per-email approval,
  one-push Approve+Send, chained nudge drafts.
- **Movement screen** — the trust surface: every process stream itemized
  (needs-you lane, approvals, sends, stale chase, agent jobs) with honest
  `authority_state` and reversibility. The daily digest collapses prompts to
  one surface with audited vetoes.
- **Send authority** — graduated: drafts by default; human one-push sends;
  policy auto-send on approved templates only (hash-pinned skeleton + typed
  facts), with per-agent scopes, blast-radius caps, fail-closed caps, and a
  hash-chained audit log. Free-form / AI text always waits in needs-you.
- **Intake** — notes, transcript, and proposal-template deal context, sealed at
  rest with retention purge; style learning drafts in the team's voice.
- **Multi-seat orgs + industry packs** — owner/manager/rep visibility,
  invites, `solar_residential` (default), `roofing_hvac`, `general_b2b` packs.

## Quickstart (local)

```sh
cp .env.example .env   # fill required values; see docs/DEPLOY.md
HOME=$(mktemp -d) HANDL_DATA_DIR=$(mktemp -d) PORT=8099 \
  python3 handl_backend/server.py
```

Open `http://127.0.0.1:8099`. No pip dependencies — Python 3.9+ stdlib only.

## Tests

```sh
HOME=$(mktemp -d) HANDL_DATA_DIR=$(mktemp -d) PYTHONDONTWRITEBYTECODE=1 \
  python3 handl_backend/test_handl.py
```

## Documentation

Start at `docs/DATA_ROOM_INDEX.md` (buyer reading order). Also:

- `docs/NAMING.md` — name posture (handl-os, domain, trademark)
- `docs/PRODUCT_SHEET.md` — one-pager (problem, ROI, pricing, CTA)
- `docs/PILOT_OFFER.md` — pilot terms + DPA stub
- `docs/DEMO_PACKAGE.md` — how to run the buyer demo
- `docs/DEPLOY.md` — deploy (Docker/Railway), env vars, volume, backups
- `docs/SECURITY.md` + `SECURITY_KIT_HANDL.md` — controls and findings
- `docs/VERIFICATION_REPORT.md` — acceptance evidence
- `docs/legal/` — authorship statement, privacy, ToS, NDA, APA skeleton
- `docs/DNS_SENDING_DOMAIN.md` — sending-domain setup for real email
- `docs/SECRET_ROTATION.md` — owner rotation checklist

## Status

Production-hardened (auth, sealed secrets, tenant deletion, CSP nonces,
send-authority audit). Mock senders by default; real Resend/Twilio delivery
wires in via env. License: proprietary — see `LICENSE`.
