from fastapi import APIRouter, Depends, Request

from . import db, history, search, web

router = APIRouter()
PREFIX = {"room": "K", "shelf": "S", "drawer": "B", "organizer": "O", "cell": "C"}


def tree(c):
    """Плаский список у порядку дерева: id, depth, path, total."""
    rows = [dict(r) for r in c.execute("SELECT * FROM locations")]
    cnt = {r[0]: r[1] for r in c.execute(
        "SELECT s.location_id, count(DISTINCT s.part_id) FROM stock s JOIN parts p ON p.id=s.part_id AND p.deleted='' "
        "WHERE s.location_id IS NOT NULL GROUP BY 1")}
    kids = {}
    for r in rows:
        kids.setdefault(r["parent_id"], []).append(r)
    out = []

    def walk(pid, depth, path):
        total = 0
        for r in sorted(kids.get(pid, []), key=lambda x: (x["kind"] == "cell", x["r"] or 0, x["c"] or 0, natural(x["code"]))):
            r["depth"], r["path"] = depth, path + [r["name"]]
            r["count"] = cnt.get(r["id"], 0)
            out.append(r)
            r["total"] = r["count"] + walk(r["id"], depth + 1, r["path"])
            total += r["total"]
        return total

    walk(None, 0, [])
    return out


def natural(s):
    import re
    return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"(\d+)", s) if x]


def path_of(c, loc_id):
    return c.execute("""WITH RECURSIVE up(id,parent_id,name,code,kind,d) AS (
        SELECT id,parent_id,name,code,kind,0 FROM locations WHERE id=?
        UNION ALL SELECT l.id,l.parent_id,l.name,l.code,l.kind,d+1 FROM locations l JOIN up ON l.id=up.parent_id WHERE d<20)
        SELECT * FROM up ORDER BY d DESC""", (loc_id,)).fetchall()


def descendants(c, loc_id):
    return [r[0] for r in c.execute("""WITH RECURSIVE d(id) AS (SELECT ? UNION SELECT l.id FROM locations l
        JOIN d ON l.parent_id=d.id) SELECT id FROM d""", (loc_id,))]


def next_code(c, parent, kind):
    base = parent["code"] + "-" if parent else ""
    n = 1
    while c.execute("SELECT 1 FROM locations WHERE code=?", (f"{base}{PREFIX[kind]}{n}",)).fetchone():
        n += 1
    return f"{base}{PREFIX[kind]}{n}", n


def make_cells(c, org_id, code, rows, cols):
    for r in range(1, rows + 1):
        for k in range(1, cols + 1):
            nm = f"{chr(64 + r)}{k}"
            if not c.execute("SELECT 1 FROM locations WHERE parent_id=? AND r=? AND c=?", (org_id, r, k)).fetchone():
                cc = f"{code}-{nm}"
                while c.execute("SELECT 1 FROM locations WHERE code=?", (cc,)).fetchone():
                    cc += "X"
                c.execute("INSERT INTO locations(parent_id,kind,name,code,r,c) VALUES(?,?,?,?,?,?)",
                          (org_id, "cell", nm, cc, r, k))


def create(c, parent_id, kind, name="", rows=0, cols=0, notes=""):
    parent = c.execute("SELECT * FROM locations WHERE id=?", (parent_id,)).fetchone() if parent_id else None
    code, n = next_code(c, parent, kind)
    if kind == "organizer" and rows and cols:  # поділ на комірки необов'язковий
        rows, cols = min(max(rows, 1), 26), min(max(cols, 1), 30)
    else:
        rows = cols = None
    lid = c.execute("INSERT INTO locations(parent_id,kind,name,code,rows,cols,notes) VALUES(?,?,?,?,?,?,?)",
                    (parent_id, kind, name or f"{web.KINDS[kind]} {n}", code, rows, cols, notes)).lastrowid
    if rows:
        make_cells(c, lid, code, rows, cols)
    return lid


def drop_cells(c, org_id):
    """Прибирає поділ: усе з комірок переходить просто в органайзер, однакові деталі додаються."""
    rank = {"none": 0, "few": 1, "many": 2}
    cells = "SELECT id FROM locations WHERE parent_id=? AND kind='cell'"
    moved = c.execute(f"SELECT * FROM stock WHERE location_id IN ({cells}) ORDER BY id", (org_id,)).fetchall()
    was = {s["part_id"]: history.snapshot(c, s["part_id"]) for s in moved}
    for s in moved:
        have = c.execute("SELECT * FROM stock WHERE part_id=? AND location_id=?", (s["part_id"], org_id)).fetchone()
        if have:
            c.execute("UPDATE stock SET qty=qty+?, level=? WHERE id=?",
                      (s["qty"], max(s["level"], have["level"], key=rank.get), have["id"]))
            c.execute("DELETE FROM stock WHERE id=?", (s["id"],))
        else:
            c.execute("UPDATE stock SET location_id=? WHERE id=?", (org_id, s["id"]))
    for pid, before in was.items():
        history.record(c, pid, before, "Поділ на комірки вимкнено")
    c.execute(f"UPDATE drafts SET location_id=? WHERE location_id IN ({cells})", (org_id, org_id))
    c.execute("DELETE FROM locations WHERE parent_id=? AND kind='cell'", (org_id,))


@router.get("/locations")
def index(request: Request):
    with db.tx() as c:
        t = tree(c)
        loose = c.execute("SELECT count(*) FROM parts p WHERE p.deleted='' AND NOT EXISTS(SELECT 1 FROM stock s WHERE s.part_id=p.id "
                          "AND s.location_id IS NOT NULL)").fetchone()[0]
    return web.render(request, "locations.html", tree=[x for x in t if x["kind"] != "cell"], loose=loose,
                      parents=t, nav="locations")


@router.post("/locations")
def add(request: Request, f=Depends(web.form)):
    kind = web.s(f, "kind")
    if kind not in web.KINDS or kind == "cell":
        kind = "drawer"
    parent = web.i(f.get("parent_id"))
    count = web.i(f.get("count"), 1, 1, 60)
    name = web.s(f, "name", 80)
    rows, cols = (web.i(f.get("rows"), 1), web.i(f.get("cols"), 1)) if f.get("divide") else (0, 0)
    with db.tx() as c:
        if parent and not c.execute("SELECT 1 FROM locations WHERE id=?", (parent,)).fetchone():
            parent = None
        for n in range(count):
            lid = create(c, parent, kind, f"{name} {n + 1}" if name and count > 1 else name,
                         rows, cols)
    if count > 1:
        return web.go(request, f"/l/{parent}" if parent else "/locations", f"Створено місць: {count}.")
    return web.go(request, f"/l/{lid}", "Місце створено.")


@router.get("/l/{lid}")
def show(request: Request, lid: int):
    from .parts import list_rows
    with db.tx() as c:
        loc = dict(web.need(c.execute("SELECT * FROM locations WHERE id=?", (lid,)).fetchone()))
        path = path_of(c, lid)
        t = {x["id"]: x for x in tree(c)}
        kids = [x for x in t.values() if x["parent_id"] == lid]
        grid = None
        if loc["cols"]:
            names = {}
            for r in c.execute("""SELECT s.location_id l, p.name, p.qty_mode, s.qty, s.level FROM stock s
                JOIN parts p ON p.id=s.part_id AND p.deleted='' JOIN locations x ON x.id=s.location_id
                WHERE x.parent_id=? ORDER BY p.name""", (lid,)):
                empty = r["qty"] == 0 if r["qty_mode"] == "exact" else r["level"] == "none"
                names.setdefault(r["l"], []).append((r["name"], empty))
            cells = {(x["r"], x["c"]): {**x, "parts": names.get(x["id"], [])} for x in kids if x["kind"] == "cell"}
            grid = [[cells.get((r, k)) for k in range(1, loc["cols"] + 1)] for r in range(1, loc["rows"] + 1)]
            kids = [x for x in kids if x["kind"] != "cell"]
        parts = list_rows(c, "p.deleted='' AND p.id IN (SELECT part_id FROM stock WHERE location_id=?)", (lid,), at=lid)
        from .parts import categories
        cats = categories(c)
        banned = set(descendants(c, lid))
        parents = [x for x in t.values() if x["id"] not in banned and x["kind"] != "cell"]
    return web.render(request, "location.html", loc=loc, path=path, kids=kids, grid=grid, parts=parts,
                      parents=parents, total=t[lid]["total"], nav="locations",
                      ids=[p["id"] for p in parts], allcats=cats, locs=list(t.values()))


@router.post("/l/{lid}")
def edit(request: Request, lid: int, f=Depends(web.form)):
    name, code = web.s(f, "name", 80), search.as_code(web.s(f, "code", 40))
    parent = web.i(f.get("parent_id"))
    back = f"/l/{lid}"
    with db.tx() as c:
        loc = web.need(c.execute("SELECT * FROM locations WHERE id=?", (lid,)).fetchone())
        if not name or not code:
            return web.go(request, back, "Потрібні назва і код.", "err")
        if c.execute("SELECT 1 FROM locations WHERE code=? AND id<>?", (code, lid)).fetchone():
            return web.go(request, back, f"Код {code} уже зайнятий.", "err")
        if loc["kind"] == "cell":
            parent = loc["parent_id"]
        elif parent in descendants(c, lid):
            return web.go(request, back, "Місце не можна перенести в нього самого.", "err")
        rows, cols = loc["rows"], loc["cols"]
        if loc["kind"] == "organizer" and not f.get("divide"):
            drop_cells(c, lid)
            rows = cols = None
        elif loc["kind"] == "organizer":
            rows, cols = web.i(f.get("rows"), rows or 1, 1, 26), web.i(f.get("cols"), cols or 1, 1, 30)
            busy = c.execute("""SELECT count(*) FROM locations l WHERE parent_id=? AND kind='cell' AND (r>? OR c>?)
                AND EXISTS(SELECT 1 FROM stock s JOIN parts p ON p.id=s.part_id AND p.deleted='' WHERE s.location_id=l.id)""", (lid, rows, cols)).fetchone()[0]
            if busy:
                return web.go(request, back, f"Не зменшено: у зайвих комірках ще лежать деталі (комірок: {busy}).", "err")
            c.execute("DELETE FROM locations WHERE parent_id=? AND kind='cell' AND (r>? OR c>?)", (lid, rows, cols))
            make_cells(c, lid, code, rows, cols)
        c.execute("UPDATE locations SET name=?,code=?,notes=?,parent_id=?,rows=?,cols=? WHERE id=?",
                  (name, code, web.s(f, "notes", 1000), parent, rows, cols, lid))
        if code != loc["code"]:  # коди вкладених місць починаються з коду батька
            old = loc["code"] + "-"
            for d in descendants(c, lid)[1:]:
                cur = c.execute("SELECT code FROM locations WHERE id=?", (d,)).fetchone()[0]
                new = code + "-" + cur[len(old):]
                if cur.startswith(old) and not c.execute("SELECT 1 FROM locations WHERE code=?", (new,)).fetchone():
                    c.execute("UPDATE locations SET code=? WHERE id=?", (new, d))
    return web.go(request, back, "Зміни збережено.")


@router.post("/l/{lid}/delete")
def delete(request: Request, lid: int):
    with db.tx() as c:
        loc = web.need(c.execute("SELECT * FROM locations WHERE id=?", (lid,)).fetchone())
        if loc["kind"] == "cell":
            return web.go(request, f"/l/{lid}", "Комірка зникне, якщо зменшити органайзер або вимкнути поділ на комірки.", "err")
        ids = descendants(c, lid)
        ph = ",".join("?" * len(ids))
        if c.execute(f"SELECT 1 FROM stock s JOIN parts p ON p.id=s.part_id AND p.deleted='' WHERE s.location_id IN ({ph})", ids).fetchone():
            return web.go(request, f"/l/{lid}", "Спершу перенеси деталі: місце або його вкладені місця не порожні.", "err")
        for d in reversed(ids):  # від найглибших до кореня
            c.execute("DELETE FROM locations WHERE id=?", (d,))
    return web.go(request, f"/l/{loc['parent_id']}" if loc["parent_id"] else "/locations", "Місце видалено.")
