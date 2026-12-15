# handl-os — Demo package

**One page for a buyer: run this yourself in about 10 minutes.** Everything is
synthetic (`example.com` / `.test` emails, `555-01xx` phones). No real customer
data, no live send unless you bring your own Resend/Twilio keys.

## 1. Start the app

```sh
cd handl   # or your checkout
cp .env.example .env    # fill required values; see docs/DEPLOY.md
HOME=$(mktemp -d) HANDL_DATA_DIR=$(mktemp -d) \
HANDL_ALLOW_MOCK_PROVIDERS=1 HANDL_DEV_MODE=1 \
PORT=8099 python3 handl_backend/server.py
```

Open `http://127.0.0.1:8099`. Stdlib-only — no pip install.

## 2. Seed the demo org

```sh
python3 scripts/seed_demo.py --out /tmp/handl-demo \
  --serve-seed http://127.0.0.1:8099
```

That script signs up `demo.owner@handl-os.test`, verifies (dev mode returns the
code), creates an org + invite, uploads `salesforce_opportunities.csv`
(60 opportunities), runs the stale report, downloads `.xlsx` / `.pdf` exports,
creates a proposal follow-up draft, Approve+Send (mock), and reads the audit
trail. Without `--serve-seed` it only writes the demo files under
`demo/` or `--out` (CSVs, stale exports, `proposal_drafts.json`).

## 3. Key screens (what to look at)

| Order | Screen | What to show |
|---|---|---|
| 1 | **Mission** (calm surface) | One needs-you lane, one-push actions inline, no alert soup |
| 2 | **Movement** | Every process stream itemized: needs-you, approvals, sends, stale chase — with honest `authority_state` and reversibility |
| 3 | **Mission → Stale pipeline** | Last-Activity staleness (never Last Modified), blank-activity second pass, filters + roster exclusions |
| 4 | **Stale export** | Per-rep `.xlsx` / `.pdf` (oldest-first) — real files, same renderer as production |
| 5 | **Proposal follow-up** | Facts-only draft (payment, warranties, next-step ask, Spanish option), attachment honesty, **Approve+Send** |
| 6 | **Daily digest** | Prompts collapsed to one surface; vetoes are audited |
| 7 | **Audit & Autonomy Log** | Hash-chained send authority record; `provider_id` or mock label on every send |

## 4. What is real vs simulated

| Real (runs for you) | Simulated / Test mode — **not delivered** |
|---|---|
| Stale-pipeline math (Last-Activity, blank pass, cleanup rules) | Email/SMS delivery when no Resend/Twilio keys — UI and audit say **"Test mode — not delivered."** |
| `.xlsx` / `.pdf` export bytes | Demo identities and opportunity data (100% fake) |
| Facts-only proposal drafts + PDF attachment honesty | OAuth login buttons show "Coming soon" until Google/Microsoft client ids are set |
| Send-authority policy, pins, caps, hash-chained audit | Stripe billing in test mode until live keys |
| TCPA STOP/START, quiet hours, CAN-SPAM footer + unsubscribe | Catalog connectors beyond Salesforce/HubSpot (**Coming soon**) |
| Multi-seat roles, invites, tenant isolation | Gmail/Graph reply detection (not included) |

**Honesty rule:** a send is only "real" when a real `provider_id` appears in the
audit log. Anything labeled mock is a demo of the control plane, not delivery.

## 5. Files you can hand to a buyer

`scripts/seed_demo.py` (no `--serve-seed`) writes: `salesforce_opportunities.csv`,
`contact_roles.csv`, `stale_report.xlsx/.pdf`, per-rep exports,
`proposal_drafts.json`, `demo_proposals.db`, `audit_trail_sample.json` —
see `demo/README.txt`. Prebuilt sample files live in `demo/`.

## 6. After the demo

Commercial terms: [PILOT_OFFER.md](PILOT_OFFER.md). Product detail:
[PRODUCT_SHEET.md](PRODUCT_SHEET.md). Diligence: [DATA_ROOM_INDEX.md](DATA_ROOM_INDEX.md).
