"""
OpenSanctions Local Screening Service (Elasticsearch Primary + PostgreSQL Fallback)
===================================================================================
Screens a subject's name (with optional DOB, country, and ID/PAN) against the
locally synced `opensanctions_records` Elasticsearch index (or PostgreSQL table
`lexisearch.opensanctions_records` if ES is unavailable) and returns categorized
AML, PEP, Sanctions, Debarment, and Warrant matches for the Watch Dog report.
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
ES_INDEX = "opensanctions_records"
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


def _name_similarity(q: str, target: str) -> float:
    if not q or not target:
        return 0.0
    ql = q.lower().strip()
    tl = target.lower().strip()
    base = difflib.SequenceMatcher(None, ql, tl).ratio()

    # Token-subset match: if a 2+ word query matches all its tokens inside a longer full name
    # (e.g. "anbil mahesh" inside "Anbil Mahesh Poyyamozhi"), score it strongly.
    q_toks = [t for t in "".join(c if c.isalnum() else " " for c in ql).split() if len(t) >= 2]
    t_toks = [t for t in "".join(c if c.isalnum() else " " for c in tl).split() if len(t) >= 2]
    if len(q_toks) >= 2 and t_toks:
        t_set = set(t_toks)
        if all(qt in t_set for qt in q_toks):
            coverage = min(1.0, len(q_toks) / max(len(t_toks), len(q_toks)))
            base = max(base, 0.86 + 0.12 * coverage)
        elif all(any(difflib.SequenceMatcher(None, qt, tt).ratio() >= 0.88 for tt in t_toks) for qt in q_toks):
            coverage = min(1.0, len(q_toks) / max(len(t_toks), len(q_toks)))
            base = max(base, 0.80 + 0.10 * coverage)
    return round(min(1.0, base), 3)


def _best_match_score(query_name: str, name: str, aliases: List[str], dob: Optional[str], doc_dobs: List[str]) -> float:
    best = _name_similarity(query_name, name)
    for al in aliases or []:
        s = _name_similarity(query_name, al)
        if s > best:
            best = s
    # Boost if DOB matches
    if dob and doc_dobs:
        clean_dob = dob.strip()
        for d in doc_dobs:
            if clean_dob and (clean_dob in d or d in clean_dob):
                best = min(1.0, round(best + 0.12, 3))
                break
    return best


def _search_es(
    name: str,
    dob: Optional[str] = None,
    country: Optional[str] = None,
    identifier: Optional[str] = None,
    size: int = 25,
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
            {"match_phrase": {"name": {"query": name, "boost": 6.0}}},
            {"match": {"name": {"query": name, "fuzziness": "AUTO", "operator": "and", "boost": 4.0}}},
            {"match": {"aliases": {"query": name, "fuzziness": "AUTO", "boost": 3.0}}},
            {"match": {"name.phonetic": {"query": name, "boost": 2.0}}},
            {"match": {"aliases.phonetic": {"query": name, "boost": 1.5}}},
            {"match": {"name.ngram": {"query": name, "boost": 1.0}}},
        ]

        if dob:
            should_clauses.append({"term": {"birth_date": {"value": dob.strip(), "boost": 5.0}}})
        if country:
            should_clauses.append({"term": {"countries": {"value": country.strip().lower(), "boost": 2.0}}})
        if identifier:
            should_clauses.append({"term": {"identifiers": {"value": identifier.strip(), "boost": 8.0}}})

        body = {
            "size": size,
            "query": {
                "bool": {
                    "should": should_clauses,
                    "minimum_should_match": 1,
                }
            },
        }
        res = es.search(index=ES_INDEX, body=body)
        hits = res.get("hits", {}).get("hits", [])
        out: List[Dict[str, Any]] = []
        for h in hits:
            src = h.get("_source", {})
            src["_es_score"] = h.get("_score", 0.0)
            out.append(src)
        return out
    except Exception as e:
        _es_down_until = time.time() + 600.0
        print(f"[OpenSanctionsService] ES unavailable (circuit-breaker 600s), falling back to PG: {e}")
        return None


def _search_pg(name: str, identifier: Optional[str] = None, size: int = 25) -> List[Dict[str, Any]]:
    if not PG_URL:
        return []
    try:
        from app.db.postgres import get_pg_conn

        import re as _re
        clean_name = _re.sub(r"\s+", " ", (name or "").strip())
        term = f"%{clean_name}%"
        rows: List[Dict[str, Any]] = []
        seen_ids = set()

        base_select = """
            SELECT entity_id, schema_type, name, aliases, birth_date, countries,
                   addresses, identifiers, sanctions_info, program_ids, datasets,
                   categories, first_seen, last_seen, last_change
            FROM lexisearch.opensanctions_records
        """

        def _append_rows(fetched):
            for r in fetched:
                eid = r.get("entity_id")
                if eid not in seen_ids:
                    seen_ids.add(eid)
                    rows.append(r)

        with get_pg_conn() as conn:
            if conn is None:
                return []
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # 1. Fast exact-substring lookup on name + aliases (and optional identifier)
                if identifier and identifier.strip():
                    id_term = f"%{identifier.strip()}%"
                    cur.execute(
                        f"{base_select} WHERE name ILIKE %s OR aliases ILIKE %s OR identifiers ILIKE %s LIMIT %s",
                        (term, term, id_term, size),
                    )
                else:
                    cur.execute(
                        f"{base_select} WHERE name ILIKE %s OR aliases ILIKE %s LIMIT %s",
                        (term, term, size),
                    )
                _append_rows(cur.fetchall())

                # 2. Fuzzy spelling-variant fallback (e.g. 'Poyamozhi' vs 'Poyyamozhi', middle-name/initial diffs):
                #    Uses indexed GIN trigram AND-pairs on tokens, then difflib in screen_subject filters precision.
                if len(rows) < 5:
                    tokens = [t for t in _re.findall(r"[A-Za-z0-9]+", clean_name) if len(t) >= 3]
                    if len(tokens) >= 3:
                        # Match any 2 of the top 3 tokens (handles 1 misspelled token like Poyamozhi/Poyyamozhi)
                        t0, t1, t2 = f"%{tokens[0]}%", f"%{tokens[1]}%", f"%{tokens[-1]}%"
                        cur.execute(
                            f"""
                            {base_select}
                            WHERE (name ILIKE %s AND name ILIKE %s)
                               OR (name ILIKE %s AND name ILIKE %s)
                               OR (name ILIKE %s AND name ILIKE %s)
                            LIMIT %s
                            """,
                            (t0, t1, t0, t2, t1, t2, max(size, 30)),
                        )
                        _append_rows(cur.fetchall())
                    elif len(tokens) == 2:
                        # Match first token + prefix of second token (or vice-versa) to catch spelling variants
                        p0 = f"%{tokens[0][:max(3, min(4, len(tokens[0])))]}%"
                        p1 = f"%{tokens[1][:max(3, min(4, len(tokens[1])))]}%"
                        cur.execute(
                            f"""
                            {base_select}
                            WHERE (name ILIKE %s AND name ILIKE %s)
                               OR (name ILIKE %s AND name ILIKE %s)
                            LIMIT %s
                            """,
                            (f"%{tokens[0]}%", p1, p0, f"%{tokens[1]}%", max(size, 30)),
                        )
                        _append_rows(cur.fetchall())

        results: List[Dict[str, Any]] = []
        for r in rows:
            results.append({
                "entity_id": r["entity_id"],
                "schema_type": r["schema_type"],
                "name": r["name"],
                "aliases": [a.strip() for a in (r["aliases"] or "").split(";") if a.strip()],
                "birth_date": [d.strip() for d in (r["birth_date"] or "").split(";") if d.strip()],
                "countries": [c.strip().lower() for c in (r["countries"] or "").split(";") if c.strip()],
                "addresses": r["addresses"] or "",
                "identifiers": [i.strip() for i in (r["identifiers"] or "").split(";") if i.strip()],
                "sanctions_info": r["sanctions_info"] or "",
                "program_ids": [p.strip() for p in (r["program_ids"] or "").split(";") if p.strip()],
                "datasets": [d.strip() for d in (r["datasets"] or "").split(";") if d.strip()],
                "categories": r["categories"] or [],
                "first_seen": r["first_seen"] or "",
                "last_seen": r["last_seen"] or "",
            })
        return results
    except Exception as e:
        print(f"[OpenSanctionsService] PG fallback error: {e}")
        return []


def screen_subject(
    name: str,
    dob: Optional[str] = None,
    country: Optional[str] = "in",
    identifier: Optional[str] = None,
    min_score: float = 0.72,
    size: int = 25,
) -> Dict[str, Any]:
    """
    Screen a subject against local OpenSanctions data (ES primary, PG fallback)
    and return Watch Dog report-ready AML/PEP/Sanctions breakdown.
    """
    clean_name = (name or "").strip()
    if len(clean_name) < 2:
        return {
            "success": True,
            "source": "none",
            "total_matches": 0,
            "aml_pep_status": "No Adverse Match Found",
            "category_counts": {
                "sanctions": 0,
                "peps": 0,
                "crime": 0,
                "debarment": 0,
                "india_regulatory": 0,
            },
            "matches": [],
        }

    cache_key = f"{clean_name.lower()}|{dob or ''}|{country or ''}|{identifier or ''}|{min_score}|{size}"
    with _CACHE_LOCK:
        cached = _RESULT_CACHE.get(cache_key)
        if cached and (time.time() - cached[0] < _CACHE_TTL):
            return cached[1]

    def _filter_hits(hits: List[Dict[str, Any]]):
        f_list: List[Dict[str, Any]] = []
        cats_map = {
            "sanctions": 0,
            "peps": 0,
            "crime": 0,
            "debarment": 0,
            "india_regulatory": 0,
        }
        for doc in hits:
            sim = _best_match_score(
                clean_name,
                doc.get("name", ""),
                doc.get("aliases") or [],
                dob,
                doc.get("birth_date") or [],
            )
            if sim < min_score:
                continue

            cats = doc.get("categories") or []
            for c in cats:
                if c in cats_map:
                    cats_map[c] += 1

            f_list.append({
                "entity_id": doc.get("entity_id"),
                "schema_type": doc.get("schema_type"),
                "name": doc.get("name"),
                "aliases": doc.get("aliases") or [],
                "birth_date": doc.get("birth_date") or [],
                "countries": doc.get("countries") or [],
                "addresses": doc.get("addresses") or "",
                "identifiers": doc.get("identifiers") or [],
                "sanctions_info": doc.get("sanctions_info") or "",
                "datasets": doc.get("datasets") or [],
                "categories": cats,
                "match_score": sim,
                "last_seen": doc.get("last_seen") or "",
            })
        return f_list, cats_map

    raw_hits = _search_es(clean_name, dob=dob, country=country, identifier=identifier, size=size)
    source_used = "elasticsearch"
    filtered, category_counts = _filter_hits(raw_hits or [])

    # Fall back to PostgreSQL whenever ES is unavailable, returned 0 hits,
    # or only returned low-score fuzzy noise that got filtered out below min_score.
    if not filtered:
        pg_hits = _search_pg(clean_name, identifier=identifier, size=size)
        pg_filtered, pg_cats = _filter_hits(pg_hits)
        if pg_filtered or raw_hits is None:
            filtered = pg_filtered
            category_counts = pg_cats
            source_used = "postgresql"

    filtered.sort(key=lambda x: x["match_score"], reverse=True)

    # Exact-Match Priority Rule: if 100% exact matches exist, list ONLY those;
    # otherwise list all fuzzy matches above threshold with their match score for user review.
    exact_matches = [m for m in filtered if m["match_score"] >= 0.995]
    exact_only = bool(exact_matches)
    if exact_only:
        filtered = exact_matches
        category_counts = {k: 0 for k in category_counts}
        for m in filtered:
            for c in (m.get("categories") or []):
                if c in category_counts:
                    category_counts[c] += 1

    for m in filtered:
        m["similarity_pct"] = round(float(m["match_score"]) * 100.0, 1)

    if filtered:
        hit_cats = [k.upper() for k, v in category_counts.items() if v > 0]
        match_kind = "Exact Match(es)" if exact_only else "Potential Match(es)"
        aml_status = f"{len(filtered)} {match_kind} Found ({', '.join(hit_cats) or 'WATCHLIST'})"
    else:
        aml_status = "No Adverse Match Found (Screened Clear)"

    result = {
        "success": True,
        "source": source_used,
        "query_name": clean_name,
        "exact_match_only": exact_only,
        "total_matches": len(filtered),
        "aml_pep_status": aml_status,
        "category_counts": category_counts,
        "matches": filtered,
    }
    with _CACHE_LOCK:
        if len(_RESULT_CACHE) > 2000:
            _RESULT_CACHE.clear()
        _RESULT_CACHE[cache_key] = (time.time(), result)
    return result

