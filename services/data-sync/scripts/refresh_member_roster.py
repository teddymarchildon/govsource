#!/usr/bin/env python3
"""Reconcile who is in office with the official House Clerk and Senate rosters.

Dry run by default. ``--write`` applies the plan in one database transaction.
Members are never deleted; people who left are marked as no longer in office.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree

from dotenv import load_dotenv
from sync_common import (
    SyncError,
    build_http_session,
    create_supabase_client,
    download_bytes,
)

logger = logging.getLogger(__name__)

HOUSE_URL = "https://clerk.house.gov/xml/lists/MemberData.xml"
SENATE_URL = "https://www.senate.gov/general/contact_information/senators_cfm.xml"
OVERRIDES = Path(__file__).resolve().parents[1] / "data" / "member_service_overrides.json"

PARTIES = {"D": "Democrat", "R": "Republican", "I": "Independent", "ID": "Independent"}
CLERK_CAUSES = {"D": "died", "R": "resigned"}
# 435 representatives plus 6 delegates; the floors allow for vacancies while
# still rejecting a truncated file.
HOUSE_RANGE = (400, 441)
SENATE_RANGE = (90, 100)
TURNOVER = timedelta(days=60)
PUBLICATION_GRACE = timedelta(days=14)
MAX_DEPARTURES = 25
MAX_TURNOVER_DEPARTURES = 150


class RosterError(SyncError):
    """The rosters or the resulting plan are not safe to apply."""


class RosterNotReady(SyncError):
    """An official roster has not been published for the current Congress yet."""


@dataclass
class Departure:
    ended_on: date
    reason: Optional[str]


@dataclass
class House:
    congress: int
    seated: Dict[str, Dict[str, Any]]
    sworn: Dict[str, date]
    departures: Dict[str, Departure]
    state_names: Dict[str, str]


@dataclass
class Plan:
    updates: List[Dict[str, Any]] = field(default_factory=list)
    inserts: List[Dict[str, Any]] = field(default_factory=list)
    changes: List[Dict[str, Any]] = field(default_factory=list)

    def count(self, kind: str) -> int:
        return sum(change["kind"] == kind for change in self.changes)


def congress_start(congress: int) -> date:
    return date(1789 + (congress - 1) * 2, 1, 3)


def current_congress(now: datetime) -> int:
    """Congresses change at noon Eastern (17:00 UTC) on January 3 of odd years."""
    congress = (now.year - 1789) // 2 + 1
    start = datetime.combine(congress_start(congress), datetime.min.time(), timezone.utc)
    return congress if now >= start + timedelta(hours=17) else congress - 1


def _text(node: Any, path: str) -> str:
    return " ".join((node.findtext(path) or "").split())


def _date(value: str) -> Optional[date]:
    return datetime.strptime(value, "%Y%m%d").date() if value else None


def _parse_xml(content: bytes, label: str) -> Any:
    try:
        return ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise RosterError(f"{label} roster is not valid XML: {exc}") from exc


def _check_size(label: str, count: int, bounds: tuple) -> None:
    if not bounds[0] <= count <= bounds[1]:
        raise RosterError(f"{label} roster lists {count} members, expected {bounds[0]}-{bounds[1]}")


def parse_house(content: bytes) -> House:
    root = _parse_xml(content, "House")
    seated: Dict[str, Dict[str, Any]] = {}
    sworn: Dict[str, date] = {}
    departures: Dict[str, Departure] = {}
    state_names: Dict[str, str] = {}
    for node in root.iter("member"):
        info = node.find("member-info")
        if info is None:
            raise RosterError("House roster entry has no member-info")
        state = info.find("state")
        state_name = _text(info, "state/state-fullname")
        if state is None or not state_name:
            raise RosterError("House roster entry has no state")
        state_names[state.get("postal-code", "")] = state_name

        previous = node.find("predecessor-info")
        if previous is not None and _text(previous, "pred-memindex"):
            vacated = previous.find("pred-vacate-date")
            ended_on = _date(vacated.get("date", "")) if vacated is not None else None
            if ended_on:
                departures[_text(previous, "pred-memindex")] = Departure(
                    ended_on, CLERK_CAUSES.get(previous.get("cause", ""))
                )

        bioguide_id = _text(info, "bioguideID")
        if not bioguide_id:
            continue  # vacant seat
        if bioguide_id in seated:
            raise RosterError(f"House roster repeats {bioguide_id}")
        district = int(_text(node, "statedistrict")[2:])
        seated[bioguide_id] = {
            "bioguide_id": bioguide_id,
            "first_name": _text(info, "firstname"),
            "middle_name": _text(info, "middlename"),
            "last_name": _text(info, "lastname"),
            "suffix": _text(info, "suffix"),
            "full_name": _text(info, "official-name"),
            "party": PARTIES.get(_text(info, "party"), "Other"),
            "chamber": "house",
            "state": state_name,
            "district": str(district) if district else "",
        }
        oath = info.find("sworn-date")
        sworn_on = _date(oath.get("date", "")) if oath is not None else None
        if sworn_on:
            sworn[bioguide_id] = sworn_on
    _check_size("House", len(seated), HOUSE_RANGE)
    return House(int(_text(root, "title-info/congress-num")), seated, sworn, departures, state_names)


def parse_senate(content: bytes, state_names: Dict[str, str]) -> tuple:
    root = _parse_xml(content, "Senate")
    seated: Dict[str, Dict[str, Any]] = {}
    for node in root.iter("member"):
        bioguide_id = _text(node, "bioguide_id")
        if not bioguide_id or bioguide_id in seated:
            raise RosterError(f"Senate roster has a missing or repeated ID: {bioguide_id!r}")
        code = _text(node, "state")
        if code not in state_names:
            raise RosterError(f"Senate roster has an unknown state: {code!r}")
        first, last = _text(node, "first_name"), _text(node, "last_name")
        seated[bioguide_id] = {
            "bioguide_id": bioguide_id,
            "first_name": first,
            "middle_name": "",
            "last_name": last,
            "suffix": "",
            "full_name": f"{first} {last}",
            "party": PARTIES.get(_text(node, "party"), "Other"),
            "chamber": "senate",
            "state": state_names[code],
            "district": "",
        }
    _check_size("Senate", len(seated), SENATE_RANGE)
    updated = _text(root, "last_updated")
    try:
        return seated, date.fromisoformat(updated[:10])
    except ValueError as exc:
        raise RosterError(f"Senate roster has no usable update date: {updated!r}") from exc


def load_overrides(path: Path = OVERRIDES) -> Dict[str, Departure]:
    return {
        row["bioguide_id"]: Departure(date.fromisoformat(row["ended_on"]), row["reason"])
        for row in json.loads(path.read_text())
    }


def check_ready(congress: int, house_congress: int, senate_updated: date) -> None:
    """Wait for both chambers, or members changing chamber would look departed."""
    if house_congress != congress:
        raise RosterNotReady(f"House roster is for Congress {house_congress}, not {congress}")
    if senate_updated < congress_start(congress):
        raise RosterNotReady(f"Senate roster was last updated {senate_updated}")


def build_plan(
    members: List[Dict[str, Any]],
    terms: List[Dict[str, Any]],
    house: House,
    senate: Dict[str, Dict[str, Any]],
    overrides: Dict[str, Departure],
    now: datetime,
) -> Plan:
    congress = current_congress(now)
    start = congress_start(congress)
    in_turnover = now.date() < start + TURNOVER

    # A reviewed override beats a roster that has not caught up yet, unless the
    # person was sworn in again afterwards.
    seated = {
        bioguide_id: row
        for bioguide_id, row in {**house.seated, **senate}.items()
        if not (
            bioguide_id in overrides
            and start < overrides[bioguide_id].ended_on <= now.date()
            and house.sworn.get(bioguide_id, date.min) <= overrides[bioguide_id].ended_on
        )
    }
    # The Clerk also lists members-elect who declined a seat, dated to the day a
    # Congress opened. That is not a mid-term departure.
    departures = {
        bioguide_id: departure
        for bioguide_id, departure in house.departures.items()
        if departure.ended_on > congress_start(congress - 1) and departure.ended_on != start
    }
    departures.update(overrides)

    latest_congress: Dict[Any, int] = {}
    has_open_term = set()
    for term in terms:
        member_id = term["congressman_id"]
        latest_congress[member_id] = max(term["congress"], latest_congress.get(member_id, 0))
        if term["end_year"] is None:
            has_open_term.add(member_id)

    plan = Plan()

    def change(member: Dict[str, Any], kind: str, target: Dict[str, Any]) -> None:
        plan.updates.append({"id": member["id"], **target})
        plan.changes.append(
            {
                "kind": kind,
                "id": member["id"],
                "bioguide_id": member["bioguide_id"],
                "name": member["full_name"],
                "before": {key: member.get(key) for key in target},
                "after": target,
            }
        )

    known = set()
    for member in members:
        bioguide_id = member["bioguide_id"]
        known.add(bioguide_id)
        official = seated.get(bioguide_id)
        in_office = member["in_office"]
        target = {
            "in_office": in_office,
            "service_ended_on": member["service_ended_on"],
            "service_end_reason": member["service_end_reason"],
            "chamber": member["chamber"],
            "state": member["state"],
            "district": member["district"] or "",
        }
        before = dict(target)
        if official:
            target.update(
                in_office=True,
                service_ended_on=None,
                service_end_reason=None,
                **{key: official[key] for key in ("chamber", "state", "district")},
            )
            kind = "returned" if in_office is False else "confirmed" if in_office is None else "seat_changed"
        else:
            if in_office is None and (member["id"] not in latest_congress or member["id"] in has_open_term):
                continue  # Too little evidence: possibly sworn in before the roster lists them.
            target["in_office"] = False
            departure = departures.get(bioguide_id)
            if departure:
                target["service_ended_on"] = departure.ended_on.isoformat()
                target["service_end_reason"] = departure.reason
            elif in_office and in_turnover and latest_congress.get(member["id"], congress) < congress:
                target["service_ended_on"] = start.isoformat()
                target["service_end_reason"] = "term_ended"
            kind = "departed" if in_office else "former" if in_office is None else "details"
        if target != before:
            change(member, kind, target)

    for bioguide_id in sorted(set(seated) - known):
        row = seated[bioguide_id]
        plan.inserts.append(row)
        plan.changes.append(
            {"kind": "new", "bioguide_id": bioguide_id, "name": row["full_name"], "after": row}
        )
    return plan


def check_plan(plan: Plan, now: datetime, allow_large_change: bool = False) -> None:
    recent = now.date() < congress_start(current_congress(now)) + TURNOVER
    limit = MAX_TURNOVER_DEPARTURES if recent else MAX_DEPARTURES
    departed = plan.count("departed")
    if departed > limit and not allow_large_change:
        raise RosterError(
            f"Plan marks {departed} members as departed (limit {limit}); "
            "review the report, then rerun with --allow-large-change"
        )


def read_all(db: Any, table: str, columns: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    while True:
        page = db.table(table).select(columns).order("id").range(len(rows), len(rows) + 999).execute().data
        if not page:
            return rows
        rows.extend(page)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Apply the plan (default: dry run)")
    parser.add_argument("--allow-large-change", action="store_true")
    parser.add_argument("--report", type=Path, help="Write the full plan as JSON")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_dotenv()

    now = datetime.now(timezone.utc)
    congress = current_congress(now)
    session = build_http_session()
    house = parse_house(download_bytes(session, HOUSE_URL)[0])
    senate, senate_updated = parse_senate(download_bytes(session, SENATE_URL)[0], house.state_names)
    try:
        check_ready(congress, house.congress, senate_updated)
    except RosterNotReady as exc:
        logger.warning("Nothing changed; waiting for the new rosters: %s", exc)
        return 1 if now.date() > congress_start(congress) + PUBLICATION_GRACE else 0

    db = create_supabase_client()
    members = read_all(
        db,
        "congressman",
        "id,bioguide_id,full_name,chamber,state,district,in_office,service_ended_on,service_end_reason",
    )
    terms = read_all(db, "congressman_term", "id,congressman_id,congress,end_year")
    plan = build_plan(members, terms, house, senate, load_overrides(), now)

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"congress": congress, "changes": plan.changes}, indent=2) + "\n")
    for item in plan.changes:
        after = item["after"]
        logger.info(
            "%s: %s (%s) %s %s",
            item["kind"], item["name"], item["bioguide_id"],
            after.get("service_ended_on") or "", after.get("service_end_reason") or "",
        )
        if item["kind"] == "departed" and not after["service_ended_on"]:
            logger.warning("%s left without a published date; add one to %s", item["name"], OVERRIDES.name)
    check_plan(plan, now, args.allow_large_change)

    if not args.write:
        logger.info("Dry run: %d changes not applied", len(plan.changes))
        return 0
    if plan.changes:
        db.rpc("apply_member_roster", {"p_updates": plan.updates, "p_inserts": plan.inserts}).execute()
    logger.info("Applied %d changes", len(plan.changes))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SyncError as error:
        logger.error("%s", error)
        sys.exit(1)
