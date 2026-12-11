"""Archive routes to append/patch into prod app.py (FormAlert).

Adds:
  GET  /archive                     — Archive UI page
  GET  /archive/api/stats           — header stats
  GET  /archive/api/options         — filter options (countries/competitions)
  GET  /archive/api/matches         — filtered + paginated list (server-side)
  GET  /archive/api/match/{id}      — match detail (odds, snapshots, Δ)
  GET  /archive/export.csv          — CSV export (honours all filters)
  GET  /archive/export.xlsx         — Excel export (honours all filters)
"""

import io
import csv
import urllib.parse

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

import pinnacle_archive as _pa
import upcoming_matches as _um

APP_DIR = _pa.APP_DIR


def _flt(request: Request) -> dict:
    p = request.query_params
    return {
        "tab": p.get("tab", "finished") if p.get("tab") in ("finished", "upcoming", "all") else "finished",
        "date_from": p.get("date_from", "") or "",
        "date_to": p.get("date_to", "") or "",
        "country": p.get("country", "") or "",
        "competition": p.get("competition", "") or "",
        "team": p.get("team", "") or "",
        "venue": p.get("venue", "") or "",
        "market_type": p.get("market_type", "") or "",
        "status": p.get("status", "") or "",
        "closing_only": 1 if p.get("closing_only") in ("1", "true") else 0,
        "quick": p.get("quick", "7"),
    }


def _apply_quick(f: dict) -> None:
    """Quick ranges: today / yesterday / 7 / 30 / month / all."""
    from datetime import date, timedelta
    if f.get("date_from") or f.get("date_to"):
        return
    q = f.get("quick", "7")
    today = date.today()
    if q == "today":
        f["date_from"] = today.isoformat()
    elif q == "yesterday":
        y = today - timedelta(days=1)
        f["date_from"] = f["date_to"] = y.isoformat()
    elif q in ("7", "30"):
        f["date_from"] = (today - timedelta(days=int(q))).isoformat()
    elif q == "month":
        f["date_from"] = today.replace(day=1).isoformat()
    elif q == "all":
        pass


def _page_html(name: str) -> str:
    with open(f"{APP_DIR}/{name}", encoding="utf-8") as fh:
        return fh.read()


def register_archive_routes(app):
    @app.get("/archive")
    async def archive_page():
        return HTMLResponse(_page_html("archive.html"))

    @app.get("/archive/api/stats")
    async def archive_stats_api():
        return JSONResponse(_pa.archive_stats())

    @app.get("/archive/api/options")
    async def archive_options_api():
        return JSONResponse(_pa.filter_options())

    @app.get("/archive/api/matches")
    async def archive_matches_api(request: Request, page: int = 1):
        f = _flt(request)
        _apply_quick(f)
        data = _pa.list_matches(
            tab=f["tab"], date_from=f["date_from"], date_to=f["date_to"],
            country=f["country"], competition=f["competition"],
            team=f["team"], venue=f.get("venue", ""), market_type=f["market_type"],
            status=f["status"], closing_only=f["closing_only"],
            page=max(1, page), per_page=50)
        return JSONResponse(data)

    @app.get("/archive/api/match/{match_id}")
    async def archive_match_api(match_id: int):
        d = _pa.get_match_detail(match_id)
        if not d:
            return JSONResponse({"error": "match not found"}, status_code=404)
        return JSONResponse(d)

    def _export_response(request: Request, kind: str):
        f = _flt(request)
        _apply_quick(f)
        # tab="all" = one-click export of the WHOLE archive (both finished
        # and upcoming, xlsx gets one sheet per tab); other tabs keep the
        # single-tab behaviour.
        tabs = ["finished", "upcoming"] if f["tab"] == "all" else [f["tab"]]
        rows_by_tab = {t: _pa.export_rows(
            tab=t, date_from=f["date_from"], date_to=f["date_to"],
            country=f["country"], competition=f["competition"],
            team=f["team"], venue=f.get("venue", ""),
            market_type=f["market_type"],
            status=f["status"], closing_only=f["closing_only"])
            for t in tabs}
        rows = [r for t in tabs for r in rows_by_tab[t]]
        if kind == "csv":
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys())) if rows \
                else csv.writer(buf)
            if rows:
                w.writeheader()
                w.writerows(rows)
            else:
                buf.write("no data\n")
            buf.seek(0)
            return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                     headers={"Content-Disposition":
                                              'attachment; filename="pinnacle_archive.csv"'})
        # xlsx
        try:
            from openpyxl import Workbook
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "openpyxl not installed"},
                                status_code=500)
        wb = Workbook()
        fname = "pinnacle_archive.xlsx"
        if f["tab"] == "all":
            fname = "pinnacle_archive_all.xlsx"
            first = True
            for t in tabs:
                rt = rows_by_tab[t]
                ws = wb.active if first else wb.create_sheet(t)
                ws.title = t
                if rt:
                    ws.append(list(rt[0].keys()))
                    for r in rt:
                        ws.append([r[k] for k in rt[0].keys()])
                else:
                    ws.append(["no data"])
                first = False
        else:
            ws = wb.active
            ws.title = "archive"
            if rows:
                ws.append(list(rows[0].keys()))
                for r in rows:
                    ws.append([r[k] for k in rows[0].keys()])
            else:
                ws.append(["no data"])
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        return StreamingResponse(
            out,
            media_type=("application/vnd.openxmlformats-officedocument"
                        ".spreadsheetml.sheet"),
            headers={"Content-Disposition":
                     'attachment; filename="%s"' % fname})

    @app.get("/archive/api/match/{match_id}/history")
    async def archive_match_history(match_id: int):
        return JSONResponse(_pa.get_line_history(match_id))

    @app.get("/archive/api/match/{match_id}/snapshots")
    async def archive_match_snapshots(match_id: int):
        d = _pa.get_match_detail(match_id)
        if not d:
            return JSONResponse({"error": "match not found"}, status_code=404)
        return JSONResponse({"snapshots": d.get("snapshots", [])})

    # ---------------- Upcoming Matches (SteamWatch-only odds) ------------
    @app.get("/upcoming")
    async def upcoming_page():
        path = f"{_pa.APP_DIR}/upcoming.html"
        with open(path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())

    @app.get("/upcoming/api/matches")
    async def upcoming_matches_api(request: Request):
        q = request.query_params
        return JSONResponse(_um.upcoming_list(
            competition=q.get("competition", ""),
            date=q.get("date", ""),
            team=q.get("team", "")))

    @app.get("/upcoming/api/match/{match_id}/history")
    async def upcoming_history_api(match_id: int):
        return JSONResponse(_pa.get_line_history(match_id))

    @app.get("/upcoming/api/match/{match_id}/refresh")
    async def upcoming_refresh_api(match_id: int):
        return JSONResponse(_um.refresh_match(match_id))

    @app.get("/upcoming/api/open-match/{match_id}")
    async def upcoming_open_match_api(match_id: int):
        return JSONResponse(_um.open_match_url(match_id))

    @app.get("/archive/api/by-teams")
    async def archive_by_teams_api(request: Request):
        q = request.query_params
        res = _um.match_by_teams(q.get("home", ""), q.get("away", ""),
                                 int(q.get("kickoff_ts") or 0))
        return JSONResponse(res)

    @app.get("/archive/api/team-last-matches")
    async def archive_team_last_matches_api(request: Request):
        q = request.query_params
        return JSONResponse(_um.team_last_matches_archive(
            q.get("team", ""), int(q.get("limit") or 10),
            opponent=q.get("opponent", "")))

    @app.get("/archive/export.csv")
    async def archive_export_csv(request: Request):
        return _export_response(request, "csv")

    @app.get("/archive/export.xlsx")
    async def archive_export_xlsx(request: Request):
        return _export_response(request, "xlsx")
