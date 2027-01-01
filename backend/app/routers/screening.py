"""AML/PEP/Sanctions, MCA Corporate, and Defaulter/Tribunal screening routes."""

from fastapi import APIRouter, HTTPException, Depends, Request

from app.core.logging_config import get_logger
from app.core.state import get_current_user_or_pps, _require_paid_user, _check_auth_rate_limit
from app.schemas.models import AMLScreenRequest, MCAScreenRequest, DefaulterTribunalScreenRequest

logger = get_logger("watchdog.screening")
router = APIRouter()

@router.post("/api/aml/screen")
def aml_screen_subject(
    req: AMLScreenRequest,
    request: Request,
    current_user: str = Depends(get_current_user_or_pps)
):
    """
    Screen a subject against locally synced OpenSanctions datasets
    (Elasticsearch primary with PostgreSQL fallback).
    """
    _check_auth_rate_limit(request, "screening_api", max_hits=30, window_sec=60.0)
    _require_paid_user(current_user)
    try:
        from app.services.opensanctions_service import screen_subject

        return screen_subject(
            name=req.name,
            dob=req.dob,
            country=req.country,
            identifier=req.identifier,
            min_score=req.min_score if req.min_score is not None else 0.72,
            size=min(100, max(1, req.size if req.size is not None else 25)),
        )
    except Exception as e:
        logger.exception(f"AML screening failed: {e}")
        raise HTTPException(status_code=500, detail="AML screening failed. Please try again later.")


@router.post("/api/mca/screen")
def mca_screen_subject(
    req: MCAScreenRequest,
    request: Request,
    current_user: str = Depends(get_current_user_or_pps)
):
    """
    Screen a subject or company against locally synced MCA Disqualified Directors,
    Defaulter Companies, Strike-Off, Dormant, Vanishing & MLM records (2.01M rows).
    """
    _check_auth_rate_limit(request, "screening_api", max_hits=30, window_sec=60.0)
    _require_paid_user(current_user)
    try:
        from app.services.mca_service import screen_mca

        return screen_mca(
            name=req.name,
            din=req.din,
            cin=req.cin,
            min_score=req.min_score if req.min_score is not None else 0.78,
            size=min(100, max(1, req.size if req.size is not None else 25)),
        )
    except Exception as e:
        logger.exception(f"MCA screening failed: {e}")
        raise HTTPException(status_code=500, detail="MCA screening failed. Please try again later.")


@router.post("/api/defaulters-tribunals/screen")
def defaulter_tribunal_screen_subject(
    req: DefaulterTribunalScreenRequest,
    request: Request,
    current_user: str = Depends(get_current_user_or_pps),
):
    """
    Screen a person or company against RBI/CIBIL ₹25L+ Suit-Filed Defaulters,
    2014-2025 All-Banks Wilful Defaulters, and Tribunal Cases (NGT).
    """
    _check_auth_rate_limit(request, "screening_api", max_hits=30, window_sec=60.0)
    _require_paid_user(current_user)
    try:
        from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals

        return screen_defaulters_and_tribunals(
            name=req.name,
            pan=req.pan,
            din=req.din,
            cin=req.cin,
            threshold=req.threshold if req.threshold is not None else 0.72,
            limit=min(100, max(1, req.limit if req.limit is not None else 30)),
        )
    except Exception as e:
        logger.exception(f"Defaulter & Tribunal screening failed: {e}")
        raise HTTPException(status_code=500, detail="Defaulter & Tribunal screening failed. Please try again later.")


