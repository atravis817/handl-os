# Handl OS — Full Handoff for Orca.dev

**Product:** Handl OS (*"You sell. Handl the rest."*)  
**Repository:** `https://github.com/atravis817/handl-os` (`main`)  
**Local Workspace:** `/Users/at914/Desktop/Handl`  
**Live Production URL:** `https://handl-os-production.up.railway.app/`  
**Owner Command Center:** `https://handl-os-production.up.railway.app/owner` (and `🛡️ Command Center` tab in-app)

---

## 1. Architecture & Codebase
Zero-dependency Python 3 backend + vanilla HTML/CSS/JS frontend (`handl_backend/`):
- `handl_backend/server.py` — Headless REST API, iOS-installable PWA (`/manifest.json`, `/icon.svg`), UI (`Mission Control`, `Sign-Off Queue`, `Relay Helper`, `Pipeline & Stages`, `Opportunity Miner`, `Voice Coaching`, `Tech Stack & Vault`, `Audit & Autonomy Log`, `Account & Billing`, `Command Center`), `/owner`, `/auth/signup`, `/auth/verify`, `/auth/login`, `/auth/logout`, `/billing/webhook`, `/feedback`.
- `handl_backend/entitlement.py` — `EntitlementKillSwitch` with SQLite persistence (`~/.handl/handl.db` → `tenants` table).
- `handl_backend/approval_queue.py` — `ApprovalQueue` with SQLite persistence (`queue` & `audit_log` tables), deduplication, and mandatory disclaimer guardrails.
- `handl_backend/triage.py` — Deterministic CSV triage (`Stage 4 > 14d`, `Track C` / `Missing Docs`, `Open Cases`) + multi-stage `Opportunity Miner`.
- `handl_backend/integrations.py` — Tech Stack & Vault plugin registry (`~/.handl/connections.json`) with configurable retention days.
- `handl_backend/model_adapter.py` — Model-agnostic `AgenticModelAdapter` (`DefaultTemplateAdapter` fallback).
- `handl_backend/mail_intake.py` — macOS AppleScript (`osascript`) local Mail.app inbox reader.
- `handl_backend/test_handl.py` — Unit & HTTP integration tests (`python3 -m unittest discover -s handl_backend -v`).

---

## 2. Production Infrastructure (Railway)
- **Project:** `https://railway.com/project/cf50a120-8849-4641-9bed-cd4398e75647`
- **Service:** `handl-os` (`production`, Port `8080`, `Dockerfile` + `Procfile`)
- **Persistent Volume:** `/root/.handl` (stores `handl.db` and `connections.json` across deploys)
- **Environment Variables:**
  - `HANDL_ADMIN_TOKEN` (set in Railway Variables; rotate in production)
  - `HANDL_SESSION_SECRET` (set in Railway Variables; rotate in production)
  - `HANDL_ALLOWED_ORIGIN=https://handl-os-production.up.railway.app`
  - `HANDL_STRIPE_WEBHOOK_SECRET` *(optional until Live Stripe)*

---

## 3. Stripe Billing (Sandbox / Test Mode)
- **Product:** `prod_Vlki6yER7wblJg` (**Handl Pro**, `$49.00 USD / month`)
- **Price:** `price_1UkDDHDdmpbdczjMjhjdRyuB`
- **Payment Link:** `https://buy.stripe.com/test_28EaEX296cwtbQd9AXb3q01`
- **Webhook:** `we_1UkDDIDdmpbdczjMOsmYp1RS` → `https://handl-os-production.up.railway.app/billing/webhook`

---

## 4. Reference Docs
- [RUNBOOK.md](file:///Users/at914/Desktop/Handl/RUNBOOK.md) — Production & operations runbook
- [deliverables/](file:///Users/at914/Desktop/Handl/deliverables/README.md) — Product discovery, workflow analysis, PRD, architecture, and security docs
- [Handl_OS_QA_Audit_Prompt.pdf](file:///Users/at914/Desktop/Handl/Handl_OS_QA_Audit_Prompt.pdf) — Unattended QA & UI audit prompt
