import json
from datetime import date, datetime, timezone

import pytest
import refresh_member_roster as roster
from refresh_member_roster import Departure, House, RosterError, RosterNotReady

BEFORE = datetime(2026, 12, 27, 18, tzinfo=timezone.utc)
AFTER = datetime(2027, 1, 4, 18, tzinfo=timezone.utc)


def official(bioguide_id, chamber="house", state="Georgia", district="13"):
    return {
        "bioguide_id": bioguide_id, "first_name": "A", "middle_name": "", "last_name": "B",
        "suffix": "", "full_name": "A B", "party": "Democrat", "chamber": chamber,
        "state": state, "district": district,
    }


def member(member_id, bioguide_id, in_office=True, **values):
    return {
        "id": member_id, "bioguide_id": bioguide_id, "full_name": bioguide_id, "chamber": "house",
        "state": "Georgia", "district": "13", "in_office": in_office,
        "service_ended_on": None, "service_end_reason": None, **values,
    }


def term(member_id, congress, end_year=None):
    return {"congressman_id": member_id, "congress": congress, "end_year": end_year}


def house(*rows, departures=None, sworn=None, congress=119):
    return House(congress, {row["bioguide_id"]: row for row in rows}, sworn or {}, departures or {}, {})


def plan(members, terms, house_roster, senate=(), overrides=None, now=BEFORE):
    return roster.build_plan(
        members, terms, house_roster, {row["bioguide_id"]: row for row in senate}, overrides or {}, now
    )


def test_congress_changes_at_noon_eastern_on_january_3():
    assert roster.current_congress(datetime(2027, 1, 3, 16, 59, tzinfo=timezone.utc)) == 119
    assert roster.current_congress(datetime(2027, 1, 3, 17, 0, tzinfo=timezone.utc)) == 120
    assert roster.current_congress(datetime(2028, 6, 1, tzinfo=timezone.utc)) == 120
    assert roster.congress_start(120) == date(2027, 1, 3)


def test_death_is_recorded_and_successor_added():
    result = plan(
        [member(202, "S001157")], [term(202, 119)],
        house(official("B001328"), departures={"S001157": Departure(date(2026, 4, 22), "died")}),
    )
    update, = result.updates
    assert update["id"] == 202 and update["in_office"] is False
    assert (update["service_ended_on"], update["service_end_reason"]) == ("2026-04-22", "died")
    assert [row["bioguide_id"] for row in result.inserts] == ["B001328"]


def test_dates_are_filled_in_for_members_already_marked_former():
    result = plan(
        [member(202, "S001157", in_office=False)], [term(202, 119, 2026)],
        house(departures={"S001157": Departure(date(2026, 4, 22), "died")}),
    )
    assert result.changes[0]["kind"] == "details"


def test_rerun_after_applying_changes_nothing():
    departed = member(202, "S001157", in_office=False, service_ended_on="2026-04-22", service_end_reason="died")
    result = plan(
        [departed, member(2, "B001328")], [term(202, 119, 2026), term(2, 119)],
        house(official("B001328"), departures={"S001157": Departure(date(2026, 4, 22), "died")}),
    )
    assert not result.changes


def test_house_member_who_moves_to_senate_stays_in_office():
    result = plan(
        [member(225, "H001082", state="Oklahoma", district="1")], [term(225, 119)],
        house(departures={"H001082": Departure(date(2026, 11, 27), "resigned")}),
        senate=[official("H001082", "senate", "Oklahoma", "")],
    )
    update, = result.updates
    assert update["in_office"] is True and update["service_ended_on"] is None
    assert (update["chamber"], update["district"]) == ("senate", "")
    assert not result.inserts


def test_override_beats_stale_roster_until_sworn_in_again():
    override = {"B000825": Departure(date(2026, 12, 21), "resigned")}
    members, terms = [member(269, "B000825")], [term(269, 119)]
    result = plan(members, terms, house(official("B000825")), overrides=override)
    assert result.changes[0]["kind"] == "departed" and not result.inserts
    again = house(official("B000825"), sworn={"B000825": date(2026, 12, 26)})
    assert not plan(members, terms, again, overrides=override).changes


def test_new_congress_ends_terms_and_keeps_returning_members():
    result = plan(
        [member(1, "LEAVING"), member(2, "STAYING"), member(3, "QUIT", in_office=False,
                                                          service_ended_on="2026-12-21", service_end_reason="resigned")],
        [term(1, 119), term(2, 119), term(3, 119)],
        house(official("STAYING", district="14"), official("NEW"), congress=120),
        overrides={"QUIT": Departure(date(2026, 12, 21), "resigned")}, now=AFTER,
    )
    by_id = {row["id"]: row for row in result.updates}
    assert set(by_id) == {1, 2}
    assert (by_id[1]["service_ended_on"], by_id[1]["service_end_reason"]) == ("2027-01-03", "term_ended")
    assert by_id[2]["in_office"] is True and by_id[2]["district"] == "14"
    assert [row["bioguide_id"] for row in result.inserts] == ["NEW"]


def test_returning_former_member_loses_end_date():
    row = member(1, "BACK", in_office=False, service_ended_on="2025-01-03", service_end_reason="term_ended")
    update, = plan([row], [term(1, 118, 2025)], house(official("BACK"))).updates
    assert update["in_office"] is True
    assert update["service_ended_on"] is None and update["service_end_reason"] is None


def test_unknown_members_are_marked_former_only_with_finished_terms():
    rows = [member(1, "OLD", in_office=None), member(2, "NOTERMS", in_office=None), member(3, "OPEN", in_office=None)]
    result = plan(rows, [term(1, 100, 1989), term(3, 119)], house())
    assert [change["bioguide_id"] for change in result.changes] == ["OLD"]


def test_departure_without_published_date_is_not_invented():
    update, = plan([member(1, "SENATOR")], [term(1, 119)], house()).updates
    assert update["in_office"] is False and update["service_ended_on"] is None


def test_member_elect_who_declined_seat_gets_no_date():
    declined = house(departures={"G000578": Departure(date(2025, 1, 3), "resigned")})
    assert not plan([member(1, "G000578", in_office=False)], [term(1, 118, 2024)], declined).changes


def test_waits_until_both_chambers_publish_the_new_congress():
    roster.check_ready(120, 120, date(2027, 1, 3))
    with pytest.raises(RosterNotReady):
        roster.check_ready(120, 119, date(2027, 1, 5))
    with pytest.raises(RosterNotReady):
        roster.check_ready(120, 120, date(2026, 12, 15))


def test_large_departures_are_refused_mid_congress_but_expected_in_january():
    result = plan([member(i, f"M{i}") for i in range(30)], [term(i, 119) for i in range(30)], house())
    with pytest.raises(RosterError, match="30 members"):
        roster.check_plan(result, BEFORE)
    roster.check_plan(result, AFTER)
    roster.check_plan(result, BEFORE, allow_large_change=True)


HOUSE_XML = """<MemberData><title-info><congress-num>119</congress-num></title-info><members>
<member><statedistrict>AK00</statedistrict><member-info><bioguideID>B001323</bioguideID>
<lastname>Begich</lastname><firstname>Nicholas</firstname><middlename>J.</middlename><suffix>III</suffix>
<official-name>Nicholas J. Begich III</official-name><party>R</party>
<state postal-code="AK"><state-fullname>Alaska</state-fullname></state><sworn-date date="20250103"/></member-info></member>
<member><statedistrict>CA34</statedistrict><member-info><bioguideID/>
<state postal-code="CA"><state-fullname>California</state-fullname></state><sworn-date date=""/></member-info>
<predecessor-info cause="R"><pred-memindex>G000585</pred-memindex><pred-vacate-date date="20261203"/></predecessor-info>
</member></members></MemberData>"""
SENATE_XML = """<contact_information><member><last_name>Murkowski</last_name><first_name>Lisa</first_name>
<party>R</party><state>AK</state><bioguide_id>M001153</bioguide_id></member>
<last_updated>2026-12-15T10:08-05:00</last_updated></contact_information>"""


def test_parses_rosters_vacancies_and_at_large_seats(monkeypatch):
    monkeypatch.setattr(roster, "HOUSE_RANGE", (1, 1))
    monkeypatch.setattr(roster, "SENATE_RANGE", (1, 1))
    parsed = roster.parse_house(HOUSE_XML.encode())
    assert parsed.congress == 119 and list(parsed.seated) == ["B001323"]
    assert parsed.seated["B001323"]["district"] == "" and parsed.seated["B001323"]["party"] == "Republican"
    assert parsed.sworn == {"B001323": date(2025, 1, 3)}
    assert parsed.departures == {"G000585": Departure(date(2026, 12, 3), "resigned")}
    senate, updated = roster.parse_senate(SENATE_XML.encode(), parsed.state_names)
    assert senate["M001153"]["state"] == "Alaska" and updated == date(2026, 12, 15)


def test_truncated_or_invalid_roster_is_rejected():
    with pytest.raises(RosterError, match="lists 1 members"):
        roster.parse_house(HOUSE_XML.encode())
    with pytest.raises(RosterError, match="not valid XML"):
        roster.parse_house(b"<html><body>Unavailable")


def test_override_file_is_valid():
    rows = json.loads(roster.OVERRIDES.read_text())
    assert len(roster.load_overrides()) == len(rows)
    assert all(row["reason"] in {"died", "resigned", "term_ended"} for row in rows)
    assert all(row["source"].startswith("https://") for row in rows)


def test_member_sync_fails_when_it_stops_before_the_last_page(monkeypatch):
    import sync_members_supabase as sync
    monkeypatch.setattr(sync, "load_dotenv", lambda: None)
    monkeypatch.setattr(sync, "require_env", lambda name: "key")
    monkeypatch.setattr(sync, "create_supabase_client", lambda: None)
    monkeypatch.setattr(sync, "sync_members_to_supabase", lambda *a, limit, offset: ([{}] * limit, limit, 0))
    monkeypatch.setattr("sys.argv", ["sync", "--limit", "-1", "--max-batches", "2"])
    assert sync.main() == 1
