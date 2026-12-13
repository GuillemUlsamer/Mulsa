import json
import random
import re
import threading
import time
from pathlib import Path

from mutagen.easyid3 import EasyID3
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

import bootstrap
import discogs
import log
import sheets

ALBUM_CACHE_FILE = bootstrap.APP_DIR / "album_cache.json"
ARTIST_CACHE_FILE = bootstrap.APP_DIR / "artist_cache.json"
ARTIST_MAP_FILE = bootstrap.APP_DIR / "artist_identities.json"
CACHE_FILE = bootstrap.CACHE_DIR / "library.json"
AUDIO_EXTS = {".mp3", ".flac"}
_lock = threading.Lock()
_sync_lock = threading.Lock()
_sync_state = {
    "running": False,
    "done": 0,
    "total": 0,
    "current": "",
}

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

# convierte rutas relativas de Discogs en URLs completas y usa el ID como respaldo
def _full_discogs_url(uri: str, kind: str, item_id) -> str:
    u = (uri or "").strip()
    if u.startswith("http://") or u.startswith("https://"):
        return u
    if u.startswith("/"):
        return f"https://www.discogs.com{u}"
    if item_id:
        return f"https://www.discogs.com/{kind}/{item_id}"
    return ""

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
        cached_info = dict(cache[key])
        cached_info["discogs_url"] = _full_discogs_url(cached_info.get("discogs_url", ""), "release", cached_info.get("id"))
        return cached_info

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

    if not rel and sheet_hit and sheet_hit.get("title"):
        try:
            data = discogs.search(release_title=title, type_="release", token=token, per_page=10)
            results = data.get("results") or []
            if not results:
                data = discogs.search(query=title, type_="release", token=token, per_page=10)
                results = data.get("results") or []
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
        "discogs_url": _full_discogs_url(rel.get("uri") or "", "release", rel.get("id") or release_id),
    }
    if info["found"]:
        cache[key] = info
        _save_album_cache(cache)
    return info

# carga la cache de fichas de artistas desde disco
def _load_artist_cache() -> dict:
    if not ARTIST_CACHE_FILE.exists():
        return {}
    try:
        return json.loads(ARTIST_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

# guarda la cache de fichas de artistas en disco
def _save_artist_cache(cache: dict) -> None:
    try:
        ARTIST_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ARTIST_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

# carga el mapa de identidades y aliases unificados de artistas desde disco
def _load_artist_map() -> dict:
    if not ARTIST_MAP_FILE.exists():
        return {}
    try:
        return json.loads(ARTIST_MAP_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

# guarda el mapa de identidades y aliases unificados de artistas en disco
def _save_artist_map(mapping: dict) -> None:
    try:
        ARTIST_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
        ARTIST_MAP_FILE.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

# limpia los codigos BBCode del perfil de Discogs sin colapsar saltos de linea
def _strip_bbcode(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"\[a=([^\]]+)\]", r"\1", text)
    s = re.sub(r"\[l=([^\]]+)\]", r"\1", s)
    s = re.sub(r"\[url=[^\]]+\]([^\[]+)\[/url\]", r"\1", s, flags=re.IGNORECASE)
    s = re.sub(r"\[/?[a-z]+(?:=[^\]]*)?\]", "", s, flags=re.IGNORECASE)
    return s.strip()

# extrae origen, fecha de nacimiento y fecha de defuncion del perfil de Discogs
def _extract_artist_bio_facts(profile: str) -> dict:
    clean = _strip_bbcode(profile)
    if not clean:
        return {"origin": "", "born": "", "died": ""}

    origin = ""
    born = ""
    died = ""

    for line in clean.splitlines():
        line_s = line.strip()
        if not origin:
            m = re.match(r"^(?:Origin|From|Location|Based in|Hometown)\s*:\s*(.+)$", line_s, re.I)
            if m:
                origin = m.group(1).strip().rstrip(".")
        if not born:
            m = re.match(r"^Born\s*:\s*(.+)$", line_s, re.I)
            if m:
                born = m.group(1).strip().rstrip(".")
        if not died:
            m = re.match(r"^Died\s*:\s*(.+)$", line_s, re.I)
            if m:
                died = m.group(1).strip().rstrip(".")

    first_para = re.sub(r"\s+", " ", clean.split("\n\n")[0]).strip()
    date_pat = r"(?:(?:\d{1,2}\s+)?(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}|(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}|\d{4})"

    if not born or not died:
        m_paren = re.search(r"\(([^)]{4,140})\)", first_para)
        if m_paren:
            inside = m_paren.group(1)
            if not born:
                mb = re.search(rf"\bborn\s+(?:on\s+)?({date_pat})(?:\s+(?:in|at)\s+([^;)\-]+))?", inside, re.I)
                if mb:
                    born = mb.group(1).strip()
                    if not origin and mb.group(2):
                        origin = mb.group(2).strip(" ,.")
            if not died:
                md = re.search(rf"\bdied\s+(?:on\s+)?({date_pat})", inside, re.I)
                if md:
                    died = md.group(1).strip()
            if not born and not died:
                m_span = re.search(rf"^({date_pat})\s*[–—-]\s*({date_pat})$", inside.strip(), re.I)
                if m_span:
                    born = m_span.group(1).strip()
                    died = m_span.group(2).strip()

    if not born:
        mb = re.search(rf"\bborn\s+(?:on\s+)?({date_pat})(?:\s+(?:in|at)\s+([^.;()]+))?", first_para, re.I)
        if mb:
            born = mb.group(1).strip()
            if not origin and mb.group(2):
                origin = mb.group(2).strip(" ,.")

    if not died:
        md = re.search(rf"\bdied\s+(?:on\s+)?({date_pat})", first_para, re.I)
        if md:
            died = md.group(1).strip()

    if not origin:
        mo = re.search(r"\b(?:from|based in|hailing from|formed in|originating from)\s+([A-Z][^.;()]{2,55})", first_para)
        if mo:
            cand = re.split(r"\b(?:who|which|that|and|with|in \d{4}|since)\b", mo.group(1))[0].strip(" ,.")
            if 2 <= len(cand) <= 50:
                origin = cand

    return {"origin": origin[:80], "born": born[:60], "died": died[:60]}

# puntua candidatos de Discogs usando pistas locales (albumes/titulos) y variantes DJ/The
def _pick_best_discogs_artist(clean_name: str, local_tracks: list[dict], token: str) -> dict:
    variants = [clean_name]
    low = clean_name.lower()
    if not low.startswith(("dj ", "the ", "mc ")):
        variants.append(f"DJ {clean_name}")
    elif low.startswith("dj "):
        variants.append(clean_name[3:].strip())

    candidates = []
    seen_ids = set()
    for q in variants:
        try:
            data = discogs.search(query=q, type_="artist", token=token, per_page=10)
            for r in (data.get("results") or []):
                rid = r.get("id")
                if rid and rid not in seen_ids:
                    seen_ids.add(rid)
                    candidates.append(r)
        except Exception:
            pass

    if not candidates:
        return {}

    sample_albums = list({(t.get("album") or "").strip() for t in local_tracks if t.get("album")})[:3]
    sample_titles = list({(t.get("title") or "").strip() for t in local_tracks if t.get("title")})[:3]
    hint_terms = [re.sub(r"\s+\d+$", "", a).lower() for a in sample_albums if a] + [t.lower() for t in sample_titles if t]

    best_art = {}
    best_score = -1

    for cand in candidates[:6]:
        cid = cand.get("id")
        try:
            art = discogs.artist(int(cid), token=token)
        except Exception:
            continue

        aname = _clean_discogs_name(art.get("name", "")).lower()
        score = 0
        if aname == low:
            score += 40
        elif aname == f"dj {low}" or low == f"dj {aname}":
            score += 35
        elif low in aname:
            score += 15

        if art.get("images"):
            score += 15
        if art.get("aliases"):
            score += 15
        if art.get("realname"):
            score += 10

        prof_low = (art.get("profile") or "").lower()
        for kw in ("hardcore", "gabber", "techno", "trance", "rave", "dj", "producer", "electronic", "netherlands", "dutch"):
            if kw in prof_low:
                score += 6

        if hint_terms:
            try:
                rels_data = discogs.artist_releases(int(cid), token=token, per_page=50, page=1)
                rel_titles = " ".join((r.get("title") or "").lower() for r in (rels_data.get("releases") or []))
                for h in hint_terms:
                    if len(h) >= 4 and h in rel_titles:
                        score += 60
            except Exception:
                pass

        if score > best_score:
            best_score = score
            best_art = art

    return best_art

# registra la identidad unificada de un artista y todos sus aliases en disco
def _register_artist_identity(info: dict, queried_name: str) -> list[str]:
    mapping = _load_artist_map()
    all_names = [queried_name, info.get("name", ""), info.get("realname", "")]
    for a in (info.get("aliases") or []):
        all_names.append(a.get("name", "") if isinstance(a, dict) else str(a))

    clean_list = []
    seen = set()
    for n in all_names:
        c = _clean_discogs_name(n)
        if c and c.lower() not in seen:
            seen.add(c.lower())
            clean_list.append(c)

    merged = list(clean_list)
    merged_low = {x.lower() for x in merged}
    for x in list(merged):
        prev = mapping.get(x.lower()) or []
        for p in prev:
            if p.lower() not in merged_low:
                merged.append(p)
                merged_low.add(p.lower())

    for k in merged_low:
        mapping[k] = merged
    _save_artist_map(mapping)
    return merged

# devuelve el mapa completo de identidades unificadas para que el frontend agrupe aliases
def get_artist_identities() -> dict:
    return _load_artist_map()

# obtiene la ficha de un artista en Discogs (por ID directo o nombre) y unifica sus aliases
def get_artist_info(name: str, artist_id: int | None = None, local_tracks: list[dict] | None = None, token: str = "") -> dict:
    clean_name = name.strip()
    key = f"v3::id:{artist_id}" if artist_id else f"v3::name:{clean_name.lower()}"
    cache = _load_artist_cache()
    if key in cache and cache[key].get("found"):
        info = dict(cache[key])
        info["discogs_url"] = _full_discogs_url(info.get("discogs_url", ""), "artist", info.get("id"))
        info["unified_names"] = _register_artist_identity(info, clean_name)
        return info

    art = {}
    if artist_id:
        try:
            art = discogs.artist(int(artist_id), token=token)
        except Exception as e:
            log.line(f"Discogs artist ID {artist_id} error ({clean_name}): {e}", "error")
            art = {}

    if not art:
        art = _pick_best_discogs_artist(clean_name, local_tracks or [], token=token)

    images = art.get("images") or []
    photo_url = next((img.get("uri") for img in images if img.get("type") == "primary" and img.get("uri")), "")
    if not photo_url and images:
        photo_url = images[0].get("uri") or ""

    aliases = []
    seen_alias_ids = set()
    for a in (art.get("aliases") or []):
        aname = _clean_discogs_name(a.get("name", ""))
        aid = a.get("id")
        if aname and (aid or aname.lower()) not in seen_alias_ids:
            seen_alias_ids.add(aid or aname.lower())
            aliases.append({"id": aid, "name": aname})

    groups = [_clean_discogs_name(g.get("name", "")) for g in (art.get("groups") or []) if g.get("name")]
    bio = _extract_artist_bio_facts(art.get("profile") or "")

    info = {
        "found": bool(art),
        "id": art.get("id"),
        "name": _clean_discogs_name(art.get("name", "")) or clean_name,
        "realname": (art.get("realname") or "").strip(),
        "origin": bio["origin"],
        "born": bio["born"],
        "died": bio["died"],
        "aliases": aliases[:16],
        "groups": list(dict.fromkeys(groups))[:8],
        "photo_url": photo_url,
        "discogs_url": _full_discogs_url(art.get("uri") or "", "artist", art.get("id")),
    }
    if info["found"]:
        info["unified_names"] = _register_artist_identity(info, clean_name)
        cache[key] = info
        if info.get("id"):
            cache[f"v3::id:{info['id']}"] = info
        _save_artist_cache(cache)
    else:
        info["unified_names"] = [clean_name]
    return dict(info)

# resume el tipo y formato de un lanzamiento de Discogs (Album, EP, Single, Vinyl, etc.)
def _summarize_release_kind(detail: dict, fallback_format: str = "") -> str:
    parts = []
    for f in (detail.get("formats") or []):
        fname = (f.get("name") or "").strip()
        descs = [d.strip() for d in (f.get("descriptions") or []) if d and d.strip()]
        for d in descs:
            if d.lower() in ("album", "ep", "single", "mini-album", "compilation", "mixtape", "maxi-single", "12\"", "7\"", "10\"", "lp"):
                parts.append(d)
        if fname and fname.lower() != "file":
            parts.append(fname)
    if not parts and fallback_format:
        parts = [p.strip() for p in fallback_format.split(",") if p.strip()]
    unique = list(dict.fromkeys(parts))
    return ", ".join(unique[:3]) if unique else "Release"

# elige al azar un lanzamiento propio del artista desde Discogs con formato, portada y total de pistas
def recommend_artist_release(name: str, artist_id: int | None = None, exclude_ids: list[int] | None = None, token: str = "") -> dict:
    aid = artist_id
    if not aid:
        info = get_artist_info(name, token=token)
        aid = info.get("id")
    if not aid:
        return {"found": False}

    excluded = set(exclude_ids or [])
    try:
        data = discogs.artist_releases(int(aid), token=token, per_page=100, page=1)
        releases = data.get("releases") or []
    except Exception as e:
        log.line(f"Discogs artist releases error ({name}): {e}", "error")
        return {"found": False}

    main_items = [
        r for r in releases
        if (r.get("role") or "Main") == "Main" and r.get("id") not in excluded
    ]
    if not main_items:
        return {"found": False}

    pick = random.choice(main_items)
    item_id = pick.get("id")
    is_master = pick.get("type") == "master"

    detail = {}
    if item_id:
        try:
            detail = discogs.master(int(item_id), token=token) if is_master else discogs.release(int(item_id), token=token)
        except Exception:
            detail = {}

    if is_master and detail.get("main_release"):
        try:
            main_rel = discogs.release(int(detail["main_release"]), token=token)
            if not detail.get("formats") and main_rel.get("formats"):
                detail["formats"] = main_rel["formats"]
            if not detail.get("images") and main_rel.get("images"):
                detail["images"] = main_rel["images"]
            if not detail.get("tracklist") and main_rel.get("tracklist"):
                detail["tracklist"] = main_rel["tracklist"]
        except Exception:
            pass

    tracklist = detail.get("tracklist") or []
    total_tracks = sum(1 for t in tracklist if (t.get("type_") or "track") == "track")
    kind = _summarize_release_kind(detail, pick.get("format") or "")

    images = detail.get("images") or []
    cover_url = (
        next((img.get("uri") or img.get("uri150") for img in images if img.get("type") == "primary" and (img.get("uri") or img.get("uri150"))), "")
        or (images[0].get("uri") or images[0].get("uri150") if images else "")
        or (pick.get("thumb") or "")
    )
    discogs_url = _full_discogs_url(
        detail.get("uri") or "",
        "master" if is_master else "release",
        item_id,
    )

    return {
        "found": True,
        "id": item_id,
        "is_master": is_master,
        "title": (detail.get("title") or pick.get("title") or "").strip(),
        "artist": _clean_discogs_name(pick.get("artist") or name),
        "year": str(detail.get("year") or pick.get("year") or "") if str(detail.get("year") or pick.get("year") or "0") != "0" else "",
        "kind": kind,
        "total_tracks": total_tracks,
        "label": _clean_discogs_name(pick.get("label") or ""),
        "cover_url": cover_url,
        "discogs_url": discogs_url,
    }

# devuelve el estado actual de la sincronizacion masiva de aliases
def get_alias_sync_status() -> dict:
    with _sync_lock:
        return {**_sync_state, "identities": _load_artist_map()}

# recorre en segundo plano los artistas locales pendientes para unificar sus aliases en Discogs
def start_alias_sync(music_dir: str | Path, token: str = "") -> dict:
    with _sync_lock:
        if _sync_state["running"]:
            return {**_sync_state, "identities": _load_artist_map()}

    tracks = scan_library(music_dir)
    by_artist = {}
    for t in tracks:
        a = (t.get("artist") or "").strip()
        if not a:
            continue
        by_artist.setdefault(a.lower(), []).append(t)

    known_map = _load_artist_map()
    pending = []
    for low, art_tracks in sorted(by_artist.items()):
        if low in known_map:
            continue
        display = (art_tracks[0].get("artist") or "").strip()
        pending.append((display, art_tracks))

    if not pending:
        return {"running": False, "done": 0, "total": 0, "current": "", "identities": known_map}

    def _worker():
        for idx, (display_name, art_tracks) in enumerate(pending, start=1):
            with _sync_lock:
                _sync_state["current"] = display_name
                _sync_state["done"] = idx - 1
            if display_name.lower() not in _load_artist_map():
                try:
                    get_artist_info(display_name, local_tracks=art_tracks, token=token)
                except Exception as e:
                    log.line(f"Alias sync error ({display_name}): {e}", "error")
                time.sleep(1.1)
        with _sync_lock:
            _sync_state["running"] = False
            _sync_state["done"] = len(pending)
            _sync_state["current"] = ""

    with _sync_lock:
        _sync_state["running"] = True
        _sync_state["done"] = 0
        _sync_state["total"] = len(pending)
        _sync_state["current"] = pending[0][0]

    threading.Thread(target=_worker, daemon=True).start()
    return {**_sync_state, "identities": known_map}