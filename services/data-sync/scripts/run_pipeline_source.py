#!/usr/bin/env python3
"""Run existing source adapters with durable locks, checkpoints and health records."""
from __future__ import annotations
import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
import requests
from dotenv import load_dotenv

from sync_common import create_supabase_client, get_json, require_env, UpstreamAPIError, error_status

log = logging.getLogger(__name__)
SCRIPTS = Path(__file__).resolve().parent
RECENT_CASE_DAYS = 90
# Bills passed in a Congress's last days are signed, numbered and summarized after it ends.
PREVIOUS_CONGRESS_DAYS = 180
CONGRESS_PAGES = 4
PREVIOUS_CONGRESS_PAGES = 2
API_TIME = '%Y-%m-%dT%H:%M:%SZ'


def reference_due(row, now=None):
    now = now or datetime.now(timezone.utc)
    if row['status'] == 'running':
        return bool(row.get('lease_until') and datetime.fromisoformat(row['lease_until'].replace('Z','+00:00')) < now)
    stamp = row.get('last_success_at')
    return row['status'] != 'success' or not stamp or now-datetime.fromisoformat(stamp.replace('Z','+00:00')) >= timedelta(days=7)


def congress_windows(checkpoint, now):
    """Return the Congresses to sync, current first, each with its saved update window."""
    from refresh_member_roster import congress_start, current_congress
    saved = checkpoint.get('windows')
    if saved is None:
        # Checkpoints saved before windows were kept per Congress all belong to the 119th.
        saved = {'119': {k:checkpoint[k] for k in ('since','until','offset') if k in checkpoint}} if checkpoint.get('since') else {}
    current = current_congress(now)
    opening = congress_start(current).strftime('%Y-%m-%dT00:00:00Z')
    recent = (now-timedelta(days=7)).strftime(API_TIME)
    # After a changeover, start at opening day however late the first run is.
    windows = {str(current): saved.get(str(current)) or {'since':opening if saved else recent}}
    if now.date() < congress_start(current)+timedelta(days=PREVIOUS_CONGRESS_DAYS):
        windows[str(current-1)] = saved.get(str(current-1)) or {'since':recent}
    return windows, opening


def congress(db, checkpoint, now=None):
    from sync_bills_supabase import CongressClient, sync_bill, BASE_URL
    client = CongressClient(require_env('CONGRESS_API_KEY'))
    now = now or datetime.now(timezone.utc)
    windows, opening = congress_windows(checkpoint, now)
    retries = dict(checkpoint.get('retry_bills') or {})
    def sync_one(url):
        try:
            bill = sync_bill(db,client,url)
            missing = (bill or {}).get('_missing_fields', [])
            if not missing:
                retries.pop(url, None)
                return
            reason = 'Missing collections: ' + ', '.join(missing)
        except UpstreamAPIError as exc:
            if error_status(exc) in (401,403):
                raise
            reason = str(exc)[:1000]
        attempts = retries.get(url,{}).get('attempts',0)+1
        retries[url] = {'attempts':attempts,'error':reason,
            'next_attempt_at':(now+timedelta(hours=min(24,2**min(attempts,5)))).isoformat()}
        log.warning('Congress record queued for recovery: %s (%s)',url,reason)

    # Bounded recovery cannot prevent the new update window from advancing.
    due = sorted((url for url,r in retries.items()
                  if datetime.fromisoformat(r['next_attempt_at'].replace('Z','+00:00'))<=now),
                 key=lambda url: retries[url]['next_attempt_at'])[:20]
    for url in due:
        sync_one(url)
    def state():
        return {'windows':{k:dict(v) for k,v in windows.items()},**({'retry_bills':dict(retries)} if retries else {})}

    def save():
        # Persist within a run so a later failure cannot erase earlier progress.
        db.table('brief_source_run').update({'checkpoint':state()}).eq('source','congress').execute()

    # Freeze each update window across pages/runs. Advance only after each complete page.
    for position, number in enumerate(windows):
        start = windows[number]['since']
        until = windows[number].get('until') or now.strftime(API_TIME)
        offset = int(windows[number].get('offset',0))
        for _ in range(PREVIOUS_CONGRESS_PAGES if position else CONGRESS_PAGES):
            body = get_json(client.session,f'{BASE_URL}/bill/{number}',
                params={'format':'json','sort':'updateDate+asc','fromDateTime':start,'toDateTime':until,'offset':offset,'limit':50})
            rows = body.get('bills')
            if not isinstance(rows,list):
                raise UpstreamAPIError('Congress listing omitted bills')
            for row in rows:
                sync_one(row['url'])
            offset += len(rows)
            if not body.get('pagination',{}).get('next'):
                since = (datetime.fromisoformat(until.replace('Z','+00:00'))-timedelta(hours=2)).strftime(API_TIME)
                # Keep looking from opening day until a new Congress lists its first bills.
                if start == opening and not offset:
                    since = start
                windows[number] = {'since':since,'offset':0}
                save()
                break
            windows[number] = {'since':start,'until':until,'offset':offset}
            save()
    return state()


def federal_register(db, checkpoint, recovery=False, document_numbers=None):
    from sync_federal_register_docs import FederalRegisterClient, sync_documents_to_supabase
    client = FederalRegisterClient()
    if document_numbers:
        stats=sync_documents_to_supabase(db,client,document_numbers=document_numbers)
        if stats.failed:
            raise RuntimeError(f'{stats.failed} requested documents failed')
        return checkpoint
    failures=[]
    pages = dict(checkpoint.get('recovery_pages') or {})
    for kind in ('PRESDOCU','RULE','PRORULE','NOTICE'):
        start = int(pages.get(kind,1)) if recovery else 1
        stats = sync_documents_to_supabase(db,client,document_type=kind,per_page=25 if recovery else 100,max_pages=2,start_page=start,skip_complete=not recovery)
        if stats.failed:
            failures.append(f'{kind}: {stats.failed} documents failed')
        elif recovery:
            pages[kind]=1 if stats.fetched<50 else start+2
    # Keep independent recovery progress even if one category fails.
    checkpoint['recovery_pages']=pages
    db.table('brief_source_run').update({'checkpoint':checkpoint}).eq('source','federal_register').execute()
    if failures:
        raise RuntimeError('; '.join(failures))
    return checkpoint


def ledger_send(original_send, reserve, *, retries=2, backoff_seconds=30.0, sleep=time.sleep):
    """Wrap Session.send so each attempt is reserved and timeouts are retried."""
    def send(request, **kwargs):
        for attempt in range(retries+1):
            reserve()
            try:
                return original_send(request,**kwargs)
            except requests.Timeout as exc:
                if attempt == retries:
                    raise
                logging.warning('CourtListener request timed out (%s); retry %d/%d',exc,attempt+1,retries)
                sleep(backoff_seconds*(attempt+1))
    return send


def courtlistener(db, checkpoint, reference=False):
    from sync_court_opinions import CourtListenerClient, starting_cursors, sync_opinions_to_supabase
    client = CourtListenerClient(require_env('COURT_LISTENER_API_KEY'),
        minimum_request_interval=float(os.getenv('COURT_LISTENER_MINIMUM_REQUEST_INTERVAL','72')),
        max_api_requests=int(os.getenv('COURT_LISTENER_MAX_API_REQUESTS','120')),
        read_timeout=float(os.getenv('COURT_LISTENER_READ_TIMEOUT','180')))
    # Reserve each actual HTTP attempt through a shared daily ledger. Adapter retries are
    # disabled so urllib3 cannot make invisible extra calls; timeouts are retried here
    # instead, and every retry reserves its own slot.
    from requests.adapters import HTTPAdapter
    client.session.mount('https://',HTTPAdapter(max_retries=0))
    def reserve():
        if not db.rpc('reserve_brief_upstream_request',{'p_source':'courtlistener','p_limit':int(os.getenv('COURT_LISTENER_DAILY_REQUEST_LIMIT','125'))}).execute().data:
            raise UpstreamAPIError('Shared CourtListener daily request allowance exhausted')
    client.session.send=ledger_send(client.session.send,reserve,
        retries=int(os.getenv('COURT_LISTENER_TIMEOUT_RETRIES','2')))
    if reference:
        from sync_courts import fetch_all_courts, map_court_to_row
        rows=fetch_all_courts(client.session,per_page=100,page_limit=40,rate_limiter=client.rate_limiter)
        db.table('court').upsert([map_court_to_row(r) for r in rows if r.get('id')],on_conflict='remote_id').execute()
    else:
        # Read newly filed cases first and on their own: CourtListener re-edits old cases
        # in bulk, and that backlog must not delay new decisions. Both positions start
        # from the same point, before new cases move the newest stored record forward.
        if not checkpoint.get('recent') or not checkpoint.get('all'):
            start=starting_cursors(db)
            checkpoint['recent']=checkpoint.get('recent') or dict(start)
            checkpoint['all']=checkpoint.get('all') or dict(start)
        recent=(datetime.now(timezone.utc)-timedelta(days=RECENT_CASE_DAYS)).date().isoformat()
        failed=0
        try:
            for lane,filed_since in (('recent',recent),('all',None)):
                failed+=sync_opinions_to_supabase(db,client,court_remote_id='scotus',per_page=20,max_pages=5,
                    cursors=checkpoint[lane],filed_since=filed_since).failed
        finally:
            # Keep one pass's progress even if the other fails.
            db.table('brief_source_run').update({'checkpoint':checkpoint}).eq('source','courtlistener').execute()
        if failed:
            raise RuntimeError(f'{failed} CourtListener records failed')
    return checkpoint


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',choices=['congress','federal_register','courtlistener','processor'])
    parser.add_argument('--recovery',action='store_true')
    parser.add_argument('--reference',action='store_true')
    parser.add_argument('--if-needed',action='store_true',help='Refresh court references only if stale, failed, or expired')
    parser.add_argument('--document-number',action='append')
    args, command=parser.parse_known_args()
    if args.if_needed and not (args.source=='courtlistener' and args.reference):
        parser.error('--if-needed requires courtlistener --reference')
    if command and args.source!='processor':
        parser.error('Unexpected arguments: '+ ' '.join(command))
    load_dotenv()
    os.environ['BRIEF_PIPELINE_TRACKING']='1'
    logging.basicConfig(level=logging.INFO)
    db=create_supabase_client()
    token=str(uuid4())
    run_source='courtlistener_reference' if args.source=='courtlistener' and args.reference else args.source
    if args.if_needed:
        state=db.table('brief_source_run').select('status,last_success_at,lease_until').eq('source',run_source).single().execute().data
        if not reference_due(state):
            log.info('Court references are fresh or have an active worker')
            return 0
    if not db.rpc('begin_brief_source_run',{'p_source':run_source,'p_token':token}).execute().data:
        # Exiting cleanly is right, but a green run that did nothing must be visible.
        held=db.table('brief_source_run').select('started_at,lease_until').eq('source',run_source).single().execute().data
        print(f"::warning title=Run skipped::{run_source} did no work: another run has held its lock since "
              f"{held['started_at']}. If that run has ended, the lock expires at {held['lease_until']}.")
        return 0
    row=db.table('brief_source_run').select('checkpoint').eq('source',run_source).single().execute().data
    checkpoint=row['checkpoint']
    success=False
    error=None
    try:
        if args.source=='congress':
            checkpoint=congress(db,checkpoint)
        elif args.source=='federal_register':
            checkpoint=federal_register(db,checkpoint,args.recovery,args.document_number)
        elif args.source=='courtlistener':
            checkpoint=courtlistener(db,checkpoint,args.reference)
        else:
            command=command[1:] if command[:1]==['--'] else command
            result=subprocess.run([sys.executable,str(SCRIPTS/'process_briefs.py'),*command],check=False)
            if result.returncode:
                raise RuntimeError('Brief processor reported failures; see run logs')
        success=True
    except Exception as exc:
        error=str(exc)[:2000]
        log.exception('Source run failed')
    finally:
        # Checkpoint is saved by adapters only after successful pages; never overwrite
        # their progress after a later failure.
        db.rpc('end_brief_source_run',{'p_source':run_source,'p_token':token,'p_success':success,
            'p_error':error,'p_checkpoint':checkpoint if success else None}).execute()
    return 0 if success else 1


if __name__=='__main__':
    sys.exit(main())
