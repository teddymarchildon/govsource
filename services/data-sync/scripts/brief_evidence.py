"""Versioned, complete text packets from the application's existing Storage buckets."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

import html2text

from bill_status import expiry_statement
from generate_briefs_batch import congress_url
from sync_common import error_status
from brief_editorial import editorial_rank

MAX_DOCUMENT_CHARS = 300_000
CHUNK_CHARS = 18_000


class EvidenceUnavailable(ValueError):
    pass


class EvidenceReviewRequired(EvidenceUnavailable):
    """Retrying unchanged source material cannot resolve this condition."""


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def clean_text(value: str, markup: bool = False) -> str:
    if markup:
        value = re.sub(r'<(script|style)\b[^>]*>.*?</\1>', '', value, flags=re.I | re.S)
        value = html2text.html2text(value)
    return re.sub(r'\n{3,}', '\n\n', value).strip()


def is_access_page(text: str) -> bool:
    """Recognize interstitials, without rejecting documents discussing CAPTCHA policy."""
    normalized = re.sub(r'\s+', ' ', text).lower()
    return any(marker in normalized for marker in (
        'your request has been flagged as potentially automated',
        'due to aggressive automated scraping of federalregister.gov',
        'verify you are human',
        'checking your browser before accessing',
        'enable javascript and cookies to continue',
    )) or bool(re.search(
        r'(?im)^\s*(?:#{1,6}\s*)?(?:403 forbidden|access denied|'
        r'just a moment|robot check)\s*[.!]?\s*$', text))


def validate_packet(packet: dict) -> None:
    if any(is_access_page(p['text']) for p in packet['passages']):
        raise EvidenceReviewRequired('Stored source is an access-blocking page; recover document text')


def read_text(db: Any, options: list[tuple[str, Any, bool]]) -> str:
    read_error = None
    blocked = False
    for bucket, path, markup in options:
        if not path:
            continue
        try:
            raw = db.storage.from_(bucket).download(path)
            text = clean_text(raw.decode('utf-8', errors='strict'), markup)
            if is_access_page(text):
                blocked = True
                continue  # Try another stored representation of the same document.
            if len(text) >= 120:
                if len(text) > MAX_DOCUMENT_CHARS:
                    raise EvidenceReviewRequired('Source exceeds processing limit; full text must not be truncated')
                return text
        except EvidenceUnavailable:
            raise
        except Exception as exc:
            # A service outage is retryable, not a permanent absence of evidence.
            if not isinstance(exc,UnicodeDecodeError) and error_status(exc) != 404:
                read_error = exc
            continue
    if read_error is not None:
        raise read_error
    if blocked:
        raise EvidenceReviewRequired('Stored source is an access-blocking page; recover document text')
    raise EvidenceUnavailable('Complete readable source text is not yet stored; retry after source recovery')


def chunks(text: str) -> list[str]:
    """Cover every character, preserving paragraph breaks and stable chunk locators."""
    result = []
    while text:
        end = min(len(text), CHUNK_CHARS)
        if end < len(text):
            boundary = text.rfind('\n', end // 2, end)
            if boundary > 0:
                end = boundary + 1
        result.append(text[:end])
        text = text[end:]
    return result


def bill_status_text(row: dict, now: datetime | None = None) -> str:
    """Readable status lines. Raw JSON invited quoting field names such as law_enacted_date."""
    lines = [f"Title: {row.get('title') or 'Not recorded'}",
             f"Introduced: {row.get('introduced_date') or 'Not recorded'}",
             f"Became law: {row.get('law_enacted_date') or 'No enactment recorded'}"]
    if row.get('law_number'):
        lines.append(f"Public law number: {row['law_number']}")
    expired = expiry_statement(row, now)
    if expired:
        lines.append(f'Current status: {expired}')
    lines.append('Actions, newest first:')
    lines += [f"{str(a.get('date') or 'Undated')[:10]}: {a.get('text') or ''}".rstrip()
              for a in row.get('actions') or []] or ['No actions recorded']
    return '\n'.join(lines)


def build_packet(db: Any, source_type: str, row: dict) -> dict:
    documents = []
    if source_type == 'bill':
        if row.get('sync_pending') or set(row.get('sync_missing_fields') or []) & {'actions','texts'}:
            raise EvidenceUnavailable('Bill source refresh is incomplete; await text and actions')
        versions = row.get('texts') or []
        if not versions:
            raise EvidenceUnavailable('Bill text has not arrived')
        latest_date = max(str(t.get('date') or '') for t in versions)
        latest = [t for t in versions if str(t.get('date') or '') == latest_date]
        if len(latest) != 1:
            raise EvidenceReviewRequired('Latest bill text version is ambiguous')
        version = latest[0]
        if row.get('law_enacted_date') and not re.search(r'enrolled|public law|private law', str(version.get('type')), re.I):
            raise EvidenceUnavailable('Enacted bill is missing its enrolled or law text')
        action = (row.get('actions') or [{}])[0]
        if (str(action.get('date') or '')[:10] > str(version.get('date') or '')[:10]
                and re.search(r'passed|agreed to|amend', str(action.get('text')), re.I)):
            raise EvidenceUnavailable('Latest legislative action is newer than the stored text; await matching text')
        text = read_text(db, [('bill-htmls', version.get('html_file_path'), True), ('bill-xmls', version.get('xml_file_path'), True)])
        documents.append((f"Bill text: {version.get('type')} ({version.get('date')})", version.get('html_url') or version.get('xml_url') or congress_url(row), text))
        # Actions are an explicit source, separate from potentially older bill text.
        documents.append(('Congress.gov bill status and actions', congress_url(row), bill_status_text(row)))
        item_type = 'law' if row.get('law_enacted_date') else 'bill'
        latest_action = (row.get('actions') or [{}])[0]
        development = fingerprint({'action': latest_action, 'version': version.get('type'), 'date': version.get('date'), 'law': row.get('law_enacted_date')})
        priority = 95 if item_type == 'law' else 65 if re.search('passed|agreed to', str(latest_action.get('text')), re.I) else 35
    elif source_type == 'agency_document':
        # Use document bodies already saved in Storage, never a live landing page
        # or the metadata abstract. Prefer XML; fall back to validated stored HTML.
        text = read_text(db, [('agency-docs', row.get('xml_file_path'), True), ('agency-docs', row.get('html_file_path'), True)])
        number = row['remote_document_number']
        documents.append((row['title'], f'https://www.federalregister.gov/d/{number}', text))
        item_type = 'executive_order' if row.get('subtype') == 'Executive Order' else 'agency_document'
        development = str(number)  # Corrections to the same document are held for explicit correction, not duplicate stories.
        priority = 90 if item_type == 'executive_order' else 70 if row.get('type') in ('Rule','Proposed Rule') else 30
    elif source_type == 'cluster':
        if row.get('court') != 'scotus':
            raise EvidenceUnavailable('Initial court coverage is Supreme Court only')
        opinions = row.get('opinions') or []
        if not opinions or not any(o.get('type') in ('010combined','020lead') for o in opinions):
            raise EvidenceUnavailable('Lead or combined opinion not available')
        for opinion in opinions:
            text = read_text(db, [('opinions', opinion.get('text_file_path'), False), ('opinions', opinion.get('html_file_path'), True)])
            documents.append((f"{row['case_name']} — opinion {opinion['remote_id']} ({opinion.get('type')})", f"https://www.courtlistener.com/opinion/{row['remote_id']}/{row['slug']}/", text))
        item_type, development, priority = 'cluster', str(row['remote_id']), 85
    else:
        raise EvidenceUnavailable('Unsupported source')
    if sum(len(d[2]) for d in documents) > MAX_DOCUMENT_CHARS:
        raise EvidenceReviewRequired('Combined source packet exceeds processing limit')
    sources, passages = [], []
    for i, (label, url, text) in enumerate(documents, 1):
        source_id = f'source_{i}'
        sources.append({'id': source_id, 'label': label[:160], 'url': url})
        for n, part in enumerate(chunks(text), 1):
            passages.append({'id': f'{source_id}_section_{n}', 'source_id': source_id, 'text': part})
    rank = editorial_rank(source_type, row)
    return {'item_type': item_type, 'development_key': f'{source_type}:{row["id"]}:{development}',
            'priority': rank['score'], 'editorial_rank': rank, 'sources': sources, 'passages': passages}
