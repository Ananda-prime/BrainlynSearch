"""Super Admin & Org Admin user, organization, location, and billing management."""

import os
import re
import uuid
import time
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, HTTPException, Depends, Request

from app.core.state import (
    SQLITE_DB_PATH,
    get_sqlite_conn,
    get_current_admin_user,
    get_current_super_admin,
)
from app.schemas.models import (
    CreateUserRequest,
    CreateOrgRequest,
    UpdateRoleRequest,
    UpdateStatusRequest,
    UpdateSubscriptionRequest,
)
from app.services.geoip_service import resolve_ip_location, format_location_label

router = APIRouter()

@router.get("/api/admin/users")
def get_all_users(admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        if not caller:
            raise HTTPException(status_code=404, detail="Admin user not found")
        
        caller_role = caller["role"] or "law_professional"
        caller_tenant = caller["tenant_id"]
        caller_org_name = caller["organization_name"]

        where_clause = ""
        params = []
        if caller_role == "org_admin":
            if not (caller_tenant or "").strip():
                raise HTTPException(status_code=400, detail="Org Admin is not assigned to an organization.")
            where_clause = "WHERE u.tenant_id = ? AND u.role IN ('org_admin', 'org_user')"
            params = [(caller_tenant or "").strip()]

        cur.execute(f"""
            SELECT 
                u.id, 
                u.email, 
                u.full_name, 
                u.role, 
                u.tenant_id, 
                u.organization_name, 
                u.organization_domain, 
                u.is_approved, 
                u.subscription_status,
                u.created_at,
                u.signup_ip,
                u.signup_location,
                u.last_login_ip,
                u.last_login_location,
                u.last_seen_at,
                COALESCE(SUM(CASE WHEN q.query_type IN ('interactive_search', 'screener_query') THEN 1 ELSE 0 END), 0) AS total_searches,
                COALESCE(SUM(CASE WHEN q.query_type IN ('report_generated', 'screener_upload') THEN 1 ELSE 0 END), 0) AS total_reports
            FROM users u
            LEFT JOIN query_logs q ON LOWER(u.email) = LOWER(q.user_email)
            {where_clause}
            GROUP BY u.id
            ORDER BY u.created_at DESC;
        """, params)
        rows = cur.fetchall()
        users = []
        org_map = {}

        for r in rows:
            u_dict = dict(r)
            u_dict["is_approved"] = bool(u_dict["is_approved"])
            u_dict["role"] = "law_professional" if (u_dict["role"] or "law_professional").lower() == "individual" else (u_dict["role"] or "law_professional")
            if u_dict["role"] == "law_professional":
                u_dict["organization_name"] = None
                u_dict["organization_domain"] = None
                u_dict["tenant_id"] = None
            u_dict["subscription_status"] = u_dict.get("subscription_status") if u_dict.get("subscription_status") is not None else ("purchased" if u_dict["role"] in ["super_admin", "org_admin", "org_user"] else "unpurchased")
            users.append(u_dict)

            # Grouping into Organizations / Domains
            org_key = u_dict["organization_name"] or u_dict["organization_domain"] or u_dict["tenant_id"] or "Law Professionals"
            if org_key not in org_map:
                display_name = u_dict["organization_name"] or u_dict["organization_domain"] or u_dict["tenant_id"] or "Law Professionals"
                org_map[org_key] = {
                    "organization_name": display_name,
                    "organization_domain": u_dict["organization_domain"] or None,
                    "tenant_id": u_dict["tenant_id"] or None,
                    "member_count": 0,
                    "total_searches": 0,
                    "total_reports": 0,
                    "members": []
                }
            
            org_map[org_key]["member_count"] += 1
            org_map[org_key]["total_searches"] += u_dict["total_searches"]
            org_map[org_key]["total_reports"] += u_dict["total_reports"]
            org_map[org_key]["members"].append(u_dict)

        # Include Pay-Per-Search (OTP) users for Super Admin visibility
        if caller_role == "super_admin":
            existing_emails = {str(u.get("email") or "").strip().lower() for u in users}
            try:
                cur.execute("""
                    SELECT
                        p.id,
                        p.email,
                        p.phone,
                        p.created_at,
                        p.last_login_at,
                        COALESCE(SUM(CASE WHEN q.query_type IN ('paid_report_unlock', 'interactive_search', 'screener_query') THEN 1 ELSE 0 END), 0) AS total_searches,
                        COALESCE(SUM(CASE WHEN q.query_type IN ('paid_report_unlock', 'report_generated', 'screener_upload') THEN 1 ELSE 0 END), 0) AS total_reports
                    FROM pps_users p
                    LEFT JOIN query_logs q ON LOWER(p.email) = LOWER(q.user_email)
                    GROUP BY p.id
                    ORDER BY p.created_at DESC;
                """)
                pps_rows = cur.fetchall()
            except Exception:
                pps_rows = []

            for pr in pps_rows:
                p_email = str(pr["email"] or "").strip().lower()
                if not p_email or p_email in existing_emails:
                    continue
                p_phone = str(pr["phone"] or "").strip()
                p_searches = int(pr["total_searches"] or 0)
                p_reports = int(pr["total_reports"] or 0)
                p_dict = {
                    "id": -int(pr["id"]),
                    "email": p_email,
                    "full_name": f"{p_email.split('@')[0]} ({p_phone})" if p_phone else p_email.split("@")[0],
                    "role": "pay_per_search",
                    "tenant_id": None,
                    "organization_name": "Pay-Per-Search",
                    "organization_domain": None,
                    "is_approved": True,
                    "subscription_status": "purchased" if p_reports > 0 else "unpurchased",
                    "created_at": pr["created_at"],
                    "signup_ip": None,
                    "signup_location": None,
                    "last_login_ip": None,
                    "last_login_location": None,
                    "last_seen_at": pr["last_login_at"] or pr["created_at"],
                    "total_searches": p_searches,
                    "total_reports": p_reports,
                    "phone": p_phone,
                    "is_pps_user": True,
                }
                users.append(p_dict)

                org_key = "Pay-Per-Search Users"
                if org_key not in org_map:
                    org_map[org_key] = {
                        "organization_name": org_key,
                        "organization_domain": None,
                        "tenant_id": None,
                        "member_count": 0,
                        "total_searches": 0,
                        "total_reports": 0,
                        "members": []
                    }
                org_map[org_key]["member_count"] += 1
                org_map[org_key]["total_searches"] += p_searches
                org_map[org_key]["total_reports"] += p_reports
                org_map[org_key]["members"].append(p_dict)

        organizations = list(org_map.values())

        return {
            "success": True,
            "total": len(users),
            "users": users,
            "organizations": organizations
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch users: {e}")
    finally:
        conn.close()


@router.get("/api/admin/user-locations")
def get_admin_user_locations(
    days: int = 30,
    audience: str = "all",          # "all" | "authenticated" | "anonymous"
    event_type: Optional[str] = None,
    country: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 200,
    admin_user: str = Depends(get_current_admin_user),
):
    """
    Admin IP & Geo-Location Analytics endpoint.
    - super_admin: platform-wide authenticated users + anonymous public visitors
    - org_admin: authenticated users belonging to their organization only
    """
    days = max(1, min(int(days or 30), 365))
    limit = max(1, min(int(limit or 200), 1000))
    audience = (audience or "all").strip().lower()
    if audience not in ("all", "authenticated", "anonymous"):
        audience = "all"

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);",
            (admin_user,),
        )
        caller = cur.fetchone()
        if not caller:
            raise HTTPException(status_code=404, detail="Admin user not found")

        caller_role = caller["role"] or "law_professional"
        is_super = (caller_role == "super_admin") or (
            admin_user.lower() in ("anandavelan50@gmail.com", "balasubramaniam.mohan@gmail.com", "admin@brainlyn.com")
        )
        caller_tenant = caller["tenant_id"]
        caller_org_name = caller["organization_name"]

        where_clauses = [f"a.created_at >= datetime('now', '-{days} days')"]
        params: List[Any] = []

        if not is_super:
            # org_admin: restrict strictly to authenticated members of their own organization
            audience = "authenticated"
            where_clauses.append("a.is_authenticated = 1")
            caller_tid = (caller_tenant or "").strip()
            if not caller_tid:
                where_clauses.append("LOWER(a.user_email) = LOWER(?)")
                params.append(admin_user)
            else:
                where_clauses.append(
                    "(a.tenant_id = ? OR u.tenant_id = ?) AND COALESCE(u.role, '') IN ('org_admin', 'org_user')"
                )
                params.extend([caller_tid, caller_tid])
        else:
            if audience == "authenticated":
                where_clauses.append("a.is_authenticated = 1")
            elif audience == "anonymous":
                where_clauses.append("a.is_authenticated = 0")

        if event_type and event_type.strip() and event_type.strip().lower() != "all":
            where_clauses.append("a.event_type = ?")
            params.append(event_type.strip().lower())

        if country and country.strip() and country.strip().lower() != "all":
            where_clauses.append("LOWER(COALESCE(a.country, '')) = LOWER(?)")
            params.append(country.strip())

        if search and search.strip():
            like_val = f"%{search.strip().lower()}%"
            where_clauses.append(
                "("
                "LOWER(COALESCE(a.user_email, '')) LIKE ? OR "
                "LOWER(COALESCE(u.full_name, '')) LIKE ? OR "
                "LOWER(COALESCE(a.ip_address, '')) LIKE ? OR "
                "LOWER(COALESCE(a.city, '')) LIKE ? OR "
                "LOWER(COALESCE(a.region, '')) LIKE ? OR "
                "LOWER(COALESCE(a.country, '')) LIKE ? OR "
                "LOWER(COALESCE(a.isp, '')) LIKE ? OR "
                "LOWER(COALESCE(a.path, '')) LIKE ?"
                ")"
            )
            params.extend([like_val] * 8)

        where_sql = "WHERE " + " AND ".join(where_clauses)

        # 1. Summary KPIs
        cur.execute(
            f"""
            SELECT
                COUNT(*) AS total_events,
                COUNT(DISTINCT a.ip_address) AS unique_ips,
                COUNT(DISTINCT CASE WHEN a.country IS NOT NULL AND a.country NOT IN ('', 'Unknown') THEN a.country END) AS unique_countries,
                COUNT(DISTINCT CASE WHEN a.city IS NOT NULL AND a.city NOT IN ('', 'Unknown') THEN a.city || ', ' || COALESCE(a.country, '') END) AS unique_cities,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 1 AND a.user_email IS NOT NULL THEN LOWER(a.user_email) END) AS active_users,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 0 THEN COALESCE(NULLIF(a.visitor_id, ''), a.ip_address) END) AS anonymous_visitors
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql};
            """,
            params,
        )
        kpi_row = cur.fetchone()
        summary = {
            "total_events": int(kpi_row["total_events"] or 0),
            "unique_ips": int(kpi_row["unique_ips"] or 0),
            "unique_countries": int(kpi_row["unique_countries"] or 0),
            "unique_cities": int(kpi_row["unique_cities"] or 0),
            "active_users": int(kpi_row["active_users"] or 0),
            "anonymous_visitors": int(kpi_row["anonymous_visitors"] or 0),
        }

        # 2. Breakdown by Country
        cur.execute(
            f"""
            SELECT
                COALESCE(NULLIF(a.country, ''), 'Unknown') AS country,
                COALESCE(a.country_code, '') AS country_code,
                COUNT(*) AS events,
                COUNT(DISTINCT a.ip_address) AS unique_ips,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 1 THEN LOWER(a.user_email) END) AS authenticated_users,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 0 THEN COALESCE(NULLIF(a.visitor_id, ''), a.ip_address) END) AS anonymous_visitors
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql}
            GROUP BY COALESCE(NULLIF(a.country, ''), 'Unknown'), COALESCE(a.country_code, '')
            ORDER BY events DESC
            LIMIT 25;
            """,
            params,
        )
        by_country = [dict(r) for r in cur.fetchall()]

        # 3. Breakdown by City (with avg coordinates for optional map plotting)
        cur.execute(
            f"""
            SELECT
                COALESCE(NULLIF(a.city, ''), 'Unknown') AS city,
                COALESCE(a.region, '') AS region,
                COALESCE(NULLIF(a.country, ''), 'Unknown') AS country,
                COALESCE(a.country_code, '') AS country_code,
                AVG(a.latitude) AS latitude,
                AVG(a.longitude) AS longitude,
                COUNT(*) AS events,
                COUNT(DISTINCT a.ip_address) AS unique_ips,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 1 THEN LOWER(a.user_email) END) AS authenticated_users,
                COUNT(DISTINCT CASE WHEN a.is_authenticated = 0 THEN COALESCE(NULLIF(a.visitor_id, ''), a.ip_address) END) AS anonymous_visitors
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql}
            GROUP BY
                COALESCE(NULLIF(a.city, ''), 'Unknown'),
                COALESCE(a.region, ''),
                COALESCE(NULLIF(a.country, ''), 'Unknown'),
                COALESCE(a.country_code, '')
            ORDER BY events DESC
            LIMIT 30;
            """,
            params,
        )
        by_city = [dict(r) for r in cur.fetchall()]

        # 4. Recent Activity Feed
        cur.execute(
            f"""
            SELECT
                a.id, a.user_email, a.visitor_id, a.is_authenticated, a.event_type,
                a.ip_address, a.country, a.country_code, a.region, a.city,
                a.latitude, a.longitude, a.isp, a.user_agent, a.device_type,
                a.path, a.referrer, a.created_at,
                u.full_name, u.role, u.organization_name
            FROM user_access_logs a
            LEFT JOIN users u ON LOWER(a.user_email) = LOWER(u.email)
            {where_sql}
            ORDER BY a.created_at DESC
            LIMIT ?;
            """,
            params + [limit],
        )
        recent_activity = []
        for r in cur.fetchall():
            item = dict(r)
            item["is_authenticated"] = bool(item["is_authenticated"])
            item["location_label"] = format_location_label(item)
            recent_activity.append(item)

        return {
            "success": True,
            "days": days,
            "audience": audience,
            "is_super_admin": is_super,
            "summary": summary,
            "by_country": by_country,
            "by_city": by_city,
            "recent_activity": recent_activity,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch user locations: {e}")
    finally:
        conn.close()


@router.get("/api/admin/user-access-history")
def get_user_access_history(
    email: Optional[str] = None,
    user_id: Optional[int] = None,
    limit: int = 100,
    admin_user: str = Depends(get_current_admin_user),
):
    """Per-user IP & geographic access history for admins."""
    limit = max(1, min(int(limit or 100), 500))
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);",
            (admin_user,),
        )
        caller = cur.fetchone()
        if not caller:
            raise HTTPException(status_code=404, detail="Admin user not found")

        caller_role = caller["role"] or "law_professional"
        is_super = (caller_role == "super_admin") or (
            admin_user.lower() in ("anandavelan50@gmail.com", "balasubramaniam.mohan@gmail.com", "admin@brainlyn.com")
        )

        if user_id is not None:
            cur.execute(
                "SELECT id, email, full_name, role, tenant_id, organization_name, signup_ip, signup_location, last_login_ip, last_login_location, last_seen_at FROM users WHERE id = ?;",
                (user_id,),
            )
        elif email and email.strip():
            cur.execute(
                "SELECT id, email, full_name, role, tenant_id, organization_name, signup_ip, signup_location, last_login_ip, last_login_location, last_seen_at FROM users WHERE LOWER(email) = LOWER(?);",
                (email.strip(),),
            )
        else:
            raise HTTPException(status_code=400, detail="Either 'email' or 'user_id' is required.")

        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Target user not found.")

        if not is_super:
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Org Admin cannot inspect Super Admin access history.")
            caller_tid = (caller["tenant_id"] or "").strip()
            target_tid = (target["tenant_id"] or "").strip()
            if not caller_tid or target_tid != caller_tid:
                raise HTTPException(status_code=403, detail="Permission denied outside your organization.")

        target_email = target["email"]
        cur.execute(
            """
            SELECT
                id, event_type, ip_address, country, country_code, region, city,
                latitude, longitude, isp, user_agent, device_type, path, created_at
            FROM user_access_logs
            WHERE LOWER(user_email) = LOWER(?)
            ORDER BY created_at DESC
            LIMIT ?;
            """,
            (target_email, limit),
        )
        history = []
        distinct_ips = set()
        distinct_locations = set()
        for r in cur.fetchall():
            item = dict(r)
            loc = format_location_label(item)
            item["location_label"] = loc
            if item.get("ip_address"):
                distinct_ips.add(item["ip_address"])
            if loc and loc != "Unknown":
                distinct_locations.add(loc)
            history.append(item)

        return {
            "success": True,
            "user": dict(target),
            "unique_ip_count": len(distinct_ips),
            "unique_ips": sorted(distinct_ips),
            "unique_locations": sorted(distinct_locations),
            "history": history,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch user access history: {e}")
    finally:
        conn.close()

@router.get("/api/admin/billing/report")
def get_billing_report(
    entity_type: str = "organization",
    target_id: Optional[str] = None,
    billing_month: Optional[str] = "all",
    rate_search: float = 0.05,
    rate_report: float = 0.25,
    rate_api: float = 0.03,
    rate_risk: Optional[float] = None,
    current_user: str = Depends(get_current_admin_user)
):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        import random, datetime

        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
        caller_rec = cur.fetchone()
        caller_role = caller_rec["role"] if caller_rec else "law_professional"

        where_clauses = []
        params = []

        billed_to = {
            "entity_type": entity_type,
            "organization_name": "Law Professional Account",
            "organization_domain": None,
            "tenant_id": None,
            "admin_email": target_id or "N/A",
            "full_name": "Law Professional Billed Account"
        }

        user_emails = []
        caller_tid = (caller_rec["tenant_id"] or "").strip() if caller_rec else ""
        if caller_role == "org_admin" and not caller_tid:
            raise HTTPException(status_code=403, detail="Org Admin is not assigned to an organization.")

        if entity_type == "organization" and target_id:
            clean_target = caller_tid if caller_role == "org_admin" else target_id.strip()
            role_filter = "AND role IN ('org_admin', 'org_user')" if caller_role == "org_admin" else ""
            if caller_role == "org_admin":
                cur.execute(
                    f"SELECT email, organization_name, organization_domain, tenant_id, full_name, role FROM users WHERE tenant_id = ? {role_filter};",
                    (clean_target,),
                )
            else:
                cur.execute(f"""
                    SELECT email, organization_name, organization_domain, tenant_id, full_name, role 
                    FROM users 
                    WHERE (tenant_id = ? OR LOWER(organization_domain) = LOWER(?) OR LOWER(organization_name) = LOWER(?)) {role_filter};
                """, (clean_target, clean_target, clean_target))
            org_users = cur.fetchall()
            for u_r in org_users:
                user_emails.append(u_r["email"].lower())
                if u_r["role"] in ["org_admin", "super_admin"] or not billed_to["tenant_id"]:
                    billed_to["tenant_id"] = u_r["tenant_id"] or clean_target
                    billed_to["organization_name"] = u_r["organization_name"] or clean_target
                    billed_to["organization_domain"] = u_r["organization_domain"]
                    billed_to["admin_email"] = u_r["email"]
                    billed_to["full_name"] = u_r["full_name"] or u_r["email"]

            if not billed_to["tenant_id"]:
                billed_to["organization_name"] = clean_target
                billed_to["tenant_id"] = clean_target

            if user_emails:
                placeholders = ",".join(["?"] * len(user_emails))
                where_clauses.append(f"(q.tenant_id = ? OR LOWER(q.user_email) IN ({placeholders}))")
                params.append(clean_target)
                params.extend(user_emails)
            else:
                where_clauses.append("q.tenant_id = ?")
                params.append(clean_target)

        elif entity_type in ("individual", "law_professional") and target_id:
            clean_target = target_id.strip().lower()
            cur.execute("SELECT email, full_name, role, organization_name, organization_domain, tenant_id FROM users WHERE LOWER(email) = ?;", (clean_target,))
            u_row = cur.fetchone()
            if u_row:
                if caller_role == "org_admin":
                    if u_row["role"] == "super_admin" or (u_row["tenant_id"] or "").strip() != caller_tid:
                        raise HTTPException(status_code=403, detail="Permission denied: Org Admin cannot view billing outside their organization.")
                billed_to["admin_email"] = u_row["email"]
                billed_to["full_name"] = u_row["full_name"] or u_row["email"]
                billed_to["organization_name"] = u_row["organization_name"] or "Law Professional Account"
                billed_to["organization_domain"] = u_row["organization_domain"]
                billed_to["tenant_id"] = u_row["tenant_id"]
            elif caller_role == "org_admin":
                raise HTTPException(status_code=403, detail="Permission denied: Target user not found in your organization.")
            
            where_clauses.append("LOWER(q.user_email) = ?")
            params.append(clean_target)
        elif caller_role == "org_admin":
            where_clauses.append("q.tenant_id = ?")
            params.append(caller_tid)

        # Billing Month Filter
        if billing_month and billing_month != "all":
            where_clauses.append("strftime('%Y-%m', q.created_at) = ?")
            params.append(billing_month)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        # Fetch Aggregated Counts using fast indexed queries
        cur.execute(f"""
            SELECT 
                SUM(CASE WHEN q.query_type IN ('interactive_search', 'screener_query') THEN 1 ELSE 0 END) as total_searches,
                SUM(CASE WHEN q.query_type IN ('report_generated', 'screener_upload') THEN 1 ELSE 0 END) as total_reports,
                SUM(CASE WHEN q.query_type = 'partner_api_search' THEN 1 ELSE 0 END) as total_api,
                SUM(CASE WHEN q.query_type = 'report_downloaded' THEN 1 ELSE 0 END) as total_downloads
            FROM query_logs q
            {where_sql};
        """, params)

        summary_row = cur.fetchone()
        searches_cnt = (summary_row["total_searches"] or 0) if summary_row else 0
        reports_cnt = (summary_row["total_reports"] or 0) if summary_row else 0
        api_cnt = (summary_row["total_api"] or 0) if summary_row else 0
        downloads_cnt = (summary_row["total_downloads"] or 0) if summary_row else 0

        search_amount = round(searches_cnt * rate_search, 2)
        report_amount = round(reports_cnt * rate_report, 2)
        api_amount = round(api_cnt * rate_api, 2)
        subtotal = round(search_amount + report_amount + api_amount, 2)
        tax_rate = 0.08
        tax_amount = round(subtotal * tax_rate, 2)
        total_amount = round(subtotal + tax_amount, 2)

        now = datetime.datetime.now()
        inv_no = f"INV-{now.strftime('%Y%m')}-{random.randint(1000, 9999)}"

        line_items = [
            {
                "description": "Interactive & Screener Database Searches",
                "volume": searches_cnt,
                "rate": f"${rate_search:.2f} / search",
                "amount": f"${search_amount:.2f}"
            },
            {
                "description": "AI Legal Analysis Reports Generated",
                "volume": reports_cnt,
                "rate": f"${rate_report:.2f} / report",
                "amount": f"${report_amount:.2f}"
            },
            {
                "description": "Partner REST API v1 Enterprise Queries",
                "volume": api_cnt,
                "rate": f"${rate_api:.2f} / query",
                "amount": f"${api_amount:.2f}"
            },
            {
                "description": "PDF / Excel Audit Export Access",
                "volume": downloads_cnt,
                "rate": "Included",
                "amount": "$0.00"
            }
        ]

        # Fetch Itemized Audit Logs for Reconciliation
        cur.execute(f"""
            SELECT 
                q.id, q.user_email, q.query_type, q.state_name, q.risk_level, 
                q.search_query, q.details, q.created_at
            FROM query_logs q
            {where_sql}
            ORDER BY q.created_at DESC
            LIMIT 100;
        """, params)

        rows = cur.fetchall()
        itemized_logs = [dict(r) for r in rows]

        return {
            "success": True,
            "invoice_no": inv_no,
            "date_generated": now.strftime("%B %d, %Y"),
            "billing_month": billing_month,
            "billed_to": billed_to,
            "issuer": {
                "company": "Watch Dog AI — Person & Global Check",
                "department": "Enterprise Billing Operations",
                "email": os.getenv("BILLING_EMAIL") or "billing@watchdogai.in",
                "website": "https://watchdogai.in"
            },
            "line_items": line_items,
            "subtotal": f"${subtotal:.2f}",
            "tax_rate": "8%",
            "tax_amount": f"${tax_amount:.2f}",
            "total_amount": f"${total_amount:.2f}",
            "itemized_logs": itemized_logs
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate billing report: {e}")
    finally:
        conn.close()


@router.post("/api/admin/billing-report/send-email")
def send_billing_invoice_report_email(
    request: Request,
    payload: Dict[str, Any],
    admin_user: str = Depends(get_current_admin_user),
):
    """Emails the current Executive SaaS Billing & Reconciliation Statement from billing@watchdogai.in."""
    import html as _html
    from app.core.state import _check_auth_rate_limit
    from app.core.security import send_billing_invoice_email

    _check_auth_rate_limit(request, "send_invoice_email", max_hits=5, window_sec=60.0)

    recipient = str(payload.get("recipient_email") or "").strip().lower()
    if not recipient or "@" not in recipient or "\n" in recipient or "\r" in recipient:
        raise HTTPException(status_code=400, detail="A valid recipient email address is required.")

    # Enforce strict RBAC: only super_admin may email external recipients; org_admin may only email their own account
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = (caller["role"] if caller else "").lower()
    finally:
        conn.close()

    if caller_role != "super_admin" and recipient != admin_user.strip().lower():
        raise HTTPException(
            status_code=403,
            detail="Only Super Admin may email billing invoices to other recipients.",
        )

    raw_items = payload.get("line_items") if isinstance(payload.get("line_items"), list) else []
    safe_items = []
    for it in raw_items[:50]:
        if isinstance(it, dict):
            safe_items.append({k: _html.escape(str(v or "")) for k, v in it.items()})

    res = send_billing_invoice_email(
        recipient_email=recipient,
        invoice_no=_html.escape(str(payload.get("invoice_no") or "INV-WATCHDOG")[:64]),
        date_generated=_html.escape(str(payload.get("date_generated") or "")[:64]),
        billing_period=_html.escape(str(payload.get("billing_period") or "All Time (Aggregated)")[:80]),
        organization_name=_html.escape(str(payload.get("organization_name") or "Valued Client")[:120]),
        organization_domain=_html.escape(str(payload.get("organization_domain") or "N/A")[:120]),
        tenant_id=_html.escape(str(payload.get("tenant_id") or "N/A")[:80]),
        line_items=safe_items,
        subtotal=_html.escape(str(payload.get("subtotal") or "$0.00")[:32]),
        tax_rate=float(payload.get("tax_rate") if payload.get("tax_rate") is not None else 8.0),
        tax_amount=_html.escape(str(payload.get("tax_amount") or "$0.00")[:32]),
        total_amount=_html.escape(str(payload.get("total_amount") or "$0.00")[:32]),
    )
    if not res.get("sent"):
        raise HTTPException(status_code=502, detail=f"Failed to send invoice email: {res.get('error') or 'SMTP error'}")

    return {
        "success": True,
        "message": f"Invoice sent to {recipient}.",
        "recipient": recipient,
        "sender": res.get("sender") or "billing@watchdogai.in",
        "invoice_no": str(payload.get("invoice_no") or "INV-WATCHDOG")[:64],
    }


@router.post("/api/admin/users")
def create_user_by_admin(req: CreateUserRequest, admin_user: str = Depends(get_current_admin_user)):
    email = req.email.lower().strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address.")
    
    password = (req.password or "").strip() or "User@123"
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    role = req.role.lower().strip()

    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, tenant_id, organization_name, organization_domain, subscription_status FROM users WHERE LOWER(email) = LOWER(?);",
            (admin_user,),
        )
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "law_professional"
        
        if caller_role == "org_admin":
            # Org admin can strictly only create org_user or org_admin within their own tenant
            if role not in ("org_admin", "org_user"):
                raise HTTPException(
                    status_code=403,
                    detail="Organization Admins can only add Organization Members or Organization Admins to their own organization.",
                )
            tenant_id = caller["tenant_id"]
            org_name = caller["organization_name"]
            org_dom = caller["organization_domain"]
            sub_status = (caller["subscription_status"] or "unpurchased").strip().lower()
            if sub_status not in ("purchased", "unpurchased"):
                sub_status = "unpurchased"
        elif caller_role == "super_admin":
            valid_roles = [
                "super_admin", "org_admin", "org_user", "law_professional", "individual",
                "qc_advocate_admin", "qc_advocate_user"
            ]
            if role not in valid_roles:
                raise HTTPException(status_code=400, detail=f"Invalid role. Options are: {', '.join(valid_roles)}")
            if role == "individual":
                role = "law_professional"
            tenant_id = req.tenant_id
            org_name = (req.organization_name or "").strip() or None
            org_dom = (req.organization_domain or "").strip().lower() or None
            sub_status = (req.subscription_status or "unpurchased").strip().lower()
            if sub_status not in ("purchased", "unpurchased"):
                sub_status = "unpurchased"
            if role in ("qc_advocate_admin", "qc_advocate_user"):
                tenant_id = "watchdog_internal"
                org_name = "Watch Dog AI Legal QC"
                org_dom = "watchdogai.in"
                sub_status = "purchased"
            elif role == "super_admin":
                sub_status = "purchased"
                if not tenant_id and org_dom:
                    tenant_id = f"ORG-{org_dom.replace('.', '-').lower()}"
                elif not tenant_id and org_name:
                    tenant_id = f"ORG-{''.join(c for c in org_name if c.isalnum()).lower()}"
            elif role == "law_professional":
                tenant_id = None
                org_name = None
                org_dom = None
            else:
                if not tenant_id and org_dom:
                    clean_dom = org_dom.replace(".", "-").lower()
                    tenant_id = f"ORG-{clean_dom}"
                elif not tenant_id and org_name:
                    clean_name = "".join(c for c in org_name if c.isalnum()).lower()
                    tenant_id = f"ORG-{clean_name}"
        else:
            raise HTTPException(status_code=403, detail="Insufficient privileges to create users.")

        from app.core.security import hash_password

        cur.execute("SELECT id FROM users WHERE LOWER(email) = ?;", (email,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="User with this email already exists.")
            
        hashed_pwd = hash_password(password)

        cur.execute("""
            INSERT INTO users (email, password_hash, full_name, role, tenant_id, organization_name, organization_domain, subscription_status, is_approved)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1);
        """, (email, hashed_pwd, (req.full_name or "").strip() or email.split("@")[0], role, tenant_id, org_name, org_dom, sub_status))
        conn.commit()
        new_id = cur.lastrowid
        return {
            "success": True,
            "message": f"User '{email}' provisioned successfully.",
            "user_id": new_id,
            "role": role,
            "tenant_id": tenant_id,
            "subscription_status": sub_status,
        }
    finally:
        conn.close()

@router.post("/api/admin/organizations")
def create_organization_by_admin(req: CreateOrgRequest, admin_user: str = Depends(get_current_admin_user)):
    org_name = req.organization_name.strip()
    if not org_name:
        raise HTTPException(status_code=400, detail="Organization name is required.")
        
    domain = (req.organization_domain or "").strip().lower()
    clean_key = domain.replace(".", "-") if domain else "".join(c for c in org_name if c.isalnum()).lower()
    tenant_id = f"ORG-{clean_key}"
    
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        
        # If admin_email provided, assign or create the org_admin
        admin_email = (req.admin_email or "").strip().lower()
        if admin_email:
            from app.core.security import hash_password
                
            cur.execute("SELECT id FROM users WHERE LOWER(email) = ?;", (admin_email,))
            existing_user = cur.fetchone()
            if existing_user:
                cur.execute("""
                    UPDATE users 
                    SET role = 'org_admin', organization_name = ?, organization_domain = ?, tenant_id = ?, is_approved = 1
                    WHERE id = ?;
                """, (org_name, domain or None, tenant_id, existing_user["id"]))
            else:
                pwd = req.admin_password or "OrgAdmin@123"
                hashed_pwd = hash_password(pwd)
                cur.execute("""
                    INSERT INTO users (email, password_hash, full_name, role, tenant_id, organization_name, organization_domain, is_approved)
                    VALUES (?, ?, ?, 'org_admin', ?, ?, ?, 1);
                """, (admin_email, hashed_pwd, req.admin_name or admin_email.split("@")[0], tenant_id, org_name, domain or None))
                
        conn.commit()
        return {
            "success": True,
            "message": f"Organization '{org_name}' created successfully.",
            "tenant_id": tenant_id,
            "organization_name": org_name,
            "organization_domain": domain
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create organization: {e}")
    finally:
        conn.close()

@router.put("/api/admin/users/{user_id}/role")
def update_user_role(user_id: int, req: UpdateRoleRequest, admin_user: str = Depends(get_current_admin_user)):
    valid_roles = [
        "super_admin", "org_admin", "org_user", "law_professional", "individual",
        "qc_advocate_admin", "qc_advocate_user"
    ]
    role = req.role.lower().strip()
    if role not in valid_roles:
        raise HTTPException(status_code=400, detail=f"Invalid role. Options are: {', '.join(valid_roles)}")
    if role == "individual":
        role = "law_professional"
        
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name, organization_domain FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "law_professional"

        if user_id < 0:
            raise HTTPException(status_code=400, detail="Pay-Per-Search (OTP) users do not support role changes.")

        cur.execute("SELECT email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")

        target_role = target["role"]
        
        if caller_role == "org_admin":
            # Org admin can only manage users in their own tenant
            caller_tid = (caller["tenant_id"] or "").strip()
            target_tid = (target["tenant_id"] or "").strip()
            if not caller_tid or target_tid != caller_tid:
                raise HTTPException(status_code=403, detail="Permission denied to modify users outside your organization.")
            if target_role in ("super_admin", "qc_advocate_admin", "qc_advocate_user") or role in ("super_admin", "qc_advocate_admin", "qc_advocate_user"):
                raise HTTPException(status_code=403, detail="Org admins cannot modify Super Admin or Internal Legal QC permissions.")
            if role not in ["org_admin", "org_user"]:
                role = "org_user"
            tenant_id = caller["tenant_id"]
            org_name = caller["organization_name"]
            org_dom = caller["organization_domain"]
        else:
            tenant_id = req.tenant_id
            org_name = (req.organization_name or "").strip() or None
            org_dom = (req.organization_domain or "").strip() or None
            if role in ("qc_advocate_admin", "qc_advocate_user"):
                tenant_id = "watchdog_internal"
                org_name = org_name or "Watch Dog AI Legal QC"
                org_dom = org_dom or "watchdogai.in"
            elif role == "law_professional":
                tenant_id = None
                org_name = None
                org_dom = None
            elif org_name or org_dom:
                if not tenant_id and org_dom:
                    clean_dom = org_dom.replace(".", "-").lower()
                    tenant_id = f"ORG-{clean_dom}"
                elif not tenant_id and org_name:
                    clean_name = "".join(c for c in org_name if c.isalnum()).lower()
                    tenant_id = f"ORG-{clean_name}"

        # Strictly Super Admin only may modify subscription_status
        sub_status = (req.subscription_status or "").strip().lower() if (caller_role == "super_admin" and req.subscription_status) else None
        if sub_status:
            cur.execute("""
                UPDATE users 
                SET role = ?, organization_name = ?, organization_domain = ?, tenant_id = ?, subscription_status = ? 
                WHERE id = ?;
            """, (role, org_name, org_dom, tenant_id, sub_status, user_id))
        else:
            cur.execute("""
                UPDATE users 
                SET role = ?, organization_name = ?, organization_domain = ?, tenant_id = ? 
                WHERE id = ?;
            """, (role, org_name, org_dom, tenant_id, user_id))
        conn.commit()
        return {"success": True, "message": "User role, organization & subscription updated successfully."}
    finally:
        conn.close()

@router.put("/api/admin/users/{user_id}/status")
def update_user_status(user_id: int, req: UpdateStatusRequest, admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "law_professional"

        if user_id < 0:
            raise HTTPException(status_code=400, detail="Pay-Per-Search (OTP) users do not require approval status changes.")

        cur.execute("SELECT email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
            
        if caller_role == "org_admin":
            caller_tid = (caller["tenant_id"] or "").strip()
            target_tid = (target["tenant_id"] or "").strip()
            if not caller_tid or target_tid != caller_tid:
                raise HTTPException(status_code=403, detail="Permission denied to modify users outside your organization.")
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Cannot alter Super Admin status.")

        new_status = 1 if req.is_approved else 0
        cur.execute("UPDATE users SET is_approved = ? WHERE id = ?;", (new_status, user_id))
        conn.commit()
        return {"success": True, "message": "User status updated successfully."}
    finally:
        conn.close()

@router.put("/api/admin/users/{user_id}/subscription")
def update_user_subscription(user_id: int, req: UpdateSubscriptionRequest, admin_user: str = Depends(get_current_super_admin)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "law_professional"

        cur.execute("SELECT id, email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
            
        if caller_role == "org_admin":
            caller_tid = (caller["tenant_id"] or "").strip()
            target_tid = (target["tenant_id"] or "").strip()
            if not caller_tid or target_tid != caller_tid:
                raise HTTPException(status_code=403, detail="Permission denied to modify users outside your organization.")
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Cannot modify Super Admin subscription.")

        valid_statuses = ["purchased", "unpurchased", "subscribed", "unsubscribed"]
        clean_status = req.subscription_status.strip().lower()
        if clean_status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of {valid_statuses}")
            
        cur.execute("UPDATE users SET subscription_status = ? WHERE id = ?;", (clean_status, user_id))
        conn.commit()
        return {"success": True, "message": f"User subscription status updated to {clean_status}.", "subscription_status": clean_status}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update subscription: {e}")
    finally:
        conn.close()

@router.delete("/api/admin/users/{user_id}")
def delete_user(user_id: int, admin_user: str = Depends(get_current_admin_user)):
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT role, tenant_id, organization_name FROM users WHERE LOWER(email) = LOWER(?);", (admin_user,))
        caller = cur.fetchone()
        caller_role = caller["role"] if caller else "law_professional"

        # Support deleting Pay-Per-Search (pps_users) accounts (negative IDs, super_admin only)
        if user_id < 0:
            if caller_role != "super_admin":
                raise HTTPException(status_code=403, detail="Super Admin permission required to delete Pay-Per-Search users.")
            pps_id = abs(user_id)
            cur.execute("SELECT email FROM pps_users WHERE id = ?;", (pps_id,))
            pps_target = cur.fetchone()
            if not pps_target:
                raise HTTPException(status_code=404, detail="Pay-Per-Search user not found.")
            target_email = str(pps_target["email"]).lower()
            cur.execute("DELETE FROM pps_users WHERE id = ?;", (pps_id,))
            cur.execute("DELETE FROM query_logs WHERE LOWER(user_email) = LOWER(?);", (target_email,))
            conn.commit()
            return {"success": True, "message": f"Pay-Per-Search user '{target_email}' removed successfully."}

        cur.execute("SELECT email, role, tenant_id, organization_name FROM users WHERE id = ?;", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found.")
            
        target_email = target["email"].lower()
        if target_email == admin_user.lower():
            raise HTTPException(status_code=400, detail="Cannot delete your own account.")
            
        if caller_role == "org_admin":
            caller_tid = (caller["tenant_id"] or "").strip()
            target_tid = (target["tenant_id"] or "").strip()
            if not caller_tid or target_tid != caller_tid:
                raise HTTPException(status_code=403, detail="Permission denied to delete users outside your organization.")
            if target["role"] == "super_admin":
                raise HTTPException(status_code=403, detail="Cannot delete Super Admin account.")

        cur.execute("DELETE FROM users WHERE id = ?;", (user_id,))
        cur.execute("DELETE FROM query_logs WHERE user_email = ?;", (target_email,))
        conn.commit()
        return {"success": True, "message": f"User '{target_email}' removed successfully."}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete user: {e}")
    finally:
        conn.close()


