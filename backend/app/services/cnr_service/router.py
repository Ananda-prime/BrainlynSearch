"""
Ready-to-mount FastAPI APIRouter for the eCourts CNR Lookup Service.

Usage inside Watch Dog AI (backend/app/main.py):
    from app.services.cnr_service import create_cnr_router
    from app.core.state import get_current_qc_advocate

    app.include_router(
        create_cnr_router(
            prefix="/api/qc",
            auth_dependency=get_current_qc_advocate,
        )
    )
"""

import re
from typing import Callable, Optional
from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .service import lookup_cnr_case, get_document_for_download


class CnrLookupPayload(BaseModel):
    cnr: str = Field(..., description="16-character Indian eCourts CNR number")
    refresh: bool = Field(default=False, description="Force live re-scrape from eCourts")
    include_text: bool = Field(default=False, description="Include extracted PDF text")


def create_cnr_router(
    prefix: str = "/api/qc",
    auth_dependency: Optional[Callable] = None,
    tags: Optional[list] = None,
) -> APIRouter:
    """
    Create a FastAPI APIRouter exposing:
      - GET  {prefix}/cnr-lookup/{cnr}
      - POST {prefix}/cnr-lookup
      - GET  {prefix}/cnr-documents/{doc_id}/download
    """
    deps = [Depends(auth_dependency)] if auth_dependency is not None else []
    router = APIRouter(
        prefix=prefix,
        tags=tags or ["eCourts CNR Lookup Service"],
        dependencies=deps,
    )
    download_base_path = f"{prefix.rstrip('/')}/cnr-documents"

    @router.get("/cnr-lookup/{cnr}")
    async def cnr_lookup_get(
        cnr: str,
        refresh: bool = Query(default=False, description="Force live re-scrape from eCourts"),
        include_text: bool = Query(default=False, description="Include extracted PDF text"),
    ):
        return await lookup_cnr_case(
            cnr=cnr,
            refresh=refresh,
            include_text=include_text,
            download_base_path=download_base_path,
        )

    @router.post("/cnr-lookup")
    async def cnr_lookup_post(payload: CnrLookupPayload):
        return await lookup_cnr_case(
            cnr=payload.cnr,
            refresh=payload.refresh,
            include_text=payload.include_text,
            download_base_path=download_base_path,
        )

    @router.get("/cnr-documents/{doc_id}/download")
    async def cnr_document_download(
        doc_id: str,
        inline: bool = Query(default=False, description="Set true to preview in browser"),
    ):
        file_path, filename, mime_type = get_document_for_download(doc_id)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", (filename or "document.pdf")).strip("._") or "document.pdf"
        disposition = "inline" if inline else "attachment"
        return FileResponse(
            path=file_path,
            media_type=mime_type,
            filename=safe_name,
            headers={
                "Content-Disposition": f'{disposition}; filename="{safe_name}"',
                "Cache-Control": "private, no-store, no-cache, must-revalidate",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router

