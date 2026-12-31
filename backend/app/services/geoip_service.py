"""
Watch Dog AI — Client IP Extraction, Geo-IP Resolution & User Access Tracking Service.

Supports:
  - Proxy-aware client IP extraction (CF-Connecting-IP, X-Real-IP, X-Forwarded-For, direct)
  - Private/loopback IP detection (labeled cleanly as "Local Network")
  - Multi-tier Geo-IP caching: In-Memory -> Redis (optional) -> SQLite (ip_geo_cache, 7-day TTL)
  - Hybrid Geo-IP provider: Optional MaxMind GeoLite2-City .mmdb -> ipinfo.io / ip-api.com fallback
  - Lightweight User-Agent device/browser parsing & bot filtering
  - Non-blocking background access logging + throttled heartbeat & page-view deduplication
"""

import ipaddress
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

# ─── Configuration ───────────────────────────────────────────────
GEOIP_ENABLED = os.getenv("GEOIP_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
GEOIP_DB_PATH = (os.getenv("GEOIP_DB_PATH") or "").strip()
IPINFO_TOKEN = (os.getenv("IPINFO_TOKEN") or "").strip()
GEOIP_CACHE_TTL_SECONDS = int(os.getenv("GEOIP_CACHE_TTL_SECONDS", str(7 * 86400)))  # 7 days
GEOIP_FAILURE_TTL_SECONDS = 900  # 15 minutes for failed lookups
GEOIP_HTTP_TIMEOUT = float(os.getenv("GEOIP_HTTP_TIMEOUT", "2.5"))

# ─── In-Memory Caches & Locks ────────────────────────────────────
_mem_geo_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_mem_geo_lock = threading.Lock()
_MAX_MEM_GEO_ENTRIES = 4096

# Throttle maps to prevent DB write contention
_heartbeat_cache: Dict[str, float] = {}
_pageview_cache: Dict[str, float] = {}
_throttle_lock = threading.Lock()

# Background worker pool for non-blocking Geo-IP + SQLite writes
_tracking_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="geo-tracker")

# Optional MaxMind reader (lazy-loaded)
_mmdb_reader = None
_mmdb_checked = False


def _get_mmdb_reader():
    global _mmdb_reader, _mmdb_checked
    if _mmdb_checked:
        return _mmdb_reader
    _mmdb_checked = True
    if GEOIP_DB_PATH and os.path.exists(GEOIP_DB_PATH):
        try:
            import geoip2.database  # type: ignore
            _mmdb_reader = geoip2.database.Reader(GEOIP_DB_PATH)
            print(f"[GeoIP] Loaded local MaxMind database: {GEOIP_DB_PATH}", flush=True)
        except Exception as e:
            print(f"[GeoIP] Could not load MaxMind DB at {GEOIP_DB_PATH}: {e}", flush=True)
            _mmdb_reader = None
    return _mmdb_reader


def _normalize_ip(raw_ip: Optional[str]) -> Optional[str]:
    """Validate and normalize an IPv4 or IPv6 address string."""
    if not raw_ip:
        return None
    candidate = str(raw_ip).strip()
    if not candidate:
        return None
    # Strip brackets and optional port from IPv6 like "[::1]:1234" or IPv4 "1.2.3.4:5678"
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1:candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(candidate)
        # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:192.0.2.1 -> 192.0.2.1)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
            return str(ip_obj.ipv4_mapped)
        return str(ip_obj)
    except ValueError:
        return None


def is_private_or_local_ip(ip_str: Optional[str]) -> bool:
    """Return True if the IP is loopback, private RFC1918, link-local, or reserved."""
    norm = _normalize_ip(ip_str)
    if not norm:
        return True
    try:
        ip_obj = ipaddress.ip_address(norm)
        return (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    except ValueError:
        return True


def extract_client_ip(request: Any) -> str:
    """
    Extract the true client IP address from a FastAPI/Starlette Request.
    Checks CDN/proxy headers in priority order and validates each IP.
    """
    headers = getattr(request, "headers", {}) or {}

    # 1. Single-IP proxy/CDN headers (highest trust when behind Cloudflare/Nginx)
    for hdr in ("cf-connecting-ip", "true-client-ip", "x-real-ip"):
        val = headers.get(hdr)
        norm = _normalize_ip(val)
        if norm:
            return norm

    # 2. X-Forwarded-For chain: prefer leftmost public IP, else leftmost valid IP
    xff = headers.get("x-forwarded-for")
    if xff:
        first_valid = None
        for part in str(xff).split(","):
            norm = _normalize_ip(part)
            if not norm:
                continue
            if first_valid is None:
                first_valid = norm
            if not is_private_or_local_ip(norm):
                return norm
        if first_valid:
            return first_valid

    # 3. Direct TCP peer address
    client = getattr(request, "client", None)
    if client and getattr(client, "host", None):
        norm = _normalize_ip(client.host)
        if norm:
            return norm

    return "unknown"


# ─── User-Agent & Bot Detection ──────────────────────────────────
_BOT_REGEX = re.compile(
    r"(bot|crawler|spider|slurp|mediapartners|facebookexternalhit|whatsapp|telegrambot|bingpreview|headlesschrome|lighthouse|pingdom|uptimerobot|curl/|wget/|python-requests|go-http-client|scrapy)",
    re.IGNORECASE,
)


def is_bot_user_agent(user_agent: Optional[str]) -> bool:
    if not user_agent:
        return False
    return bool(_BOT_REGEX.search(user_agent))


def parse_user_agent(user_agent: Optional[str]) -> Tuple[str, str]:
    """
    Return (device_type, short_summary) from a User-Agent string.
    device_type is one of: 'Desktop', 'Mobile', 'Tablet', 'Bot', 'API Client', 'Unknown'.
    """
    if not user_agent or not user_agent.strip():
        return ("Unknown", "Unknown")

    ua = user_agent.strip()
    ua_l = ua.lower()

    if any(k in ua_l for k in ("python-httpx", "python-requests", "curl/", "postmanruntime", "insomnia", "axios/", "node-fetch")):
        return ("API Client", ua[:48])
    if is_bot_user_agent(ua):
        return ("Bot", ua[:48])

    # Device class
    if any(k in ua_l for k in ("ipad", "tablet", "playbook", "silk")):
        device_type = "Tablet"
    elif any(k in ua_l for k in ("mobile", "iphone", "ipod", "android", "blackberry", "iemobile")):
        device_type = "Mobile"
    else:
        device_type = "Desktop"

    # Browser
    if "edg/" in ua_l or "edge/" in ua_l:
        browser = "Edge"
    elif "opr/" in ua_l or "opera" in ua_l:
        browser = "Opera"
    elif "chrome/" in ua_l or "crios/" in ua_l:
        browser = "Chrome"
    elif "firefox/" in ua_l or "fxios/" in ua_l:
        browser = "Firefox"
    elif "safari/" in ua_l:
        browser = "Safari"
    else:
        browser = "Browser"

    # OS
    if "windows" in ua_l:
        os_name = "Windows"
    elif "iphone" in ua_l or "ipad" in ua_l or "ios" in ua_l:
        os_name = "iOS"
    elif "mac os x" in ua_l or "macintosh" in ua_l:
        os_name = "macOS"
    elif "android" in ua_l:
        os_name = "Android"
    elif "linux" in ua_l:
        os_name = "Linux"
    else:
        os_name = "Other OS"

    return (device_type, f"{browser} / {os_name}")


def format_location_label(geo: Optional[Dict[str, Any]]) -> str:
    """Format a compact human-readable location string like 'Chennai, Tamil Nadu, IN'."""
    if not geo:
        return "Unknown"
    if geo.get("is_private"):
        return "Local Network"
    parts = []
    city = (geo.get("city") or "").strip()
    region = (geo.get("region") or "").strip()
    cc = (geo.get("country_code") or "").strip()
    country = (geo.get("country") or "").strip()

    if city and city.lower() != "unknown":
        parts.append(city)
    if region and region.lower() != "unknown" and region.lower() != city.lower():
        parts.append(region)
    if cc and cc.lower() not in ("unknown", "xx"):
        parts.append(cc.upper())
    elif country and country.lower() != "unknown":
        parts.append(country)

    return ", ".join(parts) if parts else "Unknown"


def _local_geo_record(ip_str: str) -> Dict[str, Any]:
    return {
        "ip_address": ip_str,
        "country": "Local Network",
        "country_code": "",
        "region": "Private Network",
        "city": "Localhost (Dev)" if ip_str in ("127.0.0.1", "::1") else "Private LAN",
        "latitude": None,
        "longitude": None,
        "timezone": None,
        "isp": "Local / Private",
        "is_private": 1,
    }


def _unknown_geo_record(ip_str: str) -> Dict[str, Any]:
    return {
        "ip_address": ip_str,
        "country": "Unknown",
        "country_code": "",
        "region": "",
        "city": "Unknown",
        "latitude": None,
        "longitude": None,
        "timezone": None,
        "isp": "",
        "is_private": 0,
    }


def _read_geo_from_sqlite(ip_str: str, db_path: str) -> Optional[Dict[str, Any]]:
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT ip_address, country, country_code, region, city, latitude, longitude, timezone, isp, is_private, updated_at
                FROM ip_geo_cache
                WHERE ip_address = ?;
                """,
                (ip_str,),
            )
            row = cur.fetchone()
            if not row:
                return None
            updated_at_str = row["updated_at"]
            if updated_at_str:
                try:
                    dt = datetime.fromisoformat(str(updated_at_str).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - dt).total_seconds()
                    ttl = GEOIP_FAILURE_TTL_SECONDS if (row["country"] == "Unknown") else GEOIP_CACHE_TTL_SECONDS
                    if age > ttl:
                        return None
                except Exception:
                    pass
            return {
                "ip_address": row["ip_address"],
                "country": row["country"] or "Unknown",
                "country_code": row["country_code"] or "",
                "region": row["region"] or "",
                "city": row["city"] or "Unknown",
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "timezone": row["timezone"],
                "isp": row["isp"] or "",
                "is_private": int(row["is_private"] or 0),
            }
        finally:
            conn.close()
    except Exception:
        return None


def _write_geo_to_sqlite(geo: Dict[str, Any], db_path: str) -> None:
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO ip_geo_cache (
                    ip_address, country, country_code, region, city,
                    latitude, longitude, timezone, isp, is_private, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ip_address) DO UPDATE SET
                    country = excluded.country,
                    country_code = excluded.country_code,
                    region = excluded.region,
                    city = excluded.city,
                    latitude = excluded.latitude,
                    longitude = excluded.longitude,
                    timezone = excluded.timezone,
                    isp = excluded.isp,
                    is_private = excluded.is_private,
                    updated_at = excluded.updated_at;
                """,
                (
                    geo["ip_address"],
                    geo.get("country") or "Unknown",
                    geo.get("country_code") or "",
                    geo.get("region") or "",
                    geo.get("city") or "Unknown",
                    geo.get("latitude"),
                    geo.get("longitude"),
                    geo.get("timezone"),
                    geo.get("isp") or "",
                    int(geo.get("is_private") or 0),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[GeoIP] SQLite cache write error: {e}", flush=True)


def _lookup_via_mmdb(ip_str: str) -> Optional[Dict[str, Any]]:
    reader = _get_mmdb_reader()
    if reader is None:
        return None
    try:
        resp = reader.city(ip_str)
        return {
            "ip_address": ip_str,
            "country": resp.country.name or "Unknown",
            "country_code": resp.country.iso_code or "",
            "region": resp.subdivisions.most_specific.name or "",
            "city": resp.city.name or "Unknown",
            "latitude": resp.location.latitude,
            "longitude": resp.location.longitude,
            "timezone": resp.location.time_zone,
            "isp": "",
            "is_private": 0,
        }
    except Exception:
        return None


_ISO_COUNTRY_NAMES = {
    "IN": "India", "US": "United States", "GB": "United Kingdom", "AE": "United Arab Emirates",
    "SG": "Singapore", "AU": "Australia", "CA": "Canada", "DE": "Germany", "FR": "France",
    "NL": "Netherlands", "JP": "Japan", "MY": "Malaysia", "QA": "Qatar", "SA": "Saudi Arabia",
}


def _lookup_via_http(ip_str: str) -> Optional[Dict[str, Any]]:
    if not GEOIP_ENABLED or httpx is None:
        return None

    # Provider 1: ipinfo.io (if token configured, uses HTTPS)
    if IPINFO_TOKEN:
        try:
            url = f"https://ipinfo.io/{ip_str}/json?token={IPINFO_TOKEN}"
            with httpx.Client(timeout=GEOIP_HTTP_TIMEOUT) as client:
                r = client.get(url)
                if r.status_code == 200:
                    data = r.json()
                    if not data.get("bogon"):
                        lat, lon = None, None
                        loc = data.get("loc") or ""
                        if "," in loc:
                            try:
                                lat_s, lon_s = loc.split(",", 1)
                                lat, lon = float(lat_s), float(lon_s)
                            except ValueError:
                                pass
                        cc = (data.get("country") or "").upper()
                        return {
                            "ip_address": ip_str,
                            "country": _ISO_COUNTRY_NAMES.get(cc, cc) or "Unknown",
                            "country_code": cc,
                            "region": data.get("region") or "",
                            "city": data.get("city") or "Unknown",
                            "latitude": lat,
                            "longitude": lon,
                            "timezone": data.get("timezone"),
                            "isp": data.get("org") or "",
                            "is_private": 0,
                        }
        except Exception:
            pass

    # Provider 2: ip-api.com (free tier, rich fields including country name + ISP)
    try:
        url = (
            f"http://ip-api.com/json/{ip_str}"
            "?fields=status,country,countryCode,regionName,city,lat,lon,timezone,isp,org"
        )
        with httpx.Client(timeout=GEOIP_HTTP_TIMEOUT) as client:
            r = client.get(url)
            if r.status_code == 200:
                data = r.json()
                if data.get("status") == "success":
                    return {
                        "ip_address": ip_str,
                        "country": data.get("country") or "Unknown",
                        "country_code": (data.get("countryCode") or "").upper(),
                        "region": data.get("regionName") or "",
                        "city": data.get("city") or "Unknown",
                        "latitude": data.get("lat"),
                        "longitude": data.get("lon"),
                        "timezone": data.get("timezone"),
                        "isp": data.get("isp") or data.get("org") or "",
                        "is_private": 0,
                    }
    except Exception:
        pass

    return None


def resolve_ip_location(
    ip_str: Optional[str],
    db_path: Optional[str] = None,
    redis_client: Any = None,
    allow_network: bool = True,
) -> Dict[str, Any]:
    """
    Resolve an IP address into geographic metadata using multi-tier caching.
    Always returns a valid dict (never raises).
    """
    norm = _normalize_ip(ip_str)
    if not norm:
        return _unknown_geo_record(str(ip_str or "unknown"))

    if is_private_or_local_ip(norm):
        return _local_geo_record(norm)

    now = time.time()

    # Tier 1: In-memory cache
    with _mem_geo_lock:
        cached = _mem_geo_cache.get(norm)
        if cached and cached[0] > now:
            return dict(cached[1])

    # Tier 2: Redis cache (if available)
    if redis_client is not None:
        try:
            raw = redis_client.get(f"geoip:{norm}")
            if raw:
                geo = json.loads(raw)
                with _mem_geo_lock:
                    _mem_geo_cache[norm] = (now + 3600, geo)
                return dict(geo)
        except Exception:
            pass

    # Tier 3: SQLite ip_geo_cache
    if db_path:
        db_geo = _read_geo_from_sqlite(norm, db_path)
        if db_geo:
            ttl = GEOIP_FAILURE_TTL_SECONDS if db_geo.get("country") == "Unknown" else 3600
            with _mem_geo_lock:
                if len(_mem_geo_cache) >= _MAX_MEM_GEO_ENTRIES:
                    _mem_geo_cache.clear()
                _mem_geo_cache[norm] = (now + ttl, db_geo)
            return dict(db_geo)

    # Tier 4: Local MaxMind DB
    geo = _lookup_via_mmdb(norm)

    # Tier 5: HTTP Geo-IP API fallback
    if geo is None and allow_network:
        geo = _lookup_via_http(norm)

    if geo is None:
        geo = _unknown_geo_record(norm)
        mem_ttl = GEOIP_FAILURE_TTL_SECONDS
    else:
        mem_ttl = 3600

    # Populate caches
    with _mem_geo_lock:
        if len(_mem_geo_cache) >= _MAX_MEM_GEO_ENTRIES:
            _mem_geo_cache.clear()
        _mem_geo_cache[norm] = (now + mem_ttl, geo)

    if redis_client is not None and geo.get("country") != "Unknown":
        try:
            redis_client.set(f"geoip:{norm}", json.dumps(geo), ex=GEOIP_CACHE_TTL_SECONDS)
        except Exception:
            pass

    if db_path:
        _write_geo_to_sqlite(geo, db_path)

    return dict(geo)


def should_record_heartbeat(user_email: str, ip_address: str, window_seconds: int = 300) -> bool:
    """Return True at most once per window_seconds for a given (user, ip) pair."""
    key = f"{user_email.lower()}|{ip_address}"
    now = time.time()
    with _throttle_lock:
        last = _heartbeat_cache.get(key, 0.0)
        if now - last < window_seconds:
            return False
        if len(_heartbeat_cache) > 10000:
            cutoff = now - window_seconds
            stale = [k for k, v in _heartbeat_cache.items() if v < cutoff]
            for k in stale:
                _heartbeat_cache.pop(k, None)
        _heartbeat_cache[key] = now
        return True


def should_record_pageview(visitor_key: str, path: str, window_seconds: int = 300) -> bool:
    """Deduplicate identical (visitor/ip, path) page views within window_seconds."""
    key = f"{visitor_key}|{path}"
    now = time.time()
    with _throttle_lock:
        last = _pageview_cache.get(key, 0.0)
        if now - last < window_seconds:
            return False
        if len(_pageview_cache) > 20000:
            cutoff = now - window_seconds
            stale = [k for k, v in _pageview_cache.items() if v < cutoff]
            for k in stale:
                _pageview_cache.pop(k, None)
        _pageview_cache[key] = now
        return True


def record_access_event_sync(
    db_path: str,
    event_type: str,
    ip_address: str,
    user_email: Optional[str] = None,
    visitor_id: Optional[str] = None,
    is_authenticated: bool = False,
    user_agent: Optional[str] = None,
    path: Optional[str] = None,
    referrer: Optional[str] = None,
    redis_client: Any = None,
    update_user_last_login: bool = False,
    update_user_signup: bool = False,
    update_user_last_seen: bool = False,
    check_new_country: bool = False,
) -> Dict[str, Any]:
    """
    Resolve IP geolocation, insert an event into `user_access_logs`,
    and optionally update summary columns on `users`.
    """
    geo = resolve_ip_location(ip_address, db_path=db_path, redis_client=redis_client)
    location_label = format_location_label(geo)
    device_type, ua_summary = parse_user_agent(user_agent)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        tenant_id = None
        prev_country = None

        if user_email:
            cur.execute(
                "SELECT tenant_id, last_login_location FROM users WHERE LOWER(email) = LOWER(?);",
                (user_email,),
            )
            u_row = cur.fetchone()
            if u_row:
                tenant_id = u_row["tenant_id"]
                if check_new_country and not geo.get("is_private") and geo.get("country") not in (None, "", "Unknown", "Local"):
                    cur.execute(
                        """
                        SELECT country FROM user_access_logs
                        WHERE LOWER(user_email) = LOWER(?) AND event_type = 'login'
                          AND country IS NOT NULL AND country NOT IN ('Unknown', 'Local', '')
                        ORDER BY created_at DESC LIMIT 1;
                        """,
                        (user_email,),
                    )
                    prev_row = cur.fetchone()
                    if prev_row and prev_row["country"] and prev_row["country"] != geo.get("country"):
                        prev_country = prev_row["country"]

        cur.execute(
            """
            INSERT INTO user_access_logs (
                user_email, visitor_id, is_authenticated, tenant_id, event_type,
                ip_address, country, country_code, region, city,
                latitude, longitude, isp, user_agent, device_type, path, referrer, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                user_email.lower() if user_email else None,
                visitor_id,
                1 if is_authenticated else 0,
                tenant_id,
                event_type,
                geo["ip_address"],
                geo.get("country") or "Unknown",
                geo.get("country_code") or "",
                geo.get("region") or "",
                geo.get("city") or "Unknown",
                geo.get("latitude"),
                geo.get("longitude"),
                geo.get("isp") or "",
                ua_summary[:180],
                device_type,
                (path or "")[:255],
                (referrer or "")[:255],
                now_iso,
            ),
        )

        if user_email:
            if update_user_signup:
                cur.execute(
                    """
                    UPDATE users
                    SET signup_ip = ?, signup_location = ?, last_seen_at = ?
                    WHERE LOWER(email) = LOWER(?);
                    """,
                    (geo["ip_address"], location_label, now_iso, user_email),
                )
            if update_user_last_login:
                cur.execute(
                    """
                    UPDATE users
                    SET last_login_ip = ?, last_login_location = ?, last_seen_at = ?
                    WHERE LOWER(email) = LOWER(?);
                    """,
                    (geo["ip_address"], location_label, now_iso, user_email),
                )
            elif update_user_last_seen:
                cur.execute(
                    """
                    UPDATE users
                    SET last_login_ip = COALESCE(NULLIF(?, 'unknown'), last_login_ip),
                        last_login_location = CASE WHEN ? != 'Unknown' THEN ? ELSE last_login_location END,
                        last_seen_at = ?
                    WHERE LOWER(email) = LOWER(?);
                    """,
                    (geo["ip_address"], location_label, location_label, now_iso, user_email),
                )

        conn.commit()

        # Log security anomaly if user logged in from a brand-new country
        if prev_country and user_email:
            try:
                from app.core.logging import log_security_event
                log_security_event(
                    "login_new_country",
                    "WARNING",
                    actor=user_email,
                    ip=geo["ip_address"],
                    detail=f"Login from new country {geo.get('country')} (previous: {prev_country})",
                    meta={"city": geo.get("city"), "region": geo.get("region"), "isp": geo.get("isp")},
                )
            except Exception:
                pass
    except Exception as e:
        print(f"[GeoIP] Error recording access event ({event_type}): {e}", flush=True)
    finally:
        conn.close()

    return {**geo, "location_label": location_label, "device_type": device_type}


def record_access_event_async(**kwargs) -> None:
    """Fire-and-forget background wrapper around record_access_event_sync."""
    try:
        _tracking_executor.submit(record_access_event_sync, **kwargs)
    except Exception as e:
        print(f"[GeoIP] Failed to submit async tracking job: {e}", flush=True)

