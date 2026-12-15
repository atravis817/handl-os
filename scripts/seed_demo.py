#!/usr/bin/env python3
"""Build a fully fake HANDL OS demo in minutes (acceptance Gate 14).

Fake data only: example.com/.test emails, 555-01xx phones, invented names.
Never touches real customer data. Stdlib only (handl_backend imports optional
and used only to render real xlsx/pdf exports + draft records).

Usage:
  python3 scripts/seed_demo.py                  # write demo package to ./demo/
  python3 scripts/seed_demo.py --out /tmp/demo  # custom output dir
  python3 scripts/seed_demo.py --serve-seed URL  # also seed a running instance
    (signup -> verify -> org -> invite -> CSV -> stale report -> exports
     -> proposal draft -> approve+mock send -> audit)

The --serve-seed flow expects HANDL_DEV_MODE=1 on the target so the verify code
comes back in the signup response, and HANDL_ALLOW_MOCK_PROVIDERS=1 for mock
sends. All demo identities use .test / example.com / 555 numbers only.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

FIRST = ["Jordan", "Taylor", "Casey", "Riley", "Morgan", "Avery", "Quinn",
         "Reese", "Skyler", "Emerson", "Rowan", "Sage", "Hayden", "Parker"]
LAST = ["Rivera", "Nguyen", "Patel", "Brooks", "Hayes", "Coleman", "Reed",
         "Foster", "Bennett", "Sullivan", "Mendez", "Walsh"]
REPS = ["Jordan Rivera", "Taylor Nguyen", "Casey Patel", "Riley Brooks"]
STAGES = ["1 Appointment Set", "2 Quote Preparation", "3 Contract Preparation",
          "4 Closed Won", "5 Closed Lost"]
STATES = ["NY", "NJ", "CT", "PA"]

DEMO_EMAIL = "demo.owner@handl-os.test"
DEMO_REP = "demo.rep@handl-os.test"
DEMO_PASS = "DemoPassw0rd!23"


def opportunities(n: int = 60):
    rnd = random.Random(42)
    today = date.today()
    rows = []
    for i in range(1, n + 1):
        first, last = rnd.choice(FIRST), rnd.choice(LAST)
        created = today - timedelta(days=rnd.randint(10, 220))
        last_act = created + timedelta(days=rnd.randint(0, 160))
        if last_act > today:
            last_act = today - timedelta(days=rnd.randint(0, 5))
        blank = i % 11 == 0
        rows.append({
            "Opportunity ID": f"OPP-{i:04d}",
            "Opportunity Name": f"{first} {last} Solar",
            "Stage": rnd.choice(STAGES[:3] if i % 7 else STAGES[3:]),
            "Amount": str(rnd.randint(12, 48) * 1000),
            "Created Date": created.isoformat(),
            "Last Activity": "" if blank else last_act.isoformat(),
            "Last Modified": (last_act + timedelta(days=rnd.randint(0, 20))).isoformat(),
            "Owner": rnd.choice(REPS),
            "Billing State": rnd.choice(STATES),
            "Contact Email": f"{first.lower()}.{last.lower()}@example.com",
            "Contact Phone": f"(555) 010-{1000 + i:04d}",
            "Contact Name": f"{first} {last}",
        })
    return rows


def contacts(n: int = 60):
    rnd = random.Random(7)
    rows = []
    for i in range(1, n + 1):
        first, last = rnd.choice(FIRST), rnd.choice(LAST)
        rows.append({
            "Opportunity ID": f"OPP-{i:04d}",
            "Contact Name": f"{first} {last}",
            "Email": f"{first.lower()}.{last.lower()}@example.com",
            "Phone": f"(555) 010-{1000 + i:04d}",
            "Mailing Street": f"{100 + i} Demo Ave",
            "Mailing City": "Testville",
            "Mailing State": rnd.choice(STATES),
            "Primary": "True",
        })
    return rows


def write_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {path} ({len(rows)} rows)")
    return path


def _csv_text(rows) -> str:
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def write_stale_exports(out: Path, opp_rows, contact_rows) -> None:
    """Render real .xlsx/.pdf stale-pipeline exports with the app's own code."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "handl_backend"))
        from stale_pipeline import build_stale_report, report_to_pdf, report_to_xlsx
    except Exception as exc:  # noqa: BLE001 - offline package still useful
        print(f"stale export skipped (import failed: {exc})")
        (out / "stale_report.json").write_text(
            json.dumps({"rows": opp_rows[:10], "note": "fallback sample"}, indent=2)
        )
        return
    report = build_stale_report(
        _csv_text(opp_rows),
        filters={},
        contacts_csv=_csv_text(contact_rows),
    )
    (out / "stale_report.json").write_text(json.dumps(report, indent=2, default=str))
    xlsx = report_to_xlsx(report, "")
    (out / "stale_report.xlsx").write_bytes(xlsx)
    pdf = report_to_pdf(report, "")
    (out / "stale_report.pdf").write_bytes(pdf)
    reps = sorted({(r.get("owner") or "").strip() for r in (report.get("rows") or []) if r.get("owner")})
    for rep in reps[:3]:
        safe = "".join(c if c.isalnum() else "-" for c in rep.lower())[:40]
        (out / f"stale_report-{safe}.xlsx").write_bytes(report_to_xlsx(report, rep))
        (out / f"stale_report-{safe}.pdf").write_bytes(report_to_pdf(report, rep))
    print(f"wrote stale exports (rows={len(report.get('rows') or [])}, "
          f"blank={len(report.get('blank_activity') or [])}, reps={reps[:3]})")


def write_proposal_drafts(out: Path, opp_rows) -> None:
    """Facts-only proposal follow-up drafts (synthetic). Never invents numbers."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "handl_backend"))
        from proposal_followup import ProposalFollowupStore
    except Exception as exc:  # noqa: BLE001
        print(f"proposal store skipped (import failed: {exc})")
    drafts = []
    for row in opp_rows[:5]:
        first_last = (row.get("Contact Name") or "Demo Customer").strip()
        drafts.append({
            "opportunity_id": row["Opportunity ID"],
            "customer_name": first_last,
            "to": [{"email": row.get("Contact Email") or f"demo{row['Opportunity ID']}@example.com",
                    "name": first_last}],
            "language": "en",
            "quote": {
                "monthly_payment": f"${140 + (hash(row['Opportunity ID']) % 80)}",
                "system_size": f"{5 + (hash(row['Opportunity ID']) % 6)}.4 kW",
                "annual_kwh": f"{9000 + (hash(row['Opportunity ID']) % 4000)}",
                "financing_product": "demo-loan",
                "rate": "3.99%",
                "expiration": (date.today() + timedelta(days=21)).isoformat(),
                "quote_number": f"Q-{row['Opportunity ID'][-4:]}",
            },
            "task_type": "proposal_followup",
            "status": "draft",
            "note": "SYNTHETIC DEMO DRAFT — not sent. Real send requires human Approve+Send.",
        })
    (out / "proposal_drafts.json").write_text(json.dumps(drafts, indent=2))
    # Also exercise the real store (in-memory-ish sqlite in the out dir).
    try:
        db_path = out / "demo_proposals.db"
        if db_path.exists():
            db_path.unlink()
        store = ProposalFollowupStore(db_path=str(db_path))
        tid = DEMO_EMAIL
        for d in drafts:
            rec = store.create(tid, {
                "customer_name": d["customer_name"],
                "recipients": d["to"],
                "quote": d["quote"],
                "language": "en",
                "opportunity_id": d["opportunity_id"],
            }, sandbox=True)
            print(f"wrote proposal draft {d['opportunity_id']} "
                  f"({len(rec.get('drafts') or [])} draft(s), "
                  f"missing={rec.get('missing_facts') or []})")
        print(f"wrote {db_path} (ProposalFollowupStore demo)")
    except Exception as exc:  # noqa: BLE001
        print(f"proposal store write skipped: {exc}")


def write_audit_trail(out: Path) -> None:
    """Synthetic audit-trail sample (hash-chain shape) for the demo package."""
    ts = date.today().isoformat()
    events = [
        {"seq": 1, "ts": ts, "tenant_id": DEMO_EMAIL, "agent_id": "system",
         "action": "USER_VERIFIED", "authority_state": "human_approved",
         "reversibility": "irreversible", "detail": "demo owner verified"},
        {"seq": 2, "ts": ts, "tenant_id": DEMO_EMAIL, "agent_id": "system",
         "action": "ORG_INVITE", "authority_state": "human_approved",
         "reversibility": "reversible", "detail": f"invited {DEMO_REP} as rep"},
        {"seq": 3, "ts": ts, "tenant_id": DEMO_EMAIL, "agent_id": "triage",
         "action": "STALE_REPORT_GENERATED", "authority_state": "draft_only",
         "reversibility": "reversible", "detail": "60 synthetic opportunities"},
        {"seq": 4, "ts": ts, "tenant_id": DEMO_EMAIL, "agent_id": "closer",
         "action": "send_handoff_started", "authority_state": "human_approved",
         "reversibility": "reversible", "detail": "proposal follow-up OPP-0001"},
        {"seq": 5, "ts": ts, "tenant_id": DEMO_EMAIL, "agent_id": "closer",
         "action": "send_handed_off", "authority_state": "human_approved",
         "reversibility": "irreversible",
         "detail": "provider=mock_email provider_id=email_demo0001 (SYNTHETIC)"},
    ]
    (out / "audit_trail_sample.json").write_text(json.dumps(events, indent=2))
    print(f"wrote {out / 'audit_trail_sample.json'}")


def write_readme(out: Path) -> None:
    readme = out / "README.txt"
    readme.write_text(
        "HANDL OS demo data (100% synthetic).\n"
        "Files:\n"
        "  salesforce_opportunities.csv  — 60-opportunity Salesforce-style export\n"
        "  contact_roles.csv             — primary contacts (join key Opportunity ID)\n"
        "  stale_report.xlsx/.pdf        — real stale-pipeline exports (all reps)\n"
        "  stale_report-<rep>.xlsx/.pdf  — per-rep exports\n"
        "  proposal_drafts.json         — facts-only proposal follow-up drafts\n"
        "  demo_proposals.db            — ProposalFollowupStore with the same drafts\n"
        "  audit_trail_sample.json      — synthetic audit-trail shape\n"
        "\n"
        "Walkthrough:\n"
        "  1. Start the app (docs/DEPLOY.md or docs/README.md quickstart).\n"
        "  2. python3 scripts/seed_demo.py --serve-seed http://127.0.0.1:8099\n"
        "     (or upload salesforce_opportunities.csv in Mission -> Stale pipeline).\n"
        "  3. Optional: Contact Roles CSV joins primary contacts.\n"
        "  4. Generate -> filter/roster -> Export .xlsx/.pdf -> proposal draft -> Approve+Send.\n"
        "All names, emails (example.com / .test), and phones (555-01xx) are fake.\n"
    )
    print(f"wrote {readme}")


# ---- HTTP seeding against a running instance (browse-tier demo) ----

class _Http:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.cookie = ""

    def request(self, path, payload=None, method=None, admin_token=""):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if admin_token:
            headers["Authorization"] = f"Bearer {admin_token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method or ("POST" if data is not None else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                setc = r.headers.get("Set-Cookie") or ""
                if setc:
                    self.cookie = setc.split(";")[0]
                body = raw.decode("utf-8", errors="replace")
                return r.status, (json.loads(body) if body else {}), raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            body = raw.decode("utf-8", errors="replace")
            try:
                return exc.code, (json.loads(body) if body else {}), raw
            except Exception:  # noqa: BLE001
                return exc.code, {"raw": body[:200]}, raw


def seed_http(base: str, out: Path, admin_token: str = "") -> dict:
    """Full synthetic demo against a running instance. Returns a receipt dict."""
    api = _Http(base)
    receipt = {"base": base, "steps": []}

    def step(name, ok, detail=""):
        receipt["steps"].append({"step": name, "ok": bool(ok), "detail": detail})
        print(f"  [{('OK' if ok else 'SKIP')}] {name}: {detail}")

    # 1. Signup + verify (dev mode returns dev_code).
    code, res, _ = api.request("/auth/signup", {"email": DEMO_EMAIL, "password": DEMO_PASS})
    step("signup", code in (200, 409), f"HTTP {code}")
    dev_code = (res or {}).get("dev_code") or ""
    if code == 200 and dev_code:
        code2, vres, _ = api.request("/auth/verify", {"email": DEMO_EMAIL, "code": dev_code})
        step("verify", code2 == 200, f"HTTP {code2}")
    elif code == 409:
        code, lres, _ = api.request("/auth/login", {"email": DEMO_EMAIL, "password": DEMO_PASS})
        step("login(existing)", code == 200, f"HTTP {code}")

    # 2. Org + invite.
    code, res, _ = api.request("/org", {"name": "Demo Solar Co"})
    step("org", code in (200, 409), f"HTTP {code}")
    code, res, _ = api.request("/org/invites", {"email": DEMO_REP, "role": "rep"})
    step("org_invite", code == 200, f"HTTP {code} token={(res or {}).get('token', '')[:8]}…")

    # 3. Demo CSV -> pipeline + stale report.
    opp_rows, contact_rows = opportunities(), contacts()
    code, res, _ = api.request("/triage/csv", {"csv": _csv_text(opp_rows)})
    step("triage_csv", code == 200, f"HTTP {code}")
    code, res, _ = api.request("/stale-pipeline/report", {
        "csv": _csv_text(opp_rows),
        "contacts_csv": _csv_text(contact_rows),
    })
    rows_n = len((res or {}).get("rows") or [])
    step("stale_report", code == 200, f"HTTP {code} rows={rows_n}")
    code, res, raw = api.request("/stale-pipeline/export?format=xlsx", method="GET")
    (out / "live_stale_report.xlsx").write_bytes(raw or b"")
    step("export_xlsx", code == 200 and raw[:2] == b"PK", f"HTTP {code} bytes={len(raw or b'')}")
    code, res, raw = api.request("/stale-pipeline/export?format=pdf", method="GET")
    (out / "live_stale_report.pdf").write_bytes(raw or b"")
    step("export_pdf", code == 200 and raw[:4] == b"%PDF", f"HTTP {code} bytes={len(raw or b'')}")

    # 4. Proposal draft -> approve+send (mock).
    sample = opp_rows[0]
    code, res, _ = api.request("/proposal-followup/draft", {
        "customer_name": sample["Contact Name"],
        "recipients": [{"email": sample["Contact Email"], "name": sample["Contact Name"]}],
        "quote": {
            "monthly_payment": "$189",
            "system_size": "7.2 kW",
            "annual_kwh": "10400",
            "financing_product": "demo-loan",
            "rate": "3.99%",
            "expiration": (date.today() + timedelta(days=21)).isoformat(),
            "quote_number": "Q-DEMO-0001",
        },
        "language": "en",
        "opportunity_id": sample["Opportunity ID"],
    })
    drafts = (res or {}).get("drafts") or []
    item_id = (drafts[0].get("id") if drafts else "")
    step("proposal_draft", code == 200 and bool(item_id), f"HTTP {code} id={item_id}")
    if item_id:
        code, sres, _ = api.request(f"/proposal-followup/{item_id}/approve_send",
                                    {"actor": DEMO_EMAIL})
        provider = (sres or {}).get("provider") or ((sres or {}).get("result") or {}).get("provider")
        step("approve_send", code == 200, f"HTTP {code} provider={provider}")

    # 5. Audit trail.
    code, res, _ = api.request("/audit", method="GET")
    events = (res or {}).get("events") or (res or {}).get("audit") or (res if isinstance(res, list) else [])
    (out / "live_audit.json").write_text(json.dumps(res, indent=2, default=str)[:200000])
    step("audit", code == 200, f"HTTP {code} events~{len(events) if isinstance(events, list) else '?'}")

    # 6. /owner admin-only probe.
    code, res, _ = api.request("/owner", method="GET")
    step("owner_signed_out", code in (302, 401, 403), f"HTTP {code}")
    if admin_token:
        code, res, _ = api.request("/admin/tenants", method="GET", admin_token=admin_token)
        step("owner_admin_bearer", code == 200, f"HTTP {code}")

    (out / "serve_seed_receipt.json").write_text(json.dumps(receipt, indent=2))
    return receipt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="demo")
    ap.add_argument("--serve-seed", metavar="URL", default="")
    ap.add_argument("--admin-token", default=os.environ.get("HANDL_ADMIN_TOKEN", ""),
                    help="optional admin bearer for the /owner probe")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    opp_rows = opportunities()
    contact_rows = contacts()
    write_csv(out / "salesforce_opportunities.csv", opp_rows)
    write_csv(out / "contact_roles.csv", contact_rows)
    write_stale_exports(out, opp_rows, contact_rows)
    write_proposal_drafts(out, opp_rows)
    write_audit_trail(out)
    write_readme(out)

    if args.serve_seed:
        print(f"seeding running instance {args.serve_seed} ...")
        try:
            receipt = seed_http(args.serve_seed, out, admin_token=args.admin_token)
            failed = [s for s in receipt["steps"] if not s["ok"]]
            if failed:
                print(f"serve-seed finished with {len(failed)} skipped/failed step(s)")
        except Exception as exc:  # noqa: BLE001 - demo helper
            print(f"serve-seed failed: {exc}")

    print("demo package ready — synthetic data only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
