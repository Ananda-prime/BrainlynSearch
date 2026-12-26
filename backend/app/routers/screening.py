"""AML/PEP/Sanctions, MCA Corporate, and Defaulter/Tribunal screening routes."""

from fastapi import APIRouter, HTTPException, Depends

from app.core.state import get_current_user_or_pps, _require_paid_user
from app.schemas.models import AMLScreenRequest, MCAScreenRequest, DefaulterTribunalScreenRequest

router = APIRouter()

@router.post("/api/aml/screen")
def aml_screen_subject(
    req: AMLScreenRequest,
    current_user: str = Depends(get_current_user_or_pps)
):
    """
    Screen a subject against locally synced OpenSanctions datasets
    (Elasticsearch primary with PostgreSQL fallback).
    """
    _require_paid_user(current_user)
    try:
        from app.services.opensanctions_service import screen_subject

        return screen_subject(
            name=req.name,
            dob=req.dob,
            country=req.country,
            identifier=req.identifier,
            min_score=req.min_score if req.min_score is not None else 0.72,
            size=req.size if req.size is not None else 25,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AML screening failed: {e}")


@router.post("/api/mca/screen")
def mca_screen_subject(
    req: MCAScreenRequest,
    current_user: str = Depends(get_current_user_or_pps)
):
    """
    Screen a subject or company against locally synced MCA Disqualified Directors,
    Defaulter Companies, Strike-Off, Dormant, Vanishing & MLM records (2.01M rows).
    """
    _require_paid_user(current_user)
    try:
        from app.services.mca_service import screen_mca

        return screen_mca(
            name=req.name,
            din=req.din,
            cin=req.cin,
            min_score=req.min_score if req.min_score is not None else 0.78,
            size=req.size if req.size is not None else 25,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"MCA screening failed: {e}")


@router.post("/api/defaulters-tribunals/screen")
def defaulter_tribunal_screen_subject(
    req: DefaulterTribunalScreenRequest,
    current_user: str = Depends(get_current_user_or_pps),
):
    """
    Screen a person or company against RBI/CIBIL ₹25L+ Suit-Filed Defaulters,
    2014-2025 All-Banks Wilful Defaulters, and Tribunal Cases (NGT).
    """
    _require_paid_user(current_user)
    try:
        from app.services.defaulter_tribunal_service import screen_defaulters_and_tribunals

        return screen_defaulters_and_tribunals(
            name=req.name,
            pan=req.pan,
            din=req.din,
            cin=req.cin,
            threshold=req.threshold if req.threshold is not None else 0.72,
            limit=req.limit if req.limit is not None else 30,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Defaulter & Tribunal screening failed: {e}")


