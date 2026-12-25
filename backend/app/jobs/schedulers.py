"""Background daily sync schedulers (OpenSanctions & MyNeta)."""

import os
import threading
from datetime import datetime, timezone
from typing import List, Optional

_os_sync_stop_event = threading.Event()
_os_sync_thread: Optional[threading.Thread] = None
_myneta_sync_thread: Optional[threading.Thread] = None


def _opensanctions_daily_sync_loop():
    """
    Background daemon thread that keeps `lexisearch.opensanctions_records` updated
    once every OPENSANCTIONS_SYNC_INTERVAL_HOURS (default 24h) with unique records
    and automatic pruning of delisted/stale entries.
    """
    interval_hours = max(1.0, float(os.getenv("OPENSANCTIONS_SYNC_INTERVAL_HOURS", "24")))
    interval_seconds = interval_hours * 3600.0
    collections_raw = os.getenv("OPENSANCTIONS_SYNC_COLLECTIONS", "default")
    collections = [c.strip().lower() for c in collections_raw.split(",") if c.strip()] or ["default"]

    # Brief startup delay so FastAPI boots immediately without waiting on DB/network
    if _os_sync_stop_event.wait(timeout=15.0):
        return

    try:
        from app.jobs.sync_opensanctions import (
            get_pg_connection,
            ensure_pg_table,
            get_last_sync_meta,
            run_opensanctions_sync,
        )
    except Exception as imp_err:
        print(f"[OpenSanctionsScheduler] Could not import sync_opensanctions: {imp_err}", flush=True)
        return

    while not _os_sync_stop_event.is_set():
        wait_seconds = interval_seconds
        try:
            conn = get_pg_connection()
            try:
                ensure_pg_table(conn)
                meta = get_last_sync_meta(conn)
                last_done = meta.get("last_sync_completed_at")
                if last_done is None:
                    with conn.cursor() as cur:
                        cur.execute("SELECT MAX(updated_at) FROM lexisearch.opensanctions_records")
                        last_done = cur.fetchone()[0]
            finally:
                conn.close()

            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            elapsed = (now_utc - last_done).total_seconds() if last_done else interval_seconds

            if elapsed < interval_seconds:
                wait_seconds = max(60.0, interval_seconds - elapsed)
                print(
                    f"[OpenSanctionsScheduler] Last sync was {elapsed / 3600:.1f}h ago. Next daily sync in {wait_seconds / 3600:.1f}h.",
                    flush=True,
                )
            else:
                print(
                    f"[OpenSanctionsScheduler] Starting scheduled daily OpenSanctions sync ({','.join(collections)})...",
                    flush=True,
                )
                result = run_opensanctions_sync(
                    collections=collections,
                    prune=True,
                    delta=True,
                    delta_hours=max(26, int(interval_hours) + 2),
                    use_advisory_lock=True,
                )
                print(f"[OpenSanctionsScheduler] Daily sync finished: {result}", flush=True)
                wait_seconds = interval_seconds
        except Exception as exc:
            print(f"[OpenSanctionsScheduler] Sync error (retrying in 1h): {exc}", flush=True)
            wait_seconds = 3600.0

        if _os_sync_stop_event.wait(timeout=wait_seconds):
            break


def _myneta_daily_sync_loop():
    """
    Background daemon thread that keeps `lexisearch.myneta_records` updated
    once every MYNETA_SYNC_INTERVAL_HOURS (default 24h) with unique candidates
    and winners from https://myneta.info/.
    """
    interval_hours = max(1.0, float(os.getenv("MYNETA_SYNC_INTERVAL_HOURS", "24")))
    interval_seconds = interval_hours * 3600.0
    elections_raw = os.getenv("MYNETA_ELECTIONS", "TamilNadu2026")
    elections = [e.strip() for e in elections_raw.split(",") if e.strip()] or ["TamilNadu2026"]

    if _os_sync_stop_event.wait(timeout=25.0):
        return

    try:
        from app.jobs.sync_myneta import (
            get_pg_connection,
            ensure_pg_tables,
            get_last_sync_meta,
            run_myneta_sync,
        )
    except Exception as imp_err:
        print(f"[MyNetaScheduler] Could not import sync_myneta: {imp_err}", flush=True)
        return

    while not _os_sync_stop_event.is_set():
        wait_seconds = interval_seconds
        try:
            conn = get_pg_connection()
            due_elections: List[str] = []
            min_remaining = interval_seconds
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            try:
                ensure_pg_tables(conn)
                for slug in elections:
                    meta = get_last_sync_meta(conn, slug)
                    last_done = meta.get("last_sync_completed_at")
                    elapsed = (now_utc - last_done).total_seconds() if last_done else interval_seconds
                    if elapsed >= interval_seconds:
                        due_elections.append(slug)
                    else:
                        min_remaining = min(min_remaining, max(60.0, interval_seconds - elapsed))
            finally:
                conn.close()

            if not due_elections:
                wait_seconds = min_remaining
                print(
                    f"[MyNetaScheduler] All elections up to date. Next daily sync in {wait_seconds / 3600:.1f}h.",
                    flush=True,
                )
            else:
                print(
                    f"[MyNetaScheduler] Starting scheduled daily MyNeta sync ({','.join(due_elections)})...",
                    flush=True,
                )
                result = run_myneta_sync(
                    elections=due_elections,
                    winners_only=True,
                    prune=True,
                    use_lease_lock=True,
                )
                print(f"[MyNetaScheduler] Daily sync finished: {result}", flush=True)
                wait_seconds = interval_seconds
        except Exception as exc:
            print(f"[MyNetaScheduler] Sync error (retrying in 1h): {exc}", flush=True)
            wait_seconds = 3600.0

        if _os_sync_stop_event.wait(timeout=wait_seconds):
            break



def start_background_schedulers() -> None:
    global _os_sync_thread, _myneta_sync_thread
    _os_sync_stop_event.clear()
    if os.getenv("OPENSANCTIONS_DAILY_SYNC_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on"):
        _os_sync_thread = threading.Thread(
            target=_opensanctions_daily_sync_loop,
            name="opensanctions-daily-sync",
            daemon=True,
        )
        _os_sync_thread.start()
        print("[OpenSanctionsScheduler] Daily background sync enabled (24h interval).", flush=True)
    if os.getenv("MYNETA_DAILY_SYNC_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on"):
        _myneta_sync_thread = threading.Thread(
            target=_myneta_daily_sync_loop,
            name="myneta-daily-sync",
            daemon=True,
        )
        _myneta_sync_thread.start()
        print("[MyNetaScheduler] Daily background sync enabled (24h interval).", flush=True)


def stop_background_schedulers() -> None:
    _os_sync_stop_event.set()
