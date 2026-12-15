# HANDL OS — Verification Report (evidence log)

Living evidence file for the Post-Work Marketability Acceptance Checklist.
Each entry: gate item, command, result. Independent verifier re-runs and signs
the scorecard. Security gates (0-partial, 1, 2, 3, 4) collected by Head of
Security 2026-12-14 against **v2.2.0 (af571bc)**. Product gates 12 (data room)
and the Phase 8 verification gate are recorded at the bottom
(**2026-12-15, v2.2.3 @ e083ba7 baseline + docs commits**).

## Gate 0 — Repository integrity (partial)

| Item | Evidence | Result |
|---|---|---|
| Forbidden files in `git ls-files` | `git ls-files \| grep -cE 'deliverables/\|ORCA_HANDOFF\|HANDL-QA-BRIEF\|oauth-apps/\|Handl\.app\|node_modules\|\.db$\|\.docx$\|\.pdf$\|\.zip$\|\.webloc$'` → `0` | PASS |
| Pre-scrub backup bundle outside repo | `ls ~/Documents/Handl_Client_Archive/handl-os-pre-scrub.bundle` (1,022,976 bytes) | PASS |
| Fresh-clone `git status` clean / `git fsck` | pending independent verifier | PENDING |
| `CHANGELOG.md` since v2.1.6 | `CHANGELOG.md` covers v2.1.6 → v2.2.3 with accurate version-bump points (`git log -G '2\.2\.' -- handl_backend/server.py`) | PASS (Phase 7) |

## Gate 1 — PII and client confidentiality

| Item | Evidence | Result |
|---|---|---|
| Working tree `scripts/pii_scan.sh` | `pii_scan: OK (11 patterns, no hits)` | PASS |
| Entire history clean | `git log --all -p \| grep -iE -f ~/.config/handl/pii_terms.txt \| wc -l` → **62** | **FAIL — blocked on owner-approved force-push** |
| Generic patterns in history | `git log --all -p \| grep -ic 'REDACTED_CLIENT\|REDACTED_CLIENT\|REDACTED_PATTERN'` → **98** | **FAIL — same blocker** |
| Sanitized history prepared | fresh clone + `git filter-repo` (content + message replacement) verified **0 hits**; clone at `~/Documents/Handl_Client_Archive/handl-filtered-history` | READY (not pushed) |
| Test fixtures fake-only | worker scrub: `Jordan Rivera`, `(555) 010-0199`, `example.com`/`.test` domains | PASS |
| Client-specific logic removed | denylist → `HANDL_BLOCKED_DOMAINS`; docstrings genericized | PASS |

## Gate 2 — Secrets

| Item | Evidence | Result |
|---|---|---|
| Secret scan of full history | pattern `sk-\|re_\|whsec_\|AC[a-f0-9]{32}\|-----BEGIN\|client_secret"` over 170,589-line history dump → **0 hits** (fake `whsec_test_789` allowed) | PASS |
| `.env.example` completeness | written 2026-12-14; verified complete vs code 2026-12-15 (every `os.environ` name; `HANDL_BACKUP_S3_*` names corrected) | PASS (Phase 7) |
| At-rest: AI/oauth keys sealed | Phase 2 commit `55bba76` seals `ai_credentials` + integration keys with `token_seal` (`seal1:`), legacy rows migrated on boot; `c828a2c` hashes API/site tokens (sha256 + `hmac.compare_digest`) | PASS (code + tests) |
| Raw `handl_pub_`/`handl_site_` at rest | hashed at rest per `c828a2c`; demo-DB SQL receipt pending independent verifier | PARTIAL |
| Owner rotation after scrub | `docs/SECRET_ROTATION.md` written; awaiting owner execution | OWNER |
| `/trust` wording vs `token_seal.py` | `29a7046` corrected to encrypt-then-MAC wording | PASS |

## Gate 3 — Tests and static analysis

| Item | Evidence | Result |
|---|---|---|
| Full suite isolated | `HOME=$(mktemp -d) HANDL_DATA_DIR=$(mktemp -d) PYTHONDONTWRITEBYTECODE=1 python3 handl_backend/test_handl.py` on clean af571bc → **OK** (count recorded in run; baseline grew past 338) | PASS |
| No Deprecation/Resource warnings | `python3 -W error::DeprecationWarning -W error::ResourceWarning ...` → **OK** (fixed in `fe81532`) | PASS |
| bandit | 22 findings (B608 code-controlled SQL identifiers with `?` params; B310 https urlopen to env-configured providers; B104 container bind) — justified in `SECURITY.md` §Bandit triage | PASS w/ justification |
| CI: tests, bandit, PII scan, pip-audit | workflow updated (`18a9038` PII job; `fe81532` dropped unused pip-audit → documented no-dependency position) | PASS |

## Gate 4 — Security runtime receipts (local instance v2.2.0)

Local: `HANDL_ADMIN_TOKEN=x HANDL_SESSION_SECRET=$(openssl rand -hex 32) HANDL_DATA_DIR=$(mktemp -d) PORT=8099 python3 handl_backend/server.py`

| Item | Evidence | Result |
|---|---|---|
| `/owner` signed out | `302` → `/` | PASS |
| Admin-email signup | `403 reserved_email` | PASS |
| Signup without verification | `verification_required:true, trial:false, active:false, plan_tier:none` — Pro locked until code | PASS |
| Cross-site POST (`Sec-Fetch-Site: cross-site`) | `403 origin_not_allowed` | PASS |
| GET on mutation routes | `/authority/freeze` `405`, `/helper/ask` `405` | PASS |
| `/health/egress` signed out | `401` | PASS |
| CSP | `script-src 'self'` (nonce-capable; **no** `unsafe-inline`, **no** `script-src-attr`); `frame-ancestors 'none'`; XFO `DENY`; `nosniff`; `Referrer-Policy: no-referrer` | PASS |
| JSON `no-store` | `/stale-pipeline/presets` → `Cache-Control: no-store` | PASS |
| Login lockout | 5× `401` then `403` on 6th attempt | PASS |
| X-Forwarded-For spoof | spoofed leftmost XFF still `403` while locked | PASS |
| Cookie flags | `HttpOnly; SameSite=Lax` + `Secure` on HTTPS (production receipt v2.2.0 deploy) | PASS |
| Tenant deletion completeness | `test_purge_deletes_and_audits` + Phase 2 full-purge test (`29a7046`) cover every `tenant_id` table | PASS (suite) |
| Browser CSP console (all tabs) | needs browser pass | PENDING |

## Gates 5–11 — Product (Roger's phases 3–6, 8)

PENDING. Durability/concurrency (Gate 5), orgs/packs (Gate 6), delivery/compliance
(Gate 7), claims parity (Gate 8), CRM/extension (Gate 9), billing (Gate 10),
deploy/ops (Gate 11). Contract for Gate 7 send paths: sealed keys, fail-closed
provider selection, HMAC webhooks into existing complaint signals, sandbox
receipts, real `provider_id` in audit rows (Head of Security design, approved).

## Gate 12 — Buyer data room

**PASS (Phase 7, 2026-12-15)** — README, ARCHITECTURE, DEPLOY, SECURITY, FEATURES,
THIRD_PARTY, HANDOFF_FOR_ACQUIRER, CHANGELOG (v2.1.6→v2.2.3), .env.example,
LICENSE, seed_demo.py all present and cross-checked against code
(commands + results in "Phase 7" and "Phase 8" below).

## Gate 13 — Legal / IP — OWNER attestations recorded

- **Client IP position: CONFIRMED UNNECESSARY for a release.** Owner written
  declarations (2026-12-14): "I am the sole owner of this development";
  "it does not [have an IP-assignment clause], this is all on my own volition."
  No consulting agreement grants a client ownership/work-for-hire/IP-assignment
  rights. Recorded on item 35 and in docs/legal/AUTHORSHIP_STATEMENT.md (pending
  signature).
- **Name/domain check (2026-12-14): OWNER HOLDS NO DOMAIN.** Owner statement:
  "I dont currently hold any domain on handl, i never officially registered
  it." Twelve obvious variants all show ACTIVE third-party registrations
  (handl.com, handlos.com, handl.ai, gethandl.com, handlapp.com, handl.app,
  handlos.app, handl.so, handlhq.com, handlsales.com, handlpipeline.com).
  USPTO TESS search remains a manual step (HANDL / HANDL OS, classes 009/042).
  Trademark distinctiveness of "Handl" is weak and the DNS namespace is
  crowded. Decision 2026-12-14: product name **handl-os**. Availability swept —
  handl-os.com/.app/.dev/.ai/.io all clear (no registration, no A record).
  Register handl-os.com; setup steps in docs/DNS_SENDING_DOMAIN.md. Owner decision 2026-12-14: "the name is not as important as the
  functions" — DROP WITHOUT THE DOMAIN. Listing runs on the Railway URL;
  handl-os.com moves to the acquirer handoff as a post-listing acquisition
  (~$15). Gate 7 real email stays mock until then; scorecard marks it open.
- **Drafts prepared (counsel review required before use):**
  docs/legal/AUTHORSHIP_STATEMENT.md (signature block),
  docs/legal/PRIVACY_POLICY.md (dealer=controller, HANDL=data processor,
  no-sale/no-training commitments), docs/legal/TERMS_OF_SERVICE.md,
  docs/legal/MUTUAL_NDA.md, docs/legal/ASSET_PURCHASE_AGREEMENT.md (skeleton).
- Remaining owner actions on this gate: (signature DONE 2026-12-14); run or
  delegate the USPTO TESS search; confirm which domain(s) are held; have
  counsel review the privacy/ToS/APA/NDA drafts; third-party terms review
  (Salesforce/HubSpot app terms, Twilio/Resend acceptable use).

**Highest-risk gate.** Consulting agreement / SOW review: confirm the client has
no ownership claim on code, workflows or derived IP; obtain written release if
any work-for-hire or IP-assignment clause exists. Name/logo USPTO + domain
check. AI-assisted authorship statement. Start this before any buyer contact —
it can block a sale by itself.

## Gates 14–15 — Demo/sales + owner actions

PENDING / OWNER. Owner actions: secret rotation (checklist ready),
history force-push approval (**open question on item 34**), Railway volume
confirm, deploy approvals, license choice.

## Disqualifier status (2026-12-14)

| # | Disqualifier | Status |
|---|---|---|
| 1 | Client/rep/customer data in tree or history | **OPEN** — history (62 hits) until force-push |
| 2 | Live secret committed, unrotated | CLEAR (0 scan hits; rotation pending owner) |
| 3 | Faked/mocked feature presented as working | CLEAR so far (mock sends labeled in tester brief; Voice hidden per D6) |
| 4 | Send path without approval/pinned template | CLEAR (policy fence + hold fix verified v2.1.6–2.2.0) |
| 5 | Data loss on restart | CLEAR (suite: `test_pipelines_stale_and_billing_survive_restart`, `test_admin_sessions_and_override_codes_survive_restart`, `test_stripe_cancellation_survives_restart_and_downgrades`) |
| 6 | Cross-org data visibility | PENDING Gate 6 |
| 7 | Unresolved client IP claim | CLEAR on owner attestations (2026-12-14); signature + TESS check remain |
| 8 | Backup never restored | PENDING Gate 5 restore drill |

---

# Phase 7 — Buyer data room (2026-12-15)

History rewrite intentionally skipped (owner gate D7). Working tree PII-clean.

| Item | File | Result |
|---|---|---|
| What HANDL OS is + screenshots + quickstart | `docs/README.md` | DONE (screenshot placeholders listed for capture) |
| Modules, data model, request flow, threading/lock, scheduler | `docs/ARCHITECTURE.md` | DONE (refreshed: CRM sync, full table list) |
| Railway + Docker, every env var, volume migration, backups, rotation | `docs/DEPLOY.md` | DONE (RUNBOOK folded in; `RUNBOOK.md` retired) |
| Current-state security doc | `docs/SECURITY.md` | DONE (root `SECURITY.md` is a pointer) |
| Feature matrix matching flags/UI | `docs/FEATURES.md` | DONE (UI tabs + `KNOWN_FLAGS` cross-checked; delivery honesty gap recorded) |
| License/API inventory | `docs/THIRD_PARTY.md` | DONE (stdlib/PSF, Chrome MV3, Resend/Twilio/Stripe/SFDC/HubSpot terms) |
| Transfer checklist | `docs/HANDOFF_FOR_ACQUIRER.md` | DONE (OAuth re-register table, D7/D8 owner gates) |
| CHANGELOG v2.1.6 → v2.2.3 | `CHANGELOG.md` | DONE (version bumps verified via `git log -G`) |
| Proprietary LICENSE | `LICENSE` | PRESENT (all rights reserved) |
| Complete `.env.example` | `.env.example` | DONE (every `os.environ` name in code; `HANDL_BACKUP_S3_*` names corrected) |
| Synthetic demo seed | `scripts/seed_demo.py` | DONE (60-opportunity CSV, stale xlsx/pdf, proposal drafts, audit sample; `--serve-seed` full HTTP flow) |

# Phase 8 — Verification gate (2026-12-15, v2.2.3)

All commands run on the working tree; no secrets printed; `~/.handl` untouched.

## 8.1 Full suite

```
HOME=$(mktemp -d) HANDL_DATA_DIR=$(mktemp -d) PYTHONDONTWRITEBYTECODE=1 \
  python3 handl_backend/test_handl.py
→ Ran 453 tests in 125.8–127.3s   OK   (baseline 453 @ e083ba7 — no regression)
```

## 8.2 bandit

```
python3 -m bandit -q -r handl_backend -x handl_backend/test_handl.py -ll
→ 30 findings: 15× B608 (code-controlled SQL identifiers, `?` params),
  14× B310 (https urlopen to env-configured providers), 1× B104 (bind 0.0.0.0
  only when PORT set). All justified in docs/SECURITY.md §Bandit triage.
  High severity: 0.
```

## 8.3 PII scan

```
scripts/pii_scan.sh
→ pii_scan: OK (10 patterns, no hits)   [one CHANGELOG client-name hit
  found and genericized before this receipt; rescan clean]
```

## 8.4 Concurrency + restart

```
PYTHONPATH=handl_backend python3 -m unittest \
  test_handl.TestRestartPersistence test_handl.TestConcurrencySmoke -v
→ Ran 4 tests in 1.0s   OK
  (pipelines/stale/billing survive restart; admin sessions + override codes
   survive restart; Stripe cancellation survives restart; 20 concurrent
   logins + /health p95 < 1s)
```

## 8.5 Local smoke (17/17)

```
HANDL_ADMIN_TOKEN=test HANDL_SESSION_SECRET=test32charsminimumsecret \
HANDL_DATA_DIR=$(mktemp -d) PORT=8099 python3 handl_backend/server.py
```

| Step | Result |
|---|---|
| signup (`smoke.owner@handl-os.test`) | PASS HTTP 200, `org_id` minted, `verification_required=true` |
| verify (admin-issued code; no `HANDL_DEV_MODE`) | PASS `trial=true`, `plan_tier=trial` |
| create/confirm org (`GET /org`) | PASS `pack=solar_residential` |
| invite rep | PASS after admin seat grant (trial default is 1 seat); `join_link` minted |
| demo CSV | PASS |
| stale report | PASS `rows=2 blank=1` (Last-Activity staleness) |
| export xlsx / pdf | PASS bytes=6720 (`PK`) / 2560 (`%PDF`) |
| proposal draft | PASS `body_len=737` (facts-only) |
| approve + send | PASS `provider=mock_email`, `provider_id=email_…` |
| audit shows provider | PASS (`proposal.provider`, authority chain, activity log) |
| `/owner` signed out / non-admin | PASS 302 → `/` both |
| `/owner` admin bearer | PASS 200 (`/admin/tenants`) |

## 8.6 FEATURES ↔ UI parity

UI tabs extracted from `handl_backend/server.py` match `docs/FEATURES.md`
exactly (Movement … Account & Billing; Voice = `voice_coach` flag only;
Command Center admin-only). `entitlement.KNOWN_FLAGS` =
`(adoption_coach, free_tier, roles_visibility, sso_copy, trial_banner,
voice_coach, whats_new)` — documented in FEATURES/DEPLOY.

## 8.7 OWNER must do (before any deploy/sale)

1. **D8 — rotate secrets**: `docs/SECRET_ROTATION.md` order
   (`HANDL_TOKEN_KEY` first, then `HANDL_SESSION_SECRET`, admin token/password,
   Resend/Twilio, Stripe, OAuth client secrets).
2. **D7 — approve git history force-push** (sanitized clone ready;
   working tree already clean).
3. Set Railway env vars: Resend/Twilio keys, `HANDL_EXTENSION_IDS`,
   `HANDL_ALLOWED_ORIGIN`, `HANDL_ADMIN_*`, `HANDL_SESSION_SECRET`,
   `HANDL_TOKEN_KEY`, `HANDL_STRIPE_WEBHOOK_SECRET`, backup S3 if used.
4. Migrate/confirm the Railway volume (`HANDL_DATA_DIR`).
5. Approve deploy of the buyer-ready build.
6. Register `handl-os.com` (optional at listing) + Resend sending domain.
7. Re-register OAuth apps under the buyer's accounts
   (`docs/HANDOFF_FOR_ACQUIRER.md` §2).

## 8.8 Commit receipts (local only — NO push, NO deploy)

| SHA | Subject |
|---|---|
| 000464e | docs: data-room README + architecture refresh; fold RUNBOOK into DEPLOY.md |
| 58ed8f8 | docs: current-state SECURITY, FEATURES vs flags, THIRD_PARTY, acquirer handoff |
| 992a3ac | docs+seed: CHANGELOG v2.2.1-2.2.3, complete .env.example, richer demo seed |
| (this commit) | docs: Phase 8 verification receipts + bandit count refresh |

