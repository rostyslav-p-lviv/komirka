"""Спільне для сторінок: шаблони, повідомлення, форми."""
import json
from datetime import datetime
from urllib.parse import quote, urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import config, db, files

templates = Jinja2Templates(directory=config.APP_DIR / "templates")

LEVELS = {"many": "багато", "few": "мало", "none": "немає"}
CONDITIONS = {"": "не вказано", "new": "нове", "used": "б/в", "broken": "несправне"}
PROTOCOLS = ["Wi-Fi", "Zigbee", "BLE", "Wi-Fi + BLE", "Thread / Matter", "Z-Wave", "RF 433 МГц"]
FIRMWARES = ["Заводська", "Tasmota", "ESPHome", "Zigbee2MQTT", "OpenBeken", "Своя"]
KINDS = {"room": "Кімната", "shelf": "Полиця", "drawer": "Ящичок", "organizer": "Органайзер", "cell": "Комірка"}
COLORS = {"red": "червоний", "orange": "помаранчевий", "yellow": "жовтий", "lime": "салатовий", "green": "зелений",
          "teal": "бірюзовий", "sky": "блакитний", "blue": "синій", "violet": "фіолетовий", "pink": "рожевий",
          "brown": "коричневий", "grey": "сірий"}
CURRENCIES = ["UAH", "USD", "EUR", "PLN"]


def money(v):
    if v is None:
        return ""
    s = f"{v:.2f}" if abs(v) >= 0.1 or v == 0 else f"{v:.4f}".rstrip("0")
    return s.replace(".", ",")


def dmy(s):
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return ""


def short(n):
    """1234 → 1 234, 45678 → 46 тис."""
    n = round(n)
    return f"{n / 1e6:.1f} млн".replace(".", ",") if n >= 1e6 else f"{round(n / 1000)} тис." if n >= 10000 else f"{n:,}".replace(",", "\u00a0")


def when(ts):
    """Коли поновиться ліміт: година, якщо сьогодні або завтра, інакше дата."""
    if not ts:
        return ""
    t, now = datetime.fromtimestamp(ts), datetime.now()
    days = (t.date() - now.date()).days
    return t.strftime("о %H:%M") if days == 0 else t.strftime("завтра о %H:%M") if days == 1 else t.strftime("%d.%m")


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


templates.env.filters.update(money=money, dmy=dmy, dt=lambda s: f"{dmy(s)} {s[11:16]}".strip(), thumb=files.thumb, short=short, when=when)
templates.env.globals.update(LEVELS=LEVELS, CONDITIONS=CONDITIONS, PROTOCOLS=PROTOCOLS, FIRMWARES=FIRMWARES,
                             KINDS=KINDS, COLORS=COLORS, CURRENCIES=CURRENCIES, VERSION=config.VERSION, plural=plural,
                             host=lambda u: urlsplit(u).netloc.removeprefix("www."))
templates.env.policies["json.dumps_kwargs"] = {"ensure_ascii": False}


def render(request: Request, name, status=200, **ctx):
    h = getattr(request.state, "session", None)
    ctx.setdefault("flash", None)
    if h:
        with db.tx() as c:
            r = c.execute("SELECT flash FROM sessions WHERE token_hash=?", (h,)).fetchone()
            if r and r["flash"]:
                ctx["flash"] = ctx["flash"] or json.loads(r["flash"])
                c.execute("UPDATE sessions SET flash='' WHERE token_hash=?", (h,))
            ctx["draft_count"] = c.execute("SELECT count(*) FROM drafts WHERE kind<>'tidy'").fetchone()[0]
            ctx["ai_busy"] = c.execute("SELECT count(*) FROM drafts WHERE status IN ('queued','working')").fetchone()[0]
            ctx["backup_error"] = db.settings(c)["backup_last_error"]
    return templates.TemplateResponse(request, name, ctx, status_code=status)


def go(request: Request, url, msg=None, kind="ok"):
    """Перенаправлення з повідомленням. Записує його middleware, коли транзакція сторінки вже закрита."""
    if msg:
        request.state.flash = json.dumps({"text": msg, "kind": kind}, ensure_ascii=False)
    return RedirectResponse(url, 303)


def store_flash(h, flash):
    with db.tx() as c:
        c.execute("UPDATE sessions SET flash=? WHERE token_hash=?", (flash, h))


async def form(request: Request):
    async with request.form(max_fields=5000, max_files=60) as f:
        yield f


def s(f, key, limit=300):
    v = f.get(key)
    return v.strip()[:limit] if isinstance(v, str) else ""


def i(v, default=None, lo=0, hi=10 ** 7):
    try:
        return max(lo, min(hi, int(str(v).strip())))
    except (ValueError, TypeError):
        return default


def num(v):
    try:
        x = float(str(v).replace(" ", "").replace(" ", "").replace(",", "."))
        return x if 0 <= x < 1e9 else None
    except (ValueError, TypeError):
        return None


def date(v):
    try:
        return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def url(v):
    v = (v or "").strip()[:1000]
    return v if v.lower().startswith(("http://", "https://")) else ""


def safe_next(v):
    v = v or "/"
    return v if v.startswith("/") and not v.startswith(("//", "/\\")) and "\n" not in v else "/"


def uploads(f, key):
    return [u for u in f.getlist(key) if getattr(u, "filename", "")]


def need(row):
    if row is None:
        raise HTTPException(404)
    return row


def q(v):
    return quote(v, safe="")
