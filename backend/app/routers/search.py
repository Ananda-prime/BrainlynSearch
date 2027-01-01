"""Core litigation search, case dossier, autocomplete, locations, and order PDFs."""

import os
import re
import json
import time
import difflib
import threading
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Request
from fastapi.responses import FileResponse, Response
from psycopg2.extras import RealDictCursor

from app.core.config import ROOT_DIR, FRONTEND_DIR
from app.core.cache import generate_cache_key, get_cached_result, set_cached_result
from app.core.state import (
    es,
    INDEX_PATTERN,
    TABLE_MAPPING,
    CANONICAL_STATES_MAP,
    _ALL_INDIAN_STATES_LIST,
    _FALLBACK_DISTRICTS_MAP,
    _DISTRICTS_CACHE_FILE,
    _DISTRICTS_MEMORY_CACHE,
    _ecourts_executor,
    _prefetch_executor,
    _prefetch_next_page,
    _proxy_to_live_api,
    get_db_connection,
    get_sqlite_conn,
    get_current_user,
    _env_int,
    _is_paid_user,
    _require_paid_user,
    _check_monthly_search_quota,
    _check_api_burst_rate_limit,
    _is_criminal_record_py,
    _matches_state_filter,
    _matches_date_filter,
    _should_trigger_ecourts_live_sync,
    _record_ecourts_query_sync,
    _apply_paywall_redaction,
    normalize_indian_state,
    generate_search_id,
    generate_report_id,
    log_query,
)
import app.core.state as _state
from app.db.query_builder import build_es_query, parse_date_range
from app.schemas.models import SearchRequest, SuggestRequest
from app.services.ecourts_service import sync_fetch_ecourts, LIVE_SYNC_ENABLED, fetch_case_report_by_cnr
from app.services.similarity_engine import filter_and_score_ecourts_records
from app.services.ingestion_worker import persist_ecourts_records, save_case_report, get_case_report_from_db
from app.services.voter_matcher import (
    lookup_voter_by_epic,
    search_voter_profiles,
    build_synthetic_voter_profile,
    apply_voter_identity_scoring,
    get_voter_db_connection,
)

router = APIRouter()

_LOCAL_ES_OFFLINE_UNTIL = 0.0

@router.get("/{filename}.pdf")
@router.get("/orders/{filename}.pdf")
@router.get("/api/orders/{filename}.pdf")
def serve_pdf(
    filename: str,
    request: Request,
    cnr: Optional[str] = None,
    order_date: Optional[str] = None,
    order_type: Optional[str] = None,
    current_user: str = Depends(get_current_user),
):
    # SEC-003: Require authenticated paid/admin user + strict path traversal containment
    _require_paid_user(current_user)

    from pathlib import Path as _Path
    clean_fn = os.path.basename((filename or "").strip())
    if clean_fn.lower().endswith(".pdf"):
        clean_fn = clean_fn[:-4]
    if not clean_fn or not re.match(r"^[A-Za-z0-9._-]{1,120}$", clean_fn) or ".." in clean_fn:
        raise HTTPException(status_code=400, detail="Invalid document filename.")

    # 1. Check if a physical PDF file exists inside strictly allowed directories
    allowed_dirs = [
        _Path(ROOT_DIR).resolve(),
        (_Path(ROOT_DIR) / "orders").resolve(),
        _Path(FRONTEND_DIR).resolve(),
        (_Path(ROOT_DIR) / "downloads").resolve(),
    ]
    for base_dir in allowed_dirs:
        candidate = (base_dir / f"{clean_fn}.pdf").resolve()
        try:
            if candidate.is_relative_to(base_dir) and candidate.is_file():
                return FileResponse(str(candidate), media_type="application/pdf", headers={"Cache-Control": "private, no-store"})
        except Exception:
            continue

    # 2. Dynamic generation of Certified Judicial Order PDF
    try:
        from app.services.order_pdf_service import generate_order_pdf

        pdf_bytes = generate_order_pdf(
            filename=f"{clean_fn}.pdf",
            cnr=cnr,
            order_date_hint=order_date,
            order_type_hint=order_type
        )
        if pdf_bytes:
            headers = {
                "Content-Disposition": f'inline; filename="{clean_fn}.pdf"',
                "Cache-Control": "private, no-store"
            }
            return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)
    except Exception as e:
        print(f"[serve_pdf] Error generating PDF for {clean_fn}: {e}")

    raise HTTPException(status_code=404, detail="Order document not found")




@router.get("/api/locations/states")
def list_all_states():
    """Returns the complete canonical list of all 36 Indian States & Union Territories."""
    return {"success": True, "states": _ALL_INDIAN_STATES_LIST}


@router.get("/api/locations/districts")
def list_districts_for_state(state: Optional[str] = None):
    """Returns the complete sorted list of distinct court districts for the given state (cached in memory)."""
    if not state or not state.strip():
        return {"success": True, "state": "", "districts": []}

    clean_key = re.sub(r'[^a-z0-9]', '', state.strip().lower())
    canonical_state = CANONICAL_STATES_MAP.get(clean_key, state.strip())
    slug = re.sub(r'[^a-z0-9]+', '_', canonical_state.lower()).strip('_')

    if slug in _DISTRICTS_MEMORY_CACHE:
        return {"success": True, "state": canonical_state, "districts": _DISTRICTS_MEMORY_CACHE[slug], "cached": True}

    districts: List[str] = []
    for _conn_fn in (get_voter_db_connection, get_db_connection):
        if districts:
            break
        conn = _conn_fn()
        if not conn:
            continue
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = 'district_courts' AND table_name = %s LIMIT 1;",
                    (slug,),
                )
                if not cur.fetchone():
                    continue
                cur.execute(
                    f"""
                    SELECT DISTINCT TRIM(district_name) AS d
                    FROM district_courts.{slug}
                    WHERE district_name IS NOT NULL AND TRIM(district_name) <> ''
                    ORDER BY d ASC;
                    """
                )
                rows = cur.fetchall()
                districts = [str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip().lower() not in ("unknown", "none", "null", "na", "n/a")]
        except Exception as e:
            print(f"[Locations API Warning] District fetch error for {slug}: {e}")
        finally:
            conn.close()

    if not districts and slug in _FALLBACK_DISTRICTS_MAP:
        districts = list(_FALLBACK_DISTRICTS_MAP[slug])

    if districts:
        _DISTRICTS_MEMORY_CACHE[slug] = districts

    return {"success": True, "state": canonical_state, "districts": districts, "cached": False}


_PINCODE_MEMORY_CACHE: Dict[str, Dict[str, Any]] = {}


@router.get("/api/locations/pincode/{pincode}")
@router.get("/api/pincode/{pincode}")
def lookup_indian_pincode(pincode: str):
    """Fast All-India 6-digit Pincode lookup from PostgreSQL (`lexisearch.india_pincodes`)."""
    clean_pin = re.sub(r"\D", "", str(pincode or "").strip())
    if len(clean_pin) != 6:
        return {"success": False, "pincode": clean_pin, "detail": "Please enter a valid 6-digit Indian pincode."}

    if clean_pin in _PINCODE_MEMORY_CACHE:
        return {"success": True, **_PINCODE_MEMORY_CACHE[clean_pin], "cached": True}

    try:
        from app.db.postgres import get_pg_conn
        with get_pg_conn() as pg_conn:
            if not pg_conn:
                return {"success": False, "pincode": clean_pin, "detail": "Pincode database temporarily unavailable."}
            with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT pincode, area, areas_list, taluk, district, state
                    FROM lexisearch.india_pincodes
                    WHERE pincode = %s
                    LIMIT 1;
                    """,
                    (clean_pin,),
                )
                row = cur.fetchone()
                if not row:
                    return {"success": False, "pincode": clean_pin, "detail": "Pincode not found."}

                raw_state = str(row.get("state") or "").strip()
                st_key = re.sub(r"[^a-z0-9]", "", raw_state.lower())
                canonical_state = CANONICAL_STATES_MAP.get(st_key, raw_state)
                result_obj = {
                    "pincode": str(row.get("pincode") or clean_pin),
                    "area": str(row.get("area") or "").strip(),
                    "areas_list": str(row.get("areas_list") or "").strip(),
                    "taluk": str(row.get("taluk") or "").strip(),
                    "district": str(row.get("district") or "").strip(),
                    "state": canonical_state,
                }
                if len(_PINCODE_MEMORY_CACHE) < 10000:
                    _PINCODE_MEMORY_CACHE[clean_pin] = result_obj
                return {"success": True, **result_obj, "cached": False}
    except Exception as pin_err:
        print(f"[Pincode Lookup Warning] {clean_pin}: {pin_err}")
        return {"success": False, "pincode": clean_pin, "detail": "Unable to lookup pincode right now."}



@router.post("/search")
def search_records(
    req: SearchRequest, 
    background_tasks: BackgroundTasks = BackgroundTasks(),
    current_user: str = Depends(get_current_user),
    log_query_type: Optional[str] = "interactive_search"
):
    global _LOCAL_ES_OFFLINE_UNTIL
    start_time = time.time()

    # Normalize whitespace on all string search inputs so extra spaces / casing never miss records
    import re as _norm_re
    if req.name:
        req.name = _norm_re.sub(r'\s+', ' ', req.name).strip()
    if req.state:
        req.state = _norm_re.sub(r'\s+', ' ', req.state).strip()
    if req.district:
        req.district = _norm_re.sub(r'\s+', ' ', req.district).strip()
    if req.cnr:
        req.cnr = _norm_re.sub(r'\s+', '', req.cnr).strip().upper()
    if req.father_name:
        req.father_name = _norm_re.sub(r'\s+', ' ', req.father_name).strip()
    if req.location_hint:
        req.location_hint = _norm_re.sub(r'\s+', ' ', req.location_hint).strip()

    if (not req.name or len(req.name.strip()) < 2) and (not req.cnr or len(req.cnr.strip()) < 5):
        raise HTTPException(status_code=400, detail="Must provide at least a name (2+ chars) or CNR (5+ chars)")
        
    if req.registration_date:
        from app.db.query_builder import parse_date_range
            
        if not parse_date_range(req.registration_date):
            raise HTTPException(
                status_code=400,
                detail="Please provide a valid year (e.g. 2021), year range (e.g. 2018-2022), or exact date (YYYY-MM-DD)."
            )

    if log_query_type == "interactive_search":
        _check_api_burst_rate_limit(current_user, "search", _env_int("SEARCH_RATE_LIMIT_PER_MIN", 30))
        _check_monthly_search_quota(current_user)
        
    try:
        cache_params = req.model_dump()
        cache_key = generate_cache_key("search", cache_params)
        
        cached_data = get_cached_result(cache_key)
        if cached_data:
            cached_data["cached"] = True
            cached_data["search_time_ms"] = round((time.time() - start_time) * 1000, 2)
            if log_query_type:
                q_term = req.name or req.cnr
                cached_recs = cached_data.get("data", []) if isinstance(cached_data, dict) else []
                crim_recs = [r for r in cached_recs if _is_criminal_record_py(r)]
                has_crim = len(crim_recs) > 0
                cached_risk = "high" if has_crim else "low"
                any_pend = any(
                    any(term in str(r.get("case_status") or r.get("status") or "").lower() for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial"))
                    for r in crim_recs
                )
                cached_status = ("pending" if any_pend else "disposed") if has_crim else "clear"
                search_id_val, _ = log_query(current_user, log_query_type, req.state, cached_risk, search_query=q_term, details="Cached Lookup", case_status=cached_status)
                cached_out = dict(cached_data)
                cached_out["search_id"] = search_id_val
                if log_query_type == "paid_report_unlock":
                    return cached_out
                return _apply_paywall_redaction(cached_out, current_user)
            if log_query_type == "paid_report_unlock":
                return cached_data
            return _apply_paywall_redaction(cached_data, current_user)

        es_query = build_es_query(cache_params)
        page_size = getattr(req, 'size', 20) or 20
        from_index = (req.page - 1) * page_size
        
        # Master query key independent of page offset for instant pagination (<1ms)
        master_params = {k: v for k, v in cache_params.items() if k not in ("page", "size")}
        master_cache_key = generate_cache_key("master_search", master_params)

        # If user is loading subsequent pages (page 2, 3...) serve from instant in-memory cache
        if req.page > 1:
            cached_master = get_cached_result(master_cache_key)
            if cached_master and isinstance(cached_master, dict):
                master_records = cached_master.get("records", [])
                master_total_hits = cached_master.get("total_hits", len(master_records))
                if from_index < len(master_records):
                    page_records = master_records[from_index : from_index + page_size]
                    has_more_records = (from_index + page_size) < len(master_records) or master_total_hits > (from_index + page_size)
                    print(f"[Instant Pagination] Serving Page {req.page} ({len(page_records)} records) from memory cache (<1ms)")
                    return _apply_paywall_redaction({
                        "success": True,
                        "data": page_records,
                        "total": len(master_records),
                        "total_indexed": max(master_total_hits, len(master_records)),
                        "page": req.page,
                        "hasMore": has_more_records,
                        "search_time_ms": round((time.time() - start_time) * 1000, 2),
                        "cached": True
                    }, current_user)

        # Determine if we have a filter active (exclusive Petitioner or Respondent or Threshold or Date filter)
        is_petitioner_active = bool(req.petitioner) and not bool(req.respondent)
        is_respondent_active = bool(req.respondent) and not bool(req.petitioner)
        has_threshold_filter = req.threshold is not None and req.threshold > 0
        has_date_filter = bool(req.registration_date and req.registration_date.strip())
        is_filtered_search = is_petitioner_active or is_respondent_active or has_threshold_filter or has_date_filter

        es_size = 100 if is_filtered_search else 20
        es_from = 0 if is_filtered_search else from_index

        # 0. Select Target Index
        target_index = INDEX_PATTERN
        if req.court_type == "district":
            target_index = "court_records,ecourts_live_records"
        elif req.court_type == "high":
            target_index = "high_court_records,ecourts_live_records"
        elif req.court_type == "supreme":
            target_index = "supreme_court_records"

        # 0.5 Kick off eCourts API fetch (gated by Paid-Only + Automatic Sync-TTL) AND silent background identity resolution in parallel (page 1)
        _ecourts_future = None
        _ecourts_sync_key = None
        search_query_term = req.name.strip() if req.name and len(req.name.strip()) >= 2 else (req.cnr.strip() if req.cnr and len(req.cnr.strip()) >= 5 else None)
        if req.page == 1 and search_query_term and LIVE_SYNC_ENABLED:
            _is_cnr_search = bool(req.cnr and len(req.cnr.strip()) >= 5 and not (req.name and len(req.name.strip()) >= 2))
            _should_sync, _sync_reason, _ecourts_sync_key = _should_trigger_ecourts_live_sync(
                query_term=search_query_term,
                current_user=current_user,
                log_query_type=log_query_type,
                is_petitioner=is_petitioner_active,
                is_respondent=is_respondent_active,
                registration_date=req.registration_date,
                is_cnr=_is_cnr_search,
            )
            if _should_sync:
                _ecourts_future = _ecourts_executor.submit(
                    sync_fetch_ecourts, search_query_term, is_petitioner_active, is_respondent_active
                )
            else:
                print(f"[eCourts Sync-TTL] Skipped live API for '{search_query_term[:40]}' (reason={_sync_reason})")

        _bg_identity_future = None
        _has_identity_clue = bool(
            (req.father_name and req.father_name.strip())
            or req.age is not None
            or (req.location_hint and req.location_hint.strip())
        )
        if req.page == 1 and req.name and len(req.name.strip()) >= 2 and _has_identity_clue and current_user != "public_preview@watchdog.ai":
            _bg_identity_future = _ecourts_executor.submit(
                search_voter_profiles,
                req.name,
                req.state,
                req.district,
                None,
                req.father_name,
                req.age,
                req.location_hint,
                5,
            )

        # 1. Multi-Index Search
        all_hits = []
        total_hits = 0
        final_records = []
        
        now_ts = time.time()
        es_is_available = now_ts >= _LOCAL_ES_OFFLINE_UNTIL
        if es_is_available:
            try:
                es_response = es.search(
                    index=target_index,
                    ignore_unavailable=True,
                    query=es_query,
                    from_=es_from,
                    size=es_size,
                    source=["cnr", "diary_number", "case_type"],
                    track_total_hits=True
                )
                all_hits = es_response["hits"]["hits"]
                total_hits = es_response["hits"]["total"]["value"]
            except Exception as es_search_err:
                err_txt = str(es_search_err).lower()
                is_timeout = "timed out" in err_txt or "timeout" in err_txt
                cooldown = 30.0 if is_timeout else 120.0
                _LOCAL_ES_OFFLINE_UNTIL = time.time() + cooldown
                print(f"[Local ES Note] Local ES {'timed out' if is_timeout else 'offline'} (cooldown {int(cooldown)}s): {es_search_err}")
                es_is_available = False

        if not es_is_available or not all_hits:
            # Fetch historical search records from live VM fallback (strip voter-only keys)
            _voter_only_keys = {"voter_id", "father_name", "age", "location_hint", "use_voter_match", "selected_voter"}
            vm_payload = {k: v for k, v in req.model_dump().items() if k not in _voter_only_keys}
            vm_response = _proxy_to_live_api("/search", vm_payload, current_user)
            if vm_response and vm_response.get("success"):
                vm_data = vm_response.get("data", [])
                total_hits = vm_response.get("total", len(vm_data))
                for r in vm_data:
                    final_records.append(r)
                print(f"[VM Fallback] Fetched {len(vm_data)} records from live VM (Total in index: {total_hits})")

            # Direct PostgreSQL GIN search_vector fallback when both local ES and VM proxy are unavailable
            _pre_resolved_identity_profile = None
            if not final_records and (req.name or req.cnr):
                try:
                    import re as _pg_re
                    import difflib as _pg_difflib

                    # Fix #2: If user provided Father/Age/Pin clues and no explicit district, await the fast
                    # (~50ms) background identity lookup FIRST so PG queries the exact resolved district!
                    _has_clue_for_pg = bool(
                        (req.father_name and req.father_name.strip())
                        or req.age is not None
                        or (req.location_hint and req.location_hint.strip())
                    )
                    effective_pg_district = (req.district or "").strip()
                    if _has_clue_for_pg and not effective_pg_district and _bg_identity_future:
                        try:
                            _v_pre = _bg_identity_future.result(timeout=2.5)
                            _bg_identity_future = None  # consumed
                            if isinstance(_v_pre, dict):
                                _cands = _v_pre.get("candidates", []) or []
                                if len(_cands) == 1:
                                    _pre_resolved_identity_profile = _cands[0]
                                elif len(_cands) > 1 and _cands[0].get("candidate_match_score", 0) >= 60.0:
                                    _pre_resolved_identity_profile = _cands[0]
                            if _pre_resolved_identity_profile and _pre_resolved_identity_profile.get("district"):
                                effective_pg_district = str(_pre_resolved_identity_profile["district"]).strip()
                        except Exception as _pre_err:
                            print(f"[Background Identity Pre-Resolve Note] {_pre_err}")

                    # Use shared warm PostgreSQL connection pool (0ms SSL handshake + strict 2.5s statement timeout)
                    from app.db.postgres import get_pg_conn

                    with get_pg_conn() as pg_conn:
                        if pg_conn:
                            with pg_conn.cursor(cursor_factory=RealDictCursor) as pg_cur:
                                # 1. Query lexisearch.ecourts_live_records FIRST (<15ms, small high-value live table)
                                # so previously synced eCourts API records are ALWAYS returned even if the 7.9M-row
                                # court_records table hits the 2.5s statement_timeout!
                                live_pg_rows = []
                                try:
                                    live_where = []
                                    live_params = []
                                    if req.cnr and req.cnr.strip():
                                        live_where.append("UPPER(cnr) LIKE %s")
                                        live_params.append(f"%{req.cnr.strip().upper()}%")
                                    elif req.name and req.name.strip():
                                        live_tokens = [t for t in _pg_re.findall(r'[a-zA-Z0-9]+', req.name.strip()) if len(t) >= 2]
                                        if live_tokens:
                                            for tok in live_tokens[:5]:
                                                live_where.append("(party_name ILIKE %s OR COALESCE(petitioner, '') ILIKE %s OR COALESCE(respondent, '') ILIKE %s)")
                                                pat = f"%{tok}%"
                                                live_params.extend([pat, pat, pat])
                                        else:
                                            pat = f"%{req.name.strip()}%"
                                            live_where.append("(party_name ILIKE %s OR COALESCE(petitioner, '') ILIKE %s OR COALESCE(respondent, '') ILIKE %s)")
                                            live_params.extend([pat, pat, pat])
                                    if live_where:
                                        pg_cur.execute(
                                            f"SELECT * FROM lexisearch.ecourts_live_records WHERE {' AND '.join(live_where)} ORDER BY id DESC LIMIT 60;",
                                            tuple(live_params),
                                        )
                                        live_pg_rows = pg_cur.fetchall()
                                except Exception as live_pg_err:
                                    print(f"[PG Direct Fallback ecourts_live_records Warning] {live_pg_err}")
                                    try:
                                        pg_conn.rollback()
                                    except Exception:
                                        pass

                                # 2. Query historical court tables based on req.court_type (each isolated in its own
                                # try/except with a 6s timeout so one slow table never discards rows from other courts)
                                combined_pg_rows = [("ecourts_live_records", r) for r in live_pg_rows]
                                req_ct = (req.court_type or "all").strip().lower()

                                pg_targets = []
                                if req_ct in ("all", "district"):
                                    dist_tbl = "lexisearch.court_records"
                                    try:
                                        if req.state and req.state.strip():
                                            clean_st_key = _pg_re.sub(r'[^a-z0-9]', '', req.state.strip().lower())
                                            canonical_st = CANONICAL_STATES_MAP.get(clean_st_key, req.state.strip())
                                            st_slug = _pg_re.sub(r'[^a-z0-9]+', '_', canonical_st.lower()).strip('_')
                                            pg_cur.execute(
                                                "SELECT 1 FROM information_schema.tables WHERE table_schema = 'district_courts' AND table_name = %s LIMIT 1;",
                                                (st_slug,)
                                            )
                                            if pg_cur.fetchone():
                                                dist_tbl = f"district_courts.{st_slug}"
                                    except Exception:
                                        try:
                                            pg_conn.rollback()
                                        except Exception:
                                            pass
                                    pg_targets.append(("court_records", dist_tbl, "cnr"))

                                if req_ct in ("all", "high"):
                                    pg_targets.append(("high_court_records", "lexisearch.high_court_records", "cnr"))

                                if req_ct in ("all", "supreme"):
                                    pg_targets.append(("supreme_court_records", "lexisearch.supreme_court_records", "diary_number"))

                                target_pg_table = ",".join(t[1] for t in pg_targets) or "lexisearch.court_records"
                                hist_total_fetched = 0
                                for src_key, tbl_name, id_col_name in pg_targets:
                                    try:
                                        pg_cur.execute("SET LOCAL statement_timeout = '6000ms';")
                                        pg_where = []
                                        pg_params = []
                                        if req.cnr and req.cnr.strip():
                                            pg_where.append(f"UPPER(COALESCE({id_col_name}, '')) LIKE %s")
                                            pg_params.append(f"%{req.cnr.strip().upper()}%")
                                        elif req.name and req.name.strip():
                                            ts_clean_name = _pg_re.sub(r'[.\-_/]+', ' ', req.name.strip())
                                            pg_where.append("search_vector @@ plainto_tsquery('english', %s)")
                                            pg_params.append(ts_clean_name)

                                        if effective_pg_district and src_key == "court_records":
                                            pg_where.append("district_name ILIKE %s")
                                            pg_params.append(f"%{effective_pg_district}%")

                                        if pg_where:
                                            pg_sql = f"SELECT * FROM {tbl_name} WHERE {' AND '.join(pg_where)} LIMIT 50;"
                                            pg_cur.execute(pg_sql, tuple(pg_params))
                                            t_rows = pg_cur.fetchall()

                                            if not t_rows and effective_pg_district and len(pg_where) > 1:
                                                pg_cur.execute(
                                                    f"SELECT * FROM {tbl_name} WHERE {pg_where[0]} LIMIT 50;",
                                                    (pg_params[0],)
                                                )
                                                t_rows = pg_cur.fetchall()

                                            if t_rows:
                                                hist_total_fetched += len(t_rows)
                                                for r in t_rows:
                                                    combined_pg_rows.append((src_key, r))
                                    except Exception as hist_pg_err:
                                        err_low = str(hist_pg_err).lower()
                                        print(f"[PG Direct Fallback {tbl_name} Warning] {hist_pg_err}")
                                        try:
                                            pg_conn.rollback()
                                        except Exception:
                                            pass
                                        # If table has no search_vector column (e.g. high/supreme court), retry with party_name ILIKE
                                        if "search_vector" in err_low and req.name and req.name.strip():
                                            try:
                                                pg_cur.execute("SET LOCAL statement_timeout = '6000ms';")
                                                pg_cur.execute(
                                                    f"SELECT * FROM {tbl_name} WHERE party_name ILIKE %s LIMIT 50;",
                                                    (f"%{req.name.strip()}%",),
                                                )
                                                t_rows = pg_cur.fetchall()
                                                if t_rows:
                                                    hist_total_fetched += len(t_rows)
                                                    for r in t_rows:
                                                        combined_pg_rows.append((src_key, r))
                                            except Exception as ilike_err:
                                                print(f"[PG Direct Fallback {tbl_name} ILIKE Warning] {ilike_err}")
                                                try:
                                                    pg_conn.rollback()
                                                except Exception:
                                                    pass

                                q_norm = _pg_re.sub(r'\s+', ' ', _pg_re.sub(r'[.\-_/]+', ' ', (req.name or '').lower())).strip()
                                q_compact = _pg_re.sub(r'[^a-z0-9]', '', q_norm)
                                q_tokens = [t for t in _pg_re.findall(r'[a-z]+', q_norm) if len(t) > 1]

                                seen_pg_cnrs = set()
                                for src_idx, row in combined_pg_rows:
                                    rec = dict(row)
                                    rec_cnr = str(rec.get("cnr") or rec.get("diary_number") or "").strip().upper()
                                    if rec_cnr and rec_cnr in seen_pg_cnrs:
                                        continue
                                    if rec_cnr:
                                        seen_pg_cnrs.add(rec_cnr)
                                    rec.pop("search_vector", None)
                                    rec.pop("raw_json", None)
                                    if "state_code" in rec and not rec.get("state_name"):
                                        rec["state_name"] = rec["state_code"]
                                    if rec.get("case_type"):
                                        rec["case_type"] = str(rec["case_type"]).upper()
                                    else:
                                        cn_upper = str(rec.get("case_number") or "").upper()
                                        if "CRIMINAL" in cn_upper or "CR." in cn_upper or "FIR" in cn_upper or _is_criminal_record_py(rec):
                                            rec["case_type"] = "CRIMINAL"
                                        elif any(k in cn_upper for k in ("CIVIL", "SUIT", "ARBITRATION", "EXECUTION", "FAMILY", "RENT", "COMMERCIAL")):
                                            rec["case_type"] = "CIVIL"
                                    rec["source_index"] = src_idx
                                    if src_idx == "ecourts_live_records":
                                        rec["source_table"] = "ecourts_live_records"
                                        rec["is_live"] = True
                                    p_norm = _pg_re.sub(r'\s+', ' ', _pg_re.sub(r'[.\-_/]+', ' ', str(rec.get("party_name") or "").lower())).strip()
                                    p_compact = _pg_re.sub(r'[^a-z0-9]', '', p_norm)
                                    party_sides = _pg_re.split(r'\bvs\b|\bversus\b', p_norm)
                                    side_token_match = bool(q_tokens) and any(
                                        all(qt in set(_pg_re.findall(r'[a-z]+', side)) for qt in q_tokens)
                                        for side in party_sides
                                    )
                                    if req.cnr and not q_norm:
                                        rec["confidence"] = 100.0
                                    elif q_norm and (q_norm in p_norm or (len(q_compact) >= 5 and q_compact in p_compact)):
                                        rec["confidence"] = 95.0
                                    elif side_token_match:
                                        rec["confidence"] = 92.0
                                    elif q_norm:
                                        rec["confidence"] = round(_pg_difflib.SequenceMatcher(None, q_norm, p_norm).ratio() * 100.0, 1)
                                    else:
                                        rec["confidence"] = 90.0
                                    final_records.append(rec)

                                total_hits = max(total_hits, len(final_records))
                                print(f"[PG Direct Fallback] Fetched {len(final_records)} court records ({len(live_pg_rows)} live_db + {hist_total_fetched} historical [{target_pg_table}], district='{effective_pg_district}')")
                except Exception as pg_fb_err:
                    print(f"[PG Direct Fallback Warning] {pg_fb_err}")
        
        if all_hits:
            max_score = (es_response.get("hits", {}).get("max_score") if 'es_response' in locals() else None) or 1.0
            
            # Group IDs by their source index to batch Postgres queries
            grouped_hits = {}
            for hit in all_hits:
                idx = hit["_index"]
                if idx not in grouped_hits: grouped_hits[idx] = []
                grouped_hits[idx].append(hit)

            conn = get_db_connection()
            if conn:
                try:
                    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                        for idx, hits in grouped_hits.items():
                            table = TABLE_MAPPING.get(idx)
                            if not table: continue
                            
                            # Handle different ID columns (Supreme Court uses case_number/diary_number)
                            id_col = "cnr" if "supreme" not in table else "diary_number"
                            
                            def get_hit_id(hit):
                                if id_col == "diary_number":
                                    return hit["_source"].get("diary_number")
                                return hit["_source"].get("cnr") or hit["_source"].get("diary_number")

                            ids = [get_hit_id(h) for h in hits if get_hit_id(h)]
                            if not ids: continue

                            format_strings = ','.join(['%s'] * len(ids))
                            
                            cursor.execute(f"SELECT * FROM {table} WHERE {id_col} IN ({format_strings})", tuple(ids))
                            rows = cursor.fetchall()
                            
                            for row in rows:
                                # Normalize row to match our UI expectations
                                rec = dict(row)
                                if "state_code" in rec and "state_name" not in rec:
                                    rec["state_name"] = rec["state_code"]
                                # Normalize case_type to uppercase for consistent display
                                if rec.get("case_type"):
                                    rec["case_type"] = rec["case_type"].upper()
                                rec["source_index"] = idx
                                row_id = str(rec.get(id_col))
                                matching_hits = [h for h in hits if str(get_hit_id(h)) == row_id]
                                if matching_hits:
                                    hit = matching_hits[0]
                                    # Fallback: if DB row has no case_type, use ES indexed value
                                    if not rec.get("case_type") and hit["_source"].get("case_type"):
                                        rec["case_type"] = hit["_source"]["case_type"].upper()

                                    # Filter hydrated records by court_type if specified
                                    if req.court_type and req.court_type != "all" and rec.get("court_type") and rec.get("court_type") != req.court_type:
                                        continue
                                    # Filter hydrated records by state if specified
                                    if req.state and not _matches_state_filter(req.state, rec):
                                        continue

                                    # If pure CNR search without name, assign 100% confidence directly
                                    if (not req.name or not req.name.strip()) and req.cnr:
                                        rec["confidence"] = 100.0
                                        final_records.append(rec)
                                        continue

                                    # Absolute True String Distance Scoring with Band Rules
                                    import re
                                    import difflib
                                    
                                    query_name_str = str(req.name).lower().strip()
                                    party_name_str = str(rec.get("party_name", "")).lower().strip()
                                    
                                    def normalize_vs(s):
                                        patterns = [
                                            r'\bversus\b',
                                            r'\bv\.\s*s\.(?!\w)',
                                            r'\bv\.\s*s\b',
                                            r'\bv\s*/\s*s\b',
                                            r'(?<=[a-zA-Z])v/s(?=[a-zA-Z])',
                                            r'(?<=[a-zA-Z])v/s\b',
                                            r'\bv/s(?=[a-zA-Z])',
                                            r'\bvs\.(?!\w)',
                                            r'\bvs\b',
                                            r'(?<=[a-zA-Z])vs(?=[a-zA-Z])',
                                            r'(?<=[a-zA-Z])vs\b',
                                            r'\bvs(?=[a-zA-Z])',
                                            r'\bv\.(?!\w)',
                                            r'\bv\b'
                                        ]
                                        combined_pattern = '|'.join(patterns)
                                        return re.sub(combined_pattern, ' vs ', s, flags=re.IGNORECASE).strip()

                                    query_normalized = normalize_vs(query_name_str)
                                    party_normalized = normalize_vs(party_name_str)

                                    def get_band_score(q, t):
                                        if not q or not t:
                                            return 0.0
                                        q = q.strip()
                                        t = t.strip()
                                        if q == t:
                                            return 100.0
                                        if q in t or t in q:
                                            # Substring match (90-94% band based on noise)
                                            len_ratio = min(len(q), len(t)) / max(len(q), len(t), 1)
                                            return 90.0 + (4.9 * len_ratio)
                                        # Typos or fuzzy match (Cap at 89.9%)
                                        base = difflib.SequenceMatcher(None, q, t).ratio() * 100
                                        return 89.9 if base >= 90.0 else base

                                    # 1. Compare based on active filters
                                    if is_petitioner_active:
                                        p_parts = [p.strip() for p in party_normalized.split(' vs ') if p.strip()]
                                        petitioner_part = p_parts[0] if p_parts else ""
                                        q_parts = [q.strip() for q in query_normalized.split(' vs ') if q.strip()]
                                        q_name = q_parts[0] if q_parts else query_normalized
                                        
                                        score = get_band_score(q_name, petitioner_part)
                                        if score >= 40.0:
                                            rec["confidence"] = round(score, 1)
                                            final_records.append(rec)
                                    elif is_respondent_active:
                                        p_parts = [p.strip() for p in party_normalized.split(' vs ') if p.strip()]
                                        if len(p_parts) >= 2:
                                            respondent_part = p_parts[1]
                                            q_parts = [q.strip() for q in query_normalized.split(' vs ') if q.strip()]
                                            q_name = q_parts[0] if q_parts else query_normalized
                                            
                                            score = get_band_score(q_name, respondent_part)
                                            if score >= 40.0:
                                                rec["confidence"] = round(score, 1)
                                                final_records.append(rec)
                                    else:
                                        # Compare full normalized strings first
                                        best_score = get_band_score(query_normalized, party_normalized)
                                        
                                        # Check split-by-vs comparison if applicable
                                        q_parts = [p.strip() for p in query_normalized.split(' vs ') if p.strip()]
                                        p_parts = [p.strip() for p in party_normalized.split(' vs ') if p.strip()]
                                        
                                        if len(q_parts) >= 2 and len(p_parts) >= 2:
                                            score_aligned_1 = get_band_score(q_parts[0], p_parts[0])
                                            score_aligned_2 = get_band_score(q_parts[1], p_parts[1])
                                            avg_aligned = (score_aligned_1 + score_aligned_2) / 2.0
                                            if avg_aligned > best_score:
                                                best_score = avg_aligned
                                                
                                            score_swapped_1 = get_band_score(q_parts[0], p_parts[1])
                                            score_swapped_2 = get_band_score(q_parts[1], p_parts[0])
                                            avg_swapped = (score_swapped_1 + score_swapped_2) / 2.0
                                            if avg_swapped > best_score:
                                                best_score = avg_swapped
                                        elif len(p_parts) >= 2:
                                            for part in p_parts:
                                                sub_parties = [sp.strip() for sp in part.split(',') if sp.strip()]
                                                if len(sub_parties) > 1:
                                                    for sp in sub_parties:
                                                        score = get_band_score(query_normalized, sp)
                                                        if score > best_score:
                                                            best_score = score
                                                else:
                                                    score = get_band_score(query_normalized, part)
                                                    if score > best_score:
                                                        best_score = score
                                        elif len(q_parts) >= 2:
                                            for part in q_parts:
                                                score = get_band_score(part, party_normalized)
                                                if score > best_score:
                                                    best_score = score

                                        rec["confidence"] = round(best_score, 1)
                                        final_records.append(rec)
                    conn.close()
                except Exception as db_err:
                    print(f"Hydration Error: {db_err}")
                    raise HTTPException(
                        status_code=500,
                        detail=f"Database hydration error: {db_err}"
                    )

        # 2. Collect parallel eCourts results (API call was fired before ES search)
        live_records_to_persist = []
        if _ecourts_future:
            try:
                raw_live_hits = _ecourts_future.result(timeout=3.0)
                if _ecourts_sync_key:
                    _record_ecourts_query_sync(_ecourts_sync_key, len(raw_live_hits or []))
                if raw_live_hits:
                    min_sim = float(os.getenv("ECOURTS_SIMILARITY_MIN_THRESHOLD", "75.0"))
                    scored_live_hits = filter_and_score_ecourts_records(
                        raw_results=raw_live_hits,
                        query_name=req.name,
                        is_petitioner=is_petitioner_active,
                        is_respondent=is_respondent_active,
                        min_similarity=min_sim
                    )
                    print(f"[eCourts Live Engine] {len(scored_live_hits)} of {len(raw_live_hits)} live records passed similarity threshold (>= {min_sim}%)")
                    for s_rec in scored_live_hits[:3]:
                        print(f"  -> Matched: '{s_rec.get('party_name', '')[:45]}' | Score: {s_rec.get('confidence')}% | Court: {s_rec.get('court_name', '')[:40]}")
                    
                    # Deduplicate against current ES hits and DB records via unique CNR
                    existing_cnrs = {str(h.get("_source", {}).get("cnr") or h.get("_source", {}).get("diary_number") or "").upper() for h in all_hits if h.get("_source")}
                    existing_cnrs.update({str(r.get("cnr") or r.get("diary_number") or "").upper() for r in final_records if r.get("cnr") or r.get("diary_number")})
                    
                    for live_rec in scored_live_hits:
                        live_cnr = str(live_rec.get("cnr") or "").upper()
                        if not live_cnr:
                            continue
                        # Apply state filter if user specified one
                        if req.state and not _matches_state_filter(req.state, live_rec):
                            continue
                        # Apply court_type filter if user specified one
                        if req.court_type and req.court_type != "all" and live_rec.get("court_type") != req.court_type:
                            continue
                        # Apply registration date / year filter if user specified one
                        if req.registration_date and not _matches_date_filter(req.registration_date, live_rec):
                            continue

                        if live_cnr in existing_cnrs:
                            # Upgrade existing record to Live Verified
                            for r in final_records:
                                if str(r.get("cnr") or r.get("diary_number") or "").upper() == live_cnr:
                                    r["source_index"] = "ecourts_live_records"
                                    r["source_table"] = "ecourts_live_records"
                                    r["is_live"] = True
                                    r["confidence"] = max(r.get("confidence", 0), live_rec.get("confidence", 0))
                                    if live_rec.get("next_hearing_date"):
                                        r["next_hearing_date"] = live_rec.get("next_hearing_date")
                                    if live_rec.get("case_status"):
                                        r["case_status"] = live_rec.get("case_status")
                                    if live_rec.get("court_name") and not r.get("court_name"):
                                        r["court_name"] = live_rec.get("court_name")
                                    if live_rec.get("establishment_name") and not r.get("establishment_name"):
                                        r["establishment_name"] = live_rec.get("establishment_name")
                                    if live_rec.get("state_name") and not r.get("state_name"):
                                        r["state_name"] = live_rec.get("state_name")
                                    if live_rec.get("district_name") and not r.get("district_name"):
                                        r["district_name"] = live_rec.get("district_name")
                                    break
                            live_records_to_persist.append(live_rec)
                        else:
                            final_records.append(live_rec)
                            live_records_to_persist.append(live_rec)
                            existing_cnrs.add(live_cnr)
            except Exception as ecourts_err:
                print(f"[eCourts Live Sync Warning] {ecourts_err}")

        # Schedule background persistence without blocking the search response
        if live_records_to_persist:
            if background_tasks:
                background_tasks.add_task(persist_ecourts_records, live_records_to_persist)
            else:
                import threading
                threading.Thread(target=persist_ecourts_records, args=(live_records_to_persist,), daemon=True).start()

        # 2.5 Silent background identity resolution (NEVER exposed to client response)
        active_identity_profile = locals().get("_pre_resolved_identity_profile")
        if not active_identity_profile and _bg_identity_future:
            try:
                v_res = _bg_identity_future.result(timeout=2.5)
                if isinstance(v_res, dict):
                    candidates = v_res.get("candidates", []) or []
                    if len(candidates) == 1:
                        active_identity_profile = candidates[0]
                    elif len(candidates) > 1:
                        top_c = candidates[0]
                        has_clue = bool(req.father_name or req.age is not None or req.location_hint or req.district)
                        if has_clue and top_c.get("candidate_match_score", 0) >= 60.0:
                            active_identity_profile = top_c
            except Exception as bg_err:
                print(f"[Background Identity Note] {bg_err}")

        # Fallback: build silent synthetic profile from manual clues for any state
        if not active_identity_profile:
            active_identity_profile = build_synthetic_voter_profile(
                name=req.name,
                state=req.state,
                district=req.district,
                father_name=req.father_name,
                age=req.age,
                location_hint=req.location_hint,
            )

        # If neither ES nor eCourts found records
        if not final_records and not all_hits:
            return {"success": True, "data": [], "total": 0, "search_time_ms": round((time.time() - start_time) * 1000, 2)}

        # Filter by threshold if requested
        if req.threshold is not None and req.threshold > 0:
            min_thresh_pct = req.threshold * 100.0 if req.threshold <= 1.0 else float(req.threshold)
            final_records = [r for r in final_records if r.get("confidence", 0) >= min_thresh_pct]

        # Filter by registration_date / year if requested
        if req.registration_date and req.registration_date.strip():
            final_records = [r for r in final_records if _matches_date_filter(req.registration_date.strip(), r)]

        # Filter by state if requested
        if req.state and req.state.strip():
            final_records = [r for r in final_records if _matches_state_filter(req.state.strip(), r)]

        # Apply silent background identity scoring across ALL records (ES/Postgres + live eCourts)
        _has_user_identity_clues = bool(
            (req.father_name and req.father_name.strip())
            or req.age is not None
            or (req.location_hint and req.location_hint.strip())
        )
        if active_identity_profile:
            final_records = apply_voter_identity_scoring(
                final_records,
                active_identity_profile,
                strict_narrow=_has_user_identity_clues,
            )
            if _has_user_identity_clues:
                is_filtered_search = True
        else:
            # Sort final list: Prioritize Live Verified records first, then highest confidence
            final_records.sort(key=lambda x: (
                1 if (x.get("source_index") == "ecourts_live_records" or x.get("source_table") == "ecourts_live_records" or x.get("is_live")) else 0,
                x.get("confidence", 0)
            ), reverse=True)

        total_filtered = len(final_records)
        if is_filtered_search and all_hits:
            page_records = final_records[from_index : from_index + page_size]
        elif is_filtered_search and not all_hits and len(final_records) > page_size:
            # If combining VM hits with eCourts hits on page 1
            page_records = final_records[from_index : from_index + page_size] if from_index < len(final_records) else final_records[:page_size]
        else:
            page_records = final_records

        import datetime as dt

        def _sanitize_val(v):
            if isinstance(v, (dt.datetime, dt.date)):
                return v.isoformat()
            if v is None or isinstance(v, (str, int, float, bool)):
                return v
            if isinstance(v, (list, tuple, set)):
                return [_sanitize_val(item) for item in v]
            if isinstance(v, dict):
                return {str(dk): _sanitize_val(dv) for dk, dv in v.items()}
            return str(v)

        def sanitize_record(rec):
            """Convert non-JSON-serializable values to safe types recursively preserving dicts and lists."""
            if not isinstance(rec, dict):
                return rec
            return {k: _sanitize_val(v) for k, v in rec.items()}

        page_records = [sanitize_record(r) for r in page_records]

        total_indexed_hits = max(total_hits, total_filtered, len(final_records))
        effective_total = total_filtered if is_filtered_search else max(total_hits, len(final_records))

        # Determine if more records exist on the database / server
        has_more_records = False
        if 'vm_response' in locals() and vm_response and vm_response.get("hasMore") is not None:
            has_more_records = bool(vm_response.get("hasMore"))
        elif total_hits > (from_index + page_size):
            has_more_records = True
        elif effective_total > (from_index + page_size):
            has_more_records = True

        response_data = {
            "success": True,
            "data": page_records,
            "total": effective_total,
            "total_indexed": total_indexed_hits,
            "page": req.page,
            "hasMore": has_more_records,
            "search_time_ms": round((time.time() - start_time) * 1000, 2),
            "cached": False
        }
        
        # Log search query with criminal litigation risk and case status
        if log_query_type:
            criminal_recs = [r for r in page_records if _is_criminal_record_py(r)] if page_records else []
            has_criminal = len(criminal_recs) > 0
            risk_level = "high" if has_criminal else "low"
            
            any_pending = any(
                any(term in str(r.get("case_status") or r.get("status") or "").lower() for term in ("pending", "active", "hearing", "stage", "trial", "pre-trial"))
                for r in criminal_recs
            )
            c_status = ("pending" if any_pending else "disposed") if has_criminal else "clear"
                
            q_term = req.name or req.cnr
            d_str = f"Court: {req.court_type or 'all'}, Match Threshold: {req.threshold or 90}%"
            if has_criminal:
                d_str += f", Criminal ({c_status.capitalize()})"
            search_id_val, _ = log_query(current_user, log_query_type, req.state, risk_level, search_query=q_term, details=d_str, case_status=c_status)
            response_data["search_id"] = search_id_val
        
        set_cached_result(cache_key, response_data)
        if final_records:
            set_cached_result(master_cache_key, {"records": final_records, "total_hits": total_indexed_hits}, ttl_seconds=1800)

        # Predictive prefetch: Asynchronously fetch next page ahead of time so 'Load More' is instant
        if has_more_records and req.page < 10:
            _prefetch_executor.submit(_prefetch_next_page, req.model_dump(), current_user)

        if log_query_type == "paid_report_unlock":
            return response_data
        return _apply_paywall_redaction(response_data, current_user)
        
    except HTTPException as he:
        raise he
    except Exception as e:
        print(f"Search Error: {e}")
        fallback_res = _proxy_to_live_api("/search", req.model_dump(), current_user)
        if fallback_res is not None:
            if "total_indexed" not in fallback_res and "total" in fallback_res:
                fallback_res["total_indexed"] = fallback_res["total"]
            return fallback_res
        raise HTTPException(status_code=500, detail=str(e))

def _normalize_case_report_acts(val):
    if not val:
        return []
    if isinstance(val, str):
        val = val.strip()
        if (val.startswith("[") and val.endswith("]")) or (val.startswith("{") and val.endswith("}")):
            try:
                parsed = json.loads(val)
                return _normalize_case_report_acts(parsed)
            except Exception:
                pass
        if "|" in val:
            parts = [p.strip() for p in val.split("|", 1)]
            return [{"act": parts[0] or "Act Reference", "section": parts[1] if len(parts) > 1 else ""}]
        return [{"act": val, "section": ""}]
    if isinstance(val, list):
        res = []
        for x in val:
            if isinstance(x, dict):
                res.append({
                    "act": x.get("act") or x.get("actName") or x.get("description") or x.get("title") or "Act Reference",
                    "section": x.get("section") or x.get("sections") or x.get("sectionNumber") or ""
                })
            elif isinstance(x, str):
                res.extend(_normalize_case_report_acts(x))
        return res
    if isinstance(val, dict):
        return [{
            "act": val.get("act") or val.get("actName") or val.get("description") or val.get("title") or "Act Reference",
            "section": val.get("section") or val.get("sections") or val.get("sectionNumber") or ""
        }]
    return []

def _normalize_case_report_list(val, list_key=None):
    if not val:
        return []
    if isinstance(val, str):
        val = val.strip()
        if (val.startswith("[") and val.endswith("]")) or (val.startswith("{") and val.endswith("}")):
            try:
                parsed = json.loads(val)
                return _normalize_case_report_list(parsed, list_key=list_key)
            except Exception:
                pass
        return [{"title": val}]
    if isinstance(val, dict):
        if list_key and isinstance(val.get(list_key), list):
            return val[list_key]
        for candidate in ["files", "orders", "judgmentOrders", "interimOrders", "historyOfCaseHearings", "history", "data"]:
            if isinstance(val.get(candidate), list):
                return val[candidate]
        return [val]
    if isinstance(val, list):
        return val
    return []

def _normalize_case_report_strings(val):
    if not val:
        return []
    if isinstance(val, str):
        val = val.strip()
        if val.startswith("{") and val.endswith("}"):
            inner = val[1:-1].strip()
            return [x.strip().strip('"') for x in inner.split(",") if x.strip()]
        if val.startswith("[") and val.endswith("]"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                pass
        return [val] if val else []
    if isinstance(val, list):
        clean = []
        for x in val:
            if isinstance(x, str):
                s = x.strip().strip('"')
                if s.startswith("{") and s.endswith("}"):
                    clean.extend([p.strip().strip('"') for p in s[1:-1].split(",") if p.strip()])
                elif s:
                    clean.append(s)
            elif x is not None:
                clean.append(str(x))
        return clean
    return []

def _normalize_case_report_dict(val):
    if not val:
        return {}
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}

@router.get("/api/case/report/{cnr}")
def get_case_report_endpoint(
    cnr: str,
    refresh: bool = False,
    current_user: str = Depends(get_current_user)
):
    """
    Returns the comprehensive case docket/report for a given CNR.
    1. Checks local DB cache (lexisearch.case_reports) unless refresh=True.
    2. Queries live eCourts Partner API if not cached or refresh requested.
    3. Upserts fresh data to lexisearch.case_reports and syncs status in lexisearch.ecourts_live_records.
    """
    clean_cnr = (cnr or "").strip().upper()
    if not clean_cnr or len(clean_cnr) < 5:
        raise HTTPException(status_code=400, detail="Invalid CNR format")

    _check_api_burst_rate_limit(current_user, "case_report", _env_int("CASE_REPORT_RATE_LIMIT_PER_MIN", 20))

    # Check caller subscription_status (any unpurchased role is blocked from viewing case reports)
    is_platform_admin = False
    try:
        conn = get_sqlite_conn()
        cur = conn.cursor()
        cur.execute("SELECT role, subscription_status FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        u_row = cur.fetchone()
        conn.close()
        if u_row:
            u_role = (u_row["role"] or "law_professional").lower()
            u_sub = (u_row["subscription_status"] or "unpurchased").strip().lower()
            if u_sub not in ("purchased", "subscribed"):
                raise HTTPException(
                    status_code=403,
                    detail="Upgrade required: Case reports are locked for unpurchased accounts."
                )
            if u_role in ["super_admin", "platform_admin"] or current_user.lower() in [
                "anandavelan50@gmail.com", "admin@brainlyn.com", "balasubramaniam.mohan@gmail.com"
            ]:
                is_platform_admin = True
    except HTTPException:
        raise
    except Exception:
        pass

    # 1. Check local DB cache if refresh is not forced
    if not refresh:
        cached_report = get_case_report_from_db(clean_cnr)
        if cached_report:
            raw_data = cached_report.get("raw_report")
            if isinstance(raw_data, str):
                try:
                    raw_data = json.loads(raw_data)
                except Exception:
                    raw_data = {}
            return {
                "success": True,
                "cached": True,
                "cnr": clean_cnr,
                "summary": {
                    "case_number": cached_report.get("case_number"),
                    "party_name": cached_report.get("party_name"),
                    "petitioner": cached_report.get("petitioner"),
                    "respondent": cached_report.get("respondent"),
                    "case_type": cached_report.get("case_type"),
                    "case_status": cached_report.get("case_status"),
                    "court_name": cached_report.get("court_name"),
                    "state_name": cached_report.get("state_name"),
                    "district_name": cached_report.get("district_name"),
                    "registration_date": str(cached_report.get("registration_date") or ""),
                    "filing_date": str(cached_report.get("filing_date") or ""),
                    "next_hearing_date": str(cached_report.get("next_hearing_date") or ""),
                    "decision_date": str(cached_report.get("decision_date") or ""),
                    "first_hearing_date": str(cached_report.get("first_hearing_date") or ""),
                    "judges": _normalize_case_report_strings(cached_report.get("judges")),
                    "petitioner_advocates": _normalize_case_report_strings(cached_report.get("petitioner_advocates")),
                    "respondent_advocates": _normalize_case_report_strings(cached_report.get("respondent_advocates"))
                },
                "hearing_history": _normalize_case_report_list(cached_report.get("hearing_history")),
                "orders": _normalize_case_report_list(cached_report.get("orders")),
                "files": _normalize_case_report_list(cached_report.get("files"), list_key="files"),
                "acts_sections": _normalize_case_report_acts(cached_report.get("acts_sections")),
                "ai_analysis": _normalize_case_report_dict(cached_report.get("ai_analysis")),
                "raw_report": raw_data if is_platform_admin else None,
                "updated_at": str(cached_report.get("updated_at") or "")
            }

    # 2. Fetch live docket from eCourts Partner Case API
    api_res = fetch_case_report_by_cnr(clean_cnr)
    if not api_res or (isinstance(api_res, dict) and api_res.get("error")):
        err_msg = (api_res or {}).get("message", "Case report not found on live eCourts portal")
        status_code = (api_res or {}).get("status_code", 404)
        
        # Check if DB has historical cached version to fall back to
        cached_fallback = get_case_report_from_db(clean_cnr)
        if cached_fallback:
            raw_data = cached_fallback.get("raw_report")
            if isinstance(raw_data, str):
                try:
                    raw_data = json.loads(raw_data)
                except Exception:
                    raw_data = {}
            return {
                "success": True,
                "cached": True,
                "cnr": clean_cnr,
                "warning": f"Live refresh failed ({err_msg}). Displaying cached report.",
                "summary": {
                    "case_number": cached_fallback.get("case_number"),
                    "party_name": cached_fallback.get("party_name"),
                    "petitioner": cached_fallback.get("petitioner"),
                    "respondent": cached_fallback.get("respondent"),
                    "case_type": cached_fallback.get("case_type"),
                    "case_status": cached_fallback.get("case_status"),
                    "court_name": cached_fallback.get("court_name"),
                    "state_name": cached_fallback.get("state_name"),
                    "district_name": cached_fallback.get("district_name"),
                    "registration_date": str(cached_fallback.get("registration_date") or ""),
                    "filing_date": str(cached_fallback.get("filing_date") or ""),
                    "next_hearing_date": str(cached_fallback.get("next_hearing_date") or ""),
                    "decision_date": str(cached_fallback.get("decision_date") or ""),
                    "first_hearing_date": str(cached_fallback.get("first_hearing_date") or ""),
                    "judges": _normalize_case_report_strings(cached_fallback.get("judges")),
                    "petitioner_advocates": _normalize_case_report_strings(cached_fallback.get("petitioner_advocates")),
                    "respondent_advocates": _normalize_case_report_strings(cached_fallback.get("respondent_advocates"))
                },
                "hearing_history": _normalize_case_report_list(cached_fallback.get("hearing_history")),
                "orders": _normalize_case_report_list(cached_fallback.get("orders")),
                "files": _normalize_case_report_list(cached_fallback.get("files"), list_key="files"),
                "acts_sections": _normalize_case_report_acts(cached_fallback.get("acts_sections")),
                "ai_analysis": _normalize_case_report_dict(cached_fallback.get("ai_analysis")),
                "raw_report": raw_data if is_platform_admin else None,
                "updated_at": str(cached_fallback.get("updated_at") or "")
            }
        raise HTTPException(status_code=status_code, detail=err_msg)

    # 3. Persist latest report and update database
    save_case_report(clean_cnr, api_res)

    # 4. Construct response
    data = api_res.get("data") or {}
    case_data = data.get("courtCaseData") or data.get("tribunalCaseData") or {}

    petitioners = case_data.get("petitioners") or []
    respondents = case_data.get("respondents") or []
    p_str = ", ".join(petitioners) if isinstance(petitioners, list) else str(petitioners)
    r_str = ", ".join(respondents) if isinstance(respondents, list) else str(respondents)
    party_title = f"{p_str} vs {r_str}" if (p_str and r_str) else (p_str or r_str or case_data.get("party_name") or "Unknown")

    return {
        "success": True,
        "cached": False,
        "cnr": clean_cnr,
        "summary": {
            "case_number": case_data.get("caseNumber"),
            "party_name": party_title,
            "petitioner": p_str or None,
            "respondent": r_str or None,
            "case_type": case_data.get("caseType"),
            "case_status": case_data.get("caseStatus"),
            "court_name": case_data.get("courtName"),
            "court_code": case_data.get("courtCode"),
            "state_name": case_data.get("state"),
            "district_name": case_data.get("district"),
            "registration_date": case_data.get("registrationDate"),
            "filing_date": case_data.get("filingDate"),
            "next_hearing_date": case_data.get("nextHearingDate"),
            "decision_date": case_data.get("decisionDate"),
            "first_hearing_date": case_data.get("firstHearingDate"),
            "case_duration_days": case_data.get("caseDurationDays"),
            "judges": _normalize_case_report_strings(case_data.get("judges")),
            "petitioner_advocates": _normalize_case_report_strings(case_data.get("petitionerAdvocates")),
            "respondent_advocates": _normalize_case_report_strings(case_data.get("respondentAdvocates"))
        },
        "hearing_history": _normalize_case_report_list(case_data.get("historyOfCaseHearings")),
        "orders": _normalize_case_report_list(case_data.get("judgmentOrders") or case_data.get("interimOrders")),
        "files": _normalize_case_report_list(data.get("files"), list_key="files"),
        "acts_sections": _normalize_case_report_acts(case_data.get("actsAndSections")),
        "ai_analysis": _normalize_case_report_dict(data.get("caseAiAnalysis")),
        "raw_report": api_res if is_platform_admin else None,
        "updated_at": str(time.strftime("%Y-%m-%dT%H:%M:%SZ"))
    }



@router.post("/suggest")
def suggest_names(req: SuggestRequest, current_user: str = Depends(get_current_user)):
    _check_api_burst_rate_limit(current_user, "suggest", 60)
    if not req.name or len(req.name.strip()) < 2:
        return {"success": True, "data": []}
        
    try:
        target_field = req.field if req.field in ["party_name", "state_name", "district_name"] else "party_name"
        
        # We suggest from the main court_records index primarily
        suggest_index = "court_records"
        
        if target_field == "party_name":
            response = es.search(
                index=suggest_index,
                ignore_unavailable=True,
                query={
                    "match": {
                        "party_name.ngram": {
                            "query": req.name,
                            "operator": "and"
                        }
                    }
                },
                size=15,
                source=["party_name"]
            )
            suggestions = list(set([hit["_source"]["party_name"] for hit in response["hits"]["hits"]]))
        else:
            response = es.search(
                index=suggest_index,
                ignore_unavailable=True,
                query={
                    "match": {
                        target_field: {
                            "query": req.name,
                            "operator": "and"
                        }
                    }
                },
                size=0,
                aggs={
                    "unique_values": {
                        "terms": {
                            "field": f"{target_field}.keyword" if target_field in ["state_name", "district_name"] else target_field,
                            "size": 10
                        }
                    }
                }
            )
            suggestions = [bucket["key"] for bucket in response["aggregations"]["unique_values"]["buckets"]]
            
        return {"success": True, "data": suggestions[:8]}
    except Exception as e:
        if "ConnectionError" in str(type(e)) or "Connection error" in str(e) or "10061" in str(e):
            pass
        else:
            print(f"Suggest Error: {e}")
        fallback_res = _proxy_to_live_api("/suggest", req.model_dump(), current_user)
        if fallback_res is not None:
            return fallback_res
        return {"success": True, "data": []}



