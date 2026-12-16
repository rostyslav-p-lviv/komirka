import base64
import hashlib
import hmac
import secrets
import threading
import time

from . import config, db

COOKIE = "komirka"
_fails: dict[str, list[float]] = {}
_lock = threading.Lock()
MAX_FAILS, WINDOW = 5, 15 * 60
_N, _R, _P = 2 ** 15, 8, 1


def _kdf(pw, salt, n=_N, r=_R, p=_P):
    return hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)


def hash_password(pw):
    salt = secrets.token_bytes(16)
    b = lambda x: base64.b64encode(x).decode()
    return f"{_N}${_R}${_P}${b(salt)}${b(_kdf(pw, salt))}"


def verify(pw, stored):
    try:
        n, r, p, salt, h = stored.split("$")
        return hmac.compare_digest(_kdf(pw, base64.b64decode(salt), int(n), int(r), int(p)), base64.b64decode(h))
    except (ValueError, AttributeError):
        return False


def set_password(c, pw):
    if len(pw) < 8:
        raise ValueError("Пароль має бути не коротший за 8 символів.")
    db.set_settings(c, password=hash_password(pw))
    c.execute("DELETE FROM sessions")


def blocked(ip):
    """Скільки секунд ще чекати, 0 якщо можна пробувати."""
    now = time.time()
    with _lock:
        f = [t for t in _fails.get(ip, []) if now - t < WINDOW]
        _fails[ip] = f
        return int(WINDOW - (now - f[0])) + 1 if len(f) >= MAX_FAILS else 0


def note_fail(ip):
    with _lock:
        if len(_fails) > 5000:
            _fails.clear()
        _fails.setdefault(ip, []).append(time.time())


def clear_fails(ip):
    with _lock:
        _fails.pop(ip, None)


def _h(t):
    return hashlib.sha256(t.encode()).hexdigest()


def new_session(c):
    t = secrets.token_urlsafe(32)
    c.execute("DELETE FROM sessions WHERE expires<?", (int(time.time()),))
    c.execute("INSERT INTO sessions(token_hash,expires) VALUES(?,?)",
              (_h(t), int(time.time()) + config.SESSION_DAYS * 86400))
    return t


def check(token):
    if not token:
        return None
    with db.tx() as c:
        h = _h(token)
        ok = c.execute("SELECT 1 FROM sessions WHERE token_hash=? AND expires>?", (h, int(time.time()))).fetchone()
        return h if ok else None


def drop(token):
    with db.tx() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_h(token or ""),))
