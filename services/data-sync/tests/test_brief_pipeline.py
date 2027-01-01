from copy import deepcopy
from types import SimpleNamespace
import pytest
from brief_evidence import chunks, build_packet, EvidenceUnavailable, fingerprint
from process_briefs import citation_errors, validate_draft, verification_passes, draft_claims, process, publish_ready
from check_brief_pipeline import backlog_warnings, problems
from brief_ai import PROMPT_VERSION
from brief_editorial import QUALITY_CHECKS

TEXT='The proposed rule would require annual reporting for large operators. Comments close on October 1, 2026. Small operators are exempt.'
BLOCKED='Request Access\nYour request has been flagged as potentially automated. Please complete the CAPTCHA. ' * 3
PASSAGE={'id':'s1','source_id':'source_1','text':TEXT}


def claim(text='The agency proposes annual reporting.'):
    return {'text':text,'evidence':[{'passage_id':'s1','quote':TEXT}]}


def draft():
    return {'title':claim('Agency proposes annual reporting'), 'dek':claim(), 'points':[claim(),claim('Comments close on October 1, 2026.'),claim('Small operators are exempt.')], 'context':claim('The proposed rule applies to large operators; small operators are exempt.'),'policy_areas':['Government']}


def report(d):
    return {'passed':True,'factually_accurate':True,'status_correct':True,'material_omissions':[],'issues':[],
            'editorial_quality':dict(passed=True,issues=[],**{k:True for k in QUALITY_CHECKS}),
            'claims':[{'field':k,'supported':True,'reason':'Supported'} for k,v in draft_claims(d).items() if v['text']]}


def test_chunks_preserve_entire_source_including_final_exception():
    text=('A long section.\n'*4000)+'FINAL EXCEPTION: small operators are exempt.'
    assert ''.join(chunks(text))==text
    assert 'FINAL EXCEPTION' in chunks(text)[-1]


def stored_files(files):
    return SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket:
        SimpleNamespace(download=lambda path: files[path].encode())))


def test_stored_access_page_falls_back_to_document_text():
    from brief_evidence import read_text
    db=stored_files({'blocked':BLOCKED,'document':TEXT})
    assert ' '.join(read_text(db,[('agency-docs','blocked',True),('agency-docs','document',True)]).split())==TEXT


def test_all_stored_formats_blocked_requires_source_recovery():
    from brief_evidence import read_text, EvidenceReviewRequired
    with pytest.raises(EvidenceReviewRequired,match='access-blocking'):
        read_text(stored_files({'blocked':BLOCKED}),[('agency-docs','blocked',True)])


def test_agency_packet_prefers_stored_xml_body():
    row={'id':1,'title':'Reporting','remote_document_number':'2026-12345',
         'xml_file_path':'document','html_file_path':'blocked','type':'Rule'}
    packet=build_packet(stored_files({'document':f'<P>{TEXT}</P>','blocked':BLOCKED}), 'agency_document',row)
    assert ' '.join(packet['passages'][0]['text'].split())==TEXT


def test_legitimate_document_can_discuss_captcha():
    from brief_evidence import is_access_page
    assert not is_access_page('The proposed accessibility rule discusses CAPTCHA and automated scraping requirements.')


def test_cached_blocked_job_is_withheld_before_any_ai_call():
    j=job();j['evidence']['passages']=[{**PASSAGE,'text':BLOCKED}]
    def unexpected_ai(*args):
        raise AssertionError('Blocked evidence must not reach AI')
    db=DB()
    assert process(db,j,'lease',ai_factory=unexpected_ai)=='withheld'
    assert db.calls[0][1]['p_status']=='withheld'


def test_exact_quotes_and_numbers_are_checked():
    assert citation_errors(claim(),[PASSAGE])==[]
    bad=claim('The rule costs 900 million dollars.')
    assert any('Unsupported number' in e for e in citation_errors(bad,[PASSAGE]))
    bad=claim();bad['evidence'][0]['quote']='Invented quotation.'
    assert citation_errors(bad,[PASSAGE])


def test_selection_receives_full_evidence_not_just_notice_metadata():
    class EvidenceAI(FakeAI):
        def call(self,stage,instructions,payload,*args,**kwargs):
            if stage=='selection':
                assert payload['passages']==[PASSAGE]
                assert payload['previous_coverage']==[]
            return super().call(stage,instructions,payload,*args,**kwargs)
    assert process(DB(),job(),'lease',ai_factory=EvidenceAI)=='verified'


def test_targeted_extraction_repair_preserves_valid_facts_and_qualifications():
    valid=claim('Small operators are exempt.')
    bad=claim();bad['evidence'][0]['quote']='Invented quotation.'
    class TargetedAI(FakeAI):
        def call(self,stage,instructions,payload,*args,**kwargs):
            result=super().call(stage,instructions,payload,*args,**kwargs)
            if stage=='extract' and self.stages.count('extract')==1:
                return {'facts':[valid,bad], 'qualifications':['Original exception']}
            if stage=='extract':
                assert payload['repair_fact_indexes']==[1]
                return {'facts':[claim()], 'qualifications':['Repair qualification']}
            if stage=='write':
                facts=payload['evidence'][0]
                assert facts['facts']==[valid,claim()]
                assert facts['qualifications']==['Original exception','Repair qualification']
            return result
    assert process(DB(),job(),'lease',ai_factory=TargetedAI)=='verified'


def test_repair_cannot_silently_drop_an_invalid_fact():
    class DroppingAI(FakeAI):
        def call(self,stage,*args,**kwargs):
            result=super().call(stage,*args,**kwargs)
            if stage=='extract':
                if self.stages.count('extract')==1:
                    result['facts'][0]['evidence'][0]['quote']='Invented quotation.'
                else:
                    result['facts']=[]
            return result
    ai=DroppingAI(None,None)
    assert process(DB(),job(),'lease',ai_factory=lambda *args:ai)=='withheld'
    assert 'write' not in ai.stages


def test_repair_hints_preserve_literal_markers_without_accepting_bad_quotes():
    from process_briefs import literal_source_hints
    source='The Secretary shall consult the Department of Agriculture,\n[[Page 140 STAT. 1060]]\nDepartment of Defense, and the Coast Guard.'
    c=claim();c['evidence'][0]['quote']=source.replace('\n[[Page 140 STAT. 1060]]\n',' ')
    passages=[{**PASSAGE,'text':source}]
    hints=literal_source_hints({'fact_1':c},passages)
    assert hints['fact_1'][0]['original_source_excerpt']==source
    assert citation_errors(c,passages)  # A nearby source match is never approval.


def test_draft_repair_receives_previous_draft_and_literal_source():
    class RepairDraftAI(FakeAI):
        def call(self,stage,instructions,payload,*args,**kwargs):
            result=super().call(stage,instructions,payload,*args,**kwargs)
            if stage=='write' and self.stages.count('write')==1:
                result['title']['evidence'][0]['quote']=TEXT.replace('proposed','final')
            elif stage=='write':
                assert payload['previous_draft']['title']['evidence'][0]['quote']==TEXT.replace('proposed','final')
                assert payload['literal_source_hints']['title'][0]['original_source_excerpt']==TEXT
            return result
    assert process(DB(),job(),'lease',ai_factory=RepairDraftAI)=='verified'


def test_wrapped_quote_is_restored_to_literal_source_without_changing_words():
    text='The agency requires\n    annual reporting for large operators.'
    c=claim();c['evidence'][0]['quote']='The agency requires annual reporting for large operators.'
    assert citation_errors(c,[{**PASSAGE,'text':text}])==[]
    assert c['evidence'][0]['quote']==text
    c['evidence'][0]['quote']='The agency requires annual reporting for small operators.'
    assert citation_errors(c,[{**PASSAGE,'text':text}])
    c['evidence'][0]={'passage_id':'wrong','quote':text}
    assert citation_errors(c,[{**PASSAGE,'text':text}])


@pytest.mark.parametrize('source,copied',[
    ('Based on a two-\nyear average price of $1.93 per pound.',
     'Based on a two-year average price of $1.93 per pound.'),
    ('Specifically, proposed 19 CFR 123.101 requires notice.',
     'Proposed 19 CFR 123.101 requires notice.'),
    ('The CAM Proposal would change the requirement.',
     'the CAM Proposal would change the requirement.'),
    ("``(2) Amount.--The agency shall pay 50 percent.''.",
     '"(2) Amount.--The agency shall pay 50 percent."'),
])
def test_typesetting_recovery_stores_exact_source(source,copied):
    c=claim('The agency describes a requirement.')
    c['evidence'][0]['quote']=copied
    assert citation_errors(c,[{**PASSAGE,'text':source}])==[]
    assert c['evidence'][0]['quote'] in source


@pytest.mark.parametrize('copied',[
    'The agency shall pay 60 percent.',
    'The agency shall not pay 50 percent.',
    'The agency ... pay 50 percent.',
    'The agency shall pay 50 percent. Small firms are exempt.',
])
def test_typesetting_recovery_never_changes_substantive_content(copied):
    c=claim();c['evidence'][0]['quote']=copied
    assert citation_errors(c,[{**PASSAGE,'text':'The agency shall pay 50 percent.'}])


def test_wrong_section_can_resolve_only_to_unique_literal_match_in_same_document():
    c=claim()
    passages=[{**PASSAGE,'text':'An unrelated introduction to the same document.'},
              {**PASSAGE,'id':'s2'}]
    assert citation_errors(c,passages)==[]
    assert c['evidence'][0]=={'passage_id':'s2','quote':TEXT}
    for alternatives in (
        [{**PASSAGE,'id':'s2','source_id':'different_document'}],
        [{**PASSAGE,'id':'s2'},{**PASSAGE,'id':'s3'}],
    ):
        assert citation_errors(claim(),[passages[0],*alternatives])


@pytest.mark.parametrize('source,passes',[
    ('The agency shall pay at least 50 percent of the estimated costs.',True),
    ('The agency shall pay 150 percent of the estimated costs.',False),
    ('The agency shall pay 50 dollars of the estimated costs.',False),
    ('The agency shall pay 0.50 percent of the estimated costs.',False),
])
def test_percent_display_requires_same_numeric_value_and_unit(source,passes):
    c=claim('The agency shall pay at least 50% of estimated costs.')
    c['evidence'][0]['quote']=source
    assert (citation_errors(c,[{**PASSAGE,'text':source}])==[])==passes


TABLE='Species Take Abundance Percent\nKogia spp.  2 1,385 0.1 Beaked\nwhales 158 1,038 15.2 Rough-toothed dolphin 3'


@pytest.mark.parametrize('text,quote,source,passes',[
    ('Take equals 15.2% of the population.','whales 158 1,038 15.2',TABLE,True),
    ('Take equals 15.2% of the population.','whales 158 1,038 15.2 Rough-toothed',TABLE,True),
    ('Take equals 5.2% of the population.','whales 158 1,038 15.2',TABLE,False),
    ('Take equals 15% of the population.','whales 158 1,038 15.2',TABLE,False),
    ('Take equals 15.2% of the population.','Kogia spp.  2 1,385 0.1 Beaked',TABLE,False),
    ('Take equals 15.2% of the population.','whales 158 1,038 15.2',TABLE.replace('Percent','Count'),False),
    ('Fees rise 15%.','Within 30 15 days of notice','Within 30 15 days of notice. 2 percent',False),
    ('Fees rise 15%.','comments close in 15','comments close in 15 days. 2 percent',False),
])
def test_percent_from_table_cell_needs_quoted_numeric_row(text,quote,source,passes):
    c={'text':text,'evidence':[{'passage_id':'s1','quote':quote}]}
    assert (citation_errors(c,[{**PASSAGE,'text':source}])==[])==passes


def test_all_prose_including_headline_needs_evidence():
    d=draft();assert validate_draft(d,{'passages':[PASSAGE]})==[]
    d['title']['evidence']=[]
    assert any(e.startswith('title:') for e in validate_draft(d,{'passages':[PASSAGE]}))


@pytest.mark.parametrize('mutation',[lambda r:r.update(status_correct=False),lambda r:r.update(factually_accurate=False),lambda r:r.update(material_omissions=['Missing exemption']),lambda r:r['claims'].pop(),lambda r:r['claims'].append(r['claims'][0]),lambda r:r['claims'][0].update(supported=False)])
def test_verifier_cannot_pass_with_missing_checks_or_contradictions(mutation):
    d=draft();r=report(d);assert verification_passes(r,d)
    mutation(r);assert not verification_passes(r,d)


def test_enacted_bill_requires_matching_text():
    with pytest.raises(EvidenceUnavailable,match='enrolled'):
        build_packet(None,'bill',{'law_enacted_date':'2026-09-01','texts':[{'type':'Introduced in House','date':'2026-01-01'}]})


def test_court_requires_lead_opinion():
    with pytest.raises(EvidenceUnavailable,match='Lead'):
        build_packet(None,'cluster',{'court':'scotus','opinions':[{'type':'040dissent'}]})


def test_fingerprint_is_order_independent_but_content_sensitive():
    assert fingerprint({'a':1,'b':2})==fingerprint({'b':2,'a':1})
    assert fingerprint({'a':1})!=fingerprint({'a':2})


class DB:
    def __init__(self): self.calls=[]
    def table(self,name): return self
    def select(self,*a): return self
    def eq(self,*a): return self
    def in_(self,*a): return self
    def order(self,*a,**kw): return self
    def limit(self,*a): return self
    def rpc(self,name,args): self.calls.append((name,deepcopy(args))); return self
    def execute(self): return SimpleNamespace(data=[])


def selection():
    return {'important':True,'new_development':True,'reason':'Consequential rule',
            'reader_question':'Which operators face a reporting requirement?',
            'scores':{'reach':15,'magnitude':20,'timeliness':18,'certainty':10},
            'reader_value':'Large operators would have to file annual reports.',
            'explanation_plan':['Who counts as a large operator','Small operators are exempt.']}


class FakeAI:
    writer='writer';verifier='verifier'
    def __init__(self,db,job): self.stages=[]
    def call(self,stage,*args,**kwargs):
        self.stages.append(stage)
        if stage=='selection': return selection()
        if stage=='extract': return {'facts':[claim()],'qualifications':['Small operators are exempt.']}
        if stage=='write': return draft()
        if stage=='verify': return report(draft())


def job():
    return {'id':1,'item_id':7,'item_type':'agency_document','source_type':'agency_document','source_metadata':{},'evidence':{'passages':[PASSAGE],'sources':[{'id':'source_1','label':'Federal Register','url':'https://www.federalregister.gov/d/example'}]}}


def test_complete_pipeline_verifies_without_publishing_and_persists_checkpoint():
    db=DB()
    assert process(db,job(),'lease',ai_factory=FakeAI)=='verified'
    assert any(name=='save_brief_work' and args['p_work'].get('extracted') for name,args in db.calls)
    finish=[args for name,args in db.calls if name=='finish_brief_job'][0]
    assert finish['p_verification']['passed'] and finish['p_verification']['deterministic_passed']
    assert finish['p_draft']['points'][0]['source_refs']==['source_1']
    assert not any(name=='publish_verified_brief' for name,args in db.calls)


def test_failed_independent_verification_repairs_twice_then_withholds():
    class RejectAI(FakeAI):
        def call(self,stage,*a,**kw):
            result=super().call(stage,*a,**kw)
            if stage=='verify': result.update(passed=False,material_omissions=['Scope was overstated'])
            return result
    ai=RejectAI(None,None);db=DB()
    assert process(db,job(),'lease',ai_factory=lambda *a:ai)=='withheld'
    assert ai.stages.count('write')==3
    assert ai.stages.count('verify')==3


def test_resume_reuses_completed_extractions():
    j=job();j['work']={'prompt_version':PROMPT_VERSION,'selection':selection(),'extracted':[{'passage_id':'s1','facts':[claim()],'qualifications':[]}]}
    ai=FakeAI(None,None)
    process(DB(),j,'lease',ai_factory=lambda *a:ai)
    assert 'selection' not in ai.stages and 'extract' not in ai.stages


def test_bad_extraction_gets_source_and_feedback_then_verifies():
    class RepairAI(FakeAI):
        def call(self,stage,instructions,payload,*a,**kw):
            result=super().call(stage,instructions,payload,*a,**kw)
            if stage=='extract':
                if self.stages.count('extract')==1:
                    result['facts'][0]['evidence'][0]['quote']='Invented quotation.'
                else:
                    assert payload['passage']==PASSAGE
                    assert 'does not match' in payload['feedback'][0]
                    assert payload['previous_extraction']['facts'][0]['evidence'][0]['quote']=='Invented quotation.'
            return result
    ai=RepairAI(None,None);db=DB()
    assert process(db,job(),'lease',ai_factory=lambda *a:ai)=='verified'
    assert ai.stages.count('extract')==2
    saved=[args['p_work'] for name,args in db.calls if name=='save_brief_work']
    assert 'extraction_repair' not in saved[-1]


def test_persistently_invalid_extraction_is_withheld_without_writing():
    class RejectAI(FakeAI):
        def call(self,stage,*a,**kw):
            result=super().call(stage,*a,**kw)
            if stage=='extract': result['facts'][0]['text']='It costs 999 dollars.'
            return result
    ai=RejectAI(None,None);db=DB()
    assert process(db,job(),'lease',ai_factory=lambda *a:ai)=='withheld'
    assert ai.stages.count('extract')==3
    assert 'write' not in ai.stages and 'verify' not in ai.stages
    finish=[args for name,args in db.calls if name=='finish_brief_job'][0]
    assert finish['p_status']=='withheld'
    assert not finish['p_verification']['deterministic_passed']


def test_extraction_repair_budget_survives_interruption():
    class InterruptedAI(FakeAI):
        def call(self,stage,*a,**kw):
            result=super().call(stage,*a,**kw)
            if stage=='extract':
                if self.stages.count('extract')==2: raise TimeoutError('interrupted')
                result['facts'][0]['evidence'][0]['quote']='Invented quotation.'
            return result
    db=DB();j=job()
    with pytest.raises(TimeoutError):
        process(db,j,'lease',ai_factory=InterruptedAI)
    j['work']=[args['p_work'] for name,args in db.calls if name=='save_brief_work'][-1]
    assert j['work']['extraction_repair']['attempts']==1
    ai=FakeAI(None,None)
    assert process(DB(),j,'new-lease',ai_factory=lambda *a:ai)=='verified'
    assert ai.stages.count('extract')==1


def test_extraction_transport_errors_still_fail_the_worker():
    class BrokenAI(FakeAI):
        def call(self,stage,*a,**kw):
            if stage=='extract': raise ConnectionError('upstream unavailable')
            return super().call(stage,*a,**kw)
    with pytest.raises(ConnectionError):
        process(DB(),job(),'lease',ai_factory=BrokenAI)


def test_health_alerts_when_sources_never_ran():
    overview={'sources':[{'source':'congress','last_success_at':None,'status':'idle'}],'source_errors':[],'oldest_waiting':None}
    assert 'congress' in problems(overview)[0]


def test_verification_interruption_resumes_exact_draft():
    class InterruptedAI(FakeAI):
        def call(self,stage,*a,**kw):
            if stage=='verify': raise ConnectionError('provider unavailable')
            return super().call(stage,*a,**kw)
    db=DB();j=job()
    with pytest.raises(ConnectionError): process(db,j,'lease',ai_factory=InterruptedAI)
    j['work']=[args['p_work'] for name,args in db.calls if name=='save_brief_work'][-1]
    assert j['work']['draft']==draft()
    ai=FakeAI(None,None)
    assert process(DB(),j,'lease',ai_factory=lambda *a:ai)=='verified'
    assert ai.stages==['verify']


def test_paused_publication_is_visible_in_health():
    overview={'sources':[],'settings':{'publication_enabled':False},'counts':{'verified':2}}
    assert any('Publication is paused' in p for p in problems(overview))


@pytest.mark.parametrize('age_hours,expected', [(47.99,False),(48,True),(72,True)])
@pytest.mark.parametrize('enabled', [False,True])
def test_publication_drought_alerts_even_with_healthy_empty_queue(age_hours,expected,enabled):
    from datetime import datetime,timedelta,timezone
    now=datetime(2026,10,14,tzinfo=timezone.utc)
    overview={'sources':[], 'counts':{}, 'eligible_current_waiting':0,
        'settings':{'publication_enabled':enabled}, 'last_current_progress_at':now.isoformat(),
        'last_published_at':(now-timedelta(hours=age_hours)).isoformat()}
    alerts=problems(overview,now)
    assert bool(alerts)==expected
    if expected:
        assert '48 hours' in alerts[0] and overview['last_published_at'] in alerts[0]


def test_empty_public_feed_alerts():
    assert problems({'sources':[], 'last_published_at':None})==[
        'No publicly visible briefs have been published']


def test_publication_timestamp_accepts_offsets():
    from datetime import datetime,timezone
    overview={'sources':[], 'last_published_at':'2026-10-11T20:00:00-04:00'}
    assert '48 hours' in problems(overview,datetime(2026,10,14,tzinfo=timezone.utc))[0]


@pytest.mark.parametrize('enabled',[False,True])
def test_publication_drain_honors_pause_and_database_gates(enabled):
    calls=[]
    class Publisher:
        def rpc(self,name,args):
            calls.append(name)
            data={'brief_pipeline_overview':{'settings':{'publication_enabled':enabled,'daily_publication_limit':30,'editorial_review_required':False},
                'counts':{'verified':2},'spending':{}},'publishable_brief_jobs':[{'id':1},{'id':2}],
                'publish_verified_brief':123 if args.get('p_job')==1 else None}[name]
            return SimpleNamespace(execute=lambda:SimpleNamespace(data=data))
    assert publish_ready(Publisher(),30)==(1 if enabled else 0)
    assert calls.count('publish_verified_brief')==(2 if enabled else 0)


def test_recovery_only_reuses_valid_next_passage_and_preserves_original():
    from recover_brief_extractions import recovered_work
    j=job()
    j['work']={'selection':{'important':True},'extraction_repair':{'passage_id':'s1','previous':{'facts':[claim()],'qualifications':[]}}}
    work=recovered_work(j)
    assert work['extracted'][0]['passage_id']=='s1'
    assert 'extraction_repair' not in work and 'extraction_repair' in j['work']
    j['work']['extraction_repair']['previous']['facts'][0]['evidence'][0]['quote']='Invented quotation.'
    assert recovered_work(j) is None
    j['work']['extraction_repair'].update(passage_id='wrong',previous={'facts':[claim()]})
    assert recovered_work(j) is None


def test_slug_truncation_never_creates_double_hyphen():
    from process_briefs import assemble
    from import_briefs_supabase import SLUG_PATTERN
    d=draft();d['title']['text']='a'*139+' '+'b'*10
    assert SLUG_PATTERN.fullmatch(assemble(job(),d)['slug'])
    d['title']['text']='日本語'
    assert SLUG_PATTERN.fullmatch(assemble(job(),d)['slug'])


def test_bill_missing_optional_cosponsors_can_build_evidence(monkeypatch):
    import brief_evidence
    monkeypatch.setattr(brief_evidence,'read_text',lambda *a:TEXT)
    row={'id':1,'congress':119,'type':'S','number':1,'title':'Example','sync_missing_fields':['cosponsors'],
        'texts':[{'date':'2026-09-01','type':'Introduced','html_url':'https://congress.gov/example'}]}
    assert build_packet(None,'bill',row)['passages']
    row['sync_missing_fields']=['actions']
    with pytest.raises(EvidenceUnavailable,match='incomplete'): build_packet(None,'bill',row)


def test_health_keeps_review_visible_without_retry_failure():
    overview={'sources':[],'source_errors':[{'attempts':14,'error_kind':'review'}],
        'oldest_waiting':'2020-01-01T00:00:00Z','oldest_current_waiting':None,'backfill_waiting':50}
    assert problems(overview)==[]
    overview['source_errors'][0]['error_kind']='temporary'
    assert problems(overview)


def test_green_noop_does_not_hide_stalled_processing():
    assert any('no processing progress' in p for p in problems({'sources':[],'current_waiting':4,'last_progress_at':None}))


def test_filtered_job_is_withheld_and_worker_continues(monkeypatch):
    import process_briefs
    from brief_ai import ResponseWithheld
    jobs=[job(),{**job(),'id':2}]
    calls=[]
    class Queue:
        def rpc(self,name,args):
            calls.append((name,args))
            return SimpleNamespace(execute=lambda:SimpleNamespace(data=[jobs.pop(0)] if name=='claim_brief_job' and jobs else []))
    def run(db,j,*a,**kw):
        if j['id']==1: raise ResponseWithheld('filter')
        return 'verified'
    monkeypatch.setattr(process_briefs,'process',run)
    result=process_briefs.process_queue(Queue(),3,float('inf'))
    assert result=={'failed':0,'processed':2,'claimed':2,'withheld':1,'verified':1}
    assert any(n=='finish_brief_job' and a['p_status']=='withheld' for n,a in calls)


def test_storage_outage_is_not_classified_as_waiting_for_source():
    import httpx
    from brief_evidence import read_text
    def download(path): raise httpx.ConnectError('offline')
    db=SimpleNamespace(storage=SimpleNamespace(from_=lambda bucket:SimpleNamespace(download=download)))
    with pytest.raises(httpx.ConnectError): read_text(db,[('bucket','file',False)])


@pytest.mark.parametrize('stage', ['selection', 'extract', 'write', 'verify'])
def test_null_content_is_withheld_and_never_written(monkeypatch, stage):
    import process_briefs
    from brief_ai import validate_json_text
    class NullAI(FakeAI):
        def call(self, name, *args, **kwargs):
            result = super().call(name, *args, **kwargs)
            if name == stage:
                result['untrusted_nested'] = [{'text': 'bad\x00text'}]
            return result
    class Queue(DB):
        claimed = False
        def rpc(self, name, args):
            validate_json_text(args)  # Simulate JSONB's boundary.
            super().rpc(name, args)
            if name == 'claim_brief_job' and not self.claimed:
                self.claimed = True
                # Already shortlisted, so the drafting stages run in this claim.
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[{**job(),'selection_score':50}]))
            return self
    monkeypatch.setattr(process_briefs, 'process', lambda db, j, token, **kw:
                        process(db, j, token, ai_factory=NullAI, **kw))
    db = Queue()
    result = process_briefs.process_queue(db, 2, float('inf'))
    assert result['withheld'] == 1 and result['failed'] == 0
    finishes = [args for name, args in db.calls if name == 'finish_brief_job']
    assert finishes[-1]['p_status'] == 'withheld'
    assert finishes[-1]['p_draft'] is None
    assert not any(name == 'publish_verified_brief' for name, _ in db.calls)


def test_database_failure_still_fails_worker(monkeypatch):
    import process_briefs
    class Queue(DB):
        claimed = False
        def rpc(self, name, args):
            if name == 'claim_brief_job' and not self.claimed:
                self.claimed = True
                # Already shortlisted, so the drafting stages run in this claim.
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[{**job(),'selection_score':50}]))
            return super().rpc(name, args)
    def broken(*a, **kw):
        raise ConnectionError('database unavailable')
    monkeypatch.setattr(process_briefs, 'process', broken)
    assert process_briefs.process_queue(Queue(), 2, float('inf'))['failed'] == 1


def test_four_workers_preserve_total_limit_and_independent_clients(monkeypatch):
    import process_briefs
    calls = []
    monkeypatch.setattr('sys.argv', ['process_briefs', '--workers', '4', '--limit', '7'])
    monkeypatch.setattr(process_briefs, 'load_dotenv', lambda: None)
    monkeypatch.setattr(process_briefs, 'create_supabase_client', object)
    monkeypatch.setattr(process_briefs, 'discover_requests', lambda *args, **kwargs: None)
    monkeypatch.setattr(process_briefs, 'discover', lambda *args, **kwargs: {})
    monkeypatch.setattr(process_briefs, 'rank_queue', lambda *args, **kwargs: {})
    monkeypatch.setattr(process_briefs, 'filter_queue', lambda *args, **kwargs: {})
    monkeypatch.setattr(process_briefs, 'require_shortlist_schema', lambda db: None)
    pauses = []
    def worker(db, limit, deadline, queue, provider_pause=None):
        pauses.append(provider_pause)
        calls.append((db, limit, deadline, queue))
        return {'failed': 0, 'processed': limit}
    monkeypatch.setattr(process_briefs, 'process_queue', worker)
    assert process_briefs.main() == 0
    assert sorted(call[1] for call in calls) == [1, 2, 2, 2]
    assert len({id(call[0]) for call in calls}) == 4
    assert len({call[2] for call in calls}) == 1
    assert all(call[3] == 'current' for call in calls)
    assert len({id(pause) for pause in pauses}) == 1


def test_blocked_queue_does_not_impersonate_runnable_backlog():
    overview = {'sources': [], 'oldest_current_waiting': '2020-01-01T00:00:00Z',
                'current_waiting': 5, 'eligible_current_waiting': 0,
                'oldest_eligible_current_waiting': None, 'last_progress_at': None,
                'blocked_current_counts': {'source_changed': 2, 'source_not_ready': 1,
                                           'active_worker': 1, 'retry_scheduled': 1}}
    assert problems(overview) == []
    assert backlog_warnings(overview) == []
    overview.update(eligible_current_waiting=1, oldest_eligible_current_waiting='2020-01-01T00:00:00Z')
    assert any('older than 24 hours' in w for w in backlog_warnings(overview))
    assert not any('older than 24 hours' in p for p in problems(overview))
    assert any('no processing progress' in p for p in problems(overview))


@pytest.mark.parametrize('extra', [
    {'blocked_current_counts': {'attempts_exhausted': 1}},
    {'blocked_current_counts': {'missing_source': 1}},
    {'blocked_current_counts': {'missing_lease': 1}}, {'expired_current_leases': 1},
])
def test_unclaimable_worker_faults_remain_health_failures(extra):
    assert problems({'sources': [], 'eligible_current_waiting': 0, **extra})


def test_backfill_progress_cannot_mask_stalled_current_queue():
    from datetime import datetime, timezone
    overview = {'sources': [], 'eligible_current_waiting': 1,
                'last_current_progress_at': None,
                'last_progress_at': datetime.now(timezone.utc).isoformat()}
    assert any('no processing progress' in p for p in problems(overview))


def test_overdue_work_warns_without_failing():
    from datetime import datetime, timezone
    overview={'sources':[], 'budget_deferred_current':10,
        'settings':{'daily_budget_usd':5}, 'spending':{'accounted_usd':4.99},
        'oldest_eligible_current_waiting':'2026-10-14T00:00:00Z',
        'eligible_current_waiting':389, 'last_current_progress_at':'2026-10-18T16:00:00Z'}
    now=datetime(2026,10,18,20,tzinfo=timezone.utc)
    assert problems(overview,now) == []
    [warning]=backlog_warnings(overview,now)
    assert 'older than 24 hours' in warning and '2026-10-14' in warning and '389' in warning


@pytest.mark.parametrize('spent,deferred,stalled', [
    (4.956838, 19, False),  # Budget spent: a planned stop until the daily reset.
    (4.956838, 0, True),    # Nothing was refused, so the budget is not the cause.
    (0.86, 19, True),       # Draft limit only: selection should still progress.
])
def test_only_a_spent_budget_excuses_missing_progress(spent, deferred, stalled):
    from datetime import datetime, timezone
    overview={'sources':[], 'budget_deferred_current':deferred,
        'budget_resets_at':'2026-12-31T00:00:00+00:00',
        'settings':{'daily_budget_usd':5}, 'spending':{'accounted_usd':spent},
        'eligible_current_waiting':430, 'last_current_progress_at':'2026-12-30T13:15:13+00:00'}
    found=problems(overview,datetime(2026,12,30,22,33,tzinfo=timezone.utc))
    assert any('no processing progress' in p for p in found) is stalled


@pytest.mark.parametrize('hour,stalled', [(5, False), (7, True)])
def test_stall_clock_restarts_at_the_daily_reset(hour, stalled):
    from datetime import datetime, timezone
    overview={'sources':[], 'budget_deferred_current':0,
        'budget_resets_at':'2027-01-01T00:00:00+00:00',
        'settings':{'daily_budget_usd':5}, 'spending':{'accounted_usd':0},
        'eligible_current_waiting':430, 'last_current_progress_at':'2026-12-30T13:15:13+00:00'}
    found=problems(overview,datetime(2026,12,31,hour,tzinfo=timezone.utc))
    assert any('no processing progress' in p for p in found) is stalled


def test_spent_budget_does_not_hide_a_failing_processor():
    from datetime import datetime, timezone
    overview={'sources':[{'source':'processor','status':'failed','last_success_at':'2026-12-30T12:00:00Z'}],
        'budget_deferred_current':19, 'settings':{'daily_budget_usd':5}, 'spending':{'accounted_usd':4.96},
        'eligible_current_waiting':430, 'last_current_progress_at':'2026-12-30T12:00:00Z'}
    assert problems(overview,datetime(2026,12,30,22,tzinfo=timezone.utc)) == [
        'processor: no successful refresh within 6 hours']


def test_draft_allowance_warning_does_not_claim_the_dollar_budget_was_spent():
    from check_brief_pipeline import allowance_message
    message = allowance_message({'budget_deferred_current': 89, 'budget_resets_at': '2026-11-05T00:00:00Z',
        'settings': {'daily_draft_limit': 5, 'daily_budget_usd': 5}, 'spending': {'accounted_usd': 0.859162}})
    assert 'daily draft limit: 5' in message
    assert 'accounted $0.859162 of $5' in message
    assert 'does not mean the dollar budget is exhausted' in message
    assert 'Overdue work is still reported as a warning' in message


def test_empty_context_is_withheld():
    d = draft()
    d['context'] = {'text':'','evidence':[]}
    assert any('Context must explain' in error for error in validate_draft(d, {'passages':[PASSAGE]}))


def test_review_mode_stages_despite_publication_pause():
    calls=[]
    class Publisher:
        def rpc(self,name,args):
            calls.append(name)
            data={'brief_pipeline_overview':{'settings':{'publication_enabled':False,'daily_publication_limit':5,'editorial_review_required':True},
                'counts':{'verified':1},'spending':{}}, 'publishable_brief_jobs':[{'id':1}], 'stage_verified_brief':123}[name]
            return SimpleNamespace(execute=lambda:SimpleNamespace(data=data))
    assert publish_ready(Publisher(),5)==1
    assert 'publish_verified_brief' not in calls


def test_editorial_mode_does_not_require_publication_volume():
    overview={'sources':[], 'settings':{'editorial_review_required':True,'publication_enabled':False},
              'counts':{'verified':2}, 'last_published_at':None}
    assert problems(overview)==[]
