"""
PostgreSQL persistence for scraped eCourts CNR cases, extracted parties, and documents.

Stores all scraped data in the Watch Dog AI PostgreSQL database (via app.db.postgres.get_pg_conn)
under the `lexisearch` schema:
  - lexisearch.ecourts_cnr_cases
  - lexisearch.ecourts_cnr_parties
  - lexisearch.ecourts_cnr_documents
"""

import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

import psycopg2

logger = logging.getLogger(__name__)

_INIT_LOCK = threading.Lock()
_TABLES_READY = False


def _get_pg_conn_ctx():
    """Import Watch Dog AI's shared PG pool lazily so cnr_service remains standalone-safe."""
    try:
        from app.db.postgres import get_pg_conn
        return get_pg_conn()
    except Exception as exc:
        logger.warning(f"[CNR PG] Could not import app.db.postgres.get_pg_conn: {exc}")
        return None


def ensure_pg_tables(conn) -> None:
    """Create the lexisearch.ecourts_cnr_* tables once per process if they do not exist."""
    global _TABLES_READY
    if _TABLES_READY:
        return
    with _INIT_LOCK:
        if _TABLES_READY:
            return
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS lexisearch;")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lexisearch.ecourts_cnr_cases (
                    cnr VARCHAR(16) PRIMARY KEY,
                    court_name TEXT,
                    case_type TEXT,
                    filing_number TEXT,
                    filing_date TEXT,
                    registration_number TEXT,
                    registration_date TEXT,
                    efiling_number TEXT,
                    efiling_date TEXT,
                    case_status TEXT,
                    case_stage TEXT,
                    first_hearing_date TEXT,
                    next_hearing_date TEXT,
                    decision_date TEXT,
                    nature_of_disposal TEXT,
                    court_and_judge TEXT,
                    petitioners JSONB NOT NULL DEFAULT '[]'::jsonb,
                    respondents JSONB NOT NULL DEFAULT '[]'::jsonb,
                    acts JSONB NOT NULL DEFAULT '[]'::jsonb,
                    fir_details JSONB NOT NULL DEFAULT '{}'::jsonb,
                    case_history JSONB NOT NULL DEFAULT '[]'::jsonb,
                    raw_parsed JSONB NOT NULL DEFAULT '{}'::jsonb,
                    scraped_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lexisearch.ecourts_cnr_parties (
                    id BIGSERIAL PRIMARY KEY,
                    cnr VARCHAR(16) NOT NULL
                        REFERENCES lexisearch.ecourts_cnr_cases(cnr) ON DELETE CASCADE,
                    case_number TEXT,
                    party_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    age INTEGER,
                    address TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_ecourts_cnr_parties_cnr
                ON lexisearch.ecourts_cnr_parties (cnr);
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lexisearch.ecourts_cnr_documents (
                    id VARCHAR(64) PRIMARY KEY,
                    cnr VARCHAR(16) NOT NULL
                        REFERENCES lexisearch.ecourts_cnr_cases(cnr) ON DELETE CASCADE,
                    doc_type TEXT NOT NULL,
                    order_number TEXT,
                    order_date TEXT,
                    title TEXT,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    file_size BIGINT NOT NULL DEFAULT 0,
                    mime_type TEXT NOT NULL DEFAULT 'application/pdf',
                    extracted_text TEXT,
                    file_data BYTEA,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)
            cur.execute("""
                ALTER TABLE lexisearch.ecourts_cnr_documents
                ADD COLUMN IF NOT EXISTS file_data BYTEA;
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_ecourts_cnr_documents_cnr
                ON lexisearch.ecourts_cnr_documents (cnr);
            """)
        conn.commit()
        _TABLES_READY = True
        logger.info("[CNR PG] Verified lexisearch.ecourts_cnr_{cases,parties,documents} tables.")


def save_case_to_postgres(
    cnr: str,
    parsed_data: Dict[str, Any],
    parties: List[Dict[str, Any]],
    documents: List[Dict[str, Any]],
) -> bool:
    """
    Upsert a scraped CNR case along with its extracted parties and document records
    into PostgreSQL (lexisearch.ecourts_cnr_*).
    Returns True on success, False if PG is not configured or an error occurs.
    """
    ctx = _get_pg_conn_ctx()
    if ctx is None:
        return False

    try:
        with ctx as conn:
            if conn is None:
                logger.warning("[CNR PG] DATABASE_URL not configured; skipping PostgreSQL sync.")
                return False

            ensure_pg_tables(conn)

            petitioners = parsed_data.get("petitioners") or []
            if not isinstance(petitioners, list):
                petitioners = [str(petitioners)]
            respondents = parsed_data.get("respondents") or []
            if not isinstance(respondents, list):
                respondents = [str(respondents)]
            acts = parsed_data.get("acts") or []
            if not isinstance(acts, list):
                acts = [str(acts)]
            fir_details = parsed_data.get("fir_details") or {}
            if not isinstance(fir_details, dict):
                fir_details = {}
            case_history = parsed_data.get("case_history") or []
            if not isinstance(case_history, list):
                case_history = []

            case_no = (
                parsed_data.get("registration_number")
                or parsed_data.get("filing_number")
                or "Unknown"
            )

            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO lexisearch.ecourts_cnr_cases (
                        cnr, court_name, case_type,
                        filing_number, filing_date,
                        registration_number, registration_date,
                        efiling_number, efiling_date,
                        case_status, case_stage,
                        first_hearing_date, next_hearing_date,
                        decision_date, nature_of_disposal,
                        court_and_judge,
                        petitioners, respondents, acts,
                        fir_details, case_history, raw_parsed,
                        scraped_at, updated_at
                    )
                    VALUES (
                        %s, %s, %s,
                        %s, %s,
                        %s, %s,
                        %s, %s,
                        %s, %s,
                        %s, %s,
                        %s, %s,
                        %s,
                        %s::jsonb, %s::jsonb, %s::jsonb,
                        %s::jsonb, %s::jsonb, %s::jsonb,
                        NOW(), NOW()
                    )
                    ON CONFLICT (cnr) DO UPDATE SET
                        court_name = EXCLUDED.court_name,
                        case_type = EXCLUDED.case_type,
                        filing_number = EXCLUDED.filing_number,
                        filing_date = EXCLUDED.filing_date,
                        registration_number = EXCLUDED.registration_number,
                        registration_date = EXCLUDED.registration_date,
                        efiling_number = EXCLUDED.efiling_number,
                        efiling_date = EXCLUDED.efiling_date,
                        case_status = EXCLUDED.case_status,
                        case_stage = EXCLUDED.case_stage,
                        first_hearing_date = EXCLUDED.first_hearing_date,
                        next_hearing_date = EXCLUDED.next_hearing_date,
                        decision_date = EXCLUDED.decision_date,
                        nature_of_disposal = EXCLUDED.nature_of_disposal,
                        court_and_judge = EXCLUDED.court_and_judge,
                        petitioners = EXCLUDED.petitioners,
                        respondents = EXCLUDED.respondents,
                        acts = EXCLUDED.acts,
                        fir_details = EXCLUDED.fir_details,
                        case_history = EXCLUDED.case_history,
                        raw_parsed = EXCLUDED.raw_parsed,
                        updated_at = NOW();
                    """,
                    (
                        cnr,
                        parsed_data.get("court_name") or "",
                        parsed_data.get("case_type") or "",
                        parsed_data.get("filing_number") or "",
                        parsed_data.get("filing_date") or "",
                        parsed_data.get("registration_number") or "",
                        parsed_data.get("registration_date") or "",
                        parsed_data.get("efiling_number") or "",
                        parsed_data.get("efiling_date") or "",
                        parsed_data.get("case_status") or "",
                        parsed_data.get("case_stage") or "",
                        parsed_data.get("first_hearing_date") or "",
                        parsed_data.get("next_hearing_date") or "",
                        parsed_data.get("decision_date") or "",
                        parsed_data.get("nature_of_disposal") or "",
                        parsed_data.get("court_and_judge") or "",
                        json.dumps(petitioners, ensure_ascii=False),
                        json.dumps(respondents, ensure_ascii=False),
                        json.dumps(acts, ensure_ascii=False),
                        json.dumps(fir_details, ensure_ascii=False),
                        json.dumps(case_history, ensure_ascii=False),
                        json.dumps(parsed_data, ensure_ascii=False),
                    ),
                )

                # Replace extracted parties for this CNR
                cur.execute("DELETE FROM lexisearch.ecourts_cnr_parties WHERE cnr = %s;", (cnr,))
                for party in parties or []:
                    age_val = party.get("age")
                    try:
                        age_int = int(age_val) if age_val is not None and str(age_val).strip() != "" else None
                    except (ValueError, TypeError):
                        age_int = None
                    cur.execute(
                        """
                        INSERT INTO lexisearch.ecourts_cnr_parties (
                            cnr, case_number, party_type, name, age, address
                        ) VALUES (%s, %s, %s, %s, %s, %s);
                        """,
                        (
                            cnr,
                            party.get("case_number") or case_no,
                            party.get("party_type") or "Unknown",
                            party.get("name") or "Unknown",
                            age_int,
                            party.get("address") or "",
                        ),
                    )

                # Replace document records + raw PDF bytes for this CNR
                cur.execute("DELETE FROM lexisearch.ecourts_cnr_documents WHERE cnr = %s;", (cnr,))
                for doc in documents or []:
                    doc_id = doc.get("id")
                    if not doc_id:
                        continue
                    file_path = doc.get("file_path") or ""
                    file_bytes = doc.get("file_bytes")
                    if file_bytes is None and file_path and os.path.isfile(file_path):
                        try:
                            with open(file_path, "rb") as f:
                                file_bytes = f.read()
                        except Exception as read_err:
                            logger.warning(f"[CNR PG] Could not read PDF bytes for {doc_id} from {file_path}: {read_err}")
                            file_bytes = None
                    file_size = int(doc.get("file_size") or (len(file_bytes) if file_bytes else 0))
                    cur.execute(
                        """
                        INSERT INTO lexisearch.ecourts_cnr_documents (
                            id, cnr, doc_type, order_number, order_date,
                            title, filename, file_path, file_size, mime_type,
                            extracted_text, file_data
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (id) DO UPDATE SET
                            doc_type = EXCLUDED.doc_type,
                            order_number = EXCLUDED.order_number,
                            order_date = EXCLUDED.order_date,
                            title = EXCLUDED.title,
                            filename = EXCLUDED.filename,
                            file_path = EXCLUDED.file_path,
                            file_size = EXCLUDED.file_size,
                            mime_type = EXCLUDED.mime_type,
                            extracted_text = EXCLUDED.extracted_text,
                            file_data = EXCLUDED.file_data;
                        """,
                        (
                            doc_id,
                            cnr,
                            doc.get("doc_type") or "Order / Judgement",
                            doc.get("order_number") or "",
                            doc.get("order_date") or "",
                            doc.get("title") or doc.get("filename") or "Document",
                            doc.get("filename") or f"{doc_id}.pdf",
                            file_path,
                            file_size,
                            doc.get("mime_type") or "application/pdf",
                            doc.get("extracted_text") or doc.get("text") or "",
                            psycopg2.Binary(file_bytes) if file_bytes is not None else None,
                        ),
                    )

            logger.info(
                f"[CNR PG] Persisted CNR {cnr} to PostgreSQL "
                f"(parties={len(parties or [])}, documents={len(documents or [])})."
            )
            return True
    except Exception as exc:
        logger.error(f"[CNR PG] Failed to persist CNR {cnr} to PostgreSQL: {exc}")
        return False


def get_document_from_postgres(doc_id: str) -> Optional[Tuple[bytes, str, str, str]]:
    """
    Fetch stored PDF binary + metadata from PostgreSQL for a given doc_id.
    Returns (file_bytes, filename, mime_type, cnr) or None if not found.
    """
    ctx = _get_pg_conn_ctx()
    if ctx is None:
        return None
    try:
        with ctx as conn:
            if conn is None:
                return None
            ensure_pg_tables(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT file_data, filename, mime_type, cnr
                    FROM lexisearch.ecourts_cnr_documents
                    WHERE id = %s AND file_data IS NOT NULL;
                    """,
                    (doc_id,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    return None
                return (
                    bytes(row[0]),
                    row[1] or f"{doc_id}.pdf",
                    row[2] or "application/pdf",
                    row[3] or "",
                )
    except Exception as exc:
        logger.error(f"[CNR PG] Failed to fetch document {doc_id} from PostgreSQL: {exc}")
        return None

