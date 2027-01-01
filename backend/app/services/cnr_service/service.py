"""
Core async service layer for CNR lookup & document retrieval.
Handles validation, DB caching, per-CNR locking, and browser concurrency control.
"""

import os
import re
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, Tuple

from fastapi import HTTPException, status

from .config import CACHE_TTL_HOURS, MAX_CONCURRENT_SCRAPES, DOCUMENTS_DIR
from .db import (
    init_db,
    get_case_by_cnr,
    store_case_metadata,
    insert_parties,
    save_documents,
    get_document_by_id,
)
from .scraper import scrape_case
from .pdf_parser import parse_parties_from_text
from .pg_store import save_case_to_postgres, get_document_from_postgres

logger = logging.getLogger(__name__)

_SCRAPE_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_SCRAPES)
_CNR_LOCKS: Dict[str, asyncio.Lock] = {}


def _get_cnr_lock(cnr: str) -> asyncio.Lock:
    lock = _CNR_LOCKS.get(cnr)
    if lock is None:
        lock = asyncio.Lock()
        _CNR_LOCKS[cnr] = lock
    return lock


def validate_cnr(cnr: str) -> str:
    cleaned = re.sub(r"\s+", "", (cnr or "")).upper()
    if not re.fullmatch(r"[A-Z0-9]{16}", cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid CNR number. Expected exactly 16 alphanumeric characters (e.g., TNCH010012342023).",
        )
    return cleaned


def _is_cache_fresh(last_updated: Optional[str]) -> bool:
    if not last_updated or CACHE_TTL_HOURS <= 0:
        return False
    try:
        updated_dt = datetime.strptime(last_updated, "%Y-%m-%d %H:%M:%S")
        return datetime.utcnow() - updated_dt < timedelta(hours=CACHE_TTL_HOURS)
    except Exception:
        return False


def format_case_response(
    case_record: Dict[str, Any],
    download_base_path: str = "/api/qc/cnr-documents",
    cached: bool = False,
    include_text: bool = False,
) -> Dict[str, Any]:
    """Format a stored case record into the public JSON response with download/preview URLs."""
    base = download_base_path.rstrip("/")
    documents_out = []
    for doc in case_record.get("documents", []):
        file_exists = bool(doc.get("file_path")) and os.path.isfile(doc["file_path"])
        doc_id = doc["id"]
        entry = {
            "id": doc_id,
            "doc_type": doc.get("doc_type", "Order / Judgement"),
            "order_number": doc.get("order_number", ""),
            "order_date": doc.get("order_date", ""),
            "title": doc.get("title", "Document"),
            "filename": doc.get("filename", f"{doc_id}.pdf"),
            "file_size": doc.get("file_size", 0),
            "mime_type": doc.get("mime_type", "application/pdf"),
            "available": file_exists,
            "download_url": f"{base}/{doc_id}/download" if file_exists else None,
            "preview_url": f"{base}/{doc_id}/download?inline=true" if file_exists else None,
        }
        if include_text:
            entry["extracted_text"] = doc.get("extracted_text", "")
        documents_out.append(entry)

    parties_out = [
        {
            "party_type": p.get("party_type", "Unknown"),
            "name": p.get("name", ""),
            "age": p.get("age"),
            "address": p.get("address", ""),
        }
        for p in case_record.get("parties", [])
    ]

    return {
        "success": True,
        "cnr": case_record["cnr"],
        "cached": cached,
        "last_updated": case_record.get("last_updated"),
        "case_details": case_record.get("case_details", {}),
        "parties_extracted": parties_out,
        "documents": documents_out,
        "document_count": len(documents_out),
    }


async def lookup_cnr_case(
    cnr: str,
    refresh: bool = False,
    include_text: bool = False,
    download_base_path: str = "/api/qc/cnr-documents",
) -> Dict[str, Any]:
    """
    Look up complete case data + downloadable documents for a 16-char CNR.
    Uses SQLite cache (default 24h) unless refresh=True.
    """
    init_db()
    clean_cnr = validate_cnr(cnr)
    lock = _get_cnr_lock(clean_cnr)

    async with lock:
        if not refresh:
            existing = get_case_by_cnr(clean_cnr)
            if existing and _is_cache_fresh(existing.get("last_updated")):
                return format_case_response(
                    existing,
                    download_base_path=download_base_path,
                    cached=True,
                    include_text=include_text,
                )

        async with _SCRAPE_SEMAPHORE:
            loop = asyncio.get_running_loop()
            scrape_result = await loop.run_in_executor(
                None,
                lambda: scrape_case(clean_cnr, save_pdfs=True),
            )

        if not scrape_result.get("success"):
            err_msg = scrape_result.get("error") or "Failed to fetch case data from eCourts."
            if any(k in err_msg.lower() for k in ("not found", "no record", "invalid cnr")):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=err_msg)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=err_msg)

        parsed_data = scrape_result.get("parsed_data") or {}
        store_case_metadata(clean_cnr, parsed_data)

        extracted_parties = []
        for pdf_item in scrape_result.get("pdf_texts", []):
            pdf_text = pdf_item.get("text", "")
            if pdf_text:
                parsed = parse_parties_from_text(pdf_text)
                if parsed:
                    extracted_parties.extend(parsed)
        if extracted_parties:
            case_no = parsed_data.get("registration_number") or parsed_data.get("filing_number") or "Unknown"
            insert_parties(clean_cnr, case_no, extracted_parties)

        saved_docs = save_documents(clean_cnr, scrape_result.get("documents", []))

        record = get_case_by_cnr(clean_cnr)
        if not record:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Case was scraped but could not be read back from database.",
            )

        # Persist scraped case, parties, and documents into PostgreSQL (lexisearch.ecourts_cnr_*)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            lambda: save_case_to_postgres(
                clean_cnr,
                parsed_data,
                record.get("parties", []),
                saved_docs,
            ),
        )

        return format_case_response(
            record,
            download_base_path=download_base_path,
            cached=False,
            include_text=include_text,
        )


def get_document_for_download(doc_id: str) -> Tuple[str, str, str]:
    """
    Validate doc_id and return (file_path, filename, mime_type).
    Restores the PDF from PostgreSQL (lexisearch.ecourts_cnr_documents.file_data) if
    missing on local disk. Raises 400/404 HTTPException if not found.
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", doc_id or ""):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid document ID.")

    doc = get_document_by_id(doc_id)
    file_path = (doc.get("file_path") or "") if doc else ""
    if doc and file_path and os.path.isfile(file_path):
        filename = doc.get("filename") or f"{doc_id}.pdf"
        mime_type = doc.get("mime_type") or "application/pdf"
        return file_path, filename, mime_type

    pg_doc = get_document_from_postgres(doc_id)
    if pg_doc:
        file_bytes, filename, mime_type, cnr = pg_doc
        target_dir = DOCUMENTS_DIR / (cnr or "_restored")
        target_dir.mkdir(parents=True, exist_ok=True)
        restored_path = str(target_dir / filename)
        with open(restored_path, "wb") as f:
            f.write(file_bytes)
        return restored_path, filename, mime_type

    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Document file is missing on server. Try searching again with Force Refresh.",
    )

