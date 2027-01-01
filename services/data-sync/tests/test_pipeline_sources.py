from types import SimpleNamespace
import pytest
import run_pipeline_source as runner
import sync_bills_supabase
import sync_federal_register_docs
from datetime import datetime, timedelta, timezone


def test_reference_recovery_respects_live_lease_and_recovers_expired_worker():
    now=datetime(2026,9,10,tzinfo=timezone.utc)
    row={'status':'running','lease_until':'2026-09-11T00:00:00Z','last_success_at':None}
    assert not runner.reference_due(row,now)
    row['lease_until']='2026-09-09T00:00:00Z'
    assert runner.reference_due(row,now)
    row.update(status='success',last_success_at='2026-09-09T00:00:00Z')
    assert not runner.reference_due(row,now)
    row['last_success_at']='2026-09-01T00:00:00Z'
    assert runner.reference_due(row,now)


class DB:
    def __init__(self): self.updates=[]
    def table(self,*a):return self
    def update(self,data):self.updates.append(data.copy());return self
    def eq(self,*a):return self
    def execute(self):return SimpleNamespace(data=[])


def test_congress_checkpoint_is_frozen_and_saved_per_completed_page(monkeypatch):
    calls=[]
    pages=[{'bills':[{'url':'one'}],'pagination':{'next':'page2'}},{'bills':[{'url':'two'}],'pagination':{}}]
    monkeypatch.setattr(runner,'require_env',lambda name:'test')
    monkeypatch.setattr(sync_bills_supabase,'CongressClient',lambda key:SimpleNamespace(session=None))
    monkeypatch.setattr(sync_bills_supabase,'sync_bill',lambda *args:calls.append(args[-1]))
    monkeypatch.setattr(runner,'get_json',lambda *a,**kw:pages.pop(0))
    db=DB();cp={'since':'2026-09-01T00:00:00Z','until':'2026-09-02T00:00:00Z','offset':0}
    result=runner.congress(db,cp,datetime(2026,9,2,tzinfo=timezone.utc))
    assert calls==['one','two']
    assert result=={'windows':{'119':{'since':'2026-09-01T22:00:00Z','offset':0}}}
    assert db.updates[0]['checkpoint']['windows']['119']=={'since':'2026-09-01T00:00:00Z','until':'2026-09-02T00:00:00Z','offset':1}


def test_congress_failed_record_does_not_advance_checkpoint(monkeypatch):
    monkeypatch.setattr(runner,'require_env',lambda name:'test')
    monkeypatch.setattr(sync_bills_supabase,'CongressClient',lambda key:SimpleNamespace(session=None))
    monkeypatch.setattr(runner,'get_json',lambda *a,**kw:{'bills':[{'url':'broken'}],'pagination':{'next':'page2'}})
    def fail(*a):raise RuntimeError('incomplete source')
    monkeypatch.setattr(sync_bills_supabase,'sync_bill',fail)
    db=DB()
    with pytest.raises(RuntimeError):runner.congress(db,{})
    assert db.updates==[]


def test_federal_register_failure_does_not_skip_other_categories(monkeypatch):
    kinds=[]
    def sync(db,client,**kw):
        kinds.append(kw['document_type'])
        return SimpleNamespace(failed=int(kw['document_type']=='RULE'),fetched=200)
    monkeypatch.setattr(sync_federal_register_docs,'FederalRegisterClient',lambda:None)
    monkeypatch.setattr(sync_federal_register_docs,'sync_documents_to_supabase',sync)
    db=DB()
    with pytest.raises(RuntimeError):runner.federal_register(db,{},True)
    assert kinds==['PRESDOCU','RULE','PRORULE','NOTICE']
    pages=db.updates[-1]['checkpoint']['recovery_pages']
    assert pages['NOTICE']==3 and 'RULE' not in pages


def test_congress_upstream_failure_is_saved_and_later_records_continue(monkeypatch):
    from sync_common import UpstreamAPIError
    calls=[]
    monkeypatch.setattr(runner,'require_env',lambda name:'test')
    monkeypatch.setattr(sync_bills_supabase,'CongressClient',lambda key:SimpleNamespace(session=None))
    monkeypatch.setattr(runner,'get_json',lambda *a,**kw:{'bills':[{'url':'broken'},{'url':'good'}]})
    def sync(*args):
        calls.append(args[-1])
        if args[-1]=='broken': raise UpstreamAPIError('500 upstream')
        return {}
    monkeypatch.setattr(sync_bills_supabase,'sync_bill',sync)
    result=runner.congress(DB(),{})
    assert calls==['broken','good']
    window=next(iter(result['windows'].values()))
    assert window['offset']==0 and window['since']
    assert result['retry_bills']['broken']['attempts']==1


def test_congress_partial_record_is_retried_without_blocking_window(monkeypatch):
    monkeypatch.setattr(runner,'require_env',lambda name:'test')
    monkeypatch.setattr(sync_bills_supabase,'CongressClient',lambda key:SimpleNamespace(session=None))
    monkeypatch.setattr(runner,'get_json',lambda *a,**kw:{'bills':[{'url':'partial'}]})
    monkeypatch.setattr(sync_bills_supabase,'sync_bill',lambda *a:{'_missing_fields':['cosponsors']})
    result=runner.congress(DB(),{})
    assert 'cosponsors' in result['retry_bills']['partial']['error']


def test_courtlistener_timeouts_are_retried_and_each_attempt_is_reserved():
    import requests
    import run_pipeline_source

    reservations, sleeps = [], []
    attempts = iter([requests.ReadTimeout("slow"), requests.ReadTimeout("slow"), "ok"])

    def original_send(request, **kwargs):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    send = run_pipeline_source.ledger_send(
        original_send, lambda: reservations.append(1), retries=2, sleep=sleeps.append
    )
    assert send("request") == "ok"
    assert len(reservations) == 3
    assert sleeps == [30.0, 60.0]


def test_courtlistener_timeout_retries_are_bounded():
    import pytest
    import requests
    import run_pipeline_source

    reservations = []

    def original_send(request, **kwargs):
        raise requests.ReadTimeout("slow")

    send = run_pipeline_source.ledger_send(
        original_send, lambda: reservations.append(1), retries=1, sleep=lambda _: None
    )
    with pytest.raises(requests.ReadTimeout):
        send("request")
    assert len(reservations) == 2


def test_courtlistener_non_timeout_errors_are_not_retried():
    import pytest
    import requests
    import run_pipeline_source

    reservations = []

    def original_send(request, **kwargs):
        raise requests.ConnectionError("refused")

    send = run_pipeline_source.ledger_send(
        original_send, lambda: reservations.append(1), retries=2, sleep=lambda _: None
    )
    with pytest.raises(requests.ConnectionError):
        send("request")
    assert len(reservations) == 1


OPENING='2027-01-03T00:00:00Z'
LEGACY={'since':'2027-01-03T14:00:00Z','offset':0,'retry_bills':{}}


def congress_api(monkeypatch, listings, fail=None):
    """Serve {congress: [page, ...]} and record each listing request and synced bill."""
    requests,synced=[],[]
    monkeypatch.setattr(runner,'require_env',lambda name:'test')
    monkeypatch.setattr(sync_bills_supabase,'CongressClient',lambda key:SimpleNamespace(session=None))
    monkeypatch.setattr(sync_bills_supabase,'sync_bill',lambda *args:synced.append(args[-1]))
    def listing(session,url,params):
        number=url.rsplit('/',1)[1]
        requests.append((number,params['fromDateTime'],params['offset']))
        if number==fail: raise RuntimeError('listing failed')
        pages=listings.get(number) or [[]]
        rows=pages.pop(0)
        return {'bills':[{'url':u} for u in rows],'pagination':{'next':'more'} if pages else {}}
    monkeypatch.setattr(runner,'get_json',listing)
    return requests,synced


def test_congress_stays_on_the_119th_until_noon_eastern_on_january_3(monkeypatch):
    requests,_=congress_api(monkeypatch,{})
    result=runner.congress(DB(),LEGACY,datetime(2027,1,3,16,59,tzinfo=timezone.utc))
    assert requests==[('119','2027-01-03T14:00:00Z',0)] and list(result['windows'])==['119']


def test_new_congress_starts_at_opening_day_and_the_old_one_keeps_its_place(monkeypatch):
    requests,synced=congress_api(monkeypatch,{'120':[['hr1-120']],'119':[['signed-119']]})
    # Even when the first run after the changeover is weeks late.
    result=runner.congress(DB(),LEGACY,datetime(2027,1,25,tzinfo=timezone.utc))
    assert requests==[('120',OPENING,0),('119','2027-01-03T14:00:00Z',0)]
    assert synced==['hr1-120','signed-119']
    assert {k:v['since'] for k,v in result['windows'].items()}=={'120':'2027-01-24T22:00:00Z','119':'2027-01-24T22:00:00Z'}


def test_new_congress_without_bills_keeps_looking_from_opening_day(monkeypatch):
    congress_api(monkeypatch,{})
    result=runner.congress(DB(),LEGACY,datetime(2027,1,5,tzinfo=timezone.utc))
    assert result['windows']['120']=={'since':OPENING,'offset':0}
    assert result['windows']['119']['since']=='2027-01-04T22:00:00Z'


def test_old_congress_failure_keeps_new_congress_progress(monkeypatch):
    congress_api(monkeypatch,{'120':[['hr1-120']]},fail='119')
    db=DB()
    with pytest.raises(RuntimeError):runner.congress(db,LEGACY,datetime(2027,1,5,tzinfo=timezone.utc))
    windows=db.updates[-1]['checkpoint']['windows']
    assert windows['120']['since']=='2027-01-04T22:00:00Z' and windows['119']['since']=='2027-01-03T14:00:00Z'


def test_busy_new_congress_cannot_starve_the_old_one_and_resumes_its_page(monkeypatch):
    requests,_=congress_api(monkeypatch,{'120':[[f'b{i}'] for i in range(6)],'119':[['a'],['b'],['c']]})
    now=datetime(2027,1,5,tzinfo=timezone.utc)
    result=runner.congress(DB(),LEGACY,now)
    assert [r[0] for r in requests]==['120']*4+['119']*2
    assert result['windows']['120']=={'since':OPENING,'until':'2027-01-05T00:00:00Z','offset':4}
    requests.clear()
    runner.congress(DB(),result,now+timedelta(hours=2))
    assert requests[0]==('120',OPENING,4) and ('119','2027-01-03T14:00:00Z',2) in requests


def test_old_congress_is_dropped_after_its_paperwork_period(monkeypatch):
    requests,_=congress_api(monkeypatch,{})
    saved={'windows':{'120':{'since':'2027-07-10T00:00:00Z','offset':0},'119':{'since':'2027-07-01T00:00:00Z','offset':0}}}
    result=runner.congress(DB(),saved,datetime(2027,7,10,2,tzinfo=timezone.utc))
    assert [r[0] for r in requests]==['120'] and list(result['windows'])==['120']


def test_skipped_run_shows_a_warning_and_starts_no_work(monkeypatch, capsys):
    held = {'started_at': '2027-01-01T13:57:26+00:00', 'lease_until': '2027-01-01T14:32:26+00:00'}

    class HeldLock:
        def rpc(self, name, args):
            assert name == 'begin_brief_source_run', 'a skipped run must not touch the live lock'
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=False))
        def table(self, *a): return self
        def select(self, *a): return self
        def eq(self, *a): return self
        def single(self): return self
        def execute(self): return SimpleNamespace(data=held)
    monkeypatch.setattr(runner, 'create_supabase_client', HeldLock)
    monkeypatch.setattr(runner.subprocess, 'run', lambda *a, **kw: pytest.fail('started work without the lock'))
    monkeypatch.setattr(runner.sys, 'argv', ['run_pipeline_source.py', 'processor'])
    monkeypatch.setenv('BRIEF_PIPELINE_TRACKING', '1')
    assert runner.main() == 0
    out = capsys.readouterr().out
    assert out.startswith('::warning title=Run skipped::processor did no work')
    assert held['started_at'] in out and held['lease_until'] in out
