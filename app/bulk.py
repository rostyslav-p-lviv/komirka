"""Масові дії, кошик та експорт."""
import csv
import io
import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from . import db, history, parts, search, web

log = logging.getLogger("komirka")
router = APIRouter()
KEEP_DAYS = 30


def ids_of(f, key="ids"):
    return list(dict.fromkeys(x for x in (web.i(v) for v in web.s(f, key, 100000).split(",")) if x))[:5000]


def alive(c, ids):
    return [i for i in ids if c.execute("SELECT 1 FROM parts WHERE id=? AND deleted=''", (i,)).fetchone()]


def to_trash(c, ids):
    now = datetime.now().isoformat(timespec="seconds")
    c.executemany("UPDATE parts SET deleted=? WHERE id=? AND deleted=''", [(now, i) for i in ids])
    c.executemany("DELETE FROM drafts WHERE part_id=?", [(i,) for i in ids])


@router.post("/parts/bulk")
def bulk(request: Request, f=Depends(web.form)):
    act, back = web.s(f, "act"), web.safe_next(web.s(f, "back", 2000))
    names = lambda n: f"{n} {web.plural(n, 'деталь', 'деталі', 'деталей')}"
    with db.tx() as c:
        ids = alive(c, ids_of(f))
        if not ids:
            return web.go(request, back, "Познач хоча б одну деталь.", "err")
        n = len(ids)
        if act == "place":
            loc = web.i(f.get("location_id"))
            if loc and not c.execute("SELECT 1 FROM locations WHERE id=?", (loc,)).fetchone():
                return web.go(request, back, "Такого місця вже немає.", "err")
            many = 0
            for pid in ids:
                rows = c.execute("SELECT * FROM stock WHERE part_id=? ORDER BY id", (pid,)).fetchall()
                # якщо деталь у кількох місцях, переносимо лише те, що без місця: решту розкладено свідомо
                move = rows if len(rows) == 1 else [r for r in rows if r["location_id"] is None]
                if not move:
                    many += 1
                    continue
                before = history.snapshot(c, pid)
                for r in move:
                    have = c.execute("SELECT * FROM stock WHERE part_id=? AND location_id IS ? AND id<>?", (pid, loc, r["id"])).fetchone()
                    if have:
                        c.execute("UPDATE stock SET qty=qty+?,level=? WHERE id=?",
                                  (r["qty"], max(r["level"], have["level"], key=history.RANK.get), have["id"]))
                        c.execute("DELETE FROM stock WHERE id=?", (r["id"],))
                    else:
                        c.execute("UPDATE stock SET location_id=? WHERE id=?", (loc, r["id"]))
                history.record(c, pid, before, "Перенесено")
            msg = f"Місце змінено: {names(n - many)}." + (f" Пропущено {many}: вони лежать у кількох місцях, зміни їх у картці." if many else "")
            return web.go(request, back, msg, "err" if many == n else "ok")
        if act == "category":
            cat = web.i(f.get("category_id"))
            if cat and not c.execute("SELECT 1 FROM categories WHERE id=?", (cat,)).fetchone():
                return web.go(request, back, "Такої категорії вже немає.", "err")
            c.executemany("UPDATE parts SET category_id=? WHERE id=?", [(cat, i) for i in ids])
            msg = f"Категорію змінено: {names(n)}."
        elif act in ("tag_add", "tag_drop"):
            tags = {t.strip()[:40].lower() for t in web.s(f, "tag", 300).split(",")} - {""}
            if not tags:
                return web.go(request, back, "Впиши тег.", "err")
            sql = "INSERT OR IGNORE INTO part_tags VALUES(?,?)" if act == "tag_add" else "DELETE FROM part_tags WHERE part_id=? AND tag=?"
            c.executemany(sql, [(i, t) for i in ids for t in tags])
            msg = f"Теги {'додано' if act == 'tag_add' else 'прибрано'}: {names(n)}."
        elif act == "tint":
            v = web.s(f, "tint")
            if v not in web.COLORS and v not in ("", "none"):
                raise HTTPException(400)
            c.executemany("UPDATE parts SET tint=? WHERE id=?", [(v, i) for i in ids])
            msg = f"Фон змінено: {names(n)}."
        elif act == "delete":
            to_trash(c, ids)
            return web.go(request, back, f"У кошик перенесено: {names(n)}. Відновити можна протягом {KEEP_DAYS} днів у налаштуваннях.")
        else:
            raise HTTPException(400)
        for i in ids:
            search.reindex(c, i)
    return web.go(request, back, msg)


# ---------- кошик ----------

@router.get("/trash")
def trash(request: Request):
    with db.tx() as c:
        rows = [dict(r) for r in c.execute("""SELECT p.id,p.name,p.deleted,k.name cat FROM parts p
            LEFT JOIN categories k ON k.id=p.category_id WHERE p.deleted<>'' ORDER BY p.deleted DESC, p.name""")]
    for r in rows:
        r["left"] = max(0, KEEP_DAYS - (datetime.now() - datetime.fromisoformat(r["deleted"])).days)
    return web.render(request, "trash.html", rows=rows, keep=KEEP_DAYS, nav="settings")


def erase(ids):
    def run(c, junk, created):
        n = 0
        for i in ids:
            junk += [r[0] for r in c.execute("SELECT f.stored FROM files f JOIN parts p ON p.id=f.part_id WHERE p.id=? AND p.deleted<>''", (i,))]
            n += c.execute("DELETE FROM parts WHERE id=? AND deleted<>''", (i,)).rowcount
        return n
    return parts.save_safe(run)


@router.post("/trash")
def trash_do(request: Request, f=Depends(web.form)):
    ids = [x for x in (web.i(v) for v in f.getlist("id")) if x]
    with db.tx() as c:
        if f.get("all"):
            ids = [r[0] for r in c.execute("SELECT id FROM parts WHERE deleted<>''")]
        if web.s(f, "act") == "restore":
            c.executemany("UPDATE parts SET deleted='' WHERE id=?", [(i,) for i in ids])
            return web.go(request, "/trash", f"Відновлено деталей: {len(ids)}.") if ids else web.go(request, "/trash", "Познач деталі.", "err")
    if not ids:
        return web.go(request, "/trash", "Познач деталі.", "err")
    return web.go(request, "/trash", f"Видалено назавжди: {erase(ids)}.")


def purge():
    """Прибирає з кошика те, що пролежало довше за місяць."""
    edge = (datetime.now() - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
    with db.tx() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM parts WHERE deleted<>'' AND deleted<?", (edge,))]
    if ids:
        log.info("Кошик: стерто %s", erase(ids))


# ---------- експорт ----------

HEAD = ["Назва", "Маркування", "Категорія", "Корпус", "Кількість", "Місця", "Параметри", "Протокол", "Прошивка", "Стан",
        "Встановлено", "Теги", "Остання ціна за шт.", "Валюта", "Продавець", "Дата покупки", "Опис", "Нотатки", "Посилання"]


def table(c, rows):
    for r in rows:
        tags = ", ".join(x[0] for x in c.execute("SELECT tag FROM part_tags WHERE part_id=? ORDER BY tag", (r["id"],)))
        b = c.execute("SELECT * FROM purchases WHERE part_id=? ORDER BY unit IS NULL, date='', date DESC, id DESC LIMIT 1", (r["id"],)).fetchone()
        ex = r["qty_mode"] == "exact"
        places = ", ".join((s["code"] or "без місця") + (f" ({s['qty']})" if ex and len(r["stock"]) > 1 else "") for s in r["stock"])
        yield [r["name"], r["marking"], r["cat"] or "", r["package"], r["qty"] if ex else web.LEVELS[r["level"]], places,
               "; ".join(f"{x['name']}: {x['value']}" for x in r["params"]), r["protocol"], r["firmware"],
               web.CONDITIONS[r["condition"]] if r["condition"] else "", r["installed_at"], tags,
               round(b["unit"], 4) if b and b["unit"] is not None else "", b["currency"] if b and b["unit"] is not None else "",
               b["seller"] if b else "", web.dmy(b["date"]) if b else "", r["description"], r["notes"], r["links"]]


def bought(c, ids):
    names = set(ids)
    for b in c.execute("SELECT b.*,p.name FROM purchases b JOIN parts p ON p.id=b.part_id WHERE p.deleted='' ORDER BY b.date DESC,b.id DESC"):
        if b["part_id"] in names:
            yield [b["name"], web.dmy(b["date"]), b["seller"], b["qty"], b["unit"] and round(b["unit"], 4),
                   b["total"] and round(b["total"], 2), b["currency"], b["url"], b["note"]]


@router.get("/export.{kind}")
def export(kind: str, q: str = "", cat: str = "", state: str = ""):
    if kind not in ("csv", "xlsx"):
        raise HTTPException(404)
    with db.tx() as c:
        rows = parts.find(c, q[:200], cat, state)
        data, buys = list(table(c, rows)), list(bought(c, [r["id"] for r in rows]))
    name = f"komirka-{datetime.now():%Y-%m-%d}.{kind}"
    if kind == "csv":
        s = io.StringIO()
        w = csv.writer(s, delimiter=";")
        w.writerow(HEAD)
        # текст, що починається з =, +, -, @, Excel вважає формулою
        safe = lambda v: "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else str(v).replace(".", ",") if isinstance(v, float) else v
        w.writerows([safe(v) for v in r] for r in data)
        body, mt = ("﻿" + s.getvalue()).encode(), "text/csv; charset=utf-8"
    else:
        from openpyxl import Workbook
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.styles import Alignment, Font
        wb = Workbook()
        sheets = [("Деталі", HEAD, data, {1: 38, 2: 16, 3: 22, 6: 18, 7: 50, 17: 50, 18: 30, 19: 30}),
                  ("Покупки", ["Деталь", "Дата", "Продавець", "Кількість", "Ціна за шт.", "Разом", "Валюта", "Посилання", "Примітка"],
                   buys, {1: 38, 3: 20, 8: 40, 9: 30})]
        for n, (title, head, body_rows, wide) in enumerate(sheets):
            ws = wb.active if n == 0 else wb.create_sheet()
            ws.title = title
            ws.append(head)
            for r in body_rows:
                ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in r])
                for cell in ws[ws.max_row]:
                    if cell.data_type == "f":
                        cell.data_type = "s"
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
            for cell in ws[1]:
                cell.font = Font(bold=True)
                ws.column_dimensions[cell.column_letter].width = wide.get(cell.column, 14)
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions
        b = io.BytesIO()
        wb.save(b)
        body, mt = b.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(body, media_type=mt, headers={"Content-Disposition": f'attachment; filename="{name}"'})
