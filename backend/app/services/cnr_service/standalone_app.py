"""
Optional standalone FastAPI server entrypoint for cnr_service.
Run with:
    uvicorn cnr_service.standalone_app:app --host 127.0.0.1 --port 8001
"""

from typing import Optional
from fastapi import FastAPI, Header, Query, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware

from .config import SERVICE_API_KEY
from .router import create_cnr_router


def _verify_api_key(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None),
):
    if not SERVICE_API_KEY:
        return
    if (x_api_key or api_key) != SERVICE_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
        )


app = FastAPI(title="eCourts CNR Lookup Service", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(create_cnr_router(prefix="/api/v1", auth_dependency=_verify_api_key))


@app.get("/health")
async def health():
    return {"status": "ok", "service": "cnr_service"}

