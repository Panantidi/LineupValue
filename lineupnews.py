"""LineupValue Last News blocks (Team + Match modes).

Standalone module for the production FormAlert app. Mirrors the look and
behaviour of the local LineupFeed news lists (NEW/READ tags, click to
toggle, ↗ source link, relTime) but shows NEWS ONLY — no automatic
player status marking.

Data flow:
  xi-feed Postgres (xp_news) --psql COPY--> lineupnews.db (sqlite)
  classified by team aliases (leagues_data.json + formalert.db teams_map
  + team_name_aliases.json) -> news items per Flashscore team_id.

Public API:
  news_block_html(team_id, username, mode)  -> HTML string
  register_routes(app)                      -> FastAPI routes
"""
import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "lineupnews.db")
XI_FEED_ENV = "/home/openclaw/xi-feed/.env"
TOP6 = ("Premier League", "LaLiga", "Serie A", "Bundesliga",
        "Ligue 1", "MLS")

# ---------------------------------------------------------------- schema
def _con():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS lf_news(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        src TEXT, src_id TEXT UNIQUE, country_raw TEXT, country TEXT,
        league TEXT, team_id TEXT, team_name TEXT, player TEXT,
        category TEXT, match_id TEXT, status TEXT,
        body TEXT, created_at TEXT, ingested_at TEXT, source_url TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS lf_reads(
        username TEXT, kind TEXT, ref_id TEXT, created_at TEXT,
        UNIQUE(username, kind, ref_id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS state(
        key TEXT PRIMARY KEY, value TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_lfn_team ON lf_news(team_id, created_at)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_lfn_created ON lf_news(created_at)")
    con.commit()
    return con


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9а-яё ]+", " ", (s or "").lower()).strip()


# ---------------------------------------------------------------- alias map
_alias_map = None


def alias_map(force=False):
    """normalized alias -> (team_id, team_name) for top-6 leagues."""
    global _alias_map
    if _alias_map is not None and not force:
        return _alias_map
    amap = {}
    lg_path = os.path.join(APP_DIR, "leagues_data.json")
    try:
        blob = json.load(open(lg_path, encoding="utf-8"))
    except Exception:
        blob = {}
    for country, leagues in blob.items():
        for league, teams in leagues.items():
            if league not in TOP6:
                continue
            for t in teams:
                tid, name = t.get("id"), t.get("name") or ""
                if not tid:
                    continue
                amap[_norm(name)] = (tid, name)
                amap[_norm(name.replace(" Utd", " United"))] = (tid, name)
    # teams_map extras (formalert.db, read-only)
    try:
        con = sqlite3.connect(os.path.join(APP_DIR, "formalert.db"))
        for src, team in con.execute("SELECT source, team FROM teams_map"):
            if src in amap:
                continue
            probe = _norm(team)
            if probe in amap:
                amap[_norm(src)] = amap[probe]
        con.close()
    except Exception:
        pass
    # team_name_aliases.json
    try:
        blob2 = json.load(open(os.path.join(APP_DIR, "team_name_aliases.json"),
                               encoding="utf-8"))
        for name, target in blob2.items():
            nt = _norm(str(target))
            if nt in amap:
                amap[_norm(name)] = amap[nt]
            elif str(target) != nt:
                # direct flashscore team_id not in stale leagues_data
                amap[_norm(name)] = (str(target), name)
    except Exception:
        pass
    _alias_map = amap
    return amap


def detect_team(body: str):
    low = " " + _norm(body) + " "
    best = None
    for alias, pair in alias_map().items():
        a = " " + alias + " "
        if a in low or (alias in low and len(alias) >= 5):
            if best is None or len(alias) > best[0]:
                best = (len(alias), pair, alias)
    if not best:
        return None, None
    return best[1][0], best[1][1]


# ---------------------------------------------------------------- cleanup
def _strip_tail(body: str) -> str:
    """Drop trailing 'SOURCE ...' and the whole 'Оригинал:' block."""
    if not body:
        return body
    body = re.sub(r"\n*SOURCE\b.*$", "", body, flags=re.S)
    body = re.split(r"\n\s*Оригинал:\s*\n", body)[0]
    body = re.sub(r"\n*Оригинал:\s*$", "", body)
    return body.rstrip()


# ---------------------------------------------------------------- sync
def _pg_dsn():
    try:
        for line in open(XI_FEED_ENV, encoding="utf-8"):
            if line.startswith("XIFEED_DB_DSN="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return None


def sync_from_pg(max_rows=400):
    """Pull new xp_news rows from local Postgres (READ-ONLY, psql COPY)."""
    dsn = _pg_dsn()
    if not dsn:
        return {"pulled": 0, "error": "no DSN"}
    con = _con()
    _row = con.execute("SELECT value FROM state WHERE key='xp_last_id'").fetchone()
    last = int((_row["value"] if _row else 0) or 0)
    con.close()
    sql = ("COPY (SELECT id, country, body, created_at, source_url "
           "FROM xp_news WHERE id > %s ORDER BY id LIMIT %s) "
           "TO STDOUT WITH CSV HEADER" % (last, max_rows))
    try:
        p = subprocess.run(["psql", dsn, "-c", sql],
                           capture_output=True, text=True, timeout=60)
    except Exception as e:
        return {"pulled": 0, "error": str(e)}
    if p.returncode != 0 or not (p.stdout or "").strip():
        return {"pulled": 0}
    import csv
    import io
    items = []
    max_id = last
    for row in csv.DictReader(io.StringIO(p.stdout)):
        try:
            nid = int(row["id"])
        except (KeyError, ValueError):
            continue
        max_id = max(max_id, nid)
        items.append(row)
    con = _con()
    stats = {"ingested": 0, "classified": 0}
    leagues_blob = None
    try:
        leagues_blob = json.load(open(os.path.join(APP_DIR, "leagues_data.json"),
                                      encoding="utf-8"))
    except Exception:
        pass
    for row in items:
        body = (row.get("body") or "").strip()
        if not body:
            continue
        try:
            con.execute("""INSERT INTO lf_news(src, src_id, country_raw, body,
                           created_at, ingested_at, source_url)
                           VALUES('xp',?,?,?,?,?,?)""",
                        (str(row["id"]), row.get("country"), body,
                         row.get("created_at") or
                         datetime.now(timezone.utc).isoformat(),
                         datetime.now(timezone.utc).isoformat(),
                         (row.get("source_url") or "").strip() or None))
        except sqlite3.IntegrityError:
            continue
        stats["ingested"] += 1
        team_id, team_name = detect_team(body)
        country = league = None
        status = "NEEDS_REVIEW"
        if team_id:
            if leagues_blob:
                for country_, leagues in leagues_blob.items():
                    for league_, teams in leagues.items():
                        if any(t.get("id") == team_id for t in teams):
                            country, league = country_, league_
                            break
            status = "TEAM_ONLY"
            stats["classified"] += 1
        con.execute("""UPDATE lf_news SET country=?, league=?, team_id=?,
                       team_name=?, status=? WHERE src_id=?""",
                    (country, league, team_id, team_name, status,
                     str(row["id"])))
    con.execute("INSERT OR REPLACE INTO state(key,value) "
                "VALUES('xp_last_id',?)", (str(max_id),))
    # auto-purge: news older than 7 days leave the cache
    cutoff = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    con.execute("DELETE FROM lf_news WHERE created_at < ?", (cutoff,))
    con.commit()
    con.close()
    stats["pulled"] = len(items)
    return stats


_last_sync = 0.0


def _sync_throttled(min_interval=90):
    """v23 — sync runs in a background thread so request queries never hold
    the write lock (DELETE requests were failing with 'database is locked')."""
    global _last_sync
    if time.time() - _last_sync < min_interval:
        return
    _last_sync = time.time()

    def _bg():
        try:
            sync_from_pg()
        except Exception:
            pass
    import threading
    threading.Thread(target=_bg, daemon=True).start()


# ---------------------------------------------------------------- reads
def _reads(username):
    con = _con()
    rows = con.execute("SELECT kind, ref_id FROM lf_reads WHERE username=?",
                       (username,)).fetchall()
    con.close()
    return {(r["kind"], r["ref_id"]) for r in rows}


def set_news_read(username, ref_id, read=True):
    con = _con()
    if read:
        con.execute("INSERT OR IGNORE INTO lf_reads(username,kind,ref_id,"
                    "created_at) VALUES(?,?,?,?)",
                    (username, "news", str(ref_id),
                     datetime.now(timezone.utc).isoformat()))
    else:
        con.execute("DELETE FROM lf_reads WHERE username=? AND kind='news' "
                    "AND ref_id=?", (username, str(ref_id)))
    con.commit()
    con.close()


# ---------------------------------------------------------------- list
def news_items(team_id: str, username: str, limit: int = 40):
    _sync_throttled()
    con = _con()
    rows = [dict(r) for r in con.execute(
        """SELECT * FROM lf_news WHERE team_id=? AND status IN
           ('CLASSIFIED','TEAM_ONLY') ORDER BY created_at DESC LIMIT ?""",
        (team_id, limit))]
    con.close()
    reads = _reads(username)
    out = []
    for r in rows:
        r["is_new"] = ("news", str(r["id"])) not in reads
        r["body"] = _strip_tail(r["body"])
        out.append(r)
    return out


# ---------------------------------------------------------------- block html
def _rel_time(s):
    import datetime as dt
    if not s:
        return ""
    cand = s.replace(" ", "T") if " " in s else s
    cand = re.sub(r"(\.\d{1,6})", "", cand)
    cand = re.sub(r"([+-]\d{2})$", r"\1:00", cand)
    try:
        t = dt.datetime.fromisoformat(cand)
    except Exception:
        return s
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    sec = max(0, int((dt.datetime.now(dt.timezone.utc) - t).total_seconds()))
    if sec < 60:
        return f"{sec} sec ago"
    if sec < 3600:
        return f"{sec // 60} min ago"
    if sec < 86400:
        return f"{sec // 3600} h ago"
    if sec < 7 * 86400:
        return f"{sec // 86400} d ago"
    return t.strftime("%d.%m.%Y")


def news_block_html(team_id: str, username: str, mode: str = "team",
                    limit: int = 25) -> str:
    items = news_items(team_id, username, limit)
    total = len(items)
    unread = sum(1 for n in items if n["is_new"])
    uid = f"lfn_{team_id}_{mode}"
    esc = lambda s: (s or "").replace("&", "&amp;").replace(
        "<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    rows = []
    for n in items:
        player_html = (f'<span>👤 {esc(n["player"])}</span>'
                       if n.get("player") else "")
        src_html = (f'<a class="lfn-src" href="{esc(n["source_url"])}" '
                    f'target="_blank" rel="noopener" '
                    f'onclick="event.stopPropagation()">Original</a>'
                    if n.get("source_url") else "")
        rows.append(
            f'<div class="lfn-row {"lfn-new" if n["is_new"] else ""}" '
            f'data-id="{n["id"]}">'
            f'<div class="lfn-meta"><span>{esc(_rel_time(n["created_at"]))}</span>'
            f'<span class="lfn-tag {"lfn-new-tag" if n["is_new"] else "lfn-read-tag"}">'
            f'{"Not Read" if n["is_new"] else "Read"}</span>'
            f'{player_html}{src_html}</div>'
            f'<div class="lfn-body">{esc(n["body"])}</div></div>')
    block = f"""
<div class="lfn-block" id="{uid}" data-mode="{esc(mode)}">
  <div class="lfn-head"><h3>LAST NEWS
    <span class="lfn-markall" title="Mark all as read">&#10003; Read all</span></h3></div>
  <div class="lfn-list">{''.join(rows) or '<div class="lfn-empty">No news yet</div>'}</div>
</div>
<style>
.lfn-block{{width:964px;max-width:100%;box-sizing:border-box;margin:14px auto 0;background:#fff;border:1px solid #e3e6ef;
  border-radius:12px;padding:12px;font-family:inherit}}
.lfn-block h3{{font-size:12px;text-transform:uppercase;letter-spacing:.8px;
  color:#333;margin:0 0 8px}}
.lfn-markall{{float:right;font-size:11px;font-weight:700;color:#5865f2;
  cursor:pointer;text-transform:none;letter-spacing:0}}
.lfn-markall:hover{{text-decoration:underline}}
.lfn-row{{background:#fff;color:#0a0a0a;border:1px solid #e3e3e3;
  border-radius:8px;padding:10px 8px;margin-bottom:8px;cursor:pointer}}
.lfn-row:not(.lfn-new){{background:#d9d9d9;border-color:#bdbdbd}}
.lfn-row:not(.lfn-new) .lfn-body{{color:#6e6e6e}}
.lfn-row:not(.lfn-new) .lfn-meta{{color:#8a8a8a}}
.lfn-row:not(.lfn-new) .lfn-src{{color:#8a8a8a}}
.lfn-row:not(.lfn-new) .lfn-tag{{background:#c4c4c4;color:#5a5a5a}}
.lfn-meta{{font-size:11px;color:#666;display:flex;gap:8px;flex-wrap:wrap;
  align-items:center;margin-bottom:3px}}
.lfn-tag{{padding:1px 6px;border-radius:6px;font-size:10px;font-weight:800;
  background:transparent;color:#333;min-width:52px;text-align:center;
  display:inline-block}}
.lfn-new-tag{{background:#ff5470;color:#fff;font-weight:800}}
.lfn-read-tag{{background:transparent;color:#999;font-weight:700}}
.lfn-src{{font-size:12px;font-weight:700;color:#5865f2;text-decoration:none;
  margin-left:4px}}
.lfn-src:hover{{text-decoration:underline}}
.lfn-body{{font-size:15px;line-height:1.5;color:#0a0a0a;font-weight:500;
  white-space:pre-wrap}}
.lfn-empty{{color:#999;font-size:13px;padding:8px 2px}}
</style>
<script>
(function(){{
  var root=document.getElementById("{uid}");
  if(!root || root.dataset.init) return;
  root.dataset.init="1";
  var markall=root.querySelector(".lfn-markall");
  if(markall) markall.addEventListener("click",function(ev){{
    ev.stopPropagation();
    var unread=0;
    root.querySelectorAll(".lfn-row.lfn-new").forEach(function(row){{
      unread++;
    }});
    if(!unread) return;
    fetch("/lineup_ai/api/news_read_all",{{method:"POST",
      headers:{{"Content-Type":"application/json"}},
      body:JSON.stringify({{team_id:"{team_id}"}})}})
    .then(function(r){{return r.json()}}).then(function(d){{
      if(!d.ok) return;
      root.querySelectorAll(".lfn-row.lfn-new").forEach(function(row){{
        lsSet(row.dataset.id,true);
        applyState(row,true);
      }});
    }}).catch(function(){{}});
  }});
  function lsGet(){{
    try{{ return JSON.parse(localStorage.getItem("lfn_state")||"{{}}"); }}catch(e){{ return {{}}; }}
  }}
  function lsSet(id,isRead){{
    try{{ var s=lsGet(); s[String(id)]=!!isRead;
      var keys=Object.keys(s);
      if(keys.length>3000){{ for(var i=0;i<keys.length-2000;i++) delete s[keys[i]]; }}
      localStorage.setItem("lfn_state",JSON.stringify(s));
    }}catch(e){{}}
  }}
  function applyState(row,isRead){{
    if(isRead){{ row.classList.remove("lfn-new"); }}
    else{{ row.classList.add("lfn-new"); }}
    var tag=row.querySelector(".lfn-new-tag,.lfn-read-tag");
    if(tag){{
      tag.className=isRead?"lfn-tag lfn-read-tag":"lfn-tag lfn-new-tag";
      tag.textContent=isRead?"Read":"Not Read";
    }}
  }}
  var stored=lsGet();
  root.querySelectorAll(".lfn-row").forEach(function(row){{
    var sid=String(row.dataset.id);
    if(sid in stored) applyState(row,stored[sid]);
  }});
  root.querySelectorAll(".lfn-row").forEach(function(row){{
    row.addEventListener("click",function(){{
      var isNew=row.classList.contains("lfn-new");
      var willBeRead=isNew;
      lsSet(row.dataset.id,willBeRead);
      applyState(row,willBeRead);
      fetch("/lineup_ai/api/news_read",{{method:"POST",
        headers:{{"Content-Type":"application/json"}},
        body:JSON.stringify({{ref_id:row.dataset.id,read:!isNew}})}})
      .then(function(r){{return r.json()}}).then(function(d){{
        if(!d.ok){{ lsSet(row.dataset.id,!willBeRead); applyState(row,!willBeRead); }}
      }}).catch(function(){{ lsSet(row.dataset.id,!willBeRead); applyState(row,!willBeRead); }});
    }});
  }});
}})();
</script>
"""
    return block


# ---------------------------------------------------------------- account
def account_for(request):
    """Stable per-browser key for read state.

    Priority: lfn_uid cookie (survives server restarts, which rotate the
    session secret and invalidate fa_session) -> authenticated LV username
    (seeded into the cookie on first authed visit) -> fresh random uid.
    Callers MUST set the lfn_uid cookie on their response with the
    returned value so the key is stable from the first visit on.
    """
    if request is not None:
        try:
            uid = (request.cookies.get("lfn_uid") or "").strip()
            if uid:
                return uid[:120]
        except Exception:
            pass
    auth = getattr(getattr(request, "state", None), "username", None)
    if auth:
        return str(auth)[:120]
    import uuid
    return "u:" + uuid.uuid4().hex[:16]


# ---------------------------------------------------------------- routes
def register_routes(app):
    from fastapi import Request
    from fastapi.responses import JSONResponse

    def account_for(request: Request) -> str:
        return _acct(request)

    def _acct(request: Request):
        """Returns (uid, set_cookie_needed)."""
        try:
            uid = (request.cookies.get("lfn_uid") or "").strip()
            if uid:
                return uid[:120], False
        except Exception:
            pass
        auth = getattr(getattr(request, "state", None), "username", None)
        if auth:
            return str(auth)[:120], True
        import uuid
        return "u:" + uuid.uuid4().hex[:16], True

    @app.get("/lineup_ai/api/news_list/{team_id}")
    async def news_list(team_id: str, request: Request, limit: int = 40):
        uid, need = _acct(request)
        resp = JSONResponse({"items": news_items(team_id, uid, limit)})
        if need:
            resp.set_cookie("lfn_uid", uid, max_age=31536000,
                            path="/", samesite="lax")
        return resp

    @app.post("/lineup_ai/api/news_read_all")
    async def news_read_all(request: Request, body: dict):
        team_id = str(body.get("team_id") or "")
        if not team_id:
            return JSONResponse({"ok": False, "error": "team_id required"},
                                status_code=400)
        user, need = _acct(request)
        con = _con()
        rows = con.execute(
            "SELECT id FROM lf_news WHERE team_id=? AND status IN "
            "('CLASSIFIED','TEAM_ONLY')", (team_id,)).fetchall()
        now_iso = datetime.now(timezone.utc).isoformat()
        for r in rows:
            con.execute("INSERT OR IGNORE INTO lf_reads(username,kind,ref_id,"
                        "created_at) VALUES(?,?,?,?)",
                        (user, "news", str(r["id"]), now_iso))
        con.commit()
        con.close()
        resp = JSONResponse({"ok": True, "marked": len(rows)})
        if need:
            resp.set_cookie("lfn_uid", user, max_age=31536000,
                            path="/", samesite="lax")
        return resp

    @app.post("/lineup_ai/api/news_read")
    async def news_read(request: Request, body: dict):
        ref = str(body.get("ref_id") or "")
        if not ref:
            return JSONResponse({"ok": False, "error": "ref_id required"},
                                status_code=400)
        user, need = _acct(request)
        set_news_read(user, ref, body.get("read", True) is not False)
        resp = JSONResponse({"ok": True})
        if need:
            resp.set_cookie("lfn_uid", user, max_age=31536000,
                            path="/", samesite="lax")
        return resp
