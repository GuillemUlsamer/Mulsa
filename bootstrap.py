"""
Primer arranque de Mulsa: deja slskd descargado y configurado sin que el
usuario toque YAML, keys ni carpetas. Los datos viven en %LOCALAPPDATA%\Mulsa.
"""
import os
import io
import json
import re
import secrets
import shutil
import requests
import zipfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

# Datos de la app: %LOCALAPPDATA%\Mulsa (Windows). Fuera del codigo.
local_appdata = os.environ.get('LOCALAPPDATA')
if not local_appdata:
    local_appdata = Path.home() / 'AppData' / 'Local'
APP_DIR = Path(local_appdata) / 'Mulsa'
PLAYLISTS_DIR = APP_DIR / 'playlists'

# La app se llamaba Music Manager: si existe la carpeta vieja y no la nueva, se renombra
# y se actualizan las rutas absolutas que config.json guarda (exe, app_dir).
_OLD_APP_DIR = APP_DIR.with_name('MusicManager')
if _OLD_APP_DIR.exists() and not APP_DIR.exists():
    _OLD_APP_DIR.rename(APP_DIR)
    _cfg = APP_DIR / 'config.json'
    if _cfg.exists():
        _cfg.write_text(_cfg.read_text(encoding='utf-8').replace(json.dumps(str(_OLD_APP_DIR))[1:-1], json.dumps(str(APP_DIR))[1:-1]), encoding='utf-8')

APP_DIR.mkdir(parents=True, exist_ok=True)

TOOLS_DIR = APP_DIR / 'tools'
SLSKD_DIR = TOOLS_DIR / 'slskd'
SLSKD_EXE = SLSKD_DIR / 'slskd.exe'
SLSKD_APP_DIR = TOOLS_DIR / 'slskd_data'
SLSKD_YML = SLSKD_APP_DIR / 'slskd.yml'
CACHE_DIR = APP_DIR / 'cache'

CONFIG_FILE = APP_DIR / 'config.json'
CREDENTIALS_FILE = APP_DIR / 'credentials.json'
GOOGLE_TOKEN_FILE = APP_DIR / 'google_token.json'
import config as app_config
app_config.reload_cfg()

# Carpeta de musica: la elige el usuario en la pantalla 0; esto es solo el valor por defecto.
DEFAULT_MUSIC_DIR = Path.home() / 'Music' / 'Mulsa'

WEB_PORT = 5030
LISTEN_PORT = 50300
YML_VERSION = 3
GITHUB_LATEST = 'https://api.github.com/repos/slskd/slskd/releases/latest'

def inbox_dir(music_dir):
    return SLSKD_APP_DIR / '_slskd_inbox'

def incomplete_dir(music_dir):
    return SLSKD_APP_DIR / '_slskd_incomplete'

def is_configured():
    google = CREDENTIALS_FILE.exists() or GOOGLE_TOKEN_FILE.exists()
    return google and all(p.exists() for p in (CONFIG_FILE, SLSKD_EXE, SLSKD_YML))

def load_config():
    with open(CONFIG_FILE, encoding='utf-8') as f:
        return json.load(f)

def read_soulseek_password():
    if not SLSKD_YML.exists():
        return ''
    m = re.search(r'^\s*password:\s*"?(.*?)"?\s*$', SLSKD_YML.read_text(encoding='utf-8'), re.MULTILINE)
    return m.group(1) if m else ''

def download_slskd(progress):
    """Baja la ultima release de slskd para Windows x64 y la descomprime en tools/slskd."""
    if SLSKD_EXE.exists():
        progress("slskd already downloaded.")
        return
    progress("Checking latest slskd version...")
    release = requests.get(GITHUB_LATEST, timeout=30, headers={'Accept': 'application/vnd.github+json'})
    release.raise_for_status()
    assets = release.json().get('assets', [])
    asset = next((a for a in assets if re.search(r'win-x64\.zip$', a['name'])), None)
    if not asset:
        raise RuntimeError("Could not find the Windows zip in the slskd release.")

    progress(f"Downloading {asset['name']} ({asset['size'] // 1_000_000} MB)...")
    buf = io.BytesIO()
    with requests.get(asset['browser_download_url'], stream=True, timeout=60) as r:
        r.raise_for_status()
        total, done = asset['size'], 0
        for chunk in r.iter_content(chunk_size=1 << 20):
            buf.write(chunk)
            done += len(chunk)
            progress(f"Downloading slskd... {done * 100 // total}%")

    progress("Extracting slskd...")
    SLSKD_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(buf) as z:
        z.extractall(SLSKD_DIR)
    if not SLSKD_EXE.exists():
        raise RuntimeError("The zip did not contain slskd.exe where expected.")

def write_slskd_yml(username, password, api_key, share_dir=None, listen_port=LISTEN_PORT):
    shares = f"    - {share_dir}\n" if share_dir else ""
    yml = f"""# Generado por Mulsa. No editar a mano: se regenera desde la app.
soulseek:
  username: {username}
  password: "{password}"
  description: "mulsa"
  listen_port: {listen_port}
  distributed_network:
    disabled: true

directories:
  downloads: {inbox_dir()}
  incomplete: {incomplete_dir()}

shares:
  directories:
{shares}  filters:
    - \\.ini$
    - Thumbs\\.db$
    - desktop\\.ini$

web:
  port: {WEB_PORT}
  https:
    disabled: true
  authentication:
    disabled: false
    username: admin
    password: "{secrets.token_urlsafe(12)}"
    api_keys:
      music_manager:
        key: {api_key}
        role: readwrite
        cidr: 127.0.0.1/32,::1/128

transfers:
  global:
    download:
      slots: 3
    upload:
      slots: 5
      speed_limit: 2000

searches:
  response_limit: 100
  file_limit: 10000
"""
    SLSKD_APP_DIR.mkdir(parents=True, exist_ok=True)
    SLSKD_YML.write_text(yml, encoding='utf-8')

def run_setup(username, password, music_dir, share_dir=None, credentials_file=None, progress=print, listen_port=LISTEN_PORT):
    """Ejecuta todos los pasos. `progress` recibe mensajes de estado (str)."""
    music_dir = Path(music_dir)

    progress("Creating folders...")
    for d in (APP_DIR, TOOLS_DIR, music_dir, inbox_dir(), incomplete_dir()):
        d.mkdir(parents=True, exist_ok=True)
    if share_dir and not Path(share_dir).is_dir():
        raise RuntimeError(f"Shared folder does not exist: {share_dir}")

    if credentials_file and Path(credentials_file) != CREDENTIALS_FILE:
        progress("Copying credentials.json...")
        shutil.copyfile(credentials_file, CREDENTIALS_FILE)
    if not CREDENTIALS_FILE.exists() and not GOOGLE_TOKEN_FILE.exists():
        raise RuntimeError("Sign in with Google or select a credentials.json (service account).")

    download_slskd(progress)

    progress("Writing slskd configuration...")
    api_key = load_config().get('api_key') if CONFIG_FILE.exists() else None
    api_key = api_key or secrets.token_hex(24)
    inbox_dir().mkdir(parents=True, exist_ok=True)
    incomplete_dir().mkdir(parents=True, exist_ok=True)
    write_slskd_yml(username, password, api_key, music_dir, share_dir, listen_port)

    # Partimos de la config existente para no perder claves que escriben otros (drive_folder_id...).
    config = load_config() if CONFIG_FILE.exists() else {}
    config.update({
        'url': f'http://127.0.0.1:{WEB_PORT}/api/v0',
        'api_key': api_key,
        'music_dir': str(music_dir),
        'inbox': str(inbox_dir()),
        'exe': str(SLSKD_EXE),
        'app_dir': str(SLSKD_APP_DIR),
        'soulseek_username': username,
        'share_dir': share_dir or '',
        'yml_version': YML_VERSION,
        'listen_port': listen_port,
        # Token personal de Discogs, sin uso: Mulsa va con las claves de la app. Si algun dia
        # hace falta, anadir discogs_token='' a la firma de run_setup y descomentar.
        # 'discogs_token': discogs_token,
    })
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2)
    progress("Setup complete.")
    return config

def ensure_slskd_yml():
    """Regenera slskd.yml si la plantilla ha cambiado desde que se escribio."""
    config = load_config()
    if config.get('yml_version', 0) >= YML_VERSION or not SLSKD_YML.exists():
        return
    password = read_soulseek_password()
    if not password:
        return
    inbox_dir().mkdir(parents=True, exist_ok=True)
    incomplete_dir().mkdir(parents=True, exist_ok=True)
    write_slskd_yml(config['soulseek_username'], password, config['api_key'],
                    config.get('share_dir') or None, config.get('listen_port', LISTEN_PORT))
    config['inbox'] = str(inbox_dir())
    config['yml_version'] = YML_VERSION
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2)
    # Limpia las carpetas antiguas de music_dir si quedaron vacias
    music_dir = Path(config.get('music_dir', ''))
    for old_name in ('_slskd_inbox', '_slskd_incomplete'):
        old_dir = music_dir / old_name
        if old_dir.is_dir():
            try:
                old_dir.rmdir()
            except OSError:
                pass
    print("slskd configuration updated.")