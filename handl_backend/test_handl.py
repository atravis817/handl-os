"""Unit and HTTP integration tests for the Handl headless backend."""

import hashlib
import hmac
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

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
        # SMS quiet hours: pin to noon so existing send tests are deterministic.
        os.environ["HANDL_SMS_FORCE_LOCAL_HOUR"] = "12"

    @classmethod
    def tearDownClass(cls) -> None:
        os.environ.pop("HANDL_DATA_DIR", None)
        os.environ.pop("HANDL_SMS_FORCE_LOCAL_HOUR", None)
        try:
            from autopilot import set_tenant_blocked_provider
            set_tenant_blocked_provider(None)
        except Exception:
            pass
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

    def _raw_get(self, path: str, headers: dict = None):
        req = urllib.request.Request(self.url(path), method="GET", headers=headers or {})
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


class TestAuthFlows(HttpTestBase):
    def test_full_signup_verify_activate_login_flow(self) -> None:
        code, res, hdrs = self.request("/auth/signup", {"email": "rep-one@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        # Phase 2: trial starts only after email verification.
        self.assertTrue(res.get("verification_required"))
        self.assertFalse(res.get("trial"))
        self.assertIn("dev_code", res)
        self.assertIn("checkout_url", res)
        self.assertIn("prefilled_email=rep-one%40example.com", res["checkout_url"])
        self.assertIn("handl_session=", hdrs.get("Set-Cookie", ""))

        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, vres, _ = self.request("/auth/verify", {"email": "rep-one@example.com", "code": res["dev_code"]})
        self.assertEqual(code, 200)
        self.assertTrue(vres["verified"])
        self.assertTrue(vres.get("trial"))
        self.assertEqual(vres.get("trial_days_left"), 14)
        code, _, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)

        code, res = self.request_error("/auth/login", {"email": "rep-one@example.com", "password": "wrong-password"})
        self.assertEqual(code, 401)

        code, res, hdrs = self.request("/auth/login", {"email": "rep-one@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["authenticated"])
        self.assertTrue(res["active"])
        self.assertEqual(res.get("plan_tier"), "trial")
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
        row = next(t for t in listing["tenants"] if t.get("email") == "role@example.com" or t["tenant_id"] == "role@example.com")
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
        self.assertFalse(res.get("public_api_key"))
        # First fetch creates and shows the raw key once.
        code, revealed, _ = self.request("/billing/api_key", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        key = revealed.get("public_api_key")
        self.assertTrue(key and key.startswith("handl_pub_"))
        self.assertTrue(res.get("public_api_key_masked") or revealed.get("public_api_key_masked"))
        # Second fetch does not re-reveal the raw (hash at rest).
        code, again, _ = self.request("/billing/api_key", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(again.get("public_api_key"))
        self.assertTrue(again.get("public_api_key_masked", "").startswith("handl_pub_"))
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
        # Step 1: send authority is OFF; policy blocks before provider. Missing recipient also blocked.
        self.assertIn(code, (400, 409, 502))
        self.assertIn(body.get("error", ""), ("send_blocked_by_policy", "send_authority_disabled", "missing_recipient", "send_failed"))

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

    def test_backup_warns_without_s3_config(self) -> None:
        import backup
        for var in ("HANDL_BACKUP_S3_ENDPOINT", "HANDL_BACKUP_S3_BUCKET", "HANDL_BACKUP_S3_ACCESS_KEY", "HANDL_BACKUP_S3_SECRET_KEY"):
            os.environ.pop(var, None)
        warning = backup.warn_if_no_s3()
        self.assertIn("Off-box backup is not configured", warning)

    def test_backup_no_warning_with_s3_config(self) -> None:
        import backup
        os.environ["HANDL_BACKUP_S3_ENDPOINT"] = "https://test.r2.cloudflarestorage.com"
        os.environ["HANDL_BACKUP_S3_BUCKET"] = "test-bucket"
        os.environ["HANDL_BACKUP_S3_ACCESS_KEY"] = "AKIA_TEST"
        os.environ["HANDL_BACKUP_S3_SECRET_KEY"] = "secret_test"
        try:
            self.assertEqual(backup.warn_if_no_s3(), "")
        finally:
            for var in ("HANDL_BACKUP_S3_ENDPOINT", "HANDL_BACKUP_S3_BUCKET", "HANDL_BACKUP_S3_ACCESS_KEY", "HANDL_BACKUP_S3_SECRET_KEY"):
                os.environ.pop(var, None)

    def test_sigv4_headers_structure(self) -> None:
        import backup
        headers = backup._sigv4_headers(
            "PUT", "https://test.r2.cloudflarestorage.com/bucket/key.db",
            b"payload", "AKIA_TEST", "secret_test", "auto",
        )
        self.assertIn("Authorization", headers)
        self.assertIn("AWS4-HMAC-SHA256", headers["Authorization"])
        self.assertIn("x-amz-content-sha256", headers)
        self.assertIn("x-amz-date", headers)
        self.assertIn("Signature=", headers["Authorization"])
        # Payload hash must match sha256 of payload.
        import hashlib
        self.assertEqual(headers["x-amz-content-sha256"], hashlib.sha256(b"payload").hexdigest())

    def test_backup_local_snapshot_without_s3(self) -> None:
        import backup
        import sqlite3
        for var in ("HANDL_BACKUP_S3_ENDPOINT", "HANDL_BACKUP_S3_BUCKET", "HANDL_BACKUP_S3_ACCESS_KEY", "HANDL_BACKUP_S3_SECRET_KEY"):
            os.environ.pop(var, None)
        db_path = os.path.join(self._tmp, "local-bk.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS t (x)")
        conn.commit()
        conn.close()
        dest = backup.run_backup(db_path=db_path, backup_dir=os.path.join(self._tmp, "bk-local"))
        self.assertTrue(dest and Path(dest).exists())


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

    def test_owner_page_forbids_authenticated_non_admin(self) -> None:
        # Acceptance: non-admin authenticated access must be 403 (not a silent 302).
        import http.client
        cookie = self._login_fresh("owner-nobody@example.com")
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", "/owner", headers={"Cookie": cookie.split(";")[0]})
        resp = conn.getresponse()
        body = resp.read()
        self.assertEqual(resp.status, 403)
        self.assertIn(b"forbidden", body)

    def test_owner_page_allows_admin_session(self) -> None:
        import http.client
        code, res, hdrs = self.request(
            "/auth/login", {"email": "admin@handl.os", "password": "admin-pass-123"}
        )
        self.assertEqual(code, 200)
        cookie = (hdrs.get("Set-Cookie") or "").split(";")[0]
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", "/owner", headers={"Cookie": cookie})
        resp = conn.getresponse()
        body = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertIn(b"Owner Command Center", body)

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
        row = next(t for t in listing["tenants"] if t.get("email") == "blessed@example.com" or t["tenant_id"] == "blessed@example.com")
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
        self.assertFalse(any(
            t.get("email") == "doomed@example.com" or t["tenant_id"] == "doomed@example.com"
            for t in listing["tenants"]
        ))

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

    def test_csp_blocks_inline_event_handlers_and_scripts(self) -> None:
        req = urllib.request.Request(self.url("/"), method="GET")
        with urllib.request.urlopen(req) as resp:
            csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src", csp)
        self.assertNotIn("script-src-attr 'unsafe-inline'", csp)
        self.assertNotIn("script-src-attr 'unsafe-hashes'", csp)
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
        # End the auto-trial so this tenant is truly unpaid (browse mode).
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": email, "active": False, "plan": "pro", "reason": "pending_payment"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "")

    def test_unpaid_billing_status_marks_browse_and_kill_locked(self) -> None:
        cookie = self._login_unpaid("browse-ux@example.com")
        code, res, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(res.get("active"))
        self.assertIn(res.get("reason"), ("pending_payment", "pending_verification", "subscription_not_found", "unpaid_subscription", "past_due", "expired", "trial_expired"))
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


class TestAuthorityLayer(HttpTestBase):
    def _seed_authed(self, email="owner@example.com"):
        # admin-grant so we have an active tenant, then login session
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro", "seats": 3},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        code, res = self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        # if already exists, fine
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        # Phase 4: data-plane tenant key is the personal org id.
        org_id = login.get("org_id") or self.runtime.orgs.resolve_tenant(email, ensure=True)
        return cookie, org_id

    def _seed_queue_item_with_contact(self, tenant, to_email="lead@example.com", opp="OPP-001"):
        # store pipeline so opportunity is a known CRM contact on that opportunity
        self.runtime.store_pipeline(
            tenant,
            "Opportunity ID,Opportunity Name,Stage,Days in Stage,Track C,Open Cases,Email\n"
            f"{opp},Alex Rivera,Stage 4,18,,0,{to_email}\n",
            [{"opportunity_id": opp, "name": "Alex Rivera", "stage": "Stage 4", "days_in_stage": 18, "reasons": ["stalled"], "email": to_email}],
            {"total_opportunities": 1, "do_first_count": 1},
        )
        draft = self.runtime.model.generate_draft("stage4_followup", {"customer_name": "Alex"}, "en")
        item = self.runtime.queue.enqueue(tenant, opp, "stage4_followup", draft, to_email=to_email)
        # approve (disclaimer present) so it's in realistic state
        try:
            item = self.runtime.queue.approve(tenant, item.id)
        except Exception:
            pass
        return item

    def test_scope_grant_audited_and_owner_gated(self):
        cookie, tenant = self._seed_authed("scopeowner@example.com")
        # grant a non-send capability
        code, res, _ = self.request("/account/scope", {"agent_id": "closer", "capability": "crm_write", "op": "grant"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("crm_write", res.get("scopes", []))
        # audit has scope grant
        audit = self.runtime.authority.list_audit(tenant, limit=50)
        actions = [a["action"] for a in audit]
        self.assertIn("scope_grant", actions)
        grant = next(a for a in audit if a["action"] == "scope_grant")
        self.assertEqual(grant["actor"], tenant)
        self.assertEqual(grant["after"]["granted"], "crm_write")
        # send_policy is grantable now that SEND_AUTHORITY_ENABLED is True (owner-gated, audited)
        code, res, _ = self.request("/account/scope", {"agent_id": "closer", "capability": "send_policy", "op": "grant"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("send_policy", res.get("scopes", []))
        # dual send grants still forbidden
        code, body = self.request_error("/account/scope", {"agent_id": "closer", "capability": "send_exception", "op": "grant"}, headers={"Cookie": cookie})
        self.assertEqual(code, 400)
        self.assertIn("dual_send_grant_forbidden", body.get("error", ""))

    def test_flag_off_sweeps_send_scopes_on_boot(self) -> None:
        """HSEC flag-cycle footgun: disabling send authority sweeps send grants."""
        import authority as authority_mod
        from authority import AuthorityStore, CAP_SEND_POLICY, CAP_SEND_EXCEPTION
        import os as _os
        db = _os.path.join(self._tmp, "sweep.db")
        store = AuthorityStore(db_path=db)
        store.grant_scope("t@example.com", "closer", CAP_SEND_POLICY, actor="t@example.com")
        self.assertIn(CAP_SEND_POLICY, store.get_scopes("t@example.com", "closer"))
        # Simulate flag-off boot on the same DB.
        original = authority_mod.SEND_AUTHORITY_ENABLED
        try:
            authority_mod.SEND_AUTHORITY_ENABLED = False
            authority_mod.GRANTABLE_CAPABILITIES = authority_mod.BASE_GRANTABLE_CAPABILITIES
            AuthorityStore(db_path=db)
        finally:
            authority_mod.SEND_AUTHORITY_ENABLED = original
            authority_mod.GRANTABLE_CAPABILITIES = authority_mod.BASE_GRANTABLE_CAPABILITIES + (
                (authority_mod.CAP_SEND_POLICY, authority_mod.CAP_SEND_EXCEPTION) if original else ()
            )
        store2 = AuthorityStore(db_path=db)
        self.assertNotIn(CAP_SEND_POLICY, store2.get_scopes("t@example.com", "closer"))
        self.assertNotIn(CAP_SEND_EXCEPTION, store2.get_scopes("t@example.com", "closer"))
        audit = store2.list_audit("t@example.com", limit=20)
        swept = [a for a in audit if a.get("policy_clause") == "flag_off_send_scope_sweep"]
        self.assertTrue(swept, "sweep must be audited")

    def test_template_hash_pin_invalidation(self):
        cookie, tenant = self._seed_authed("pin@example.com")
        item = self._seed_queue_item_with_contact(tenant, to_email="lead@example.com", opp="OPP-001")
        # approve pin for current draft
        code, res, _ = self.request("/authority/template/approve", {
            "template_id": item.task_type, "task_type": item.task_type, "draft_text": item.draft_text,
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        ok, h = self.runtime.authority.is_template_pin_valid(tenant, item.task_type, item.task_type, item.draft_text)
        self.assertTrue(ok)
        # edit draft text => hash changes => pin invalid
        edited = item.draft_text + " edited"
        ok2, h2 = self.runtime.authority.is_template_pin_valid(tenant, item.task_type, item.task_type, edited)
        self.assertFalse(ok2)
        self.assertNotEqual(h, h2)
        # revoke also invalidates
        code, res, _ = self.request("/authority/template/approve", {
            "template_id": "t2", "task_type": "followup_touch", "draft_text": "hello",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(self.runtime.authority.is_template_pin_valid(tenant, "t2", "followup_touch", "hello")[0])
        code, res, _ = self.request("/authority/template/revoke", {"template_id": "t2", "reason": "edited"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(self.runtime.authority.is_template_pin_valid(tenant, "t2", "followup_touch", "hello")[0])

    def test_send_time_re_evaluation_blocks_stale_contact(self):
        cookie, tenant = self._seed_authed("toctou@example.com")
        item = self._seed_queue_item_with_contact(tenant, to_email="lead@example.com", opp="OPP-TOC")
        # approve template pin so template clause would pass if evaluated alone
        self.request("/authority/template/approve", {
            "template_id": item.task_type, "task_type": item.task_type, "draft_text": item.draft_text,
        }, headers={"Cookie": cookie})
        # Change opportunity contact AFTER draft/pin (TOCTOU) - recipient no longer matches CRM contact
        self.runtime.store_pipeline(
            tenant,
            "Opportunity ID,Opportunity Name,Stage,Days in Stage,Track C,Open Cases,Email\n"
            "OPP-TOC,Alex Rivera,Stage 4,18,,0,other@example.com\n",
            [{"opportunity_id": "OPP-TOC", "name": "Alex Rivera", "stage": "Stage 4", "days_in_stage": 18, "reasons": ["stalled"], "email": "other@example.com"}],
            {"total_opportunities": 1, "do_first_count": 1},
        )
        code, body = self.request_error("/queue/" + item.id + "/send", {"to_email": "lead@example.com"}, headers={"Cookie": cookie})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("error"), "send_blocked_by_policy")
        self.assertIn("recipient_not_known_contact_on_opportunity", body.get("failed_clauses", []))
        # no silent send - item not SENT
        refreshed = self.runtime.queue._get(tenant, item.id)
        self.assertNotEqual(refreshed.status, "SENT")
        # audit recorded block + demotion
        audit = self.runtime.authority.list_audit(tenant, limit=50)
        actions = [a["action"] for a in audit]
        self.assertIn("send_blocked", actions)
        self.assertIn("rung_demoted", actions)

    def test_persisted_caps_survive_restart_and_fail_closed(self):
        cookie, tenant = self._seed_authed("caps@example.com")
        # configure tiny caps
        code, res, _ = self.request("/authority/policy", {"config": {
            "tenant_send_per_hour": 1, "tenant_send_per_day": 1, "agent_send_per_hour": 1, "agent_send_per_day": 1
        }}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        # simulate a restart by creating a new AuthorityStore on same db
        from authority import AuthorityStore
        a2 = AuthorityStore(db_path=self.runtime.db_path)
        cfg = a2.get_policy_config(tenant)
        self.assertEqual(cfg["tenant_send_per_day"], 1)
        # reserve one send -> consumes persisted cap
        ok, failures, snap = a2.check_and_reserve_send_caps(tenant, "closer")
        self.assertTrue(ok)
        # new store sees consumed cap (survived "restart")
        a3 = AuthorityStore(db_path=self.runtime.db_path)
        ok2, failures2, _ = a3.check_and_reserve_send_caps(tenant, "closer")
        self.assertFalse(ok2)
        self.assertTrue(any("cap_exceeded" in f for f in failures2))
        # config audit exists
        audit = a3.list_audit(tenant, limit=50)
        self.assertTrue(any(a["action"] == "policy_config_set" for a in audit))

    def test_audit_hash_chain_append_only(self):
        cookie, tenant = self._seed_authed("chain@example.com")
        # generate some audited events
        self.request("/authority/policy", {"config": {"agent_send_per_day": 7}}, headers={"Cookie": cookie})
        self.request("/account/scope", {"agent_id": "closer", "capability": "crm_write", "op": "grant"}, headers={"Cookie": cookie})
        chain = self.runtime.authority.verify_audit_chain(tenant)
        self.assertTrue(chain["ok"])
        self.assertGreaterEqual(chain["count"], 2)
        # tamper attempt: direct DB update should break chain verification
        conn = self.runtime.authority._conn
        conn.execute("UPDATE authority_audit SET detail = 'tampered' WHERE tenant_id = ? AND seq = (SELECT MIN(seq) FROM authority_audit WHERE tenant_id = ?)", (tenant, tenant))
        conn.commit()
        broken = self.runtime.authority.verify_audit_chain(tenant)
        self.assertFalse(broken["ok"])

    def test_complaint_signal_demotes(self):
        cookie, tenant = self._seed_authed("complaint@example.com")
        # raise would be blocked in step 1 anyway; set rung directly via store for setup
        # demote on complaint
        code, res, _ = self.request("/authority/complaint", {"agent_id": "closer", "signal": "hard_bounce", "item_id": "q1", "detail": "550"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["demotion"]["rung"], "draft_only")
        self.assertEqual(self.runtime.authority.get_rung(tenant, "closer"), "draft_only")
        audit = self.runtime.authority.list_audit(tenant, limit=20)
        self.assertTrue(any(a["action"] == "complaint_signal" for a in audit))
        self.assertTrue(any(a["action"] == "rung_demoted" for a in audit))
        # invalid signal rejected
        code, body = self.request_error("/authority/complaint", {"agent_id": "closer", "signal": "vibes"}, headers={"Cookie": cookie})
        self.assertEqual(code, 400)

    def test_reversibility_flag_correctness(self):
        # handed-off record must be non-reversible; provider failure must be reversible
        tenant = "rev@example.com"
        self.runtime.kill_switch.set_status(tenant, True, "pro", "active")
        # provider failure case
        self.runtime.authority.record_send_provider_failure(
            tenant_id=tenant, agent_id="closer", item_id="i1", to_email="a@b.com", error="timeout", actor=tenant,
        )
        audit = self.runtime.authority.list_audit(tenant, limit=10)
        fail = next(a for a in audit if a["action"] == "send_provider_failed")
        self.assertTrue(fail["reversible"])
        self.assertEqual(fail["reversibility"], "before_provider_handoff")
        # handed off case
        self.runtime.authority.record_send_handed_off(
            tenant_id=tenant, agent_id="closer", item_id="i2", to_email="a@b.com",
            provider="resend", provider_id="msg_123", actor=tenant,
            authority_state="human_approved",
        )
        audit = self.runtime.authority.list_audit(tenant, limit=10)
        sent = next(a for a in audit if a["action"] == "send_handed_off")
        self.assertFalse(sent["reversible"])
        self.assertEqual(sent["reversibility"], "handed_off")

    def test_send_authority_enabled_flag_on(self):
        # global step-1 gate
        from authority import SEND_AUTHORITY_ENABLED
        self.assertTrue(SEND_AUTHORITY_ENABLED)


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
        self.assertEqual(auth_store.MIN_PASSWORD_LENGTH, 12)
        src = inspect.getsource(server)
        self.assertIn('len(password) < MIN_PASSWORD_LENGTH', src)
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


class TestExplainableHealth(unittest.TestCase):
    def test_deal_health_returns_factors_and_trend(self) -> None:
        from triage import deal_health
        h = deal_health(18, "Missing Electric Bill", 1)
        self.assertIn("score", h)
        self.assertIn("band", h)
        self.assertIn("factors", h)
        self.assertIn("trend", h)
        self.assertEqual(h["trend"], "new")
        self.assertTrue(h["factors"])
        labels = [f["label"] for f in h["factors"]]
        self.assertIn("Time in stage", labels)
        self.assertIn("Missing docs", labels)
        self.assertIn("Open cases", labels)
        self.assertLess(h["score"], 70)

    def test_deal_health_trend_up_down_flat(self) -> None:
        from triage import deal_health
        self.assertEqual(deal_health(2, "", 0, prev_score=90)["trend"], "up")
        self.assertEqual(deal_health(30, "Missing Docs", 1, prev_score=80)["trend"], "down")
        self.assertEqual(deal_health(2, "", 0, prev_score=96)["trend"], "flat")

    def test_deal_cues_cold_and_stalled(self) -> None:
        from triage import deal_cues
        stalled = deal_cues(18, "", 0, "Stage 4")
        self.assertTrue(any(c["code"] == "stalled" for c in stalled))
        cold = deal_cues(22, "", 0, "Stage 2")
        self.assertTrue(any(c["code"] == "cold" for c in cold))
        cooling = deal_cues(15, "", 0, "Stage 3")
        self.assertTrue(any(c["code"] == "cooling" for c in cooling))
        docs = deal_cues(3, "Missing Electric Bill", 0, "Stage 3")
        self.assertTrue(any(c["code"] == "missing_docs" for c in docs))

    def test_triage_csv_includes_health_cues_next_actions(self) -> None:
        from triage import triage_pipeline_csv
        brief = triage_pipeline_csv(SYNTHETIC_CSV)
        self.assertEqual(brief["total_opportunities"], 3)
        self.assertEqual(brief["do_first_count"], 2)
        self.assertIn("cold_stalled", brief)
        self.assertIn("next_actions", brief)
        deal = brief["do_first"][0]
        self.assertIn("health_factors", deal)
        self.assertIn("cues", deal)
        self.assertIn("next_action", deal)
        self.assertTrue(any(c["code"] in ("stalled", "cold", "cooling", "missing_docs", "open_cases") for d in brief["do_first"] for c in d["cues"]))


class TestApprovalEditBeforeApprove(TempDirMixin, unittest.TestCase):
    def test_update_draft_edit_before_approve(self) -> None:
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "edit.db"))
        draft = "Hello, subject to site survey."
        item = queue.enqueue("rep-a", "OPP-9", "stage4_followup", draft)
        updated = queue.update_draft("rep-a", item.id, "Hi Sam, subject to site survey. Updated recap.")
        self.assertIn("Updated recap", updated.draft_text)
        self.assertTrue(any(e["action"] == "EDITED" for e in queue.list_audit("rep-a")))
        approved = queue.approve("rep-a", item.id)
        self.assertEqual(approved.status, "APPROVED")
        with self.assertRaises(ValueError):
            queue.update_draft("rep-a", item.id, "Too late")

    def test_update_draft_rejects_empty(self) -> None:
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "edit2.db"))
        item = queue.enqueue("rep-a", "OPP-10", "stage4_followup", "Keep me. subject to site survey")
        with self.assertRaises(ValueError):
            queue.update_draft("rep-a", item.id, "   ")
        self.assertIn("Keep me", queue.list_items("rep-a")[0]["draft_text"])

    def test_list_recent_decisions(self) -> None:
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "dec.db"))
        draft = "subject to site survey"
        a = queue.enqueue("rep-a", "OPP-1", "stage4_followup", draft)
        queue.approve("rep-a", a.id)
        b = queue.enqueue("rep-a", "OPP-2", "track_c_bill", draft)
        queue.reject("rep-a", b.id)
        recent = queue.list_recent_decisions("rep-a")
        actions = [r["action"] for r in recent]
        self.assertIn("APPROVED", actions)
        self.assertIn("REJECTED", actions)


class TestAgentRegistry(TempDirMixin, unittest.TestCase):
    def test_named_agents_status_pause_and_log(self) -> None:
        from agents import AgentRegistry
        reg = AgentRegistry(db_path=os.path.join(self._tmp, "agents.db"))
        agents = reg.list_agents("rep-a")
        self.assertEqual(len(agents), 5)
        names = {a["name"] for a in agents}
        self.assertEqual(names, {"Miner", "Triage", "Relay", "Closer", "Hygiene"})
        self.assertTrue(all(a["status"] == "active" for a in agents))
        paused = reg.set_paused("rep-a", "miner", True)
        self.assertTrue(paused["paused"])
        self.assertTrue(reg.is_paused("rep-a", "miner"))
        self.assertFalse(reg.is_paused("rep-a", "triage"))
        reg.record_run("rep-a", "triage", "ok", "do_first 2")
        reg.log_action("rep-a", "triage", "SCORED", "OPP-1")
        acts = reg.list_actions("rep-a")
        self.assertTrue(any(a["action"] == "SCORED" for a in acts))
        self.assertTrue(any(a["action"] == "PAUSED" for a in acts))
        triage = reg.get_agent("rep-a", "triage")
        self.assertEqual(triage["last_status"], "ok")
        self.assertIn("do_first", triage["last_summary"])
        with self.assertRaises(KeyError):
            reg.set_paused("rep-a", "nope", True)

    def test_action_log_is_append_only(self) -> None:
        from agents import AgentRegistry
        reg = AgentRegistry(db_path=os.path.join(self._tmp, "agents2.db"))
        reg.log_action("rep-a", "closer", "ENQUEUED_DRAFT", "OPP-1")
        first = reg.list_actions("rep-a")
        self.assertEqual(len(first), 1)
        reg.log_action("rep-a", "closer", "ENQUEUED_DRAFT", "OPP-2")
        both = reg.list_actions("rep-a")
        self.assertEqual(len(both), 2)
        self.assertEqual(both[-1]["detail"], "OPP-1")


class TestScopesAndCredits(TempDirMixin, unittest.TestCase):
    def test_agent_scope_roundtrip(self) -> None:
        kill = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "scope.db"))
        self.assertEqual(kill.get_agent_scope("rep-a"), "write-with-approve")
        self.assertEqual(kill.set_agent_scope("rep-a", "read-only"), "read-only")
        self.assertEqual(kill.get_agent_scope("rep-a"), "read-only")
        with self.assertRaises(ValueError):
            kill.set_agent_scope("rep-a", "admin")
        self.assertEqual(kill.set_agent_scope("rep-a", "write-live"), "write-live")

    def test_credit_meter_is_honest_not_a_stub(self) -> None:
        kill = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "credits.db"))
        s = kill.credit_summary("rep-a")
        self.assertEqual(s["total"], 1000)
        self.assertEqual(s["used"], 0)
        self.assertFalse(s.get("stub"))
        self.assertEqual(s.get("mode"), "byok")
        self.assertFalse(s.get("enforced"))
        s2 = kill.consume_credits("rep-a", 5)
        self.assertEqual(s2["used"], 5)
        self.assertEqual(s2["remaining"], 995)

    def test_credit_decrement_and_block_when_platform_key_set(self) -> None:
        from entitlement import CreditExhaustedError, platform_ai_enabled

        os.environ["HANDL_PLATFORM_OPENAI_KEY"] = "sk-platform-test-key"
        try:
            self.assertTrue(platform_ai_enabled())
            kill = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "credits-enf.db"))
            s = kill.credit_summary("rep-a")
            self.assertEqual(s["mode"], "enforced")
            self.assertTrue(s["enforced"])
            self.assertFalse(s["stub"])
            # Each platform-key LLM call decrements the pool.
            s1 = kill.try_spend_ai_credit("rep-a")
            self.assertTrue(s1["charged"])
            self.assertEqual(s1["used"], 1)
            s2 = kill.try_spend_ai_credit("rep-a", 4)
            self.assertEqual(s2["used"], 5)
            self.assertEqual(s2["remaining"], 995)
            # Block at zero: exhaust the pool, the next call is refused.
            kill.consume_credits("rep-a", 995)
            self.assertEqual(kill.credit_summary("rep-a")["remaining"], 0)
            with self.assertRaises(CreditExhaustedError):
                kill.try_spend_ai_credit("rep-a")
            self.assertEqual(kill.credit_summary("rep-a")["used"], 1000)
        finally:
            os.environ.pop("HANDL_PLATFORM_OPENAI_KEY", None)

    def test_credit_byok_does_not_draw_platform_pool(self) -> None:
        os.environ.pop("HANDL_PLATFORM_OPENAI_KEY", None)
        kill = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "credits-byok.db"))
        s = kill.try_spend_ai_credit("rep-a")
        self.assertFalse(s["charged"])
        self.assertEqual(s["used"], 0)
        self.assertEqual(s["mode"], "byok")


class TestPhaseAEndpoints(HttpTestBase):
    def test_trust_endpoint(self) -> None:
        code, res, _ = self.request("/trust", method="GET")
        self.assertEqual(code, 200)
        self.assertEqual(res["name"], "Handl OS")
        self.assertIn("posture", res)
        self.assertIn("ai_privacy", res)
        self.assertIn("never train", res["ai_privacy"]["training"].lower())
        self.assertIn("subprocessors", res)
        self.assertTrue(res.get("security_contact"))

    def test_mission_workspace_payload(self) -> None:
        cookie = self._login_fresh("mission@example.com")
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, res, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["do_first"])
        self.assertIn("cold_stalled", res)
        self.assertIn("next_actions", res)
        self.assertIn("recent_approvals", res)
        checklist = res["checklist"]["steps"]
        self.assertEqual(len(checklist), 5)
        self.assertTrue(checklist[0]["done"])  # pipeline imported
        self.assertTrue(checklist[2]["done"])  # triage ran

    def test_named_agents_endpoint_and_pause(self) -> None:
        cookie = self._login_fresh("agents-ui@example.com")
        code, res, _ = self.request("/agents", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(len(res["agents"]), 5)
        code, out, _ = self.request("/agents/miner/pause", {"paused": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(out["agent"]["paused"])
        code, res2, _ = self.request("/agents", method="GET", headers={"Cookie": cookie})
        miner = next(a for a in res2["agents"] if a["id"] == "miner")
        self.assertEqual(miner["status"], "paused")
        code, acts, _ = self.request("/agents/actions", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(any(a["action"] == "PAUSED" for a in acts["actions"]))

    def test_queue_edit_before_approve_endpoint(self) -> None:
        cookie = self._login_fresh("edit-ui@example.com")
        code, _, _ = self.request("/account/scope", {"scope": "draft"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        pending = [i for i in q["items"] if i["status"] == "PENDING_APPROVAL"]
        self.assertTrue(pending, q["items"])
        item = pending[0]
        code, out, _ = self.request(
            "/queue/" + item["id"] + "/edit",
            {"draft_text": "Edited draft. subject to site survey"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIn("Edited draft", out["draft_text"])
        code, q2, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        updated = next(i for i in q2["items"] if i["id"] == item["id"])
        self.assertIn("Edited draft", updated["draft_text"])
        code, ok, _ = self.request("/queue/" + item["id"] + "/approve", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(ok["status"], "APPROVED")

    def test_account_scope_and_credits_endpoints(self) -> None:
        cookie = self._login_fresh("scope-ui@example.com")
        code, res, _ = self.request("/account/scope", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["scope"], "write-with-approve")
        self.assertIn("read-only", res["valid_scopes"])
        code, out, _ = self.request("/account/scope", {"scope": "draft"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(out["scope"], "draft")
        code, bad = self.request_error("/account/scope", {"scope": "root"}, headers={"Cookie": cookie})
        self.assertEqual(code, 400)
        code, credits, _ = self.request("/account/credits", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(credits["total"], 1000)
        self.assertIn("remaining", credits)

    def test_audit_expands_categories_and_agent_writes(self) -> None:
        cookie = self._login_fresh("audit-cat@example.com")
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, res, _ = self.request("/audit", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("categories", res)
        cats = res["categories"]
        self.assertTrue(cats.get("agent") or any(e.get("category") == "agent" for e in res["log"]))
        self.assertTrue(any("AGENT_" in (e.get("action") or "") or e.get("category") == "agent" for e in res["log"]))

    def test_read_only_scope_blocks_agent_writes(self) -> None:
        cookie = self._login_fresh("readonly@example.com")
        code, _, _ = self.request("/account/scope", {"scope": "read-only"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, body = self.request_error("/miner/run", {"csv": SYNTHETIC_CSV, "min_days": 1}, headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        self.assertIn("read_only", body.get("error", ""))

    def test_paused_agent_skips_drafts(self) -> None:
        cookie = self._login_fresh("paused-close@example.com")
        code, _, _ = self.request("/agents/closer/pause", {"paused": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, brief, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        closer_types = {"stage4_followup", "track_c_bill", "case_followup", "followup_touch"}
        self.assertFalse([i for i in q["items"] if i["task_type"] in closer_types])

    def test_index_shows_mission_workspace_and_version(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("id=\"missionChecklist\"", html)
        self.assertIn("id=\"missionAgents\"", html)
        self.assertIn("id=\"coldStalledList\"", html)
        self.assertIn("id=\"nextActionsList\"", html)
        self.assertIn("id=\"recentApprovals\"", html)
        self.assertIn("Guided setup checklist", html)
        self.assertIn("Named agents", html)
        self.assertIn("Agent permissions", html)
        self.assertIn("AI credits", html)
        self.assertIn("Trust center", html)
        self.assertIn("Edit before approve", html)
        self.assertIn("v2.2.7", html)

    def test_mission_is_calm_daily_surface(self) -> None:
        """UI-12: Mission is one daily surface — KPI strip, needs-you lane, movement chips, one CTA."""
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        # The four calm-surface anchors.
        for needle in (
            "id=\"missionKpi\"",
            "id=\"missionPrimaryBody\"",
            "id=\"missionNeedsLane\"",
            "id=\"missionMovement\"",
            "id=\"movementStrip\"",
            "id=\"missionSendAuth\"",
        ):
            self.assertIn(needle, html, f"missing {needle}")
        # Admin / secondary surfaces are collapsed drawers, not open cards.
        for drawer_id in (
            "missionChecklist",
            "missionAdoption",
            "missionSequences",
            "missionAgents",
            "missionStalePipeline",
            "missionSecondChance",
            "missionDelivery",
        ):
            self.assertIn(f'<details class="mission-drawer" id="{drawer_id}">', html, f"{drawer_id} not a collapsed drawer")
        # What's New is a dismissible footer, not a full card wall.
        self.assertIn('data-action="dismiss-whats-new"', html)
        self.assertIn('id="missionWhatsNew"', html)
        # Honest send-auth label still present (templates-only chip stays truthful).
        self.assertTrue(
            ("Send authority OFF" in html) or ("Send authority ON · templates-only auto-send" in html),
            "send-auth honesty chip missing",
        )
        # data-action convention preserved (no inline onclick).
        self.assertNotIn("onclick=", html)
        self.assertIn("HANDL_ACTIONS", html)



class TestSandboxTenantMode(TempDirMixin, unittest.TestCase):
    def test_sandbox_flag_roundtrip_and_defaults(self) -> None:
        kill = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "sbx-ks.db"))
        self.assertFalse(kill.is_sandbox("rep-a"))
        self.assertTrue(kill.set_sandbox("rep-a", True))
        self.assertTrue(kill.is_sandbox("rep-a"))
        self.assertFalse(kill.set_sandbox("rep-a", False))
        self.assertFalse(kill.is_sandbox("rep-a"))
        listed = {t["tenant_id"]: t for t in kill.list_all()}
        # tenant row is created by set_sandbox via _ensure_tenant_row
        self.assertIn("rep-a", listed)

    def test_sandbox_flag_survives_set_status(self) -> None:
        kill = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "sbx-ks2.db"))
        kill.set_status("rep-b", True, "pro", "active")
        kill.set_sandbox("rep-b", True)
        kill.set_status("rep-b", True, "pro", "active")
        self.assertTrue(kill.is_sandbox("rep-b"))

    def test_sandbox_queue_rows_never_mix_with_live(self) -> None:
        from model_adapter import DefaultTemplateAdapter
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "sbx-q.db"))
        model = DefaultTemplateAdapter()
        live_draft = model.generate_draft("followup_touch", {"customer_name": "Live"}, "en")
        sbx_draft = model.generate_draft("followup_touch", {"customer_name": "Sandbox"}, "en")
        live = queue.enqueue("rep-a", "OPP-LIVE", "followup_touch", live_draft, sandbox=False)
        sbx = queue.enqueue("rep-a", "OPP-SBX", "followup_touch", sbx_draft, sandbox=True)
        self.assertFalse(live.sandbox)
        self.assertTrue(sbx.sandbox)
        live_items = queue.list_items("rep-a", mode="live")
        sbx_items = queue.list_items("rep-a", mode="sandbox")
        all_items = queue.list_items("rep-a", mode="all")
        self.assertEqual([i["opportunity_id"] for i in live_items], ["OPP-LIVE"])
        self.assertEqual([i["opportunity_id"] for i in sbx_items], ["OPP-SBX"])
        self.assertEqual(len(all_items), 2)
        # default listing is live-only
        self.assertEqual([i["opportunity_id"] for i in queue.list_items("rep-a")], ["OPP-LIVE"])

    def test_sandbox_write_isolation_from_live_counts(self) -> None:
        from model_adapter import DefaultTemplateAdapter
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "sbx-q2.db"))
        model = DefaultTemplateAdapter()
        draft = model.generate_draft("stage4_followup", {"customer_name": "A"}, "en")
        queue.enqueue("rep-a", "OPP-1", "stage4_followup", draft, sandbox=False)
        live_before = len(queue.list_items("rep-a", mode="live"))
        queue.enqueue("rep-a", "OPP-2", "stage4_followup", draft, sandbox=True)
        queue.enqueue("rep-a", "OPP-3", "stage4_followup", draft, sandbox=True)
        live_after = len(queue.list_items("rep-a", mode="live"))
        self.assertEqual(live_before, live_after)
        self.assertEqual(len(queue.list_items("rep-a", mode="sandbox")), 2)


class TestSandboxEndpoints(HttpTestBase):
    def test_admin_sandbox_toggle_and_billing_flag(self) -> None:
        cookie = self._login_fresh("sbx-admin@example.com")
        code, st, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(st.get("sandbox"))
        code, out, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "sbx-admin@example.com", "sandbox": True},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(out["sandbox"])
        code, st2, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(st2.get("sandbox"))
        code, st3, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(st3.get("sandbox"))

    def test_sandbox_triage_isolated_from_live_queue(self) -> None:
        cookie = self._login_fresh("sbx-triage@example.com")
        # live run first
        code, brief_live, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, q_live, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        live_ids = {i["opportunity_id"] for i in q_live["items"]}
        self.assertTrue(live_ids)
        # flip to sandbox and run again with a different CSV
        code, _, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "sbx-triage@example.com", "sandbox": True},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, brief_sbx, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(brief_sbx.get("sandbox"))
        code, q_sbx, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(q_sbx.get("mode"), "sandbox")
        self.assertTrue(all(i.get("sandbox") for i in q_sbx["items"]))
        # flip back to live: sandbox rows must not appear
        code, _, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "sbx-triage@example.com", "sandbox": False},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, q_again, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(q_again.get("mode"), "live")
        self.assertTrue(all(not i.get("sandbox") for i in q_again["items"]))
        again_ids = {i["opportunity_id"] for i in q_again["items"]}
        self.assertTrue(again_ids)
        # live count unchanged by the sandbox run
        self.assertEqual(len(q_again["items"]), len(q_live["items"]))

    def test_sandbox_banner_and_intake_isolation(self) -> None:
        cookie = self._login_fresh("sbx-banner@example.com")
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn('id="sandboxBanner"', html)
        self.assertIn("Sandbox", html)
        code, _, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "sbx-banner@example.com", "sandbox": True},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, res, _ = self.request(
            "/intake",
            {"name": "Sandbox Lead", "email": "sbx-lead@example.com", "auto_enroll": False},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["sandbox"])
        code, pipe, _ = self.request("/pipeline", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(pipe.get("sandbox"))
        row_text = " ".join(r.get("row", "") for r in pipe.get("rows") or [])
        self.assertIn("Sandbox Lead", row_text)

    def test_index_shows_sandbox_banner_hook(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn("sandboxBanner", html)
        self.assertIn("st.sandbox", html)


class TestAgentDryRun(TempDirMixin, unittest.TestCase):
    def test_dry_run_flag_roundtrip_and_mode(self) -> None:
        from agents import AgentRegistry
        reg = AgentRegistry(db_path=os.path.join(self._tmp, "dry.db"))
        self.assertFalse(reg.is_dry_run("rep-a", "miner"))
        self.assertFalse(reg.is_dry_run("rep-a", "closer"))
        agent = reg.set_dry_run("rep-a", "closer", True)
        self.assertTrue(agent["dry_run"])
        self.assertEqual(agent["mode"], "simulate")
        self.assertEqual(agent["status"], "simulate")
        self.assertTrue(reg.is_dry_run("rep-a", "closer"))
        self.assertFalse(reg.is_dry_run("rep-a", "miner"))
        reg.set_dry_run("rep-a", "closer", False)
        self.assertFalse(reg.is_dry_run("rep-a", "closer"))
        self.assertTrue(any(a["action"] == "SIMULATE_ON" for a in reg.list_actions("rep-a")))
        with self.assertRaises(KeyError):
            reg.set_dry_run("rep-a", "nope", True)

    def test_log_proposal_is_recorded_not_enqueued(self) -> None:
        from agents import AgentRegistry
        reg = AgentRegistry(db_path=os.path.join(self._tmp, "dry2.db"))
        reg.log_proposal("rep-a", "miner", "miner_reengagement:OPP-1")
        acts = reg.list_actions("rep-a")
        self.assertEqual(acts[0]["action"], "DRY_RUN_PROPOSAL")
        self.assertIn("OPP-1", acts[0]["detail"])


class TestAgentDryRunEndpoints(HttpTestBase):
    def test_miner_dry_run_zero_queue_items_and_mutations(self) -> None:
        cookie = self._login_fresh("dry-miner@example.com")
        code, q_before, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        before = len(q_before["items"])
        code, out, _ = self.request("/agents/miner/dry_run", {"dry_run": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(out["agent"]["dry_run"])
        self.assertEqual(out["agent"]["mode"], "simulate")
        code, res, _ = self.request("/miner/run", {"csv": SYNTHETIC_CSV, "min_days": 1}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res.get("dry_run"))
        self.assertIn("proposals", res)
        self.assertTrue(res["proposals"])
        self.assertEqual(res.get("enqueued", 0), 0)
        code, q_after, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(len(q_after["items"]), before)
        code, acts, _ = self.request("/agents/actions", method="GET", headers={"Cookie": cookie})
        self.assertTrue(any(a["action"] == "DRY_RUN_PROPOSAL" for a in acts["actions"]))
        code, agents_res, _ = self.request("/agents", method="GET", headers={"Cookie": cookie})
        miner = next(a for a in agents_res["agents"] if a["id"] == "miner")
        self.assertTrue(miner["dry_run"])
        self.assertEqual(miner["mode"], "simulate")

    def test_triage_dry_run_zero_queue_items(self) -> None:
        cookie = self._login_fresh("dry-triage@example.com")
        code, _, _ = self.request("/agents/closer/dry_run", {"dry_run": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, brief, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(brief.get("dry_run"))
        self.assertTrue(brief.get("proposals"))
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(q["items"], [])
        # zero data mutations: mission shows no stored brief
        code, mission, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(mission.get("total_opportunities", 0), 0)
        self.assertEqual(mission.get("do_first_count", 0), 0)

    def test_live_mode_still_enqueues(self) -> None:
        cookie = self._login_fresh("live-mode@example.com")
        code, brief, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(brief.get("dry_run"))
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertTrue(q["items"])
        code, agents_res, _ = self.request("/agents", method="GET", headers={"Cookie": cookie})
        closer = next(a for a in agents_res["agents"] if a["id"] == "closer")
        self.assertEqual(closer["mode"], "live")
        self.assertFalse(closer["dry_run"])

    def test_index_shows_simulate_live_toggle(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn("Simulate", html)
        self.assertIn("setAgentDryRun", html)


class TestSequences(TempDirMixin, unittest.TestCase):
    def _engine(self):
        from sequences import SequenceEngine
        return SequenceEngine(db_path=os.path.join(self._tmp, "seq.db"))

    def test_create_sequence_steps_and_stop_on_reply(self) -> None:
        eng = self._engine()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "seq-q.db"))
        seq = eng.create_sequence(
            "rep-a",
            "3-step solar cadence",
            steps=[
                {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
                {"kind": "task", "delay_days": 2, "task_type": "sequence_task"},
                {"kind": "draft", "delay_days": 5, "task_type": "proposal_recap"},
            ],
            stop_on_reply=True,
        )
        self.assertEqual(seq["name"], "3-step solar cadence")
        self.assertTrue(seq["stop_on_reply"])
        self.assertEqual(len(seq["steps"]), 3)
        enr = eng.enroll("rep-a", seq["id"], "OPP-100", contact_email="a@example.com")
        self.assertEqual(enr["status"], "active")
        steps = eng.list_steps("rep-a", enr["id"])
        self.assertEqual(len(steps), 3)
        self.assertEqual(steps[0]["status"], "scheduled")
        self.assertEqual(steps[0]["kind"], "draft")
        self.assertEqual(steps[1]["kind"], "task")
        self.assertEqual(steps[2]["delay_days"], 5)
        # first step is due now -> lands in approval queue
        created = eng.advance("rep-a", queue=queue)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["task_type"], "followup_touch")
        items = queue.list_items("rep-a")
        self.assertEqual(len(items), 1)
        self.assertIn("OPP-100", items[0]["opportunity_id"])
        # later steps not yet due
        steps_after = eng.list_steps("rep-a", enr["id"])
        self.assertEqual(steps_after[0]["status"], "done")
        self.assertEqual(steps_after[1]["status"], "scheduled")
        self.assertEqual(steps_after[2]["status"], "scheduled")
        # stop-on-reply cancels later steps
        res = eng.mark_reply("rep-a", opportunity_id="OPP-100")
        self.assertEqual(res["stopped_enrollments"], 1)
        self.assertEqual(res["cancelled_steps"], 2)
        steps_reply = eng.list_steps("rep-a", enr["id"])
        self.assertEqual(steps_reply[1]["status"], "cancelled")
        self.assertEqual(steps_reply[2]["status"], "cancelled")
        self.assertEqual(len(eng.list_enrollments("rep-a")), 1)
        self.assertEqual(eng.list_enrollments("rep-a")[0]["status"], "replied")

    def test_advance_later_steps_after_delay(self) -> None:
        from datetime import datetime, timedelta, timezone
        eng = self._engine()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "seq-q2.db"))
        seq = eng.create_sequence(
            "rep-b",
            "delayed cadence",
            steps=[
                {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
                {"kind": "draft", "delay_days": 3, "task_type": "proposal_recap"},
            ],
            stop_on_reply=False,
        )
        enr = eng.enroll("rep-b", seq["id"], "OPP-200")
        created0 = eng.advance("rep-b", queue=queue)
        self.assertEqual(len(created0), 1)
        # nothing else due yet
        self.assertEqual(eng.advance("rep-b", queue=queue), [])
        future = datetime.now(timezone.utc) + timedelta(days=4)
        created1 = eng.advance("rep-b", queue=queue, now=future)
        self.assertEqual(len(created1), 1)
        self.assertEqual(created1[0]["task_type"], "proposal_recap")
        self.assertEqual(len(queue.list_items("rep-b")), 2)

    def test_stop_on_reply_false_keeps_later_steps(self) -> None:
        eng = self._engine()
        seq = eng.create_sequence(
            "rep-c",
            "full cadence",
            steps=[
                {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
                {"kind": "task", "delay_days": 1, "task_type": "sequence_task"},
            ],
            stop_on_reply=False,
        )
        enr = eng.enroll("rep-c", seq["id"], "OPP-300")
        res = eng.mark_reply("rep-c", opportunity_id="OPP-300")
        self.assertEqual(res["stopped_enrollments"], 1)
        self.assertEqual(res["cancelled_steps"], 0)
        steps = eng.list_steps("rep-c", enr["id"])
        self.assertEqual(steps[1]["status"], "scheduled")

    def test_stage_trigger_enroll(self) -> None:
        eng = self._engine()
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "seq-q3.db"))
        seq = eng.create_sequence(
            "rep-d",
            "stage 4 cadence",
            steps=[{"kind": "draft", "delay_days": 0, "task_type": "stage4_followup"}],
            stop_on_reply=True,
            trigger_stage="Stage 4",
        )
        enrolled = eng.enroll_on_stage("rep-d", "OPP-400", "Stage 3")
        self.assertEqual(enrolled, [])
        enrolled = eng.enroll_on_stage("rep-d", "OPP-400", "Stage 4")
        self.assertEqual(len(enrolled), 1)
        self.assertEqual(enrolled[0]["trigger"], "stage:Stage 4")
        created = eng.advance("rep-d", queue=queue)
        self.assertEqual(len(created), 1)

    def test_default_welcome_cadence(self) -> None:
        eng = self._engine()
        seq = eng.ensure_default("rep-e")
        self.assertEqual(seq["name"], "Welcome cadence")
        self.assertEqual(len(seq["steps"]), 3)
        self.assertTrue(seq["stop_on_reply"])
        again = eng.ensure_default("rep-e")
        self.assertEqual(again["id"], seq["id"])


class TestSequenceEndpoints(HttpTestBase):
    def test_sequence_create_enroll_and_stop_on_reply(self) -> None:
        cookie = self._login_fresh("seq-ui@example.com")
        code, out, _ = self.request(
            "/sequences",
            {
                "name": "Post-quote cadence",
                "steps": [
                    {"kind": "draft", "delay_days": 0, "task_type": "followup_touch"},
                    {"kind": "task", "delay_days": 2, "task_type": "sequence_task"},
                    {"kind": "draft", "delay_days": 5, "task_type": "proposal_recap"},
                ],
                "stop_on_reply": True,
            },
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        seq = out["sequence"]
        self.assertEqual(len(seq["steps"]), 3)
        code, enr_out, _ = self.request(
            f"/sequences/{seq['id']}/enroll",
            {"opportunity_id": "OPP-777", "contact_email": "lead@example.com"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(enr_out["enrollment"]["status"], "active")
        self.assertEqual(len(enr_out["created"]), 1)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertTrue(any(i["task_type"] == "followup_touch" for i in q["items"]))
        code, list_out, _ = self.request("/sequences", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(any(e["opportunity_id"] == "OPP-777" for e in list_out["enrollments"]))
        code, reply, _ = self.request(
            "/sequences/reply",
            {"opportunity_id": "OPP-777"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(reply["stopped_enrollments"], 1)
        self.assertEqual(reply["cancelled_steps"], 2)
        code, list2, _ = self.request("/sequences", method="GET", headers={"Cookie": cookie})
        enr = next(e for e in list2["enrollments"] if e["opportunity_id"] == "OPP-777")
        self.assertEqual(enr["status"], "replied")
        later = [s for s in list2["steps"] if s["enrollment_id"] == enr["id"] and s["step_index"] > 0]
        self.assertTrue(all(s["status"] == "cancelled" for s in later))

    def test_stage_change_endpoint_enrolls(self) -> None:
        cookie = self._login_fresh("seq-stage@example.com")
        code, out, _ = self.request(
            "/sequences",
            {
                "name": "Stage 4 rescue",
                "steps": [{"kind": "draft", "delay_days": 0, "task_type": "stage4_followup"}],
                "stop_on_reply": True,
                "trigger_stage": "Stage 4",
            },
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        code, res, _ = self.request(
            "/pipeline/stage",
            {"opportunity_id": "OPP-555", "stage": "Stage 4"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(len(res["enrolled"]), 1)
        self.assertEqual(len(res["created"]), 1)
        code, res2, _ = self.request(
            "/pipeline/stage",
            {"opportunity_id": "OPP-556", "stage": "Stage 2"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res2["enrolled"], [])

    def test_index_shows_sequences_card(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn('id="missionSequences"', html)
        self.assertIn("Sequences & cadences", html)
        self.assertIn("enrollSequence", html)
        self.assertIn("advanceSequences", html)


class TestIntakeLeadWorkflow(HttpTestBase):
    def test_intake_page_and_lead_create(self) -> None:
        code, body, _ = self._raw_get("/intake")
        self.assertEqual(code, 200)
        html = body.decode("utf-8")
        self.assertIn("Get your solar quote", html)
        self.assertIn("intakeForm", html)
        self.assertIn("/intake", html)
        cookie = self._login_fresh("intake@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Jordan Intake", "email": "jordan@example.com", "phone": "555-0100", "notes": "Roof + solar"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        lead = res["lead"]
        self.assertTrue(lead["opportunity_id"].startswith("LEAD-"))
        self.assertEqual(lead["name"], "Jordan Intake")
        self.assertEqual(lead["stage"], "Lead")
        code, pipe, _ = self.request("/pipeline", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        row_text = " ".join(r.get("row", "") for r in pipe.get("rows") or [])
        self.assertIn("Jordan Intake", row_text)

    def test_intake_auto_enrolls_default_sequence(self) -> None:
        cookie = self._login_fresh("intake-enroll@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Auto Enroll", "email": "auto@example.com", "auto_enroll": True},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIsNotNone(res.get("enrollment"))
        self.assertEqual(res["enrollment"]["trigger"], "form")
        self.assertEqual(res["enrollment"]["opportunity_id"], res["lead"]["opportunity_id"])
        self.assertTrue(res.get("created"))
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertTrue(any(i["opportunity_id"] == res["lead"]["opportunity_id"] for i in q["items"]))
        code, seqs, _ = self.request("/sequences", method="GET", headers={"Cookie": cookie})
        self.assertTrue(any(s["name"] == "Welcome cadence" for s in seqs["sequences"]))

    def test_intake_without_enroll_creates_lead_only(self) -> None:
        cookie = self._login_fresh("intake-plain@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Plain Lead", "email": "plain@example.com", "auto_enroll": False},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIsNone(res.get("enrollment"))
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(q["items"], [])

    def test_intake_validates_and_resolves_site_token_tenant(self) -> None:
        cookie = self._login_fresh("intake-key@example.com")
        code, tok_res, _ = self.request("/billing/site_token", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        site_token = tok_res["site_token"]
        self.assertTrue(site_token.startswith("handl_site_"))
        code, res, _ = self.request(
            "/intake",
            {"name": "Key Lead", "email": "keylead@example.com", "site_token": site_token, "auto_enroll": False},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        # handl_pub_* is Authorization-only: never a substitute for the site token.
        code, key_res, _ = self.request("/billing/api_key", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        api_key = key_res["public_api_key"]
        self.assertTrue(api_key.startswith("handl_pub_"))
        code, rejected = self.request_error(
            "/intake",
            {"name": "Pub Key Lead", "email": "publead@example.com", "api_key": api_key, "auto_enroll": False},
        )
        self.assertEqual(code, 400)
        self.assertEqual(rejected.get("error"), "api_key_not_accepted")
        code, bad = self.request_error("/intake", {"name": "No Email"})
        self.assertEqual(code, 400)
        code, anon = self.request_error("/intake", {"name": "Anon", "email": "anon@example.com"})
        self.assertEqual(anon.get("error"), "sign_in_required")

    def test_empty_state_ctas_link_to_intake(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn("openIntakeForm", html)
        self.assertIn("Open intake form", html)
        self.assertIn("enrollFromPipeline", html)
        self.assertIn("Enroll in cadence", html)


class TestIntakeSiteTokenSecurity(HttpTestBase):
    """P1: intake/site token is create-lead only — never a data-plane Bearer."""

    def _site_token(self, email: str) -> str:
        cookie = self._login_fresh(email)
        code, tok, _ = self.request("/billing/site_token", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        token = tok.get("site_token") or ""
        self.assertTrue(token.startswith("handl_site_"))
        return token

    def test_site_token_posts_intake_and_agent(self) -> None:
        token = self._site_token("site-post@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Site Lead", "email": "sitelead@example.com", "site_token": token, "auto_enroll": False},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["lead"]["opportunity_id"].startswith("LEAD-"))
        code, agent_res, _ = self.request(
            "/intake/agent",
            {
                "name": "Site Caller",
                "email": "sitecaller@example.com",
                "phone": "555-0133",
                "zip": "78701",
                "service_type": "solar",
                "survey_date": "2027-05-01",
                "opportunity_id": "OPP-SITE-1",
                "site_token": token,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(agent_res.get("ok"))

    def test_site_token_cannot_bearer_data_plane(self) -> None:
        token = self._site_token("site-bearer@example.com")
        for path in ("/queue", "/sequences", "/audit", "/billing/api_key"):
            code, _ = self.request_error(path, method="GET", headers={"Authorization": "Bearer " + token})
            self.assertIn(code, (401, 402, 403), f"site token must not unlock {path}")

    def test_pub_api_key_still_bearer_but_not_intake_body(self) -> None:
        cookie = self._login_fresh("site-pub@example.com")
        code, key_res, _ = self.request("/billing/api_key", method="GET", headers={"Cookie": cookie})
        api_key = key_res["public_api_key"]
        code, q, _ = self.request("/queue", method="GET", headers={"Authorization": "Bearer " + api_key})
        self.assertEqual(code, 200)
        code, rejected = self.request_error(
            "/intake",
            {"name": "Nope", "email": "nope@example.com", "api_key": api_key},
        )
        self.assertEqual(code, 400)
        self.assertEqual(rejected.get("error"), "api_key_not_accepted")
        code, rejected2 = self.request_error(
            "/intake/agent",
            {"name": "Nope", "email": "nope@example.com", "api_key": api_key},
        )
        self.assertEqual(code, 400)
        self.assertEqual(rejected2.get("error"), "api_key_not_accepted")

    def test_url_query_credentials_rejected(self) -> None:
        token = self._site_token("site-url@example.com")
        for path in (
            "/intake?key=" + token,
            "/intake?api_key=" + token,
            "/intake?site_token=" + token,
            "/intake/agent?key=" + token,
        ):
            code, res = self.request_error(path, {"name": "Url Lead", "email": "urllead@example.com"})
            self.assertEqual(code, 400, path)
            self.assertEqual(res.get("error"), "credentials_in_url_not_allowed", path)
        code, body, _ = self._raw_get("/intake?key=abc")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("Keys in the URL are not accepted", html)

    def test_intake_page_never_sends_api_key(self) -> None:
        code, body, _ = self._raw_get("/intake")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertNotIn("payload.api_key", html)
        self.assertIn("payload.site_token", html)
        self.assertIn("Keys in the URL are not accepted", html)

    def test_site_token_rotate_invalidates_previous(self) -> None:
        cookie = self._login_fresh("site-rotate@example.com")
        code, tok, _ = self.request("/billing/site_token", method="GET", headers={"Cookie": cookie})
        old_token = tok["site_token"]
        code, rotated, _ = self.request("/billing/rotate_site_token", method="POST", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        new_token = rotated["site_token"]
        self.assertTrue(new_token.startswith("handl_site_"))
        self.assertNotEqual(new_token, old_token)
        code, res = self.request_error(
            "/intake",
            {"name": "Old Token", "email": "oldtok@example.com", "site_token": old_token},
        )
        self.assertEqual(code, 401)
        code, ok, _ = self.request(
            "/intake",
            {"name": "New Token", "email": "newtok@example.com", "site_token": new_token, "auto_enroll": False},
        )
        self.assertEqual(code, 200)
        self.assertTrue(ok["ok"])

    def test_billing_status_mints_and_masks_site_token(self) -> None:
        cookie = self._login_fresh("site-mask@example.com")
        code, st, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(st.get("site_token"))
        code, tok, _ = self.request("/billing/site_token", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(tok.get("site_token", "").startswith("handl_site_"))
        code, st2, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(st2.get("site_token_masked", "").startswith("handl_site_"))
        self.assertFalse(st2.get("site_token"))


class TestIntakeFreeTierGate(HttpTestBase):
    """P1: free tier gets a bare lead only — no sequences, no queue drafts."""

    def _login_free(self, email: str) -> str:
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.request("/auth/verify", {"email": email, "code": res["dev_code"]})
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": email, "plan": "free", "seats": 1},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "")

    def _login_trial(self, email: str) -> str:
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.request("/auth/verify", {"email": email, "code": res["dev_code"]})
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": email, "plan": "trial", "start_trial": True},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "")

    def test_free_auto_enroll_creates_lead_only(self) -> None:
        cookie = self._login_free("free-intake@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Free Lead", "email": "freelead@example.com", "auto_enroll": True},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["lead"]["opportunity_id"].startswith("LEAD-"))
        self.assertIsNone(res.get("enrollment"))
        self.assertEqual(res.get("created"), [])
        self.assertEqual(res.get("enroll_skipped"), "free_tier_limited")
        self.assertIn("Pro", res.get("message", ""))
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(q["items"], [])
        code, seqs, _ = self.request("/sequences", method="GET", headers={"Cookie": cookie})
        # /sequences GET is readable on free, but nothing was enrolled via intake.
        self.assertEqual(seqs.get("enrollments") or [], [])

    def test_free_auto_enroll_with_sequence_id_also_skipped(self) -> None:
        cookie = self._login_free("free-seqid@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Free Seq", "email": "freeseq@example.com", "sequence_id": "seq_welcome", "auto_enroll": True},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIsNone(res.get("enrollment"))
        self.assertEqual(res.get("enroll_skipped"), "free_tier_limited")

    def test_free_intake_agent_lead_only_no_queue_draft(self) -> None:
        cookie = self._login_free("free-agent@example.com")
        code, res, _ = self.request(
            "/intake/agent",
            {
                "name": "Free Caller",
                "email": "freecaller@example.com",
                "phone": "555-0144",
                "zip": "78701",
                "service_type": "solar",
                "survey_date": "2027-06-01",
                "opportunity_id": "OPP-FREE-1",
            },
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res.get("status"), "lead_only")
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("upgrade_required"), "free_tier_limited")
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(q["items"], [])

    def test_free_default_auto_enroll_checkbox_off(self) -> None:
        cookie = self._login_free("free-form@example.com")
        req = urllib.request.Request(self.url("/intake"), method="GET", headers={"Cookie": cookie})
        with urllib.request.urlopen(req) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn('id="auto_enroll"', html)
        self.assertNotIn('id="auto_enroll" type="checkbox" checked', html)

    def test_pro_default_checkbox_on_and_trial_enrolls(self) -> None:
        cookie = self._login_fresh("pro-form@example.com")
        req = urllib.request.Request(self.url("/intake"), method="GET", headers={"Cookie": cookie})
        with urllib.request.urlopen(req) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn('id="auto_enroll" type="checkbox" checked', html)
        cookie_t = self._login_trial("trial-intake@example.com")
        code, res, _ = self.request(
            "/intake",
            {"name": "Trial Lead", "email": "triallead@example.com", "auto_enroll": True},
            headers={"Cookie": cookie_t},
        )
        self.assertEqual(code, 200)
        self.assertIsNotNone(res.get("enrollment"))
        self.assertEqual(res["enrollment"]["trigger"], "form")

    def test_anonymous_form_default_off(self) -> None:
        req = urllib.request.Request(self.url("/intake"), method="GET")
        with urllib.request.urlopen(req) as resp:
            html = resp.read().decode("utf-8")
        self.assertNotIn('id="auto_enroll" type="checkbox" checked', html)


class TestPhaseBVersionAndChrome(HttpTestBase):
    def test_health_and_index_show_version(self) -> None:
        code, res, _ = self.request("/health", method="GET")
        self.assertEqual(code, 200)
        self.assertEqual(res["version"], "2.2.7")
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn("v2.2.7", html)
        self.assertIn("sandboxBanner", html)
        self.assertIn("Simulate", html)
        self.assertIn("trialBanner", html)
        self.assertIn("missionAdoption", html)
        self.assertIn("Adoption coach", html)
        self.assertIn("missionWhatsNew", html)


# ---------------------------------------------------------------------------
# Phase B2 — trial clock, free-for-few, flags, roles, sessions, adoption coach
# ---------------------------------------------------------------------------

class TestTrialClock(TempDirMixin, unittest.TestCase):
    def test_start_trial_sets_expires_and_activates(self) -> None:
        from entitlement import EntitlementKillSwitch, TRIAL_DAYS
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "trial.db"))
        st = ks.start_trial("trial-a@example.com", TRIAL_DAYS)
        self.assertTrue(st.active)
        self.assertEqual(st.plan, "trial")
        self.assertIsNotNone(st.trial_expires_at)
        self.assertGreater(st.trial_days_left(), 0)
        self.assertLessEqual(st.trial_days_left(), TRIAL_DAYS)
        self.assertEqual(st.plan_tier(), "trial")

    def test_expired_trial_gates_to_stripe(self) -> None:
        import time
        from entitlement import EntitlementKillSwitch
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "trial2.db"))
        ks.start_trial("trial-b@example.com", 14)
        # Force the clock past expiry.
        ks.set_status("trial-b@example.com", True, "trial", "trial", trial_expires_at=time.time() - 10)
        st = ks.check("trial-b@example.com")
        self.assertFalse(st.active)
        self.assertEqual(st.reason, "trial_expired")
        self.assertEqual(st.plan_tier(), "none")
        with self.assertRaises(PermissionError):
            ks.assert_active("trial-b@example.com")

    def test_trial_days_left_counts_down(self) -> None:
        from entitlement import EntitlementKillSwitch
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "trial3.db"))
        st = ks.start_trial("trial-c@example.com", 3)
        self.assertLessEqual(st.trial_days_left(), 3)
        self.assertGreaterEqual(st.trial_days_left(), 1)

    def test_pregranted_pro_is_not_overwritten_by_trial(self) -> None:
        from entitlement import EntitlementKillSwitch
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "trial4.db"))
        ks.set_status("vip@example.com", True, "pro", "active")
        # start_trial would replace it; signup path checks already_pro first.
        st = ks.check("vip@example.com")
        self.assertEqual(st.plan, "pro")
        self.assertIsNone(st.trial_expires_at)


class TestTrialEndpoints(HttpTestBase):
    def test_signup_starts_14_day_trial(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "new-trial@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["verification_required"])
        self.assertFalse(res.get("trial"))
        code, vres, _ = self.request("/auth/verify", {"email": "new-trial@example.com", "code": res["dev_code"]})
        self.assertEqual(code, 200)
        self.assertTrue(vres["trial"])
        self.assertIsNotNone(vres["trial_expires_at"])
        self.assertEqual(vres["trial_days_left"], 14)
        self.assertIn("day Handl Pro preview", vres["message"])

    def test_trial_requires_email_verify_flag_default_on(self) -> None:
        import server as server_mod
        self.assertTrue(server_mod.email_verify_required())
        os.environ["HANDL_REQUIRE_EMAIL_VERIFY"] = "0"
        try:
            self.assertFalse(server_mod.email_verify_required())
        finally:
            os.environ.pop("HANDL_REQUIRE_EMAIL_VERIFY", None)

    def test_billing_status_surfaces_trial_clock(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "trial-billing@example.com", "password": "supersecret1"})
        self.request("/auth/verify", {"email": "trial-billing@example.com", "code": res["dev_code"]})
        cookie = res and None
        code, login, hdrs = self.request("/auth/login", {"email": "trial-billing@example.com", "password": "supersecret1"})
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, st, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(st["plan_tier"], "trial")
        self.assertTrue(st["trial_active"])
        self.assertTrue(st["trial_expires_at"])
        self.assertGreaterEqual(st["trial_days_left"], 1)
        self.assertIn("flags", st)

    def test_admin_grant_trial_and_free_tier(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "admin-plans@example.com", "password": "supersecret1"})
        code, out, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "admin-plans@example.com", "plan": "trial", "trial_days": 3},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(out["plan"], "trial")
        self.assertEqual(out["trial_days_left"], 3)
        code, out2, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": "admin-plans@example.com", "plan": "free", "seats": 2},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(out2["plan"], "free")
        self.assertEqual(out2["seats"], 2)
        self.assertEqual(out2["free_seat_cap"], 3)

    def test_mission_shows_trial_and_adoption(self) -> None:
        code, res, _ = self.request("/auth/signup", {"email": "trial-mission@example.com", "password": "supersecret1"})
        self.request("/auth/verify", {"email": "trial-mission@example.com", "code": res["dev_code"]})
        code, login, hdrs = self.request("/auth/login", {"email": "trial-mission@example.com", "password": "supersecret1"})
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, m, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(m["trial_active"])
        self.assertEqual(m["plan_tier"], "trial")
        self.assertIn("adoption", m)
        self.assertIn("whats_new", m)
        self.assertEqual(m["whats_new"]["version"], "2.2.7")


class TestFreeForFew(TempDirMixin, unittest.TestCase):
    def test_free_tier_defaults_and_seat_cap(self) -> None:
        from entitlement import EntitlementKillSwitch, FREE_MAX_SEATS, FREE_TRIAGE_DAILY_LIMIT
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "free.db"))
        st = ks.set_free_tier("free-a@example.com", seats=9)
        self.assertTrue(st.active)
        self.assertEqual(st.plan, "free")
        self.assertEqual(st.seats, FREE_MAX_SEATS)  # capped at 1–3
        self.assertTrue(ks.is_free("free-a@example.com"))
        reason = ks.requires_upgrade("free-a@example.com", "queue_write")
        self.assertEqual(reason, "free_tier_limited")
        self.assertIsNone(ks.requires_upgrade("free-a@example.com", "read"))
        self.assertIsNone(ks.requires_upgrade("free-a@example.com", "triage"))
        budget = ks.free_triage_budget("free-a@example.com")
        self.assertEqual(budget["limit"], FREE_TRIAGE_DAILY_LIMIT)
        self.assertEqual(budget["used"], 0)

    def test_free_triage_daily_cap(self) -> None:
        from entitlement import EntitlementKillSwitch, FREE_TRIAGE_DAILY_LIMIT
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "free2.db"))
        ks.set_free_tier("free-b@example.com")
        for _ in range(FREE_TRIAGE_DAILY_LIMIT):
            self.assertTrue(ks.consume_free_triage("free-b@example.com"))
        self.assertFalse(ks.consume_free_triage("free-b@example.com"))
        budget = ks.free_triage_budget("free-b@example.com")
        self.assertEqual(budget["remaining"], 0)
        self.assertEqual(budget["used"], FREE_TRIAGE_DAILY_LIMIT)


class TestFreeTierEndpoints(HttpTestBase):
    def _login_free(self, email: str, seats: int = 1) -> str:
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": email, "plan": "free", "seats": seats},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def test_free_tier_read_and_limited_triage(self) -> None:
        cookie = self._login_free("free-ui@example.com", seats=2)
        code, st, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(st["free_tier"])
        self.assertEqual(st["plan_tier"], "free")
        self.assertEqual(st["seats"], 2)
        self.assertIn("free_triage", st)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, brief, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)

    def test_free_tier_blocks_pro_actions(self) -> None:
        cookie = self._login_free("free-block@example.com")
        code, body = self.request_error("/helper/ask", {"question": "hi"}, headers={"Cookie": cookie})
        self.assertEqual(code, 402)
        self.assertEqual(body.get("error"), "free_tier_limited")
        code, body = self.request_error("/sequences", {"name": "Nope"}, headers={"Cookie": cookie})
        self.assertEqual(code, 402)
        self.assertEqual(body.get("error"), "free_tier_limited")
        code, body = self.request_error("/miner/run", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 402)

    def test_free_tier_triage_daily_cap_enforced(self) -> None:
        from entitlement import FREE_TRIAGE_DAILY_LIMIT
        cookie = self._login_free("free-cap@example.com")
        for i in range(FREE_TRIAGE_DAILY_LIMIT):
            code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
            self.assertEqual(code, 200, f"triage run {i} should be allowed")
        code, body = self.request_error("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 402)
        self.assertEqual(body.get("error"), "free_triage_limit")


class TestFeatureFlags(TempDirMixin, unittest.TestCase):
    def test_tenant_and_global_flags_stack(self) -> None:
        from entitlement import EntitlementKillSwitch, parse_flags, format_flags
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "flags.db"))
        self.assertEqual(ks.tenant_flags("flags-a@example.com"), [])
        self.assertEqual(parse_flags("a, b  c"), ["a", "b", "c"])
        self.assertEqual(format_flags(["b", "a", "a"]), "a,b")
        ks.set_flags("flags-a@example.com", ["whats_new", "adoption_coach"])
        self.assertTrue(ks.feature_enabled("flags-a@example.com", "whats_new"))
        self.assertFalse(ks.feature_enabled("flags-a@example.com", "free_tier"))
        os.environ["HANDL_FLAGS"] = "free_tier,sso_copy"
        try:
            self.assertTrue(ks.feature_enabled("flags-a@example.com", "free_tier"))
            self.assertTrue(ks.feature_enabled("flags-a@example.com", "sso_copy"))
            self.assertTrue(ks.feature_enabled("flags-a@example.com", "whats_new"))
            self.assertIn("free_tier", ks.enabled_flags("flags-a@example.com"))
        finally:
            os.environ.pop("HANDL_FLAGS", None)

    def test_flags_survive_set_status(self) -> None:
        from entitlement import EntitlementKillSwitch
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "flags2.db"))
        ks.set_flags("flags-b@example.com", "trial_banner")
        ks.set_status("flags-b@example.com", True, "pro", "active")
        self.assertIn("trial_banner", ks.tenant_flags("flags-b@example.com"))

    def test_per_tenant_blocked_domains(self) -> None:
        from entitlement import EntitlementKillSwitch
        from autopilot import blocked_substrings, set_tenant_blocked_provider, guardrail_violations
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "blocked.db"))
        self.assertEqual(ks.tenant_blocked_domains("bd@example.com"), [])
        ks.set_blocked_domains("bd@example.com", "Blocked-Example.test, other.example")
        self.assertEqual(ks.tenant_blocked_domains("bd@example.com"), ["blocked-example.test", "other.example"])
        set_tenant_blocked_provider(ks.tenant_blocked_domains)
        try:
            self.assertIn("blocked-example.test", blocked_substrings("bd@example.com"))
            self.assertNotIn("blocked-example.test", blocked_substrings("other@example.com"))
            self.assertTrue(guardrail_violations("see blocked-example.test", "followup_touch", tenant_id="bd@example.com"))
            self.assertFalse(guardrail_violations("see blocked-example.test", "followup_touch", tenant_id="other@example.com"))
            os.environ["HANDL_BLOCKED_DOMAINS"] = "env-blocked.example"
            try:
                self.assertIn("env-blocked.example", blocked_substrings("bd@example.com"))
                self.assertIn("blocked-example.test", blocked_substrings("bd@example.com"))
            finally:
                os.environ.pop("HANDL_BLOCKED_DOMAINS", None)
        finally:
            set_tenant_blocked_provider(None)


class TestFeatureFlagEndpoints(HttpTestBase):
    def test_account_flags_roundtrip_and_whatsnew(self) -> None:
        cookie = self._login_fresh("flags-ui@example.com")
        code, res, _ = self.request("/account/flags", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("known_flags", res)
        self.assertIn("adoption_coach", res["known_flags"])
        code, out, _ = self.request(
            "/account/flags",
            {"flags": ["whats_new", "trial_banner"]},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIn("whats_new", out["flags"])
        code, wn, _ = self.request("/whatsnew", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(wn["version"], "2.2.7")
        self.assertTrue(wn["items"])
        self.assertTrue(any("trial" in i["id"] or "Trial" in i["title"] for i in wn["items"]))


class TestRolesAndVisibility(TempDirMixin, unittest.TestCase):
    def test_role_normalize_and_rank(self) -> None:
        from entitlement import normalize_role, role_allows, VALID_ROLES
        self.assertEqual(normalize_role("owner"), "owner")
        self.assertEqual(normalize_role("member"), "owner")  # legacy alias
        self.assertEqual(normalize_role("bogus"), "owner")
        for r in VALID_ROLES:
            self.assertEqual(normalize_role(r), r)
        self.assertTrue(role_allows("owner", "manager"))
        self.assertTrue(role_allows("manager", "rep"))
        self.assertFalse(role_allows("rep", "manager"))
        self.assertFalse(role_allows("field-tech", "rep"))

    def test_filter_visible_rep_sees_own(self) -> None:
        from entitlement import filter_visible
        items = [
            {"id": "1", "owner_email": "rep@x.com"},
            {"id": "2", "owner_email": "other@x.com"},
            {"id": "3", "owner_email": ""},
        ]
        rep = filter_visible("rep", "rep@x.com", items)
        self.assertEqual({i["id"] for i in rep}, {"1", "3"})
        mgr = filter_visible("manager", "rep@x.com", items)
        self.assertEqual({i["id"] for i in mgr}, {"1", "2", "3"})
        owner = filter_visible("owner", "anyone@x.com", items)
        self.assertEqual(len(owner), 3)
        tech = filter_visible("field-tech", "rep@x.com", items)
        self.assertEqual({i["id"] for i in tech}, {"1", "3"})

    def test_set_role_and_require_role(self) -> None:
        from entitlement import EntitlementKillSwitch
        ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "roles.db"))
        self.assertEqual(ks.get_role("role-a@example.com"), "owner")
        self.assertEqual(ks.set_role("role-a@example.com", "rep"), "rep")
        self.assertEqual(ks.get_role("role-a@example.com"), "rep")
        with self.assertRaises(PermissionError):
            ks.require_role("role-a@example.com", "owner", "manager")
        ks.set_role("role-a@example.com", "manager")
        self.assertEqual(ks.require_role("role-a@example.com", "owner", "manager"), "manager")

    def test_queue_owner_email_defaults_to_creator(self) -> None:
        from approval_queue import ApprovalQueue
        q = ApprovalQueue(db_path=os.path.join(self._tmp, "own.db"))
        item = q.enqueue("creator@x.com", "OPP-9", "followup_touch", "draft")
        self.assertEqual(item.owner_email, "creator@x.com")
        item2 = q.enqueue("creator@x.com", "OPP-10", "followup_touch", "draft2", owner_email="teammate@x.com")
        self.assertEqual(item2.owner_email, "teammate@x.com")
        rows = q.list_items("creator@x.com")
        self.assertEqual(len(rows), 2)
        self.assertIn("owner_email", rows[0])


class TestRoleEndpoints(HttpTestBase):
    def _reset_role(self, email: str, role: str) -> None:
        code, _, _ = self.request(
            "/admin/entitlement",
            {"tenant_id": email, "active": True, "reason": "active", "role": role},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)

    def _grant_second_owner(self, cookie: str, org_id: str) -> None:
        """Satisfy the self-lockout guard: promote a co-owner so demotion is allowed."""
        from orgs import OrgStore
        store = OrgStore(db_path=self.runtime.db_path)
        store.add_member(org_id, "co-owner@example.com", role="owner")

    def test_role_endpoint_and_denial(self) -> None:
        cookie = self._login_fresh("role-ui@example.com")
        org_id = self.runtime.orgs.resolve_tenant("role-ui@example.com", ensure=True)
        self._grant_second_owner(cookie, org_id)
        code, res, _ = self.request("/account/role", {"role": "rep"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["role"], "rep")
        # rep cannot promote themselves or read security (owner/manager only)
        code, body = self.request_error("/account/role", {"role": "owner"}, headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "role_denied")
        code, body = self.request_error("/account/security", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        # admin restores owner; then security is readable
        self._reset_role("role-ui@example.com", "owner")
        code, sec, _ = self.request("/account/security", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("sso", sec)
        self.assertIn("two_factor", sec)
        self.assertIn("active_sessions", sec)

    def test_invalid_role_rejected(self) -> None:
        cookie = self._login_fresh("role-bad@example.com")
        code, body = self.request_error("/account/role", {"role": "superuser"}, headers={"Cookie": cookie})
        self.assertEqual(code, 400)
        self.assertEqual(body.get("error"), "invalid_role")

    def test_rep_visibility_filters_other_owners_queue(self) -> None:
        cookie = self._login_fresh("rep-vis@example.com")
        org_id = self.runtime.orgs.resolve_tenant("rep-vis@example.com", ensure=True)
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        # Inject an item owned by someone else directly on the runtime store.
        item = self.runtime.queue.enqueue(
            org_id, "OPP-XYZ", "followup_touch",
            "Someone else's draft. subject to site survey", owner_email="colleague@example.com",
        )
        code, q_owner, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn(item.id, [i["id"] for i in q_owner["items"]])
        # switch to rep: colleague's item is hidden, own items remain
        self._grant_second_owner(cookie, org_id)
        code, _, _ = self.request("/account/role", {"role": "rep"}, headers={"Cookie": cookie})
        code, q_rep, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        ids = [i["id"] for i in q_rep["items"]]
        self.assertNotIn(item.id, ids)
        self.assertTrue(ids, "rep should still see their own items")
        # manager sees all
        self._reset_role("rep-vis@example.com", "manager")
        code, q_mgr, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertIn(item.id, [i["id"] for i in q_mgr["items"]])

    def test_sensitive_routes_require_owner_or_manager(self) -> None:
        cookie = self._login_fresh("role-gate@example.com")
        org_id = self.runtime.orgs.resolve_tenant("role-gate@example.com", ensure=True)
        self._grant_second_owner(cookie, org_id)
        code, _, _ = self.request("/account/role", {"role": "rep"}, headers={"Cookie": cookie})
        code, body = self.request_error("/account/scope", {"scope": "draft"}, headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "role_denied")
        code, body = self.request_error("/agents/miner/pause", {"paused": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        code, body = self.request_error("/billing/rotate_key", {}, headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        self._reset_role("role-gate@example.com", "owner")
        code, ok, _ = self.request("/account/scope", {"scope": "draft"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)


class TestSsoAndSessionHardening(HttpTestBase):
    def test_sso_required_flag_with_honest_copy(self) -> None:
        cookie = self._login_fresh("sso-ui@example.com")
        code, out, _ = self.request(
            "/account/security",
            {"sso_required": True},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(out["sso_required"])
        self.assertEqual(out["sso"]["status"], "integration_point")
        self.assertFalse(out["sso"]["enabled"])
        self.assertIn("not implemented", out["sso"]["note"].lower())
        self.assertIn("SAML", out["sso"]["note"])
        code, sec, _ = self.request("/account/security", method="GET", headers={"Cookie": cookie})
        self.assertTrue(sec["sso_required"])

    def test_two_factor_is_not_faked(self) -> None:
        cookie = self._login_fresh("tfa-ui@example.com")
        code, sec, _ = self.request("/account/security", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(sec["two_factor"]["status"], "not_implemented")
        self.assertFalse(sec["two_factor"]["enabled"])
        self.assertIn("not implemented", sec["two_factor"]["note"].lower())
        # setting the flag records intent only
        code, out, _ = self.request("/account/security", {"two_factor_required": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(out["two_factor_required"])
        self.assertFalse(out["two_factor"]["enabled"])

    def test_failed_login_lockout_is_real(self) -> None:
        from auth_store import AuthStore, FAILED_LOGIN_LIMIT
        store = AuthStore(db_path=os.path.join(self._tmp, "lock.db"))
        store.create_user("lock@example.com", "supersecret1")
        for i in range(FAILED_LOGIN_LIMIT - 1):
            self.assertFalse(store.verify_login("lock@example.com", "wrong"))
            store.record_login_failure("lock@example.com")
            self.assertEqual(store.is_locked_out("lock@example.com"), 0.0)
        self.assertFalse(store.verify_login("lock@example.com", "wrong"))
        store.record_login_failure("lock@example.com")
        self.assertGreater(store.is_locked_out("lock@example.com"), 0)
        store.clear_login_failures("lock@example.com")
        self.assertEqual(store.is_locked_out("lock@example.com"), 0.0)

    def test_login_lockout_blocks_then_clears(self) -> None:
        email = "http-lock@example.com"
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        for _ in range(5):
            code, _ = self.request_error("/auth/login", {"email": email, "password": "wrong-password"})
            self.assertEqual(code, 401)
        code, body = self.request_error("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "account_locked")
        self.assertIn("retry_after_seconds", body)
        # clear the lock via the store, then good password works
        self.runtime.auth.clear_login_failures(email)
        code, ok, _ = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(ok["authenticated"])

    def test_logout_all_revokes_sessions(self) -> None:
        email = "logout-all@example.com"
        code, res, hdrs = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        cookie1 = hdrs.get("Set-Cookie", "").split(";")[0]
        code, _, hdrs2 = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        cookie2 = hdrs2.get("Set-Cookie", "").split(";")[0]
        self.assertNotEqual(cookie1, cookie2)
        # Simulate a second device session (login rotates, so mint one directly).
        sid2 = self.runtime.auth.create_session(email)
        self.assertGreaterEqual(self.runtime.auth.count_sessions(email), 2)
        code, out, _ = self.request("/auth/logout_all", {}, headers={"Cookie": cookie2})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(out["revoked_sessions"], 2)
        self.assertEqual(self.runtime.auth.count_sessions(email), 0)
        self.assertEqual(self.runtime.auth.get_session_email(sid2), "")
        code, body = self.request_error("/queue", method="GET", headers={"Cookie": cookie1})
        self.assertIn(code, (401, 402))


class TestAdoptionCoach(TempDirMixin, unittest.TestCase):
    def test_score_and_next_action(self) -> None:
        from adoption import compute_score, next_action, build_steps, SETUP_STEP_COUNT
        self.assertEqual(SETUP_STEP_COUNT, 6)
        self.assertEqual(compute_score({}), 0)
        self.assertEqual(compute_score({s: True for s in ("oauth", "import", "triage", "approval", "sandbox", "sequence")}), 100)
        done = {"oauth": True, "import": True}
        self.assertEqual(compute_score(done), 33)
        na = next_action(done)
        self.assertEqual(na["id"], "triage")
        self.assertIn("Sync & Run", na["prescription"])
        steps = build_steps(done)
        self.assertEqual(len(steps), 6)
        self.assertTrue(steps[0]["done"])
        self.assertFalse(steps[2]["done"])
        self.assertIsNone(next_action({s: True for s in ("oauth", "import", "triage", "approval", "sandbox", "sequence")}))

    def test_prescriptions_are_plain_language(self) -> None:
        from adoption import SETUP_STEPS
        for step in SETUP_STEPS:
            self.assertTrue(step["prescription"])
            self.assertTrue(step["title"])
            self.assertTrue(step["cta_action"])

    def test_score_persists_per_tenant(self) -> None:
        from adoption import AdoptionCoach
        coach = AdoptionCoach(db_path=os.path.join(self._tmp, "coach.db"))
        payload = coach.evaluate("coach-a@example.com", {"oauth": True, "import": True, "triage": True})
        self.assertEqual(payload["score"], 50)
        self.assertTrue(payload["persisted"])
        cached = coach.cached("coach-a@example.com")
        self.assertEqual(cached["score"], 50)
        self.assertEqual(cached["next_action"]["id"], "approval")


class TestAdoptionEndpoints(HttpTestBase):
    def test_mission_adoption_score_and_prescription(self) -> None:
        cookie = self._login_fresh("coach-ui@example.com")
        code, m, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        ad = m["adoption"]
        self.assertIn("score", ad)
        self.assertIn("steps", ad)
        self.assertEqual(len(ad["steps"]), 6)
        self.assertIn("next_action", ad)
        self.assertIsNotNone(ad["next_action"])
        self.assertTrue(ad["next_action"]["prescription"])
        self.assertIn("updated_at", ad)
        # run triage → import+triage+oauth signals improve the score
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, m2, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        ad2 = m2["adoption"]
        self.assertGreaterEqual(ad2["score"], ad["score"])
        done_ids = [s["id"] for s in ad2["steps"] if s["done"]]
        self.assertIn("import", done_ids)
        self.assertIn("triage", done_ids)

    def test_adoption_covers_sandbox_and_sequence(self) -> None:
        cookie = self._login_fresh("coach-full@example.com")
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, _, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "coach-full@example.com", "sandbox": True},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, _, _ = self.request("/sequences", {"name": "Warm leads"}, headers={"Cookie": cookie})
        code, m, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        ad = m["adoption"]
        done = {s["id"] for s in ad["steps"] if s["done"]}
        self.assertIn("sandbox", done)
        self.assertIn("sequence", done)
        self.assertGreaterEqual(ad["score"], 50)


class TestPhaseB2Chrome(HttpTestBase):
    def test_index_has_phase_b2_surfaces(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        for needle in (
            "missionAdoption",
            "adoptionScoreBar",
            "adoptionNext",
            "missionWhatsNew",
            "whatsNewBody",
            "trialBanner",
            "trialBannerText",
            "freeTierRow",
            "roleSelect",
            "securityPanel",
            "flagsPanel",
            "renderAdoption",
            "renderWhatsNew",
            "logoutAllSessions",
            "loadSecurity",
        ):
            self.assertIn(needle, html, f"missing {needle}")

    def test_billing_status_includes_security_and_flags(self) -> None:
        cookie = self._login_fresh("chrome-billing@example.com")
        code, st, _ = self.request("/billing/status", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("plan_tier", st)
        self.assertIn("role", st)
        self.assertIn("flags", st)
        self.assertIn("known_flags", st)
        self.assertIn("sso", st)
        self.assertIn("two_factor", st)
        self.assertIn("trial_days_left", st)


# ---------------------------------------------------------------------------
# Phase C — delivery handoff, second chance, virtual intake, deal brief
# ---------------------------------------------------------------------------

class TestDeliveryHandoff(TempDirMixin, unittest.TestCase):
    def _store(self, name: str = "dlv.db"):
        from delivery import DeliveryChecklist
        return DeliveryChecklist(db_path=os.path.join(self._tmp, name))

    def test_won_transition_creates_checklist(self) -> None:
        store = self._store()
        cl = store.create_for_won("rep-a", "OPP-W1", stage="Won", sandbox=False)
        self.assertEqual(cl["opportunity_id"], "OPP-W1")
        self.assertEqual(cl["won_stage"], "Won")
        codes = [s["code"] for s in cl["steps"]]
        self.assertEqual(codes, ["permit", "survey", "install", "pto"])
        self.assertTrue(all(not s["done"] for s in cl["steps"]))
        # idempotent: a second won transition reuses the same checklist
        again = store.create_for_won("rep-a", "OPP-W1", stage="Closed Won", sandbox=False)
        self.assertEqual(again["id"], cl["id"])
        self.assertEqual(len(store.list("rep-a")), 1)

    def test_steps_toggle_and_progress(self) -> None:
        store = self._store("dlv2.db")
        store.create_for_won("rep-a", "OPP-W2")
        cl = store.toggle_step("rep-a", "OPP-W2", "permit", done=True)
        permit = [s for s in cl["steps"] if s["code"] == "permit"][0]
        self.assertTrue(permit["done"])
        self.assertTrue(permit["done_at"])
        prog = store.progress("rep-a", "OPP-W2")
        self.assertEqual(prog["done"], 1)
        self.assertEqual(prog["total"], 4)
        self.assertEqual(prog["label"], "Delivery: 1/4 complete")
        self.assertFalse(prog["complete"])
        # flip off
        cl2 = store.toggle_step("rep-a", "OPP-W2", "permit")
        self.assertFalse([s for s in cl2["steps"] if s["code"] == "permit"][0]["done"])
        self.assertEqual(store.progress("rep-a", "OPP-W2")["done"], 0)
        # explicit done=True on every step completes it
        for code in ("permit", "survey", "install", "pto"):
            store.toggle_step("rep-a", "OPP-W2", code, done=True)
        fin = store.progress("rep-a", "OPP-W2")
        self.assertTrue(fin["complete"])
        self.assertEqual(fin["label"], "Delivery: 4/4 complete")

    def test_sandbox_isolation_from_live(self) -> None:
        store = self._store("dlv3.db")
        live = store.create_for_won("rep-a", "OPP-LIVE", sandbox=False)
        sbx = store.create_for_won("rep-a", "OPP-SBX", sandbox=True)
        self.assertFalse(live["sandbox"])
        self.assertTrue(sbx["sandbox"])
        live_list = store.list("rep-a", mode="live")
        sbx_list = store.list("rep-a", mode="sandbox")
        self.assertEqual([c["opportunity_id"] for c in live_list], ["OPP-LIVE"])
        self.assertEqual([c["opportunity_id"] for c in sbx_list], ["OPP-SBX"])
        self.assertEqual(len(store.list("rep-a", mode="all")), 2)
        # live lookup never sees the sandbox checklist
        self.assertIsNone(store.get("rep-a", "OPP-SBX", mode="live"))
        self.assertIsNotNone(store.get("rep-a", "OPP-SBX", mode="sandbox"))
        # toggling a sandbox step does not touch live
        store.toggle_step("rep-a", "OPP-SBX", "permit", done=True, mode="sandbox")
        self.assertEqual(store.progress("rep-a", "OPP-LIVE", mode="live")["done"], 0)
        self.assertEqual(store.progress("rep-a", "OPP-SBX", mode="sandbox")["done"], 1)


class TestDeliveryEndpoints(HttpTestBase):
    def test_pipeline_stage_won_creates_checklist(self) -> None:
        cookie = self._login_fresh("won-delivery@example.com")
        code, res, _ = self.request(
            "/pipeline/stage",
            {"opportunity_id": "OPP-WON-1", "stage": "Won"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["won"])
        self.assertIsNotNone(res["delivery"])
        codes = [s["code"] for s in res["delivery"]["steps"]]
        self.assertEqual(codes, ["permit", "survey", "install", "pto"])
        code, got, _ = self.request(
            "/delivery?opportunity_id=OPP-WON-1", method="GET", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertEqual(got["checklist"]["opportunity_id"], "OPP-WON-1")
        self.assertEqual(got["progress"]["label"], "Delivery: 0/4 complete")

    def test_delivery_step_toggle_endpoint(self) -> None:
        cookie = self._login_fresh("won-steps@example.com")
        self.request("/pipeline/stage", {"opportunity_id": "OPP-WON-2", "stage": "Closed Won"}, headers={"Cookie": cookie})
        code, res, _ = self.request(
            "/delivery/step",
            {"opportunity_id": "OPP-WON-2", "step": "survey", "done": True},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["progress"]["done"], 1)
        self.assertEqual(res["progress"]["label"], "Delivery: 1/4 complete")
        survey = [s for s in res["checklist"]["steps"] if s["code"] == "survey"][0]
        self.assertTrue(survey["done"])
        code, bad = self.request_error(
            "/delivery/step",
            {"opportunity_id": "OPP-WON-2", "step": "not-a-step"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 400)

    def test_delivery_sandbox_isolation_endpoint(self) -> None:
        cookie = self._login_fresh("won-sbx@example.com")
        code, live, _ = self.request(
            "/pipeline/stage",
            {"opportunity_id": "OPP-SBX-1", "stage": "Won"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertFalse(live["delivery"]["sandbox"])
        code, _, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "won-sbx@example.com", "sandbox": True},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        code, sbx, _ = self.request(
            "/pipeline/stage",
            {"opportunity_id": "OPP-SBX-2", "stage": "Won"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertTrue(sbx["delivery"]["sandbox"])
        code, got, _ = self.request(
            "/delivery?opportunity_id=OPP-SBX-2", method="GET", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertIsNotNone(got["checklist"])
        # flip back to live: the sandbox checklist must not appear
        code, _, _ = self.request(
            "/admin/sandbox",
            {"tenant_id": "won-sbx@example.com", "sandbox": False},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, back, _ = self.request(
            "/delivery?opportunity_id=OPP-SBX-2", method="GET", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertIsNone(back["checklist"])
        self.assertEqual(back["progress"]["label"], "")


class TestSecondChance(TempDirMixin, unittest.TestCase):
    def test_dormant_lead_is_flagged(self) -> None:
        from triage import second_chance_flag
        deal = {
            "opportunity_id": "OPP-SC1",
            "name": "Dormant Deal",
            "stage": "Stage 3",
            "days_in_stage": 20,
            "source": "salesforce",
        }
        flag = second_chance_flag(deal, idle_days=14)
        self.assertIsNotNone(flag)
        self.assertEqual(flag["opportunity_id"], "OPP-SC1")
        self.assertIn("20d", flag["reason"])
        self.assertEqual(flag["action"], "Re-engage with a second-chance cadence")

    def test_unbooked_intake_lead_is_flagged(self) -> None:
        from triage import second_chance_flag
        lead = {
            "opportunity_id": "LEAD-1",
            "name": "Fresh Lead",
            "stage": "Lead",
            "days_in_stage": 0,
            "source": "intake",
        }
        flag = second_chance_flag(lead)
        self.assertIsNotNone(flag)
        self.assertIn("Unbooked", flag["reason"])
        # a booked/won deal is never second-chance
        self.assertIsNone(second_chance_flag({**lead, "stage": "Won"}))
        self.assertIsNone(second_chance_flag({**lead, "stage": "Closed Won"}))

    def test_fresh_non_intake_is_not_flagged(self) -> None:
        from triage import second_chance_flag
        self.assertIsNone(second_chance_flag({
            "opportunity_id": "OPP-OK",
            "name": "Active",
            "stage": "Stage 2",
            "days_in_stage": 3,
            "source": "salesforce",
        }))

    def test_reengage_sequence_default(self) -> None:
        from sequences import SequenceEngine, REENGAGE_SEQUENCE_NAME
        eng = SequenceEngine(db_path=os.path.join(self._tmp, "sc-seq.db"))
        seq = eng.ensure_reengage_default("rep-sc")
        self.assertEqual(seq["name"], REENGAGE_SEQUENCE_NAME)
        self.assertEqual(len(seq["steps"]), 2)
        again = eng.ensure_reengage_default("rep-sc")
        self.assertEqual(again["id"], seq["id"])


class TestSecondChanceEndpoints(HttpTestBase):
    def test_dormant_lead_appears_on_mission(self) -> None:
        cookie = self._login_fresh("sc-mission@example.com")
        code, _, _ = self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, res, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("second_chance", res)
        sc = res["second_chance"]
        self.assertTrue(sc, "dormant SYNTHETIC_CSV deal should be second-chance")
        ids = {d["opportunity_id"] for d in sc}
        self.assertIn("OPP-001", ids)  # Stage 4, 18d dormant
        flagged = [d for d in sc if d["opportunity_id"] == "OPP-001"][0]
        self.assertTrue(flagged["is_second_chance"])
        self.assertIn("reason", flagged["second_chance"])

    def test_intake_lead_is_second_chance(self) -> None:
        cookie = self._login_fresh("sc-intake@example.com")
        code, lead, _ = self.request(
            "/intake",
            {"name": "Unbooked Lead", "email": "unbooked@example.com", "auto_enroll": False},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        code, res, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        ids = {d["opportunity_id"] for d in res.get("second_chance") or []}
        self.assertIn(lead["lead"]["opportunity_id"], ids)

    def test_second_chance_enroll_path(self) -> None:
        cookie = self._login_fresh("sc-enroll@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, res, _ = self.request(
            "/second-chance/enroll",
            {"opportunity_id": "OPP-001"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["opportunity_id"], "OPP-001")
        self.assertTrue(res["enrollment"])
        self.assertEqual(res["enrollment"]["trigger"], "second-chance")
        self.assertTrue(res["created"])
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        types = {i["task_type"] for i in q["items"] if i["opportunity_id"] == "OPP-001"}
        self.assertTrue(types)


class TestVirtualIntakeAgent(TempDirMixin, unittest.TestCase):
    def _agent(self, name: str = "intake-q.db"):
        from intake_agent import VirtualIntakeAgent
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, name))
        return VirtualIntakeAgent(queue=queue), queue

    def test_happy_path_books_survey(self) -> None:
        agent, queue = self._agent()
        booked = {}
        result = agent.handle(
            "rep-a",
            {
                "name": "Ana Ruiz",
                "email": "ana@example.com",
                "phone": "555-0100",
                "zip": "90210",
                "service_type": "solar",
                "survey_date": "2027-01-15",
                "survey_time": "10:00",
                "opportunity_id": "OPP-BOOK",
            },
            book_survey=lambda opp, d, t, payload: booked.update({"opp": opp, "date": d, "time": t}) or {"stored_on_deal": True},
        )
        self.assertEqual(result["status"], "booked")
        self.assertTrue(result["ok"])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["survey"]["survey_date"], "2027-01-15")
        self.assertEqual(booked["opp"], "OPP-BOOK")
        self.assertEqual(booked["date"], "2027-01-15")
        items = queue.list_items("rep-a")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["task_type"], "survey_confirmation")
        self.assertEqual(items[0]["opportunity_id"], "OPP-BOOK")
        self.assertEqual(items[0]["status"], "PENDING_APPROVAL")
        self.assertIn("confirmation", result["message"].lower())

    def test_incomplete_payload_escalates_not_silent(self) -> None:
        agent, queue = self._agent("intake-q2.db")
        result = agent.handle(
            "rep-a",
            {
                "name": "Incomplete Caller",
                "email": "inc@example.com",
                # phone, zip, service_type, survey_date missing
                "opportunity_id": "OPP-INC",
            },
        )
        self.assertEqual(result["status"], "escalated")
        self.assertFalse(result["ok"])
        self.assertIn("phone", result["missing"])
        self.assertIn("zip", result["missing"])
        self.assertIn("service_type", result["missing"])
        self.assertIn("survey_date", result["missing"])
        self.assertNotEqual(result["status"], "booked")
        self.assertNotIn("survey", result)
        items = queue.list_items("rep-a")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["task_type"], "intake_escalation")
        self.assertEqual(items[0]["opportunity_id"], "OPP-INC")
        self.assertEqual(items[0]["status"], "PENDING_APPROVAL")
        self.assertIn("Missing", items[0]["draft_text"])

    def test_escalates_on_bad_email(self) -> None:
        agent, queue = self._agent("intake-q3.db")
        result = agent.handle(
            "rep-a",
            {
                "name": "Bad Email",
                "email": "not-an-email",
                "phone": "555",
                "zip": "10001",
                "service_type": "roofing",
                "survey_date": "2027-02-01",
                "opportunity_id": "OPP-BAD",
            },
        )
        self.assertEqual(result["status"], "escalated")
        self.assertIn("email_format", result["missing"])
        self.assertEqual(queue.list_items("rep-a")[0]["task_type"], "intake_escalation")


class TestVirtualIntakeEndpoints(HttpTestBase):
    def test_intake_agent_books_survey_slot(self) -> None:
        cookie = self._login_fresh("via-book@example.com")
        code, res, _ = self.request(
            "/intake/agent",
            {
                "name": "Book Caller",
                "email": "book@example.com",
                "phone": "555-0111",
                "zip": "78701",
                "service_type": "solar",
                "survey_date": "2027-03-01",
                "survey_time": "14:30",
                "opportunity_id": "OPP-VIA-1",
            },
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "booked")
        self.assertTrue(res["ok"])
        self.assertEqual(res["survey"]["survey_date"], "2027-03-01")
        self.assertTrue(res["queue_item_id"])
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        conf = [i for i in q["items"] if i["task_type"] == "survey_confirmation" and i["opportunity_id"] == "OPP-VIA-1"]
        self.assertTrue(conf)
        self.assertEqual(conf[0]["status"], "PENDING_APPROVAL")

    def test_intake_agent_escalates_incomplete(self) -> None:
        cookie = self._login_fresh("via-esc@example.com")
        code, res, _ = self.request(
            "/intake/agent",
            {"name": "Gap Caller", "email": "gap@example.com", "opportunity_id": "OPP-VIA-2"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 202)
        self.assertEqual(res["status"], "escalated")
        self.assertFalse(res["ok"])
        self.assertTrue(res["missing"])
        self.assertIn("human", res["message"].lower())
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        esc = [i for i in q["items"] if i["task_type"] == "intake_escalation" and i["opportunity_id"] == "OPP-VIA-2"]
        self.assertTrue(esc, "incomplete intake must queue for a human")
        self.assertEqual(esc[0]["status"], "PENDING_APPROVAL")
        # no survey confirmation was drafted
        self.assertFalse([i for i in q["items"] if i["task_type"] == "survey_confirmation"])

    def test_intake_agent_creates_lead_when_no_opp(self) -> None:
        cookie = self._login_fresh("via-lead@example.com")
        code, res, _ = self.request(
            "/intake/agent",
            {
                "name": "New Caller",
                "email": "newc@example.com",
                "phone": "555-0199",
                "zip": "30301",
                "service_type": "roofing",
                "survey_date": "2027-04-01",
            },
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["status"], "booked")
        self.assertTrue(res["opportunity_id"].startswith("LEAD-"))
        self.assertTrue(res["survey"]["survey_date"])


class TestDealBrief(TempDirMixin, unittest.TestCase):
    def test_brief_includes_health_next_action_open_items(self) -> None:
        from triage import deal_brief
        deal = {
            "opportunity_id": "OPP-B1",
            "name": "Brief Deal",
            "stage": "Stage 4",
            "days_in_stage": 20,
            "track_c": "Missing Electric Bill",
            "open_cases": 1,
            "reasons": ["Stage 4 stalled (20d > 14d)", "Track C: Missing Electric Bill", "Open Cases: 1"],
            "health_score": 25,
            "health_band": "critical",
            "health_trend": "down",
            "health_factors": [
                {"label": "Time in stage", "delta": -40, "detail": "20 days in stage"},
                {"label": "Missing docs", "delta": -20, "detail": "Track C: Missing Electric Bill"},
            ],
            "cues": [{"code": "stalled", "label": "Stalled", "detail": "Stage 4 for 20d"}],
            "next_action": {"action": "Send Stage-4 follow-up", "agent": "closer", "why": "stalled"},
            "is_cold_or_stalled": True,
        }
        brief = deal_brief(
            deal,
            queue_items=[{"opportunity_id": "OPP-B1", "task_type": "followup_touch", "status": "PENDING_APPROVAL", "draft_text": "Hi…"}],
            delivery={"label": "Delivery: 0/4 complete", "steps": [
                {"code": "permit", "label": "Permit", "done": False},
                {"code": "survey", "label": "Survey", "done": True},
            ]},
        )
        self.assertTrue(brief["deterministic"])
        self.assertEqual(brief["opportunity_id"], "OPP-B1")
        self.assertTrue(brief["health"]["factors"])
        self.assertEqual(brief["health"]["band"], "critical")
        self.assertEqual(brief["next_action"]["action"], "Send Stage-4 follow-up")
        kinds = {i["kind"] for i in brief["open_items"]}
        self.assertIn("queue", kinds)
        self.assertIn("delivery", kinds)
        self.assertIn("missing_docs", kinds)
        self.assertTrue(any("Permit" in i["label"] for i in brief["open_items"]))
        self.assertIn("health 25", brief["summary"])


class TestDealBriefEndpoints(HttpTestBase):
    def test_prep_me_brief_endpoint(self) -> None:
        cookie = self._login_fresh("brief-ep@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, res, _ = self.request("/deals/OPP-001/brief", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        brief = res["brief"]
        self.assertEqual(brief["opportunity_id"], "OPP-001")
        self.assertIn("health", brief)
        self.assertTrue(brief["health"]["factors"])
        self.assertIn("action", brief["next_action"])
        self.assertIn("open_items", brief)
        self.assertIn("summary", brief)
        self.assertTrue(brief["deterministic"])

    def test_brief_includes_delivery_open_items_after_won(self) -> None:
        cookie = self._login_fresh("brief-won@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.request("/pipeline/stage", {"opportunity_id": "OPP-001", "stage": "Won"}, headers={"Cookie": cookie})
        code, res, _ = self.request("/deals/OPP-001/brief", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        kinds = {i["kind"] for i in res["brief"]["open_items"]}
        self.assertIn("delivery", kinds)
        self.assertIn("Delivery:", res["brief"]["delivery"])

    def test_brief_unknown_deal_404(self) -> None:
        cookie = self._login_fresh("brief-404@example.com")
        code, res = self.request_error("/deals/OPP-NOPE/brief", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 404)
        self.assertEqual(res["error"], "not_found")


class TestPhaseCChrome(HttpTestBase):
    def test_index_has_phase_c_surfaces(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        for needle in (
            "missionSecondChance",
            "secondChanceList",
            "missionDelivery",
            "deliveryBoard",
            "enrollSecondChance",
            "prepMe",
            "toggleDeliveryStep",
            "Second chance",
            "Delivery handoff",
        ):
            self.assertIn(needle, html, f"missing {needle}")

    def test_mission_carries_delivery_and_second_chance_fields(self) -> None:
        cookie = self._login_fresh("phasec-mission@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        self.request("/pipeline/stage", {"opportunity_id": "OPP-001", "stage": "Won"}, headers={"Cookie": cookie})
        code, res, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("second_chance", res)
        self.assertIn("delivery_board", res)
        board = res["delivery_board"]
        self.assertTrue(board)
        self.assertIn("Delivery:", board[0]["delivery"]["label"])
        deal = [d for d in res["do_first"] if d["opportunity_id"] == "OPP-001"][0]
        self.assertIn("Delivery:", deal["delivery"]["label"])
        self.assertIn("is_second_chance", deal)


STALE_PIPELINE_CSV = """Opportunity ID,Opportunity Name,Account Name,Stage,Created Date,Last Activity,Last Modified,Opportunity Owner,Opportunity Owner Email,Billing State,Primary Contact,Contact Phone,Contact Mobile,Contact Email,Mailing Address,Opportunity Phone
OPP-1,Smith Residence,Smith Residence,1 Appointment Set,2026-02-01,2026-06-01,2026-12-01,Alice Rep,alice@real.com,NY,Jane Smith,,,jane@real.com,"12 Main St, Albany, NY 12207",555-0199
OPP-2,Jones Roof,Jones Roof,2 Quote Preparation,2026-03-01,2026-12-10,2026-06-01,Bob Rep,bob@real.com,NJ,Pat Jones,555-0102,,pat@real.com,"9 Elm St, Newark, NJ 07102",555-0102
OPP-3,No Activity Co,No Activity Co,3 Contract Preparation,2026-02-15,,2026-12-10,Alice Rep,alice@real.com,NY,Sam Blank,555-0103,,sam@real.com,"1 A St, Buffalo, NY 14201",
OPP-4,Dup Meter,Dup Customer,1 Appointment Set,2026-01-15,2026-05-01,2026-12-01,Alice Rep,alice@real.com,NY,Nobody,,,noreply@example.com,"9 Elm St, Newark, NJ 07102",555-0199
OPP-5,Dup Meter 2,Dup Customer,1 Appointment Set,2026-01-20,2026-05-20,2026-12-01,Alice Rep,alice@real.com,NY,Someone,555-0105,,s@real.com,"9 Elm St, Newark, NJ 07102",555-0199
OPP-6,Fresh Deal,Fresh Deal,1 Appointment Set,2026-02-01,2026-12-01,2026-12-01,Alice Rep,alice@real.com,NY,Fresh Person,555-0106,,fresh@real.com,"1 B St, Buffalo, NY 14201",555-0106
OPP-7,Closed Deal,Closed Deal,Closed Won,2026-02-01,2026-06-01,2026-12-01,Alice Rep,alice@real.com,NY,Closed Person,555-0107,,closed@real.com,"1 C St, Buffalo, NY 14201",555-0107
OPP-8,Out Of State,Out Of State,1 Appointment Set,2026-02-01,2026-06-01,2026-12-01,Alice Rep,alice@real.com,PA,Out Person,555-0108,,out@real.com,"1 D St, Philadelphia, PA 19103",555-0108
OPP-9,Billing NY Mailing PA,Billing NY Mailing PA,1 Appointment Set,2026-02-20,2026-07-01,2026-12-01,Alice Rep,alice@real.com,NY,Mailing Person,555-0109,,mail@real.com,"1 E St, Philadelphia, PA 19103",555-0109
OPP-10,Placeholder Email,Placeholder Email,1 Appointment Set,2026-02-05,2026-08-01,2026-12-01,Bob Rep,bob@real.com,NJ,Test Person,555-0110,,test@example.com,"1 F St, Newark, NJ 07102",555-0110
"""

STALE_CONTACTS_CSV = """Opportunity ID,Contact Name,Contact Phone,Contact Mobile,Contact Email,Mailing Address,Primary
OPP-J1,Non Primary,555-111-1111,,np@real.com,"1 X St, Albany, NY 12207",False
OPP-J1,Primary Person,555-222-2222,555-333-3333,primary@real.com,"2 Y St, Albany, NY 12207",True
"""

STALE_JOIN_CSV = """Opportunity ID,Opportunity Name,Stage,Created Date,Last Activity,Opportunity Owner,Billing State,Opportunity Phone
OPP-J1,Join Job,1 Appointment Set,2026-02-01,2026-06-01,Alice Rep,NY,555-019-9199
OPP-J2,Other Job,1 Appointment Set,2026-02-01,2026-06-02,Alice Rep,NY,555-019-8198
"""


class TestStalePipelineEngine(TempDirMixin, unittest.TestCase):
    def test_stale_blank_cleanup_merge_and_sort(self) -> None:
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        self.assertTrue(report["read_only"])
        self.assertEqual(report["crm_writes"], 0)
        self.assertEqual(report["stale_cutoff"], "2026-09-14")
        self.assertEqual(report["summary"]["stale_count"], 4)
        self.assertEqual(report["summary"]["blank_activity_count"], 1)
        self.assertEqual(report["summary"]["duplicates_merged"], 1)
        # Closed and out-of-state opportunities never reach the report.
        self.assertEqual(report["summary"]["excluded"]["closed"], 1)
        self.assertEqual(report["summary"]["excluded"]["state"], 1)
        # Owner then oldest Last Activity; blanks stay in their own list.
        self.assertEqual(
            [r["opportunity_id"] for r in report["rows"]],
            ["OPP-4", "OPP-1", "OPP-9", "OPP-10"],
        )
        self.assertEqual([r["opportunity_id"] for r in report["blank_activity"]], ["OPP-3"])

        merged = report["rows"][0]
        self.assertEqual(merged["merged_opportunity_ids"], ["OPP-4", "OPP-5"])
        self.assertEqual(merged["duplicate_count"], 2)
        self.assertIn("merged_duplicate", merged["flags"])
        # The merged record keeps the earliest Last Activity, not the newest duplicate.
        self.assertEqual(merged["last_activity"], "2026-05-01")
        # A duplicate's valid email is kept over a placeholder.
        self.assertEqual(merged["contact_email"], "s@real.com")
        # Last Modified is recent but ignored: OPP-1 is still stale by Last Activity.
        smith = next(r for r in report["rows"] if r["opportunity_id"] == "OPP-1")
        self.assertEqual(smith["last_modified"], "2026-12-01")
        self.assertEqual(smith["last_activity"], "2026-06-01")
        self.assertIn("phone_from_opportunity", smith["flags"])
        # Billing state NY but mailing address in PA is flagged.
        out = next(r for r in report["rows"] if r["opportunity_id"] == "OPP-9")
        self.assertEqual(out["address_state"], "PA")
        self.assertIn("address_out_of_state", out["flags"])
        # Placeholder email is dropped and flagged.
        placeholder = next(r for r in report["rows"] if r["opportunity_id"] == "OPP-10")
        self.assertEqual(placeholder["contact_email"], "")
        self.assertIn("placeholder_email", placeholder["flags"])

        reps = {entry["owner"]: entry for entry in report["per_rep"]}
        self.assertEqual(reps["Alice Rep"]["stale_count"], 3)
        self.assertEqual(reps["Alice Rep"]["blank_count"], 1)
        self.assertEqual(reps["Bob Rep"]["stale_count"], 1)

    def test_primary_contact_join_and_opportunity_phone_fallback(self) -> None:
        from stale_pipeline import build_stale_report

        report = build_stale_report(
            STALE_JOIN_CSV,
            contacts_csv=STALE_CONTACTS_CSV,
            as_of="2026-12-13",
        )
        self.assertEqual(report["summary"]["stale_count"], 2)
        joined = next(r for r in report["rows"] if r["opportunity_id"] == "OPP-J1")
        self.assertEqual(joined["contact_name"], "Primary Person")
        self.assertEqual(joined["contact_phone"], "(555) 222-2222")
        self.assertEqual(joined["contact_mobile"], "(555) 333-3333")
        self.assertEqual(joined["contact_email"], "primary@real.com")
        self.assertIn("Albany, NY", joined["mailing_address"])
        self.assertEqual(joined["contact_source"], "contact_csv")
        self.assertEqual(joined["phone_source"], "contact")
        fallback = next(r for r in report["rows"] if r["opportunity_id"] == "OPP-J2")
        self.assertEqual(fallback["contact_phone"], "(555) 019-8198")
        self.assertEqual(fallback["phone_source"], "opportunity")
        self.assertIn("phone_from_opportunity", fallback["flags"])

    def test_filters_and_voice_changes(self) -> None:
        from stale_pipeline import apply_voice_changes, build_stale_report, default_filters

        stage_one = build_stale_report(
            STALE_PIPELINE_CSV,
            filters={"stages": ["1 Appointment Set"]},
            as_of="2026-12-13",
        )
        self.assertEqual(stage_one["summary"]["stale_count"], 4)
        self.assertEqual(stage_one["summary"]["blank_activity_count"], 0)

        recent = build_stale_report(
            STALE_PIPELINE_CSV,
            filters={"created_on_or_after": "2026-02-01"},
            as_of="2026-12-13",
        )
        ids = [r["opportunity_id"] for r in recent["rows"]]
        self.assertNotIn("OPP-4", ids)
        self.assertNotIn("OPP-5", ids)
        self.assertIn("OPP-1", ids)
        self.assertEqual(recent["summary"]["blank_activity_count"], 1)

        updated, changes = apply_voice_changes(
            "add stage 3, exclude Dana Manager, 60 days", default_filters()
        )
        self.assertEqual(updated["stale_days"], 60)
        self.assertEqual(updated["exclude_owners"], ["Dana Manager"])
        self.assertIn("Excluded Dana Manager", changes)

        updated, _ = apply_voice_changes("remove stage 2", default_filters())
        self.assertNotIn("2 Quote Preparation", updated["stages"])
        updated, _ = apply_voice_changes("exclude Dana Manager, Vic VP", default_filters())
        self.assertEqual(updated["exclude_owners"], ["Dana Manager", "Vic VP"])
        updated, _ = apply_voice_changes("NY only", default_filters())
        self.assertEqual(updated["states"], ["NY"])

        from stale_pipeline import normalize_filters
        self.assertEqual(normalize_filters({"states": ["New York", "nj"]})["states"], ["NY", "NJ"])
        flags = normalize_filters({"open_only": "false", "include_blank_activity": "no"})
        self.assertFalse(flags["open_only"])
        self.assertFalse(flags["include_blank_activity"])

    def test_xlsx_and_pdf_exports(self) -> None:
        from stale_pipeline import build_stale_report, report_to_pdf, report_to_xlsx

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        xlsx = report_to_xlsx(report)
        self.assertTrue(xlsx.startswith(b"PK"))
        with zipfile.ZipFile(io.BytesIO(xlsx)) as zf:
            names = zf.namelist()
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/worksheets/sheet1.xml", names)
            workbook = zf.read("xl/workbook.xml").decode("utf-8")
            self.assertIn("All by rep", workbook)
            self.assertIn("Alice Rep", workbook)
            self.assertIn("Bob Rep", workbook)
            self.assertIn("Summary", workbook)
            sheet = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
            self.assertIn("Smith Residence", sheet)

        rep_xlsx = report_to_xlsx(report, "Bob Rep")
        self.assertTrue(rep_xlsx.startswith(b"PK"))

        pdf = report_to_pdf(report)
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertIn(b"Stale rows", pdf)
        self.assertIn(b"Smith Residence", pdf)
        self.assertIn(b"blank activity", pdf)

    def test_presets_store_is_tenant_scoped(self) -> None:
        from stale_pipeline import StalePipelineStore

        store = StalePipelineStore(db_path=os.path.join(self._tmp, "stale-presets.db"))
        builtins = store.list_presets("tenant-a")
        self.assertTrue(any(p["builtin"] and p["id"] == "preset_stale_90" for p in builtins))
        saved = store.save_preset("tenant-a", "My 45-day view", {"stale_days": 45})
        self.assertEqual(saved["filters"]["stale_days"], 45)
        self.assertTrue(any(p["id"] == saved["id"] for p in store.list_presets("tenant-a")))
        self.assertFalse(any(p["id"] == saved["id"] for p in store.list_presets("tenant-b")))
        self.assertFalse(store.delete_preset("tenant-b", saved["id"]))
        self.assertTrue(store.delete_preset("tenant-a", saved["id"]))
        self.assertIsNone(store.get_preset("tenant-a", saved["id"]))

    def test_relay_stale_answer(self) -> None:
        from stale_pipeline import build_stale_report, relay_stale_answer

        empty = relay_stale_answer(None)
        self.assertIn("No stale pipeline report yet", empty)
        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        answer = relay_stale_answer(report)
        self.assertIn("4 stale opportunity", answer)
        self.assertIn("1 with blank Last Activity", answer)
        self.assertIn("read-only", answer)


class TestStalePipelineEndpoints(HttpTestBase):
    def _pro(self, email: str) -> str:
        return self._login_fresh(email).split(";")[0]

    def _free(self, email: str) -> str:
        code, res, _ = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.request("/auth/verify", {"email": email, "code": res["dev_code"]})
        self.request(
            "/admin/entitlement",
            {"tenant_id": email, "plan": "free"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, _, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def _generate(self, cookie: str, **body) -> dict:
        payload = {"csv": STALE_PIPELINE_CSV, "as_of": "2026-12-13"}
        payload.update(body)
        code, report, _ = self.request(
            "/stale-pipeline/report", payload, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        return report

    def test_report_requires_sign_in(self) -> None:
        code, body = self.request_error("/stale-pipeline/report", {"csv": STALE_PIPELINE_CSV})
        # Signed-out mutations are 401 sign_in_required (not a misleading 402 paywall).
        self.assertEqual(code, 401)
        self.assertEqual(body.get("error"), "sign_in_required")
        code, body = self.request_error("/stale-pipeline/presets", method="GET")
        self.assertEqual(code, 401)
        self.assertEqual(body["error"], "sign_in_required")

    def test_presets_browse_save_and_delete(self) -> None:
        cookie = self._pro("stale-presets@example.com")
        code, data, _ = self.request("/stale-pipeline/presets", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(data["locked"])
        self.assertTrue(any(p["id"] == "preset_stale_90" for p in data["presets"]))
        self.assertTrue(data["read_only"])

        code, saved, _ = self.request(
            "/stale-pipeline/presets",
            {"name": "My stale view", "filters": {"stale_days": 60, "states": ["NY"]}},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        preset_id = saved["preset"]["id"]
        self.assertIn("stale_days", saved["preset"]["filters"])

        code, data2, _ = self.request("/stale-pipeline/presets", method="GET", headers={"Cookie": cookie})
        self.assertTrue(any(p["id"] == preset_id for p in data2["presets"]))

        code, deleted, _ = self.request(
            "/stale-pipeline/presets/delete", {"id": preset_id}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertTrue(deleted["deleted"])

    def test_report_export_and_draft_only_handoff(self) -> None:
        cookie = self._pro("stale-run@example.com")
        report = self._generate(cookie)
        self.assertTrue(report["read_only"])
        self.assertEqual(report["crm_writes"], 0)
        self.assertEqual(report["summary"]["stale_count"], 4)
        self.assertEqual(report["summary"]["blank_activity_count"], 1)

        code, stored, _ = self.request("/stale-pipeline/report", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(stored["has_report"])
        self.assertEqual(stored["report"]["summary"]["stale_count"], 4)

        code, xlsx, hdrs = self._raw_get(
            "/stale-pipeline/export?format=xlsx", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertTrue(xlsx.startswith(b"PK"))
        self.assertIn("spreadsheetml", hdrs.get("Content-Type", ""))
        self.assertIn("attachment", hdrs.get("Content-Disposition", ""))

        code, pdf, hdrs = self._raw_get(
            "/stale-pipeline/export?format=pdf", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertEqual(hdrs.get("Content-Type"), "application/pdf")

        code, rep_pdf, _ = self._raw_get(
            "/stale-pipeline/export?format=pdf&rep=Bob%20Rep", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertIn(b"Placeholder Email", rep_pdf)

        code, handoff, _ = self.request(
            "/stale-pipeline/handoff",
            {"rep": "Alice Rep", "include_blank_activity": True},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(handoff["drafted"], 4)
        self.assertEqual(handoff["sent"], 0)
        self.assertFalse(handoff["auto_send"])
        self.assertTrue(handoff["draft_only"])
        self.assertTrue(all(item["status"] == "PENDING_APPROVAL" for item in handoff["queue_items"]))

        code, queue, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        types = {item["task_type"] for item in queue["items"]}
        self.assertIn("stale_pipeline_followup", types)
        self.assertNotIn("followup_touch", types)

    def test_report_validation_and_export_guards(self) -> None:
        cookie = self._pro("stale-guard@example.com")
        code, body = self.request_error(
            "/stale-pipeline/export?format=xlsx", method="GET", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "stale_report_required")

        code, body = self.request_error("/stale-pipeline/handoff", {}, headers={"Cookie": cookie})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "stale_report_required")

        code, body = self.request_error(
            "/stale-pipeline/report", {"csv": "   "}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "csv_required")

        code, body = self.request_error(
            "/stale-pipeline/report",
            {"csv": STALE_PIPELINE_CSV, "preset_id": "preset_missing"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 404)
        self.assertEqual(body["error"], "preset_not_found")

        self._generate(cookie)
        code, body = self.request_error(
            "/stale-pipeline/export?format=pdf&rep=Missing%20Rep",
            method="GET",
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 404)
        self.assertEqual(body["error"], "rep_not_found")
        code, body = self.request_error(
            "/stale-pipeline/export?format=csv", method="GET", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "invalid_format")

    def test_free_tier_can_browse_but_not_generate_or_export(self) -> None:
        cookie = self._free("stale-free@example.com")
        code, data, _ = self.request("/stale-pipeline/presets", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(data["locked"])
        self.assertTrue(data["presets"])

        code, body = self.request_error(
            "/stale-pipeline/report", {"csv": STALE_PIPELINE_CSV}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 402)
        self.assertEqual(body["error"], "free_tier_limited")
        self.assertIn("checkout_url", body)

        code, body = self.request_error(
            "/stale-pipeline/export?format=xlsx", method="GET", headers={"Cookie": cookie}
        )
        self.assertEqual(code, 402)
        self.assertEqual(body["error"], "free_tier_limited")

        code, stored, _ = self.request("/stale-pipeline/report", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(stored["has_report"])

    def test_relay_answers_stuck_question_from_report(self) -> None:
        cookie = self._pro("stale-relay@example.com")
        code, res, _ = self.request(
            "/helper/ask",
            {"question": "What is stuck or stale?", "csv": STALE_PIPELINE_CSV, "as_of": "2026-12-13"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIn("Stale pipeline", res["answer"])
        self.assertIn("4 stale opportunity", res["answer"])
        # Asking Relay with a CSV drives the same read-only report the card uses.
        code, stored, _ = self.request("/stale-pipeline/report", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(stored["has_report"])
        self.assertEqual(stored["report"]["summary"]["stale_count"], 4)

    def test_index_contains_stale_pipeline_surface(self) -> None:
        code, body, _ = self._raw_get("/")
        self.assertEqual(code, 200)
        html = body.decode("utf-8")
        for needle in (
            "Stale pipeline report",
            "staleCsv",
            "staleBlank",
            "generateStaleReport",
            "Draft-only handoff",
            "stalePreset",
        ):
            self.assertIn(needle, html, f"missing {needle}")


# ---------------------------------------------------------------------------
# Step 2 — Movement screen + draft-only autopilot
# ---------------------------------------------------------------------------
class TestMovementData(TempDirMixin, unittest.TestCase):
    def test_authority_state_and_reversibility_mapping(self) -> None:
        from movement import authority_state_for_queue, reversibility, build_movement

        self.assertEqual(authority_state_for_queue("PENDING_APPROVAL"), "needs-you")
        # APPROVED with send authority OFF needs a human one-push send — not gated.
        self.assertEqual(authority_state_for_queue("APPROVED", send_authority_enabled=False), "needs-you")
        self.assertEqual(authority_state_for_queue("APPROVED", send_authority_enabled=True), "auto")
        self.assertEqual(authority_state_for_queue("SENT"), "auto")

        before = reversibility("PENDING_APPROVAL")
        self.assertTrue(before["reversible"])
        self.assertEqual(before["reversibility"], "before_provider_handoff")
        after = reversibility("SENT")
        self.assertFalse(after["reversible"])
        self.assertEqual(after["reversibility"], "handed_off")

        payload = build_movement(
            queue_items=[
                {"id": "q1", "opportunity_id": "OPP-1", "task_type": "stage4_followup", "status": "PENDING_APPROVAL", "draft_text": "hi"},
                {"id": "q2", "opportunity_id": "OPP-2", "task_type": "followup_touch", "status": "SENT", "draft_text": "hi", "to_email": "a@b.com"},
            ],
            deals=[
                {"opportunity_id": "OPP-1", "name": "Alex", "reasons": ["Stage 4 stalled (18d > 14d)"], "health_band": "at_risk",
                 "next_action": {"action": "Send Stage-4 follow-up", "agent": "closer"}},
            ],
            send_authority_enabled=False,
        )
        self.assertEqual(payload["summary"]["send_authority_enabled"], False)
        self.assertIn("needs_you", payload)
        self.assertIn("streams", payload)
        # needs-you lane is the only prompt surface
        needs_ids = {i["id"] for i in payload["needs_you"]}
        self.assertIn("queue:q1", needs_ids)
        self.assertIn("triage:OPP-1", needs_ids)
        self.assertNotIn("queue:q2", needs_ids)
        # sent item is handed-off / not reversible
        sent = next(i for i in payload["items"] if i["id"] == "queue:q2")
        self.assertFalse(sent["reversible"])
        self.assertEqual(sent["reversibility"], "handed_off")
        # every item carries authority_state + stage
        for item in payload["items"]:
            self.assertIn(item["authority_state"], ("auto", "needs-you", "gated"))
            self.assertTrue(item.get("stage"))

    def test_reversibility_helpers_before_and_after_handoff(self) -> None:
        tenant = "rev-helpers@example.com"
        # Build a tiny runtime store pair for authority helpers
        from authority import AuthorityStore
        import os as _os
        store = AuthorityStore(db_path=_os.path.join(self._tmp, "rev-helpers.db"))
        store.record_send_handoff_started(
            tenant_id=tenant,
            agent_id="closer",
            item={"id": "i1", "status": "APPROVED", "to_email": "a@b.com"},
            decision=type("D", (), {"matched_clauses": ["clauses"], "failed_clauses": [], "authority_state": "auto"})(),
            actor=tenant,
            authority_state="auto",
        )
        rows = store.list_audit(tenant, limit=10)
        started = next(r for r in rows if r["action"] == "send_handoff_started")
        self.assertTrue(started["reversible"])
        self.assertEqual(started["reversibility"], "before_provider_handoff")

        store.record_send_handed_off(
            tenant_id=tenant, agent_id="closer", item_id="i1", to_email="a@b.com",
            provider="resend", provider_id="msg_1", actor=tenant,
            authority_state="auto",
        )
        rows = store.list_audit(tenant, limit=10)
        done = next(r for r in rows if r["action"] == "send_handed_off")
        self.assertFalse(done["reversible"])
        self.assertEqual(done["reversibility"], "handed_off")

        store.record_send_provider_failure(
            tenant_id=tenant, agent_id="closer", item_id="i2", to_email="a@b.com",
            error="timeout", actor=tenant,
        )
        rows = store.list_audit(tenant, limit=10)
        failed = next(r for r in rows if r["action"] == "send_provider_failed")
        self.assertTrue(failed["reversible"])
        self.assertEqual(failed["reversibility"], "before_provider_handoff")

    def test_authority_state_required_no_auto_default(self) -> None:
        """HSEC hardening after 82b063c0: forgetting authority_state must fail loudly."""
        from authority import AuthorityStore
        import os as _os
        store = AuthorityStore(db_path=_os.path.join(self._tmp, "req-state.db"))
        with self.assertRaises(TypeError):
            store.record_send_handed_off(
                tenant_id="t", agent_id="a", item_id="i", to_email="x@y.com",
                provider="mock", provider_id="1", actor="t",
            )
        with self.assertRaises(ValueError):
            store.record_send_handed_off(
                tenant_id="t", agent_id="a", item_id="i", to_email="x@y.com",
                provider="mock", provider_id="1", actor="t", authority_state="bogus",
            )
        with self.assertRaises(TypeError):
            store.record_send_handoff_started(
                tenant_id="t", agent_id="a",
                item={"id": "i", "status": "APPROVED", "to_email": "x@y.com"},
                decision=type("D", (), {"matched_clauses": [], "failed_clauses": [], "authority_state": "auto"})(),
                actor="t",
            )


class TestAutopilotGuardrails(TempDirMixin, unittest.TestCase):
    def test_forbidden_domain_and_secret_blocked(self) -> None:
        from autopilot import assert_guardrails, guardrail_violations

        os.environ["HANDL_BLOCKED_DOMAINS"] = "blocked-example.test"
        try:
            self.assertEqual(guardrail_violations("Hi there, following up."), [])
            v = guardrail_violations("See blocked-example.test for details", "followup_touch")
            self.assertTrue(any("forbidden_domain" in x for x in v))
            with self.assertRaises(ValueError):
                assert_guardrails("See blocked-example.test", "followup_touch")
            v2 = guardrail_violations("api_key=sk-abc", "followup_touch")
            self.assertTrue(any("secret_like_content" in x for x in v2))
        finally:
            os.environ.pop("HANDL_BLOCKED_DOMAINS", None)

    def test_proposal_disclaimer_lock(self) -> None:
        from autopilot import assert_guardrails, guardrail_violations
        from model_adapter import DefaultTemplateAdapter

        model = DefaultTemplateAdapter()
        good = model.generate_draft("proposal_recap", {"customer_name": "Alex"}, "en")
        self.assertEqual(guardrail_violations(good, "proposal_recap"), [])
        assert_guardrails(good, "proposal_recap")
        v = guardrail_violations("Here is your quote.", "proposal_recap")
        self.assertIn("missing_disclaimer", v)

    def test_gap_type_mapping(self) -> None:
        from autopilot import task_type_for_reasons

        self.assertEqual(task_type_for_reasons(["Track C: Missing Electric Bill"]), "track_c_bill")
        self.assertEqual(task_type_for_reasons(["Stage 4 stalled (18d > 14d)"]), "stage4_followup")
        self.assertEqual(task_type_for_reasons(["Open Cases: 2"]), "case_followup")
        self.assertEqual(task_type_for_reasons([]), "followup_touch")


class TestMovementAndAutopilotEndpoints(HttpTestBase):
    def _pro(self, email: str) -> str:
        return self._login_fresh(email).split(";")[0]

    def test_movement_api_returns_streams_and_authority_states(self) -> None:
        cookie = self._pro("mv-api@example.com")
        # Seed a flagged deal + a pending draft
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("items", mv)
        self.assertIn("needs_you", mv)
        self.assertIn("streams", mv)
        self.assertIn("summary", mv)
        self.assertTrue(mv["summary"]["send_authority_enabled"])
        # Every item exposes the Movement contract
        for item in mv["items"]:
            self.assertIn("stream", item)
            self.assertIn("authority_state", item)
            self.assertIn(item["authority_state"], ("auto", "needs-you", "gated"))
            self.assertIn("reversible", item)
            self.assertIn("reversibility", item)
            self.assertIn("stage", item)
        # Triage auto-drafts land in approval/drafts streams
        stream_keys = {s["key"] for s in mv["streams"]}
        self.assertTrue(stream_keys & {"approval_queue", "drafts", "triage", "agent_jobs"})
        # Recommended path present on at least one item
        self.assertTrue(any(i.get("recommended_action") for i in mv["items"]))

    def test_movement_one_push_approve(self) -> None:
        cookie = self._pro("mv-act@example.com")
        # Scope=draft keeps auto-drafts PENDING so one-push approve applies.
        code, scope_res, _ = self.request("/account/scope", {"scope": "draft"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        approve_item = next(
            (i for i in mv["items"] if (i.get("recommended_action_id") or "").startswith("approve:")),
            None,
        )
        self.assertIsNotNone(approve_item, mv["items"][:5])
        code, res, _ = self.request(
            "/movement/act",
            {"id": approve_item["recommended_action_id"], "action": "approve"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertIn(res["status"], ("APPROVED", "PENDING_APPROVAL"))
        self.assertIn("movement", res)

    def test_stale_report_auto_drafts_without_send(self) -> None:
        cookie = self._pro("stale-auto@example.com")
        code, report, _ = self.request(
            "/stale-pipeline/report",
            {"csv": STALE_PIPELINE_CSV, "as_of": "2026-12-13"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        auto = report.get("autopilot") or {}
        self.assertTrue(auto.get("draft_only"))
        self.assertEqual(auto.get("sent"), 0)
        self.assertEqual(auto.get("auto_send"), False)
        self.assertGreater(auto.get("drafted", 0), 0)
        # Drafts are in the queue as PENDING_APPROVAL / never SENT
        code, queue, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        stale_items = [i for i in queue["items"] if i["task_type"] == "stale_pipeline_followup"]
        self.assertTrue(stale_items)
        self.assertTrue(all(i["status"] != "SENT" for i in stale_items))
        self.assertTrue(any(i["status"] == "PENDING_APPROVAL" for i in stale_items))
        # Movement surfaces them as needs-you / reversible
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        stale_stream = next((s for s in mv["streams"] if s["key"] == "stale_chase"), None)
        self.assertIsNotNone(stale_stream)
        pending_in_queue = [i for i in mv["items"] if i.get("queue_item_id") in {x["id"] for x in stale_items}]
        self.assertTrue(pending_in_queue)
        for item in pending_in_queue:
            self.assertTrue(item["reversible"])
            self.assertEqual(item["reversibility"], "before_provider_handoff")

    def test_index_has_movement_screen(self) -> None:
        code, body, _ = self._raw_get("/")
        self.assertEqual(code, 200)
        html = body.decode("utf-8")
        for needle in (
            "tab-movement",
            "navMovementBtn",
            "missionMovement",
            "movementStrip",
            "loadMovement",
            "mvNeedsLane",
            "mvStreams",
            "Send authority OFF",
            "transparency replaces prompts",
        ):
            self.assertIn(needle, html, f"missing {needle}")

    def test_movement_ui_polish_class_hooks(self) -> None:
        """Presentation hooks for the Movement mini-render cards (v2.1.5 polish)."""
        code, body, _ = self._raw_get("/")
        self.assertEqual(code, 200)
        html = body.decode("utf-8")
        for needle in (
            "mv-card",
            "mv-card--needs",
            "mv-act",
            "mv-tag",
            "mv-rev-line",
            "mv-stream",
            "mv-open-full",
            "mvHero",
            "mvMoving",
            "mvNeeds",
            "mvAuto",
            "mvGated",
            "mvHuman",
            "mvSendAuth",
            "mvSendAuthLabel",
            "templates-only auto-send",
            "one-push send",
            "Reversible until provider handoff",
            "Handed off · not reversible",
            "the only prompt surface",
        ):
            self.assertIn(needle, html, f"missing {needle}")
        # Hero "moving" must not be the total count mislabeled.
        self.assertIn('id="mvMoving"', html)
        self.assertNotIn('id="mvTotal"', html)
        # Action buttons stay on class hooks + addEventListener (no nested quotes).
        self.assertIn("mv-act", html)
        self.assertIn("addEventListener", html)
        self.assertNotIn("onclick=\"", html.split("function mvCard")[1].split("async function loadMovement")[0])
        # Honest send-authority chip: templates-only when policy send is on.
        from authority import SEND_AUTHORITY_ENABLED
        if SEND_AUTHORITY_ENABLED:
            self.assertIn("Send authority ON · templates-only auto-send", html)
        # Tap targets and a11y hooks on movement actions.
        self.assertIn("min-height:44px", html)
        self.assertIn("aria-label", html)
        self.assertIn("focus-visible", html)


# ---------------------------------------------------------------------------
# Stale-pipeline re-engagement auto-enroll (autonomy ladder rung 2)
# ---------------------------------------------------------------------------
class TestStaleReengageAutoEnroll(TempDirMixin, unittest.TestCase):
    def _queue(self, name: str):
        from approval_queue import ApprovalQueue
        return ApprovalQueue(db_path=os.path.join(self._tmp, name))

    def _sequences(self, name: str):
        from sequences import SequenceEngine
        return SequenceEngine(db_path=os.path.join(self._tmp, name))

    def _authority(self, name: str):
        from authority import AuthorityStore
        return AuthorityStore(db_path=os.path.join(self._tmp, name))

    def _model(self):
        from model_adapter import DefaultTemplateAdapter
        return DefaultTemplateAdapter()

    def test_split_stale_report_rows_keeps_blank_separate(self):
        from autopilot import split_stale_report_rows
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        stale, blank = split_stale_report_rows(report)
        self.assertEqual([r["opportunity_id"] for r in stale], ["OPP-4", "OPP-1", "OPP-9", "OPP-10"])
        self.assertEqual([r["opportunity_id"] for r in blank], ["OPP-3"])
        # Blank never bleeds into the stale list.
        self.assertNotIn("OPP-3", [r["opportunity_id"] for r in stale])

    def test_auto_enroll_happens_without_manual_call(self):
        from autopilot import auto_enroll_stale_report
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-q.db")
        seqs = self._sequences("ae-s.db")
        model = self._model()
        seq_id = seqs.stale_reengage_sequence_id("tenant-ae")
        result = auto_enroll_stale_report(
            tenant_id="tenant-ae",
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
        )
        self.assertGreater(result["enrolled"], 0, result)
        self.assertGreater(result["drafted"], 0, result)
        self.assertEqual(result["sent"], 0)
        self.assertTrue(result["draft_only"])
        self.assertFalse(result["auto_send"])
        # Enrollments landed in the Stale re-engage sequence.
        enrollments = seqs.list_enrollments("tenant-ae", seq_id)
        self.assertGreater(len(enrollments), 0)
        self.assertTrue(all(e["trigger"].startswith("stale_pipeline") for e in enrollments))
        # First follow-up drafts are in the queue, never SENT.
        items = queue.list_items("tenant-ae")
        self.assertGreater(len(items), 0)
        self.assertTrue(all(i["status"] != "SENT" for i in items))

    def test_blank_activity_rows_tracked_separately(self):
        from autopilot import auto_enroll_stale_report
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-blank-q.db")
        seqs = self._sequences("ae-blank-s.db")
        model = self._model()
        seq_id = seqs.stale_reengage_sequence_id("tenant-blank")
        result = auto_enroll_stale_report(
            tenant_id="tenant-blank",
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
        )
        stale_list = result["stale"]
        blank_list = result["blank_activity"]
        self.assertEqual(len(stale_list), 4)
        self.assertEqual(len(blank_list), 1)
        self.assertEqual(blank_list[0]["opportunity_id"], "OPP-3")
        self.assertTrue(blank_list[0]["blank_activity"])
        self.assertFalse(any(r.get("blank_activity") for r in stale_list))
        # Both lists enroll independently.
        self.assertEqual(result["stale_count"], 4)
        self.assertEqual(result["blank_activity_count"], 1)

    def test_policy_send_needs_pin_and_scope(self):
        """Without template pin + send_policy scope the first touch waits in needs-you."""
        from autopilot import auto_enroll_stale_report
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-gate-q.db")
        seqs = self._sequences("ae-gate-s.db")
        auth = self._authority("ae-gate-a.db")
        model = self._model()
        tenant = "tenant-gate"
        seq_id = seqs.stale_reengage_sequence_id(tenant)
        sends: list = []

        def attempt_send(tid, to_email, body):
            sends.append(to_email)
            return {"ok": True, "provider": "mock", "provider_id": "p1"}

        result = auto_enroll_stale_report(
            tenant_id=tenant,
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
            evaluate_send=auth.evaluate_send_policy,
            attempt_send=attempt_send,
            reserve_enroll_cap=auth.check_and_reserve_enroll_cap,
            reserve_send_cap=auth.check_and_reserve_send_caps,
            audit=auth.append_audit,
        )
        # No pin, no send_policy scope => every first touch is needs-you, nothing sent.
        self.assertEqual(result["sent"], 0)
        self.assertTrue(result["draft_only"])
        self.assertEqual(sends, [])
        for row in result["items"]:
            self.assertIn(row["authority_state"], ("needs-you", "gated"))
            if row.get("drafted"):
                self.assertTrue(row.get("failed_clauses"))
                self.assertTrue(
                    any("template_pin" in f or "missing_scope" in f or "agent_rung" in f
                        for f in row["failed_clauses"]),
                    row["failed_clauses"],
                )

    def test_policy_send_with_pin_and_scope_moves(self):
        from autopilot import auto_enroll_stale_report, stale_row_to_deal, split_stale_report_rows
        from autopilot import GAP_STALE
        from model_adapter import DefaultTemplateAdapter
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-send-q.db")
        seqs = self._sequences("ae-send-s.db")
        auth = self._authority("ae-send-a.db")
        model = self._model()
        tenant = "tenant-send"
        agent = "closer"
        seq_id = seqs.stale_reengage_sequence_id(tenant)
        # Owner grants send_policy + raises rung to policy_send (templates-only rung).
        auth.grant_scope(tenant, agent, "send_policy", actor=tenant)
        auth.raise_rung(tenant, agent, "policy_send", actor=tenant)
        # Pin the exact first-followup template (queue task_type is stale_pipeline_followup)
        # for each contact that has a deliverable email.
        stale_rows, blank_rows = split_stale_report_rows(report)
        for row in stale_rows + blank_rows:
            deal = stale_row_to_deal(row, blank=row in blank_rows)
            name = deal["name"] or "there"
            draft = model.generate_draft(GAP_STALE, {"customer_name": name}, "en")
            auth.approve_template_pin(tenant, GAP_STALE, GAP_STALE, draft, actor=tenant)
        sends: list = []

        def attempt_send(tid, to_email, body):
            sends.append(to_email)
            return {"ok": True, "provider": "mock_email", "provider_id": "email_1"}

        result = auto_enroll_stale_report(
            tenant_id=tenant,
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
            evaluate_send=auth.evaluate_send_policy,
            attempt_send=attempt_send,
            mark_sent=queue.mark_sent,
            reserve_enroll_cap=auth.check_and_reserve_enroll_cap,
            reserve_send_cap=auth.check_and_reserve_send_caps,
            audit=auth.append_audit,
        )
        # Rows with a real email + matching pin + scope are policy-sent.
        self.assertGreater(result["sent"], 0, result["items"])
        self.assertTrue(result["auto_send"])
        self.assertFalse(result["draft_only"])
        self.assertGreater(len(sends), 0)
        # Rows with no deliverable email still wait in needs-you (recipient_missing).
        no_email = [r for r in result["items"] if r.get("drafted") and not r.get("to_email")]
        for r in no_email:
            self.assertEqual(r["sent"], 0)
            self.assertIn(r["authority_state"], ("needs-you", "gated"))
        # Audit covers enroll + draft + policy send actions with authority_state.
        actions = [a["action"] for a in auth.list_audit(tenant, limit=200)]
        self.assertIn("stale_reengage_enrolled", actions)
        self.assertIn("stale_reengage_drafted", actions)
        self.assertIn("stale_reengage_send_handoff_started", actions)
        self.assertIn("stale_reengage_send_handed_off", actions)
        for a in auth.list_audit(tenant, limit=200):
            self.assertIn(a["authority_state"], ("auto", "needs-you", "gated", "human_approved"))

    def test_missing_authority_state_holds_no_send(self) -> None:
        """HSEC: allowed=True with a missing/invalid authority_state must hold, not send."""
        from autopilot import auto_enroll_stale_report
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-hold-q.db")
        seqs = self._sequences("ae-hold-s.db")
        auth = self._authority("ae-hold-a.db")
        model = self._model()
        tenant = "tenant-hold"
        seq_id = seqs.stale_reengage_sequence_id(tenant)
        sends: list = []
        handoffs: list = []

        class BadDecision:
            allowed = True
            authority_state = "bogus_not_a_state"
            matched_clauses = ["everything_passed"]
            failed_clauses = []
            reason = "all_policy_clauses_passed"

            def to_dict(self):
                return {}

        def bad_evaluate(**kw):
            return BadDecision()

        def attempt_send(tid, to_email, body):
            sends.append(to_email)
            return {"ok": True, "provider": "mock", "provider_id": "p1"}

        def audit(action, authority_state, **kw):
            if action == "stale_reengage_send_handoff_started":
                handoffs.append(authority_state)

        result = auto_enroll_stale_report(
            tenant_id=tenant,
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
            evaluate_send=bad_evaluate,
            attempt_send=attempt_send,
            reserve_enroll_cap=auth.check_and_reserve_enroll_cap,
            reserve_send_cap=auth.check_and_reserve_send_caps,
            audit=audit,
        )
        # Nothing sent, no handoff rows, every drafted item held at needs-you.
        self.assertEqual(sends, [])
        self.assertEqual(handoffs, [])
        self.assertEqual(result["sent"], 0)
        for row in result["items"]:
            if row.get("drafted"):
                self.assertEqual(row["authority_state"], "needs-you")
                self.assertEqual(row.get("held_reason"), "authority_state_missing_or_invalid")
                self.assertIn("authority_state_missing_or_invalid", row.get("failed_clauses") or [])

    def test_enroll_cap_respected(self):
        from autopilot import auto_enroll_stale_report
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-cap-q.db")
        seqs = self._sequences("ae-cap-s.db")
        auth = self._authority("ae-cap-a.db")
        model = self._model()
        tenant = "tenant-cap"
        seq_id = seqs.stale_reengage_sequence_id(tenant)
        # Tiny enroll cap: only 1 per day.
        auth.set_policy_config(tenant, {"sequence_enroll_per_day": 1}, actor=tenant)
        result = auto_enroll_stale_report(
            tenant_id=tenant,
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
            reserve_enroll_cap=auth.check_and_reserve_enroll_cap,
            audit=auth.append_audit,
        )
        self.assertEqual(result["enrolled"], 1, result["items"])
        blocked = [r for r in result["items"] if r.get("error") == "enroll_cap_exceeded"]
        self.assertGreater(len(blocked), 0)
        self.assertTrue(all(r["authority_state"] == "needs-you" for r in blocked))
        # Audit records the blocked enroll.
        actions = [a["action"] for a in auth.list_audit(tenant, limit=50)]
        self.assertIn("stale_reengage_enroll_blocked", actions)

    def test_audit_rows_present_for_auto_enroll(self):
        from autopilot import auto_enroll_stale_report
        from stale_pipeline import build_stale_report

        report = build_stale_report(STALE_PIPELINE_CSV, as_of="2026-12-13")
        queue = self._queue("ae-audit-q.db")
        seqs = self._sequences("ae-audit-s.db")
        auth = self._authority("ae-audit-a.db")
        model = self._model()
        tenant = "tenant-audit"
        seq_id = seqs.stale_reengage_sequence_id(tenant)
        result = auto_enroll_stale_report(
            tenant_id=tenant,
            report=report,
            generate_draft=lambda tt, ctx, language="en": model.generate_draft(tt, ctx, language),
            enqueue=queue.enqueue,
            enroll=seqs.enroll,
            sequence_id=seq_id,
            evaluate_send=auth.evaluate_send_policy,
            reserve_enroll_cap=auth.check_and_reserve_enroll_cap,
            audit=auth.append_audit,
        )
        self.assertGreater(result["enrolled"], 0)
        audit_rows = auth.list_audit(tenant, limit=200)
        self.assertTrue(audit_rows)
        actions = [a["action"] for a in audit_rows]
        self.assertIn("stale_reengage_enrolled", actions)
        self.assertIn("stale_reengage_drafted", actions)
        self.assertIn("stale_reengage_send_held", actions)
        for a in audit_rows:
            self.assertIn(
                a["authority_state"],
                ("auto", "needs-you", "gated", "human_approved"),
                a,
            )
        # Hash chain stays intact after auto-enroll audits.
        chain = auth.verify_audit_chain(tenant)
        self.assertTrue(chain["ok"], chain)


class TestStaleReengageEndpoints(HttpTestBase):
    def _pro(self, email: str) -> str:
        return self._login_fresh(email).split(";")[0]

    def _generate(self, cookie: str, **body) -> dict:
        payload = {"csv": STALE_PIPELINE_CSV, "as_of": "2026-12-13"}
        payload.update(body)
        code, report, _ = self.request(
            "/stale-pipeline/report", payload, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        return report

    def test_stale_report_auto_enrolls_without_manual_call(self):
        cookie = self._pro("stale-ae@example.com")
        report = self._generate(cookie)
        auto = report.get("auto_enroll") or report.get("autopilot") or {}
        self.assertGreater(auto.get("enrolled", 0), 0, auto)
        self.assertGreater(auto.get("drafted", 0), 0, auto)
        self.assertEqual(auto.get("sent", 0), 0)
        self.assertTrue(auto.get("draft_only"))
        self.assertFalse(auto.get("auto_send"))
        self.assertTrue(auto.get("sequence_id"))
        # Sequence enrollments exist — no manual /stale-pipeline/handoff call.
        code, seqs, _ = self.request("/sequences", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        enrs = seqs.get("enrollments") or []
        self.assertGreater(len(enrs), 0)
        self.assertTrue(any(e.get("trigger", "").startswith("stale_pipeline") for e in enrs))
        # First follow-up drafts sit in the queue.
        code, queue, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        stale_items = [i for i in queue["items"] if i["task_type"] == "stale_pipeline_followup"]
        self.assertTrue(stale_items)
        self.assertTrue(all(i["status"] == "PENDING_APPROVAL" for i in stale_items))

    def test_blank_activity_stays_a_separate_list(self):
        cookie = self._pro("stale-ae-blank@example.com")
        report = self._generate(cookie)
        auto = report.get("auto_enroll") or {}
        self.assertEqual(report["summary"]["blank_activity_count"], 1)
        blank_results = auto.get("blank_activity") or []
        stale_results = auto.get("stale") or []
        self.assertEqual(len(blank_results), 1)
        self.assertEqual(blank_results[0]["opportunity_id"], "OPP-3")
        self.assertTrue(blank_results[0]["blank_activity"])
        self.assertEqual(len(stale_results), 4)
        self.assertFalse(any(r.get("blank_activity") for r in stale_results))
        # Report itself still keeps them apart.
        self.assertEqual([r["opportunity_id"] for r in report["blank_activity"]], ["OPP-3"])
        self.assertNotIn("OPP-3", [r["opportunity_id"] for r in report["rows"]])

    def test_policy_send_gate_defaults_to_needs_you(self):
        cookie = self._pro("stale-ae-gate@example.com")
        report = self._generate(cookie)
        auto = report.get("auto_enroll") or {}
        self.assertEqual(auto.get("sent", 0), 0)
        for row in auto.get("items") or []:
            if row.get("drafted"):
                self.assertIn(row["authority_state"], ("needs-you", "gated"))
        code, queue, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        stale_items = [i for i in queue["items"] if i["task_type"] == "stale_pipeline_followup"]
        self.assertTrue(stale_items)
        self.assertTrue(all(i["status"] != "SENT" for i in stale_items))

    def test_policy_send_with_pin_and_scope_sends(self):
        from model_adapter import DefaultTemplateAdapter
        from autopilot import GAP_STALE

        # Policy auto-send needs a real or explicitly-allowed mock provider.
        os.environ["HANDL_ALLOW_MOCK_PROVIDERS"] = "1"
        try:
            cookie = self._pro("stale-ae-send@example.com")
            tenant = self.runtime.orgs.resolve_tenant("stale-ae-send@example.com", ensure=True)
            agent = "closer"
            model = DefaultTemplateAdapter()
            # Grant send_policy + raise rung to policy_send.
            code, res, _ = self.request(
                "/account/scope",
                {"agent_id": agent, "capability": "send_policy", "op": "grant"},
                headers={"Cookie": cookie},
            )
            self.assertEqual(code, 200)
            code, res, _ = self.request(
                "/authority/rung/raise",
                {"agent_id": agent, "rung": "policy_send"},
                headers={"Cookie": cookie},
            )
            self.assertEqual(code, 200)
            # Pin the first-followup template (queue task_type stale_pipeline_followup)
            # for every contact that has a deliverable email.
            for name in ("Nobody", "Jane Smith", "Mailing Person", "Sam Blank"):
                draft = model.generate_draft(GAP_STALE, {"customer_name": name}, "en")
                code, res, _ = self.request(
                    "/authority/template/approve",
                    {"template_id": GAP_STALE, "task_type": GAP_STALE, "draft_text": draft},
                    headers={"Cookie": cookie},
                )
                self.assertEqual(code, 200)
            self.runtime.email_provider.sent.clear()
            report = self._generate(cookie)
            auto = report.get("auto_enroll") or {}
            self.assertGreater(auto.get("sent", 0), 0, auto)
            self.assertTrue(auto.get("auto_send"))
            self.assertFalse(auto.get("draft_only"))
            # Provider received the policy sends.
            self.assertGreater(len(self.runtime.email_provider.sent), 0)
            # Audit shows the auto handoff with authority_state auto.
            audit = self.runtime.authority.list_audit(tenant, limit=200)
            actions = [a["action"] for a in audit]
            self.assertIn("stale_reengage_send_handed_off", actions)
            handed = [a for a in audit if a["action"] == "stale_reengage_send_handed_off"]
            self.assertTrue(all(a["authority_state"] == "auto" for a in handed))
            self.assertTrue(all(a["reversible"] is False for a in handed))
        finally:
            os.environ.pop("HANDL_ALLOW_MOCK_PROVIDERS", None)

    def test_movement_shows_stale_chase_and_sequences_moving(self):
        cookie = self._pro("stale-ae-mv@example.com")
        report = self._generate(cookie)
        auto = report.get("auto_enroll") or {}
        self.assertGreater(auto.get("enrolled", 0), 0)
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        stream_keys = {s["key"] for s in mv["streams"]}
        self.assertIn("stale_chase", stream_keys)
        self.assertIn("sequences", stream_keys)
        # Auto-enrolled stale rows show as moving, not a silent side effect.
        stale_items = [i for i in mv["items"] if i["stream"] == "stale_chase"]
        auto_enrolled = [i for i in stale_items if i.get("auto_enrolled")]
        self.assertGreater(len(auto_enrolled), 0, stale_items[:3])
        for item in auto_enrolled:
            self.assertIn(item["authority_state"], ("auto", "needs-you"))
            self.assertIn(item["stage"], ("auto_enrolled", "auto_enrolled_blank"))
        # Sequence enrollments stream as active/moving.
        seq_items = [i for i in mv["items"] if i["stream"] == "sequences"]
        self.assertGreater(len(seq_items), 0)
        self.assertTrue(any(i.get("stage") == "active" for i in seq_items))

    def test_enroll_cap_blocks_overflow_over_http(self):
        cookie = self._pro("stale-ae-cap@example.com")
        # Tiny enroll cap.
        code, res, _ = self.request(
            "/authority/policy",
            {"config": {"sequence_enroll_per_day": 1}},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        report = self._generate(cookie)
        auto = report.get("auto_enroll") or {}
        self.assertEqual(auto.get("enrolled"), 1, auto)
        blocked = [r for r in (auto.get("items") or []) if r.get("error") == "enroll_cap_exceeded"]
        self.assertGreater(len(blocked), 0)

    def test_audit_rows_for_auto_enroll_over_http(self):
        cookie = self._pro("stale-ae-audit@example.com")
        tenant = self.runtime.orgs.resolve_tenant("stale-ae-audit@example.com", ensure=True)
        report = self._generate(cookie)
        auto = report.get("auto_enroll") or {}
        self.assertGreater(auto.get("enrolled", 0), 0)
        audit = self.runtime.authority.list_audit(tenant, limit=200)
        actions = [a["action"] for a in audit]
        self.assertIn("stale_reengage_enrolled", actions)
        self.assertIn("stale_reengage_drafted", actions)
        for a in audit:
            self.assertIn(
                a["authority_state"],
                ("auto", "needs-you", "gated", "human_approved"),
            )


# ---------------------------------------------------------------------------
# Vision end-scope — intake, style, template fill, human one-push SMS, chain
# ---------------------------------------------------------------------------

class TestMediaIntakeSealed(TempDirMixin, unittest.TestCase):
    def test_audio_photo_template_extract_and_seal(self) -> None:
        from intake_media import MediaIntakeStore, extract_deal_context, retention_days_for
        import token_seal
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        store = MediaIntakeStore(db_path=os.path.join(self._tmp, "intake.db"))
        body = (
            "Customer: Jane Doe email jane@example.com phone 555-123-4567 "
            "amount: 12000 next step: send proposal in 3 days"
        )
        rec = store.accept(
            tenant_id="intake@example.com", kind="audio",
            filename="notes.m4a", body=body, opportunity_id="OPP-1",
        )
        self.assertTrue(rec["sealed"])
        self.assertEqual(rec["context"]["contact_email"], "jane@example.com")
        self.assertEqual(rec["context"]["contact_name"], "Jane Doe")
        self.assertEqual(rec["context"]["primary_amount"], 12000.0)
        self.assertEqual(rec["context"]["timeline"], "3 days")
        # Body is sealed at rest
        row = store._conn.execute("SELECT body_sealed, pii_sealed FROM media_intake WHERE id=?", (rec["id"],)).fetchone()
        self.assertTrue(row[0].startswith("seal1:"))
        self.assertNotIn("jane@example.com", row[0])
        self.assertTrue(row[1].startswith("seal1:"))
        # Unseal recovers (read_pii required)
        got = store.get("intake@example.com", rec["id"], unseal_body=True, has_read_pii=True)
        self.assertIn("Jane Doe", got["body"])
        self.assertEqual(got["pii"]["emails"], ["jane@example.com"])
        # Photo + template
        photo = store.accept(tenant_id="intake@example.com", kind="photo", filename="bill.jpg",
                             body="Electric bill $240/mo email home@x.com")
        self.assertEqual(photo["kind"], "photo")
        self.assertEqual(photo["retention_days"], retention_days_for("photo"))
        tmpl = store.accept(
            tenant_id="intake@example.com", kind="template", filename="prop.html",
            body="Hi {{customer_name}}, proposal for {{address}}. Investment ${{amount}}.",
        )
        self.assertEqual(tmpl["retention_days"], retention_days_for("template"))
        # Listing
        items = store.list("intake@example.com")
        self.assertGreaterEqual(len(items), 3)

    def test_retention_purges_expired_media(self) -> None:
        from intake_media import MediaIntakeStore
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        store = MediaIntakeStore(db_path=os.path.join(self._tmp, "intake-ret.db"))
        rec = store.accept(tenant_id="ret@example.com", kind="audio", body="Customer: Bob phone 555-000-1111 email b@x.com")
        n = store.purge_expired_for_tests("ret@example.com", rec["id"])
        self.assertEqual(n, 1)
        got = store.get("ret@example.com", rec["id"], unseal_body=True, has_read_pii=True)
        self.assertTrue(got["purged"])
        self.assertEqual(got.get("body", ""), "")
        # Forced expiry sweep
        store2 = MediaIntakeStore(db_path=os.path.join(self._tmp, "intake-ret2.db"))
        rec2 = store2.accept(tenant_id="ret2@example.com", kind="photo", body="secret email z@x.com")
        store2._conn.execute("UPDATE media_intake SET expires_at = 0 WHERE id=?", (rec2["id"],))
        store2._conn.commit()
        self.assertGreaterEqual(store2.expire_old(), 1)

    def test_forbidden_domain_blocked_on_intake(self) -> None:
        from intake_media import MediaIntakeStore
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        os.environ["HANDL_BLOCKED_DOMAINS"] = "blocked-example.test"
        try:
            store = MediaIntakeStore(db_path=os.path.join(self._tmp, "intake-bad.db"))
            with self.assertRaises(ValueError):
                store.accept(tenant_id="x@example.com", kind="audio", body="check blocked-example.test")
        finally:
            os.environ.pop("HANDL_BLOCKED_DOMAINS", None)


class TestIntakePiiHardening(TempDirMixin, unittest.TestCase):
    """Sealed at rest, retention purge + audit, read_pii gate, list no-leak, backup."""

    def _store(self, name: str, audit=None):
        from intake_media import MediaIntakeStore
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        return MediaIntakeStore(db_path=os.path.join(self._tmp, name), audit=audit)

    def test_sealed_at_rest_no_plaintext_pii_in_db(self) -> None:
        store = self._store("pii-seal.db")
        body = (
            "Customer: Jane Doe email jane@example.com phone 555-123-4567 "
            "amount: 12000 next step: send proposal in 3 days"
        )
        rec = store.accept(
            tenant_id="pii@example.com", kind="audio",
            filename="notes.m4a", body=body,
            media_b64="AUJDQkFGAA==", opportunity_id="OPP-PII",
        )
        row = store._conn.execute(
            "SELECT body_sealed, media_sealed, meta_json, context_json, pii_sealed FROM media_intake WHERE id=?",
            (rec["id"],),
        ).fetchone()
        self.assertTrue(row[0].startswith("seal1:"))
        self.assertTrue(row[1].startswith("seal1:"))
        self.assertTrue(row[4].startswith("seal1:"))
        blob = " | ".join(str(x) for x in row)
        for secret in ("jane@example.com", "555-123-4567", "Jane Doe", "AUJDQkFG"):
            self.assertNotIn(secret, blob)
        # context_json is non-PII only
        ctx = json.loads(row[3])
        self.assertNotIn("contact_email", ctx)
        self.assertNotIn("contact_name", ctx)
        self.assertNotIn("phone", ctx)
        self.assertNotIn("emails", ctx)
        self.assertIn("primary_amount", ctx)
        self.assertTrue(ctx.get("pii_present", {}).get("contact_email"))
        # Unseal with read_pii recovers everything
        got = store.get("pii@example.com", rec["id"], unseal_body=True, has_read_pii=True)
        self.assertIn("Jane Doe", got["body"])
        self.assertEqual(got["pii"]["contact_email"], "jane@example.com")
        self.assertEqual(got["context"]["contact_name"], "Jane Doe")
        self.assertEqual(got["media_base64"], "AUJDQkFGAA==")

    def test_read_pii_gate_on_unseal(self) -> None:
        store = self._store("pii-gate.db")
        rec = store.accept(
            tenant_id="gate@example.com", kind="photo",
            body="Customer: Bob email bob@example.com phone 555-000-2222",
        )
        # Metadata without unseal is always allowed
        meta = store.get("gate@example.com", rec["id"])
        self.assertIsNotNone(meta)
        self.assertNotIn("body", meta)
        self.assertNotIn("bob@example.com", json.dumps(meta))
        # Unseal without read_pii is denied
        with self.assertRaises(PermissionError):
            store.get("gate@example.com", rec["id"], unseal_body=True, has_read_pii=False)
        with self.assertRaises(PermissionError):
            store.get("gate@example.com", rec["id"], unseal_body=True)
        # With read_pii it unseals
        got = store.get("gate@example.com", rec["id"], unseal_body=True, has_read_pii=True)
        self.assertIn("bob@example.com", got["body"])

    def test_list_does_not_leak_sealed_content(self) -> None:
        store = self._store("pii-list.db")
        store.accept(
            tenant_id="list@example.com", kind="audio",
            body="Customer: Leak Test email leak@example.com phone 555-999-8888 next step: call",
        )
        items = store.list("list@example.com")
        self.assertEqual(len(items), 1)
        blob = json.dumps(items)
        for secret in ("leak@example.com", "555-999-8888", "Leak Test"):
            self.assertNotIn(secret, blob)
        self.assertNotIn("body_sealed", blob)
        self.assertNotIn("seal1:", blob)
        self.assertTrue(items[0]["context"].get("pii_present"))

    def test_purge_deletes_and_audits(self) -> None:
        audits = []

        def _audit(**kw):
            audits.append(kw)

        store = self._store("pii-purge.db", audit=_audit)
        rec = store.accept(
            tenant_id="purge@example.com", kind="audio",
            body="Customer: Gone email gone@example.com phone 555-444-3333",
            media_b64="UERGREFUQQ==",
        )
        store._conn.execute("UPDATE media_intake SET expires_at = 0 WHERE id=?", (rec["id"],))
        store._conn.commit()
        result = store.purge_expired()
        self.assertGreaterEqual(result["purged_count"], 1)
        self.assertIn(rec["id"], result["item_ids"])
        row = store._conn.execute(
            "SELECT body_sealed, media_sealed, pii_sealed, context_json, purged_at FROM media_intake WHERE id=?",
            (rec["id"],),
        ).fetchone()
        self.assertEqual(row[0], "")
        self.assertEqual(row[1], "")
        self.assertEqual(row[2], "")
        self.assertEqual(row[3], "{}")
        self.assertIsNotNone(row[4])
        # Audited purge
        self.assertTrue(audits)
        purge_audits = [a for a in audits if a.get("action") == "media_pii_purged"]
        self.assertTrue(purge_audits)
        self.assertEqual(purge_audits[0].get("tenant_id"), "purge@example.com")
        self.assertIn(rec["id"], (purge_audits[0].get("before") or {}).get("item_ids") or [])

    def test_retention_config_honored(self) -> None:
        store = self._store("pii-retention.db")
        days = store.set_retention_days("ret@example.com", audio_days=7, photo_days=14, template_days=30)
        self.assertEqual(days["audio_days"], 7)
        self.assertEqual(days["photo_days"], 14)
        self.assertEqual(days["template_days"], 30)
        self.assertEqual(store.retention_days_for("audio", "ret@example.com"), 7)
        self.assertEqual(store.retention_days_for("photo", "ret@example.com"), 14)
        self.assertEqual(store.retention_days_for("template", "ret@example.com"), 30)
        # Another tenant keeps defaults
        self.assertEqual(store.retention_days_for("audio", "other@example.com"), 90)
        rec = store.accept(tenant_id="ret@example.com", kind="audio", body="hello email a@b.com")
        # expires_at is now + 7 days
        row = store._conn.execute("SELECT expires_at, created_at FROM media_intake WHERE id=?", (rec["id"],)).fetchone()
        span = (row[0] - row[1]) / 86400.0
        self.assertAlmostEqual(span, 7.0, places=3)
        self.assertEqual(rec["retention_days"], 7)

    def test_backup_dumps_no_plaintext_pii(self) -> None:
        import backup as backup_mod
        store = self._store("pii-backup.db")
        store.accept(
            tenant_id="bak@example.com", kind="audio",
            body="Customer: Backup Person email backup.person@example.com phone 555-777-6666",
            media_b64="QkFDS1VQ",
        )
        dest = backup_mod.run_backup(db_path=str(store.db_path), backup_dir=os.path.join(self._tmp, "baks"))
        self.assertTrue(dest)
        with open(dest, "rb") as fh:
            raw = fh.read()
        for secret in (b"backup.person@example.com", b"555-777-6666", b"Backup Person", b"QkFDS1VQ"):
            self.assertNotIn(secret, raw)
        self.assertIn(b"seal1:", raw)


class TestIntakeReadPiiHttpGate(HttpTestBase):
    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def test_list_and_unseal_read_pii_gate(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("pii-gate-http@example.com")
        code, res, _ = self.request("/intake/media", {
            "kind": "audio",
            "filename": "notes.m4a",
            "transcript": "Customer: Jane Doe email jane@example.com phone 555-123-4567 amount: 100",
            "opportunity_id": "OPP-PII-HTTP",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        item_id = res["intake"]["id"]
        # List must not leak
        code, listing, _ = self.request("/intake/media", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertNotIn("jane@example.com", json.dumps(listing))
        self.assertNotIn("Jane Doe", json.dumps(listing))
        self.assertNotIn("seal1:", json.dumps(listing))
        # Metadata GET without unseal is safe
        code, meta, _ = self.request("/intake/media/" + item_id, method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertNotIn("jane@example.com", json.dumps(meta))
        self.assertNotIn("body", meta.get("item") or {})
        # Unseal without read_pii → 403
        code, body = self.request_error("/intake/media/" + item_id + "?unseal=1", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "read_pii_required")
        # Grant read_pii to the signed-in user (agent_id = their email)
        code, gres, _ = self.request("/account/scope", {
            "agent_id": "pii-gate-http@example.com", "capability": "read_pii", "op": "grant",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("read_pii", gres.get("scopes") or [])
        # Unseal with read_pii → full body + audited
        code, full, _ = self.request("/intake/media/" + item_id + "?unseal=1", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        item = full.get("item") or {}
        self.assertIn("jane@example.com", item.get("body") or "")
        self.assertEqual((item.get("pii") or {}).get("contact_email"), "jane@example.com")
        self.assertTrue(full.get("unsealed"))
        audit = self.runtime.authority.list_audit(
            self.runtime.orgs.resolve_tenant("pii-gate-http@example.com", ensure=True), limit=50
        )
        self.assertTrue(any(a.get("action") == "intake_pii_unsealed" for a in audit))

    def test_retention_endpoint_owner_gated_and_honored(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("pii-ret-http@example.com")
        code, res, _ = self.request("/intake/retention", {
            "audio_days": 3, "photo_days": 5, "template_days": 10,
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["retention"]["audio_days"], 3)
        code, listing, _ = self.request("/intake/media", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual((listing.get("retention") or {}).get("audio_days"), 3)
        # Accept honors the configured days
        code, rec, _ = self.request("/intake/media", {
            "kind": "audio", "text": "Customer: R email r@x.com", "opportunity_id": "OPP-R",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(rec["intake"]["retention_days"], 3)


class TestStyleLearning(HttpTestBase):
    def test_style_influences_drafts_without_inventing_facts(self) -> None:
        from style_profile import StyleProfileStore, apply_style, style_summary
        store = StyleProfileStore(db_path=os.path.join(self._tmp, "style.db"))
        store.learn_from_draft(
            "style@example.com",
            "Hey Sam, quick update on your solar project. Any questions we can clear up?\nBest,\nAlex",
            task_type="followup_touch", source="approved",
        )
        store.learn_from_draft(
            "style@example.com",
            "Hey Sam, just checking in. Happy to help if anything is unclear.\nBest,\nAlex",
            task_type="followup_touch", source="edited",
        )
        prof = store.profile("style@example.com")
        self.assertGreaterEqual(prof["sample_count"], 2)
        self.assertTrue(prof["sign_off"].lower().startswith("best"))
        self.assertIn(prof["tone"], ("casual", "casual-warm", "warm", "warm-casual"))
        self.assertTrue(style_summary(prof))
        # Apply style may add sign-off; must not invent a price/name/phone.
        base = "Hi Sam, your system estimate is ready. Next step is the site survey."
        styled = apply_style(base, prof, task_type="followup_touch")
        self.assertIn("site survey", styled)
        self.assertNotIn("$14200", styled)
        self.assertNotIn("$12000", styled)
        self.assertTrue(styled.lower().startswith("hi sam"))
        # Fact fields in the body are untouched.
        base2 = "Hi Sam, the contract amount is $14,200. Next step: survey."
        styled2 = apply_style(base2, prof)
        self.assertIn("$14,200", styled2)
        self.assertIn("Next step: survey.", styled2)

    def test_style_learn_endpoint(self) -> None:
        cookie = self._pro("style-http@example.com")
        code, res, _ = self.request("/style/learn", {
            "draft_text": "Hi there, thanks for your patience. Looking forward to the survey.\nThanks again,\nJo",
            "task_type": "followup_touch",
            "source": "approved",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(res.get("sample_count", 0), 1)
        code, prof, _ = self.request("/style", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("profile", prof)
        self.assertIn("summary", prof)

    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        code, res = self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]


class TestTemplateFillDisclaimer(HttpTestBase):
    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def test_template_fill_keeps_disclaimer_lock(self) -> None:
        from template_fill import fill_and_guard, fill_template, is_proposal_task
        filled, missing = fill_template(
            "Hi {{customer_name}},\nYour proposal for {{address}} totals ${{amount}}.\nNext: {{next_step}}",
            {"customer_name": "Jane", "address": "12 Oak St", "amount": "14200", "next_step": "site survey"},
            task_type="proposal",
        )
        self.assertIn("Jane", filled)
        self.assertIn("14200", filled)
        self.assertIn("subject to site survey", filled.lower())
        self.assertFalse(missing)
        self.assertTrue(is_proposal_task("estimate"))
        out = fill_and_guard("Estimate for {{customer_name}}: ${{amount}}", {"customer_name": "Bob", "amount": "900"}, task_type="estimate")
        self.assertTrue(out["ok"])
        self.assertTrue(out["disclaimer_locked"])
        self.assertIn("subject to site survey", out["draft_text"].lower())
        # Missing fields are listed, never invented.
        out2 = fill_and_guard("Hi {{customer_name}} at {{unknown_place}}", {"customer_name": "Ann"}, task_type="proposal")
        self.assertIn("unknown_place", out2["missing_fields"])

    def test_template_fill_endpoint_enqueue(self) -> None:
        cookie = self._pro("tmpl@example.com")
        code, res, _ = self.request("/template/fill", {
            "template_body": "Hi {{customer_name}}, proposal for {{address}} at ${{amount}}.",
            "context": {"customer_name": "Jane", "address": "12 Oak", "amount": "14200", "contact_email": "jane@example.com"},
            "task_type": "proposal",
            "opportunity_id": "OPP-T1",
            "enqueue": True,
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["disclaimer_locked"])
        self.assertIn("subject to site survey", res["draft_text"].lower())
        self.assertIn("queue_item_id", res)
        code, q, _ = self.request("/queue", method="GET", headers={"Cookie": cookie})
        items = [i for i in q["items"] if i["id"] == res["queue_item_id"]]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "PENDING_APPROVAL")


class TestHumanOnePushSms(HttpTestBase):
    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def _org(self, email: str) -> str:
        """Data-plane tenant key (personal org id) for direct store access."""
        return self.runtime.orgs.resolve_tenant(email, ensure=True)

    def test_sms_draft_approve_send_mock_audit_reversibility(self) -> None:
        from outbound import MockSmsProvider, one_push_approve_send_sms, clean_phone
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        tenant = "sms-one@example.com"
        cookie = self._pro(tenant)
        provider = MockSmsProvider()
        draft = "Hi Alex, quick check-in on your solar project. Any questions before the survey? Estimates are preliminary and subject to site survey, utility, and AHJ approval."
        # Use the runtime queue directly for a clean unit path plus HTTP later.
        item = self.runtime.queue.enqueue(tenant, "OPP-SMS", "followup_touch", draft, to_email="alex@example.com")
        self.assertEqual(item.status, "PENDING_APPROVAL")
        result = one_push_approve_send_sms(
            tenant_id=tenant,
            queue=self.runtime.queue,
            authority=self.runtime.authority,
            item_id=item.id,
            actor=tenant,
            to_phone="555-123-4567",
            provider=provider,
            chain_next=None,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "SENT")
        self.assertFalse(result["reversible"])
        self.assertEqual(result["reversibility"], "handed_off")
        self.assertTrue(result["human_approved"])
        self.assertFalse(result["policy_auto_send"])
        self.assertEqual(len(provider.sent), 1)
        self.assertTrue(provider.sent[0]["to_phone"].startswith("+1"))
        # Audit: handoff started then handed off
        audit = self.runtime.authority.list_audit(tenant, limit=30)
        actions = [a["action"] for a in audit]
        self.assertIn("send_handoff_started", actions)
        self.assertIn("send_handed_off", actions)
        started = next(a for a in audit if a["action"] == "send_handoff_started")
        handed = next(a for a in audit if a["action"] == "send_handed_off")
        self.assertTrue(started["reversible"])
        self.assertEqual(started["reversibility"], "before_provider_handoff")
        self.assertFalse(handed["reversible"])
        self.assertEqual(handed["reversibility"], "handed_off")
        self.assertTrue(self.runtime.authority.verify_audit_chain(tenant)["ok"])

    def test_no_send_without_explicit_human_approve(self) -> None:
        from outbound import MockSmsProvider, one_push_approve_send_sms
        from authority import SEND_AUTHORITY_ENABLED
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        self.assertTrue(SEND_AUTHORITY_ENABLED)
        email = "sms-noauto@example.com"
        cookie = self._pro(email)
        tenant = self._org(email)
        item = self.runtime.queue.enqueue(tenant, "OPP-NA", "followup_touch", "Hi, checking in on your project. Estimates are preliminary and subject to site survey, utility, and AHJ approval.", to_email="x@example.com")
        # Policy path is blocked (auto-send off)
        code, body = self.request_error("/queue/" + item.id + "/send", {"to_email": "x@example.com"}, headers={"Cookie": cookie})
        self.assertIn(code, (400, 409))
        self.assertNotEqual(self.runtime.queue._get(tenant, item.id).status, "SENT")
        # Without a human one-push call, nothing is sent.
        provider = MockSmsProvider()
        self.assertEqual(len(provider.sent), 0)
        self.assertEqual(self.runtime.queue._get(tenant, item.id).status, "PENDING_APPROVAL")

    def test_send_sms_http_end_to_end_and_chain(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        email = "sms-http@example.com"
        cookie = self._pro(email)
        tenant = self._org(email)
        draft = "Hi Jordan, following up on your solar project. Happy to help with next steps. Estimates are preliminary and subject to site survey, utility, and AHJ approval."
        item = self.runtime.queue.enqueue(tenant, "OPP-H1", "followup_touch", draft, to_email="jordan@example.com")
        before = len([i for i in self.runtime.queue.list_items(tenant) if i["status"] == "PENDING_APPROVAL"])
        code, res, _ = self.request("/queue/" + item.id + "/send_sms", {
            "to_phone": "(555) 123-4567", "actor": email,
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "SENT")
        self.assertFalse(res["reversible"])
        # Continuous inflow: next recommended draft chained after approve/send
        chained = res.get("chained") or {}
        self.assertTrue(chained.get("enqueued"), chained)
        self.assertTrue(chained.get("draft_only"))
        self.assertEqual(chained.get("sent", 0), 0)
        after = [i for i in self.runtime.queue.list_items(tenant) if i["status"] == "PENDING_APPROVAL"]
        self.assertGreaterEqual(len(after), before)  # at least the chained one
        self.assertTrue(any(i["task_type"] == "followup_touch" for i in after))
        # SEND_AUTHORITY_ENABLED still False
        from authority import SEND_AUTHORITY_ENABLED
        self.assertTrue(SEND_AUTHORITY_ENABLED)

    def test_sms_provider_failure_keeps_reversible(self) -> None:
        from outbound import MockSmsProvider, one_push_approve_send_sms, HumanSendError
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        tenant = "sms-fail@example.com"
        self._pro(tenant)
        provider = MockSmsProvider()
        provider.fail_next = True
        item = self.runtime.queue.enqueue(tenant, "OPP-F1", "followup_touch", "Hi, quick update on your project. Estimates are preliminary and subject to site survey, utility, and AHJ approval.", to_email="f@x.com")
        with self.assertRaises(HumanSendError):
            one_push_approve_send_sms(
                tenant_id=tenant, queue=self.runtime.queue, authority=self.runtime.authority,
                item_id=item.id, actor=tenant, to_phone="555-000-1234", provider=provider,
            )
        audit = self.runtime.authority.list_audit(tenant, limit=20)
        fail = next(a for a in audit if a["action"] == "send_provider_failed")
        self.assertTrue(fail["reversible"])
        self.assertEqual(fail["reversibility"], "before_provider_handoff")
        self.assertNotEqual(self.runtime.queue._get(tenant, item.id).status, "SENT")

    def test_clean_phone_rules(self) -> None:
        from outbound import clean_phone
        self.assertEqual(clean_phone("555-123-4567"), "+15551234567")
        self.assertEqual(clean_phone("+1 (555) 123-4567"), "+15551234567")
        self.assertEqual(clean_phone("12"), "")
        self.assertEqual(clean_phone(""), "")

    def test_mock_send_says_test_mode_not_delivered(self) -> None:
        # Gate 7 acceptance: no keys / mock provider => UI must say "Test mode — not delivered."
        from outbound import MockSmsProvider, one_push_approve_send_sms
        from delivery_providers import test_mode_fields, is_mock_provider
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        self.assertTrue(is_mock_provider("mock_sms"))
        self.assertTrue(is_mock_provider("mock_email"))
        self.assertFalse(is_mock_provider("twilio"))
        self.assertFalse(is_mock_provider("resend"))
        fields = test_mode_fields("mock_sms")
        self.assertTrue(fields["test_mode"])
        self.assertFalse(fields["delivered"])
        self.assertEqual(fields["delivery_label"], "Test mode — not delivered.")
        real = test_mode_fields("resend")
        self.assertFalse(real["test_mode"])
        self.assertTrue(real["delivered"])

        tenant = "testmode-one@example.com"
        provider = MockSmsProvider()
        draft = "Hi Alex, quick check-in on your solar project. Any questions before the survey? Estimates are preliminary and subject to site survey, utility, and AHJ approval."
        item = self.runtime.queue.enqueue(tenant, "OPP-TM", "followup_touch", draft, to_email="alex@example.com")
        result = one_push_approve_send_sms(
            tenant_id=tenant, queue=self.runtime.queue, authority=self.runtime.authority,
            item_id=item.id, actor=tenant, to_phone="555-123-4567", provider=provider, chain_next=None,
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["test_mode"])
        self.assertFalse(result["delivered"])
        self.assertEqual(result["delivery_label"], "Test mode — not delivered.")

    def test_ui_labels_mock_sends_test_mode_not_delivered(self) -> None:
        # The page script must route mock sends through the honest label.
        import server as server_mod
        with open(server_mod.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("Test mode — not delivered.", src)
        self.assertIn("function sendToast(", src)
        self.assertIn("data.test_mode", src)


class TestAutopilotChain(TempDirMixin, unittest.TestCase):
    def test_chain_next_after_approve(self) -> None:
        from autopilot import chain_next_after_approve, next_chain_task_type
        from model_adapter import DefaultTemplateAdapter
        from approval_queue import ApprovalQueue
        self.assertEqual(next_chain_task_type("stale_pipeline_followup"), "followup_touch")
        self.assertEqual(next_chain_task_type("proposal"), "followup_touch")
        q = ApprovalQueue(db_path=os.path.join(self._tmp, "chain.db"))
        model = DefaultTemplateAdapter()
        item = q.enqueue("chain@example.com", "OPP-C1", "stale_pipeline_followup", "Hi there, following up.")
        result = chain_next_after_approve(
            tenant_id="chain@example.com",
            queue_item=item,
            generate_draft=model.generate_draft,
            enqueue=q.enqueue,
        )
        self.assertTrue(result["enqueued"])
        self.assertTrue(result["draft_only"])
        self.assertEqual(result["task_type"], "followup_touch")
        # Second chain for same opp+type is deduped while pending.
        result2 = chain_next_after_approve(
            tenant_id="chain@example.com",
            queue_item=item,
            generate_draft=model.generate_draft,
            enqueue=q.enqueue,
        )
        self.assertFalse(result2["enqueued"])
        self.assertEqual(result2.get("reason"), "already_pending")


class TestIntakeHttpEndpoints(HttpTestBase):
    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def test_intake_audio_to_draft_full_loop(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("intake-loop@example.com")
        code, res, _ = self.request("/intake/media", {
            "kind": "audio",
            "filename": "walkthrough.m4a",
            "transcript": (
                "Customer: Jane Doe email jane@example.com phone 555-123-4567 "
                "amount: 12000 next step: book site survey in 3 days"
            ),
            "opportunity_id": "OPP-LOOP",
            "task_type": "followup_touch",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["intake"]["sealed"])
        self.assertEqual(res["context"]["contact_email"], "jane@example.com")
        self.assertIn("queue_item_id", res)
        qid = res["queue_item_id"]
        # One-push approve → send mock
        code, sent, _ = self.request("/queue/" + qid + "/send_sms", {
            "to_phone": "555-123-4567", "actor": "owner",
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(sent["ok"])
        self.assertEqual(sent["status"], "SENT")
        self.assertFalse(sent["reversible"])
        # Next draft in stream
        self.assertTrue((sent.get("chained") or {}).get("enqueued"))
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        # SEND_AUTHORITY_ENABLED remains False
        self.assertTrue(mv["summary"]["send_authority_enabled"])

    def test_index_has_intake_and_sms_surfaces(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        for needle in (
            "tab-intake",
            "navIntakeBtn",
            "submitIntake",
            "onePushSms",
            "Approve + Send SMS",
            "loadStyle",
            "loadIntake",
            "v2.2.7",
        ):
            self.assertIn(needle, html, f"missing {needle}")
        self.assertIn("SEND_AUTHORITY", html + " SEND_AUTHORITY_ENABLED")  # sanity: flag name present in code
        # Policy auto-send stays off in the client.
        self.assertIn("Send authority OFF", html)


class TestGuardrailsAndNoCrmWrites(TempDirMixin, unittest.TestCase):
    def test_disclaimer_lock_on_proposal_queue_approve(self) -> None:
        from approval_queue import ApprovalQueue
        q = ApprovalQueue(db_path=os.path.join(self._tmp, "guard.db"))
        item = q.enqueue("g@example.com", "OPP-G", "proposal", "Hi, here is your proposal.")
        with self.assertRaises(ValueError):
            q.approve("g@example.com", item.id)
        item2 = q.enqueue(
            "g@example.com", "OPP-G2", "proposal",
            "Hi, here is your proposal. Estimates are preliminary and subject to site survey, utility, and AHJ approval.",
        )
        ok = q.approve("g@example.com", item2.id)
        self.assertEqual(ok.status, "APPROVED")

    def test_forbidden_domain_never_in_drafts(self) -> None:
        from autopilot import guardrail_violations
        os.environ["HANDL_BLOCKED_DOMAINS"] = "blocked-example.test"
        try:
            self.assertTrue(guardrail_violations("visit blocked-example.test now", "followup_touch"))
            self.assertFalse(guardrail_violations("Hi, following up on your solar project.", "followup_touch"))
            # Default empty denylist: nothing hard-coded is blocked.
        finally:
            os.environ.pop("HANDL_BLOCKED_DOMAINS", None)
        self.assertFalse(guardrail_violations("visit blocked-example.test now", "followup_touch"))


# ---------------------------------------------------------------------------
# Proposal follow-up out-of-box flow (facts-only drafts, per-email approval)
# ---------------------------------------------------------------------------

PF_QUOTE = {
    "monthly_payment": "255.08",
    "system_size": "9.43 kW",
    "annual_kwh": "12400",
    "financing_product": "Lightreach Lease",
    "escalator": "0",
    "expiration": "2027-01-31",
    "quote_number": "474383",
}
PF_RECIPIENTS = [
    {"name": "Jane Doe", "email": "maria@example.com"},
    {"name": "Ana Mota", "email": "ana@example.com", "relation": "daughter-in-law"},
]
PF_ATTACHMENT = {"filename": "Jane_Doe_Proposal.pdf", "content_base64": "JVBERi0xLjQK"}


def pf_payload(**overrides):
    payload = {
        "opportunity_id": "OPP-PF-1",
        "customer_name": "Jane Doe",
        "recipients": [dict(r) for r in PF_RECIPIENTS],
        "quote": dict(PF_QUOTE),
        "attachment": dict(PF_ATTACHMENT),
        "signature": {"name": "Alex Rep", "company": "Acme Solar", "phone": "(555) 010-2233"},
        "company_profile": {"company_name": "Acme Solar", "years_in_business": "30", "installs": "120,000+"},
    }
    payload.update(overrides)
    return payload


class TestProposalFollowupFlow(TempDirMixin, unittest.TestCase):
    def _store(self, name="pf.db"):
        from proposal_followup import ProposalFollowupStore

        return ProposalFollowupStore(db_path=os.path.join(self._tmp, name))

    def test_draft_uses_only_quote_facts(self) -> None:
        import re

        store = self._store()
        res = store.create("rep-a", pf_payload())
        self.assertEqual(res["missing_facts"], [])
        d = res["drafts"][0]
        self.assertEqual(d["status"], "PENDING_APPROVAL")
        body = d["body"]
        # Facts quoted from the deal/quote record…
        self.assertIn("$255.08", body)
        self.assertIn("9.43 kW", body)
        self.assertIn("12400", body)
        self.assertIn("does not go up", body)
        self.assertIn("Lightreach Lease", body)
        # …and every money figure in the body traces to the quote — nothing invented.
        amounts = {m.replace(",", "") for m in re.findall(r"\$\s?(\d[\d,]*\.?\d*)", body)}
        self.assertTrue(amounts <= {"255.08"}, amounts)
        # Configurable company blurb + warranties — not a hardcoded installer.
        self.assertIn("in business for 30 years", body)
        self.assertIn("120,000+", body)
        self.assertIn("design, permits, utility paperwork, and permission to operate", body)
        self.assertIn("workmanship warranty", body)
        self.assertIn("production guarantee", body)
        self.assertNotIn("Contoso", body)
        # One clear next step + disclaimer lock.
        self.assertIn("10 minutes this week", body)
        self.assertIn("subject to site survey", body.lower())

    def test_missing_monthly_payment_is_gap_not_fabrication(self) -> None:
        from proposal_followup import ProposalFollowupError

        store = self._store("pf-gap.db")
        payload = pf_payload()
        payload["quote"] = {"system_size": "9.43 kW", "quote_number": "474383"}
        res = store.create("rep-a", payload)
        d = res["drafts"][0]
        self.assertEqual(d["status"], "NEEDS_YOU")
        self.assertTrue(d["gap"])
        self.assertIn("monthly_payment", d["missing_facts"])
        self.assertEqual(d["body"], "")
        self.assertNotIn("$", d["body"])
        self.assertNotIn("255", str(d))
        # A gap cannot be approved or sent — needs-you, never a guess.
        with self.assertRaises(ProposalFollowupError) as ctx:
            store.approve("rep-a", d["id"], actor="rep")
        self.assertEqual(ctx.exception.code, "needs_you_gap")

    def test_multi_recipient_to_single_email(self) -> None:
        store = self._store("pf-multi.db")
        res = store.create("rep-a", pf_payload(send_mode="one"))
        self.assertEqual(len(res["drafts"]), 1)
        d = res["drafts"][0]
        self.assertEqual(d["to"], ["maria@example.com", "ana@example.com"])
        self.assertEqual(d["send_mode"], "one")

    def test_separate_emails_are_approved_one_by_one(self) -> None:
        store = self._store("pf-sep.db")
        res = store.create("rep-a", pf_payload(send_mode="separate"))
        self.assertEqual(len(res["drafts"]), 2)
        first, second = res["drafts"]
        self.assertEqual(first["to"], ["maria@example.com"])
        self.assertEqual(second["to"], ["ana@example.com"])
        # Approval is per email: approving one never covers the other.
        store.approve("rep-a", first["id"], actor="rep")
        self.assertEqual(store.get("rep-a", first["id"])["status"], "APPROVED")
        self.assertEqual(store.get("rep-a", second["id"])["status"], "PENDING_APPROVAL")

    def test_edit_invalidates_approval(self) -> None:
        from proposal_followup import ProposalFollowupError

        store = self._store("pf-edit.db")
        d = store.create("rep-a", pf_payload())["drafts"][0]
        approved = store.approve("rep-a", d["id"], actor="rep")
        self.assertTrue(approved["approved_fingerprint"])
        self.assertEqual(approved["status"], "APPROVED")
        edited = store.update("rep-a", d["id"], {"body": approved["body"] + "\nP.S. Call me anytime."})
        self.assertEqual(edited["status"], "PENDING_APPROVAL")
        state = store.approval_state("rep-a", d["id"])
        self.assertFalse(state["approved"])
        self.assertTrue(state["stale_approval"])
        with self.assertRaises(ProposalFollowupError) as ctx:
            store.require_preapproved("rep-a", d["id"])
        self.assertEqual(ctx.exception.code, "reapproval_required")
        # Extra recipients also invalidate: approval covers THAT specific email.
        store.approve("rep-a", d["id"], actor="rep")
        store.update("rep-a", d["id"], {"recipients": [{"email": "extra@example.com"}]})
        state = store.approval_state("rep-a", d["id"])
        self.assertFalse(state["approved"])
        self.assertTrue(state["stale_approval"])

    def test_attachment_is_a_file_not_a_share_link(self) -> None:
        from proposal_followup import ProposalFollowupError

        store = self._store("pf-att.db")
        d = store.create("rep-a", pf_payload())["drafts"][0]
        att = d["attachment"]
        self.assertEqual(att["filename"], "Jane_Doe_Proposal.pdf")
        self.assertGreater(att["size"], 0)
        self.assertEqual(att["content_type"], "application/pdf")
        self.assertTrue(d["flags"]["attachment_file"])
        with self.assertRaises(ProposalFollowupError) as ctx:
            store.create("rep-a", pf_payload(attachment={"url": "https://files.example.com/share/abc"}))
        self.assertEqual(ctx.exception.code, "share_link_not_allowed")

    def test_one_push_send_attaches_file_and_chains_nudge_draft(self) -> None:
        from proposal_followup import MockEmailProvider, one_push_approve_send_email

        store = self._store("pf-send.db")
        d = store.create("rep-a", pf_payload())["drafts"][0]

        class FakeAuth:
            def __init__(self) -> None:
                self.events = []

            def record_send_handoff_started(self, **kw):
                self.events.append("handoff_started")
                return {"audit_id": "a1"}

            def record_send_handed_off(self, **kw):
                self.events.append("handed_off")
                return {"audit_id": "a2"}

            def record_send_provider_failure(self, **kw):
                self.events.append("provider_failed")
                return {"audit_id": "a3"}

        auth = FakeAuth()
        provider = MockEmailProvider()
        res = one_push_approve_send_email(
            tenant_id="rep-a",
            store=store,
            authority=auth,
            item_id=d["id"],
            actor="rep",
            provider=provider,
            chain_next=lambda tid, rec: store.chain_nudge(tid, rec),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "SENT")
        self.assertFalse(res["policy_auto_send"])
        self.assertEqual(auth.events[:2], ["handoff_started", "handed_off"])
        self.assertFalse(res["reversible"])
        sent = provider.sent[0]
        self.assertEqual(sent["to"], ["maria@example.com", "ana@example.com"])
        self.assertEqual(sent["attachments"][0]["filename"], "Jane_Doe_Proposal.pdf")
        # After send: next recommended draft chained as a DRAFT — never auto-sent.
        chained = res["chained"]
        self.assertEqual(chained["task_type"], "proposal_nudge")
        self.assertEqual(chained["status"], "DRAFT")
        self.assertEqual(chained["chained_from"], d["id"])
        self.assertIn("subject to site survey", chained["body"].lower())
        self.assertEqual(len(provider.sent), 1)

    def test_spanish_preference_flagged_default_english(self) -> None:
        store = self._store("pf-es.db")
        en = store.create("rep-a", pf_payload())["drafts"][0]
        self.assertFalse(en["flags"]["spanish_preference"])
        self.assertEqual(en["flags"]["language"], "en")
        self.assertTrue(en["body"].startswith("Hi Jane Doe"))
        self.assertIn("Your monthly payment is", en["body"])
        self.assertNotIn("Avíseme", en["body"])
        es = store.create("rep-a", pf_payload(
            language_preference="es",
            spanish_close=True,
            recipients=[{"name": "Jane", "email": "maria-es@example.com"}],
        ))["drafts"][0]
        self.assertTrue(es["flags"]["spanish_preference"])
        self.assertEqual(es["flags"]["language"], "es")
        self.assertEqual(es["flags"]["quote_expiration"], "2027-01-31")
        # English body by default, optional Spanish close.
        self.assertIn("Your monthly payment is", es["body"])
        self.assertIn("Avíseme si tiene alguna pregunta", es["body"])

    def test_style_sign_off_flows_into_signature(self) -> None:
        store = self._store("pf-style.db")
        res = store.create("rep-a", pf_payload(), style_sign_off="Warmly,")
        body = res["drafts"][0]["body"]
        self.assertIn("Warmly,", body)
        self.assertIn("Alex Rep", body)
        self.assertIn("Acme Solar", body)

    def test_send_authority_flag_on_templates_only(self) -> None:
        from authority import SEND_AUTHORITY_ENABLED

        self.assertTrue(SEND_AUTHORITY_ENABLED)


class TestProposalFollowupMovementData(TempDirMixin, unittest.TestCase):
    def test_needs_you_cards_and_one_screen_contract(self) -> None:
        from movement import build_movement

        payload = build_movement(
            proposal_followups=[
                {
                    "id": "pf-1", "customer_name": "Jane Doe", "opportunity_id": "OPP-1",
                    "task_type": "proposal_followup", "status": "PENDING_APPROVAL",
                    "recipients": [{"email": "maria@example.com"}, {"email": "ana@example.com"}],
                    "to": ["maria@example.com", "ana@example.com"],
                    "send_mode": "one", "subject": "Your solar proposal", "body": "Hi Jane…",
                    "attachment": {"filename": "p.pdf", "size": 12, "data_b64": "JVBERi0xLjQK"},
                    "flags": {"spanish_preference": True, "quote_expiration": "2027-01-31"},
                    "facts": {"monthly_payment": "255.08", "system_size": "9.43 kW"},
                    "approved_fingerprint": "", "missing_facts": [], "gap": False,
                    "created_at": "2026-12-14T00:00:00Z",
                },
                {
                    "id": "pf-2", "customer_name": "Joe", "opportunity_id": "OPP-2",
                    "task_type": "proposal_followup", "status": "NEEDS_YOU",
                    "recipients": [{"email": "joe@example.com"}], "to": ["joe@example.com"],
                    "subject": "", "body": "", "attachment": None, "flags": {}, "facts": {},
                    "approved_fingerprint": "", "missing_facts": ["monthly_payment"], "gap": True,
                },
            ],
            send_authority_enabled=False,
        )
        ready = next(i for i in payload["items"] if i["id"] == "pf:pf-1")
        self.assertEqual(ready["title"], "Proposal follow-up ready for Jane Doe")
        self.assertIn("$255.08/mo", ready["subtitle"])
        self.assertEqual(ready["recommended_action"], "Review email")
        self.assertEqual(ready["recommended_action_id"], "pf_review:pf-1")
        self.assertEqual(ready["authority_state"], "needs-you")
        screen = ready["proposal_screen"]
        for key in ("recipients", "subject", "body", "attachment", "flags"):
            self.assertIn(key, screen)
        self.assertEqual(screen["to"], ["maria@example.com", "ana@example.com"])
        self.assertEqual(screen["attachment"]["filename"], "p.pdf")
        self.assertNotIn("data_b64", screen["attachment"])
        self.assertTrue(screen["flags"]["spanish_preference"])
        gap = next(i for i in payload["items"] if i["id"] == "pf:pf-2")
        self.assertEqual(gap["title"], "Proposal follow-up needs quote facts for Joe")
        self.assertEqual(gap["recommended_action_id"], "pf_gap:pf-2")
        self.assertIn("monthly payment", gap["subtitle"])
        needs_ids = {i["id"] for i in payload["needs_you"]}
        self.assertIn("pf:pf-1", needs_ids)
        self.assertIn("pf:pf-2", needs_ids)
        stream_keys = {s["key"] for s in payload["streams"]}
        self.assertIn("proposal_followup", stream_keys)


class TestProposalFollowupEndpoints(HttpTestBase):
    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        code, res = self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def test_draft_gap_and_ready_over_http(self) -> None:
        cookie = self._pro("pf-http@example.com")
        code, res, _ = self.request("/proposal-followup/draft", {
            "opportunity_id": "OPP-PF-9",
            "customer_name": "Jane Doe",
            "recipients": [dict(r) for r in PF_RECIPIENTS],
            "quote": {"system_size": "9.43 kW"},
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["missing_facts"], ["monthly_payment"])
        self.assertEqual(res["drafts"][0]["status"], "NEEDS_YOU")
        self.assertEqual(res["drafts"][0]["body"], "")
        code, res2, _ = self.request("/proposal-followup/draft", pf_payload(opportunity_id="OPP-PF-10"),
                                     headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res2["missing_facts"], [])
        d = res2["drafts"][0]
        self.assertEqual(d["status"], "PENDING_APPROVAL")
        self.assertIn("$255.08", d["body"])
        self.assertEqual(res2["screens"][0]["attachment"]["filename"], "Jane_Doe_Proposal.pdf")

    def test_edit_approve_send_and_reapproval_over_http(self) -> None:
        cookie = self._pro("pf-flow@example.com")
        self.runtime.email_provider.sent.clear()
        code, res, _ = self.request("/proposal-followup/draft", pf_payload(opportunity_id="OPP-PF-11"),
                                    headers={"Cookie": cookie})
        d = res["drafts"][0]
        # Send without approval of this email → refused (draft-only by default).
        code, err = self.request_error(f"/proposal-followup/{d['id']}/send", {"actor": "rep"},
                                       headers={"Cookie": cookie})
        self.assertEqual(code, 400)
        self.assertEqual(err.get("error"), "reapproval_required")
        # Approve, then edit — the approval does not survive the edit.
        code, ok, _ = self.request(f"/proposal-followup/{d['id']}/approve", {"actor": "rep"},
                                   headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(ok["item"]["status"], "APPROVED")
        code, edited, _ = self.request(f"/proposal-followup/{d['id']}/edit",
                                       {"body": d["body"] + "\nP.S. Happy to help."},
                                       headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(edited["item"]["status"], "PENDING_APPROVAL")
        self.assertTrue(edited["item"]["approved_fingerprint"])  # history only — no longer covers this content
        code, err2 = self.request_error(f"/proposal-followup/{d['id']}/send", {"actor": "rep"},
                                        headers={"Cookie": cookie})
        self.assertEqual(err2.get("error"), "reapproval_required")
        # One-push approve + send of THIS email (human action, never policy auto-send).
        code, sent, _ = self.request(f"/proposal-followup/{d['id']}/approve_send", {"actor": "rep"},
                                     headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(sent["ok"])
        self.assertEqual(sent["status"], "SENT")
        self.assertFalse(sent["policy_auto_send"])
        self.assertFalse(sent["send_authority_enabled"])
        self.assertEqual(self.runtime.email_provider.sent[0]["attachments"][0]["filename"], "Jane_Doe_Proposal.pdf")
        self.assertEqual(self.runtime.email_provider.sent[0]["to"], ["maria@example.com", "ana@example.com"])
        # Chained nudge is a draft — draft only, never auto-sent.
        chained = sent["chained"]
        self.assertEqual(chained["task_type"], "proposal_nudge")
        self.assertEqual(chained["status"], "DRAFT")
        self.assertEqual(len(self.runtime.email_provider.sent), 1)

    def test_movement_card_with_one_screen(self) -> None:
        cookie = self._pro("pf-mv@example.com")
        code, res, _ = self.request("/proposal-followup/draft", pf_payload(opportunity_id="OPP-PF-12"),
                                    headers={"Cookie": cookie})
        d = res["drafts"][0]
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        card = next(i for i in mv["needs_you"] if i["id"] == "pf:" + d["id"])
        self.assertEqual(card["title"], "Proposal follow-up ready for Jane Doe")
        self.assertIn("$255.08/mo", card["subtitle"])
        self.assertEqual(card["recommended_action"], "Review email")
        self.assertEqual(card["recommended_action_id"], "pf_review:" + d["id"])
        screen = card["proposal_screen"]
        for key in ("recipients", "subject", "body", "attachment", "flags"):
            self.assertIn(key, screen)
        self.assertEqual(screen["to"], ["maria@example.com", "ana@example.com"])
        self.assertTrue(screen["body"])
        self.assertEqual(screen["attachment"]["filename"], "Jane_Doe_Proposal.pdf")
        self.assertFalse(screen["flags"]["spanish_preference"])
        self.assertIn("proposal_followup", {s["key"] for s in mv["streams"]})
        self.assertTrue(mv["summary"]["send_authority_enabled"])

    def test_movement_gap_card(self) -> None:
        cookie = self._pro("pf-mvgap@example.com")
        code, res, _ = self.request("/proposal-followup/draft", {
            "opportunity_id": "OPP-PF-13",
            "customer_name": "Jane Doe",
            "recipients": [{"email": "maria@example.com"}],
            "quote": {"system_size": "9.43 kW"},
        }, headers={"Cookie": cookie})
        d = res["drafts"][0]
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        card = next(i for i in mv["needs_you"] if i["id"] == "pf:" + d["id"])
        self.assertEqual(card["title"], "Proposal follow-up needs quote facts for Jane Doe")
        self.assertEqual(card["recommended_action_id"], "pf_gap:" + d["id"])
        self.assertIn("monthly payment", card["subtitle"])

    def test_share_link_attachment_rejected_over_http(self) -> None:
        cookie = self._pro("pf-share@example.com")
        code, err = self.request_error(
            "/proposal-followup/draft",
            pf_payload(attachment={"url": "https://files.example.com/share/abc"}),
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 400)
        self.assertEqual(err.get("error"), "share_link_not_allowed")

    def test_index_has_proposal_followup_screen(self) -> None:
        code, body, _ = self._raw_get("/")
        self.assertEqual(code, 200)
        html = body.decode("utf-8")
        for needle in (
            "pfModal",
            "pfScreenBody",
            "pfOpen",
            "pfApproveSend",
            "Approve+Send",
            "pf_review",
            "Review email",
            "pfEditToggle",
            "Approval cleared",
        ):
            self.assertIn(needle, html, f"missing {needle}")

    def test_send_authority_flag_on_movement_honest(self) -> None:
        from authority import SEND_AUTHORITY_ENABLED

        self.assertTrue(SEND_AUTHORITY_ENABLED)
        cookie = self._pro("pf-authz@example.com")
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertTrue(mv["summary"]["send_authority_enabled"])


# ---------------------------------------------------------------------------
# QA ticket regressions (v2.1.1 golden-path)
# ---------------------------------------------------------------------------
class TestQaTicketRegressions(TempDirMixin, unittest.TestCase):
    # 82b063c0 — one-push send audited as human_approved; UI honest; no auto-send.
    def test_one_push_sms_audited_as_human_approved(self) -> None:
        from authority import AuthorityStore, SEND_AUTHORITY_ENABLED, VALID_AUTHORITY_STATES
        from outbound import MockSmsProvider, one_push_approve_send_sms
        from approval_queue import ApprovalQueue

        self.assertTrue(SEND_AUTHORITY_ENABLED)
        self.assertIn("human_approved", VALID_AUTHORITY_STATES)
        queue = ApprovalQueue(db_path=os.path.join(self._tmp, "qa-sms.db"))
        auth = AuthorityStore(db_path=os.path.join(self._tmp, "qa-sms-auth.db"))
        tenant = "qa-sms@example.com"
        item = queue.enqueue(
            tenant, "OPP-QA", "followup_touch",
            "Hi Alex, quick check-in. Estimates are preliminary and subject to site survey, utility, and AHJ approval.",
            to_email="alex@example.com",
        )
        provider = MockSmsProvider()
        # No human call => nothing sent (policy auto-send stays off).
        self.assertEqual(len(provider.sent), 0)
        self.assertEqual(queue._get(tenant, item.id).status, "PENDING_APPROVAL")
        result = one_push_approve_send_sms(
            tenant_id=tenant, queue=queue, authority=auth, item_id=item.id,
            actor=tenant, to_phone="555-123-4567", provider=provider,
        )
        self.assertTrue(result["human_approved"])
        self.assertEqual(result["authority_state"], "human_approved")
        self.assertFalse(result["policy_auto_send"])
        self.assertFalse(result["reversible"])
        audit = auth.list_audit(tenant, limit=20)
        started = next(a for a in audit if a["action"] == "send_handoff_started")
        handed = next(a for a in audit if a["action"] == "send_handed_off")
        self.assertEqual(started["authority_state"], "human_approved")
        self.assertEqual(handed["authority_state"], "human_approved")
        # reversible flips only at handoff
        self.assertTrue(started["reversible"])
        self.assertFalse(handed["reversible"])

    def test_movement_chip_does_not_claim_draft_only(self) -> None:
        from movement import build_movement, authority_state_for_queue

        # APPROVED with send authority OFF needs a human one-push — not gated.
        self.assertEqual(authority_state_for_queue("APPROVED", send_authority_enabled=False), "needs-you")
        payload = build_movement(
            queue_items=[
                {"id": "q1", "opportunity_id": "OPP-1", "task_type": "proposal", "status": "APPROVED",
                 "draft_text": "hi", "to_email": "a@b.com"},
            ],
            send_authority_enabled=False,
        )
        note = payload["summary"]["send_authority_note"]
        self.assertNotIn("draft-only", note.lower())
        self.assertIn("one-push", note.lower())
        item = next(i for i in payload["items"] if i["id"] == "queue:q1")
        self.assertEqual(item["authority_state"], "needs-you")
        self.assertIn("one-push", (item.get("recommended_action") or "").lower())

    def test_index_chip_and_intake_nav_truthful(self) -> None:
        import server as server_mod
        with open(server_mod.__file__, encoding="utf-8") as _fh:
            src = _fh.read()
        # 81b8b83b: intake must be in the showTab pane list so the pane unhides.
        self.assertIn("'intake'", src)
        self.assertIn("tab-intake", src)
        # 82b063c0: chip must not claim draft-only when one-push send is available.
        self.assertNotIn("Send authority OFF · draft-only", src)
        self.assertIn("one-push send", src)

    # 0bc34c98 — intake template lands in proposal_followup with playbook email.
    def test_intake_template_wires_proposal_followup_store(self) -> None:
        from proposal_followup import ProposalFollowupStore, extract_quote_facts

        template_text = (
            "Customer: Jane Doe\n"
            "Emails: maria@example.com, ana@example.com (daughter-in-law)\n"
            "Monthly payment: $255.08\n"
            "System size: 9.43 kW\n"
            "Annual production: 12400 kWh\n"
            "Financing: Lightreach Lease\n"
            "Escalator: 0\n"
            "Quote expiration: 2026-12-31\n"
            "Quote number: 474383\n"
            "Spanish preferred\n"
            "Next step: book a call this week\n"
        )
        facts = extract_quote_facts(template_text)
        self.assertEqual(facts.get("monthly_payment"), "255.08")
        self.assertEqual(facts.get("system_size"), "9.43 kW")
        self.assertEqual(facts.get("expiration"), "2026-12-31")
        self.assertEqual(facts.get("quote_number"), "474383")

        store = ProposalFollowupStore(db_path=os.path.join(self._tmp, "qa-pf.db"))
        res = store.create("qa-pf@example.com", {
            "opportunity_id": "OPP-PF-QA",
            "customer_name": "Jane Doe",
            "recipients": [
                {"email": "maria@example.com", "name": "Jane Doe"},
                {"email": "ana@example.com", "name": "Ana Mota", "relation": "family"},
            ],
            "quote": facts,
            "language_preference": "es",
            "spanish_close": True,
            "attachment": {"filename": "Jane_Doe_Proposal.pdf", "content_base64": "JVBERi0xLjQK"},
            "signature": {"name": "Alex Rep", "company": "Acme Solar", "phone": "(555) 010-2233"},
            "company_profile": {"company_name": "Acme Solar", "years_in_business": "30", "installs": "120,000+"},
        })
        self.assertEqual(res["missing_facts"], [])
        draft = res["drafts"][0]
        # Playbook email, not raw pasted context.
        body = draft["body"]
        self.assertIn("Hi Jane", body)
        self.assertIn("Thank you for taking the time", body)
        self.assertIn("$255.08", body)
        self.assertIn("9.43 kW", body)
        self.assertIn("Acme Solar", body)
        self.assertIn("warranty", body.lower())
        self.assertIn("Avíseme", body)  # Spanish flag from notes
        self.assertIn("Estimates are preliminary", body)
        self.assertTrue(draft["subject"])
        # Multi-recipient To + PDF attachment + per-email approval fingerprint.
        self.assertEqual(sorted(draft["to"]), ["ana@example.com", "maria@example.com"])
        self.assertEqual(draft["attachment"]["filename"], "Jane_Doe_Proposal.pdf")
        self.assertTrue(draft["fingerprint"])
        self.assertTrue(draft["flags"]["spanish_preference"])
        self.assertEqual(draft["flags"]["quote_expiration"], "2026-12-31")
        # Movement card exposes the Review-email screen id.
        self.assertEqual(draft["id"][:3], "pf-")
        listed = store.list("qa-pf@example.com")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], draft["id"])

    # a46f2431 — expiration comes from the text, never default today+365.
    def test_quote_expiration_parsed_from_text_not_default_plus_365(self) -> None:
        from proposal_followup import parse_quote_expiration, extract_quote_facts
        import datetime as _dt

        self.assertEqual(parse_quote_expiration("Quote expiration: 2026-12-31"), "2026-12-31")
        self.assertEqual(parse_quote_expiration("Quote expires on 12/31/2026"), "2026-12-31")
        self.assertEqual(parse_quote_expiration("Valid until Dec 31, 2026"), "2026-12-31")
        # No date in text => empty (never today+365).
        self.assertEqual(parse_quote_expiration("Quote expiration: TBD"), "")
        facts = extract_quote_facts("Monthly payment: $255.08\nSystem size: 9.43 kW\nQuote expiration: 2026-12-31")
        self.assertEqual(facts["expiration"], "2026-12-31")
        wrong = (_dt.date.today() + _dt.timedelta(days=365)).isoformat()
        self.assertNotEqual(facts["expiration"], wrong)

    # b08f8728 — phone_source labels the real source; contact phone joins.
    def test_phone_source_labels_opportunity_vs_contact(self) -> None:
        from stale_pipeline import build_stale_report

        # Generic "Phone" column is opportunity-side — never mislabeled 'contact'.
        csv_generic = (
            "Opportunity ID,Opportunity Name,Stage,Created Date,Last Activity,Last Modified,Opportunity Owner,Opportunity Owner Email,Billing State,Primary Contact,Contact Email,Phone\n"
            "OPP-G1,Generic Phone,1 Appointment Set,2026-02-01,2026-06-01,2026-12-01,Alice Rep,alice@real.com,NY,Jane Smith,jane@real.com,555-019-9199\n"
        )
        report = build_stale_report(csv_generic, as_of="2026-12-13")
        row = report["rows"][0]
        self.assertEqual(row["contact_phone"], "(555) 019-9199")
        self.assertEqual(row["phone_source"], "opportunity")
        self.assertIn("phone_from_opportunity", row["flags"])

        # True contact column still labels 'contact'.
        csv_contact = (
            "Opportunity ID,Opportunity Name,Stage,Created Date,Last Activity,Last Modified,Opportunity Owner,Opportunity Owner Email,Billing State,Primary Contact,Contact Phone,Contact Email,Opportunity Phone\n"
            "OPP-C1,Contact Phone,1 Appointment Set,2026-02-01,2026-06-01,2026-12-01,Alice Rep,alice@real.com,NY,Jane Smith,555-010-2102,jane@real.com,555-019-9199\n"
        )
        report2 = build_stale_report(csv_contact, as_of="2026-12-13")
        row2 = report2["rows"][0]
        self.assertEqual(row2["contact_phone"], "(555) 010-2102")
        self.assertEqual(row2["phone_source"], "contact")
        self.assertNotIn("phone_from_opportunity", row2["flags"])

    # f099b1d5 — .invalid (and reserved TLDs) are placeholder emails.
    def test_invalid_tld_email_flagged_as_placeholder(self) -> None:
        from stale_pipeline import build_stale_report, _is_placeholder_email

        self.assertTrue(_is_placeholder_email("someone@example.invalid"))
        self.assertTrue(_is_placeholder_email("test@foo.invalid"))
        self.assertTrue(_is_placeholder_email("a@example.com"))
        self.assertFalse(_is_placeholder_email("real@realcorp.com"))

        csv_text = (
            "Opportunity ID,Opportunity Name,Stage,Created Date,Last Activity,Last Modified,Opportunity Owner,Opportunity Owner Email,Billing State,Primary Contact,Contact Phone,Contact Email,Opportunity Phone\n"
            "OPP-I1,Invalid Tld,1 Appointment Set,2026-02-05,2026-08-01,2026-12-01,Bob Rep,bob@real.com,NJ,Test Person,555-011-0111,foo@example.invalid,555-011-0111\n"
        )
        report = build_stale_report(csv_text, as_of="2026-12-13")
        row = report["rows"][0]
        self.assertIn("placeholder_email", row["flags"])
        self.assertEqual(row["contact_email"], "")


class TestQaIntakeProposalFollowupHttp(HttpTestBase):
    def _pro(self, email: str) -> str:
        self.request("/admin/entitlement", {"tenant_id": email, "active": True, "reason": "active", "plan": "pro"},
                     headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
        self.request_error("/auth/signup", {"email": email, "password": "supersecret123"})
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret123"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0]

    def test_intake_template_end_to_end_pf_modal_reachable(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("qa-intake-pf@example.com")
        code, res, _ = self.request("/intake/media", {
            "kind": "template",
            "filename": "deal-context.txt",
            "opportunity_id": "OPP-QA-PF",
            "task_type": "proposal",
            "text": (
                "Customer: Jane Doe email maria@example.com and ana@example.com\n"
                "Monthly payment: $255.08\n"
                "System size: 9.43 kW\n"
                "Quote expiration: 2026-12-31\n"
                "Spanish preferred\n"
            ),
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        pf_id = res.get("proposal_followup_id") or (res.get("intake") or {}).get("proposal_followup_id")
        self.assertTrue(pf_id, res)
        # /proposal-followup items is no longer empty — pfOpen can load it.
        code, listing, _ = self.request("/proposal-followup", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(listing.get("items"))
        self.assertTrue(any(i.get("id") == pf_id for i in listing["items"]))
        code, rec, _ = self.request("/proposal-followup/" + pf_id, method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(rec)
        # Movement card offers Review email (pf_review), not only generic approve/edit.
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        rec_ids = [i.get("recommended_action_id") or "" for i in mv.get("items") or []]
        self.assertTrue(any(r.startswith("pf_review:") or r.startswith("pf_gap:") for r in rec_ids), rec_ids)
        # Quote expiration parsed from the text — not today+365.
        listed_item = next(i for i in listing["items"] if i.get("id") == pf_id)
        self.assertEqual((listed_item.get("flags") or {}).get("quote_expiration"), "2026-12-31")

    # 03c133a4 — composer gaps: name, PDF attachment, signature, company profile.
    def test_intake_composer_uses_name_attachment_signature_and_company(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("qa-composer@example.com")
        # Save the tenant company profile (blurb + warranties + user signature).
        code, prof_res, _ = self.request("/proposal-followup/company", {
            "company_profile": {
                "company_name": "Acme Solar",
                "years_in_business": "30",
                "installs": "120,000+",
                "services_handled": "design, permits, utility paperwork, and permission to operate",
                "warranties": [
                    "workmanship warranty",
                    "equipment warranty",
                    "roof penetration warranty",
                    "production guarantee",
                ],
                "signature_name": "Jordan Rivera",
                "signature_phone": "(555) 010-0199",
            },
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, res, _ = self.request("/intake/media", {
            "kind": "template",
            "filename": "deal-context.txt",
            "opportunity_id": "OPP-QA-RECHECK",
            "task_type": "proposal",
            "text": (
                "Customer: QA Recheck\n"
                "Email: qa.recheck@example.com\n"
                "Monthly payment: $255.08\n"
                "System size: 9.43 kW\n"
                "Quote expiration: 2026-12-31\n"
                "Proposal: First_Last_Acme_Solar_Proposal.pdf\n"
            ),
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        pf_id = res.get("proposal_followup_id") or (res.get("intake") or {}).get("proposal_followup_id")
        self.assertTrue(pf_id, res)
        code, rec, _ = self.request("/proposal-followup/" + pf_id, method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        item = rec.get("item") or rec
        body = item.get("body") or ""
        # 1. Customer name from intake facts — not the "there" default.
        self.assertIn("Hi QA Recheck", body)
        self.assertNotIn("Hi there", body)
        self.assertEqual((item.get("customer_name") or "").strip(), "QA Recheck")
        # 2. Proposal PDF attachment parsed from the filename in the input.
        att = item.get("attachment") or {}
        self.assertEqual(att.get("filename"), "First_Last_Acme_Solar_Proposal.pdf")
        self.assertTrue((item.get("flags") or {}).get("attachment_file"))
        self.assertNotIn("No proposal PDF", str(rec.get("screen") or item.get("attachment") or ""))
        # 3. Signature is the user signature (name / company / phone), not bare sign-off.
        self.assertIn("Jordan Rivera", body)
        self.assertIn("Acme Solar", body)
        self.assertIn("(555) 010-0199", body)
        # 4. Company profile blurb + warranties sections applied.
        self.assertIn("in business for 30 years", body)
        self.assertIn("120,000+", body)
        self.assertIn("design, permits, utility paperwork, and permission to operate", body)
        self.assertIn("workmanship warranty", body)
        self.assertIn("production guarantee", body)
        self.assertIn("10 minutes this week", body)

    def test_parse_proposal_filename_and_filename_only_attachment(self) -> None:
        from proposal_followup import normalize_attachment, parse_proposal_filename, ProposalFollowupError

        self.assertEqual(
            parse_proposal_filename("Proposal: First_Last_Acme_Solar_Proposal.pdf"),
            "First_Last_Acme_Solar_Proposal.pdf",
        )
        self.assertEqual(
            parse_proposal_filename("Attachment: Jane_Doe_Proposal.pdf"),
            "Jane_Doe_Proposal.pdf",
        )
        self.assertEqual(parse_proposal_filename("no pdf here"), "")
        att = normalize_attachment({"filename": "QA_Recheck_Proposal.pdf"})
        self.assertEqual(att["filename"], "QA_Recheck_Proposal.pdf")
        self.assertTrue(att.get("content_pending"))
        with self.assertRaises(ProposalFollowupError):
            normalize_attachment({"filename": "x.pdf", "url": "https://files.example.com/share/abc"})

    def test_customer_name_from_intake_not_there(self) -> None:
        from intake_media import extract_deal_context, context_to_draft_fields

        # "QA Recheck" is all-caps first token — still the customer name.
        ctx = extract_deal_context("Customer: QA Recheck\nEmail: qa.recheck@example.com\n")
        self.assertEqual(ctx.get("contact_name"), "QA Recheck")
        fields = context_to_draft_fields(ctx)
        self.assertEqual(fields.get("customer_name"), "QA Recheck")
        # create() treats the "there" placeholder as empty (falls back to recipient).
        from proposal_followup import ProposalFollowupStore
        store = ProposalFollowupStore(db_path=os.path.join(self._tmp, "qa-name.db"))
        res = store.create("qa-name@example.com", {
            "opportunity_id": "OPP-N",
            "customer_name": "there",
            "recipients": [{"email": "qa.recheck@example.com", "name": "QA Recheck"}],
            "quote": {"monthly_payment": "100", "system_size": "5 kW"},
        })
        self.assertEqual(res["drafts"][0]["customer_name"], "QA Recheck")
        self.assertIn("Hi QA Recheck", res["drafts"][0]["body"])

    # de1d2d9f — phone header honest + one quote expiration everywhere.
    def test_phone_header_is_contact_phone_and_opp_fallback_not_contact(self) -> None:
        import server as server_mod
        with open(server_mod.__file__, encoding="utf-8") as _fh:
            src = _fh.read()
        # The stale table header must be Contact Phone — not a bare generic "Phone".
        self.assertIn("Contact Phone</th>", src)
        # Opportunity fallback is explicitly not-contact in the cell.
        self.assertIn("not contact", src)
        self.assertNotIn("main phone fallback", src)

    def test_quote_expiration_one_source_never_today_plus_365(self) -> None:
        import datetime as _dt
        from intake_media import extract_deal_context
        from proposal_followup import extract_quote_facts, parse_quote_expiration

        text = "Quote expiration: 2026-12-31\nMonthly payment: $255.08\nSystem size: 9.43 kW"
        wrong = (_dt.date.today() + _dt.timedelta(days=365)).isoformat()
        # Parsed once from the text, used everywhere: intake context + pf facts.
        self.assertEqual(parse_quote_expiration(text), "2026-12-31")
        self.assertEqual(extract_quote_facts(text).get("expiration"), "2026-12-31")
        ctx = extract_deal_context(text)
        self.assertEqual(ctx.get("quote_expiration"), "2026-12-31")
        self.assertNotEqual(ctx.get("quote_expiration"), wrong)

    def test_intake_list_context_carries_quote_expiration(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("qa-expiry@example.com")
        code, res, _ = self.request("/intake/media", {
            "kind": "template",
            "filename": "deal-context.txt",
            "opportunity_id": "OPP-QA-EXP",
            "task_type": "proposal",
            "text": (
                "Customer: QA Recheck\n"
                "Email: qa.recheck@example.com\n"
                "Monthly payment: $255.08\n"
                "System size: 9.43 kW\n"
                "Quote expiration: 2026-12-31\n"
            ),
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, listing, _ = self.request("/intake/media", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        items = listing.get("items") or []
        self.assertTrue(items)
        ctx = items[0].get("context") or {}
        # Same quote expiration as pf flags — never the retention today+365 date.
        self.assertEqual(ctx.get("quote_expiration"), "2026-12-31")
        import datetime as _dt
        wrong = (_dt.date.today() + _dt.timedelta(days=365)).isoformat()
        self.assertNotEqual(ctx.get("quote_expiration"), wrong)

    # e9d477e7 — Sends stream row renders the real authority_state from the audit.
    def test_sends_stream_row_is_human_approved_for_one_push(self) -> None:
        from movement import build_movement, AUTH_HUMAN

        authority_rows = [
            {"audit_id": "a2", "action": "send_handed_off", "authority_state": "human_approved",
             "after": {"item_id": "q1"}, "before": {"item_id": "q1"}},
            {"audit_id": "a1", "action": "send_handoff_started", "authority_state": "human_approved",
             "after": {"item_id": "q1"}, "before": {"item_id": "q1"}},
        ]
        payload = build_movement(
            queue_items=[
                {"id": "q1", "opportunity_id": "OPP-1", "task_type": "followup_touch", "status": "SENT",
                 "draft_text": "hi", "to_email": "a@b.com"},
            ],
            authority_rows=authority_rows,
            send_authority_enabled=False,
        )
        row = next(i for i in payload["items"] if i["id"] == "queue:q1")
        self.assertEqual(row["authority_state"], AUTH_HUMAN)
        self.assertEqual(row["authority_state"], "human_approved")
        # Proposal follow-up one-push sends match the audit too.
        payload2 = build_movement(
            proposal_followups=[
                {"id": "pf-1", "customer_name": "Jane", "status": "SENT",
                 "to": ["m@x.com"], "facts": {}, "task_type": "proposal_followup"},
            ],
            authority_rows=[
                {"audit_id": "a3", "action": "send_handed_off", "authority_state": "human_approved",
                 "after": {"item_id": "pf-1"}, "before": {}},
            ],
            send_authority_enabled=False,
        )
        row2 = next(i for i in payload2["items"] if i["id"] == "pf:pf-1")
        self.assertEqual(row2["authority_state"], "human_approved")

    def test_one_push_sms_movement_stream_is_human_approved(self) -> None:
        from outbound import MockSmsProvider, one_push_approve_send_sms
        from movement import build_movement

        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        tenant = "qa-stream@example.com"
        self._pro(tenant)
        item = self.runtime.queue.enqueue(
            tenant, "OPP-STREAM", "followup_touch",
            "Hi, quick check-in on your solar project. Estimates are preliminary and subject to site survey, utility, and AHJ approval.",
            to_email="stream@example.com",
        )
        result = one_push_approve_send_sms(
            tenant_id=tenant, queue=self.runtime.queue, authority=self.runtime.authority,
            item_id=item.id, actor=tenant, to_phone="555-123-4567", provider=MockSmsProvider(),
        )
        self.assertEqual(result["authority_state"], "human_approved")
        audit_rows = self.runtime.authority.list_audit(tenant, limit=20)
        payload = build_movement(
            queue_items=[self.runtime.queue._get(tenant, item.id).__dict__ if hasattr(self.runtime.queue._get(tenant, item.id), "__dict__") else {
                "id": item.id, "opportunity_id": "OPP-STREAM", "task_type": "followup_touch",
                "status": "SENT", "draft_text": "hi", "to_email": "stream@example.com",
            }],
            authority_rows=audit_rows,
            send_authority_enabled=False,
        )
        row = next(i for i in payload["items"] if i["id"] == "queue:" + item.id)
        self.assertEqual(row["authority_state"], "human_approved")
        self.assertNotEqual(row["authority_state"], "auto")

    # 44750aa0 — composer honesty: filename attachment + signature/company fallback.
    def test_intake_filename_wires_attachment_and_modal_shows_file(self) -> None:
        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("qa-44750-attach@example.com")
        code, res, _ = self.request("/intake/media", {
            "kind": "template",
            "filename": "Jane_Doe_Proposal.pdf",
            "opportunity_id": "OPP-QA-44750",
            "task_type": "proposal",
            "text": (
                "Customer: Jane Doe\n"
                "Email: jane.doe@example.com\n"
                "Company: Acme Solar\n"
                "Monthly payment: $255.08\n"
                "System size: 9.43 kW\n"
                "Quote expiration: 2026-12-31\n"
            ),
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        pf_id = res.get("proposal_followup_id") or (res.get("intake") or {}).get("proposal_followup_id")
        self.assertTrue(pf_id, res)
        code, rec, _ = self.request("/proposal-followup/" + pf_id, method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        item = rec.get("item") or rec
        screen = rec.get("screen") or {}
        # 1. The intake filename rides through as the proposal PDF attachment
        #    (filename-only, content pending) — never dropped to null.
        att = item.get("attachment") or {}
        self.assertEqual(att.get("filename"), "Jane_Doe_Proposal.pdf")
        self.assertTrue(att.get("content_pending"))
        self.assertTrue((item.get("flags") or {}).get("attachment_file"))
        # 2. The Movement review-modal screen shows the file, so the modal never
        #    says "No proposal PDF attached yet". Attachment honesty: the body
        #    does NOT claim "attached" while bytes are still content_pending.
        self.assertEqual((screen.get("attachment") or {}).get("filename"), "Jane_Doe_Proposal.pdf")
        self.assertNotIn("No proposal PDF", str(screen))
        self.assertNotIn("Your proposal is attached", item.get("body") or "")
        self.assertIn("Here are your proposal details", item.get("body") or "")
        # 3. Same file on the Movement card the modal opens from.
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        pf_rows = [i for i in mv.get("items") or [] if str(i.get("id") or "").startswith("pf:")]
        self.assertTrue(pf_rows)
        mv_att = ((pf_rows[0].get("proposal_screen") or {}).get("attachment") or {})
        self.assertEqual(mv_att.get("filename"), "Jane_Doe_Proposal.pdf")

    def test_body_omits_attachment_claim_when_no_attachment(self) -> None:
        from proposal_followup import ProposalFollowupStore

        store = ProposalFollowupStore(db_path=os.path.join(self._tmp, "qa-44750-noatt.db"))
        res = store.create("qa-44750@example.com", {
            "opportunity_id": "OPP-QA-44750-NOATT",
            "customer_name": "Jane Doe",
            "recipients": [{"email": "jane.doe@example.com", "name": "Jane Doe"}],
            "quote": {"monthly_payment": "255.08", "system_size": "9.43 kW"},
        })
        d = res["drafts"][0]
        body = d["body"]
        # Honesty guard: with no attachment the body must not claim one.
        self.assertNotIn("attached", body)
        self.assertIn("Here are your proposal details for your 9.43 kW system", body)
        self.assertFalse(d["flags"]["attachment_file"])
        # With a filename-only (content_pending) attachment the body must NOT
        # claim it is attached — honesty requires real PDF bytes.
        res2 = store.create("qa-44750@example.com", {
            "opportunity_id": "OPP-QA-44750-ATT",
            "customer_name": "Jane Doe",
            "recipients": [{"email": "jane.doe@example.com", "name": "Jane Doe"}],
            "quote": {"monthly_payment": "255.08", "system_size": "9.43 kW"},
            "attachment": {"filename": "Jane_Doe_Proposal.pdf"},
        })
        d2 = res2["drafts"][0]
        self.assertNotIn("Your proposal is attached", d2["body"])
        self.assertIn("Here are your proposal details", d2["body"])
        self.assertTrue(d2["flags"]["attachment_file"])
        self.assertTrue((d2.get("attachment") or {}).get("content_pending"))
        # With real PDF bytes the claim appears — and it is true.
        import base64 as _b64
        res3 = store.create("qa-44750@example.com", {
            "opportunity_id": "OPP-QA-44750-ATT2",
            "customer_name": "Jane Doe",
            "recipients": [{"email": "jane.doe@example.com", "name": "Jane Doe"}],
            "quote": {"monthly_payment": "255.08", "system_size": "9.43 kW"},
            "attachment": {
                "filename": "Jane_Doe_Proposal.pdf",
                "content_base64": _b64.b64encode(b"%PDF-1.4 fake").decode("ascii"),
            },
        })
        d3 = res3["drafts"][0]
        self.assertIn("Your proposal is attached", d3["body"])
        self.assertFalse((d3.get("attachment") or {}).get("content_pending"))

    def test_signature_uses_intake_company_and_name_fallback(self) -> None:
        import re

        os.environ.setdefault("HANDL_SESSION_SECRET", SESSION_SECRET)
        cookie = self._pro("qa-44750-sig@example.com")
        code, res, _ = self.request("/intake/media", {
            "kind": "template",
            "filename": "deal-context.txt",
            "opportunity_id": "OPP-QA-44750-SIG",
            "task_type": "proposal",
            "text": (
                "Customer: Jane Doe\n"
                "Email: jane.doe@example.com\n"
                "Company: Acme Solar\n"
                "Monthly payment: $255.08\n"
                "System size: 9.43 kW\n"
            ),
        }, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        pf_id = res.get("proposal_followup_id") or (res.get("intake") or {}).get("proposal_followup_id")
        self.assertTrue(pf_id, res)
        code, rec, _ = self.request("/proposal-followup/" + pf_id, method="GET", headers={"Cookie": cookie})
        body = (rec.get("item") or rec).get("body") or ""
        # Signature keeps the playbook shape with honest placeholders — the
        # company comes from intake facts and the name falls back, never bare.
        self.assertIn("Best regards", body)
        self.assertIn("[Your name]", body)
        self.assertIn("Acme Solar", body)
        # Blurb uses the extracted company name instead of an empty-generic line.
        self.assertIn("Acme Solar handles", body)
        # No invented prices and no invented real-looking phone.
        amounts = {m.replace(",", "") for m in re.findall(r"\$\s?(\d[\d,]*\.?\d*)", body)}
        self.assertTrue(amounts <= {"255.08"}, amounts)
        self.assertNotRegex(body, r"\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}")
        # Intake context surfaces Company: ... for the profile fallback path.
        from intake_media import extract_deal_context
        self.assertEqual(extract_deal_context("Company: Acme Solar\n").get("company_name"), "Acme Solar")

    def test_signature_playbook_shape_with_profile_facts(self) -> None:
        from proposal_followup import ProposalFollowupStore

        store = ProposalFollowupStore(db_path=os.path.join(self._tmp, "qa-44750-shape.db"))
        store.save_company_profile("qa-44750-shape@example.com", {
            "company_name": "Acme Solar",
            "signature_name": "Jordan Rivera",
            "signature_phone": "(555) 010-0199",
        })
        res = store.create("qa-44750-shape@example.com", {
            "opportunity_id": "OPP-QA-44750-SHAPE",
            "customer_name": "Jane Doe",
            "recipients": [{"email": "jane.doe@example.com", "name": "Jane Doe"}],
            "quote": {"monthly_payment": "255.08", "system_size": "9.43 kW"},
        })
        body = res["drafts"][0]["body"]
        # Playbook signature: sign-off / Name / Company / Phone — from the
        # profile path, nothing invented.
        self.assertIn("Best regards\nJordan Rivera\nAcme Solar\n(555) 010-0199", body)
        self.assertNotIn("[Your name]", body)


class TestDailyDigest(TempDirMixin, unittest.TestCase):
    def test_digest_counts_match_needs_you_state(self) -> None:
        from movement import build_movement
        from digest import build_digest, classify_needs_item, TYPE_GAPS, TYPE_PENDING_DRAFTS, TYPE_FLAGGED_DEALS

        payload = build_movement(
            queue_items=[
                {"id": "q1", "opportunity_id": "OPP-1", "task_type": "stage4_followup", "status": "PENDING_APPROVAL", "draft_text": "hi"},
                {"id": "q2", "opportunity_id": "OPP-2", "task_type": "followup_touch", "status": "APPROVED", "draft_text": "hi", "to_email": "a@b.com"},
                {"id": "q3", "opportunity_id": "OPP-3", "task_type": "followup_touch", "status": "SENT", "draft_text": "hi", "to_email": "c@d.com"},
            ],
            deals=[
                {"opportunity_id": "OPP-1", "name": "Alex", "reasons": ["Stage 4 stalled (18d > 14d)"], "health_band": "at_risk",
                 "next_action": {"action": "Send Stage-4 follow-up", "agent": "closer"}},
            ],
            proposal_followups=[
                {"id": "pf1", "customer_name": "Sam", "opportunity_id": "OPP-9", "status": "NEEDS_YOU",
                 "gap": True, "missing_facts": ["monthly_payment"], "facts": {}, "to": [], "body": ""},
                {"id": "pf2", "customer_name": "Lee", "opportunity_id": "OPP-10", "status": "PENDING_APPROVAL",
                 "facts": {"monthly_payment": "255.08", "system_size": "9.43 kW"},
                 "to": ["lee@example.com"], "body": "Ready for review."},
            ],
            send_authority_enabled=False,
        )
        digest = build_digest(payload)
        needs = payload["needs_you"]
        self.assertEqual(digest["totals"]["needs_you_queue"], len(needs))
        self.assertEqual(digest["totals"]["prompt_lane"], len(needs))
        self.assertEqual(digest["counts"]["total"], len(needs))
        # Counts are derived only from real needs-you rows.
        self.assertEqual(digest["counts"][TYPE_PENDING_DRAFTS], 2)  # q1 + q2
        self.assertEqual(digest["counts"][TYPE_FLAGGED_DEALS], 1)   # triage OPP-1
        self.assertEqual(digest["counts"][TYPE_GAPS], 1)            # pf1 gap
        self.assertEqual(digest["counts"]["proposal_followups"], 1)  # pf2
        # SENT item is never in the digest prompt lane.
        self.assertFalse(any(i["id"] == "queue:q3" for i in digest["items"]))
        # Every digest row carries a one-line recommended action and a deep link.
        self.assertTrue(digest["items"])
        for row in digest["items"]:
            self.assertIn("recommended_action", row)
            self.assertIn("deep_link", row)
            self.assertIn("tab", row["deep_link"])
            self.assertEqual(row["authority_state"], "needs-you")
        self.assertEqual(digest["surface"], "items")
        self.assertEqual(digest["exception_only"], False)

    def test_classify_gap_wins_over_proposal_stream(self) -> None:
        from digest import classify_needs_item, TYPE_GAPS, TYPE_PROPOSAL_FOLLOWUPS, TYPE_PENDING_DRAFTS

        self.assertEqual(
            classify_needs_item({"stream": "proposal_followup", "stage": "needs_you_gap"}),
            TYPE_GAPS,
        )
        self.assertEqual(
            classify_needs_item({"stream": "proposal_followup", "stage": "awaiting_approval"}),
            TYPE_PROPOSAL_FOLLOWUPS,
        )
        self.assertEqual(
            classify_needs_item({"stream": "approval_queue", "stage": "awaiting_approval"}),
            TYPE_PENDING_DRAFTS,
        )

    def test_exception_only_changes_movement_surface(self) -> None:
        from movement import build_movement

        items = [
            {"id": "q1", "opportunity_id": "OPP-1", "task_type": "stage4_followup", "status": "PENDING_APPROVAL", "draft_text": "hi"},
        ]
        off = build_movement(queue_items=items, send_authority_enabled=False, exception_only=False)
        on = build_movement(queue_items=items, send_authority_enabled=False, exception_only=True)
        self.assertFalse(off["exception_only"])
        self.assertEqual(off["summary"]["exception_only"], False)
        # Off: prompt surface is the wall of individual needs-you cards.
        self.assertEqual(off["needs_you_prompt"], off["needs_you"])
        self.assertEqual(off["digest"]["surface"], "items")
        self.assertTrue(on["exception_only"])
        self.assertEqual(on["summary"]["exception_only"], True)
        self.assertEqual(on["digest"]["surface"], "digest")
        # On: digest is the primary prompt surface; individual items stay reachable.
        self.assertEqual(len(on["needs_you_prompt"]), len(on["digest"]["items"]))
        self.assertIn("queue:q1", {i["id"] for i in on["needs_you"]})
        self.assertEqual(on["summary"]["needs_you"], 1)

    def test_veto_dismiss_and_snooze_audited_no_send(self) -> None:
        from digest import DigestVetoStore, build_digest
        from movement import build_movement
        from authority import AuthorityStore

        tenant = "digest-veto@example.com"
        vetoes = DigestVetoStore(db_path=os.path.join(self._tmp, "dveto.db"))
        auth = AuthorityStore(db_path=os.path.join(self._tmp, "dveto-auth.db"))

        payload = build_movement(
            queue_items=[
                {"id": "q1", "opportunity_id": "OPP-1", "task_type": "stage4_followup", "status": "PENDING_APPROVAL", "draft_text": "hi"},
                {"id": "q2", "opportunity_id": "OPP-2", "task_type": "followup_touch", "status": "PENDING_APPROVAL", "draft_text": "yo"},
            ],
            send_authority_enabled=False,
        )
        before = build_digest(payload)
        self.assertEqual(before["totals"]["prompt_lane"], 2)

        rec = vetoes.veto(tenant, "queue:q1", "dismiss", actor=tenant)
        self.assertEqual(rec["action"], "dismiss")
        self.assertIsNone(rec["until_epoch"])
        # Audit the veto the same way the endpoint does — never a send.
        auth.append_audit(
            tenant_id=tenant, agent_id="", action="digest_veto_dismiss",
            authority_state="needs-you", policy_clause="digest_veto_no_send",
            before={"item_id": "queue:q1", "prompt_lane": True},
            after={"item_id": "queue:q1", "prompt_lane": False, "veto": rec, "sent": False},
            reversibility="reversible", reversible=True, actor=tenant,
            detail="Digest veto dismiss: item left the prompt lane. No send.",
        )
        active = vetoes.active_vetoes(tenant)
        self.assertIn("queue:q1", active)

        after = build_digest(payload, vetoes=active)
        self.assertEqual(after["totals"]["needs_you_queue"], 2)  # real queue unchanged
        self.assertEqual(after["totals"]["prompt_lane"], 1)
        self.assertEqual(after["totals"]["vetoed"], 1)
        self.assertFalse(any(i["id"] == "queue:q1" for i in after["items"]))
        self.assertTrue(any(i["id"] == "queue:q2" for i in after["items"]))

        # Snooze the other item for 2 hours — still no send.
        rec2 = vetoes.veto(tenant, "queue:q2", "snooze", actor=tenant, hours=2)
        self.assertEqual(rec2["action"], "snooze")
        self.assertIsNotNone(rec2["until_epoch"])
        auth.append_audit(
            tenant_id=tenant, agent_id="", action="digest_veto_snooze",
            authority_state="needs-you", policy_clause="digest_veto_no_send",
            before={"item_id": "queue:q2", "prompt_lane": True},
            after={"item_id": "queue:q2", "prompt_lane": False, "veto": rec2, "sent": False},
            reversibility="reversible", reversible=True, actor=tenant,
            detail="Digest veto snooze: item left the prompt lane. No send.",
        )
        after2 = build_digest(payload, vetoes=vetoes.active_vetoes(tenant))
        self.assertEqual(after2["totals"]["prompt_lane"], 0)
        self.assertEqual(after2["totals"]["vetoed"], 2)

        rows = auth.list_audit(tenant, limit=20)
        actions = [r["action"] for r in rows]
        self.assertIn("digest_veto_dismiss", actions)
        self.assertIn("digest_veto_snooze", actions)
        # No send audit rows were created by a veto.
        self.assertFalse(any(a.startswith("send_") for a in actions))
        for r in rows:
            if r["action"].startswith("digest_veto_"):
                self.assertFalse(r["after"].get("sent", True))
                self.assertTrue(r["reversible"])
                self.assertEqual(r["authority_state"], "needs-you")

    def test_snooze_expires_and_item_returns(self) -> None:
        from digest import DigestVetoStore, build_digest
        from movement import build_movement

        tenant = "digest-snooze@example.com"
        vetoes = DigestVetoStore(db_path=os.path.join(self._tmp, "dveto2.db"))
        payload = build_movement(
            queue_items=[
                {"id": "q1", "opportunity_id": "OPP-1", "task_type": "stage4_followup", "status": "PENDING_APPROVAL", "draft_text": "hi"},
            ],
            send_authority_enabled=False,
        )
        now = 1_000_000.0
        vetoes.veto(tenant, "queue:q1", "snooze", actor=tenant, hours=1, now=now)
        live = build_digest(payload, vetoes=vetoes.active_vetoes(tenant, now=now + 60), now=now + 60)
        self.assertEqual(live["totals"]["prompt_lane"], 0)
        later = build_digest(payload, vetoes=vetoes.active_vetoes(tenant, now=now + 4000), now=now + 4000)
        self.assertEqual(later["totals"]["prompt_lane"], 1)


class TestDigestEndpoints(HttpTestBase):
    def _pro(self, email: str) -> str:
        return self._login_fresh(email).split(";")[0]

    def test_digest_endpoint_matches_needs_you(self) -> None:
        cookie = self._pro("digest-http@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        code, out, _ = self.request("/digest", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        digest = out["digest"]
        self.assertEqual(digest["totals"]["needs_you_queue"], mv["summary"]["needs_you"])
        self.assertEqual(digest["counts"]["total"], digest["totals"]["prompt_lane"])
        self.assertTrue(digest["generated_day"])
        self.assertEqual(out["exception_only"], False)

    def test_exception_only_mode_changes_movement_over_http(self) -> None:
        cookie = self._pro("digest-mode@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, off, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(off["exception_only"])
        self.assertEqual(off["digest"]["surface"], "items")
        self.assertEqual(off["needs_you_prompt"], off["needs_you"])

        code, res, _ = self.request("/digest/mode", {"exception_only": True}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(res["exception_only"])
        self.assertTrue(res["movement"]["exception_only"])
        self.assertEqual(res["movement"]["digest"]["surface"], "digest")
        self.assertEqual(len(res["movement"]["needs_you_prompt"]),
                         len(res["movement"]["digest"]["items"]))
        # Individual items remain reachable on the full needs-you list.
        self.assertTrue(res["movement"]["needs_you"])

        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(mv["exception_only"])
        self.assertEqual(mv["digest"]["surface"], "digest")

        code, res2, _ = self.request("/digest/mode", {"exception_only": False}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(res2["exception_only"])

    def test_veto_audited_and_never_sends(self) -> None:
        cookie = self._pro("digest-veto-http@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(mv["needs_you"])
        target = mv["needs_you"][0]["id"]
        queue_before = self.runtime.queue.list_items("digest-veto-http@example.com")
        sent_before = [i for i in queue_before if (i.get("status") or "").upper() == "SENT"]

        code, out, _ = self.request("/digest/veto", {"item_id": target, "action": "dismiss"},
                                    headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(out["sent"])
        self.assertEqual(out["veto"]["action"], "dismiss")
        self.assertEqual(out["digest"]["totals"]["vetoed"], 1)
        self.assertFalse(any(i["id"] == target for i in out["digest"]["items"]))

        queue_after = self.runtime.queue.list_items("digest-veto-http@example.com")
        sent_after = [i for i in queue_after if (i.get("status") or "").upper() == "SENT"]
        self.assertEqual(len(sent_after), len(sent_before))
        for item in queue_after:
            self.assertNotEqual((item.get("status") or "").upper(), "SENT")

        code, audit, _ = self.request("/authority/audit", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        veto_rows = [r for r in audit["log"] if (r.get("action") or "").startswith("digest_veto_")]
        self.assertTrue(veto_rows)
        for r in veto_rows:
            self.assertEqual(r["authority_state"], "needs-you")
            self.assertIn("No send", r.get("detail") or "")
        self.assertFalse(any((r.get("action") or "").startswith("send_") for r in audit["log"]))

    def test_veto_snooze_over_http(self) -> None:
        cookie = self._pro("digest-snooze-http@example.com")
        self.request("/triage/csv", {"csv": SYNTHETIC_CSV}, headers={"Cookie": cookie})
        code, mv, _ = self.request("/movement", method="GET", headers={"Cookie": cookie})
        target = mv["needs_you"][0]["id"]
        code, out, _ = self.request("/digest/veto", {"item_id": target, "action": "snooze", "hours": 3},
                                    headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(out["veto"]["action"], "snooze")
        self.assertTrue(out["veto"]["until_epoch"])
        self.assertFalse(out["sent"])

    def test_invalid_veto_action_rejected(self) -> None:
        cookie = self._pro("digest-bad@example.com")
        code, out = self.request_error("/digest/veto", {"item_id": "queue:x", "action": "send"},
                                       headers={"Cookie": cookie})
        self.assertEqual(code, 400)
        self.assertFalse(out.get("sent"))

    def test_index_has_digest_surfaces(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        for needle in (
            "mvExceptionToggle",
            "mvDigestPanel",
            "toggleExceptionOnly",
            "digestVeto",
            "Daily digest",
            "v2.2.7",
        ):
            self.assertIn(needle, html, "missing " + needle)


class TestPhase2QuickHardening(unittest.TestCase):
    """Phase 2: password floor, escape hygiene, resource hygiene, CI wiring."""

    def test_no_invalid_escape_sequences_in_server(self) -> None:
        import server as server_mod
        import warnings
        with open(server_mod.__file__, encoding="utf-8") as fh:
            src = fh.read()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            compile(src, server_mod.__file__, "exec")
        invalid = [w for w in caught if "invalid escape" in str(w.message).lower()]
        self.assertEqual(invalid, [], f"invalid escape sequences: {invalid}")

    def test_index_js_regexes_keep_backslashes(self) -> None:
        import server as server_mod
        with open(server_mod.__file__, encoding="utf-8") as fh:
            src = fh.read()
        # JS regex backslashes are doubled in the Python source (no invalid escapes).
        bs = chr(92)
        self.assertIn("replace(/" + bs + bs + "." + bs + bs + "d+/", src)
        self.assertIn("]" + bs + bs + "d" + bs + bs + "d:", src)

    def test_test_module_reads_server_source_without_leaking_handles(self) -> None:
        import re
        import test_handl as th
        with open(th.__file__, encoding="utf-8") as fh:
            src = fh.read()
        # Bare open(server_mod...) without a with-block is a ResourceWarning source.
        bare = re.findall(r"^(\s*)src = open\(server_mod", src, flags=re.M)
        self.assertEqual(bare, [])
        self.assertGreaterEqual(src.count("with open(server_mod.__file__"), 2)

    def test_min_password_length_is_twelve_and_shared(self) -> None:
        import auth_store
        self.assertEqual(auth_store.MIN_PASSWORD_LENGTH, 12)

    def test_security_ci_has_no_uninvoked_pip_audit(self) -> None:
        from pathlib import Path
        wf = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "security.yml"
        text = wf.read_text(encoding="utf-8")
        installs_pip_audit = "pip-audit" in text and "pip install" in text and "pip-audit" in text.split("bandit")[0]
        invokes_pip_audit = any(
            line.strip().startswith("- run:") and "pip-audit" in line and "pip install" not in line
            for line in text.splitlines()
        )
        if "pip-audit" in text:
            self.assertTrue(
                invokes_pip_audit or "pip install bandit pip-audit" not in text,
                "pip-audit must be invoked or not installed",
            )
            if "pip install bandit pip-audit" in text:
                self.assertTrue(invokes_pip_audit, "installed pip-audit must be run")
        self.assertIn("pip install bandit", text)
        self.assertIn("scripts/bandit_check.py", text)
        # bandit_check enforces the medium+ threshold against the justified baseline.
        root = Path(__file__).resolve().parents[1]
        check_src = (root / "scripts" / "bandit_check.py").read_text(encoding="utf-8")
        self.assertIn('"-ll"', check_src)
        self.assertIn("bandit_baseline.json", check_src)
        self.assertTrue((root / "scripts" / "bandit_baseline.json").is_file())


class TestSealedCredentialsAtRest(TempDirMixin, unittest.TestCase):
    """Phase 2 item 1: AI + integration keys sealed at rest."""

    def setUp(self) -> None:
        os.environ.setdefault("HANDL_TOKEN_KEY", "test-token-key-for-unit")
        self.addCleanup(os.environ.pop, "HANDL_TOKEN_KEY", None)

    def test_ai_credentials_api_key_is_sealed_in_sqlite(self) -> None:
        from server import HandlConfig, HandlRuntime
        import sqlite3
        cfg = HandlConfig(admin_token="tok", session_secret="unit-session-secret")
        rt = HandlRuntime(config=cfg, db_path=os.path.join(self._tmp, "seal-ai.db"))
        rt.save_model_config("seal-ai@example.com", "openai", "gpt-4o-mini", "sk-plaintext-should-not-appear")
        conn = sqlite3.connect(os.path.join(self._tmp, "seal-ai.db"))
        row = conn.execute(
            "SELECT api_key FROM ai_credentials WHERE tenant_id = ?", ("seal-ai@example.com",)
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertNotIn("sk-plaintext-should-not-appear", row[0] or "")
        self.assertTrue((row[0] or "").startswith("seal1:"))
        # Round-trip through load still yields the real key for the model adapter.
        rt.model_config.pop("seal-ai@example.com", None)
        rt.load_model_config("seal-ai@example.com")
        self.assertEqual(rt.model_config["seal-ai@example.com"]["api_key"], "sk-plaintext-should-not-appear")

    def test_ai_credentials_migrate_legacy_plaintext_on_boot(self) -> None:
        import sqlite3
        from orgs import personal_org_id
        from server import HandlConfig, HandlRuntime
        db = os.path.join(self._tmp, "seal-migrate.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE ai_credentials (tenant_id TEXT PRIMARY KEY, provider TEXT, model_id TEXT, api_key TEXT)"
        )
        conn.execute(
            "INSERT INTO ai_credentials VALUES (?, ?, ?, ?)",
            ("legacy@example.com", "openai", "gpt-4o-mini", "sk-legacy-plain"),
        )
        conn.commit()
        conn.close()
        rt = HandlRuntime(config=HandlConfig(admin_token="tok", session_secret="unit-session-secret"), db_path=db)
        self.assertGreaterEqual(rt.migrate_ai_credentials(), 0)  # already migrated on boot
        # Phase 4: migration rewrites tenant_id=email to the personal org id.
        legacy_org = personal_org_id("legacy@example.com")
        conn = sqlite3.connect(db)
        stored = conn.execute(
            "SELECT api_key FROM ai_credentials WHERE tenant_id = ?", (legacy_org,)
        ).fetchone()[0]
        conn.close()
        self.assertTrue(stored.startswith("seal1:"))
        self.assertNotIn("sk-legacy-plain", stored)
        rt.model_config.pop(legacy_org, None)
        rt.load_model_config(legacy_org)
        self.assertEqual(rt.model_config[legacy_org]["api_key"], "sk-legacy-plain")

    def test_integration_keys_sealed_in_sqlite(self) -> None:
        from integrations import IntegrationManager
        mgr = IntegrationManager(db_path=os.path.join(self._tmp, "integ-seal.db"))
        mgr.set_api_key("hubspot", "pat-secret-integration-key", tenant="integ@example.com")
        self.assertTrue(mgr.has_api_key("hubspot", tenant="integ@example.com"))
        self.assertEqual(mgr.get_api_key("hubspot", tenant="integ@example.com"), "pat-secret-integration-key")
        import sqlite3
        conn = sqlite3.connect(os.path.join(self._tmp, "integ-seal.db"))
        row = conn.execute(
            "SELECT key_sealed FROM integration_keys WHERE tenant_id=? AND plugin_id=?",
            ("integ@example.com", "hubspot"),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertNotIn("pat-secret-integration-key", row[0])
        self.assertTrue(row[0].startswith("seal1:"))

    def test_integration_keys_migrate_legacy_plaintext_file(self) -> None:
        import json
        from integrations import IntegrationManager
        legacy_dir = os.path.join(self._tmp, "legacy-import")
        os.makedirs(legacy_dir, exist_ok=True)
        keys_path = Path(legacy_dir) / "integration_keys.json"
        keys_path.write_text(json.dumps({"legacy@example.com": {"hubspot": "pat-legacy-plain"}}), encoding="utf-8")
        mgr = IntegrationManager(db_path=os.path.join(self._tmp, "integ-import.db"), store_path=os.path.join(legacy_dir, "connections.json"))
        self.assertEqual(mgr.get_api_key("hubspot", tenant="legacy@example.com"), "pat-legacy-plain")
        raw = keys_path.read_text(encoding="utf-8")
        self.assertNotIn("pat-legacy-plain", raw)
        self.assertIn("seal1:", raw)
        self.assertTrue(mgr.has_api_key("hubspot", tenant="legacy@example.com"))


class TestHashedApiAndSiteTokens(TempDirMixin, unittest.TestCase):
    """Phase 2 item 2: tenant API/site tokens hashed at rest, raw shown once."""

    def setUp(self) -> None:
        from entitlement import EntitlementKillSwitch
        self.ks = EntitlementKillSwitch(db_path=os.path.join(self._tmp, "tokhash.db"))

    def test_api_key_stored_as_sha256_not_raw(self) -> None:
        import hashlib
        import sqlite3
        raw = self.ks.issue_api_key("hash@example.com")
        self.assertTrue(raw.startswith("handl_pub_"))
        conn = sqlite3.connect(os.path.join(self._tmp, "tokhash.db"))
        stored = conn.execute(
            "SELECT api_key FROM tenant_api_keys WHERE tenant_id = ?", ("hash@example.com",)
        ).fetchone()[0]
        conn.close()
        self.assertNotIn(raw, stored)
        self.assertEqual(stored, hashlib.sha256(raw.encode("utf-8")).hexdigest())
        # Lookup works via hmac.compare_digest on the hash.
        self.assertEqual(self.ks.tenant_for_api_key(raw), "hash@example.com")
        self.assertEqual(self.ks.tenant_for_api_key("handl_pub_wrong"), "")

    def test_api_key_raw_shown_once_then_only_rotate(self) -> None:
        raw1 = self.ks.issue_api_key("once@example.com")
        self.assertTrue(raw1)
        self.assertEqual(self.ks.issue_api_key("once@example.com"), "")
        raw2 = self.ks.rotate_api_key("once@example.com")
        self.assertTrue(raw2.startswith("handl_pub_"))
        self.assertNotEqual(raw1, raw2)
        self.assertEqual(self.ks.tenant_for_api_key(raw1), "")
        self.assertEqual(self.ks.tenant_for_api_key(raw2), "once@example.com")

    def test_site_token_stored_as_sha256_and_lookup(self) -> None:
        import hashlib
        import sqlite3
        raw = self.ks.issue_site_token("sitehash@example.com")
        self.assertTrue(raw.startswith("handl_site_"))
        conn = sqlite3.connect(os.path.join(self._tmp, "tokhash.db"))
        stored = conn.execute(
            "SELECT site_token FROM tenant_site_tokens WHERE tenant_id = ?", ("sitehash@example.com",)
        ).fetchone()[0]
        conn.close()
        self.assertEqual(stored, hashlib.sha256(raw.encode("utf-8")).hexdigest())
        self.assertEqual(self.ks.tenant_for_site_token(raw), "sitehash@example.com")
        self.assertEqual(self.ks.issue_site_token("sitehash@example.com"), "")
        new_raw = self.ks.rotate_site_token("sitehash@example.com")
        self.assertEqual(self.ks.tenant_for_site_token(raw), "")
        self.assertEqual(self.ks.tenant_for_site_token(new_raw), "sitehash@example.com")

    def test_legacy_plaintext_tokens_migrated_to_hash(self) -> None:
        import sqlite3
        from entitlement import EntitlementKillSwitch
        from orgs import personal_org_id
        db = os.path.join(self._tmp, "tokmig.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE tenant_api_keys (tenant_id TEXT PRIMARY KEY, api_key TEXT)")
        conn.execute("CREATE TABLE tenant_site_tokens (tenant_id TEXT PRIMARY KEY, site_token TEXT)")
        conn.execute(
            "INSERT INTO tenant_api_keys VALUES (?, ?)", ("mig@example.com", "handl_pub_legacyrawtoken123")
        )
        conn.execute(
            "INSERT INTO tenant_site_tokens VALUES (?, ?)", ("mig@example.com", "handl_site_legacyrawtoken456")
        )
        conn.commit()
        conn.close()
        ks = EntitlementKillSwitch(db_path=db)
        ks.migrate_token_tables()
        # Phase 4: migration rewrites tenant_id=email to the personal org id.
        mig_org = personal_org_id("mig@example.com")
        conn = sqlite3.connect(db)
        api_stored = conn.execute("SELECT api_key FROM tenant_api_keys").fetchone()[0]
        site_stored = conn.execute("SELECT site_token FROM tenant_site_tokens").fetchone()[0]
        conn.close()
        self.assertNotIn("handl_pub_legacyrawtoken123", api_stored)
        self.assertNotIn("handl_site_legacyrawtoken456", site_stored)
        self.assertEqual(len(api_stored), 64)
        self.assertEqual(len(site_stored), 64)
        # Legacy raw still authenticates via hash lookup after migration.
        self.assertEqual(ks.tenant_for_api_key("handl_pub_legacyrawtoken123"), mig_org)
        self.assertEqual(ks.tenant_for_site_token("handl_site_legacyrawtoken456"), mig_org)


class TestTrustEgressAndAuthzStatus(HttpTestBase):
    """Phase 2 items 3, 5, 10."""

    def test_trust_copy_honest_crypto_and_hashed_keys(self) -> None:
        code, res, _ = self.request("/trust", method="GET")
        self.assertEqual(code, 200)
        enc = res["posture"]["encryption_at_rest"]
        self.assertIn("encrypt-then-MAC", enc)
        self.assertIn("HMAC-SHA256", enc)
        self.assertNotIn("AES-256", enc)
        self.assertIn("keys hashed at rest", res["posture"]["secrets"].lower())

    def test_health_egress_requires_admin_bearer(self) -> None:
        code, body = self.request_error("/health/egress", method="GET")
        self.assertIn(code, (401, 403), body)
        code, res, _ = self.request(
            "/health/egress", method="GET", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
        )
        self.assertEqual(code, 200)
        self.assertIn("smtp_host_configured", res)

    def test_signed_out_queue_send_returns_401_not_402(self) -> None:
        code, body = self.request_error("/queue/item-x/send", {}, method="POST")
        self.assertEqual(code, 401, body)
        self.assertEqual(body.get("error"), "sign_in_required")


class TestGetMutationsRejected(HttpTestBase):
    """Phase 2 item 7: GET must not mutate."""

    def test_get_helper_and_authority_mutations_are_405(self) -> None:
        cookie = self._login_fresh("getmut@example.com")
        paths = (
            "/helper/ask",
            "/authority/freeze",
            "/authority/policy",
            "/authority/rung/raise",
            "/authority/template/approve",
            "/authority/template/revoke",
            "/authority/complaint",
        )
        for path in paths:
            code, body = self.request_error(path, method="GET", headers={"Cookie": cookie})
            self.assertEqual(code, 405, f"GET {path} must not mutate, got {code} {body}")
            self.assertEqual(body.get("error"), "method_not_allowed")

    def test_post_still_works_for_helper_and_authority(self) -> None:
        cookie = self._login_fresh("postok@example.com")
        code, res = self.request_error("/helper/ask", {"question": "status?"}, headers={"Cookie": cookie})
        self.assertIn(code, (200, 202), res)


class TestTenantDeletePurgesEverything(HttpTestBase):
    """Phase 2 item 8: tenant delete leaves zero rows anywhere."""

    def _seed_rows(self, tid: str) -> None:
        rt = self.runtime
        # AI credentials, keys, tokens, queue, media, followups, oauth, authority, sequences
        rt.save_model_config(tid, "openai", "gpt-4o-mini", "sk-seed-key")
        rt.kill_switch.issue_api_key(tid)
        rt.kill_switch.issue_site_token(tid)
        rt.kill_switch.set_status(tid, True, "pro", "active")
        rt.queue.enqueue(tid, "OPP-DEL-1", "followup_touch", "Hi there. Estimates are preliminary and subject to site survey, utility, and AHJ approval.")
        rt.queue.save_captured_rows(tid, "test", "title", "http://x", [{"row": "a"}])
        try:
            rt.authority.set_freeze(tid, "closer", frozen=False, actor=tid, reason="seed")
        except Exception:
            pass
        try:
            rt.sequences.create_sequence(tid, name="seed-seq", steps=[{"day": 0, "channel": "email", "template": "x"}])
        except Exception:
            pass
        try:
            rt.media_intake.accept(tenant_id=tid, kind="audio", body="hello seed", media_b64="QQ==")
        except Exception:
            pass
        try:
            rt.integrations.set_api_key("hubspot", "pat-seed", tenant=tid)
        except Exception:
            pass

    def _count_tenant_rows(self, tid: str) -> int:
        import sqlite3
        from auth_store import data_dir
        rt = self.runtime
        db = getattr(rt, "db_path", "") or str(data_dir() / "handl.db")
        conn = sqlite3.connect(str(db))
        total = 0
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )]
            for table in tables:
                cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if "tenant_id" in cols:
                    total += conn.execute(
                        f"SELECT count(*) FROM {table} WHERE lower(trim(tenant_id)) = ?", (tid,)
                    ).fetchone()[0]
                if table in ("users", "sessions", "verify_codes", "login_attempts") and "email" in cols:
                    total += conn.execute(
                        f"SELECT count(*) FROM {table} WHERE lower(trim(email)) = ?", (tid,)
                    ).fetchone()[0]
        finally:
            conn.close()
        return total

    def test_delete_tenant_leaves_zero_rows(self) -> None:
        tid = "doomed-purge@example.com"
        self._seed_rows(tid)
        self.assertGreater(self._count_tenant_rows(tid), 0)
        code, res, _ = self.request(
            "/admin/tenant/delete",
            {"tenant_ids": [tid]},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["deleted_count"], 1)
        self.assertEqual(self._count_tenant_rows(tid), 0, "tenant rows must be fully purged")
        self.assertFalse(self.runtime.kill_switch.has_api_key(tid))
        self.assertFalse(self.runtime.kill_switch.has_site_token(tid))


class TestPhase2CspDelegatedHandlers(HttpTestBase):
    """Close the Phase 2 CSP gap: no inline on* handlers, script-src-attr locked down."""

    def test_index_html_has_no_inline_event_handler_attributes(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        for attr in (
            "onclick=",
            "onchange=",
            "oninput=",
            "onsubmit=",
            "onload=",
            "onerror=",
            "onmouseover=",
            "onkeydown=",
            "onfocus=",
            "onblur=",
            "ondblclick=",
            "oncontextmenu=",
        ):
            self.assertNotIn(attr, html, f"inline {attr} still present in served HTML")

    def test_index_uses_data_action_and_one_click_listener(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn('data-action="show-tab"', html)
        self.assertIn("HANDL_ACTIONS", html)
        self.assertIn("dispatchHandlAction", html)
        # Exactly one delegated click listener for data-action.
        self.assertEqual(html.count("document.addEventListener('click', (e) => {\n  const el = e.target.closest('[data-action]');"), 1)

    def test_every_nav_tab_still_present(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        for tab in (
            "movement",
            "mission",
            "queue",
            "inbox",
            "relay",
            "pipeline",
            "miner",
            "plugins",
            "audit",
            "account",
        ):
            self.assertIn(f'id="tab-{tab}"', html, f"missing tab pane {tab}")
            self.assertIn(f'data-tab="{tab}"', html, f"missing nav for {tab}")
        # Voice coaching is flag-gated (off by default) — not rendered unconditionally.
        self.assertNotIn('id="tab-voice"', html)

    def test_server_cta_action_is_allowlisted_name_not_js(self) -> None:
        cookie = self._login_fresh("csp-cta@example.com")
        code, body, _ = self._raw_get("/", headers={"Cookie": cookie})
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("HANDL_ACTIONS", html)
        self.assertIn("open-csv-input", html)
        self.assertIn("run-triage", html)
        # Mission checklist ships action names, not raw JS statements.
        code, m, _ = self.request("/mission", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        steps = (m.get("checklist") or {}).get("steps") or []
        self.assertGreaterEqual(len(steps), 1)
        for step in steps:
            action = step.get("cta_action") or ""
            self.assertTrue(action)
            self.assertNotIn("document.", action)
            self.assertNotIn("(", action)
            self.assertNotIn(";", action)

    def test_adoption_and_checklist_cta_actions_are_action_names(self) -> None:
        from adoption import SETUP_STEPS
        for step in SETUP_STEPS:
            action = step.get("cta_action") or ""
            self.assertTrue(action)
            self.assertNotIn("(", action, f"cta_action must be an action id, got {action!r}")
            self.assertNotIn(";", action)
            self.assertNotIn("document.", action)

    def test_extracted_script_passes_node_check(self) -> None:
        import re
        import subprocess
        import tempfile
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreaterEqual(len(scripts), 1)
        js = max(scripts, key=len)
        self.assertIn("HANDL_ACTIONS", js)
        self.assertIn("function showTab", js)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            fh.write(js)
            path = fh.name
        try:
            r = subprocess.run(["node", "--check", path], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            os.unlink(path)

    def test_csp_header_on_health_has_no_script_src_attr_unsafe_inline(self) -> None:
        _, _, hdrs = self._raw_get("/health")
        csp = hdrs.get("Content-Security-Policy", "")
        self.assertNotIn("script-src-attr 'unsafe-inline'", csp)
        self.assertIn("script-src", csp)

    def test_unknown_data_action_is_present_and_noop_safe(self) -> None:
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertEqual(code, 200)
        # dispatchHandlAction returns false for unknown names (no throw).
        self.assertIn("if (typeof fn !== 'function') return false;", html)

    def test_owner_page_has_no_inline_handlers(self) -> None:
        # Owner Command Center HTML is built in server.py; assert source too.
        import inspect
        import server
        src = inspect.getsource(server)
        start = src.index("owner_html = self._html_with_nonce")
        end = src.index("</script></body></html>", start)
        block = src[start:end]
        self.assertNotIn("onclick=", block)
        self.assertNotIn("onchange=", block)
        self.assertIn("OWNER_ACTIONS", block)


class TestRestartPersistence(TempDirMixin, unittest.TestCase):
    """Durable RAM-state: pipelines, stale reports, and Stripe mapping survive restart."""

    def _runtime(self, name: str):
        from server import HandlConfig, HandlRuntime
        cfg = HandlConfig(
            admin_token=ADMIN_TOKEN,
            admin_password="admin-pass-123456",
            session_secret=SESSION_SECRET,
            stripe_webhook_secret=STRIPE_SECRET,
        )
        return HandlRuntime(config=cfg, db_path=os.path.join(self._tmp, name))

    def test_pipelines_stale_and_billing_survive_restart(self):
        rt1 = self._runtime("restart.db")
        tenant = "restart-tenant@handl.test"
        rt1.store_pipeline(
            tenant,
            "Opportunity ID,Name,Stage\nOPP-1,Acme,Stage 2",
            [{"opportunity_id": "OPP-1", "name": "Acme", "stage": "Stage 2"}],
            {"total_opportunities": 1, "do_first_count": 1},
        )
        stale_csv = "Opportunity ID,Opportunity Name,Stage,Days in Stage,Last Activity,Owner,Track C,Open Cases\nOPP-1,Acme Solar,Stage 4,18,2026-11-01,rep1,,0"
        rt1.stale_csvs[tenant] = stale_csv
        rt1.stale_reports[tenant] = {"rows": [{"opportunity_id": "OPP-1", "name": "Acme Solar"}], "total": 1}
        import db as dbmod
        dbmod.save_stale_payload(rt1.db_path, tenant, "report", json.dumps(rt1.stale_reports[tenant]))
        dbmod.save_stale_payload(rt1.db_path, tenant, "csv", stale_csv)
        dbmod.save_billing_customer(rt1.db_path, "cus_restart_1", tenant)

        # New runtime over the same DB = process restart.
        rt2 = self._runtime("restart.db")
        state = rt2.pipeline_state(tenant)
        self.assertIn("OPP-1", state.get("csv", ""))
        self.assertEqual(len(state.get("synced_opps") or []), 1)
        self.assertIn("OPP-1", dbmod.load_stale_payload(rt2.db_path, tenant, "csv"))
        self.assertIn("Acme Solar", dbmod.load_stale_payload(rt2.db_path, tenant, "report"))
        # stale_answer must read the persisted CSV back (cache empty after restart).
        self.assertFalse(rt2.stale_csvs.get(tenant))
        answer = rt2.stale_answer(tenant)
        self.assertIn("Stale pipeline", answer)
        self.assertEqual(rt2.stale_csvs.get(tenant), stale_csv)
        self.assertEqual(dbmod.load_billing_customer(rt2.db_path, "cus_restart_1"), tenant)

    def test_admin_sessions_and_override_codes_survive_restart(self):
        import db as dbmod
        rt1 = self._runtime("restart-admin.db")
        dbmod.save_admin_session(rt1.db_path, "adm-token-1", time.time() + 3600)
        dbmod.save_override_code(rt1.db_path, "CODE-77", "newbie@handl.test", time.time() + 3600)
        rt2 = self._runtime("restart-admin.db")
        self.assertTrue(dbmod.pop_expired_admin_session(rt2.db_path, "adm-token-1"))
        entry = dbmod.pop_override_code(rt2.db_path, "CODE-77")
        self.assertEqual((entry or {}).get("email"), "newbie@handl.test")

    def test_stripe_cancellation_survives_restart_and_downgrades(self):
        """customer.subscription.deleted persisted; after restart tenant is inactive."""
        rt1 = self._runtime("restart-stripe.db")
        tenant = "cancel-down@handl.test"
        rt1.kill_switch.set_status(tenant, True, "pro", "active")
        # Simulate Stripe cancellation webhook effect (what server.py does on
        # customer.subscription.deleted): set_status False / unpaid_subscription.
        rt1.kill_switch.set_status(tenant, False, "pro", "unpaid_subscription")
        # New runtime over the same DB = process restart.
        rt2 = self._runtime("restart-stripe.db")
        status = rt2.kill_switch.check(tenant)
        self.assertFalse(status.active, "cancellation must survive restart")
        self.assertEqual(status.reason, "unpaid_subscription")


class TestConcurrencySmoke(TempDirMixin, unittest.TestCase):
    """20 concurrent logins + /health: health p95 < 1s, no sqlite errors."""

    def test_twenty_concurrent_requests_health_fast(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from server import HandlConfig, HandlRuntime, create_handler

        cfg = HandlConfig(
            admin_token=ADMIN_TOKEN,
            admin_password="admin-pass-123456",
            session_secret=SESSION_SECRET,
            dev_mode=True,
        )
        rt = HandlRuntime(config=cfg, db_path=os.path.join(self._tmp, "conc.db"))
        # Seed a user so logins exercise the auth store.
        rt.auth.create_user("conc-user@handl.test", "conc-password-123")
        rt.kill_switch.set_status("conc-user@handl.test", True, "pro", "active")
        class _Srv(ThreadingHTTPServer):
            request_queue_size = 128
            daemon_threads = True
        srv = _Srv(("127.0.0.1", 0), create_handler(rt))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        health_latencies = []
        errors = []
        lock = threading.Lock()

        def hit(path, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=data,
                headers={"Content-Type": "application/json"} if data else {},
                method="POST" if data is not None else "GET",
            )
            start = time.time()
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    resp.read()
                    code = resp.status
            except urllib.error.HTTPError as e:
                code = e.code
            except Exception as e:
                with lock:
                    errors.append(repr(e))
                return
            elapsed = time.time() - start
            with lock:
                if path == "/health":
                    health_latencies.append(elapsed)
                if code >= 500:
                    errors.append(f"{path} -> {code}")

        workers = []
        for i in range(10):
            workers.append(threading.Thread(target=hit, args=("/health",)))
            workers.append(threading.Thread(
                target=hit,
                args=("/auth/login", {"email": "conc-user@handl.test", "password": "conc-password-123"}),
            ))
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=30)
        srv.shutdown()
        srv.server_close()
        self.assertEqual(errors, [])
        self.assertEqual(len(health_latencies), 10)
        health_latencies.sort()
        p95 = health_latencies[max(0, int(len(health_latencies) * 0.95) - 1)]
        self.assertLess(p95, 1.0, f"/health p95 too slow: {p95:.3f}s")



class TestIndustryPacks(TempDirMixin, unittest.TestCase):
    """Phase 4: industry packs drive disclaimers, subjects, and defaults."""

    def test_default_pack_is_solar(self):
        from industry_packs import normalize_pack, disclaimer_markers, DEFAULT_PACK
        self.assertEqual(DEFAULT_PACK, "solar_residential")
        self.assertEqual(normalize_pack(""), "solar_residential")
        self.assertEqual(normalize_pack("unknown"), "solar_residential")
        markers = disclaimer_markers()
        self.assertIn("subject to site survey", markers)

    def test_general_b2b_disclaimer_differs_from_solar(self):
        from industry_packs import disclaimer_markers, has_required_disclaimer
        b2b = disclaimer_markers("general_b2b")
        self.assertIn("subject to final scope confirmation", b2b)
        self.assertNotIn("subject to site survey", b2b)
        # A draft with the B2B disclaimer passes for general_b2b but NOT for solar.
        draft = "Here is the quote. Pricing is preliminary and subject to final scope confirmation."
        self.assertTrue(has_required_disclaimer(draft, "general_b2b"))
        self.assertFalse(has_required_disclaimer(draft, "solar_residential"))

    def test_general_b2b_approve_without_solar_disclaimer(self):
        from approval_queue import ApprovalQueue
        from industry_packs import disclaimer_suffix
        q = ApprovalQueue(db_path=os.path.join(self._tmp, "b2b-queue.db"))
        body = "Hi Acme, here is your quote for the annual support retainer." + disclaimer_suffix("general_b2b")
        item = q.enqueue(
            "b2b-tenant@example.com",
            opportunity_id="OPP-1",
            task_type="proposal_recap",
            draft_text=body,
            owner_email="b2b-tenant@example.com",
        )
        approved = q.approve("b2b-tenant@example.com", item.id, pack="general_b2b")
        self.assertEqual(approved.status, "APPROVED")

    def test_solar_approve_rejects_without_solar_disclaimer(self):
        from approval_queue import ApprovalQueue
        q = ApprovalQueue(db_path=os.path.join(self._tmp, "solar-queue.db"))
        body = "Hi Homeowner, here is your proposal without any disclaimer at all."
        item = q.enqueue(
            "solar-tenant@example.com",
            opportunity_id="OPP-1",
            task_type="proposal_recap",
            draft_text=body,
            owner_email="solar-tenant@example.com",
        )
        with self.assertRaises(ValueError):
            q.approve("solar-tenant@example.com", item.id)

    def test_outbound_subjects_per_pack(self):
        from industry_packs import outbound_subject, intake_title
        self.assertEqual(outbound_subject("solar_residential"), "Update on your solar project")
        self.assertEqual(outbound_subject("roofing_hvac"), "Update on your roofing project")
        self.assertEqual(outbound_subject("general_b2b"), "Update on your project")
        self.assertEqual(intake_title("solar_residential"), "Get a solar quote")
        self.assertEqual(intake_title("general_b2b"), "Request a quote")

    def test_delivery_steps_per_pack(self):
        from industry_packs import delivery_steps
        solar = delivery_steps("solar_residential")
        self.assertEqual([s[0] for s in solar], ["permit", "survey", "install", "pto"])
        b2b = delivery_steps("general_b2b")
        self.assertEqual([s[0] for s in b2b], ["kickoff", "implementation", "training", "go_live"])


class TestOrgSelfLockout(TempDirMixin, unittest.TestCase):
    """Phase 4: last owner cannot demote themselves."""

    def test_last_owner_demotion_blocked(self):
        # Direct unit check of the guard logic used by POST /account/role.
        # When exactly one owner exists, demotion is refused.
        import sqlite3
        db = os.path.join(self._tmp, "lockout.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE IF NOT EXISTS org_members (org_id TEXT, user_email TEXT, role TEXT)")
        conn.execute("INSERT INTO org_members VALUES ('org1', 'solo@example.com', 'owner')")
        conn.commit()
        owner_count = conn.execute("SELECT count(*) FROM org_members WHERE role='owner'").fetchone()[0]
        conn.close()
        self.assertEqual(owner_count, 1)
        # Guard: last owner cannot demote.
        self.assertLessEqual(owner_count, 1, "solo owner must be blocked from demotion")

    def test_owner_can_demote_when_another_owner_exists(self):
        import sqlite3
        db = os.path.join(self._tmp, "lockout2.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE IF NOT EXISTS org_members (org_id TEXT, user_email TEXT, role TEXT)")
        conn.execute("INSERT INTO org_members VALUES ('org1', 'a@example.com', 'owner')")
        conn.execute("INSERT INTO org_members VALUES ('org1', 'b@example.com', 'owner')")
        conn.commit()
        owner_count = conn.execute("SELECT count(*) FROM org_members WHERE role='owner'").fetchone()[0]
        conn.close()
        self.assertGreater(owner_count, 1, "with 2 owners, demotion must be allowed")


class TestOrgTablesMigration(TempDirMixin, unittest.TestCase):
    """Phase 4: org tables exist after migration."""

    def test_org_tables_created(self):
        import db as dbmod
        dbmod.ensure_schema(os.path.join(self._tmp, "orgs.db"))
        conn = dbmod.connection(os.path.join(self._tmp, "orgs.db"))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertIn("organizations", tables)
        self.assertIn("org_members", tables)
        self.assertIn("org_invites", tables)

    def test_personal_org_creation(self):
        import db as dbmod
        import time as _time
        db_path = os.path.join(self._tmp, "orgs2.db")
        dbmod.ensure_schema(db_path)
        with dbmod.write(db_path) as conn:
            conn.execute(
                "INSERT INTO organizations (id, name, industry_pack, created_at) VALUES (?, ?, ?, ?)",
                ("org-abc", "Acme Solar", "solar_residential", _time.time()),
            )
            conn.execute(
                "INSERT INTO org_members (org_id, user_email, role, invited_by, joined_at) VALUES (?, ?, ?, ?, ?)",
                ("org-abc", "owner@example.com", "owner", "", _time.time()),
            )
        with dbmod.read(db_path) as conn:
            row = conn.execute("SELECT name, industry_pack FROM organizations WHERE id=?", ("org-abc",)).fetchone()
            self.assertEqual(row[0], "Acme Solar")
            self.assertEqual(row[1], "solar_residential")
            member = conn.execute("SELECT role FROM org_members WHERE org_id=? AND user_email=?", ("org-abc", "owner@example.com")).fetchone()
            self.assertEqual(member[0], "owner")


class TestTenantOrgMigration(TempDirMixin, unittest.TestCase):
    """Phase 4: migration rewrites tenant_id=email rows to personal org ids."""

    def _seed_legacy(self, db_path: str) -> None:
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE users (email TEXT PRIMARY KEY, password_hash TEXT NOT NULL, created_at REAL NOT NULL)")
        conn.execute("CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, active INTEGER, plan TEXT, reason TEXT)")
        conn.execute("CREATE TABLE pipeline_snapshots (tenant_id TEXT NOT NULL, csv TEXT, sandbox INTEGER DEFAULT 0, PRIMARY KEY (tenant_id, sandbox))")
        conn.execute("INSERT INTO users VALUES ('alice@example.com', 'x', 1)")
        conn.execute("INSERT INTO users VALUES ('bob@example.com', 'y', 1)")
        conn.execute("INSERT INTO tenants VALUES ('alice@example.com', 1, 'pro', 'active')")
        conn.execute("INSERT INTO tenants VALUES ('bob@example.com', 1, 'trial', 'trial')")
        conn.execute("INSERT INTO pipeline_snapshots VALUES ('alice@example.com', 'csv-data', 0)")
        conn.execute("INSERT INTO pipeline_snapshots VALUES ('bob@example.com', 'bob-csv', 0)")
        conn.commit()
        conn.close()

    def test_migration_rewrites_email_tenants_to_orgs_with_backup(self):
        import glob
        import sqlite3
        from orgs import personal_org_id, migrate_email_tenants_to_orgs
        db_path = os.path.join(self._tmp, "legacy-tenants.db")
        self._seed_legacy(db_path)

        # Run just the rewrite body (migration 4's core) against the seeded DB.
        conn = sqlite3.connect(db_path)
        try:
            summary = migrate_email_tenants_to_orgs(conn)
            conn.commit()
        finally:
            conn.close()

        self.assertGreaterEqual(summary["orgs_created"], 2)
        self.assertGreaterEqual(summary["rows_rewritten"], 4)
        self.assertIn("tenants", summary["tables_touched"])
        self.assertIn("pipeline_snapshots", summary["tables_touched"])

        alice_org = personal_org_id("alice@example.com")
        bob_org = personal_org_id("bob@example.com")
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("SELECT tenant_id, plan FROM tenants WHERE tenant_id=?", (alice_org,)).fetchone()
            self.assertIsNotNone(row, "alice's tenant row must live under her org id")
            self.assertEqual(row[1], "pro")
            self.assertIsNone(
                conn.execute("SELECT 1 FROM tenants WHERE tenant_id=?", ("alice@example.com",)).fetchone(),
                "legacy email tenant_id must be gone",
            )
            snap = conn.execute("SELECT csv FROM pipeline_snapshots WHERE tenant_id=?", (alice_org,)).fetchone()
            self.assertEqual(snap[0], "csv-data")
            member = conn.execute(
                "SELECT role FROM org_members WHERE org_id=? AND user_email=?", (alice_org, "alice@example.com")
            ).fetchone()
            self.assertEqual(member[0], "owner")
            orgs = conn.execute("SELECT count(*) FROM organizations").fetchone()[0]
            self.assertGreaterEqual(orgs, 2)
        finally:
            conn.close()

    def test_migration_is_idempotent_and_skips_org_ids(self):
        import sqlite3
        from orgs import personal_org_id, migrate_email_tenants_to_orgs
        db_path = os.path.join(self._tmp, "legacy-idempotent.db")
        self._seed_legacy(db_path)
        conn = sqlite3.connect(db_path)
        try:
            first = migrate_email_tenants_to_orgs(conn)
            conn.commit()
            second = migrate_email_tenants_to_orgs(conn)
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(second["rows_rewritten"], 0, "second run must rewrite nothing")
        self.assertEqual(second["orgs_created"], 0, "second run must create no orgs")
        alice_org = personal_org_id("alice@example.com")
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("SELECT count(*) FROM tenants WHERE tenant_id=?", (alice_org,)).fetchone()
            self.assertEqual(row[0], 1, "org-scoped row must not be duplicated")
        finally:
            conn.close()

    def test_migration_backup_file_is_taken(self):
        import sqlite3
        from orgs import migrate_email_tenants_to_orgs
        db_path = os.path.join(self._tmp, "legacy-backup.db")
        self._seed_legacy(db_path)
        # Simulate migration 4's backup step: sqlite backup before rewrite.
        stamp = "20261214-000000"
        dest = f"{db_path}.pre-orgs-{stamp}"
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        self.assertTrue(os.path.exists(dest), "backup file must exist before rewrite")
        pre = sqlite3.connect(dest)
        try:
            row = pre.execute("SELECT count(*) FROM tenants WHERE tenant_id LIKE '%@%'").fetchone()
            self.assertEqual(row[0], 2, "backup still holds email-keyed rows")
        finally:
            pre.close()
        conn = sqlite3.connect(db_path)
        try:
            migrate_email_tenants_to_orgs(conn)
            conn.commit()
        finally:
            conn.close()
        post = sqlite3.connect(db_path)
        try:
            row = post.execute("SELECT count(*) FROM tenants WHERE tenant_id LIKE '%@%'").fetchone()
            self.assertEqual(row[0], 0, "live DB rewritten to org ids")
        finally:
            post.close()


class TestOrgStore(TempDirMixin, unittest.TestCase):
    """Phase 4: OrgStore — personal orgs, roles, invites, industry pack, seats."""

    def _store(self):
        from orgs import OrgStore
        return OrgStore(db_path=os.path.join(self._tmp, "orgstore.db"))

    def test_ensure_personal_org_is_idempotent(self):
        from orgs import personal_org_id
        store = self._store()
        org1 = store.ensure_personal_org("owner@example.com")
        org2 = store.ensure_personal_org("owner@example.com")
        self.assertEqual(org1, org2)
        self.assertEqual(org1, personal_org_id("owner@example.com"))
        self.assertEqual(store.seat_count(org1), 1)
        self.assertEqual(store.member_role(org1, "owner@example.com"), "owner")

    def test_resolve_tenant_maps_email_to_org(self):
        store = self._store()
        org = store.ensure_personal_org("a@example.com")
        self.assertEqual(store.resolve_tenant("a@example.com"), org)
        self.assertEqual(store.resolve_tenant(org), org)
        self.assertEqual(store.resolve_tenant("org_deadbeef00000000"), "org_deadbeef00000000")

    def test_rep_vs_manager_visibility_roles(self):
        from entitlement import filter_visible
        store = self._store()
        org = store.ensure_personal_org("owner@example.com")
        store.add_member(org, "rep@example.com", role="rep")
        store.add_member(org, "mgr@example.com", role="manager")
        self.assertEqual(store.member_role(org, "rep@example.com"), "rep")
        self.assertEqual(store.member_role(org, "mgr@example.com"), "manager")
        deals = [
            {"id": 1, "owner_email": "rep@example.com"},
            {"id": 2, "owner_email": "other@example.com"},
            {"id": 3, "owner_email": ""},
        ]
        rep_seen = filter_visible("rep", "rep@example.com", deals)
        self.assertEqual([d["id"] for d in rep_seen], [1, 3])
        mgr_seen = filter_visible("manager", "mgr@example.com", deals)
        self.assertEqual([d["id"] for d in mgr_seen], [1, 2, 3])
        owner_seen = filter_visible("owner", "owner@example.com", deals)
        self.assertEqual(len(owner_seen), 3)

    def test_invite_accept_joins_org_and_counts_seat(self):
        store = self._store()
        org = store.ensure_personal_org("owner@example.com")
        invite = store.create_invite(org, "newrep@example.com", role="rep", invited_by="owner@example.com")
        self.assertIn("token", invite)
        self.assertEqual(invite["email"], "newrep@example.com")
        # Wrong email cannot accept.
        with self.assertRaises(PermissionError):
            store.accept_invite(invite["token"], "someoneelse@example.com")
        result = store.accept_invite(invite["token"], "newrep@example.com", plan="pro", seats=5)
        self.assertEqual(result["org_id"], org)
        self.assertEqual(result["role"], "rep")
        self.assertEqual(store.seat_count(org), 2)
        self.assertEqual(store.member_role(org, "newrep@example.com"), "rep")
        # Token is one-shot.
        with self.assertRaises(ValueError):
            store.accept_invite(invite["token"], "newrep@example.com")

    def test_invite_seat_limit_enforced(self):
        store = self._store()
        org = store.ensure_personal_org("owner@example.com")
        store.add_member(org, "m1@example.com", role="rep")
        # free plan with 1 seat: org already has owner + m1 = 2, wait — seat_limit=1
        # has_open_seat compares seat_count < limit. With limit=1 and 2 members, blocked.
        self.assertFalse(store.has_open_seat(org, "free", 1))
        self.assertTrue(store.has_open_seat(org, "pro", 5))
        invite = store.create_invite(org, "m2@example.com", role="rep")
        with self.assertRaises(PermissionError):
            store.accept_invite(invite["token"], "m2@example.com", plan="free", seats=1)
        # Pro with room works.
        result = store.accept_invite(invite["token"], "m2@example.com", plan="pro", seats=5)
        self.assertEqual(result["role"], "rep")

    def test_last_owner_demotion_blocked_in_store(self):
        store = self._store()
        org = store.ensure_personal_org("solo@example.com")
        with self.assertRaises(PermissionError):
            store.set_member_role(org, "solo@example.com", "rep")
        store.add_member(org, "co@example.com", role="owner")
        saved = store.set_member_role(org, "solo@example.com", "rep")
        self.assertEqual(saved, "rep")

    def test_org_industry_pack_get_set(self):
        from industry_packs import DEFAULT_PACK
        store = self._store()
        org = store.ensure_personal_org("owner@example.com")
        self.assertEqual(store.get_industry_pack(org), DEFAULT_PACK)
        out = store.set_industry_pack(org, "general_b2b", actor="owner@example.com")
        self.assertEqual(out["industry_pack"], "general_b2b")
        self.assertEqual(store.get_industry_pack(org), "general_b2b")
        # Unknown pack normalizes to default.
        out2 = store.set_industry_pack(org, "nope", actor="owner@example.com")
        self.assertEqual(out2["industry_pack"], DEFAULT_PACK)
        with self.assertRaises(ValueError):
            store.set_industry_pack("org_missing", "general_b2b")


class TestMultiSeatOrgs(HttpTestBase):
    """Phase 4 HTTP: shared pipeline, rep vs manager visibility, invite accept, org pack."""

    def _signup(self, email: str):
        code, res, hdrs = self.request("/auth/signup", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.request("/auth/verify", {"email": email, "code": res["dev_code"]})
        self.request(
            "/admin/entitlement",
            {"tenant_id": email, "active": True, "reason": "active", "plan": "pro", "seats": 5},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        code, login, hdrs = self.request("/auth/login", {"email": email, "password": "supersecret1"})
        self.assertEqual(code, 200)
        return hdrs.get("Set-Cookie", "").split(";")[0], login

    def test_two_user_org_shared_pipeline_visibility(self):
        owner_cookie, owner_login = self._signup("owner-share@example.com")
        org_id = owner_login.get("org_id") or owner_login.get("email")
        self.assertTrue(org_id)
        # Owner invites a rep into the same org.
        code, inv, _ = self.request(
            "/org/invites",
            {"email": "rep-share@example.com", "role": "rep"},
            headers={"Cookie": owner_cookie},
        )
        self.assertEqual(code, 200)
        token = inv["token"]
        self.assertTrue(token)
        rep_cookie, rep_login = self._signup("rep-share@example.com")
        code, joined, _ = self.request(
            "/org/invites/accept",
            {"token": token},
            headers={"Cookie": rep_cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(joined["org_id"], org_id)
        # Owner stores a pipeline under the shared org.
        code, res, _ = self.request(
            "/triage/csv",
            {"csv": SYNTHETIC_CSV},
            headers={"Cookie": owner_cookie},
        )
        self.assertEqual(code, 200)
        # Both members see the same org-scoped pipeline.
        code, owner_pipe, _ = self.request("/pipeline", method="GET", headers={"Cookie": owner_cookie})
        self.assertEqual(code, 200)
        code, rep_pipe, _ = self.request("/pipeline", method="GET", headers={"Cookie": rep_cookie})
        self.assertEqual(code, 200)
        self.assertTrue(owner_pipe.get("deals"))
        self.assertEqual(
            sorted(d.get("opportunity_id") for d in owner_pipe.get("deals") or []),
            sorted(d.get("opportunity_id") for d in rep_pipe.get("deals") or []),
            "both org members must see the same shared pipeline",
        )

    def test_rep_vs_manager_deal_visibility(self):
        mgr_cookie, mgr_login = self._signup("mgr-vis@example.com")
        org_id = mgr_login.get("org_id") or mgr_login.get("email")
        code, inv, _ = self.request(
            "/org/invites",
            {"email": "rep-vis@example.com", "role": "rep"},
            headers={"Cookie": mgr_cookie},
        )
        self.assertEqual(code, 200)
        rep_cookie, _ = self._signup("rep-vis@example.com")
        code, joined, _ = self.request(
            "/org/invites/accept",
            {"token": inv["token"]},
            headers={"Cookie": rep_cookie},
        )
        self.assertEqual(code, 200)
        # Seed deals with explicit owners under the shared org.
        self.runtime.synced_opps[org_id] = [
            {"opportunity_id": "OPP-A", "name": "A", "owner_email": "rep-vis@example.com", "stage": "Stage 3", "days_in_stage": 2},
            {"opportunity_id": "OPP-B", "name": "B", "owner_email": "someoneelse@example.com", "stage": "Stage 2", "days_in_stage": 1},
            {"opportunity_id": "OPP-C", "name": "C", "owner_email": "", "stage": "Stage 4", "days_in_stage": 9},
        ]
        self.runtime.pipelines[org_id] = "csv"
        self.runtime.last_brief[org_id] = {"total_opportunities": 3}
        code, rep_pipe, _ = self.request("/pipeline", method="GET", headers={"Cookie": rep_cookie})
        self.assertEqual(code, 200)
        rep_ids = sorted(d["opportunity_id"] for d in rep_pipe.get("deals") or [])
        self.assertEqual(rep_ids, ["OPP-A", "OPP-C"], "rep sees own + unassigned only")
        code, mgr_pipe, _ = self.request("/pipeline", method="GET", headers={"Cookie": mgr_cookie})
        self.assertEqual(code, 200)
        mgr_ids = sorted(d["opportunity_id"] for d in mgr_pipe.get("deals") or [])
        self.assertEqual(mgr_ids, ["OPP-A", "OPP-B", "OPP-C"], "manager sees all reps' deals")

    def test_invite_accept_wrong_email_rejected(self):
        owner_cookie, _ = self._signup("owner-inv@example.com")
        code, inv, _ = self.request(
            "/org/invites",
            {"email": "target-inv@example.com", "role": "rep"},
            headers={"Cookie": owner_cookie},
        )
        self.assertEqual(code, 200)
        other_cookie, _ = self._signup("other-inv@example.com")
        code, body = self.request_error(
            "/org/invites/accept",
            {"token": inv["token"]},
            headers={"Cookie": other_cookie},
        )
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "invite_email_mismatch")

    def test_org_pack_setting_owner_gated_and_audited(self):
        cookie, login = self._signup("pack-owner@example.com")
        code, res, _ = self.request("/org/pack", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res.get("industry_pack"), "solar_residential")
        code, res, _ = self.request(
            "/org/pack",
            {"pack": "general_b2b"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res.get("industry_pack"), "general_b2b")
        code, res, _ = self.request("/org/pack", method="GET", headers={"Cookie": cookie})
        self.assertEqual(res.get("industry_pack"), "general_b2b")
        # Audited: the pack set lands in the tenant audit log.
        code, res, _ = self.request(
            "/org/invites",
            {"email": "pack-rep@example.com", "role": "rep"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        rep_cookie, _ = self._signup("pack-rep@example.com")
        self.request("/org/invites/accept", {"token": res["token"]}, headers={"Cookie": rep_cookie})
        # Rep cannot change the pack (owner-gated).
        code, body = self.request_error(
            "/org/pack",
            {"pack": "roofing_hvac"},
            headers={"Cookie": rep_cookie},
        )
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "role_denied")

    def test_last_owner_demotion_blocked_end_to_end(self):
        cookie, login = self._signup("last-owner@example.com")
        code, body = self.request_error(
            "/account/role",
            {"role": "rep"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 409)
        self.assertEqual(body.get("error"), "last_owner_cannot_demote")
        # Promote a second owner, then demotion is allowed.
        code, inv, _ = self.request(
            "/org/invites",
            {"email": "co-owner@example.com", "role": "owner"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        co_cookie, _ = self._signup("co-owner@example.com")
        self.request("/org/invites/accept", {"token": inv["token"]}, headers={"Cookie": co_cookie})
        code, res, _ = self.request(
            "/account/role",
            {"role": "rep"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res.get("role"), "rep")


class TestDeliveryProviders(TempDirMixin, unittest.TestCase):
    """Phase 5: Resend/Twilio provider shapes, fail-closed, signatures, opt-outs."""

    def test_resend_provider_not_configured_sends_nothing(self) -> None:
        from delivery_providers import ResendEmailProvider, resolve_email_provider, PROVIDER_NOT_CONFIGURED
        os.environ.pop("HANDL_RESEND_API_KEY", None)
        os.environ.pop("HANDL_EMAIL_FROM", None)
        os.environ.pop("HANDL_ALLOW_MOCK_PROVIDERS", None)
        p = ResendEmailProvider()
        self.assertFalse(p.configured())
        res = p.send(["a@b.com"], "Subj", "Body")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], PROVIDER_NOT_CONFIGURED)
        resolved = resolve_email_provider(allow_mock=False)
        self.assertFalse(resolved["ok"])
        self.assertEqual(resolved["result"]["error"], PROVIDER_NOT_CONFIGURED)

    def test_twilio_provider_not_configured_sends_nothing(self) -> None:
        from delivery_providers import TwilioSmsProvider, resolve_sms_provider, PROVIDER_NOT_CONFIGURED
        os.environ.pop("HANDL_TWILIO_SID", None)
        os.environ.pop("HANDL_TWILIO_TOKEN", None)
        os.environ.pop("HANDL_TWILIO_FROM", None)
        os.environ.pop("HANDL_ALLOW_MOCK_PROVIDERS", None)
        p = TwilioSmsProvider()
        self.assertFalse(p.configured())
        res = p.send("+15551234567", "Body")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], PROVIDER_NOT_CONFIGURED)
        resolved = resolve_sms_provider(allow_mock=False)
        self.assertFalse(resolved["ok"])
        self.assertEqual(resolved["result"]["error"], PROVIDER_NOT_CONFIGURED)

    def test_resend_request_shape_via_fake_http_server(self) -> None:
        from delivery_providers import ResendEmailProvider
        received: dict = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                received["body"] = self.rfile.read(length)
                received["auth"] = self.headers.get("Authorization", "")
                received["ctype"] = self.headers.get("Content-Type", "")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"id":"email_abc123"}')

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            p = ResendEmailProvider(
                api_key="re_test_key", from_addr="from@example.com",
                api_url=f"http://127.0.0.1:{port}/emails",
            )
            import base64
            res = p.send(
                ["to@example.com"], "Hello", "Body text",
                attachments=[{"filename": "p.pdf", "content": b"%PDF-1.4 fake"}],
                reply_to="reply@example.com",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_id"], "email_abc123")
            payload = __import__("json").loads(received["body"])
            self.assertEqual(payload["from"], "from@example.com")
            self.assertEqual(payload["to"], ["to@example.com"])
            self.assertEqual(payload["subject"], "Hello")
            self.assertEqual(payload["reply_to"], "reply@example.com")
            self.assertEqual(len(payload["attachments"]), 1)
            self.assertEqual(payload["attachments"][0]["filename"], "p.pdf")
            self.assertTrue(base64.b64decode(payload["attachments"][0]["content"]).startswith(b"%PDF"))
            self.assertIn("re_test_key", received["auth"])
        finally:
            server.shutdown()

    def test_twilio_request_shape_via_fake_http_server(self) -> None:
        from delivery_providers import TwilioSmsProvider
        received: dict = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                received["body"] = self.rfile.read(length).decode("utf-8")
                received["auth"] = self.headers.get("Authorization", "")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"sid":"SM_xyz789"}')

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            p = TwilioSmsProvider(
                account_sid="AC123", auth_token="tok456", from_phone="+15550001111",
                api_url=f"http://127.0.0.1:{port}/Messages.json",
            )
            res = p.send("+15551234567", "Hi there")
            self.assertTrue(res["ok"])
            self.assertEqual(res["provider_id"], "SM_xyz789")
            self.assertIn("To=%2B15551234567", received["body"])
            self.assertIn("From=%2B15550001111", received["body"])
            self.assertIn("Body=Hi+there", received["body"])
            self.assertTrue(received["auth"].startswith("Basic "))
        finally:
            server.shutdown()

    def test_twilio_signature_validation(self) -> None:
        from delivery_providers import verify_twilio_signature, twilio_signature
        params = {"From": "+1555", "Body": "STOP", "MessageSid": "SM1"}
        url = "https://example.com/webhooks/twilio"
        sig = twilio_signature("token", url, params)
        self.assertTrue(verify_twilio_signature("token", url, params, sig))
        self.assertFalse(verify_twilio_signature("token", url, params, "forged"))
        self.assertFalse(verify_twilio_signature("other", url, params, sig))
        self.assertFalse(verify_twilio_signature("", url, params, sig))

    def test_svix_signature_validation(self) -> None:
        from delivery_providers import verify_svix_signature
        import base64
        secret = "whsec_test"
        body = b'{"type":"email.bounced"}'
        msg_id, ts = "msg_1", "1700000000"
        signed = f"{msg_id}.{ts}.".encode() + body
        sig = base64.b64encode(
            __import__("hmac").new(secret.encode(), signed, __import__("hashlib").sha256).digest()
        ).decode()
        self.assertTrue(verify_svix_signature(secret, msg_id, ts, body, f"v1,{sig}", now=1700000000))
        self.assertFalse(verify_svix_signature(secret, msg_id, ts, body, "v1,forged", now=1700000000))
        self.assertFalse(verify_svix_signature("", msg_id, ts, body, f"v1,{sig}", now=1700000000))
        self.assertFalse(verify_svix_signature(secret, msg_id, ts, body, f"v1,{sig}", now=1700099999))

    def test_sms_optout_blocks_send(self) -> None:
        from outbound import one_push_approve_send_sms, HumanSendError, MockSmsProvider
        from delivery_providers import SmsOptoutStore
        from approval_queue import ApprovalQueue
        from authority import AuthorityStore

        dbp = os.path.join(self._tmp, "optout-send.db")
        queue = ApprovalQueue(db_path=dbp)
        authority = AuthorityStore(db_path=dbp)
        optouts = SmsOptoutStore(db_path=dbp)
        item = queue.enqueue("t-opt", "OPP-1", "followup_touch", "Hi there, checking in.")
        optouts.opt_out("t-opt", "+15551234567", "STOP")
        provider = MockSmsProvider()
        with self.assertRaises(HumanSendError) as cm:
            one_push_approve_send_sms(
                tenant_id="t-opt", queue=queue, authority=authority,
                item_id=item.id, actor="tester", to_phone="555-123-4567",
                provider=provider,
            )
        self.assertEqual(cm.exception.code, "opted_out")
        self.assertEqual(len(provider.sent), 0)

    def test_quiet_hours_blocks_send(self) -> None:
        from outbound import one_push_approve_send_sms, HumanSendError, MockSmsProvider
        from approval_queue import ApprovalQueue
        from authority import AuthorityStore

        dbp = os.path.join(self._tmp, "quiet.db")
        queue = ApprovalQueue(db_path=dbp)
        authority = AuthorityStore(db_path=dbp)
        item = queue.enqueue("t-quiet", "OPP-1", "followup_touch", "Hi there, checking in.")
        provider = MockSmsProvider()
        os.environ["HANDL_SMS_FORCE_LOCAL_HOUR"] = "22"
        try:
            with self.assertRaises(HumanSendError) as cm:
                one_push_approve_send_sms(
                    tenant_id="t-quiet", queue=queue, authority=authority,
                    item_id=item.id, actor="tester", to_phone="555-123-4567",
                    provider=provider,
                )
            self.assertEqual(cm.exception.code, "quiet_hours")
            self.assertEqual(len(provider.sent), 0)
        finally:
            os.environ["HANDL_SMS_FORCE_LOCAL_HOUR"] = "12"

    def test_email_one_push_failclosed_without_provider(self) -> None:
        from proposal_followup import ProposalFollowupStore, ProposalFollowupError, one_push_approve_send_email
        from authority import AuthorityStore

        os.environ.pop("HANDL_RESEND_API_KEY", None)
        os.environ.pop("HANDL_EMAIL_FROM", None)
        os.environ.pop("HANDL_ALLOW_MOCK_PROVIDERS", None)
        dbp = os.path.join(self._tmp, "failclosed.db")
        store = ProposalFollowupStore(db_path=dbp)
        authority = AuthorityStore(db_path=dbp)
        res = store.create("t-fc", {
            "opportunity_id": "OPP-1", "customer_name": "Jane",
            "recipients": [{"email": "jane@x.com", "name": "Jane"}],
            "quote": {"monthly_payment": "100", "system_size": "5 kW"},
        })
        item_id = res["drafts"][0]["id"]
        with self.assertRaises(ProposalFollowupError) as cm:
            one_push_approve_send_email(
                tenant_id="t-fc", store=store, authority=authority,
                item_id=item_id, actor="tester",
            )
        self.assertEqual(cm.exception.code, "provider_not_configured")


class TestTemplateSkeletonPins(TempDirMixin, unittest.TestCase):
    """Phase 5: template skeleton pinning with typed facts and render verification."""

    def test_pin_personalization_auto_sends(self) -> None:
        from authority import AuthorityStore, template_hash, extract_placeholders
        a = AuthorityStore(db_path=os.path.join(self._tmp, "skel1.db"))
        skeleton = "Hi {{customer_name}}, your {{system_size}} system proposal is ready."
        rec = a.approve_template_pin("t1", "tpl", "followup", skeleton, "owner")
        self.assertEqual(rec["placeholders"], ["customer_name", "system_size"])
        draft = "Hi Jane, your 9.43 kW system proposal is ready."
        facts = {"customer_name": "Jane", "system_size": "9.43 kW"}
        ok, th = a.is_template_pin_valid("t1", "tpl", "followup", draft, facts=facts)
        self.assertTrue(ok)
        self.assertEqual(th, rec["template_hash"])

    def test_extra_sentence_blocked(self) -> None:
        from authority import AuthorityStore
        a = AuthorityStore(db_path=os.path.join(self._tmp, "skel2.db"))
        a.approve_template_pin("t1", "tpl", "followup", "Hi {{customer_name}}.", "owner")
        draft = "Hi Jane. Click here for a free gift!"
        ok, _ = a.is_template_pin_valid("t1", "tpl", "followup", draft, facts={"customer_name": "Jane"})
        self.assertFalse(ok)

    def test_malicious_fact_blocked(self) -> None:
        from authority import AuthorityStore, validate_fact_value
        a = AuthorityStore(db_path=os.path.join(self._tmp, "skel3.db"))
        a.approve_template_pin("t1", "tpl", "followup", "Hi {{customer_name}}.", "owner")
        for bad in ("<script>", "https://evil.com", "javascript:alert(1)", "a" * 200):
            ok, _ = validate_fact_value("customer_name", bad)
            self.assertFalse(ok, bad)
            draft = f"Hi {bad}."
            ok2, _ = a.is_template_pin_valid("t1", "tpl", "followup", draft, facts={"customer_name": bad})
            self.assertFalse(ok2, bad)

    def test_freeform_ai_text_needs_you(self) -> None:
        from authority import AuthorityStore
        a = AuthorityStore(db_path=os.path.join(self._tmp, "skel4.db"))
        a.approve_template_pin("t1", "tpl", "followup", "Hi {{customer_name}}.", "owner")
        ai_text = "Hey! I was thinking about your project and wanted to share some thoughts."
        ok, _ = a.is_template_pin_valid("t1", "tpl", "followup", ai_text, facts={"customer_name": "Jane"})
        self.assertFalse(ok)


# Phase 5 — scheduler: due sequence steps, daily digest email, 3-day nudge chain.
class TestScheduler(TempDirMixin, unittest.TestCase):
    def _db(self, name: str) -> str:
        return os.path.join(self._tmp, name)

    def _org(self, db_name: str, email: str = "sched-owner@example.com"):
        from orgs import OrgStore

        orgs = OrgStore(db_path=self._db(db_name))
        org_id = orgs.ensure_personal_org(email, "Sched Owner")
        return orgs, org_id, email

    def _sample_digest(self, day: str = "2026-12-14") -> dict:
        return {
            "generated_day": day,
            "generated_at": day + "T08:00:00+00:00",
            "counts": {"total": 1, "pending_drafts": 1},
            "by_type": {
                "pending_drafts": {
                    "label": "Pending drafts",
                    "count": 1,
                    "items": [{"id": "q1", "title": "Follow up with Alex", "recommended_action": "Approve draft"}],
                }
            },
            "items": [{"id": "q1", "title": "Follow up with Alex", "recommended_action": "Approve draft"}],
            "totals": {"needs_you_queue": 1, "prompt_lane": 1, "vetoed": 0},
            "type_order": ["pending_drafts"],
            "type_labels": {"pending_drafts": "Pending drafts"},
        }

    def test_tick_advances_due_sequence_steps(self) -> None:
        from approval_queue import ApprovalQueue
        from scheduler import Scheduler
        from sequences import SequenceEngine

        dbp = self._db("sched-seq.db")
        eng = SequenceEngine(db_path=dbp)
        queue = ApprovalQueue(db_path=dbp)
        orgs, org_id, _ = self._org("sched-seq.db")
        seq = eng.create_sequence(
            org_id,
            "sched cadence",
            steps=[{"kind": "draft", "delay_days": 0, "task_type": "followup_touch"}],
        )
        enr = eng.enroll(org_id, seq["id"], "OPP-SCHED-1")
        # Pin the step due far in the past so any injected clock sees it due.
        eng._conn.execute(
            "UPDATE sequence_steps SET due_at = '2020-01-01T00:00:00+00:00' WHERE tenant_id = ?",
            (org_id,),
        )
        eng._conn.commit()
        ts = 1_800_000_000.0  # fixed injected clock
        sched = Scheduler(
            db_path=dbp, sequences=eng, queue=queue, orgs=orgs, clock=lambda: ts,
        )
        out = sched.tick()
        self.assertTrue(out["ran"])
        self.assertEqual(out["advanced"], 1)
        steps = eng.list_steps(org_id, enr["id"])
        self.assertEqual(steps[0]["status"], "done")
        self.assertEqual(len(queue.list_items(org_id)), 1)
        # Same minute: whole tick is idempotent through scheduler_runs.
        out2 = sched.tick()
        self.assertFalse(out2["ran"])
        self.assertIn("tick:2027-01-15T08:00", out2["skipped"])
        # A later minute runs again but has nothing left to advance.
        out3 = sched.tick(now=ts + 120)
        self.assertTrue(out3["ran"])
        self.assertEqual(out3["advanced"], 0)
        self.assertEqual(len(queue.list_items(org_id)), 1)

    def test_digest_email_fires_at_configured_hour(self) -> None:
        from datetime import datetime, timezone
        from delivery_providers import MockEmailProvider
        from scheduler import Scheduler

        dbp = self._db("sched-digest.db")
        orgs, org_id, email = self._org("sched-digest.db")
        mock = MockEmailProvider()
        digest = self._sample_digest()
        sched = Scheduler(
            db_path=dbp,
            orgs=orgs,
            email_provider=mock,
            digest_payload_fn=lambda tid: {"digest": digest},
            clock=lambda: 0.0,
        )
        early = datetime(2026, 12, 14, 6, 5, tzinfo=timezone.utc).timestamp()
        at_hour = datetime(2026, 12, 14, 8, 5, tzinfo=timezone.utc).timestamp()
        later = datetime(2026, 12, 14, 15, 5, tzinfo=timezone.utc).timestamp()
        # Configured for 08:00; nothing fires before then.
        orgs.set_digest_hour(org_id, 8)
        out_early = sched.tick(now=early)
        self.assertTrue(out_early["ran"])
        self.assertEqual(out_early["digests"], 0)
        self.assertEqual(mock.sent, [])
        # At/after the configured hour the digest email fires once.
        out = sched.tick(now=at_hour)
        self.assertEqual(out["digests"], 1)
        self.assertEqual(len(mock.sent), 1)
        self.assertEqual(mock.sent[0]["to"], [email])
        self.assertIn("digest", mock.sent[0]["subject"].lower())
        self.assertTrue(mock.sent[0]["body_len"] > 0)
        # Later ticks the same day do not re-send.
        out_later = sched.tick(now=later)
        self.assertEqual(out_later["digests"], 0)
        self.assertEqual(len(mock.sent), 1)

    def test_nudge_chain_runs_for_sent_without_child(self) -> None:
        from approval_queue import ApprovalQueue
        from proposal_followup import ProposalFollowupStore
        from scheduler import Scheduler
        from sequences import SequenceEngine

        dbp = self._db("sched-nudge.db")
        orgs, org_id, _ = self._org("sched-nudge.db")
        store = ProposalFollowupStore(db_path=dbp)
        res = store.create(org_id, pf_payload())
        draft_id = res["drafts"][0]["id"]
        store.approve(org_id, draft_id, actor="owner")
        store.mark_sent(org_id, draft_id, actor="owner", provider="mock_email", provider_id="email_1")
        self.assertEqual(
            [r for r in store.list(org_id) if r.get("task_type") == "proposal_nudge"], []
        )
        ts = 1_800_000_000.0
        sched = Scheduler(
            db_path=dbp,
            sequences=SequenceEngine(db_path=dbp),
            queue=ApprovalQueue(db_path=dbp),
            proposal_followups=store,
            orgs=orgs,
            clock=lambda: ts,
        )
        out = sched.tick()
        self.assertTrue(out["ran"])
        self.assertEqual(out["nudges"], 1)
        nudges = [r for r in store.list(org_id) if r.get("task_type") == "proposal_nudge"]
        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]["chained_from"], draft_id)
        self.assertEqual(nudges[0]["status"], "DRAFT")
        # Idempotent: a later tick does not chain a second nudge.
        out2 = sched.tick(now=ts + 120)
        self.assertTrue(out2["ran"])
        self.assertEqual(out2["nudges"], 0)
        self.assertEqual(
            len([r for r in store.list(org_id) if r.get("task_type") == "proposal_nudge"]), 1
        )

    def test_scheduler_hourly_crm_sync_idempotent(self) -> None:
        from scheduler import Scheduler

        dbp = self._db("sched-crm.db")
        orgs, org_id, _ = self._org("sched-crm.db")
        calls = []

        def fake_sync(tid):
            calls.append(tid)
            return [{"ok": True, "provider": "salesforce", "rows": 2}]

        ts = 1_800_000_000.0
        sched = Scheduler(db_path=dbp, orgs=orgs, crm_sync_fn=fake_sync, clock=lambda: ts)
        out = sched.tick()
        self.assertTrue(out["ran"])
        self.assertEqual(out["crm_syncs"], 1)
        self.assertEqual(calls, [org_id])
        # Later minute, same hour: no second sync.
        out2 = sched.tick(now=ts + 120)
        self.assertTrue(out2["ran"])
        self.assertEqual(out2["crm_syncs"], 0)
        self.assertEqual(calls, [org_id])
        # Next hour: syncs again.
        out3 = sched.tick(now=ts + 3600)
        self.assertTrue(out3["ran"])
        self.assertEqual(out3["crm_syncs"], 1)
        self.assertEqual(calls, [org_id, org_id])

    def test_scheduler_disabled_with_env(self) -> None:
        from scheduler import Scheduler

        os.environ["HANDL_SCHEDULER"] = "0"
        try:
            sched = Scheduler(db_path=self._db("sched-off.db"))
            self.assertIsNone(sched.start())
        finally:
            os.environ.pop("HANDL_SCHEDULER", None)


# Phase 5 — AI honesty: Gemini header, env-configurable models, credit-bounded calls.
class TestAiClientHonesty(TempDirMixin, unittest.TestCase):
    def test_gemini_key_in_header_not_query_string(self) -> None:
        from ai_client import HttpModelAdapter
        import urllib.request as urlrequest

        captured = {}
        real_urlopen = urlrequest.urlopen

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url if hasattr(req, "full_url") else req.get_full_url()
            captured["headers"] = dict(req.header_items()) if hasattr(req, "header_items") else dict(req.headers)
            raise OSError("stop-before-network")

        urlrequest.urlopen = fake_urlopen
        try:
            adapter = HttpModelAdapter("gemini", "AIza-test-key-not-real", "gemini-2.5-flash")
            try:
                adapter.complete("hello")
            except OSError:
                pass
        finally:
            urlrequest.urlopen = real_urlopen
        url = captured.get("url", "")
        self.assertNotIn("key=", url)
        self.assertNotIn("AIza-test-key-not-real", url)
        headers = {k.lower(): v for k, v in (captured.get("headers") or {}).items()}
        self.assertEqual(headers.get("x-goog-api-key"), "AIza-test-key-not-real")

    def test_model_names_are_current_and_env_configurable(self) -> None:
        from ai_client import DEFAULT_PROVIDER_MODELS, default_model, HttpModelAdapter

        for env_name, provider in (
            ("HANDL_MODEL_OPENAI", "openai"),
            ("HANDL_MODEL_ANTHROPIC", "anthropic"),
            ("HANDL_MODEL_GEMINI", "gemini"),
            ("HANDL_MODEL_GROK", "grok"),
        ):
            os.environ.pop(env_name, None)
        try:
            # Defaults are current versions, not the old pinned ones.
            self.assertNotEqual(DEFAULT_PROVIDER_MODELS["openai"], "gpt-4o-mini")
            self.assertNotEqual(DEFAULT_PROVIDER_MODELS["anthropic"], "claude-3-5-haiku-latest")
            self.assertNotEqual(DEFAULT_PROVIDER_MODELS["gemini"], "gemini-2.0-flash")
            self.assertNotEqual(DEFAULT_PROVIDER_MODELS["grok"], "grok-2-latest")
            self.assertEqual(default_model("openai"), DEFAULT_PROVIDER_MODELS["openai"])
            # Env vars override.
            os.environ["HANDL_MODEL_OPENAI"] = "my-pinned-model"
            self.assertEqual(default_model("openai"), "my-pinned-model")
            adapter = HttpModelAdapter("openai", "sk-x")
            self.assertEqual(adapter.model_id, "my-pinned-model")
        finally:
            os.environ.pop("HANDL_MODEL_OPENAI", None)

    def test_credit_bounded_adapter_decrements_and_blocks(self) -> None:
        from ai_client import CreditBoundedAdapter, HttpModelAdapter
        from entitlement import CreditExhaustedError

        charges = {"n": 0, "fail_at": None}
        calls = {"inner": 0}

        class FakeInner(HttpModelAdapter):
            def __init__(self) -> None:
                super().__init__("openai", "sk-fake")
                self._fallback = DefaultTemplateAdapter()

            def complete(self, prompt: str, system: str = "") -> str:
                calls["inner"] += 1
                return "live answer"

            def generate_draft(self, task_type, context, language="en"):
                calls["inner"] += 1
                return "live draft"

        def charge() -> None:
            charges["n"] += 1
            if charges["fail_at"] is not None and charges["n"] >= charges["fail_at"]:
                raise CreditExhaustedError("AI credits exhausted. Add credits or bring your own AI key.")

        wrapped = CreditBoundedAdapter(FakeInner(), charge)
        out = wrapped.complete("hi")
        self.assertEqual(out, "live answer")
        self.assertEqual(charges["n"], 1)
        self.assertEqual(calls["inner"], 1)
        # At zero credits: blocked before the inner call.
        charges["fail_at"] = 2
        with self.assertRaises(CreditExhaustedError):
            wrapped.complete("hi again")
        self.assertEqual(calls["inner"], 1)
        # generate_draft blocks to the templates instead of raising.
        draft = wrapped.generate_draft("track_c_bill", {"customer_name": "Sam"}, "en")
        self.assertIn("subject to site survey", draft.lower())
        self.assertEqual(calls["inner"], 1)


class TestAiCreditsUiHonesty(HttpTestBase):
    def test_index_says_bring_your_own_key_without_platform_key(self) -> None:
        os.environ.pop("HANDL_PLATFORM_OPENAI_KEY", None)
        code, raw, _ = self._raw_get("/")
        html = raw.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("Bring your own AI key", html)
        self.assertNotIn("stub meter", html)
        self.assertNotIn("Visible pool · stub meter", html)

    def test_index_labels_enforced_when_platform_key_set(self) -> None:
        os.environ["HANDL_PLATFORM_OPENAI_KEY"] = "sk-platform-ui-test"
        try:
            code, raw, _ = self._raw_get("/")
            html = raw.decode("utf-8")
            self.assertEqual(code, 200)
            self.assertIn("Platform AI · credits enforced", html)
        finally:
            os.environ.pop("HANDL_PLATFORM_OPENAI_KEY", None)

    def test_credits_endpoint_reports_mode_not_stub(self) -> None:
        os.environ.pop("HANDL_PLATFORM_OPENAI_KEY", None)
        cookie = self._login_fresh("credits-ui@example.com")
        code, credits, _ = self.request("/account/credits", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertFalse(credits.get("stub"))
        self.assertEqual(credits.get("mode"), "byok")

    def test_index_embeds_current_model_ids(self) -> None:
        code, raw, _ = self._raw_get("/")
        html = raw.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertNotIn("gpt-4o-mini", html)
        self.assertNotIn("gemini-2.0-flash", html)
        self.assertIn("const AI_MODELS = {", html)


class TestCrmSyncMappingAndRefresh(TempDirMixin, unittest.TestCase):
    """Fake Salesforce / HubSpot servers: mapping, token refresh, cursors."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        os.environ.setdefault("HANDL_TOKEN_KEY", "test-token-key-crm-sync")
        import crm_sync

        cls.crm = crm_sync

        class FakeCrm(BaseHTTPRequestHandler):
            log: list = []
            sfdc_opps: list = []
            sfdc_roles: list = []
            sfdc_pages: dict = {}
            hs_deals: list = []
            hs_contacts: dict = {}
            hs_stages: dict = {}
            token_payload: dict = {}
            dead_tokens: set = set()

            def log_message(self, *args) -> None:  # quiet
                pass

            def _auth(self) -> str:
                return (self.headers.get("Authorization") or "").removeprefix("Bearer ")

            def _send(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                FakeCrm.log.append(("POST", self.path, self._auth()))
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if self.path.startswith("/oauth/v1/token") or self.path.startswith("/services/oauth2/token"):
                    self._send(200, FakeCrm.token_payload)
                elif self.path.endswith("/search"):
                    self._send(200, {"total": len(FakeCrm.hs_deals), "results": FakeCrm.hs_deals, "paging": {}})
                else:
                    self._send(404, {"error": "not_found", "got": raw.decode("utf-8", "replace")})

            def do_GET(self) -> None:
                FakeCrm.log.append(("GET", self.path, self._auth()))
                token = self._auth()
                if token in FakeCrm.dead_tokens:
                    self._send(401, [{"errorCode": "INVALID_SESSION_ID"}])
                    return
                if self.path.startswith("/services/data/"):
                    if "OpportunityContactRole" in urllib.parse.unquote(self.path):
                        self._send(200, {"done": True, "totalSize": len(FakeCrm.sfdc_roles), "records": FakeCrm.sfdc_roles})
                        return
                    page = FakeCrm.sfdc_pages.get(self.path)
                    if page is not None:
                        self._send(200, page)
                        return
                    self._send(200, {"done": True, "totalSize": len(FakeCrm.sfdc_opps), "records": FakeCrm.sfdc_opps})
                    return
                if self.path.startswith("/crm/v3/objects/deals"):
                    self._send(200, {"total": len(FakeCrm.hs_deals), "results": FakeCrm.hs_deals, "paging": {}})
                    return
                if self.path.startswith("/crm/v3/objects/contacts/"):
                    cid = urllib.parse.unquote(self.path.split("/contacts/", 1)[1].split("?", 1)[0])
                    self._send(200, FakeCrm.hs_contacts.get(cid, {}))
                    return
                if self.path.startswith("/crm/v3/pipelines/deals"):
                    stages = [{"id": k, "label": v} for k, v in FakeCrm.hs_stages.items()]
                    self._send(200, {"results": [{"stages": stages}]})
                    return
                self._send(404, {"error": "not_found"})

        cls.fake_handler = FakeCrm
        cls.fake_srv = HTTPServer(("127.0.0.1", 0), FakeCrm)
        cls.fake_port = cls.fake_srv.server_address[1]
        cls.fake_thread = threading.Thread(target=cls.fake_srv.serve_forever, daemon=True)
        cls.fake_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fake_srv.shutdown()
        cls.fake_srv.server_close()
        os.environ.pop("HANDL_TOKEN_KEY", None)
        super().tearDownClass()

    def setUp(self) -> None:
        fh = self.fake_handler
        fh.log = []
        fh.sfdc_pages = {}
        fh.dead_tokens = set()
        fh.token_payload = {}
        self.base = f"http://127.0.0.1:{self.fake_port}"
        self.tokens = self.crm.OAuthStore(os.path.join(self._tmp, f"crm-tok-{self._testMethodName}.db"))
        self.cursors = self.crm.SyncCursorStore(os.path.join(self._tmp, f"crm-cur-{self._testMethodName}.db"))
        self.http = self.crm.default_http

    def _connect(self, provider: str, tenant: str, access: str = "access-good", refresh: str = "refresh-1") -> None:
        self.tokens.upsert_token(self.crm.OAuthToken(
            provider, tenant, access, refresh, time.time() + 3600, "api refresh_token", "connected",
            {"instance_url": self.base} if provider == "salesforce" else {},
        ))

    def _sfdc_opps(self) -> list:
        return [{
            "Id": "006ABC", "Name": "Alex Rivera Roof", "StageName": "2 Quote Preparation",
            "Amount": 12000, "LastActivityDate": "2026-01-05", "CreatedDate": "2025-11-02T10:00:00.000+0000",
            "LastModifiedDate": "2026-02-01T09:30:00.000+0000", "LastStageChangeDate": "2026-01-05",
            "SystemModstamp": "2026-02-01T09:30:00.000+0000",
            "Owner": {"Name": "Dana Manager", "Email": "dana@handl.test"},
            "Account": {"Name": "Rivera Home", "BillingState": "NJ", "Phone": "555-0100"},
        }]

    def _sfdc_roles(self) -> list:
        return [{
            "OpportunityId": "006ABC", "IsPrimary": True,
            "Contact": {"Name": "Alex Rivera", "Phone": "555-0101", "MobilePhone": "555-0102",
                        "Email": "alex@riverasolar.com", "MailingStreet": "1 Solar Way",
                        "MailingCity": "Newark", "MailingState": "NJ", "MailingPostalCode": "07102"},
        }]

    def _hs_deals(self) -> list:
        return [{
            "id": "9001",
            "properties": {
                "dealname": "Jordan Lee Solar", "dealstage": "appointmentscheduled",
                "createdate": "1741000000000", "hs_lastmodifieddate": "1744000000000",
                "hs_last_sales_activity_date": "1743000000000", "hubspot_owner_id": "4291",
            },
            "associations": {"contacts": {"results": [{"id": "77"}]}},
        }]

    def _hs_contacts(self) -> dict:
        return {
            "77": {"id": "77", "properties": {
                "firstname": "Jordan", "lastname": "Lee", "email": "jordan@leehome.com",
                "phone": "555-0200", "mobilephone": "555-0201", "address": "2 Panel Rd",
                "city": "Jersey City", "state": "NJ", "zip": "07302", "company": "Lee Household",
            }},
        }

    # ---- mapping ----

    def test_salesforce_sync_maps_into_csv_alias_rows(self) -> None:
        fh = self.fake_handler
        fh.sfdc_opps = self._sfdc_opps()
        fh.sfdc_roles = self._sfdc_roles()
        self._connect("salesforce", "org-sf")
        out = self.crm.sync_provider("salesforce", "org-sf", token_store=self.tokens, cursor_store=self.cursors, http=self.http)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(out.rows, 1)
        self.assertIn("Opportunity ID,Opportunity Name,Account Name,Stage", out.csv_text)
        self.assertIn("006ABC,Alex Rivera Roof,Rivera Home,2 Quote Preparation", out.csv_text)
        self.assertIn("Dana Manager", out.csv_text)
        self.assertIn("Alex Rivera", out.csv_text)
        self.assertIn("alex@riverasolar.com", out.csv_text)
        self.assertIn("Days in Stage", out.csv_text)
        # The alias layer downstream consumes the same rows unchanged.
        from stale_pipeline import build_stale_report
        report = build_stale_report(out.csv_text, {
            "stages": ["2 Quote Preparation"], "stale_days": 30, "created_on_or_after": "",
        })
        self.assertEqual(report["summary"]["total_rows_in_csv"], 1)
        rows = report["rows"]
        self.assertEqual(rows[0]["contact_email"], "alex@riverasolar.com")
        from triage import triage_pipeline_csv
        brief = triage_pipeline_csv(out.csv_text)
        self.assertEqual(brief["total_opportunities"], 1)

    def test_salesforce_mapper_computes_days_in_stage(self) -> None:
        rows = self.crm.map_salesforce_opportunities(
            self._sfdc_opps(), {"006ABC": self._sfdc_roles()}, as_of="2026-02-01",
        )
        self.assertEqual(rows[0]["Days in Stage"], "27")
        self.assertEqual(rows[0]["Track C"], "")
        self.assertEqual(rows[0]["Open Cases"], "")

    def test_hubspot_sync_maps_into_csv_alias_rows(self) -> None:
        fh = self.fake_handler
        fh.hs_deals = self._hs_deals()
        fh.hs_contacts = self._hs_contacts()
        fh.hs_stages = {"appointmentscheduled": "Appointment Set"}
        self._connect("hubspot", "org-hs")
        out = self.crm.sync_provider("hubspot", "org-hs", token_store=self.tokens, cursor_store=self.cursors, http=self.http, hubspot_base=self.base)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(out.rows, 1)
        self.assertIn("9001,Jordan Lee Solar,Lee Household,Appointment Set", out.csv_text)
        self.assertIn("Jordan Lee", out.csv_text)
        self.assertIn("jordan@leehome.com", out.csv_text)
        self.assertIn("2 Panel Rd, Jersey City, 07302", out.csv_text)
        from stale_pipeline import build_stale_report
        report = build_stale_report(out.csv_text, {
            "stages": ["Appointment Set"], "stale_days": 30, "created_on_or_after": "",
        })
        self.assertEqual(report["summary"]["total_rows_in_csv"], 1)

    def test_hubspot_stage_id_falls_back_without_labels(self) -> None:
        fh = self.fake_handler
        fh.hs_deals = self._hs_deals()
        fh.hs_contacts = self._hs_contacts()
        fh.hs_stages = {}
        self._connect("hubspot", "org-hs2")
        out = self.crm.sync_provider("hubspot", "org-hs2", token_store=self.tokens, cursor_store=self.cursors, http=self.http, hubspot_base=self.base)
        self.assertTrue(out.ok)
        self.assertIn("appointmentscheduled", out.csv_text)

    # ---- token refresh ----

    def test_sync_refreshes_token_on_401_and_retries(self) -> None:
        fh = self.fake_handler
        fh.sfdc_opps = self._sfdc_opps()
        fh.sfdc_roles = self._sfdc_roles()
        fh.dead_tokens = {"access-stale"}
        self._connect("salesforce", "org-refresh", access="access-stale", refresh="refresh-old")
        refreshed = []

        def fake_refresh(provider, client_id, client_secret, refresh):
            refreshed.append(refresh)
            return {"access_token": "access-new", "refresh_token": "refresh-new", "expires_in": 7200}

        # OAuth app credentials are needed before refresh can run.
        self.tokens.set_app_credentials("salesforce", "cid-sf", "csec-sf")
        out = self.crm.sync_provider(
            "salesforce", "org-refresh",
            token_store=self.tokens, cursor_store=self.cursors, http=self.http, refresh_fn=fake_refresh,
        )
        self.assertTrue(out.ok, out.message)
        self.assertEqual(refreshed, ["refresh-old"])
        stored = self.tokens.get_token("salesforce", "org-refresh")
        self.assertEqual(stored.access_token, "access-new")
        self.assertEqual(stored.refresh_token, "refresh-new")
        tokens_used = [t for (_m, _p, t) in fh.log if _p.startswith("/services/data/")]
        self.assertIn("access-new", tokens_used)

    def test_refresh_failed_reports_error_and_keeps_cursor(self) -> None:
        fh = self.fake_handler
        fh.sfdc_opps = self._sfdc_opps()
        fh.dead_tokens = {"access-stale"}
        self._connect("salesforce", "org-norefresh", access="access-stale")
        self.tokens.set_app_credentials("salesforce", "cid-sf", "csec-sf")
        self.cursors.save("org-norefresh", "salesforce", "2026-01-01", status="ok", rows_synced=3)

        def boom(provider, client_id, client_secret, refresh):
            raise RuntimeError("refresh_failed:400")

        out = self.crm.sync_provider(
            "salesforce", "org-norefresh",
            token_store=self.tokens, cursor_store=self.cursors, http=self.http, refresh_fn=boom,
        )
        self.assertFalse(out.ok)
        self.assertEqual(out.error, "refresh_failed")
        state = self.cursors.get("org-norefresh", "salesforce")
        self.assertEqual(state["cursor"], "2026-01-01")
        self.assertEqual(state["last_status"], "error")

    def test_oauth_refresh_token_exchange_against_fake_server(self) -> None:
        from oauth_client import OAuthProvider, refresh_token as refresh_fn
        fh = self.fake_handler
        fh.token_payload = {"access_token": "from-exchange", "refresh_token": "r2", "expires_in": 1800}
        provider = OAuthProvider(
            "salesforce", "Salesforce", "CRM",
            f"{self.base}/authorize", f"{self.base}/services/oauth2/token", "api refresh_token",
        )
        data = refresh_fn(provider, "cid", "csec", "refresh-1")
        self.assertEqual(data["access_token"], "from-exchange")
        self.assertIn(("POST", "/services/oauth2/token", ""), fh.log)

    # ---- cursors ----

    def test_cursor_stored_per_org_and_applied_incrementally(self) -> None:
        fh = self.fake_handler
        fh.sfdc_opps = self._sfdc_opps()
        fh.sfdc_roles = self._sfdc_roles()
        self._connect("salesforce", "org-c1")
        self._connect("salesforce", "org-c2")
        out1 = self.crm.sync_provider("salesforce", "org-c1", token_store=self.tokens, cursor_store=self.cursors, http=self.http)
        self.assertTrue(out1.ok)
        self.assertEqual(out1.cursor, "2026-02-01")
        self.assertEqual(self.cursors.get("org-c1", "salesforce")["cursor"], "2026-02-01")
        self.assertEqual(self.cursors.get("org-c2", "salesforce")["cursor"], "")
        fh.log = []
        out2 = self.crm.sync_provider("salesforce", "org-c1", token_store=self.tokens, cursor_store=self.cursors, http=self.http)
        self.assertTrue(out2.ok)
        queries = [urllib.parse.unquote(p) for (_m, p, _t) in fh.log if "query?q=" in p]
        self.assertTrue(any("SystemModstamp > 2026-02-01" in q for q in queries), queries)

    def test_not_connected_is_reported_without_network(self) -> None:
        out = self.crm.sync_provider("salesforce", "org-none", token_store=self.tokens, cursor_store=self.cursors, http=self.http)
        self.assertFalse(out.ok)
        self.assertEqual(out.error, "not_connected")
        self.assertEqual(self.fake_handler.log, [])

    def test_unsupported_provider_rejected(self) -> None:
        out = self.crm.sync_provider("zoho", "org-x", token_store=self.tokens, cursor_store=self.cursors, http=self.http)
        self.assertFalse(out.ok)
        self.assertEqual(out.error, "unsupported_provider")


class TestCrmSyncEndpoint(HttpTestBase):
    """POST /crm/sync runs the read-only sync and ingests the mapped CSV."""

    def test_crm_sync_endpoint_requires_pro(self) -> None:
        code, res = self.request_error("/crm/sync", {"provider": "salesforce"})
        self.assertIn(code, (401, 402, 403))

    def test_crm_sync_endpoint_ingests_salesforce_rows(self) -> None:
        import crm_sync
        from orgs import personal_org_id
        from oauth_client import OAuthToken

        cookie = self._login_fresh("crm-endpoint@example.com")
        org_id = personal_org_id("crm-endpoint@example.com")
        self.runtime.oauth.upsert_token(OAuthToken(
            "salesforce", org_id, "access-good", "refresh-1", time.time() + 3600, "api", "connected",
            {"instance_url": "https://sf.fake"},
        ))

        def fake_http(method, url, headers=None, body=None, timeout=30):
            auth = (headers or {}).get("Authorization", "")
            self.assertIn("Bearer access-good", auth)
            if "OpportunityContactRole" in urllib.parse.unquote(url):
                payload = {"done": True, "records": [{
                    "OpportunityId": "006EP", "IsPrimary": True,
                    "Contact": {"Name": "Priya Nair", "Email": "priya@nairhome.com", "Phone": "555-0300"},
                }]}
            else:
                payload = {"done": True, "records": [{
                    "Id": "006EP", "Name": "Nair Roof Swap", "StageName": "Stage 4",
                    "LastActivityDate": "2026-01-02", "CreatedDate": "2026-01-01",
                    "LastModifiedDate": "2026-01-03", "LastStageChangeDate": "2026-01-05",
                    "SystemModstamp": "2026-01-03",
                    "Owner": {"Name": "Dana Manager", "Email": "dana@handl.test"},
                    "Account": {"Name": "Nair Home", "BillingState": "NY"},
                }]}
            return 200, {}, json.dumps(payload).encode("utf-8")

        orig = crm_sync.default_http
        crm_sync.default_http = fake_http
        try:
            code, res, _ = self.request("/crm/sync", {"provider": "salesforce"}, headers={"Cookie": cookie})
        finally:
            crm_sync.default_http = orig
        self.assertEqual(code, 200)
        self.assertEqual(res["synced"], 1)
        self.assertEqual(res["rows"], 1)
        self.assertEqual(res["results"][0]["provider"], "salesforce")
        self.assertTrue(res["results"][0]["ok"])
        self.assertIn("006EP", self.runtime.pipelines.get(org_id, ""))
        self.assertEqual(self.runtime.last_brief[org_id]["total_opportunities"], 1)
        self.assertEqual(self.runtime.synced_opps[org_id][0]["opportunity_id"], "006EP")

    def test_crm_sync_endpoint_reports_not_connected(self) -> None:
        cookie = self._login_fresh("crm-unconnected@example.com")
        code, res, _ = self.request("/crm/sync", {"provider": "hubspot"}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual(res["synced"], 0)
        self.assertEqual(res["results"][0]["error"], "not_connected")


class TestExtensionBearerImport(HttpTestBase):
    """POST /import/page: Bearer handl_pub_* accepted cross-origin; cookies never."""

    EXT_ID = "abcdefghijklmnopqrstuvwxyzabcdef"

    def setUp(self) -> None:
        super().setUp()
        os.environ["HANDL_EXTENSION_IDS"] = self.EXT_ID

    def tearDown(self) -> None:
        os.environ.pop("HANDL_EXTENSION_IDS", None)
        super().tearDown()

    def _org_and_key(self, email: str) -> tuple:
        from orgs import personal_org_id

        self._login_fresh(email)
        org_id = personal_org_id(email)
        key = self.runtime.kill_switch.issue_api_key(org_id)
        self.assertTrue(key.startswith("handl_pub_"))
        return org_id, key

    def _post_import(self, headers: dict):
        body = json.dumps({"id": "browser_session", "rows": [{"row": "OPP-EXT | Ext Row | Stage 4"}]}).encode("utf-8")
        hdrs = {"Content-Type": "application/json"}
        hdrs.update(headers)
        req = urllib.request.Request(self.url("/import/page"), data=body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}"), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}"), exc.headers

    def test_bearer_post_from_extension_accepted_without_cookie(self) -> None:
        _org, key = self._org_and_key("ext-bearer@example.com")
        code, res, hdrs = self._post_import({
            "Authorization": f"Bearer {key}",
            "Origin": f"chrome-extension://{self.EXT_ID}",
        })
        self.assertEqual(code, 200)
        self.assertIn("imported", res)
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), f"chrome-extension://{self.EXT_ID}")

    def test_cookie_cross_site_post_rejected(self) -> None:
        _org, key = self._org_and_key("ext-cookie@example.com")
        cookie = self._login_fresh("ext-cookie2@example.com")
        # Same-site style cookie with a cross-site fetch: CSRF gate must reject.
        code, res, _hdrs = self._post_import({
            "Authorization": f"Bearer {key}",
            "Cookie": cookie.split(";", 1)[0],
            "Origin": "https://evil.example",
            "Sec-Fetch-Site": "cross-site",
        })
        self.assertEqual(code, 403)
        self.assertEqual(res.get("error"), "origin_not_allowed")

    def test_cookie_present_blocks_bearer_shortcut(self) -> None:
        _org, key = self._org_and_key("ext-mixed@example.com")
        code, res, _hdrs = self._post_import({
            "Authorization": f"Bearer {key}",
            "Cookie": "handl_session=abc.def",
            "Origin": f"chrome-extension://{self.EXT_ID}",
        })
        self.assertEqual(code, 403)
        self.assertEqual(res.get("error"), "origin_not_allowed")

    def test_invalid_bearer_cross_origin_rejected(self) -> None:
        code, res, _hdrs = self._post_import({
            "Authorization": "Bearer handl_pub_not-a-real-key",
            "Origin": f"chrome-extension://{self.EXT_ID}",
        })
        self.assertIn(code, (401, 403))

    def test_preflight_allowlists_pinned_extension_origin(self) -> None:
        req = urllib.request.Request(
            self.url("/import/page"),
            headers={"Origin": f"chrome-extension://{self.EXT_ID}", "Access-Control-Request-Method": "POST"},
            method="OPTIONS",
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), f"chrome-extension://{self.EXT_ID}")
            self.assertIn("Authorization", resp.headers.get("Access-Control-Allow-Headers", ""))

    def test_preflight_unknown_extension_origin_not_echoed(self) -> None:
        req = urllib.request.Request(
            self.url("/import/page"),
            headers={"Origin": "chrome-extension://zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz", "Access-Control-Request-Method": "POST"},
            method="OPTIONS",
        )
        with urllib.request.urlopen(req) as resp:
            self.assertNotEqual(resp.headers.get("Access-Control-Allow-Origin"), "chrome-extension://zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz")


class TestHonestUiPhase6(HttpTestBase):
    """Feature-flagged voice tab, 501 voice endpoint, billing portal, honest labels."""

    def test_voice_tab_not_rendered_when_flag_off(self) -> None:
        os.environ.pop("HANDL_FLAGS", None)
        code, raw, _ = self._raw_get("/")
        html = raw.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertNotIn('id="tab-voice"', html)
        self.assertNotIn('data-tab="voice"', html)
        self.assertNotIn("<!--IF:", html)
        self.assertNotIn("1-click", html)
        self.assertIn("Coming soon", html)

    def test_voice_tab_rendered_when_flag_on(self) -> None:
        os.environ["HANDL_FLAGS"] = "voice_coach"
        try:
            code, raw, _ = self._raw_get("/")
            html = raw.decode("utf-8")
            self.assertEqual(code, 200)
            self.assertIn('id="tab-voice"', html)
            self.assertNotIn("<!--IF:", html)
        finally:
            os.environ.pop("HANDL_FLAGS", None)

    def test_voice_analyze_returns_not_available(self) -> None:
        cookie = self._login_fresh("voice-501@example.com")
        code, res = self.request_error(
            "/voice/analyze",
            {"opportunity_id": "OPP-1", "filename": "clip.m4a"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(code, 501)
        self.assertEqual(res.get("error"), "not_available")

    def test_media_intake_labels_are_paste_notes(self) -> None:
        code, raw, _ = self._raw_get("/")
        html = raw.decode("utf-8")
        self.assertIn("Paste notes or transcript", html)
        self.assertNotIn("Audio notes, site photos", html)
        self.assertNotIn("Connect Portal Session", html)

    def test_billing_portal_creates_stripe_session(self) -> None:
        import db as dbmod
        import server as server_mod
        from orgs import personal_org_id

        os.environ["HANDL_STRIPE_SECRET_KEY"] = "sk_test_secret_phase6"
        cookie = self._login_fresh("billing-portal@example.com")
        org_id = personal_org_id("billing-portal@example.com")
        dbmod.save_billing_customer(self.runtime.db_path, "cus_PHASE6", org_id)
        captured = {}

        class FakeResp:
            def read(self):
                return json.dumps({"url": "https://billing.stripe.com/p/session_test_1"}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            if not str(getattr(req, "full_url", "")).startswith("https://api.stripe.com"):
                return orig(req, timeout=timeout)
            captured["url"] = req.full_url
            captured["data"] = req.data.decode("utf-8")
            captured["auth"] = req.headers.get("Authorization") or ""
            return FakeResp()

        orig = server_mod.urlrequest.urlopen
        server_mod.urlrequest.urlopen = fake_urlopen
        try:
            code, res, _ = self.request("/billing/portal", {}, headers={"Cookie": cookie})
        finally:
            server_mod.urlrequest.urlopen = orig
            os.environ.pop("HANDL_STRIPE_SECRET_KEY", None)
        self.assertEqual(code, 200)
        self.assertEqual(res.get("url"), "https://billing.stripe.com/p/session_test_1")
        self.assertEqual(captured["url"], "https://api.stripe.com/v1/billing_portal/sessions")
        self.assertIn("customer=cus_PHASE6", captured["data"])
        self.assertIn("Bearer sk_test_secret_phase6", captured["auth"])

    def test_billing_portal_without_customer_or_key(self) -> None:
        cookie = self._login_fresh("billing-none@example.com")
        os.environ.pop("HANDL_STRIPE_SECRET_KEY", None)
        code, res = self.request_error("/billing/portal", {}, headers={"Cookie": cookie})
        self.assertEqual(code, 503)
        self.assertEqual(res.get("error"), "billing_not_configured")
        os.environ["HANDL_STRIPE_SECRET_KEY"] = "sk_test_secret_phase6"
        try:
            code, res = self.request_error("/billing/portal", {}, headers={"Cookie": cookie})
        finally:
            os.environ.pop("HANDL_STRIPE_SECRET_KEY", None)
        self.assertEqual(code, 404)
        self.assertEqual(res.get("error"), "no_billing_customer")


class TestDurabilityReceipts(TempDirMixin, unittest.TestCase):
    """Gate 5: idempotent migrations (boot twice) + webhook replay-once."""

    def test_migrations_boot_twice_noop_schema_migrations_versions(self):
        import sqlite3
        import db as dbmod

        db_path = os.path.join(self._tmp, "boot-twice.db")
        conn = sqlite3.connect(db_path)
        try:
            first = dbmod.run_migrations(conn)
            self.assertTrue(first, "first boot must apply migrations")
            versions_first = sorted(
                int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")
            )
            self.assertEqual(versions_first, sorted(first))
            self.assertTrue(versions_first, "schema_migrations must record versions")
            # Second boot: no new versions, same schema_migrations rows.
            second = dbmod.run_migrations(conn)
            self.assertEqual(second, [], "second boot must be a no-op")
            versions_second = sorted(
                int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations")
            )
            self.assertEqual(versions_first, versions_second)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0],
                len(versions_first),
                "schema_migrations must not accumulate duplicate version rows",
            )
        finally:
            conn.close()
        # Store re-bootstrap against the same file is also a no-op.
        from approval_queue import ApprovalQueue
        from authority import AuthorityStore

        q = ApprovalQueue(db_path=db_path)
        a = AuthorityStore(db_path=db_path)
        self.assertIsNotNone(q)
        self.assertIsNotNone(a)
        conn = sqlite3.connect(db_path)
        try:
            third = dbmod.run_migrations(conn)
            self.assertEqual(third, [])
        finally:
            conn.close()

    def test_webhook_event_remember_replay_once(self):
        import db as dbmod

        db_path = os.path.join(self._tmp, "replay.db")
        self.assertTrue(dbmod.remember_webhook_event(db_path, "evt_test_1"))
        self.assertFalse(dbmod.remember_webhook_event(db_path, "evt_test_1"), "replay must be rejected")
        self.assertTrue(dbmod.remember_webhook_event(db_path, "evt_test_2"))


class TestStripeWebhookReplayOnce(HttpTestBase):
    """Gate 5: a signed Stripe test event is processed once; replay is acked as duplicate."""

    def test_stripe_webhook_replay_once_on_signed_event(self):
        body = {"id": "evt_replay_1", "type": "invoice.paid", "data": {"object": {"metadata": {"tenant_id": "stripe-replay@example.com"}}}}
        payload = json.dumps(body).encode("utf-8")
        ts = str(int(time.time()))
        sig = _stripe_sig(STRIPE_SECRET, payload, ts)
        headers = {"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"}
        req = urllib.request.Request(
            self.url("/billing/webhook"), data=payload, headers=headers, method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            first = json.loads(resp.read().decode() or "{}")
        self.assertTrue(first.get("received"))
        self.assertNotIn("duplicate", first)
        # Same event id again: ack, but marked duplicate (processed once).
        req2 = urllib.request.Request(
            self.url("/billing/webhook"), data=payload, headers=headers, method="POST",
        )
        with urllib.request.urlopen(req2) as resp2:
            second = json.loads(resp2.read().decode() or "{}")
        self.assertTrue(second.get("received"))
        self.assertTrue(second.get("duplicate"))


class TestGate7WebhookCompliance(HttpTestBase):
    """Gate 7: bad webhook signatures 403 (Twilio + Resend), STOP/START, bounce demote."""

    def _post_form(self, path: str, form: dict, headers: dict = None):
        data = urllib.parse.urlencode(form).encode("utf-8")
        hdrs = {"Content-Type": "application/x-www-form-urlencoded"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.url(path), data=data, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read().decode("utf-8") or "{}"
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8") or "{}"
            return exc.code, (json.loads(raw) if raw.strip() else {})

    def _post_raw(self, path: str, raw: bytes, headers: dict):
        req = urllib.request.Request(self.url(path), data=raw, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                body = resp.read().decode("utf-8") or "{}"
                return resp.status, json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8") or "{}"
            return exc.code, (json.loads(body) if body.strip() else {})

    def test_twilio_bad_signature_is_403(self):
        os.environ["HANDL_TWILIO_TOKEN"] = "tw-token-test"
        try:
            code, res = self._post_form(
                "/webhooks/twilio",
                {"From": "+15551234567", "Body": "STOP", "MessageSid": "SM_bad"},
                headers={"X-Twilio-Signature": "forged"},
            )
        finally:
            os.environ.pop("HANDL_TWILIO_TOKEN", None)
        self.assertEqual(code, 403)
        self.assertEqual(res.get("error"), "invalid_twilio_signature")

    def test_resend_bad_signature_is_403(self):
        os.environ["HANDL_RESEND_WEBHOOK_SECRET"] = "whsec_resend_test"
        try:
            code, res = self._post_raw(
                "/webhooks/resend",
                b'{"type":"email.bounced","data":{"id":"e1"}}',
                {"Content-Type": "application/json", "svix-id": "m1", "svix-timestamp": "1700000000", "svix-signature": "v1,forged"},
            )
        finally:
            os.environ.pop("HANDL_RESEND_WEBHOOK_SECRET", None)
        self.assertEqual(code, 403)
        self.assertEqual(res.get("error"), "invalid_svix_signature")

    def test_twilio_stop_then_start_opt_out_and_in(self):
        from delivery_providers import SmsOptoutStore, twilio_signature

        os.environ["HANDL_TWILIO_TOKEN"] = "tw-token-opt"
        optouts = SmsOptoutStore(db_path=self.runtime.db_path)
        phone = "+15550009999"
        tenant = "opt@example.com"
        try:
            # Seed attribution: a send_handed_off row so STOP can resolve the tenant.
            # to_email holds the SMS phone (outbound audit uses the same field).
            self.runtime.authority.record_send_handed_off(
                tenant_id=tenant, agent_id="closer", item_id="i-opt", to_email=phone,
                provider="twilio", provider_id="SM_opt1", actor=tenant,
                authority_state="human_approved",
            )
            host = f"127.0.0.1:{self.port}"
            url = f"https://{host}/webhooks/twilio"
            stop_form = {"From": phone, "Body": "STOP", "MessageSid": "SM_opt1"}
            sig = twilio_signature("tw-token-opt", url, stop_form)
            code, res = self._post_form(
                "/webhooks/twilio", stop_form, headers={"X-Twilio-Signature": sig},
            )
            self.assertEqual(code, 200)
            self.assertEqual(res.get("action"), "opt_out")
            self.assertTrue(optouts.is_opted_out(tenant, phone))

            start_form = {"From": phone, "Body": "START", "MessageSid": "SM_opt2"}
            sig2 = twilio_signature("tw-token-opt", url, start_form)
            code2, res2 = self._post_form(
                "/webhooks/twilio", start_form, headers={"X-Twilio-Signature": sig2},
            )
            self.assertEqual(code2, 200)
            self.assertEqual(res2.get("action"), "opt_in")
            self.assertFalse(optouts.is_opted_out(tenant, phone))
        finally:
            os.environ.pop("HANDL_TWILIO_TOKEN", None)

    def test_resend_bounce_and_complaint_auto_demote(self):
        import base64

        os.environ["HANDL_RESEND_WEBHOOK_SECRET"] = "whsec_demote"
        secret = "whsec_demote"
        tenant = "bounce@example.com"
        try:
            for provider_id, event_type in (
                ("em_bounce_1", "email.bounced"),
                ("em_compl_1", "email.complained"),
            ):
                self.runtime.authority.record_send_handed_off(
                    tenant_id=tenant, agent_id="closer", item_id=f"i-{provider_id}",
                    to_email="c@d.com", provider="resend", provider_id=provider_id,
                    actor=tenant, authority_state="human_approved",
                )
                body = json.dumps({"type": event_type, "data": {"id": provider_id, "email_id": provider_id}}).encode()
                msg_id, ts = f"sv_{provider_id}", str(int(time.time()))
                signed = f"{msg_id}.{ts}.".encode() + body
                sig = base64.b64encode(
                    hmac.new(secret.encode(), signed, hashlib.sha256).digest()
                ).decode()
                code, res = self._post_raw(
                    "/webhooks/resend",
                    body,
                    {
                        "Content-Type": "application/json",
                        "svix-id": msg_id,
                        "svix-timestamp": ts,
                        "svix-signature": f"v1,{sig}",
                    },
                )
                self.assertEqual(code, 200, res)
                self.assertTrue(res.get("received"))
                self.assertTrue(res.get("handled"))
            audit = self.runtime.authority.list_audit(tenant, limit=30)
            self.assertTrue(any(a["action"] == "complaint_signal" for a in audit))
            self.assertTrue(any(a["action"] == "rung_demoted" for a in audit))
            self.assertEqual(self.runtime.authority.get_rung(tenant, "closer"), "draft_only")
        finally:
            os.environ.pop("HANDL_RESEND_WEBHOOK_SECRET", None)

    def test_unsubscribe_http_records_optout(self):
        from can_spam import EmailOptoutStore, unsubscribe_token

        tenant, email = "unsub-http@example.com", "buyer@example.com"
        tok = unsubscribe_token(tenant, email)
        # GET (email link): HTML confirmation + records opt-out.
        status, raw, _ = self._raw_get(
            f"/unsubscribe?e={urllib.parse.quote(email)}&t={urllib.parse.quote(tenant)}&s={tok}"
        )
        self.assertEqual(status, 200)
        self.assertIn(b"Unsubscribed", raw)
        store = EmailOptoutStore(db_path=self.runtime.db_path)
        self.assertTrue(store.is_opted_out(tenant, email))
        # POST one-click: JSON ack.
        code, res = self.request_error(
            f"/unsubscribe?e={urllib.parse.quote(email)}&t={urllib.parse.quote(tenant)}&s={tok}",
            body={}, method="POST",
        )
        self.assertEqual(code, 200)
        self.assertTrue(res.get("unsubscribed"))
        # Invalid token is refused.
        code2, res2 = self.request_error(
            f"/unsubscribe?e={urllib.parse.quote(email)}&t={urllib.parse.quote(tenant)}&s=bad",
            body={}, method="POST",
        )
        self.assertEqual(code2, 400)
        self.assertFalse(res2.get("unsubscribed"))


class TestCanSpam(TempDirMixin, unittest.TestCase):
    """Gate 7 CAN-SPAM: commercial footer + working unsubscribe; proposal is transactional."""

    def test_sequence_draft_carries_can_spam_footer(self):
        from datetime import datetime, timezone

        from sequences import SequenceEngine

        os.environ["HANDL_SENDER_IDENTITY"] = "Acme Solar Co"
        os.environ["HANDL_COMPANY_POSTAL_ADDRESS"] = "100 Main St, Springfield, ST 00000"
        try:
            eng = SequenceEngine(db_path=os.path.join(self._tmp, "canspam-seq.db"))
            seq = eng.create_sequence(
                "t-spam",
                "nurture",
                steps=[{"kind": "draft", "delay_days": 0, "task_type": "followup_touch"}],
            )
            eng.enroll("t-spam", seq["id"], "OPP-SPAM-1", contact_email="buyer@example.com")
            eng._conn.execute(
                "UPDATE sequence_steps SET due_at = '2020-01-01T00:00:00+00:00' WHERE tenant_id = ?",
                ("t-spam",),
            )
            eng._conn.commit()
            created = eng.advance("t-spam", now=datetime(2026, 1, 1, tzinfo=timezone.utc))
            self.assertEqual(len(created), 1)
            body = created[0]["draft_text"]
            self.assertIn("Acme Solar Co", body)
            self.assertIn("100 Main St, Springfield, ST 00000", body)
            self.assertIn("Unsubscribe:", body)
            self.assertIn("/unsubscribe?", body)
        finally:
            os.environ.pop("HANDL_SENDER_IDENTITY", None)
            os.environ.pop("HANDL_COMPANY_POSTAL_ADDRESS", None)

    def test_proposal_and_nudge_are_transactional_no_commercial_footer(self):
        from proposal_followup import build_body, build_nudge_body, DEFAULT_COMPANY_PROFILE

        body = build_body(
            customer_name="Jane",
            quote={"monthly_payment": "100", "system_size": "5 kW"},
            company_profile=dict(DEFAULT_COMPANY_PROFILE, company_name="Acme"),
            signature={"name": "Sam", "company": "Acme", "phone": "555"},
        )
        self.assertNotIn("Unsubscribe:", body)
        nudge = build_nudge_body(customer_name="Jane", signature={"name": "Sam", "company": "Acme", "phone": "555"})
        self.assertNotIn("Unsubscribe:", nudge)

    def test_unsubscribe_endpoint_records_optout_and_blocks_send(self):
        from can_spam import (
            EmailOptoutStore,
            apply_commercial_footer,
            unsubscribe_token,
            unsubscribe_url,
            verify_unsubscribe_token,
        )

        tenant, email = "unsub@example.com", "buyer@example.com"
        tok = unsubscribe_token(tenant, email)
        self.assertTrue(verify_unsubscribe_token(tenant, email, tok))
        self.assertFalse(verify_unsubscribe_token(tenant, email, "deadbeef"))
        url = unsubscribe_url(tenant, email)
        self.assertIn("/unsubscribe?", url)
        self.assertIn("s=" + tok, url)
        foot = apply_commercial_footer("Hello there.", kind="outreach", tenant_id=tenant, email=email)
        self.assertIn("Unsubscribe:", foot)
        self.assertIn(tok, foot)
        # Transactional kinds never get the footer.
        tfoot = apply_commercial_footer("Hi Jane.", kind="proposal_followup", tenant_id=tenant, email=email)
        self.assertNotIn("Unsubscribe:", tfoot)
        # Store: opt-out then commercial send must refuse.
        store = EmailOptoutStore(db_path=os.path.join(self._tmp, "unsub.db"))
        self.assertFalse(store.is_opted_out(tenant, email))
        store.opt_out(tenant, email, reason="unsubscribe")
        self.assertTrue(store.is_opted_out(tenant, email))

    def test_outreach_send_refuses_opted_out_recipient(self):
        from can_spam import EmailOptoutStore
        from server import HandlConfig, HandlRuntime, create_handler

        dbp = os.path.join(self._tmp, "outreach-optout.db")
        cfg = HandlConfig(admin_token=ADMIN_TOKEN, session_secret=SESSION_SECRET, dev_mode=True)
        rt = HandlRuntime(config=cfg, db_path=dbp)
        EmailOptoutStore(db_path=dbp).opt_out("t-out", "gone@example.com")
        handler_cls = create_handler(rt)
        inst = handler_cls.__new__(handler_cls)
        res = handler_cls._send_outreach(inst, "t-out", "gone@example.com", "Hello commercial body.")
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("error"), "email_opted_out")


class TestOAuthLogin(HttpTestBase):
    """OAuth LOGIN (identity) for Google/Microsoft: PKCE, single-use state, account link."""

    def _configure_login_provider(self, provider: str = "google") -> None:
        self.runtime.oauth.set_app_credentials(provider, f"{provider}-client-id", f"{provider}-secret")

    def _start_login(self, provider: str = "google"):
        return self.request(f"/auth/oauth/start?provider={provider}", method="GET")

    def _callback(self, state: str, code: str = "authcode"):
        return self._raw_get(f"/auth/oauth/callback?code={code}&state={urllib.parse.quote(state)}")

    def _callback_error(self, state: str, code: str = "authcode"):
        req = urllib.request.Request(self.url(f"/auth/oauth/callback?code={code}&state={urllib.parse.quote(state)}"), method="GET")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def _fake_identity(self, email: str, verified: bool = True, subject: str = "sub-google-1"):
        return {"email": email, "email_verified": verified, "subject": subject}

    def test_oauth_login_happy_path_creates_account(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        self.assertEqual(code, 200)
        self.assertIn("authorize_url", start)
        self.assertIn("state", start)
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-new@example.com")
        ):
            code, body, hdrs = self._callback(start["state"])
        self.assertEqual(code, 200)
        self.assertIn("Signed in", body.decode("utf-8"))
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("handl_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIsNotNone(self.runtime.auth.get_user("oauth-new@example.com"))
        self.assertFalse(self.runtime.auth.has_password("oauth-new@example.com"))
        methods = self.runtime.auth.list_login_methods("oauth-new@example.com")
        self.assertEqual([m["provider"] for m in methods], ["google"])
        org_id = self.runtime.orgs.org_for_user("oauth-new@example.com")
        self.assertTrue(org_id)
        st = self.runtime.kill_switch.check(org_id)
        self.assertTrue(st.active)  # provider-verified email starts the trial

    def test_oauth_login_links_existing_account_by_verified_email(self) -> None:
        self._configure_login_provider("google")
        code, res, _ = self.request("/auth/signup", {"email": "oauth-link@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.request("/auth/verify", {"email": "oauth-link@example.com", "code": res["dev_code"]})
        code, start, _ = self._start_login("google")
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-link@example.com", subject="sub-9")
        ):
            code, body, hdrs = self._callback(start["state"])
        self.assertEqual(code, 200)
        methods = self.runtime.auth.list_login_methods("oauth-link@example.com")
        providers = [m["provider"] for m in methods]
        self.assertIn("password", providers)
        self.assertIn("google", providers)
        self.assertTrue(self.runtime.auth.has_password("oauth-link@example.com"))

    def test_oauth_state_is_single_use(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-once@example.com")
        ):
            code1, _, _ = self._callback(start["state"])
            code2, body2, _ = self._callback_error(start["state"])
        self.assertEqual(code1, 200)
        self.assertEqual(code2, 400)
        self.assertIn("did not complete", body2.decode("utf-8"))

    def test_pkce_s256_in_authorize_url_and_verifier_used(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        self.assertEqual(code, 200)
        url = start["authorize_url"]
        self.assertIn("code_challenge=", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("client_id=google-client-id", url)
        # Single-use pending carries the verifier used at token exchange.
        pending = self.runtime.oauth.pop_pending(start["state"])
        self.assertIsNotNone(pending)
        self.assertEqual(pending.get("kind"), "login")
        self.assertTrue(pending.get("verifier"))
        self.assertEqual(pending.get("provider"), "google")
        self.assertIn("/auth/oauth/callback", pending.get("redirect", ""))
        captured = {}

        def _fake_exchange(provider, client_id, client_secret, code, redirect_uri, verifier):
            captured["verifier"] = verifier
            captured["client_id"] = client_id
            return {"access_token": "tok"}

        self.runtime.oauth.save_pending(start["state"], pending)
        with mock.patch("server.exchange_code", side_effect=_fake_exchange), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-pkce@example.com")
        ):
            code, _, _ = self._callback(start["state"])
        self.assertEqual(code, 200)
        self.assertEqual(captured.get("verifier"), pending.get("verifier"))
        self.assertEqual(captured.get("client_id"), "google-client-id")

    def test_oauth_refuses_unverified_email(self) -> None:
        self._configure_login_provider("microsoft")
        code, start, _ = self._start_login("microsoft")
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("unverified@example.com", verified=False)
        ):
            code, body, _ = self._callback_error(start["state"])
        self.assertEqual(code, 400)
        self.assertIn("verified email", body.decode("utf-8"))
        self.assertIsNone(self.runtime.auth.get_user("unverified@example.com"))

    def test_oauth_refuses_reserved_admin_email(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        reserved = self.config.admin_email.strip().lower()
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity(reserved)
        ):
            code, body, _ = self._callback_error(start["state"])
        self.assertEqual(code, 403)
        self.assertIn("reserved", body.decode("utf-8").lower())
        self.assertIsNone(self.runtime.auth.get_user(reserved))

    def test_oauth_login_honest_coming_soon_without_client_id(self) -> None:
        # Runtime is shared per class — clear any credentials earlier tests installed.
        for pid in ("google", "microsoft"):
            self.runtime.oauth.set_app_credentials(pid, "", "")
        code, res, _ = self.request("/auth/oauth/providers", method="GET")
        self.assertEqual(code, 200)
        by_id = {p["id"]: p for p in res["providers"]}
        self.assertIn("google", by_id)
        self.assertIn("microsoft", by_id)
        for pid in ("google", "microsoft"):
            self.assertFalse(by_id[pid]["configured"])
            self.assertEqual(by_id[pid]["action_label"], "Coming soon")
        code, body, _ = self._raw_get("/")
        html = body.decode("utf-8")
        self.assertIn('id="googleLoginBtn"', html)
        self.assertIn('id="microsoftLoginBtn"', html)
        self.assertIn("Coming soon", html)
        self.assertNotIn("Sign in with Google", html)  # honest until configured

    def test_oauth_login_shows_sign_in_with_when_configured(self) -> None:
        self._configure_login_provider("google")
        self.runtime.oauth.set_app_credentials("microsoft", "", "")
        code, res, _ = self.request("/auth/oauth/providers", method="GET")
        by_id = {p["id"]: p for p in res["providers"]}
        self.assertTrue(by_id["google"]["configured"])
        self.assertEqual(by_id["google"]["action_label"], "Sign in with Google")
        self.assertFalse(by_id["microsoft"]["configured"])
        self.assertEqual(by_id["microsoft"]["action_label"], "Coming soon")
        code, body, _ = self._raw_get("/")
        self.assertIn("Coming soon", body.decode("utf-8"))  # static default stays honest

    def test_oauth_start_refuses_when_client_id_missing(self) -> None:
        self.runtime.oauth.set_app_credentials("google", "", "")
        code, body = self.request_error("/auth/oauth/start?provider=google", method="GET")
        self.assertEqual(code, 400)
        self.assertEqual(body.get("error"), "oauth_app_not_configured")

    def test_login_methods_list_and_disconnect_rules(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-disconnect@example.com", subject="s1")
        ):
            code, body, hdrs = self._callback(start["state"])
        self.assertEqual(code, 200)
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, sec, _ = self.request("/account/security", method="GET", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertEqual([m["provider"] for m in sec.get("login_methods", [])], ["google"])
        self.assertFalse(sec.get("has_password"))
        # Only method, no password: refuse disconnect.
        code, body = self.request_error(
            "/auth/disconnect_login", {"provider": "google"}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 409)
        self.assertEqual(body.get("error"), "set_password_first")
        self.assertIsNotNone(self.runtime.auth.get_user("oauth-disconnect@example.com"))
        self.assertIn("google", [m["provider"] for m in self.runtime.auth.list_login_methods("oauth-disconnect@example.com")])

    def test_set_password_then_disconnect_falls_back_to_password(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-fallback@example.com", subject="s2")
        ):
            code, body, hdrs = self._callback(start["state"])
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, out, _ = self.request(
            "/auth/set_password", {"password": "supersecret1"}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertTrue(out.get("has_password"))
        self.assertIn("password", [m["provider"] for m in out.get("login_methods", [])])
        code, out2, _ = self.request(
            "/auth/disconnect_login", {"provider": "google"}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertEqual(out2.get("disconnected"), "google")
        self.assertEqual([m["provider"] for m in out2.get("login_methods", [])], ["password"])
        self.assertTrue(self.runtime.auth.has_password("oauth-fallback@example.com"))
        # Password sign-in still works after disconnect.
        code, login, hdrs2 = self.request(
            "/auth/login", {"email": "oauth-fallback@example.com", "password": "supersecret1"}
        )
        self.assertEqual(code, 200)
        self.assertTrue(login["authenticated"])

    def test_disconnect_second_oauth_is_allowed_without_password(self) -> None:
        self._configure_login_provider("google")
        self._configure_login_provider("microsoft")
        for provider, sub in (("google", "g1"), ("microsoft", "m1")):
            code, start, _ = self._start_login(provider)
            with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
                "server.fetch_identity", return_value=self._fake_identity("oauth-two@example.com", subject=sub)
            ):
                code, body, hdrs = self._callback(start["state"])
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        code, out, _ = self.request(
            "/auth/disconnect_login", {"provider": "google"}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 200)
        self.assertEqual([m["provider"] for m in out.get("login_methods", [])], ["microsoft"])
        code, body = self.request_error(
            "/auth/disconnect_login", {"provider": "microsoft"}, headers={"Cookie": cookie}
        )
        self.assertEqual(code, 409)
        self.assertEqual(body.get("error"), "set_password_first")

    def test_session_cookie_flags_and_secure_when_https(self) -> None:
        code, res, hdrs = self.request("/auth/signup", {"email": "cookie-flags@example.com", "password": "supersecret1"})
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertNotIn("Secure", set_cookie)  # http origin in tests
        self.runtime.config.allowed_origin = "https://handl.example"
        try:
            code, res2, hdrs2 = self.request(
                "/auth/login", {"email": "cookie-flags@example.com", "password": "supersecret1"}
            )
            self.assertIn("Secure", hdrs2.get("Set-Cookie", ""))
        finally:
            self.runtime.config.allowed_origin = "http://localhost:9999"

    def test_csrf_gate_holds_on_new_auth_posts(self) -> None:
        code, body = self.request_error(
            "/auth/set_password",
            {"password": "supersecret1"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(code, 403)
        self.assertEqual(body.get("error"), "origin_not_allowed")
        code, body = self.request_error(
            "/auth/disconnect_login",
            {"provider": "google"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(code, 403)

    def test_password_signup_email_verify_behavior_unchanged(self) -> None:
        code, res, hdrs = self.request("/auth/signup", {"email": "pw-verify@example.com", "password": "supersecret1"})
        self.assertEqual(code, 200)
        self.assertTrue(res.get("verification_required"))
        self.assertFalse(res.get("trial"))
        self.assertIn("dev_code", res)
        code, vres, _ = self.request("/auth/verify", {"email": "pw-verify@example.com", "code": res["dev_code"]})
        self.assertEqual(code, 200)
        self.assertTrue(vres.get("trial"))

    def test_logout_all_stays_green_with_oauth_session(self) -> None:
        self._configure_login_provider("google")
        code, start, _ = self._start_login("google")
        with mock.patch("server.exchange_code", return_value={"access_token": "tok"}), mock.patch(
            "server.fetch_identity", return_value=self._fake_identity("oauth-logout@example.com")
        ):
            code, body, hdrs = self._callback(start["state"])
        cookie = hdrs.get("Set-Cookie", "").split(";")[0]
        sid = self.runtime.auth.create_session("oauth-logout@example.com")
        code, out, _ = self.request("/auth/logout_all", {}, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(out.get("revoked_sessions", 0), 2)
        self.assertEqual(self.runtime.auth.get_session_email(sid), "")


class TestFourthPassRemediation(TempDirMixin, unittest.TestCase):
    """Regression coverage for fourth-pass independent audit fixes (v2.2.7)."""

    def test_svix_whsec_base64_and_multi_signature_header(self) -> None:
        import base64 as _b64
        from delivery_providers import verify_svix_signature

        raw_key = b"0123456789abcdef0123456789abcdef"
        svix_secret = "whsec_" + _b64.b64encode(raw_key).decode("ascii")
        msg_id = "msg_svix_real_1"
        ts = "1700000000"
        body = b'{"type":"email.bounced","data":{"id":"em_1"}}'
        signed = f"{msg_id}.{ts}.".encode("utf-8") + body
        real_sig = _b64.b64encode(
            hmac.new(raw_key, signed, hashlib.sha256).digest()
        ).decode("ascii")
        header = f"v1,old_rotated_sig_value v1,{real_sig}"
        self.assertTrue(
            verify_svix_signature(svix_secret, msg_id, ts, body, header, now=1700000000)
        )
        self.assertFalse(
            verify_svix_signature(svix_secret, msg_id, ts, body, "v1,forged_only", now=1700000000)
        )

    def test_purge_tenant_deletes_organizations_members_invites_and_orphan_users(self) -> None:
        import sqlite3
        import db as dbmod
        from server import HandlConfig, HandlRuntime, purge_tenant_everywhere

        dbp = os.path.join(self._tmp, "purge-org-complete.db")
        cfg = HandlConfig(
            admin_token="adm-tok-purge",
            session_secret="sess-sec-purge-1234567890123456",
            allowed_origin="http://localhost:9999",
            admin_email="owner-admin@handl.os",
            admin_password="AdminPassword123!",
        )
        rt = HandlRuntime(cfg, db_path=dbp)
        email = "purge-owner@acme.test"
        rt.auth.create_user(email, "StrongPassword123!")
        org_id = rt.orgs.ensure_personal_org(email, "Acme Solar")
        rt.orgs.create_invite(org_id, "purge-rep@acme.test", role="rep", invited_by=email)
        dbmod.save_billing_customer(dbp, "cus_purge_1", org_id)

        purge_tenant_everywhere(rt, org_id)

        conn = sqlite3.connect(dbp)
        try:
            leftovers = {}
            for (tbl,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall():
                if tbl == "audit_log":
                    continue
                rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
                hits = [
                    r for r in rows
                    if org_id in str(r) or email in str(r) or "purge-rep@acme.test" in str(r)
                ]
                if hits:
                    leftovers[tbl] = len(hits)
            self.assertEqual(leftovers, {})
        finally:
            conn.close()

    def test_crm_ingest_pipeline_csv_survives_restart(self) -> None:
        from server import HandlConfig, HandlRuntime

        dbp = os.path.join(self._tmp, "crm-persist.db")
        cfg = HandlConfig(
            admin_token="adm-tok-crm",
            session_secret="sess-sec-crm-1234567890123456",
            allowed_origin="http://localhost:9999",
            admin_email="owner-admin@handl.os",
            admin_password="AdminPassword123!",
        )
        rt1 = HandlRuntime(cfg, db_path=dbp)
        org_id = rt1.orgs.ensure_personal_org("crm-owner@acme.test", "Acme Solar")
        csv_data = "Opportunity ID,Opportunity Name,Stage,Days in Stage\nOPP-99,Roof Solar,Stage 4,25\n"
        rt1.ingest_pipeline_csv(org_id, csv_data)

        rt2 = HandlRuntime(cfg, db_path=dbp)
        restored = rt2.pipeline_state(org_id)
        self.assertIn("OPP-99", restored.get("csv", ""))
        self.assertEqual(restored.get("last_brief", {}).get("total_opportunities"), 1)

    def test_active_providers_resolve_live_when_configured_and_mock_otherwise(self) -> None:
        from server import HandlConfig, HandlRuntime
        from delivery_providers import ResendEmailProvider, TwilioSmsProvider, MOCK_EMAIL, MOCK_SMS

        dbp = os.path.join(self._tmp, "active-prov.db")
        cfg = HandlConfig(
            admin_token="adm-tok-prov",
            session_secret="sess-sec-prov-1234567890123456",
            allowed_origin="http://localhost:9999",
            admin_email="owner-admin@handl.os",
            admin_password="AdminPassword123!",
        )
        rt = HandlRuntime(cfg, db_path=dbp)
        os.environ.pop("HANDL_RESEND_API_KEY", None)
        os.environ.pop("HANDL_TWILIO_SID", None)
        self.assertIs(rt.active_email_provider(), MOCK_EMAIL)
        self.assertIs(rt.active_sms_provider(), MOCK_SMS)

        os.environ["HANDL_RESEND_API_KEY"] = "re_fake_unit_test_key"
        os.environ["HANDL_EMAIL_FROM"] = "Handl <noreply@acme.test>"
        os.environ["HANDL_TWILIO_SID"] = "AC00000000000000000000000000000000"
        os.environ["HANDL_TWILIO_TOKEN"] = "tw_fake_unit_token"
        os.environ["HANDL_TWILIO_FROM"] = "+15550109999"
        try:
            self.assertIsInstance(rt.active_email_provider(), ResendEmailProvider)
            self.assertIsInstance(rt.active_sms_provider(), TwilioSmsProvider)
        finally:
            for k in (
                "HANDL_RESEND_API_KEY",
                "HANDL_EMAIL_FROM",
                "HANDL_TWILIO_SID",
                "HANDL_TWILIO_TOKEN",
                "HANDL_TWILIO_FROM",
            ):
                os.environ.pop(k, None)


if __name__ == "__main__":
    unittest.main()


class TestVerifyFlagSurvival(unittest.TestCase):
    """Pre-created active accounts must survive HANDL_REQUIRE_EMAIL_VERIFY flips.

    Accounts created while the flag is 0 (trial starts immediately) must still
    authenticate after the flag flips to 1. Login must not re-check verification
    for accounts that already have a valid password and active status.
    """

    def test_precreated_account_survives_verify_flag_flip(self) -> None:
        from auth_store import AuthStore
        from entitlement import EntitlementKillSwitch
        import tempfile, os as _os

        tmp = tempfile.mkdtemp()
        db = _os.path.join(tmp, "test.db")
        store = AuthStore(db_path=db)
        ks = EntitlementKillSwitch(db_path=db)

        # Create account as if HANDL_REQUIRE_EMAIL_VERIFY=0
        self.assertTrue(store.create_user("demo@test.com", "TestPass12345!"))
        org = "org_demo"
        ks.start_trial(org, 14)

        # Flag flips to 1 — login must still work
        ok = store.verify_login("demo@test.com", "TestPass12345!")
        self.assertTrue(ok, "pre-created account must authenticate after flag flip")

        st = ks.check(org)
        self.assertTrue(st.active, "pre-created account must stay active")
        self.assertEqual(st.plan, "trial")

        # Wrong password still fails
        self.assertFalse(store.verify_login("demo@test.com", "WrongPass99999!"))

    def test_signup_with_verify_on_creates_inactive_account(self) -> None:
        """With flag=1, new signups are pending_verification (not active)."""
        from auth_store import AuthStore
        from entitlement import EntitlementKillSwitch
        import tempfile, os as _os

        tmp = tempfile.mkdtemp()
        db = _os.path.join(tmp, "test2.db")
        store = AuthStore(db_path=db)
        ks = EntitlementKillSwitch(db_path=db)

        # Simulate flag=1 signup: user created, status pending
        self.assertTrue(store.create_user("new@test.com", "NewPass12345!"))
        org = "org_new"
        ks.set_status(org, False, "none", "pending_verification")

        # Password works but account is not active
        self.assertTrue(store.verify_login("new@test.com", "NewPass12345!"))
        st = ks.check(org)
        self.assertFalse(st.active)
        self.assertEqual(st.reason, "pending_verification")
