import sys
import threading
from pathlib import Path

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow

import bootstrap

# drive.file: solo las hojas que el usuario elige o que Mulsa crea. No sensible, sin verificacion.
SCOPES = ['https://www.googleapis.com/auth/drive.file']
PICKER_API_KEY = 'AIzaSyAYtlucCy8k1q5kxnz2sHfhSbSgIu_Su-Q'
PROJECT_NUMBER = '822697319414'
CLIENT_FILE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent)) / 'assets' / 'google_client.json'
TOKEN_FILE = bootstrap.GOOGLE_TOKEN_FILE

_token_lock = threading.Lock()

# Token guardado, refrescado si ha caducado. None si no hay sesion.
# Con lock para que varias peticiones simultaneas al arrancar no refresquen ni pisen el fichero a la vez.
def load_credentials():
    with _token_lock:
        if not TOKEN_FILE.exists():
            return None
        try:
            creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                TOKEN_FILE.write_text(creds.to_json(), encoding='utf-8')
            return creds if creds.valid else None
        except Exception:
            return None

# Abre el navegador del sistema, levanta un servidor temporal en un puerto libre para
# recibir la respuesta de Google y guarda el token. Bloquea hasta que el usuario acepta.
def login():
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT_FILE, SCOPES)
    # prompt='consent': sin esto, a partir del segundo login Google no devuelve refresh_token
    # y la sesion muere a la hora.
    creds = flow.run_local_server(host='127.0.0.1', port=0, prompt='consent', authorization_prompt_message='')
    with _token_lock:
        TOKEN_FILE.write_text(creds.to_json(), encoding='utf-8')
    return creds

def logout():
    with _token_lock:
        TOKEN_FILE.unlink(missing_ok=True)