#!/usr/bin/env python3
"""Synchronize Federal Register documents and storage objects safely."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import date, datetime
from typing import Any, Dict, Iterator, List, Optional

import httpx
from dotenv import load_dotenv
from sync_common import (
    RateLimiter,
    RunStats,
    UpstreamAPIError,
    build_http_session,
    download_bytes,
    error_status,
    create_supabase_client,
    get_json,
    upload_bytes,
    upsert_preserving_missing,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

BASE_URL = "https://www.federalregister.gov/api/v1"
REQUESTS_PER_HOUR = 1000
RATE_LIMITER = RateLimiter(3600 / REQUESTS_PER_HOUR)

PRESIDENTIAL_TERMS: List[Dict[str, Any]] = [
    {"name": "Donald Trump", "start": date(2025, 1, 20), "end": date(2029, 1, 20)},
    {"name": "Joe Biden", "start": date(2021, 1, 20), "end": date(2025, 1, 20)},
    {"name": "Donald Trump", "start": date(2017, 1, 20), "end": date(2021, 1, 20)},
    {"name": "Barack Obama", "start": date(2009, 1, 20), "end": date(2017, 1, 20)},
    {"name": "George W. Bush", "start": date(2001, 1, 20), "end": date(2009, 1, 20)},
    {"name": "Bill Clinton", "start": date(1993, 1, 20), "end": date(2001, 1, 20)},
]


def get_president_by_date(signing_date: Optional[str]) -> Optional[str]:
    if not signing_date:
        return None
    try:
        signed = datetime.strptime(signing_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        logger.warning("Invalid signing date: %s", signing_date)
        return None
    return next(
        (
            term["name"]
            for term in PRESIDENTIAL_TERMS
            if term["start"] <= signed < term["end"]
        ),
        None,
    )


class FederalRegisterClient:
    def __init__(self) -> None:
        self.session = build_http_session()

    def documents(
        self,
        *,
        agency_id: Optional[str],
        document_type: Optional[str],
        page_size: int,
        max_pages: Optional[int],
        start_page: int,
    ) -> Iterator[Dict[str, Any]]:
        """Yield newest documents first, fetching the next page only as needed."""
        page = start_page
        processed = 0
        while max_pages is None or processed < max_pages:
            params = {
                "conditions[agencies][]": agency_id,
                "conditions[type][]": document_type,
                "per_page": page_size,
                "page": page,
                "order": "newest",
            }
            payload = get_json(
                self.session,
                f"{BASE_URL}/documents.json",
                params={
                    key: value for key, value in params.items() if value is not None
                },
                rate_limiter=RATE_LIMITER,
            )
            results = payload.get("results") or []
            if not isinstance(results, list):
                raise UpstreamAPIError("Federal Register results was not a list")
            yield from (item for item in results if isinstance(item, dict))
            processed += 1
            total_pages = int(payload.get("total_pages") or page)
            if page >= total_pages:
                break
            page += 1

    def detail(self, document_number: str) -> Dict[str, Any]:
        return get_json(
            self.session,
            f"{BASE_URL}/documents/{document_number}.json",
            rate_limiter=RATE_LIMITER,
        )

    def download(self, url: str) -> tuple[bytes, str]:
        return download_bytes(self.session, url, rate_limiter=RATE_LIMITER)


def upload_document_files(
    supabase: Any,
    client: FederalRegisterClient,
    detail: Dict[str, Any],
    existing: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    number = detail["document_number"]
    paths: Dict[str, str] = {}
    existing = existing or {}
    missing = []
    for source_key, path_key, folder, extension, default_type in (
        ("pdf_url", "pdf_file_path", "pdfs", "pdf", "application/pdf"),
        ("body_html_url", "html_file_path", "html", "html", "text/html"),
        ("full_text_xml_url", "xml_file_path", "xml", "xml", "application/xml"),
    ):
        url = detail.get(source_key)
        if not url:
            continue
        stored_url_key = {
            "pdf_url": "pdf_url",
            "body_html_url": "html_url",
            "full_text_xml_url": "xml_url",
        }[source_key]
        if existing.get(path_key) and existing.get(stored_url_key) == url:
            paths[path_key] = existing[path_key]
            continue
        try:
            content, content_type = client.download(url)
        except UpstreamAPIError as exc:
            if error_status(exc) not in (404, 410):
                raise
            missing.append(source_key)
            logger.warning(
                "Document %s: unavailable %s; will retry on recovery scans",
                number,
                source_key,
            )
            continue
        path = f"{folder}/{number}.{extension}"
        try:
            paths[path_key] = upload_bytes(
                supabase,
                "agency-docs",
                path,
                content,
                content_type or default_type,
            )
        except Exception as exc:
            if source_key != "pdf_url" or error_status(exc) != 413:
                raise
            # Keep the official PDF URL, but still archive the text formats.
            # Never claim a storage path for an object that was rejected.
            missing.append(source_key)
            logger.warning(
                "Document %s: PDF exceeds storage limit (%d bytes); "
                "retaining source URL and trying HTML/XML",
                number, len(content),
            )
    if (
        missing
        and not paths
        and not any(
            existing.get(key)
            for key in ("pdf_file_path", "html_file_path", "xml_file_path")
        )
    ):
        raise UpstreamAPIError(f"No usable content available for document {number}")
    return paths


def stored_document(supabase: Any, number: str) -> Optional[Dict[str, Any]]:
    result = (
        supabase.table("agency_document")
        .select(
            "id,pdf_url,html_url,xml_url,pdf_file_path,html_file_path,xml_file_path"
        )
        .eq("remote_document_number", number)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


def stored_content_complete(row: Dict[str, Any]) -> bool:
    formats = (
        ("pdf_url", "pdf_file_path"),
        ("html_url", "html_file_path"),
        ("xml_url", "xml_file_path"),
    )
    return any(row.get(path) for _, path in formats) and all(
        not row.get(url) or row.get(path) for url, path in formats
    )


def agency_ids_for_document(supabase: Any, detail: Dict[str, Any]) -> List[str]:
    ids: List[str] = []
    for agency in detail.get("agencies") or []:
        remote_id = agency.get("id")
        if remote_id is None:
            continue
        result = (
            supabase.table("agency")
            .select("id")
            .eq("remote_agency_id", remote_id)
            .execute()
        )
        if result.data:
            ids.append(result.data[0]["id"])
        else:
            logger.warning("Agency %s is not present locally", remote_id)
    return ids


def document_row(detail: Dict[str, Any]) -> Dict[str, Any]:
    row = {
        "title": detail.get("title"),
        "type": detail.get("type"),
        "subtype": detail.get("subtype") or "",
        "publication_date": detail.get("publication_date"),
        "signing_date": detail.get("signing_date"),
        "pdf_url": detail.get("pdf_url"),
        "html_url": detail.get("body_html_url"),
        "xml_url": detail.get("full_text_xml_url"),
        "abstract": detail.get("abstract") or "",
        "remote_document_number": detail.get("document_number"),
    }
    if row["type"] == "Presidential Document":
        president = get_president_by_date(row["signing_date"])
        if president:
            row["president"] = president
    return row


def document_exists(supabase: Any, document_number: str) -> bool:
    result = (
        supabase.table("agency_document")
        .select("id")
        .eq("remote_document_number", document_number)
        .limit(1)
        .execute()
    )
    return bool(result.data)


def write_document(
    supabase: Any,
    client: FederalRegisterClient,
    number: str,
    existing: Optional[Dict[str, Any]],
    *,
    skip_storage: bool,
) -> None:
    detail = client.detail(number)
    row = document_row(detail)
    if not row["remote_document_number"]:
        raise UpstreamAPIError(
            f"Detail response for {number} is missing its number"
        )
    if not skip_storage:
        row.update(upload_document_files(supabase, client, detail, existing))
    result = upsert_preserving_missing(
        supabase,
        "agency_document",
        row,
        "remote_document_number",
    )
    if not result.data:
        raise RuntimeError(f"Document upsert returned no ID for {number}")
    supabase.rpc(
        "replace_agency_document_relationships",
        {
            "p_agency_document_id": result.data[0]["id"],
            "p_agency_ids": agency_ids_for_document(supabase, detail),
        },
    ).execute()
    if os.getenv('BRIEF_PIPELINE_TRACKING') == '1':
        supabase.rpc('note_brief_source_refresh', {
            'p_type': 'agency_document', 'p_id': result.data[0]['id'],
        }).execute()


def sync_document(
    supabase: Any,
    client: FederalRegisterClient,
    number: str,
    existing: Optional[Dict[str, Any]],
    *,
    skip_storage: bool,
) -> None:
    """Every write is idempotent, so a dropped database connection is safe to replay."""
    for attempt in range(3):
        try:
            write_document(supabase, client, number, existing, skip_storage=skip_storage)
            return
        except httpx.TransportError as exc:
            if attempt == 2:
                raise
            logger.warning("Retrying document %s (attempt %d/3): %s", number, attempt + 2, exc)
            time.sleep(2 ** (attempt + 1))


def sync_documents_to_supabase(
    supabase: Any,
    client: FederalRegisterClient,
    *,
    agency_id: Optional[str] = None,
    document_type: Optional[str] = None,
    per_page: int = 100,
    max_pages: Optional[int] = None,
    skip_storage: bool = False,
    start_page: int = 1,
    stop_on_existing: bool = False,
    skip_complete: bool = False,
    document_numbers: Optional[List[str]] = None,
) -> RunStats:
    documents = (
        [{"document_number": number} for number in document_numbers]
        if document_numbers
        else client.documents(
            agency_id=agency_id,
            document_type=document_type,
            page_size=per_page,
            max_pages=max_pages,
            start_page=start_page,
        )
    )
    stats = RunStats()
    for document in documents:
        stats.fetched += 1
        try:
            number = document.get("document_number")
            if not number:
                raise UpstreamAPIError("Document is missing document_number")
            if stop_on_existing and document_exists(supabase, number):
                stats.skipped += 1
                logger.info("Stopping at existing Federal Register document %s", number)
                break
            existing = stored_document(supabase, number) if skip_complete else None
            if existing and stored_content_complete(existing):
                stats.skipped += 1
                continue
            sync_document(supabase, client, number, existing, skip_storage=skip_storage)
            stats.written += 1
        except Exception as exc:
            stats.failed += 1
            logger.exception(
                "Failed to sync document %s: %s", document.get("document_number"), exc
            )
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agency-id")
    parser.add_argument(
        "--document-type",
        choices=["RULE", "PRORULE", "NOTICE", "PRESDOCU"],
        default="PRESDOCU",
    )
    parser.add_argument("--per-page", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=50)
    parser.add_argument("--start-page", type=int, default=1)
    parser.add_argument("--skip-storage", action="store_true")
    parser.add_argument(
        "--skip-complete",
        action="store_true",
        help="Scan every bounded page, skipping records whose advertised formats are already stored",
    )
    parser.add_argument(
        "--document-number",
        action="append",
        help="Recover this document directly; repeat for multiple documents, bypassing listing pagination",
    )
    parser.add_argument(
        "--stop-on-existing",
        action="store_true",
        help=(
            "stop at the first document already in the database; use only with "
            "newest-first incremental syncs"
        ),
    )
    args = parser.parse_args()
    if args.skip_complete and args.stop_on_existing:
        parser.error("--skip-complete and --stop-on-existing are mutually exclusive")
    if args.document_number and args.stop_on_existing:
        parser.error("--document-number cannot be combined with --stop-on-existing")

    load_dotenv()
    try:
        stats = sync_documents_to_supabase(
            create_supabase_client(),
            FederalRegisterClient(),
            agency_id=args.agency_id,
            document_type=args.document_type,
            per_page=args.per_page,
            max_pages=args.max_pages,
            skip_storage=args.skip_storage,
            start_page=args.start_page,
            stop_on_existing=args.stop_on_existing,
            skip_complete=args.skip_complete,
            document_numbers=args.document_number,
        )
    except Exception as exc:
        logger.exception("Federal Register sync failed: %s", exc)
        return 1
    stats.log("federal-register-documents")
    return 1 if stats.failed else 0


if __name__ == "__main__":
    sys.exit(main())
