import copy
import re
import threading
import time

import requests

import log
from tagging import strip_discogs_suffix, file_duration
from matching import loose_title, score_candidates, GENERIC_WORDS
from slskd_client import slskd_search, slskd_download, QUEUE_WAIT_SEC, LONG_QUEUE_WAIT_SEC, BUSY_USERS

MAX_DOWNLOAD_TRIES = 6

ALBUM_FIRST = True
ALBUM_CACHE_TTL = 20 * 60
ALBUM_CACHE_MAX = 8
_album_cache = {}
_album_locks = {}
_album_guard = threading.Lock()

# Espaciado entre peticiones de cola a slskd para evitar rafagas 429 entre los 5 hilos
_dl_lock = threading.Lock()
_last_dl = 0.0
DL_MIN_INTERVAL = 0.35

def _slskd_download_safe(candidate, output_path, queue_wait_sec, audio_format):
    global _last_dl
    for attempt in range(3):
        with _dl_lock:
            wait = _last_dl + DL_MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_dl = time.monotonic()
        try:
            return slskd_download(candidate, output_path, queue_wait_sec=queue_wait_sec, audio_format=audio_format)
        except requests.HTTPError as e:
            if getattr(e.response, 'status_code', None) == 429 and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise

def _valid_slskd_query(q):
    # slskd devuelve 400 Bad Request si la consulta no tiene ninguna palabra de >= 2 caracteres (ej. "D & F")
    words = re.findall(r'[0-9A-Za-zÀ-ÿ]+', q or '')
    return any(len(w) >= 2 for w in words)

def _album_search(query):
    with _album_guard:
        lock = _album_locks.setdefault(query, threading.Lock())
    with lock:
        now = time.monotonic()
        hit = _album_cache.get(query)
        if hit and now - hit[0] < ALBUM_CACHE_TTL:
            return copy.deepcopy(hit[1]), True
        responses = slskd_search(query)
        with _album_guard:
            for k in [k for k, (t, _) in _album_cache.items() if now - t >= ALBUM_CACHE_TTL]:
                del _album_cache[k]
            while len(_album_cache) >= ALBUM_CACHE_MAX:
                del _album_cache[min(_album_cache, key=lambda k: _album_cache[k][0])]
            _album_cache[query] = (now, responses)
        return copy.deepcopy(responses), False

def download_track(artist, title, output_path, expected_duration_sec=0, tolerance=60, album_hint=None, audio_format='mp3', quality='normal'):
    search_artist = strip_discogs_suffix(artist)
    exp_sec_int = int(expected_duration_sec)
    duration_fmt = f"{exp_sec_int//60}:{exp_sec_int%60:02d}"

    attempts = []
    if album_hint and ALBUM_FIRST:
        attempts.append({'source': 'Soulseek (Album)', 'query': album_hint})
    attempts.append({'source': 'Soulseek (Exact)', 'query': f"{search_artist} {title}"})
    if album_hint and not ALBUM_FIRST:
        attempts.append({'source': 'Soulseek (Album)', 'query': album_hint})
    attempts.append({'source': 'Soulseek (Loose)', 'query': f"{search_artist} {loose_title(title)}"})
    core_words = [w for w in loose_title(title).split() if w.lower() not in GENERIC_WORDS]
    if loose_title(title).lower() != title.lower() and len(core_words) >= 2:
        attempts.append({'source': 'Soulseek (Title)', 'query': loose_title(title)})
    if (' ' in search_artist.strip() or len(search_artist.strip()) > 5) and _valid_slskd_query(search_artist):
        attempts.append({'source': 'Soulseek (Artist)', 'query': search_artist})

    tried = set()
    last_resort = []
    queued = []
    attempts.append({'source': 'Queued retry', 'query': None})
    attempts.append({'source': 'Last resort', 'query': None})

    for attempt in attempts:
        queue_wait = QUEUE_WAIT_SEC
        if attempt['source'] == 'Queued retry':
            if not queued:
                continue
            log.status(f"Waiting longer for {len(queued)} queued candidate(s)", "search")
            candidates = queued
            queue_wait = LONG_QUEUE_WAIT_SEC
            for c in candidates:
                tried.discard((c['username'], c['file']['filename']))
        elif attempt['query'] is None:
            if not last_resort:
                break
            log.status(f"Last resort: {len(last_resort)} low-bitrate file(s)", "search")
            candidates = last_resort
        else:
            if not _valid_slskd_query(attempt['query']):
                continue
            log.status(f"Searching [{attempt['source']}]...", "search")
            log.detail(f"Search [{attempt['source']}]: {attempt['query']} (Target: {duration_fmt} ±{tolerance}s)")
            try:
                if attempt['source'] == 'Soulseek (Album)':
                    responses, reused = _album_search(attempt['query'])
                    if reused:
                        log.detail("Album results reused (no new search)")
                else:
                    responses = slskd_search(attempt['query'])
            except requests.ConnectionError:
                raise SystemExit("Lost connection to slskd.")
            except requests.RequestException as e:
                log.detail(f"Search Error: {e}")
                continue
            strict = attempt['source'] not in ('Soulseek (Exact)', 'Soulseek (Loose)')
            candidates, desperate = score_candidates(responses, search_artist, title, expected_duration_sec, tolerance,
                                                     strict=strict, album_hint=album_hint,
                                                     skip_remix_check=(attempt['source'] == 'Soulseek (Album)'),
                                                     audio_format=audio_format, quality=quality)
            last_resort += desperate
            log.detail(f"{len(responses)} users, {len(candidates)} viable")

        candidates = sorted(candidates, key=lambda c: c['username'] in BUSY_USERS)
        tries = 0
        for c in candidates:
            key = (c['username'], c['file']['filename'])
            if key in tried:
                continue
            tried.add(key)
            tries += 1
            if tries > MAX_DOWNLOAD_TRIES:
                break

            dur = int(c['duration'] or 0)
            log.status(f"Downloading '{c['title']}' ({dur//60}:{dur%60:02d}, {c['bitrate'] or '?'}kbps) from {c['username']}", "downloading")
            try:
                final_file = _slskd_download_safe(c, output_path, queue_wait_sec=queue_wait, audio_format=audio_format)
            except requests.ConnectionError:
                raise SystemExit("Lost connection to slskd.")
            except requests.RequestException as e:
                log.detail(f"Download Error: {e}")
                continue
            if not final_file and c.pop('queued', False) and queue_wait == QUEUE_WAIT_SEC:
                queued.append(c)
            if final_file:
                real = file_duration(final_file)
                odd = expected_duration_sec > 0 and real and real < expected_duration_sec * 0.75
                note = 'verify' if (attempt['source'] in ('Soulseek (Title)', 'Soulseek (Artist)') or odd) else ''
                quality = 'FLAC' if c['ext'] == '.flac' else f"{c['bitrate'] or '?'}kbps"
                log.summary(f"goal:       {search_artist} - {title} ({duration_fmt})\n"
                            f"downloaded: {c['title']} ({real//60}:{real%60:02d}) {quality}{' verify' if note else ''}\n")
                return final_file, note

    log.detail("No matching track found in any source.")
    return None, ''