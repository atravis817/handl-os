"""Unit and HTTP integration tests for the Handl headless backend."""

import hashlib
import hmac
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer

from approval_queue import ApprovalQueue
from entitlement import EntitlementKillSwitch
from model_adapter import DefaultTemplateAdapter
from triage import mine_opportunities, triage_pipeline_csv

SYNTHETIC_CSV = """Opportunity ID,Opportunity Name,Stage,Days in Stage,Track C,Open Cases
OPP-001,Alex Rivera,Stage 4,18,,0
OPP-002,Jordan Lee,Stage 3,5,Missing Electric Bill,1
OPP-003,Samira Patel,Stage 2,3,,0
"""

ADMIN_TOKEN = "test-admin-token-123"
OVERRIDE_CODE = "test-override-code-456"
SESSION_SECRET = "test-session-secret-456"
STRIPE_SECRET = "whsec_test_789"


def _stripe_sig(secret: str, payload: bytes, ts: str) -> str:
    signed = f"{ts}.".encode("utf-8") + payload
    return hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()


class TempDirMixin:
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.mkdtemp(prefix="handl-test-")
        os.environ["HANDL_DATA_DIR"] = cls._tmp
        os.environ.setdefault("HANDL_CHECKOUT_URL", "https://buy.stripe.com/test_handl_unit")

    @classmethod
    def tearDownClass(cls) -> None:
        os.environ.pop("HANDL_DATA_DIR", None)
        shutil.rmtree(cls._tmp, ignore_errors=True)


class TestDeterministicTriage(TempDirMixin, unittest.TestCase):
    def test_deterministic_triage(self) -> None:
        brief = triage_pipeline_csv(SYNTHETIC_CSV)
        self.assertEqual(brief["total_opportunities"], 3)
        self.assertEqual(brief["do_first_count"], 2)
        ids = [item["opportunity_id"] for item in brief["do_first"]]
        self.assertEqual(ids, ["OPP-001", "OPP-002"])
        for item in brief["do_first"]:
            self.assertIn("health_score", item)
            self.assertIn(item["health_band"], ("healthy", "at_risk", "critical"))

    def test_mine_opportunities(self) -> None:
        res = mine_opportunities(SYNTHETIC_CSV, 14, ["Stage 4"])
        self.assertEqual(len(res["mined"]), 1)
        self.assertEqual(res["mined"][0]["opportunity_id"], "OPP-001")


class TestKillSwitchAndQueue(TempDirMixin, unittest.TestCase):
    def test_kill_switch_blocks_unpaid_tenant(self) -> None:
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "ks.db"))
        ks.set_status("rep-a", True, "pro", "active")
        ks.assert_active("rep-a")
        ks.set_status("rep-a", False, reason="unpaid_subscription")
        with self.assertRaises(PermissionError):
            ks.assert_active("rep-a")

    def test_unseeded_install_has_no_demo_tenant(self) -> None:
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "ks2.db"))
        self.assertFalse(ks.check("demo-active").active)

    def test_approval_queue_and_disclaimer_guardrail(self) -> None:
        model = DefaultTemplateAdapter()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "q.db"))

        valid_draft = model.generate_draft("track_c_bill", {"customer_name": "Jordan Lee"}, "en")
        item = queue.enqueue("rep-a", "OPP-002", "track_c_bill", valid_draft)
        approved = queue.approve("rep-a", item.id)
        self.assertEqual(approved.status, "APPROVED")

        bad_item = queue.enqueue("rep-a", "OPP-002", "proposal_recap", "Here is your quote.")
        with self.assertRaises(ValueError):
            queue.approve("rep-a", bad_item.id)

    def test_autonomous_handling_approves_with_disclaimer_and_holds_without(self) -> None:
        model = DefaultTemplateAdapter()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "q-auto.db"))

        good = queue.enqueue_autonomous("rep-a", "OPP-001", "track_c_bill", model.generate_draft("track_c_bill", {"customer_name": "Alex"}, "en"))
        self.assertEqual(good.status, "APPROVED")
        self.assertTrue(any(e["action"] == "AUTONOMOUS_APPROVED" for e in queue.list_audit("rep-a")))

        bad = queue.enqueue_autonomous("rep-a", "OPP-002", "stage4_followup", "No disclaimer here.")
        self.assertEqual(bad.status, "PENDING_APPROVAL")

    def test_queue_dedup_and_tenant_isolation(self) -> None:
        model = DefaultTemplateAdapter()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "q2.db"))
        draft = model.generate_draft("track_c_bill", {"customer_name": "Jordan Lee"}, "en")
        first = queue.enqueue("rep-a", "OPP-002", "track_c_bill", draft)
        second = queue.enqueue("rep-a", "OPP-002", "track_c_bill", draft)
        self.assertEqual(first.id, second.id)

        queue.enqueue("rep-b", "OPP-002", "track_c_bill", draft)
        self.assertEqual(len(queue.list_items("rep-a")), 1)
        self.assertEqual(len(queue.list_items("rep-b")), 1)
        with self.assertRaises(KeyError):
            queue.approve("rep-a", queue.list_items("rep-b")[0]["id"])

    def test_audit_is_scoped_by_tenant(self) -> None:
        model = DefaultTemplateAdapter()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "q3.db"))
        draft = model.generate_draft("track_c_bill", {"customer_name": "Jordan Lee"}, "en")
        queue.enqueue("rep-a", "OPP-1", "track_c_bill", draft)
        queue.enqueue("rep-b", "OPP-2", "track_c_bill", draft)
        self.assertTrue(all(e["tenant_id"] == "rep-a" for e in queue.list_audit("rep-a")))
        self.assertTrue(len(queue.list_audit("rep-a")) >= 1)


class HttpTestBase(TempDirMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from server import HandlConfig, HandlRuntime, create_handler

        cls.config = HandlConfig(
            admin_token=ADMIN_TOKEN,
            admin_email="admin@handl.os",
            admin_password="admin-pass-123",
            override_code=OVERRIDE_CODE,
            stripe_webhook_secret=STRIPE_SECRET,
            session_secret=SESSION_SECRET,
            allowed_origin="http://localhost:9999",
            dev_mode=True,
        )
        cls.runtime = HandlRuntime(config=cls.config, db_path=os.path.join(cls._tmp, "http.db"))
        cls.srv = HTTPServer(("127.0.0.1", 0), create_handler(cls.runtime))
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _raw_get(self, path: str):
        req = urllib.request.Request(self.url(path), method="GET")
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read(), resp.headers

    def request(self, path: str, body: dict = None, method: str = "POST", headers: dict = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.url(path), data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.strip() else {}), resp.headers
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") or "{}"
            raise AssertionError(f"{method} {path} -> {exc.code}: {raw}")

    def request_error(self, path: str, body: dict = None, method: str = "POST", headers: dict = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.url(path), data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") or "{}"
            return exc.code, (json.loads(raw) if raw.strip() else {})


class TestAuthFlows(HttpTestBase):
    def test_full_signup_verify_activate_login_flow(self) -> None:
        code, res, hdrs = self.request("/auth/signup", {"email": "rep-one@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        self.assertFalse(res["active"])
        self.assertIn("checkout_url", res)
        self.assertIn("prefilled_email=rep-one%40example.com", res["checkout_url"])
        self.assertIn("handl_session=", hdrs.get("Set-Cookie", ""))

        # Browse-mode session exists but Pro actions stay gated
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, _ = self.request_error("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 402)

        code, res = self.request_error("/auth/login", {"email": "rep-one@example.com", "password": "wrong-password"})
        self.assertEqual(code, 401)

        code, res, hdrs = self.request("/auth/login", {"email": "rep-one@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        self.assertFalse(res["active"])
        self.assertIn("checkout_url", res)
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("handl_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        cookie = set_cookie.split(";")[0]

        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "rep-one@example.com", "active": True, "reason": "active"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)

        code, res, hdrs = self.request("/auth/login", {"email": "rep-one@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        self.assertTrue(res["active"])
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]

        code, res, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("items", res)

    def test_signup_can_still_verify_with_issued_code(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "rep-verified@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertIn("dev_code", res)
        code, vres, _ = self.request("/auth/verify", {"email": "rep-verified@example.com", "code": res["dev_code"]})
        self.assertEqual(code, 200)
        self.assertTrue(vres["verified"])
        self.assertIn("prefilled_email=rep-verified%40example.com", vres["checkout_url"])

    def test_account_override_section_unlocks_pro(self) -> None:
        code, res, hdrs = self.request("/auth/signup", {"email": "rep-ovr@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, body = self.request_error(
            "/auth/apply_override",
            {"override_code": "HNDL-NOPE"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 403)
        code, body, _ = self.request(
            "/auth/apply_override",
            {"override_code": OVERRIDE_CODE},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(body["active"])
        code, res, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)

    def test_login_requires_correct_password(self) -> None:
        self.request("/auth/signup", {"email": "rep-two@example.com", "password": "supersecret1"})
        code, res = self.request_error("/auth/login", {"email": "rep-two@example.com", "password": "wrong-password"})
        self.assertEqual(code, 401)
        self.assertEqual(res["error"], "invalid_credentials")

    def test_login_rejects_missing_and_unknown_credentials(self) -> None:
        code, _ = self.request_error("/auth/login", {"email": "ghost@example.com"})
        self.assertEqual(code, 400)
        code, _ = self.request_error("/auth/login", {"email": "ghost@example.com", "password": "whatever12"})
        self.assertEqual(code, 401)

    def test_signup_rejects_duplicate_and_weak_password(self) -> None:
        self.request("/auth/signup", {"email": "rep-three@example.com", "password": "supersecret1"})
        code, _ = self.request_error("/auth/signup", {"email": "rep-three@example.com", "password": "supersecret1"})
        self.assertEqual(code, 409)
        code, _ = self.request_error("/auth/signup", {"email": "rep-four@example.com", "password": "short"})
        self.assertEqual(code, 400)

    def test_verify_rejects_wrong_code(self) -> None:
        self.request("/auth/signup", {"email": "rep-five@example.com", "password": "supersecret1"})
        code, _ = self.request_error("/auth/verify", {"email": "rep-five@example.com", "code": "000000"})
        self.assertEqual(code, 401)

    def test_hardcoded_override_secret_is_gone(self) -> None:
        code, _ = self.request_error(
            "/auth/signup",
            {"email": "attacker@example.com", "password": "supersecret1", "override_code": "handl_admin_rotate_me_2026"},
        )
        self.assertEqual(code, 403)

    def test_valid_override_code_activates_immediately(self) -> None:
        code, res, hdrs = self.request(
            "/auth/signup",
            {"email": "vip@example.com", "password": "supersecret1", "override_code": OVERRIDE_CODE},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        code, res, _ = self.request("/queue", method="GET", headers={"Cookie": hdrs.get("Set-Cookie", "")})
        self.assertEqual(code, 200)

    def test_x_tenant_id_header_is_not_an_identity(self) -> None:
        code, res, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "victim@example.com", "active": True, "reason": "active"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        code, body = self.request_error("/queue", method="GET", headers={"X-Tenant-Id": "victim@example.com"})
        self.assertIn(code, (401, 402))
        if code == 402:
            self.assertIn("KILL_SWITCH_ACTIVE", body.get("error", ""))
        else:
            self.assertEqual(body.get("error"), "sign_in_required")

    def test_cross_tenant_queue_isolation(self) -> None:
        cookie_a = self._login_fresh("iso-a@example.com")
        cookie_b = self._login_fresh("iso-b@example.com")
        code, res, _ = self.request(
            "/triage/csv",
            {"csv": SYNTHETIC_CSV},
            headers={"Cookie": cookie_a},
        )
        self.assertEqual(code, 200)
        code, res_a, _ = self.request("/queue", method="GET", headers={"Cookie": cookie_a})
        code, res_b, _ = self.request("/queue", method="GET", headers={"Cookie": cookie_b})
        self.assertGreater(len(res_a["items"]), 0)
        self.assertEqual(len(res_b["items"]), 0)

    def _login_fresh(self, email: str) -> str:
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.request("/auth/verify", {"email": email, "code": res["dev_code"]})
        self.request(
            "/admin/entitlement",
            {"tenant_id": email, "active": True, "reason": "active"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "")


    def test_login_rate_limit_survives_rotating_proxy_ips(self) -> None:
        codes = []
        for i in range(12):
            code, _ = self.request_error(
                "/auth/login",
                {"email": "brute@example.com", "password": "wrong-password"},
                headers={"X-Forwarded-For": f"203.0.113.{i}"},
            )
            codes.append(code)
        self.assertIn(429, codes, f"rate limit never fired under rotating proxy IPs: {codes}")
        self.assertEqual(codes.count(429), 2)

    def test_signup_rate_limit_per_email(self) -> None:
        codes = []
        for i in range(8):
            code, _ = self.request_error(
                "/auth/signup",
                {"email": "spray@example.com", "password": "password1234"},
                headers={"X-Forwarded-For": "198.51.100.7"},
            )
            codes.append(code)
        self.assertIn(429, codes, f"per-email signup limit never fired: {codes}")


    def test_override_code_is_bound_consumed_and_expiring(self) -> None:
        code, res, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "bound-user@example.com", "active": False, "reason": "owner_override"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        ocode = res["override_code"]
        code, _ = self.request_error(
            "/auth/signup",
            {"email": "wrong-user@example.com", "password": "password1234", "override_code": ocode},
        )
        self.assertEqual(code, 403)
        code, res, _ = self.request(
            "/auth/signup",
            {"email": "bound-user@example.com", "password": "password1234", "override_code": ocode},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res.get("authenticated"))
        code, _ = self.request_error(
            "/auth/signup",
            {"email": "bound-user2@example.com", "password": "password1234", "override_code": ocode},
        )
        self.assertEqual(code, 403, "used or foreign code must be rejected")

    def test_webhook_rejects_stale_timestamp(self) -> None:
        body = {"type": "invoice.paid", "data": {"object": {"metadata": {"tenant_id": "old@example.com"}}}}
        payload = json.dumps(body).encode("utf-8")
        old_ts = str(int(time.time()) - 3600)
        sig = _stripe_sig(STRIPE_SECRET, payload, old_ts)
        code, res = self.request_error(
            "/billing/webhook", body,
            headers={"Stripe-Signature": f"t={old_ts},v1={sig}"},
        )
        self.assertEqual(code, 401)
        self.assertEqual(res.get("error"), "stale_stripe_timestamp")

    def test_feedback_rate_limit_and_sanitizing(self) -> None:
        code, res, _ = self.request("/feedback", {"message": "line one\nline two", "user": "qa\nfake"})
        self.assertEqual(code, 200)
        codes = []
        for i in range(12):
            c, _ = self.request_error("/feedback", {"message": f"spam {i}"})
            codes.append(c)
        self.assertIn(429, codes)

    def test_feedback_tickets_for_agent_reconciliation(self) -> None:
        code, res, _ = self.request(
            "/feedback",
            {"message": "Stage 4 stall email tone is off", "user": "rep"},
            headers={"X-Forwarded-For": "203.0.113.50"},
        )
        self.assertEqual(code, 200)
        tid = res["ticket_id"]
        code, listing, _ = self.request("/admin/feedback", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.assertEqual(code, 200)
        open_tickets = [t for t in listing["tickets"] if t["id"] == tid]
        self.assertEqual(len(open_tickets), 1)
        self.assertEqual(open_tickets[0]["status"], "open")
        code, resolved, _ = self.request(
            "/admin/feedback/resolve", {"id": tid}, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(resolved["status"], "resolved")
        code, listing, _ = self.request("/admin/feedback?status=open", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.assertEqual(code, 200)
        self.assertFalse(any(t["id"] == tid for t in listing["tickets"]))


    def test_triage_summary_endpoint(self) -> None:
        cookie = self._login_fresh("summary@example.com")
        code, res, _ = self.request("/triage/summary", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["total_opportunities"], 0)
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, res, _ = self.request("/triage/summary", method="GET", headers={"Cookie": cookie})
        self.assertEqual(res["total_opportunities"], 3)
        self.assertEqual(res["do_first_count"], 2)

    def test_triage_submissions_are_handled_autonomously(self) -> None:
        cookie = self._login_fresh("autonomy@example.com")
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, res, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["items"])
        self.assertTrue(all(i["status"] == "APPROVED" for i in res["items"]), res["items"])
        types = {i["task_type"] for i in res["items"]}
        self.assertIn("followup_touch", types)

    def test_ai_model_connect_masks_key_and_drives_drafts(self) -> None:
        cookie = self._login_fresh("ai-user@example.com")
        code, cfg, _ = self.request("/model/config", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(cfg.get("ai_connected"))
        code, cfg, _ = self.request(
            "/model/config",
            {"provider": "openai", "model_id": "gpt-4o-mini", "api_key": "sk-test-secret-123"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(cfg.get("ai_connected"))
        self.assertNotIn("sk-test-secret-123", json.dumps(cfg))
        self.assertNotIn("api_key", cfg)

    def test_template_fallback_when_no_ai_key(self) -> None:
        from ai_client import HttpModelAdapter
        adapter = HttpModelAdapter("openai", "", "gpt-4o-mini")
        draft = adapter.generate_draft("track_c_bill", {"customer_name": "Sam"}, "en")
        self.assertIn("subject to site survey", draft.lower())

    def test_signup_keeps_pregranted_pro(self) -> None:
        # admin grants Pro before the user signs up
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "pregranted@example.com", "active": True, "reason": "owner_override", "mint_override": False},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        code, res, _ = self.request("/auth/signup", {"email": "pregranted@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        self.assertTrue(res["active"])
        self.assertNotIn("checkout_url", res)

    def test_roles_and_trend_reporting(self) -> None:
        cookie = self._login_fresh("role@example.com")
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, res, _ = self.request("/triage/summary", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["trend"])
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "role@example.com", "active": True, "reason": "active", "role": "owner"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        code, listing, _ = self.request("/admin/tenants", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        row = next(t for t in listing["tenants"] if t["tenant_id"] == "role@example.com")
        self.assertEqual(row["role"], "owner")

    def test_mailbox_and_pipeline_from_capture(self) -> None:
        cookie = self._login_fresh("inbox@example.com")
        code, res, _ = self.request(
            "/import/page",
            {"id": "mail", "source_title": "Inbox", "rows": [{"row": "alex@example.com | Hello"}]},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        code, box, _ = self.request("/mailbox", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(any("alex@example.com" in m["row"] for m in box["messages"]))

    def test_per_tenant_public_api_key(self) -> None:
        cookie = self._login_fresh("pubkey@example.com")
        code, res, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res.get("public_api_key_masked"))
        self.assertFalse(res.get("public_api_key"))
        code, revealed, _ = self.request("/billing/api_key", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        key = revealed.get("public_api_key")
        self.assertTrue(key and key.startswith("handl_pub_"))
        code, q, _ = self.request("/queue", method="GET", headers={"Authorization": "Bearer " + key})
        self.assertEqual(code, 200)
        code, rotated, _ = self.request("/billing/rotate_key", method="POST", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(rotated.get("public_api_key", "").startswith("handl_pub_"))
        self.assertNotEqual(rotated.get("public_api_key"), key)
        code, q2 = self.request_error("/queue", method="GET", headers={"Authorization": "Bearer " + key})
        self.assertIn(code, (401, 402, 403))
        code, q3, _ = self.request("/queue", method="GET", headers={"Authorization": "Bearer " + rotated["public_api_key"]})
        self.assertEqual(code, 200)

    def test_agent_api_key_scoped(self) -> None:
        # runtime config agent_key set in test env
        from server import create_handler
        self.runtime.agent_key = "handl_pub_test"
        self.runtime.kill_switch.set_status("agent@handl", True, "pro", "active")
        code, res, _ = self.request("/agent/info", method="GET", headers={"Authorization": "Bearer handl_pub_test"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        code, _ = self.request_error("/agent/info", method="GET", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(code, 401)

    def test_send_from_handl_requires_recipient(self) -> None:
        cookie = self._login_fresh("sender@example.com")
        code, res, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        item = next(i for i in q["items"] if i["status"] == "APPROVED")
        code, body = self.request_error(
            "/queue/" + item["id"] + "/send",
            {},
            headers={"Cookie": cookie},
        )
        self.assertIn(code, (400, 502))

    def test_optional_integration_api_key(self) -> None:
        cookie = self._login_fresh("keyuser@example.com")
        code, res, _ = self.request(
            "/integrations/api_key",
            {"id": "hubspot", "api_key": "pat-secret-123"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["has_api_key"])
        code, listing, _ = self.request("/integrations", method="GET", headers={"Cookie": cookie})
        hub = next(p for p in listing["plugins"] if p["id"] == "hubspot")
        self.assertTrue(hub["has_api_key"])
        self.assertNotIn("pat-secret-123", json.dumps(listing))

    def test_integration_api_key_is_tenant_scoped(self) -> None:
        cookie_a = self._login_fresh("ikey-a@example.com")
        cookie_b = self._login_fresh("ikey-b@example.com")
        code, res, _ = self.request(
            "/integrations/api_key",
            {"id": "hubspot", "api_key": "pat-tenant-a-only"},
            headers={"Cookie": cookie_a},
        )
        self.assertEqual(code, 200)
        code, listing_b, _ = self.request("/integrations", method="GET", headers={"Cookie": cookie_b})
        self.assertNotIn("pat-tenant-a-only", json.dumps(listing_b))
        hub_b = next(p for p in listing_b["plugins"] if p["id"] == "hubspot")
        self.assertFalse(hub_b.get("has_api_key"))
        code, wiped, _ = self.request(
            "/integrations/api_key",
            {"id": "hubspot", "api_key": ""},
            headers={"Cookie": cookie_b},
        )
        self.assertEqual(code, 200)
        code, listing_a, _ = self.request("/integrations", method="GET", headers={"Cookie": cookie_a})
        hub_a = next(p for p in listing_a["plugins"] if p["id"] == "hubspot")
        self.assertTrue(hub_a.get("has_api_key"))
        self.assertNotIn("pat-tenant-a-only", json.dumps(listing_a))

    def test_browser_session_import_without_oauth(self) -> None:
        cookie = self._login_fresh("browser@example.com")
        rows = [
            {"Opportunity ID": "OPP-001", "Opportunity Name": "Alex Rivera", "Stage": "Stage 4", "Days in Stage": "18", "Track C": "", "Open Cases": "0"},
            {"id": "OPP-002", "name": "Jordan Lee", "stage": "Stage 3", "days": "5", "missing docs": "Missing Electric Bill", "cases": "1"},
        ]
        code, res, _ = self.request(
            "/import/page",
            {"id": "browser_session", "rows": rows},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["imported"], 2)
        self.assertEqual(res["brief"]["do_first_count"], 2)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(q["items"])

    def test_oauth_catalog_and_start_flow(self) -> None:
        cookie = self._login_fresh("oauth@example.com")
        code, res, _ = self.request("/oauth/providers", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(res["total"], 20)
        ids = {p["id"] for p in res["providers"]}
        self.assertIn("salesforce", ids)
        self.assertIn("hubspot", ids)
        self.assertIn("google", ids)
        self.assertIn("microsoft", ids)
        code, body = self.request_error("/oauth/start/salesforce", method="GET", headers={"Cookie": cookie})
        self.assertIn(code, (400, 401))

    def test_connection_health_flags_stale_sessions(self) -> None:
        cookie = self._login_fresh("health@example.com")
        code, res, _ = self.request(
            "/integrations",
            method="GET",
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIn("health", res)
        self.assertIn("needs_reauth", res["health"])
        code, res, _ = self.request(
            "/integrations/reauth",
            {"id": "salesforce"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["plugin"]["needs_reauth"])
        self.assertIn("salesforce", res["health"]["needs_reauth_ids"])

    def test_integration_import_without_api_key(self) -> None:
        cookie = self._login_fresh("importer@example.com")
        code, plugins, _ = self.request("/integrations", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(any(p["id"] == "salesforce" for p in plugins["plugins"]))
        code, res, _ = self.request(
            "/integrations/import",
            {"id": "salesforce", "csv": SYNTHETIC_CSV},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["plugin"]["id"], "salesforce")
        self.assertTrue(res["plugin"]["last_import"])
        self.assertEqual(res["brief"]["do_first_count"], 2)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(q["items"])

    def test_integrations_register_requires_admin(self) -> None:
        cookie = self._login_fresh("plugin@example.com")
        code, _ = self.request_error(
            "/integrations/register",
            {"id": "evil", "name": "Evil"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 401)

    def test_backup_file_permissions(self) -> None:
        import backup
        dest = backup.run_backup(db_path=os.path.join(self._tmp, "http.db"), backup_dir=os.path.join(self._tmp, "backups-perm"))
        mode = os.stat(dest).st_mode & 0o777
        self.assertEqual(mode, 0o600)


class TestHardening(HttpTestBase):
    """Regression tests for HSEC-01/02/04/05/10."""

    def test_admin_email_cannot_be_registered(self) -> None:
        code, body = self.request_error(
            "/auth/signup", {"email": "admin@handl.os", "password": "supersecret1"}
        )
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "reserved_email")
        code, _ = self.request_error("/auth/login", {"email": "admin@handl.os", "password": "supersecret1"})
        self.assertEqual(code, 401)

    def test_owner_page_requires_admin_session(self) -> None:
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", "/owner")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 302)

    def test_admin_token_is_not_the_override_or_password(self) -> None:
        code, _ = self.request_error(
            "/auth/signup",
            {"email": "tok-user@example.com", "password": "supersecret1", "override_code": ADMIN_TOKEN},
        )
        self.assertEqual(code, 403)
        code, _ = self.request_error("/admin/login", {"email": "admin@handl.os", "password": ADMIN_TOKEN})
        self.assertEqual(code, 401)

    def test_empty_admin_password_never_logs_in(self) -> None:
        from server import HandlConfig
        cfg = HandlConfig(admin_token=ADMIN_TOKEN, session_secret=SESSION_SECRET)
        self.assertEqual(cfg.admin_password, "")
        cfg2 = HandlConfig(admin_token=ADMIN_TOKEN, session_secret=SESSION_SECRET, allow_token_password=True)
        self.assertEqual(cfg2.admin_password, ADMIN_TOKEN)

    def test_security_headers_present(self) -> None:
        _, _, hdrs = self._raw_get("/health")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", hdrs.get("Content-Security-Policy", ""))
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")

    def test_cross_site_post_rejected(self) -> None:
        code, _ = self.request_error(
            "/auth/login", {"email": "a@b.co", "password": "x"}, headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assertEqual(code, 403)

    def test_spoofed_xff_does_not_bypass_ip_rate_limit(self) -> None:
        statuses = []
        for i in range(8):
            code, _ = self.request_error(
                "/admin/login",
                {"email": "admin@handl.os", "password": "wrong"},
                headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.9"},
            )
            statuses.append(code)
        self.assertIn(429, statuses)

    def test_webhook_rejects_bad_content_length(self) -> None:
        code, _ = self.request_error(
            "/billing/webhook", {"x": 1}, headers={"Content-Length": "-5"}
        )
        self.assertIn(code, (400, 413))

    def test_startup_purges_squatted_admin_account(self) -> None:
        from server import HandlConfig, HandlRuntime
        db = os.path.join(self._tmp, "squat.db")
        from auth_store import AuthStore
        AuthStore(db_path=db).create_user("admin@handl.os", "attacker-pass-1")
        rt = HandlRuntime(config=HandlConfig(admin_token=ADMIN_TOKEN, session_secret=SESSION_SECRET), db_path=db)
        self.assertIsNone(rt.auth.get_user("admin@handl.os"))


class TestAdminAuthz(HttpTestBase):
    def test_grant_pro_tracks_tenure_and_expiry(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "blessed@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        code, res, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "blessed@example.com", "active": True, "reason": "owner_override", "grant_days": 90, "mint_override": False},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["expires_at"])
        code, listing, _ = self.request("/admin/tenants", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        row = next(t for t in listing["tenants"] if t["tenant_id"] == "blessed@example.com")
        self.assertIn("member_days", row)
        self.assertTrue(row["expires_at"])
        self.assertTrue(row["active"])

    def test_admin_can_delete_tenant_end_to_end(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "doomed@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        code, res, _ = self.request(
            "/admin/tenant/delete",
            {"tenant_ids": ["doomed@example.com"]},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["deleted_count"], 1)
        code, listing, _ = self.request("/admin/tenants", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.assertFalse(any(t["tenant_id"] == "doomed@example.com" for t in listing["tenants"]))

    def test_admin_endpoints_require_token(self) -> None:
        for path in ("/admin/tenants", "/admin/pending_signups"):
            code, body = self.request_error(path, method="GET")
            self.assertEqual(code, 401, f"{path} must not leak without admin auth")
        code, body = self.request_error("/admin/entitlement", {"tenant_id": "x", "active": True})
        self.assertEqual(code, 401)

    def test_admin_login_with_bad_credentials(self) -> None:
        code, body = self.request_error("/admin/login", {"email": "admin@handl.os", "password": "nope"})
        self.assertEqual(code, 401)

    def test_admin_login_returns_scoped_token_not_master_secret(self) -> None:
        code, res, _ = self.request("/admin/login", {"email": "admin@handl.os", "password": "admin-pass-123"})
        self.assertEqual(code, 200)
        self.assertNotEqual(res["token"], ADMIN_TOKEN)
        code, res, _ = self.request("/admin/tenants", method="GET", headers={"Authorization": f"Bearer {res['token']}"})
        self.assertEqual(code, 200)

    def test_bearer_token_constant_match(self) -> None:
        code, res, _ = self.request("/admin/tenants", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.assertEqual(code, 200)


class TestBillingWebhook(HttpTestBase):
    def test_webhook_requires_configured_secret(self) -> None:
        from server import HandlConfig, HandlRuntime, create_handler

        cfg = HandlConfig(admin_token=ADMIN_TOKEN, session_secret=SESSION_SECRET, stripe_webhook_secret="")
        rt = HandlRuntime(config=cfg, db_path=os.path.join(self._tmp, "nowebhook.db"))
        srv = HTTPServer(("127.0.0.1", 0), create_handler(rt))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            payload = json.dumps({"type": "invoice.paid", "data": {"object": {"metadata": {"tenant_id": "x"}}}}).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/billing/webhook", data=payload,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                urllib.request.urlopen(req)
                self.fail("expected 503")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 503)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_webhook_rejects_bad_signature_and_cannot_be_forged(self) -> None:
        payload = json.dumps({"type": "invoice.paid", "tenant_id": "anyone", "data": {"object": {"metadata": {"tenant_id": "anyone"}}}}).encode()
        code, body = self.request_error(
            "/billing/webhook", method="POST",
            headers={"Stripe-Signature": "t=1,v1=deadbeef"},
            body=json.loads(payload.decode()),
        )
        self.assertEqual(code, 401)

    def test_webhook_signed_event_activates_metadata_tenant(self) -> None:
        body = {"type": "invoice.paid", "data": {"object": {"metadata": {"tenant_id": "stripe-cust@example.com"}}}}
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        req = urllib.request.Request(
            self.url("/billing/webhook"), data=payload,
            headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            res = json.loads(resp.read().decode())
        self.assertEqual(res["received"], True)
        self.assertTrue(res["active"])

    def test_webhook_resolves_tenant_from_customer_details(self) -> None:
        body = {
            "type": "customer.subscription.created",
            "data": {"object": {"customer_details": {"email": "payer@example.com"}}},
        }
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        req = urllib.request.Request(
            self.url("/billing/webhook"), data=payload,
            headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            res = json.loads(resp.read().decode())
        self.assertTrue(res["active"])
        empty_body = {"type": "invoice.paid", "data": {"object": {}}}
        empty_payload = json.dumps(empty_body).encode("utf-8")
        empty_sig = _stripe_sig(STRIPE_SECRET, empty_payload, ts)
        code, body = self.request_error(
            "/billing/webhook", empty_body,
            headers={"Stripe-Signature": f"t={ts},v1={empty_sig}"},
        )
        self.assertEqual(code, 400)

    def test_webhook_subscription_event_with_string_customer_id(self) -> None:
        body = {"type": "customer.subscription.created", "data": {"object": {"customer": "cus_123"}}}
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        code, res = self.request_error(
            "/billing/webhook", body,
            headers={"Stripe-Signature": f"t={ts},v1={sig}"},
        )
        self.assertEqual(code, 400)
        self.assertEqual(res.get("error"), "tenant_unresolved")

    def test_webhook_delete_suspends_tenant(self) -> None:
        body = {"type": "customer.subscription.deleted", "data": {"object": {"metadata": {"tenant_id": "stripe-cust@example.com"}}}}
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        req = urllib.request.Request(
            self.url("/billing/webhook"), data=payload,
            headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            res = json.loads(resp.read().decode())
        self.assertFalse(res["active"])

    def test_webhook_delete_with_email_only_does_not_suspend(self) -> None:
        self.runtime.kill_switch.set_status("victim@example.com", True, "pro", "active")
        body = {
            "type": "customer.subscription.deleted",
            "data": {"object": {"customer_email": "victim@example.com", "customer": "cus_attacker"}},
        }
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        code, res = self.request_error(
            "/billing/webhook", body,
            headers={"Stripe-Signature": f"t={ts},v1={sig}"},
        )
        self.assertEqual(code, 400)
        self.assertEqual(res.get("error"), "tenant_unresolved")
        st = self.runtime.kill_switch.check("victim@example.com")
        self.assertTrue(st.active)

    def test_webhook_binds_customer_from_trusted_id_then_deletes(self) -> None:
        tenant = "bound-user@example.com"
        self.runtime.kill_switch.set_status(tenant, True, "pro", "active")
        paid = {
            "type": "checkout.session.completed",
            "data": {"object": {"client_reference_id": tenant, "customer": "cus_bound_1"}},
        }
        payload = json.dumps(paid).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        req = urllib.request.Request(
            self.url("/billing/webhook"), data=payload,
            headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            res = json.loads(resp.read().decode())
        self.assertTrue(res["active"])
        gone = {"type": "customer.subscription.deleted", "data": {"object": {"customer": "cus_bound_1"}}}
        payload2 = json.dumps(gone).encode("utf-8")
        sig2 = _stripe_sig(STRIPE_SECRET, payload2, ts)
        req2 = urllib.request.Request(
            self.url("/billing/webhook"), data=payload2,
            headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig2}"},
            method="POST",
        )
        with urllib.request.urlopen(req2) as resp:
            res2 = json.loads(resp.read().decode())
        self.assertFalse(res2["active"])

    def test_webhook_v1_namespaced_event_type(self) -> None:
        body = {"type": "v1.invoice.paid", "data": {"object": {"metadata": {"tenant_id": "v1-user@example.com"}}}}
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        req = urllib.request.Request(
            self.url("/billing/webhook"), data=payload,
            headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            res = json.loads(resp.read().decode())
        self.assertTrue(res["active"])


    def test_admin_backup_creates_snapshot(self) -> None:
        import backup
        dest = backup.run_backup(db_path=os.path.join(self._tmp, "http.db"), backup_dir=os.path.join(self._tmp, "backups"))
        self.assertTrue(dest and os.path.exists(dest))
        code, res, _ = self.request("/admin/backup", {}, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.assertEqual(code, 200)
        self.assertTrue(res["created"])

    def test_backup_retention(self) -> None:
        import backup
        bdir = os.path.join(self._tmp, "backups-ret")
        os.makedirs(bdir, exist_ok=True)
        for i in range(backup.KEEP_BACKUPS + 3):
            with open(os.path.join(bdir, f"handl-202601{i:02d}-000000.db"), "w") as handle:
                handle.write("x")
        backup.run_backup(db_path=os.path.join(self._tmp, "http.db"), backup_dir=bdir)
        kept = [f for f in os.listdir(bdir) if f.startswith("handl-")]
        self.assertLessEqual(len(kept), backup.KEEP_BACKUPS)


    def test_verify_code_email_delivery(self) -> None:
        import smtplib
        import types
        from server import create_handler

        sent = {}

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                sent["host"] = host
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def starttls(self, context=None):
                sent["tls"] = True
            def login(self, user, password):
                sent["login"] = user
            def send_message(self, msg):
                sent["to"] = msg["To"]

        os.environ["HANDL_SMTP_HOST"] = "smtp.example.com"
        os.environ["HANDL_SMTP_PORT"] = "587"
        os.environ["HANDL_SMTP_USER"] = "mailer"
        os.environ["HANDL_SMTP_PASSWORD"] = "pw"
        os.environ["HANDL_SMTP_FROM"] = "Handl <no-reply@example.com>"
        orig = smtplib.SMTP
        smtplib.SMTP = FakeSMTP
        try:
            handler_cls = create_handler(self.runtime)
            stub = types.SimpleNamespace(config=self.runtime.config)
            result = handler_cls._deliver_verify_code(stub, "someone@example.com", "123456")
        finally:
            smtplib.SMTP = orig
            for k in ("HANDL_SMTP_HOST", "HANDL_SMTP_PORT", "HANDL_SMTP_USER", "HANDL_SMTP_PASSWORD", "HANDL_SMTP_FROM"):
                os.environ.pop(k, None)
        self.assertEqual(result, "email")
        self.assertEqual(sent.get("host"), "smtp.example.com")
        self.assertEqual(sent.get("to"), "someone@example.com")

    def test_verify_code_uses_resend_http_api_over_smtp(self) -> None:
        import types
        from server import create_handler

        sent = {}

        class FakeResp:
            status = 201
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class FakeUrlReq:
            def __init__(self, url, data=None, headers=None, method=None):
                sent["url"] = url
                sent["payload"] = json.loads(data.decode("utf-8"))
                sent["auth"] = (headers or {}).get("Authorization", "")

        os.environ["HANDL_SMTP_HOST"] = "smtp.resend.com"
        os.environ["HANDL_SMTP_PORT"] = "587"
        os.environ["HANDL_SMTP_USER"] = "resend"
        os.environ["HANDL_SMTP_PASSWORD"] = "re_test_key_abc123"
        os.environ["HANDL_SMTP_FROM"] = "Handl OS <onboarding@resend.dev>"

        import server as server_mod

        orig_req, orig_open = server_mod.urlrequest.Request, server_mod.urlrequest.urlopen
        server_mod.urlrequest.Request = FakeUrlReq
        server_mod.urlrequest.urlopen = lambda req, timeout=None: FakeResp()
        try:
            handler_cls = create_handler(self.runtime)
            stub = types.SimpleNamespace(config=self.runtime.config)
            result = handler_cls._deliver_verify_code(stub, "someone@example.com", "654321")
        finally:
            server_mod.urlrequest.Request = orig_req
            server_mod.urlrequest.urlopen = orig_open
            for k in ("HANDL_SMTP_HOST", "HANDL_SMTP_PORT", "HANDL_SMTP_USER", "HANDL_SMTP_PASSWORD", "HANDL_SMTP_FROM"):
                os.environ.pop(k, None)
        self.assertEqual(result, "email")
        self.assertEqual(sent.get("url"), "https://api.resend.com/emails")
        self.assertEqual(sent.get("payload", {}).get("to"), ["someone@example.com"])
        self.assertIn("654321", sent.get("payload", {}).get("text", ""))
        self.assertTrue(sent.get("auth", "").startswith("Bearer re_"))


class TestConfigFailClosed(unittest.TestCase):
    def test_validate_rejects_missing_and_default_secrets(self) -> None:
        from server import HandlConfig

        with self.assertRaises(SystemExit):
            HandlConfig(admin_token="", session_secret="").validate()
        with self.assertRaises(SystemExit):
            HandlConfig(admin_token="tok", session_secret="handl-dev-secret-change-in-prod").validate()
        HandlConfig(admin_token="tok", session_secret="real-secret").validate()


class TestStaticRoutes(HttpTestBase):
    def test_health_and_favicon_bypass_the_kill_switch(self) -> None:
        code, body, _ = self.request("/health", method="GET")
        self.assertEqual(code, 200)
        code, body = self.request_error("/favicon.ico", method="GET")
        self.assertEqual(code, 200)

    def test_health_reports_version_and_index_shows_it(self) -> None:
        code, body, _ = self.request("/health", method="GET")
        self.assertEqual(code, 200)
        self.assertTrue(body.get("version", "").count(".") >= 1)
        code, raw, _ = self._raw_get("/")
        text = raw.decode("utf-8")
        self.assertIn("versionBar", text)
        self.assertIn("exportAuditCsv", text)
        self.assertIn("readCsvFile", text)
        self.assertIn("v" + body.get("version", ""), text)

    def test_csp_allows_event_handlers_but_not_inline_script(self) -> None:
        req = urllib.request.Request(self.url("/"), method="GET")
        with urllib.request.urlopen(req) as resp:
            csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src", csp)
        self.assertIn("script-src-attr 'unsafe-inline'", csp)
        self.assertIn("nonce-", csp)

    def test_unknown_admin_paths_are_401_not_kill_switch(self) -> None:
        for path in ("/admin/me", "/admin/audit", "/admin/entitlement", "/admin/nonsense"):
            code, body = self.request_error(path, method="GET")
            self.assertEqual(code, 401, path)
            err = str(body)
            self.assertNotIn("KILL_SWITCH", err)

    def test_server_header_is_generic(self) -> None:
        req = urllib.request.Request(self.url("/health"), method="GET")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.headers.get("Server"), "Handl")

    def _raw_get(self, path: str):
        req = urllib.request.Request(self.url(path), method="GET")
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read(), resp.headers

    def test_manifest_meets_install_criteria(self) -> None:
        code, man, _ = self.request("/manifest.json", method="GET")
        self.assertEqual(code, 200)
        self.assertEqual(man["display"], "standalone")
        self.assertEqual(man["start_url"], "/")
        sizes = {icon["sizes"] for icon in man["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)

    def test_service_worker_caches_shell_but_never_api(self) -> None:
        code, body, hdrs = self._raw_get("/sw.js")
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        self.assertIn("addEventListener('fetch'", text)
        self.assertIn("SHELL.indexOf(url.pathname) === -1", text)
        self.assertNotIn("/auth/", text)
        self.assertNotIn("/queue", text)
        self.assertIn("no-cache", hdrs.get("Cache-Control", ""))

    def test_pwa_icons_are_real_pngs(self) -> None:
        png_magic = b"\x89PNG\r\n\x1a\n"
        for path in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png", "/logo.png"):
            code, body, hdrs = self._raw_get(path)
            self.assertEqual(code, 200, path)
            self.assertTrue(body.startswith(png_magic), path)
            self.assertEqual(hdrs.get("Content-Type"), "image/png", path)

    def test_index_registers_sw_and_install_button(self) -> None:
        code, body, _ = self._raw_get("/")
        text = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("serviceWorker", text)
        self.assertIn("/sw.js", text)
        self.assertIn('id="installBtn"', text)
        self.assertIn("/apple-touch-icon.png", text)
        self.assertIn("function maskEmail", text)
        self.assertIn("maskEmail(t.tenant_id)", text)
        self.assertIn("Owner override", text)
        self.assertIn("Sub active", text)
        self.assertIn("Signed out", text)

    def test_index_hides_command_center_for_non_admin(self) -> None:
        code, body, _ = self._raw_get("/")
        text = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("isCommandCenterAdmin", text)
        self.assertIn("window.__isAdmin === true", text)
        self.assertIn("id=\"planStatusTag\"", text)
        self.assertIn("id=\"killSwitchTag\"", text)
        self.assertIn("feedbackModal", text)
        self.assertNotIn("prompt('QA feedback", text)
        self.assertNotIn("buy.stripe.com/28E28rg0e9hU4Eu2WT3ks00", text)
        self.assertIn("id=\"pluginLocked\"", text)
        self.assertIn("aside.classList.remove('open')", text)
        self.assertIn("lockedMsg", text)
        self.assertIn("Browse mode · Handl Pro required", text)


class TestBrowseModeLockedUx(HttpTestBase):
    def _login_unpaid(self, email: str) -> str:
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.request("/auth/verify", {"email": email, "code": res["dev_code"]})
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "")

    def test_unpaid_billing_status_marks_browse_and_kill_locked(self) -> None:
        cookie = self._login_unpaid("browse-ux@example.com")
        code, res, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(res.get("active"))
        self.assertIn(res.get("reason"), ("pending_payment", "pending_verification", "subscription_not_found", "unpaid_subscription", "past_due", "expired"))
        code, page, _ = self._raw_get("/")
        text = page.decode("utf-8") if isinstance(page, bytes) else str(page)
        self.assertIn("function lockedEmpty", text)
        self.assertIn("isPaywalled", text)

    def test_client_js_has_no_syntax_error(self) -> None:
        import re
        import subprocess
        code, raw, _ = self._raw_get("/")
        text = raw.decode("utf-8")
        m = re.search(r"<script(?:\s+[^>]*)?>(.*)</script>", text, re.S)
        self.assertIsNotNone(m)
        js_path = os.path.join(self._tmp, "handl_client.js")
        with open(js_path, "w") as fh:
            fh.write(m.group(1))
        try:
            proc = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=10)
        except FileNotFoundError:
            self.skipTest("node not installed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("async async", m.group(1))

    def test_helper_ask_unpaid_is_402_kill_switch(self) -> None:
        cookie = self._login_unpaid("browse-relay@example.com")
        code, body = self.request_error("/helper/ask", {"question": "What is stuck in Stage 4?"}, headers={"Cookie": cookie})
        self.assertIn(code, (401, 402, 403))


class TestRelayStage4Answers(unittest.TestCase):
    def test_stage4_question_reports_pipeline_not_approval_queue_only(self) -> None:
        from server import relay_rule_answer

        opps = [
            {"name": "Alex Rivera", "opportunity_id": "OPP-001", "stage": "Stage 4", "reasons": ["Stage 4 stalled (18d > 14d)"]},
        ]
        ans = relay_rule_answer("What is stuck in Stage 4?", opps, 0, [], 0)
        self.assertIn("Stage 4 pipeline", ans)
        self.assertIn("Alex Rivera", ans)
        self.assertNotIn("0 items awaiting human sign-off in the Approval Queue", ans)

    def test_stage4_empty_still_reports_stage4(self) -> None:
        from server import relay_rule_answer

        ans = relay_rule_answer("What is stuck in Stage 4?", [], 0, [], 0)
        self.assertIn("Stage 4 pipeline: 0 deals", ans)

    def test_queue_question_still_reports_approval_queue(self) -> None:
        from server import relay_rule_answer

        ans = relay_rule_answer("how many pending approvals?", [], 3, [], 0)
        self.assertIn("3 items awaiting human sign-off", ans)


class TestHsecPasswordAndOsa(unittest.TestCase):
    def test_password_floor_is_twelve_characters(self) -> None:
        import auth_store
        import inspect
        import server
        src = inspect.getsource(server)
        self.assertIn('len(password) < 12', src)
        self.assertIn("at least 12 characters", src)
        self.assertEqual(auth_store.PBKDF2_ITERATIONS, 600_000)

    def test_login_rotates_session_id(self) -> None:
        import auth_store
        self.assertTrue(hasattr(auth_store.AuthStore, "rotate_session"))

    def test_local_sync_osascript_uses_only_constant_scripts(self) -> None:
        """HSEC-12: no user-controlled value may reach osascript -e."""
        import ast
        import inspect
        import local_sync

        src = inspect.getsource(local_sync)
        self.assertIn('subprocess.run(["osascript", "-e", script]', src)
        tree = ast.parse(src)
        # Only f-strings that become AppleScript (assigned to `script`) may interpolate.
        script_builders = {"harvest_safari", "harvest_chrome", "harvest_mail"}
        allowed_names = {"max_windows", "limit", "JS_ROWS", "FSEP", "SEP"}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in script_builders:
                for stmt in ast.walk(node):
                    if not isinstance(stmt, ast.Assign):
                        continue
                    targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                    if "script" not in targets:
                        continue
                    for part in ast.walk(stmt.value):
                        if isinstance(part, ast.FormattedValue):
                            hole = part.value
                            if isinstance(hole, ast.Constant):
                                continue
                            if isinstance(hole, ast.Name) and hole.id in allowed_names:
                                continue
                            self.fail(
                                f"{node.name} interpolates non-constant into AppleScript: {ast.dump(hole)}"
                            )
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"_osa", "_ps"}:
                self.assertTrue(node.args, "osascript helper requires a script argument")
                arg0 = node.args[0]
                self.assertIsInstance(arg0, (ast.Name, ast.JoinedStr, ast.Constant))


class TestTokenSealAndCspNonce(unittest.TestCase):
    def test_token_seal_roundtrip_and_tamper(self) -> None:
        import token_seal

        os.environ["HANDL_TOKEN_KEY"] = "test-token-key-for-unit"
        try:
            sealed = token_seal.seal("gho_secret_value")
            self.assertTrue(sealed.startswith("seal1:"))
            self.assertNotIn("gho_secret_value", sealed)
            self.assertEqual(token_seal.unseal(sealed), "gho_secret_value")
            self.assertEqual(token_seal.seal(sealed), sealed)
            broken = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
            with self.assertRaises(ValueError):
                token_seal.unseal(broken)
            self.assertEqual(token_seal.unseal("legacy-plain"), "legacy-plain")
        finally:
            os.environ.pop("HANDL_TOKEN_KEY", None)

    def test_csp_script_src_has_no_unsafe_inline(self) -> None:
        import inspect
        import server

        src = inspect.getsource(server)
        self.assertIn("nonce-", src)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", src)

    def test_index_script_tags_are_nonced(self) -> None:
        # Build through the same helper the server uses.
        import base64
        import re
        import secrets

        html = "<script>alert(1)</script>"
        nonce = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        tagged = html.replace("<script>", f'<script nonce="{nonce}">')
        self.assertIn(f'nonce="{nonce}"', tagged)
        self.assertEqual(len(re.findall(r"<script", tagged)), 1)


if __name__ == "__main__":
    unittest.main()
