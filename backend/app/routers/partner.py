"""Partner REST API v1 and Developer Portal API key management."""

from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks

from app.core.api_keys import get_api_key_client, generate_api_key, list_api_keys, revoke_api_key
from app.core.state import get_sqlite_conn, get_current_user
from app.routers.search import search_records, get_case_report_endpoint
from app.schemas.models import SearchRequest, PartnerSearchRequest, CreateApiKeyRequest

router = APIRouter()

@router.post(
    "/api/v1/partner/search",
    tags=["Partner REST API v1"],
    summary="Search 7.9M+ Court & Live Verified Records",
    description="Unified legal search across all High Courts, District Courts, and Supreme Court with live verification. Authenticate with 'X-API-Key: bls_live_...' or 'Authorization: Bearer bls_live_...'."
)
def partner_search(
    req: PartnerSearchRequest,
    background_tasks: BackgroundTasks,
    client: dict = Depends(get_api_key_client)
):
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

@router.get(
    "/api/v1/partner/case/{cnr}",
    tags=["Partner REST API v1"],
    summary="Get Case Docket & Hearing History by CNR",
    description="Retrieve comprehensive 39-field case dossier, hearing history, advocates, judges, and orders for a CNR. Authenticate with 'X-API-Key: bls_live_...'."
)
def partner_case_report(
    cnr: str,
    refresh: bool = False,
    client: dict = Depends(get_api_key_client)
):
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

# ── Developer Key Management Endpoints (Dashboard / UI) ──
@router.post(
    "/api/v1/developer/keys",
    tags=["Developer Portal"],
    summary="Generate a New Partner API Key",
    description="Creates a new 'bls_live_...' secret API key. The secret key is only displayed once upon creation."
)
def create_developer_key(
    req: CreateApiKeyRequest,
    current_user: str = Depends(get_current_user)
):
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
    description="Lists active and revoked keys for the authenticated user/organization (never exposes raw secret hashes)."
)
def get_developer_keys(
    current_user: str = Depends(get_current_user)
):
    keys = list_api_keys(current_user)
    return {"success": True, "data": keys}

@router.delete(
    "/api/v1/developer/keys/{key_id}",
    tags=["Developer Portal"],
    summary="Revoke an API Key",
    description="Deactivates a partner API key so it can no longer be used."
)
def delete_developer_key(
    key_id: int,
    current_user: str = Depends(get_current_user)
):
    revoked = revoke_api_key(current_user, key_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="API Key not found or does not belong to your account")
    return {"success": True, "message": "API Key revoked successfully"}


