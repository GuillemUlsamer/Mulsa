import json
import re
import threading
from pathlib import Path

from mutagen.easyid3 import EasyID3
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

import bootstrap
import discogs
import log
import sheets

ALBUM_CACHE_FILE = bootstrap.APP_DIR / "album_cache.json"
CACHE_FILE = bootstrap.CACHE_DIR / "library.json"
AUDIO_EXTS = {".mp3", ".flac"}
_lock = threading.Lock()


# devuelve el primer valor limpio de una etiqueta de audio
def _first_tag(tags, key):
    if not tags:
        return ""
    vals = tags.get(key)
    if not vals:
        return ""
    return str(vals[0]).strip()


# lee los metadatos de un archivo mp3 o flac
def _read_track(path: Path) -> dict:
    ext = path.suffix.lower()
    tags = None
    duration = 0
    try:
        if ext == ".flac":
            audio = FLAC(path)
            tags = audio
            duration = int(round(audio.info.length)) if audio.info else 0
        else:
            audio = MP3(path, ID3=EasyID3)
            tags = audio.tags
            duration = int(round(audio.info.length)) if audio.info else 0
    except Exception:
        pass

    artist = _first_tag(tags, "artist")
    title = _first_tag(tags, "title")
    album = _first_tag(tags, "album")
    raw_year = _first_tag(tags, "date")
    m_year = re.match(r"^(\d{4})", raw_year)
    year = m_year.group(1) if m_year else ""
    raw_genres = tags.get("genre", []) if tags else []
    genre = ", ".join(str(g).strip() for g in raw_genres if str(g).strip())

    if not artist or not title:
        parts = path.stem.split(" - ", 1)
        if len(parts) == 2:
            artist = artist or parts[0].strip()
            title = title or parts[1].strip()
        else:
            title = title or path.stem

    return {
        "path": str(path.resolve()),
        "artist": artist,
        "title": title,
        "duration": duration,
        "album": album,
        "year": year,
        "genre": genre,
        "ext": ext.lstrip(".").upper(),
    }


# carga la cache de pistas locales desde disco
def _load_cache() -> dict:
    try:
        if CACHE_FILE.exists():
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


# guarda la cache de pistas locales en disco
def _save_cache(cache: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# escanea music_dir reutilizando entradas sin cambios por mtime y tamano
def scan_library(music_dir: str | Path) -> list[dict]:
    root = Path(music_dir)
    if not root.is_dir():
        return []

    with _lock:
        old_cache = _load_cache()
        new_cache = {}
        dirty = False

        for p in root.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
                continue
            try:
                st = p.stat()
                key = str(p.resolve())
            except OSError:
                continue

            cached = old_cache.get(key)
            if (
                cached
                and cached.get("mtime") == st.st_mtime
                and cached.get("size") == st.st_size
                and isinstance(cached.get("track"), dict)
            ):
                new_cache[key] = cached
            else:
                track = _read_track(p)
                new_cache[key] = {
                    "mtime": st.st_mtime,
                    "size": st.st_size,
                    "track": track,
                }
                dirty = True

        if dirty or len(new_cache) != len(old_cache):
            _save_cache(new_cache)

        tracks = [entry["track"] for entry in new_cache.values()]
        tracks.sort(key=lambda t: (t.get("artist", "").lower(), t.get("title", "").lower()))
        return tracks


# carga la cache de fichas de albumes desde disco
def _load_album_cache() -> dict:
    if not ALBUM_CACHE_FILE.exists():
        return {}
    try:
        return json.loads(ALBUM_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


# guarda la cache de fichas de albumes en disco
def _save_album_cache(cache: dict) -> None:
    try:
        ALBUM_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ALBUM_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# quita el sufijo numerico de desambiguacion de Discogs
def _clean_discogs_name(name: str) -> str:
    return re.sub(r"\s*\(\d+\)$", "", (name or "")).strip()


# obtiene la ficha de un album combinando Google Sheets y Discogs
def get_album_info(
    album: str,
    artist: str = "",
    year_hint: str = "",
    token: str = "",
    playlist_name: str = "",
    spreadsheet_id: str = "",
) -> dict:
    key = f"v11::{spreadsheet_id}::{playlist_name.strip().lower()}::{album.strip().lower()}::{artist.strip().lower()}"
    cache = _load_album_cache()
    if key in cache and cache[key].get("found"):
        return cache[key]

    sheet_hit = None
    try:
        sheet_hit = sheets.find_album_in_sheets(
            album,
            playlist_name=playlist_name,
            spreadsheet_id=spreadsheet_id,
        )
    except Exception as e:
        log.line(f"find_album_in_sheets error ({album}): {e}", "error")

    title = (sheet_hit["title"] if sheet_hit and sheet_hit.get("title") else album).strip()
    year = (sheet_hit["year"] if sheet_hit and sheet_hit.get("year") else year_hint).strip()
    series = sheet_hit["series"] if sheet_hit and sheet_hit.get("series") else (playlist_name or "")
    raw_id = str(sheet_hit.get("release_id") or "").strip() if sheet_hit else ""
    m_id = re.search(r"/release/(\d+)|^(\d+)$", raw_id)
    release_id = (m_id.group(1) or m_id.group(2)) if m_id else ""

    rel = {}
    if release_id:
        try:
            rel = discogs.release(int(release_id), token=token)
        except Exception as e:
            log.line(f"Discogs release ID {release_id} failed ({e}), falling back to title search...", "error")
            rel = {}

    # Solo buscamos por texto en Discogs si tenemos el titulo real sacado de Releases
    if not rel and sheet_hit and sheet_hit.get("title"):
        try:
            data = discogs.search(release_title=title, type_="release", token=token, per_page=10)
            results = data.get("results") or []
            if not results:
                data = discogs.search(query=title, type_="release", token=token, per_page=10)
                results = data.get("results") or []
            # Evitar singles sueltos priorizando compilaciones/albumes y coincidencia de ano
            def _score_res(r: dict) -> tuple[int, int]:
                fmts = [f.lower() for f in (r.get("format") or [])]
                year_ok = 1 if (year and str(r.get("year") or "") == year) else 0
                is_comp = 1 if any(k in fmts for k in ("compilation", "album")) else 0
                not_single = 0 if ("single" in fmts and not is_comp) else 1
                return (year_ok, is_comp + not_single)
            non_singles = [r for r in results if "single" not in [f.lower() for f in (r.get("format") or [])] or any(k in [f.lower() for f in (r.get("format") or [])] for k in ("compilation", "album"))]
            pool = non_singles or results
            best = max(pool, key=_score_res) if pool else None
            if best:
                rel = discogs.release(best["id"], token=token)
                if callable(sheet_hit.get("save_release_id")):
                    sheet_hit["save_release_id"](best["id"])
        except Exception as e:
            log.line(f"Discogs album lookup error ({title}): {e}", "error")
            rel = {}

    images = rel.get("images") or []
    discogs_cover = next((img.get("uri") for img in images if img.get("type") == "primary" and img.get("uri")), "")
    if not discogs_cover and images:
        discogs_cover = images[0].get("uri") or ""
    discogs_back = next((img.get("uri") for img in images if img.get("type") == "secondary" and img.get("uri")), "")

    cover_url = (sheet_hit.get("cover_url") if sheet_hit else "") or discogs_cover
    back_url = (sheet_hit.get("back_cover_url") if sheet_hit else "") or discogs_back

    artists_raw = rel.get("artists") or []
    artist_names = [_clean_discogs_name(a.get("name", "")) for a in artists_raw if a.get("name")]
    display_artist = ", ".join(dict.fromkeys(artist_names)) or artist

    labels_raw = rel.get("labels") or []
    label_name = _clean_discogs_name(labels_raw[0].get("name", "")) if labels_raw else ""
    raw_cat = (labels_raw[0].get("catno") or "").strip() if labels_raw else ""
    catno = "" if raw_cat.lower() == "none" else raw_cat

    formats = []
    for f in (rel.get("formats") or []):
        fname = f.get("name", "")
        qty = str(f.get("qty") or "1")
        if fname:
            formats.append(f"{qty}×{fname}" if qty != "1" else fname)

    tracklist = rel.get("tracklist") or []
    discogs_tracks = sum(1 for t in tracklist if (t.get("type_") or "track") == "track")
    total_tracks = (sheet_hit.get("total_tracks") if sheet_hit and sheet_hit.get("total_tracks") else discogs_tracks)

    year_val = year or (str(rel.get("year")) if rel.get("year") and str(rel.get("year")) != "0" else "")

    info = {
        "found": bool(sheet_hit or rel),
        "id": rel.get("id") or (int(release_id) if release_id.isdigit() else None),
        "title": title,
        "artist": display_artist,
        "series": series,
        "year": year_val,
        "country": rel.get("country") or "",
        "label": label_name,
        "catno": catno,
        "genres": rel.get("genres") or [],
        "styles": rel.get("styles") or [],
        "format": ", ".join(formats),
        "total_tracks": total_tracks,
        "cover_url": cover_url,
        "back_cover_url": back_url,
        "discogs_url": rel.get("uri") or "",
    }
    if info["found"]:
        cache[key] = info
        _save_album_cache(cache)
    return info