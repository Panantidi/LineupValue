"""Upcoming Matches (TZ Dec 2026) — SteamWatch-only odds for LineupValue.

Single odds source: SteamWatch public API (via pinnacle_archive._get).
No other bookmaker/aggregator may be used as odds source for this module.

Data storage reuses pinnacle_archive tables (matches_archive /
pinnacle_archive_odds) — no new tables.

Functions:
  upcoming_list()            — upcoming matches grouped metadata + 1x2 odds
  refresh_match(match_id)    — on-demand SteamWatch refresh for one match
  match_by_teams(...)        — fuzzy lookup for the analysis-page block
  lv_team_ids(...)           — LV (Flashscore) team ids by fuzzy name
  lv_match_mid(...)          — LV match id (mid) via Flashscore fixtures
"""
import json
import re
import sqlite3
import threading
import time
import unicodedata

import pinnacle_archive as pa

APP_DIR = pa.APP_DIR
_get = pa._get
LEAGUE_COMPS = {v[1] for v in pa.LEAGUES.values()}
ODDS_TTL_SECONDS = 60          # min interval between per-match SW refreshes
_MID_CACHE = {}                # key -> (ts, mid)
_MID_TTL = 12 * 3600
_LOCK = threading.Lock()


# ------------------------------------------------------------------ list

def upcoming_list(competition: str = "", date: str = "",
                  team: str = "") -> dict:
    """Upcoming matches + 1x2 odds (Opening / Current) + per-comp counts."""
    pa.init_db()
    con = pa.db()
    con.row_factory = sqlite3.Row
    where = ["m.match_status='upcoming'",
             "m.competition IN (%s)" % ",".join("?" * len(LEAGUE_COMPS))]
    args = list(LEAGUE_COMPS)
    if competition:
        where.append("m.competition=?")
        args.append(competition)
    if date:
        where.append("substr(m.kickoff_at,1,10)=?")
        args.append(date)
    if team:
        where.append("(m.home_team LIKE ? OR m.away_team LIKE ?)")
        args.extend([f"%{team}%", f"%{team}%"])
    rows = con.execute(
        "SELECT m.id, m.home_team, m.away_team, m.kickoff_at, m.country, "
        "m.competition, m.league_key, m.source_event_id, "
        "m.source_event_id_alt, "
        "o.selection, o.opening_odds, o.current_prematch_odds, "
        "o.source_updated_at "
        "FROM matches_archive m "
        "LEFT JOIN pinnacle_archive_odds o ON o.match_id=m.id "
        "AND o.market_type='1x2' "
        "WHERE " + " AND ".join(where) + " ORDER BY m.kickoff_at, m.id",
        args).fetchall()
    con.close()

    matches = {}
    comps = {}
    last_update = None
    for r in rows:
        mid = r["id"]
        if mid not in matches:
            matches[mid] = {
                "match": {
                    "id": mid,
                    "home_team": r["home_team"],
                    "away_team": r["away_team"],
                    "kickoff_at": r["kickoff_at"],
                    "country": r["country"],
                    "competition": r["competition"],
                    "source": "steamwatch",
                },
                "odds": {"Home Win": None, "Draw": None, "Away Win": None},
                "source_updated_at": None,
                "history_available": bool(r["source_event_id_alt"] or
                                          r["source_event_id"]),
            }
            c = matches[mid]
            comps.setdefault(r["competition"],
                             {"competition": r["competition"],
                              "country": r["country"], "count": 0})
            comps[r["competition"]]["count"] += 1
        it = matches[mid]
        if r["selection"] in it["odds"]:
            it["odds"][r["selection"]] = {
                "opening_odds": r["opening_odds"],
                "current_odds": r["current_prematch_odds"],
                "source_updated_at": r["source_updated_at"],
            }
        ts = r["source_updated_at"]
        if ts and (it["source_updated_at"] is None or ts > it["source_updated_at"]):
            it["source_updated_at"] = ts
        if ts and (last_update is None or ts > last_update):
            last_update = ts
    items = list(matches.values())
    return {"items": items,
            "comps": sorted(comps.values(), key=lambda c: c["competition"]),
            "last_update": last_update,
            "source": "steamwatch"}


# --------------------------------------------------- on-demand refresh

def refresh_match(match_id: int, force: bool = False) -> dict:
    """Fetch one match from SteamWatch and update Current Odds.

    Throttled: no more than one SW request per ODDS_TTL_SECONDS per match
    (central scheduler syncs every 10 min anyway; this covers the
    analysis-page-open case). Never touches Opening Odds (COALESCE).
    """
    pa.init_db()
    con = pa.db()
    con.row_factory = sqlite3.Row
    m = con.execute(
        "SELECT id, source_event_id, source_event_id_alt, kickoff_at, "
        "home_team, away_team FROM matches_archive WHERE id=?",
        (match_id,)).fetchone()
    if not m:
        con.close()
        return {"updated": False, "reason": "match_not_found"}
    sid = m["source_event_id_alt"] or m["source_event_id"]
    if not sid:
        con.close()
        return {"updated": False, "reason": "no_steamwatch_id",
                "note": "stored values are shown"}
    newest = con.execute(
        "SELECT MAX(source_updated_at) ts FROM pinnacle_archive_odds "
        "WHERE match_id=?", (match_id,)).fetchone()["ts"]
    now = time.time()
    if newest:
        try:
            import datetime
            last = datetime.datetime.fromisoformat(
                newest.replace("Z", "+00:00")).timestamp()
            if not force and now - last < ODDS_TTL_SECONDS:
                con.close()
                return {"updated": False, "reason": "fresh",
                        "source_updated_at": newest}
        except Exception:  # noqa: BLE001
            pass
    try:
        data = _get(f"/matches/{sid}")
    except Exception as e:  # noqa: BLE001
        con.close()
        return {"updated": False, "reason": "steamwatch_unavailable",
                "error": str(e)[:200],
                "source_updated_at": newest}
    kickoff = m["kickoff_at"]
    touched = 0
    for sel, okey, ckey in (("Home Win", "opening_home_odds",
                             "current_home_odds"),
                            ("Draw", "opening_draw_odds",
                             "current_draw_odds"),
                            ("Away Win", "opening_away_odds",
                             "current_away_odds")):
        o = data.get(okey)
        c = data.get(ckey)
        if o is None and c is None:
            continue
        pa._upsert_opening_current(con, match_id, sel, o, c, kickoff)
        touched += 1
    con.commit()
    rows = con.execute(
        "SELECT selection, opening_odds, current_prematch_odds, "
        "source_updated_at FROM pinnacle_archive_odds WHERE match_id=? "
        "AND market_type='1x2'", (match_id,)).fetchall()
    con.close()
    odds = {r["selection"]: {"opening_odds": r["opening_odds"],
                             "current_odds": r["current_prematch_odds"],
                             "source_updated_at": r["source_updated_at"]}
            for r in rows}
    return {"updated": touched > 0, "odds": odds,
            "source_updated_at": max((r["source_updated_at"] for r in rows
                                      if r["source_updated_at"]),
                                     default=None),
            "source": "steamwatch"}


# ------------------------------------------------------ analysis lookup

def _norm_name(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    # Dec 10 2026 (Max): glyphs WITHOUT an NFD decomposition survive the
    # combining-strip and were blanked by the [^a-z0-9 ] filter
    # ("Bodø/Glimt" -> "bod glimt" vs query "bodo glimt" — token mismatch).
    # Transliterate them instead.
    s = s.lower()
    for a, b in (("ø", "o"), ("æ", "ae"), ("ß", "ss"), ("ł", "l"),
                 ("đ", "d"), ("ð", "d"), ("þ", "th")):
        s = s.replace(a, b)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _tokens(s: str) -> set:
    stop = {"fc", "cf", "afc", "club", "the", "de", "calcio"}
    return {t for t in _norm_name(s).split() if t not in stop and len(t) > 2}


def _fuzzy(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if ta <= tb or tb <= ta:
        return True
    # Dec 10 2026 (Max): two DIFFERENT multi-token club names sharing a
    # single token ("Slavia Mozyr" vs "Slavia Praha", "AC Milan" vs
    # "Inter Milan", "Hertha Berlin" vs "Union Berlin", "Atletico Madrid"
    # vs "Real Madrid") must NOT fuzzy-match: when both names carry 2+
    # real tokens and neither is a subset of the other, they are
    # look-alikes, not the same club.
    if len(ta) >= 2 and len(tb) >= 2:
        return False
    inter = ta & tb
    return len(inter) >= max(1, min(len(ta), len(tb)) - 1) and \
        len(inter) / max(1, min(len(ta), len(tb))) >= 0.5


# Dec 9 2026 — name mapping hardening for Next Matches -> Match mode.
# The SteamWatch archive (and Flashscore) use different team names than
# leagues_data.json ("Paris Saint Germain" vs "PSG", "Red Star Belgrade"
# vs "Crvena zvezda", "Viktoria Plzeň" vs "Plzen", ...). First-fuzzy-hit
# resolved those to WRONG teams ("Leeds United" -> Adelaide United,
# "Coventry City"/"Hull City" -> Melbourne City, "Levski Sofia" ->
# CSKA Sofia, "PSG" -> Paris FC). _ALIASES maps archive/FS names to the
# canonical registry key; _EXTRA_TEAMS adds teams missing from
# leagues_data.json entirely (ids verified via opponent-fixtures
# traversal on the Flashscore API).
_ALIASES = {
    "paris saint germain": "psg",
    "red star belgrade": "crvena zvezda",
    "viktoria plzen": "plzen",
    "athletic bilbao": "ath bilbao",
    "internazionale": "inter",
    "inter milan": "inter",
    "omonoia fc": "omonoia",
    "omonia": "omonoia",
    "hapoel be er sheva": "hapoel beer sheva",
}
_EXTRA_TEAMS = {
    "omonoia": {"id": "GSLWiAPe", "name": "Omonoia",
                "country": "Cyprus", "comp": "_extra"},
    "hapoel beer sheva": {"id": "EXAD1YZP", "name": "Hapoel Beer Sheva",
                          "country": "Israel", "comp": "_extra"},
    "atletico madrid": {"id": "jaarqpLQ", "name": "Atletico Madrid",
                        "country": "Spain", "comp": "_extra"},
    "deportivo la coruna": {"id": "Q51ZzMS6", "name": "Deportivo La Coruna",
                            "country": "Spain", "comp": "_extra"},
}


def _canon(s: str) -> str:
    n = _norm_name(s)
    return _ALIASES.get(n, n)


def _best_fuzzy(idx: dict, name: str):
    """Best fuzzy candidate by (overlap ratio, token-count distance).

    Replaces first-fuzzy-hit iteration: the highest-overlap registry
    entry must win, not the first one in dict order.
    """
    tq = _tokens(name)
    if not tq:
        return None
    best, best_key = None, None
    for k, v in idx.items():
        tk = _tokens(k)
        if not tk:
            continue
        inter = tq & tk
        if not inter:
            continue
        # Dec 10 2026 (Max): same look-alike guard as _fuzzy
        if len(tq) >= 2 and len(tk) >= 2 and not (tq <= tk or tk <= tq):
            continue
        ratio = len(inter) / min(len(tq), len(tk))
        if ratio < 0.5:
            continue
        key = (ratio, -abs(len(tq) - len(tk)), -len(tk))
        if best_key is None or key > best_key:
            best, best_key = v, key
    return best


def match_by_teams(home_name: str, away_name: str,
                   kickoff_ts: int = 0) -> dict:
    """Find upcoming SteamWatch-tracked match for the analysis page."""
    import datetime
    data = upcoming_list()
    # Match pages pass LV registry names ("PSG", "Crvena zvezda", ...) that
    # differ from the SteamWatch archive names ("Paris Saint Germain",
    # "Red Star Belgrade", ...) — compare canonicalized forms on BOTH
    # sides, with the raw fuzzy match kept as fallback.
    ch, ca = _canon(home_name), _canon(away_name)
    ko = None
    if kickoff_ts:
        ko = datetime.datetime.utcfromtimestamp(
            int(kickoff_ts)).replace(tzinfo=datetime.timezone.utc)
    best = None
    best_score = -1
    for it in data["items"]:
        m = it["match"]
        mh, ma = _canon(m["home_team"]), _canon(m["away_team"])
        ok_h = _fuzzy(mh, ch) or _fuzzy(m["home_team"], home_name)
        ok_a = _fuzzy(ma, ca) or _fuzzy(m["away_team"], away_name)
        if not (ok_h and ok_a):
            continue
        score = 1
        if ko:
            try:
                mko = datetime.datetime.fromisoformat(
                    m["kickoff_at"]).replace(tzinfo=datetime.timezone.utc)
                dh = abs((mko - ko).total_seconds())
                if dh <= 36 * 3600:
                    score += 3 - dh / (36 * 3600) * 2
                else:
                    continue
            except Exception:  # noqa: BLE001
                pass
        if mh == ch:
            score += 2
        if ma == ca:
            score += 2
        if score > best_score:
            best, best_score = it, score
    if best:
        return {"found": True, "item": best}
    return {"found": False}


# ------------------------------------------------- LV ids / mid resolve

def _leagues_index() -> dict:
    """name_lower -> team_id from leagues_data.json (all comps)."""
    try:
        data = json.load(open(f"{APP_DIR}/leagues_data.json"))
    except Exception:  # noqa: BLE001
        return {}
    idx = {}
    for country, champ in (data or {}).items():
        if not isinstance(champ, dict):
            continue
        for comp, teams in champ.items():
            if not isinstance(teams, list):
                continue
            for t in teams:
                if isinstance(t, dict) and t.get("id") and t.get("name"):
                    idx.setdefault(_norm_name(t["name"]),
                                   {"id": t["id"], "name": t["name"],
                                    "country": country, "comp": comp})
    idx.update(_EXTRA_TEAMS)
    return idx


def lv_team_ids(home_name: str, away_name: str) -> dict:
    idx = _leagues_index()
    out = {}
    for key, name in (("home", home_name), ("away", away_name)):
        n = _norm_name(name)
        hit = idx.get(_canon(n)) or idx.get(n)
        if not hit:
            hit = _best_fuzzy(idx, name)
        out[key] = {"id": hit["id"] if hit else None,
                    "name": hit["name"] if hit else name}
    return out


def _fs_get(path: str):
    from seriea_fixtures import _http_get_json
    from laliga_fixtures import HOST
    return _http_get_json(f"https://{HOST}{path}")


def lv_match_mid(team_id: str, opp_name: str, kickoff_ts: int) -> dict:
    """Resolve Flashscore match id via the team's fixtures (cached 12h)."""
    key = (team_id, _norm_name(opp_name),
           int((kickoff_ts or 0) // 43200))
    with _LOCK:
        hit = _MID_CACHE.get(key)
        if hit and time.time() - hit[0] < _MID_TTL:
            return {"mid": hit[1]}
    import datetime
    try:
        raw = _fs_get(f"/api/flashscore/v2/teams/fixtures?team_id={team_id}")
        matches = []
        if isinstance(raw, list):
            for block in raw:
                if isinstance(block, dict):
                    matches.extend(block.get("matches") or [])
        elif isinstance(raw, dict):
            matches = raw.get("matches") or []
        opp_c = _canon(opp_name)
        ko = (datetime.datetime.utcfromtimestamp(int(kickoff_ts))
              if kickoff_ts else None)
        for mv in matches:
            mid = mv.get("match_id")
            ts = int(mv.get("timestamp") or 0)
            if not mid or not ts:
                continue
            home = mv.get("home_team") or {}
            away = mv.get("away_team") or {}
            hn = home.get("name") if isinstance(home, dict) else home
            an = away.get("name") if isinstance(away, dict) else away
            if not (_fuzzy(_canon(hn or ""), opp_c) or _fuzzy(hn or "", opp_name)
                    or _fuzzy(_canon(an or ""), opp_c)
                    or _fuzzy(an or "", opp_name)):
                continue
            if ko:
                fko = datetime.datetime.utcfromtimestamp(ts)
                if abs((fko - ko).total_seconds()) > 36 * 3600:
                    continue
            with _LOCK:
                _MID_CACHE[key] = (time.time(), mid)
            return {"mid": mid}
    except Exception as e:  # noqa: BLE001
        return {"mid": None, "error": str(e)[:160]}
    return {"mid": None}


def open_match_url(match_id: int) -> dict:
    """Build URL of the EXISTING LV analysis page (Match mode)."""
    pa.init_db()
    con = pa.db()
    con.row_factory = sqlite3.Row
    m = con.execute("SELECT home_team, away_team, kickoff_at FROM "
                    "matches_archive WHERE id=?", (match_id,)).fetchone()
    con.close()
    if not m:
        return {"ok": False, "error": "match_not_found"}
    ids = lv_team_ids(m["home_team"], m["away_team"])
    if not ids["home"]["id"] or not ids["away"]["id"]:
        return {"ok": False,
                "error": "teams_not_found_in_lineupvalue_registry"}
    import datetime
    ko = int(datetime.datetime.fromisoformat(
        m["kickoff_at"]).replace(
        tzinfo=datetime.timezone.utc).timestamp())
    mid = lv_match_mid(ids["home"]["id"], m["away_team"], ko).get("mid")
    if not mid:
        # Fallback: the away team's fixtures may list the match even when
        # the home team's feed is truncated or rate-limited.
        mid = lv_match_mid(ids["away"]["id"], m["home_team"], ko).get("mid")
    if not mid:
        return {"ok": False, "error": "match_not_found_in_fixtures",
                "note": "Try later — Flashscore fixtures may be rate-limited"}
    url = (f"/lineup_ai/compare/{ids['home']['id']}?mid={mid}"
           f"&home_id={ids['home']['id']}&away_id={ids['away']['id']}"
           f"&home_name={ids['home']['name']}"
           f"&away_name={ids['away']['name']}&kickoff_ts={ko}")
    return {"ok": True, "url": url, "mid": mid}


def team_last_matches_archive(team: str, limit: int = 10,
                              opponent: str = "") -> dict:
    """Last N finished Archive matches of a team (Match Odds block).

    With opponent set: H2H mode — only finished matches BETWEEN team and
    opponent (same output shape; is_home still refers to `team`).

    Team names are matched canonically (registry "PSG" vs archive
    "Paris Saint Germain"). Per match: the team's own 1x2 Opening/Closing,
    Change % = (closing/opening - 1) * 100 (same formula as the Archive
    page) and the bookmaker margin (1/o1 + 1/oX + 1/o2 - 1) * 100 computed
    from the Opening and Closing triples.
    """
    limit = max(1, min(int(limit or 10), 20))
    empty = {"found": False, "team": team, "matches": []}
    if not team:
        return empty
    pa.init_db()
    con = pa.db()
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id, home_team, away_team, kickoff_at, home_score, away_score, "
        "country, competition "
        "FROM matches_archive WHERE match_status='finished' "
        "ORDER BY kickoff_at DESC").fetchall()
    tc = _canon(team)

    # Dec 10 2026 (Max): two-pass team matching. Pass 1 = exact canonical
    # equality (aliases applied) — immune to look-alike clubs ("Inter"
    # resolving to "Inter Club d'Escaldes" rows). Pass 2 = fuzzy fallback,
    # used ONLY when nothing matched exactly, and only when it resolves to
    # a SINGLE archive club; multiple fuzzy candidates mean ambiguity ->
    # return no data instead of wrong data ("DC United" vs every *United).
    oc = _canon(opponent) if opponent else ""
    if oc:
        # Dec 11 2026 (Max): H2H tables in the Match Odds block — only
        # finished Archive matches BETWEEN team and opponent, from the
        # team's own perspective (same table format as Last 10). Same
        # two-pass discipline: pass 1 = exact canonical pair (aliases
        # applied); pass 2 = fuzzy fallback ONLY when each side resolves
        # to exactly ONE archive club (look-alike guard).
        picked = []
        for m in rows:
            hc, ac = _canon(m["home_team"]), _canon(m["away_team"])
            if hc == tc and ac == oc:
                picked.append((m, True))
            elif hc == oc and ac == tc:
                picked.append((m, False))
        if not picked:
            names = {}
            for m in rows:
                names.setdefault(_canon(m["home_team"]), m["home_team"])
                names.setdefault(_canon(m["away_team"]), m["away_team"])

            def _solo(qc, qraw):
                cand = {c for c, n in names.items()
                        if c == qc or _fuzzy(c, qc) or _fuzzy(n, qraw)}
                return next(iter(cand)) if len(cand) == 1 else None

            t0, o0 = _solo(tc, team), _solo(oc, opponent)
            if t0 and o0 and t0 != o0:
                for m in rows:
                    hc, ac = _canon(m["home_team"]), _canon(m["away_team"])
                    if hc == t0 and ac == o0:
                        picked.append((m, True))
                    elif hc == o0 and ac == t0:
                        picked.append((m, False))
    else:
        # Two-pass team matching. Pass 1 = exact canonical equality
        # (aliases applied) — immune to look-alike clubs ("Inter"
        # resolving to "Inter Club d'Escaldes" rows). Pass 2 = fuzzy
        # fallback, used ONLY when nothing matched exactly, and only when
        # it resolves to a SINGLE archive club; multiple fuzzy candidates
        # mean ambiguity -> return no data instead of wrong data.
        picked = [(m, _canon(m["home_team"]) == tc)
                  for m in rows
                  if _canon(m["home_team"]) == tc or _canon(m["away_team"]) == tc]
        if not picked:
            cand = {}
            for m in rows:
                for is_home in (True, False):
                    n = m["home_team"] if is_home else m["away_team"]
                    if _canon(n) == tc or _fuzzy(_canon(n), tc) or _fuzzy(n, team):
                        cand.setdefault(_canon(n), n)
            if len(cand) == 1:
                solo = next(iter(cand))
                picked = [(m, _canon(m["home_team"]) == solo)
                          for m in rows
                          if _canon(m["home_team"]) == solo
                          or _canon(m["away_team"]) == solo]
    picked = picked[:limit]
    if not picked:
        con.close()
        return empty
    ids = [m["id"] for m, _ in picked]
    qmarks = ",".join("?" * len(ids))
    odds_rows = con.execute(
        "SELECT match_id, selection, opening_odds, closing_odds "
        "FROM pinnacle_archive_odds WHERE match_id IN (%s) "
        "AND market_type='1x2'" % qmarks, ids).fetchall()
    con.close()
    by_match = {}
    for r in odds_rows:
        by_match.setdefault(r["match_id"], {})[r["selection"]] = r

    def _g(row, col):
        return row[col] if row else None

    def _margin(hw, dr, aw):
        if hw and dr and aw and hw > 0 and dr > 0 and aw > 0:
            return round((1 / hw + 1 / dr + 1 / aw - 1) * 100, 2)
        return None

    out = []
    for m, is_home in picked:
        d = by_match.get(m["id"], {})
        hw, dr, aw = d.get("Home Win"), d.get("Draw"), d.get("Away Win")
        sel = hw if is_home else aw
        op, cl = _g(sel, "opening_odds"), _g(sel, "closing_odds")
        # Dec 9 2026 (Max): Change = Open / Closing * 100 - 100 (ratio
        # formula, same convention as the Match Odds cell), NOT the
        # Archive-table (closing/opening - 1) variant.
        change = round((op / cl - 1) * 100, 2) if op and cl else None if op and cl else None
        out.append({
            "match_id": m["id"],
            "kickoff_at": m["kickoff_at"],
            "home_team": m["home_team"], "away_team": m["away_team"],
            "country": m["country"], "competition": m["competition"],
            "opponent": m["away_team"] if is_home else m["home_team"],
            "venue": "H" if is_home else "A",
            "score": ("%s-%s" % (m["home_score"], m["away_score"]))
                     if m["home_score"] is not None else None,
            "opening": op, "closing": cl, "change": change,
            "open_h": _g(hw, "opening_odds"), "open_d": _g(dr, "opening_odds"),
            "open_a": _g(aw, "opening_odds"),
            "close_h": _g(hw, "closing_odds"), "close_d": _g(dr, "closing_odds"),
            "close_a": _g(aw, "closing_odds"),
            "margin_open": _margin(_g(hw, "opening_odds"),
                                   _g(dr, "opening_odds"),
                                   _g(aw, "opening_odds")),
            "margin_close": _margin(_g(hw, "closing_odds"),
                                    _g(dr, "closing_odds"),
                                    _g(aw, "closing_odds"))})
    return {"found": True, "team": team, "matches": out}
