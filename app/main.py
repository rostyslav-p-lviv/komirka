import json
import logging
import mimetypes
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from . import auth, backup, bulk, config, db, drafts, history, labels, llm, locations, parts, quota, tidy, web, worker

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
mimetypes.add_type("font/woff2", ".woff2")


@asynccontextmanager
async def lifespan(app):
    db.init()
    for x in config.TMP.glob("*"):
        if x.is_file():
            x.unlink(missing_ok=True)
    worker.start()
    yield
    worker.stop.set()
    worker.wake.set()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
PUBLIC = ("/login", "/healthz", "/static/", "/favicon.ico")
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; object-src 'none'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


@app.middleware("http")
async def guard(request: Request, call_next):
    request.state.session = None
    p = request.url.path
    if request.method not in ("GET", "HEAD"):  # захист від чужих сайтів, що шлють форми
        o = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (
                o and o != "null" and urlsplit(o).netloc != request.headers.get("host")):
            return PlainTextResponse("Запит з іншого сайту відхилено.", 403)
    if p.startswith("/static/"):
        r = await call_next(request)
        r.headers["Cache-Control"] = "public, max-age=86400" if "v=" in request.url.query or "/fonts/" in p else "no-cache"
        return r
    request.state.session = await run_in_threadpool(auth.check, request.cookies.get(auth.COOKIE))
    if not request.state.session and not any(p == x or (x.endswith("/") and p.startswith(x)) for x in PUBLIC):
        if request.method == "GET" and not p.startswith("/api/"):
            nx = p + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse("/login" + (f"?next={web.q(nx)}" if nx != "/" else ""), 303)
        return PlainTextResponse("Потрібен вхід.", 401)
    r = await call_next(request)
    if request.state.session and getattr(request.state, "flash", None):
        await run_in_threadpool(web.store_flash, request.state.session, request.state.flash)
    if request.headers.get("x-form") and r.status_code == 303:  # форма через fetch: сторінку відкриє сам браузер
        r = JSONResponse({"url": r.headers["location"]})
    r.headers.setdefault("Cache-Control", "no-store")
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    r.headers["Content-Security-Policy"] = CSP
    return r


app.mount("/static", StaticFiles(directory=config.APP_DIR / "static"), name="static")
for m in (bulk, parts, locations, drafts, labels, backup, history, tidy):
    app.include_router(m.router)


@app.exception_handler(HTTPException)
async def http_error(request: Request, e: HTTPException):
    if request.url.path.startswith("/api/") or not getattr(request.state, "session", None):
        return PlainTextResponse(str(e.detail), e.status_code)
    text = "Такої сторінки або запису немає." if e.status_code == 404 else "Запит не вдалося виконати."
    return await run_in_threadpool(web.render, request, "error.html", e.status_code, text=text)


@app.get("/healthz")
def healthz():
    with db.tx() as c:
        c.execute("SELECT 1 FROM parts LIMIT 1").fetchone()
    return PlainTextResponse("ok")


@app.get("/login")
def login_page(request: Request, next: str = "/"):
    if request.state.session:
        return RedirectResponse(web.safe_next(next), 303)
    with db.tx() as c:
        ready = bool(db.settings(c).get("password"))
    return web.render(request, "login.html", next=web.safe_next(next), error="", ready=ready)


@app.post("/login")
def login(request: Request, f=Depends(web.form)):
    ip = request.client.host if request.client else "?"
    nx = web.safe_next(web.s(f, "next", 1000))
    fail = lambda msg, code: web.render(request, "login.html", code, next=nx, error=msg, ready=True)
    w = auth.blocked(ip)
    if w:
        return fail(f"Забагато спроб. Спробуй через {-(-w // 60)} хв.", 429)
    pw = f.get("password")
    with db.tx() as c:
        ok = isinstance(pw, str) and auth.verify(pw, db.settings(c).get("password", ""))
        if ok:
            token = auth.new_session(c)
    if not ok:
        auth.note_fail(ip)
        return fail("Неправильний пароль.", 401)
    auth.clear_fails(ip)
    r = RedirectResponse(nx, 303)
    r.set_cookie(auth.COOKIE, token, max_age=config.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                 secure=request.url.scheme == "https", path="/")
    return r


@app.post("/logout")
def logout(request: Request):
    auth.drop(request.cookies.get(auth.COOKIE))
    r = RedirectResponse("/login", 303)
    r.delete_cookie(auth.COOKIE, path="/")
    return r


@app.get("/settings")
def settings_page(request: Request):
    with db.tx() as c:
        st = db.settings(c)
    ais = []
    for pid, p in llm.PROVIDERS.items():
        lst = json.loads(st[f"{pid}_list"] or "{}")
        ais.append({"id": pid, "p": p, "key": bool(st[f"{pid}_key"]), "on": st[f"{pid}_on"] == "1", "pin": st[f"{pid}_pin"],
                    "ready": llm.configured(st, pid), "s": llm.pool.status(st, pid), "models": lst.get("models") or [],
                    "list_err": lst.get("err", ""), "at": datetime.fromtimestamp(lst["at"]).strftime("%d.%m %H:%M") if lst.get("at") else ""})
    return web.render(request, "settings.html", st=st, ais=ais, left=llm.left_today(st), here=f"{request.url.scheme}://{request.url.netloc}", nav="settings")


@app.post("/settings/ai")
def settings_ai(request: Request, f=Depends(web.form)):
    act, back = web.s(f, "act"), "/settings#ai"
    kv, changed = {}, set()
    with db.tx() as c:
        old = db.settings(c)
        for pid, p in llm.PROVIDERS.items():
            pin = web.s(f, f"{pid}_pin", 150).removeprefix("models/")
            if not all(ch.isalnum() or ch in "-._/:@+" for ch in pin) or ".." in pin:
                return web.go(request, back, f"{p.name}: неправильна назва моделі.", "err")
            kv[f"{pid}_pin"], kv[f"{pid}_on"] = pin, "1" if f.get(f"{pid}_on") else "0"
            key = web.s(f, f"{pid}_key", 400)
            if not key.isascii() or any(ch.isspace() for ch in key):
                return web.go(request, back, f"{p.name}: у ключі не має бути пробілів і кирилиці.", "err")
            if f.get(f"{pid}_drop"):
                kv[f"{pid}_key"] = ""
            elif key:
                kv[f"{pid}_key"] = key
        acc = web.s(f, "cloudflare_account", 64).lower()
        if acc and not re.fullmatch(r"[0-9a-f]{32}", acc):
            return web.go(request, back, "Cloudflare: ID акаунта — це 32 символи, цифри й літери від a до f.", "err")
        base = web.url(web.s(f, "custom_base", 300)).rstrip("/")
        if web.s(f, "custom_base") and not base:
            return web.go(request, back, "Свій сервіс: адреса має починатися з http:// або https://, наприклад http://192.168.1.20:11434/v1", "err")
        kv.update(cloudflare_account=acc, custom_base=base)
        for pid in llm.PROVIDERS:
            if any(kv[k] != old[k] for k in kv if k.startswith(pid + "_")):
                changed.add(pid)
                if any(k in kv and kv[k] != old[k] for k in (f"{pid}_key", f"{pid}_account", f"{pid}_base")):
                    kv[f"{pid}_list"] = ""
        db.set_settings(c, **kv)
        st = db.settings(c)
    for pid in changed:
        llm.pool.reset(pid)
        if kv.get(f"{pid}_key", old[f"{pid}_key"]) != old[f"{pid}_key"]:
            quota.reset(pid)
    ready = llm.configured(st)
    todo = ready if act in ("test", "models") else [p for p in ready if not st[f"{p}_list"]]
    res = llm.refresh(st, todo)
    with db.tx() as c:
        llm.store_lists(c, res)
        st = db.settings(c)
    if changed or act != "save":
        llm.check_quota(st)
    worker.wake.set()
    if act == "test":
        if not ready:
            return web.go(request, back, "Спершу додай хоча б один ключ.", "err")
        with ThreadPoolExecutor(len(ready)) as ex:
            out = dict(zip(ready, ex.map(lambda p: llm.probe(st, p), ready)))
        good = [llm.PROVIDERS[p].name for p in ready if not out[p]]
        bad = [e for e in out.values() if e]
        msg = (f"Працюють: {', '.join(good)}. " if good else "") + (("Не працюють: " if good else "") + " ".join(bad) if bad else "")
        return web.go(request, back, msg.strip(), "ok" if good else "err")
    errs = " ".join(e for _, e in res.values() if e)
    return web.go(request, back, "Збережено." + (f" {errs}" if errs else " Списки моделей оновлено." if res else ""), "err" if errs else "ok")


@app.post("/settings/labels")
def settings_labels(request: Request, f=Depends(web.form)):
    b = web.s(f, "base_url", 200).rstrip("/")
    if b and not web.url(b):
        return web.go(request, "/settings", "Адреса має починатися з http:// або https://", "err")
    w, h = web.num(f.get("label_w")), web.num(f.get("label_h"))
    if not (w and h and 25 <= w <= 110 and 15 <= h <= 110):
        return web.go(request, "/settings", "Розмір етикетки: ширина 25–110 мм, висота 15–110 мм.", "err")
    with db.tx() as c:
        db.set_settings(c, base_url=b, label_w=f"{w:g}", label_h=f"{h:g}")
    return web.go(request, "/settings", "Налаштування етикеток збережено.")


@app.post("/settings/password")
def settings_password(request: Request, f=Depends(web.form)):
    old, new = str(f.get("old") or ""), str(f.get("new") or "")
    ip = request.client.host if request.client else "?"
    if auth.blocked(ip):
        return web.go(request, "/settings", "Забагато спроб. Зачекай 15 хвилин.", "err")
    with db.tx() as c:
        if not auth.verify(old, db.settings(c).get("password", "")):
            auth.note_fail(ip)
            return web.go(request, "/settings", "Поточний пароль неправильний.", "err")
        if new != str(f.get("new2") or ""):
            return web.go(request, "/settings", "Нові паролі не збігаються.", "err")
        try:
            auth.set_password(c, new)
        except ValueError as e:
            return web.go(request, "/settings", str(e), "err")
    return RedirectResponse("/login", 303)
