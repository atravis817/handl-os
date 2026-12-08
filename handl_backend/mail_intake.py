"""Local macOS Mail/Outlook inbox intake via AppleScript (no API keys or IMAP)."""

import subprocess
from typing import Dict, List


APPLESCRIPT_MAIL = '''
tell application "Mail"
    set outList to {}
    set msgCount to count of messages of inbox
    if msgCount > 5 then set msgCount to 5
    repeat with i from 1 to msgCount
        set m to message i of inbox
        set end of outList to (subject of m) & "||" & (sender of m)
    end repeat
    return outList
end tell
'''


def fetch_local_inbox(limit: int = 5) -> Dict[str, object]:
    """Read recent inbox subjects/senders from local macOS Mail.app."""
    try:
        proc = subprocess.run(
            ["osascript", "-e", APPLESCRIPT_MAIL],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return {"status": "unavailable", "reason": proc.stderr.strip(), "messages": []}
        raw = proc.stdout.strip()
        if not raw:
            return {"status": "ok", "messages": []}
        messages: List[Dict[str, str]] = []
        for entry in raw.split(", ")[:limit]:
            parts = entry.split("||", 1)
            messages.append({
                "subject": parts[0].strip(),
                "sender": parts[1].strip() if len(parts) > 1 else "unknown",
            })
        return {"status": "ok", "messages": messages}
    except Exception as exc:
        return {"status": "error", "reason": str(exc), "messages": []}
