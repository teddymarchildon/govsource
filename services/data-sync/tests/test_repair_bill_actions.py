import json
import sys

import pytest
import repair_bill_actions as repair
import sync_bills_supabase
from sync_common import UpstreamAPIError

BILL = {"id": 7, "congress": 119, "type": "HR", "number": 6026, "bill_unique_id": "hr6026-119"}


def act(date, text, kind="Floor"):
    return {"date": date, "text": text, "type": kind}


OWN = [act("2025-11-12", "Introduced in House"), act("2025-11-17", "Referred to the Subcommittee.")]
OLD = [act("2023-10-24", "Introduced in House"), act("2023-10-25", "Referred to the House Committee.")]


def history(**by_congress):
    return lambda congress: by_congress.get(f"c{congress}", [])


def test_removes_only_actions_found_in_the_other_bill():
    stray = act("2020-05-01", "Nobody's action")
    older_wording = act("2025-11-13", "Hearings held.")
    plan = repair.plan_repair(
        BILL, OLD + OWN[:1] + [stray, older_wording], history(c119=OWN, c118=OLD)
    )
    assert [(a["date"], a["from_congress"]) for a in plan["wrong"]] == [
        ("2023-10-24", 118),
        ("2023-10-25", 118),
    ]
    assert [a["text"] for a in plan["unexplained"]] == ["Nobody's action", "Hearings held."]
    assert plan["missing"] == 1


def test_reworded_action_follows_others_from_the_same_congress():
    reworded = act("2023-05-01", "Considered as privileged matter. (consideration: CR H1: 2)")
    plan = repair.plan_repair(BILL, OLD + [reworded], history(c119=OWN, c118=OLD))
    assert plan["unexplained"] == []
    assert plan["wrong"][-1]["reworded"] and plan["wrong"][-1]["from_congress"] == 118
    # Without any traced action there is nothing to tie it to.
    alone = repair.plan_repair(BILL, [reworded], history(c119=OWN, c118=OLD))
    assert alone["wrong"] == [] and len(alone["unexplained"]) == 1


def test_reworded_late_signing_is_kept():
    bill = {**BILL, "congress": 118}
    signed = act("2025-01-05", "Signed by the President.")
    plan = repair.plan_repair(bill, OLD + OWN + [signed], history(c118=OLD, c119=OWN))
    assert [a["text"] for a in plan["unexplained"]] == ["Signed by the President."]
    assert len(plan["wrong"]) == len(OWN)


def test_finds_a_later_congress_action_on_an_older_bill():
    bill = {**BILL, "congress": 117}
    own = [act("2021-11-18", "Introduced in House")]
    plan = repair.plan_repair(bill, OLD, history(c117=own, c118=OLD))
    assert {a["from_congress"] for a in plan["wrong"]} == {118}


def test_signing_after_the_congress_ended_is_kept():
    bill = {**BILL, "congress": 118}
    signed = act("2025-01-05", "Became Public Law No: 118-273.", "BecameLaw")
    plan = repair.plan_repair(bill, OLD + [signed], history(c118=OLD + [signed], c119=OWN))
    assert plan["wrong"] == plan["unexplained"] == []


def test_late_signing_copied_to_a_newer_bill_is_traced_to_the_older_congress():
    signed = act("2025-01-05", "Became Public Law No: 118-273.")
    bill = {**BILL, "congress": 117}
    plan = repair.plan_repair(
        bill, [signed], history(c117=[act("2021-11-18", "Introduced in House")], c118=[signed])
    )
    assert [a["from_congress"] for a in plan["wrong"]] == [118]


def test_never_replaces_a_history_with_nothing():
    with pytest.raises(UpstreamAPIError):
        repair.plan_repair(BILL, OLD, history(c118=OLD))


class Result:
    def __init__(self, data):
        self.data = data


class Database:
    """Records writes; reads return whatever each table was given."""

    def __init__(self, **tables):
        self.tables, self.writes = tables, []

    def table(self, name):
        return Query(self, name)

    def rpc(self, name, args):
        self.writes.append((name, args))
        return self

    def execute(self):
        return Result([])


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.verb = db, name, "select"

    def delete(self):
        self.verb = "delete"
        return self

    def __getattr__(self, _):
        return lambda *args, **kwargs: self

    def execute(self):
        if self.verb == "delete":
            self.db.writes.append(("delete", self.name))
        return Result(self.db.tables.get(self.name, []))


@pytest.mark.parametrize("tracked", [False, True])
def test_repair_does_not_queue_an_untracked_bill_for_a_brief(tracked):
    db = Database(brief_source_change=[{"item_id": 7}] if tracked else [])
    stray = act("2020-05-01", "Nobody's action")
    repair.apply_repair(
        db, repair.plan_repair(BILL, OLD + [stray], history(c119=OWN, c118=OLD))
    )
    assert db.writes[0] == (
        "replace_bill_actions",
        {"p_bill_id": 7, "p_actions": OWN + [stray]},
    )
    assert db.writes[1:] == ([] if tracked else [("delete", "brief_source_change")])


@pytest.mark.parametrize("write", [False, True])
def test_writes_only_with_write(monkeypatch, capsys, tmp_path, write):
    db, backup = Database(bill_action=OLD), tmp_path / "before.jsonl"
    monkeypatch.setenv("CONGRESS_API_KEY", "test")
    monkeypatch.setattr(repair, "load_dotenv", lambda: None)
    monkeypatch.setattr(repair, "create_supabase_client", lambda: db)
    monkeypatch.setattr(repair, "find_candidates", lambda *a, **k: [{**BILL, "empty": False}])
    monkeypatch.setattr(
        repair, "fetch_bill_actions", lambda session, congress, *a: OWN if congress == 119 else OLD
    )
    monkeypatch.setattr(
        sys, "argv", ["repair", "--congress", "119"] + (["--write", "--backup", str(backup)] if write else [])
    )
    assert repair.main() == 0
    out = capsys.readouterr().out
    assert '"wrong": 2' in out
    assert ("DRY RUN" in out) is not write
    assert bool(db.writes) is write
    assert backup.exists() is write
    if write:
        assert json.loads(backup.read_text()) == {"bill_id": 7, "actions": OLD}


def test_write_requires_a_backup(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["repair", "--write"])
    with pytest.raises(SystemExit):
        repair.main()


def test_bill_sync_requests_actions_from_the_bills_own_congress(monkeypatch):
    """The sync once used the run's Congress, storing another bill's history."""
    requested = []

    class Client:
        def bill_detail(self, url):
            return {"bill": {"congress": 117, "type": "HR", "number": 6026, "title": "An old bill"}}

        def actions(self, *key):
            requested.append(key)
            return []

    monkeypatch.setattr(
        sync_bills_supabase, "upsert_preserving_missing", lambda *a: Result([{"id": 1}])
    )
    sync_bills_supabase.sync_bill(Database(), Client(), "https://example.test/any")
    assert requested == [(117, "HR", 6026)]
