"""Real delivery providers (email/SMS) behind a tiny interface.

Fail-closed by design: a send path that expects a provider and finds its
credentials missing returns ``provider_not_configured`` and transmits nothing.
Mock providers exist only for tests / local dev behind HANDL_ALLOW_MOCK_PROVIDERS=1
or an explicit test injection — never as a silent production fallback.

HSEC bindings honored here:
- Real provider_id from the provider response lands in audit rows.
- Attachment honesty: callers only claim a PDF is attached when real PDF bytes
  are attached (see ``attachment_bytes``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

PROVIDER_NOT_CONFIGURED = "provider_not_configured"

# Conservative body caps shared with outbound validation.
EMAIL_MAX_BODY = 20000
SMS_MAX_CHARS = 480


class ProviderError(Exception):
    def __init__(self, code: str, message: str = "", **extra: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.extra = extra

    def to_dict(self) -> Dict[str, Any]:
        out = {"error": self.code, "message": self.message}
        out.update(self.extra)
        return out


def _env(name: str) -> str:
    return (os.environ.get(name, "") or "").strip()


def mock_providers_allowed() -> bool:
    """Mocks are opt-in outside tests: HANDL_ALLOW_MOCK_PROVIDERS=1."""
    return _env("HANDL_ALLOW_MOCK_PROVIDERS") == "1"


class EmailProvider(ABC):
    """Minimal email interface. ``send`` never raises for transport errors —
    it returns a result dict so callers can audit and fail closed."""

    name = "email"

    @abstractmethod
    def send(
        self,
        to_emails: List[str],
        subject: str,
        body: str,
        *,
        attachments: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        reply_to: str = "",
        from_addr: str = "",
    ) -> Dict[str, Any]:
        ...

    def configured(self) -> bool:
        return True


class SmsProvider(ABC):
    name = "sms"

    @abstractmethod
    def send(
        self,
        to_phone: str,
        body: str,
        *,
        metadata: Optional[Dict[str, Any]] = None,
        from_phone: str = "",
    ) -> Dict[str, Any]:
        ...

    def configured(self) -> bool:
        return True


def attachment_bytes(att: Optional[Dict[str, Any]]) -> bytes:
    """Extract real PDF bytes from an attachment record, or b''.

    Honesty rule: only non-empty bytes count as an actual attachment.
    """
    if not att or not isinstance(att, dict):
        return b""
    raw = att.get("data") or att.get("bytes") or att.get("content") or b""
    if isinstance(raw, str):
        try:
            raw = base64.b64decode(raw)
        except Exception:
            raw = raw.encode("utf-8", errors="replace")
    if not raw:
        # Some records store a base64 field separately.
        b64 = att.get("data_b64") or att.get("content_b64") or ""
        if b64:
            try:
                raw = base64.b64decode(b64)
            except Exception:
                raw = b""
    return raw if raw else b""


def attachment_is_real(att: Optional[Dict[str, Any]]) -> bool:
    return bool(attachment_bytes(att))


# ---- Resend (email) ----

class ResendEmailProvider(EmailProvider):
    """Resend JSON API over stdlib urllib.

    Configured only when HANDL_RESEND_API_KEY and HANDL_EMAIL_FROM are set.
    Per-org from address overrides the default when provided at send time.
    """

    name = "resend"
    API_URL = "https://api.resend.com/emails"

    def __init__(
        self,
        api_key: str = "",
        from_addr: str = "",
        reply_to: str = "",
        api_url: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.api_key = (api_key or _env("HANDL_RESEND_API_KEY")).strip()
        self.from_addr = (from_addr or _env("HANDL_EMAIL_FROM")).strip()
        self.reply_to = (reply_to or _env("HANDL_EMAIL_REPLY_TO")).strip()
        self.api_url = (api_url or _env("HANDL_RESEND_API_URL")).strip() or self.API_URL
        self.timeout = timeout

    def configured(self) -> bool:
        return bool(self.api_key and self.from_addr)

    def send(
        self,
        to_emails: List[str],
        subject: str,
        body: str,
        *,
        attachments: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        reply_to: str = "",
        from_addr: str = "",
    ) -> Dict[str, Any]:
        if not self.configured():
            return {"ok": False, "provider": self.name, "provider_id": "", "error": PROVIDER_NOT_CONFIGURED}
        to = [e.strip() for e in (to_emails or []) if (e or "").strip()]
        if not to or not (subject or "").strip() or not (body or "").strip():
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "invalid_email"}
        if len(body) > EMAIL_MAX_BODY:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "body_too_long"}

        payload: Dict[str, Any] = {
            "from": (from_addr or self.from_addr).strip(),
            "to": to,
            "subject": subject,
            "text": body,
        }
        rto = (reply_to or self.reply_to).strip()
        if rto:
            payload["reply_to"] = rto
        # CAN-SPAM: pass through List-Unsubscribe when the caller set it (commercial sends).
        unsub = str((metadata or {}).get("list_unsubscribe") or "").strip()
        if unsub:
            payload["headers"] = [{"List-Unsubscribe": unsub}]

        # Attachment honesty: only attach when real bytes exist.
        att_payload = []
        for att in (attachments or []):
            raw = attachment_bytes(att)
            if not raw:
                continue
            filename = (att.get("filename") or "attachment.pdf").strip() or "attachment.pdf"
            att_payload.append({
                "filename": filename,
                "content": base64.b64encode(raw).decode("ascii"),
            })
        if att_payload:
            payload["attachments"] = att_payload

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "HandlOS/2.2",
        }
        req = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200) or 200
                if status in (200, 201):
                    provider_id = ""
                    try:
                        provider_id = (json.loads(raw) or {}).get("id") or ""
                    except Exception:
                        provider_id = ""
                    return {
                        "ok": True,
                        "provider": self.name,
                        "provider_id": provider_id,
                        "error": "",
                        "to": to,
                        "attached": bool(att_payload),
                    }
                return {"ok": False, "provider": self.name, "provider_id": "", "error": f"http_{status}"}
        except urllib.error.HTTPError as exc:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": f"http_{exc.code}"}
        except (OSError, urllib.error.URLError, ValueError) as exc:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": type(exc).__name__}


# ---- Twilio (SMS) ----

class TwilioSmsProvider(SmsProvider):
    """Twilio Messages API over stdlib urllib (Basic auth + form POST).

    Configured only when HANDL_TWILIO_SID, HANDL_TWILIO_TOKEN and
    HANDL_TWILIO_FROM are all set.
    """

    name = "twilio"

    def __init__(
        self,
        account_sid: str = "",
        auth_token: str = "",
        from_phone: str = "",
        api_url: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.account_sid = (account_sid or _env("HANDL_TWILIO_SID")).strip()
        self.auth_token = (auth_token or _env("HANDL_TWILIO_TOKEN")).strip()
        self.from_phone = (from_phone or _env("HANDL_TWILIO_FROM")).strip()
        self.api_url = (api_url or _env("HANDL_TWILIO_API_URL")).strip()
        self.timeout = timeout

    def configured(self) -> bool:
        return bool(self.account_sid and self.auth_token and self.from_phone)

    def send(
        self,
        to_phone: str,
        body: str,
        *,
        metadata: Optional[Dict[str, Any]] = None,
        from_phone: str = "",
    ) -> Dict[str, Any]:
        if not self.configured():
            return {"ok": False, "provider": self.name, "provider_id": "", "error": PROVIDER_NOT_CONFIGURED}
        phone = (to_phone or "").strip()
        if not phone or not (body or "").strip():
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "invalid_phone"}
        if len(body) > SMS_MAX_CHARS:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "body_too_long"}

        url = self.api_url or f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"
        form = urllib.parse.urlencode({
            "To": phone,
            "From": (from_phone or self.from_phone).strip(),
            "Body": body,
        }).encode("utf-8")
        token = base64.b64encode(f"{self.account_sid}:{self.auth_token}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            url,
            data=form,
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "HandlOS/2.2",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200) or 200
                if status in (200, 201):
                    provider_id = ""
                    try:
                        provider_id = (json.loads(raw) or {}).get("sid") or ""
                    except Exception:
                        provider_id = ""
                    return {
                        "ok": True,
                        "provider": self.name,
                        "provider_id": provider_id,
                        "error": "",
                        "to_phone": phone,
                    }
                return {"ok": False, "provider": self.name, "provider_id": "", "error": f"http_{status}"}
        except urllib.error.HTTPError as exc:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": f"http_{exc.code}"}
        except (OSError, urllib.error.URLError, ValueError) as exc:
            return {"ok": False, "provider": self.name, "provider_id": "", "error": type(exc).__name__}


# Import urllib.parse lazily to keep the module import light.
import urllib.parse  # noqa: E402  (used by TwilioSmsProvider.send)


# ---- Mock providers (tests / opt-in dev only) ----

class MockEmailProvider(EmailProvider):
    """Deterministic mock email provider for tests and local demos."""

    name = "mock_email"

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.fail_next = False

    def configured(self) -> bool:
        return True

    def send(
        self,
        to_emails: List[str],
        subject: str,
        body: str,
        *,
        attachments: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        reply_to: str = "",
        from_addr: str = "",
    ) -> Dict[str, Any]:
        to = [e.strip() for e in (to_emails or []) if (e or "").strip()]
        if not to or not (subject or "").strip() or not (body or "").strip():
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "invalid_email"}
        if self.fail_next:
            self.fail_next = False
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "mock_provider_down"}
        real_atts = []
        for att in (attachments or []):
            raw = attachment_bytes(att)
            if raw:
                real_atts.append({"filename": (att.get("filename") or ""), "size": len(raw)})
        digest = hashlib.sha256(f"{','.join(to)}:{subject}:{time.time()}".encode("utf-8")).hexdigest()[:16]
        provider_id = f"email_{digest}"
        self.sent.append({
            "provider_id": provider_id,
            "to": to,
            "subject": subject,
            "body_len": len(body),
            "attachments": real_atts,
            "metadata": dict(metadata or {}),
            "reply_to": reply_to,
            "from_addr": from_addr,
            "ts": time.time(),
        })
        return {
            "ok": True,
            "provider": self.name,
            "provider_id": provider_id,
            "error": "",
            "to": to,
            "attached": bool(real_atts),
        }


class MockSmsProvider(SmsProvider):
    """Deterministic mock SMS provider for tests and local demos."""

    name = "mock_sms"

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.fail_next = False

    def configured(self) -> bool:
        return True

    def send(
        self,
        to_phone: str,
        body: str,
        *,
        metadata: Optional[Dict[str, Any]] = None,
        from_phone: str = "",
    ) -> Dict[str, Any]:
        phone = (to_phone or "").strip()
        if not phone or not (body or "").strip():
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "invalid_phone"}
        if self.fail_next:
            self.fail_next = False
            return {"ok": False, "provider": self.name, "provider_id": "", "error": "mock_provider_down"}
        digest = hashlib.sha256(f"{phone}:{body}:{time.time()}".encode("utf-8")).hexdigest()[:16]
        provider_id = f"sms_{digest}"
        self.sent.append({
            "provider_id": provider_id,
            "to_phone": phone,
            "body_len": len(body),
            "metadata": dict(metadata or {}),
            "ts": time.time(),
        })
        return {"ok": True, "provider": self.name, "provider_id": provider_id, "error": "", "to_phone": phone}


# Process-wide mock singletons so tests can inspect .sent across resolvers.
MOCK_EMAIL = MockEmailProvider()
MOCK_SMS = MockSmsProvider()


def is_mock_provider(name: str) -> bool:
    """True when a provider name marks a test/mock send, not real delivery."""
    return (name or "").strip().lower().startswith("mock_")


def test_mode_fields(provider_name: str, ok: bool = True) -> Dict[str, Any]:
    """UI honesty fields: mock sends must never look like real delivery.

    test_mode=True and delivered=False whenever the provider is a mock, so the
    UI can say "Test mode — not delivered." Gate 7 acceptance wording.
    """
    mock = is_mock_provider(provider_name)
    return {
        "test_mode": mock,
        "delivered": bool(ok) and not mock,
        "delivery_label": "Test mode — not delivered." if mock else ("Delivered" if ok else "Not delivered"),
    }


# ---- Resolution: fail-closed ----

def resolve_email_provider(*, allow_mock: Optional[bool] = None) -> Dict[str, Any]:
    """Pick the email provider. Missing credentials => provider_not_configured.

    Returns {"ok": bool, "provider": str|None, "instance": provider|None, "result": dict|None}.
    Nothing is ever silently sent via mock in production.
    """
    resend = ResendEmailProvider()
    if resend.configured():
        return {"ok": True, "provider": resend.name, "instance": resend, "result": None}
    if allow_mock is None:
        allow_mock = mock_providers_allowed()
    if allow_mock:
        return {"ok": True, "provider": MOCK_EMAIL.name, "instance": MOCK_EMAIL, "result": None}
    return {
        "ok": False,
        "provider": None,
        "instance": None,
        "result": {
            "ok": False,
            "provider": "none",
            "provider_id": "",
            "error": PROVIDER_NOT_CONFIGURED,
            "message": "Email provider not configured (set HANDL_RESEND_API_KEY + HANDL_EMAIL_FROM).",
        },
    }


def resolve_sms_provider(*, allow_mock: Optional[bool] = None) -> Dict[str, Any]:
    """Pick the SMS provider. Missing credentials => provider_not_configured."""
    twilio = TwilioSmsProvider()
    if twilio.configured():
        return {"ok": True, "provider": twilio.name, "instance": twilio, "result": None}
    if allow_mock is None:
        allow_mock = mock_providers_allowed()
    if allow_mock:
        return {"ok": True, "provider": MOCK_SMS.name, "instance": MOCK_SMS, "result": None}
    return {
        "ok": False,
        "provider": None,
        "instance": None,
        "result": {
            "ok": False,
            "provider": "none",
            "provider_id": "",
            "error": PROVIDER_NOT_CONFIGURED,
            "message": "SMS provider not configured (set HANDL_TWILIO_SID + HANDL_TWILIO_TOKEN + HANDL_TWILIO_FROM).",
        },
    }


def send_email_checked(
    *,
    to_emails: List[str],
    subject: str,
    body: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    reply_to: str = "",
    from_addr: str = "",
    provider: Optional[EmailProvider] = None,
    allow_mock: Optional[bool] = None,
) -> Dict[str, Any]:
    """Send via the given or resolved provider. Fail-closed on missing config."""
    if provider is not None:
        return provider.send(
            to_emails, subject, body,
            attachments=attachments, metadata=metadata, reply_to=reply_to, from_addr=from_addr,
        )
    resolved = resolve_email_provider(allow_mock=allow_mock)
    if not resolved.get("ok"):
        return dict(resolved.get("result") or {})
    return resolved["instance"].send(
        to_emails, subject, body,
        attachments=attachments, metadata=metadata, reply_to=reply_to, from_addr=from_addr,
    )


def send_sms_checked(
    *,
    to_phone: str,
    body: str,
    metadata: Optional[Dict[str, Any]] = None,
    from_phone: str = "",
    provider: Optional[SmsProvider] = None,
    allow_mock: Optional[bool] = None,
) -> Dict[str, Any]:
    """Send via the given or resolved provider. Fail-closed on missing config."""
    if provider is not None:
        return provider.send(to_phone, body, metadata=metadata, from_phone=from_phone)
    resolved = resolve_sms_provider(allow_mock=allow_mock)
    if not resolved.get("ok"):
        return dict(resolved.get("result") or {})
    return resolved["instance"].send(to_phone, body, metadata=metadata, from_phone=from_phone)


# ---- Twilio webhook signature (HMAC-SHA1 over URL + sorted POST params) ----

def twilio_signature(auth_token: str, url: str, params: Dict[str, str]) -> str:
    """Compute X-Twilio-Signature: HMAC-SHA1(URL + k=v sorted by key)."""
    items = "".join(f"{k}{params[k]}" for k in sorted(params))
    mac = hmac.new(auth_token.encode("utf-8"), (url + items).encode("utf-8"), hashlib.sha1)
    return base64.b64encode(mac.digest()).decode("ascii")


def verify_twilio_signature(auth_token: str, url: str, params: Dict[str, str], signature: str) -> bool:
    if not auth_token or not signature:
        return False
    expected = twilio_signature(auth_token, url, params)
    return hmac.compare_digest(expected, (signature or "").strip())


# ---- Resend/Svix webhook signature ----

def verify_svix_signature(
    secret: str,
    msg_id: str,
    timestamp: str,
    body: bytes,
    signature_header: str,
    tolerance_sec: int = 300,
    now: Optional[float] = None,
) -> bool:
    """Verify an Svix-style ``v1,<base64-sig>`` header (HMAC-SHA256).

    Signed content: ``{msg_id}.{timestamp}.{body}``. Tolerance rejects replay
    windows outside ``tolerance_sec``. Empty secret/header fails closed.
    """
    if not secret or not signature_header:
        return False
    ts = 0.0
    try:
        ts = float(timestamp)
    except (TypeError, ValueError):
        return False
    moment = time.time() if now is None else float(now)
    if abs(moment - ts) > int(tolerance_sec):
        return False
    signed = f"{msg_id}.{timestamp}.".encode("utf-8") + (body or b"")
    key_candidates = [secret.encode("utf-8")]
    if secret.startswith("whsec_") and len(secret) > 6:
        raw_b64 = secret[6:].strip()
        pad = "=" * ((4 - (len(raw_b64) % 4)) % 4)
        try:
            decoded = base64.b64decode(raw_b64 + pad)
            if decoded and decoded not in key_candidates:
                key_candidates.insert(0, decoded)
        except Exception:
            pass
    expected_list = [
        base64.b64encode(hmac.new(k, signed, hashlib.sha256).digest()).decode("ascii")
        for k in key_candidates
    ]
    # Svix header form is space-delimited: "v1,<sig1> v1,<sig2>"
    for token in (signature_header or "").split():
        token = token.strip()
        if not token:
            continue
        if token.startswith("v1,"):
            sig = token[3:].strip()
        elif token.startswith("v1="):
            sig = token[3:].strip()
        elif "," not in token:
            sig = token
        else:
            kind, _, rest = token.partition(",")
            if kind.strip() != "v1":
                continue
            sig = rest.strip()
        if sig and any(hmac.compare_digest(exp, sig) for exp in expected_list):
            return True
    return False


# ---- SMS opt-outs (TCPA) + quiet hours ----

STOP_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
START_WORDS = {"START", "YES", "UNSTOP", "SUBSCRIBE"}


class SmsOptoutStore:
    """Per-tenant SMS opt-out registry. Checked before every send (TCPA)."""

    def __init__(self, db_path: str = "") -> None:
        from pathlib import Path as _Path
        import db as _dbmod
        self.db_path = str(db_path) if db_path else ""
        if not self.db_path:
            try:
                from auth_store import data_dir
                self.db_path = str(data_dir() / "handl.db")
            except Exception:
                self.db_path = "handl.db"
        _Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = _dbmod.connection(self.db_path)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS sms_optouts (
                tenant_id TEXT NOT NULL,
                phone TEXT NOT NULL,
                opted_out INTEGER NOT NULL DEFAULT 1,
                reason TEXT DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, phone)
            )"""
        )
        self._conn.commit()

    def opt_out(self, tenant_id: str, phone: str, reason: str = "STOP") -> None:
        tid = (tenant_id or "").strip().lower()
        ph = (phone or "").strip()
        if not tid or not ph:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO sms_optouts (tenant_id, phone, opted_out, reason, updated_at) VALUES (?, ?, 1, ?, ?)",
            (tid, ph, reason or "STOP", time.time()),
        )
        self._conn.commit()

    def opt_in(self, tenant_id: str, phone: str) -> None:
        tid = (tenant_id or "").strip().lower()
        ph = (phone or "").strip()
        if not tid or not ph:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO sms_optouts (tenant_id, phone, opted_out, reason, updated_at) VALUES (?, ?, 0, 'START', ?)",
            (tid, ph, time.time()),
        )
        self._conn.commit()

    def is_opted_out(self, tenant_id: str, phone: str) -> bool:
        tid = (tenant_id or "").strip().lower()
        ph = (phone or "").strip()
        if not tid or not ph:
            return False
        row = self._conn.execute(
            "SELECT opted_out FROM sms_optouts WHERE tenant_id = ? AND phone = ?",
            (tid, ph),
        ).fetchone()
        return bool(row and int(row[0] or 0) == 1)


def classify_sms_reply(body: str) -> str:
    """Return 'stop', 'start', or '' for an inbound SMS body."""
    text = (body or "").strip().upper().rstrip("!.")
    if text in STOP_WORDS:
        return "stop"
    if text in START_WORDS:
        return "start"
    return ""


# Quiet hours: 8am-9pm recipient local time. Org default timezone is fine.
QUIET_START_HOUR = 21   # 9pm exclusive start of quiet
QUIET_END_HOUR = 8      # 8am exclusive end of quiet


def in_quiet_hours(local_hour: int) -> bool:
    """True when the recipient's local hour is inside the quiet window (21:00-07:59)."""
    try:
        h = int(local_hour) % 24
    except (TypeError, ValueError):
        return True  # unknown hour => fail closed to quiet
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR


def local_hour_for_offset(utc_offset_minutes: int, now: Optional[float] = None) -> int:
    """Compute the recipient-local hour from a UTC offset in minutes."""
    import datetime as _dt
    moment = _dt.datetime.utcfromtimestamp(now if now is not None else time.time())
    shifted = moment + _dt.timedelta(minutes=int(utc_offset_minutes or 0))
    return shifted.hour
