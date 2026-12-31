"""
Report Branding & Digital Signature Settings Router.
- Professional (purchased law_professional): Digital Signature & Attestation on reports.
- Enterprise (purchased org_admin / super_admin): Digital Signature + Company Logo White-Label Branding
  (automatically inherited by org_user seats in the same tenant_id and by Partner API PDF reports).
- Enforces strict standard image dimensions, aspect ratio, format, and file size via Pillow.
"""
import base64
import hashlib
import io
import os
import sqlite3
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

# Guard against decompression-bomb images (e.g. tiny PNG expanding to gigabytes in RAM)
Image.MAX_IMAGE_PIXELS = 4_000_000

from app.core.state import DATA_DIR, SQLITE_DB_PATH, get_current_user, get_current_user_or_pps

router = APIRouter(tags=["Report Branding & Digital Signature"])

BRANDING_STORAGE_DIR = os.path.join(DATA_DIR, "branding")
os.makedirs(BRANDING_STORAGE_DIR, exist_ok=True)

# Strict Standard Image Specifications
IMAGE_SPECS = {
    "signature": {
        "label": "Digital Signature",
        "recommended": "400 × 150 px",
        "min_width": 200,
        "max_width": 800,
        "min_height": 80,
        "max_height": 300,
        "min_ratio": 1.6,
        "max_ratio": 5.5,
        "max_bytes": 300 * 1024,  # 300 KB
        "max_kb": 300,
        "allowed_formats": ("PNG", "JPEG", "WEBP"),
    },
    "logo": {
        "label": "Company Logo",
        "recommended": "240 × 80 px",
        "min_width": 120,
        "max_width": 600,
        "min_height": 40,
        "max_height": 200,
        "min_ratio": 1.0,
        "max_ratio": 5.0,
        "max_bytes": 500 * 1024,  # 500 KB
        "max_kb": 500,
        "allowed_formats": ("PNG", "JPEG", "WEBP"),
    },
}

DEFAULT_ATTESTATION = (
    "I hereby certify that this verification report has been reviewed and attested "
    "for legal and compliance due diligence purposes."
)


def _ensure_branding_table():
    conn = sqlite3.connect(SQLITE_DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS report_branding_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_type TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                logo_path TEXT,
                logo_width INTEGER,
                logo_height INTEGER,
                brand_name TEXT,
                brand_subtitle TEXT,
                footer_text TEXT,
                show_powered_by BOOLEAN DEFAULT 0,
                signature_path TEXT,
                signature_width INTEGER,
                signature_height INTEGER,
                signatory_name TEXT,
                signatory_title TEXT,
                attestation_text TEXT,
                enable_signature BOOLEAN DEFAULT 1,
                updated_by TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scope_type, scope_id)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


_ensure_branding_table()


class BrandingUpdateRequest(BaseModel):
    brand_name: Optional[str] = ""
    brand_subtitle: Optional[str] = ""
    footer_text: Optional[str] = ""
    show_powered_by: Optional[bool] = False
    signatory_name: Optional[str] = ""
    signatory_title: Optional[str] = ""
    attestation_text: Optional[str] = ""
    enable_signature: Optional[bool] = True


def _resolve_branding_access(email: str) -> dict:
    """
    Determine a user's branding & digital signature permissions from SQLite.
    Returns dict with keys:
      enabled, tier, can_edit_signature, can_edit_logo, scope_type, scope_id,
      organization_name, full_name, role
    """
    clean_email = (email or "").strip().lower()
    base = {
        "enabled": False,
        "tier": "none",
        "can_edit_signature": False,
        "can_edit_logo": False,
        "scope_type": None,
        "scope_id": None,
        "organization_name": "",
        "full_name": "",
        "role": "pay_per_search",
    }
    if not clean_email or "@" not in clean_email:
        return base

    conn = sqlite3.connect(SQLITE_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT email, full_name, role, tenant_id, organization_name,
                   subscription_status, plan_tier
            FROM users WHERE LOWER(email) = ?
            """,
            (clean_email,),
        ).fetchone()
        if not row:
            return base

        role = (row["role"] or "").strip().lower()
        sub_status = (row["subscription_status"] or "unpurchased").strip().lower()
        plan_tier = (row["plan_tier"] or "free").strip().lower()
        tenant_id = (row["tenant_id"] or "").strip()
        org_name = (row["organization_name"] or "").strip()
        full_name = (row["full_name"] or "").strip()

        base["role"] = role
        base["organization_name"] = org_name
        base["full_name"] = full_name

        if role == "super_admin":
            scope_id = tenant_id or clean_email
            return {
                **base,
                "enabled": True,
                "tier": "enterprise",
                "can_edit_signature": True,
                "can_edit_logo": True,
                "scope_type": "tenant",
                "scope_id": scope_id,
            }

        if role == "org_admin":
            scope_id = tenant_id or clean_email
            return {
                **base,
                "enabled": True,
                "tier": "enterprise",
                "can_edit_signature": False,
                "can_edit_logo": True,
                "scope_type": "tenant",
                "scope_id": scope_id,
            }

        if role == "org_user":
            # Strictly inherit the organization's (org_admin's) white-label logo, brand name, subtitle & footer
            resolved_scope_id = tenant_id
            if not resolved_scope_id and org_name:
                admin_row = conn.execute(
                    """
                    SELECT tenant_id, email FROM users
                    WHERE LOWER(COALESCE(organization_name, '')) = LOWER(?)
                      AND role IN ('org_admin', 'super_admin')
                    LIMIT 1
                    """,
                    (org_name,),
                ).fetchone()
                if admin_row:
                    resolved_scope_id = (admin_row["tenant_id"] or "").strip() or (admin_row["email"] or "").strip().lower()
            elif resolved_scope_id:
                # If org_admin saved branding under their email fallback when tenant_id was empty, check both
                has_tid_branding = conn.execute(
                    "SELECT 1 FROM report_branding_settings WHERE scope_type = 'tenant' AND scope_id = ? LIMIT 1;",
                    (resolved_scope_id,),
                ).fetchone()
                if not has_tid_branding:
                    admin_row = conn.execute(
                        "SELECT email FROM users WHERE tenant_id = ? AND role = 'org_admin' LIMIT 1;",
                        (resolved_scope_id,),
                    ).fetchone()
                    if admin_row and admin_row["email"]:
                        has_email_branding = conn.execute(
                            "SELECT 1 FROM report_branding_settings WHERE scope_type = 'tenant' AND scope_id = ? LIMIT 1;",
                            (admin_row["email"].strip().lower(),),
                        ).fetchone()
                        if has_email_branding:
                            resolved_scope_id = admin_row["email"].strip().lower()

            if resolved_scope_id:
                return {
                    **base,
                    "enabled": True,
                    "tier": "enterprise_member",
                    "can_edit_signature": False,
                    "can_edit_logo": False,
                    "scope_type": "tenant",
                    "scope_id": resolved_scope_id,
                }

        if role in ("law_professional", "individual"):
            return {
                **base,
                "enabled": True,
                "tier": "professional",
                "can_edit_signature": True,
                "can_edit_logo": False,
                "scope_type": "user",
                "scope_id": clean_email,
            }

        return base
    finally:
        conn.close()


def _file_to_data_url(path: Optional[str]) -> Optional[str]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception:
        return None


def get_effective_branding_for_email(email: str, include_data_urls: bool = True) -> dict:
    """
    Reusable helper called by GET /api/settings/report-branding and Partner API PDF generation.
    """
    _ensure_branding_table()
    access = _resolve_branding_access(email)
    if not access["enabled"] or not access["scope_type"] or not access["scope_id"]:
        return {
            "enabled": False,
            "tier": access["tier"],
            "can_edit_signature": False,
            "can_edit_logo": False,
            "is_enterprise_whitelabel": False,
            "specs": IMAGE_SPECS,
            "branding": None,
        }

    conn = sqlite3.connect(SQLITE_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT * FROM report_branding_settings
            WHERE scope_type = ? AND scope_id = ?
            """,
            (access["scope_type"], access["scope_id"]),
        ).fetchone()
    finally:
        conn.close()

    is_enterprise = access["tier"] in ("enterprise", "enterprise_member")

    logo_path = (row["logo_path"] if row else None) if is_enterprise else None
    if logo_path and not os.path.isfile(logo_path):
        logo_path = None

    sig_path = row["signature_path"] if row else None
    if sig_path and not os.path.isfile(sig_path):
        sig_path = None

    brand_name = ((row["brand_name"] if row else "") or "").strip() if is_enterprise else ""
    brand_subtitle = ((row["brand_subtitle"] if row else "") or "").strip() if is_enterprise else ""
    footer_text = ((row["footer_text"] if row else "") or "").strip() if is_enterprise else ""
    show_powered_by = bool(row["show_powered_by"]) if (row and is_enterprise) else False

    allow_signature = access["role"] not in ("org_admin", "org_user")
    signatory_name = ((row["signatory_name"] if row else "") or "").strip() if allow_signature else ""
    signatory_title = ((row["signatory_title"] if row else "") or "").strip() if allow_signature else ""
    attestation_text = (((row["attestation_text"] if row else "") or "").strip() or DEFAULT_ATTESTATION) if allow_signature else ""
    enable_signature = (bool(row["enable_signature"]) if row is not None else True) if allow_signature else False

    has_logo = bool(logo_path)
    has_signature = bool(sig_path) and allow_signature
    is_whitelabel_active = is_enterprise and (has_logo or bool(brand_name))

    branding_payload = {
        "brand_name": brand_name,
        "brand_subtitle": brand_subtitle,
        "footer_text": footer_text,
        "show_powered_by": show_powered_by,
        "has_logo": has_logo,
        "logo_path": logo_path if not include_data_urls else None,
        "logo_data_url": _file_to_data_url(logo_path) if include_data_urls else None,
        "logo_dimensions": (
            f"{row['logo_width']} × {row['logo_height']} px"
            if (row and has_logo and row["logo_width"] and row["logo_height"])
            else None
        ),
        "enable_signature": enable_signature,
        "has_signature": has_signature,
        "signature_path": sig_path if not include_data_urls else None,
        "signature_data_url": _file_to_data_url(sig_path) if include_data_urls else None,
        "signature_dimensions": (
            f"{row['signature_width']} × {row['signature_height']} px"
            if (row and has_signature and row["signature_width"] and row["signature_height"])
            else None
        ),
        "signatory_name": signatory_name,
        "signatory_title": signatory_title,
        "attestation_text": attestation_text,
        "updated_at": row["updated_at"] if row else None,
    }

    return {
        "enabled": True,
        "tier": access["tier"],
        "can_edit_signature": access["can_edit_signature"],
        "can_edit_logo": access["can_edit_logo"],
        "is_enterprise_whitelabel": is_whitelabel_active,
        "organization_name": access["organization_name"],
        "specs": IMAGE_SPECS,
        "branding": branding_payload,
    }


def _scope_dir(scope_type: str, scope_id: str) -> str:
    digest = hashlib.sha256(f"{scope_type}:{scope_id}".encode("utf-8")).hexdigest()[:24]
    path = os.path.join(BRANDING_STORAGE_DIR, digest)
    os.makedirs(path, exist_ok=True)
    return path


def _validate_and_normalize_image(raw_bytes: bytes, asset_type: str) -> tuple[bytes, int, int]:
    """
    Strictly validates uploaded image against IMAGE_SPECS[asset_type]:
      - File byte size
      - Format (PNG / JPEG / WEBP only)
      - Pixel dimensions (min/max width & height)
      - Aspect ratio
    Re-encodes to clean PNG (strips EXIF / metadata).
    """
    spec = IMAGE_SPECS[asset_type]
    label = spec["label"]

    if not raw_bytes:
        raise HTTPException(status_code=400, detail=f"Uploaded {label} file is empty.")

    if len(raw_bytes) > spec["max_bytes"]:
        size_kb = round(len(raw_bytes) / 1024, 1)
        raise HTTPException(
            status_code=400,
            detail=(
                f"{label} file is too large ({size_kb} KB). "
                f"Maximum allowed size is {spec['max_kb']} KB (recommended {spec['recommended']})."
            ),
        )

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img.verify()
        img = Image.open(io.BytesIO(raw_bytes))
    except (UnidentifiedImageError, Exception):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid image file. Please upload a standard PNG, JPG, or WebP image for {label}.",
        )

    fmt = (img.format or "").upper()
    if fmt not in spec["allowed_formats"]:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported format '{fmt}'. Only PNG, JPG, and WebP are allowed for {label}.",
        )

    width, height = img.size
    if (
        width < spec["min_width"]
        or width > spec["max_width"]
        or height < spec["min_height"]
        or height > spec["max_height"]
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid {label} dimensions: {width} × {height} px. "
                f"Standard size required: {spec['recommended']} "
                f"(accepted width {spec['min_width']}–{spec['max_width']} px, "
                f"height {spec['min_height']}–{spec['max_height']} px)."
            ),
        )

    ratio = width / float(height) if height else 0.0
    if ratio < spec["min_ratio"] or ratio > spec["max_ratio"]:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid {label} aspect ratio ({ratio:.2f}:1 for {width} × {height} px). "
                f"Please upload a standard horizontal {label} ({spec['recommended']}, "
                f"aspect ratio {spec['min_ratio']:.1f}:1 to {spec['max_ratio']:.1f}:1)."
            ),
        )

    # Re-encode to clean RGBA PNG (strips EXIF/ICC/comments and preserves transparency)
    out = io.BytesIO()
    img.convert("RGBA").save(out, format="PNG", optimize=True)
    return out.getvalue(), width, height


@router.get("/api/settings/report-branding")
def get_report_branding(current_user: str = Depends(get_current_user_or_pps)):
    """Return effective report branding & digital signature config for the logged-in user."""
    return get_effective_branding_for_email(current_user, include_data_urls=True)


@router.put("/api/settings/report-branding")
def update_report_branding(
    req: BrandingUpdateRequest,
    current_user: str = Depends(get_current_user),
):
    """Save report branding & digital signature text fields / toggles (RBAC enforced)."""
    access = _resolve_branding_access(current_user)
    if not access["enabled"] or not access["can_edit_signature"]:
        raise HTTPException(
            status_code=403,
            detail="Report Branding & Digital Signature settings are available only for purchased Professional and Enterprise Admin accounts.",
        )

    _ensure_branding_table()
    scope_type = access["scope_type"]
    scope_id = access["scope_id"]
    can_logo = access["can_edit_logo"]

    brand_name = (req.brand_name or "").strip()[:100] if can_logo else None
    brand_subtitle = (req.brand_subtitle or "").strip()[:140] if can_logo else None
    footer_text = (req.footer_text or "").strip()[:240] if can_logo else None
    show_powered_by = 1 if (can_logo and req.show_powered_by) else 0

    signatory_name = (req.signatory_name or "").strip()[:100]
    signatory_title = (req.signatory_title or "").strip()[:140]
    attestation_text = (req.attestation_text or "").strip()[:320] or DEFAULT_ATTESTATION
    enable_signature = 1 if req.enable_signature else 0
    now_iso = datetime.utcnow().isoformat()

    conn = sqlite3.connect(SQLITE_DB_PATH)
    try:
        existing = conn.execute(
            "SELECT id FROM report_branding_settings WHERE scope_type = ? AND scope_id = ?",
            (scope_type, scope_id),
        ).fetchone()
        if existing:
            if can_logo:
                conn.execute(
                    """
                    UPDATE report_branding_settings
                    SET brand_name = ?, brand_subtitle = ?, footer_text = ?, show_powered_by = ?,
                        signatory_name = ?, signatory_title = ?, attestation_text = ?,
                        enable_signature = ?, updated_by = ?, updated_at = ?
                    WHERE scope_type = ? AND scope_id = ?
                    """,
                    (
                        brand_name, brand_subtitle, footer_text, show_powered_by,
                        signatory_name, signatory_title, attestation_text,
                        enable_signature, current_user, now_iso,
                        scope_type, scope_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE report_branding_settings
                    SET signatory_name = ?, signatory_title = ?, attestation_text = ?,
                        enable_signature = ?, updated_by = ?, updated_at = ?
                    WHERE scope_type = ? AND scope_id = ?
                    """,
                    (
                        signatory_name, signatory_title, attestation_text,
                        enable_signature, current_user, now_iso,
                        scope_type, scope_id,
                    ),
                )
        else:
            conn.execute(
                """
                INSERT INTO report_branding_settings (
                    scope_type, scope_id, brand_name, brand_subtitle, footer_text, show_powered_by,
                    signatory_name, signatory_title, attestation_text, enable_signature,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_type, scope_id,
                    brand_name or "", brand_subtitle or "", footer_text or "", show_powered_by,
                    signatory_name, signatory_title, attestation_text, enable_signature,
                    current_user, now_iso,
                ),
            )
        conn.commit()
    finally:
        conn.close()

    res = get_effective_branding_for_email(current_user, include_data_urls=True)
    res["message"] = "Report branding settings saved successfully."
    return res


@router.post("/api/settings/report-branding/upload")
async def upload_branding_asset(
    asset_type: str = Form(...),
    file: UploadFile = File(...),
    current_user: str = Depends(get_current_user),
):
    """Upload a standard-sized Digital Signature (Professional & Enterprise) or Company Logo (Enterprise only)."""
    asset_key = (asset_type or "").strip().lower()
    if asset_key not in ("signature", "logo"):
        raise HTTPException(status_code=400, detail="asset_type must be 'signature' or 'logo'.")

    access = _resolve_branding_access(current_user)
    if asset_key == "signature" and not access["can_edit_signature"]:
        raise HTTPException(
            status_code=403,
            detail="Digital Signature upload requires a purchased Professional or Enterprise Admin account.",
        )
    if asset_key == "logo" and not access["can_edit_logo"]:
        raise HTTPException(
            status_code=403,
            detail="Company Logo white-label branding is available exclusively for Enterprise Admin accounts.",
        )

    max_bytes = IMAGE_SPECS[asset_key]["max_bytes"]
    raw_bytes = await file.read(max_bytes + 1)
    clean_png, width, height = _validate_and_normalize_image(raw_bytes, asset_key)

    scope_type = access["scope_type"]
    scope_id = access["scope_id"]
    target_path = os.path.join(_scope_dir(scope_type, scope_id), f"{asset_key}.png")
    with open(target_path, "wb") as f:
        f.write(clean_png)

    _ensure_branding_table()
    now_iso = datetime.utcnow().isoformat()
    col_path = f"{asset_key}_path"
    col_w = f"{asset_key}_width"
    col_h = f"{asset_key}_height"

    conn = sqlite3.connect(SQLITE_DB_PATH)
    try:
        existing = conn.execute(
            "SELECT id FROM report_branding_settings WHERE scope_type = ? AND scope_id = ?",
            (scope_type, scope_id),
        ).fetchone()
        if existing:
            conn.execute(
                f"""
                UPDATE report_branding_settings
                SET {col_path} = ?, {col_w} = ?, {col_h} = ?, updated_by = ?, updated_at = ?
                WHERE scope_type = ? AND scope_id = ?
                """,
                (target_path, width, height, current_user, now_iso, scope_type, scope_id),
            )
        else:
            conn.execute(
                f"""
                INSERT INTO report_branding_settings (
                    scope_type, scope_id, {col_path}, {col_w}, {col_h}, updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (scope_type, scope_id, target_path, width, height, current_user, now_iso),
            )
        conn.commit()
    finally:
        conn.close()

    res = get_effective_branding_for_email(current_user, include_data_urls=True)
    res["message"] = f"{IMAGE_SPECS[asset_key]['label']} uploaded ({width} × {height} px)."
    return res


@router.delete("/api/settings/report-branding/asset/{asset_type}")
def delete_branding_asset(
    asset_type: str,
    current_user: str = Depends(get_current_user),
):
    """Remove uploaded Company Logo or Digital Signature and revert to default."""
    asset_key = (asset_type or "").strip().lower()
    if asset_key not in ("signature", "logo"):
        raise HTTPException(status_code=400, detail="asset_type must be 'signature' or 'logo'.")

    access = _resolve_branding_access(current_user)
    if asset_key == "signature" and not access["can_edit_signature"]:
        raise HTTPException(status_code=403, detail="Not authorized to modify Digital Signature.")
    if asset_key == "logo" and not access["can_edit_logo"]:
        raise HTTPException(status_code=403, detail="Not authorized to modify Company Logo.")

    _ensure_branding_table()
    scope_type = access["scope_type"]
    scope_id = access["scope_id"]
    col_path = f"{asset_key}_path"
    col_w = f"{asset_key}_width"
    col_h = f"{asset_key}_height"

    conn = sqlite3.connect(SQLITE_DB_PATH)
    try:
        row = conn.execute(
            f"SELECT {col_path} FROM report_branding_settings WHERE scope_type = ? AND scope_id = ?",
            (scope_type, scope_id),
        ).fetchone()
        if row and row[0] and os.path.isfile(row[0]):
            try:
                os.remove(row[0])
            except OSError:
                pass
        conn.execute(
            f"""
            UPDATE report_branding_settings
            SET {col_path} = NULL, {col_w} = NULL, {col_h} = NULL, updated_by = ?, updated_at = ?
            WHERE scope_type = ? AND scope_id = ?
            """,
            (current_user, datetime.utcnow().isoformat(), scope_type, scope_id),
        )
        conn.commit()
    finally:
        conn.close()

    res = get_effective_branding_for_email(current_user, include_data_urls=True)
    res["message"] = f"{IMAGE_SPECS[asset_key]['label']} removed."
    return res

