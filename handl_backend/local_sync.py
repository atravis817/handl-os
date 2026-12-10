"""Seamless OS-level capture: Mail + Safari + Chrome via AppleScript. No extension, no keys."""

import json
import os
import subprocess
import urllib.error
import urllib.request
from typing import Any, Dict, List

USER_AGENT = "HandlOS/1.0"
SEP = "|||||"
FSEP = "||||"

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


def _osa(script: str, timeout: int = 12) -> str:
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _rows_from_block(block: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for line in (block or "").splitlines():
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
        elif " | " in line:
            rows.append({"row": line})
    return rows


def _parse_blocks(raw: str, source: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not raw:
        return out
    for entry in raw.split(SEP):
        parts = entry.split(FSEP, 2)
        if len(parts) < 3:
            continue
        rows = _rows_from_block(parts[2])
        if rows:
            out.append({"source": source, "title": parts[0], "url": parts[1], "rows": rows})
    return out


def harvest_safari(max_windows: int = 8) -> List[Dict[str, Any]]:
    script = f'''
set outList to {{}}
tell application "Safari"
  try
    set wcount to count of windows
    if wcount > {max_windows} then set wcount to {max_windows}
    repeat with i from 1 to wcount
      try
        set w to window i
        set tname to ""
        set turl to ""
        set tbl to ""
        try
          set tname to name of w
        end try
        try
          set turl to URL of current tab of w
        end try
        try
          set tbl to do JavaScript "{JS_ROWS}" in current tab of w
        end try
        set end of outList to tname & "{FSEP}" & turl & "{FSEP}" & tbl
      end try
    end repeat
  end try
end tell
set AppleScript's text item delimiters to "{SEP}"
return outList as text
'''
    return _parse_blocks(_osa(script), "safari")


def harvest_chrome(max_windows: int = 8) -> List[Dict[str, Any]]:
    script = f'''
set outList to {{}}
tell application "Google Chrome"
  try
    set wcount to count of windows
    if wcount > {max_windows} then set wcount to {max_windows}
    repeat with i from 1 to wcount
      try
        set w to window i
        set tname to ""
        set turl to ""
        set tbl to ""
        try
          set tname to title of active tab of w
        end try
        try
          set turl to URL of active tab of w
        end try
        try
          set tbl to execute active tab of w javascript "{JS_ROWS}"
        end try
        set end of outList to tname & "{FSEP}" & turl & "{FSEP}" & tbl
      end try
    end repeat
  end try
end tell
set AppleScript's text item delimiters to "{SEP}"
return outList as text
'''
    return _parse_blocks(_osa(script), "chrome")


def harvest_mail(limit: int = 15) -> List[Dict[str, Any]]:
    script = f'''
set outList to {{}}
try
  tell application "Mail"
    set n to count of messages of inbox
    if n > {limit} then set n to {limit}
    repeat with i from 1 to n
      try
        set m to message i of inbox
        set end of outList to (subject of m) & "{FSEP}" & (sender of m)
      end try
    end repeat
  end tell
end try
set AppleScript's text item delimiters to "{SEP}"
return outList as text
'''
    raw = _osa(script)
    rows: List[Dict[str, str]] = []
    for entry in (raw or "").split(SEP):
        parts = entry.split(FSEP, 1)
        if len(parts) == 2:
            rows.append({"row": f"{parts[1]} | {parts[0]}"})
    return [{"source": "mail", "title": "Mail.app inbox", "url": "", "rows": rows}] if rows else []


def _capture_all_unix() -> List[Dict[str, Any]]:
    blocks = harvest_safari() + harvest_chrome() + harvest_mail()
    if not any(b.get("rows") for b in blocks):
        try:
            from local_sync_fallback import tab_fallback
            blocks = blocks + tab_fallback("safari") + tab_fallback("chrome")
        except Exception:
            pass
    return [b for b in blocks if b.get("rows")]


def _outbox_path() -> str:
    import os
    base = os.path.expanduser("~/Library/Application Support/Handl")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "outbox.jsonl")


def spool_block(block: Dict[str, Any]) -> None:
    try:
        with open(_outbox_path(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(block) + "\n")
    except OSError:
        pass


def drain_outbox(limit: int = 50) -> List[Dict[str, Any]]:
    path = _outbox_path()
    if not os.path.exists(path):
        return []
    import os as _os
    items = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    items.append(json.loads(line))
                except ValueError:
                    pass
    if len(items) > limit:
        keep, items = items[limit:], items[:limit]
        with open(path, "w", encoding="utf-8") as fh:
            for it in keep:
                fh.write(json.dumps(it) + "\n")
    else:
        open(path, "w", encoding="utf-8").close()
    return items


def push_to_handl(api_base: str, bearer: str = "", cookie: str = "") -> Dict[str, Any]:
    import os as _os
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
            spool_block(block)  # offline: retain locally until network returns
            results.append({"source": block.get("source"), "ok": False, "error": type(exc).__name__, "spooled": True})
    # send anything previously captured while offline
    for block in drain_outbox():
        payload = {
            "id": "browser_session",
            "source_url": block.get("url") or "",
            "source_title": block.get("title") or "",
            "rows": block.get("rows") or [],
            "captured_from": block.get("source"),
            "replayed": True,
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
                results.append({"source": "outbox", "ok": True, "imported": data.get("imported")})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            spool_block(block)
            results.append({"source": "outbox", "ok": False, "error": type(exc).__name__})
    return {"blocks": len(blocks), "imported": total, "results": results}


if __name__ == "__main__":
    import os
    import time

    api = os.environ.get("HANDL_API_BASE", "https://handl-os-production.up.railway.app")
    key = os.environ.get("HANDL_AGENT_API_KEY", "")
    interval = int(os.environ.get("HANDL_SYNC_INTERVAL", "120"))
    print(f"Handl OS desktop sync -> {api} (every {interval}s)")
    while True:
        try:
            print(json.dumps(push_to_handl(api, bearer=key)))
        except Exception as exc:
            print("sync error", exc)
        time.sleep(interval)



def _ps(script: str, timeout: int = 15) -> str:
    """Run PowerShell on Windows."""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=timeout,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def harvest_outlook_windows() -> List[Dict[str, Any]]:
    """Read open Outlook message subjects/senders via COM (Windows only)."""
    ps = r"""
$rows = @()
try {
  $ol = [Runtime.InteropServices.Marshal]::GetActiveObject('Outlook.Application')
  $ns = $ol.GetNamespace('MAPI')
  $inbox = $ns.GetDefaultFolder(6)
  $items = $inbox.Items
  $items.Sort('[ReceivedTime]', $true)
  $count = [Math]::Min($items.Count, 20)
  for ($i = 1; $i -le $count; $i++) {
    $m = $items.Item($i)
    $rows += (($m.SenderName + ' | ' + $m.Subject) -replace '[\r\n]+', ' ')
  }
} catch {}
$rows -join '|||||'
"""
    raw = _ps(ps)
    rows = [{"row": r.strip()} for r in (raw or "").split("|||||") if r.strip()]
    return [{"source": "outlook", "title": "Outlook inbox", "url": "", "rows": rows}] if rows else []


def harvest_chrome_tabs_windows() -> List[Dict[str, Any]]:
    """Read Chrome/Edge tab titles+URLs via UI Automation window titles (Windows)."""
    ps = r"""
Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Collections.Generic;
public class Win32Tabs {
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr extra);
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  public delegate bool EnumWindowsProc(IntPtr h, IntPtr extra);
  public static List<string> Titles() {
    var out = new List<string>();
    EnumWindows((h, e) => {
      if (!IsWindowVisible(h)) return true;
      var cls = new StringBuilder(256); GetClassName(h, cls, 256);
      if (cls.ToString() == "Chrome_WidgetWin_1" || cls.ToString() == "Chrome_WidgetWin_0") {
        var t = new StringBuilder(512); GetWindowText(h, t, 512);
        if (t.Length > 0) out.Add(t.ToString());
      }
      return true;
    }, IntPtr.Zero);
    return out;
  }
}
'@
[Win32Tabs]::Titles() -join '|||||'
"""
    raw = _ps(ps)
    rows = [{"row": t.strip() + " | (open window)"} for t in (raw or "").split("|||||") if t.strip()]
    return [{"source": "chrome", "title": "Browser windows", "url": "", "rows": rows}] if rows else []


def capture_all() -> List[Dict[str, Any]]:
    if os.name == "nt":
        blocks = harvest_outlook_windows() + harvest_chrome_tabs_windows()
    else:
        blocks = harvest_safari() + harvest_chrome() + harvest_mail()
        if not any(b.get("rows") for b in blocks):
            try:
                from local_sync_fallback import tab_fallback
                blocks = blocks + tab_fallback("safari") + tab_fallback("chrome")
            except Exception:
                pass
    return [b for b in blocks if b.get("rows")]
