"""
SQLite storage for eCourts case metadata, extracted parties, and downloadable PDF documents.
Completely self-contained inside cnr_service.
"""

import json
import uuid
import sqlite3
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any

from .config import DB_PATH

logger = logging.getLogger(__name__)


def init_db() -> None:
    """Initialize SQLite tables and run any needed column migrations."""
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS parties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cnr TEXT NOT NULL,
            case_number TEXT NOT NULL,
            party_type TEXT NOT NULL,
            name TEXT NOT NULL,
            age INTEGER,
            address TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS case_metadata (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cnr TEXT UNIQUE NOT NULL,
            court_name TEXT,
            case_type TEXT,
            filing_number TEXT,
            filing_date TEXT,
            registration_number TEXT,
            registration_date TEXT,
            case_stage TEXT,
            first_hearing_date TEXT,
            next_hearing_date TEXT,
            court_and_judge TEXT,
            petitioners TEXT,
            respondents TEXT,
            acts TEXT,
            efiling_number TEXT,
            efiling_date TEXT,
            decision_date TEXT,
            case_status TEXT,
            nature_of_disposal TEXT,
            case_history_json TEXT,
            fir_details_json TEXT,
            raw_parsed_json TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            cnr TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            order_number TEXT,
            order_date TEXT,
            title TEXT,
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER DEFAULT 0,
            mime_type TEXT DEFAULT 'application/pdf',
            extracted_text TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_documents_cnr ON documents(cnr)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_parties_cnr ON parties(cnr)")
    conn.commit()
    conn.close()


def insert_parties(cnr: str, case_number: str, parties: list) -> None:
    """Replace stored parties for a CNR."""
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM parties WHERE cnr = ?", (cnr,))
        for party in parties:
            cursor.execute("""
                INSERT INTO parties (cnr, case_number, party_type, name, age, address)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                cnr,
                case_number,
                party.get("party_type", "Unknown"),
                party.get("name", "Unknown"),
                party.get("age"),
                party.get("address"),
            ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def store_case_metadata(cnr: str, metadata: dict) -> None:
    """Insert or replace parsed case metadata for a CNR."""
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()
    try:
        petitioners = ", ".join(metadata.get("petitioners", [])) if isinstance(metadata.get("petitioners"), list) else metadata.get("petitioners", "")
        respondents = ", ".join(metadata.get("respondents", [])) if isinstance(metadata.get("respondents"), list) else metadata.get("respondents", "")
        acts = ", ".join(metadata.get("acts", [])) if isinstance(metadata.get("acts"), list) else metadata.get("acts", "")

        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT OR REPLACE INTO case_metadata
            (cnr, court_name, case_type, filing_number, filing_date,
             registration_number, registration_date, case_stage,
             first_hearing_date, next_hearing_date, court_and_judge,
             petitioners, respondents, acts,
             efiling_number, efiling_date, decision_date, case_status,
             nature_of_disposal, case_history_json, fir_details_json,
             raw_parsed_json, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            cnr,
            metadata.get("court_name", ""),
            metadata.get("case_type", ""),
            metadata.get("filing_number", ""),
            metadata.get("filing_date", ""),
            metadata.get("registration_number", ""),
            metadata.get("registration_date", ""),
            metadata.get("case_stage", ""),
            metadata.get("first_hearing_date", ""),
            metadata.get("next_hearing_date", ""),
            metadata.get("court_and_judge", ""),
            petitioners,
            respondents,
            acts,
            metadata.get("efiling_number", ""),
            metadata.get("efiling_date", ""),
            metadata.get("decision_date", ""),
            metadata.get("case_status", ""),
            metadata.get("nature_of_disposal", ""),
            json.dumps(metadata.get("case_history", []), ensure_ascii=False),
            json.dumps(metadata.get("fir_details", {}), ensure_ascii=False),
            json.dumps(metadata, ensure_ascii=False),
            now_iso,
        ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_documents(cnr: str, documents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Replace stored document metadata for a CNR and return records with generated IDs."""
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()
    saved = []
    try:
        cursor.execute("DELETE FROM documents WHERE cnr = ?", (cnr,))
        for doc in documents:
            doc_id = doc.get("id") or uuid.uuid4().hex
            record = {
                "id": doc_id,
                "cnr": cnr,
                "doc_type": doc.get("doc_type", "Order / Judgement"),
                "order_number": doc.get("order_number", ""),
                "order_date": doc.get("order_date", ""),
                "title": doc.get("title") or doc.get("order_details") or doc.get("filename", "Document"),
                "filename": doc.get("filename", f"{doc_id}.pdf"),
                "file_path": doc.get("file_path", ""),
                "file_size": doc.get("file_size", 0),
                "mime_type": doc.get("mime_type", "application/pdf"),
                "extracted_text": doc.get("text", "") or doc.get("extracted_text", ""),
            }
            cursor.execute("""
                INSERT INTO documents
                (id, cnr, doc_type, order_number, order_date, title,
                 filename, file_path, file_size, mime_type, extracted_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                record["id"],
                record["cnr"],
                record["doc_type"],
                record["order_number"],
                record["order_date"],
                record["title"],
                record["filename"],
                record["file_path"],
                record["file_size"],
                record["mime_type"],
                record["extracted_text"],
            ))
            saved.append(record)
        conn.commit()
        return saved
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_parties(cnr: str) -> List[Dict[str, Any]]:
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM parties WHERE cnr = ? ORDER BY id ASC", (cnr,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_documents_by_cnr(cnr: str) -> List[Dict[str, Any]]:
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM documents WHERE cnr = ? ORDER BY created_at ASC", (cnr,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_document_by_id(doc_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_case_by_cnr(cnr: str) -> Optional[Dict[str, Any]]:
    """Return complete stored case metadata, parties, and documents for a CNR."""
    init_db()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM case_metadata WHERE cnr = ?", (cnr,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    record = dict(row)
    raw_parsed = {}
    if record.get("raw_parsed_json"):
        try:
            raw_parsed = json.loads(record["raw_parsed_json"])
        except Exception:
            raw_parsed = {}

    case_history = []
    if record.get("case_history_json"):
        try:
            case_history = json.loads(record["case_history_json"])
        except Exception:
            case_history = []

    fir_details = {}
    if record.get("fir_details_json"):
        try:
            fir_details = json.loads(record["fir_details_json"])
        except Exception:
            fir_details = {}

    petitioners = raw_parsed.get("petitioners")
    if petitioners is None:
        petitioners = [p.strip() for p in (record.get("petitioners") or "").split(",") if p.strip()]

    respondents = raw_parsed.get("respondents")
    if respondents is None:
        respondents = [r.strip() for r in (record.get("respondents") or "").split(",") if r.strip()]

    acts = raw_parsed.get("acts")
    if acts is None:
        acts = [a.strip() for a in (record.get("acts") or "").split(",") if a.strip()]

    case_details = {
        "cnr_number": record["cnr"],
        "court_name": record.get("court_name") or "",
        "case_type": record.get("case_type") or "",
        "filing_number": record.get("filing_number") or "",
        "filing_date": record.get("filing_date") or "",
        "registration_number": record.get("registration_number") or "",
        "registration_date": record.get("registration_date") or "",
        "efiling_number": record.get("efiling_number") or "",
        "efiling_date": record.get("efiling_date") or "",
        "case_status": record.get("case_status") or "",
        "case_stage": record.get("case_stage") or "",
        "first_hearing_date": record.get("first_hearing_date") or "",
        "next_hearing_date": record.get("next_hearing_date") or "",
        "decision_date": record.get("decision_date") or "",
        "nature_of_disposal": record.get("nature_of_disposal") or "",
        "court_and_judge": record.get("court_and_judge") or "",
        "petitioners": petitioners,
        "respondents": respondents,
        "acts": acts,
        "fir_details": fir_details,
        "case_history": case_history,
    }

    return {
        "cnr": record["cnr"],
        "last_updated": record.get("timestamp"),
        "case_details": case_details,
        "parties": get_parties(cnr),
        "documents": get_documents_by_cnr(cnr),
    }

