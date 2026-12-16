import json

from fastapi import APIRouter, Depends, Request

from . import db, files, parts, search, web, worker

router = APIRouter()


def has_key(c):
    st = db.settings(c)
    return bool(st["gemini_key"] or st["openrouter_key"])


@router.get("/add")
def add_page(request: Request, loc: int | None = None, way: str = "name"):
    with db.tx() as c:
        from . import locations
        return_ctx = {"locs": locations.tree(c), "has_ai": has_key(c)}
    return web.render(request, "add.html", loc=loc, way=way if way in ("name", "photo", "list") else "name",
                      nav="add", **return_ctx)


@router.post("/add")
def add(request: Request, f=Depends(web.form)):
    kind = web.s(f, "kind")
    loc = web.i(f.get("location_id"))
    back = f"/add?way={kind if kind in ('name', 'photo', 'list') else 'name'}" + (f"&loc={loc}" if loc else "")
    made, saved = [], []
    try:
        with db.tx() as c:
            if loc and not c.execute("SELECT 1 FROM locations WHERE id=?", (loc,)).fetchone():
                loc = None
            ins = lambda k, text, photo="": made.append(c.execute(
                "INSERT INTO drafts(kind,input,photo,location_id) VALUES(?,?,?,?)", (k, text, photo, loc)).lastrowid)
            if kind == "name":
                for line in [x.strip() for x in web.s(f, "names", 6000).splitlines() if x.strip()][:50]:
                    ins("name", line[:300])
            elif kind == "photo":
                hint = web.s(f, "hint", 300)
                for up in (web.uploads(f, "photos") + web.uploads(f, "camera"))[:30]:
                    st = files.save_image(files.read_upload(up))
                    saved.append(st)
                    ins("photo", hint, st)
            elif kind == "list":
                t = web.s(f, "text", 40000)
                if t:
                    ins("list", t)
    except files.BadFile as e:
        for x in saved:
            files.remove(x)
        return web.go(request, back, str(e), "err")
    if not made:
        return web.go(request, back, "Немає що обробляти: введи назву, додай фото або встав текст.", "err")
    worker.wake.set()
    return web.go(request, f"/drafts/{made[0]}" if len(made) == 1 and kind != "list" else "/drafts")


@router.post("/parts/{pid}/refill")
def refill(request: Request, pid: int):
    with db.tx() as c:
        p = web.need(c.execute("SELECT name,marking FROM parts WHERE id=?", (pid,)).fetchone())
        c.execute("DELETE FROM drafts WHERE part_id=?", (pid,))
        did = c.execute("INSERT INTO drafts(kind,input,part_id) VALUES('refill',?,?)",
                        (f"{p['name']} {p['marking']}".strip(), pid)).lastrowid
    worker.wake.set()
    return web.go(request, f"/drafts/{did}")


def view(r):
    d = dict(r)
    d["data"] = json.loads(d["data"])
    d["title"] = (d["data"].get("card") or {}).get("name") or d["input"][:120] or "Фото"
    if d["kind"] == "list":
        d["title"] = "Список замовлення"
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
    with db.tx() as c:
        rows = c.execute("SELECT id,status FROM drafts ORDER BY id").fetchall()
    return {"state": " ".join(f"{r[0]}:{r[1]}" for r in rows), "wait": worker.pause_left()}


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
        if d["status"] in ("queued", "working"):
            return web.render(request, "draft_wait.html", d=d, wait=worker.pause_left(), nav="drafts")
        card, buy = d["data"].get("card") or {}, d["data"].get("buy") or {}
        ctx = parts.form_ctx(c)
        cat = next((k for k in ctx["cats"] if k["name"].lower() == card.get("category", "").lower()), None)
        if d["part_id"]:
            p = parts.load(c, d["part_id"])
            for k in ("marking", "package", "description", "protocol"):
                p[k] = p[k] or card.get(k, "")
            p["category_id"] = p["category_id"] or (cat and cat["id"])
            have = {x["name"].lower() for x in p["params"]}
            p["params"] += [x for x in card.get("params", []) if x["name"].lower() not in have]
            p["pins"] = p["pins"] or card.get("pins", [])
            p["tags"] = list(dict.fromkeys(p["tags"] + card.get("tags", [])))
            action, title, sim = f"/parts/{d['part_id']}/edit", "Перевір доповнення", []
        else:
            mode = cat["qty_mode"] if cat else "exact"
            p = {**parts.EMPTY, **{k: v for k, v in card.items() if k in parts.EMPTY}, "category_id": cat and cat["id"],
                 "qty_mode": mode, "stock": [{"location_id": d["location_id"], "qty": buy.get("qty") or 1, "level": "many"}]}
            p["name"] = p["name"] or d["input"][:200]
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
def retry(request: Request, did: int):
    with db.tx() as c:
        c.execute("UPDATE drafts SET status='queued',attempts=0,error='' WHERE id=? AND status IN ('error','ready')", (did,))
    worker.wake.set()
    return web.go(request, f"/drafts/{did}")


@router.post("/drafts/{did}/delete")
def delete(request: Request, did: int):
    with db.tx() as c:
        r = c.execute("SELECT photo FROM drafts WHERE id=?", (did,)).fetchone()
        c.execute("DELETE FROM drafts WHERE id=?", (did,))
    if r:
        files.remove(r["photo"])
    return web.go(request, "/drafts", "Чернетку видалено.")
