"""
OpenSanctions Bulk Ingestion & Sync Pipeline (Pattern A: CSV -> PostgreSQL -> Elasticsearch)
===========================================================================================
Downloads official daily OpenSanctions bulk CSV feeds (no API key required),
upserts normalized entities into PostgreSQL (`lexisearch.opensanctions_records`),
and bulk-indexes them into Elasticsearch (`opensanctions_records`) with phonetic,
n-gram, and ASCII-folding analyzers matching the existing court search indices.

Usage:
    # Fast default sync (Sanctions + Crime/Warrants + Debarments — ~150k records)
    python es_migration_v2/sync_opensanctions.py

    # Include Global PEPs as well (~900k+ records)
    python es_migration_v2/sync_opensanctions.py --collections sanctions,crime,debarment,peps

    # Full consolidated default collection
    python es_migration_v2/sync_opensanctions.py --collections default

    # Re-index Elasticsearch directly from PostgreSQL (without re-downloading)
    python es_migration_v2/sync_opensanctions.py --reindex-only
"""

import os
import io
import csv
import sys
import time
import argparse
from typing import List, Dict, Any, Iterable
from urllib.parse import urlparse

import httpx
import psycopg2
from psycopg2.extras import execute_values
from elasticsearch import Elasticsearch, helpers
from dotenv import load_dotenv

# Ensure root .env is explicitly loaded
_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(dotenv_path=_env_path, override=True)
load_dotenv(override=True)

# Clear libpq overrides that might corrupt DATABASE_URL
for _k in ("PGUSER", "PGPASSWORD", "PGHOST", "PGPORT", "PGDATABASE"):
    os.environ.pop(_k, None)

PG_URL = os.getenv("DATABASE_URL")
ES_URL = os.getenv("ES_URL", "http://localhost:9201")
ES_INDEX = "opensanctions_records"

COLLECTION_URLS: Dict[str, str] = {
    "default": "https://data.opensanctions.org/datasets/latest/default/targets.simple.csv",
    "sanctions": "https://data.opensanctions.org/datasets/latest/sanctions/targets.simple.csv",
    "peps": "https://data.opensanctions.org/datasets/latest/peps/targets.simple.csv",
    "crime": "https://data.opensanctions.org/datasets/latest/crime/targets.simple.csv",
    "debarment": "https://data.opensanctions.org/datasets/latest/debarment/targets.simple.csv",
}

PG_BATCH_SIZE = 5000
ES_BATCH_SIZE = 5000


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


def get_es_client() -> Elasticsearch:
    return Elasticsearch(
        ES_URL,
        request_timeout=120,
        retry_on_timeout=True,
        max_retries=5,
    )


def ensure_pg_table(conn) -> None:
    sql = """
    CREATE SCHEMA IF NOT EXISTS lexisearch;

    CREATE TABLE IF NOT EXISTS lexisearch.opensanctions_records (
        entity_id      TEXT PRIMARY KEY,
        schema_type    TEXT,
        name           TEXT NOT NULL,
        aliases        TEXT,
        birth_date     TEXT,
        countries      TEXT,
        addresses      TEXT,
        identifiers    TEXT,
        sanctions_info TEXT,
        phones         TEXT,
        emails         TEXT,
        program_ids    TEXT,
        datasets       TEXT,
        categories     TEXT[],
        first_seen     TEXT,
        last_seen      TEXT,
        last_change    TEXT,
        updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    -- Ensure existing installations have unbounded TEXT columns (multiple DOBs/IDs can exceed 64 chars)
    ALTER TABLE lexisearch.opensanctions_records ALTER COLUMN entity_id TYPE TEXT;
    ALTER TABLE lexisearch.opensanctions_records ALTER COLUMN schema_type TYPE TEXT;
    ALTER TABLE lexisearch.opensanctions_records ALTER COLUMN birth_date TYPE TEXT;
    ALTER TABLE lexisearch.opensanctions_records ALTER COLUMN first_seen TYPE TEXT;
    ALTER TABLE lexisearch.opensanctions_records ALTER COLUMN last_seen TYPE TEXT;
    ALTER TABLE lexisearch.opensanctions_records ALTER COLUMN last_change TYPE TEXT;

    CREATE INDEX IF NOT EXISTS idx_os_name_lower ON lexisearch.opensanctions_records (LOWER(name));
    CREATE INDEX IF NOT EXISTS idx_os_schema ON lexisearch.opensanctions_records (schema_type);
    CREATE INDEX IF NOT EXISTS idx_os_countries ON lexisearch.opensanctions_records (countries);
    CREATE INDEX IF NOT EXISTS idx_os_categories ON lexisearch.opensanctions_records USING GIN (categories);
    CREATE INDEX IF NOT EXISTS idx_os_updated_at ON lexisearch.opensanctions_records (updated_at);
    """
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()
    print("[+] PostgreSQL table 'lexisearch.opensanctions_records' ready.", flush=True)


def ensure_es_index(es: Elasticsearch, recreate: bool = False) -> None:
    if recreate and es.indices.exists(index=ES_INDEX):
        print(f"[!] Deleting existing ES index '{ES_INDEX}'...", flush=True)
        es.indices.delete(index=ES_INDEX)

    if es.indices.exists(index=ES_INDEX):
        print(f"[+] Elasticsearch index '{ES_INDEX}' already exists.", flush=True)
        return

    settings = {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "analysis": {
            "analyzer": {
                "ngram_analyzer": {
                    "tokenizer": "ngram_tokenizer",
                    "filter": ["lowercase", "asciifolding"],
                },
                "phonetic_analyzer": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "asciifolding", "phonetic_filter"],
                },
                "standard_folding": {
                    "tokenizer": "standard",
                    "filter": ["lowercase", "asciifolding"],
                },
            },
            "tokenizer": {
                "ngram_tokenizer": {
                    "type": "ngram",
                    "min_gram": 2,
                    "max_gram": 3,
                    "token_chars": ["letter", "digit"],
                }
            },
            "filter": {
                "phonetic_filter": {
                    "type": "phonetic",
                    "encoder": "beider_morse",
                    "replace": False,
                }
            },
        },
    }

    mappings = {
        "properties": {
            "entity_id": {"type": "keyword"},
            "schema_type": {"type": "keyword"},
            "name": {
                "type": "text",
                "analyzer": "standard_folding",
                "fields": {
                    "keyword": {"type": "keyword", "ignore_above": 256},
                    "ngram": {"type": "text", "analyzer": "ngram_analyzer"},
                    "phonetic": {"type": "text", "analyzer": "phonetic_analyzer"},
                },
            },
            "aliases": {
                "type": "text",
                "analyzer": "standard_folding",
                "fields": {
                    "phonetic": {"type": "text", "analyzer": "phonetic_analyzer"},
                },
            },
            "birth_date": {"type": "keyword"},
            "countries": {"type": "keyword"},
            "addresses": {"type": "text", "analyzer": "standard_folding"},
            "identifiers": {"type": "keyword"},
            "sanctions_info": {"type": "text"},
            "program_ids": {"type": "keyword"},
            "datasets": {"type": "keyword"},
            "categories": {"type": "keyword"},
            "first_seen": {"type": "keyword"},
            "last_seen": {"type": "keyword"},
            "last_change": {"type": "keyword"},
        }
    }

    es.indices.create(index=ES_INDEX, settings=settings, mappings=mappings)
    print(f"[+] Created Elasticsearch index '{ES_INDEX}' with phonetic & ngram analyzers.", flush=True)


def _split_semicolon(val: str) -> List[str]:
    if not val:
        return []
    return [v.strip() for v in val.split(";") if v.strip()]


def _infer_categories(collection: str, datasets_str: str, sanctions_str: str) -> List[str]:
    cats = set()
    if collection != "default":
        cats.add(collection)

    ds_lower = (datasets_str or "").lower()
    sanc_lower = (sanctions_str or "").lower()

    if "pep" in ds_lower or "everypolitician" in ds_lower or "wikidata" in ds_lower:
        cats.add("peps")
    if "debar" in ds_lower or "worldbank" in ds_lower or "adb" in ds_lower:
        cats.add("debarment")
    if "interpol" in ds_lower or "wanted" in ds_lower or "fbi" in ds_lower or "crime" in ds_lower:
        cats.add("crime")
    if "sebi" in ds_lower or "nse" in ds_lower or "bse" in ds_lower or "mca" in ds_lower or "mha" in ds_lower:
        cats.add("india_regulatory")
    if sanc_lower or "ofac" in ds_lower or "sanction" in ds_lower or "un_sc" in ds_lower or "eu_fsf" in ds_lower:
        cats.add("sanctions")

    return sorted(cats) if cats else ["watchlist"]


def upsert_pg_batch(conn, rows: List[tuple]) -> None:
    if not rows:
        return
    # Deduplicate by entity_id within the same batch to prevent PG CardinalityViolation
    deduped = list({r[0]: r for r in rows}.values())
    sql = """
    INSERT INTO lexisearch.opensanctions_records (
        entity_id, schema_type, name, aliases, birth_date, countries, addresses,
        identifiers, sanctions_info, phones, emails, program_ids, datasets,
        categories, first_seen, last_seen, last_change, updated_at
    ) VALUES %s
    ON CONFLICT (entity_id) DO UPDATE SET
        schema_type    = EXCLUDED.schema_type,
        name           = EXCLUDED.name,
        aliases        = EXCLUDED.aliases,
        birth_date     = EXCLUDED.birth_date,
        countries      = EXCLUDED.countries,
        addresses      = EXCLUDED.addresses,
        identifiers    = EXCLUDED.identifiers,
        sanctions_info = EXCLUDED.sanctions_info,
        phones         = EXCLUDED.phones,
        emails         = EXCLUDED.emails,
        program_ids    = EXCLUDED.program_ids,
        datasets       = EXCLUDED.datasets,
        categories     = ARRAY(SELECT DISTINCT unnest(lexisearch.opensanctions_records.categories || EXCLUDED.categories)),
        first_seen     = EXCLUDED.first_seen,
        last_seen      = EXCLUDED.last_seen,
        last_change    = EXCLUDED.last_change,
        updated_at     = CURRENT_TIMESTAMP
    WHERE lexisearch.opensanctions_records.last_change IS DISTINCT FROM EXCLUDED.last_change
       OR NOT (lexisearch.opensanctions_records.categories @> EXCLUDED.categories);
    """
    with conn.cursor() as cur:
        execute_values(
            cur,
            sql,
            deduped,
            template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)",
            page_size=1000,
        )
    conn.commit()


def download_and_load_collection(conn, collection: str, limit: int = 0) -> int:
    url = COLLECTION_URLS.get(collection)
    if not url:
        print(f"[-] Unknown collection '{collection}'. Valid: {list(COLLECTION_URLS.keys())}", flush=True)
        return 0

    print(f">>> Streaming OpenSanctions '{collection}' from {url} ...", flush=True)
    t0 = time.time()
    total = 0
    batch: List[tuple] = []

    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            # Wrap byte stream as text stream for csv.DictReader
            lines = resp.iter_lines()
            reader = csv.DictReader(lines)

            for row in reader:
                entity_id = (row.get("id") or "").strip()
                name = (row.get("name") or "").strip()
                if not entity_id or not name:
                    continue

                datasets_str = (row.get("dataset") or "").strip()
                sanctions_str = (row.get("sanctions") or "").strip()
                categories = _infer_categories(collection, datasets_str, sanctions_str)

                batch.append((
                    entity_id,
                    (row.get("schema") or "").strip(),
                    name,
                    (row.get("aliases") or "").strip(),
                    (row.get("birth_date") or "").strip(),
                    (row.get("countries") or "").strip(),
                    (row.get("addresses") or "").strip(),
                    (row.get("identifiers") or "").strip(),
                    sanctions_str,
                    (row.get("phones") or "").strip(),
                    (row.get("emails") or "").strip(),
                    (row.get("program_ids") or "").strip(),
                    datasets_str,
                    categories,
                    (row.get("first_seen") or "").strip(),
                    (row.get("last_seen") or "").strip(),
                    (row.get("last_change") or "").strip(),
                ))
                total += 1

                if len(batch) >= PG_BATCH_SIZE:
                    upsert_pg_batch(conn, batch)
                    batch.clear()
                    print(f"    [{collection}] Upserted {total:,} records into PostgreSQL ({time.time() - t0:.1f}s)...", flush=True)

                if limit and total >= limit:
                    break

    if batch:
        upsert_pg_batch(conn, batch)
        batch.clear()

    print(f"[+] Completed '{collection}': {total:,} records stored in PostgreSQL in {time.time() - t0:.1f}s.", flush=True)
    return total


def sync_pg_to_es(conn, es: Elasticsearch, delta_hours: int = 0) -> int:
    mode_label = f"delta (last {delta_hours}h)" if delta_hours > 0 else "full"
    print(f">>> Syncing PostgreSQL 'lexisearch.opensanctions_records' -> Elasticsearch '{ES_INDEX}' [{mode_label}]...", flush=True)
    t0 = time.time()
    indexed = 0

    def _doc_generator() -> Iterable[Dict[str, Any]]:
        nonlocal indexed
        with conn.cursor(name="os_es_sync_cursor") as cur:
            cur.itersize = ES_BATCH_SIZE
            if delta_hours > 0:
                cur.execute(
                    """
                    SELECT entity_id, schema_type, name, aliases, birth_date, countries,
                           addresses, identifiers, sanctions_info, program_ids, datasets,
                           categories, first_seen, last_seen, last_change
                    FROM lexisearch.opensanctions_records
                    WHERE updated_at >= NOW() - (%s * INTERVAL '1 hour')
                    """,
                    (delta_hours,),
                )
            else:
                cur.execute("""
                    SELECT entity_id, schema_type, name, aliases, birth_date, countries,
                           addresses, identifiers, sanctions_info, program_ids, datasets,
                           categories, first_seen, last_seen, last_change
                    FROM lexisearch.opensanctions_records
                """)
            for row in cur:
                (
                    entity_id, schema_type, name, aliases, birth_date, countries,
                    addresses, identifiers, sanctions_info, program_ids, datasets,
                    categories, first_seen, last_seen, last_change
                ) = row

                yield {
                    "_index": ES_INDEX,
                    "_id": entity_id,
                    "_source": {
                        "entity_id": entity_id,
                        "schema_type": schema_type,
                        "name": name,
                        "aliases": _split_semicolon(aliases),
                        "birth_date": _split_semicolon(birth_date),
                        "countries": [c.lower() for c in _split_semicolon(countries)],
                        "addresses": addresses,
                        "identifiers": _split_semicolon(identifiers),
                        "sanctions_info": sanctions_info,
                        "program_ids": _split_semicolon(program_ids),
                        "datasets": _split_semicolon(datasets),
                        "categories": categories or [],
                        "first_seen": first_seen,
                        "last_seen": last_seen,
                        "last_change": last_change,
                    },
                }

    for ok, _ in helpers.streaming_bulk(
        es,
        _doc_generator(),
        chunk_size=ES_BATCH_SIZE,
        raise_on_error=False,
    ):
        if ok:
            indexed += 1
            if indexed % 25000 == 0:
                print(f"    Indexed {indexed:,} docs into ES ({time.time() - t0:.1f}s)...", flush=True)

    es.indices.refresh(index=ES_INDEX)
    print(f"[+] Synced {indexed:,} OpenSanctions docs to Elasticsearch in {time.time() - t0:.1f}s.", flush=True)
    return indexed


def main():
    parser = argparse.ArgumentParser(description="OpenSanctions Pattern A Sync (CSV -> PostgreSQL -> Elasticsearch)")
    parser.add_argument(
        "--collections",
        default="sanctions,crime,debarment",
        help="Comma-separated OpenSanctions collections (default: sanctions,crime,debarment). Use 'default' or add 'peps' for full PEP coverage.",
    )
    parser.add_argument(
        "--pg-only",
        action="store_true",
        help="Only download CSVs and upsert into PostgreSQL (skip Elasticsearch indexing until deployed on server).",
    )
    parser.add_argument(
        "--reindex-only",
        action="store_true",
        help="Skip downloading CSVs and only sync existing PostgreSQL rows to Elasticsearch.",
    )
    parser.add_argument(
        "--recreate-es",
        action="store_true",
        help="Drop and recreate the Elasticsearch index before syncing.",
    )
    parser.add_argument(
        "--delta",
        action="store_true",
        help="Daily incremental mode: only push records added/updated in the last 26 hours to Elasticsearch.",
    )
    parser.add_argument(
        "--delta-hours",
        type=int,
        default=26,
        help="Lookback window in hours when --delta is used (default: 26).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Optional max rows per collection (useful for quick local smoke tests).",
    )
    args = parser.parse_args()

    conn = get_pg_connection()
    try:
        ensure_pg_table(conn)

        if not args.reindex_only:
            collections = [c.strip().lower() for c in args.collections.split(",") if c.strip()]
            for col in collections:
                download_and_load_collection(conn, col, limit=args.limit)

        if args.pg_only:
            print("[+] --pg-only enabled: Skipping Elasticsearch indexing. Run with --reindex-only on the server.", flush=True)
            return

        try:
            es = get_es_client()
            ensure_es_index(es, recreate=args.recreate_es)
            sync_pg_to_es(conn, es, delta_hours=args.delta_hours if args.delta else 0)
        except Exception as es_err:
            print(f"[!] Elasticsearch ({ES_URL}) not reachable: {es_err}", flush=True)
            print("[i] PostgreSQL data is safely saved. Run '--reindex-only' once Elasticsearch is running on the server.", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()

