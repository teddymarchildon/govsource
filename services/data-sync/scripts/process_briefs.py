#!/usr/bin/env python3
"""Discover durable source changes and generate verified briefs. Publication is DB-gated."""
from __future__ import annotations
import argparse
import json
import logging
import re
import sys
import time
from copy import deepcopy
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from typing import Any
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv

from bill_status import expiry_statement
from brief_ai import AI, BudgetExhausted, DraftLimitReached, ProviderPause, ProviderPaused, ResponseWithheld, validate_json_text, DRAFT, EXTRACTION, SELECTION, VERIFICATION, PROMPT_VERSION, SELECTION_COMPATIBLE_VERSIONS
from brief_requests import discover_requests
from brief_editorial import editorial_rank, rank_queue, quality_passes, wording_only_failure, EDITORIAL_WRITING, EDITORIAL_VERIFICATION
from brief_style import PLAIN_ENGLISH_STYLE, plain_definitions, repetition_issues, style_issues
from brief_prefilter import prefilter_reason, filter_queue
from brief_evidence import EvidenceUnavailable, EvidenceReviewRequired, build_packet, fingerprint, validate_packet
from generate_briefs_batch import dek_is_complete, slugify
from import_briefs_supabase import validate_manifest
from sync_common import create_supabase_client

log = logging.getLogger(__name__)
# Measured: v5 contexts (median 3,845 characters) were mostly restatement.
MAX_CONTEXT_CHARS = 4000
SOURCE_NAMES = {'bill':'congress','agency_document':'federal_register','cluster':'courtlistener'}

SELECTION_INSTRUCTIONS = (
    'Select only consequential developments that merit a substantive public-service explainer. '
    'There is no output quota: rejecting every candidate is acceptable. Require evidence of a concrete '
    'change in rights, obligations, eligibility, funding, safety, enforcement or an important legal precedent, '
    'plus enough evidence to explain the affected audience, practical change and material qualifications. '
    'A document being new, long, legally styled, or labeled a final rule is not enough. '
    'Skip individual routine permits, routine renewals, minor technical amendments and procedural deadlines '
    'unless the evidence establishes an unusual public consequence. Do not manufacture significance. '
    'Assess the original passages. '
    'Prioritize enactment, chamber passage, substantive executive orders, Supreme Court merits decisions, '
    'and consequential proposed/final agency actions. National reach and final legal effect are NOT prerequisites: '
    'sector-specific or regional changes to rights, obligations, benefits, safety, sanctions, permits, funding, '
    'or meaningful opportunities for public participation can be important. A notice can announce a substantive '
    'decision, license, proposal, withdrawal, or deadline; judge its contents, not its document label. '
    'Skip purely ceremonial actions, housekeeping with no practical change, routine meeting announcements, '
    'and ordinary bill introductions. An introduced bill may qualify only when its actual provisions support '
    'a consequential reader question and useful explanation; never describe it as an operative change. '
    'Return a reader_question, a one-sentence reader_value, and at least two distinct explanation_plan '
    'angles for selected items, each grounded in the passages. These are planning notes for the writer, '
    'not public copy: paraphrase, do not quote. They should establish the practical change, affected audience, '
    'and meaningful limits or distinctions, not just repeat the title or filing metadata. For rejected items '
    'use an empty reader_question, empty reader_value and empty explanation_plan. '
    'Score EVERY candidate, selected or not, on four integer scales from 0 to 25 so candidates can be ranked '
    'against each other. reach: how many people or organizations are directly affected (a single party is near 0; '
    'most households is near 25). magnitude: how much rights, costs, obligations, benefits or safety change for '
    'those affected. timeliness: how current the development is against as_of_date and whether readers can still '
    'act on it (comment, apply, comply, prepare). certainty: operative effect; enacted law, final rules, signed '
    'orders and merits decisions score high, proposals lower, introduced bills lowest. Use the full range: '
    'routine documents score low, and scores must not be inflated to justify selection. '
    'Judge timeliness against as_of_date. A past meeting notice without outcomes is not current coverage. '
    'Do not infer duplicate coverage merely because '
    'a document previously appeared on an agency website. Compare the supplied previous coverage: '
    'new_development is false only when it already covers this same development without a meaningful change '
    'or correction. Importance and novelty are separate decisions. Explain the concrete impact and decision.'
)


def restore_literal_quote(quote: str, source: str) -> str:
    # Formatting recovery only. Return the exact source substring; never use
    # approximate similarity to approve evidence or erase words/page markers.
    copied=quote.strip().strip('"“”')
    if len(copied)<12:
        return quote
    copied=re.sub(r'(?<=\w)-\s+(?=\w)','-',copied)
    pattern=r'\s+'.join(re.escape(word) for word in copied.split())
    pattern=pattern.replace(r'\-',r'-\s*')
    pattern=re.sub('["“”]',lambda _:r'(?:"|“|”|``|\'\')',pattern)
    # Sentence-initial capitalization only, never case-fold acronyms or words.
    if re.match(r'^[A-Za-z][a-z]',copied):
        pattern=f'[{copied[0].upper()}{copied[0].lower()}]'+pattern[1:]
    match=re.search(pattern,source)
    return match.group(0) if match else quote


def table_percent(literal: str, refs: list[dict], cited: str) -> bool:
    # Tables put "percent" in the column header, so a cell reads "158 1,038 15.2".
    # Accept only a quoted cell that follows another numeric cell and has no other
    # unit, from a passage that mentions percent. The verifier still checks meaning.
    if not literal.endswith('%') or not re.search(r'percent|%',cited,re.IGNORECASE):
        return False
    cell = re.compile(r'(?<![\w$.,])\d[\d,.]*\s+'+re.escape(literal[:-1])+r'(?![\d%]|[.,]\d|\s*[a-z$])')
    return any(cell.search(ref.get('quote','')) for ref in refs)


def citation_errors(claim: dict, passages: list[dict]) -> list[str]:
    by_id = {p['id']:p['text'] for p in passages}
    source_ids = {p['id']:p.get('source_id') for p in passages}
    if not isinstance(claim,dict) or not isinstance(claim.get('text'),str):
        return ['Invalid claim']
    if not claim['text'].strip():
        return []
    refs = claim.get('evidence') or []
    if not refs:
        return ['Claim has no supporting passage']
    errors = []
    for ref in refs:
        quote = ref.get('quote','')
        source = by_id.get(ref.get('passage_id'), '')
        if len(quote.strip()) >= 12 and quote not in source:
            # Recover only whitespace changes introduced when copying wrapped
            # government text. Store the literal original quote for the audit.
            pattern = r'\s+'.join(re.escape(word) for word in quote.strip().split())
            match = re.search(pattern,source)
            if match:
                quote = ref['quote'] = match.group(0)
            else:
                quote = ref['quote'] = restore_literal_quote(quote,source)
            if quote not in source and source_ids.get(ref.get('passage_id')):
                # A writer can copy the right quotation but mislabel its chunk.
                # Resolve only one literal match within the SAME source document.
                matches=[]
                for passage in passages:
                    if passage.get('source_id')!=source_ids[ref['passage_id']]:
                        continue
                    literal=restore_literal_quote(quote,passage['text'])
                    if len(literal.strip())>=12 and literal in passage['text']:
                        matches.append((passage['id'],literal))
                if len(matches)==1:
                    ref['passage_id'],ref['quote']=matches[0]
                    quote=ref['quote']
        if len(quote.strip()) < 12 or quote not in by_id.get(ref.get('passage_id'), ''):
            errors.append('Evidence quotation is missing or does not match its source')
    # Every numeric literal must occur in one of the cited passages. Semantic verification
    # checks whether the number belongs to the correct entity/date/qualification.
    cited = ' '.join(by_id.get(r.get('passage_id'),'') for r in refs)
    for number in re.findall(r'\b\d[\d,.%]*', claim['text']):
        literal=number.rstrip('.,')
        # "50%" and "50 percent" denote the same literal amount; the verifier
        # still checks the entity, denominator, and legal qualification.
        spelled_percent=(literal.endswith('%') and re.search(
            r'(?<![\d.,])'+re.escape(literal[:-1])+r'\s+percent\b',cited))
        if literal not in cited and not spelled_percent and not table_percent(literal,refs,cited):
            errors.append(f'Unsupported number: {number}')
    return errors


def selection_score(selection: dict) -> int:
    """Comparable 0-100 rank from four 0-25 scales; malformed parts count as zero."""
    scores = selection.get('scores') if isinstance(selection, dict) else None
    total = 0
    for key in ('reach', 'magnitude', 'timeliness', 'certainty'):
        value = scores.get(key) if isinstance(scores, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            total += max(0, min(25, value))
    return total


def draft_claims(draft: dict) -> dict[str, dict]:
    return {'title':draft['title'],'dek':draft['dek'],**{f'point_{i}':v for i,v in enumerate(draft['points'],1)},'context':draft['context']}


def literal_source_hints(claims: dict, passages: list[dict]) -> dict:
    """Offer original text for repair; approximate matches never validate a quote."""
    by_id={p['id']:p['text'] for p in passages}
    hints={}
    for field,claim in claims.items():
        for ref in claim.get('evidence',[]):
            source=by_id.get(ref.get('passage_id'),'')
            quote=ref.get('quote','')
            if not source or quote in source:
                continue
            tokens=list(re.finditer(r'\S+',source))
            words=quote.split()
            match=SequenceMatcher(None,words,[t.group() for t in tokens],autojunk=False).find_longest_match()
            if match.size<3:
                continue
            start=max(0,match.b-match.a-12)
            end=min(len(tokens),match.b+max(match.size,len(words)-match.a)+12)
            excerpt=source[tokens[start].start():tokens[end-1].end()]
            hints.setdefault(field,[]).append({'passage_id':ref['passage_id'],
                'original_source_excerpt':excerpt[:6000]})
    return hints


def validate_draft(draft: dict, packet: dict) -> list[str]:
    errors = []
    claims = draft_claims(draft)
    for field, claim in claims.items():
        errors.extend(f'{field}: {e}' for e in citation_errors(claim,packet['passages']))
        if field!='context' and not claim['text'].strip():
            errors.append(f'{field}: empty claim')
        errors.extend(style_issues(field, claim['text']))
    if not 1 <= len(draft['title']['text']) <= 180:
        errors.append('Headline length is invalid')
    if not 1 <= len(draft['dek']['text']) <= 300 or not dek_is_complete(draft['dek']['text']):
        errors.append('Dek must be a complete sentence of at most 300 characters')
    if not 3 <= len(draft['points']) <= 5 or any(len(p['text'])>900 for p in draft['points']):
        errors.append('Brief must contain three to five concise points')
    errors.extend(repetition_issues({field: claim['text'] for field, claim in claims.items()}))
    if len(draft['context']['text'])>MAX_CONTEXT_CHARS:
        errors.append(f'Context is too long: keep it under {MAX_CONTEXT_CHARS} characters by cutting repetition')
    if not draft['context']['text'].strip():
        errors.append('Context must explain the development beyond the key points')
    if not 1<=len(draft['policy_areas'])<=3 or any(not s.strip() or len(s)>100 for s in draft['policy_areas']):
        errors.append('Invalid topics')
    return errors


def claims_supported(report: dict, draft: dict) -> bool:
    expected = {k for k,v in draft_claims(draft).items() if v['text'].strip()}
    claims = report.get('claims') or []
    return (report.get('status_correct') is True and report.get('material_omissions') == []
            and len(claims)==len(expected) and {c.get('field') for c in claims}==expected
            and all(c.get('supported') is True for c in claims))


def verification_passes(report: dict, draft: dict) -> bool:
    return (report.get('passed') is True and report.get('factually_accurate') is True
            and quality_passes(report.get('editorial_quality'))
            and report.get('issues') == [] and claims_supported(report,draft))


def wording_review_notes(report: dict | None, draft: dict | None) -> str | None:
    """Editor notes for a factually sound draft held only for wording, else None."""
    if (not draft or not report or report.get('deterministic_passed') is not True
            or report.get('factually_accurate') is not True
            or not claims_supported(report,draft)
            or not wording_only_failure(report.get('editorial_quality'))):
        return None
    notes = [n.strip() for n in [*(report['editorial_quality'].get('issues') or []),*(report.get('issues') or [])] if n.strip()]
    if not notes:
        return None
    return ('Wording to fix before publishing. The automated checker found the facts supported but flagged:\n'
            + '\n'.join(f'- {n}' for n in dict.fromkeys(notes))
            + '\nDelete these notes once the wording is fixed.')[:12000]


def accepts_wording_review(db: Any, report: dict) -> bool:
    """Ask the database gate, which stays authoritative. Hold the draft if it is not installed yet."""
    try:
        return db.rpc('brief_wording_review_only',{'p_verification':report}).execute().data is True
    except Exception as exc:
        if getattr(exc,'code',None) != 'PGRST202':
            raise
        log.warning('Apply the wording_only_editor_review migration to send wording-only drafts to editors')
        return False


def assemble(job: dict, draft: dict) -> dict:
    packet = job['evidence']
    passages = {p['id']:p for p in packet['passages']}
    points = [{'id':f'point_{i}','text':c['text'].strip(),
               'source_refs':list(dict.fromkeys(passages[e['passage_id']]['source_id'] for e in c['evidence']))}
              for i,c in enumerate(draft['points'],1)]
    slug_base = slugify(draft['title']['text'])[:140].rstrip('-') or 'brief'
    return {'title':draft['title']['text'].strip(), 'slug':f"{slug_base}-brief-{job['id']}",
            'dek':draft['dek']['text'].strip(),'points':points,'context_markdown':draft['context']['text'].strip(),
            'policy_areas':draft['policy_areas'],'sources':packet['sources']}


def discover(db: Any, limit: int, deadline=float('inf')) -> dict:
    # Fetch only outstanding changes through a server-side filter; pagination never
    # repeatedly walks already processed rows.
    changes = db.rpc('pending_brief_source_changes',{'p_limit':limit}).execute().data or []
    counts = {'enqueued':0,'deferred':0}
    for change in changes:
        if time.monotonic() >= deadline:
            counts['incomplete'] = True
            break
        kind, item_id = change['item_type'],change['item_id']
        try:
            row = db.rpc('brief_source_bundle',{'p_type':kind,'p_id':item_id}).execute().data
            if not row:
                raise EvidenceReviewRequired('Source record was removed')
            packet = build_packet(db,kind,row)
            db.rpc('enqueue_brief_job',{'p_type':kind,'p_id':item_id,'p_revision':change['revision'],
                'p_fingerprint':fingerprint({'metadata':row,'packet':packet}),'p_development':packet['development_key'],
                'p_item_type':packet['item_type'],'p_metadata':row,'p_evidence':packet,'p_priority':packet['priority']}).execute()
            counts['enqueued']+=1
        except Exception as exc:
            # Compare revision so a new change cannot be delayed by an older failing read.
            delay = min(24,2**min(change['attempts'],5))
            error_kind = ('review' if isinstance(exc,EvidenceReviewRequired) else
                          'waiting' if isinstance(exc,EvidenceUnavailable) else 'temporary')
            db.table('brief_source_change').update({'attempts':change['attempts']+1,'error':str(exc)[:1000],
                'error_kind':error_kind,
                'next_attempt_at':(datetime.now(timezone.utc)+timedelta(hours=delay)).isoformat()}).eq('item_type',kind).eq('item_id',item_id).eq('revision',change['revision']).execute()
            counts['deferred']+=1
            log.warning('Source %s/%s deferred: %s',kind,item_id,exc)
    return counts


def complete(db: Any, job: dict, token: str, status: str, reason: str, *, draft=None, report=None, ai=None):
    validate_json_text([reason, draft, report])
    db.rpc('finish_brief_job',{'p_id':job['id'],'p_token':token,'p_status':status,'p_reason':reason,
        'p_draft':draft,'p_verification':report,'p_writer':ai.writer if ai else '',
        'p_verifier':ai.verifier if ai else '', 'p_prompt':PROMPT_VERSION}).execute()


def process(db: Any, job: dict, token: str, *, ai_factory=AI, deadline=None, provider_pause=None, shortlist=False) -> str:
    # Queued jobs can predate source validation and contain cached bad evidence.
    try:
        validate_packet(job['evidence'])
    except EvidenceReviewRequired as exc:
        complete(db,job,token,'withheld',str(exc))
        return 'withheld'
    packet = job['evidence']
    previous = db.table('brief').select('title,dek,points,context_markdown,status,editor_notes,published_at,generation_metadata').eq('primary_item_id',job['item_id']).in_('primary_item_type',[job['item_type'],job['source_type']]).order('published_at',desc=True).limit(5).execute().data or []
    reason = prefilter_reason(job,has_previous=bool(previous))
    if reason:
        complete(db,job,token,'skipped',reason)
        return 'skipped'
    ai = ai_factory(db,job['id'])
    ai.deadline = deadline
    if provider_pause is not None:
        ai.provider_pause = provider_pause
        provider_pause.check()
    work = job.get('work') or {}
    if work.get('prompt_version') in SELECTION_COMPATIBLE_VERSIONS:
        work={k:work[k] for k in ('selection','extracted','extraction_repair') if k in work}
    elif work.get('prompt_version') != PROMPT_VERSION:
        work={}
    work['prompt_version']=PROMPT_VERSION
    def checkpoint():
        validate_json_text(work)
        db.rpc('save_brief_work',{'p_id':job['id'],'p_token':token,'p_work':work}).execute()
    manual = bool(job.get('manual_request_id'))
    # Only an editor's request reaches here for an expired bill; see expired_reason.
    expired = job['source_type'] == 'bill' and expiry_statement(job['source_metadata'])
    expired_note = (f' Current status of this measure: {expired} The brief must say so plainly in the dek or a point, '
                    'and must not describe the measure as pending or as something Congress may still pass. ') if expired else ''
    instructions = SELECTION_INSTRUCTIONS + (
        ' An editor explicitly requested this source. Do not reject solely for age, routine topic, '
        'or previous coverage: this is a separate review draft, potentially replacing old coverage. '
        'Set new_development true for this requested treatment. Still require supported reader value '
        'and two useful explanatory angles; reject if the evidence cannot support them. Explain historical '
        'timing honestly and never invent an update to make an older document sound current.' if manual else '')
    # Editor requests are few and use different instructions, so they stay on the writer model.
    selection = work.get('selection') or ai.call('selection',instructions,
        {'metadata':job['source_metadata'],'passages':packet['passages'],'previous_coverage':previous,
         'as_of_date':datetime.now(timezone.utc).date().isoformat(),
         'triage':editorial_rank(job['source_type'],job['source_metadata'])}, SELECTION, screen=not manual)
    work['selection']=selection
    checkpoint()
    if selection.get('important') is not True or selection.get('new_development') is not True:
        complete(db,job,token,'skipped',selection['reason'])
        return 'skipped'
    plan = [angle for angle in selection.get('explanation_plan') or [] if isinstance(angle,str) and angle.strip()]
    if (not str(selection.get('reader_question') or '').strip()
            or not str(selection.get('reader_value') or '').strip() or len(plan) < 2):
        complete(db,job,token,'withheld','Editorial selection lacks a reader question, reader value and two explanatory angles',ai=ai)
        return 'withheld'
    if shortlist and not manual and job.get('selection_score') is None:
        # Passing selection earns a place on the shortlist, not a draft. Drafting
        # slots go to the highest-scoring shortlisted candidates, so an early
        # passable document cannot take a slot from a stronger later one.
        db.rpc('shortlist_brief_job',{'p_id':job['id'],'p_token':token,
            'p_score':selection_score(selection),'p_reason':selection['reason']}).execute()
        return 'shortlisted'
    extracted = work.get('extracted',[])
    for passage in packet['passages'][len(extracted):]:
        repair = work.get('extraction_repair') or {}
        if repair.get('passage_id') != passage['id']:
            repair = {'passage_id':passage['id'],'attempts':0,'feedback':[]}
        while repair['attempts'] < 3:
            if deadline and time.monotonic()>deadline:
                raise TimeoutError('Run time budget reached')
            prior=repair.get('previous')
            invalid=[i for i,fact in enumerate(prior['facts']) if citation_errors(fact,[passage])] if prior else []
            facts = ai.call('extract',
                'Extract factual claims and all material qualifications from this passage. Each fact needs a verbatim supporting '
                'quote (at least 12 characters) and this passage_id. Copy quotes exactly, including whitespace and punctuation; '
                'do not paraphrase quotes or insert ellipses. Every number in a claim must occur in this passage. '
                'Preserve dates, scope, exceptions and opinion type. Address validation feedback using the original passage. '
                'Do not require facts where the passage contains none. '
                'Prefer concise, atomic facts and short contiguous quotations. Preserve literal page markers and '
                'typesetting punctuation inside quotes; never join distant text with ellipses. Use separate evidence '
                'entries for separate quotations. On repair, return exactly one corrected fact for each zero-based '
                'repair_fact_indexes entry, in that order, and no other facts. Keep the fact supported, correcting '
                'its wording if needed. Already valid facts are preserved by the worker. '
                f'Every evidence entry must use passage_id "{passage["id"]}" exactly.',
                {'passage':passage,'previous_extraction':prior,'repair_fact_indexes':invalid,
                 'literal_source_hints':literal_source_hints(
                     {f'fact_{i+1}':prior['facts'][i] for i in invalid},[passage]) if prior else {},
                 'feedback':repair['feedback']},EXTRACTION)
            if prior:
                if len(facts['facts'])!=len(invalid):
                    repair.update(attempts=repair['attempts']+1,
                        feedback=[f'Return exactly {len(invalid)} corrected facts, one per repair_fact_indexes entry.'])
                    work['extraction_repair']=repair
                    checkpoint()
                    continue
                merged=deepcopy(prior)
                for index,replacement in zip(invalid,facts['facts']):
                    merged['facts'][index]=replacement
                merged['qualifications']=list(dict.fromkeys(prior.get('qualifications',[])+facts['qualifications']))
                facts=merged
            errors = [f'fact_{i}: {error}' for i,fact in enumerate(facts['facts'],1)
                      for error in citation_errors(fact,[passage])]
            if not errors:
                break
            repair.update(attempts=repair['attempts']+1,feedback=errors,previous=facts)
            work['extraction_repair']=repair
            checkpoint()
        else:
            # Invalid model content is a withheld editorial result, just like a
            # rejected draft. Transport/database errors still fail the worker.
            complete(db,job,token,'withheld','Extraction failed after two repairs',
                     report={'passed':False,'deterministic_passed':False,'issues':repair['feedback']},ai=ai)
            return 'withheld'
        work.pop('extraction_repair',None)
        extracted.append({'passage_id':passage['id'],**facts})
        work['extracted']=extracted
        checkpoint()
    feedback = work.get('feedback',[])
    last_draft, last_report = None,None
    for repair in range(work.get('repair',0),3):
        if deadline and time.monotonic()>deadline:
            raise TimeoutError('Run time budget reached')
        draft = work.get('draft') or ai.call('write',
            'Write a neutral, plain-English news brief: specific headline <=180 characters, one complete dek sentence <=300 '
            f'characters, 3-5 standalone points <=900 characters each, context <={MAX_CONTEXT_CHARS} characters '
            '(usually two to four short paragraphs), 1-3 topics. '
            'Every nonempty field needs supporting exact quotes and passage IDs from the extracted evidence. '
            'Context is required: explain the change, affected audience, timing and qualifications in connected paragraphs. '
            'Add useful source-supported detail beyond the key points; do not repeat them or pad to a word count. '
            'Explain prior policy or next steps only when the evidence supports them. Do not speculate about why it matters. '
            'Describe the actual change and affected parties where supported. Address repair feedback. '
            'When repairing, use the previous draft and fix the identified problems while preserving supported '
            'claims. Source excerpts are literal copying aids, not a substitute for evidence or validation. '
            + EDITORIAL_WRITING + PLAIN_ENGLISH_STYLE + expired_note,
            {'metadata':job['source_metadata'],'evidence':extracted,'feedback':feedback,
             'plain_definitions':plain_definitions(packet['passages']),
             'editorial_plan':selection,'as_of_date':datetime.now(timezone.utc).date().isoformat(),
             'previous_draft':work.get('previous_draft'),
             'literal_source_hints':literal_source_hints(draft_claims(work['previous_draft']),packet['passages'])
                 if work.get('previous_draft') else {}},DRAFT)
        feedback = validate_draft(draft,packet)
        if feedback:
            work.pop('draft',None)
            work.update({'repair':repair+1,'feedback':feedback,'previous_draft':draft})
            checkpoint()
            last_draft,last_report = draft,{'passed':False,'deterministic_passed':False,'issues':feedback}
            continue
        # Reuse this exact validated draft after a timeout/provider failure. A new
        # draft would discard paid work and require a fresh verification anyway.
        work['draft'] = draft
        checkpoint()
        if deadline and time.monotonic()>deadline:
            raise TimeoutError('Run time budget reached before verification')
        # Each verifier sees original source text, independent of the extractor.
        # Full packet within the explicit cap avoids checking only writer-selected excerpts.
        report = ai.call('verify',
            'Independently audit this brief against ALL original source passages, not the writer reasoning. '
            'Check EVERY factual claim including headline, dek, context, dates, amounts, affected entities, '
            'legal status, majority vs dissent, effective dates and unsupported stakes. Identify material omissions '
            'or qualifications that change the meaning. '
            'This is a concise brief, not an exhaustive abstract. An omitted detail is material only if it makes '
            'a stated claim misleading about scope, legal effect, timing, affected parties, or exceptions. '
            'Do not demand unrelated procedural history, citations to authority, or every provision merely '
            'because it appears in the source. Explain how each material omission changes a specific claim. '
            'Reject access-blocking/error pages as evidence. Confirm the passages describe the document '
            'identified by the metadata and reject a brief about an unrelated topic. '
            'Return exactly one claims entry for each nonempty field '
            '(title, dek, point_1 ... point_N, context). Any unsupported claim or material omission fails publication. '
            'Do not accept a quote merely because it exists; verify that it entails the entire claim. '
            + 'plain_definitions are vetted general background. A sentence that explains a legal term using one '
            'of them is supported without a source quote, but it must not be stretched into a claim about this '
            'specific document. '
            + EDITORIAL_VERIFICATION + expired_note,
            {'metadata':job['source_metadata'],'passages':packet['passages'],'claims':draft_claims(draft),
             'plain_definitions':plain_definitions(packet['passages']),
             'editorial_plan':selection,'as_of_date':datetime.now(timezone.utc).date().isoformat()},VERIFICATION,verify=True)
        report['passed'] = verification_passes(report,draft)
        report['deterministic_passed'] = True
        report['claim_evidence'] = draft_claims(draft)
        report['editorial_selection'] = selection
        last_draft,last_report = draft,report
        if report['passed']:
            assembled = assemble(job,draft)
            validate_manifest([{**assembled,'primary_record':{'type':job['item_type']}}])
            complete(db,job,token,'verified',selection['reason'],draft=assembled,report=report,ai=ai)
            return 'verified'
        feedback = report.get('issues',[])+report.get('material_omissions',[])+[c['reason'] for c in report['claims'] if not c['supported']]
        if not quality_passes(report.get('editorial_quality')):
            feedback += (report.get('editorial_quality') or {}).get('issues', []) or ['Draft fails the editorial-quality rubric; add supported explanation, not filing metadata or repeated points.']
        feedback = feedback or ['The checker did not confirm factual accuracy. Recheck every claim against its evidence.']
        work.pop('draft',None)
        work.update({'repair':repair+1,'feedback':feedback,'previous_draft':draft})
        checkpoint()
    notes = wording_review_notes(last_report,last_draft)
    if notes:
        last_report['editor_notes'] = notes
        if accepts_wording_review(db,last_report):
            assembled = assemble(job,last_draft)
            validate_manifest([{**assembled,'primary_record':{'type':job['item_type']}}])
            complete(db,job,token,'verified',selection['reason'],draft=assembled,report=last_report,ai=ai)
            log.info('Job %s goes to editorial review with wording notes',job['id'])
            return 'verified'
    complete(db,job,token,'withheld','Verification failed after two repairs',draft=last_draft,report=last_report,ai=ai)
    return 'withheld'


def publish_ready(db: Any, limit: int) -> int:
    overview = db.rpc('brief_pipeline_overview',{}).execute().data
    settings = overview['settings']
    log.info('brief_publication_status %s',json.dumps({'enabled':settings['publication_enabled'],
        'daily_limit':settings['daily_publication_limit'],'verified':overview['counts'].get('verified',0),
        'spending':overview['spending']}))
    review_required = settings.get('editorial_review_required', True)
    if not review_required and not settings['publication_enabled']:
        log.warning('Publication is paused; verified briefs remain queued')
        return 0
    jobs = db.rpc('publishable_brief_jobs',{'p_limit':limit}).execute().data or []
    published = 0
    for job in jobs:
        result = db.rpc('stage_verified_brief' if review_required else 'publish_verified_brief',{'p_job':job['id']}).execute().data
        if result:
            published += 1
            log.info('%s verified job %s as brief %s', 'Staged for review' if review_required else 'Published',job['id'],result)
        else:
            log.warning('Publication held for job %s: database gate (pause, daily cap, source change, or edited coverage)',job['id'])
    return published


def process_queue(db, limit, deadline, queue='current', provider_pause=None):
    provider_pause = provider_pause or ProviderPause()
    summary = {'failed':0, 'processed':0, 'claimed':0}
    drafting = True
    for _ in range(limit):
        if provider_pause.stopped.is_set() or time.monotonic()>deadline-180:
            break
        token = str(uuid4())
        rows = []
        if drafting:
            # Draft the best shortlisted candidate while today's paced slots allow,
            # then spend the rest of the run screening new candidates.
            rows = db.rpc('claim_shortlisted_brief_job',{'p_token':token}).execute().data or []
            drafting = bool(rows)
        if not rows:
            rows = db.rpc('claim_brief_job',{'p_token':token,'p_queue':queue}).execute().data or []
        if not rows:
            break
        job = rows[0]
        summary['claimed'] += 1
        try:
            provider_pause.check()
            status = process(db,job,token,deadline=deadline-180,provider_pause=provider_pause,shortlist=True)
            summary[status]=summary.get(status,0)+1
            summary['processed'] += 1
        except ProviderPaused as exc:
            provider_pause.stopped.set()
            # Return this lease without spending a job retry or discarding its
            # saved selection/extraction. Only the owning worker may release it.
            now = datetime.now(timezone.utc)
            result = db.table('brief_job').update({'status': 'retry',
                'attempts': max(0, job.get('attempts', 1)-1),
                'lease_token': None, 'lease_until': None,
                'next_attempt_at': (now+timedelta(seconds=min(provider_pause.retry_after_seconds, 315360000))).isoformat(),
                'last_error': str(exc)[:1000], 'updated_at': now.isoformat()
            }).eq('id',job['id']).eq('lease_token',token).eq('status','processing').gt('lease_until',now.isoformat()).execute()
            if not result.data:
                raise RuntimeError('Job lease lost while pausing provider work')
            summary['provider_paused'] = summary.get('provider_paused',0)+1
            log.warning('Job %s deferred; provider paused: %s', job['id'], exc)
            break
        except ResponseWithheld as exc:
            complete(db,job,token,'withheld',str(exc)[:1000])
            summary['withheld']=summary.get('withheld',0)+1
            summary['processed'] += 1
            log.warning('Job %s withheld for review: %s',job['id'],exc)
        except TimeoutError:
            db.rpc('defer_brief_budget',{'p_id':job['id'],'p_token':token,'p_budget':False}).execute()
            break
        except DraftLimitReached as exc:
            if job.get('selection_score') is not None and not job.get('manual_request_id'):
                # Keep its rank and compete again tomorrow instead of waiting in the retry queue.
                db.rpc('shortlist_brief_job',{'p_id':job['id'],'p_token':token,
                    'p_score':job['selection_score'],'p_reason':job.get('reason') or ''}).execute()
                drafting = False
            else:
                db.rpc('defer_brief_budget',{'p_id':job['id'],'p_token':token}).execute()
            summary['draft_limit_deferred'] = summary.get('draft_limit_deferred',0)+1
            log.info('%s; continuing selection of other candidates',exc)
            continue
        except BudgetExhausted as exc:
            db.rpc('defer_brief_budget',{'p_id':job['id'],'p_token':token}).execute()
            log.info('%s',exc)
            break
        except Exception as exc:
            summary['failed']+=1
            complete(db,job,token,'retry',str(exc)[:1000])
            log.exception('Job %s failed',job['id'])
    return summary


def require_shortlist_schema(db: Any) -> None:
    """Fail before claiming work if the scored-shortlist migration is missing."""
    try:
        db.table('brief_job').select('selection_score').limit(1).execute()
    except Exception as exc:
        raise SystemExit('Apply the scored_brief_shortlist migration before running this worker: '+str(exc)[:300])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit',type=int,default=10)
    parser.add_argument('--discovery-limit',type=int,default=100)
    parser.add_argument('--max-minutes',type=int,default=20)
    parser.add_argument('--workers',type=int,choices=(1,2,3,4),default=1)
    parser.add_argument('--queue',choices=('current','backfill'),default='current')
    parser.add_argument('--discover-only',action='store_true')
    parser.add_argument('--prefilter-only',action='store_true',help='Apply free conservative filters without AI calls')
    parser.add_argument('--prefilter-dry-run',action='store_true',help='Preview free filters without changing jobs')
    parser.add_argument('--rank-dry-run',action='store_true',help='Preview free editorial queue ranking without model calls or writes')
    parser.add_argument('--seed-days',type=int,help='Queue existing unbriefed records updated in the prior 1-90 days')
    parser.add_argument('--publish',action='store_true',help='Publish verified jobs only when DB publication switch is enabled')
    parser.add_argument('--publish-only',action='store_true',help='Drain verified results without discovery or model calls')
    args = parser.parse_args()
    if not 1<=args.limit<=100 or not 1<=args.discovery_limit<=1000 or not 1<=args.max_minutes<=20:
        parser.error('Limits: jobs 1-100, discovery 1-1000, minutes 1-20')
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    db = create_supabase_client()
    deadline = time.monotonic()+args.max_minutes*60
    if args.rank_dry_run:
        log.info('brief_ranking_summary %s',json.dumps(rank_queue(db,args.queue,deadline=deadline,apply=False)))
        return 0
    if args.prefilter_only or args.prefilter_dry_run:
        log.info('brief_prefilter_summary %s',json.dumps(filter_queue(db,args.queue,apply=not args.prefilter_dry_run,deadline=deadline)))
        return 0
    if args.publish_only:
        log.info('brief_pipeline_summary %s',json.dumps({'published':publish_ready(db,args.limit)}))
        return 0
    if args.seed_days is not None:
        if not 1<=args.seed_days<=90:
            parser.error('--seed-days must be 1-90')
        log.info('Seeded %s source changes',db.rpc('seed_brief_source_changes',{'p_days':args.seed_days}).execute().data)
    if not args.discover_only:
        require_shortlist_schema(db)
        discover_requests(db, deadline=min(deadline-180,time.monotonic()+120))
    summary = discover(db,args.discovery_limit,deadline=min(deadline-180,time.monotonic()+300))
    if not args.discover_only:
        log.info('brief_prefilter_summary %s',json.dumps(filter_queue(db,args.queue,apply=True,deadline=deadline-180)))
        log.info('brief_ranking_summary %s',json.dumps(rank_queue(db,args.queue,deadline=deadline-180)))
    summary['failed'] = 0
    if not args.discover_only:
        # Each worker owns its HTTP client; database claims and budget reservations
        # remain atomic across workers. The combined job limit is unchanged.
        provider_pause = ProviderPause()
        def worker(index):
            limit = args.limit//args.workers + int(index < args.limit%args.workers)
            return process_queue(create_supabase_client(),limit,deadline,args.queue,provider_pause=provider_pause)
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for result in pool.map(worker,range(args.workers)):
                for key,value in result.items():
                    summary[key]=summary.get(key,0)+value
    if args.publish:
        summary['published']=publish_ready(db,args.limit)
    summary['queue']=args.queue
    log.info('brief_pipeline_summary %s',json.dumps(summary))
    return 1 if summary['failed'] or summary.get('provider_paused') else 0


if __name__=='__main__':
    sys.exit(main())
