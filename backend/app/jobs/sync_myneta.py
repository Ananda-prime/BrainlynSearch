"""
MyNeta (ADR India) Election Candidates & Winners Sync Pipeline -> PostgreSQL
============================================================================
Scrapes official public election candidate & winner tables from https://myneta.info/
(e.g., TamilNadu2026), deduplicates by (election_slug, candidate_id), upserts into
`lexisearch.myneta_records`, and optionally prunes stale/removed entries.

Usage:
    # Sync all candidates + winners for TamilNadu2026 (default)
    python backend/app/jobs/sync_myneta.py

    # Sync specific election(s)
    python backend/app/jobs/sync_myneta.py --elections TamilNadu2026

    # Winners only (faster smoke/subset mode)
    python backend/app/jobs/sync_myneta.py --winners-only
"""

import os
import re
import csv
import html
import time
import zlib
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

# Ensure root .env is explicitly loaded
_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), ".env")
load_dotenv(dotenv_path=_env_path, override=True)
load_dotenv(override=True)

for _k in ("PGUSER", "PGPASSWORD", "PGHOST", "PGPORT", "PGDATABASE"):
    os.environ.pop(_k, None)

PG_URL = os.getenv("DATABASE_URL")
MYNETA_BASE_URL = "https://myneta.info"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

PG_BATCH_SIZE = 1000
MAX_WORKERS = 2
PAGE_DELAY_SEC = 0.25
MIN_PRUNE_THRESHOLD_ALL = 500
MIN_PRUNE_THRESHOLD_WINNERS = 50


def get_pg_connection():
    if not PG_URL:
        raise RuntimeError("DATABASE_URL not found in environment/.env")
    url = urlparse(PG_URL)
    return psycopg2.connect(
        user=url.username,
        password=url.password,
        host=url.hostname,
        port=url.port or 5432,
        database=url.path.lstrip("/"),
        sslmode="require",
        connect_timeout=15,
    )


def ensure_pg_tables(conn) -> None:
    sql = """
    CREATE SCHEMA IF NOT EXISTS lexisearch;

    CREATE TABLE IF NOT EXISTS lexisearch.myneta_records (
        election_slug      TEXT NOT NULL,
        candidate_id       INT NOT NULL,
        candidate_name     TEXT NOT NULL,
        constituency       TEXT,
        party              TEXT,
        criminal_cases     INT DEFAULT 0,
        education          TEXT,
        total_assets_text  TEXT,
        total_assets_inr   BIGINT DEFAULT 0,
        liabilities_text   TEXT,
        liabilities_inr    BIGINT DEFAULT 0,
        is_winner          BOOLEAN DEFAULT FALSE,
        profile_url        TEXT,
        source_url         TEXT,
        updated_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (election_slug, candidate_id)
    );

    CREATE INDEX IF NOT EXISTS idx_myneta_name_lower ON lexisearch.myneta_records (LOWER(candidate_name));
    CREATE INDEX IF NOT EXISTS idx_myneta_constituency ON lexisearch.myneta_records (constituency);
    CREATE INDEX IF NOT EXISTS idx_myneta_party ON lexisearch.myneta_records (party);
    CREATE INDEX IF NOT EXISTS idx_myneta_is_winner ON lexisearch.myneta_records (is_winner);
    CREATE INDEX IF NOT EXISTS idx_myneta_criminal_cases ON lexisearch.myneta_records (criminal_cases);
    CREATE INDEX IF NOT EXISTS idx_myneta_updated_at ON lexisearch.myneta_records (updated_at);

    CREATE TABLE IF NOT EXISTS lexisearch.myneta_sync_meta (
        election_slug          TEXT PRIMARY KEY,
        last_sync_started_at   TIMESTAMP,
        last_sync_completed_at TIMESTAMP,
        last_sync_status       TEXT,
        total_candidates       INT DEFAULT 0,
        total_winners          INT DEFAULT 0,
        rows_upserted          INT DEFAULT 0,
        rows_pruned            INT DEFAULT 0,
        last_error             TEXT
    );
    """
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()
    print("[+] PostgreSQL table 'lexisearch.myneta_records' ready.", flush=True)


def get_last_sync_meta(conn, election_slug: str) -> Dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT last_sync_started_at, last_sync_completed_at, last_sync_status,
                   total_candidates, total_winners, rows_upserted, rows_pruned, last_error
            FROM lexisearch.myneta_sync_meta
            WHERE election_slug = %s
            """,
            (election_slug,),
        )
        row = cur.fetchone()
    if not row:
        return {}
    return {
        "last_sync_started_at": row[0],
        "last_sync_completed_at": row[1],
        "last_sync_status": row[2],
        "total_candidates": row[3],
        "total_winners": row[4],
        "rows_upserted": row[5],
        "rows_pruned": row[6],
        "last_error": row[7],
    }


def _update_sync_meta(
    conn,
    *,
    election_slug: str,
    status: str,
    started: bool = False,
    completed: bool = False,
    total_candidates: int = 0,
    total_winners: int = 0,
    rows_upserted: int = 0,
    rows_pruned: int = 0,
    last_error: Optional[str] = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO lexisearch.myneta_sync_meta (
                election_slug, last_sync_started_at, last_sync_completed_at, last_sync_status,
                total_candidates, total_winners, rows_upserted, rows_pruned, last_error
            ) VALUES (
                %s,
                CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END,
                CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END,
                %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (election_slug) DO UPDATE SET
                last_sync_started_at   = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE lexisearch.myneta_sync_meta.last_sync_started_at END,
                last_sync_completed_at = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE lexisearch.myneta_sync_meta.last_sync_completed_at END,
                last_sync_status       = EXCLUDED.last_sync_status,
                total_candidates       = EXCLUDED.total_candidates,
                total_winners          = EXCLUDED.total_winners,
                rows_upserted          = EXCLUDED.rows_upserted,
                rows_pruned            = EXCLUDED.rows_pruned,
                last_error             = EXCLUDED.last_error
            """,
            (
                election_slug,
                started, completed, status,
                total_candidates, total_winners, rows_upserted, rows_pruned, last_error,
                started, completed,
            ),
        )
    conn.commit()


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", fragment, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _parse_inr(text: str) -> int:
    if not text or "nil" in text.lower():
        return 0
    m = re.search(r"Rs\.?\s*([\d,]+)", text, flags=re.I)
    if not m:
        return 0
    digits = m.group(1).replace(",", "")
    try:
        return int(digits)
    except ValueError:
        return 0


def _parse_int(text: str) -> int:
    m = re.search(r"\d+", text or "")
    return int(m.group(0)) if m else 0


def parse_candidate_rows(page_html: str, election_slug: str, source_url: str, is_winner: bool = False) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for tr in re.findall(r"<tr\b[^>]*>.*?</tr>", page_html, flags=re.S | re.I):
        if "candidate_id=" not in tr:
            continue
        tds = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, flags=re.S | re.I)
        if len(tds) < 8:
            continue

        id_match = re.search(r"candidate_id=(\d+)", tds[1])
        if not id_match:
            continue
        candidate_id = int(id_match.group(1))
        name = _strip_tags(tds[1])
        if not name:
            continue

        constituency = _strip_tags(tds[2])
        party = _strip_tags(tds[3])
        criminal_cases = _parse_int(_strip_tags(tds[4]))
        education = _strip_tags(tds[5])
        total_assets_text = _strip_tags(tds[6])
        liabilities_text = _strip_tags(tds[7])

        records.append({
            "election_slug": election_slug,
            "candidate_id": candidate_id,
            "candidate_name": name,
            "constituency": constituency,
            "party": party,
            "criminal_cases": criminal_cases,
            "education": education,
            "total_assets_text": total_assets_text,
            "total_assets_inr": _parse_inr(total_assets_text),
            "liabilities_text": liabilities_text,
            "liabilities_inr": _parse_inr(liabilities_text),
            "is_winner": is_winner,
            "profile_url": f"{MYNETA_BASE_URL}/{election_slug}/candidate.php?candidate_id={candidate_id}",
            "source_url": source_url,
        })
    return records


def _fetch_html(client: httpx.Client, url: str, retries: int = 3) -> str:
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.text
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"Failed to fetch {url} after {retries} attempts: {last_err}")


def fetch_election_candidates(
    election_slug: str, winners_only: bool = False
) -> Tuple[Dict[int, Dict[str, Any]], int]:
    """
    Fetches winners (and optionally all paginated candidates) for an election slug.
    Returns (deduped_by_candidate_id, winner_count).
    """
    timeout = httpx.Timeout(connect=20.0, read=45.0, write=20.0, pool=20.0)
    winners_url = f"{MYNETA_BASE_URL}/{election_slug}/index.php?action=show_winners&sort=default"
    all_base_url = f"{MYNETA_BASE_URL}/{election_slug}/index.php?action=summary&subAction=candidates_analyzed&sort=candidate"

    candidates: Dict[int, Dict[str, Any]] = {}
    winner_ids = set()

    with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout, follow_redirects=True) as client:
        # 1. Fetch winners list
        print(f">>> Fetching MyNeta winners from {winners_url} ...", flush=True)
        winners_html = _fetch_html(client, winners_url)
        winner_rows = parse_candidate_rows(winners_html, election_slug, winners_url, is_winner=True)
        for rec in winner_rows:
            cid = rec["candidate_id"]
            winner_ids.add(cid)
            candidates[cid] = rec
        print(f"[+] Parsed {len(winner_ids):,} unique winners for '{election_slug}'.", flush=True)

        if winners_only:
            return candidates, len(winner_ids)

        # 2. Fetch page 1 of all candidates to detect max_page
        print(f">>> Fetching MyNeta all candidates from {all_base_url} ...", flush=True)
        page1_html = _fetch_html(client, all_base_url)
        max_page = max([int(p) for p in re.findall(r"page=(\d+)", page1_html)] or [1])
        for rec in parse_candidate_rows(page1_html, election_slug, all_base_url, is_winner=False):
            cid = rec["candidate_id"]
            if cid in winner_ids:
                rec["is_winner"] = True
            candidates[cid] = rec

        print(f"[i] Detected {max_page} candidate pages for '{election_slug}'. Fetching pages 2..{max_page}...", flush=True)

        # 3. Fetch remaining pages politely to avoid MyNeta soft rate-limiting
        def _load_page(page_num: int) -> List[Dict[str, Any]]:
            page_url = f"{all_base_url}&page={page_num}"
            for attempt in range(1, 5):
                time.sleep(PAGE_DELAY_SEC)
                page_html = _fetch_html(client, page_url)
                parsed = parse_candidate_rows(page_html, election_slug, page_url, is_winner=False)
                if parsed or page_num == max_page:
                    return parsed
                # Soft rate-limit returned an empty 200 page — back off and retry
                time.sleep(2.0 * attempt)
            return []

        completed_pages = 1
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(_load_page, p): p for p in range(2, max_page + 1)}
            for fut in as_completed(futures):
                rows = fut.result()
                for rec in rows:
                    cid = rec["candidate_id"]
                    if cid in winner_ids:
                        rec["is_winner"] = True
                    candidates[cid] = rec
                completed_pages += 1
                if completed_pages % 40 == 0 or completed_pages == max_page:
                    print(
                        f"    [{election_slug}] Fetched {completed_pages}/{max_page} pages "
                        f"({len(candidates):,} unique candidates, {time.time() - t0:.1f}s)...",
                        flush=True,
                    )

    return candidates, len(winner_ids)


def upsert_myneta_records(conn, records: List[Dict[str, Any]]) -> int:
    if not records:
        return 0
    sql = """
    INSERT INTO lexisearch.myneta_records (
        election_slug, candidate_id, candidate_name, constituency, party,
        criminal_cases, education, total_assets_text, total_assets_inr,
        liabilities_text, liabilities_inr, is_winner, profile_url, source_url, updated_at
    ) VALUES %s
    ON CONFLICT (election_slug, candidate_id) DO UPDATE SET
        candidate_name    = EXCLUDED.candidate_name,
        constituency      = EXCLUDED.constituency,
        party             = EXCLUDED.party,
        criminal_cases    = EXCLUDED.criminal_cases,
        education         = EXCLUDED.education,
        total_assets_text = EXCLUDED.total_assets_text,
        total_assets_inr  = EXCLUDED.total_assets_inr,
        liabilities_text  = EXCLUDED.liabilities_text,
        liabilities_inr   = EXCLUDED.liabilities_inr,
        is_winner         = EXCLUDED.is_winner,
        profile_url       = EXCLUDED.profile_url,
        source_url        = EXCLUDED.source_url,
        updated_at        = CURRENT_TIMESTAMP
    WHERE lexisearch.myneta_records.candidate_name IS DISTINCT FROM EXCLUDED.candidate_name
       OR lexisearch.myneta_records.constituency IS DISTINCT FROM EXCLUDED.constituency
       OR lexisearch.myneta_records.party IS DISTINCT FROM EXCLUDED.party
       OR lexisearch.myneta_records.criminal_cases IS DISTINCT FROM EXCLUDED.criminal_cases
       OR lexisearch.myneta_records.education IS DISTINCT FROM EXCLUDED.education
       OR lexisearch.myneta_records.total_assets_inr IS DISTINCT FROM EXCLUDED.total_assets_inr
       OR lexisearch.myneta_records.liabilities_inr IS DISTINCT FROM EXCLUDED.liabilities_inr
       OR lexisearch.myneta_records.is_winner IS DISTINCT FROM EXCLUDED.is_winner;
    """
    tuples = [
        (
            r["election_slug"],
            r["candidate_id"],
            r["candidate_name"],
            r["constituency"],
            r["party"],
            r["criminal_cases"],
            r["education"],
            r["total_assets_text"],
            r["total_assets_inr"],
            r["liabilities_text"],
            r["liabilities_inr"],
            r["is_winner"],
            r["profile_url"],
            r["source_url"],
        )
        for r in records
    ]
    total_affected = 0
    with conn.cursor() as cur:
        for i in range(0, len(tuples), PG_BATCH_SIZE):
            batch = tuples[i : i + PG_BATCH_SIZE]
            execute_values(
                cur,
                sql,
                batch,
                template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)",
                page_size=500,
            )
            if cur.rowcount and cur.rowcount > 0:
                total_affected += cur.rowcount
    conn.commit()
    return total_affected


def prune_stale_myneta_records(
    conn,
    election_slug: str,
    active_ids: List[int],
    min_threshold: int,
    winners_only: bool = False,
) -> int:
    if len(active_ids) < min_threshold:
        print(
            f"[!] Skipping prune for '{election_slug}': only {len(active_ids):,} IDs (below threshold {min_threshold}).",
            flush=True,
        )
        return 0
    with conn.cursor() as cur:
        if winners_only:
            # Preserve bulk-imported non-winner candidates; only prune removed winners
            cur.execute(
                """
                DELETE FROM lexisearch.myneta_records
                WHERE election_slug = %s
                  AND is_winner = TRUE
                  AND NOT (candidate_id = ANY(%s));
                """,
                (election_slug, active_ids),
            )
        else:
            cur.execute(
                """
                DELETE FROM lexisearch.myneta_records
                WHERE election_slug = %s
                  AND NOT (candidate_id = ANY(%s));
                """,
                (election_slug, active_ids),
            )
        pruned = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    conn.commit()
    print(f"[+] Pruned {pruned:,} stale records for '{election_slug}'.", flush=True)
    return pruned


def _normalize_col(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")


def _parse_bool(val: Any) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes", "y", "winner", "won")


def _parse_amount(val: Any) -> Tuple[str, int]:
    text = str(val or "").strip()
    if not text or text.lower() in ("nil", "none", "nan", "0"):
        return ("Nil" if text.lower() == "nil" else text), 0
    # Handle plain numeric strings as well as "Rs 2,69,86,128 ~ 2 Crore+"
    inr = _parse_inr(text)
    if inr == 0:
        clean_num = re.sub(r"[^\d.]", "", text)
        try:
            inr = int(float(clean_num)) if clean_num else 0
        except ValueError:
            inr = 0
    return text, inr


def _read_tabular_rows(file_path: str) -> List[Dict[str, Any]]:
    ext = os.path.splitext(file_path)[1].lower()
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f, delimiter=delim))
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(h or "").strip() for h in next(rows_iter, [])]
        out: List[Dict[str, Any]] = []
        for vals in rows_iter:
            if not any(vals):
                continue
            out.append({headers[i]: vals[i] for i in range(min(len(headers), len(vals)))})
        wb.close()
        return out
    raise ValueError(f"Unsupported file type '{ext}'. Please provide a .csv, .tsv, or .xlsx file.")


def import_myneta_file(file_path: str, election_slug: str = "TamilNadu2026") -> Dict[str, Any]:
    """
    Bulk-imports an ADR/MyNeta CSV or Excel (.xlsx) dataset into `lexisearch.myneta_records`
    with 100% uniqueness on (election_slug, candidate_id) while preserving existing winner flags.
    """
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    raw_rows = _read_tabular_rows(file_path)
    deduped: Dict[int, Dict[str, Any]] = {}

    for raw in raw_rows:
        norm = {_normalize_col(k): v for k, v in raw.items() if k is not None}
        name = str(
            norm.get("candidate_name")
            or norm.get("candidate")
            or norm.get("name")
            or ""
        ).strip()
        if not name:
            continue

        constituency = str(norm.get("constituency") or norm.get("ac_name") or "").strip()
        party = str(norm.get("party") or norm.get("party_name") or "").strip()
        profile_url = str(norm.get("profile_url") or norm.get("url") or norm.get("link") or "").strip()

        cid_raw = norm.get("candidate_id") or norm.get("id")
        cid = 0
        if cid_raw is not None and str(cid_raw).strip().isdigit():
            cid = int(str(cid_raw).strip())
        elif profile_url:
            m = re.search(r"candidate_id=(\d+)", profile_url)
            if m:
                cid = int(m.group(1))
        if cid <= 0:
            # Deterministic positive 31-bit ID for files without MyNeta's numeric candidate_id
            key = f"{election_slug}|{name.lower()}|{constituency.lower()}|{party.lower()}".encode("utf-8")
            cid = 1_000_000_000 + (zlib.crc32(key) % 1_000_000_000)

        assets_text, assets_inr = _parse_amount(
            norm.get("total_assets") or norm.get("total_assets_text") or norm.get("assets")
        )
        liab_text, liab_inr = _parse_amount(
            norm.get("liabilities") or norm.get("liabilities_text")
        )

        deduped[cid] = {
            "election_slug": election_slug,
            "candidate_id": cid,
            "candidate_name": name,
            "constituency": constituency,
            "party": party,
            "criminal_cases": _parse_int(str(norm.get("criminal_cases") or norm.get("criminal_case") or "0")),
            "education": str(norm.get("education") or "").strip(),
            "total_assets_text": assets_text,
            "total_assets_inr": assets_inr,
            "liabilities_text": liab_text,
            "liabilities_inr": liab_inr,
            "is_winner": _parse_bool(norm.get("is_winner") or norm.get("winner")),
            "profile_url": profile_url or f"{MYNETA_BASE_URL}/{election_slug}/candidate.php?candidate_id={cid}",
            "source_url": f"file://{os.path.basename(file_path)}",
        }

    records = list(deduped.values())
    conn = get_pg_connection()
    try:
        ensure_pg_tables(conn)
        # Preserve existing is_winner=TRUE flags from the daily winners sync
        with conn.cursor() as cur:
            cur.execute(
                "SELECT candidate_id FROM lexisearch.myneta_records WHERE election_slug = %s AND is_winner = TRUE",
                (election_slug,),
            )
            existing_winners = {r[0] for r in cur.fetchall()}
        for rec in records:
            if rec["candidate_id"] in existing_winners:
                rec["is_winner"] = True

        upserted = upsert_myneta_records(conn, records)
        winner_count = sum(1 for r in records if r["is_winner"])
        _update_sync_meta(
            conn,
            election_slug=election_slug,
            status="completed",
            completed=True,
            total_candidates=len(records),
            total_winners=winner_count,
            rows_upserted=upserted,
            rows_pruned=0,
            last_error=None,
        )
        print(
            f"[+] Imported {len(records):,} unique candidates ({winner_count:,} winners) "
            f"from '{file_path}' into lexisearch.myneta_records ({upserted:,} inserted/updated).",
            flush=True,
        )
        return {
            "election_slug": election_slug,
            "file": file_path,
            "total_unique_in_file": len(records),
            "rows_upserted": upserted,
            "winners": winner_count,
        }
    finally:
        conn.close()


def run_myneta_sync(
    elections: Optional[List[str]] = None,
    *,
    winners_only: bool = True,
    prune: bool = True,
    use_lease_lock: bool = False,
) -> Dict[str, Any]:
    slugs = [e.strip() for e in (elections or ["TamilNadu2026"]) if e.strip()]
    conn = get_pg_connection()
    summary: Dict[str, Any] = {"elections": {}}

    try:
        ensure_pg_tables(conn)

        for slug in slugs:
            if use_lease_lock:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lexisearch.myneta_sync_meta (election_slug, last_sync_status)
                        VALUES (%s, 'idle')
                        ON CONFLICT (election_slug) DO NOTHING;
                        """,
                        (slug,),
                    )
                    cur.execute(
                        """
                        UPDATE lexisearch.myneta_sync_meta
                        SET last_sync_status = 'running',
                            last_sync_started_at = CURRENT_TIMESTAMP
                        WHERE election_slug = %s
                          AND (
                              last_sync_status IS DISTINCT FROM 'running'
                              OR last_sync_started_at IS NULL
                              OR last_sync_started_at < CURRENT_TIMESTAMP - INTERVAL '2 hours'
                          );
                        """,
                        (slug,),
                    )
                    acquired = cur.rowcount == 1
                conn.commit()
                if not acquired:
                    print(f"[i] MyNeta sync for '{slug}' already running on another worker; skipping.", flush=True)
                    summary["elections"][slug] = {"skipped": True, "reason": "lease_held"}
                    continue
            else:
                _update_sync_meta(conn, election_slug=slug, status="running", started=True)

            try:
                t0 = time.time()
                candidates_map, winner_count = fetch_election_candidates(slug, winners_only=winners_only)
                records = list(candidates_map.values())
                upserted = upsert_myneta_records(conn, records)

                pruned = 0
                if prune:
                    threshold = MIN_PRUNE_THRESHOLD_WINNERS if winners_only else MIN_PRUNE_THRESHOLD_ALL
                    pruned = prune_stale_myneta_records(
                        conn,
                        slug,
                        list(candidates_map.keys()),
                        min_threshold=threshold,
                        winners_only=winners_only,
                    )

                _update_sync_meta(
                    conn,
                    election_slug=slug,
                    status="completed",
                    completed=True,
                    total_candidates=len(records),
                    total_winners=winner_count,
                    rows_upserted=upserted,
                    rows_pruned=pruned,
                    last_error=None,
                )
                print(
                    f"[+] Completed MyNeta '{slug}': {len(records):,} unique candidates "
                    f"({winner_count:,} winners), {upserted:,} inserted/updated, {pruned:,} pruned in {time.time() - t0:.1f}s.",
                    flush=True,
                )
                summary["elections"][slug] = {
                    "skipped": False,
                    "total_candidates": len(records),
                    "total_winners": winner_count,
                    "rows_upserted": upserted,
                    "rows_pruned": pruned,
                }
            except Exception as exc:
                conn.rollback()
                _update_sync_meta(
                    conn,
                    election_slug=slug,
                    status="failed",
                    last_error=str(exc)[:1000],
                )
                raise

        return summary
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="MyNeta Election Candidates & Winners Sync -> PostgreSQL")
    parser.add_argument(
        "--elections",
        default="TamilNadu2026",
        help="Comma-separated MyNeta election slugs (default: TamilNadu2026).",
    )
    parser.add_argument(
        "--from-file",
        default="",
        help="Path to a local ADR/MyNeta bulk .csv, .tsv, or .xlsx file to import into lexisearch.myneta_records.",
    )
    parser.add_argument(
        "--all-candidates",
        action="store_true",
        help="Attempt to paginate all analyzed candidates (200 pages; subject to MyNeta rate limits). Default fetches the single-page winners table.",
    )
    parser.add_argument(
        "--no-prune",
        action="store_false",
        dest="prune",
        default=True,
        help="Disable pruning of stale records not in the latest MyNeta feed.",
    )
    args = parser.parse_args()

    slugs = [e.strip() for e in args.elections.split(",") if e.strip()]
    if args.from_file:
        import_myneta_file(args.from_file, election_slug=slugs[0] if slugs else "TamilNadu2026")
        return

    run_myneta_sync(
        elections=slugs,
        winners_only=not args.all_candidates,
        prune=args.prune,
        use_lease_lock=False,
    )


if __name__ == "__main__":
    main()
