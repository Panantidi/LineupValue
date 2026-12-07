"""Pinnacle Archive for LineupValue.

Historical + continuously updated archive of Pinnacle football closing odds,
sourced exclusively from SteamWatch (https://www.steamwatch.io) public API:

  GET /api/league-constants                     -> known leagues
  GET /api/matches?league=X&upcoming_only=true  -> upcoming: opening + current
                                                   prematch odds (Pinnacle)
  GET /api/closing-lines?league=X&limit=200&offset=N
                                                -> closing snapshots captured
                                                   at kickoff (1x2, AH, totals)

Notes from the Dec 2026 audit:
  * closing-lines rows carry minutes_before_kickoff (0..3) — the row with
    minutes_before_kickoff == 0 is the closing line; rows with 1..3 are the
    last available prematch snapshots.
  * SteamWatch does NOT expose match scores, so home_score/away_score stay
    NULL unless a source adds them later.
  * match ids differ between /api/matches and /api/closing-lines, therefore
    events are matched by (league_key, home_team, away_team, kickoff_utc).

DB lives in the existing LineupValue database (formalert.db).
"""

import json
import re
import os
import sqlite3
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

APP_DIR = os.environ.get("FORMALERT_APP_DIR", "/home/openclaw/FormAlert")
DB_PATH = os.path.join(APP_DIR, "formalert.db")

SW_BASE = "https://www.steamwatch.io/api"
SW_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "Chrome/120 Safari/537.36")
SW_PAGE = 200            # API hard cap per request
SW_SLEEP = 2.0           # politeness delay between API calls
SW_RETRIES = 3
SW_TIMEOUT = 40

# league_key -> (country, competition display name)
LEAGUES = {
    "soccer_epl": ("England", "Premier League"),

    "soccer_germany_bundesliga": ("Germany", "Bundesliga"),
    "soccer_spain_la_liga": ("Spain", "La Liga"),
    "soccer_italy_serie_a": ("Italy", "Serie A"),
    "soccer_france_ligue_one": ("France", "Ligue 1"),
    "soccer_uefa_champs_league": ("Europe", "UEFA Champions League"),
    "soccer_uefa_europa_league": ("Europe", "UEFA Europa League"),
    "soccer_uefa_europa_conference_league": ("Europe", "UEFA Conference League"),

}

# ---------------------------------------------------------------- database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS matches_archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no INTEGER,
    source_event_id TEXT UNIQUE,
    source_event_id_alt TEXT,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    country TEXT,
    competition TEXT,
    league_key TEXT NOT NULL,
    kickoff_at TEXT NOT NULL,
    match_status TEXT NOT NULL DEFAULT 'upcoming',
    home_score INTEGER,
    away_score INTEGER,
    source TEXT NOT NULL DEFAULT 'steamwatch',
    closing_pending INTEGER NOT NULL DEFAULT 0,
    snapshots_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pinnacle_archive_odds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches_archive(id),
    market_type TEXT NOT NULL,
    market_name TEXT NOT NULL,
    selection TEXT NOT NULL,
    handicap_or_total REAL,
    opening_odds REAL,
    current_prematch_odds REAL,
    closing_odds REAL,
    closing_timestamp TEXT,
    source_updated_at TEXT,
    collected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_round_calib (
    league_key TEXT,
    home_team TEXT,
    away_team TEXT,
    kickoff_at TEXT,
    UNIQUE(league_key, home_team, away_team, kickoff_at)
);

CREATE TABLE IF NOT EXISTS archive_round_anchor (
    league_key TEXT,
    season TEXT,
    anchor_date TEXT,
    home_team TEXT,
    away_team TEXT,
    real_round INTEGER,
    ordinal_round INTEGER,
    PRIMARY KEY(league_key, season, anchor_date, home_team, away_team)
);

CREATE TABLE IF NOT EXISTS archive_sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_started_at TEXT NOT NULL,
    sync_finished_at TEXT,
    records_received INTEGER NOT NULL DEFAULT 0,
    records_created INTEGER NOT NULL DEFAULT 0,
    records_updated INTEGER NOT NULL DEFAULT 0,
    records_failed INTEGER NOT NULL DEFAULT 0,
    sync_status TEXT NOT NULL DEFAULT 'running',
    error_message TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pao_unique
    ON pinnacle_archive_odds(match_id, market_type, selection,
                             IFNULL(handicap_or_total, -999));
CREATE INDEX IF NOT EXISTS idx_ma_kickoff ON matches_archive(kickoff_at);
CREATE INDEX IF NOT EXISTS idx_ma_status ON matches_archive(match_status);
CREATE INDEX IF NOT EXISTS idx_ma_league ON matches_archive(league_key);
CREATE INDEX IF NOT EXISTS idx_ma_country ON matches_archive(country);
CREATE INDEX IF NOT EXISTS idx_ma_competition ON matches_archive(competition);
CREATE INDEX IF NOT EXISTS idx_pao_match ON pinnacle_archive_odds(match_id);
CREATE INDEX IF NOT EXISTS idx_pao_closing ON pinnacle_archive_odds(closing_odds);
"""

_init_lock = threading.Lock()
_inited = False


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db() -> None:
    global _inited
    with _init_lock:
        if _inited:
            return
        con = db()
        con.executescript(_SCHEMA)
        cols = [r[1] for r in con.execute("PRAGMA table_info(matches_archive)")]
        if "round_no" not in cols:
            con.execute("ALTER TABLE matches_archive ADD COLUMN round_no INTEGER")
        if "source_event_id_alt" not in cols:
            con.execute("ALTER TABLE matches_archive ADD COLUMN source_event_id_alt TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ma_alt ON matches_archive(source_event_id_alt)")
        con.commit()
        con.close()
        _inited = True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- client

def _get(path: str, params: dict | None = None) -> dict:
    """GET SteamWatch API with retries/backoff. Returns parsed JSON."""
    qs = ""
    if params:
        from urllib.parse import urlencode
        qs = "?" + urlencode(params)
    url = SW_BASE + path + qs
    last_err = None
    for attempt in range(SW_RETRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": SW_UA})
            with urllib.request.urlopen(req, timeout=SW_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"SteamWatch request failed: {url}: {last_err}")


# ---------------------------------------------------------------- market rows

def _market_rows(sw_row: dict) -> list[dict]:
    """Split one SteamWatch closing-lines row into per-selection records."""
    mt = sw_row.get("market_type")
    line = sw_row.get("close_line")
    cap = sw_row.get("captured_at")
    mbk = sw_row.get("minutes_before_kickoff")
    rows = []
    if mt == "1x2":
        for sel, key in (("Home Win", "close_home"),
                         ("Draw", "close_draw"),
                         ("Away Win", "close_away")):
            v = sw_row.get(key)
            if v is not None:
                rows.append({"market_type": "1x2", "market_name": "1X2",
                             "selection": sel, "handicap_or_total": None,
                             "odds": v, "captured_at": cap,
                             "minutes_before_kickoff": mbk})
    elif mt == "asian_handicap":
        if line is not None:
            if sw_row.get("close_home_price") is not None:
                rows.append({"market_type": "asian_handicap",
                             "market_name": "AH",
                             "selection": "Home",
                             "handicap_or_total": line,
                             "odds": sw_row["close_home_price"],
                             "captured_at": cap,
                             "minutes_before_kickoff": mbk})
            if sw_row.get("close_away_price") is not None:
                rows.append({"market_type": "asian_handicap",
                             "market_name": "AH",
                             "selection": "Away",
                             "handicap_or_total": line,
                             "odds": sw_row["close_away_price"],
                             "captured_at": cap,
                             "minutes_before_kickoff": mbk})
    elif mt == "totals":
        if line is not None:
            if sw_row.get("close_over_price") is not None:
                rows.append({"market_type": "totals", "market_name": "Totals",
                             "selection": "Over",
                             "handicap_or_total": line,
                             "odds": sw_row["close_over_price"],
                             "captured_at": cap,
                             "minutes_before_kickoff": mbk})
            if sw_row.get("close_under_price") is not None:
                rows.append({"market_type": "totals", "market_name": "Totals",
                             "selection": "Under",
                             "handicap_or_total": line,
                             "odds": sw_row["close_under_price"],
                             "captured_at": cap,
                             "minutes_before_kickoff": mbk})
    return rows


def _norm_team(name: str) -> str:
    return " ".join((name or "").lower().split())


def _find_or_create_match(con: sqlite3.Connection, league_key: str,
                          home: str, away: str, kickoff: str,
                          source_event_id: str | None = None) -> sqlite3.Row:
    """Find existing archive match by (league, teams, kickoff) or event id;
    create it when missing. Never duplicates."""
    country, comp = LEAGUES.get(league_key, ("", ""))
    if source_event_id:
        row = con.execute(
            "SELECT * FROM matches_archive WHERE source_event_id=?",
            (source_event_id,)).fetchone()
        if row:
            return row
    row = con.execute(
        "SELECT * FROM matches_archive WHERE league_key=? AND "
        "LOWER(home_team)=? AND LOWER(away_team)=? AND kickoff_at=?",
        (league_key, _norm_team(home), _norm_team(away), kickoff)).fetchone()
    if row:
        if source_event_id and not row["source_event_id"]:
            con.execute("UPDATE matches_archive SET source_event_id=?, "
                        "updated_at=? WHERE id=?",
                        (source_event_id, _now_iso(), row["id"]))
            con.commit()
            row = con.execute("SELECT * FROM matches_archive WHERE id=?",
                              (row["id"],)).fetchone()
        return row
    now = _now_iso()
    kickoff_dt = _parse_kickoff(kickoff)
    status = "upcoming" if kickoff_dt and kickoff_dt > _utc_now() else "finished"
    con.execute(
        "INSERT INTO matches_archive(source_event_id, home_team, away_team, "
        "country, competition, league_key, kickoff_at, match_status, source, "
        "closing_pending, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (source_event_id, home, away, country, comp, league_key, kickoff,
         status, "steamwatch", 1 if status == "finished" else 0, now, now))
    con.commit()
    return con.execute(
        "SELECT * FROM matches_archive WHERE league_key=? AND "
        "LOWER(home_team)=? AND LOWER(away_team)=? AND kickoff_at=?",
        (league_key, _norm_team(home), _norm_team(away), kickoff)).fetchone()


def _parse_kickoff(ts: str) -> datetime | None:
    """SteamWatch returns naive UTC timestamps — treat them as UTC."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:  # noqa: BLE001
        return None


def _upsert_odds(con: sqlite3.Connection, match_id: int, rec: dict,
                 kind: str) -> bool:
    """kind: 'closing' (minutes_before_kickoff==0) or 'prematch' (snapshot).
    Insert or update without duplicating markets."""
    existing = con.execute(
        "SELECT id, closing_odds, current_prematch_odds FROM "
        "pinnacle_archive_odds WHERE match_id=? AND market_type=? AND "
        "selection=? AND IFNULL(handicap_or_total,-999)=?",
        (match_id, rec["market_type"], rec["selection"],
         rec["handicap_or_total"] if rec["handicap_or_total"] is not None
         else -999)).fetchone()
    now = _now_iso()
    if kind == "closing":
        if existing:
            if existing["closing_odds"] is None:
                con.execute(
                    "UPDATE pinnacle_archive_odds SET closing_odds=?, "
                    "closing_timestamp=?, source_updated_at=?, collected_at=? "
                    "WHERE id=?",
                    (rec["odds"], rec["captured_at"], rec["captured_at"],
                     now, existing["id"]))
                return True
            return False
        con.execute(
            "INSERT INTO pinnacle_archive_odds(match_id, market_type, "
            "market_name, selection, handicap_or_total, closing_odds, "
            "closing_timestamp, source_updated_at, collected_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (match_id, rec["market_type"], rec["market_name"],
             rec["selection"], rec["handicap_or_total"], rec["odds"],
             rec["captured_at"], rec["captured_at"], now))
        return True
    # prematch snapshot
    if existing:
        if existing["current_prematch_odds"] is None or existing[
                "closing_odds"] is None:
            con.execute(
                "UPDATE pinnacle_archive_odds SET current_prematch_odds=?, "
                "source_updated_at=? WHERE id=?",
                (rec["odds"], rec["captured_at"], existing["id"]))
            return True
        return False
    con.execute(
        "INSERT INTO pinnacle_archive_odds(match_id, market_type, "
        "market_name, selection, handicap_or_total, current_prematch_odds, "
        "source_updated_at, collected_at) VALUES(?,?,?,?,?,?,?,?)",
        (match_id, rec["market_type"], rec["market_name"], rec["selection"],
         rec["handicap_or_total"], rec["odds"], rec["captured_at"], now))
    return True


def _append_snapshot(con: sqlite3.Connection, match_id: int, rec: dict,
                     sw_row_id: int) -> None:
    row = con.execute("SELECT snapshots_json FROM matches_archive WHERE id=?",
                      (match_id,)).fetchone()
    try:
        snaps = json.loads(row["snapshots_json"] or "[]")
    except Exception:  # noqa: BLE001
        snaps = []
    key = (rec["market_type"], rec["selection"], rec["handicap_or_total"],
           rec["captured_at"], rec["minutes_before_kickoff"])
    if any((s["market_type"], s["selection"], s["handicap_or_total"],
            s["captured_at"], s["minutes_before_kickoff"]) == key
           for s in snaps):
        return
    snaps.append({"sw_row_id": sw_row_id, "market_type": rec["market_type"],
                  "market_name": rec["market_name"], "selection":
                  rec["selection"],
                  "handicap_or_total": rec["handicap_or_total"],
                  "odds": rec["odds"], "captured_at": rec["captured_at"],
                  "minutes_before_kickoff": rec["minutes_before_kickoff"]})
    con.execute("UPDATE matches_archive SET snapshots_json=? WHERE id=?",
                (json.dumps(snaps, ensure_ascii=False), match_id))


# ---------------------------------------------------------------- sync: upcoming

def sync_upcoming() -> dict:
    """Etap 1-2: fetch upcoming matches with opening + current prematch odds."""
    init_db()
    con = db()
    log_id = con.execute(
        "INSERT INTO archive_sync_log(sync_started_at, sync_status) "
        "VALUES(?, 'running')", (_now_iso(),)).lastrowid or 0
    con.commit()
    stats = {"received": 0, "created": 0, "updated": 0, "failed": 0}
    try:
        for league_key in LEAGUES:
            try:
                data = _get("/matches", {"league": league_key,
                                         "upcoming_only": "true",
                                         "limit": 100})
            except Exception as e:  # noqa: BLE001
                stats["failed"] += 1
                _log_error(con, log_id, f"{league_key}: {e}")
                continue
            events = data if isinstance(data, list) else data.get("matches",
                                                                  [])
            stats["received"] += len(events)
            for ev in events:
                try:
                    kickoff = ev.get("commence_time") or ""
                    if not kickoff:
                        continue
                    m = _find_or_create_match(
                        con, league_key, ev["home_team"], ev["away_team"],
                        kickoff, str(ev.get("id") or "") or None)
                    created = m["match_status"] is not None
                    if created:
                        stats["updated"] += 1
                    # opening + current odds (1x2 market)
                    for sel, okey, ckey in (
                            ("Home Win", "opening_home_odds",
                             "current_home_odds"),
                            ("Draw", "opening_draw_odds",
                             "current_draw_odds"),
                            ("Away Win", "opening_away_odds",
                             "current_away_odds")):
                        o = ev.get(okey)
                        c = ev.get(ckey)
                        if o is None and c is None:
                            continue
                        _upsert_opening_current(con, m["id"], sel, o, c,
                                                kickoff)
                except Exception as e:  # noqa: BLE001
                    stats["failed"] += 1
                    _log_error(con, log_id,
                               f"{league_key} event {ev.get('id')}: {e}")
            time.sleep(SW_SLEEP)
        _finish_log(con, log_id, stats, "ok")
    except Exception as e:  # noqa: BLE001
        _finish_log(con, log_id, stats, "error", str(e))
    con.close()
    return stats


def _upsert_opening_current(con: sqlite3.Connection, match_id: int,
                            selection: str, opening, current,
                            kickoff: str) -> None:
    existing = con.execute(
        "SELECT id, opening_odds, current_prematch_odds FROM "
        "pinnacle_archive_odds WHERE match_id=? AND market_type='1x2' AND "
        "selection=?", (match_id, selection)).fetchone()
    now = _now_iso()
    if existing:
        con.execute(
            "UPDATE pinnacle_archive_odds SET "
            "opening_odds=COALESCE(opening_odds,?), "
            "current_prematch_odds=COALESCE(?,current_prematch_odds), "
            "source_updated_at=? WHERE id=?",
            (opening, current, now, existing["id"]))
        return
    con.execute(
        "INSERT INTO pinnacle_archive_odds(match_id, market_type, "
        "market_name, selection, handicap_or_total, opening_odds, "
        "current_prematch_odds, source_updated_at, collected_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (match_id, "1x2", "1X2", selection, None, opening, current, now,
         now))


def _log_error(con: sqlite3.Connection, log_id: int, msg: str) -> None:
    con.execute("UPDATE archive_sync_log SET error_message=COALESCE("
                "error_message || ' | ' || ?, ?) WHERE id=?",
                (msg[:400], msg[:400], log_id))
    con.commit()


def _finish_log(con: sqlite3.Connection, log_id: int, stats: dict,
                status: str, error: str | None = None) -> None:
    con.execute(
        "UPDATE archive_sync_log SET sync_finished_at=?, records_received=?, "
        "records_created=?, records_updated=?, records_failed=?, "
        "sync_status=?, error_message=COALESCE(error_message,?) WHERE id=?",
        (_now_iso(), stats["received"], stats["created"], stats["updated"],
         stats["failed"], status, error, log_id))
    con.commit()


# ---------------------------------------------------------------- sync: closing

def sync_closings(pages_per_league: int = 3) -> dict:
    """Etap 2-4: pull latest closing-lines pages per league (newest first),
    upsert closings, snapshot history, promote finished matches."""
    init_db()
    con = db()
    log_id = con.execute(
        "INSERT INTO archive_sync_log(sync_started_at, sync_status) "
        "VALUES(?, 'running')", (_now_iso(),)).lastrowid or 0
    con.commit()
    stats = {"received": 0, "created": 0, "updated": 0, "failed": 0}
    try:
        for league_key in LEAGUES:
            known_ids: set[int] = set()
            for page in range(pages_per_league):
                try:
                    data = _get("/closing-lines",
                                {"league": league_key, "limit": SW_PAGE,
                                 "offset": page * SW_PAGE})
                except Exception as e:  # noqa: BLE001
                    stats["failed"] += 1
                    _log_error(con, log_id, f"{league_key}: {e}")
                    break
                rows = data.get("closing_lines") or []
                stats["received"] += len(rows)
                new_in_page = 0
                for row in rows:
                    if row["id"] in known_ids:
                        continue
                    known_ids.add(row["id"])
                    new_in_page += 1
                    try:
                        _import_closing_row(con, league_key, row, stats)
                    except Exception as e:  # noqa: BLE001
                        stats["failed"] += 1
                        _log_error(con, log_id,
                                   f"{league_key} row {row.get('id')}: {e}")
                if new_in_page == 0:
                    break  # reached already-imported history
                time.sleep(SW_SLEEP)
        _finish_log(con, log_id, stats, "ok")
    except Exception as e:  # noqa: BLE001
        _finish_log(con, log_id, stats, "error", str(e))
    con.close()
    return stats


def _import_closing_row(con: sqlite3.Connection, league_key: str,
                        row: dict, stats: dict) -> None:
    m = _find_or_create_match(con, league_key, row["home_team"],
                              row["away_team"], row["kickoff_time"],
                              row.get("match_id"))
    recs = _market_rows(row)
    mbk = row.get("minutes_before_kickoff")
    for rec in recs:
        # SteamWatch "closing line" = snapshot closest to kickoff for that
        # market/selection/line. A later-captured (smaller minutes) snapshot
        # always wins as closing; earlier ones stay as prematch snapshots.
        cur = con.execute(
            "SELECT id, closing_odds FROM pinnacle_archive_odds WHERE "
            "match_id=? AND market_type=? AND selection=? AND "
            "IFNULL(handicap_or_total,-999)=?",
            (m["id"], rec["market_type"], rec["selection"],
             rec["handicap_or_total"] if rec["handicap_or_total"] is not None
             else -999)).fetchone()
        is_closing = cur is None or cur["closing_odds"] is None
        changed = _upsert_odds(con, m["id"], rec,
                               "closing" if is_closing else "prematch")
        if changed:
            if is_closing:
                stats["updated"] += 1
            else:
                stats["created"] += 1
        _append_snapshot(con, m["id"], rec, row["id"])
    # promote to finished once kickoff passed (keep closing_pending when the
    # minutes==0 row has not appeared yet)
    ko = _parse_kickoff(row["kickoff_time"])
    now = _now_iso()
    has_closing = con.execute(
        "SELECT 1 FROM pinnacle_archive_odds WHERE match_id=? AND "
        "closing_odds IS NOT NULL LIMIT 1", (m["id"],)).fetchone()
    if ko and ko <= _utc_now():
        closing_pending = 0 if has_closing else 1
        con.execute(
            "UPDATE matches_archive SET match_status='finished', "
            "closing_pending=?, updated_at=? WHERE id=? AND "
            "match_status!='finished'",
            (closing_pending, now, m["id"]))
        # refresh pending flag for already-finished matches too
        con.execute(
            "UPDATE matches_archive SET closing_pending=?, updated_at=? "
            "WHERE id=? AND match_status='finished'",
            (closing_pending, now, m["id"]))
    con.commit()


def backfill_history(max_pages_per_league: int = 40) -> dict:
    """Etap 10: full historical walk per league via offset pagination.
    Incremental: stops paging a league when a page yields no new rows."""
    init_db()
    con = db()
    log_id = con.execute(
        "INSERT INTO archive_sync_log(sync_started_at, sync_status) "
        "VALUES(?, 'running')", (_now_iso(),)).lastrowid or 0
    con.commit()
    stats = {"received": 0, "created": 0, "updated": 0, "failed": 0}
    try:
        for league_key in LEAGUES:
            seen: set[int] = set()
            for page in range(max_pages_per_league):
                try:
                    data = _get("/closing-lines",
                                {"league": league_key, "limit": SW_PAGE,
                                 "offset": page * SW_PAGE})
                except Exception as e:  # noqa: BLE001
                    stats["failed"] += 1
                    _log_error(con, log_id, f"{league_key}: {e}")
                    break
                rows = data.get("closing_lines") or []
                stats["received"] += len(rows)
                new_rows = [r for r in rows if r["id"] not in seen]
                if not new_rows:
                    break
                for row in new_rows:
                    seen.add(row["id"])
                    try:
                        _import_closing_row(con, league_key, row, stats)
                    except Exception as e:  # noqa: BLE001
                        stats["failed"] += 1
                        _log_error(con, log_id,
                                   f"{league_key} row {row.get('id')}: {e}")
                if len(rows) < SW_PAGE:
                    break
                time.sleep(SW_SLEEP)
        _finish_log(con, log_id, stats, "ok")
    except Exception as e:  # noqa: BLE001
        _finish_log(con, log_id, stats, "error", str(e))
    con.close()
    return stats


def backfill_openings(max_pages_per_league: int = 20) -> dict:
    """Fill Opening (and missing Closing) for historical matches from
    /api/matches?upcoming_only=false; remember alt event id for line history."""
    init_db()
    con = db()
    log_id = con.execute(
        "INSERT INTO archive_sync_log(sync_started_at, sync_status) "
        "VALUES(?, 'running')", (_now_iso(),)).lastrowid or 0
    con.commit()
    stats = {"received": 0, "created": 0, "updated": 0, "failed": 0}
    try:
        for league_key in LEAGUES:
            for page in range(max_pages_per_league):
                try:
                    data = _get("/matches", {"league": league_key,
                                             "upcoming_only": "false",
                                             "limit": 200,
                                             "offset": page * 200})
                except Exception as e:  # noqa: BLE001
                    stats["failed"] += 1
                    _log_error(con, log_id, f"{league_key}: {e}")
                    break
                items = data if isinstance(data, list) else data.get(
                    "matches", [])
                stats["received"] += len(items)
                if not items:
                    break
                for ev in items:
                    if not ev.get("odds_count"):
                        continue
                    try:
                        m = _find_or_create_match(
                            con, league_key, ev["home_team"],
                            ev["away_team"], ev["commence_time"],
                            str(ev.get("id") or "") or None)
                        # remember the /matches id for line-history lookups
                        alt = str(ev.get("id") or "")
                        if alt and m["source_event_id_alt"] != alt:
                            con.execute(
                                "UPDATE matches_archive SET "
                                "source_event_id_alt=? WHERE id=?",
                                (alt, m["id"]))
                        o = (ev.get("opening_home_odds"),
                             ev.get("opening_draw_odds"),
                             ev.get("opening_away_odds"))
                        c = (ev.get("current_home_odds"),
                             ev.get("current_draw_odds"),
                             ev.get("current_away_odds"))
                        for sel, opening, current in (
                                ("Home Win", o[0], c[0]),
                                ("Draw", o[1], c[1]),
                                ("Away Win", o[2], c[2])):
                            row = con.execute(
                                "SELECT id, opening_odds, closing_odds FROM "
                                "pinnacle_archive_odds WHERE match_id=? AND "
                                "market_type='1x2' AND selection=?",
                                (m["id"], sel)).fetchone()
                            if row is None and (opening is not None or
                                                current is not None):
                                con.execute(
                                    "INSERT INTO pinnacle_archive_odds("
                                    "match_id, market_type, market_name, "
                                    "selection, opening_odds, closing_odds, "
                                    "collected_at) VALUES(?,?,?,?,?,?,?)",
                                    (m["id"], "1x2", "1X2", sel, opening,
                                     current, _now_iso()))
                                stats["created"] += 1
                                continue
                            if row is None:
                                continue
                            changed = False
                            if row["opening_odds"] is None and opening is not None:
                                con.execute(
                                    "UPDATE pinnacle_archive_odds SET "
                                    "opening_odds=? WHERE id=?",
                                    (opening, row["id"]))
                                changed = True
                            if row["closing_odds"] is None and current is not None:
                                con.execute(
                                    "UPDATE pinnacle_archive_odds SET "
                                    "closing_odds=?, closing_timestamp=? "
                                    "WHERE id=?",
                                    (current, ev.get("commence_time"),
                                     row["id"]))
                                changed = True
                            if changed:
                                stats["updated"] += 1
                        con.execute(
                            "UPDATE matches_archive SET closing_pending=0, "
                            "updated_at=? WHERE id=? AND closing_pending=1 "
                            "AND EXISTS (SELECT 1 FROM pinnacle_archive_odds "
                            "o WHERE o.match_id=matches_archive.id AND "
                            "o.closing_odds IS NOT NULL)",
                            (_now_iso(), m["id"]))
                    except Exception as e:  # noqa: BLE001
                        stats["failed"] += 1
                        _log_error(con, log_id,
                                   f"{league_key} ev {ev.get('id')}: {e}")
                if len(items) < 200:
                    break
                time.sleep(SW_SLEEP)
        _finish_log(con, log_id, stats, "ok")
    except Exception as e:  # noqa: BLE001
        _finish_log(con, log_id, stats, "error", str(e))
    con.close()
    return stats


def get_line_history(match_id: int) -> dict:
    """Full Pinnacle line movement for a match from /api/matches/{alt_id}."""
    init_db()
    con = db()
    m = con.execute("SELECT source_event_id_alt, snapshots_json FROM "
                    "matches_archive WHERE id=?", (match_id,)).fetchone()
    con.close()
    if not m:
        return {"history": []}
    alt = m["source_event_id_alt"]
    if not alt:
        # fallback: near-kickoff snapshots only
        try:
            snaps = json.loads(m["snapshots_json"] or "[]")
        except Exception:  # noqa: BLE001
            snaps = []
        out = [{"timestamp": s.get("captured_at"),
                "home_odds": s["odds"] if s.get("selection") == "Home Win" else None,
                "draw_odds": s["odds"] if s.get("selection") == "Draw" else None,
                "away_odds": s["odds"] if s.get("selection") == "Away Win" else None,
                "market_type": s.get("market_type"),
                "selection": s.get("selection"),
                "handicap_or_total": s.get("handicap_or_total")}
               for s in snaps]
        return {"history": out, "limited": True}
    return {"history": _get(f"/matches/{alt}").get("odds_history", [])}


ANCHOR_LEAGUES = {
    "soccer_epl": ("England", "Premier League"),
    "soccer_spain_la_liga": ("Spain", "LaLiga"),
    "soccer_germany_bundesliga": ("Germany", "Bundesliga"),
    "soccer_italy_serie_a": ("Italy", "Serie A"),
    "soccer_france_ligue_one": ("France", "Ligue 1"),
    "soccer_uefa_champs_league": ("Europe", "Champions League"),
}


def _anchor_team_ids(fs_competition: str, n: int = 2) -> list:
    """FS team ids for anchor teams, evenly spaced inside the league table."""
    try:
        data = json.load(open(f"{APP_DIR}/leagues_data.json"))
    except Exception:  # noqa: BLE001
        return []
    for country, champ in ANCHOR_LEAGUES.values():
        block = data.get(country, {})
        teams = block.get(champ, []) if isinstance(block, dict) else []
        if teams and champ == fs_competition:
            ids = [t.get("id") for t in teams
                   if isinstance(t, dict) and t.get("id")]
            if len(ids) <= n:
                return ids
            step = len(ids) / (n + 1)
            return [ids[int(step * (i + 1))] for i in range(n)]
    return []


def _parse_round_number(label: str):
    label = (label or "").strip()
    m = re.search(r"Round\s+(\d+)", label, re.IGNORECASE)
    return int(m.group(1)) if m else None


_ANCHORS_STATE = f"{APP_DIR}/_round_anchors_state.json"


def _anchors_stale(min_hours: int = 168) -> bool:
    try:
        import json as _json
        st = _json.load(open(_ANCHORS_STATE))
        last = datetime.fromisoformat(st["last"])
        return (datetime.utcnow() - last).total_seconds() > min_hours * 3600
    except Exception:  # noqa: BLE001
        return True


def _anchors_touch() -> None:
    try:
        import json as _json
        _json.dump({"last": datetime.utcnow().isoformat()},
                   open(_ANCHORS_STATE, "w"))
    except Exception:  # noqa: BLE001
        pass


def fetch_round_anchors(max_teams: int = 3, max_details: int = 6,
                        force: bool = False) -> dict:
    if not force and not _anchors_stale():
        return {"skipped": "fresh"}
    """Калибровка туров: реальные номера туров по Flashscore.

    Для каждой лиги берём 2 команды-якоря, их /teams/results (2 страницы),
    выбираем до max_details матчей-кандидатов равномерно по времени и для
    каждого уточняем тур через /matches/details (tournament.name =
    "Round N"). Якоря пишутся в archive_round_anchor (с ordinal),
    recompute_rounds применяет сдвиг от ближайшего якоря.
    """
    init_db()
    con = db()
    try:
        from seriea_fixtures import _http_get_json as _fs_get
        from laliga_fixtures import HOST as FS_HOST
    except Exception as e:  # noqa: BLE001
        con.close()
        return {"error": f"flashscore import: {e}"}
    stats = {"anchors": 0, "failed": 0}
    for league_key, (country, comp) in ANCHOR_LEAGUES.items():
        team_ids = _anchor_team_ids(comp, max_teams)
        cands = []
        for tid in team_ids:
            for page in (1, 2, 3):
                try:
                    raw = _fs_get(f"https://{FS_HOST}/api/flashscore/v2/"
                                  f"teams/results?team_id={tid}&page={page}")
                except Exception:  # noqa: BLE001
                    raw = None
                if not isinstance(raw, list):
                    break
                for env in raw:
                    env_name = (env.get("name") or "") + " " + (
                        env.get("full_name") or "")
                    if comp.lower() not in env_name.lower():
                        continue
                    for m in env.get("matches", []) or []:
                        ts = m.get("timestamp")
                        if not ts:
                            continue
                        cands.append((int(ts), m.get("match_id")))
                if len(cands) >= max_details * 2:
                    break
            time.sleep(SW_SLEEP)
        if not cands:
            continue
        cands.sort()
        # spread evenly
        step = max(1, len(cands) // max_details)
        picked = [cands[i] for i in range(0, len(cands), step)][:max_details]
        for ts, fs_mid in picked:
            if not fs_mid:
                continue
            try:
                det = _fs_get(f"https://{FS_HOST}/api/flashscore/v2/"
                              f"matches/details?match_id={fs_mid}")
            except Exception:  # noqa: BLE001
                det = None
            if not isinstance(det, dict):
                stats["failed"] += 1
                time.sleep(SW_SLEEP)
                continue
            tour = det.get("tournament") or {}
            real = _parse_round_number(_round_label_from_tournament(tour))
            if not real:
                time.sleep(SW_SLEEP)
                continue
            mdate = datetime.fromtimestamp(
                int(ts), tz=timezone.utc).replace(tzinfo=None)
            iso = mdate.isoformat()
            season = _season_of(mdate)
            home = (det.get("home_team") or {})
            away = (det.get("away_team") or {})
            hname = (home.get("name") if isinstance(home, dict) else "") or ""
            aname = (away.get("name") if isinstance(away, dict) else "") or ""
            # ordinal of this anchor fixture in our data
            ordv = None
            for tbl, cols in (("matches_archive", "home_team, away_team, kickoff_at"),
                              ("archive_round_calib", "home_team, away_team, kickoff_at")):
                if ordv:
                    break
                for r in con.execute(
                        f"SELECT home_team, away_team, kickoff_at FROM {tbl} "
                        "WHERE league_key=?", (league_key,)).fetchall():
                    ko = _parse_kickoff(r["kickoff_at"])
                    if not ko or abs((ko.replace(tzinfo=None) - mdate).total_seconds()) > 36 * 3600:
                        continue
                    if (_fuzzy_team_eq(r["home_team"], hname) and
                            _fuzzy_team_eq(r["away_team"], aname)):
                        ordv = ordinal_lookup(con, league_key, r["kickoff_at"],
                                              r["home_team"], r["away_team"])
                        break
            if ordv is None:
                time.sleep(SW_SLEEP)
                continue
            con.execute(
                "INSERT INTO archive_round_anchor(league_key, season, "
                "anchor_date, home_team, away_team, real_round, ordinal_round)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(league_key, season, "
                "anchor_date, home_team, away_team) DO UPDATE SET "
                "real_round=excluded.real_round, "
                "ordinal_round=excluded.ordinal_round",
                (league_key, season, iso, hname, aname, real, ordv))
            stats["anchors"] += 1
            time.sleep(SW_SLEEP)
    con.commit()
    con.close()
    _anchors_touch()
    return stats


def _round_label_from_tournament(tour: dict) -> str:
    if isinstance(tour, dict):
        return tour.get("name") or tour.get("full_name") or ""
    return ""


def ordinal_lookup(con: sqlite3.Connection, league_key: str, kickoff: str,
                   home: str, away: str, anchor_date: str = None):
    """Ordinal round of one fixture (must match recompute_rounds counters).

    If kickoff is None, the fixture is located by anchor_date (±36h) and
    fuzzy team names instead of an exact kickoff string."""
    rows = []
    have = set()
    for m in con.execute(
            "SELECT league_key, kickoff_at, home_team, away_team "
            "FROM matches_archive WHERE league_key=?", (league_key,)).fetchall():
        have.add((_norm_team(m["home_team"]), _norm_team(m["away_team"]),
                  m["kickoff_at"]))
        rows.append((m["kickoff_at"], m["home_team"], m["away_team"]))
    for c in con.execute(
            "SELECT league_key, kickoff_at, home_team, away_team "
            "FROM archive_round_calib WHERE league_key=?", (league_key,)).fetchall():
        key = (_norm_team(c["home_team"]), _norm_team(c["away_team"]),
               c["kickoff_at"])
        if key in have:
            continue
        rows.append((c["kickoff_at"], c["home_team"], c["away_team"]))
    ko0 = _parse_kickoff(kickoff)
    rows.sort(key=lambda r: _parse_kickoff(r[0]) or ko0)
    h = _norm_team(home)
    a = _norm_team(away)
    counts = {}
    for _ko_s, hm, aw in rows:
        ko = _parse_kickoff(_ko_s)
        if not ko:
            continue
        season = _season_of(ko)
        key = (league_key, season)
        counts.setdefault(key, {})
        hm_n = _norm_team(hm)
        aw_n = _norm_team(aw)
        rh = counts[key].get(hm_n, 0) + 1
        counts[key][hm_n] = rh
        ra = counts[key].get(aw_n, 0) + 1
        counts[key][aw_n] = ra
        team_ok = ((hm_n == h or _fuzzy_team_eq(hm, h)) and
                   (aw_n == a or _fuzzy_team_eq(aw, a)))
        date_ok = (_ko_s == kickoff) if kickoff else (
            anchor_date and (ko2 := _parse_kickoff(anchor_date)) and
            abs((ko.replace(tzinfo=None) - ko2.replace(tzinfo=None)
                 ).total_seconds()) <= 36 * 3600)
        if team_ok and date_ok:
            return min(rh, ra)
    return None


# ---------------------------------------------------------------- queries

def _season_of(ko) -> str:
    y = ko.year if ko.month >= 7 else ko.year - 1
    return f"{y}/{str(y + 1)[2:]}"


def _fuzzy_team_eq(a: str, b: str) -> bool:
    a = _norm_team(a)
    b = _norm_team(b)
    if a == b:
        return True
    ta = set(a.split()) - {"fc", "cf", "afc", "club", "the", "de"}
    tb = set(b.split()) - {"fc", "cf", "afc", "club", "the", "de"}
    inter = ta & tb
    if not inter:
        return False
    # "tottenham" ⊆ "tottenham hotspur" — короткое FS-имя совпадает с полным
    if ta <= tb or tb <= ta:
        return True
    # частичное совпадение (man united / manchester united): допустимо,
    # ложные пары отсекаются проверкой ОБЕИХ команд + даты матча
    ambiguous = {"city", "united", "manchester"} >= inter
    return not ambiguous


def recompute_rounds(con: sqlite3.Connection) -> int:
    """Тур чемпионата.

    1) Порядковый номер: для каждой команды её N-й матч в (лига, сезон)
       по времени старта; учитываются матчи архива И калибровочные
       (archive_round_calib — полный список /api/matches, даже без
       коэффициентов). Раунд матча = min(номеров хозяев и гостей).
    2) Калибровка по Flashscore-анкорам (archive_round_anchor):
       real_round якорного матча известен точно ("Round N" из
       /matches/details); сдвиг = real − ordinal применяется кусочно —
       от ближайшего по дате якоря того же (лига, сезон).
    """
    # ordinal counters over archive + calib (dedup: calib rows already
    # present as archive matches are skipped)
    have = set()
    rows = []
    for m in con.execute(
            "SELECT league_key, kickoff_at, home_team, away_team "
            "FROM matches_archive").fetchall():
        ko = _parse_kickoff(m["kickoff_at"])
        if not ko:
            continue
        have.add((m["league_key"], _norm_team(m["home_team"]),
                  _norm_team(m["away_team"]), m["kickoff_at"]))
        rows.append((m["league_key"], m["kickoff_at"], m["home_team"],
                     m["away_team"], ko))
    for c in con.execute(
            "SELECT league_key, kickoff_at, home_team, away_team "
            "FROM archive_round_calib").fetchall():
        key = (c["league_key"], _norm_team(c["home_team"]),
               _norm_team(c["away_team"]), c["kickoff_at"])
        if key in have:
            continue
        ko = _parse_kickoff(c["kickoff_at"])
        if not ko:
            continue
        rows.append((c["league_key"], c["kickoff_at"], c["home_team"],
                     c["away_team"], ko))
    rows.sort(key=lambda r: r[4])

    counts: dict = {}
    ordinal: dict = {}
    for lk, _ko_s, home, away, ko in rows:
        season = _season_of(ko)
        key = (lk, season)
        h = _norm_team(home)
        a = _norm_team(away)
        counts.setdefault(key, {})
        rh = counts[key].get(h, 0) + 1
        counts[key][h] = rh
        ra = counts[key].get(a, 0) + 1
        counts[key][a] = ra
        ordinal[(lk, _norm_team(home), _norm_team(away),
                 _ko_s)] = min(rh, ra)

    # anchors grouped per (league, season), sorted by date
    anchors: dict = {}
    for a in con.execute(
            "SELECT league_key, season, anchor_date, home_team, away_team, "
            "real_round, ordinal_round FROM archive_round_anchor").fetchall():
        anchors.setdefault((a["league_key"], a["season"]), []).append(a)
    for v in anchors.values():
        v.sort(key=lambda x: x["anchor_date"])

    updates = []
    for m in con.execute(
            "SELECT id, league_key, kickoff_at, home_team, away_team, "
            "round_no FROM matches_archive").fetchall():
        ko = _parse_kickoff(m["kickoff_at"])
        if not ko:
            continue
        season = _season_of(ko)
        base = ordinal.get((m["league_key"], _norm_team(m["home_team"]),
                            _norm_team(m["away_team"]), m["kickoff_at"]))
        if base is None:
            continue
        rnd = base
        alist = anchors.get((m["league_key"], season)) or []
        if alist:
            # closest anchor by date
            best = min(alist, key=lambda x: abs(
                (_parse_kickoff(x["anchor_date"]) or ko) - ko))
            if best["ordinal_round"] and best["real_round"]:
                rnd = base + (best["real_round"] - best["ordinal_round"])
        rnd = max(1, rnd)
        if m["round_no"] != rnd:
            updates.append((rnd, m["id"]))
    if updates:
        con.executemany("UPDATE matches_archive SET round_no=? WHERE id=?",
                        updates)
        con.commit()
    return len(updates)


def archive_stats() -> dict:
    init_db()
    con = db()
    q = con.execute
    total = q("SELECT COUNT(*) c FROM matches_archive").fetchone()["c"]
    finished = q("SELECT COUNT(*) c FROM matches_archive WHERE "
                 "match_status='finished'").fetchone()["c"]
    upcoming = q("SELECT COUNT(*) c FROM matches_archive WHERE "
                 "match_status='upcoming'").fetchone()["c"]
    with_closing = q("SELECT COUNT(DISTINCT match_id) c FROM "
                     "pinnacle_archive_odds WHERE closing_odds IS NOT "
                     "NULL").fetchone()["c"]
    pending = q("SELECT COUNT(*) c FROM matches_archive WHERE "
                "match_status='finished' AND closing_pending=1").fetchone()["c"]
    last_upd = q("SELECT MAX(updated_at) m FROM matches_archive").fetchone()["m"]
    period = q("SELECT MIN(kickoff_at) a, MAX(kickoff_at) b FROM "
               "matches_archive").fetchone()
    con.close()
    return {"total": total, "finished": finished, "upcoming": upcoming,
            "with_closing": with_closing, "closing_pending": pending,
            "last_update": last_upd,
            "history_from": period["a"], "history_to": period["b"]}


def list_matches(tab: str = "finished", date_from: str = "",
                 date_to: str = "", country: str = "", competition: str = "",
                 team: str = "", venue: str = "", market_type: str = "",
                 status: str = "", closing_only: int = 0, page: int = 1,
                 per_page: int = 50) -> dict:
    init_db()
    con = db()
    if con.execute("SELECT COUNT(*) c FROM matches_archive WHERE round_no "
                   "IS NULL").fetchone()["c"]:
        recompute_rounds(con)
    where = ["1=1"]
    args: list = []
    if tab == "upcoming":
        where.append("m.match_status='upcoming'")
    else:
        where.append("m.match_status='finished'")
    if not competition:
        # архив ограничен 8 поддерживаемыми чемпионатами
        names = sorted({v[1] for v in LEAGUES.values()})
        where.append("m.competition IN (%s)" % ",".join("?" * len(names)))
        args.extend(names)
    if date_from:
        where.append("m.kickoff_at >= ?")
        args.append(date_from)
    if date_to:
        where.append("m.kickoff_at < datetime(?, '+1 day')")
        args.append(date_to)
    if country:
        where.append("m.country = ?")
        args.append(country)
    if competition:
        where.append("m.competition = ?")
        args.append(competition)
    if team and venue == "home":
        where.append("m.home_team LIKE ?")
        args.append(f"%{team}%")
    elif team and venue == "away":
        where.append("m.away_team LIKE ?")
        args.append(f"%{team}%")
    elif team:
        where.append("(m.home_team LIKE ? OR m.away_team LIKE ?)")
        args.extend([f"%{team}%", f"%{team}%"])
    if status:
        where.append("m.match_status = ?")
        args.append(status)
    if closing_only:
        where.append("m.closing_pending = 0 AND EXISTS (SELECT 1 FROM "
                     "pinnacle_archive_odds o WHERE o.match_id=m.id AND "
                     "o.closing_odds IS NOT NULL)")
    if market_type:
        where.append("EXISTS (SELECT 1 FROM pinnacle_archive_odds o WHERE "
                     "o.match_id=m.id AND o.market_type=?)")
        args.append(market_type)
    w = " AND ".join(where)
    total = con.execute(f"SELECT COUNT(*) c FROM matches_archive m WHERE {w}",
                        args).fetchone()["c"]
    rows = con.execute(
        f"SELECT m.* FROM matches_archive m WHERE {w} "
        "ORDER BY m.kickoff_at DESC LIMIT ? OFFSET ?",
        args + [per_page, (page - 1) * per_page]).fetchall()
    out = []
    for m in rows:
        odds = con.execute(
            "SELECT * FROM pinnacle_archive_odds WHERE match_id=? "
            "ORDER BY market_type, selection", (m["id"],)).fetchall()
        out.append({"match": dict(m), "odds": [dict(o) for o in odds]})
    pages = (total + per_page - 1) // per_page
    con.close()
    return {"total": total, "page": page, "pages": pages, "items": out}


def get_match_detail(match_id: int) -> dict | None:
    init_db()
    con = db()
    m = con.execute("SELECT * FROM matches_archive WHERE id=?",
                    (match_id,)).fetchone()
    if not m:
        con.close()
        return None
    odds = [dict(o) for o in con.execute(
        "SELECT * FROM pinnacle_archive_odds WHERE match_id=? ORDER BY "
        "market_type, handicap_or_total, selection", (match_id,)).fetchall()]
    con.close()
    detail = dict(m)
    detail["odds"] = odds
    try:
        detail["snapshots"] = json.loads(m["snapshots_json"] or "[]")
    except Exception:  # noqa: BLE001
        detail["snapshots"] = []
    # movement: absolute + percent
    for o in detail["odds"]:
        o_open, o_close = o.get("opening_odds"), o.get("closing_odds")
        if o_open and o_close:
            o["abs_change"] = round(o_close - o_open, 3)
            o["pct_change"] = round((o_close / o_open - 1) * 100, 2)
        else:
            o["abs_change"] = None
            o["pct_change"] = None
    return detail


def filter_options() -> dict:
    """Options restricted to the supported league set, in canonical order."""
    init_db()
    con = db()
    active = {v[1] for v in LEAGUES.values()}
    countries, seen_c = [], set()
    comps, seen_k = [], set()
    for k, v in LEAGUES.items():
        if v[1] in seen_k:
            continue
        seen_k.add(v[1])
        if con.execute("SELECT 1 FROM matches_archive WHERE competition=? "
                       "LIMIT 1", (v[1],)).fetchone():
            comps.append(v[1])
        if v[0] not in seen_c and con.execute(
                "SELECT 1 FROM matches_archive WHERE country=? LIMIT 1",
                (v[0],)).fetchone():
            seen_c.add(v[0])
            countries.append(v[0])
    con.close()
    return {"countries": countries, "competitions": comps,
            "leagues": [{"key": k, "country": v[0], "competition": v[1]}
                        for k, v in LEAGUES.items()]}


# ---------------------------------------------------------------- export

def export_rows(tab: str = "finished", date_from: str = "",
                date_to: str = "", country: str = "", competition: str = "",
                team: str = "", venue: str = "", market_type: str = "",
                status: str = "", closing_only: int = 0) -> list[dict]:
    data = list_matches(tab=tab, date_from=date_from, date_to=date_to,
                        country=country, competition=competition,
                        venue=venue, team=team,
                        market_type=market_type, status=status,
                        closing_only=closing_only, page=1, per_page=1000000)
    rows = []
    for item in data["items"]:
        m = item["match"]
        for o in item["odds"]:
            rows.append({
                "match_id": m["id"], "home_team": m["home_team"],
                "away_team": m["away_team"], "country": m["country"],
                "competition": m["competition"], "kickoff_at": m["kickoff_at"],
                "status": m["match_status"],
                "closing_pending": "yes" if m["closing_pending"] else "no",
                "home_score": m["home_score"], "away_score": m["away_score"],
                "market_type": o["market_type"],
                "market_name": o["market_name"],
                "selection": o["selection"],
                "handicap_or_total": o["handicap_or_total"],
                "opening_odds": o["opening_odds"],
                "current_prematch_odds": o["current_prematch_odds"],
                "closing_odds": o["closing_odds"],
                "closing_timestamp": o["closing_timestamp"],
                "pct_change": o.get("pct_change"),
                "bookmaker": "Pinnacle", "source": m["source"],
            })
    return rows
