from datetime import datetime, timedelta, timezone

import pytest

import run_pipeline_source
import sync_court_opinions as courts
from sync_common import RunStats, UpstreamAPIError

START = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)


def stamp(seconds):
    return (START + timedelta(seconds=seconds)).isoformat()


def edits(count, step):
    return [{"id": i, "date_modified": stamp(i * step)} for i in range(1, count + 1)]


class Client:
    """Serve records like CourtListener: oldest change first, up to the page limit."""

    def __init__(self, clusters=(), opinions=()):
        self.records = {"clusters": list(clusters), "opinions": list(opinions)}

    def _read(self, name, modified_since, per_page, max_pages, filed_since=None):
        since = courts.parse_timestamp(modified_since)
        matching = [
            r for r in self.records[name]
            if courts.parse_timestamp(r["date_modified"]) >= since
            and (not filed_since or r.get("date_filed", "") >= filed_since)
        ]
        return matching[: per_page * max_pages]

    def clusters(self, _court, **kwargs):
        return self._read("clusters", **kwargs)

    def opinions(self, _court, **kwargs):
        return self._read("opinions", **kwargs)


@pytest.fixture
def written(monkeypatch):
    seen = {"clusters": [], "opinions": []}
    monkeypatch.setattr(courts, "court_id_for_remote_id", lambda *_a: "scotus")
    monkeypatch.setattr(courts, "newest_source_modified", lambda *_a: stamp(0))
    monkeypatch.setattr(courts, "upsert_cluster", lambda _db, _c, item: seen["clusters"].append(item["id"]))
    monkeypatch.setattr(courts, "sync_opinion", lambda _db, _cl, _c, item, **_k: seen["opinions"].append(item["id"]))
    return seen


def sync(client, cursors, **kwargs):
    return courts.sync_opinions_to_supabase(
        object(), client, per_page=20, max_pages=5, cursors=cursors, **kwargs
    )


def test_bulk_edit_larger_than_a_batch_does_not_trap_the_sync(written):
    # 250 edits within the 30-minute overlap: the old cursor re-read the first 100 forever.
    client = Client(clusters=edits(250, 1), opinions=edits(250, 1))
    cursors = {}
    for _ in range(3):
        sync(client, cursors)
    assert set(written["clusters"]) == set(written["opinions"]) == set(range(1, 251))


def test_overlap_returns_once_caught_up_and_never_moves_backwards(written):
    cursors = {"clusters": stamp(0), "opinions": stamp(0)}
    sync(Client(clusters=edits(3, 3600), opinions=edits(3, 60)), cursors)
    assert cursors["clusters"] == stamp(3 * 3600 - 1800)
    assert cursors["opinions"] == stamp(0)


def test_full_batch_at_one_timestamp_is_reported(written):
    with pytest.raises(UpstreamAPIError, match="did not advance past clusters"):
        sync(Client(clusters=edits(150, 0)), {"clusters": stamp(0), "opinions": stamp(0)})


def test_failed_record_is_retried_next_run(written, monkeypatch):
    def fail_on_three(_db, _court, item):
        if item["id"] == 3:
            raise RuntimeError("temporary")
        written["clusters"].append(item["id"])

    monkeypatch.setattr(courts, "upsert_cluster", fail_on_three)
    cursors = {"clusters": stamp(0), "opinions": stamp(0)}
    stats = sync(Client(clusters=edits(5, 60)), cursors)
    assert stats.failed == 1 and written["clusters"] == [1, 2]
    assert cursors["clusters"] == stamp(180)


def test_filing_date_filter_uses_courtlistener_parameters(monkeypatch):
    sent = []
    monkeypatch.setattr(courts, "iter_next_paginated_items", lambda *_a, params, **_k: sent.append(params) or [])
    client = courts.CourtListenerClient("secret", minimum_request_interval=0)
    for filed_since in ("2026-10-01", None):
        for read in (client.clusters, client.opinions):
            read("scotus", modified_since=stamp(0), per_page=20, max_pages=5, filed_since=filed_since)
    assert sent[0]["date_filed__gte"] == sent[1]["cluster__date_filed__gte"] == "2026-10-01"
    assert not any("filed" in key for params in sent[2:] for key in params)


class Database:
    def __init__(self):
        self.saved = None

    def table(self, _name):
        return self

    def update(self, row):
        self.saved = row["checkpoint"]
        return self

    def eq(self, *_a):
        return self

    def execute(self):
        return self


def test_pipeline_reads_new_cases_first_and_saves_both_positions(monkeypatch):
    monkeypatch.setenv("COURT_LISTENER_API_KEY", "secret")
    monkeypatch.setattr(courts, "starting_cursors", lambda _db: {"clusters": stamp(0), "opinions": stamp(0)})
    calls = []

    def fake_sync(_db, _client, *, cursors, filed_since, **_kwargs):
        calls.append((dict(cursors), filed_since))
        if filed_since is None:
            raise UpstreamAPIError("timed out")
        cursors["clusters"] = stamp(999)
        return RunStats()

    monkeypatch.setattr(courts, "sync_opinions_to_supabase", fake_sync)
    db = Database()
    with pytest.raises(UpstreamAPIError):
        run_pipeline_source.courtlistener(db, {})
    # New cases must not move the older backlog's starting point, and their progress is kept.
    assert calls[0][1] and calls[1] == ({"clusters": stamp(0), "opinions": stamp(0)}, None)
    assert db.saved["recent"]["clusters"] == stamp(999)
    assert db.saved["all"]["clusters"] == stamp(0)
