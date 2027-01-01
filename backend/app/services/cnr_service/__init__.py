"""
Self-contained eCourts CNR Lookup & Document Download Service.

Drop this folder anywhere inside a FastAPI project (e.g., backend/app/services/cnr_service/)
or run it standalone via `uvicorn cnr_service.standalone_app:app --port 8001`.
"""

from .service import lookup_cnr_case, get_document_for_download
from .router import create_cnr_router

__all__ = [
    "lookup_cnr_case",
    "get_document_for_download",
    "create_cnr_router",
]

