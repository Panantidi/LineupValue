#!/usr/bin/env python3
"""Pinnacle Archive background sync worker (LineupValue).

Loop:
  every cycle (10 min):
    - sync_upcoming()      — new/refresh upcoming matches (opening+current)
    - sync_closings(3)     — newest closing pages, promote finished matches
  every backfill_interval (6 h):
    - backfill_history(60) — full historical walk (incremental, dedup)
  hourly:
    - re-check finished matches with closing_pending=1 for late closing data

Designed to run under systemd; state lives in formalert.db, so it resumes
cleanly after restarts (dedup by unique indexes + sw row ids).
"""

import os
import sys
import time
import traceback
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pinnacle_archive as pa  # noqa: E402

CYCLE_SECONDS = int(os.environ.get("ARCHIVE_CYCLE_SECONDS", "600"))
BACKFILL_INTERVAL = int(os.environ.get("ARCHIVE_BACKFILL_INTERVAL", "21600"))


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def run_cycle() -> None:
    log("cycle start: upcoming")
    try:
        st = pa.sync_upcoming()
        log(f"upcoming: {st}")
    except Exception:  # noqa: BLE001
        log("upcoming failed:\n" + traceback.format_exc())
    time.sleep(pa.SW_SLEEP)
    log("cycle: closings")
    try:
        st = pa.sync_closings(pages_per_league=3)
        log(f"closings: {st}")
    except Exception:  # noqa: BLE001
        log("closings failed:\n" + traceback.format_exc())


def run_backfill() -> None:
    log("round anchors")
    try:
        st = pa.fetch_round_anchors()
        log(f"anchors: {st}")
    except Exception:  # noqa: BLE001
        log("anchors failed:\n" + traceback.format_exc())
    log("backfill start")
    try:
        st = pa.backfill_history(max_pages_per_league=60)
        log(f"backfill: {st}")
    except Exception:  # noqa: BLE001
        log("backfill failed:\n" + traceback.format_exc())
    time.sleep(pa.SW_SLEEP)
    log("openings backfill start")
    try:
        st = pa.backfill_openings(max_pages_per_league=20)
        log(f"openings: {st}")
    except Exception:  # noqa: BLE001
        log("openings failed:\n" + traceback.format_exc())


def main() -> None:
    log("worker started")
    # initial historical import on first boot (incremental afterwards)
    run_backfill()
    run_cycle()
    last_backfill = time.time()
    while True:
        time.sleep(CYCLE_SECONDS)
        run_cycle()
        if time.time() - last_backfill >= BACKFILL_INTERVAL:
            run_backfill()
            last_backfill = time.time()


if __name__ == "__main__":
    main()
