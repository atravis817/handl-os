#!/usr/bin/env python3
"""Build a fully fake HANDL OS demo in minutes (acceptance Gate 14).

Fake data only: example.com/.test emails, 555-01xx phones, invented names.
Never touches real customer data. Stdlib only.

Usage:
  python3 scripts/seed_demo.py                  # write demo CSVs to ./demo/
  python3 scripts/seed_demo.py --serve-seed URL  # also seed a running instance
"""
import argparse
import csv
import json
import os
import random
import sys
import urllib.request
from datetime import date, timedelta

FIRST = ["Jordan", "Taylor", "Casey", "Riley", "Morgan", "Avery", "Quinn",
         "Reese", "Skyler", "Emerson", "Rowan", "Sage", "Hayden", "Parker"]
LAST = ["Rivera", "Nguyen", "Patel", "Brooks", "Hayes", "Coleman", "Reed",
         "Foster", "Bennett", "Sullivan", "Mendez", "Walsh"]
REPS = ["Jordan Rivera", "Taylor Nguyen", "Casey Patel", "Riley Brooks"]
STAGES = ["1 Appointment Set", "2 Quote Preparation", "3 Contract Preparation",
          "4 Closed Won", "5 Closed Lost"]
STATES = ["NY", "NJ", "CT", "PA"]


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


def seed_http(base: str) -> None:
    """Best-effort seed against a running instance (browse-tier demo)."""
    def post(path, payload):
        req = urllib.request.Request(
            base.rstrip("/") + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())

    email = "demo@handl-os.example"
    try:
        post("/auth/signup", {"email": email, "password": "DemoPassw0rd!23"})
        print(f"signup ok for {email} (verification may be required — check admin channel)")
    except Exception as exc:  # noqa: BLE001 - demo helper
        print(f"signup skipped: {exc}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="demo")
    ap.add_argument("--serve-seed", metavar="URL", default="")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    write_csv(os.path.join(args.out, "salesforce_opportunities.csv"), opportunities())
    write_csv(os.path.join(args.out, "contact_roles.csv"), contacts())
    readme = os.path.join(args.out, "README.txt")
    with open(readme, "w") as f:
        f.write(
            "HANDL OS demo data (100% synthetic).\n"
            "1. Start the app (see docs/DEPLOY.md or README quickstart).\n"
            "2. Mission -> Stale pipeline report -> upload salesforce_opportunities.csv.\n"
            "3. Optional: Contact Roles CSV joins primary contacts.\n"
            "4. Generate -> filter/roster -> Export .xlsx/.pdf -> proposal draft -> Approve+Send.\n"
            "All names, emails (example.com), and phones (555-01xx) are fake.\n"
        )
    print(f"wrote {readme}")
    if args.serve_seed:
        seed_http(args.serve_seed)
    print("demo package ready — synthetic data only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
