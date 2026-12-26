"""
RBI Credit / Wilful Defaulters & Tribunal Cases Screening Service
=================================================================
Screens a subject's name (plus optional PAN, DIN, CIN) against:
  1. lexisearch.credit_wilful_defaulters  (RBI/CIBIL ₹25L+ Suit-Filed & 2014-2025 All-Banks Wilful Defaulters)
  2. lexisearch.tribunal_cases            (National Green Tribunal & future NCLT/DRT/SAT tribunals)

Uses PostgreSQL pg_trgm GIN indexes + exact ID matching with a 15-minute in-memory cache.
"""

import os
import re
import time
import difflib
import threading
from typing import Dict, Any, List, Optional

import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv

_env_path = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    ".env",
)
load_dotenv(dotenv_path=_env_path, override=True)
load_dotenv(override=True)

PG_URL = os.getenv("DATABASE_URL")
_CACHE_LOCK = threading.Lock()
_RESULT_CACHE: Dict[str, tuple] = {}
_CACHE_TTL = 900  # 15 minutes


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    al = a.lower().strip()
    bl = b.lower().strip()
    base = difflib.SequenceMatcher(None, al, bl).ratio()

    q_toks = [t for t in "".join(c if c.isalnum() else " " for c in al).split() if len(t) >= 2]
    t_toks = [t for t in "".join(c if c.isalnum() else " " for c in bl).split() if len(t) >= 2]
    if len(q_toks) >= 2 and t_toks:
        t_set = set(t_toks)
        if all(qt in t_set for qt in q_toks):
            coverage = min(1.0, len(q_toks) / max(len(t_toks), len(q_toks)))
            base = max(base, 0.86 + 0.12 * coverage)
        elif all(any(difflib.SequenceMatcher(None, qt, tt).ratio() >= 0.88 for tt in t_toks) for qt in q_toks):
            coverage = min(1.0, len(q_toks) / max(len(t_toks), len(q_toks)))
            base = max(base, 0.80 + 0.10 * coverage)
    return round(min(1.0, base), 3)


def _format_amount(lakhs: Optional[float]) -> str:
    if lakhs is None:
        return "—"
    try:
        val = float(lakhs)
        if val >= 100.0:
            return f"₹{val / 100.0:,.2f} Cr"
        return f"₹{val:,.2f} L"
    except Exception:
        return "—"


def _get_pg_conn():
    try:
        from app.db.postgres import get_pg_conn
        return get_pg_conn()
    except ImportError:
        return None


def _run_pg_query(sql: str, params: tuple) -> List[Dict[str, Any]]:
    ctx = _get_pg_conn()
    if ctx is not None:
        with ctx as conn:
            if conn is None:
                return []
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                return [dict(r) for r in cur.fetchall()]
    if not PG_URL:
        return []
    conn = psycopg2.connect(PG_URL, connect_timeout=6)
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def screen_defaulters_and_tribunals(
    name: str,
    pan: Optional[str] = None,
    din: Optional[str] = None,
    cin: Optional[str] = None,
    threshold: float = 0.72,
    limit: int = 30,
) -> Dict[str, Any]:
    """
    Screens a person or company against lexisearch.credit_wilful_defaulters AND lexisearch.tribunal_cases.
    Returns structured matches, counts, and risk assessment ready for both API and Report rendering.
    """
    clean_name = re.sub(r"\s+", " ", (name or "").strip())
    clean_pan = (pan or "").strip().upper()
    clean_din = (din or "").strip().upper()
    clean_cin = (cin or "").strip().upper()

    if len(clean_name) < 2 and not (clean_pan or clean_din or clean_cin):
        return {
            "success": True,
            "query": clean_name,
            "defaulters": [],
            "tribunals": [],
            "defaulter_count": 0,
            "tribunal_count": 0,
            "total": 0,
            "risk_level": "CLEAR",
        }

    cache_key = f"{clean_name.lower()}|{clean_pan}|{clean_din}|{clean_cin}|{threshold}|{limit}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _RESULT_CACHE.get(cache_key)
        if cached and (now - cached[0] < _CACHE_TTL):
            return cached[1]

    like_pat = f"%{clean_name.lower()}%" if len(clean_name) >= 2 else ""
    tokens = [t for t in re.findall(r"[a-z0-9]+", clean_name.lower()) if len(t) >= 2]
    token_pat = ("%" + "%".join(tokens) + "%") if tokens else like_pat

    # 1. Query lexisearch.credit_wilful_defaulters
    defaulter_rows: List[Dict[str, Any]] = []
    try:
        where_parts = []
        params: List[Any] = []
        if clean_pan:
            where_parts.append("(borrower_pan = %s OR director_pan = %s OR guarantor_pan = %s)")
            params.extend([clean_pan, clean_pan, clean_pan])
        if clean_din:
            where_parts.append("director_din = %s")
            params.append(clean_din)
        if clean_cin:
            where_parts.append("guarantor_cin = %s")
            params.append(clean_cin)
        if token_pat:
            where_parts.append(
                "(LOWER(borrower_name) LIKE %s OR LOWER(COALESCE(director_promoter_name, '')) LIKE %s OR LOWER(COALESCE(guarantor_name, '')) LIKE %s)"
            )
            params.extend([token_pat, token_pat, token_pat])

        if where_parts:
            sql_def = f"""
                SELECT record_hash, category, reporting_cycle, bank_name, branch_name, state,
                       borrower_name, borrower_pan, borrower_address, outstanding_lakhs,
                       director_promoter_name, director_din, director_pan,
                       guarantor_name, guarantor_cin, guarantor_pan, source_file
                FROM lexisearch.credit_wilful_defaulters
                WHERE {' OR '.join(where_parts)}
                ORDER BY outstanding_lakhs DESC NULLS LAST
                LIMIT %s;
            """
            params.append(max(limit * 3, 60))
            defaulter_rows = _run_pg_query(sql_def, tuple(params))

        # Fuzzy token-pair / prefix fallback when exact token substring returns < 5 rows
        if len(defaulter_rows) < 5 and len(tokens) >= 2:
            if len(tokens) >= 3:
                t0, t1, t2 = f"%{tokens[0]}%", f"%{tokens[1]}%", f"%{tokens[-1]}%"
                fuzzy_sql = """
                    SELECT record_hash, category, reporting_cycle, bank_name, branch_name, state,
                           borrower_name, borrower_pan, borrower_address, outstanding_lakhs,
                           director_promoter_name, director_din, director_pan,
                           guarantor_name, guarantor_cin, guarantor_pan, source_file
                    FROM lexisearch.credit_wilful_defaulters
                    WHERE (LOWER(borrower_name) LIKE %s AND LOWER(borrower_name) LIKE %s)
                       OR (LOWER(borrower_name) LIKE %s AND LOWER(borrower_name) LIKE %s)
                       OR (LOWER(COALESCE(director_promoter_name, '')) LIKE %s AND LOWER(COALESCE(director_promoter_name, '')) LIKE %s)
                       OR (LOWER(COALESCE(director_promoter_name, '')) LIKE %s AND LOWER(COALESCE(director_promoter_name, '')) LIKE %s)
                    LIMIT %s;
                """
                extra = _run_pg_query(fuzzy_sql, (t0, t1, t0, t2, t0, t1, t0, t2, max(limit * 2, 40)))
            else:
                p0 = f"%{tokens[0][:max(3, min(4, len(tokens[0])))]}%"
                p1 = f"%{tokens[1][:max(3, min(4, len(tokens[1])))]}%"
                fuzzy_sql = """
                    SELECT record_hash, category, reporting_cycle, bank_name, branch_name, state,
                           borrower_name, borrower_pan, borrower_address, outstanding_lakhs,
                           director_promoter_name, director_din, director_pan,
                           guarantor_name, guarantor_cin, guarantor_pan, source_file
                    FROM lexisearch.credit_wilful_defaulters
                    WHERE (LOWER(borrower_name) LIKE %s AND LOWER(borrower_name) LIKE %s)
                       OR (LOWER(borrower_name) LIKE %s AND LOWER(borrower_name) LIKE %s)
                       OR (LOWER(COALESCE(director_promoter_name, '')) LIKE %s AND LOWER(COALESCE(director_promoter_name, '')) LIKE %s)
                    LIMIT %s;
                """
                extra = _run_pg_query(fuzzy_sql, (f"%{tokens[0]}%", p1, p0, f"%{tokens[1]}%", f"%{tokens[0]}%", p1, max(limit * 2, 40)))
            seen_h = {r["record_hash"] for r in defaulter_rows}
            for r in extra:
                if r["record_hash"] not in seen_h:
                    seen_h.add(r["record_hash"])
                    defaulter_rows.append(r)
    except Exception as e:
        print(f"[DefaulterService] Defaulters query warning: {e}")

    # 2. Query lexisearch.tribunal_cases
    tribunal_rows: List[Dict[str, Any]] = []
    try:
        if token_pat:
            sql_trib = """
                SELECT record_hash, tribunal_name, zonal_bench, diary_number,
                       case_number, location, party_name, filing_date,
                       next_hearing_date, case_status, source_file
                FROM lexisearch.tribunal_cases
                WHERE LOWER(party_name) LIKE %s OR LOWER(COALESCE(case_number, '')) LIKE %s
                LIMIT %s;
            """
            tribunal_rows = _run_pg_query(sql_trib, (token_pat, token_pat, max(limit * 2, 40)))
        if len(tribunal_rows) < 5 and len(tokens) >= 2:
            t0, t1 = f"%{tokens[0]}%", f"%{tokens[1][:max(3, min(4, len(tokens[1])))]}%"
            extra_t = _run_pg_query(
                """
                SELECT record_hash, tribunal_name, zonal_bench, diary_number,
                       case_number, location, party_name, filing_date,
                       next_hearing_date, case_status, source_file
                FROM lexisearch.tribunal_cases
                WHERE (LOWER(party_name) LIKE %s AND LOWER(party_name) LIKE %s)
                LIMIT %s;
                """,
                (t0, t1, max(limit * 2, 40)),
            )
            seen_th = {r["record_hash"] for r in tribunal_rows}
            for r in extra_t:
                if r["record_hash"] not in seen_th:
                    seen_th.add(r["record_hash"])
                    tribunal_rows.append(r)
    except Exception as e:
        print(f"[DefaulterService] Tribunals query warning: {e}")

    # Score & rank defaulters
    defaulters_out: List[Dict[str, Any]] = []
    for r in defaulter_rows:
        id_hit = bool(
            (clean_pan and clean_pan in (r.get("borrower_pan"), r.get("director_pan"), r.get("guarantor_pan")))
            or (clean_din and clean_din == r.get("director_din"))
            or (clean_cin and clean_cin == r.get("guarantor_cin"))
        )
        s_borrower = _sim(clean_name, r.get("borrower_name") or "") if clean_name else 0.0
        s_dir = _sim(clean_name, r.get("director_promoter_name") or "") if clean_name else 0.0
        s_guar = _sim(clean_name, r.get("guarantor_name") or "") if clean_name else 0.0
        # Substring boost when user searches a full person/company name inside a multi-word string
        if clean_name and len(clean_name) >= 4:
            cn_low = clean_name.lower()
            if cn_low in (r.get("borrower_name") or "").lower():
                s_borrower = max(s_borrower, 0.88)
            if cn_low in (r.get("director_promoter_name") or "").lower():
                s_dir = max(s_dir, 0.88)
            if cn_low in (r.get("guarantor_name") or "").lower():
                s_guar = max(s_guar, 0.88)

        best_sim = 1.0 if id_hit else max(s_borrower, s_dir, s_guar)
        if not id_hit and best_sim < threshold:
            continue

        matched_role = "Borrower"
        if not id_hit and s_dir >= s_borrower and s_dir >= s_guar and r.get("director_promoter_name"):
            matched_role = "Director / Promoter"
        elif not id_hit and s_guar > s_borrower and s_guar > s_dir and r.get("guarantor_name"):
            matched_role = "Guarantor"

        amt_val = float(r["outstanding_lakhs"]) if r.get("outstanding_lakhs") is not None else None
        defaulters_out.append({
            "category": r.get("category") or "suit_filed_25lac",
            "category_label": "RBI Wilful Defaulter (Bank)" if r.get("category") == "wilful_defaulter_bank" else "Suit-Filed Defaulter (₹25L+)",
            "reporting_cycle": r.get("reporting_cycle") or "",
            "bank_name": r.get("bank_name") or "",
            "branch_name": r.get("branch_name") or "",
            "state": r.get("state") or "",
            "borrower_name": r.get("borrower_name") or "",
            "borrower_pan": r.get("borrower_pan") or "",
            "borrower_address": r.get("borrower_address") or "",
            "outstanding_lakhs": amt_val,
            "outstanding_display": _format_amount(amt_val),
            "director_promoter_name": r.get("director_promoter_name") or "",
            "director_din": r.get("director_din") or "",
            "guarantor_name": r.get("guarantor_name") or "",
            "matched_role": matched_role,
            "similarity_pct": round(best_sim * 100.0, 1),
            "risk_level": "HIGH",
        })

    defaulters_out.sort(key=lambda x: (x["similarity_pct"], x["outstanding_lakhs"] or 0.0), reverse=True)
    exact_def = [d for d in defaulters_out if d["similarity_pct"] >= 99.5]
    if exact_def:
        defaulters_out = exact_def
    defaulters_out = defaulters_out[:limit]

    # Score & rank tribunals
    tribunals_out: List[Dict[str, Any]] = []
    for r in tribunal_rows:
        party = r.get("party_name") or ""
        sim_val = _sim(clean_name, party) if clean_name else 0.0
        if clean_name and len(clean_name) >= 3 and clean_name.lower() in party.lower():
            sim_val = max(sim_val, 0.88)
        if sim_val < threshold:
            continue
        status_low = (r.get("case_status") or "").lower()
        is_pending = "dispos" not in status_low and "closed" not in status_low
        tribunals_out.append({
            "tribunal_name": r.get("tribunal_name") or "National Green Tribunal (NGT)",
            "zonal_bench": r.get("zonal_bench") or "",
            "diary_number": r.get("diary_number") or "",
            "case_number": r.get("case_number") or "",
            "location": r.get("location") or "",
            "party_name": party,
            "filing_date": r.get("filing_date") or "",
            "next_hearing_date": r.get("next_hearing_date") or "",
            "case_status": r.get("case_status") or "Pending",
            "similarity_pct": round(sim_val * 100.0, 1),
            "risk_level": "MODERATE" if is_pending else "LOW",
        })

    tribunals_out.sort(key=lambda x: x["similarity_pct"], reverse=True)
    exact_trib = [t for t in tribunals_out if t["similarity_pct"] >= 99.5]
    if exact_trib:
        tribunals_out = exact_trib
    tribunals_out = tribunals_out[:limit]

    total = len(defaulters_out) + len(tribunals_out)
    risk_level = "HIGH" if defaulters_out else ("MODERATE" if tribunals_out else "CLEAR")

    result = {
        "success": True,
        "query": clean_name,
        "defaulters": defaulters_out,
        "tribunals": tribunals_out,
        "defaulter_count": len(defaulters_out),
        "tribunal_count": len(tribunals_out),
        "total": total,
        "risk_level": risk_level,
    }

    with _CACHE_LOCK:
        if len(_RESULT_CACHE) > 500:
            _RESULT_CACHE.clear()
        _RESULT_CACHE[cache_key] = (now, result)

    return result

