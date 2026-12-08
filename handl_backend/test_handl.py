"""Unit tests for Handl headless backend using synthetic data."""

import unittest

from approval_queue import ApprovalQueue
from entitlement import EntitlementKillSwitch
from model_adapter import DefaultTemplateAdapter
from triage import triage_pipeline_csv


SYNTHETIC_CSV = """Opportunity ID,Opportunity Name,Stage,Days in Stage,Track C,Open Cases
OPP-001,Alex Rivera,Stage 4,18,,0
OPP-002,Jordan Lee,Stage 3,5,Missing Electric Bill,1
OPP-003,Samira Patel,Stage 2,3,,0
"""


class TestHandlBackend(unittest.TestCase):
    def test_kill_switch_blocks_unpaid_tenant(self) -> None:
        ks = EntitlementKillSwitch()
        ks.assert_active("demo-active")
        ks.set_status("demo-active", False, reason="unpaid_subscription")
        with self.assertRaises(PermissionError):
            ks.assert_active("demo-active")

    def test_deterministic_triage(self) -> None:
        brief = triage_pipeline_csv(SYNTHETIC_CSV)
        self.assertEqual(brief["total_opportunities"], 3)
        self.assertEqual(brief["do_first_count"], 2)
        ids = [item["opportunity_id"] for item in brief["do_first"]]
        self.assertEqual(ids, ["OPP-001", "OPP-002"])

    def test_approval_queue_and_disclaimer_guardrail(self) -> None:
        model = DefaultTemplateAdapter()
        queue = ApprovalQueue()

        valid_draft = model.generate_draft("track_c_bill", {"customer_name": "Jordan Lee"}, "en")
        item = queue.enqueue("demo-active", "OPP-002", "track_c_bill", valid_draft)
        approved = queue.approve("demo-active", item.id)
        self.assertEqual(approved.status, "APPROVED")

        bad_item = queue.enqueue("demo-active", "OPP-002", "proposal_recap", "Here is your quote.")
        with self.assertRaises(ValueError):
            queue.approve("demo-active", bad_item.id)

    def test_billing_webhook_kill_switch_flow(self) -> None:
        from server import HandlRuntime, create_handler
        import json, threading, urllib.request, urllib.error
        from http.server import HTTPServer

        runtime = HandlRuntime()
        srv = HTTPServer(("127.0.0.1", 0), create_handler(runtime))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def post(path: str, body: dict):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Tenant-Id": "demo-active"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            code, res = post("/billing/webhook", {"type": "customer.subscription.deleted", "tenant_id": "demo-active"})
            self.assertEqual(code, 200)
            self.assertFalse(res["active"])

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/queue")
            self.assertEqual(ctx.exception.code, 402)

            code, res = post("/billing/webhook", {"type": "invoice.paid", "tenant_id": "demo-active"})
            self.assertEqual(code, 200)
            self.assertTrue(res["active"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
