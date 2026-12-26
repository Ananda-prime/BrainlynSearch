"""Usage analytics, report/download event logging, and audit logs."""

import os
from typing import Optional, Dict, Any

from fastapi import APIRouter, HTTPException, Depends, Request

from app.core.state import (
    SQLITE_DB_PATH,
    get_sqlite_conn,
    get_current_user,
    _get_redis,
    generate_report_id,
    normalize_indian_state,
)
from app.schemas.models import LogEventRequest
from app.services.geoip_service import (
    extract_client_ip,
    resolve_ip_location,
    format_location_label,
)

router = APIRouter()

@router.post("/api/stats/log_report")
def log_report(request: Request, req: Optional[LogEventRequest] = None, current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT tenant_id FROM users WHERE email = ?;", (current_user,))
        user_row = cur.fetchone()
        tenant_id = user_row["tenant_id"] if user_row else None
        
        rep_name = req.report_name if req else None
        q_term = req.search_query if req else None
        d_str = req.details if req else "SaaS Report Export"
        r_lvl = (req.risk_level if req and req.risk_level in ["high", "medium", "low"] else "low")
        s_id = (req.search_id if req and req.search_id else None)
        r_id = (req.report_id if req and req.report_id else generate_report_id())
        client_ip = extract_client_ip(request)
        geo = resolve_ip_location(client_ip, db_path=SQLITE_DB_PATH, redis_client=_get_redis(), allow_network=False)
        loc_label = format_location_label(geo)

        cur.execute(
            """
            INSERT INTO query_logs (user_email, tenant_id, query_type, risk_level, search_query, details, ip_address, location_label, search_id, report_id) 
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (current_user, tenant_id, "report_generated", r_lvl, q_term or rep_name, d_str, client_ip, loc_label, s_id, r_id)
        )
        conn.commit()
        return {"success": True, "report_id": r_id, "search_id": s_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.post("/api/stats/log_download")
def log_download(request: Request, req: Optional[LogEventRequest] = None, current_user: str = Depends(get_current_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT tenant_id FROM users WHERE email = ?;", (current_user,))
        user_row = cur.fetchone()
        tenant_id = user_row["tenant_id"] if user_row else None

        rep_name = req.report_name if req else None
        q_term = req.search_query if req else None
        d_str = req.details if req else "SaaS PDF/Excel Download"
        s_id = (req.search_id if req and req.search_id else None)
        r_id = (req.report_id if req and req.report_id else generate_report_id())
        client_ip = extract_client_ip(request)
        geo = resolve_ip_location(client_ip, db_path=SQLITE_DB_PATH, redis_client=_get_redis(), allow_network=False)
        loc_label = format_location_label(geo)

        cur.execute(
            """
            INSERT INTO query_logs (user_email, tenant_id, query_type, search_query, details, ip_address, location_label, search_id, report_id) 
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (current_user, tenant_id, "report_downloaded", q_term or rep_name, d_str, client_ip, loc_label, s_id, r_id)
        )
        conn.commit()
        return {"success": True, "report_id": r_id, "search_id": s_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@router.get("/api/stats/audit_logs")
def get_audit_logs(
    metric_type: Optional[str] = "all",
    scope: Optional[str] = "user",
    target_user: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
    current_user: str = Depends(get_current_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        
        # Check current user role and tenant safely
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        user_row = cur.fetchone()
            
        user_role = (user_row["role"] if user_row and user_row["role"] else "law_professional").lower()
        user_tenant = user_row["tenant_id"] if user_row else None
        org_name = user_row["organization_name"] if user_row else None
        org_dom = user_row["organization_domain"] if user_row else None
        
        where_clauses = []
        params = []
        
        # Scope & Target User Enforcement
        if target_user and target_user.strip():
            if user_role == "org_admin":
                cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (target_user.strip(),))
                t_user = cur.fetchone()
                if not t_user or t_user["role"] == "super_admin":
                    raise HTTPException(status_code=403, detail="Permission denied: Org Admin cannot view Super Admin audit logs.")
                caller_tid = (user_tenant or "").strip()
                target_tid = (t_user["tenant_id"] or "").strip()
                if not caller_tid or target_tid != caller_tid:
                    raise HTTPException(status_code=403, detail="Permission denied to view audit logs outside your organization.")
            elif user_role != "super_admin" and target_user.strip().lower() != current_user.lower():
                raise HTTPException(status_code=403, detail="Permission denied to view another user's audit logs.")
            where_clauses.append("LOWER(q.user_email) = LOWER(?)")
            params.append(target_user.strip())
        elif scope == "admin":
            if user_role == "super_admin":
                pass
            elif user_role == "org_admin":
                caller_tid = (user_tenant or "").strip()
                if not caller_tid:
                    where_clauses.append("LOWER(q.user_email) = LOWER(?)")
                    params.append(current_user)
                else:
                    where_clauses.append("(q.tenant_id = ? OR u.tenant_id = ?)")
                    where_clauses.append("u.role IN ('org_admin', 'org_user')")
                    params.extend([caller_tid, caller_tid])
            else:
                raise HTTPException(status_code=403, detail="Super Admin permission required for platform audit logs.")
        elif scope == "org":
            if user_role not in ["org_admin", "super_admin"]:
                raise HTTPException(status_code=403, detail="Org Admin permission required for organization audit logs.")
            where_clauses.append("(q.tenant_id = ? OR u.tenant_id = ?)")
            params.extend([user_tenant, user_tenant])
        else:  # "user"
            where_clauses.append("LOWER(q.user_email) = LOWER(?)")
            params.append(current_user)
            
        # Metric Type Filtering
        if metric_type == "searches":
            where_clauses.append("q.query_type IN ('interactive_search', 'screener_query')")
        elif metric_type == "reports":
            where_clauses.append("q.query_type IN ('report_generated', 'screener_upload')")
        elif metric_type == "risk":
            where_clauses.append("q.risk_level = 'high'")
        elif metric_type == "downloads":
            where_clauses.append("q.query_type = 'report_downloaded'")
        elif metric_type == "api":
            where_clauses.append("q.query_type = 'partner_api_search'")

        # Text Query Filtering (search by name, email, query term, details, state)
        if query and query.strip():
            q_clean = f"%{query.strip().lower()}%"
            where_clauses.append("""
                (LOWER(q.user_email) LIKE ? OR 
                 LOWER(COALESCE(u.full_name, '')) LIKE ? OR 
                 LOWER(COALESCE(u.organization_name, '')) LIKE ? OR 
                 LOWER(COALESCE(q.search_query, '')) LIKE ? OR 
                 LOWER(COALESCE(q.details, '')) LIKE ? OR 
                 LOWER(COALESCE(q.state_name, '')) LIKE ?)
            """)
            params.extend([q_clean] * 6)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        
        # Total Count
        cur.execute(f"""
            SELECT COUNT(*) 
            FROM query_logs q
            LEFT JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
            {where_sql};
        """, params)
        total_count = cur.fetchone()[0]

        # Log Items Query
        cur.execute(f"""
            SELECT 
                q.id,
                q.user_email,
                q.tenant_id,
                q.query_type,
                q.state_name,
                q.risk_level,
                q.case_status,
                q.search_query,
                q.details,
                q.ip_address,
                q.location_label,
                q.search_id,
                q.report_id,
                q.created_at,
                u.full_name,
                u.organization_name,
                u.organization_domain,
                u.role
            FROM query_logs q
            LEFT JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
            {where_sql}
            ORDER BY q.created_at DESC
            LIMIT ? OFFSET ?;
        """, params + [limit, offset])

        rows = cur.fetchall()
        logs = [dict(r) for r in rows]

        return {
            "success": True,
            "metric_type": metric_type,
            "scope": scope,
            "total": total_count,
            "count": len(logs),
            "logs": logs
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit logs: {e}")
    finally:
        conn.close()


@router.get("/api/stats/usage")
def get_usage_stats(
    target_user: Optional[str] = None,
    current_user: str = Depends(get_current_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        
        # Get caller details
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE email = ?;", (current_user,))
        caller_row = cur.fetchone()
        if not caller_row:
            raise HTTPException(status_code=404, detail="User not found.")
            
        caller_role = caller_row["role"] or "law_professional"
        caller_tenant_id = caller_row["tenant_id"]
        
        target_profile = None
        user_to_query = current_user
        is_targeted = bool(target_user and target_user.strip())

        if is_targeted:
            clean_target = target_user.strip().lower()
            if caller_role not in ("super_admin", "org_admin"):
                raise HTTPException(status_code=403, detail="Permission denied to inspect other user analytics")
            
            cur.execute("""
                SELECT id, email, full_name, role, organization_name, organization_domain, tenant_id, is_approved, created_at 
                FROM users 
                WHERE LOWER(email) = ?;
            """, (clean_target,))
            t_row = cur.fetchone()
            if not t_row:
                raise HTTPException(status_code=404, detail=f"Target user '{target_user}' not found.")
            
            # If org_admin, ensure target strictly belongs to their non-empty tenant_id
            if caller_role == "org_admin":
                caller_tid = (caller_tenant_id or "").strip()
                target_tid = (t_row["tenant_id"] or "").strip()
                if not caller_tid or target_tid != caller_tid:
                    raise HTTPException(status_code=403, detail="Permission denied to inspect users outside your organization.")
                if t_row["role"] == "super_admin":
                    raise HTTPException(status_code=403, detail="Permission denied: Org Admin cannot view Super Admin data.")
                
            user_to_query = t_row["email"]
            target_profile = {
                "id": t_row["id"],
                "email": t_row["email"],
                "full_name": t_row["full_name"] or t_row["email"].split('@')[0],
                "role": t_row["role"] or "law_professional",
                "organization_name": t_row["organization_name"] or "Law Professional Account",
                "organization_domain": t_row["organization_domain"],
                "tenant_id": t_row["tenant_id"],
                "is_approved": bool(t_row["is_approved"]),
                "created_at": t_row["created_at"]
            }
            role = t_row["role"] or "law_professional"
            tenant_id = t_row["tenant_id"]
            org_name = t_row["organization_name"]
            is_org = False
            is_super_admin = False
        else:
            role = caller_role
            tenant_id = caller_tenant_id
            org_name = caller_row["organization_name"]
            is_org_admin = (role == "org_admin")
            is_super_admin = (role == "super_admin")
            is_org = bool(tenant_id) and (is_org_admin or is_super_admin)
        
        # Base filter for the active target user
        user_filter = "LOWER(user_email) = LOWER(?)"
        user_param = (user_to_query,)
        
        org_filter = "tenant_id = ?"
        org_param = (tenant_id,)
        
        # Retrieve personal metrics
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query');",
            user_param
        )
        total_searches = cur.fetchone()[0]

        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type = 'partner_api_search';",
            user_param
        )
        api_queries = cur.fetchone()[0]
        
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('report_generated', 'screener_upload');",
            user_param
        )
        reports_generated = cur.fetchone()[0]
        
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type = 'report_downloaded';",
            user_param
        )
        reports_downloaded = cur.fetchone()[0]
        
        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high';",
            user_param
        )
        high_risk_found = cur.fetchone()[0]

        cur.execute(
            f"SELECT COUNT(*) FROM query_logs WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high' AND case_status = 'disposed';",
            user_param
        )
        high_risk_disposed = cur.fetchone()[0]
        high_risk_pending = max(0, high_risk_found - high_risk_disposed)
        
        # Organization Metrics (only for org_admin or super_admin with a tenant_id when not targeting specific individual)
        org_searches = 0
        org_api_queries = 0
        org_reports = 0
        org_downloads = 0
        org_high_risk = 0
        org_high_risk_pending = 0
        org_high_risk_disposed = 0
        member_usage = []
        
        if is_org and not is_targeted:
            if caller_role == "org_admin":
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('interactive_search', 'screener_query');""",
                    (tenant_id, (org_name or "").lower())
                )
                org_searches = cur.fetchone()[0]

                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type = 'partner_api_search';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_api_queries = cur.fetchone()[0]
                
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('report_generated', 'screener_upload');""",
                    (tenant_id, (org_name or "").lower())
                )
                org_reports = cur.fetchone()[0]
                
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type = 'report_downloaded';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_downloads = cur.fetchone()[0]
                
                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('interactive_search', 'screener_query') 
                          AND q.risk_level = 'high';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_high_risk = cur.fetchone()[0]

                cur.execute(
                    f"""SELECT COUNT(*) FROM query_logs q 
                        JOIN users u ON LOWER(q.user_email) = LOWER(u.email)
                        WHERE (q.tenant_id = ? OR LOWER(u.organization_name) = LOWER(?)) 
                          AND u.role IN ('org_admin', 'org_user')
                          AND q.query_type IN ('interactive_search', 'screener_query') 
                          AND q.risk_level = 'high'
                          AND q.case_status = 'disposed';""",
                    (tenant_id, (org_name or "").lower())
                )
                org_high_risk_disposed = cur.fetchone()[0]
                org_high_risk_pending = max(0, org_high_risk - org_high_risk_disposed)
                
                cur.execute(
                    """
                    SELECT email, full_name, role, created_at 
                    FROM users 
                    WHERE (tenant_id = ? OR LOWER(organization_name) = LOWER(?)) 
                      AND role IN ('org_admin', 'org_user')
                    ORDER BY role DESC, full_name ASC;
                    """,
                    (tenant_id, (org_name or "").lower())
                )
                members = cur.fetchall()
            else:
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('interactive_search', 'screener_query');",
                    org_param
                )
                org_searches = cur.fetchone()[0]

                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type = 'partner_api_search';",
                    org_param
                )
                org_api_queries = cur.fetchone()[0]
                
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('report_generated', 'screener_upload');",
                    org_param
                )
                org_reports = cur.fetchone()[0]
                
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type = 'report_downloaded';",
                    org_param
                )
                org_downloads = cur.fetchone()[0]
                
                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high';",
                    org_param
                )
                org_high_risk = cur.fetchone()[0]

                cur.execute(
                    f"SELECT COUNT(*) FROM query_logs WHERE {org_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high' AND case_status = 'disposed';",
                    org_param
                )
                org_high_risk_disposed = cur.fetchone()[0]
                org_high_risk_pending = max(0, org_high_risk - org_high_risk_disposed)
                
                cur.execute(
                    """
                    SELECT email, full_name, role, created_at 
                    FROM users 
                    WHERE tenant_id = ? 
                    ORDER BY role DESC, full_name ASC;
                    """,
                    org_param
                )
                members = cur.fetchall()
            for m in members:
                cur.execute(
                    "SELECT COUNT(*) FROM query_logs WHERE user_email = ? AND query_type IN ('interactive_search', 'screener_query');",
                    (m["email"],)
                )
                m_searches = cur.fetchone()[0]

                cur.execute(
                    "SELECT COUNT(*) FROM query_logs WHERE user_email = ? AND query_type = 'partner_api_search';",
                    (m["email"],)
                )
                m_api = cur.fetchone()[0]
                
                member_usage.append({
                    "email": m["email"],
                    "name": m["full_name"],
                    "role": m["role"] or "org_user",
                    "searches": m_searches,
                    "api_queries": m_api,
                    "joined_at": m["created_at"]
                })

        # Super Admin Platform-Wide Metrics
        system_metrics = None
        if is_super_admin and not is_targeted:
            cur.execute("SELECT COUNT(*) FROM users;")
            total_users_cnt = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(DISTINCT tenant_id) FROM users WHERE tenant_id IS NOT NULL AND tenant_id != '';")
            active_orgs_cnt = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM users WHERE is_approved = 0;")
            pending_approvals_cnt = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type IN ('interactive_search', 'screener_query');")
            total_system_searches = cur.fetchone()[0]

            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type = 'partner_api_search';")
            total_system_api = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high';")
            total_system_high_risk = cur.fetchone()[0]

            cur.execute("SELECT COUNT(*) FROM query_logs WHERE query_type IN ('interactive_search', 'screener_query', 'partner_api_search') AND risk_level = 'high' AND case_status = 'disposed';")
            total_system_high_risk_disposed = cur.fetchone()[0]
            total_system_high_risk_pending = max(0, total_system_high_risk - total_system_high_risk_disposed)

            system_metrics = {
                "total_users": total_users_cnt,
                "active_orgs": active_orgs_cnt,
                "pending_approvals": pending_approvals_cnt,
                "total_searches": total_system_searches,
                "total_api_queries": total_system_api,
                "total_system_api_queries": total_system_api,
                "total_high_risk": total_system_high_risk,
                "total_high_risk_pending": total_system_high_risk_pending,
                "total_high_risk_disposed": total_system_high_risk_disposed
            }
                
        # Time-series data for "Search Volume (30 days)"
        import datetime
        today = datetime.date.today()
        dates_list = [today - datetime.timedelta(days=i) for i in range(29, -1, -1)]
        search_volume_by_day = {d.strftime("%Y-%m-%d"): 0 for d in dates_list}
        
        cur.execute(
            f"""
            SELECT date(created_at) as log_date, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search')
            GROUP BY log_date;
            """,
            user_param
        )
        for row in cur.fetchall():
            d_str = row["log_date"]
            if d_str in search_volume_by_day:
                search_volume_by_day[d_str] = row["cnt"]
                
        # Case Type Donut
        cur.execute(
            f"""
            SELECT query_type, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search')
            GROUP BY query_type;
            """,
            user_param
        )
        case_types = {"interactive": 0, "batch": 0, "api": 0}
        for row in cur.fetchall():
            if row["query_type"] == "interactive_search":
                case_types["interactive"] = row["cnt"]
            elif row["query_type"] == "screener_query":
                case_types["batch"] = row["cnt"]
            elif row["query_type"] == "partner_api_search":
                case_types["api"] = row["cnt"]
                
        # Risk Trend
        risk_trend = {d.strftime("%Y-%m-%d"): {"high": 0, "medium": 0, "low": 0} for d in dates_list}
        cur.execute(
            f"""
            SELECT date(created_at) as log_date, risk_level, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND query_type IN ('interactive_search', 'screener_query', 'partner_api_search')
            GROUP BY log_date, risk_level;
            """,
            user_param
        )
        for row in cur.fetchall():
            d_str = row["log_date"]
            r_lvl = row["risk_level"]
            if d_str in risk_trend:
                risk_trend[d_str][r_lvl] = row["cnt"]
                
        # Top States with Canonical Normalization & Merge
        cur.execute(
            f"""
            SELECT state_name, COUNT(*) as cnt 
            FROM query_logs 
            WHERE {user_filter} AND state_name IS NOT NULL AND state_name != ''
            GROUP BY state_name;
            """,
            user_param
        )
        merged_states: Dict[str, int] = {}
        for row in cur.fetchall():
            norm = normalize_indian_state(row["state_name"])
            if norm:
                merged_states[norm] = merged_states.get(norm, 0) + row["cnt"]

        sorted_states = sorted(merged_states.items(), key=lambda x: x[1], reverse=True)[:5]
        top_states = [{ "state": s, "count": c } for s, c in sorted_states]
        
        return {
            "success": True,
            "role": role,
            "tenant_id": tenant_id,
            "org_name": org_name,
            "target_profile": target_profile,
            "metrics": {
                "total_searches": total_searches,
                "api_queries": api_queries,
                "reports_generated": reports_generated,
                "reports_downloaded": reports_downloaded,
                "high_risk_found": high_risk_found,
                "high_risk_pending": high_risk_pending,
                "high_risk_disposed": high_risk_disposed
            },
            "org_metrics": {
                "total_searches": org_searches,
                "org_api_queries": org_api_queries,
                "api_queries": org_api_queries,
                "reports_generated": org_reports,
                "reports_downloaded": org_downloads,
                "high_risk_found": org_high_risk,
                "high_risk_pending": org_high_risk_pending,
                "high_risk_disposed": org_high_risk_disposed
            } if is_org else None,
            "system_metrics": system_metrics,
            "search_volume": [
                {"date": d, "count": cnt} for d, cnt in search_volume_by_day.items()
            ],
            "case_types": case_types,
            "risk_trend": [
                {"date": d, "high": val["high"], "medium": val["medium"], "low": val["low"]} 
                for d, val in risk_trend.items()
            ],
            "top_states": top_states,
            "members": member_usage
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch usage stats: {e}")
    finally:
        conn.close()


