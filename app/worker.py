"""Фонові потоки: черга ШІ та розклад резервних копій."""
import json
import logging
import threading
import time

from . import ai, config, db, files, parts, shop

log = logging.getLogger("komirka")
wake = threading.Event()
stop = threading.Event()
pause_until = 0.0
MAX_ATTEMPTS = 6
ITEM_GAP = 12  # секунд між позиціями списку, щоб не впертися в безкоштовний ліміт


# Що саме робиться зараз: для екрана прогресу. Лише в пам'яті, після перезапуску черга почне крок спочатку.
_now = {"id": None, "stage": "", "note": "", "since": 0.0}
_done = 0  # скільки чернеток оброблено, відколи черга востаннє була порожня


def stage(text, note=""):
    _now.update(stage=text, note=note)


def progress():
    n = dict(_now)
    return {"id": n["id"], "stage": n["stage"], "note": n["note"],
            "seconds": int(time.time() - n["since"]) if n["id"] else 0, "done": _done}


def asking(what):
    def tell(label, err):
        stage(f"{what} ({label.replace('Gemini gemini-', 'Gemini ')})", f"{err} Пробую наступну модель." if err else "")
    return tell


def pause_left():
    return max(0, int(pause_until - time.time()))


def process(d, st, cats):
    """Обробляє одну чернетку, повертає (data, provider, children)."""
    data = json.loads(d["data"])
    image = None
    if d["photo"]:
        from io import BytesIO
        from PIL import Image
        im = Image.open(config.FILES / d["photo"]).convert("RGB")
        im.thumbnail((1600, 1600))
        b = BytesIO()
        im.save(b, "JPEG", quality=88)
        image = b.getvalue()
    if d["kind"] == "list":
        stage("Готую скріншоти" if data.get("shots") else "Готую текст")
        shots = [t for x in data.get("shots", []) for t in files.shot_tiles(x)]
        items, who = ai.ask(st, ai.list_prompt(d["input"], bool(shots)), shots, ai.clean_list,
                            asking("ШІ читає замовлення"))
        return data, who, items
    site, page, note = data.get("site", ""), None, ""
    ims = [image] if image else ()
    query, card = d["input"], None
    if site and image and not shop.is_page(site):  # на фото ще треба прочитати маркування, щоб було що шукати
        card, who = ai.ask(st, ai.card_prompt(cats, d["input"], True), ims, ai.clean_card, asking("ШІ розпізнає фото"))
        query = card["marking"] or card["name"]
    if site:
        stage(f"Шукаю товар на {shop.host(site)}")
        try:
            page = shop.find(site, query)
        except shop.ShopError as e:
            note = str(e)
        except Exception as e:  # чужа сторінка може бути якою завгодно: це не привід втрачати чернетку
            log.exception("Сайт %s", site)
            note = f"Сторінку на {shop.host(site)} прочитати не вдалося ({type(e).__name__})."
    if page or card is None:
        if not (page or d["input"] or image):
            raise ai.AIError(note + " Вкажи назву деталі.")
        card, who = ai.ask(st, ai.card_prompt(cats, d["input"], bool(image), page), ims, ai.clean_card,
                           asking("ШІ заповнює картку"))
    if page and not card["page_match"]:
        note, page = f"На сайті {shop.host(site)} знайшлася інша деталь, тому сторінку не використано.", None
    old = (data.pop("source", None) or {}).get("url")
    data.pop("site_note", None)
    if page:
        data["source"] = {"url": page["url"], "title": page["title"]}
    elif note:
        data["site_note"] = note
    if site and not d["part_id"]:  # де замовляли, вже відомо: підставляємо в покупку
        b = data["buy"] = data.get("buy") or {"qty": None, "price": None, "price_for": "total", "currency": "UAH",
                                              "seller": "", "date": "", "url": ""}
        b["seller"] = b["seller"] or shop.host(site)
        if page and b["url"] in ("", old):
            b["url"] = page["url"]
        elif b["url"] and b["url"] == old:
            b["url"] = ""
    return {**data, "card": card}, who, None


def step():
    """Один крок черги. Повертає True, якщо була робота."""
    global pause_until, _done
    if pause_left():
        return False
    with db.tx() as c:
        d = c.execute("SELECT * FROM drafts WHERE status='queued' ORDER BY kind='item', id LIMIT 1").fetchone()
        if not d:
            _done = 0
            return False
        c.execute("UPDATE drafts SET status='working' WHERE id=?", (d["id"],))
        st, cats = db.settings(c), parts.categories(c)
    _now.update(id=d["id"], stage="Починаю", note="", since=time.time())
    up = {"status": "ready", "error": ""}
    kids = None
    try:
        data, who, kids = process(d, st, cats)
        up.update(data=json.dumps(data, ensure_ascii=False), provider=who)
    except ai.RateLimited as e:
        n = d["attempts"] + 1
        pause_until = time.time() + e.wait * (1 if n < 3 else 3)
        up = {"status": "queued" if n < MAX_ATTEMPTS else "error", "attempts": n, "error": str(e)}
    except ai.AIError as e:
        up = {"status": "error", "error": str(e)}
    except Exception as e:
        log.exception("Помилка чернетки %s", d["id"])
        up = {"status": "error", "error": f"Внутрішня помилка: {type(e).__name__}"}
    with db.tx() as c:
        if kids is not None:
            # список міг бути видалений, поки ШІ працював
            if c.execute("DELETE FROM drafts WHERE id=?", (d["id"],)).rowcount:
                site = json.loads(d["data"]).get("site", "")
                if len(kids) > 1:  # одна сторінка товару не підходить для кількох товарів
                    site = shop.only_host(site)
                for k in kids:
                    c.execute("INSERT INTO drafts(kind,input,location_id,data) VALUES('item',?,?,?)",
                              (k["original"] or k["name"], d["location_id"],
                               json.dumps({"buy": k["buy"], "card": {"name": k["name"]}, **({"site": site} if site else {})}, ensure_ascii=False)))
        else:
            c.execute(f"UPDATE drafts SET {','.join(k + '=?' for k in up)} WHERE id=?", (*up.values(), d["id"]))
    _now.update(id=None, stage="", note="")
    if kids is None and up["status"] != "queued":
        _done += 1
    if kids is not None:  # скріншоти більше не потрібні, на них можуть бути особисті дані
        for x in files.of_draft(d):
            files.remove(x)
    if d["kind"] == "item":
        stop.wait(0 if not any(x[0].startswith("Gemini") for x in ai.chain(st)) else ITEM_GAP)
    return True


def ai_loop():
    while not stop.is_set():
        try:
            if step():
                continue
        except Exception:
            log.exception("Черга ШІ")
            stop.wait(5)
        wake.wait(min(5, pause_left() or 5))
        wake.clear()


def backup_loop():
    from . import backup
    while not stop.wait(30):
        try:
            backup.scheduled()
        except Exception:
            log.exception("Розклад копій")


def start():
    stop.clear()
    for f in (ai_loop, backup_loop):
        threading.Thread(target=f, daemon=True, name=f.__name__).start()
