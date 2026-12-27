"""Frontend HTML page routes, legal/content docs, and static assets."""

import os
import re
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from app.core.config import FRONTEND_DIR, CONTENT_DOCS_DIR, LEGAL_BG_PATH
from app.core.security import decode_access_token
from app.core.state import _is_paid_user, get_current_user

router = APIRouter()

LANDING_PATH = os.path.join(FRONTEND_DIR, "watchdogAI_webapp.html")
INDEX_PATH = os.path.join(FRONTEND_DIR, "index.html")
DASHBOARD_PATH = os.path.join(FRONTEND_DIR, "dashboard.html")
USER_DASHBOARD_PATH = os.path.join(FRONTEND_DIR, "user_dashboard.html")
LOGIN_PATH = os.path.join(FRONTEND_DIR, "login.html")

INTERCEPTOR_SCRIPT = """
<script>
// Intercept fetch requests to include HttpOnly session cookies (and legacy Authorization header if present)
const originalFetch = window.fetch;
window.fetch = async function(...args) {
    let [resource, config] = args;
    if (!config) config = {};
    if (!config.headers) config.headers = {};
    if (!config.credentials) config.credentials = "same-origin";
    
    const token = localStorage.getItem("access_token") || sessionStorage.getItem("access_token") || localStorage.getItem("token") || sessionStorage.getItem("token");
    if (token) {
        if (config.headers instanceof Headers) {
            config.headers.set("Authorization", `Bearer ${token}`);
        } else if (Array.isArray(config.headers)) {
            config.headers.push(["Authorization", `Bearer ${token}`]);
        } else {
            config.headers["Authorization"] = `Bearer ${token}`;
        }
    }
    
    const response = await originalFetch(resource, config);
    if (response.status === 401) {
        localStorage.removeItem("access_token");
        sessionStorage.removeItem("access_token");
        localStorage.removeItem("token");
        sessionStorage.removeItem("token");
        document.cookie = "access_token=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT; SameSite=Lax";
        window.location.replace("/?session=expired");
    }
    return response;
};
</script>
"""

_BFCACHE_AUTH_SCRIPT = """
    <script>
    // Verify active HttpOnly cookie session on back/forward cache (bfcache) restores
    window.addEventListener("pageshow", function(event) {
        if (event.persisted) {
            fetch("/api/me", { credentials: "same-origin" }).then(function(res) {
                if (res.status === 401) {
                    window.location.replace("/login");
                }
            }).catch(function() {});
        }
    });
    </script>
"""


def _has_valid_session_cookie(request: Request) -> bool:
    raw_token = request.cookies.get("access_token")
    if not raw_token:
        auth_hdr = request.headers.get("Authorization") or request.headers.get("authorization")
        if auth_hdr and auth_hdr.lower().startswith("bearer "):
            raw_token = auth_hdr.split(" ", 1)[1].strip()
    if not raw_token:
        return False
    payload = decode_access_token(raw_token)
    return bool(payload and payload.get("sub"))


_PROTECTED_HTML_CACHE: dict[str, tuple[float, str]] = {}


def _get_protected_html_cached(file_path: str) -> str:
    """In-memory HTML template cache keyed by file mtime to eliminate repeat disk reads."""
    mtime = os.path.getmtime(file_path)
    cached = _PROTECTED_HTML_CACHE.get(file_path)
    if cached and cached[0] == mtime:
        return cached[1]
    with open(file_path, "r", encoding="utf-8") as f:
        html_content = f.read()
    html_content = html_content.replace("<head>", f'<head><meta name="robots" content="noindex, nofollow">{_BFCACHE_AUTH_SCRIPT}', 1)
    html_content = html_content.replace("</body>", f"{INTERCEPTOR_SCRIPT}</body>", 1)
    _PROTECTED_HTML_CACHE[file_path] = (mtime, html_content)
    return html_content


def _serve_protected_page(request: Request, file_path: str, not_found_msg: str):
    if not _has_valid_session_cookie(request):
        qs = request.url.query
        dest = f"/login?{qs}" if qs else "/login"
        return RedirectResponse(url=dest, status_code=302)

    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail=not_found_msg)

    html_content = _get_protected_html_cached(file_path)

    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    return HTMLResponse(content=html_content, status_code=200, headers=headers)

@router.get("/")
def read_landing_page():
    """Serve the public Watch Dog AI landing webpage at root (/)."""
    if not os.path.exists(LANDING_PATH):
        raise HTTPException(status_code=404, detail="watchdogAI_webapp.html not found")
    return FileResponse(
        LANDING_PATH,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )

def _clean_redirect(request: Request, target_path: str) -> RedirectResponse:
    """Redirect legacy *.html URLs to clean canonical routes while preserving query params."""
    qs = request.url.query
    dest = f"{target_path}?{qs}" if qs else target_path
    return RedirectResponse(url=dest, status_code=301)

@router.get("/index.html", include_in_schema=False)
def redirect_index_html(request: Request):
    return _clean_redirect(request, "/app")

@router.get("/app")
def read_index_page(request: Request):
    return _serve_protected_page(request, INDEX_PATH, "index.html not found")

@router.get("/dashboard.html", include_in_schema=False)
def redirect_dashboard_html(request: Request):
    return _clean_redirect(request, "/report")

@router.get("/report")
def read_dashboard(request: Request):
    return _serve_protected_page(request, DASHBOARD_PATH, "dashboard.html not found")

@router.get("/user_dashboard.html", include_in_schema=False)
def redirect_user_dashboard_html(request: Request):
    return _clean_redirect(request, "/dashboard")

@router.get("/dashboard")
def read_user_dashboard(request: Request):
    return _serve_protected_page(request, USER_DASHBOARD_PATH, "user_dashboard.html not found")

@router.get("/login")
def read_login_page():
    if not os.path.exists(LOGIN_PATH):
        raise HTTPException(status_code=404, detail="login.html not found")
    return FileResponse(
        LOGIN_PATH,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )

@router.get("/login.html", include_in_schema=False)
def redirect_login_html(request: Request):
    return _clean_redirect(request, "/login")

TERMS_PATH = os.path.join(FRONTEND_DIR, "terms.html")
PRIVACY_PATH = os.path.join(FRONTEND_DIR, "privacy.html")

@router.get("/terms.html", include_in_schema=False)
def redirect_terms_html(request: Request):
    return _clean_redirect(request, "/terms")

@router.get("/terms")
def read_terms_page():
    return _render_legal_html_in_landing_theme(
        TERMS_PATH,
        title="Terms of Service",
        category="Legal",
        subtitle="Watch Dog AI Terms of Use, Conditions of Sale, and Platform Usage Agreement.",
        updated="September 22, 2026",
    )

@router.get("/privacy.html", include_in_schema=False)
def redirect_privacy_html(request: Request):
    return _clean_redirect(request, "/privacy")

@router.get("/privacy")
def read_privacy_page():
    return _render_legal_html_in_landing_theme(
        PRIVACY_PATH,
        title="Privacy Policy & Disclaimer",
        category="Legal",
        subtitle="How Watch Dog AI collects, protects, encrypts, and governs your personal and verification data.",
        updated="September 22, 2026",
    )


def _render_legal_html_in_landing_theme(html_path: str, title: str, category: str, subtitle: str, updated: str) -> HTMLResponse:
    """Wraps existing Watch Dog AI Privacy / Terms HTML content in the unified Landing Page theme + full footer."""
    if not os.path.exists(html_path):
        raise HTTPException(status_code=404, detail=f"{os.path.basename(html_path)} not found")
    with open(html_path, "r", encoding="utf-8") as f:
        raw = f.read()

    toc_m = re.search(r"<ol>(.*?)</ol>", raw, flags=re.S | re.I)
    toc_items = ""
    if toc_m:
        links = re.findall(r"<a\s+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", toc_m.group(1), flags=re.S | re.I)
        toc_items = "\n".join(
            f"<li><a href='{href}'><span class='toc-num'>{idx:02d}</span><span>{label.strip()}</span></a></li>"
            for idx, (href, label) in enumerate(links, start=1)
        )

    art_m = re.search(r"<article[^>]*class=[\"'][^\"']*tos-content[^\"']*[\"'][^>]*>(.*?)</article>", raw, flags=re.S | re.I)
    body_inner = art_m.group(1) if art_m else raw
    # Strip the old .tos-hero header since our landing hero banner replaces it
    body_inner = re.sub(r"<div\s+class=[\"']tos-hero[\"']>.*?</div>\s*", "", body_inner, count=1, flags=re.S | re.I)
    # Remove any old bottom footer links inside article
    body_inner = re.sub(r"<div\s+class=[\"']tos-footer[\"']>.*?</div>", "", body_inner, flags=re.S | re.I)

    wrapped_body = f"<div class='doc-card legal-prose'>{body_inner}</div>"
    return _build_landing_doc_html(title=title, category=category, subtitle=subtitle, updated=updated, toc_html=toc_items, sections_html=wrapped_body)


# CONTENT_DOCS_DIR imported from app.core.config
_ALLOWED_CONTENT_SLUGS = {
    "litigation-search",
    "company-verification",
    "api-documentation",
    "bulk-search",
    "about-us",
    "careers",
    "blog",
    "contact-support",
    "dpdp-compliance",
    "refund-policy",
}


def _render_content_doc_page(slug: str) -> HTMLResponse:
    import html as _html
    if slug not in _ALLOWED_CONTENT_SLUGS:
        raise HTTPException(status_code=404, detail="Document not found")
    txt_path = os.path.join(CONTENT_DOCS_DIR, f"{slug}.txt")
    if not os.path.exists(txt_path):
        raise HTTPException(status_code=404, detail=f"{slug}.txt not found")

    with open(txt_path, "r", encoding="utf-8") as f:
        raw_lines = f.read().splitlines()

    meta = {"TITLE": slug.replace("-", " ").title(), "CATEGORY": "Watch Dog AI", "SUBTITLE": "", "UPDATED": "December 2026"}
    body_start = 0
    for i, ln in enumerate(raw_lines):
        stripped = ln.strip()
        if not stripped:
            body_start = i + 1
            break
        if ":" in stripped and stripped.split(":", 1)[0].strip().upper() in meta:
            k, v = stripped.split(":", 1)
            meta[k.strip().upper()] = v.strip()
            body_start = i + 1
        else:
            body_start = i
            break

    def _format_inline(text: str) -> str:
        safe = _html.escape(text)
        safe = re.sub(r"`([^`]+)`", r"<code>\1</code>", safe)
        safe = re.sub(
            r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
            r"<a href='mailto:\1' style='color:#1d4ed8;font-weight:600;text-decoration:none;'>\1</a>",
            safe,
        )
        return safe

    sections = []
    current_sec = None
    in_list = False

    def _flush_list(sec):
        nonlocal in_list
        if in_list and sec is not None:
            sec["html"].append("</ul>")
            in_list = False

    for ln in raw_lines[body_start:]:
        s = ln.strip()
        if not s:
            _flush_list(current_sec)
            continue
        if s.startswith("## "):
            _flush_list(current_sec)
            heading = s[3:].strip()
            sec_id = f"sec-{len(sections) + 1}"
            current_sec = {"id": sec_id, "title": heading, "html": []}
            sections.append(current_sec)
        elif s.startswith("- "):
            if current_sec is None:
                current_sec = {"id": "sec-1", "title": "Overview", "html": []}
                sections.append(current_sec)
            if not in_list:
                current_sec["html"].append("<ul class='doc-list'>")
                in_list = True
            current_sec["html"].append(f"<li>{_format_inline(s[2:].strip())}</li>")
        else:
            if current_sec is None:
                current_sec = {"id": "sec-1", "title": "Overview", "html": []}
                sections.append(current_sec)
            _flush_list(current_sec)
            current_sec["html"].append(f"<p>{_format_inline(s)}</p>")
    _flush_list(current_sec)

    toc_html = "\n".join(
        f"<li><a href='#{sec['id']}'><span class='toc-num'>{idx:02d}</span><span>{_html.escape(sec['title'])}</span></a></li>"
        for idx, sec in enumerate(sections, start=1)
    )
    sections_html = "\n".join(
        f"""<section id='{sec['id']}' class='doc-card'>
            <div class='doc-card-head'>
                <span class='doc-sec-num'>{idx:02d}</span>
                <h2>{_html.escape(sec['title'])}</h2>
            </div>
            <div class='doc-card-body'>{''.join(sec['html'])}</div>
        </section>"""
        for idx, sec in enumerate(sections, start=1)
    )

    return _build_landing_doc_html(
        title=meta["TITLE"],
        category=meta["CATEGORY"],
        subtitle=meta["SUBTITLE"],
        updated=meta["UPDATED"],
        toc_html=toc_html,
        sections_html=sections_html,
    )


def _build_landing_doc_html(title: str, category: str, subtitle: str, updated: str, toc_html: str, sections_html: str) -> HTMLResponse:
    import html as _html
    title_esc = _html.escape(title)
    cat_esc = _html.escape(category)
    sub_esc = _html.escape(subtitle)
    upd_esc = _html.escape(updated)

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Watch Dog AI | {title_esc}</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@600;700;800&display=swap" rel="stylesheet">
    <style>
        * {{ box-sizing: border-box; scroll-behavior: smooth; }}
        body {{ margin: 0; font-family: 'Inter', sans-serif; background: #f8fafc; color: #0f172a; line-height: 1.7; }}
        .font-display {{ font-family: 'Plus Jakarta Sans', sans-serif; }}

        /* Landing Page Navbar */
        .wd-nav {{
            position: sticky; top: 0; z-index: 100;
            background: rgba(255, 255, 255, 0.96); backdrop-filter: blur(12px);
            border-bottom: 1px solid #e2e8f0; box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
        }}
        .wd-nav-inner {{
            max-width: 1200px; margin: 0 auto; padding: 0 24px; height: 68px;
            display: flex; align-items: center; justify-content: space-between; gap: 16px;
        }}
        .wd-brand {{ display: flex; align-items: center; gap: 12px; text-decoration: none; }}
        .wd-brand img {{ width: 40px; height: 44px; object-fit: contain; }}
        .wd-brand-name {{ font-family: 'Plus Jakarta Sans', sans-serif; font-weight: 800; font-size: 20px; color: #0f172a; letter-spacing: -0.02em; line-height: 1.05; }}
        .wd-brand-name span {{ color: #2563eb; }}
        .wd-brand-sub {{ font-size: 10px; font-weight: 700; letter-spacing: 0.14em; color: #64748b; text-transform: uppercase; display: block; margin-top: 2px; }}
        .wd-nav-links {{ display: flex; align-items: center; gap: 26px; }}
        .wd-nav-links a {{ text-decoration: none; color: #334155; font-size: 14px; font-weight: 500; transition: color 0.15s; }}
        .wd-nav-links a:hover {{ color: #1d4ed8; }}
        .wd-nav-cta {{ display: flex; align-items: center; gap: 10px; }}
        .btn-outline {{ padding: 8px 16px; border-radius: 10px; font-size: 13px; font-weight: 600; color: #1d4ed8; border: 1px solid #bfdbfe; background: #ffffff; text-decoration: none; transition: all 0.2s; }}
        .btn-outline:hover {{ background: #eff6ff; border-color: #93c5fd; }}
        .btn-primary {{ padding: 9px 18px; border-radius: 10px; font-size: 13px; font-weight: 600; color: #ffffff; background: #1d4ed8; border: 1px solid #1d4ed8; text-decoration: none; box-shadow: 0 4px 12px rgba(29, 78, 216, 0.25); transition: all 0.2s; }}
        .btn-primary:hover {{ background: #1e40af; }}
        @media (max-width: 820px) {{ .wd-nav-links {{ display: none; }} }}

        /* Royal Blue Landing Hero Banner */
        .wd-hero {{
            background: linear-gradient(135deg, #1e3a8a 0%, #1e40af 45%, #2563eb 100%);
            color: #ffffff; padding: 54px 24px 64px; position: relative; overflow: hidden;
        }}
        .wd-hero::after {{
            content: ''; position: absolute; right: -80px; top: -80px; width: 340px; height: 340px;
            background: radial-gradient(circle, rgba(245,158,11,0.22) 0%, rgba(37,99,235,0) 70%);
            pointer-events: none;
        }}
        .wd-hero-inner {{ max-width: 1120px; margin: 0 auto; position: relative; z-index: 2; }}
        .wd-cat-pill {{
            display: inline-flex; align-items: center; gap: 6px; padding: 5px 14px; border-radius: 999px;
            background: rgba(245, 158, 11, 0.18); border: 1px solid rgba(251, 191, 36, 0.45);
            color: #fde68a; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em;
            margin-bottom: 16px;
        }}
        .wd-hero h1 {{
            font-family: 'Plus Jakarta Sans', sans-serif; font-size: clamp(2rem, 3.6vw, 2.75rem);
            font-weight: 800; margin: 0 0 12px; letter-spacing: -0.02em; line-height: 1.15;
        }}
        .wd-hero-sub {{ max-width: 720px; font-size: 1.05rem; color: #dbeafe; margin: 0 0 22px; line-height: 1.6; }}
        .wd-hero-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 14px 22px; font-size: 12.5px; color: #bfdbfe; }}
        .wd-hero-meta span {{ display: inline-flex; align-items: center; gap: 6px; }}
        .wd-dot {{ width: 7px; height: 7px; border-radius: 999px; background: #34d399; display: inline-block; }}

        /* Main 2-Column Layout */
        .wd-container {{ max-width: 1120px; margin: -28px auto 56px; padding: 0 24px; position: relative; z-index: 5; display: grid; grid-template-columns: 270px 1fr; gap: 26px; align-items: start; }}
        @media (max-width: 860px) {{ .wd-container {{ grid-template-columns: 1fr; margin-top: 24px; }} .wd-sidebar {{ position: static !important; }} }}

        /* Sticky Left Sidebar */
        .wd-sidebar {{ position: sticky; top: 88px; display: flex; flex-direction: column; gap: 16px; }}
        .wd-toc-card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 18px; padding: 20px; box-shadow: 0 10px 28px rgba(15, 23, 42, 0.06); max-height: 55vh; overflow-y: auto; }}
        .wd-toc-title {{ font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em; color: #64748b; margin-bottom: 14px; }}
        .wd-toc-card ul {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 6px; }}
        .wd-toc-card a {{
            display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 10px;
            text-decoration: none; color: #334155; font-size: 13px; font-weight: 500; transition: all 0.15s;
        }}
        .wd-toc-card a:hover {{ background: #eff6ff; color: #1d4ed8; }}
        .toc-num {{
            font-size: 11px; font-weight: 700; color: #2563eb; background: #dbeafe;
            width: 24px; height: 24px; border-radius: 7px; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
        }}
        .wd-help-card {{
            background: linear-gradient(135deg, #1e3a8a 0%, #1d4ed8 100%); color: #ffffff;
            border-radius: 18px; padding: 20px; box-shadow: 0 10px 24px rgba(30, 58, 138, 0.2);
        }}
        .wd-help-card h4 {{ margin: 0 0 6px; font-family: 'Plus Jakarta Sans', sans-serif; font-size: 15px; font-weight: 700; }}
        .wd-help-card p {{ margin: 0 0 14px; font-size: 12.5px; color: #dbeafe; line-height: 1.5; }}
        .wd-help-btn {{
            display: block; text-align: center; padding: 9px 14px; border-radius: 10px;
            background: #f59e0b; color: #ffffff; font-size: 13px; font-weight: 700; text-decoration: none; transition: background 0.2s;
        }}
        .wd-help-btn:hover {{ background: #d97706; }}

        /* Content Section Cards */
        .wd-content {{ display: flex; flex-direction: column; gap: 18px; }}
        .doc-card {{
            background: #ffffff; border: 1px solid #e2e8f0; border-radius: 18px;
            padding: 28px 30px; box-shadow: 0 8px 24px rgba(15, 23, 42, 0.05);
            scroll-margin-top: 90px; transition: border-color 0.2s, box-shadow 0.2s;
        }}
        .doc-card:hover {{ border-color: #bfdbfe; box-shadow: 0 12px 28px rgba(30, 64, 175, 0.08); }}
        .doc-card-head {{ display: flex; align-items: center; gap: 12px; margin-bottom: 14px; padding-bottom: 12px; border-bottom: 1px solid #f1f5f9; }}
        .doc-sec-num {{
            width: 32px; height: 32px; border-radius: 10px; background: #eff6ff; color: #1d4ed8;
            font-family: 'Plus Jakarta Sans', sans-serif; font-weight: 800; font-size: 13px;
            display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
        }}
        .doc-card h2 {{ margin: 0; font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1.2rem; font-weight: 700; color: #0f172a; }}
        .doc-card-body p {{ margin: 0 0 12px; color: #475569; font-size: 0.95rem; }}
        .doc-card-body p:last-child {{ margin-bottom: 0; }}
        .doc-list {{ list-style: none; padding: 0; margin: 6px 0 0; display: flex; flex-direction: column; gap: 10px; }}
        .doc-list li {{ position: relative; padding-left: 28px; color: #334155; font-size: 0.94rem; }}
        .doc-list li::before {{
            content: '✓'; position: absolute; left: 0; top: 2px;
            width: 18px; height: 18px; border-radius: 999px; background: #dcfce7; color: #15803d;
            font-size: 11px; font-weight: 800; display: inline-flex; align-items: center; justify-content: center;
        }}
        /* Legal Prose (Privacy / Terms inside landing theme) */
        .legal-prose section {{ scroll-margin-top: 90px; margin-top: 26px; padding-top: 22px; border-top: 1px solid #f1f5f9; }}
        .legal-prose h2 {{ font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1.18rem; font-weight: 700; color: #1e3a8a; margin: 0 0 10px; }}
        .legal-prose h3 {{ font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1rem; font-weight: 700; color: #0f172a; margin: 16px 0 8px; }}
        .legal-prose p {{ color: #475569; font-size: 0.94rem; margin: 0 0 12px; }}
        .legal-prose ul, .legal-prose ol {{ color: #334155; font-size: 0.93rem; padding-left: 22px; margin: 0 0 14px; display: flex; flex-direction: column; gap: 6px; }}
        .legal-prose .tos-notice {{ background: #fffbeb; border: 1px solid #fcd34d; border-left: 4px solid #f59e0b; border-radius: 12px; padding: 14px 18px; font-size: 0.86rem; font-weight: 600; color: #78350f; margin: 14px 0; }}
        .legal-prose a {{ color: #1d4ed8; font-weight: 600; text-decoration: none; }}
        .legal-prose a:hover {{ text-decoration: underline; }}
        code {{ background: #eff6ff; color: #1e40af; padding: 2px 7px; border-radius: 6px; font-size: 0.86em; font-weight: 600; }}

        /* Bottom CTA Banner */
        .wd-cta-banner {{
            margin-top: 8px; background: linear-gradient(135deg, #1e3a8a 0%, #2563eb 100%);
            border-radius: 20px; padding: 28px 32px; color: #ffffff;
            display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 18px;
            box-shadow: 0 16px 32px rgba(30, 58, 138, 0.22);
        }}
        .wd-cta-banner h3 {{ margin: 0 0 4px; font-family: 'Plus Jakarta Sans', sans-serif; font-size: 1.25rem; font-weight: 800; }}
        .wd-cta-banner p {{ margin: 0; font-size: 0.9rem; color: #dbeafe; }}
        .wd-cta-actions {{ display: flex; flex-wrap: wrap; gap: 10px; }}
        .btn-amber {{ padding: 11px 22px; border-radius: 12px; background: #f59e0b; color: #ffffff; font-weight: 700; font-size: 14px; text-decoration: none; box-shadow: 0 8px 18px rgba(245, 158, 11, 0.35); transition: background 0.2s; }}
        .btn-amber:hover {{ background: #d97706; }}
        .btn-glass {{ padding: 11px 20px; border-radius: 12px; background: rgba(255,255,255,0.14); border: 1px solid rgba(255,255,255,0.28); color: #ffffff; font-weight: 600; font-size: 14px; text-decoration: none; transition: background 0.2s; }}
        .btn-glass:hover {{ background: rgba(255,255,255,0.22); }}

        /* Full 4-Column Landing Page Footer (All 12 Links) */
        .wd-footer {{ background: #111827; color: #9ca3af; padding: 48px 24px 32px; margin-top: 48px; }}
        .wd-footer-grid {{ max-width: 1120px; margin: 0 auto 32px; display: grid; grid-template-columns: 1.4fr 1fr 1fr 1fr; gap: 32px; }}
        @media (max-width: 780px) {{ .wd-footer-grid {{ grid-template-columns: 1fr 1fr; }} }}
        @media (max-width: 480px) {{ .wd-footer-grid {{ grid-template-columns: 1fr; }} }}
        .wd-footer-brand {{ display: flex; align-items: center; gap: 10px; color: #ffffff; font-family: 'Plus Jakarta Sans', sans-serif; font-weight: 800; font-size: 18px; margin-bottom: 12px; }}
        .wd-footer-brand img {{ width: 34px; height: 34px; object-fit: contain; }}
        .wd-footer-col h4 {{ color: #d1d5db; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; margin: 0 0 14px; }}
        .wd-footer-col ul {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 9px; font-size: 13.5px; }}
        .wd-footer-col a {{ color: #9ca3af; text-decoration: none; transition: color 0.15s; }}
        .wd-footer-col a:hover {{ color: #ffffff; }}
        .wd-compliance-row {{ max-width: 1120px; margin: 0 auto; display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 12px; padding: 20px 0 24px; border-top: 1px solid rgba(255,255,255,0.08); }}
        .wd-cert-badge {{ display: inline-flex; align-items: center; gap: 10px; padding: 8px 14px; border-radius: 12px; background: rgba(255,255,255,0.04); border: 1px solid rgba(148,163,184,0.2); transition: all 0.2s ease; }}
        .wd-cert-badge:hover {{ background: rgba(255,255,255,0.08); border-color: rgba(147,197,253,0.45); transform: translateY(-1px); }}
        .wd-cert-title {{ font-size: 12px; font-weight: 700; color: #f1f5f9; letter-spacing: 0.02em; line-height: 1.15; }}
        .wd-cert-sub {{ font-size: 10px; font-weight: 500; color: #94a3b8; letter-spacing: 0.03em; line-height: 1.2; margin-top: 2px; }}
        .wd-footer-bottom {{ max-width: 1120px; margin: 0 auto; padding-top: 22px; border-top: 1px solid #1f2937; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; font-size: 12.5px; color: #6b7280; }}
    </style>
    <link rel="icon" type="image/png" href="/assets/watchdog-icon-sm.png?v=2">
    <link rel="apple-touch-icon" href="/assets/watchdog-icon.png?v=2">
</head>
<body>
    <nav class="wd-nav">
        <div class="wd-nav-inner">
            <a href="/" class="wd-brand">
                <img src="/assets/watchdog-icon-sm.png" alt="Watch Dog AI">
                <div>
                    <div class="wd-brand-name">WATCH DOG <span>AI</span></div>
                    <span class="wd-brand-sub">Person &amp; Global Check</span>
                </div>
            </a>
            <div class="wd-nav-links">
                <a href="/">Home</a>
                <a href="/#search">Search</a>
                <a href="/#pricing">Pricing</a>
                <a href="/#reports">My Reports</a>
                <a href="/about-us">About</a>
            </div>
            <div class="wd-nav-cta">
                <a href="/" class="btn-outline">← Home</a>
                <a href="/#search" class="btn-primary">Start Search</a>
            </div>
        </div>
    </nav>

    <header class="wd-hero">
        <div class="wd-hero-inner">
            <div class="wd-cat-pill">★ {cat_esc}</div>
            <h1>{title_esc}</h1>
            <p class="wd-hero-sub">{sub_esc}</p>
            <div class="wd-hero-meta">
                <span><i class="wd-dot"></i> Last Updated: {upd_esc}</span>
                <span><i class="wd-dot"></i> ISO 27001 &amp; SOC 2 Type II</span>
                <span><i class="wd-dot"></i> DPDP Act 2023 &amp; RBI Compliant</span>
            </div>
        </div>
    </header>

    <div class="wd-container">
        <aside class="wd-sidebar">
            <div class="wd-toc-card">
                <div class="wd-toc-title">On This Page</div>
                <ul>{toc_html}</ul>
            </div>
            <div class="wd-help-card">
                <h4>Need Enterprise Access?</h4>
                <p>Get bulk Excel screening, REST API keys, and dedicated compliance support for your organization.</p>
                <a href="/contact-support" class="wd-help-btn">Contact Support</a>
            </div>
        </aside>

        <main class="wd-content">
            {sections_html}

            <div class="wd-cta-banner">
                <div>
                    <h3>Ready to run a verified check?</h3>
                    <p>Screen Indian Courts, MCA Corporate Registries &amp; Global AML/PEP lists in seconds.</p>
                </div>
                <div class="wd-cta-actions">
                    <a href="/#search" class="btn-amber">Start Search — ₹299</a>
                    <a href="/#pricing" class="btn-glass">View Pricing</a>
                </div>
            </div>
        </main>
    </div>

    <footer class="wd-footer">
        <div class="wd-footer-grid">
            <div>
                <div class="wd-footer-brand">
                    <img src="/assets/watchdog-icon-dark.png" alt="Watch Dog AI">
                    <span>WATCH DOG <span style="color:#60a5fa;">AI</span></span>
                </div>
                <p style="font-size:13.5px;line-height:1.6;margin:0 0 8px;">India's most trusted legal verification platform. Powered by real-time court data APIs.</p>
                <div style="font-size:12px;color:#6b7280;">watchdogai.in</div>
            </div>
            <div class="wd-footer-col">
                <h4>Product</h4>
                <ul>
                    <li><a href="/litigation-search">Litigation Search</a></li>
                    <li><a href="/company-verification">Company Verification</a></li>
                    <li><a href="/api-documentation">API Documentation</a></li>
                    <li><a href="/bulk-search">Bulk Search</a></li>
                </ul>
            </div>
            <div class="wd-footer-col">
                <h4>Company</h4>
                <ul>
                    <li><a href="/about-us">About Us</a></li>
                    <li><a href="/careers">Careers</a></li>
                    <li><a href="/blog">Blog</a></li>
                    <li><a href="/contact-support">Contact Support</a></li>
                </ul>
            </div>
            <div class="wd-footer-col">
                <h4>Legal</h4>
                <ul>
                    <li><a href="/privacy">Privacy Policy</a></li>
                    <li><a href="/terms">Terms of Service</a></li>
                    <li><a href="/dpdp-compliance">DPDP Compliance</a></li>
                    <li><a href="/refund-policy">Refund Policy</a></li>
                </ul>
            </div>
        </div>
        <div class="wd-compliance-row" aria-label="Security and Compliance Certifications">
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" stroke="#60a5fa" stroke-width="1.6" fill="rgba(30,58,138,0.45)"/><rect x="6" y="13.5" width="28" height="13" rx="3" fill="#0f172a" stroke="#60a5fa" stroke-width="1"/><text x="20" y="22.8" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="8.2" font-weight="800">ISO</text></svg><div><div class="wd-cert-title">ISO 27001</div><div class="wd-cert-sub">InfoSec Certified</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" stroke="#38bdf8" stroke-width="1.6" fill="rgba(12,74,110,0.45)"/><rect x="6" y="13.5" width="28" height="13" rx="3" fill="#0f172a" stroke="#38bdf8" stroke-width="1"/><text x="20" y="22.8" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="8.2" font-weight="800">ISO</text></svg><div><div class="wd-cert-title">ISO 9001</div><div class="wd-cert-sub">Quality Assured</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" stroke="#34d399" stroke-width="1.6" fill="rgba(6,78,59,0.45)"/><text x="20" y="15.5" text-anchor="middle" fill="#6ee7b7" font-family="Inter,sans-serif" font-size="5.5" font-weight="700">AICPA</text><text x="20" y="23.5" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="8.5" font-weight="800">SOC 2</text><text x="20" y="29.8" text-anchor="middle" fill="#a7f3d0" font-family="Inter,sans-serif" font-size="5" font-weight="700">TYPE II</text></svg><div><div class="wd-cert-title">SOC 2 Type II</div><div class="wd-cert-sub">AICPA Trust Controls</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><path d="M20 3L34 8.5V19.5C34 28.2 27.9 34.8 20 37.5C12.1 34.8 6 28.2 6 19.5V8.5L20 3Z" fill="rgba(30,41,59,0.85)" stroke="#f59e0b" stroke-width="1.5"/><rect x="11" y="11" width="18" height="2.4" rx="1" fill="#f97316"/><rect x="11" y="14.2" width="18" height="2.4" rx="1" fill="#ffffff"/><rect x="11" y="17.4" width="18" height="2.4" rx="1" fill="#22c55e"/><text x="20" y="28.5" text-anchor="middle" fill="#fef3c7" font-family="Inter,sans-serif" font-size="7.2" font-weight="800">DPDP</text></svg><div><div class="wd-cert-title">DPDP Act 2023</div><div class="wd-cert-sub">India Data Privacy</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" fill="rgba(30,58,138,0.65)" stroke="#fbbf24" stroke-width="1.5"/><text x="20" y="22.8" text-anchor="middle" fill="#ffffff" font-family="Inter,sans-serif" font-size="7.5" font-weight="800">GDPR</text></svg><div><div class="wd-cert-title">GDPR Ready</div><div class="wd-cert-sub">EU Privacy Standard</div></div></div>
            <div class="wd-cert-badge"><svg width="34" height="34" viewBox="0 0 40 40" fill="none" style="flex-shrink:0;"><circle cx="20" cy="20" r="18" fill="rgba(15,23,42,0.85)" stroke="#a78bfa" stroke-width="1.5"/><path d="M12 16L20 11L28 16H12Z" fill="#c4b5fd"/><rect x="13.5" y="17.5" width="2.2" height="7" rx="0.5" fill="#e2e8f0"/><rect x="18.9" y="17.5" width="2.2" height="7" rx="0.5" fill="#e2e8f0"/><rect x="24.3" y="17.5" width="2.2" height="7" rx="0.5" fill="#e2e8f0"/><rect x="11.5" y="25.8" width="17" height="2.2" rx="0.8" fill="#a78bfa"/></svg><div><div class="wd-cert-title">RBI Compliant</div><div class="wd-cert-sub">KYC &amp; Audit Ready</div></div></div>
        </div>
        <div class="wd-footer-bottom">
            <span>© 2026 Watch Dog AI. All rights reserved. watchdogai.in</span>
            <span>256-bit TLS 1.3 Encrypted • Enterprise Legal Intelligence</span>
        </div>
    </footer>
</body>
</html>"""
    return HTMLResponse(
        content=page_html,
        status_code=200,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@router.get("/litigation-search")
def page_litigation_search():
    return _render_content_doc_page("litigation-search")


@router.get("/company-verification")
def page_company_verification():
    return _render_content_doc_page("company-verification")


@router.get("/api-documentation")
def page_api_documentation():
    return _render_content_doc_page("api-documentation")


@router.get("/bulk-search")
def page_bulk_search():
    return _render_content_doc_page("bulk-search")


@router.get("/about-us")
def page_about_us():
    return _render_content_doc_page("about-us")


@router.get("/careers")
def page_careers():
    return _render_content_doc_page("careers")


@router.get("/blog")
def page_blog():
    return _render_content_doc_page("blog")


@router.get("/contact-support")
def page_contact_support():
    return _render_content_doc_page("contact-support")


@router.get("/dpdp-compliance")
def page_dpdp_compliance():
    return _render_content_doc_page("dpdp-compliance")


@router.get("/refund-policy")
def page_refund_policy():
    return _render_content_doc_page("refund-policy")



@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    icon_path = os.path.join(FRONTEND_DIR, "assets", "watchdog-icon-sm.png")
    if os.path.exists(icon_path):
        return FileResponse(icon_path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
    from fastapi.responses import Response
    return Response(content=b"", media_type="image/x-icon")



@router.get("/legal_bg.png")
def get_background_image():
    if not os.path.exists(LEGAL_BG_PATH):
        raise HTTPException(status_code=404, detail="Background image not found")
    return FileResponse(LEGAL_BG_PATH, media_type="image/png")


# ── SEO, AEO, GEO & AIO Discovery Endpoints (/robots.txt, /sitemap.xml, /llms.txt) ──

@router.get("/robots.txt", include_in_schema=False)
def robots_txt():
    """Crawler & AI Search Engine directives (allows public pages, blocks private app & API routes)."""
    content = """User-agent: *
Allow: /
Allow: /litigation-search
Allow: /company-verification
Allow: /api-documentation
Allow: /bulk-search
Allow: /about-us
Allow: /careers
Allow: /blog
Allow: /contact-support
Allow: /privacy
Allow: /terms
Allow: /dpdp-compliance
Allow: /refund-policy
Allow: /llms.txt
Disallow: /app
Disallow: /dashboard
Disallow: /report
Disallow: /login
Disallow: /api/
Disallow: /orders/
Disallow: /admin

# Explicitly welcome AI Answer & Generative Search Engines on public pages
User-agent: GPTBot
Allow: /
Allow: /llms.txt
Disallow: /app
Disallow: /dashboard
Disallow: /report
Disallow: /api/

User-agent: OAI-SearchBot
Allow: /
Allow: /llms.txt
Disallow: /app
Disallow: /dashboard
Disallow: /report
Disallow: /api/

User-agent: PerplexityBot
Allow: /
Allow: /llms.txt
Disallow: /app
Disallow: /dashboard
Disallow: /report
Disallow: /api/

User-agent: ClaudeBot
Allow: /
Allow: /llms.txt
Disallow: /app
Disallow: /dashboard
Disallow: /report
Disallow: /api/

User-agent: Google-Extended
Allow: /
Allow: /llms.txt
Disallow: /app
Disallow: /dashboard
Disallow: /report
Disallow: /api/

Sitemap: https://www.watchdogai.in/sitemap.xml
"""
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    """XML Sitemap of all public canonical pages on https://www.watchdogai.in/."""
    from datetime import date
    today = date.today().isoformat()
    public_urls = [
        ("/", "1.0", "daily"),
        ("/litigation-search", "0.9", "weekly"),
        ("/company-verification", "0.9", "weekly"),
        ("/bulk-search", "0.8", "weekly"),
        ("/api-documentation", "0.8", "weekly"),
        ("/about-us", "0.7", "monthly"),
        ("/blog", "0.7", "weekly"),
        ("/contact-support", "0.7", "monthly"),
        ("/careers", "0.5", "monthly"),
        ("/dpdp-compliance", "0.6", "monthly"),
        ("/privacy", "0.5", "monthly"),
        ("/terms", "0.5", "monthly"),
        ("/refund-policy", "0.5", "monthly"),
    ]
    items = "\n".join(
        f"  <url>\n"
        f"    <loc>https://www.watchdogai.in{path}</loc>\n"
        f"    <lastmod>{today}</lastmod>\n"
        f"    <changefreq>{freq}</changefreq>\n"
        f"    <priority>{prio}</priority>\n"
        f"  </url>"
        for path, prio, freq in public_urls
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{items}\n"
        "</urlset>\n"
    )
    return Response(
        content=xml,
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/llms.txt", include_in_schema=False)
def llms_txt():
    """LLM-readable site summary (llmstxt.org standard) for GEO & AIO discovery by ChatGPT, Gemini, Claude, and Perplexity."""
    content = """# Watch Dog AI — Person & Global Check

> Watch Dog AI (https://www.watchdogai.in/) is India's automated litigation, background check, AML/PEP, MCA corporate, and RBI defaulter verification platform. It enables individuals, law firms, HR teams, banks, and NBFCs to screen people and companies across 86M+ legal and compliance records in under 30 seconds.

## Core Verification Capabilities (Quad-Source Engine)
- **Indian Court Litigation Records (86M+ records):** District Courts, High Courts, Supreme Court of India, and live eCourts verification by Party Name, Case Number, CNR Number, or Company Name.
- **Global Sanctions, AML & PEP Watchlists:** International sanctions lists, Politically Exposed Persons (PEPs), debarments, and regulatory enforcement registries.
- **MCA Corporate & Directors Registry:** Ministry of Corporate Affairs (MCA) disqualified directors, defaulter companies, strike-off, dormant, and vanishing companies.
- **RBI Defaulters & Statutory Tribunals:** RBI/CIBIL ₹25L+ suit-filed defaulters, All-Banks Wilful Defaulters, and National Green Tribunal (NGT) cases.
- **Composite Risk Score (0–100):** Automated Low / Moderate / High / Critical risk categorization across all four sources.

## Plans & Pricing (INR)
- **Pay Per Search — ₹299 / report:** Instant single party, case, CNR, or company verification with no subscription required. Includes AES-256 password-protected PDF report and GST invoice.
- **Professional (Contact Sales):** For HR teams, law firms, and HNIs. Includes monthly search quota, priority processing, and self-attested Digital Signature PDF reports.
- **Enterprise (Contact Sales):** For banks, NBFCs, and high-volume compliance teams. Includes custom monthly search quota, multi-seat RBAC, Batch Excel/CSV Screener (quad-source), white-label company logo + digital signature reports, and Partner REST API v1 (`POST /api/v1/partner/search`, `POST /api/v1/partner/report/pdf`).

## Security & Regulatory Compliance
- Compliant with India's Digital Personal Data Protection (DPDP) Act 2023 and RBI guidelines.
- 256-bit TLS 1.3 encryption in transit, AES-256-GCM field-level PII encryption at rest, AES-256 e-Aadhaar-style password protection on all downloaded PDF reports, and strict multi-tenant RBAC.

## Key Public Pages
- [Home & Instant Litigation Search](https://www.watchdogai.in/)
- [Litigation Search](https://www.watchdogai.in/litigation-search)
- [Company Verification](https://www.watchdogai.in/company-verification)
- [Bulk / Batch Search](https://www.watchdogai.in/bulk-search)
- [API Documentation](https://www.watchdogai.in/api-documentation)
- [DPDP Compliance](https://www.watchdogai.in/dpdp-compliance)
- [Privacy Policy](https://www.watchdogai.in/privacy)
- [Terms of Service](https://www.watchdogai.in/terms)
- [Refund Policy](https://www.watchdogai.in/refund-policy)
- [About Us](https://www.watchdogai.in/about-us)
- [Contact & Support](https://www.watchdogai.in/contact-support)
"""
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )
