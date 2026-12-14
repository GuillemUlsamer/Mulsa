import json
import queue
import re
import threading
import sys
import webbrowser
import os

from fastapi import FastAPI, HTTPException, Body
from fastapi.staticfiles import StaticFiles
from fastapi.responses import StreamingResponse, Response
from pathlib import Path

import bootstrap
import log
import gauth
import manager
import sheets
import discogs
import webview
import gspread
import library

api = FastAPI(title="Mulsa")
_covers = {}  # diccionario de portadas de playlists, para que no se pidan cada vez
_rec_covers = {}
_backs = {}   # contraportadas, rellenado al pedir la ficha de una playlist
_ids = {}     # nombre -> id de Google, para no listar Drive en cada peticion de cabecera

BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_DIR = BASE_DIR / 'web' / 'dist' / 'web' / 'browser'

app = FastAPI()
app.mount("/api", api)
app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")

window = None  # se setea desde main.py

_album_covers = {}
_album_backs = {}
_artist_photos = {}

# ---------- eventos (SSE) ----------
_clients = []
_clients_lock = threading.Lock()

# envia cada evento de log a todos los clientes SSE conectados
def _log_handler(kind, song_id, text, tag):
    event = {"kind": kind, "song_id": song_id, "text": text, "tag": tag}
    with _clients_lock:
        for q in _clients:
            q.put(event)

log.set_handler(_log_handler)
log.open_file(bootstrap.APP_DIR / 'mulsa.log')

# stream SSE para enviar eventos en vivo al frontend
@api.get("/events")
def events():
    q = queue.Queue()
    with _clients_lock:
        _clients.append(q)

    def stream():
        try:
            while True:
                try:
                    event = q.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            with _clients_lock:
                _clients.remove(q)

    return StreamingResponse(stream(), media_type="text/event-stream")

# ---------- playlists ----------
# lista todas las playlists disponibles y cachea sus IDs
@api.get("/playlists")
def playlists(details: bool = True):
    result = sheets.list_playlists(with_images=False, details=details)
    new_ids = {p["title"]: p["id"] for p in result if p["id"]}
    _ids.update(new_ids)
    sheets.save_cached_playlist_ids(new_ids)
    if details:
        _covers.update({p["title"]: p["image_url"] for p in result})
    return [{"name": p["title"], "cover_url": p["image_url"], "year": p["year"], "volumes": p["volumes"], "source": p["source"]} for p in result]

# portada, ano y volumenes de una playlist; la estanteria lo pide por cada una tras la lista rapida
@api.get("/playlists/{name}/header")
def playlist_header(name: str):
    cover_url, year, volumes = sheets.playlist_header(name, _ids.get(name))
    _covers[name] = cover_url
    back_url = _backs.get(name) or sheets.get_cached_back_cover(name)
    if back_url:
        _backs[name] = back_url
        threading.Thread(target=lambda: sheets.fetch_image(back_url), daemon=True).start()
    return {"cover_url": cover_url, "year": year, "volumes": volumes}

# busca la playlist por su nombre y devuelve la portada
@api.get("/playlists/{name}/cover")
def playlist_cover(name: str):
    url = _covers.get(name)
    if not url:
        raise HTTPException(404, "playlist has no cover")
    return Response(content=sheets.fetch_image(url), media_type="image/jpeg")

# ficha de una playlist (disco seleccionado): temas, contadores y contraportada
@api.get("/playlists/{name}/info")
def playlist_info(name: str):
    path = sheets.xlsx_path(name)
    try:
        source = sheets.XlsxSource(path) if path else sheets.GoogleSource(_client(), name)
    except gspread.exceptions.SpreadsheetNotFound:
        raise HTTPException(404, f"Playlist '{name}' not found.")
    info = sheets.playlist_info(source)
    _backs[name] = info.pop("back_cover_url")
    info["back_cover"] = bool(_backs[name])
    return info

@api.get("/playlists/{name}/back-cover")
def playlist_back_cover(name: str):
    url = _backs.get(name) or sheets.get_cached_back_cover(name)
    if not url:
        raise HTTPException(404, "playlist has no back cover")
    _backs[name] = url
    return Response(content=sheets.fetch_image(url), media_type="image/jpeg")

def _client():
    client = sheets.setup_gspread()
    if not client:
        raise HTTPException(400, "Sign in with Google first.")
    return client

# ---------- ejecucion ----------
_run_thread = None

@api.post("/run/{name}")
def run(name: str, body: dict | None = Body(default=None)):
    global _run_thread
    if _run_thread and _run_thread.is_alive():
        raise HTTPException(409, "already running")
    fmt = (body or {}).get("format", "mp3")
    quality = (body or {}).get("quality", "normal")
    if fmt not in ("mp3", "flac"):
        raise HTTPException(400, "invalid format")
    if quality not in ("normal", "high"):
        raise HTTPException(400, "invalid quality")
    _run_thread = threading.Thread(target=manager.run_manager, args=(name, fmt, quality), daemon=True)
    _run_thread.start()
    return {"status": "started"}

@api.post("/stop")
def stop():
    manager.stop_manager()
    return {"status": "stopping"}

@api.get("/status")
def status():
    return {"running": bool(_run_thread and _run_thread.is_alive())}

@api.get("/summary")
def run_summary():
    return Response(content=log.summary_text(), media_type="text/plain")

@api.get("/log")
def full_log():
    detailed = (bootstrap.APP_DIR / 'mulsa.log').read_text(encoding='utf-8')
    return Response(content=log.summary_text() + "\n\n----- detailed -----\n" + detailed, media_type="text/plain")

# ---------- settings ----------
@api.get("/settings")
def get_settings():
    configured = bootstrap.is_configured()
    if bootstrap.CONFIG_FILE.exists():
        config = bootstrap.load_config()
    else:
        config = {}

    soulseek_username = config.get("soulseek_username", "")
    music_dir = config.get("music_dir", str(bootstrap.DEFAULT_MUSIC_DIR))
    share_dir = config.get("share_dir", "")
    listen_port = config.get("listen_port", bootstrap.LISTEN_PORT)
    credentials_file = str(bootstrap.CREDENTIALS_FILE)
    drive_folder = config.get("drive_folder_name", "")
    return {
        "configured": configured,
        "soulseek_username": soulseek_username,
        "music_dir": music_dir,
        "share_dir": share_dir,
        "listen_port": listen_port,
        "credentials_file": credentials_file,
        "drive_folder": drive_folder
    }

@api.get("/auth/google")
def google_status():
    return {"connected": gauth.load_credentials() is not None}

@api.get("/auth/google/picker")
def google_picker():
    creds = gauth.load_credentials()
    return {"token": creds.token if creds else None, "api_key": gauth.PICKER_API_KEY, "app_id": gauth.PROJECT_NUMBER}

@api.post("/picker/open")
def picker_open(body: dict):
    suffix = "?mode=folder" if body.get("mode") == "folder" else ""
    webbrowser.open(body["origin"] + "/picker.html" + suffix)
    return {"status": "opened"}

@api.delete("/settings/drive-folder")
def clear_drive_folder():
    if bootstrap.CONFIG_FILE.exists():
        config = bootstrap.load_config()
        config.pop("drive_folder_id", None)
        config.pop("drive_folder_name", None)
        with open(bootstrap.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    return {"status": "ok"}

@api.post("/open-url")
def open_url(body: dict):
    url = body.get("url", "")
    if not url.startswith(("https://docs.google.com/", "https://www.discogs.com/")):
        raise HTTPException(400, "only Google Docs or Discogs links")
    webbrowser.open(url)
    return {"status": "opened"}

@api.post("/playlists/google")
def add_google_playlists(body: dict):
    files = body.get("files", [])
    folders = body.get("folders", [])
    parts = []
    if files:
        parts.append(f"{len(files)} sheets added")
    if folders:
        config = bootstrap.load_config() if bootstrap.CONFIG_FILE.exists() else {}
        config["drive_folder_id"] = folders[0]["id"]
        config["drive_folder_name"] = folders[0]["name"]
        bootstrap.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(bootstrap.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        parts.append("folder saved for new playlists")
    message = "Google playlists: " + (", ".join(parts) or "nothing selected") + "."
    log.line(message, "done")
    return {"message": message}

@api.post("/auth/google")
def google_login():
    def work():
        try:
            gauth.login()
            log.line("Google account connected.", "done")
        except Exception as e:
            log.line(f"Google login failed: {e}", "error")
    threading.Thread(target=work, daemon=True).start()
    return {"status": "started"}

@api.delete("/auth/google")
def google_logout():
    gauth.logout()
    return {"status": "ok"}

@api.post("/settings")
def save_settings(body: dict):
    user = body.get("soulseek_username", "").strip()
    pwd = body.get("soulseek_password", "")
    music = body.get("music_dir", "").strip()
    share = body.get("share_dir", "").strip() or None
    port = str(body.get("listen_port", bootstrap.LISTEN_PORT)).strip()
    creds = body.get("credentials_file", str(bootstrap.CREDENTIALS_FILE)).strip()

    if not pwd:
        pwd = bootstrap.read_soulseek_password() or ""
    if not user or not pwd:
        raise HTTPException(400, "Soulseek username and password are required.")
    if not music:
        raise HTTPException(400, "Choose a music folder.")
    try:
        port_num = int(port)
        if not port.isdigit() or port_num < 1 or port_num > 65535:
            raise ValueError()
    except ValueError:
        raise HTTPException(400, "The listen port must be a number between 1 and 65535")

    def work():
        try:
            bootstrap.run_setup(
                username=user,
                password=pwd,
                music_dir=music,
                share_dir=share,
                credentials_file=creds or None,
                progress=log.line,
                listen_port=port_num,
            )
        except Exception as e:
            log.line(f"Error during setup: {e}", "error")

    threading.Thread(target=work, daemon=True).start()
    return {"status": "started"}

@api.post("/pick-folder")
def pick_folder():
    if window is None:
        raise HTTPException(501, "no native window")
    result = window.create_file_dialog(webview.FOLDER_DIALOG)
    return {"path": result[0] if result else None}

@api.post("/pick-file")
def pick_file(types: str = "JSON (*.json)"):
    if window is None:
        raise HTTPException(501, "no native window")
    result = window.create_file_dialog(webview.OPEN_DIALOG, file_types=(types,))
    return {"path": result[0] if result else None}

@api.post("/playlists/import")
def import_playlist():
    if window is None:
        raise HTTPException(501, "no native window")
    result = window.create_file_dialog(webview.OPEN_DIALOG, file_types=("Excel (*.xlsx)",))
    if not result:
        return {"name": None}
    return {"name": sheets.import_xlsx(result[0])}

# ---------- crear y rellenar playlists de Google ----------
def _config():
    return bootstrap.load_config() if bootstrap.CONFIG_FILE.exists() else {}

def _open_playlist(name):
    client = sheets.setup_gspread()
    if not client:
        raise HTTPException(400, "Sign in with Google first.")
    try:
        return client.open(name)
    except gspread.exceptions.SpreadsheetNotFound:
        raise HTTPException(404, f"Playlist '{name}' not found in Google.")

def _background(fn, done_msg):
    def work():
        try:
            fn()
            log.line(done_msg, "done")
        except Exception as e:
            log.line(f"Import failed: {e}", "error")
    threading.Thread(target=work, daemon=True).start()
    return {"status": "started"}

@api.delete("/playlists/{name}")
def delete_playlist(name: str):
    path = sheets.xlsx_path(name)
    if path:
        path.unlink()
        return {"status": "deleted"}
    client = sheets.setup_gspread()
    if not client or not sheets.trash_sheet(client, name):
        raise HTTPException(404, f"Playlist '{name}' not found.")
    return {"status": "trashed"}

@api.patch("/playlists/{name}")
def rename_playlist(name: str, body: dict):
    new_name = body.get("name", "").strip()
    if not new_name:
        raise HTTPException(400, "New name is required.")
    if new_name == name:
        return {"name": new_name}
    path = sheets.xlsx_path(name)
    if path:
        target = path.with_name(f"{new_name}.xlsx")
        if target.exists():
            raise HTTPException(409, f"Playlist '{new_name}' already exists.")
        path.rename(target)
    else:
        spreadsheet = _open_playlist(name)
        try:
            spreadsheet.update_title(new_name)
        except Exception as e:
            raise HTTPException(400, f"Could not rename playlist: {e}")
    if name in _ids:
        _ids[new_name] = _ids.pop(name)
    if name in _covers:
        _covers[new_name] = _covers.pop(name)
    if name in _backs:
        _backs[new_name] = _backs.pop(name)
    return {"name": new_name}

@api.get("/playlists/{name}/volumes")
def playlist_volumes(name: str):
    spreadsheet = _open_playlist(name)
    return {"url": spreadsheet.url,
            "volumes": [ws.title for ws in spreadsheet.worksheets() if ws.title != sheets.RELEASES_SHEET]}

@api.post("/playlists/new")
def new_playlist(body: dict):
    name = body.get("name", "").strip()
    if not name:
        raise HTTPException(400, "Name is required.")
    client = sheets.setup_gspread()
    if not client:
        raise HTTPException(400, "Sign in with Google first.")
    spreadsheet = sheets.create_playlist(client, name, _config().get("drive_folder_id"))
    sheets.setup_sheet(spreadsheet, int(body.get("volumes", 1)))
    return {"name": name}

@api.post("/playlists/{name}/setup")
def setup_playlist(name: str, body: dict):
    sheets.setup_sheet(_open_playlist(name), int(body.get("volumes", 1)))
    return {"status": "ok"}

@api.post("/playlists/{name}/volumes/add")
def add_playlist_volume(name: str):
    vol = sheets.add_volume(_open_playlist(name))
    return {"volume": vol}

@api.delete("/playlists/{name}/volumes/{volume}")
def delete_playlist_volume(name: str, volume: str):
    try:
        sheets.delete_volume(_open_playlist(name), volume)
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(400, str(e))

@api.post("/playlists/{name}/import-list")
def import_list(name: str, body: dict):
    spreadsheet = _open_playlist(name)
    token = _config().get("discogs_token", "")
    return _background(lambda: sheets.import_list(spreadsheet, body["list_id"], token), "Import finished.")

@api.post("/playlists/{name}/import-release")
def import_release(name: str, body: dict):
    spreadsheet = _open_playlist(name)
    token = _config().get("discogs_token", "")
    return _background(lambda: sheets.import_release(spreadsheet, body["volume"], body["release_id"], token), "Import finished.")

def _normalize_title(title: str) -> str:
    s = title.lower().strip()
    for prefix in ("various - ", "various artists - "):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    return s

def _score_release(r: dict, query: str) -> int:
    q = _normalize_title(query)
    title = _normalize_title(r.get("title", ""))
    formats = {f.lower() for f in (r.get("format") or [])}
    score = 0
    if title == q:
        score += 100
    elif title.startswith(q):
        score += 50
    elif q in title:
        score += 20
    if "compilation" in formats:
        score += 30
    if "cd" in formats:
        score += 25
    return score

def _dedupe_results(items: list) -> list:
    seen = set()
    unique = []
    for item in items:
        key = (_normalize_title(item["title"]), item["year"], tuple(item["format"]))
        if item["id"] in seen or key in seen:
            continue
        seen.add(item["id"])
        seen.add(key)
        unique.append(item)
    return unique

def _format_search_results(raw_results: list, query: str, sort_by_year: bool = False) -> list:
    if sort_by_year:
        def year_key(r):
            y = str(r.get("year") or "").strip()
            return (int(y) if y.isdigit() else 9999, -_score_release(r, query))
        ordered = sorted(raw_results, key=year_key)
    else:
        ordered = sorted(raw_results, key=lambda r: _score_release(r, query), reverse=True)
    items = [
        {
            "id": r.get("id"),
            "title": r.get("title", ""),
            "year": r.get("year", ""),
            "thumb": r.get("thumb", ""),
            "format": r.get("format", []),
        }
        for r in ordered
    ]
    return _dedupe_results(items)

@api.get("/discogs/search")
def search_discogs(q: str = "", type: str = "release", page: int = 1):
    if not q.strip():
        return {"results": [], "page": 1, "pages": 1}
    query = q.strip()
    token = _config().get("discogs_token", "")
    try:
        data = discogs.search(query, type_=type, token=token, page=max(1, page))
        pag = data.get("pagination") or {}
        return {
            "results": _format_search_results(data.get("results", []), query),
            "page": pag.get("page", page),
            "pages": pag.get("pages", 1),
        }
    except Exception as e:
        raise HTTPException(502, f"Discogs search error: {e}")

def _format_label_releases(raw_releases: list, query: str) -> list:
    items = []
    for r in raw_releases:
        fmt_raw = r.get("format") or ""
        fmt = [f.strip() for f in fmt_raw.split(",") if f.strip()] if isinstance(fmt_raw, str) else fmt_raw
        artist = (r.get("artist") or "").strip()
        title = (r.get("title") or "").strip()
        full_title = f"{artist} - {title}" if artist and title else (title or artist)
        yr = r.get("year")
        year_str = str(yr) if yr and str(yr) != "0" else ""
        items.append({
            "id": r.get("id"),
            "title": full_title,
            "year": year_str,
            "thumb": r.get("thumb", ""),
            "format": fmt,
            "is_master": "/masters/" in (r.get("resource_url") or ""),
        })
    items.sort(key=lambda x: (int(x["year"]) if x["year"].isdigit() else 9999, -_score_release(x, query)))
    return _dedupe_results(items)

@api.get("/discogs/series/{release_id}")
def search_discogs_series(release_id: int, page: int = 1):
    token = _config().get("discogs_token", "")
    p = max(1, page)
    try:
        rel = discogs.release(release_id, token=token)
        series = rel.get("series") or []
        if series:
            sid = series[0]["id"]
            name = re.sub(r"\s*\(\d+\)$", "", series[0].get("name", "")).strip()
            data = discogs.label_releases(sid, token=token, per_page=50, page=p)
            pag = data.get("pagination") or {}
            return {
                "series": name,
                "results": _format_label_releases(data.get("releases", []), name),
                "page": pag.get("page", p),
                "pages": pag.get("pages", 1),
            }
        query = re.sub(r"\s*\(\d+\)$", "", rel.get("title", "")).strip()
        if not query:
            return {"series": "", "results": [], "page": 1, "pages": 1}
        data = discogs.search(type_="release", token=token, page=p, release_title=query, sort="year", sort_order="asc")
        pag = data.get("pagination") or {}
        return {
            "series": query,
            "results": _format_search_results(data.get("results", []), query, sort_by_year=True),
            "page": pag.get("page", p),
            "pages": pag.get("pages", 1),
        }
    except Exception as e:
        raise HTTPException(502, f"Discogs series error: {e}")

@api.get("/discogs/master/{master_id}")
def resolve_discogs_master(master_id: int):
    token = _config().get("discogs_token", "")
    try:
        m = discogs.master(master_id, token=token)
        main_id = m.get("main_release")
        if not main_id:
            raise HTTPException(404, "Master has no main release.")
        return {"id": main_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Discogs master error: {e}")

@api.post("/playlists/{name}/import-releases")
def import_releases(name: str, body: dict):
    release_ids = body.get("release_ids", [])
    if not release_ids:
        raise HTTPException(400, "release_ids list is required.")
    spreadsheet = _open_playlist(name)
    token = _config().get("discogs_token", "")
    return _background(lambda: sheets.import_releases(spreadsheet, release_ids, token), "Import finished.")

@api.patch("/playlists/{name}/tracks")
def update_tracks(name: str, body: dict):
    raw_edits = body.get("edits", [])
    if not raw_edits:
        raise HTTPException(400, "edits list is required.")
    edits = []
    for e in raw_edits:
        vol = str(e.get("volume", "")).strip()
        row = e.get("row")
        marked = e.get("marked")
        if not vol or not isinstance(row, int) or not isinstance(marked, bool):
            raise HTTPException(400, "Each edit requires volume, row (int) and marked (bool).")
        edits.append((vol, row, marked))
    try:
        sheets.update_tracks_marked(name, edits)
        return {"status": "ok"}
    except gspread.exceptions.SpreadsheetNotFound:
        raise HTTPException(404, f"Playlist '{name}' not found.")
    except Exception as e:
        raise HTTPException(400, str(e))

# -- libreria --
@api.get("/library")
def get_library():
    music_dir = _config().get("music_dir", str(bootstrap.DEFAULT_MUSIC_DIR))
    return library.scan_library(music_dir)

@api.post("/library/play")
def play_library_track(body: dict):
    raw_path = (body or {}).get("path", "").strip()
    if not raw_path:
        raise HTTPException(400, "Track path is required.")
    music_root = Path(_config().get("music_dir", str(bootstrap.DEFAULT_MUSIC_DIR))).resolve()
    track_path = Path(raw_path).resolve()
    if not track_path.is_relative_to(music_root) or not track_path.is_file():
        raise HTTPException(404, "Track not found.")
    try:
        os.startfile(track_path)
    except OSError as e:
        raise HTTPException(500, f"Could not open player: {e}")
    return {"status": "playing"}

# resuelve (playlist_name, spreadsheet_id) desde _ids en memoria o cache en disco
def _resolve_playlist_for_album(album_name: str, explicit_playlist: str = "") -> tuple[str, str]:
    if not _ids:
        _ids.update(sheets.get_cached_playlist_ids())
    if explicit_playlist:
        sid = _ids.get(explicit_playlist, "")
        if not sid:
            low = explicit_playlist.lower()
            sid = next((v for k, v in _ids.items() if k.lower() == low), "")
        return explicit_playlist, sid

    alb_low = album_name.strip().lower()
    best_name = ""
    best_id = ""
    for pname, pid in _ids.items():
        plow = pname.strip().lower()
        if plow and (alb_low == plow or alb_low.startswith(plow + " ") or alb_low.startswith(plow + " -") or alb_low.startswith(plow + ":")):
            if len(pname) > len(best_name):
                best_name = pname
                best_id = pid
    return best_name, best_id

# devuelve la ficha completa de un album de la libreria local
@api.get("/library/album")
def get_library_album(name: str, artist: str = "", playlist: str = ""):
    if not name.strip():
        raise HTTPException(400, "Album name is required.")
    token = _config().get("discogs_token", "")
    pname, sid = _resolve_playlist_for_album(name.strip(), playlist.strip())
    try:
        info = library.get_album_info(
            name.strip(),
            artist.strip(),
            token=token,
            playlist_name=pname,
            spreadsheet_id=sid,
        )
    except Exception as e:
        raise HTTPException(502, f"Discogs error: {e}")

    key = name.strip()
    cover_url = info.pop("cover_url", "")
    back_url = info.pop("back_cover_url", "")
    if cover_url:
        _album_covers[key] = cover_url
    if back_url:
        _album_backs[key] = back_url
    info["has_cover"] = bool(cover_url)
    info["has_back_cover"] = bool(back_url)
    return info

# devuelve la portada cacheada de un album de la libreria
@api.get("/library/album/cover")
def get_library_album_cover(name: str):
    url = _album_covers.get(name.strip())
    if not url:
        raise HTTPException(404, "Album has no cover")
    return Response(content=sheets.fetch_image(url), media_type="image/jpeg")

# devuelve la contraportada cacheada de un album de la libreria
@api.get("/library/album/back-cover")
def get_library_album_back_cover(name: str):
    url = _album_backs.get(name.strip())
    if not url:
        raise HTTPException(404, "Album has no back cover")
    return Response(content=sheets.fetch_image(url), media_type="image/jpeg")

# devuelve la ficha de un artista en Discogs y cachea su foto
@api.get("/library/artist")
def get_library_artist(name: str, artist_id: int | None = None):
    if not name.strip():
        raise HTTPException(400, "Artist name is required.")
    token = _config().get("discogs_token", "")
    music_dir = _config().get("music_dir", str(bootstrap.DEFAULT_MUSIC_DIR))
    low = name.strip().lower()
    local_tracks = [t for t in library.scan_library(music_dir) if (t.get("artist") or "").strip().lower() == low]
    try:
        info = library.get_artist_info(
            name.strip(),
            artist_id=artist_id,
            local_tracks=local_tracks,
            token=token,
        )
    except Exception as e:
        raise HTTPException(502, f"Discogs error: {e}")

    photo_url = info.pop("photo_url", "")
    if photo_url:
        _artist_photos[low] = photo_url
        if info.get("name"):
            _artist_photos[info["name"].strip().lower()] = photo_url
    info["has_photo"] = bool(photo_url)
    return info

# devuelve el mapa de identidades unificadas de artistas y aliases
@api.get("/library/artist-identities")
def get_library_artist_identities():
    return library.get_artist_identities()

# inicia la sincronizacion en segundo plano de aliases de artistas locales
@api.post("/library/artist-identities/sync")
def sync_library_artist_identities():
    token = _config().get("discogs_token", "")
    music_dir = _config().get("music_dir", str(bootstrap.DEFAULT_MUSIC_DIR))
    return library.start_alias_sync(music_dir, token=token)

# devuelve el progreso actual de la sincronizacion de aliases
@api.get("/library/artist-identities/sync")
def get_library_artist_identities_sync():
    return library.get_alias_sync_status()

# devuelve la foto cacheada de un artista de la libreria
@api.get("/library/artist/photo")
def get_library_artist_photo(name: str):
    url = _artist_photos.get(name.strip().lower())
    if not url:
        raise HTTPException(404, "Artist has no photo")
    return Response(content=sheets.fetch_image(url), media_type="image/jpeg")

# devuelve un lanzamiento propio aleatorio del artista desde Discogs
@api.get("/library/artist/recommend")
def get_library_artist_recommend(name: str, artist_id: int | None = None, exclude: str = ""):
    if not name.strip():
        raise HTTPException(400, "Artist name is required.")
    token = _config().get("discogs_token", "")
    exclude_ids = [int(x) for x in exclude.split(",") if x.strip().isdigit()]
    try:
        rec = library.recommend_artist_release(
            name.strip(),
            artist_id=artist_id,
            exclude_ids=exclude_ids,
            token=token,
        )
    except Exception as e:
        raise HTTPException(502, f"Discogs error: {e}")

    cover_url = rec.pop("cover_url", "")
    rid = rec.get("id")
    if cover_url and rid:
        _rec_covers[str(rid)] = cover_url
    rec["has_cover"] = bool(cover_url and rid)
    return rec

# devuelve la portada cacheada de un lanzamiento recomendado
@api.get("/library/artist/rec-cover")
def get_library_artist_rec_cover(id: int):
    url = _rec_covers.get(str(id))
    if not url:
        raise HTTPException(404, "Recommendation has no cover")
    return Response(content=sheets.fetch_image(url), media_type="image/jpeg")