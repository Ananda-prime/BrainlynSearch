import os
import re
import json
import datetime
import difflib
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import urlparse
import psycopg2
from psycopg2.extras import RealDictCursor

# Safe allowlist mapping ALL 36 Indian States & UTs -> voter_records table names
# Future-proof: as soon as any new state table is added to voter_records.*, it activates automatically!
VOTER_STATE_TABLE_MAP: Dict[str, Tuple[str, str]] = {
    "andaman and nicobar islands": ("andaman_and_nicobar_islands", "Andaman and Nicobar Islands"),
    "andamanandnicobarislands": ("andaman_and_nicobar_islands", "Andaman and Nicobar Islands"),
    "an": ("andaman_and_nicobar_islands", "Andaman and Nicobar Islands"),
    "andhra pradesh": ("andhra_pradesh", "Andhra Pradesh"),
    "andhrapradesh": ("andhra_pradesh", "Andhra Pradesh"),
    "ap": ("andhra_pradesh", "Andhra Pradesh"),
    "arunachal pradesh": ("arunachal_pradesh", "Arunachal Pradesh"),
    "arunachalpradesh": ("arunachal_pradesh", "Arunachal Pradesh"),
    "ar": ("arunachal_pradesh", "Arunachal Pradesh"),
    "assam": ("assam", "Assam"),
    "as": ("assam", "Assam"),
    "bihar": ("bihar", "Bihar"),
    "br": ("bihar", "Bihar"),
    "chandigarh": ("chandigarh", "Chandigarh"),
    "ch": ("chandigarh", "Chandigarh"),
    "chhattisgarh": ("chhattisgarh", "Chhattisgarh"),
    "cg": ("chhattisgarh", "Chhattisgarh"),
    "ct": ("chhattisgarh", "Chhattisgarh"),
    "dadra and nagar haveli and daman and diu": ("dadra_and_nagar_haveli_and_daman_and_diu", "Dadra and Nagar Haveli and Daman and Diu"),
    "dn": ("dadra_and_nagar_haveli_and_daman_and_diu", "Dadra and Nagar Haveli and Daman and Diu"),
    "dd": ("dadra_and_nagar_haveli_and_daman_and_diu", "Dadra and Nagar Haveli and Daman and Diu"),
    "delhi": ("delhi", "Delhi"),
    "dl": ("delhi", "Delhi"),
    "nct of delhi": ("delhi", "Delhi"),
    "new delhi": ("delhi", "Delhi"),
    "goa": ("goa", "Goa"),
    "ga": ("goa", "Goa"),
    "gujarat": ("gujarat", "Gujarat"),
    "gj": ("gujarat", "Gujarat"),
    "haryana": ("haryana", "Haryana"),
    "hr": ("haryana", "Haryana"),
    "himachal pradesh": ("himachal_pradesh", "Himachal Pradesh"),
    "himachalpradesh": ("himachal_pradesh", "Himachal Pradesh"),
    "hp": ("himachal_pradesh", "Himachal Pradesh"),
    "jammu and kashmir": ("jammu_and_kashmir", "Jammu and Kashmir"),
    "jammuandkashmir": ("jammu_and_kashmir", "Jammu and Kashmir"),
    "jk": ("jammu_and_kashmir", "Jammu and Kashmir"),
    "jharkhand": ("jharkhand", "Jharkhand"),
    "jh": ("jharkhand", "Jharkhand"),
    "karnataka": ("karnataka", "Karnataka"),
    "ka": ("karnataka", "Karnataka"),
    "kerala": ("kerala", "Kerala"),
    "kl": ("kerala", "Kerala"),
    "ladakh": ("ladakh", "Ladakh"),
    "la": ("ladakh", "Ladakh"),
    "lakshadweep": ("lakshadweep", "Lakshadweep"),
    "ld": ("lakshadweep", "Lakshadweep"),
    "madhya pradesh": ("madhya_pradesh", "Madhya Pradesh"),
    "madhyapradesh": ("madhya_pradesh", "Madhya Pradesh"),
    "mp": ("madhya_pradesh", "Madhya Pradesh"),
    "maharashtra": ("maharashtra", "Maharashtra"),
    "mh": ("maharashtra", "Maharashtra"),
    "manipur": ("manipur", "Manipur"),
    "mn": ("manipur", "Manipur"),
    "meghalaya": ("meghalaya", "Meghalaya"),
    "ml": ("meghalaya", "Meghalaya"),
    "mizoram": ("mizoram", "Mizoram"),
    "mz": ("mizoram", "Mizoram"),
    "nagaland": ("nagaland", "Nagaland"),
    "nl": ("nagaland", "Nagaland"),
    "odisha": ("odisha", "Odisha"),
    "orissa": ("odisha", "Odisha"),
    "od": ("odisha", "Odisha"),
    "or": ("odisha", "Odisha"),
    "puducherry": ("puducherry", "Puducherry"),
    "pondicherry": ("puducherry", "Puducherry"),
    "py": ("puducherry", "Puducherry"),
    "punjab": ("punjab", "Punjab"),
    "pb": ("punjab", "Punjab"),
    "rajasthan": ("rajasthan", "Rajasthan"),
    "rj": ("rajasthan", "Rajasthan"),
    "sikkim": ("sikkim", "Sikkim"),
    "sk": ("sikkim", "Sikkim"),
    "tamil nadu": ("tamil_nadu", "Tamil Nadu"),
    "tamilnadu": ("tamil_nadu", "Tamil Nadu"),
    "tn": ("tamil_nadu", "Tamil Nadu"),
    "telangana": ("telangana", "Telangana"),
    "ts": ("telangana", "Telangana"),
    "tg": ("telangana", "Telangana"),
    "tripura": ("tripura", "Tripura"),
    "tr": ("tripura", "Tripura"),
    "uttar pradesh": ("uttar_pradesh", "Uttar Pradesh"),
    "uttarpradesh": ("uttar_pradesh", "Uttar Pradesh"),
    "up": ("uttar_pradesh", "Uttar Pradesh"),
    "uttarakhand": ("uttarakhand", "Uttarakhand"),
    "uk": ("uttarakhand", "Uttarakhand"),
    "ut": ("uttarakhand", "Uttarakhand"),
    "west bengal": ("west_bengal", "West Bengal"),
    "westbengal": ("west_bengal", "West Bengal"),
    "wb": ("west_bengal", "West Bengal"),
}

# Ordered list of populated voter tables for cross-state EPIC lookups (most populous first)
POPULATED_VOTER_TABLES: List[Tuple[str, str]] = [
    ("delhi", "Delhi"),
    ("manipur", "Manipur"),
    ("meghalaya", "Meghalaya"),
    ("nagaland", "Nagaland"),
    ("arunachal_pradesh", "Arunachal Pradesh"),
    ("mizoram", "Mizoram"),
    ("sikkim", "Sikkim"),
    ("ladakh", "Ladakh"),
    ("lakshadweep", "Lakshadweep"),
]

# Delhi judicial complex -> district aliases for high-accuracy district matching
DISTRICT_ALIASES: Dict[str, List[str]] = {
    "central": ["central", "tis hazari", "thc", "karol bagh", "pahar ganj", "daryaganj"],
    "new delhi": ["new delhi", "patiala house", "phc", "chanakyapuri", "connaught"],
    "north west": ["north west", "north-west", "northwest", "rohini", "rhc"],
    "north": ["north", "rohini", "tis hazari"],
    "south": ["south", "saket", "hauz khas", "mehrauli"],
    "south east": ["south east", "south-east", "southeast", "saket", "kalkaji"],
    "south west": ["south west", "south-west", "southwest", "dwarka", "najafgarh"],
    "east": ["east", "karkardooma", "kkd", "mayur vihar"],
    "north east": ["north east", "north-east", "northeast", "karkardooma", "kkd", "seelampur"],
    "shahdara": ["shahdara", "karkardooma", "kkd"],
    "west": ["west", "tis hazari", "thc", "janakpuri", "rajouri"],
}

CORPORATE_PATTERNS = re.compile(
    r"\b(pvt\.?\s*ltd\.?|private\s+limited|limited|ltd\.?|llp|m/s\.?|enterprises|finance|bank|capital|services|industries|corporation|corp\.?|builders|estates|infra|associates|traders|polymers|solutions|technologies|company)\b",
    re.IGNORECASE,
)

VS_SPLIT_PATTERN = re.compile(
    r"\bversus\b|\bv\.?\s*s\.?\b|\bv\s*/\s*s\b|\bvs\.?\b|\bv\.",
    re.IGNORECASE,
)


def _norm_text(s: Optional[str]) -> str:
    """Case-insensitive normalization: strips punctuation/dots/hyphens and collapses all whitespace."""
    if not s:
        return ""
    cleaned = re.sub(r"[.\-_/,:;()]+", " ", str(s).lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _compact_text(s: Optional[str]) -> str:
    """Alphanumeric-only lowercase form for spacing-agnostic matching (e.g. 'Pahar Ganj' == 'paharganj')."""
    if not s:
        return ""
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def _get_voter_db_url() -> Optional[str]:
    return os.getenv("VOTER_DATABASE_URL") or os.getenv("DATABASE_URL")


def get_voter_db_connection(timeout_sec: int = 4):
    """Opens a short-timeout connection to the voter PostgreSQL database."""
    conn_str = _get_voter_db_url()
    if not conn_str:
        return None
    if conn_str.startswith("postgres://"):
        conn_str = conn_str.replace("postgres://", "postgresql://", 1)
    try:
        url = urlparse(conn_str)
        return psycopg2.connect(
            user=url.username,
            password=url.password,
            host=url.hostname,
            port=url.port or 5432,
            database=url.path.lstrip("/"),
            sslmode="require",
            connect_timeout=timeout_sec,
        )
    except Exception as e:
        print(f"[Voter Matcher] DB connection unavailable: {e}")
        return None


def resolve_voter_table(state: Optional[str]) -> Optional[Tuple[str, str]]:
    """Resolves a user state string to a safe (table_name, display_state) tuple."""
    if not state or not state.strip():
        return None
    key = re.sub(r"\s+", " ", state.strip().lower())
    if key in VOTER_STATE_TABLE_MAP:
        return VOTER_STATE_TABLE_MAP[key]
    compact = key.replace(" ", "")
    if compact in VOTER_STATE_TABLE_MAP:
        return VOTER_STATE_TABLE_MAP[compact]
    return None


def clean_police_station(raw_ps: Optional[str]) -> str:
    """Cleans OCR noise from electoral roll police_station strings."""
    if not raw_ps:
        return ""
    s = str(raw_ps).strip()
    # Strip trailing "Tahsil : ..." or "Mandal" bleed
    s = re.split(r"\btahsil\b|\btehsil\b|\bmandal\b", s, flags=re.IGNORECASE)[0]
    # Strip leading serial prefixes like "3-", "4-"
    s = re.sub(r"^\d+\s*[-.)]\s*", "", s)
    # Strip "POLICE STATION", "P.S.", "PS"
    s = re.sub(r"\b(police\s+station|p\.?\s*s\.?)\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" ,.-:")
    # If it looks like a full apartment address (>45 chars), don't treat as clean PS name
    if len(s) > 45:
        return ""
    if s.lower() in ("block", "none", "na", "n/a", "nil"):
        return ""
    return s


def _normalize_voter_row(row: Dict[str, Any], state_display: str) -> Dict[str, Any]:
    """Converts a raw voter_records DB row into a clean, API-safe voter profile."""
    age_val = row.get("age")
    try:
        age_int = int(age_val) if age_val is not None else None
    except (ValueError, TypeError):
        age_int = None

    current_year = datetime.date.today().year
    est_birth_year = (current_year - age_int) if (age_int and 18 <= age_int <= 110) else None
    raw_ps = row.get("police_station") or ""
    clean_ps = clean_police_station(raw_ps)
    relation_name = (
        row.get("fathers_name")
        or row.get("husbands_name")
        or row.get("mothers_name")
        or row.get("others_name")
        or ""
    )

    return {
        "voter_id": (row.get("voter_id") or "").strip(),
        "name": (row.get("name") or "").strip(),
        "age": age_int,
        "est_birth_year": est_birth_year,
        "gender": (row.get("gender") or "").strip(),
        "fathers_name": (row.get("fathers_name") or "").strip(),
        "husbands_name": (row.get("husbands_name") or "").strip(),
        "relation_name": relation_name.strip(),
        "house_number": (row.get("house_number") or "").strip(),
        "area": (row.get("area") or "").strip(),
        "post_office": (row.get("post_office") or "").strip(),
        "police_station": clean_ps or raw_ps.strip()[:45],
        "police_station_clean": clean_ps,
        "district": (row.get("district") or "").strip(),
        "pin_code": (row.get("pin_code") or "").strip(),
        "state": state_display,
        "assembly_constituency": (row.get("assembly_constituency") or "").strip(),
        "source": "voter_records",
    }


_EXISTING_VOTER_TABLES_CACHE: Optional[set] = None


def _get_existing_voter_tables(conn) -> set:
    """Caches the actual tables present in voter_records schema so missing states never log SQL errors."""
    global _EXISTING_VOTER_TABLES_CACHE
    if _EXISTING_VOTER_TABLES_CACHE is not None:
        return _EXISTING_VOTER_TABLES_CACHE
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'voter_records';"
            )
            _EXISTING_VOTER_TABLES_CACHE = {r[0] for r in cur.fetchall()}
            return _EXISTING_VOTER_TABLES_CACHE
    except Exception:
        return set()


def lookup_voter_by_epic(voter_id: str, state: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fast indexed lookup by EPIC/Voter ID (<100ms)."""
    if not voter_id or len(voter_id.strip()) < 4:
        return None
    epic = voter_id.strip().upper()
    conn = get_voter_db_connection()
    if not conn:
        return None

    try:
        tables_to_check: List[Tuple[str, str]] = []
        resolved = resolve_voter_table(state)
        if resolved:
            tables_to_check.append(resolved)
        else:
            tables_to_check = POPULATED_VOTER_TABLES

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            for tbl, state_display in tables_to_check:
                try:
                    cur.execute(
                        f"""
                        SELECT voter_id, name, age, gender, fathers_name, husbands_name,
                               mothers_name, others_name, house_number, area, post_office,
                               police_station, district, pin_code, assembly_constituency
                        FROM voter_records.{tbl}
                        WHERE voter_id = %s
                        LIMIT 1;
                        """,
                        (epic,),
                    )
                    row = cur.fetchone()
                    if row:
                        return _normalize_voter_row(dict(row), state_display)
                except Exception:
                    conn.rollback()
                    continue
        return None
    finally:
        conn.close()


def search_voter_profiles(
    name: Optional[str] = None,
    state: Optional[str] = None,
    district: Optional[str] = None,
    voter_id: Optional[str] = None,
    father_name: Optional[str] = None,
    age: Optional[int] = None,
    location_hint: Optional[str] = None,
    limit: int = 8,
) -> Dict[str, Any]:
    """
    Searches voter_records for candidate citizen profiles using indexed queries.
    Gracefully reports whether the requested state is covered in voter_records.
    """
    # 1. Direct EPIC lookup if provided
    if voter_id and voter_id.strip():
        epic_match = lookup_voter_by_epic(voter_id.strip(), state=state)
        if epic_match:
            return {
                "success": True,
                "state_covered": True,
                "matched_by": "epic",
                "candidates": [epic_match],
                "total": 1,
            }
        # If EPIC was explicitly supplied but not found, return clean empty result
        if not name or not name.strip():
            return {
                "success": True,
                "state_covered": bool(resolve_voter_table(state)) if state else True,
                "matched_by": "epic",
                "candidates": [],
                "total": 0,
            }

    if not name or len(name.strip()) < 2:
        return {"success": True, "state_covered": False, "candidates": [], "total": 0}

    state_clean = (state or "").strip().lower()
    is_all_states = (not state_clean) or state_clean in ("all", "all states", "all india")

    resolved = None if is_all_states else resolve_voter_table(state)
    if not is_all_states and not resolved:
        return {
            "success": True,
            "state_covered": False,
            "message": f"Voter records are currently not available for '{state}'; using court-only search.",
            "candidates": [],
            "total": 0,
        }

    conn = get_voter_db_connection()
    if not conn:
        return {
            "success": False,
            "state_covered": True,
            "message": "Voter database temporarily unreachable.",
            "candidates": [],
            "total": 0,
        }

    clean_name = re.sub(r"\s+", " ", re.sub(r"[.\-_]+", " ", name.strip())).strip().upper()
    title_name = clean_name.title()
    name_tokens = [t for t in re.findall(r"[A-Z0-9]+", clean_name) if t]
    wildcard_name = "%" + "%".join(name_tokens) + "%" if name_tokens else f"%{clean_name}%"

    clean_district = _norm_text(district)
    compact_district = _compact_text(district)
    clean_father = _norm_text(father_name)
    compact_father = _compact_text(father_name)
    clean_loc = _norm_text(location_hint)
    compact_loc = _compact_text(location_hint)

    try:
        existing_tables = _get_existing_voter_tables(conn)
        if not existing_tables:
            return {"success": True, "state_covered": False, "candidates": [], "total": 0}

        # Build list of (table_name, state_display) to search
        if is_all_states:
            # Known populated tables first, then any newly added state tables in voter_records.*
            tbl_to_display = {t: d for _, (t, d) in VOTER_STATE_TABLE_MAP.items()}
            ordered_targets: List[Tuple[str, str]] = []
            seen_tbls = set()
            for t, d in POPULATED_VOTER_TABLES:
                if t in existing_tables and t not in seen_tbls:
                    ordered_targets.append((t, d))
                    seen_tbls.add(t)
            for t in sorted(existing_tables):
                if t not in seen_tbls and re.match(r"^[a-z0-9_]+$", t):
                    ordered_targets.append((t, tbl_to_display.get(t, t.replace("_", " ").title())))
                    seen_tbls.add(t)
        else:
            tbl, state_display = resolved
            if tbl not in existing_tables:
                return {"success": True, "state_covered": False, "candidates": [], "total": 0}
            ordered_targets = [(tbl, state_display)]

        profiles: List[Dict[str, Any]] = []
        per_tbl_limit = 50 if is_all_states else 150

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            for tbl, state_display in ordered_targets:
                base_select = f"""
                    SELECT voter_id, name, age, gender, fathers_name, husbands_name,
                           mothers_name, others_name, house_number, area, post_office,
                           police_station, district, pin_code, assembly_constituency
                    FROM voter_records.{tbl}
                """
                # 1. Push ALL user clues (father, age ±3, pin/PS, district) directly into SQL WHERE
                sql_where = ["name IN (%s, %s)"]
                sql_params: List[Any] = [clean_name, title_name]

                if clean_district:
                    sql_where.append("UPPER(district) LIKE %s")
                    sql_params.append(f"%{clean_district.upper()}%")

                if clean_father:
                    f_tokens = [t for t in re.findall(r"[a-z]+", clean_father) if len(t) >= 2]
                    if f_tokens:
                        f_pat = f"%{'%'.join(f_tokens)}%"
                        sql_where.append("(UPPER(COALESCE(fathers_name, '')) LIKE %s OR UPPER(COALESCE(husbands_name, '')) LIKE %s OR UPPER(COALESCE(mothers_name, '')) LIKE %s)")
                        sql_params.extend([f_pat.upper(), f_pat.upper(), f_pat.upper()])

                if age is not None:
                    sql_where.append("age BETWEEN %s AND %s")
                    sql_params.extend([max(18, int(age) - 3), int(age) + 3])

                if clean_loc:
                    loc_pat = f"%{clean_loc.upper()}%"
                    sql_where.append("(UPPER(COALESCE(pin_code, '')) LIKE %s OR UPPER(COALESCE(police_station, '')) LIKE %s OR UPPER(COALESCE(area, '')) LIKE %s)")
                    sql_params.extend([loc_pat, loc_pat, loc_pat])

                cur.execute(f"{base_select} WHERE {' AND '.join(sql_where)} LIMIT {per_tbl_limit};", tuple(sql_params))
                rows = cur.fetchall()

                # 2. Progressive relaxation: try name + father only across the state
                if not rows and clean_father:
                    f_first = re.findall(r"[a-z]+", clean_father)
                    if f_first:
                        f_pat = f"%{f_first[0].upper()}%"
                        cur.execute(
                            f"{base_select} WHERE name IN (%s, %s) AND (UPPER(COALESCE(fathers_name, '')) LIKE %s OR UPPER(COALESCE(husbands_name, '')) LIKE %s) LIMIT {per_tbl_limit};",
                            (clean_name, title_name, f_pat, f_pat),
                        )
                        rows = cur.fetchall()

                # 3. Single-state fallback: name alone or wildcard variant
                if not rows and not is_all_states and len(sql_where) > 1:
                    cur.execute(
                        f"{base_select} WHERE name IN (%s, %s) LIMIT {per_tbl_limit};",
                        (clean_name, title_name),
                    )
                    rows = cur.fetchall()

                if not rows and not is_all_states and len(clean_name) >= 3:
                    cur.execute(
                        f"{base_select} WHERE name ILIKE %s LIMIT 100;",
                        (wildcard_name,),
                    )
                    rows = cur.fetchall()

                # In All-States mode with clues, also try wildcard name + father if exact name had 0 hits
                if not rows and is_all_states and clean_father and len(clean_name) >= 3:
                    f_first = re.findall(r"[a-z]+", clean_father)
                    if f_first:
                        f_pat = f"%{f_first[0].upper()}%"
                        cur.execute(
                            f"{base_select} WHERE name ILIKE %s AND (UPPER(COALESCE(fathers_name, '')) LIKE %s OR UPPER(COALESCE(husbands_name, '')) LIKE %s) LIMIT 40;",
                            (wildcard_name, f_pat, f_pat),
                        )
                        rows = cur.fetchall()

                if rows:
                    profiles.extend(_normalize_voter_row(dict(r), state_display) for r in rows)

        # Score and rank voter candidates against optional user hints (case & spacing agnostic)
        scored_profiles: List[Tuple[float, Dict[str, Any]]] = []
        for p in profiles:
            rank_score = 50.0
            rel_norm = _norm_text(f"{p['fathers_name']} {p['husbands_name']} {p['relation_name']}")
            rel_compact = _compact_text(rel_norm)
            loc_norm = _norm_text(f"{p['pin_code']} {p['police_station']} {p['area']} {p['district']}")
            loc_compact = _compact_text(loc_norm)

            if clean_father:
                if clean_father in rel_norm or (compact_father and compact_father in rel_compact):
                    rank_score += 35.0
                else:
                    sim = difflib.SequenceMatcher(None, clean_father, _norm_text(p["relation_name"])).ratio()
                    if sim >= 0.72:
                        rank_score += round(sim * 30.0, 1)
                    else:
                        rank_score -= 15.0

            if age is not None and p.get("age") is not None:
                diff = abs(int(age) - int(p["age"]))
                if diff == 0:
                    rank_score += 20.0
                elif diff <= 2:
                    rank_score += 14.0
                elif diff <= 5:
                    rank_score += 6.0
                else:
                    rank_score -= min(25.0, diff * 1.5)

            if clean_loc:
                if clean_loc in loc_norm or (compact_loc and compact_loc in loc_compact):
                    rank_score += 20.0
                else:
                    rank_score -= 5.0

            p_dist_norm = _norm_text(p.get("district"))
            p_dist_compact = _compact_text(p.get("district"))
            if clean_district and (clean_district in p_dist_norm or (compact_district and compact_district in p_dist_compact)):
                rank_score += 10.0

            p["candidate_match_score"] = round(max(0.0, min(100.0, rank_score)), 1)
            scored_profiles.append((rank_score, p))

        scored_profiles.sort(key=lambda x: x[0], reverse=True)
        top_candidates = [p for _, p in scored_profiles[:limit]]

        return {
            "success": True,
            "state_covered": True,
            "matched_by": "name",
            "candidates": top_candidates,
            "total": len(profiles),
        }
    except Exception as e:
        print(f"[Voter Matcher] Search error: {e}")
        return {"success": False, "state_covered": True, "candidates": [], "total": 0}
    finally:
        conn.close()


def _extract_case_year(rec: Dict[str, Any]) -> Optional[int]:
    """Extracts 4-digit registration/filing year from ES, Postgres, or live eCourts record."""
    for key in ("year", "registration_date", "date_of_registration", "filing_date"):
        val = rec.get(key)
        if not val:
            continue
        m = re.search(r"\b(19[5-9]\d|20[0-3]\d)\b", str(val))
        if m:
            return int(m.group(1))
    # Fallback: last 4 digits of CNR (e.g. DLCT050000952019 -> 2019)
    cnr = str(rec.get("cnr") or "")
    if len(cnr) >= 4 and cnr[-4:].isdigit():
        yr = int(cnr[-4:])
        if 1950 <= yr <= 2035:
            return yr
    return None


def _extract_individual_parties(rec: Dict[str, Any]) -> List[str]:
    """
    Splits a court record's parties into individual names to prevent cross-party false positives
    (e.g. 'AMIT SUNEJA Vs ASHWANI KUMAR SHARMA' matching 'AMIT SHARMA').
    Works for both live eCourts records (petitioners/respondents lists) and DB party_name strings.
    """
    parties: List[str] = []
    for list_key in ("petitioners", "respondents"):
        val = rec.get(list_key)
        if isinstance(val, list):
            for item in val:
                if item and str(item).strip():
                    parties.append(str(item).strip())

    if not parties:
        for str_key in ("petitioner", "respondent"):
            val = rec.get(str_key)
            if val and str(val).strip() and str(val).strip().lower() != "unknown":
                for p in re.split(r"[,;]+", str(val)):
                    if p.strip():
                        parties.append(p.strip())

    if not parties:
        raw_party = str(rec.get("party_name") or "")
        for side in VS_SPLIT_PATTERN.split(raw_party):
            for p in re.split(r"[,;]+", side):
                cleaned = p.strip()
                if cleaned:
                    parties.append(cleaned)

    return parties


def _score_party_name_against_query(target_name: str, party_text: str) -> Tuple[float, bool]:
    """
    Returns (similarity_0_to_100, is_corporate_entity) for a single party entry.
    Handles case variations, extra/missing spaces, dots/initials (e.g. 'Parthasarthi Dey' == 'Partha Sarthi Dey',
    'A.K. Sharma' == 'AK Sharma', 'AMIT  SHARMA' == 'amit sharma').
    """
    q = _norm_text(target_name)
    p = _norm_text(party_text)
    if not q or not p:
        return 0.0, False

    is_corp = bool(CORPORATE_PATTERNS.search(party_text))

    if q == p:
        return 100.0, is_corp

    q_compact = _compact_text(q)
    p_compact = _compact_text(p)
    if q_compact and q_compact == p_compact:
        return 100.0, is_corp

    if re.search(rf"\b{re.escape(q)}\b", p):
        return 96.0, is_corp

    if len(q_compact) >= 5 and q_compact in p_compact:
        return 95.0, is_corp

    q_tokens = [t for t in re.findall(r"[a-z]+", q) if len(t) > 1]
    p_tokens = [t for t in re.findall(r"[a-z]+", p) if len(t) > 1]
    if not q_tokens or not p_tokens:
        return 0.0, is_corp

    q_set = set(q_tokens)
    p_set = set(p_tokens)
    if q_set.issubset(p_set):
        return 92.0, is_corp

    overlap = q_set.intersection(p_set)
    if len(q_tokens) >= 2 and len(overlap) < len(q_tokens):
        # Partial token match (e.g. only 'AMIT' matched in 'AMIT SUNEJA') -> low score
        ratio = difflib.SequenceMatcher(None, q, p).ratio() * 100.0
        return round(min(ratio, 62.0), 1), is_corp

    ratio = difflib.SequenceMatcher(None, q, p).ratio() * 100.0
    return round(ratio, 1), is_corp


def _districts_match(voter_district: str, court_district: str, court_establishment: str) -> bool:
    """
    Checks whether voter district aligns with court district (case, hyphen & spacing agnostic).
    If court_district is explicitly present (e.g. 'West' vs 'Central'), compare district names strictly
    so adjacent districts sharing a court complex (like West & Central at Tis Hazari) do not collide.
    Only fall back to judicial-complex aliases when court_district is blank/missing.
    """
    if not voter_district:
        return False
    vd = _norm_text(voter_district)
    vd_compact = _compact_text(vd)
    cd = _norm_text(court_district)
    cd_compact = _compact_text(cd)

    if cd:
        # Strict normalized comparison when court explicitly names a district
        if cd == vd or cd_compact == vd_compact or re.search(rf"\b{re.escape(vd)}\b", cd):
            # Guard against 'north' matching 'north west' or 'south' matching 'south east'
            if vd in ("north", "south", "east", "west") and cd != vd:
                return False
            return True
        return False

    # Fallback: court_district is empty -> inspect establishment / court_name using aliases
    est = _norm_text(court_establishment)
    est_compact = _compact_text(est)
    if not est:
        return False
    if re.search(rf"\b{re.escape(vd)}\b", est) or (len(vd_compact) >= 5 and vd_compact in est_compact):
        return True
    for alias in DISTRICT_ALIASES.get(vd, []):
        if re.search(rf"\b{re.escape(alias)}\b", est):
            return True
    return False


def build_synthetic_voter_profile(
    name: Optional[str],
    state: Optional[str] = None,
    district: Optional[str] = None,
    father_name: Optional[str] = None,
    age: Optional[int] = None,
    location_hint: Optional[str] = None,
    voter_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Creates an identity anchor profile from manual user inputs when no voter DB row
    is selected (e.g. for states not yet in voter_records). Ensures Age, Father's Name,
    District, and Police Station scoring still work nationwide.
    """
    has_identity_clue = any([father_name, age is not None, location_hint, voter_id])
    if not has_identity_clue:
        return None

    current_year = datetime.date.today().year
    age_int = int(age) if age is not None else None
    loc_str = (location_hint or "").strip()
    is_pin = bool(re.fullmatch(r"\d{6}", loc_str))

    return {
        "voter_id": (voter_id or "").strip().upper(),
        "name": (name or "").strip(),
        "age": age_int,
        "est_birth_year": (current_year - age_int) if (age_int and 18 <= age_int <= 110) else None,
        "fathers_name": (father_name or "").strip(),
        "husbands_name": "",
        "relation_name": (father_name or "").strip(),
        "district": (district or "").strip(),
        "state": (state or "").strip(),
        "pin_code": loc_str if is_pin else "",
        "police_station": "" if is_pin else loc_str,
        "police_station_clean": "" if is_pin else clean_police_station(loc_str),
        "area": "" if is_pin else loc_str,
        "source": "user_input",
    }


def score_court_record_against_voter(
    rec: Dict[str, Any],
    voter: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Applies the 4-stage identity-anchored verification logic to any court record
    (local ES/Postgres OR live eCourts record):
      1. Party-level Vs-split (kills cross-party false positives like 'AMIT SUNEJA vs ASHWANI SHARMA')
      2. Age vs. Case Year timeline check (kills impossible minor/pre-birth matches)
      3. State & District / Judicial Complex alignment (+25 pts)
      4. Secondary Clues: Father's Name (+15 pts) & Police Station / Pin / Area (+10 pts)
         scanned across party_name, court_name, AND live eCourts raw_payload.
    """
    target_name = (voter.get("name") or "").strip()
    reasons: List[str] = []

    # --- Filter 1: Party-Level Vs-Split ---
    parties = _extract_individual_parties(rec)
    best_party_sim = 0.0
    matched_party_is_corp = False
    for party in parties:
        sim, is_corp = _score_party_name_against_query(target_name, party)
        if sim > best_party_sim:
            best_party_sim = sim
            matched_party_is_corp = is_corp

    is_cross_party_fp = bool(target_name and len(target_name.split()) >= 2 and best_party_sim < 65.0)
    if is_cross_party_fp:
        rec["identity_score"] = round(min(best_party_sim * 0.4, 25.0), 1)
        rec["identity_tier"] = "eliminated"
        rec["identity_badge"] = None
        return rec

    # Base name points (up to 50)
    score = round((best_party_sim / 100.0) * 50.0, 1)

    if matched_party_is_corp:
        score = max(0.0, score - 15.0)

    # --- Filter 2: Age vs. Case Year Timeline Sanity Check ---
    case_year = _extract_case_year(rec)
    birth_year = voter.get("est_birth_year")
    if case_year and birth_year:
        age_at_case = case_year - birth_year
        if age_at_case < 15:
            rec["identity_score"] = 20.0
            rec["identity_tier"] = "eliminated"
            rec["identity_badge"] = None
            return rec

    # --- Filter 3: District / Judicial Complex Match (+25 pts) ---
    voter_district = (voter.get("district") or "").strip()
    court_district = str(rec.get("district_name") or "")
    court_est = str(rec.get("establishment_name") or rec.get("court_name") or "")
    district_matched = False

    if voter_district and _districts_match(voter_district, court_district, court_est):
        score += 25.0
        district_matched = True

    # --- Filter 4: Secondary Clues (Father's Name +15, Police Station / Pin +10) ---
    # Build searchable corpus including live eCourts raw_payload if available
    raw_payload_str = ""
    if rec.get("raw_payload"):
        try:
            raw_payload_str = json.dumps(rec["raw_payload"], default=str)
        except Exception:
            raw_payload_str = str(rec["raw_payload"])

    full_corpus = _norm_text(f"{rec.get('party_name', '')} {rec.get('petitioner', '')} {rec.get('respondent', '')} {court_est} {raw_payload_str}")
    compact_corpus = _compact_text(full_corpus)

    father_matched = False
    rel_name = _norm_text(voter.get("fathers_name") or voter.get("relation_name"))
    rel_compact = _compact_text(rel_name)
    if rel_name and len(rel_name) >= 3:
        rel_tokens = [t for t in re.findall(r"[a-z]+", rel_name) if len(t) > 2]
        if rel_name in full_corpus or (len(rel_compact) >= 5 and rel_compact in compact_corpus) or (len(rel_tokens) >= 2 and all(t in full_corpus for t in rel_tokens)):
            score += 15.0
            father_matched = True

    ps_matched = False
    ps_clean = _norm_text(voter.get("police_station_clean") or clean_police_station(voter.get("police_station")))
    ps_compact = _compact_text(ps_clean)
    pin_code = _compact_text(voter.get("pin_code"))
    if ps_clean and len(ps_clean) >= 3 and (ps_clean in full_corpus or (len(ps_compact) >= 5 and ps_compact in compact_corpus)):
        score += 10.0
        ps_matched = True
    elif pin_code and len(pin_code) == 6 and pin_code in compact_corpus:
        score += 10.0
        ps_matched = True

    final_score = round(min(100.0, max(0.0, score)), 1)

    # --- Silent Ranking Tiers (No Voter PII or Internal Source Leaked) ---
    if final_score >= 85.0 or (district_matched and (father_matched or ps_matched)):
        tier = "verified"
        badge = "High Confidence Match"
    elif district_matched and final_score >= 65.0:
        tier = "likely"
        badge = "Likely Match"
    else:
        tier = "low"
        badge = None

    rec["identity_score"] = final_score
    rec["identity_tier"] = tier
    rec["identity_badge"] = badge
    return rec


def apply_voter_identity_scoring(
    records: List[Dict[str, Any]],
    voter_profile: Dict[str, Any],
    strict_narrow: bool = False,
) -> List[Dict[str, Any]]:
    """
    Silently scores, filters out impossible matches (cross-party collisions & age-impossible cases),
    and ranks court/eCourts records using background identity resolution without exposing source data.
    When strict_narrow=True (user provided Father's Name, Age, or Pin/Locality clues), boils down
    results to ONLY matching-jurisdiction ('verified' / 'likely') records so unrelated districts are removed.
    """
    if not records or not voter_profile:
        return records

    tier_priority = {"verified": 3, "likely": 2, "low": 1, "eliminated": 0}
    enriched = [score_court_record_against_voter(rec, voter_profile) for rec in records]
    # Always remove impossible matches (cross-party collisions & timeline-impossible age mismatches)
    filtered = [r for r in enriched if r.get("identity_tier") != "eliminated"]

    # When user supplied disambiguating clues and we have a resolved district, narrow District Court
    # records strictly to matching jurisdiction — while NEVER dropping High Court or Supreme Court records
    if strict_narrow and (voter_profile.get("district") or "").strip():
        def _keep_in_strict(r: Dict[str, Any]) -> bool:
            if r.get("identity_tier") in ("verified", "likely"):
                return True
            src_idx = str(r.get("source_index") or "").lower()
            c_type = str(r.get("court_type") or "").lower()
            if src_idx in ("high_court_records", "supreme_court_records") or c_type in ("high", "supreme"):
                return True
            return False

        filtered = [r for r in filtered if _keep_in_strict(r)]

    filtered.sort(
        key=lambda r: (
            tier_priority.get(r.get("identity_tier", "low"), 1),
            r.get("identity_score", 0.0),
            1 if (r.get("source_index") == "ecourts_live_records" or r.get("is_live")) else 0,
            r.get("confidence", 0.0),
        ),
        reverse=True,
    )
    return filtered

