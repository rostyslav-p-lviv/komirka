import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from . import config, db, files, history, llm, locations, search, web

router = APIRouter()
PAGE = 60
RANK = {"none": 0, "few": 1, "many": 2}


def categories(c):
    ps = {}
    for r in c.execute("SELECT category_id,name FROM category_params ORDER BY sort,id"):
        ps.setdefault(r[0], []).append(r[1])
    return [{**dict(r), "params": ps.get(r["id"], [])} for r in c.execute("SELECT * FROM categories ORDER BY sort,name")]


def shade(own, cat):
    """Фон деталі: власний, а якщо не вибрано — фон категорії."""
    return "" if own == "none" else own or cat or ""


def list_rows(c, where, args, at=None):
    """Рядки списку з фото, залишком і місцями. at — показати залишок лише в цьому місці."""
    rows = [dict(r) for r in c.execute(f"""SELECT p.*, k.name cat, k.color color, k.tint cat_tint,
        (SELECT stored FROM files f WHERE f.part_id=p.id AND f.kind='photo' ORDER BY f.sort,f.id LIMIT 1) photo
        FROM parts p LEFT JOIN categories k ON k.id=p.category_id WHERE {where} ORDER BY p.name COLLATE NOCASE, p.id""", args)]
    codes = {r["id"]: r for r in c.execute("SELECT id,code,name FROM locations")} if rows else {}
    by = {r["id"]: r for r in rows}
    for r in rows:
        r["stock"], r["params"] = [], []
        r["bg"] = shade(r["tint"], r["cat_tint"])
    ids = list(by)
    for n in range(0, len(ids), 500):
        chunk = ids[n:n + 500]
        ph = ",".join("?" * len(chunk))
        for s in c.execute(f"SELECT * FROM stock WHERE part_id IN ({ph}) ORDER BY id", chunk):
            if at is None or s["location_id"] == at:
                loc = codes.get(s["location_id"])
                by[s["part_id"]]["stock"].append({**dict(s), "code": loc["code"] if loc else ""})
        for s in c.execute(f"SELECT * FROM part_params WHERE part_id IN ({ph}) AND value<>'' ORDER BY sort,id", chunk):
            by[s["part_id"]]["params"].append(dict(s))
    for r in rows:
        r["qty"] = sum(s["qty"] for s in r["stock"])
        r["level"] = max((s["level"] for s in r["stock"]), key=RANK.get, default="none")
        r["empty"] = r["qty"] == 0 if r["qty_mode"] == "exact" else r["level"] == "none"
        r["low"] = r["empty"] or (r["qty_mode"] == "approx" and r["level"] == "few")
    return rows


def find(c, q="", cat="", state=""):
    """Деталі за пошуком і фільтрами, за назвою. Те саме бачить список і експорт."""
    where, args = "p.deleted=''", []
    if cat == "none":
        where += " AND p.category_id IS NULL"
    elif cat.isdigit():
        where += " AND p.category_id=?"
        args.append(int(cat))
    if state == "loose":
        where += " AND NOT EXISTS(SELECT 1 FROM stock s WHERE s.part_id=p.id AND s.location_id IS NOT NULL)"
    elif state == "installed":
        where += " AND p.installed_at<>''"
    elif state == "broken":
        where += " AND p.condition='broken'"
    m = search.matcher(q)
    ids = [r["id"] for r in c.execute(f"SELECT p.id,p.search_text FROM parts p WHERE {where}", args) if m(r["search_text"])]
    rows = []
    for n in range(0, len(ids), 500):
        ch = ids[n:n + 500]
        rows += list_rows(c, f"p.id IN ({','.join('?' * len(ch))})", ch)
    rows.sort(key=lambda r: r["name"].lower())
    return [r for r in rows if r["low"]] if state == "low" else rows


@router.get("/")
def index(request: Request, q: str = "", cat: str = "", state: str = "", page: int = 1):
    q = q[:200]
    with db.tx() as c:
        if q:
            loc = c.execute("SELECT id FROM locations WHERE code=?", (search.as_code(q),)).fetchone()
            if loc:
                return web.go(request, f"/l/{loc['id']}")
        rows = find(c, q, cat, state)
        cats = [dict(r) for r in c.execute("""SELECT k.id,k.name,k.color,count(p.id) n FROM categories k
            JOIN parts p ON p.category_id=k.id AND p.deleted='' GROUP BY k.id ORDER BY k.sort,k.name""")]
        total = c.execute("SELECT count(*) FROM parts WHERE deleted=''").fetchone()[0]
        ctx = {"allcats": categories(c), "locs": locations.tree(c)}
    pages = max(1, -(-len(rows) // PAGE))
    page = min(max(page, 1), pages)
    return web.render(request, "index.html", rows=rows[(page - 1) * PAGE:page * PAGE], found=len(rows), total=total,
                      cats=cats, q=q, cat=cat, state=state, page=page, pages=pages,
                      ids=[r["id"] for r in rows], nav="parts", **ctx)


# ---------- форма картки ----------

EMPTY = {"name": "", "marking": "", "category_id": None, "package": "", "description": "", "notes": "", "links": "",
         "qty_mode": "exact", "protocol": "", "firmware": "", "condition": "", "installed_at": "",
         "params": [], "pins": [], "tags": [], "stock": [], "photos": [], "pinouts": [], "datasheets": [], "purchases": []}


def load(c, pid):
    p = dict(web.need(c.execute("SELECT p.*,k.name cat,k.color color,k.tint cat_tint FROM parts p LEFT JOIN categories k ON k.id=p.category_id "
                                "WHERE p.id=?", (pid,)).fetchone()))
    p["params"] = [dict(r) for r in c.execute("SELECT name,value FROM part_params WHERE part_id=? ORDER BY sort,id", (pid,))]
    p["pins"] = [dict(r) for r in c.execute("SELECT pin,func,note FROM pins WHERE part_id=? ORDER BY sort,id", (pid,))]
    p["tags"] = [r[0] for r in c.execute("SELECT tag FROM part_tags WHERE part_id=? ORDER BY tag", (pid,))]
    p["stock"] = [dict(r) for r in c.execute("""SELECT s.*,l.code,l.name loc FROM stock s
        LEFT JOIN locations l ON l.id=s.location_id WHERE part_id=? ORDER BY s.id""", (pid,))]
    for s in p["stock"]:
        s["path"] = " / ".join(x["name"] for x in locations.path_of(c, s["location_id"])) if s["location_id"] else ""
    fs = [dict(r) for r in c.execute("SELECT * FROM files WHERE part_id=? ORDER BY sort,id", (pid,))]
    p["photos"] = [f for f in fs if f["kind"] == "photo"]
    p["pinouts"] = [f for f in fs if f["kind"] == "pinout"]
    p["datasheets"] = [f for f in fs if f["kind"] == "datasheet"]
    p["purchases"] = [dict(r) for r in c.execute(
        "SELECT * FROM purchases WHERE part_id=? ORDER BY date='' , date DESC, id DESC", (pid,))]
    return p


def form_ctx(c):
    return {"cats": categories(c), "locs": locations.tree(c),
            "all_tags": [r[0] for r in c.execute("SELECT DISTINCT tag FROM part_tags ORDER BY tag")],
            "sellers": [r[0] for r in c.execute("SELECT DISTINCT seller FROM purchases WHERE seller<>'' ORDER BY seller")]}


def read_purchase(f, pre=""):
    qty = web.i(f.get(pre + "qty"), None, 1)
    price = web.num(f.get(pre + "price"))
    total = unit = None
    if price is not None:
        if web.s(f, pre + "price_for") == "unit":
            unit, total = price, price * qty if qty else None
        else:
            total, unit = price, price / qty if qty else None
    cur = web.s(f, pre + "currency", 5).upper()
    d = {"date": web.date(f.get(pre + "date")), "seller": web.s(f, pre + "seller", 120), "qty": qty, "total": total,
         "unit": unit, "currency": cur if re.fullmatch(r"[A-Z]{3}", cur) else "UAH",
         "url": web.url(f.get(pre + "url")), "note": web.s(f, pre + "note", 300)}
    d["filled"] = bool(d["date"] or d["seller"] or price is not None or d["url"] or d["note"])
    return d


def add_purchase(c, pid, d):
    c.execute("INSERT INTO purchases(part_id,date,seller,qty,total,unit,currency,url,note) VALUES(?,?,?,?,?,?,?,?,?)",
              (pid, d["date"], d["seller"], d["qty"], d["total"], d["unit"], d["currency"], d["url"], d["note"]))


def save(c, f, pid, junk, created):
    """Записує форму. junk — файли, які треба стерти після commit; created — стерти, якщо commit не вдався."""
    name = web.s(f, "name", 200)
    if not name:
        raise files.BadFile("Вкажи назву деталі.")
    cat = web.i(f.get("category_id"))
    if cat and not c.execute("SELECT 1 FROM categories WHERE id=?", (cat,)).fetchone():
        cat = None
    cond = web.s(f, "condition")
    links = "\n".join(x for x in (web.url(u) for u in web.s(f, "links", 4000).split()) if x)
    vals = (name, web.s(f, "marking", 120), cat, web.s(f, "package", 80), web.s(f, "description", 4000),
            web.s(f, "notes", 8000), links, "approx" if web.s(f, "qty_mode") == "approx" else "exact",
            web.s(f, "protocol", 60), web.s(f, "firmware", 120), cond if cond in web.CONDITIONS else "",
            web.s(f, "installed_at", 200))
    before = history.snapshot(c, pid) if pid else {}
    fresh = not pid
    if pid:
        c.execute("""UPDATE parts SET name=?,marking=?,category_id=?,package=?,description=?,notes=?,links=?,qty_mode=?,
            protocol=?,firmware=?,condition=?,installed_at=?,updated=datetime('now') WHERE id=?""", (*vals, pid))
    else:
        pid = c.execute("""INSERT INTO parts(name,marking,category_id,package,description,notes,links,qty_mode,protocol,
            firmware,condition,installed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", vals).lastrowid
    for t in ("part_params", "pins", "part_tags", "stock"):
        c.execute(f"DELETE FROM {t} WHERE part_id=?", (pid,))
    clip = lambda v, n: str(v).strip()[:n]
    for n, (a, b) in enumerate(zip(f.getlist("param_name"), f.getlist("param_value"))):
        if clip(a, 80) and clip(b, 300):
            c.execute("INSERT INTO part_params(part_id,name,value,sort) VALUES(?,?,?,?)", (pid, clip(a, 80), clip(b, 300), n))
    for n, (a, b, d) in enumerate(zip(f.getlist("pin"), f.getlist("pin_func"), f.getlist("pin_note"))):
        if clip(a, 40) or clip(b, 120):
            c.execute("INSERT INTO pins(part_id,pin,func,note,sort) VALUES(?,?,?,?,?)",
                      (pid, clip(a, 40), clip(b, 120), clip(d, 200), n))
    for t in {clip(x, 40).lower() for x in web.s(f, "tags", 1000).split(",")} - {""}:
        c.execute("INSERT INTO part_tags VALUES(?,?)", (pid, t))
    merged = {}
    for lo, qt, lv in zip(f.getlist("stock_loc"), f.getlist("stock_qty"), f.getlist("stock_level")):
        lo = web.i(lo)
        if lo and not c.execute("SELECT 1 FROM locations WHERE id=?", (lo,)).fetchone():
            lo = None
        lv = lv if lv in web.LEVELS else "many"
        old = merged.get(lo)
        merged[lo] = (web.i(qt, 0) + (old[0] if old else 0), max(lv, old[1], key=RANK.get) if old else lv)
    for lo, (qt, lv) in (merged or {None: (0, "none")}).items():
        c.execute("INSERT INTO stock(part_id,location_id,qty,level) VALUES(?,?,?,?)", (pid, lo, qt, lv))
    history.record(c, pid, before, "Додано" if fresh else "Редагування")
    for fid in f.getlist("drop_file"):
        r = c.execute("SELECT * FROM files WHERE id=? AND part_id=?", (web.i(fid), pid)).fetchone()
        if r:
            c.execute("DELETE FROM files WHERE id=?", (r["id"],))
            junk.append(r["stored"])
    for kind in ("photo", "pinout", "datasheet"):
        ups = web.uploads(f, kind) + (web.uploads(f, "photo_camera") if kind == "photo" else [])
        for up in ups:
            data = files.read_upload(up)
            st = files.save_pdf(data) if kind == "datasheet" else files.save_image(data)
            created.append(st)
            c.execute("INSERT INTO files(part_id,kind,stored,original) VALUES(?,?,?,?)", (pid, kind, st, up.filename[:200]))
    return pid


def save_safe(fn):
    """Виконує fn(c, junk, created) у транзакції й підчищає файли."""
    junk, created = [], []
    try:
        with db.tx() as c:
            r = fn(c, junk, created)
    except BaseException:
        for x in created:
            files.remove(x)
        raise
    for x in junk:
        files.remove(x)
    return r


@router.get("/parts/new")
def new(request: Request, loc: int | None = None, cat: int | None = None):
    with db.tx() as c:
        ctx = form_ctx(c)
    p = {**EMPTY, "category_id": cat, "stock": [{"location_id": loc, "qty": 1, "level": "many"}]}
    return web.render(request, "part_form.html", p=p, draft=None, action="/parts/new", title="Нова деталь", nav="add", **ctx)


def create_part(c, f, junk, created):
    """Нова деталь із форми або чернетки разом із покупкою та фото."""
    pid = save(c, f, None, junk, created)
    d = read_purchase(f, "buy_")
    if d["filled"]:
        add_purchase(c, pid, d)
    did = web.i(f.get("draft_id"))
    r = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone() if did else None
    if r:
        if r["photo"] and f.get("keep_photo"):
            c.execute("INSERT INTO files(part_id,kind,stored,original) VALUES(?,'photo',?,'')", (pid, r["photo"]))
        elif r["photo"]:
            junk.append(r["photo"])
        c.execute("DELETE FROM drafts WHERE id=?", (did,))
    search.reindex(c, pid)
    return pid


@router.post("/parts/new")
def create(request: Request, f=Depends(web.form)):
    try:
        pid = save_safe(lambda c, junk, created: create_part(c, f, junk, created))
    except files.BadFile as e:
        return JSONResponse({"error": str(e)}, 400)
    if f.get("draft_id"):
        with db.tx() as c:
            nx = c.execute("SELECT id FROM drafts WHERE status='ready' AND part_id IS NULL AND kind<>'tidy' ORDER BY id LIMIT 1").fetchone()
        if nx and f.get("then") == "next":
            return web.go(request, f"/drafts/{nx['id']}", "Деталь збережено. Наступна чернетка.")
    return web.go(request, f"/parts/{pid}", "Деталь збережено.")


@router.get("/parts/{pid}")
def show(request: Request, pid: int):
    with db.tx() as c:
        p = load(c, pid)
        ctx = form_ctx(c)
        has_ai = bool(llm.configured(db.settings(c)))
        log = history.entries(c, "h.part_id=?", (pid,), 50)
    best = {}
    for b in p["purchases"]:
        if b["unit"] is not None and (b["currency"] not in best or b["unit"] < best[b["currency"]]["unit"]):
            best[b["currency"]] = b
    p["qty"] = sum(s["qty"] for s in p["stock"])
    from .drafts import sites
    with db.tx() as c:
        ctx["sites"] = sites(c)
    site = next((b["url"] for b in p["purchases"] if b["url"]), "")
    last = next((b for b in p["purchases"] if b["unit"] is not None and b["date"]), None)
    return web.render(request, "part.html", p=p, best=best, last=last, has_ai=has_ai, site=site, log=log, nav="parts", **ctx)


@router.get("/parts/{pid}/edit")
def edit(request: Request, pid: int):
    with db.tx() as c:
        p, ctx = load(c, pid), form_ctx(c)
    return web.render(request, "part_form.html", p=p, draft=None, action=f"/parts/{pid}/edit",
                      title="Редагування", nav="parts", **ctx)


@router.post("/parts/{pid}/edit")
def update(request: Request, pid: int, f=Depends(web.form)):
    def run(c, junk, created):
        web.need(c.execute("SELECT 1 FROM parts WHERE id=? AND deleted=''", (pid,)).fetchone())
        save(c, f, pid, junk, created)
        c.execute("DELETE FROM drafts WHERE id=? AND part_id=?", (web.i(f.get("draft_id")), pid))
        search.reindex(c, pid)
    try:
        save_safe(run)
    except files.BadFile as e:
        return JSONResponse({"error": str(e)}, 400)
    return web.go(request, f"/parts/{pid}", "Зміни збережено.")


@router.post("/parts/{pid}/delete")
def delete(request: Request, pid: int):
    from .bulk import KEEP_DAYS, to_trash
    with db.tx() as c:
        to_trash(c, [pid])
    return web.go(request, "/", f"Деталь перенесено в кошик. Відновити можна протягом {KEEP_DAYS} днів у налаштуваннях.")


@router.post("/parts/{pid}/move")
def move(request: Request, pid: int, f=Depends(web.form)):
    """Взяти або покласти кілька штук, з приміткою, куди пішло."""
    back, n = f"/parts/{pid}", web.i(f.get("qty"), 0)
    with db.tx() as c:
        s = web.need(c.execute("SELECT s.* FROM stock s JOIN parts p ON p.id=s.part_id WHERE s.id=? AND s.part_id=? AND p.deleted='' "
                               "AND p.qty_mode='exact'", (web.i(f.get("stock")), pid)).fetchone())
        if not n:
            return web.go(request, back, "Вкажи кількість.", "err")
        take = web.s(f, "act") == "take"
        if take and n > s["qty"]:
            return web.go(request, back, f"Там лише {s['qty']} шт.", "err")
        before = history.snapshot(c, pid)
        c.execute("UPDATE stock SET qty=qty+? WHERE id=?", (-n if take else n, s["id"]))
        history.record(c, pid, before, "Взято" if take else "Покладено", web.s(f, "note", 200))
    return web.go(request, back, f"{'Взято' if take else 'Покладено'}: {n} шт.")


@router.post("/stock/{sid}")
async def adjust(request: Request, sid: int):
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(400)
    with db.tx() as c:
        pid = web.need(c.execute("SELECT s.part_id FROM stock s JOIN parts p ON p.id=s.part_id WHERE s.id=? AND p.deleted=''", (sid,)).fetchone())[0]
        before = history.snapshot(c, pid)
        if body.get("level") in web.LEVELS:
            c.execute("UPDATE stock SET level=? WHERE id=?", (body["level"], sid))
        elif isinstance(body.get("delta"), int) and abs(body["delta"]) <= 10 ** 6:
            c.execute("UPDATE stock SET qty=max(0,min(10000000,qty+?)) WHERE id=?", (body["delta"], sid))
        else:
            raise HTTPException(400)
        history.record(c, pid, before, "Змінено кнопками", merge=True)
        r = c.execute("SELECT * FROM stock WHERE id=?", (sid,)).fetchone()
        total = c.execute("SELECT sum(qty) FROM stock WHERE part_id=?", (r["part_id"],)).fetchone()[0]
    return {"qty": r["qty"], "level": r["level"], "total": total}


@router.post("/paint")
async def paint(request: Request):
    """Колір шрифту категорії або фон категорії чи окремої деталі."""
    try:
        b = await request.json()
        what, pid, key, value = b["what"], int(b["id"]), b["field"], b["value"]
        ok = (what, key) in (("part", "tint"), ("category", "tint"), ("category", "color")) and (
            value == "" or value in web.COLORS or value == "none" and what == "part")
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise HTTPException(400)
    table = "parts" if what == "part" else "categories"
    with db.tx() as c:
        if not c.execute(f"UPDATE {table} SET {key}=? WHERE id=?", (value, pid)).rowcount:
            raise HTTPException(404)
        if what == "part":
            r = c.execute("SELECT p.tint,k.tint cat FROM parts p LEFT JOIN categories k ON k.id=p.category_id WHERE p.id=?", (pid,)).fetchone()
            return {"value": value, "shown": shade(r["tint"], r["cat"])}
    return {"value": value, "shown": value}


# ---------- покупки ----------

@router.post("/parts/{pid}/purchases")
def purchase_add(request: Request, pid: int, f=Depends(web.form)):
    d = read_purchase(f)
    with db.tx() as c:
        web.need(c.execute("SELECT 1 FROM parts WHERE id=?", (pid,)).fetchone())
        if not d["filled"]:
            return web.go(request, f"/parts/{pid}#purchases", "Заповни хоча б одне поле: дату, продавця або ціну.", "err")
        add_purchase(c, pid, d)
        sid = web.i(f.get("add_to"))
        if sid and d["qty"]:
            before = history.snapshot(c, pid)
            c.execute("UPDATE stock SET qty=qty+? WHERE id=? AND part_id=?", (d["qty"], sid, pid))
            history.record(c, pid, before, "Покупка", d["seller"])
        search.reindex(c, pid)
    return web.go(request, f"/parts/{pid}#purchases", "Покупку додано.")


@router.post("/purchases/{bid}")
def purchase_edit(request: Request, bid: int, f=Depends(web.form)):
    d = read_purchase(f)
    with db.tx() as c:
        pid = web.need(c.execute("SELECT part_id FROM purchases WHERE id=?", (bid,)).fetchone())[0]
        if f.get("delete"):
            c.execute("DELETE FROM purchases WHERE id=?", (bid,))
        else:
            c.execute("UPDATE purchases SET date=?,seller=?,qty=?,total=?,unit=?,currency=?,url=?,note=? WHERE id=?",
                      (d["date"], d["seller"], d["qty"], d["total"], d["unit"], d["currency"], d["url"], d["note"], bid))
        search.reindex(c, pid)
    return web.go(request, f"/parts/{pid}#purchases", "Покупку видалено." if f.get("delete") else "Покупку змінено.")


@router.get("/files/{stored}")
def file(stored: str):
    if not files.STORED_RE.match(stored) or not (config.FILES / stored).is_file():
        raise HTTPException(404)
    mt = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}[stored.rsplit(".", 1)[1]]
    return FileResponse(config.FILES / stored, media_type=mt, headers={"Cache-Control": "private, max-age=31536000, immutable"})


# ---------- категорії ----------

@router.get("/categories")
def cats_page(request: Request):
    with db.tx() as c:
        cats = categories(c)
        n = {r[0]: r[1] for r in c.execute("SELECT category_id,count(*) FROM parts WHERE deleted='' GROUP BY 1")}
    return web.render(request, "categories.html", cats=cats, n=n, nav="settings")


@router.post("/categories/colors")
def cats_colors(request: Request):
    """Дає різні кольори категоріям, де колір не вибрано: спершу ті, що трапляються найрідше."""
    order = ["sky", "orange", "green", "violet", "yellow", "red", "teal", "pink", "lime", "blue", "brown", "grey"]
    with db.tx() as c:
        rows = c.execute("SELECT k.id,k.color,(SELECT count(*) FROM parts p WHERE p.category_id=k.id)>0 busy "
                         "FROM categories k ORDER BY busy DESC, sort, name").fetchall()
        seen = {k: sum(r["color"] == k for r in rows) for k in order}
        for r in rows:
            if not r["color"]:
                k = min(order, key=lambda x: (seen[x], order.index(x)))
                seen[k] += 1
                c.execute("UPDATE categories SET color=? WHERE id=?", (k, r["id"]))
    return web.go(request, "/categories", "Кольори призначено. Будь-який можна змінити.")


@router.post("/categories")
def cats_save(request: Request, f=Depends(web.form)):
    cid, name = web.i(f.get("id")), web.s(f, "name", 80)
    with db.tx() as c:
        if cid and f.get("delete"):
            ids = [r[0] for r in c.execute("SELECT id FROM parts WHERE category_id=?", (cid,))]
            c.execute("DELETE FROM categories WHERE id=?", (cid,))
            for p in ids:
                search.reindex(c, p)
            return web.go(request, "/categories", "Категорію видалено. Її деталі залишилися без категорії.")
        if not name:
            return web.go(request, "/categories", "Вкажи назву категорії.", "err")
        if any(r["name"].lower() == name.lower() and r["id"] != cid for r in c.execute("SELECT id,name FROM categories")):
            return web.go(request, "/categories", "Така категорія вже є.", "err")
        mode, dev = "approx" if f.get("qty_mode") == "approx" else "exact", 1 if f.get("device") else 0
        if cid:
            c.execute("UPDATE categories SET name=?,qty_mode=?,device=? WHERE id=?", (name, mode, dev, cid))
        else:
            cid = c.execute("INSERT INTO categories(name,qty_mode,device,sort) VALUES(?,?,?,(SELECT coalesce(max(sort),0)+1 "
                            "FROM categories))", (name, mode, dev)).lastrowid
        c.execute("DELETE FROM category_params WHERE category_id=?", (cid,))
        for n, p in enumerate(dict.fromkeys(x.strip()[:80] for x in web.s(f, "params", 4000).splitlines() if x.strip())):
            c.execute("INSERT INTO category_params(category_id,name,sort) VALUES(?,?,?)", (cid, p, n))
        for r in c.execute("SELECT id FROM parts WHERE category_id=?", (cid,)).fetchall():
            search.reindex(c, r[0])
    return web.go(request, f"/categories#c{cid}", "Категорію збережено.")
