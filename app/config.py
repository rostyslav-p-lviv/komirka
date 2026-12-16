import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA = Path(os.environ.get("KOMIRKA_DATA", APP_DIR.parent / "data")).resolve()
DB_PATH = DATA / "komirka.db"
FILES = DATA / "files"
TMP = DATA / "tmp"
LOCAL_BACKUPS = DATA / "backups"
VERSION = "1.2.0"
MAX_UPLOAD = 25 * 1024 * 1024
SESSION_DAYS = 90


def ensure_dirs():
    for d in (DATA, FILES, TMP, LOCAL_BACKUPS):
        d.mkdir(parents=True, exist_ok=True)
    try:
        DATA.chmod(0o700)
    except OSError:
        pass
