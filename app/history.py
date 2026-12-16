"""Історія кількості: кожна зміна залишку зберігається з можливістю скасувати."""
import json
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request

from . import db, web

router = APIRouter()
RANK = {"none": 0, "few": 1, "many": 2}


def snapshot(c, pid):
    return {r["location_id"]: (r["qty"], r["level"]) for r in c.execute("SELECT * FROM stock WHERE part_id=? ORDER BY id DESC", (pid,))}


def record(c, pid, before, reason, note="", merge=False):
    """Порівнює залишок до і після. merge — підряд натиснуті +/− зливаються в один запис."""
    after = snapshot(c, pid)
    mode = c.execute("SELECT qty_mode FROM parts WHERE id=?", (pid,)).fetchone()[0]
    n = 0 if mode == "exact" else 1
    diff = []
    for loc in sorted(before.keys() | after.keys(), key=lambda x: x or 0):
        a, b = before.get(loc), after.get(loc)
        if (a and a[n]) != (b and b[n]) or (a is None) != (b is None):
            diff.append({"loc": loc, "q0": a and a[0], "l0": a and a[1], "q1": b and b[0], "l1": b and b[1]})
    if not diff:
        return
    now = datetime.now()
    if merge and len(diff) == 1:
        r = c.execute("SELECT * FROM stock_log WHERE part_id=? ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
        if r and r["reason"] == reason and not r["undone"] and not r["note"] and r["mode"] == mode \
                and now - datetime.fromisoformat(r["at"]) < timedelta(minutes=2):
            old = json.loads(r["diff"])
            if len(old) == 1 and old[0]["loc"] == diff[0]["loc"]:
                d = {**old[0], "q1": diff[0]["q1"], "l1": diff[0]["l1"]}
                if (d["q0"], d["l0"])[n] == (d["q1"], d["l1"])[n]:  # повернулися до початкового
                    c.execute("DELETE FROM stock_log WHERE id=?", (r["id"],))
                else:
                    c.execute("UPDATE stock_log SET diff=?,at=? WHERE id=?", (json.dumps([d]), now.isoformat(timespec="seconds"), r["id"]))
                return
    c.execute("INSERT INTO stock_log(part_id,at,reason,note,mode,diff) VALUES(?,?,?,?,?,?)",
              (pid, now.isoformat(timespec="seconds"), reason, note[:200], mode, json.dumps(diff)))


def ensure_row(c, pid):
    if not c.execute("SELECT 1 FROM stock WHERE part_id=?", (pid,)).fetchone():
        c.execute("INSERT INTO stock(part_id,location_id,qty,level) VALUES(?,NULL,0,'none')", (pid,))


def revert(c, r):
    """Скасовує одну зміну, не чіпаючи зроблених пізніше."""
    pid = r["part_id"]
    for d in json.loads(r["diff"]):
        loc = d["loc"]
        if loc and not c.execute("SELECT 1 FROM locations WHERE id=?", (loc,)).fetchone():
            loc = None  # місце відтоді видалили
        s = c.execute("SELECT * FROM stock WHERE part_id=? AND location_id IS ? ORDER BY id LIMIT 1", (pid, loc)).fetchone()
        q = (s["qty"] if s else 0) + (d["q0"] or 0) - (d["q1"] or 0)
        if d["q0"] is None and (q <= 0 or r["mode"] != "exact"):
            if s:
                c.execute("DELETE FROM stock WHERE id=?", (s["id"],))
        elif s:
            lvl = d["l0"] if d["l0"] and s["level"] == d["l1"] else s["level"]
            c.execute("UPDATE stock SET qty=?,level=? WHERE id=?", (max(0, q), lvl, s["id"]))
        else:
            c.execute("INSERT INTO stock(part_id,location_id,qty,level) VALUES(?,?,?,?)", (pid, loc, max(0, q), d["l0"] or "none"))
    ensure_row(c, pid)
    c.execute("UPDATE stock_log SET undone=1 WHERE id=?", (r["id"],))


def entries(c, where="1=1", args=(), limit=200):
    codes = {r[0]: r[1] for r in c.execute("SELECT id,code FROM locations")}
    out = []
    for r in c.execute(f"""SELECT h.*,p.name FROM stock_log h JOIN parts p ON p.id=h.part_id
            WHERE p.deleted='' AND {where} ORDER BY h.id DESC LIMIT {int(limit)}""", args):
        e, ex = dict(r), r["mode"] == "exact"
        name = lambda x: codes.get(x, "видалене місце") if x else "без місця"
        val = lambda q, v: f"{q} шт." if ex else web.LEVELS.get(v, v)
        ds = json.loads(r["diff"])
        gone, came = [d for d in ds if d["q1"] is None], [d for d in ds if d["q0"] is None]
        if len(ds) == 2 and len(gone) == len(came) == 1 and gone[0]["q0"] == came[0]["q1"]:
            e["text"] = [f"{name(gone[0]['loc'])} → {name(came[0]['loc'])}, {val(came[0]['q1'], came[0]['l1'])}"]
            e["delta"] = ""
        else:
            e["text"] = [f"{name(d['loc'])}: {'—' if d['q0'] is None else val(d['q0'], d['l0'])} → "
                         f"{'—' if d['q1'] is None else val(d['q1'], d['l1'])}" for d in ds]
            n = sum((d["q1"] or 0) - (d["q0"] or 0) for d in ds) if ex else 0
            e["delta"] = f"+{n}" if n > 0 else f"−{-n}" if n < 0 else ""
        out.append(e)
    return out


@router.get("/history")
def page(request: Request):
    with db.tx() as c:
        rows = entries(c)
    return web.render(request, "history.html", rows=rows, nav="settings")


@router.post("/history/{hid}/undo")
def undo(request: Request, hid: int, f=Depends(web.form)):
    back = web.safe_next(web.s(f, "back"))
    with db.tx() as c:
        r = web.need(c.execute("SELECT h.* FROM stock_log h JOIN parts p ON p.id=h.part_id WHERE h.id=? AND p.deleted=''", (hid,)).fetchone())
        if not r["undone"]:
            revert(c, r)
    return web.go(request, back, "Зміну скасовано.")


@router.post("/history/{hid}/note")
def note(request: Request, hid: int, f=Depends(web.form)):
    with db.tx() as c:
        c.execute("UPDATE stock_log SET note=? WHERE id=?", (web.s(f, "note", 200), hid))
    return web.go(request, web.safe_next(web.s(f, "back")), "Примітку збережено.")
