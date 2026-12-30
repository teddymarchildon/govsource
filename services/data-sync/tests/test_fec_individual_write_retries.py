"""Database writes survive lost responses whether or not the first attempt committed."""
from types import SimpleNamespace

import httpx
import pytest
from postgrest.exceptions import APIError

import sync_fec_individuals as mod

FRESH = {'version': 1, 'phase': 'receipts', 'cursor': {}, 'fetched': 0, 'excluded': 0}
NEXT = {**FRESH, 'fetched': 1, 'min_amount': 1000, 'report_line_scope': 2}


def db_error(message, code='P0001'):
    return APIError({'message': message, 'code': code, 'hint': None, 'details': None})


class FakeDB:
    """Follows the SQL functions' token, lease and checkpoint rules."""

    def __init__(self):
        self.status, self.token, self.checkpoint = 'idle', None, FRESH
        self.records, self.published, self.calls = [], 0, []
        self.faults = {}  # function -> list of (error, committed)

    def rpc(self, name, args):
        return SimpleNamespace(execute=lambda: self.execute(name, args))

    def execute(self, name, args):
        self.calls.append(name)
        error, committed = self.faults[name].pop(0) if self.faults.get(name) else (None, True)
        data = self.apply(name, args) if committed else None
        if error:
            raise error
        return SimpleNamespace(data=data)

    def apply(self, name, args):
        owned = self.status == 'running' and self.token == args['p_token']
        if name == 'begin_fec_individual_sync':
            if self.status == 'running':
                raise db_error('Individual import already running')
            if args['p_restart'] or self.status in ('idle', 'success'):
                self.checkpoint, self.records = FRESH, []
            self.status, self.token = 'running', args['p_token']
            return self.checkpoint
        if name == 'publish_fec_individual_sync' and self.status == 'success' and self.token == args['p_token']:
            return len(self.records)
        if not owned:
            raise db_error('Individual import lease lost')
        if name == 'stage_fec_individual_page':
            if self.checkpoint != args['p_expected']:
                raise db_error('Individual checkpoint changed')
            self.records += args['p_records']
            self.checkpoint = args['p_checkpoint']
        elif name == 'publish_fec_individual_sync':
            self.published += 1
            self.status = 'success'
            return len(self.records)
        else:
            self.status = args['p_status']


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    waits = []
    monkeypatch.setattr(mod.time, 'sleep', waits.append)
    return waits


def open_store(db):
    return mod.IndividualStore(db, 2026, 'C00442921')


FAULTS = [(httpx.ReadTimeout('t'), True), (httpx.ReadTimeout('t'), False),
          (db_error('canceling statement due to statement timeout', '57014'), False)]


@pytest.mark.parametrize('fault', FAULTS)
@pytest.mark.parametrize('name', ['begin_fec_individual_sync', 'stage_fec_individual_page',
                                  'publish_fec_individual_sync'])
def test_import_completes_once_after_a_lost_response(name, fault):
    db = FakeDB()
    db.faults[name] = [fault]
    store = open_store(db)
    store.save([{'sub_id': '1'}], NEXT)
    assert store.publish() == 1
    assert db.records == [{'sub_id': '1'}] and db.published == 1


@pytest.mark.parametrize('fault', FAULTS)
def test_finish_releases_the_lease_after_a_lost_response(fault):
    db = FakeDB()
    store = open_store(db)
    db.faults['finish_fec_individual_sync'] = [fault]
    store.finish('partial', 'budget')
    assert db.status == 'partial'


def test_begin_retry_keeps_a_resumable_checkpoint():
    db = FakeDB()
    db.status, db.checkpoint, db.records = 'partial', NEXT, [{'sub_id': '1'}]
    db.faults['begin_fec_individual_sync'] = [(httpx.ReadTimeout('t'), True)]
    assert open_store(db).checkpoint == NEXT and db.records == [{'sub_id': '1'}]


@pytest.mark.parametrize('fault', [None, (httpx.ReadTimeout('t'), False)])
def test_another_workers_lease_is_never_taken(fault):
    db = FakeDB()
    db.status, db.token = 'running', 'another-worker'
    db.faults['begin_fec_individual_sync'] = [fault] if fault else []
    with pytest.raises(APIError, match='already running'):
        open_store(db)
    assert db.status == 'running' and db.token == 'another-worker'


@pytest.mark.parametrize('name,message', [('stage_fec_individual_page', 'Individual checkpoint changed'),
                                          ('finish_fec_individual_sync', 'Individual import lease lost')])
def test_conflict_without_a_lost_response_still_fails(name, message):
    db = FakeDB()
    store = open_store(db)
    db.faults[name] = [(db_error(message), False)]
    with pytest.raises(APIError, match=message):
        store.save([], NEXT) if name.startswith('stage') else store.finish('failed', 'x')
    assert db.calls.count(name) == 1


def test_lease_lost_after_a_timeout_is_not_a_saved_page():
    db = FakeDB()
    store = open_store(db)
    db.faults['stage_fec_individual_page'] = [(httpx.ReadTimeout('t'), False)]
    db.token = 'another-worker'
    with pytest.raises(APIError, match='lease lost'):
        store.save([{'sub_id': '1'}], NEXT)
    assert store.checkpoint == FRESH


def test_write_retries_are_bounded_within_the_lease(sleeps):
    db = FakeDB()
    store = open_store(db)
    db.faults['stage_fec_individual_page'] = [(httpx.ReadTimeout('t'), False)] * 9
    with pytest.raises(httpx.ReadTimeout):
        store.save([], NEXT)
    assert db.calls.count('stage_fec_individual_page') == 4
    assert sleeps == [5, 20, 45] and sum(sleeps) + 4 * 65 < 15 * 60
