"""SQLite backup with retention (stdlib only)."""

import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from auth_store import data_dir

KEEP_BACKUPS = 14
DAILY_INTERVAL_SECONDS = 24 * 3600


def run_backup(db_path: str = "", backup_dir: str = "") -> str:
    """Snapshot handl.db via sqlite's backup API. Returns the backup file path."""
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
    return str(dest)


def schedule_daily_backup(db_path: str = "", interval_seconds: int = DAILY_INTERVAL_SECONDS) -> threading.Thread:
    """Run run_backup() immediately and then once per interval, in a daemon thread."""

    def _loop() -> None:
        while True:
            try:
                run_backup(db_path=db_path)
            except Exception as exc:
                print(f"[handl-backup] failed: {exc}", flush=True)
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, daemon=True, name="handl-backup")
    thread.start()
    return thread
