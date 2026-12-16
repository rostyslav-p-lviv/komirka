"""Фонові потоки: черга ШІ та розклад резервних копій."""
import json
import logging
import threading
import time

from . import ai, config, db, files, parts

log = logging.getLogger("komirka")
wake = threading.Event()
stop = threading.Event()
pause_until = 0.0
MAX_ATTEMPTS = 6
ITEM_GAP = 12  # секунд між позиціями списку, щоб не впертися в безкоштовний ліміт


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
        items, who = ai.ask(st, ai.LIST + d["input"], check=ai.clean_list)
        return data, who, items
    card, who = ai.ask(st, ai.card_prompt(cats, d["input"], bool(image)), image, ai.clean_card)
    return {**data, "card": card}, who, None


def step():
    """Один крок черги. Повертає True, якщо була робота."""
    global pause_until
    if pause_left():
        return False
    with db.tx() as c:
        d = c.execute("SELECT * FROM drafts WHERE status='queued' ORDER BY kind='item', id LIMIT 1").fetchone()
        if not d:
            return False
        c.execute("UPDATE drafts SET status='working' WHERE id=?", (d["id"],))
        st, cats = db.settings(c), parts.categories(c)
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
                for k in kids:
                    c.execute("INSERT INTO drafts(kind,input,location_id,data) VALUES('item',?,?,?)",
                              (k["original"] or k["name"], d["location_id"],
                               json.dumps({"buy": k["buy"], "card": {"name": k["name"]}}, ensure_ascii=False)))
        else:
            c.execute(f"UPDATE drafts SET {','.join(k + '=?' for k in up)} WHERE id=?", (*up.values(), d["id"]))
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
