import json
import discogs
import re
import threading
from pathlib import Path
import bootstrap
from mutagen.easyid3 import EasyID3
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC
from mutagen.mp3 import MP3

ALBUM_CACHE_FILE = bootstrap.APP_DIR / "album_cache.json"
CACHE_FILE = bootstrap.CACHE_DIR / 'library.json'
AUDIO_EXTS = {'.mp3', '.flac'}
_lock = threading.Lock()

# pilla la info del tag
def _first_tag(tags, key):
    if not tags:
        return ''
    vals = tags.get(key)
    if not vals:
        return ''
    return str(vals[0]).strip()

# lee la informacion de un tema y devuelve toda la info
def _read_track(path: Path) -> dict:
    ext = path.suffix.lower()
    tags = None
    duration = 0
    try:
        if ext == '.flac':
            audio = FLAC(path)
            tags = audio
            duration = int(round(audio.info.length)) if audio.info else 0
        else:
            audio = MP3(path, ID3=EasyID3)
            tags = audio.tags
            duration = int(round(audio.info.length)) if audio.info else 0
    except Exception:
        pass

    artist = _first_tag(tags, 'artist')
    title = _first_tag(tags, 'title')
    album = _first_tag(tags, 'album')
    raw_year = _first_tag(tags, 'date')
    m_year = re.match(r'^(\d{4})', raw_year)
    year = m_year.group(1) if m_year else ''
    raw_genres = tags.get('genre', []) if tags else []
    genre = ', '.join(str(g).strip() for g in raw_genres if str(g).strip())

    # Respaldo si el fichero no tiene tags de artista o titulo
    if not artist or not title:
        parts = path.stem.split(' - ', 1)
        if len(parts) == 2:
            artist = artist or parts[0].strip()
            title = title or parts[1].strip()
        else:
            title = title or path.stem

    return {
        'path': str(path.resolve()),
        'artist': artist,
        'title': title,
        'duration': duration,
        'album': album,
        'year': year,
        'genre': genre,
        'ext': ext.lstrip('.').upper(),
    }

# pilla la libreria de la cache, para que no tarde tanto en canciones que no se han modificado
def _load_cache() -> dict:
    try:
        if CACHE_FILE.exists():
            data = json.loads(CACHE_FILE.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}

def _save_cache(cache: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass

# busca todas las canciones aplanando las carpetas
def scan_library(music_dir: str | Path) -> list[dict]:
    root = Path(music_dir)
    if not root.is_dir():
        return []

    with _lock:
        old_cache = _load_cache()
        new_cache = {}
        dirty = False

        for p in root.rglob('*'):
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
                and cached.get('mtime') == st.st_mtime
                and cached.get('size') == st.st_size
                and isinstance(cached.get('track'), dict)
            ):
                new_cache[key] = cached
            else:
                track = _read_track(p)
                new_cache[key] = {
                    'mtime': st.st_mtime,
                    'size': st.st_size,
                    'track': track,
                }
                dirty = True

        if dirty or len(new_cache) != len(old_cache):
            _save_cache(new_cache)

        tracks = [entry['track'] for entry in new_cache.values()]
        tracks.sort(key=lambda t: (t.get('artist', '').lower(), t.get('title', '').lower()))
        return tracks

def _load_album_cache() -> dict:
    if not ALBUM_CACHE_FILE.exists():
        return {}
    try:
        return json.loads(ALBUM_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _save_album_cache(cache: dict) -> None:
    try:
        ALBUM_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ALBUM_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

def _clean_discogs_name(name: str) -> str:
    return re.sub(r"\s*\(\d+\)$", "", (name or "")).strip()

def get_album_info(album: str, artist: str = "", token: str = "") -> dict:
    key = f"{album.strip().lower()}::{artist.strip().lower()}"
    cache = _load_album_cache()
    if key in cache:
        return cache[key]

    query = f"{artist} - {album}" if artist and artist.lower() not in ("various", "various artists") else album
    data = discogs.search(query=query, type_="release", token=token, per_page=15)
    results = data.get("results") or []

    if not results and query != album:
        data = discogs.search(release_title=album, type_="release", token=token, per_page=15)
        results = data.get("results") or []

    if not results:
        info = {"found": False, "title": album}
        cache[key] = info
        _save_album_cache(cache)
        return info

    target = album.strip().lower()

    def score(r: dict) -> int:
        raw_title = (r.get("title") or "").lower()
        parts = raw_title.split(" - ", 1)
        rel_title = parts[1].strip() if len(parts) == 2 else raw_title
        fmts = {f.lower() for f in (r.get("format") or [])}
        s = 0
        if rel_title == target:
            s += 100
        elif target in rel_title:
            s += 40
        if "cd" in fmts:
            s += 20
        if "compilation" in fmts:
            s += 10
        return s

    best = max(results, key=score)
    rel = discogs.release(best["id"], token=token)

    images = rel.get("images") or []
    cover_url = next((img.get("uri") for img in images if img.get("type") == "primary" and img.get("uri")), "")
    if not cover_url and images:
        cover_url = images[0].get("uri") or ""
    back_url = next((img.get("uri") for img in images if img.get("type") == "secondary" and img.get("uri")), "")

    artists_raw = rel.get("artists") or []
    artist_names = [_clean_discogs_name(a.get("name", "")) for a in artists_raw if a.get("name")]
    display_artist = ", ".join(dict.fromkeys(artist_names)) or artist

    labels_raw = rel.get("labels") or []
    label_name = ""
    catno = ""
    if labels_raw:
        label_name = _clean_discogs_name(labels_raw[0].get("name", ""))
        raw_cat = (labels_raw[0].get("catno") or "").strip()
        catno = "" if raw_cat.lower() == "none" else raw_cat

    formats_raw = rel.get("formats") or []
    formats = []
    for f in formats_raw:
        fname = f.get("name", "")
        qty = str(f.get("qty") or "1")
        if fname:
            formats.append(f"{qty}×{fname}" if qty != "1" else fname)

    tracklist = rel.get("tracklist") or []
    total_tracks = sum(1 for t in tracklist if (t.get("type_") or "track") == "track")

    year = rel.get("year")
    info = {
        "found": True,
        "id": rel.get("id"),
        "title": rel.get("title") or album,
        "artist": display_artist,
        "year": str(year) if year and str(year) != "0" else "",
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
    cache[key] = info
    _save_album_cache(cache)
    return info