import json

from fastapi import APIRouter, Depends, HTTPException, Request

from . import db, files, history, llm, parts, search, shop, web, worker

router = APIRouter()
MAX_SHOTS, MAX_TILES = 10, 30


def has_key(c):
    return bool(llm.configured(db.settings(c)))


def sites(c):
    return json.loads(db.settings(c)["sites"])


def remember(c, site):
    if site:
        h = shop.host(site)
        db.set_settings(c, sites=json.dumps([h] + [x for x in sites(c) if x != h][:14], ensure_ascii=False))


@router.get("/add")
def add_page(request: Request, loc: int | None = None, way: str = "name"):
    with db.tx() as c:
        from . import locations
        return_ctx = {"locs": locations.tree(c), "has_ai": has_key(c), "sites": sites(c),
                      "left": llm.left_today(db.settings(c))}
    return web.render(request, "add.html", loc=loc, way=way if way in ("name", "photo", "list") else "name",
                      nav="add", **return_ctx)


@router.post("/add")
def add(request: Request, f=Depends(web.form)):
    kind = web.s(f, "kind")
    loc = web.i(f.get("location_id"))
    back = f"/add?way={kind if kind in ('name', 'photo', 'list') else 'name'}" + (f"&loc={loc}" if loc else "")
    made, saved = [], []
    try:
        site = shop.clean_site(web.s(f, "site", 1000))
        with db.tx() as c:
            if loc and not c.execute("SELECT 1 FROM locations WHERE id=?", (loc,)).fetchone():
                loc = None
            remember(c, site)
            pack = lambda at, **kw: json.dumps({**({"site": at} if at else {}), **kw}, ensure_ascii=False)
            ins = lambda k, text, photo="", at="", **kw: made.append(c.execute(
                "INSERT INTO drafts(kind,input,photo,location_id,data) VALUES(?,?,?,?,?)",
                (k, text, photo, loc, pack(at, **kw))).lastrowid)
            if kind == "name":
                lines = [x.strip() for x in web.s(f, "names", 20000).splitlines() if x.strip()][:50]
                many = shop.only_host(site) if len(lines) > 1 else site
                for line in lines:
                    if line.lower().startswith(("http://", "https://")):  # посилання на товар замість назви
                        ins("name", "", at=shop.clean_site(line))
                    else:
                        ins("name", line[:300], at=many)
                if not lines and site and shop.is_page(site):
                    ins("name", "", at=site)
            elif kind == "photo":
                hint = web.s(f, "hint", 300)
                ups = (web.uploads(f, "photos") + web.uploads(f, "camera"))[:30]
                many = shop.only_host(site) if len(ups) > 1 else site
                for up in ups:
                    st = files.save_image(files.read_upload(up))
                    saved.append(st)
                    ins("photo", hint, st, at=many)
            elif kind == "list":
                t = web.s(f, "text", 40000)
                ups = web.uploads(f, "shots")
                if len(ups) > MAX_SHOTS:
                    raise files.BadFile(f"За раз можна додати до {MAX_SHOTS} скріншотів.")
                tiles = 0
                for up in ups:
                    st, n = files.save_shot(files.read_upload(up))
                    saved.append(st)
                    tiles += n
                if tiles > MAX_TILES:
                    raise files.BadFile("Скріншоти разом задовгі. Розділи замовлення на кілька разів.")
                if t or saved:
                    ins("list", t, at=site, shots=saved)
    except (files.BadFile, shop.ShopError) as e:
        for x in saved:
            files.remove(x)
        return web.go(request, back, str(e), "err")
    if not made:
        return web.go(request, back, "Немає що обробляти: введи назву, додай фото, скріншот або текст.", "err")
    worker.wake.set()
    return web.go(request, f"/drafts/{made[0]}" if len(made) == 1 and kind != "list" else "/drafts")


@router.post("/parts/{pid}/refill")
def refill(request: Request, pid: int, f=Depends(web.form)):
    try:
        site = shop.clean_site(web.s(f, "site", 1000))
    except shop.ShopError as e:
        return web.go(request, f"/parts/{pid}", str(e), "err")
    with db.tx() as c:
        remember(c, site)
        p = web.need(c.execute("SELECT name,marking FROM parts WHERE id=? AND deleted=''", (pid,)).fetchone())
        c.execute("DELETE FROM drafts WHERE part_id=?", (pid,))
        did = c.execute("INSERT INTO drafts(kind,input,part_id,data) VALUES('refill',?,?,?)",
                        (f"{p['marking']} {p['name']}".strip(), pid, json.dumps({"site": site} if site else {}))).lastrowid
    worker.wake.set()
    return web.go(request, f"/drafts/{did}")


def view(r):
    d = dict(r)
    d["data"] = json.loads(d["data"])
    d["title"] = (d["data"].get("card") or {}).get("name") or d["input"][:120] or (
        "Фото" if d["photo"] else shop.host(d["data"].get("site", "")) or "Чернетка")
    if d["kind"] == "list":
        d["title"] = "Замовлення зі скріншота" if d["data"].get("shots") else "Список замовлення"
    return d


@router.get("/drafts")
def index(request: Request):
    with db.tx() as c:
        rows = [view(r) for r in c.execute("SELECT * FROM drafts WHERE kind<>'tidy' ORDER BY id")]
        ai_on, ctx, table, known = has_key(c), {}, [], None
        ready = [d for d in rows if d["status"] == "ready" and not d["part_id"]]
        if ready:
            ctx, known = parts.form_ctx(c), known_parts(c)
        for d in ready:
            p, buy, src = prefill(d, ctx["cats"])
            card = d["data"].get("card") or {}
            table.append({"d": d, "p": p, "buy": buy, "src": src, "same": similar(known, {**card, "name": p["name"]})[:1],
                          "warn": card.get("warnings") or []})
    rest = [d for d in rows if d not in ready]
    return web.render(request, "drafts.html", rows=rest, table=table, has_ai=ai_on, nav="drafts",
                      busy=sum(r["status"] in ("queued", "working") for r in rows), **ctx)


class Filled:
    """Чернетка у вигляді заповненої форми, щоб зберігати її тим самим кодом."""
    def __init__(self, **kw):
        self.d = kw

    def get(self, k, default=None):
        v = self.d.get(k, default)
        return v[0] if isinstance(v, list) and v else default if isinstance(v, list) else v

    def getlist(self, k):
        v = self.d.get(k, [])
        return v if isinstance(v, list) else [v]


def prefill(d, cats):
    """Деталь і покупка з чернетки, з урахуванням правок, зроблених у таблиці."""
    card, buy, e = d["data"].get("card") or {}, d["data"].get("buy") or {}, d["data"].get("edit") or {}
    src = (d["data"].get("source") or {}).get("url", "")
    cat = next((k for k in cats if k["name"].lower() == card.get("category", "").lower()), None)
    if "category_id" in e:
        cat = next((k for k in cats if k["id"] == e["category_id"]), None)
    qty = e["qty"] if e.get("qty") is not None else buy.get("qty") or 1
    p = {**parts.EMPTY, **{k: v for k, v in card.items() if k in parts.EMPTY}, "category_id": cat and cat["id"],
         "qty_mode": cat["qty_mode"] if cat else "exact", "links": src,
         "stock": [{"location_id": d["location_id"], "qty": qty, "level": e.get("level") or "many"}]}
    p["name"] = e.get("name") or p["name"] or d["input"][:200]
    return p, buy, src


@router.post("/drafts/{did}/quick")
async def quick(request: Request, did: int):
    """Правка в таблиці зберігається одразу, щоб оновлення сторінки її не стерло."""
    try:
        b = await request.json()
        key, v = b["field"], b["value"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400)
    with db.tx() as c:
        r = web.need(c.execute("SELECT * FROM drafts WHERE id=? AND kind<>'tidy'", (did,)).fetchone())
        if key == "location_id":
            v = web.i(v)
            if v and not c.execute("SELECT 1 FROM locations WHERE id=?", (v,)).fetchone():
                raise HTTPException(400)
            c.execute("UPDATE drafts SET location_id=? WHERE id=?", (v, did))
            return {"ok": True}
        v = {"name": lambda: str(v).strip()[:200], "category_id": lambda: web.i(v), "qty": lambda: web.i(v, 0),
             "level": lambda: v if v in web.LEVELS else "many"}.get(key, lambda: web.need(None))()
        data = json.loads(r["data"])
        data.setdefault("edit", {})[key] = v
        c.execute("UPDATE drafts SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), did))
    return {"ok": True}


@router.post("/drafts/save")
def save_many(request: Request, f=Depends(web.form)):
    picked = [x for x in (web.i(v) for v in f.getlist("pick")) if x]
    if not picked:
        return web.go(request, "/drafts", "Познач чернетки, які хочеш зберегти.", "err")
    if web.s(f, "act") == "delete":
        with db.tx() as c:
            rows = [c.execute("SELECT id,photo,data FROM drafts WHERE id=? AND kind<>'tidy'", (i,)).fetchone() for i in picked]
            c.executemany("DELETE FROM drafts WHERE id=? AND kind<>'tidy'", [(i,) for i in picked])
        for r in rows:
            for x in files.of_draft(r) if r else ():
                files.remove(x)
        return web.go(request, "/drafts", f"Видалено чернеток: {len(picked)}.")
    done, bad = 0, []
    for did in picked:
        def run(c, junk, created):
            r = c.execute("SELECT * FROM drafts WHERE id=? AND status='ready' AND part_id IS NULL AND kind<>'tidy'", (did,)).fetchone()
            if not r:
                return None
            d, cats = view(r), parts.categories(c)
            for key, field in (("name", "name"), ("category_id", "cat"), ("qty", "qty"), ("level", "lvl")):
                if f"{field}-{did}" in f:  # те, що видно в таблиці, важливіше за збережене раніше
                    v = web.s(f, f"{field}-{did}", 200)
                    d["data"].setdefault("edit", {})[key] = web.i(v) if key == "category_id" else web.i(v, 0) if key == "qty" else v
            if f"loc-{did}" in f:
                d["location_id"] = web.i(f.get(f"loc-{did}"))
            p, buy, _ = prefill(d, cats)
            s = p["stock"][0]
            b = {f"buy_{k}": "" if v is None else str(v) for k, v in buy.items()}
            form = Filled(**{k: p[k] for k in ("name", "marking", "package", "description", "protocol", "links", "qty_mode")},
                          category_id=p["category_id"], tags=", ".join(p["tags"]), draft_id=did, keep_photo="1",
                          param_name=[x["name"] for x in p["params"]], param_value=[x["value"] for x in p["params"]],
                          pin=[x["pin"] for x in p["pins"]], pin_func=[x["func"] for x in p["pins"]], pin_note=[x["note"] for x in p["pins"]],
                          stock_loc=[s["location_id"] or ""], stock_qty=[s["qty"]], stock_level=[s["level"]], **b)
            return parts.create_part(c, form, junk, created)
        try:
            done += bool(parts.save_safe(run))
        except files.BadFile as e:
            bad.append(str(e))
    msg = f"Збережено: {done} {web.plural(done, 'деталь', 'деталі', 'деталей')}." + (f" Не збережено: {len(bad)}. {bad[0]}" if bad else "")
    return web.go(request, "/drafts", msg, "err" if bad else "ok")


@router.get("/api/drafts")
def state():
    now = worker.progress()
    with db.tx() as c:
        rows = c.execute("SELECT id,status,kind FROM drafts ORDER BY id").fetchall()
        queue = [r[0] for r in c.execute("SELECT id FROM drafts WHERE status='queued' ORDER BY kind='tidy', kind='item', id")]
    own = [r for r in rows if r[2] != "tidy"]
    busy = sum(r[1] in ("queued", "working") for r in rows)
    return {"state": " ".join(f"{r[0]}:{r[1]}" for r in rows), "wait": 0 if now["jobs"] or not queue else worker.pause_left(),
            "jobs": now["jobs"], "done": now["done"], "queue": queue,
            "busy": busy, "total": now["done"] + busy, "drafts": len(own), "ready": sum(r[1] == "ready" for r in own),
            "failed": sum(r[1] == "error" for r in own)}


def known_parts(c):
    """Наявні деталі, підготовлені до порівняння: для таблиці чернеток рахуємо їх один раз."""
    out = []
    for r in c.execute("SELECT id,name,marking FROM parts WHERE deleted=''"):
        mk = search.norm(r["marking"])
        out.append({"id": r["id"], "name": r["name"], "mk": mk, "nm": search.norm(r["name"]), "in": search.matcher(mk) if len(mk) >= 4 else None})
    return out


def similar(known, card):
    """Схожі деталі, щоб не створювати дублікат при повторній покупці."""
    mk, nm = search.norm(card.get("marking")), search.norm(card.get("name"))
    has = search.matcher(mk) if len(mk) >= 3 else None
    return [{"id": r["id"], "name": r["name"]} for r in known
            if has and (mk == r["mk"] or has(r["nm"])) or r["in"] and r["in"](nm) or nm and nm == r["nm"]][:5]


@router.get("/drafts/{did}")
def show(request: Request, did: int):
    with db.tx() as c:
        r = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
        if not r or r["kind"] == "tidy":
            return web.go(request, "/tidy" if r else "/drafts")
        d = view(r)
        if d["status"] in ("queued", "working") or d["kind"] == "list":
            return web.render(request, "draft_wait.html", d=d, wait=worker.pause_left(), nav="drafts")
        card, buy = d["data"].get("card") or {}, d["data"].get("buy") or {}
        ctx = {**parts.form_ctx(c), "sites": sites(c)}
        src = (d["data"].get("source") or {}).get("url", "")
        cat = next((k for k in ctx["cats"] if k["name"].lower() == card.get("category", "").lower()), None)
        if d["part_id"]:
            p = parts.load(c, d["part_id"])
            for k in ("marking", "package", "description", "protocol"):
                p[k] = p[k] or card.get(k, "")
            p["category_id"] = p["category_id"] or (cat and cat["id"])
            have = {x["name"].lower() for x in p["params"]}
            p["params"] += [x for x in card.get("params", []) if x["name"].lower() not in have]
            p["pins"] = p["pins"] or card.get("pins", [])
            if src and src not in p["links"].split():
                p["links"] = f"{p['links']}\n{src}".strip()
            p["tags"] = list(dict.fromkeys(p["tags"] + card.get("tags", [])))
            action, title, sim = f"/parts/{d['part_id']}/edit", "Перевір доповнення", []
        else:
            p, buy, src = prefill(d, ctx["cats"])
            action, title, sim = "/parts/new", "Перевір чернетку", similar(known_parts(c), {**card, "name": p["name"]})
    return web.render(request, "part_form.html", p=p, draft=d, buy=buy, action=action, title=title, similar=sim,
                      nav="drafts", **ctx)


@router.post("/drafts/{did}/merge/{pid}")
def merge(request: Request, did: int, pid: int):
    """Повторна покупка: додати кількість і ціну до наявної картки."""
    with db.tx() as c:
        r = web.need(c.execute("SELECT * FROM drafts WHERE id=? AND part_id IS NULL", (did,)).fetchone())
        web.need(c.execute("SELECT 1 FROM parts WHERE id=? AND deleted=''", (pid,)).fetchone())
        before = history.snapshot(c, pid)
        b = json.loads(r["data"]).get("buy")
        if b:
            parts.add_purchase(c, pid, parts.read_purchase({k: "" if v is None else str(v) for k, v in b.items()}))
        s = c.execute("SELECT id FROM stock WHERE part_id=? ORDER BY location_id IS ?  DESC, id LIMIT 1",
                      (pid, r["location_id"])).fetchone()
        if s:
            c.execute("UPDATE stock SET qty=qty+?, level='many' WHERE id=?", ((b or {}).get("qty") or 1, s["id"]))
            history.record(c, pid, before, "Повторна покупка" if b else "Додано ще", (b or {}).get("seller") or "")
        c.execute("DELETE FROM drafts WHERE id=?", (did,))
        search.reindex(c, pid)
    files.remove(r["photo"])
    with db.tx() as c:
        more = c.execute("SELECT 1 FROM drafts WHERE status='ready' AND part_id IS NULL AND kind<>'tidy'").fetchone()
    return web.go(request, "/drafts" if more else f"/parts/{pid}", "Кількість і покупку додано до наявної картки. Перевір залишок.")


@router.post("/drafts/{did}/retry")
def retry(request: Request, did: int, f=Depends(web.form)):
    try:
        site = shop.clean_site(web.s(f, "site", 1000))
    except shop.ShopError as e:
        return web.go(request, f"/drafts/{did}", str(e), "err")
    with db.tx() as c:
        r = web.need(c.execute("SELECT data FROM drafts WHERE id=?", (did,)).fetchone())
        data = json.loads(r["data"])
        data.pop("edit", None)  # нова відповідь ШІ замінює і правки
        if "site" in f:
            b, old = data.get("buy"), data.pop("site", "")
            if b and old and b.get("seller") == shop.host(old):
                b["seller"] = ""
            if site:
                data["site"] = site
                remember(c, site)
            else:
                data.pop("site_note", None)
        c.execute("UPDATE drafts SET status='queued',attempts=0,error='',data=? WHERE id=? AND status IN ('error','ready')",
                  (json.dumps(data, ensure_ascii=False), did))
    worker.wake.set()
    return web.go(request, f"/drafts/{did}")


@router.post("/drafts/{did}/delete")
def delete(request: Request, did: int):
    with db.tx() as c:
        r = c.execute("SELECT photo,data FROM drafts WHERE id=?", (did,)).fetchone()
        c.execute("DELETE FROM drafts WHERE id=?", (did,))
    for x in files.of_draft(r) if r else ():
        files.remove(x)
    return web.go(request, "/drafts", "Чернетку видалено.")
