"""Fallback OS capture when AppleScript JS is disabled + capability check."""

from typing import Any, Dict, List

from local_sync import FSEP, SEP, _osa

SAFARI_TABS = (
    "set outList to {}\n"
    "tell application \"Safari\"\n"
    "  try\n"
    "    repeat with i from 1 to (count of windows)\n"
    "      try\n"
    "        set w to window i\n"
    "        set tname to name of w\n"
    "        set turl to \"\"\n"
    "        try\n"
    "          set turl to URL of current tab of w\n"
    "        end try\n"
    "        set end of outList to tname & \"" + FSEP + "\" & turl\n"
    "      end try\n"
    "    end repeat\n"
    "  end try\n"
    "end tell\n"
    "set AppleScript's text item delimiters to \"" + SEP + "\"\n"
    "return outList as text"
)

CHROME_TABS = (
    "set outList to {}\n"
    "tell application \"Google Chrome\"\n"
    "  try\n"
    "    repeat with i from 1 to (count of windows)\n"
    "      try\n"
    "        set w to window i\n"
    "        set tname to title of active tab of w\n"
    "        set turl to URL of active tab of w\n"
    "        set end of outList to tname & \"" + FSEP + "\" & turl\n"
    "      end try\n"
    "    end repeat\n"
    "  end try\n"
    "end tell\n"
    "set AppleScript's text item delimiters to \"" + SEP + "\"\n"
    "return outList as text"
)


def tab_fallback(browser: str) -> List[Dict[str, Any]]:
    script = SAFARI_TABS if browser == "safari" else CHROME_TABS
    out = []
    for entry in _osa(script).split(SEP):
        parts = entry.split(FSEP, 1)
        if len(parts) == 2 and (parts[0] or parts[1]):
            out.append({
                "source": browser,
                "title": parts[0],
                "url": parts[1],
                "rows": [{"row": parts[0] + " | " + parts[1]}],
            })
    return out


def capability_check() -> Dict[str, str]:
    safari_js = "on" if _osa('tell application "Safari" to do JavaScript "1" in current tab of window 1').strip() == "1" else "off"
    chrome_js = "on" if _osa('tell application "Google Chrome" to execute active tab of window 1 javascript "1"').strip() == "1" else "off"
    return {
        "safari_js": safari_js,
        "chrome_js": chrome_js,
        "setup": "Safari Settings > Advanced > Show Develop menu, then Develop > Allow JavaScript from Apple Events. Chrome: View > Developer > Allow JavaScript from Apple Events.",
    }
