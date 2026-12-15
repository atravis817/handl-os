"""SQLite backup with retention and optional S3-compatible upload (stdlib only).

Local snapshots always run. When HANDL_BACKUP_S3_* env vars are set, each
snapshot is also uploaded via SigV4-signed PUT to an S3-compatible endpoint
(Cloudflare R2 / AWS S3). Without those vars, local snapshots still run and
a warning is logged so the owner knows off-box backup is off.
"""

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import quote

from auth_store import data_dir

KEEP_BACKUPS = 14
DAILY_INTERVAL_SECONDS = 24 * 3600


def _s3_config() -> Dict[str, str]:
    """Read HANDL_BACKUP_S3_* env vars. Empty dict when not configured."""
    endpoint = os.environ.get("HANDL_BACKUP_S3_ENDPOINT", "").strip()
    bucket = os.environ.get("HANDL_BACKUP_S3_BUCKET", "").strip()
    access_key = os.environ.get("HANDL_BACKUP_S3_ACCESS_KEY", "").strip()
    secret_key = os.environ.get("HANDL_BACKUP_S3_SECRET_KEY", "").strip()
    if not (endpoint and bucket and access_key and secret_key):
        return {}
    return {
        "endpoint": endpoint.rstrip("/"),
        "bucket": bucket,
        "access_key": access_key,
        "secret_key": secret_key,
        "region": os.environ.get("HANDL_BACKUP_S3_REGION", "").strip() or "auto",
        "prefix": os.environ.get("HANDL_BACKUP_S3_PREFIX", "").strip() or "handl-backups",
    }


def _sigv4_headers(
    method: str,
    url: str,
    payload: bytes,
    access_key: str,
    secret_key: str,
    region: str,
    service: str = "s3",
) -> Dict[str, str]:
    """Build SigV4-signed headers for an S3-compatible request (stdlib only)."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.netloc
    canonical_uri = quote(parsed.path or "/", safe="/~")
    amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    payload_hash = hashlib.sha256(payload).hexdigest()

    # Query string sorted by key (S3 typically has empty query for PUT object).
    query = parsed.query or ""
    if query:
        pairs = sorted(
            (quote(k, safe=""), quote(v, safe="")) for k, v in
            (p.split("=", 1) if "=" in p else (p, "") for p in query.split("&"))
        )
        canonical_query = "&".join(f"{k}={v}" for k, v in pairs)
    else:
        canonical_query = ""

    # Signed headers: host + x-amz-content-sha256 + x-amz-date
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"

    canonical_request = "\n".join([
        method,
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])

    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _hmac(secret_key.encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": auth_header,
        "Content-Type": "application/octet-stream",
    }


def _upload_to_s3(local_path: Path, cfg: Dict[str, str]) -> str:
    """PUT the file to S3-compatible storage. Returns the object key or ''."""
    key = f"{cfg['prefix'].rstrip('/')}/{local_path.name}"
    url = f"{cfg['endpoint']}/{cfg['bucket']}/{key}"
    payload = local_path.read_bytes()
    headers = _sigv4_headers(
        "PUT", url, payload,
        cfg["access_key"], cfg["secret_key"], cfg["region"],
    )
    headers["Content-Length"] = str(len(payload))
    req = urllib.request.Request(url, data=payload, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            if resp.status not in (200, 201):
                raise IOError(f"S3 upload returned HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        raise IOError(f"S3 upload failed: HTTP {exc.code} {exc.reason}") from exc
    return key


def run_backup(db_path: str = "", backup_dir: str = "") -> str:
    """Snapshot handl.db via sqlite's backup API. Returns the backup file path.

    When HANDL_BACKUP_S3_* is configured, also uploads to S3-compatible storage.
    """
    db = Path(db_path) if db_path else data_dir() / "handl.db"
    if not db.exists():
        return ""
    bdir = Path(backup_dir) if backup_dir else db.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    dest = bdir / f"handl-{stamp}.db"
    src = sqlite3.connect(str(db))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    backups = sorted(bdir.glob("handl-*.db"))
    for old in backups[:-KEEP_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass

    cfg = _s3_config()
    if cfg:
        try:
            _upload_to_s3(dest, cfg)
            print(f"[handl-backup] uploaded {dest.name} to s3://{cfg['bucket']}/{cfg['prefix']}/", flush=True)
        except Exception as exc:
            print(f"[handl-backup] S3 upload failed: {exc}", flush=True)
    return str(dest)


def warn_if_no_s3() -> str:
    """Return a warning string when S3 backup is not configured, else ''."""
    if _s3_config():
        return ""
    return (
        "Off-box backup is not configured (HANDL_BACKUP_S3_ENDPOINT/BUCKET/ACCESS_KEY/SECRET_KEY). "
        "Local snapshots only."
    )


def schedule_daily_backup(db_path: str = "", interval_seconds: int = DAILY_INTERVAL_SECONDS) -> threading.Thread:
    """Run run_backup() immediately and then once per interval, in a daemon thread."""

    def _loop() -> None:
        warning = warn_if_no_s3()
        if warning:
            print(f"[handl-backup] WARNING: {warning}", flush=True)
        while True:
            try:
                run_backup(db_path=db_path)
            except Exception as exc:
                print(f"[handl-backup] failed: {exc}", flush=True)
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, daemon=True, name="handl-backup")
    thread.start()
    return thread
