"""Seamless OS-level capture: Mail + Safari + Chrome via AppleScript. No Chrome extension, no repo, no API keys."""

import json
import subprocess
import urllib.error
import urllib.request
from typing import Any, Dict, List

USER_AGENT = "HandlOS/1.0"

JS_ROWS = (
    "JSON.stringify((function(){try{"
    "var rows=[];"
    "document.querySelectorAll('table tr').forEach(function(tr){"
    "var c=Array.prototype.map.call(tr.querySelectorAll('th,td'),function(x){return (x.innerText||'').trim();});"
    "if(c.length>1)rows.push(c.join(' | '));"
    "});"
    "if(!rows.length){"
    "document.querySelectorAll('[role=row],.list-view-row,.data-grid-row').forEach(function(r){"
    "var c=Array.prototype.map.call(r.querySelectorAll('td,[role=gridcell],[role=cell]'),function(x){return (x.innerText||'').trim();}).filter(Boolean);"
    "if(c.length>1)rows.push(c.join(' | '));"
    "});}"
    "return rows.slice(0,300);"
    "}catch(e){return [];}})())"
)


def _osa(script: str, timeout: int = 8) -> str:
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _rows_from_block(block: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for line in block.splitlines():
        line = line.strip()
        if not line or line == "null":
            continue
        if line.startswith("["):
            try:
                for item in json.loads(line):
                    if isinstance(item, str) and item.strip():
                        rows.append({"row": item.strip()})
                    elif isinstance(item, list) and len(item) > 1:
                        rows.append({"row": " | ".join(str(x).strip() for x in item)})
            except json.JSONDecodeError:
                continue
        elif " | " in line or "\t" in line:
            rows.append({"row": line})
    return rows


def harvest_safari(max_windows: int = 6) -> List[Dict[str, Any]]:
    script = f'''
    tell application "Safari"
      set outList to {{}}
      set wcount to count of windows
      if wcount > {max_windows} then set wcount to {max_windows}
      repeat with i from 1 to wcount
        set w to window i
        set tname to name of w
        set turl to ""
        try
          set turl to URL of current tab of w
        end try
        set tbl to ""
        try
          set tbl to do JavaScript "{JS_ROWS}" in current tab of w
        end try
        set end of outList to tname & "||||" & turl & "||||" & tbl
      end repeat
      return outList
    end tell
    '''
    raw = _osa(script)
    out: List[Dict[str, Any]] = []
    if not raw:
        return out
    for entry in raw.split(", "):
        parts = entry.split("||||", 2)
        if len(parts) < 3:
            continue
        rows = _rows_from_block(parts[2])
        if rows:
            out.append({"source": "safari", "title": parts[0], "url": parts[1], "rows": rows})
    return out


def harvest_chrome(max_windows: int = 6) -> List[Dict[str, Any]]:
    script = f'''
    tell application "Google Chrome"
      set outList to {{}}
      set wcount to count of windows
      if wcount > {max_windows} then set wcount to {max_windows}
      repeat with i from 1 to wcount
        set w to window i
        set tname to title of active tab of w
        set turl to URL of active tab of w
        set tbl to ""
        try
          set tbl to execute active tab of w javascript "{JS_ROWS}"
        end try
        set end of outList to tname & "||||" & turl & "||||" & tbl
      end repeat
      return outList
    end tell
    '''
    raw = _osa(script)
    out: List[Dict[str, Any]] = []
    if not raw:
        return out
    for entry in raw.split(", "):
        parts = entry.split("||||", 2)
        if len(parts) < 3:
            continue
        rows = _rows_from_block(parts[2])
        if rows:
            out.append({"source": "chrome", "title": parts[0], "url": parts[1], "rows": rows})
    return out


def harvest_mail(limit: int = 15) -> List[Dict[str, Any]]:
    script = f'''
    tell application "Mail"
      set outList to {{}}
      set n to count of messages of inbox
      if n > {limit} then set n to {limit}
      repeat with i from 1 to n
        set m to message i of inbox
        set end of outList to (subject of m) & "||||" & (sender of m) & "||||" & (date received of m as string)
      end repeat
      return outList
    end tell
    '''
    raw = _osa(script)
    rows: List[Dict[str, str]] = []
    if not raw:
        return rows
    for entry in raw.split(", "):
        parts = entry.split("||||", 2)
        if len(parts) >= 2:
            rows.append({"row": f"{parts[1]} | {parts[0]}"})
    return [{"source": "mail", "title": "Mail.app inbox", "url": "", "rows": rows}] if rows else []


def capture_all() -> List[Dict[str, Any]]:
    blocks = harvest_safari() + harvest_chrome() + harvest_mail()
    return [b for b in blocks if b.get("rows")]


def push_to_handl(api_base: str, bearer: str = "", cookie: str = "") -> Dict[str, Any]:
    blocks = capture_all()
    total = 0
    results = []
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    if cookie:
        headers["Cookie"] = cookie
    for block in blocks:
        payload = {
            "id": "browser_session",
            "source_url": block.get("url") or "",
            "source_title": block.get("title") or "",
            "rows": block.get("rows") or [],
            "captured_from": block.get("source"),
        }
        req = urllib.request.Request(
            api_base.rstrip("/") + "/import/page",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                total += int(data.get("imported") or 0)
                results.append({"source": block.get("source"), "ok": True, "imported": data.get("imported")})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            results.append({"source": block.get("source"), "ok": False, "error": type(exc).__name__})
    return {"blocks": len(blocks), "imported": total, "results": results}


if __name__ == "__main__":
    import os
    import time

    api = os.environ.get("HANDL_API_BASE", "https://handl-os-production.up.railway.app")
    key = os.environ.get("HANDL_AGENT_API_KEY", "")
    interval = int(os.environ.get("HANDL_SYNC_INTERVAL", "120"))
    print(f"Handl OS sync -> {api} (interval {interval}s)")
    while True:
        try:
            out = push_to_handl(api, bearer=key)
            print(json.dumps(out))
        except Exception as exc:
            print("sync error", exc)
        time.sleep(interval)
