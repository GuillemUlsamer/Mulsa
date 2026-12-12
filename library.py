import json
import re
import threading
from pathlib import Path
import bootstrap
from mutagen.easyid3 import EasyID3
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC
from mutagen.mp3 import MP3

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