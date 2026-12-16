"""Облік лімітів безкоштовних ШІ.

Точний залишок беремо з відповідей сервісу, якщо він його повідомляє. Інакше рахуємо самі: відомий ліміт мінус
запити цього додатка за поточний день сервісу. Такі числа позначаємо як приблизні."""
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db

log = logging.getLogger("komirka")
_lock = threading.RLock()
_usage: dict[tuple, list] = {}   # (період, сервіс, модель) -> [запити, токени вхід, токени вихід, нейрони]
_quota: dict[tuple, dict] = {}   # (сервіс, модель або *, вид) -> {lim, left, reset, at, exact}
_loaded = False

NEURONS = 10_000
CF_PRICES = {"@cf/qwen/qwen3.8-27b": (0.45, 3.2), "@cf/openai/gpt-oss-120b": (0.35, 0.75)}  # $ за млн токенів
COHERE_MONTH = 1000
KINDS = {"day_req": "запитів на день", "month_req": "запитів на місяць", "min_req": "запитів на хвилину",
         "day_tok": "токенів на день", "month_tok": "токенів на місяць", "min_tok": "токенів на хвилину",
         "neurons": "нейронів на добу"}
LONG = ("day_req", "month_req", "neurons", "day_tok", "month_tok")


def pacific():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Los_Angeles")
    except Exception:  # у мінімальній системі може не бути бази часових поясів
        return timezone(timedelta(hours=-8))


def day_of(pid):
    return datetime.now(pacific() if pid == "gemini" else timezone.utc).strftime("%Y-%m-%d")


def day_reset(pid):
    """Мить, коли почнеться наступний день сервісу."""
    n = datetime.now(pacific() if pid == "gemini" else timezone.utc)
    return (n.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()


def month_reset():
    n = datetime.now(timezone.utc)
    return n.replace(year=n.year + n.month // 12, month=n.month % 12 + 1, day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()


def forget():
    """Після відновлення бази перечитуємо все з неї."""
    global _loaded
    with _lock:
        _usage.clear()
        _quota.clear()
        _loaded = False


def _load():
    global _loaded
    if _loaded:
        return
    with db.tx() as c:
        c.execute("DELETE FROM ai_usage WHERE day < date('now','-70 days')")
        for r in c.execute("SELECT * FROM ai_usage"):
            _usage[(r["day"], r["pid"], r["mid"])] = [r["req"], r["tin"], r["tout"], r["units"]]
        for r in c.execute("SELECT * FROM ai_quota"):
            _quota[(r["pid"], r["mid"], r["kind"])] = {"lim": r["lim"], "left": r["rest"], "reset": r["reset"], "at": r["at"],
                                                       "exact": bool(r["exact"])}
    _loaded = True


def reset(pid):
    """Інший ключ — інший акаунт: старі залишки не годяться."""
    with _lock:
        _load()
        for k in [k for k in _quota if k[0] == pid]:
            del _quota[k]
        for k in [k for k in _usage if k[1] == pid]:
            del _usage[k]
        with db.tx() as c:
            c.execute("DELETE FROM ai_quota WHERE pid=?", (pid,))
            c.execute("DELETE FROM ai_usage WHERE pid=?", (pid,))


def put(pid, mid, kind, lim, left, reset_at, exact=True):
    q = {"lim": lim, "left": left, "reset": int(reset_at or 0), "at": int(time.time()), "exact": exact}
    with _lock:
        _load()
        _quota[(pid, mid, kind)] = q
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO ai_quota(pid,mid,kind,lim,rest,reset,at,exact) VALUES(?,?,?,?,?,?,?,?)",
                      (pid, mid, kind, lim, left, q["reset"], q["at"], int(exact)))


def _duration(v):
    """«2m59.5s», «120ms», «37» або мітка часу → секунди від зараз."""
    v = (v or "").strip()
    if re.fullmatch(r"\d+(\.\d+)?", v):
        x = float(v)
        if x > 1e12:
            x /= 1000
        return max(0, x - time.time()) if x > 1e9 else x
    got = re.findall(r"(\d+(?:\.\d+)?)(ms|d|h|m|s)", v)
    return sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600, "d": 86400}[u] for n, u in got) if got else None


def _num(v):
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return None


def _headers(pid, mid, h):
    """x-ratelimit-{limit,remaining,reset}-… у різних сервісів звуться трохи по-різному."""
    found = {}
    for k, v in h.items():
        m = re.fullmatch(r"x-ratelimit-(limit|remaining|reset)-(.+)", k.lower())
        if not m or "ocr" in m[2] or "audio" in m[2] or "cost" in m[2]:
            continue
        what = "tok" if "token" in m[2] else "req" if "req" in m[2] else None
        when = next((w for w in ("day", "month", "min") if w in m[2]), None)
        if not when and m[2] in ("requests", "tokens"):
            when = {"groq": {"req": "day", "tok": "min"}, "sambanova": {"req": "min", "tok": "min"}}.get(pid, {}).get(what)
        if what and when:
            found.setdefault(f"{when}_{what}", {})[m[1]] = v
    for kind, x in found.items():
        lim, left = _num(x.get("limit")), _num(x.get("remaining"))
        if lim is None or left is None:
            continue
        d = _duration(x.get("reset"))
        default = {"day": day_reset(pid), "month": month_reset(), "min": time.time() + 60}[kind.split("_")[0]]
        put(pid, mid, kind, lim, min(left, lim), time.time() + d if d else default)


def note(pid, mid, r, usage=None, price=None):
    """Запам'ятовує, що сказав сервіс про ліміти, і рахує вдалий запит. Ніколи не заважає самій роботі."""
    try:
        with _lock:
            _load()
            if r.status_code == 200:
                tin, tout = usage or (0, 0)
                units = 0.0
                if pid == "cloudflare":
                    p = price or CF_PRICES.get(mid)
                    units = (tin * p[0] + tout * p[1]) / 1e6 / 0.011 * 1000 if p else 0.0
                k = (day_of(pid), pid, mid)
                u = _usage.setdefault(k, [0, 0, 0, 0.0])
                for i, x in enumerate((1, tin, tout, units)):
                    u[i] += x
                with db.tx() as c:
                    c.execute("INSERT OR REPLACE INTO ai_usage(day,pid,mid,req,tin,tout,units) VALUES(?,?,?,?,?,?,?)", (*k, *u))
                q = _quota.get((pid, "*", "day_req"))
                if q and q["left"]:  # спільний ліміт OpenRouter: до наступного звіряння віднімаємо самі
                    put(pid, "*", "day_req", q["lim"], q["left"] - 1, q["reset"], q["exact"])
            _headers(pid, mid, r.headers)
            if r.status_code == 429 and pid == "gemini":
                _gemini(mid, r.json())
    except Exception:
        log.exception("Облік лімітів %s", pid)


def _gemini(mid, body):
    """Gemini називає ліміт лише тоді, коли його перевищено."""
    for d in (body.get("error") or {}).get("details") or []:
        for v in d.get("violations") or []:
            qid, lim = str(v.get("quotaId")), _num(v.get("quotaValue"))
            if lim and "Requests" in qid and "PerDay" in qid:
                put("gemini", mid, "day_req", lim, 0, day_reset("gemini"))


def openrouter(data):
    f = (data.get("data") or {}).get("free_model_daily_requests") or {}
    lim, left = _num(f.get("limit")), _num(f.get("remaining"))
    if lim is not None and left is not None:
        put("openrouter", "*", "day_req", lim, left, day_reset("openrouter"))


def used(pid, mid=None, month=False):
    with _lock:
        _load()
        d = day_of(pid)
        rows = [v for k, v in _usage.items() if k[1] == pid and (mid is None or k[2] == mid)
                and (k[0][:7] == d[:7] if month else k[0] == d)]
    return [sum(x) for x in zip(*rows)] if rows else [0, 0, 0, 0.0]


def _guess(pid, mid):
    """Ліміти, які сервіс не повідомляє у відповідях: з документації та публічних оглядів, грудень 2026."""
    if pid == "gemini":
        if "lite" in mid:
            return "day_req", 500
        if re.search(r"gemini-3\.\d+-flash", mid):
            return "day_req", 20
    if pid == "groq":
        return "day_req", 100
    if pid == "sambanova":
        return "day_req", 20
    return None


def rows(pid, mid):
    """Ліміти моделі (або спільні, якщо mid == '*'): [{kind, name, lim, left, reset, exact}]."""
    now, out = time.time(), []
    with _lock:
        _load()
        for (p, m, kind), q in _quota.items():
            if p != pid or m != mid:
                continue
            fresh = q["reset"] > now
            if not fresh and kind.startswith("min"):
                continue
            left = q["left"] if fresh else q["lim"]
            exact = q["exact"] and fresh
            reset_at = q["reset"] if fresh else 0
            if not fresh and kind == "day_req":  # новий день: ліміт відомий, використане рахуємо самі
                left, reset_at = max(0, q["lim"] - used(pid, None if m == "*" else m)[0]), day_reset(pid)
            out.append({"kind": kind, "lim": q["lim"], "left": left, "reset": reset_at, "exact": exact})
    have = {x["kind"] for x in out}
    g = _guess(pid, mid) if mid != "*" else None
    if g and g[0] not in have:
        out.append({"kind": g[0], "lim": g[1], "left": max(0, g[1] - used(pid, mid)[0]), "reset": day_reset(pid), "exact": False})
    if mid == "*" and pid == "cohere" and "month_req" not in have:
        out.append({"kind": "month_req", "lim": COHERE_MONTH, "left": max(0, COHERE_MONTH - used(pid, None, True)[0]),
                    "reset": month_reset(), "exact": False})
    if mid == "*" and pid == "cloudflare":
        out.append({"kind": "neurons", "lim": NEURONS, "left": max(0, NEURONS - used(pid)[3]), "reset": day_reset(pid), "exact": False})
    for x in out:
        x["name"] = KINDS[x["kind"]]
        x["pct"] = round(100 * x["left"] / x["lim"]) if x["lim"] else 0
    return sorted(out, key=lambda x: list(KINDS).index(x["kind"]))


def main_row(pid, mid):
    """Головний тривалий ліміт моделі або всього сервісу."""
    return next((x for x in rows(pid, mid) + rows(pid, "*") if x["kind"] in LONG), None)


def blocked_until(pid, mid):
    """Якщо сервіс точно сказав, що на сьогодні нічого не лишилося, запит можна не посилати."""
    for x in rows(pid, mid) + rows(pid, "*"):
        if x["exact"] and x["kind"] in LONG and x["left"] < 1:
            return x["reset"]
    return 0


def scarce(pid, mid):
    """Лишилося мало: такі запити бережемо для фото й замовлень."""
    x = main_row(pid, mid)
    return bool(x and x["kind"] == "day_req" and x["left"] <= max(3, x["lim"] * 0.3))


def cards_left(pid, mids):
    """Орієнтовно, скільки карток ще можна заповнити сьогодні цим сервісом; None — невідомо."""
    shared = next((x for x in rows(pid, "*") if x["kind"] in LONG), None)
    if shared:
        if shared["kind"] == "neurons":
            req, _, _, units = used(pid)
            return int(shared["left"] / (units / req if req and units else 750))
        return int(shared["left"])
    xs = [x for x in (main_row(pid, m) for m in mids) if x and x["kind"] == "day_req"]
    return int(sum(x["left"] for x in xs)) if xs else None
