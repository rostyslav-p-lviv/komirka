import json
import logging
import mimetypes
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from . import ai, auth, backup, config, db, drafts, labels, locations, parts, web, worker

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
for m in (parts, locations, drafts, labels, backup):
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
    return web.render(request, "settings.html", st=st, g_models=json.loads(st["gemini_models"]),
                      o_models=json.loads(st["openrouter_models"]), here=f"{request.url.scheme}://{request.url.netloc}",
                      nav="settings")


@app.post("/settings/ai")
def settings_ai(request: Request, f=Depends(web.form)):
    act = web.s(f, "act")
    with db.tx() as c:
        kv = {k: web.s(f, k, 120) for k in ("gemini_model", "gemini_model2", "openrouter_model")}
        kv["gemini_model"] = kv["gemini_model"].removeprefix("models/") or db.DEFAULTS["gemini_model"]
        kv["gemini_model2"] = kv["gemini_model2"].removeprefix("models/")
        for k in ("gemini_key", "openrouter_key"):
            if f.get(k + "_drop"):
                kv[k] = ""
            elif web.s(f, k):
                kv[k] = web.s(f, k, 300)
        bad = [v for k, v in kv.items() if "model" in k and v and not all(ch.isalnum() or ch in "-._/:" for ch in v)]
        if bad:
            return web.go(request, "/settings", f"Неправильна назва моделі: {bad[0]}", "err")
        if any(not v.isascii() or any(ch.isspace() for ch in v) for k, v in kv.items() if k.endswith("_key")):
            return web.go(request, "/settings", "Ключ має містити лише латинські літери, цифри та знаки без пробілів.", "err")
        db.set_settings(c, **kv)
        st = db.settings(c)
    if act == "models":
        g, o, errs = ai.list_models(st)
        with db.tx() as c:
            if g:
                db.set_settings(c, gemini_models=json.dumps(g))
            if o:
                db.set_settings(c, openrouter_models=json.dumps(o))
        if errs or not (g or o):
            return web.go(request, "/settings", " ".join(errs) or "Спершу додай ключ.", "err")
        return web.go(request, "/settings", f"Список моделей оновлено: Gemini {len(g)}, безкоштовних OpenRouter {len(o)}.")
    if act == "test":
        try:
            _, who = ai.ask(st, 'Поверни лише JSON {"ok": true}')
        except ai.AIError as e:
            return web.go(request, "/settings", str(e), "err")
        return web.go(request, "/settings", f"ШІ працює. Відповіла модель: {who}.")
    worker.pause_until = 0
    worker.wake.set()
    return web.go(request, "/settings", "Налаштування ШІ збережено.")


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
