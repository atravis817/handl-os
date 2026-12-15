# HANDL OS — Post-Work Marketability Acceptance Checklist

Full checklist text was supplied by the owner on 2026-12-15. This file is the working copy for the independent verifier. The authoritative source is the owner's message; reproduce all gates faithfully.

## How to use
1. Independent verifier (fresh agent/person), NOT the builder.
2. No evidence = FAIL. Save command output / test name / file link into docs/VERIFICATION_REPORT.md.
3. Any 🛑 failure stops the sale.
4. Run on a fresh clone: `git clone <repo> /tmp/handl-verify && cd /tmp/handl-verify`
5. Documented, reproducible record — that is what holds up under buyer questioning.

## Gates (summary — full item list in owner message)
- **Gate 0 Repository Integrity** 🛑 — clean fresh clone, fsck, one canonical branch, no client artifacts in ls-files (deliverables/, ORCA_HANDOFF.md, HANDL-QA-BRIEF*, oauth-apps/, Handl.app/, tools/node_modules, *.db, *.docx, *.pdf, *.zip, *.webloc), pre-scrub bundle outside repo, CHANGELOG matches /health.
- **Gate 1 PII and Client Confidentiality** 🛑 — pii_scan clean tree; entire history clean (pii_terms + generic [client-term]|[client-slug]|[personal-email-domain]|[client-area-code]); fake test fixtures only; no client-specific logic outside solar pack; GitHub cache purge if ever public.
- **Gate 2 Secrets** 🛑 — history secret scan clean; .env.example placeholders + complete; owner confirms rotation (4 OAuth secrets, SESSION/TOKEN/ADMIN secrets, Stripe webhook); demo DB at-rest seal1:/hashes only; /trust wording matches token_seal.py.
- **Gate 3 Tests and Static Analysis** 🛑 — fresh clone isolated suite >338 with no Deprecation/Resource warnings under -W error; bandit zero med/high or justified; CI green; feature tests listed.
- **Gate 4 Security Runtime Receipts** 🛑 — /owner 302/401 signed-out, 403 non-admin, 200 admin; admin email signup 403; unverified signup locked; cross-site cookie POST 403; GET mutations 404/405; /health/egress locked; CSP no unsafe-inline (script-src or script-src-attr) + XFO DENY + nosniff + Referrer-Policy + no-store JSON; no CSP violations in browser; lockout after 5 + XFF spoof safe; tenant delete 0 rows everywhere; cookie flags HttpOnly/SameSite=Lax/Secure.
- **Gate 5 Durability and Concurrency** 🛑 — restart survival (pipeline, report, Stripe map); cancellation after restart; 20 logins + 50 /health p95<1s no sqlite errors; webhook replay once; boot guard unwritable data dir; backup restore drill; S3 off-box or /owner warning; idempotent migrations.
- **Gate 6 Multi-Seat Orgs and Packs** 🛑 — same-org shared pipeline, cross-org none + IDOR 403/404; rep vs manager visibility; last-owner cannot demote; invite single-use hashed expiring; migration row counts match; general_b2b approves WITHOUT solar disclaimer; no solar wording for non-solar orgs.
- **Gate 7 Message Delivery and Compliance** 🛑 — Resend test domain email with real PDF attached + provider_id; attachment honesty; Twilio SMS with real SID; STOP/START opt-out blocks + audits; quiet hours; bad webhook signatures 403; bounce/complaint auto-demote; template pin personalization auto-sends, extra sentence/URL/HTML/AI text held; nothing sends without Approve+Send or valid pin; CAN-SPAM identity/address/unsubscribe; no keys = mock + "Test mode — not delivered"; scheduler ticks idempotent.
- **Gate 8 Claims Match Reality** 🛑 — FEATURES Operational items have tests + demo receipts; no hidden fakes (sum(ord gone, /voice/analyze 501); no fake "24 integrations"/"1-click"/audio-photo/AI credits claims; Plugins only working connectors; hidden tabs not rendered; pricing matches entitlement.py.
- **Gate 9 CRM Sync and Extension** 🛑 — SFDC sandbox Sync now + auto refresh; HubSpot test portal mapping; disconnect revokes; extension Bearer from pinned ID; cookie-only rejected; minimal permissions; reply detection or "Not included".
- **Gate 10 Billing** 🛑 — Stripe test checkout trial→Pro→cancel→downgrade→past-due; Billing Portal real session; webhook bad sig/stale ts rejected; seat limits enforced.
- **Gate 11 Deployment and Ops** 🛑 — docker build + non-root + healthcheck + volume persistence; DEPLOY.md stranger-deployable; Railway volume matches HANDL_DATA_DIR; deploy after owner approval with receipts; logs secret-free; uptime check documented.
- **Gate 12 Buyer Data Room** 🛑 — README, ARCHITECTURE, DEPLOY, SECURITY, FEATURES, THIRD_PARTY, HANDOFF_FOR_ACQUIRER, CHANGELOG, .env.example, LICENSE accurate; VERIFICATION_REPORT holds evidence; acquirer handoff lists every account + secret; architecture has data model + request flow; known limitations honest.
- **Gate 13 Legal and IP** 🛑 — consulting IP ownership confirmed/released; no client confidential in product; name/logo rights checked; written authorship + AI-assisted disclosure + contractor IP assignment; third-party terms reviewed; privacy policy + ToS; APA + NDA ready.
- **Gate 14 Demo and Sales** 🛑 — seed_demo under 2 min; staging demo + reset; Loom walkthrough; product sheet; pilot offer + DPA; prospect list 15+.
- **Gate 15 Owner Actions** — secrets rotated; history rewrite approved/done; Railway env + volume; deploy approved; consulting IP release; LICENSE choice.

## Automatic Disqualifiers (any one = not marketable)
1. Real client/rep/customer data in tree or history
2. Live secret committed and not rotated
3. Fake/mocked feature presented as working
4. Send path reaching customer without approval or valid pin
5. Data loss on restart/redeploy
6. Cross-org data visible
7. Unresolved client IP claim
8. Backup never restored

## Final Sign-Off Scorecard
| Gate | 🛑 passed | Evidence linked | Verifier | Date |
|---|---|---|---|---|
| 0–15 | / | ☐ | | |

Marketable = every 🛑 passed, evidence linked, zero disqualifiers, independent verifier signed off.
