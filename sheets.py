import os
import re
import json
import hashlib
import shutil
import warnings
import datetime
import time
import threading
import openpyxl
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

warnings.filterwarnings('ignore', message='.*Python version.*past its end of life.*')

import gspread
from gspread.urls import DRIVE_FILES_API_V3_URL, SPREADSHEET_URL
from google.oauth2.service_account import Credentials
import requests

import bootstrap
import log
import gauth
import discogs
from stop import check_stop
from tagging import sanitize_filename, clean_artist, clean_title, tag_file
from downloader import download_track

CREDENTIALS_FILE = bootstrap.CREDENTIALS_FILE

THREADS = 5

# Columns (0-indexed)
COL_ARTIST = 1
COL_TITLE = 2
COL_DURATION = 3
COL_CHECKBOX = 5  # Column F
COL_STATUS = 6    # Column G
COL_NOTES = 7     # Column H
COL_ALBUM = 8     # Column I
COL_YEAR = 9      # Column J
COL_COVER = 10    # Column K
COL_BACK = 11     # Column L (contraportada, solo en hojas importadas desde la app)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

# Origen de una playlist: de donde salen las filas y donde se escribe el estado.
# El pipeline solo usa volumes() y set_status(); cualquier origen con esos dos metodos vale.
class GoogleSource:
    def __init__(self, client, name):
        self.name = name
        self.sheet = _read_with_retry(lambda: client.open(name))
        self._ws = {}
        self._pending = {}
        self._plock = threading.Lock()
        self._timer = None

    # Devuelve [(titulo_volumen, filas)], filas como listas de strings (lo que da get_all_values).
    # Una sola peticion (batchGet) para todos los volumenes en vez de una por pestana.
    def volumes(self):
        self._ws = _read_with_retry(lambda: {ws.title: ws for ws in self.sheet.worksheets()})
        titles = list(self._ws)
        res = _read_with_retry(lambda: self.sheet.values_batch_get([f"'{t}'" for t in titles]))
        ranges = res.get('valueRanges', [])
        return [(t, (ranges[i].get('values', []) if i < len(ranges) else [])) for i, t in enumerate(titles)]

    # Los estados se acumulan en memoria y se mandan juntos en un solo values.batchUpdate
    # cada FLUSH_INTERVAL segundos (si una celda cambia varias veces, solo se envia el ultimo valor).
    # Asi las descargas no esperan a Google: set_status vuelve al instante.
    def set_status(self, volume, row_num, text):
        with self._plock:
            self._pending[(volume, row_num)] = text
            if self._timer is None:
                self._timer = threading.Timer(FLUSH_INTERVAL, self.flush)
                self._timer.daemon = True
                self._timer.start()

    # Envia lo pendiente. Se llama sola por el temporizador y al final de process_playlist.
    def flush(self):
        with self._plock:
            pending, self._pending = self._pending, {}
            self._timer = None
        if not pending:
            return
        data = [{'range': f"'{vol}'!{_col_letter(COL_STATUS + 1)}{row}", 'values': [[text]]}
                for (vol, row), text in pending.items()]
        try:
            _write_with_retry(lambda: self.sheet.values_batch_update(
                {'valueInputOption': 'USER_ENTERED', 'data': data}))
        except Exception:
            # no perder los estados: se reponen (sin pisar los mas nuevos) para el siguiente flush
            with self._plock:
                for k, t in pending.items():
                    self._pending.setdefault(k, t)
            raise

def _col_letter(n):
    s = ''
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s

# Google limita las escrituras a 60/min por usuario y cada cancion hace 2 (con 5 hilos se
# supera enseguida). Fix 1: se espacian las escrituras entre todos los hilos (~50/min).
# Fix 2: si aun asi llega un 429, se reintenta con espera creciente en vez de abortar.
WRITE_INTERVAL = 1.2
FLUSH_INTERVAL = 2.0
_write_lock = threading.Lock()
_last_write = 0.0

def _throttle():
    global _last_write
    with _write_lock:
        wait = _last_write + WRITE_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_write = time.monotonic()

def _read_with_retry(fn, attempts=5):
    for n in range(attempts):
        try:
            return fn()
        except gspread.exceptions.APIError as e:
            if getattr(e.response, 'status_code', None) != 429 or n == attempts - 1:
                raise
            log.line("Google Sheets read limit reached, retrying in a few seconds...")
            time.sleep(min(60, 5 * 2 ** n))

def _write_with_retry(fn, attempts=6):
    for n in range(attempts):
        _throttle()
        try:
            return fn()
        except gspread.exceptions.APIError as e:
            if e.response.status_code != 429 or n == attempts - 1:
                raise
            check_stop()
            time.sleep(min(60, 5 * 2 ** n))

# Mismo contrato que GoogleSource, sobre una copia local en PLAYLISTS_DIR.
class XlsxSource:
    def __init__(self, path):
        self.path = Path(path)
        self.name = self.path.stem
        self.wb = openpyxl.load_workbook(self.path)
        self._lock = threading.Lock()

    def volumes(self):
        return [(ws.title, [[_cell_text(c) for c in row] for row in ws.iter_rows(values_only=True)])
                for ws in self.wb.worksheets]

    def flush(self):
        pass

    # openpyxl no escribe celdas sueltas: se cambia en memoria y se guarda el libro entero.
    def set_status(self, volume, row_num, text):
        with self._lock:
            self.wb[volume].cell(row_num, COL_STATUS + 1).value = text
            self.wb.save(self.path)

# Deja cada celda como la daria get_all_values(): texto, booleanos en mayusculas, horas como m:ss.
def _cell_text(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime.time):
        return f"{value.hour * 60 + value.minute}:{value.second:02d}"
    if isinstance(value, datetime.timedelta):
        total = int(value.total_seconds())
        return f"{total // 60}:{total % 60:02d}"
    return str(value)

def import_xlsx(src_path):
    src_path = Path(src_path)
    bootstrap.PLAYLISTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = bootstrap.PLAYLISTS_DIR / src_path.name
    old_status = {}
    if dest.exists():
        old = openpyxl.load_workbook(dest, read_only=True)
        for ws in old.worksheets:
            for i, row in enumerate(ws.iter_rows(min_col=COL_STATUS + 1, max_col=COL_STATUS + 1, values_only=True), start=1):
                if row[0]:
                    old_status[(ws.title, i)] = row[0]
        old.close()
    shutil.copyfile(src_path, dest)
    if old_status:
        wb = openpyxl.load_workbook(dest)
        for (title, i), text in old_status.items():
            if title in wb.sheetnames:
                wb[title].cell(i, COL_STATUS + 1).value = text
        wb.save(dest)
    return dest.stem

def xlsx_path(name):
    p = bootstrap.PLAYLISTS_DIR / f"{name}.xlsx"
    return p if p.exists() else None

def list_xlsx_playlists():
    result = []
    for p in sorted(bootstrap.PLAYLISTS_DIR.glob('*.xlsx'), key=lambda p: p.stem.lower()):
        try:
            wb = openpyxl.load_workbook(p, read_only=True)
            row = next(wb.worksheets[0].iter_rows(min_row=2, max_row=2, max_col=3, values_only=True), ())
            volumes = sum(1 for n in wb.sheetnames if n != RELEASES_SHEET)
            wb.close()
        except Exception:
            row, volumes = (), 0
        year = _cell_text(row[1]) if len(row) > 1 else ''
        match = IMAGE_URL_RE.search(str(row[2]) if len(row) > 2 else '')
        result.append({'title': p.stem, 'id': None, 'image_url': match.group(1) if match else None, 'image': None, 'year': year, 'volumes': volumes, 'source': 'xlsx'})
    return result

def setup_gspread():
    creds = gauth.load_credentials()
    if creds:
        return gspread.authorize(creds)
    if not CREDENTIALS_FILE.exists():
        print(f"Error: {CREDENTIALS_FILE} not found.")
        return None
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
    return gspread.authorize(creds)

IMAGE_URL_RE = re.compile(r'=IMAGE\(\s*"([^"]+)"', re.IGNORECASE)

COVER_CACHE_DIR = bootstrap.CACHE_DIR / 'covers'
HEADERS_CACHE = bootstrap.CACHE_DIR / 'headers.json'
BACKS_CACHE = bootstrap.CACHE_DIR / 'backs.json'

def get_cached_back_cover(name):
    if not BACKS_CACHE.exists():
        return None
    try:
        return json.loads(BACKS_CACHE.read_text(encoding='utf-8')).get(name)
    except Exception:
        return None

def _save_cached_back_cover(name, url):
    with _cache_lock:
        try:
            data = json.loads(BACKS_CACHE.read_text(encoding='utf-8')) if BACKS_CACHE.exists() else {}
        except Exception:
            data = {}
        if data.get(name) != url:
            data[name] = url
            BACKS_CACHE.parent.mkdir(parents=True, exist_ok=True)
            BACKS_CACHE.write_text(json.dumps(data), encoding='utf-8')

_cache_lock = threading.Lock()
_read_lock = threading.Lock()

def _get_cached_header(spreadsheet_id):
    if not HEADERS_CACHE.exists():
        return None
    try:
        return json.loads(HEADERS_CACHE.read_text(encoding='utf-8')).get(spreadsheet_id)
    except Exception:
        return None

def _save_cached_header(spreadsheet_id, val):
    with _cache_lock:
        try:
            data = json.loads(HEADERS_CACHE.read_text(encoding='utf-8')) if HEADERS_CACHE.exists() else {}
        except Exception:
            data = {}
        data[spreadsheet_id] = list(val)
        HEADERS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        HEADERS_CACHE.write_text(json.dumps(data), encoding='utf-8')

# Limita a 4 peticiones simultaneas a Google, cada una con su propio client (thread-safe).
_google_sem = threading.Semaphore(4)

# Dos peticiones: titulos de las pestanas (para contar volumenes) y A2:C2 de la primera
# (ano y formula de la portada). _read_lock evita colisiones entre hilos en gspread.
def _read_header(client, spreadsheet_id):
    url = SPREADSHEET_URL % spreadsheet_id
    # 1) titulos de TODAS las pestanas. Tiene que ir sin `ranges`: con `ranges` la API solo devuelve
    #    las pestanas que tocan el rango (aqui solo la primera, Releases) y el conteo salia siempre 0.
    titles = _read_with_retry(lambda: client.http_client.request(
        'get', url, params={'fields': 'sheets.properties.title'}).json())
    volumes = sum(1 for sh in (titles.get('sheets') or [])
                  if (sh.get('properties') or {}).get('title', RELEASES_SHEET) != RELEASES_SHEET)
    # 2) A2:C2 de la primera pestana: ano y formula de la portada
    params = {
        'includeGridData': 'true',
        'ranges': 'A2:C2',
        'fields': 'sheets(properties.title,data.rowData.values.userEnteredValue)'
    }
    meta = _read_with_retry(lambda: client.http_client.request('get', url, params=params).json())
    sheets = meta.get('sheets') or []
    first = sheets[0] if sheets else {}
    rows = (first.get('data') or [{}])[0].get('rowData') or []
    vals = (rows[0].get('values') or []) if rows else []

    def cell_str(i):
        if i >= len(vals):
            return ''
        uv = vals[i].get('userEnteredValue') or {}
        return str(uv.get('formulaValue') or uv.get('stringValue') or uv.get('numberValue') or '')

    year = cell_str(1)
    match = IMAGE_URL_RE.search(cell_str(2))
    return (match.group(1) if match else None), str(year), volumes

def fetch_image(url, timeout=10):
    COVER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = COVER_CACHE_DIR / (hashlib.sha1(url.encode()).hexdigest() + '.img')
    if cached.exists():
        return cached.read_bytes()
    r = requests.get(url, headers={'User-Agent': 'music-manager/2.0'}, timeout=timeout)
    r.raise_for_status()
    cached.write_bytes(r.content)
    return r.content

# gspread.list_spreadsheet_files no filtra la papelera: preguntamos a Drive directamente.
def _list_sheets(client):
    files = []
    params = {'q': "mimeType='application/vnd.google-apps.spreadsheet' and trashed = false",
              'fields': 'nextPageToken,files(id,name)', 'pageSize': 1000}
    while True:
        res = client.http_client.request('get', DRIVE_FILES_API_V3_URL, params=params).json()
        files.extend(res.get('files', []))
        if not res.get('nextPageToken'):
            return files
        params['pageToken'] = res['nextPageToken']

# Papelera de Drive, no borrado definitivo: se recupera durante 30 dias.
def trash_sheet(client, name):
    for f in _list_sheets(client):
        if f['name'] == name:
            client.http_client.request('patch', f"{DRIVE_FILES_API_V3_URL}/{f['id']}", json={'trashed': True})
            return True
    return False

# details=False: solo nombres (rapido); la portada, el ano y los volumenes se piden despues
# por playlist con playlist_header, para que la estanteria se vaya llenando segun llegan.
def list_playlists(with_images=True, workers=8, details=True):
    client = setup_gspread()
    if not client:
        return list_xlsx_playlists()
    with _read_lock:
        files = sorted(_list_sheets(client), key=lambda f: f['name'].lower())
    playlists = [{'title': f['name'], 'id': f['id'], 'image_url': None, 'image': None, 'year': '', 'volumes': 0, 'source': 'google'} for f in files]
    if not details:
        return list_xlsx_playlists() + playlists

    def fill(p):
        try:
            p['image_url'], p['year'], p['volumes'] = _read_header(client, p['id'])
            if with_images and p['image_url']:
                p['image'] = fetch_image(p['image_url'])
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(fill, playlists))
    return list_xlsx_playlists() + playlists

def playlist_header(name, spreadsheet_id=None):
    if xlsx_path(name):
        for p in list_xlsx_playlists():
            if p['title'] == name:
                return p['image_url'], p['year'], p['volumes']

    def refresh():
        with _google_sem:
            for attempt in range(3):
                try:
                    c = setup_gspread()
                    if not c:
                        return None, '', 0
                    sid = spreadsheet_id or next((f['id'] for f in _list_sheets(c) if f['name'] == name), None)
                    if not sid:
                        return None, '', 0
                    res = _read_header(c, sid)
                    if res[2] > 0:
                        _save_cached_header(sid, res)
                    return res
                except Exception:
                    if attempt < 2:
                        time.sleep(1.0 * (attempt + 1))
                        continue
                    return None, '', 0
        return None, '', 0

    if spreadsheet_id:
        cached = _get_cached_header(spreadsheet_id)
        if cached and len(cached) == 3 and cached[2] > 0:
            threading.Thread(target=refresh, daemon=True).start()
            return tuple(cached)
    return refresh()

# ---------- crear y rellenar playlists (lo que hacia playlistHelper.gs) ----------
# Formato (anchos, casillas, ocultar columnas...) no tiene atajo en gspread: va por
# batch_update, una lista de "requests" de la API de Sheets. Indices desde 0, fin exclusivo.
RELEASES_SHEET = 'Releases'
VOLUME_HEADERS = ['Track #', 'Artist', 'Title', 'Duration', 'Cumulative', 'Add to Playlist', 'Notes']
VOLUME_WIDTHS = [60, 300, 400, 80, 80, 100, 150]

def _col_width(ws, col, px):
    return {'updateDimensionProperties': {
        'range': {'sheetId': ws.id, 'dimension': 'COLUMNS', 'startIndex': col, 'endIndex': col + 1},
        'properties': {'pixelSize': px}, 'fields': 'pixelSize'}}

def _grid(ws, row0, row1, col0, col1):
    rng = {'sheetId': ws.id, 'startRowIndex': row0, 'startColumnIndex': col0, 'endColumnIndex': col1}
    if row1 is not None:
        rng['endRowIndex'] = row1
    return rng

def create_playlist(client, name, folder_id=None):
    spreadsheet = client.create(name, folder_id=folder_id or None)
    if folder_id:
        file_url = f"{DRIVE_FILES_API_V3_URL}/{spreadsheet.id}"
        metadata = client.http_client.request(
            'get', file_url, params={'fields': 'parents'}
        ).json()
        parents = metadata.get('parents', [])
        if folder_id not in parents:
            params = {
                'addParents': folder_id,
                'supportsAllDrives': 'true',
            }
            if parents:
                params['removeParents'] = ','.join(parents)
            client.http_client.request('patch', file_url, params=params, json={})
    return spreadsheet

# Pestana Releases la primera, con cabeceras y anchos. Se llama cada vez, como el script.
def _releases_sheet(spreadsheet):
    try:
        ws = spreadsheet.worksheet(RELEASES_SHEET)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(RELEASES_SHEET, rows=100, cols=26, index=0)
    ws.update(values=[['NAME OF THE ALBUM', 'YEAR', 'COVER']], range_name='A1:C1')
    spreadsheet.batch_update({'requests': [
        _col_width(ws, 0, 320), _col_width(ws, 1, 100), _col_width(ws, 2, 220),
        {'updateSheetProperties': {'properties': {'sheetId': ws.id, 'index': 0}, 'fields': 'index'}},
    ]})
    return ws

# Cada peticion a Google tarda; aqui se agrupan: una para crear las pestanas que falten, una
# para todas las celdas y una para todo el formato. Crear una playlist baja de ~12 a ~5.
def setup_sheet(spreadsheet, vol_num):
    titles = [f'V {i}' for i in range(1, vol_num + 1)]
    existing = {ws.title: ws for ws in spreadsheet.worksheets()}
    missing = [RELEASES_SHEET] if RELEASES_SHEET not in existing else []
    missing += [t for t in titles if t not in existing]
    if missing:
        def props(t):
            p = {'title': t, 'gridProperties': {'rowCount': 100 if t == RELEASES_SHEET else 200, 'columnCount': 26}}
            if t == RELEASES_SHEET:
                p['index'] = 0
            return p
        spreadsheet.batch_update({'requests': [{'addSheet': {'properties': props(t)}} for t in missing]})
        existing = {ws.title: ws for ws in spreadsheet.worksheets()}
    releases = existing[RELEASES_SHEET]

    # celdas: cabeceras de Releases y de cada volumen (A:G se limpia con un rango vacio)
    data = [{'range': f"'{RELEASES_SHEET}'!A1:C1", 'values': [['NAME OF THE ALBUM', 'YEAR', 'COVER']]}]
    clear = []
    for t in titles:
        clear.append(f"'{t}'!A:G")
        data.append({'range': f"'{t}'!A1:G1", 'values': [VOLUME_HEADERS]})
        data.append({'range': f"'{t}'!I1:K1", 'values': [['Album', 'Year', 'CoverURL']]})
    spreadsheet.values_batch_clear(body={'ranges': clear})
    spreadsheet.values_batch_update({'valueInputOption': 'RAW', 'data': data})

    # formato
    requests = [_col_width(releases, 0, 320), _col_width(releases, 1, 100), _col_width(releases, 2, 220),
                {'updateSheetProperties': {'properties': {'sheetId': releases.id, 'index': 0}, 'fields': 'index'}}]
    for t in titles:
        ws = existing[t]
        requests += [_col_width(ws, c, w) for c, w in enumerate(VOLUME_WIDTHS)]
        # quitar casillas y formato de un setup anterior
        requests.append({'setDataValidation': {'range': _grid(ws, 1, None, 0, 7)}})
        requests.append({'repeatCell': {'range': _grid(ws, 1, None, 0, 11),
                                        'cell': {'userEnteredFormat': {}}, 'fields': 'userEnteredFormat'}})
        requests.append({'updateDimensionProperties': {
            'range': {'sheetId': ws.id, 'dimension': 'COLUMNS', 'startIndex': 7, 'endIndex': 11},
            'properties': {'hiddenByUser': True}, 'fields': 'hiddenByUser'}})
    # la pestana vacia que Google crea por defecto sobra
    for title, ws in existing.items():
        if title in ('Sheet1', 'Hoja 1') and len(existing) > 1:
            requests.append({'deleteSheet': {'sheetId': ws.id}})
    spreadsheet.batch_update({'requests': requests})

def add_volume(spreadsheet):
    existing = [ws.title for ws in spreadsheet.worksheets()]
    nums = [int(m.group(1)) for t in existing if (m := re.match(r'^V\s+(\d+)$', t))]
    title = f'V {max(nums, default=0) + 1}'
    ws = spreadsheet.add_worksheet(title=title, rows=200, cols=26)
    spreadsheet.values_batch_update({'valueInputOption': 'RAW', 'data': [
        {'range': f"'{title}'!A1:G1", 'values': [VOLUME_HEADERS]},
        {'range': f"'{title}'!I1:K1", 'values': [['Album', 'Year', 'CoverURL']]},
    ]})
    requests = [_col_width(ws, c, w) for c, w in enumerate(VOLUME_WIDTHS)]
    requests.append({'updateDimensionProperties': {
        'range': {'sheetId': ws.id, 'dimension': 'COLUMNS', 'startIndex': 7, 'endIndex': 11},
        'properties': {'hiddenByUser': True}, 'fields': 'hiddenByUser'}})
    spreadsheet.batch_update({'requests': requests})
    return title

def delete_volume(spreadsheet, volume):
    if volume == RELEASES_SHEET:
        raise RuntimeError('Cannot delete Releases sheet.')
    sheets = spreadsheet.worksheets()
    if len(sheets) <= 1:
        raise RuntimeError('Cannot delete the only remaining sheet.')
    spreadsheet.del_worksheet(spreadsheet.worksheet(volume))

def _retry_429(fn, progress=log.line):
    for attempt in range(4):
        try:
            return fn()
        except gspread.exceptions.APIError as e:
            if getattr(e.response, 'status_code', None) == 429 and attempt < 3:
                progress('Google Sheets quota reached, waiting 60s...')
                time.sleep(62)
            else:
                raise

def import_release(spreadsheet, vol_title, release_id, token=''):
    ws = spreadsheet.worksheet(vol_title)
    ws.batch_clear(['A2:G'])
    data = discogs.release(release_id, token)
    album = data.get('title', '')
    year = data.get('year', '')
    images = data.get('images') or []
    cover = images[0].get('uri', '') if images else ''
    back = images[1].get('uri', '') if len(images) > 1 else ''

    rows = []
    cumulative = 0
    counter = 1
    for track in data.get('tracklist', []):
        if track.get('type_') != 'track':
            continue
        seconds = parse_duration(track.get('duration') or '0:00')
        cumulative += seconds
        position = track.get('position') or f'{counter:02d}'
        counter += 1
        artists = track.get('artists') or data.get('artists') or []
        # Sheets guarda las horas como fraccion de dia; con formato [h]:mm:ss se ven como duracion
        rows.append([position, ' & '.join(a['name'] for a in artists), track.get('title', ''),
                     seconds / 86400, cumulative / 86400, False, ''])
    updates = [{'range': 'I1:L1', 'values': [[album, year, cover, back]]}]
    if rows:
        updates.append({'range': f'A2:G{len(rows) + 1}', 'values': rows})
    ws.batch_update(updates)
    if rows:
        spreadsheet.batch_update({'requests': [
            {'repeatCell': {'range': _grid(ws, 1, len(rows) + 1, 3, 5),
                            'cell': {'userEnteredFormat': {'numberFormat': {'type': 'TIME', 'pattern': '[h]:mm:ss'}}},
                            'fields': 'userEnteredFormat.numberFormat'}},
            # la "casilla" de Sheets es una validacion booleana con interfaz
            {'setDataValidation': {'range': _grid(ws, 1, len(rows) + 1, 5, 6),
                                   'rule': {'condition': {'type': 'BOOLEAN'}, 'strict': True, 'showCustomUi': True}}},
            {'repeatCell': {'range': _grid(ws, 1, len(rows) + 1, 0, 7),
                            'cell': {'userEnteredFormat': {'horizontalAlignment': 'LEFT'}},
                            'fields': 'userEnteredFormat.horizontalAlignment'}},
        ]})
    _append_release(spreadsheet, album, year, cover)
    log.line(f'{vol_title}: {album} · {len(rows)} tracks')
    return album

def _append_release(spreadsheet, album, year, cover):
    ws = _releases_sheet(spreadsheet)
    row = max(len(ws.get_all_values()) + 1, 2)
    formula = '=IMAGE("' + cover.replace('"', '""') + '")' if cover else ''
    # USER_ENTERED: que la formula se evalue en vez de guardarse como texto
    ws.update(values=[[album, year, formula]], range_name=f'A{row}:C{row}', value_input_option='USER_ENTERED')
    spreadsheet.batch_update({'requests': [{'updateDimensionProperties': {
        'range': {'sheetId': ws.id, 'dimension': 'ROWS', 'startIndex': row - 1, 'endIndex': row},
        'properties': {'pixelSize': 180}, 'fields': 'pixelSize'}}]})

def import_releases(spreadsheet, release_ids, token='', progress=log.line):
    if not release_ids:
        raise RuntimeError('No releases provided.')
    _retry_429(lambda: setup_sheet(spreadsheet, len(release_ids)), progress)
    for i, r_id in enumerate(release_ids, start=1):
        progress(f'Importing release {i}/{len(release_ids)}...')
        _retry_429(lambda r_id=r_id, i=i: import_release(spreadsheet, f'V {i}', r_id, token), progress)

def import_list(spreadsheet, list_id, token='', progress=log.line):
    data = discogs.list_items(list_id, token)
    items = [it['id'] for it in data.get('items', []) if it.get('type') == 'release']
    if not items:
        raise RuntimeError('The list has no releases.')
    import_releases(spreadsheet, items, token, progress)

# Detalle de una playlist para la ficha: temas por volumen, marcadas, descargadas y
# contraportada. Lee todos los volumenes, asi que solo se pide para el disco seleccionado.
def playlist_info(source):
    volumes = []
    marked = downloaded = 0
    back = ''
    for vol_title, rows in source.volumes():
        if vol_title == RELEASES_SHEET:
            continue
        header = rows[0] if rows else []
        if not back and len(header) > COL_BACK:
            back = header[COL_BACK]
        tracks = []
        for row_num, row in enumerate(rows[1:], start=2):
            if len(row) <= COL_CHECKBOX or not (row[COL_ARTIST].strip() or row[COL_TITLE].strip()):
                continue
            is_marked = row[COL_CHECKBOX].lower() == 'true'
            status = row[COL_STATUS] if len(row) > COL_STATUS else ''
            marked += is_marked
            downloaded += is_marked and 'Downloaded' in status
            tracks.append({'n': row[0].strip(), 'row': row_num, 'artist': row[COL_ARTIST], 'title': row[COL_TITLE],
                           'marked': is_marked, 'status': status})
        album = header[COL_ALBUM] if len(header) > COL_ALBUM else ''
        volumes.append({'title': vol_title, 'album': album, 'tracks': tracks})
    if back:
        _save_cached_back_cover(source.name, back)
        threading.Thread(target=lambda: fetch_image(back), daemon=True).start()
    return {'volumes': volumes, 'marked': marked, 'downloaded': downloaded, 'back_cover_url': back or None}

# para limpiar el formato de duración, que tenga sentido
def parse_duration(duration_val):
    if not duration_val: return 0
    try:
        parts = list(map(int, str(duration_val).strip().split(':')))
        if len(parts) == 3: return parts[0] * 3600 + parts[1] * 60 + parts[2]
        elif len(parts) == 2: return parts[0] * 60 + parts[1]
    except ValueError: pass
    return 0

def process_playlist(source, base_download_dir, audio_format='mp3', quality='normal'):
    spreadsheet_name = source.name

    # 1. Creo la carpeta de descargas si no existe
    if not os.path.exists(base_download_dir):
        os.makedirs(base_download_dir)
    review = []
    pool = ThreadPoolExecutor(max_workers=THREADS)
    jobs = []
    
    # 2. Por cada volumen de la playlist, miro las filas y veo cuales estan checkeadas para descargar o eliminar
    for vol_title, rows in source.volumes():
        vol_match = re.search(r'\d+', vol_title)
        album_name = f"{spreadsheet_name} {vol_match.group(0)}" if vol_match else spreadsheet_name
        header = rows[0] if rows else []
        album_year = header[COL_YEAR] if len(header) > 9 else ''      # J1
        cover_url = header[COL_COVER] if len(header) > 10 else ''     # K1
        cover_bytes = None
        if cover_url:
            try:
                cover_bytes = fetch_image(cover_url)
            except Exception as e:
                log.line(f"Cover not available: {e}", "error")
        album_hint = f"{spreadsheet_name} {vol_match.group(0)}" if vol_match else None

        # 2.1 Si no hay filas o solo hay una (header), salto esta hoja
        if len(rows) < 2: continue
        
        # 2.2 Por cada fila (excepto la primera que es el header), miro a ver que hago
        for i in range(1, len(rows)):
            check_stop()
            row = rows[i]
            row_num = i + 1
            
            # Miro si la fila tiene cancion (si no hay checkbox, no hay cancion, asi que la salto)
            if len(row) <= COL_CHECKBOX: continue
            
            artist = clean_artist(row[COL_ARTIST])
            title = clean_title(row[COL_TITLE])
            track_no = row[0].strip()
            duration_str = row[COL_DURATION]
            is_checked = row[COL_CHECKBOX].lower() == 'true'
            status = row[COL_STATUS] if len(row) > COL_STATUS else ""
            
            filename = f"{artist} - {title}"
            safe_filename = sanitize_filename(filename)
            
            file_path = os.path.join(base_download_dir, safe_filename)

            # Si esta checkeada y no esta descargada, la descargo
            if is_checked and "Downloaded" not in status:
                exp_seconds = parse_duration(duration_str)
                # Pongo el trabajo (descargar una cancion) en la cola del pool de threads
                jobs.append(pool.submit(download_row, source, vol_title, row_num, artist, title, file_path, exp_seconds, album_hint,
                                        album_name, album_year, track_no, cover_bytes, review, audio_format, quality))
                
            # Si no esta checkeada pero esta descargada, la borro
            elif not is_checked and "Downloaded" in status and "Deleting" not in status:
                log.song((vol_title, row_num), f"[{vol_title}] {filename}")
                for ext in ('.mp3', '.flac'):
                    p = file_path + ext
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                            log.status("Deleted", "done")
                        except Exception as e:
                            log.status(f"Del Error: {e}", "error")
                
                source.set_status(vol_title, row_num, "")

    # Espero a que terminen todos los trabajos
    try:
        for job in jobs:
            job.result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        source.flush()

    if review:
        log.line(f"\nTo review ({len(review)}):", "failed")
        for item in review:
            log.line("  " + item)


def download_row(source, vol_title, row_num, artist, title, file_path, exp_seconds, album_hint,
                 album_name, album_year, track_no, cover_bytes, review, audio_format='mp3', quality='normal'):
    check_stop()
    filename = f"{artist} - {title}"
    log.song((vol_title, row_num), f"[{vol_title}] {filename}")
    source.set_status(vol_title, row_num, "Downloading...")

    try:
        final_path, note = download_track(artist, title, file_path, expected_duration_sec=exp_seconds, tolerance=60,
                                          album_hint=album_hint, audio_format=audio_format, quality=quality)
    except SystemExit:
        source.set_status(vol_title, row_num, "")
        raise

    # si ha funcionado, pongo los tags
    if final_path:
        tag_file(final_path, artist, title, album_name, album_year, track_no, cover_bytes)
        source.set_status(vol_title, row_num, f"Downloaded ({note})" if note else "Downloaded")
        log.status(f"Done ({note})" if note else "Done", "done")
        if note:
            review.append(f"{filename}: {note}")
    else:
        source.set_status(vol_title, row_num, "Failed, Do it manually")
        log.status("Failed", "failed")
        review.append(f"{filename}: failed")
        log.summary(f"goal:       {filename}\nFAILED\n")
        
# Actualiza la columna F (checkbox) para una lista de cambios [(volume, row, marked), ...]
def update_tracks_marked(name: str, edits: list[tuple[str, int, bool]]):
    path = xlsx_path(name)
    if path:
        wb = openpyxl.load_workbook(path)
        for vol, row, marked in edits:
            if vol not in wb.sheetnames:
                raise ValueError(f"Volume '{vol}' not found.")
            wb[vol].cell(row, COL_CHECKBOX + 1).value = bool(marked)
        wb.save(path)
        return

    client = setup_gspread()
    if not client:
        raise RuntimeError("Sign in with Google first.")
    spreadsheet = client.open(name)
    data = [
        {'range': f"'{vol}'!{_col_letter(COL_CHECKBOX + 1)}{row}", 'values': [[bool(marked)]]}
        for vol, row, marked in edits
    ]
    _write_with_retry(lambda: spreadsheet.values_batch_update({
        'valueInputOption': 'USER_ENTERED',
        'data': data
    }))

def find_album_in_sheets(album_name: str):
    """Busca un album (ej. 'Thunderdome 7') en la pestana Releases / volumenes y devuelve sus datos."""
    target = album_name.strip()
    if not target:
        return None
    target_low = target.lower()

    m_vol = re.match(r"^(.*?)[\s\-:]+(\d+)$", target)
    series_guess = m_vol.group(1).strip().lower() if m_vol else ""
    vol_num_guess = m_vol.group(2) if m_vol else ""

    def parse_releases_rows(sname: str, rel_rows: list, vol_rows: list | None = None) -> dict | None:
        # 1) Si tenemos las filas de V <num>, mirar I1:L1 primero
        if vol_rows:
            header = vol_rows[0] if vol_rows else []
            official_title = (header[COL_ALBUM] if len(header) > COL_ALBUM else "").strip() or target
            year = (header[COL_YEAR] if len(header) > COL_YEAR else "").strip()
            cover_url = (header[COL_COVER] if len(header) > COL_COVER else "").strip()
            back_url = (header[COL_BACK] if len(header) > COL_BACK else "").strip()
            total_tracks = sum(
                1 for r in vol_rows[1:]
                if len(r) > COL_TITLE and (str(r[COL_ARTIST]).strip() or str(r[COL_TITLE]).strip())
            )
            # Completar portada o año desde Releases si faltan en I1:L1
            if rel_rows and vol_num_guess.isdigit():
                idx = int(vol_num_guess)
                if 1 <= idx < len(rel_rows):
                    rrow = rel_rows[idx]
                    if not cover_url and len(rrow) > 2:
                        m_img = IMAGE_URL_RE.search(str(rrow[2]))
                        if m_img:
                            cover_url = m_img.group(1)
                    if not year and len(rrow) > 1:
                        year = str(rrow[1]).strip()
                    if official_title == target and len(rrow) > 0 and str(rrow[0]).strip():
                        official_title = str(rrow[0]).strip()
            return {
                "series": sname,
                "title": official_title,
                "year": year,
                "cover_url": cover_url,
                "back_cover_url": back_url,
                "total_tracks": total_tracks,
            }

        # 2) Si no, buscar por indice de volumen o nombre exacto en Releases
        if rel_rows:
            if vol_num_guess.isdigit() and (slow == series_guess or target_low.startswith(slow + " ")):
                idx = int(vol_num_guess)
                if 1 <= idx < len(rel_rows):
                    rrow = rel_rows[idx]
                    r_alb = str(rrow[0]).strip() if len(rrow) > 0 else target
                    r_year = str(rrow[1]).strip() if len(rrow) > 1 else ""
                    m_img = IMAGE_URL_RE.search(str(rrow[2]) if len(rrow) > 2 else "")
                    return {
                        "series": sname,
                        "title": r_alb or target,
                        "year": r_year,
                        "cover_url": m_img.group(1) if m_img else "",
                        "back_cover_url": "",
                        "total_tracks": 0,
                    }
            for rrow in rel_rows[1:]:
                r_alb = str(rrow[0]).strip() if len(rrow) > 0 else ""
                if r_alb.lower() == target_low:
                    r_year = str(rrow[1]).strip() if len(rrow) > 1 else ""
                    m_img = IMAGE_URL_RE.search(str(rrow[2]) if len(rrow) > 2 else "")
                    return {
                        "series": sname,
                        "title": r_alb,
                        "year": r_year,
                        "cover_url": m_img.group(1) if m_img else "",
                        "back_cover_url": "",
                        "total_tracks": 0,
                    }
        return None

    # 1. Revisar copias locales .xlsx
    for p in bootstrap.PLAYLISTS_DIR.glob("*.xlsx"):
        sname = p.stem
        slow = sname.lower()
        if series_guess and slow != series_guess and not target_low.startswith(slow):
            continue
        try:
            wb = openpyxl.load_workbook(p, read_only=True)
            rel_rows = [[_cell_text(c) for c in row] for row in wb[RELEASES_SHEET].iter_rows(values_only=True)] if RELEASES_SHEET in wb.sheetnames else []
            vol_rows = None
            if vol_num_guess:
                for vt in wb.sheetnames:
                    if vt != RELEASES_SHEET and (m := re.search(r"\d+", vt)) and m.group(0) == vol_num_guess:
                        vol_rows = [[_cell_text(c) for c in row] for row in wb[vt].iter_rows(values_only=True)]
                        break
            wb.close()
            res = parse_releases_rows(sname, rel_rows, vol_rows)
            if res:
                return res
        except Exception:
            continue

    # 2. Revisar Google Sheets (pidiendo formulas para leer =IMAGE("..."))
    try:
        client = setup_gspread()
        if not client:
            return None
        for f in _list_sheets(client):
            sname = f["name"]
            slow = sname.lower()
            if series_guess and slow != series_guess and not target_low.startswith(slow):
                continue
            try:
                sh = _read_with_retry(lambda fid=f["id"]: client.open_by_key(fid))
                titles = [ws.title for ws in _read_with_retry(lambda: sh.worksheets())]
                ranges = []
                has_rel = RELEASES_SHEET in titles
                if has_rel:
                    ranges.append(f"'{RELEASES_SHEET}'!A1:C100")
                vol_title = None
                if vol_num_guess and (slow == series_guess or target_low.startswith(slow + " ")):
                    for vt in titles:
                        if vt != RELEASES_SHEET and (m := re.search(r"\d+", vt)) and m.group(0) == vol_num_guess:
                            vol_title = vt
                            ranges.append(f"'{vt}'!A1:L120")
                            break
                if not ranges:
                    continue
                batch = _read_with_retry(lambda: sh.values_batch_get(ranges, params={"valueRenderOption": "FORMULA"}))
                vr = batch.get("valueRanges", [])
                idx = 0
                rel_rows = vr[idx].get("values", []) if has_rel and idx < len(vr) else []
                if has_rel:
                    idx += 1
                vol_rows = vr[idx].get("values", []) if vol_title and idx < len(vr) else None
                res = parse_releases_rows(sname, rel_rows, vol_rows)
                if res:
                    return res
            except Exception:
                continue
    except Exception:
        return None

    return None