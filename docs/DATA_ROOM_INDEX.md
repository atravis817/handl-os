# handl-os — Data room index

Every document a buyer opens, in reading order. One line each. Start at 1.

| # | Document | What it is |
|---|---|---|
| 1 | [PRODUCT_SHEET.md](PRODUCT_SHEET.md) | One-pager: problem, who it is for, ROI math, pricing, included/not included, CTA. |
| 2 | [NAMING.md](NAMING.md) | Name posture: product is **handl-os**; domain pending owner registration; trademark clearance pending. |
| 3 | [DEMO_PACKAGE.md](DEMO_PACKAGE.md) | How to run the buyer demo yourself (seed_demo.py, key screens, simulated vs real). |
| 4 | [PILOT_OFFER.md](PILOT_OFFER.md) | 60-day pilot commercial terms + DPA stub (starting point for counsel). |
| 5 | [FEATURES.md](FEATURES.md) | Feature matrix — Operational / Beta / Not included, matched to flags and tests. |
| 6 | [README.md](README.md) | Data-room landing: what it is, shape of the system, quickstart, screenshot placeholders. |
| 7 | [ARCHITECTURE.md](ARCHITECTURE.md) | Modules, SQLite data model, request flow, scheduler. |
| 8 | [SECURITY.md](SECURITY.md) | Current-state controls, residual risks, disclosure contact. |
| 9 | [../SECURITY_KIT_HANDL.md](../SECURITY_KIT_HANDL.md) | Deeper security kit / findings record. |
| 10 | [VERIFICATION_REPORT.md](VERIFICATION_REPORT.md) | Acceptance evidence: PII history scrub, 486 tests, runtime gates, independent passes. |
| 11 | [MARKETABILITY_ACCEPTANCE_CHECKLIST.md](MARKETABILITY_ACCEPTANCE_CHECKLIST.md) | Gate-by-gate marketability checklist and receipts. |
| 12 | [DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md) | Sending-domain setup after handl-os.com is registered (DKIM/SPF/DMARC, CNAME). |
| 13 | [DEPLOY.md](DEPLOY.md) | Docker + Railway deploy, every env var, volume migration, backups, ops runbook. |
| 14 | [SECRET_ROTATION.md](SECRET_ROTATION.md) | Owner secret-rotation order at transfer (`HANDL_TOKEN_KEY` before session secret). |
| 15 | [HANDOFF_FOR_ACQUIRER.md](HANDOFF_FOR_ACQUIRER.md) | Transfer checklist: accounts, OAuth re-registration, secrets, buyer/owner actions. |
| 16 | [THIRD_PARTY.md](THIRD_PARTY.md) | Dependency + platform API license inventory. |
| 17 | [../LICENSE](../LICENSE) | Proprietary license. |
| 18 | [../CHANGELOG.md](../CHANGELOG.md) | Version history; marker `HANDL_VERSION` in `handl_backend/server.py`. |
| 19 | [legal/AUTHORSHIP_STATEMENT.md](legal/AUTHORSHIP_STATEMENT.md) | Sole-authorship / ownership statement (to be signed). |
| 20 | [legal/SIGN_THIS.md](legal/SIGN_THIS.md) | Signature page for the authorship statement. |
| 21 | [legal/PRIVACY_POLICY.md](legal/PRIVACY_POLICY.md) | Controller/processor privacy policy (update entity at transfer). |
| 22 | [legal/TERMS_OF_SERVICE.md](legal/TERMS_OF_SERVICE.md) | Service terms (update entity at transfer). |
| 23 | [legal/MUTUAL_NDA.md](legal/MUTUAL_NDA.md) | Diligence NDA skeleton. |
| 24 | [legal/ASSET_PURCHASE_AGREEMENT.md](legal/ASSET_PURCHASE_AGREEMENT.md) | APA skeleton for an asset sale. |

## Also useful (not long-form docs)

| Item | Where |
|---|---|
| Demo walkthrough | [DEMO_PACKAGE.md](DEMO_PACKAGE.md) · `scripts/seed_demo.py` · `demo/` |
| Synthetic demo data | `demo/` (CSVs, stale xlsx/pdf, proposal drafts, audit sample) |
| PII scanner | `scripts/pii_scan.sh` (patterns live outside the repo) |
| Feature truth source | code + `entitlement.py` — if it is not enforced there, it is not real |
