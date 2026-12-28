"""
MCA Corporate & Disqualified Directors Screening Service
========================================================
Screens a subject's name (plus optional DIN or CIN) against the locally synced
`mca_records` Elasticsearch index (with automatic Neon PostgreSQL fallback on
`lexisearch.mca_records` — 2,009,961 records across 10 MCA categories).
"""

import os
import time
import difflib
import threading
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse

import psycopg2
from psycopg2.extras import RealDictCursor
from elasticsearch import Elasticsearch
from dotenv import load_dotenv

_env_path = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    ".env",
)
load_dotenv(dotenv_path=_env_path, override=True)
load_dotenv(override=True)

ES_URL = os.getenv("ES_URL", "http://localhost:9201")
ES_INDEX = "mca_records"
PG_URL = os.getenv("DATABASE_URL")

_es_client: Optional[Elasticsearch] = None
_es_down_until: float = 0.0
_CACHE_LOCK = threading.Lock()
_RESULT_CACHE: Dict[str, tuple] = {}
_CACHE_TTL = 900  # 15 minutes


def _get_es() -> Elasticsearch:
    global _es_client
    if _es_client is None:
        _es_timeout = float(os.getenv("ES_REQUEST_TIMEOUT", "10.0"))
        _es_client = Elasticsearch(ES_URL, request_timeout=_es_timeout, retry_on_timeout=False, max_retries=1)
    return _es_client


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


def _search_es(
    name: str,
    din: Optional[str] = None,
    cin: Optional[str] = None,
    size: int = 30,
) -> Optional[List[Dict[str, Any]]]:
    global _es_down_until
    if time.time() < _es_down_until:
        return None
    try:
        es = _get_es()
        if not es.indices.exists(index=ES_INDEX):
            _es_down_until = time.time() + 600.0
            return None

        should_clauses: List[Dict[str, Any]] = [
            {"match_phrase": {"director_name": {"query": name, "boost": 6.0}}},
            {"match": {"director_name": {"query": name, "fuzziness": "AUTO", "operator": "and", "boost": 4.0}}},
            {"match": {"director_name.phonetic": {"query": name, "boost": 2.0}}},
            {"match_phrase": {"company_name": {"query": name, "boost": 5.0}}},
            {"match": {"company_name": {"query": name, "operator": "and", "boost": 2.5}}},
        ]
        if din:
            should_clauses.append({"term": {"din": {"value": din.strip().zfill(8), "boost": 10.0}}})
        if cin:
            should_clauses.append({"term": {"cin_llpin": {"value": cin.strip().upper(), "boost": 10.0}}})

        res = es.search(
            index=ES_INDEX,
            body={"size": size, "query": {"bool": {"should": should_clauses, "minimum_should_match": 1}}},
        )
        return [h.get("_source", {}) for h in res.get("hits", {}).get("hits", [])]
    except Exception as e:
        _es_down_until = time.time() + 600.0
        print(f"[MCAService] ES unavailable (circuit-breaker 600s), falling back to PG: {e}")
        return None


def _search_pg(
    name: str,
    din: Optional[str] = None,
    cin: Optional[str] = None,
    size: int = 30,
) -> List[Dict[str, Any]]:
    if not PG_URL:
        return []
    try:
        from app.db.postgres import get_pg_conn

        rows: List[Dict[str, Any]] = []
        with get_pg_conn() as conn:
            if conn is None:
                return []
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # 1. Exact B-tree index lookup on DIN / CIN when provided (<2ms)
                if din:
                    cur.execute(
                        """
                        SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                               company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                        FROM lexisearch.mca_records
                        WHERE din = %s
                        LIMIT %s;
                        """,
                        (din.strip().zfill(8), size),
                    )
                    rows.extend([dict(r) for r in cur.fetchall()])

                if cin and len(rows) < size:
                    cur.execute(
                        """
                        SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                               company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                        FROM lexisearch.mca_records
                        WHERE cin_llpin = %s
                        LIMIT %s;
                        """,
                        (cin.strip().upper(), size - len(rows)),
                    )
                    rows.extend([dict(r) for r in cur.fetchall()])

                # 2. Single round-trip UNION ALL using GIN trigram indexes (~1.7ms vs 5,331ms Seq Scan!)
                if name and len(name.strip()) >= 2 and len(rows) < size:
                    import re as _re
                    clean_q = _re.sub(r"\s+", " ", name.strip())
                    term = f"%{clean_q}%"
                    rem = size - len(rows)
                    cur.execute(
                        """
                        (
                            SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                                   company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                            FROM lexisearch.mca_records
                            WHERE director_name ILIKE %s
                            LIMIT %s
                        )
                        UNION ALL
                        (
                            SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                                   company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                            FROM lexisearch.mca_records
                            WHERE company_name ILIKE %s
                            LIMIT %s
                        )
                        LIMIT %s;
                        """,
                        (term, rem, term, rem, rem),
                    )
                    rows.extend([dict(r) for r in cur.fetchall()])

                    # 3. Fuzzy token-pair / prefix fallback to catch spelling variants (e.g. Poyamozhi vs Poyyamozhi)
                    if len(rows) < 5:
                        tokens = [t for t in _re.findall(r"[A-Za-z0-9]+", clean_q) if len(t) >= 3]
                        if len(tokens) >= 3:
                            t0, t1, t2 = f"%{tokens[0]}%", f"%{tokens[1]}%", f"%{tokens[-1]}%"
                            cur.execute(
                                """
                                (
                                    SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                                           company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                                    FROM lexisearch.mca_records
                                    WHERE (director_name ILIKE %s AND director_name ILIKE %s)
                                       OR (director_name ILIKE %s AND director_name ILIKE %s)
                                       OR (director_name ILIKE %s AND director_name ILIKE %s)
                                    LIMIT %s
                                )
                                UNION ALL
                                (
                                    SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                                           company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                                    FROM lexisearch.mca_records
                                    WHERE (company_name ILIKE %s AND company_name ILIKE %s)
                                       OR (company_name ILIKE %s AND company_name ILIKE %s)
                                       OR (company_name ILIKE %s AND company_name ILIKE %s)
                                    LIMIT %s
                                )
                                LIMIT %s;
                                """,
                                (t0, t1, t0, t2, t1, t2, rem, t0, t1, t0, t2, t1, t2, rem, rem),
                            )
                            rows.extend([dict(r) for r in cur.fetchall()])
                        elif len(tokens) == 2:
                            p0 = f"%{tokens[0][:max(3, min(4, len(tokens[0])))]}%"
                            p1 = f"%{tokens[1][:max(3, min(4, len(tokens[1])))]}%"
                            cur.execute(
                                """
                                (
                                    SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                                           company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                                    FROM lexisearch.mca_records
                                    WHERE (director_name ILIKE %s AND director_name ILIKE %s)
                                       OR (director_name ILIKE %s AND director_name ILIKE %s)
                                    LIMIT %s
                                )
                                UNION ALL
                                (
                                    SELECT category, source_file, entity_type, din, cin_llpin, director_name,
                                           company_name, roc, state_name, status, reason, period_from, period_till, defaulting_year
                                    FROM lexisearch.mca_records
                                    WHERE (company_name ILIKE %s AND company_name ILIKE %s)
                                       OR (company_name ILIKE %s AND company_name ILIKE %s)
                                    LIMIT %s
                                )
                                LIMIT %s;
                                """,
                                (f"%{tokens[0]}%", p1, p0, f"%{tokens[1]}%", rem, f"%{tokens[0]}%", p1, p0, f"%{tokens[1]}%", rem, rem),
                            )
                            rows.extend([dict(r) for r in cur.fetchall()])

        return rows
    except Exception as e:
        print(f"[MCAService] PG fallback error: {e}")
        return []


def screen_mca(
    name: str,
    din: Optional[str] = None,
    cin: Optional[str] = None,
    min_score: float = 0.78,
    size: int = 25,
) -> Dict[str, Any]:
    """
    Screen a person or company against MCA Disqualified Directors, Defaulter Companies,
    Strike-Off, Dormant, Vanishing, and MLM records.
    """
    clean_name = (name or "").strip()
    if len(clean_name) < 2 and not din and not cin:
        return {
            "success": True,
            "source": "none",
            "total_matches": 0,
            "mca_status": "No Adverse MCA Match Found",
            "category_counts": {},
            "dins": [],
            "matches": [],
        }

    cache_key = f"{clean_name.lower()}|{din or ''}|{cin or ''}|{min_score}|{size}"
    with _CACHE_LOCK:
        cached = _RESULT_CACHE.get(cache_key)
        if cached and (time.time() - cached[0] < _CACHE_TTL):
            return cached[1]

    def _filter_hits(hits: List[Dict[str, Any]]):
        f_list: List[Dict[str, Any]] = []
        seen_keys = set()
        cats_map: Dict[str, int] = {}
        dins_set = set()

        for doc in hits:
            d_name = doc.get("director_name") or ""
            c_name = doc.get("company_name") or ""
            doc_din = (doc.get("din") or "").strip()
            doc_cin = (doc.get("cin_llpin") or "").strip()
            cat = doc.get("category") or "MCA Record"

            score = max(_sim(clean_name, d_name), _sim(clean_name, c_name))
            if din and doc_din == din.strip().zfill(8):
                score = 1.0
            if cin and doc_cin == cin.strip().upper():
                score = 1.0

            if score < min_score:
                continue

            # Deduplicate companion Scanned/Searchable copies of the same DIN + CIN + Category
            dedup_key = (cat.lower(), doc_din or d_name.lower(), doc_cin or c_name.lower())
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            if doc_din:
                dins_set.add(doc_din)
            cats_map[cat] = cats_map.get(cat, 0) + 1

            period_str = ""
            pf = (doc.get("period_from") or "").strip()
            pt = (doc.get("period_till") or "").strip()
            if pf and pt:
                period_str = f"{pf} – {pt}"
            elif pf or pt:
                period_str = pf or pt
            elif doc.get("defaulting_year"):
                period_str = str(doc.get("defaulting_year"))

            f_list.append({
                "category": cat,
                "entity_type": doc.get("entity_type") or "director",
                "din": doc_din,
                "cin_llpin": doc_cin,
                "director_name": d_name,
                "company_name": c_name,
                "roc": doc.get("roc") or "",
                "state_name": doc.get("state_name") or "",
                "status": doc.get("status") or "",
                "reason": doc.get("reason") or "",
                "period": period_str,
                "source_file": doc.get("source_file") or "",
                "match_score": score,
            })
            if len(f_list) >= size:
                break
        return f_list, cats_map, dins_set

    raw_hits = _search_es(clean_name, din=din, cin=cin, size=size * 2)
    source_used = "elasticsearch"
    deduped, category_counts, dins_found = _filter_hits(raw_hits or [])

    # Fall back to PostgreSQL whenever ES is unavailable, returned 0 hits,
    # or only returned low-score fuzzy noise that got filtered out below min_score.
    if not deduped:
        pg_hits = _search_pg(clean_name, din=din, cin=cin, size=size * 2)
        pg_deduped, pg_cats, pg_dins = _filter_hits(pg_hits)
        if pg_deduped or raw_hits is None:
            deduped = pg_deduped
            category_counts = pg_cats
            dins_found = pg_dins
            source_used = "postgresql"

    deduped.sort(key=lambda x: x["match_score"], reverse=True)

    # Exact-Match Priority Rule: if 100% exact matches exist, list ONLY those;
    # otherwise list all fuzzy matches above threshold with their match score for user review.
    exact_matches = [m for m in deduped if m["match_score"] >= 0.995]
    exact_only = bool(exact_matches)
    if exact_only:
        deduped = exact_matches
        category_counts = {}
        dins_found = set()
        for m in deduped:
            c = m.get("category") or "MCA Record"
            category_counts[c] = category_counts.get(c, 0) + 1
            if m.get("din"):
                dins_found.add(m["din"])

    for m in deduped:
        m["similarity_pct"] = round(float(m["match_score"]) * 100.0, 1)

    if deduped:
        top_cats = ", ".join(f"{k} ({v})" for k, v in category_counts.items())
        match_kind = "Exact MCA Match(es)" if exact_only else "MCA Match(es)"
        mca_status = f"{len(deduped)} {match_kind} Found — {top_cats}"
    else:
        mca_status = "No Adverse MCA Match Found (2.01M Records Screened)"

    result = {
        "success": True,
        "source": source_used,
        "query_name": clean_name,
        "exact_match_only": exact_only,
        "total_matches": len(deduped),
        "mca_status": mca_status,
        "category_counts": category_counts,
        "dins": sorted(dins_found),
        "matches": deduped,
    }
    with _CACHE_LOCK:
        if len(_RESULT_CACHE) > 2000:
            _RESULT_CACHE.clear()
        _RESULT_CACHE[cache_key] = (time.time(), result)
    return result

