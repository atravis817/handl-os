# handl-os — Data room

**Stale-pipeline recovery and compliant proposal follow-up for residential
solar and home-services sales teams.**

handl-os is a single workbench: import Salesforce opportunity exports, find
stalled deals, draft proposal follow-ups in the team's own words, approve and
send, and keep every open deal moving — with a send-authority model that never
lets a message leave without explicit human action or a hash-pinned approved
template.

This folder is the buyer/technical data room. Start at [DATA_ROOM_INDEX.md](DATA_ROOM_INDEX.md) for the buyer reading order.

## What it is

| | |
|---|---|
| Category | Vertical SaaS workbench (solar / home-services pipeline recovery) |
| Shape | Single-process Python 3.9+ **stdlib-only** backend + inline SPA (no pip runtime deps) |
| Data | One SQLite file (`HANDL_DATA_DIR`), WAL, single-writer lock, tenant-scoped |
| Billing | Stripe checkout + subscriptions (mock/test ready) |
| Delivery | Resend (email) / Twilio (SMS) fail-closed; mock senders for local/demo |
| Deploy | Docker image + Railway volume; refuses to boot without a writable data dir |
| License | Proprietary — see `/LICENSE` |

## Screenshots (placeholders)

Capture these against a seeded demo org (`python3 scripts/seed_demo.py --serve-seed <url>`)
before any buyer walkthrough. Keep all names synthetic (`example.com` / `555-01xx`).

| Placeholder | Screen | What to show |
|---|---|---|
| `docs/screenshots/01-movement.png` | Movement | Trust surface: needs-you lane, approvals, sends, honest `authority_state` |
| `docs/screenshots/02-stale-report.png` | Mission → Stale pipeline | Last-Activity staleness list, blank-activity pass, filters/roster |
| `docs/screenshots/03-stale-export.png` | Stale export | Per-rep `.xlsx` / `.pdf` download |
| `docs/screenshots/04-proposal-draft.png` | Proposal follow-up | Facts-only draft, attachment honesty, Approve+Send |
| `docs/screenshots/05-signoff.png` | Sign-Off Queue | Held items, one-push approve/send, audit trail |
| `docs/screenshots/06-owner.png` | Command Center (`/owner`, admin only) | Tenant/entitlement controls |

## Quickstart (local)

```sh
cp .env.example .env          # fill required values; see docs/DEPLOY.md
HANDL_ADMIN_TOKEN=test-admin \
HANDL_SESSION_SECRET=test32charsminimumsecret \
HANDL_DATA_DIR=$(mktemp -d) \
HANDL_ALLOW_MOCK_PROVIDERS=1 \
PORT=8099 python3 handl_backend/server.py
```

Open `http://127.0.0.1:8099`. No pip dependencies — Python 3.9+ stdlib only.

Demo data (100% synthetic):

```sh
python3 scripts/seed_demo.py                 # writes ./demo/ CSVs (60 opportunities)
python3 scripts/seed_demo.py --serve-seed http://127.0.0.1:8099
```

## Documentation map

| Doc | Contents |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Modules, SQLite data model, request flow, threading/DB lock, scheduler |
| [DEPLOY.md](DEPLOY.md) | Docker + Railway, every env var, volume migration, backups, ops runbook |
| [SECURITY.md](SECURITY.md) | Current-state controls, residual risks, disclosure contact |
| [FEATURES.md](FEATURES.md) | Feature matrix (Operational / Beta / Not included) matched to flags |
| [THIRD_PARTY.md](THIRD_PARTY.md) | Dependency + platform API license inventory |
| [HANDOFF_FOR_ACQUIRER.md](HANDOFF_FOR_ACQUIRER.md) | Transfer checklist (domains, Railway, Stripe, OAuth apps, secrets) |
| [SECRET_ROTATION.md](SECRET_ROTATION.md) | Owner rotation order (`HANDL_TOKEN_KEY` before session secret) |
| [VERIFICATION_REPORT.md](VERIFICATION_REPORT.md) | Acceptance receipts (commands + results) |
| [DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md) | Sending-domain setup for real email |
| `legal/` | Authorship statement, privacy, ToS, NDA, APA skeleton |

## Status

Production-hardened (auth, sealed secrets, tenant deletion, CSP nonces,
send-authority audit). Mock senders by default; real Resend/Twilio delivery
wires in via env. Version marker: `HANDL_VERSION` in `handl_backend/server.py`.
