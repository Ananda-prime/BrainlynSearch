# Integrating `cnr_service` into Watch Dog AI (`AI_Brainlynsearch_v3`)

This folder is **100% self-contained**. You can drop it directly into Watch Dog AI's backend so you only need to run **one server** (Watch Dog AI's existing FastAPI backend).

---

## Step 1: Copy Service Folder into Watch Dog AI

1. Copy the entire `cnr_service/` folder into:
   ```
   AI_Brainlynsearch_v3/backend/app/services/cnr_service/
   ```
2. Install the scraper dependencies in Watch Dog AI's Python environment (if not already installed):
   ```powershell
   pip install playwright ddddocr pypdf
   playwright install chromium
   ```

---

## Step 2: Mount the Router in Watch Dog AI Backend (1 file — 4 lines)

Open `AI_Brainlynsearch_v3/backend/app/main.py` and add these lines right next to where `qc_advocate.router` is included:

```python
from app.services.cnr_service import create_cnr_router
from app.core.state import get_current_qc_advocate

app.include_router(
    create_cnr_router(
        prefix="/api/qc",
        auth_dependency=get_current_qc_advocate,
    )
)
```

This automatically exposes (protected by Watch Dog AI's QC Advocate login):
- `GET /api/qc/cnr-lookup/{cnr}?refresh=false` — complete case data + document links
- `POST /api/qc/cnr-lookup` — POST variant
- `GET /api/qc/cnr-documents/{doc_id}/download?inline=false` — download or preview PDF

---

## Step 3: Add the CNR-Only Container in `frontend/index.html` (2 small edits)

1. Inside `<div id="panel-search" class="tab-panel active">`, right above `<!-- Two-Tier Institutional Search Card -->`, add:
   ```html
   <div id="qcCnrOnlyPanel" style="display: none;"></div>
   ```

2. At the bottom of `frontend/index.html`, right **before** `<script src="js/auth.js...">`, add:
   ```html
   <script src="js/qc-cnr-search.js?v=1"></script>
   ```

---

## Step 4: Activate CNR-Only Mode for QC Roles in `frontend/js/auth.js` (1 small edit)

Inside `applyProfileToUI(...)`, right after the `if (isQcInternal) { ... }` block, add:

```javascript
if (typeof window.applyQcCnrOnlyMode === 'function') {
    window.applyQcCnrOnlyMode(isQcInternal);
}
```

- `isQcInternal` is already `true` for **`qc_advocate_user`** and **`qc_advocate_admin`**.
- All other roles (`super_admin`, `org_admin`, `org_user`, `law_professional`, etc.) remain **100% unchanged**.

---

## Optional Environment Variables (in `.env`)

- `CNR_CACHE_TTL_HOURS=24` — how long to cache scraped CNR results in SQLite
- `CNR_MAX_CONCURRENT_SCRAPES=2` — max simultaneous Playwright browsers
- `CNR_SCRAPER_HEADLESS=true` — run headless Chromium
- `CNR_SERVICE_DATA_DIR=...` — custom folder for `cnr_cases.db` and saved PDFs (defaults to `cnr_service/data/`)

