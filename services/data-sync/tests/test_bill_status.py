import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import process_briefs
from bill_status import bill_outcome, dead_bill_reason, expiry_statement, ordinal
from brief_evidence import bill_status_text
from brief_prefilter import filter_queue, prefilter_reason

CASES = json.loads((Path(__file__).parent / "fixtures" / "bill_outcomes.json").read_text())
BEFORE = datetime(2027, 1, 3, 16, 59, tzinfo=timezone.utc)
AFTER = datetime(2027, 1, 3, 17, 0, tzinfo=timezone.utc)
BY_NAME = {case["name"]: case["bill"] for case in CASES}
DEAD = BY_NAME["introduced bill"]


@pytest.fixture
def after_changeover(monkeypatch):
    """Move the clock for callers that do not pass a time."""
    monkeypatch.setattr("bill_status.datetime", type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: AFTER)}))


def job(bill, **extra):
    return {"id": 1, "item_id": 2, "source_type": "bill", "item_type": "bill", "work": {}, "status": "pending",
            "source_revision": 1, "updated_at": "2027-01-01T00:00:00Z", "source_metadata": {"title": "A bill", **bill},
            "evidence": {"sources": [], "passages": [{"id": "p", "source_id": "s", "text": "Bill text."}]}, **extra}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_outcome_before_and_after_the_changeover(case):
    assert bill_outcome(case["bill"], BEFORE) == "open"
    assert bill_outcome(case["bill"], AFTER) == case["outcome"]
    assert bill_outcome({**case["bill"], "congress": 120}, AFTER) == "open"


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_only_dead_bills_are_skipped(case):
    assert dead_bill_reason(case["bill"], BEFORE) is None
    reason = dead_bill_reason(case["bill"], AFTER)
    assert bool(reason) == (case["outcome"] in ("expired", "vetoed"))


def test_cleared_bills_wait_for_a_signature_then_stop():
    bill = BY_NAME["waiting for a signature"]
    assert dead_bill_reason(bill, AFTER + timedelta(days=30)) is None
    assert "not enacted" in dead_bill_reason(bill, AFTER + timedelta(days=60))


def test_evidence_states_expiry_only_after_the_changeover():
    assert "Current status" not in bill_status_text(DEAD, BEFORE)
    text = bill_status_text(DEAD, AFTER)
    assert "Current status: Expired. The 119th Congress ended on January 3, 2027, before this bill cleared both chambers." in text
    assert "Current status" not in bill_status_text(BY_NAME["law"], AFTER)
    assert "Current status" not in bill_status_text(BY_NAME["waiting for a signature"], AFTER)
    assert "this resolution was adopted" in expiry_statement(BY_NAME["simple resolution left in committee"], AFTER)


def test_paid_work_on_an_expired_bill_stops_but_editor_requests_run():
    started = job(DEAD, work={"selection": {"important": True}})
    assert prefilter_reason(started, now=BEFORE) is None
    assert "119th Congress ended" in prefilter_reason(started, has_previous=True, now=AFTER)
    assert prefilter_reason(job(DEAD, manual_request_id=5), now=AFTER) is None


class Queue:
    """Answers the sweep's queries; every item already has a published brief."""

    def __init__(self, jobs):
        self.jobs, self.statuses, self.updated = jobs, None, []

    def table(self, name):
        queue = self

        class Query:
            payload = None

            def __getattr__(self, method):
                def chain(*args, **kwargs):
                    if method == "in_" and args[0] == "status":
                        queue.statuses = args[1]
                    if method == "update":
                        self.payload = args[0]
                    return self
                return chain

            def execute(self):
                if name == "brief":
                    return SimpleNamespace(data=[{"id": 9}])
                if self.payload:
                    queue.updated.append(self.payload)
                    return SimpleNamespace(data=[{}])
                jobs, queue.jobs = queue.jobs, []
                return SimpleNamespace(data=jobs)
        return Query()


def test_sweep_clears_expired_shortlisted_and_covered_bills(after_changeover):
    db = Queue([job(DEAD, status="shortlisted", work={"selection": {}}), job(BY_NAME["waiting for a signature"], id=2)])
    assert filter_queue(db, apply=True)["skipped"] == 1
    assert "shortlisted" in db.statuses
    assert db.updated[0]["status"] == "skipped"


def test_worker_never_pays_for_an_expired_bill(after_changeover, monkeypatch):
    finished = []
    monkeypatch.setattr(process_briefs, "complete", lambda db, job, token, status, reason, **kw: finished.append((status, reason)))
    def no_ai(*args):
        raise AssertionError("Expired bills must not spend AI budget")
    assert process_briefs.process(Queue([]), job(DEAD, work={"selection": {"important": True}}), "lease", ai_factory=no_ai) == "skipped"
    assert finished[0][0] == "skipped"


def test_requested_brief_on_an_expired_bill_is_told_to_say_so(after_changeover):
    class Stop(Exception):
        pass

    class Writer:
        def __init__(self, *args):
            pass

        def call(self, stage, instructions, *args, **kwargs):
            assert stage == "write"
            assert "119th Congress ended on January 3, 2027" in instructions
            assert "must not describe the measure as pending" in instructions
            raise Stop

    selection = {"important": True, "new_development": True, "reason": "r", "reader_question": "q",
                 "reader_value": "v", "explanation_plan": ["one", "two"]}
    work = {"prompt_version": process_briefs.PROMPT_VERSION, "selection": selection,
            "extracted": [{"passage_id": "p", "facts": [], "qualifications": []}]}
    db = Queue([])
    db.rpc = lambda *args: db.table("rpc")
    with pytest.raises(Stop):
        process_briefs.process(db, job(DEAD, manual_request_id=5, work=work), "lease", ai_factory=Writer)


def test_ordinals():
    assert [ordinal(n) for n in (111, 119, 120, 121, 122, 123)] == ["111th", "119th", "120th", "121st", "122nd", "123rd"]
