#!/usr/bin/env python3
"""Repair bills whose stored actions belong to a same-numbered bill of another Congress.

Until August 2026 the bill sync listed bills from every Congress but requested each
one's actions from the Congress named on the command line. H.R. 6026 of the 119th could
receive the history of H.R. 6026 of the 118th, or no history when no such bill existed.

This is a dry run unless --write is given. An action is removed only when it is dated
outside the bill's own Congress, is absent from the bill's official history, and is
present in the official history of the same-numbered bill it came from. Congress.gov
sometimes rewords an action later, so once a bill has actions traced to another
Congress, its other actions from that Congress are removed too.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Set, Tuple

from dotenv import load_dotenv
from refresh_member_roster import congress_start
from sync_bill_actions_supabase import fetch_bill_actions
from sync_common import (
    UpstreamAPIError,
    build_http_session,
    create_supabase_client,
    error_status,
    require_env,
)

logger = logging.getLogger(__name__)
PAGE = 1000
# A Congress's last bills can be signed, and so gain actions, after the next one opens.
LATE_ACTION_DAYS = 60
FIELDS = "id,congress,type,number,bill_unique_id"

Key = Tuple[str, str]


def action_key(action: Dict[str, Any]) -> Key:
    return str(action["date"])[:10], " ".join(str(action["text"]).split())


def outside_congress(day: str, congress: int) -> bool:
    """True when a date is not within the Congress, counting its closing day as outside."""
    when = date.fromisoformat(day)
    return not congress_start(congress) <= when < congress_start(congress + 1)


def source_congresses(day: str) -> List[int]:
    """The Congresses whose bills could have an action on this date."""
    when = date.fromisoformat(day)
    congress = (when.year - 1789) // 2 + 1
    if when < congress_start(congress):
        congress -= 1
    late = when < congress_start(congress) + timedelta(days=LATE_ACTION_DAYS)
    return [congress, congress - 1] if late else [congress]


def reworded_origin(day: str, congress: int, traced: Set[int]) -> Any:
    """The already-traced Congress this unmatched action must come from, if any."""
    ended = congress_start(congress + 1)
    if not outside_congress(day, congress) or (
        # The bill's own late signing could be reworded too.
        ended <= date.fromisoformat(day) < ended + timedelta(days=LATE_ACTION_DAYS)
    ):
        return None
    return next((c for c in source_congresses(day) if c in traced), None)


def plan_repair(
    bill: Dict[str, Any], stored: List[Dict[str, Any]], history: Any
) -> Dict[str, Any]:
    """Compare a bill's stored actions with official ones; history(congress) returns those."""
    congress = int(bill["congress"])
    official = history(congress)
    if not official:
        # Every bill has at least an introduction; never replace a history with nothing.
        raise UpstreamAPIError("Congress.gov returned no actions")
    own: Set[Key] = {action_key(a) for a in official}
    wrong, unexplained = [], []
    for action in stored:
        key = action_key(action)
        if key in own:
            continue
        origin = None
        if outside_congress(key[0], congress):
            origin = next(
                (
                    c
                    for c in source_congresses(key[0])
                    if c != congress and key in {action_key(a) for a in history(c)}
                ),
                None,
            )
        (wrong if origin else unexplained).append({**action, "from_congress": origin})
    traced = {a["from_congress"] for a in wrong}
    for action in list(unexplained):
        origin = reworded_origin(action_key(action)[0], congress, traced)
        if origin:
            unexplained.remove(action)
            wrong.append({**action, "from_congress": origin, "reworded": True})
    have = {action_key(a) for a in stored}
    return {
        "bill": bill,
        "stored": stored,
        "official": official,
        "wrong": wrong,
        "unexplained": unexplained,
        "missing": len(own - have),
    }


def fetch_all(query: Any) -> List[Dict[str, Any]]:
    """Read every page; query(start, end) returns one executed range."""
    rows: List[Dict[str, Any]] = []
    while True:
        page = query(len(rows), len(rows) + PAGE - 1).data or []
        rows += page
        if len(page) < PAGE:
            return rows


def find_candidates(
    supabase: Any, congresses: Iterable[int], *, include_empty: bool
) -> List[Dict[str, Any]]:
    """Bills holding an action dated outside their Congress, and optionally with none at all."""
    found: Dict[int, Dict[str, Any]] = {}
    for congress in congresses:
        first, after = congress_start(congress), congress_start(congress + 1)
        outside = f"date.lt.{first},date.gte.{after}"
        for row in fetch_all(
            lambda a, b: supabase.table("bill_action")
            .select(f"id,bill!inner({FIELDS})")
            .eq("bill.congress", congress)
            .or_(outside)
            .order("id")
            .range(a, b)
            .execute()
        ):
            found[row["bill"]["id"]] = {**row["bill"], "empty": False}
        if include_empty:
            for row in fetch_all(
                lambda a, b: supabase.table("bill")
                .select(f"{FIELDS},bill_action(id)")
                .eq("congress", congress)
                .is_("bill_action", "null")
                .order("id")
                .range(a, b)
                .execute()
            ):
                row.pop("bill_action", None)
                found[row["id"]] = {**row, "empty": True}
    return sorted(found.values(), key=lambda b: (-b["congress"], b["id"]))


def stored_actions(supabase: Any, bill_id: int) -> List[Dict[str, Any]]:
    return fetch_all(
        lambda a, b: supabase.table("bill_action")
        .select("id,date,text,type")
        .eq("bill_id", bill_id)
        .order("id")
        .range(a, b)
        .execute()
    )


def apply_repair(supabase: Any, plan: Dict[str, Any]) -> None:
    """Store the official history without queueing an untracked old bill for a brief."""
    bill_id = plan["bill"]["id"]

    def tracking() -> Any:
        return (
            supabase.table("brief_source_change")
            .select("item_id")
            .eq("item_type", "bill")
            .eq("item_id", bill_id)
        )

    tracked = bool(tracking().execute().data)
    # Keep anything we cannot attribute to another bill beside the official history.
    actions = plan["official"] + [
        {k: a.get(k) or "" for k in ("date", "text", "type")}
        for a in plan["unexplained"]
    ]
    supabase.rpc(
        "replace_bill_actions", {"p_bill_id": bill_id, "p_actions": actions}
    ).execute()
    if not tracked:
        # The bill_action trigger marks the bill as changed, which would send thousands of
        # bills from past Congresses to the brief pipeline.
        supabase.table("brief_source_change").delete().eq("item_type", "bill").eq(
            "item_id", bill_id
        ).execute()


class Histories:
    """Official actions by bill, fetched once and shared between same-numbered bills."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self.saved: Dict[Tuple[int, str, int], List[Dict[str, Any]]] = {}

    def get(self, congress: int, kind: str, number: int) -> List[Dict[str, Any]]:
        key = (congress, kind.lower(), number)
        if key not in self.saved:
            try:
                self.saved[key] = fetch_bill_actions(self.session, *key)
            except UpstreamAPIError as exc:
                if error_status(exc) != 404:
                    raise
                self.saved[key] = []
        return self.saved[key]


def summarize(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    totals: Dict[int, Counter] = {}
    for r in results:
        t = totals.setdefault(r["congress"], Counter())
        t["checked"] += 1
        t["failed"] += bool(r.get("error"))
        t["bills_with_wrong_actions"] += bool(r["wrong"])
        t["bills_without_actions"] += r["empty"]
        for field in ("wrong", "missing", "unexplained"):
            t[field] += r[field]
    columns = (
        "checked",
        "bills_with_wrong_actions",
        "bills_without_actions",
        "wrong",
        "missing",
        "unexplained",
        "failed",
    )
    return [
        {"congress": c, **{k: totals[c][k] for k in columns}}
        for c in sorted(totals, reverse=True)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--congress", type=int, action="append", help="Default: all")
    parser.add_argument("--limit", type=int, help="Check at most this many bills")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--skip-empty", action="store_true", help="Leave bills with no actions alone"
    )
    parser.add_argument("--report", help="Write per-bill results to this JSON file")
    parser.add_argument(
        "--write", action="store_true", help="Write the repair (default: dry run)"
    )
    parser.add_argument(
        "--backup",
        help="Required with --write: file to append each bill's current actions to first",
    )
    args = parser.parse_args()
    if args.write and not args.backup:
        parser.error("--write requires --backup")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    # Each request URL is otherwise logged once per bill.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load_dotenv()
    try:
        session = build_http_session(headers={"X-API-Key": require_env("CONGRESS_API_KEY")})
        supabase = create_supabase_client()
    except Exception as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if args.congress:
        congresses = sorted(set(args.congress), reverse=True)
    else:
        newest = (
            supabase.table("bill").select("congress").order("congress", desc=True).limit(1)
        ).execute().data
        congresses = list(range(newest[0]["congress"], 0, -1)) if newest else []
    bills = find_candidates(supabase, congresses, include_empty=not args.skip_empty)
    bills = bills[: args.limit]
    histories = Histories(session)
    local = threading.local()
    backup_lock = threading.Lock()

    def back_up(plan: Dict[str, Any]) -> None:
        line = {"bill_id": plan["bill"]["id"], "actions": plan["stored"]}
        with backup_lock, open(args.backup, "a") as handle:
            handle.write(json.dumps(line) + "\n")

    def check(bill: Dict[str, Any]) -> Dict[str, Any]:
        # Supabase clients are not documented as thread-safe, so each worker has its own.
        if not hasattr(local, "db"):
            local.db = create_supabase_client()
        result = {k: bill[k] for k in ("id", "bill_unique_id", "congress", "empty")}
        result.update(wrong=0, missing=0, unexplained=0)
        if bill["empty"] and not args.write:
            return result  # Nothing stored to compare; the count is the finding.
        try:
            plan = plan_repair(
                bill,
                stored_actions(local.db, bill["id"]),
                lambda c: histories.get(c, bill["type"], int(bill["number"])),
            )
            result.update(
                wrong=len(plan["wrong"]),
                missing=plan["missing"],
                unexplained=len(plan["unexplained"]),
                from_congresses=sorted({a["from_congress"] for a in plan["wrong"]}),
                unexplained_actions=plan["unexplained"],
            )
            if args.write and (plan["wrong"] or (bill["empty"] and plan["missing"])):
                back_up(plan)
                apply_repair(local.db, plan)
                result["repaired"] = True
        except Exception as exc:
            result["error"] = str(exc)[:500]
            logger.warning("%s: %s", bill["bill_unique_id"], exc)
        return result

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        results = []
        for result in pool.map(check, bills):
            results.append(result)
            if len(results) % 250 == 0:
                print(f"{len(results)}/{len(bills)} bills", file=sys.stderr, flush=True)

    if args.report:
        with open(args.report, "w") as handle:
            json.dump(results, handle, indent=1)
    print("WRITTEN" if args.write else "DRY RUN: nothing was changed")
    for row in summarize(results):
        print(json.dumps(row))
    print("repaired:", sum(bool(r.get("repaired")) for r in results))
    return 1 if any(r.get("error") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
