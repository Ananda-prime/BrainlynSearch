"""Smoke tests verifying the refactored FastAPI backend boots and serves all core routes."""

import asyncio
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import httpx
from app.main import app


async def _run_smoke_tests():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. OpenAPI & route inventory
        r = await client.get("/openapi.json")
        assert r.status_code == 200, f"/openapi.json failed: {r.status_code}"
        paths = r.json().get("paths", {})
        assert len(paths) >= 75, f"Expected >=75 OpenAPI paths, got {len(paths)}"
        assert "/dashboard_bg.png" not in paths

        # 2. Public JSON endpoints
        for path in ["/api/pricing", "/api/public/client-config", "/api/locations/states"]:
            res = await client.get(path)
            assert res.status_code == 200, f"GET {path} returned {res.status_code}: {res.text[:200]}"

        # 3. Public HTML & asset endpoints
        for path in ["/", "/login", "/terms", "/privacy", "/about-us", "/legal_bg.png", "/favicon.ico"]:
            res = await client.get(path, follow_redirects=False)
            assert res.status_code == 200, f"GET {path} returned {res.status_code}"

        # 4. Protected endpoints enforce authentication (401)
        for path in ["/api/me", "/api/auth/me", "/api/stats/audit_logs", "/api/admin/users", "/cache-stats"]:
            res = await client.get(path)
            assert res.status_code == 401, f"GET {path} expected 401, got {res.status_code}"

    # 5. Backward-compatibility shim exports the exact same FastAPI app
    from api.main import app as compat_app
    assert compat_app is app

    print(f"ALL SMOKE TESTS PASSED! ({len(paths)} OpenAPI paths verified)")


if __name__ == "__main__":
    asyncio.run(_run_smoke_tests())
