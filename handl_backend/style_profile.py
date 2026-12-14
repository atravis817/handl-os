"""Style learning: tone, sign-off, phrases, and timelines from approved/edited drafts.

Per-tenant style profile. Style is tone/structure only — it never invents or
overrides facts. Facts come from deal data + intake.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth_store import data_dir

# Words we treat as soft tone signals (no sentiment model needed).
TONE_CASUAL = ("hey", "hi there", "quick", "chat", "sounds good", "no worries", "figured")
TONE_FORMAL = ("dear", "regards", "sincerely", "please be advised", "pursuant", "kindly")
TONE_WARM = ("happy to", "glad", "excited", "love", "great news", "thank you", "thanks")
TIMELINE_RE = re.compile(
    r"\b(?:in|within|by)\s+(\d+)\s*(day|days|week|weeks|month|months)|\b(next week|tomorrow|this week)\b",
    re.I,
)
SIGNOFF_RE = re.compile(
    r"(?:^|\n)\s*(best(?: regards)?|thanks(?: again)?|thank you|cheers|talk soon|sincerely|"
    r"regards|looking forward|let me know|happy to help)[^\n]{0,40}",
    re.I,
)
GREETING_RE = re.compile(r"^\s*(hi|hello|hey|dear|good (?:morning|afternoon|evening))\b[^\n]{0,40}", re.I)


def _now() -> float:
    return time.time()


class StyleProfileStore:
    """Learn per-tenant writing style from human-approved or human-edited drafts."""

    def __init__(self, db_path: str = "") -> None:
        self.db_path = Path(db_path) if db_path else data_dir() / "handl.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS style_profiles (
                tenant_id TEXT PRIMARY KEY,
                profile_json TEXT NOT NULL,
                sample_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS style_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL,
                task_type TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'approved',
                draft_text TEXT NOT NULL,
                created_at REAL NOT NULL
            )"""
        )
        self._conn.commit()

    def learn_from_draft(
        self,
        tenant_id: str,
        draft_text: str,
        task_type: str = "",
        source: str = "approved",
    ) -> Dict[str, Any]:
        """Record one human-approved or human-edited draft and refresh the profile."""
        tid = (tenant_id or "").strip().lower()
        text = (draft_text or "").strip()
        if not tid or not text:
            raise ValueError("tenant_id and draft_text required")
        if source not in ("approved", "edited", "sent"):
            source = "approved"
        self._conn.execute(
            "INSERT INTO style_samples (tenant_id, task_type, source, draft_text, created_at) VALUES (?, ?, ?, ?, ?)",
            (tid, (task_type or "").strip(), source, text, _now()),
        )
        self._conn.commit()
        return self.refresh(tenant_id)

    def refresh(self, tenant_id: str) -> Dict[str, Any]:
        """Recompute the profile from stored samples (capped for cheap updates)."""
        tid = (tenant_id or "").strip().lower()
        rows = self._conn.execute(
            "SELECT draft_text, task_type, source FROM style_samples WHERE tenant_id = ? ORDER BY id DESC LIMIT 50",
            (tid,),
        ).fetchall()
        profile = build_profile_from_samples(rows)
        self._conn.execute(
            """INSERT INTO style_profiles (tenant_id, profile_json, sample_count, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(tenant_id) DO UPDATE SET
                 profile_json=excluded.profile_json, sample_count=excluded.sample_count, updated_at=excluded.updated_at""",
            (tid, json.dumps(profile, sort_keys=True), len(rows), _now()),
        )
        self._conn.commit()
        return {"profile": profile, "sample_count": len(rows)}

    def profile(self, tenant_id: str) -> Dict[str, Any]:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT profile_json, sample_count, updated_at FROM style_profiles WHERE tenant_id = ?",
            (tid,),
        ).fetchone()
        if not row:
            return default_profile()
        try:
            prof = json.loads(row[0] or "{}")
        except Exception:
            prof = default_profile()
        prof.setdefault("sample_count", int(row[1] or 0))
        return prof

    def sample_count(self, tenant_id: str) -> int:
        tid = (tenant_id or "").strip().lower()
        row = self._conn.execute(
            "SELECT COUNT(*) FROM style_samples WHERE tenant_id = ?", (tid,)
        ).fetchone()
        return int(row[0] or 0) if row else 0


def default_profile() -> Dict[str, Any]:
    return {
        "greeting": "",
        "sign_off": "",
        "tone": "neutral",
        "tone_scores": {"casual": 0, "formal": 0, "warm": 0},
        "common_phrases": [],
        "timelines": [],
        "sample_count": 0,
    }


def build_profile_from_samples(rows: List[Any]) -> Dict[str, Any]:
    """Aggregate tone/sign-off/phrases/timelines. Never stores customer PII."""
    greetings: Counter = Counter()
    signoffs: Counter = Counter()
    phrases: Counter = Counter()
    timelines: Counter = Counter()
    tone_scores = {"casual": 0, "formal": 0, "warm": 0}
    count = 0
    for row in rows or []:
        text = (row[0] if not isinstance(row, dict) else row.get("draft_text") or "")
        if not text:
            continue
        count += 1
        lowered = text.lower()
        g = GREETING_RE.search(text)
        if g:
            greetings[g.group(0).strip()[:40]] += 1
        s = SIGNOFF_RE.search(text)
        if s:
            signoffs[s.group(0).strip()[:40]] += 1
        for needle in TONE_CASUAL:
            if needle in lowered:
                tone_scores["casual"] += 1
        for needle in TONE_FORMAL:
            if needle in lowered:
                tone_scores["formal"] += 1
        for needle in TONE_WARM:
            if needle in lowered:
                tone_scores["warm"] += 1
        for m in TIMELINE_RE.finditer(text):
            timelines[(m.group(0) or "").strip().lower()] += 1
        # Common 3-grams (cheap phrase fingerprint; skip disclaimer-heavy tails).
        words = re.findall(r"[a-zA-Z']{3,}", lowered)
        for i in range(len(words) - 2):
            tri = " ".join(words[i : i + 3])
            if tri in ("subject to site", "estimates are preliminary", "sujetos a inspeccion"):
                continue
            phrases[tri] += 1

    if not count:
        return default_profile()
    # Soft max; most frequent wins.
    tone = "neutral"
    if tone_scores:
        best = max(tone_scores.items(), key=lambda kv: kv[1])
        if best[1] > 0:
            tone = best[0] if best[0] != "warm" else "warm"
            # Blend: if casual and warm both high, say casual-warm.
            ranked = sorted(tone_scores.items(), key=lambda kv: -kv[1])
            if ranked[0][1] > 0 and ranked[1][1] > 0 and ranked[0][0] != ranked[1][0]:
                if ranked[0][1] >= ranked[1][1] * 0.6:
                    tone = f"{ranked[1][0]}-{ranked[0][0]}" if ranked[0][1] < ranked[1][1] * 2 else ranked[0][0]
    return {
        "greeting": greetings.most_common(1)[0][0] if greetings else "",
        "sign_off": signoffs.most_common(1)[0][0] if signoffs else "",
        "tone": tone,
        "tone_scores": tone_scores,
        "common_phrases": [p for p, _ in phrases.most_common(8)],
        "timelines": [t for t, _ in timelines.most_common(5)],
        "sample_count": count,
    }


def apply_style(
    draft_text: str,
    profile: Optional[Dict[str, Any]],
    *,
    task_type: str = "",
) -> str:
    """Shape tone/structure from the profile. NEVER invents or replaces facts.

    If the draft already has a greeting/sign-off we leave it. Otherwise we may
    add the learned sign-off. Disclaimer text is never stripped or rewritten.
    """
    text = (draft_text or "")
    prof = profile or default_profile()
    if not text.strip():
        return text
    # Do not touch disclaimer-bearing tails; style is structural only.
    out = text
    has_signoff = bool(SIGNOFF_RE.search(out))
    sign_off = (prof.get("sign_off") or "").strip()
    if sign_off and not has_signoff:
        # Append the learned sign-off on its own line (no new facts).
        if not out.endswith("\n"):
            out = out.rstrip() + "\n"
        out = out + sign_off
    return out


def style_summary(profile: Optional[Dict[str, Any]]) -> str:
    """One-line owner-facing summary of what Handl learned about their voice."""
    prof = profile or default_profile()
    bits = []
    if prof.get("tone"):
        bits.append(f"tone {prof['tone']}")
    if prof.get("sign_off"):
        bits.append(f"sign-off “{prof['sign_off'][:24]}”")
    if prof.get("timelines"):
        bits.append(f"timelines {', '.join(prof['timelines'][:2])}")
    bits.append(f"{prof.get('sample_count', 0)} samples")
    return " · ".join(bits) if bits else "no style samples yet"
