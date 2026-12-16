"""Фонові потоки: паралельна черга ШІ, оновлення списків моделей, розклад резервних копій."""
import json
import logging
import threading
import time

from . import ai, config, db, files, llm, parts, shop

log = logging.getLogger("komirka")
wake = threading.Event()
stop = threading.Event()
MAX_ATTEMPTS = 6
MAX_PARALLEL = 8  # насправді стільки, скільки підключено вільних сервісів

# Що саме робиться зараз: для екрана прогресу. Лише в пам'яті, після перезапуску черга почне крок спочатку.
_jobs: dict[int, dict] = {}
_done = 0  # скільки чернеток оброблено, відколи черга востаннє була порожня
_lock = threading.Lock()
_me = threading.local()


def stage(text, note=""):
    j = _jobs.get(getattr(_me, "id", None))
    if j:
        j.update(stage=text, note=note)


def progress():
    with _lock:
        js = [{"id": i, "stage": j["stage"], "note": j["note"], "seconds": int(time.time() - j["since"])} for i, j in _jobs.items()]
        return {"jobs": js, "done": _done}


def asking(what):
    def tell(label, err):
        stage(f"{what} ({label})", f"{err} Пробую інший ШІ." if err else "")
    tell.idle = lambda err: stage("Чекаю на вільний ШІ", err)
    return tell


def needs(d):
    """Скільки зображень треба показати ШІ для цієї чернетки."""
    if d["kind"] == "list":
        return sum(files.shot_count(x) for x in json.loads(d["data"]).get("shots", []))
    return 1 if d["photo"] else 0


ORDER = "SELECT * FROM drafts WHERE status='queued' ORDER BY kind='tidy', kind='item', id"


def pause_left():
    """Секунд до поновлення лімітів, якщо наразі нікому працювати."""
    with db.tx() as c:
        st, rows = db.settings(c), c.execute(ORDER + " LIMIT 10").fetchall()
    ws = [w for w in (llm.pool.wait_left(st, needs(d)) for d in rows) if w is not None]
    return int(min(ws)) if ws else 0


def process(d, job, cats):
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
        items, who = job.ask(ai.list_prompt(d["input"], bool(shots)), shots, ai.clean_list,
                             asking("ШІ читає замовлення"), best=True)
        return data, who, items
    if d["kind"] == "tidy":
        from .tidy import rows_for
        with db.tx() as c:
            rows = rows_for(c, data["ids"])
        if not rows:
            return {**data, "sugg": []}, "", None
        sugg, who = job.ask(ai.tidy_prompt(cats, rows), (), ai.clean_tidy(rows, cats), asking("ШІ впорядковує назви"))
        return {**data, "sugg": sugg}, who, None
    site, page, note = data.get("site", ""), None, ""
    ims = [image] if image else ()
    query, card = d["input"], None
    if site and image and not shop.is_page(site):  # на фото ще треба прочитати маркування, щоб було що шукати
        card, who = job.ask(ai.card_prompt(cats, d["input"], True), ims, ai.clean_card, asking("ШІ розпізнає фото"))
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
        card, who = job.ask(ai.card_prompt(cats, d["input"], bool(image), page), ims, ai.clean_card,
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


def claim():
    """Бере з черги першу чернетку, для якої є вільний сервіс. Повертає (чернетка, Job, категорії) або None."""
    global _done
    with _lock:
        if len(_jobs) >= MAX_PARALLEL:
            return None
        with db.tx() as c:
            st, rows = db.settings(c), c.execute(ORDER + " LIMIT 30").fetchall()
        if not rows:
            if not _jobs:
                _done = 0
            return None
        for d in rows:
            n = needs(d)
            slot = llm.pool.reserve(st, n, best=d["kind"] == "list")
            # якщо впоратися нікому взагалі, теж беремо: обробка одразу пояснить, чого бракує
            if not slot and llm.pool.wait_left(st, n) is not None:
                continue
            with db.tx() as c:
                got = c.execute("UPDATE drafts SET status='working' WHERE id=? AND status='queued'", (d["id"],)).rowcount
                cats = parts.categories(c)
            if not got:
                if slot:
                    llm.pool.release(slot[0])
                continue
            _jobs[d["id"]] = {"stage": "Починаю", "note": "", "since": time.time()}
            return d, llm.Job(st, slot), cats
    return None


def run(d, job, cats):
    global _done
    _me.id = d["id"]
    up, kids = {"status": "ready", "error": ""}, None
    try:
        try:
            data, who, kids = process(d, job, cats)
            up.update(data=json.dumps(data, ensure_ascii=False), provider=who)
        except llm.RateLimited as e:
            n = d["attempts"] + 1
            up = {"status": "queued" if n < MAX_ATTEMPTS else "error", "attempts": n, "error": str(e)}
        except llm.AIError as e:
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
                                   json.dumps({"buy": k["buy"], "card": {"name": k["name"]}, **({"site": site} if site else {})},
                                              ensure_ascii=False)))
            else:
                c.execute(f"UPDATE drafts SET {','.join(k + '=?' for k in up)} WHERE id=?", (*up.values(), d["id"]))
        if kids is not None:  # скріншоти більше не потрібні, на них можуть бути особисті дані
            for x in files.of_draft(d):
                files.remove(x)
    finally:
        job.close()
        with _lock:
            _jobs.pop(d["id"], None)
            if kids is None and up["status"] != "queued":
                _done += 1
        wake.set()


def step():
    """Один крок черги в поточному потоці. Повертає True, якщо була робота."""
    got = claim()
    if got:
        run(*got)
    return bool(got)


def ai_loop():
    while not stop.is_set():
        try:
            got = claim()
            if got:
                threading.Thread(target=run, args=got, daemon=True, name=f"draft-{got[0]['id']}").start()
                continue
            with db.tx() as c:
                waiting = c.execute("SELECT 1 FROM drafts WHERE status='queued' LIMIT 1").fetchone()
        except Exception:
            log.exception("Черга ШІ")
            waiting = None
        wake.wait(1 if waiting else 10)
        wake.clear()


def models_loop():
    while not stop.is_set():
        try:
            llm.refresh_due()
        except Exception:
            log.exception("Оновлення моделей")
        stop.wait(60)


def backup_loop():
    from . import backup, bulk
    while not stop.wait(30):
        try:
            backup.scheduled()
            bulk.purge()
        except Exception:
            log.exception("Розклад копій")


def start():
    stop.clear()
    for f in (ai_loop, models_loop, backup_loop):
        threading.Thread(target=f, daemon=True, name=f.__name__).start()
