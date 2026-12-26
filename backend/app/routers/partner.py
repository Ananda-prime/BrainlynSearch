"""Partner REST API v1 and Developer Portal API key management."""

import io
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks
from fastapi.responses import StreamingResponse

from app.core.api_keys import get_api_key_client, generate_api_key, list_api_keys, revoke_api_key
from app.core.state import (
    get_sqlite_conn,
    get_current_user,
    _PAID_ADMIN_EMAILS,
    _is_subscription_expired,
    _is_criminal_record_py,
)
from app.routers.search import search_records, get_case_report_endpoint
from app.schemas.models import (
    SearchRequest,
    PartnerSearchRequest,
    PartnerReportRequest,
    CreateApiKeyRequest,
)

router = APIRouter()


def _require_enterprise_api_access(email: str) -> None:
    """
    Strictly restricts API & Developer features to:
      1. super_admin (default allowed)
      2. purchased/subscribed org_admin (Enterprise Organization Admin only)
    Blocks org_user, law_professional (even if purchased), pay_per_search, and unpurchased org_admin.
    """
    em = (email or "").strip().lower()
    if not em:
        raise HTTPException(status_code=403, detail="API access requires an Enterprise org_admin or super_admin account.")
    if em in _PAID_ADMIN_EMAILS:
        return
    conn = get_sqlite_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role, subscription_status, subscription_expires_at FROM users WHERE LOWER(email) = LOWER(?);",
            (em,),
        )
        row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        raise HTTPException(
            status_code=403,
            detail="API & Developer access is restricted to purchased Enterprise Organization Admins (org_admin) and Super Admins.",
        )

    role = (row["role"] or "").strip().lower()
    sub = (row["subscription_status"] or "").strip().lower()
    if role == "super_admin":
        return
    if role == "org_admin" and sub in ("purchased", "subscribed") and not _is_subscription_expired(row["subscription_expires_at"]):
        return

    raise HTTPException(
        status_code=403,
        detail="API & Developer access is restricted to purchased Enterprise Organization Admins (org_admin) and Super Admins only.",
    )


def _build_quad_source_partner_report(
    req: PartnerReportRequest,
    background_tasks: BackgroundTasks,
    client: dict,
) -> dict:
    """Runs all 4 Watch Dog AI verification pipelines in parallel and computes Composite Risk Score."""
    clean_name = re.sub(r"\s+", " ", (req.name or "")).strip()
    clean_cnr = re.sub(r"\s+", "", (req.cnr or "")).strip().upper() or None
    if len(clean_name) < 2 and not clean_cnr:
        raise HTTPException(status_code=400, detail="Must provide a 'name' (2+ characters) or 'cnr' (5+ characters).")

    max_recs = max(1, min(int(req.max_records or 50), 100))
    owner_email = client.get("user_email", "partner_api")

    search_req = SearchRequest(
        name=clean_name,
        cnr=clean_cnr,
        state=req.state,
        district=req.district,
        registration_date=req.registration_date,
        court_type=req.court_type or "all",
        page=1,
        size=max_recs,
        threshold=req.threshold,
    )

    def _run_courts():
        try:
            res = search_records(
                req=search_req,
                background_tasks=background_tasks,
                current_user=owner_email,
                log_query_type="partner_api_report",
            )
            if isinstance(res, dict):
                return res
        except Exception as e:
            print(f"[PartnerReport] Courts warning: {e}")
        return {"success": True, "total": 0, "data": []}

    def _run_aml():
        if len(clean_name) < 2:
            return {"success": True, "total_matches": 0, "category_counts": {}, "matches": []}
        try:
            from app.services.opensanctions_service import screen_subject
            return screen_subject(name=clean_name, identifier=req.pan or None, country="in", min_score=0.72, size=20)
        except Exception as e:
            print(f"[PartnerReport] AML warning: {e}")
            return {"success": True, "total_matches": 0, "category_counts": {}, "matches": []}

    def _run_mca():
        if len(clean_name) < 2 and not req.cin and not req.din:
            return {"success": True, "total_matches": 0, "category_counts": {}, "matches": []}
        try:
            from app.services.mca_service import screen_mca
            return screen_mca(name=clean_name or None, din=req.din or None, cin=req.cin or None, min_score=0.78, size=20)
        except Exception as e:
            print(f"[PartnerReport] MCA warning: {e}")
            return {"success": True, "total_matches": 0, "category_counts": {}, "matches": []}

    def _run_dt():
        if len(clean_name) < 2 and not req.pan and not req.cin and not req.din:
            return {"success": True, "total": 0, "defaulter_count": 0, "tribunal_count": 0, "defaulters": [], "tribunals": []}
        try:
            from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals
            return screen_defaulters_and_tribunals(
                name=clean_name,
                pan=req.pan or None,
                din=req.din or None,
                cin=req.cin or None,
                threshold=0.72,
                limit=25,
            )
        except Exception as e:
            print(f"[PartnerReport] Defaulters/Tribunals warning: {e}")
            return {"success": True, "total": 0, "defaulter_count": 0, "tribunal_count": 0, "defaulters": [], "tribunals": []}

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_courts = pool.submit(_run_courts)
        f_aml = pool.submit(_run_aml)
        f_mca = pool.submit(_run_mca)
        f_dt = pool.submit(_run_dt)
        courts_res = f_courts.result()
        aml_res = f_aml.result()
        mca_res = f_mca.result()
        dt_res = f_dt.result()

    court_records = courts_res.get("data") or []
    criminal_count = sum(1 for r in court_records if _is_criminal_record_py(r))
    civil_count = len(court_records) - criminal_count
    pending_count = sum(
        1 for r in court_records
        if any(tok in str(r.get("case_status") or r.get("status") or "").lower() for tok in ("pending", "active", "hearing", "trial"))
    )

    aml_count = int(aml_res.get("total_matches", 0) or 0)
    os_cats = aml_res.get("category_counts") or {}
    has_sanction_or_crime = (os_cats.get("sanctions", 0) > 0) or (os_cats.get("crime", 0) > 0) or (os_cats.get("debarment", 0) > 0)
    has_pep = os_cats.get("peps", 0) > 0

    mca_count = int(mca_res.get("total_matches", 0) or 0)
    defaulter_count = int(dt_res.get("defaulter_count", 0) or 0)
    tribunal_count = int(dt_res.get("tribunal_count", 0) or 0)

    # Composite Risk Score (0-100) matching /report dashboard formula
    score = 0
    if criminal_count > 0 or has_sanction_or_crime or defaulter_count > 0:
        score = min(
            98,
            58
            + criminal_count * 7
            + (18 if has_sanction_or_crime else 0)
            + (min(20, 12 + defaulter_count * 2) if defaulter_count > 0 else 0)
            + min(12, mca_count * 3)
            + (5 if has_pep else 0),
        )
    elif mca_count > 0 or has_pep or civil_count > 0 or tribunal_count > 0:
        score = min(
            60,
            18
            + pending_count * 6
            + min(15, mca_count * 4)
            + min(12, tribunal_count * 4)
            + (10 if has_pep else 0),
        )

    risk_band = "HIGH" if score >= 61 else ("MODERATE" if score >= 26 else "LOW")
    now = datetime.now(timezone.utc)
    report_id = f"RPT-{now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

    return {
        "success": True,
        "report_id": report_id,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subject": {
            "name": clean_name,
            "cnr": clean_cnr,
            "state": req.state,
            "district": req.district,
            "pan": req.pan,
            "cin": req.cin,
            "din": req.din,
        },
        "risk_assessment": {
            "composite_score": score,
            "risk_level": risk_band,
            "summary": {
                "indian_courts_total": int(courts_res.get("total", len(court_records)) or 0),
                "indian_courts_returned": len(court_records),
                "criminal_cases": criminal_count,
                "civil_cases": civil_count,
                "pending_cases": pending_count,
                "aml_pep_matches": aml_count,
                "mca_matches": mca_count,
                "rbi_defaulter_matches": defaulter_count,
                "tribunal_matches": tribunal_count,
            },
        },
        "courts": {
            "total": int(courts_res.get("total", len(court_records)) or 0),
            "records": court_records,
        },
        "aml_pep": {
            "total_matches": aml_count,
            "category_counts": os_cats,
            "matches": aml_res.get("matches") or [],
        },
        "mca": {
            "total_matches": mca_count,
            "category_counts": mca_res.get("category_counts") or {},
            "matches": mca_res.get("matches") or [],
        },
        "defaulters_tribunals": {
            "defaulter_count": defaulter_count,
            "tribunal_count": tribunal_count,
            "defaulters": dt_res.get("defaulters") or [],
            "tribunals": dt_res.get("tribunals") or [],
        },
        "partner": {
            "organization": client.get("organization_name"),
            "key_name": client.get("key_name"),
            "monthly_quota": client.get("monthly_quota"),
            "used_count": client.get("used_count"),
        },
    }


@router.post(
    "/api/v1/partner/search",
    tags=["Partner REST API v1"],
    summary="Search 86M+ Court & Live Verified Records",
    description="Unified legal search across all High Courts, District Courts, and Supreme Court with live verification. Enterprise org_admin / super_admin keys only."
)
def partner_search(
    req: PartnerSearchRequest,
    background_tasks: BackgroundTasks,
    client: dict = Depends(get_api_key_client)
):
    _require_enterprise_api_access(client.get("user_email", ""))
    if (not req.name or len(req.name.strip()) < 2) and (not req.cnr or len(req.cnr.strip()) < 5):
        raise HTTPException(
            status_code=400,
            detail="Must provide at least a 'name' (2+ characters) or a 'cnr' (5+ characters)."
        )

    search_req = SearchRequest(
        name=req.name or "",
        cnr=req.cnr,
        state=req.state,
        district=req.district,
        registration_date=req.registration_date,
        court_type=req.court_type,
        page=req.page,
        size=req.page_size,
        petitioner=req.petitioner,
        respondent=req.respondent,
        threshold=req.threshold
    )

    res = search_records(
        req=search_req,
        background_tasks=background_tasks,
        current_user=client.get("user_email", "partner_api"),
        log_query_type="partner_api_search"
    )

    if isinstance(res, dict):
        res["partner"] = {
            "organization": client.get("organization_name"),
            "key_name": client.get("key_name"),
            "monthly_quota": client.get("monthly_quota"),
            "used_count": client.get("used_count")
        }
    return res


@router.post(
    "/api/v1/partner/report/pdf",
    tags=["Partner REST API v1"],
    summary="Download Certified Quad-Source Verification Report (PDF)",
    description="Generates and streams a certified Watch Dog AI Executive Verification Report PDF across all 4 sources. Optional 'pdf_password' enables AES-256 encryption. Enterprise org_admin / super_admin keys only.",
)
def partner_quad_report_pdf(
    req: PartnerReportRequest,
    background_tasks: BackgroundTasks,
    client: dict = Depends(get_api_key_client),
):
    _require_enterprise_api_access(client.get("user_email", ""))
    report = _build_quad_source_partner_report(req, background_tasks, client)

    import html as _html
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable, Image as RLImage
    from app.routers.branding import get_effective_branding_for_email

    def _rl_esc(val) -> str:
        return _html.escape(str(val or ""), quote=False)

    branding_cfg = get_effective_branding_for_email(client.get("user_email", ""), include_data_urls=False)
    b_data = branding_cfg.get("branding") or {}
    is_whitelabel = bool(branding_cfg.get("is_enterprise_whitelabel"))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("WDPartnerTitle", parent=styles["Heading1"], fontSize=16, textColor=colors.HexColor("#1e3a8a"), spaceAfter=4)
    sub_style = ParagraphStyle("WDPartnerSub", parent=styles["Normal"], fontSize=8.5, textColor=colors.HexColor("#475569"), spaceAfter=10)
    h2_style = ParagraphStyle("WDPartnerH2", parent=styles["Heading2"], fontSize=11, textColor=colors.HexColor("#0f172a"), spaceBefore=12, spaceAfter=6)
    cell_style = ParagraphStyle("WDPartnerCell", parent=styles["Normal"], fontSize=7.8, leading=10)

    ra = report["risk_assessment"]
    summ = ra["summary"]
    subj = report["subject"]

    story = []
    if is_whitelabel:
        header_brand = _rl_esc(b_data.get("brand_name") or report["partner"].get("organization") or "Enterprise Verification")
        header_sub = _rl_esc(b_data.get("brand_subtitle") or "Person & Global Verification Report")
        logo_path = b_data.get("logo_path")
        if logo_path and os.path.isfile(logo_path):
            try:
                rl_logo = RLImage(logo_path, width=110, height=36, kind="proportional")
                hdr_tbl = Table(
                    [[rl_logo, Paragraph(f"<b>{header_brand}</b><br/><font size='8.5' color='#475569'>{header_sub}</font>", title_style)]],
                    colWidths=[125, 395],
                )
                hdr_tbl.setStyle(TableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ]))
                story.append(hdr_tbl)
            except Exception:
                story.append(Paragraph(f"{header_brand} — {header_sub}", title_style))
        else:
            story.append(Paragraph(f"{header_brand} — {header_sub}", title_style))
    else:
        story.append(Paragraph("WATCH DOG AI — Person &amp; Global Check", title_style))

    story.extend([
        Paragraph(
            f"Report ID: <b>{_rl_esc(report['report_id'])}</b> &nbsp;|&nbsp; Generated: {_rl_esc(report['generated_at'].replace('T', ' '))} &nbsp;|&nbsp; Partner Org: <b>{_rl_esc(report['partner'].get('organization') or 'Enterprise')}</b>",
            sub_style,
        ),
        HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cbd5e1")),
        Spacer(1, 10),
    ])

    summary_data = [
        ["Searched Subject", str(subj.get("name") or subj.get("cnr") or "N/A"), "Composite Risk Score", f"{ra['composite_score']}/100 ({ra['risk_level']})"],
        ["Indian Courts", f"{summ['indian_courts_total']} Total ({summ['criminal_cases']} Criminal, {summ['pending_cases']} Pending)", "Global AML / PEP", f"{summ['aml_pep_matches']} Match(es)"],
        ["MCA Corporate / DIN", f"{summ['mca_matches']} Match(es)", "RBI Defaulters / Tribunals", f"{summ['rbi_defaulter_matches']} Defaulter(s), {summ['tribunal_matches']} Tribunal(s)"],
    ]
    summary_tbl = Table(summary_data, colWidths=[105, 165, 115, 135])
    summary_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eff6ff")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#eff6ff")),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.2),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(summary_tbl)

    # Indian Court Records Section
    story.append(Paragraph("1. Indian Court Litigation Records", h2_style))
    court_records = report["courts"]["records"]
    if not court_records:
        story.append(Paragraph("No adverse Indian court records matched.", styles["Normal"]))
    else:
        rows = [["#", "Party / Subject", "CNR / Case No", "Type", "Court / Location", "Status"]]
        for idx, rec in enumerate(court_records[:50], start=1):
            party = str(rec.get("party_name") or rec.get("name") or rec.get("petitioner") or "N/A")[:80]
            cnr = str(rec.get("cnr") or rec.get("case_number") or "N/A")[:30]
            ctype = str(rec.get("case_type") or ("CRIMINAL" if _is_criminal_record_py(rec) else "CIVIL"))[:20]
            court = " / ".join(x for x in [str(rec.get("court_name") or ""), str(rec.get("district_name") or ""), str(rec.get("state_name") or "")] if x) or "Indian Court"
            status_str = f"{rec.get('registration_date') or 'N/A'} | {rec.get('case_status') or rec.get('status') or 'Recorded'}"
            rows.append([str(idx), Paragraph(_rl_esc(party), cell_style), Paragraph(_rl_esc(cnr), cell_style), Paragraph(_rl_esc(ctype), cell_style), Paragraph(_rl_esc(court[:90]), cell_style), Paragraph(_rl_esc(status_str[:60]), cell_style)])
        rec_tbl = Table(rows, colWidths=[22, 130, 95, 58, 125, 90], repeatRows=1)
        rec_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(rec_tbl)

    # AML/PEP Section
    story.append(Paragraph("2. Global Sanctions, AML &amp; PEP Watchlists", h2_style))
    aml_matches = report["aml_pep"]["matches"]
    if not aml_matches:
        story.append(Paragraph("No adverse Global Sanctions, AML, or PEP matches found.", styles["Normal"]))
    else:
        for m in aml_matches[:15]:
            story.append(Paragraph(f"• <b>{_rl_esc(m.get('name') or 'Entity')}</b> — {_rl_esc(m.get('category') or m.get('dataset') or 'Watchlist')} (Score: {_rl_esc(m.get('score') or 'Matched')})", cell_style))

    # MCA & Defaulters Section
    story.append(Paragraph("3. MCA Corporate &amp; RBI Defaulters / Tribunals", h2_style))
    mca_matches = report["mca"]["matches"]
    dt_defs = report["defaulters_tribunals"]["defaulters"]
    dt_tribs = report["defaulters_tribunals"]["tribunals"]
    if not mca_matches and not dt_defs and not dt_tribs:
        story.append(Paragraph("No adverse MCA Corporate, RBI Defaulter, or Tribunal matches found.", styles["Normal"]))
    else:
        for m in mca_matches[:15]:
            story.append(Paragraph(f"• <b>[MCA]</b> {_rl_esc(m.get('name') or m.get('company_name') or 'Record')} — {_rl_esc(m.get('category') or 'MCA Registry')}", cell_style))
        for d in dt_defs[:15]:
            story.append(Paragraph(f"• <b>[RBI Defaulter]</b> {_rl_esc(d.get('borrower_name') or d.get('name') or 'Record')} — {_rl_esc(d.get('bank_name') or '')}", cell_style))
        for t in dt_tribs[:15]:
            story.append(Paragraph(f"• <b>[Tribunal]</b> {_rl_esc(t.get('party_name') or t.get('case_title') or 'Record')} — {_rl_esc(t.get('tribunal_name') or 'Tribunal')}", cell_style))

    # Digital Signature & Self-Attestation Block (if configured for this Enterprise org)
    if branding_cfg.get("enabled") and b_data.get("enable_signature") and (b_data.get("signature_path") or b_data.get("signatory_name")):
        story.append(Spacer(1, 14))
        story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#cbd5e1")))
        story.append(Spacer(1, 8))
        sig_elements = [
            Paragraph("<b>DIGITALLY SIGNED &amp; ATTESTED</b>", ParagraphStyle("WDSigHdr", parent=styles["Normal"], fontSize=8.5, textColor=colors.HexColor("#1e3a8a"), spaceAfter=4)),
            Paragraph(_rl_esc(b_data.get("attestation_text") or ""), cell_style),
            Spacer(1, 6),
        ]
        sig_path = b_data.get("signature_path")
        if sig_path and os.path.isfile(sig_path):
            try:
                sig_elements.append(RLImage(sig_path, width=130, height=48, kind="proportional"))
                sig_elements.append(Spacer(1, 4))
            except Exception:
                pass
        sig_name = _rl_esc(b_data.get("signatory_name") or "Authorized Signatory")
        sig_title = _rl_esc(b_data.get("signatory_title") or "")
        sig_elements.append(Paragraph(f"<b>{sig_name}</b>" + (f" &nbsp;|&nbsp; {sig_title}" if sig_title else ""), cell_style))
        story.extend(sig_elements)

    story.append(Spacer(1, 14))
    if is_whitelabel:
        footer_parts = [_rl_esc(b_data.get("footer_text") or f"{b_data.get('brand_name') or report['partner'].get('organization') or 'Enterprise'} — Confidential Verification Report.")]
        if b_data.get("show_powered_by"):
            footer_parts.append("Verification Engine powered by Watch Dog AI.")
        story.append(Paragraph(" ".join(footer_parts), sub_style))
    else:
        story.append(Paragraph("Generated via Watch Dog AI Enterprise Partner API (watchdogai.in). Strictly confidential.", sub_style))
    doc.build(story)
    raw_pdf = buf.getvalue()

    pdf_protected = "false"
    if req.pdf_password and req.pdf_password.strip():
        from app.core.security import encrypt_pdf_bytes_aes256
        raw_pdf = encrypt_pdf_bytes_aes256(raw_pdf, req.pdf_password.strip())
        pdf_protected = "true"

    safe_rid = re.sub(r"[^A-Za-z0-9_-]", "", report["report_id"]) or "WatchDogAI_Partner_Report"
    return StreamingResponse(
        io.BytesIO(raw_pdf),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_rid}.pdf"',
            "X-Report-ID": report["report_id"],
            "X-Risk-Score": str(ra["composite_score"]),
            "X-Risk-Level": ra["risk_level"],
            "X-PDF-Protected": pdf_protected,
        },
    )


@router.get(
    "/api/v1/partner/case/{cnr}",
    tags=["Partner REST API v1"],
    summary="Get Case Docket & Hearing History by CNR",
    description="Retrieve comprehensive 39-field case dossier, hearing history, advocates, judges, and orders for a CNR. Enterprise org_admin / super_admin keys only."
)
def partner_case_report(
    cnr: str,
    refresh: bool = False,
    client: dict = Depends(get_api_key_client)
):
    _require_enterprise_api_access(client.get("user_email", ""))
    clean_cnr = (cnr or "").strip().upper()
    if not clean_cnr or len(clean_cnr) < 5:
        raise HTTPException(status_code=400, detail="Invalid CNR format")

    res = get_case_report_endpoint(
        cnr=clean_cnr,
        refresh=refresh,
        current_user=client.get("user_email", "partner_api")
    )
    if isinstance(res, dict):
        res["partner"] = {
            "organization": client.get("organization_name"),
            "key_name": client.get("key_name")
        }
    return res

# ── Developer Key Management Endpoints (Dashboard / UI — Super Admin & Purchased Org Admin ONLY) ──
@router.post(
    "/api/v1/developer/keys",
    tags=["Developer Portal"],
    summary="Generate a New Partner API Key",
    description="Creates a new 'bls_live_...' secret API key. Restricted to purchased Enterprise org_admin and super_admin accounts."
)
def create_developer_key(
    req: CreateApiKeyRequest,
    current_user: str = Depends(get_current_user)
):
    _require_enterprise_api_access(current_user)
    if not req.key_name or len(req.key_name.strip()) < 2:
        raise HTTPException(status_code=400, detail="key_name is required (2+ chars)")

    org_name = req.organization_name
    if not org_name:
        try:
            conn = get_sqlite_conn()
            cur = conn.cursor()
            cur.execute("SELECT organization_name FROM users WHERE LOWER(email) = LOWER(?);", (current_user,))
            row = cur.fetchone()
            if row and row["organization_name"]:
                org_name = row["organization_name"]
            conn.close()
        except Exception:
            pass

    key_res = generate_api_key(
        user_email=current_user,
        key_name=req.key_name.strip(),
        organization_name=org_name or "Default Organization",
        rate_limit_per_min=req.rate_limit_per_min or 60
    )
    return {"success": True, "data": key_res}

@router.get(
    "/api/v1/developer/keys",
    tags=["Developer Portal"],
    summary="List Partner API Keys",
    description="Lists active and revoked keys for the authenticated Enterprise org_admin / super_admin."
)
def get_developer_keys(
    current_user: str = Depends(get_current_user)
):
    _require_enterprise_api_access(current_user)
    keys = list_api_keys(current_user)
    return {"success": True, "data": keys}

@router.delete(
    "/api/v1/developer/keys/{key_id}",
    tags=["Developer Portal"],
    summary="Revoke an API Key",
    description="Deactivates a partner API key. Restricted to purchased Enterprise org_admin and super_admin accounts."
)
def delete_developer_key(
    key_id: int,
    current_user: str = Depends(get_current_user)
):
    _require_enterprise_api_access(current_user)
    revoked = revoke_api_key(current_user, key_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="API Key not found or does not belong to your account")
    return {"success": True, "message": "API Key revoked successfully"}


