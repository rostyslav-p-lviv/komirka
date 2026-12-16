"""ШІ пропонує кращі назви й категорії для деталей, які вже є. Змінюється лише те, що підтверджено."""
import json

from fastapi import APIRouter, Depends, Request

from . import db, llm, parts, search, web, worker

router = APIRouter()
BATCH = 25


def rows_for(c, ids):
    out = []
    for i in ids:
        r = c.execute("SELECT p.id,p.name,p.marking,p.description,k.name category FROM parts p LEFT JOIN categories k ON k.id=p.category_id "
                      "WHERE p.id=? AND p.deleted=''", (i,)).fetchone()
        if r:
            out.append({**dict(r), "description": r["description"][:160]})
    return out


@router.get("/tidy")
def page(request: Request):
    with db.tx() as c:
        ds = c.execute("SELECT * FROM drafts WHERE kind='tidy' ORDER BY id").fetchall()
        sugg, errs = [], []
        for d in ds:
            if d["status"] == "error":
                errs.append(d["error"])
            now = {r["id"]: r for r in rows_for(c, json.loads(d["data"])["ids"])}
            for s in json.loads(d["data"]).get("sugg", []):
                r = now.get(s["id"])
                if r and (s["name"] != r["name"] or s["category"] != r["category"]):
                    sugg.append({**s, "old": r})
        count = lambda w: c.execute(f"SELECT count(*) FROM parts p LEFT JOIN categories k ON k.id=p.category_id WHERE p.deleted='' AND {w}").fetchone()[0]
        n = {"all": count("1=1"), "other": count("(k.name='Інше' OR k.id IS NULL)")}
        ctx = {"cats": parts.categories(c), "has_ai": bool(llm.configured(db.settings(c)))}
    return web.render(request, "tidy.html", sugg=sugg, errs=list(dict.fromkeys(errs)), n=n, done=bool(ds), nav="settings",
                      busy=sum(d["status"] in ("queued", "working") for d in ds), **ctx)


@router.post("/tidy")
def start(request: Request, f=Depends(web.form)):
    with db.tx() as c:
        w = "AND (k.name='Інше' OR k.id IS NULL)" if web.s(f, "scope") == "other" else ""
        ids = [r[0] for r in c.execute(f"SELECT p.id FROM parts p LEFT JOIN categories k ON k.id=p.category_id WHERE p.deleted='' {w} ORDER BY p.id")]
        c.execute("DELETE FROM drafts WHERE kind='tidy'")
        for n in range(0, len(ids), BATCH):
            c.execute("INSERT INTO drafts(kind,input,data) VALUES('tidy','Назви й категорії',?)", (json.dumps({"ids": ids[n:n + BATCH]}),))
    worker.wake.set()
    return web.go(request, "/tidy") if ids else web.go(request, "/tidy", "Немає деталей для перевірки.", "err")


@router.post("/tidy/apply")
def apply(request: Request, f=Depends(web.form)):
    n = 0
    with db.tx() as c:
        cats = {r["id"] for r in c.execute("SELECT id FROM categories")}
        for v in f.getlist("pick"):
            pid = web.i(v)
            name, cat = web.s(f, f"name-{pid}", 200), web.i(f.get(f"cat-{pid}"))
            if pid and name and c.execute("UPDATE parts SET name=?,category_id=?,updated=datetime('now') WHERE id=? AND deleted=''",
                                          (name, cat if cat in cats else None, pid)).rowcount:
                search.reindex(c, pid)
                n += 1
        if n or f.get("drop"):
            c.execute("DELETE FROM drafts WHERE kind='tidy' AND status NOT IN ('queued','working')")
    if f.get("drop"):
        return web.go(request, "/tidy", "Пропозиції відхилено.")
    return web.go(request, "/tidy", f"Змінено деталей: {n}. Решту пропозицій відхилено.") if n else web.go(request, "/tidy", "Познач зміни, які приймаєш.", "err")
