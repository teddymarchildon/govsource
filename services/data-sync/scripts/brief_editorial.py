"""Transparent triage signals and the editorial contract shared by the pipeline.

Ranking spends no model budget and never approves or discards a document. The
selector must establish significance from full source text, including exceptions.
"""
import re
import time
from datetime import datetime, timedelta, timezone

RANK_VERSION = 'reader-value-v1'
QUALITY_CHECKS = ('reader_value', 'adds_explanation', 'context_not_metadata',
                  'paraphrases_sources', 'timing_clear', 'no_filler', 'plain_language')
# An editor can fix these by rewording. Every other check concerns substance.
WORDING_CHECKS = frozenset({'no_filler', 'plain_language'})


def editorial_rank(kind, row):
    title = str(row.get('title') or row.get('case_name') or '').lower()
    abstract = str(row.get('abstract') or '').lower()
    text = title + ' ' + abstract
    reasons = []
    score = 45
    if kind == 'cluster':
        score = 80
        reasons.append('Supreme Court decision; distinguish merits from procedural opinions')
    elif kind == 'bill':
        actions = ' '.join(str(a.get('text') or '') for a in row.get('actions') or []).lower()
        if row.get('law_enacted_date'):
            score = 85
            reasons.append('Enacted legislation')
        elif re.search(r'passed|agreed to|reported|ordered to be reported', actions):
            score = 65
            reasons.append('Substantive legislative advancement')
        else:
            score = 30
            reasons.append('Introduction needs a strong public-interest justification')
    elif row.get('subtype') == 'Executive Order':
        score = 75
        reasons.append('Executive action; implementation and limits need explanation')
    elif row.get('type') in ('Rule', 'Proposed Rule'):
        score = 60
        reasons.append('Rulemaking; document type alone does not establish value')

    # A single capped boost avoids rewarding keyword repetition. These describe
    # reader-facing subjects, not a purported factual finding about legal effect.
    if re.search(r'\b(eligibility|benefits?|housing|mortgage|loan|consumer|fraud|vot(?:er|ing)|'
                 r'privacy|civil rights|health|medical|safety|emission|drinking water|'
                 r'carbon|tax credit|wage|overtime|student|disability|immigration|'
                 r'gift|financial disclosure|cybersecurity|sanctions?)\b', text):
        score += 15
        reasons.append('Potential effect on readers’ rights, costs, services, health, or safety')
    routine = re.search(r'\b(information collection|collection activities|paperwork reduction|'
                        r'notice of (?:closed |open |public )?meetings?|performance review board|'
                        r'bulk manufacturer|importer of controlled substances|'
                        r'prospective grant of exclusive patent license|current list of.*certified laboratories|'
                        r'instrument approach|standard instrument|survey plats?|'
                        r'inventory completion|intent to repatriate)\b', title)
    ceremonial = re.search(r'\b(post office.*(?:designat|nam)|(?:designat|nam).*post office|'
                           r'commemorat\w*|congratulat\w*|honoring|honouring)\b', title)
    if routine or ceremonial:
        score = min(score, 20)
        reasons.append('Routine/ceremonial signal: requires unusual consequences in the full evidence')
    if re.search(r'\b(technical amendments?|correction|correcting amendment)\b', title):
        score -= 15
        reasons.append('Technical change; check for a material correction before selecting')
    return {'version': RANK_VERSION, 'score': max(5, min(100, score)), 'reasons': reasons}


def rank_queue(db, queue='current', deadline=float('inf'), apply=True):
    """Refresh existing queue priorities; compare-and-set never steals a lease.

    Keyset pagination scans beyond the first page. It does not reopen archived,
    skipped, verified, or withheld jobs and preserves all paid checkpoints.
    """
    summary = {'scanned': 0, 'changed': 0}
    cursor = 0
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=30)).isoformat()
    while time.monotonic() < deadline:
        q = db.table('brief_job').select('id,source_type,source_metadata,priority,status,updated_at,source_revision,manual_request_id').in_(
            'status', ['pending', 'retry']).gt('id', cursor).order('id').limit(100)
        q = q.lt('development_date', cutoff) if queue == 'backfill' else q.or_(
            f'development_date.is.null,development_date.gte.{cutoff}')
        jobs = q.execute().data or []
        if not jobs:
            return summary
        for job in jobs:
            if time.monotonic() >= deadline:
                return {**summary, 'incomplete': True}
            cursor = job['id']
            summary['scanned'] += 1
            if job.get('manual_request_id'):
                continue
            rank = editorial_rank(job['source_type'], job.get('source_metadata') or {})
            if rank['score'] == job['priority']:
                continue
            if apply:
                rows = db.table('brief_job').update({'priority': rank['score']}).eq('id', job['id']).eq(
                    'status', job['status']).eq('updated_at', job['updated_at']).eq(
                    'source_revision', job['source_revision']).execute().data or []
                summary['changed'] += len(rows)
            else:
                summary['changed'] += 1
    return {**summary, 'incomplete': True}


def quality_passes(quality):
    return (isinstance(quality, dict) and quality.get('passed') is True
            and all(quality.get(k) is True for k in QUALITY_CHECKS)
            and quality.get('issues') == [])



def wording_only_failure(quality):
    """True when at least one check failed and every failure is a wording check."""
    if not isinstance(quality, dict) or any(not isinstance(quality.get(k), bool) for k in QUALITY_CHECKS):
        return False
    failed = {k for k in QUALITY_CHECKS if quality[k] is False}
    return bool(failed) and failed <= WORDING_CHECKS


EDITORIAL_WRITING = (
    'Write an explanation, not a condensed filing. Answer the reader question in the supplied selection plan. '
    'Identify the affected audience and concrete change, then develop at least two distinct source-supported '
    'points from the editorial plan in context, such as a limit on who is covered, a distinction readers could '
    'easily confuse, or what stays the same. The editorial plan, its reader question and its angles are private '
    'notes: never mention, number or label them in public text, and never write phrases such as "Angle 1" or '
    '"explanatory angles". Subheadings must name the subject itself, for example "Who must report" or '
    '"When the limit applies", not the type of explanation. '
    'Explain what changes and what does not only where the source supports that distinction. '
    'Separate announcement, enactment, applicability, effective and comment dates. Use the supplied as_of_date '
    'to avoid announcing past events as upcoming. Do not infer that a meeting took place just because its date passed. '
    'Do not present a codification of an older approval as a new approval. '
    'Keep quotations in the internal evidence fields; paraphrase public prose except for essential legal terms. '
    'Context consisting only of a docket number, agency name, filing history, generic importance, or repeated points is inadequate. '
    'Context must not repeat the dek or points, restate legal status, or end with a list of source excerpts. '
    'Use readable paragraphs and descriptive Markdown subheadings when useful. No filler or word-count target. '
    'If evidence cannot support useful explanation, report that limitation rather than inventing background. '
)

EDITORIAL_VERIFICATION = (
    'Also evaluate editorial_quality separately from factual support. Set each quality check explicitly. '
    'reader_value: the article answers a concrete question for an identifiable affected audience. '
    'adds_explanation: context develops at least two useful, supported distinctions, practical implications, '
    'limits, or background points beyond the bullets. context_not_metadata: context is not just filing details '
    'or legislative status. paraphrases_sources: public prose explains rather than stringing together quotations '
    'or lightly rearranging the source. timing_clear: proposals and operative changes are distinguished and '
    'past announcements are not described as upcoming relative to as_of_date. '
    'no_filler: every sentence states a specific fact, limit or consequence from the source; there are no '
    'platitudes, generic claims of importance, closing restatements, or references to the editorial plan '
    'or its angles. Quote the offending sentence in issues when this fails. '
    'plain_language: a reader with no legal background can follow every sentence. Legal terms are explained or '
    'replaced with everyday words, there are no statute citations or internal labels, and no fact is restated '
    'across the dek, points and context. Name the term or repeated fact in issues when this fails. '
    'A brief can be entirely factual and still fail quality. Fail unsupported negative claims (for example '
    'that a rule does not change some requirement) unless the source supports the distinction. '
    'Set factually_accurate separately from passed: true only when every claim, date, number, scope, exception '
    'and legal status is correct and complete, and every remaining issue is purely about wording, such as an '
    'unexplained term or a vague sentence. Set it false if any issue, in any field, involves a wrong, '
    'misleading, overbroad or missing fact, or if you are unsure. '
    'For every failed check, give specific repair feedback tied to the actual draft; never require padding. '
)
