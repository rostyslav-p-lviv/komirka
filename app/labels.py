"""PDF: одна етикетка на сторінку. Крок 0,125 мм = 1 точка друку на 203 dpi (Zebra GC420d)."""
import io

import segno
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from . import config, db, locations, web

router = APIRouter()
DOT = 0.125
pdfmetrics.registerFont(TTFont("Lab", config.APP_DIR / "fonts/DejaVuSansCondensed.ttf"))
pdfmetrics.registerFont(TTFont("LabB", config.APP_DIR / "fonts/DejaVuSansCondensed-Bold.ttf"))


def fit(text, font, size, width, least):
    while size > least and pdfmetrics.stringWidth(text, font, size) > width:
        size -= 0.25
    return size


def cut(text, font, size, width):
    if pdfmetrics.stringWidth(text, font, size) <= width:
        return text
    while text and pdfmetrics.stringWidth(text + "…", font, size) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def wrap(text, font, size, width, lines):
    out, cur = [], ""
    for w in text.split():
        t = f"{cur} {w}".strip()
        if cur and pdfmetrics.stringWidth(t, font, size) > width:
            out.append(cur)
            cur = w
        else:
            cur = t
    out.append(cur)
    if len(out) > lines:
        out = out[:lines - 1] + [" ".join(out[lines - 1:])]
    return [cut(x, font, size, width) for x in out if x]


def build(items, base, w=40, h=26):
    """items: [{id, code, name, path}] → bytes PDF."""
    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=(w * mm, h * mm))
    cv.setTitle("Етикетки Комірка")
    m = 1.5
    strip = 5.0
    for it in items:
        qr = segno.make(f"{base}/l/{it['id']}", error="m", micro=False)
        mat = list(qr.matrix)
        n = len(mat)
        room = min(h - strip - 2 * m + 0.6, w * 0.5)
        dots = max(2, int(room / DOT / n))
        mod = dots * DOT
        size = n * mod
        x0, y0 = 2.0, h - m - size
        cv.setFillGray(0)
        for r, row in enumerate(mat):
            k = 0
            while k < n:
                if row[k]:
                    e = k
                    while e < n and row[e]:
                        e += 1
                    cv.rect((x0 + k * mod) * mm, (y0 + (n - 1 - r) * mod) * mm, (e - k) * mod * mm, mod * mm, 0, 1)
                    k = e
                else:
                    k += 1
        tx = x0 + size + 4 * mod
        tw = (w - m - tx) * mm
        short = it["code"].rsplit("-", 1)[-1]
        fs = fit(short, "LabB", 25, tw, 8)
        y = (h - m) * mm - fs * 0.76
        cv.setFont("LabB", fs)
        cv.drawString(tx * mm, y, short)
        ns = 7
        y -= 4
        for line in wrap(it["name"], "LabB", ns, tw, 2):
            y -= ns * 1.15
            if y < (strip + 1) * mm:
                break
            cv.setFont("LabB", ns)
            cv.drawString(tx * mm, y, line)
        y -= 1.5
        room = int((y - (strip + 0.6) * mm) / (5.75 * 1.2))  # скільки рядків ще вміститься над кодом
        for line in wrap(it["path"], "Lab", 5.75, tw, min(room, 3)) if room > 0 else ():
            y -= 5.75 * 1.2
            if y < (strip + 0.6) * mm:
                break
            cv.setFont("Lab", 5.75)
            cv.drawString(tx * mm, y, line)
        full_w = (w - 2 * m - 0.5) * mm
        cs = fit(it["code"], "LabB", 10.5, full_w, 5)
        cv.setFont("LabB", cs)
        cv.drawString(x0 * mm, 1.75 * mm, cut(it["code"], "LabB", cs, full_w))
        cv.showPage()
    cv.save()
    return buf.getvalue()


def base_url(request, st):
    return (st["base_url"] or f"{request.url.scheme}://{request.url.netloc}").rstrip("/")


@router.get("/labels")
def page(request: Request, loc: int | None = None):
    with db.tx() as c:
        t = locations.tree(c)
        st = db.settings(c)
        pre = set(locations.descendants(c, loc)) if loc else set()
    return web.render(request, "labels.html", tree=t, pre=pre, base=base_url(request, st), saved=bool(st["base_url"]),
                      w=st["label_w"], h=st["label_h"], nav="labels")


@router.post("/labels.pdf")
def pdf(request: Request, f=Depends(web.form)):
    ids = {web.i(x) for x in f.getlist("id")}
    copies = web.i(f.get("copies"), 1, 1, 20)
    with db.tx() as c:
        st = db.settings(c)
        items = []
        for x in locations.tree(c):
            if x["id"] in ids:
                p = x["path"]
                if x["kind"] == "cell":  # код комірки й так великий, тож показуємо назву органайзера
                    p = p[:-1]
                items.append({"id": x["id"], "code": x["code"], "name": p[-1], "path": " / ".join(p[:-1])})
    if not items:
        return web.go(request, "/labels", "Познач хоча б одне місце.", "err")
    items = [x for x in items for _ in range(copies)]
    data = build(items, base_url(request, st), float(st["label_w"]), float(st["label_h"]))
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="etyketky-{len(items)}.pdf"'})
