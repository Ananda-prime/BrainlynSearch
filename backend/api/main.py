"""Backward-compatibility entry point shim.

The backend has been modularized into `app/` (`uvicorn app.main:app`).
This shim ensures existing commands like `uvicorn api.main:app` or
`python api/main.py` continue to work without modification.
"""

import os
import sys

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.main import app  # noqa: E402, F401
from app.core.config import IS_PROD_ENV  # noqa: E402

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 8000))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=not IS_PROD_ENV)
