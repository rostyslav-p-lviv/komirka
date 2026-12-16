import json

from fastapi import APIRouter, Depends, Request

from . import db, files, llm, parts, search, shop, web, worker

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
        p = web.need(c.execute("SELECT name,marking FROM parts WHERE id=?", (pid,)).fetchone())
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
        rows = [view(r) for r in c.execute("SELECT * FROM drafts ORDER BY id")]
        ai_on = has_key(c)
    return web.render(request, "drafts.html", rows=rows, wait=worker.pause_left(), has_ai=ai_on, nav="drafts",
                      busy=sum(r["status"] in ("queued", "working") for r in rows))


@router.get("/api/drafts")
def state():
    now = worker.progress()
    with db.tx() as c:
        rows = c.execute("SELECT id,status FROM drafts ORDER BY id").fetchall()
        queue = [r[0] for r in c.execute("SELECT id FROM drafts WHERE status='queued' ORDER BY kind='item', id")]
    busy = sum(r[1] in ("queued", "working") for r in rows)
    return {"state": " ".join(f"{r[0]}:{r[1]}" for r in rows), "wait": 0 if now["jobs"] or not queue else worker.pause_left(),
            "jobs": now["jobs"], "done": now["done"], "queue": queue,
            "busy": busy, "total": now["done"] + busy, "drafts": len(rows), "ready": sum(r[1] == "ready" for r in rows),
            "failed": sum(r[1] == "error" for r in rows)}


def similar(c, card):
    """Схожі деталі, щоб не створювати дублікат при повторній покупці."""
    mk = search.norm(card.get("marking"))
    nm = search.norm(card.get("name"))
    out = []
    for r in c.execute("SELECT id,name,marking,search_text FROM parts"):
        rm, rn = search.norm(r["marking"]), search.norm(r["name"])
        if (mk and len(mk) >= 3 and (mk == rm or search.matcher(mk)(rn))) or (rm and len(rm) >= 4 and search.matcher(rm)(nm)) or (nm and nm == rn):
            out.append(dict(r))
    return out[:5]


@router.get("/drafts/{did}")
def show(request: Request, did: int):
    with db.tx() as c:
        r = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
        if not r:
            return web.go(request, "/drafts")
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
            mode = cat["qty_mode"] if cat else "exact"
            p = {**parts.EMPTY, **{k: v for k, v in card.items() if k in parts.EMPTY}, "category_id": cat and cat["id"],
                 "qty_mode": mode, "stock": [{"location_id": d["location_id"], "qty": buy.get("qty") or 1, "level": "many"}]}
            p["name"] = p["name"] or d["input"][:200]
            p["links"] = src
            action, title, sim = "/parts/new", "Перевір чернетку", similar(c, {**card, "name": p["name"]})
    return web.render(request, "part_form.html", p=p, draft=d, buy=buy, action=action, title=title, similar=sim,
                      nav="drafts", **ctx)


@router.post("/drafts/{did}/merge/{pid}")
def merge(request: Request, did: int, pid: int):
    """Повторна покупка: додати кількість і ціну до наявної картки."""
    with db.tx() as c:
        r = web.need(c.execute("SELECT * FROM drafts WHERE id=? AND part_id IS NULL", (did,)).fetchone())
        web.need(c.execute("SELECT 1 FROM parts WHERE id=?", (pid,)).fetchone())
        b = json.loads(r["data"]).get("buy")
        if b:
            parts.add_purchase(c, pid, parts.read_purchase({k: "" if v is None else str(v) for k, v in b.items()}))
        s = c.execute("SELECT id FROM stock WHERE part_id=? ORDER BY location_id IS ?  DESC, id LIMIT 1",
                      (pid, r["location_id"])).fetchone()
        if s:
            c.execute("UPDATE stock SET qty=qty+?, level='many' WHERE id=?", ((b or {}).get("qty") or 1, s["id"]))
        c.execute("DELETE FROM drafts WHERE id=?", (did,))
        search.reindex(c, pid)
    files.remove(r["photo"])
    return web.go(request, f"/parts/{pid}", "Кількість і покупку додано до наявної картки. Перевір залишок.")


@router.post("/drafts/{did}/retry")
def retry(request: Request, did: int, f=Depends(web.form)):
    try:
        site = shop.clean_site(web.s(f, "site", 1000))
    except shop.ShopError as e:
        return web.go(request, f"/drafts/{did}", str(e), "err")
    with db.tx() as c:
        r = web.need(c.execute("SELECT data FROM drafts WHERE id=?", (did,)).fetchone())
        data = json.loads(r["data"])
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
