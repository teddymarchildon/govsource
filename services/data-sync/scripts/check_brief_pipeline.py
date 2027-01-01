#!/usr/bin/env python3
"""Fail scheduled health checks only for actionable pipeline conditions."""
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
from dotenv import load_dotenv
from sync_common import create_supabase_client


def latest_publication(db, now):
    # Match the public feed; future schedules and unpublished drafts do not count.
    rows=(db.table('brief').select('published_at')
        .in_('status',['published','scheduled']).not_.is_('slug','null')
        .lte('published_at',now.isoformat())
        .order('published_at',desc=True).limit(1).execute().data)
    return rows[0]['published_at'] if rows else None


def allowance_message(data):
    # The existing deferral RPC is shared by both the draft cap and dollar cap.
    # Its historical name/error cannot establish that the dollar budget was spent.
    return (f"{data.get('budget_deferred_current', 0)} current briefs are deferred by the daily drafting or spending allowance "
        f"until {data.get('budget_resets_at')}; daily draft limit: {data['settings'].get('daily_draft_limit', 'unknown')}; "
        f"accounted ${data['spending'].get('accounted_usd', 0)} of ${data['settings']['daily_budget_usd']}. "
        "A draft-limit deferral does not mean the dollar budget is exhausted. Overdue work is still reported as a warning.")


def parse_time(stamp):
    return datetime.fromisoformat(stamp.replace('Z','+00:00'))


def backlog_warnings(overview, now=None):
    """Old work is expected while arrivals exceed the daily limits, so it never fails the check."""
    now=now or datetime.now(timezone.utc)
    oldest=overview.get('oldest_eligible_current_waiting',overview.get('oldest_current_waiting',overview.get('oldest_waiting')))
    if not oldest or now-parse_time(oldest)<=timedelta(hours=24):
        return []
    waiting=overview.get('eligible_current_waiting',overview.get('current_waiting','unknown'))
    return [f'Current-news brief backlog contains work older than 24 hours; oldest: {oldest}; eligible jobs waiting: {waiting}']


def budget_spent(overview):
    # Calls are refused when their reservation would cross the budget, so spending
    # stops just short of it. Deferrals alone may only mean the draft limit was hit.
    budget=float(overview.get('settings',{}).get('daily_budget_usd') or 0)
    spent=float(overview.get('spending',{}).get('accounted_usd') or 0)
    return bool(overview.get('budget_deferred_current',0)) and budget>0 and spent>=budget*0.95


def processing_stalled(overview, now):
    if not overview.get('eligible_current_waiting',overview.get('current_waiting',0)) or budget_spent(overview):
        return False
    progress=overview.get('last_current_progress_at',overview.get('last_progress_at'))
    if not progress:
        return True
    since=parse_time(progress)
    if overview.get('budget_resets_at'):
        # Yesterday may have ended with its budget spent, so give work six hours
        # from the latest daily reset before calling it stalled.
        since=max(since,parse_time(overview['budget_resets_at'])-timedelta(days=1))
    return now-since>timedelta(hours=6)


def problems(overview, now=None):
    now=now or datetime.now(timezone.utc)
    alerts=[]
    editorial = overview.get('settings',{}).get('editorial_review_required', False)
    if 'last_published_at' in overview and not editorial:
        stamp=overview['last_published_at']
        if not stamp:
            alerts.append('No publicly visible briefs have been published')
        elif now-datetime.fromisoformat(stamp.replace('Z','+00:00'))>=timedelta(hours=48):
            alerts.append(f'No briefs published in the last 48 hours; last publication: {stamp}')
    if not editorial and overview.get('counts',{}).get('verified',0) and not overview.get('settings',{}).get('publication_enabled',True):
        alerts.append('Publication is paused with verified briefs waiting')
    for source in overview['sources']:
        allowance={'congress':8,'federal_register':6,'courtlistener':36,'courtlistener_reference':192,'processor':6}[source['source']]
        stamp=source.get('last_success_at')
        if not stamp or now-datetime.fromisoformat(stamp.replace('Z','+00:00'))>timedelta(hours=allowance):
            alerts.append(f"{source['source']}: no successful refresh within {allowance} hours")
        if source['status']=='running' and source.get('lease_until') and datetime.fromisoformat(source['lease_until'].replace('Z','+00:00'))<now:
            alerts.append(f"{source['source']}: worker lease expired")
    if processing_stalled(overview,now):
        alerts.append('Current briefs are waiting with no processing progress within 6 hours')
    blocked=overview.get('blocked_current_counts',{})
    if blocked.get('attempts_exhausted',0):
        alerts.append('Current brief jobs exhausted their retries; review required')
    if blocked.get('missing_source',0):
        alerts.append('Current brief jobs have missing source tracking; repair required')
    if blocked.get('missing_lease',0) or overview.get('expired_current_leases',0):
        alerts.append('Current brief worker leases are missing or expired')
    if any(e['attempts']>=3 and e.get('error_kind','temporary')=='temporary' for e in overview.get('source_errors',[])):
        alerts.append('Source evidence repeatedly unavailable; inspect pipeline source errors')
    return alerts


if __name__=='__main__':
    load_dotenv()
    db=create_supabase_client()
    now=datetime.now(timezone.utc)
    data=db.rpc('brief_pipeline_overview').execute().data
    data['last_published_at']=latest_publication(db,now)
    alerts=problems(data,now)
    warnings=backlog_warnings(data,now)
    budget_deferred=data.get('budget_deferred_current',0)
    if budget_deferred:
        print('::warning::' + allowance_message(data))
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as summary:
            summary.write(
                '# Brief pipeline health\n\n'
                + ('Attention required' if alerts else 'Healthy') + '\n\n'
                + '\n'.join('- '+alert for alert in alerts) + '\n\n'
                + ''.join(f'Warning: {warning}\n\n' for warning in warnings)
                + f"Current waiting: {data.get('current_waiting',0)}. Daily-allowance deferred: {budget_deferred}.\n\n"
                + f"Daily draft limit: {data['settings'].get('daily_draft_limit', 'unknown')}.\n\n"
                + f"AI budget: ${data['spending'].get('accounted_usd',0)} / ${data['settings']['daily_budget_usd']}; "
                + f"resets at {data.get('budget_resets_at')}.\n")
    for alert in alerts:
        print(f'::error::{alert}')
    for warning in warnings:
        print(f'::warning::{warning}')
    blocked=data.get('source_error_counts',{})
    if blocked.get('review',0):
        print(f"::warning::{blocked['review']} sources need review; unchanged evidence will not be retried")
    queue_blocked=data.get('blocked_current_counts',{})
    if any(count for reason,count in queue_blocked.items() if reason not in ('active_worker','retry_scheduled')):
        print('::warning::Current brief jobs blocked: '+json.dumps(queue_blocked))
    print(json.dumps({'alerts':len(alerts),'counts':data['counts'],'spending':data['spending'],
        'last_published_at':data['last_published_at'],'budget_deferred_current':budget_deferred,
        'budget_resets_at':data.get('budget_resets_at'),'daily_budget_usd':data['settings']['daily_budget_usd'],
        'current_waiting':data.get('current_waiting'),'backfill_waiting':data.get('backfill_waiting'),
        'last_progress_at':data.get('last_progress_at'),'source_error_counts':blocked,
        **{key:data.get(key) for key in ('eligible_current_waiting','oldest_eligible_current_waiting',
            'oldest_eligible_current_job','last_current_progress_at','blocked_current_counts',
            'blocked_current_jobs','expired_current_leases')}}))
    raise SystemExit(1 if alerts else 0)
