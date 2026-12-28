"""What happened to a bill or resolution once its Congress ended.

apps/web/utils/billStatus.ts applies the same rule on the site. Both are tested
against tests/fixtures/bill_outcomes.json, so change them together.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from refresh_member_roster import congress_start, current_congress

# A bill that cleared both chambers can reach the President weeks after Congress
# ends, and the President then has ten days, not counting Sundays, to sign it.
SIGNING_WINDOW = timedelta(days=45)

BECAME_LAW = re.compile(r"^(became (public|private) law|signed by president)", re.I)
VETOED = re.compile(r"^(vetoed by president|pocket vetoed)", re.I)
SENT_TO_PRESIDENT = re.compile(r"^(presented to president|cleared for white house)", re.I)
# Anchored, because "Motion to proceed ... agreed to in Senate", "Rule H. Res. 5
# passed House" and "Failed of passage/not agreed to in House" are not passage.
PASSED = {
    "house": re.compile(
        r"^((passed/agreed to in|passed|agreed to in) house\b|on passage passed\b"
        r"|on agreeing to the resolution(, as amended,?)? agreed to\b"
        r"|on motion to suspend the rules and (pass|agree to) .{0,80}?agreed to (by|without)\b)", re.I),
    "senate": re.compile(r"^(passed/agreed to in|passed|agreed to in) senate\b", re.I),
}
PASSED_TEXT = {
    chamber: re.compile(rf"^(engrossed in|agreed to|considered and passed) {chamber}\b", re.I)
    for chamber in PASSED
}
ENROLLED_TEXT = re.compile(r"^(enrolled|public law|private law)", re.I)
AMENDED = re.compile(r"\bamend(ed|ments?)\b", re.I)
HOUSE_AMENDMENT = re.compile(r"\bhouse amendments? to senate (bill|joint resolution|concurrent resolution)", re.I)
SETTLED = re.compile(
    r"^(?=resolving differences|on motion that the house|house |senate |pursuant to|conference report)"
    r".*\b(agreed to|concurred in)\b", re.I | re.S)
NOT_SETTLED = re.compile(r"\bfailed\b|amendments?,? with (an )?amendments?\b", re.I)


def ordinal(number: int) -> str:
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def _texts(rows: Any, key: str) -> List[str]:
    return [str(row.get(key) or "").strip() for row in rows or []]


def _own_action(action: Dict[str, Any], congress: int) -> bool:
    """Some records carry actions of another Congress's bill with the same number.

    After a Congress ends, only the President can still act on its bills.
    """
    day = str(action.get("date") or "")[:10]
    ended = congress_start(congress + 1)
    if not day or congress_start(congress).isoformat() <= day < ended.isoformat():
        return True
    text = str(action.get("text") or "").strip()
    return ended.isoformat() <= day < (ended + SIGNING_WINDOW).isoformat() and any(
        pattern.match(text) for pattern in (BECAME_LAW, VETOED, SENT_TO_PRESIDENT))


def _cleared(origin: str, actions: List[str], versions: List[str]) -> bool:
    """Both chambers approved the same text."""
    if any(ENROLLED_TEXT.match(v) for v in versions) or any(SENT_TO_PRESIDENT.match(a) for a in actions):
        return True
    for chamber in PASSED:
        if not (any(PASSED[chamber].match(a) for a in actions) or any(PASSED_TEXT[chamber].match(v) for v in versions)):
            return False
    second = "senate" if origin == "H" else "house"
    amended = any(PASSED[second].match(a) and AMENDED.search(re.sub(r"without amendment", "", a, flags=re.I))
                  for a in actions) or (second == "house" and any(HOUSE_AMENDMENT.search(a) for a in actions))
    return not amended or any(
        SETTLED.match(a) and re.search(r"amendment|conference report", a, re.I) and not NOT_SETTLED.search(a)
        for a in actions)


def bill_outcome(row: Dict[str, Any], now: Optional[datetime] = None) -> str:
    """law, vetoed, cleared, adopted, expired, unknown, or open for the current Congress."""
    congress = int(row.get("congress") or 0)
    if not congress or congress >= current_congress(now or datetime.now(timezone.utc)):
        return "open"
    actions = _texts([a for a in row.get("actions") or [] if _own_action(a, congress)], "text")
    versions = _texts(row.get("texts"), "type")
    kind = str(row.get("type") or "").upper()
    if row.get("law_enacted_date") or row.get("law_number") or any(BECAME_LAW.match(a) for a in actions):
        return "law"
    if any(VETOED.match(a) for a in actions):
        return "vetoed"
    if kind in ("HRES", "SRES"):
        chamber = "house" if kind == "HRES" else "senate"
        if any(PASSED[chamber].match(a) for a in actions) or any(PASSED_TEXT[chamber].match(v) for v in versions):
            return "adopted"
    elif _cleared(kind[:1], actions, versions):
        return "adopted" if kind.endswith("CONRES") else "cleared"
    # Older records can lack their action history, which proves nothing either way.
    incomplete = row.get("sync_pending") or "actions" in (row.get("sync_missing_fields") or [])
    return "unknown" if incomplete or not actions else "expired"


def congress_end(congress: int) -> str:
    end = congress_start(congress + 1)
    return f"{end:%B} {end.day}, {end.year}"


def expiry_statement(row: Dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
    """One plain sentence for the evidence text, or None if the bill did not expire."""
    if bill_outcome(row, now) != "expired":
        return None
    congress = int(row["congress"])
    kind = str(row.get("type") or "").upper()
    if kind in ("HRES", "SRES", "HCONRES", "SCONRES"):
        noun, end = "resolution", "was adopted. It can no longer be adopted"
    else:
        noun, end = ("joint resolution" if kind.endswith("JRES") else "bill",
                     "cleared both chambers. It can no longer become law")
    return (f"Expired. The {ordinal(congress)} Congress ended on {congress_end(congress)}, before this {noun} "
            f"{end} unless it is introduced again in a later Congress and approved.")


def dead_bill_reason(row: Dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
    """Why a bill from a finished Congress is not worth paid work, or None to keep it."""
    now = now or datetime.now(timezone.utc)
    outcome = bill_outcome(row, now)
    if outcome not in ("expired", "vetoed", "cleared"):
        return None
    congress = int(row["congress"])
    if outcome == "cleared":
        ended = datetime.combine(congress_start(congress + 1), datetime.min.time(), timezone.utc)
        if now < ended + SIGNING_WINDOW:
            return None
    detail = {"expired": "Expired", "vetoed": "Vetoed", "cleared": "Cleared both chambers but not enacted"}[outcome]
    return f"{detail}; the {ordinal(congress)} Congress ended on {congress_end(congress)}"
