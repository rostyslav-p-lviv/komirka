import io
import json
import os
import re
import tempfile
import zipfile

os.environ["KOMIRKA_DATA"] = tempfile.mkdtemp()

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import auth, backup, config, db, llm, main, quota, search, shop, worker

worker.start = lambda: None  # у тестах чергу крутимо вручну
import dataclasses
import threading
import time

llm.PROVIDERS.update({k: dataclasses.replace(v, gap=0) for k, v in llm.PROVIDERS.items()})
CARD = {"name": "Датчик BME280", "marking": "BME280", "category": "Датчики", "package": "модуль", "description": "Тиск, вологість.",
        "params": [{"name": "Напруга живлення", "value": "1.8-5 В"}, {"name": "Інтерфейс", "value": "I2C, SPI"}],
        "pins": [{"pin": "VIN", "func": "Живлення", "note": ""}], "tags": ["датчик"], "warnings": ["Є версії лише на 3.3 В"]}


@pytest.fixture(scope="session")
def raw():
    with TestClient(main.app, base_url="http://box:8080") as c:
        with db.tx() as d:
            auth.set_password(d, "секретний-пароль")
        yield c


@pytest.fixture
def cl(raw):
    auth._fails.clear()
    llm.pool.clear()
    llm.stale.clear()
    with db.tx() as c:
        c.execute("DELETE FROM ai_usage")
        c.execute("DELETE FROM ai_quota")
    quota.forget()
    raw.cookies.clear()
    assert raw.post("/login", data={"password": "секретний-пароль"}, follow_redirects=False).status_code == 303
    with db.tx() as c:  # чернетки попередніх тестів не мають впливати
        c.execute("DELETE FROM drafts")
    return raw


def png(color="red"):
    b = io.BytesIO()
    Image.new("RGB", (900, 600), color).save(b, "PNG")
    return b.getvalue()


def one(sql, *a):
    with db.tx() as c:
        return c.execute(sql, a).fetchone()


def part(cl, **kw):
    d = {"name": "Деталь", "qty_mode": "exact", "stock_loc": "", "stock_qty": "3", "stock_level": "many", **kw}
    r = cl.post("/parts/new", data=d, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_auth_wall(raw):
    raw.cookies.clear()
    for p in ("/", "/parts/1", "/backup", "/files/" + "a" * 32 + ".jpg", "/settings"):
        r = raw.get(p, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), p
    for p in ("/parts/new", "/backup/download", "/backup/restore", "/settings/ai", "/stock/1", "/labels.pdf"):
        assert raw.post(p, follow_redirects=False).status_code == 401, p
    assert raw.get("/healthz").text == "ok"


def test_login_limit_and_next(raw):
    auth._fails.clear()
    raw.cookies.clear()
    r = raw.post("/login", data={"password": "секретний-пароль", "next": "//evil.com"}, follow_redirects=False)
    assert r.headers["location"] == "/"
    raw.cookies.clear()
    codes = [raw.post("/login", data={"password": "x"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    assert raw.post("/login", data={"password": "секретний-пароль"}).status_code == 429
    auth._fails.clear()


def test_csrf(cl):
    assert cl.post("/locations", data={"kind": "room"}, headers={"origin": "http://evil.com"}).status_code == 403
    assert cl.post("/locations", data={"kind": "room"}, headers={"sec-fetch-site": "cross-site"}).status_code == 403


def test_locations(cl):
    cl.post("/locations", data={"kind": "room", "name": "Майстерня"})
    room = one("SELECT * FROM locations WHERE name='Майстерня'")
    cl.post("/locations", data={"kind": "shelf", "parent_id": room["id"], "name": "Полиця", "count": 3})
    sh = one("SELECT * FROM locations WHERE name='Полиця 2'")
    assert sh["code"] == f"{room['code']}-S2"
    cl.post("/locations", data={"kind": "organizer", "parent_id": sh["id"], "name": "Орг", "divide": 1, "rows": 3, "cols": 4})
    org = one("SELECT * FROM locations WHERE name='Орг'")
    assert one("SELECT count(*) FROM locations WHERE parent_id=?", org["id"])[0] == 12
    cell = one("SELECT * FROM locations WHERE parent_id=? AND name='C4'", org["id"])
    pid = part(cl, name="У комірці", stock_loc=cell["id"])
    r = cl.post(f"/l/{org['id']}", data={"name": "Орг", "code": org["code"], "divide": 1, "rows": 2, "cols": 4, "parent_id": sh["id"]})
    assert "Не зменшено" in r.text
    cl.post(f"/l/{org['id']}", data={"name": "Орг", "code": "МК9", "divide": 1, "rows": 3, "cols": 5, "parent_id": sh["id"]})
    assert one("SELECT code FROM locations WHERE id=?", cell["id"])[0] == "MK9-C4"
    assert cl.get("/?q=мк9-с4", follow_redirects=False).headers["location"] == f"/l/{cell['id']}"
    assert "самого" in cl.post(f"/l/{room['id']}", data={"name": "М", "code": room["code"], "parent_id": sh["id"]}).text
    assert "не порожні" in cl.post(f"/l/{room['id']}/delete").text
    for u in ("/locations", f"/l/{room['id']}", f"/l/{org['id']}", f"/l/{cell['id']}", f"/labels?loc={org['id']}"):
        assert cl.get(u).status_code == 200
    cl.post(f"/parts/{pid}/delete")
    cl.post(f"/l/{room['id']}/delete")
    assert not one("SELECT 1 FROM locations WHERE id=?", cell["id"])


def test_organizer_without_cells(cl):
    cl.post("/locations", data={"kind": "organizer", "name": "Разом", "rows": 5, "cols": 8})
    o = one("SELECT * FROM locations WHERE name='Разом'")
    kids = lambda: one("SELECT count(*) FROM locations WHERE parent_id=?", o["id"])[0]
    assert o["cols"] is None and kids() == 0
    a, b = part(cl, name="Гвинт", stock_loc=o["id"], stock_qty=2), part(cl, name="Гайка", stock_loc=o["id"])
    assert "Гвинт" in cl.get(f"/l/{o['id']}").text and 'class="drawers"' not in cl.get(f"/l/{o['id']}").text
    ed = {"name": "Разом", "code": o["code"]}
    cl.post(f"/l/{o['id']}", data={**ed, "divide": 1, "rows": 2, "cols": 2})
    t = cl.get(f"/l/{o['id']}").text
    assert kids() == 4 and 'class="drawers"' in t and "Гвинт" in t
    c1, c2 = [r[0] for r in db.connect().execute("SELECT id FROM locations WHERE parent_id=? ORDER BY id LIMIT 2", (o["id"],))]
    with db.tx() as c:
        c.execute("INSERT INTO stock(part_id,location_id,qty,level) VALUES(?,?,5,'few'),(?,?,1,'many')", (a, c1, a, c2))
        c.execute("UPDATE stock SET location_id=? WHERE part_id=?", (c2, b))
        c.execute("INSERT INTO drafts(kind,status,location_id) VALUES('name','error',?)", (c1,))
    cl.post(f"/l/{o['id']}", data=ed)
    rows = [tuple(r) for r in db.connect().execute("SELECT location_id,qty,level FROM stock WHERE part_id=?", (a,))]
    assert kids() == 0 and rows == [(o["id"], 8, "many")]
    assert one("SELECT location_id,qty FROM stock WHERE part_id=?", b)[0] == o["id"]
    assert one("SELECT location_id FROM drafts WHERE status='error'")[0] == o["id"]
    with db.tx() as c:
        c.execute("DELETE FROM drafts WHERE status='error'")


@pytest.mark.parametrize("q,text,hit", [
    ("10к 0805", "Резистор | 0805 | Опір 10 кОм", 1), ("10k", "Резистор 10кОм", 1), ("10к", "Резистор 110 кОм", 0),
    ("10к", "Резистор 510кОм", 0), ("датчики температури", "Датчик температури DS18B20", 1),
    ("3.3 В", "Напруга живлення 1.8–5 В", 1), ("3,3в", "живлення 3.3V", 1), ("12 В", "живлення 1.8-5 В", 0),
    ("i2c 3.3в", "Інтерфейс I2C | 3.3 В - 5 В", 1), ("bme280", "BME280", 1), ("280", "BME280", 1),
    ("100нф", "Ємність 100 nF", 1), ("4,7 мкФ", "Ємність 4.7uF", 1), ("резистор", "Резистори | 1 кОм", 1), ("esp32", "ESP32-C3", 1)])
def test_search(q, text, hit):
    assert search.matcher(q)(search.norm(text)) == bool(hit)


def test_part_lifecycle(cl):
    r = cl.post("/parts/new", data={"name": "<script>x</script> ESP32", "category_id": "2", "qty_mode": "exact",
        "param_name": ["Чип", "Порожній"], "param_value": ["ESP32-C3", ""], "pin": ["GPIO8"], "pin_func": ["LED"], "pin_note": [""],
        "stock_loc": "", "stock_qty": "5", "stock_level": "many", "tags": "Wi-Fi, esp, esp", "links": "https://a.com/x javascript:alert(1)",
        "protocol": "Wi-Fi", "firmware": "ESPHome", "condition": "used", "installed_at": "Кухня",
        "buy_date": "2026-11-02", "buy_seller": "AliExpress", "buy_qty": "5", "buy_price": "1 250,50", "buy_price_for": "total", "buy_currency": "UAH"},
        files=[("photo", ("a.png", png(), "image/png")), ("pinout", ("b.png", png("blue"), "image/png")),
               ("datasheet", ("d.pdf", b"%PDF-1.4 x", "application/pdf"))], follow_redirects=False)
    assert r.status_code == 303, r.text
    u = r.headers["location"]
    pid = int(u.rsplit("/", 1)[1])
    t = cl.get(u).text
    assert "<script>x" not in t and "javascript:" not in t
    for s in ("250,10 UAH", "02.11.2026", "AliExpress", "GPIO8", "ESPHome", "Кухня", "б/в", "d.pdf"):
        assert s in t, s
    assert "Порожній" not in t
    for f in re.findall(r'/files/[^"]+', t):
        r = cl.get(f)
        assert r.status_code == 200 and r.headers["x-content-type-options"] == "nosniff"
    cl.post(f"/parts/{pid}/purchases", data={"date": "2026-12-01", "seller": "Магазин", "qty": "2", "price": "300", "price_for": "unit",
            "currency": "UAH", "add_to": one("SELECT id FROM stock WHERE part_id=?", pid)[0]})
    t = cl.get(u).text
    assert "Найдешевше: 250,10 UAH" in t and "Востаннє: 300,00 UAH" in t and "600,00 UAH" in t
    sid, q = one("SELECT id,qty FROM stock WHERE part_id=?", pid)
    assert q == 7
    assert cl.post(f"/stock/{sid}", json={"delta": -10}).json()["qty"] == 0
    assert cl.post(f"/stock/{sid}", json={"delta": "x"}).status_code == 400
    assert cl.post(f"/stock/{sid}", json=[1]).status_code == 400
    assert "ESP32" in cl.get("/?q=aliexpress").text and "ESP32" in cl.get("/?state=low").text
    fid, stored = one("SELECT id,stored FROM files WHERE part_id=? AND kind='photo'", pid)
    r = cl.post(f"/parts/{pid}/edit", data={"name": "ESP32", "qty_mode": "approx", "drop_file": fid, "stock_loc": "", "stock_qty": "0", "stock_level": "few"})
    assert r.status_code == 200 and not (config.FILES / stored).exists()
    assert one("SELECT count(*) FROM purchases WHERE part_id=?", pid)[0] == 2
    left = [x[0] for x in db.connect().execute("SELECT stored FROM files WHERE part_id=?", (pid,))]
    cl.post(f"/parts/{pid}/delete")
    cl.post("/trash", data={"id": pid, "act": "erase"})
    assert left and not any((config.FILES / x).exists() for x in left)


def test_form_via_fetch(cl):
    r = cl.post("/parts/new", data={"name": "Через fetch"}, headers={"x-form": "1"}, follow_redirects=False)
    assert r.status_code == 200 and "Деталь збережено" in cl.get(r.json()["url"]).text


def test_bad_upload_rolls_back(cl):
    n, f = one("SELECT count(*) FROM parts")[0], len(list(config.FILES.iterdir()))
    r = cl.post("/parts/new", data={"name": "Погана"}, files=[("photo", ("a.png", png(), "image/png")), ("pinout", ("b.png", b"<svg/>", "image/png"))])
    assert r.status_code == 400 and "зображення" in r.json()["error"]
    assert one("SELECT count(*) FROM parts")[0] == n and len(list(config.FILES.iterdir())) == f
    assert cl.get("/files/..%2fkomirka.db").status_code == 404


def mock(monkeypatch, fn):
    calls = []

    def h(req):
        calls.append(req)
        return fn(req)
    monkeypatch.setattr(llm, "client", lambda *a: httpx.Client(transport=httpx.MockTransport(h)))
    return calls


gem = lambda o: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "думаю", "thought": True}, {"text": json.dumps(o, ensure_ascii=False)}]}}]})


def keys(**kw):
    with db.tx() as c:
        db.set_settings(c, **{f"{p}_key": "" for p in db.AI}, **{f"{p}_list": "" for p in db.AI})
        db.set_settings(c, **{"gemini_key": "G", "cloudflare_account": "", "custom_base": "", **kw})


def drain():
    while worker.step():
        pass


def test_ai_name_and_save(cl, monkeypatch):
    keys()
    calls = mock(monkeypatch, lambda r: gem(CARD))
    u = cl.post("/add", data={"kind": "name", "names": "BME280"}, follow_redirects=False).headers["location"]
    assert "Заповнюю" in cl.get(u).text
    drain()
    assert calls[0].headers["x-goog-api-key"] == "G" and "key=" not in str(calls[0].url)
    t = cl.get(u).text
    assert "1.8-5 В" in t and "Є версії лише на 3.3 В" in t and "Звір із datasheet" in t
    did = u.rsplit("/", 1)[1]
    pid = part(cl, name="Датчик BME280", marking="BME280", draft_id=did)
    assert not one("SELECT 1 FROM drafts WHERE id=?", did)
    # доповнення наявної картки не затирає введене
    u = cl.post(f"/parts/{pid}/refill", follow_redirects=False).headers["location"]
    drain()
    t = cl.get(u).text
    assert f'action="/parts/{pid}/edit"' in t and "VIN" in t
    cl.post(u + "/delete")


def test_ai_photo(cl, monkeypatch):
    keys()
    calls = mock(monkeypatch, lambda r: gem(CARD))
    u = cl.post("/add", data={"kind": "photo"}, files=[("photos", ("a.png", png(), "image/png"))], follow_redirects=False).headers["location"]
    drain()
    assert json.loads(calls[0].content)["contents"][0]["parts"][0]["inline_data"]["mime_type"] == "image/jpeg"
    pid = part(cl, name="З фото", draft_id=u.rsplit("/", 1)[1], keep_photo="1")
    st = one("SELECT stored FROM files WHERE part_id=?", pid)[0]
    assert cl.get(f"/files/{st}").status_code == 200


def test_ai_list_fallback_and_merge(cl, monkeypatch):
    keys(openrouter_key="O")
    items = {"items": [{"name": "BME280", "original": "1PCS BME280", "qty": 2, "price": 120.4, "price_for": "total", "currency": "UAH",
                        "seller": "Ali", "date": "2026-12-01"}, {"name": "Роз'єм XT60", "qty": None, "price": None, "date": "вчора", "url": "javascript:1"}, "сміття"]}

    def h(r):
        if "googleapis" in r.url.host:
            return httpx.Response(429, json={"error": {"message": "Please retry in 20s"}})
        body = json.loads(r.content)["messages"][0]["content"]
        o = items if body.startswith("Нижче") else CARD
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ось:\n```json\n" + json.dumps(o, ensure_ascii=False) + "\n```"}}]})
    calls = mock(monkeypatch, h)
    cl.post("/add", data={"kind": "list", "text": "замовлення"})
    drain()
    assert sum("googleapis" in c.url.host for c in calls) == 3  # кожна модель Gemini по разу, далі вони на паузі
    t = cl.get("/drafts").text
    assert "120,40 UAH" in t and "Чекають перевірки" in t
    d = one("SELECT * FROM drafts WHERE kind='item' ORDER BY id")
    t = cl.get(f"/drafts/{d['id']}").text
    assert "Схоже, така деталь уже є" in t
    pid = int(re.search(rf"/drafts/{d['id']}/merge/(\d+)", t)[1])
    q = one("SELECT sum(qty) FROM stock WHERE part_id=?", pid)[0]
    cl.post(f"/drafts/{d['id']}/merge/{pid}")
    assert one("SELECT sum(qty) FROM stock WHERE part_id=?", pid)[0] == q + 2
    assert one("SELECT unit FROM purchases WHERE part_id=?", pid)[0] == pytest.approx(60.2)


def test_ai_order_screenshots(cl, monkeypatch):
    keys()
    items = {"items": [{"name": "MT3608", "original": "5PCS MT3608", "qty": 5, "price": 98, "price_for": "total", "currency": "UAH"}]}
    is_list = lambda r: "скріншоти сторінки замовлення" in json.loads(r.content)["contents"][0]["parts"][-1]["text"]
    calls = mock(monkeypatch, lambda r: gem(items if is_list(r) else CARD))
    b = io.BytesIO()
    Image.new("RGB", (1080, 7000), "white").save(b, "PNG")  # довгий скріншот із прокруткою
    before = set(config.FILES.iterdir())
    up = lambda n: [("shots", (f"{k}.png", b.getvalue() if k == 0 else png(), "image/png")) for k in range(n)]
    cl.post("/add", data={"kind": "list", "text": ""}, files=up(2))
    d = one("SELECT * FROM drafts WHERE kind='list'")
    shots = json.loads(d["data"])["shots"]
    assert len(shots) == 2 and "Розбираю замовлення" in cl.get(f"/drafts/{d['id']}").text
    z = zipfile.ZipFile(io.BytesIO(cl.post("/backup/download").content)).namelist()
    assert all(f"files/{x}" in z for x in shots)
    drain()
    parts = json.loads(calls[0].content)["contents"][0]["parts"]
    ims = [Image.open(io.BytesIO(__import__("base64").b64decode(p["inline_data"]["data"]))).size for p in parts[:-1]]
    assert ims[:5] == [(1080, 1600)] * 4 + [(1080, 1240)] and len(ims) == 6  # ширина збережена, текст читабельний
    assert set(config.FILES.iterdir()) == before  # скріншоти видалено
    k = one("SELECT * FROM drafts WHERE kind='item' ORDER BY id DESC")
    assert k["status"] == "ready" and json.loads(k["data"])["buy"]["price"] == 98
    cl.post(f"/drafts/{k['id']}/delete")
    # забагато, биті та порожні
    for f in (up(11), [("shots", ("a.png", b"x", "image/png"))], None):
        r = cl.post("/add", data={"kind": "list", "text": ""}, files=f)
        assert "flash err" in r.text
    assert set(config.FILES.iterdir()) == before and not one("SELECT 1 FROM drafts WHERE kind='list'")
    # помилка: можна повторити або видалити разом зі скріншотами
    mock(monkeypatch, lambda r: gem({"items": []}))
    cl.post("/add", data={"kind": "list"}, files=up(1))
    drain()
    d = one("SELECT id FROM drafts WHERE kind='list'")[0]
    t = cl.get(f"/drafts/{d}").text
    assert "Замовлення не розібрано" in t and "Спробувати ще раз" in t and "data-progress" not in t
    cl.post(f"/drafts/{d}/delete")
    assert set(config.FILES.iterdir()) == before


HOME = """<html><head><title>Крамниця</title></head><body><nav><a href="/c/dcdc">MT3608 та інші DC-DC</a></nav>
<form action="/index.php" method="get"><input type="hidden" name="route" value="product/search"><input type="text" name="search"></form>
<form action="/login" method="post"><input name="q"></form></body></html>"""
RESULTS = """<html><body><a href="/c/dcdc">MT3608 та інші DC-DC</a><a href="/korpus-mt3608"><img alt="Корпус для модуля MT3608 білий пластиковий"></a>
<a href="/mt3608"><img src=x alt=""></a><a href="/mt3608">Модуль MT3608</a><a href="/cart?add=MT3608">MT3608 купити</a>
<a href="https://evil.com/mt3608">MT3608</a><a href="/lm2596">LM2596</a></body></html>"""
PRODUCT = """<html><head><meta charset="windows-1251"><title>Модуль MT3608 підвищувальний</title>
<script type="application/ld+json">{"@type":"Product","name":"MT3608","sku":"77","offers":{"price":45}}</script></head>
<body><header>Кошик</header><script>var secret=1</script><h1>Модуль MT3608</h1><table><tr><td>Вхідна напруга</td><td>2-24 В</td></tr>
<tr><td>Вихідна напруга</td><td>5-28 В</td></tr></table>""" + "<p>Опис модуля для живлення.</p>" * 12 + "</body></html>"


@pytest.fixture
def store(monkeypatch):
    seen = []

    def h(r):
        seen.append(str(r.url))
        html = lambda t, enc="utf-8": httpx.Response(200, content=t.encode(enc), headers={"content-type": "text/html"})
        if r.url.host == "closed.ua":
            return httpx.Response(403)
        if r.url.host == "jump.ua":
            return httpx.Response(302, headers={"location": "http://192.168.0.1/admin"})
        return {"/": html(HOME), "/index.php": html(RESULTS if r.url.params.get("search") else ""),
                "/mt3608": html(PRODUCT, "windows-1251")}.get(r.url.path, httpx.Response(404))
    monkeypatch.setattr(shop, "client", lambda: httpx.Client(transport=httpx.MockTransport(h)))

    class S:
        @staticmethod
        def getaddrinfo(name, *a, **k):
            ip = name if name[0].isdigit() else "93.184.215.14"
            return [(0, 0, 0, "", (ip, 443))]
        SOCK_STREAM = 1
    monkeypatch.setattr(shop, "socket", S)
    shop._searches.clear()
    return seen


def test_shop_find(store):
    pg = shop.find("https://shop.ua/", "5PCS MT3608 DC-DC Step Up")
    assert pg["url"] == "https://shop.ua/mt3608" and "Вхідна напруга" in pg["text"] and "2-24 В" in pg["text"]
    assert "secret" not in pg["text"] and "Кошик" not in pg["text"] and "45" not in pg["text"]
    assert any("route=product%2Fsearch&search=MT3608" in u for u in store)
    assert not any("evil.com" in u or "cart" in u for u in store)
    assert shop.find("https://shop.ua/mt3608", "")["title"] == "Модуль MT3608 підвищувальний"
    for site, q, msg in (("https://shop.ua/", "BME280", "не знайдено"), ("https://closed.ua/", "MT3608", "не пускає"),
                         ("https://jump.ua/", "MT3608", "домашньої мережі")):
        with pytest.raises(shop.ShopError, match=msg):
            shop.find(site, q)


@pytest.mark.parametrize("v,out", [("Arduino.ua", "https://arduino.ua/"), ("https://www.a.com/x?id=1#z", "https://www.a.com/x?id=1"),
                                   ("", ""), ("крамниця.укр", "https://крамниця.укр/")])
def test_clean_site(v, out):
    assert shop.clean_site(v) == out


@pytest.mark.parametrize("v", ["192.168.0.1", "localhost", "ftp://a.com", "a.com:8080", "просто слова", "http://u:p@a.com", "http://[::1]/"])
def test_clean_site_bad(v):
    with pytest.raises(shop.ShopError):
        shop.clean_site(v)


def test_site_in_drafts(cl, monkeypatch, store):
    keys()
    card = {**CARD, "name": "Модуль MT3608", "marking": "MT3608", "page_match": True}
    items = {"items": [{"name": "MT3608", "qty": 5, "price": 98}, {"name": "BME280", "qty": 1, "seller": "Інший"}]}
    text = lambda r: json.loads(r.content)["contents"][0]["parts"][-1]["text"]
    calls = mock(monkeypatch, lambda r: gem(items if '"items"' in text(r) else card))
    add = lambda files=None, **kw: cl.post("/add", data=kw, files=files, follow_redirects=False).headers["location"]
    # за назвою
    u = add(kind="name", names="MT3608", site="shop.ua")
    drain()
    assert "головне джерело" in text(calls[-1]) and "2-24 В" in text(calls[-1])
    t = cl.get(u).text
    assert "Заповнено передусім зі сторінки" in t and 'value="https://shop.ua/mt3608"' in t and 'value="shop.ua"' in t
    assert 'value="shop.ua"' in cl.get("/add").text  # сайт запам'ятався
    # не знайдено: картка все одно є, з поясненням; повтор із точним посиланням
    u2 = add(kind="name", names="XT60", site="shop.ua")
    drain()
    assert "цю деталь не знайдено" in cl.get(u2).text
    cl.post(u2 + "/retry", data={"site": "https://shop.ua/mt3608"})
    drain()
    t = cl.get(u2).text
    assert "Заповнено передусім зі сторінки" in t and "не знайдено" not in t
    # лише посилання, без назви
    for kw in ({"names": "https://shop.ua/mt3608"}, {"names": "", "site": "https://shop.ua/mt3608"}):
        u3 = add(kind="name", **kw)
        drain()
        assert "Модуль MT3608" in cl.get(u3).text
        cl.post(u3 + "/delete")
    # сторінка про іншу деталь
    card["page_match"] = False
    cl.post(u2 + "/retry", data={"site": "shop.ua/mt3608"})
    drain()
    assert "інша деталь" in cl.get(u2).text
    card["page_match"] = True
    # фото: спершу читаємо маркування, тоді шукаємо
    n = len(calls)
    add(files=[("photos", ("a.png", png(), "image/png"))], kind="photo", site="shop.ua")
    drain()
    assert len(calls) == n + 2 and "2-24 В" in text(calls[-1]) and "2-24 В" not in text(calls[-2])
    # замовлення: сайт передається кожному товару, відомий продавець лишається
    add(kind="list", text="замовлення", site="https://shop.ua/order/55")
    drain()
    ks = [json.loads(r[0]) for r in db.connect().execute("SELECT data FROM drafts WHERE kind='item' ORDER BY id DESC LIMIT 2")][::-1]
    assert ks[0]["site"] == "https://shop.ua/" and ks[0]["buy"]["seller"] == "shop.ua" and ks[0]["source"]["url"].endswith("/mt3608")
    assert ks[1]["buy"]["seller"] == "Інший" and "site_note" in ks[1]
    # доповнення наявної картки
    pid = part(cl, name="Модуль", marking="MT3608")
    assert "Сайт вкажи як" in cl.post(f"/parts/{pid}/refill", data={"site": "???"}).text
    u5 = cl.post(f"/parts/{pid}/refill", data={"site": "shop.ua"}, follow_redirects=False).headers["location"]
    drain()
    assert "https://shop.ua/mt3608</textarea>" in cl.get(u5).text
    assert "Сайт вкажи як" in cl.post("/add", data={"kind": "name", "names": "a", "site": "192.168.0.1"}).text
    for d in db.connect().execute("SELECT id FROM drafts").fetchall():
        assert cl.get(f"/drafts/{d[0]}").status_code == 200
        cl.post(f"/drafts/{d[0]}/delete")
    assert cl.get("/drafts").status_code == 200


def test_progress(cl, monkeypatch):
    keys()
    seen = []

    def h(r):
        seen.append(cl.get("/api/drafts").json())
        return gem(CARD) if len(seen) > 1 else httpx.Response(500, text="x")
    mock(monkeypatch, h)
    cl.post("/add", data={"kind": "name", "names": "BME280\nLM2596\nMT3608"})
    assert "data-busy" in cl.get("/").text and "ai-pill" in cl.get("/locations").text
    drain()
    a, b, c = seen[0], seen[1], seen[2]
    assert a["busy"] == 3 and a["total"] == 3 and len(a["queue"]) == 2 and "ШІ заповнює картку (Gemini, gemini-4-hydrogen" in a["jobs"][0]["stage"]
    assert "код 500" in b["jobs"][0]["note"] and b["jobs"][0]["id"] == a["jobs"][0]["id"]  # видно перехід на іншу модель
    assert c["done"] == 1 and c["total"] == 3 and c["jobs"][0]["note"] == ""
    end = cl.get("/api/drafts").json()
    assert end["busy"] == 0 and end["jobs"] == [] and end["total"] == 0 and end["ready"] == 3
    assert "data-busy" not in cl.get("/").text
    wipe(cl)


def wipe(cl):
    for d in db.connect().execute("SELECT id FROM drafts").fetchall():
        cl.post(f"/drafts/{d[0]}/delete")


def test_parallel_different_providers(cl, monkeypatch):
    keys(groq_key="Q", sambanova_key="S", nvidia_key="N")
    now, peak, hosts, lock = [0], [0], set(), threading.Lock()

    def h(r):
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
            hosts.add(r.url.host)
        time.sleep(0.3)
        with lock:
            now[0] -= 1
        return gem(CARD) if "googleapis" in r.url.host else oai(CARD)
    mock(monkeypatch, h)
    cl.post("/add", data={"kind": "name", "names": "\n".join(f"Деталь {n}" for n in range(8))})
    t0 = time.time()
    while one("SELECT 1 FROM drafts WHERE status<>'ready'"):
        got = worker.claim()
        if got:
            threading.Thread(target=worker.run, args=got).start()
        else:
            time.sleep(0.02)
        assert time.time() - t0 < 8
    assert peak[0] == 4 and len(hosts) == 4  # по одному запиту на сервіс, чотири сервіси разом
    assert len({r[0] for r in db.connect().execute("SELECT provider FROM drafts")}) == 4
    time.sleep(0.1)
    assert not llm.pool.busy and not worker._jobs
    wipe(cl)


oai = lambda o, **kw: httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(o, ensure_ascii=False)}, **kw}]})


def test_vision_goes_only_to_seeing_models(cl, monkeypatch):
    keys(gemini_key="", groq_key="Q", cohere_key="C")
    calls = mock(monkeypatch, lambda r: httpx.Response(400, json={"error": {"message": "this model does not support image input"}})
                 if "groq" in r.url.host else oai(CARD))
    cl.post("/add", data={"kind": "photo"}, files=[("photos", ("a.png", png(), "image/png"))])
    drain()
    ms = [json.loads(c.content)["model"] for c in calls]
    assert ms == ["qwen/qwen3.8-27b", "command-a-vision-07-2025"]  # gpt-oss і command-a фото не бачать
    assert ("groq", "qwen/qwen3.8-27b") in llm.pool.blind
    # довгий скріншот не дістається сервісам, що беруть мало зображень
    b = io.BytesIO()
    Image.new("RGB", (800, 12000), "white").save(b, "PNG")
    cl.post("/add", data={"kind": "list"}, files=[("shots", ("a.png", b.getvalue(), "image/png"))])
    drain()
    d = one("SELECT * FROM drafts WHERE kind='list'")
    assert d["status"] == "error" and "стільки зображень" in d["error"]
    wipe(cl)


def test_errors_are_classified(monkeypatch):
    def kind(code, body, images=False, headers=None):
        with pytest.raises(llm.CallError) as e:
            llm.check_status(httpx.Response(code, json=body, headers=headers), "X", images)
        return e.value.kind, round(e.value.wait)
    m = lambda t: {"error": {"message": t}}
    assert kind(429, m("Rate limit reached for model in requests per day (RPD): Limit 100")) == ("daily", 0)
    assert kind(429, m("Rate limit reached: tokens per minute. Please try again in 1m2.5s")) == ("rate", 64)
    assert kind(429, m("slow down"), headers={"retry-after": "7"}) == ("rate", 7)
    assert kind(429, m("Rate limit exceeded: free-models-per-day")) == ("daily", 0)
    assert kind(429, {"error": {"message": "Quota exceeded", "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}})[0] == "daily"
    assert kind(429, m("Quota exceeded, limit: 0, model: gemini-x"))[0] == "gone"
    assert kind(413, m("Request too large for model: tokens per minute (TPM): Limit 8000"))[0] == "large"
    assert kind(429, {"errors": [{"code": 4006, "message": "you have used up your daily free allocation of 10,000 neurons"}]})[0] == "daily"
    assert kind(400, m("API key not valid. Please pass a valid API key."))[0] == "auth"
    assert kind(404, m("The model `x` does not exist"))[0] == "gone"
    assert kind(400, m("The model `x` has been decommissioned"))[0] == "gone"
    assert kind(402, m("pay"))[0] == "pay"
    assert kind(422, {"detail": "Input should be a valid string, image_url unexpected"}, True)[0] == "image"
    assert kind(503, m("x"))[0] == "server"


def test_model_lists():
    g = lambda *n: {"models": [{"name": "models/" + x, "supportedGenerationMethods": ["generateContent"]} for x in n]}
    ids = lambda p, d: [m["id"] for m in llm.parse_models(p, d)]
    assert ids("gemini", g("gemini-3.5-flash-lite", "gemini-4-argon", "gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.1-pro-preview",
                           "gemini-3.8-flash-image", "gemini-3.8-live", "gemma-4-31b-it", "gemini-embedding-2", "gemini-5-flash")) == [
        "gemini-5-flash", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemma-4-31b-it"]
    r = {"data": [{"id": "a/qwen3.8-27b:free", "pricing": {"prompt": "0", "completion": "0"}, "architecture": {"input_modalities": ["text", "image"]}},
                  {"id": "b/kimi-k3", "pricing": {"prompt": "0.000001", "completion": "0"}}, {"id": "c/tiny-3b:free", "pricing": {"prompt": "0", "completion": "0"}}]}
    assert ids("openrouter", r) == ["a/qwen3.8-27b:free"]  # платні й замалі не беремо
    cf = {"result": [{"name": "@cf/openai/gpt-oss-120b", "task": {"name": "Text Generation"}}, {"name": "@cf/baai/bge-m3", "task": {"name": "Text Embeddings"}},
                     {"name": "@cf/x/eye-27b", "task": {"name": "Image-Text-to-Text"}}]}
    assert llm.parse_models("cloudflare", cf)[1] == {"id": "@cf/x/eye-27b", "vision": True, "score": 30}
    assert ids("groq", {"data": [{"id": "whisper-large-v3"}, {"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-safeguard-20b"},
                                 {"id": "qwen/qwen3.8-27b"}, {"id": "old/llama-4-scout", "active": False}]}) == ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]


def test_daily_refresh_and_gone_model(cl, monkeypatch):
    keys(gemini_key="", groq_key="Q")
    state = {"models": ["openai/gpt-oss-120b"], "gone": set()}

    def h(r):
        if r.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": x} for x in state["models"]]})
        mid = json.loads(r.content)["model"]
        return httpx.Response(404, json={"error": {"message": "model does not exist"}}) if mid in state["gone"] else oai(CARD)
    calls = mock(monkeypatch, h)
    llm.refresh_due()
    n = len(calls)
    llm.refresh_due()
    assert len(calls) == n == 1  # не частіше ніж раз на добу
    state.update(models=["openai/gpt-oss-240b", "qwen/qwen4.1-27b"], gone={"openai/gpt-oss-120b"})
    cl.post("/add", data={"kind": "name", "names": "BME280"})
    drain()
    assert one("SELECT status FROM drafts")[0] == "error" and "groq" in llm.stale
    with db.tx() as c:  # минуло понад 10 хвилин
        x = json.loads(db.settings(c)["groq_list"])
        db.set_settings(c, groq_list=json.dumps({**x, "at": x["at"] - 700}))
    llm.refresh_due()
    with db.tx() as c:
        assert {m["id"] for m in llm.models_of(db.settings(c), "groq")} == {"openai/gpt-oss-240b", "qwen/qwen4.1-27b"}
    cl.post(f"/drafts/{one('SELECT id FROM drafts')[0]}/retry", data={"site": ""})
    drain()
    assert one("SELECT status FROM drafts")[0] == "ready"
    wipe(cl)


def test_quota_from_headers_and_counting(cl, monkeypatch):
    keys(groq_key="Q", openrouter_key="O", cloudflare_key="F", cloudflare_account="a" * 32)
    hd = {"x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "73", "x-ratelimit-reset-requests": "2h3m4.5s",
          "x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "5000", "x-ratelimit-reset-tokens": "450ms"}

    def h(r):
        if r.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"free_model_daily_requests": {"used": 12, "limit": 50, "remaining": 38}}})
        if "googleapis" in r.url.host:
            return httpx.Response(200, json={**gem({"ok": 1}).json(), "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 200, "thoughtsTokenCount": 300}})
        x = oai({"ok": 1}).json()
        return httpx.Response(200, json={**x, "usage": {"prompt_tokens": 4000, "completion_tokens": 2000}}, headers=hd if "groq" in r.url.host else {})
    mock(monkeypatch, h)
    with db.tx() as c:
        st = db.settings(c)
    for pid, mid in (("gemini", "gemini-3.8-flash"), ("gemini", "gemini-3.8-flash"), ("groq", "qwen/qwen3.8-27b"), ("cloudflare", "@cf/qwen/qwen3.8-27b")):
        llm.call(st, pid, mid, "x", ())
    llm.check_quota(st)
    row = lambda p, m, k: next((x["left"], x["lim"], x["exact"]) for x in quota.rows(p, m) if x["kind"] == k)
    assert row("groq", "qwen/qwen3.8-27b", "day_req") == (73, 100, True)
    assert row("gemini", "gemini-3.8-flash", "day_req") == (18, 20, False) and quota.used("gemini", "gemini-3.8-flash")[:3] == [2, 2000, 1000]
    assert row("openrouter", "*", "day_req") == (38, 50, True)
    left = row("cloudflare", "*", "neurons")
    assert left[1:] == (10000, False) and round(10000 - left[0]) == round((4000 * .45 + 2000 * 3.2) / 1e6 / .011 * 1000)
    quota.forget()  # перезапуск: усе зберігається в базі
    assert row("groq", "qwen/qwen3.8-27b", "day_req") == (73, 100, True) and row("gemini", "gemini-3.8-flash", "day_req")[0] == 18
    t = cl.get("/settings").text
    for x in ("73</b> з 100 запитів на день", "≈18</b> з 20", "38</b> з 50", "нейронів на добу", "Сьогодні ще можна заповнити"):
        assert x in t, x
    assert "Сьогодні ще можна заповнити" in cl.get("/add").text
    cl.post("/settings/ai", data={f"{p}_on": "1" for p in db.AI} | {"groq_key": "інший".encode().hex(), "cloudflare_account": "a" * 32})
    assert row("groq", "qwen/qwen3.8-27b", "day_req") == (100, 100, False)  # новий ключ — новий відлік


def test_quota_learns_and_saves_scarce_models(cl, monkeypatch):
    keys()
    body = {"error": {"message": "Quota exceeded", "details": [{"violations": [
        {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue": "30"}]}]}}
    calls = mock(monkeypatch, lambda r: httpx.Response(429, json=body) if "hydrogen" in str(r.url) else gem(CARD))
    with db.tx() as c:
        st = db.settings(c)
    with pytest.raises(llm.CallError):
        llm.call(st, "gemini", "gemini-4-hydrogen", "x", ())
    x = quota.main_row("gemini", "gemini-4-hydrogen")
    assert (x["left"], x["lim"], x["exact"]) == (0, 30, True)
    assert llm.pool.until("gemini", "gemini-4-hydrogen") > time.time() + 60  # більше не турбуємо до поновлення
    quota.put("gemini", "gemini-3.8-flash", "day_req", 20, 5, time.time() + 9999)
    first = lambda n: llm.pool.options(st, n)[0][2] if n else next(m for _, _, m in llm.pool.options(st, 0) if "hydrogen" not in m)
    assert first(0) == "gemini-3.5-flash-lite"  # звичайна картка не витрачає останніх 5 запитів
    assert [m for _, _, m in llm.pool.options(st, 1)][:2] == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    # новий день: ліміт пам'ятаємо, залишок повний
    quota.put("gemini", "gemini-4-hydrogen", "day_req", 30, 0, time.time() - 5)
    x = quota.main_row("gemini", "gemini-4-hydrogen")
    assert x["left"] == 30 and not x["exact"] and not quota.blocked_until("gemini", "gemini-4-hydrogen")
    assert len(calls) == 1


def test_gemini_always_keeps_lite(cl):
    ms = [{"id": f"gemini-{v}", "vision": True, "score": 120 - n} for n, v in enumerate(("4-hydrogen", "3.8-flash", "3.7-flash", "3.6-flash", "3.5-flash", "3.5-flash-lite"))]
    keys(gemini_list=json.dumps({"at": 1, "models": ms}))
    with db.tx() as c:
        assert llm.models_of(db.settings(c), "gemini")[-1]["id"] == "gemini-3.5-flash-lite"


def test_mistral_free_mode_is_recognised():
    with pytest.raises(llm.CallError) as e:
        llm.check_status(httpx.Response(429, json={"message": "Rate limit exceeded"}, headers={"x-ratelimit-limit-req-minute": "0"}), "M", False)
    assert e.value.kind == "pay"


def test_colors(cl):
    cid = one("SELECT id FROM categories WHERE name='Датчики'")[0]
    a, b = part(cl, name="Кольорова А", category_id=cid), part(cl, name="Кольорова Б", category_id=cid)
    go = lambda what, i, field, v: cl.post("/paint", json={"what": what, "id": i, "field": field, "value": v})
    assert go("category", cid, "color", "sky").json()["shown"] == "sky" and go("category", cid, "tint", "green").status_code == 200
    t = cl.get("/?q=кольорова").text
    assert t.count('data-color="sky" data-tint="green"') == 2 and re.search(r'data-color="sky">Датчики', t)
    assert go("part", a, "tint", "red").json()["shown"] == "red"
    assert go("part", b, "tint", "none").json()["shown"] == ""
    t = cl.get("/?q=кольорова").text
    assert t.count('data-color="sky" data-tint="red"') == 1 and t.count('data-color="sky" data-tint=""') == 1
    cl.post(f"/parts/{a}/edit", data={"name": "Кольорова А", "category_id": cid})  # редагування не скидає фон
    assert one("SELECT tint FROM parts WHERE id=?", a)[0] == "red"
    assert go("part", a, "tint", "").json()["shown"] == "green"
    for bad in (("part", a, "color", "red"), ("part", a, "tint", "#fff"), ("category", cid, "tint", "none"), ("x", 1, "tint", "red"), ("part", a, "name", "red")):
        assert go(*bad).status_code == 400
    assert go("part", 99999, "tint", "red").status_code == 404 and cl.post("/paint", json=[]).status_code == 400
    cl.post("/categories/colors")
    cs = [r[0] for r in db.connect().execute("SELECT color FROM categories")]
    assert "" not in cs and one("SELECT color FROM categories WHERE id=?", cid)[0] == "sky" and max(cs.count(x) for x in cs) <= 3
    cl.post("/categories", data={"id": cid, "name": "Датчики", "params": "Вимірює"})  # зміна назви не скидає колір
    assert one("SELECT color,tint FROM categories WHERE id=?", cid)[:] == ("sky", "green")
    assert cl.get("/categories").status_code == 200 and cl.get(f"/parts/{a}").status_code == 200


def test_migration_from_v1(tmp_path):
    c = db.connect(tmp_path / "old.db")
    c.executescript(db.SCHEMA + "PRAGMA user_version=1;INSERT INTO parts(name) VALUES('Стара');INSERT INTO categories(name,sort) VALUES('Реле',0),('Інше',1),('корпуси й кріплення',2);")
    db.migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 4 and c.execute("SELECT count(*) FROM ai_usage").fetchone()[0] == 0
    assert c.execute("SELECT name FROM parts").fetchone()[0] == "Стара"
    names = [r[0] for r in c.execute("SELECT name FROM categories ORDER BY sort, id")]
    assert names.index("Клеми, дроти й термоусадка") < names.index("Інше") and "Мотори й механіка" in names and "Корпуси й кріплення" not in names


def test_truncated_answer_is_not_a_card(cl, monkeypatch):
    keys(gemini_key="", groq_key="Q")
    mock(monkeypatch, lambda r: oai({"name": "Опір", "value": "10 кОм"}))  # шматок параметра замість картки
    cl.post("/add", data={"kind": "name", "names": "резистор"})
    drain()
    assert one("SELECT status FROM drafts")[0] == "error"
    wipe(cl)


def test_ai_limit_requeues_then_errors(cl, monkeypatch):
    keys()
    mock(monkeypatch, lambda r: httpx.Response(429, json={"error": {"message": "x"}}))
    u = cl.post("/add", data={"kind": "name", "names": "LM2596"}, follow_redirects=False).headers["location"]
    assert worker.step() and worker.pause_left() > 15 and not worker.step()
    assert "Черга продовжиться сама" in cl.get(u).text
    assert cl.get("/api/drafts").json()["wait"] > 15
    for _ in range(5):
        llm.pool.clear()
        worker.step()
    t = cl.get(u).text
    assert "забагато запитів" in t and 'value="LM2596"' in t  # можна заповнити вручну
    cl.post(u + "/delete")


@pytest.mark.parametrize("resp", [httpx.Response(200, json={}), httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ні"}]}}]}),
                                  httpx.Response(400, json={"error": {"message": "API key not valid"}}), httpx.Response(404, json={})])
def test_ai_errors(cl, monkeypatch, resp):
    keys()
    mock(monkeypatch, lambda r: httpx.Response(resp.status_code, content=resp.content, headers={"content-type": "application/json"}))
    u = cl.post("/add", data={"kind": "name", "names": "LM2596"}, follow_redirects=False).headers["location"]
    drain()
    assert "ШІ не заповнив картку" in cl.get(u).text
    cl.post(u + "/delete")


def test_settings_ai(cl, monkeypatch):
    keys(gemini_key="AIzaSECRET")
    on = {f"{p}_on": "1" for p in db.AI}

    def h(r):
        if r.url.host == "api.groq.com":
            return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})
        if "models" in r.url.path and r.method == "GET":
            return httpx.Response(200, json={"models": [{"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]}],
                                             "data": [{"id": "qwen3.6:35b"}]})
        return gem({"ok": True}) if "googleapis" in r.url.host else oai({"ok": True})
    calls = mock(monkeypatch, h)
    t = cl.get("/settings").text
    assert "AIzaSECRET" not in t and "збережено" in t
    cl.post("/settings/ai", data={"act": "save", **on})
    assert one("SELECT value FROM settings WHERE key='gemini_key'")[0] == "AIzaSECRET"
    t = cl.post("/settings/ai", data={"act": "test", **on, "groq_key": "bad", "custom_base": "http://192.168.1.20:11434/v1"}).text
    assert "Працюють: Gemini, Свій сервіс" in t and "ключ не прийнято" in t and "Не працюють" in t
    assert any(str(c.url) == "http://192.168.1.20:11434/v1/chat/completions" and "authorization" not in c.headers for c in calls)
    assert "AIzaSECRET" not in t and 'value="bad"' not in t
    assert "неправильна назва" in cl.post("/settings/ai", data={"gemini_pin": "../x?y"}).text
    assert "32 символи" in cl.post("/settings/ai", data={"cloudflare_account": "zzz"}).text
    cl.post("/settings/ai", data={"act": "save", **on, "gemini_pin": "gemini-9", "groq_drop": "1", "custom_base": ""})
    with db.tx() as c:
        st = db.settings(c)
        assert llm.configured(st) == ["gemini"] and [m["id"] for m in llm.models_of(st, "gemini")] == ["gemini-9"]
    cl.post("/settings/ai", data={"act": "save"})  # усі вимкнено
    with db.tx() as c:
        assert llm.configured(db.settings(c)) == []
        db.set_settings(c, **on, gemini_pin="")


def test_categories(cl):
    cl.post("/categories", data={"name": "Мотори", "params": "Напруга\nОберти\nНапруга", "qty_mode": "exact"})
    cid = one("SELECT id FROM categories WHERE name='Мотори'")[0]
    assert one("SELECT count(*) FROM category_params WHERE category_id=?", cid)[0] == 2
    pid = part(cl, name="Nema17", category_id=cid)
    cl.post("/categories", data={"id": cid, "name": "Двигуни", "params": "", "qty_mode": "exact"})
    assert "Nema17" in cl.get("/?q=двигуни").text
    cl.post("/categories", data={"id": cid, "delete": 1})
    assert cl.get(f"/parts/{pid}").status_code == 200 and "Nema17" not in cl.get("/?q=двигуни").text


def test_backup_restore(cl, tmp_path):
    keys(gemini_key="AIzaSECRET")
    pid = part(cl, name="До копії")
    z = cl.post("/backup/download").content
    db_ = zipfile.ZipFile(io.BytesIO(z)).read("komirka.db")
    assert b"AIzaSECRET" not in db_ and "секрет" .encode() not in db_
    with db.tx() as c:
        assert db.settings(c)["password"].encode() not in db_
    cl.post(f"/parts/{pid}/delete")
    p2 = part(cl, name="Після копії")
    for bad in (b"not zip", z[: len(z) // 2]):
        assert "архів" in cl.post("/backup/restore", files={"archive": ("a.zip", bad)}).text.lower()
        assert cl.get(f"/parts/{p2}").status_code == 200
    r = cl.post("/backup/restore", files={"archive": ("a.zip", z)})
    assert "Дані відновлено" in r.text and "До копії" in r.text and "Після копії" not in r.text
    assert one("SELECT value FROM settings WHERE key='gemini_key'")[0] == "AIzaSECRET"
    st = one("SELECT stored FROM files")[0]
    assert cl.get(f"/files/{st}").status_code == 200
    assert list(config.LOCAL_BACKUPS.glob("before-restore-*.zip")) and not list(config.TMP.iterdir())


def test_backup_dir(cl, tmp_path):
    from datetime import datetime
    form = {"backup_dir": str(tmp_path), "backup_time": "03:30", "backup_keep": "2", "backup_enabled": "1"}
    assert "немає в контейнері" in cl.post("/backup/settings", data={**form, "backup_dir": "/no/such"}).text
    cl.post("/backup/settings", data=form)
    for n in range(3):
        (tmp_path / f"komirka-2026010{n + 1}-000000.zip").write_bytes(b"")
    (tmp_path / "чуже.zip").write_bytes(b"")
    assert "Копію створено" in cl.post("/backup/run").text
    assert len(list(tmp_path.glob("komirka-*.zip"))) == 2 and (tmp_path / "чуже.zip").exists()
    with db.tx() as c:
        st = db.settings(c)
    n = datetime.fromisoformat(st["backup_last_ok"])
    from datetime import timedelta
    assert not backup.due(st, n) and backup.due(st, n + timedelta(days=1, minutes=1))
    (tmp_path / backup.MARKER).unlink()  # NAS відвалився
    assert "NAS не підключено" in cl.post("/backup/run").text
    assert "Резервна копія не створюється" in cl.get("/").text
    cl.post("/backup/settings", data={"backup_time": "03:30", "backup_keep": "2"})


def test_labels(cl):
    cl.post("/locations", data={"kind": "room", "name": "Спальня"})
    a = one("SELECT id FROM locations WHERE name='Спальня'")[0]
    r = cl.post("/labels.pdf", data={"id": [a], "copies": 2})
    assert r.content.startswith(b"%PDF") and r.content.count(b"/Type /Page\n") == 2 and b"113.3858 73.70079" in r.content


def test_password_change(cl):
    assert "неправильний" in cl.post("/settings/password", data={"old": "x", "new": "нове-слово1", "new2": "нове-слово1"}).text
    cl.post("/settings/password", data={"old": "секретний-пароль", "new": "нове-слово1", "new2": "нове-слово1"})
    assert cl.get("/", follow_redirects=False).status_code == 303
    with db.tx() as d:
        auth.set_password(d, "секретний-пароль")


# ---------- 1.9 ----------

def loc(cl, name):
    cl.post("/locations", data={"kind": "drawer", "name": name})
    return one("SELECT id FROM locations WHERE name=? ORDER BY id DESC", name)[0]


def stock(pid):
    return sorted(((r[0], r[1]) for r in db.connect().execute("SELECT location_id,qty FROM stock WHERE part_id=?", (pid,))), key=lambda x: x[0] or 0)


def log(pid):
    with db.tx() as c:
        from app import history
        return history.entries(c, "h.part_id=?", (pid,))


def test_history_and_undo(cl):
    a, b = loc(cl, "Журнал А"), loc(cl, "Журнал Б")
    pid = part(cl, name="Історична", stock_loc=a, stock_qty=10)
    assert log(pid)[0]["reason"] == "Додано" and log(pid)[0]["delta"] == "+10"
    sid = one("SELECT id FROM stock WHERE part_id=?", pid)[0]
    for _ in range(3):
        cl.post(f"/stock/{sid}", json={"delta": -1})
    assert len(log(pid)) == 2 and log(pid)[0]["delta"] == "−3"  # підряд натиснуте — один запис
    assert "Там лише 7" in cl.post(f"/parts/{pid}/move", data={"stock": sid, "qty": 8, "act": "take"}).text
    cl.post(f"/parts/{pid}/move", data={"stock": sid, "qty": 2, "act": "take", "note": "датчик у підвалі"})
    t = cl.get(f"/parts/{pid}").text
    assert "датчик у підвалі" in t and "Взято −2" in t and stock(pid) == [(a, 5)]
    minus3 = log(pid)[1]["id"]
    cl.post(f"/history/{minus3}/undo", data={"back": f"/parts/{pid}"})
    assert stock(pid) == [(a, 8)]  # пізніша зміна лишилася
    cl.post(f"/history/{minus3}/undo")
    assert stock(pid) == [(a, 8)]  # двічі не скасовується
    cl.post("/parts/bulk", data={"ids": pid, "act": "place", "location_id": b})
    assert stock(pid) == [(b, 8)] and "→" in log(pid)[0]["text"][0]
    cl.post(f"/history/{log(pid)[0]['id']}/undo")
    assert stock(pid) == [(a, 8)]
    cl.post(f"/history/{log(pid)[0]['id']}/note", data={"note": "<b>x", "back": "//evil.com"})
    assert "&lt;b&gt;x" in cl.get("/history").text
    cl.post(f"/stock/{sid}", json={"delta": 1})
    n = len(log(pid))
    s2 = one("SELECT id FROM stock WHERE part_id=?", pid)[0]
    cl.post(f"/stock/{s2}", json={"delta": 1})
    cl.post(f"/stock/{s2}", json={"delta": -1})
    assert len(log(pid)) == n  # туди й назад — сліду немає
    ap = part(cl, name="Приблизна", qty_mode="approx", stock_level="many")
    cl.post(f"/stock/{one('SELECT id FROM stock WHERE part_id=?', ap)[0]}", json={"level": "few"})
    assert log(ap)[0]["text"] == ["без місця: багато → мало"]
    cl.post(f"/history/{log(ap)[0]['id']}/undo")
    assert one("SELECT level FROM stock WHERE part_id=?", ap)[0] == "many"


def test_bulk(cl):
    a, b = loc(cl, "Масове А"), loc(cl, "Масове Б")
    x, y = part(cl, name="Масова 1"), part(cl, name="Масова 2", tags="старий")
    z = part(cl, name="Масова 3", stock_loc=[a, b], stock_qty=[1, 2], stock_level=["many", "many"])
    go = lambda act, ids=(x, y, z), **kw: cl.post("/parts/bulk", data={"ids": ",".join(map(str, ids)), "act": act, "back": "/?q=масова", **kw})
    t = go("place", location_id=b).text
    assert "Місце змінено: 2 деталі" in t and "Пропущено 1" in t and stock(x) == [(b, 3)] and stock(z) == [(a, 1), (b, 2)]
    cid = one("SELECT id FROM categories WHERE name='Мотори й механіка'")[0]
    go("category", category_id=cid)
    assert cl.get("/?q=механіка").text.count("Масова") >= 3
    go("tag_add", tag="Новий, ще")
    go("tag_drop", tag="старий")
    assert "Масова 2" in cl.get("/?q=новий").text and "Масова 2" not in cl.get("/?q=старий").text
    go("tint", tint="red")
    assert one("SELECT tint FROM parts WHERE id=?", z)[0] == "red"
    assert go("tint", tint="#fff").status_code == 400 and go("boom").status_code == 400
    assert "Познач" in go("category", ids=()).text
    assert "data-picking" in cl.get(f"/l/{b}").text and "Вибрати кілька" in cl.get("/").text


def test_trash(cl):
    a = loc(cl, "Під кошик")
    r = cl.post("/parts/new", data={"name": "Смітникова", "stock_loc": a, "stock_qty": 4, "stock_level": "many"},
                files=[("photo", ("a.png", png(), "image/png"))], follow_redirects=False)
    pid = int(r.headers["location"].rsplit("/", 1)[1])
    keep = part(cl, name="Смітникова друга")
    st = one("SELECT stored FROM files WHERE part_id=?", pid)[0]
    cl.post("/parts/bulk", data={"ids": f"{pid},{keep}", "act": "delete", "back": "/"})
    assert "Смітникова" not in cl.get("/?q=смітникова").text.split("<main>")[1].replace("Знайдено за «смітникова»", "")
    assert "Смітникова" not in cl.get(f"/l/{a}").text and "у кошику" in cl.get(f"/parts/{pid}").text
    assert (config.FILES / st).exists()
    assert cl.post(f"/stock/{one('SELECT id FROM stock WHERE part_id=?', pid)[0]}", json={"delta": 1}).status_code == 404
    assert cl.post(f"/parts/{pid}/edit", data={"name": "x"}).status_code == 404
    with db.tx() as c:
        from app import drafts
        assert not drafts.similar(drafts.known_parts(c), {"name": "Смітникова"})
    cl.post("/trash", data={"id": pid, "act": "restore"})
    assert stock(pid) == [(a, 4)] and "Смітникова" in cl.get(f"/l/{a}").text
    assert "Видалено назавжди: 1" in cl.post("/trash", data={"id": [keep, pid], "act": "erase"}).text  # живу деталь так не стерти
    assert one("SELECT 1 FROM parts WHERE id=?", pid)
    cl.post(f"/parts/{pid}/delete")
    assert "Місце видалено" in cl.post(f"/l/{a}/delete").text  # деталь у кошику не тримає місце
    from app import bulk
    bulk.purge()
    assert one("SELECT 1 FROM parts WHERE id=?", pid)
    with db.tx() as c:
        c.execute("UPDATE parts SET deleted='2026-01-01T00:00:00' WHERE id=?", (pid,))
    bulk.purge()
    assert not one("SELECT 1 FROM parts WHERE id=?", pid) and not (config.FILES / st).exists()


def test_export(cl):
    import csv
    from openpyxl import load_workbook
    r = cl.post("/parts/new", data={"name": "=1+1 Експортна", "param_name": "Опір", "param_value": "10 кОм", "stock_loc": "", "stock_qty": "7",
        "stock_level": "many", "tags": "вивіз", "buy_price": "45,5", "buy_qty": "10", "buy_seller": "Ali", "buy_date": "2026-12-01"})
    part(cl, name="Сторонняя")
    rows = list(csv.reader(io.StringIO(cl.get("/export.csv?q=вивіз").content.decode("utf-8-sig")), delimiter=";"))
    assert len(rows) == 2 and rows[1][0] == "'=1+1 Експортна" and rows[1][4] == "7" and rows[1][6] == "Опір: 10 кОм" and rows[1][12] == "4,55"
    wb = load_workbook(io.BytesIO(cl.get("/export.xlsx?q=вивіз").content))
    assert wb.sheetnames == ["Деталі", "Покупки"] and wb["Деталі"]["A2"].value == "=1+1 Експортна" and wb["Деталі"]["A2"].data_type == "s"
    assert wb["Деталі"]["E2"].value == 7 and wb["Покупки"]["E2"].value == 4.55 and wb["Покупки"].max_row == 2
    assert cl.get("/export.exe").status_code == 404 and r.status_code == 200


def test_drafts_table(cl, monkeypatch):
    keys()
    a = loc(cl, "Для чернеток")
    names = iter(["Модуль AAA111", "Модуль BBB222", "Модуль CCC333"])
    mock(monkeypatch, lambda r: gem({**CARD, "name": (n := next(names)), "marking": n.split()[1], "warnings": []}))
    cl.post("/add", data={"kind": "name", "names": "a\nb\nc"})
    drain()
    ids = [r[0] for r in db.connect().execute("SELECT id FROM drafts ORDER BY id")]
    t = cl.get("/drafts").text
    assert t.count("data-row=") == 3 and "Модуль AAA111" in t and t.count("data-clean>") == 3
    q = lambda i, f, v: cl.post(f"/drafts/{i}/quick", json={"field": f, "value": v}).status_code
    assert q(ids[0], "name", "Моя назва AAA111") == 200 and q(ids[0], "location_id", str(a)) == 200 and q(ids[0], "qty", "6") == 200
    assert q(ids[0], "status", "x") == 404 and q(ids[0], "location_id", "99999") == 400
    assert "Моя назва AAA111" in cl.get("/drafts").text and "Моя назва AAA111" in cl.get(f"/drafts/{ids[0]}").text
    res = cid_of("Резистори")
    r = cl.post("/drafts/save", data={"act": "save", "pick": ids[:2], f"cat-{ids[1]}": res, f"name-{ids[1]}": "Друга BBB222", f"qty-{ids[1]}": "9", f"lvl-{ids[1]}": "few"})
    assert "Збережено: 2 деталі" in r.text
    p1, p2 = one("SELECT * FROM parts WHERE name='Моя назва AAA111'"), one("SELECT * FROM parts WHERE name='Друга BBB222'")
    assert stock(p1["id"]) == [(a, 6)] and one("SELECT count(*) FROM pins WHERE part_id=?", p1["id"])[0] == 1
    assert p2["qty_mode"] == "approx" and p2["category_id"] == res and one("SELECT level FROM stock WHERE part_id=?", p2["id"])[0] == "few"
    assert [r[0] for r in db.connect().execute("SELECT id FROM drafts")] == ids[2:]
    assert "Не збережено: 1" in cl.post("/drafts/save", data={"act": "save", "pick": ids[2], f"name-{ids[2]}": ""}).text or not one("SELECT 1 FROM drafts WHERE id=?", ids[2])
    cl.post("/drafts/save", data={"act": "delete", "pick": ids[2]})
    assert not one("SELECT 1 FROM drafts")


def cid_of(name):
    return one("SELECT id FROM categories WHERE name=?", name)[0]


def test_tidy(cl, monkeypatch):
    keys()
    other = cid_of("Інше")
    with db.tx() as c:
        c.execute("UPDATE parts SET category_id=1")
    a, b = part(cl, name="«Перемычки ПАПА-ПАПА»", category_id=other), part(cl, name="Step Up Module MT3608", category_id=other)
    c_ = part(cl, name="Клема PCT-413", category_id=other)

    def h(r):
        t = json.loads(r.content)["contents"][0]["parts"][-1]["text"]
        assert "«Перемычки" in t and "Клеми, дроти й термоусадка" in t
        return gem({"items": [{"id": a, "name": "«Перемички тато-тато»", "category": "Клеми, дроти й термоусадка"},
                              {"id": b, "name": "Підвищувальний модуль", "category": "DC-DC перетворювачі"},  # загубив модель
                              {"id": c_, "name": "Клема PCT-413", "category": "Вигадана"}, {"id": 99999, "name": "x", "category": "Інше"}]})
    mock(monkeypatch, h)
    cl.post("/tidy", data={"scope": "other"})
    assert "data-progress" in cl.get("/tidy").text and 'id="draft-count"' not in cl.get("/").text
    drain()
    t = cl.get("/tidy").text
    assert 'value="Перемички тато-тато"' in t and 'value="Step Up Module MT3608"' in t and f'name="name-{c_}"' not in t
    assert "Чернеток немає" in cl.get("/drafts").text and one("SELECT name FROM parts WHERE id=?", a)[0].startswith("«Перемычки")
    cl.post("/tidy/apply", data={"pick": a, f"name-{a}": "Перемички тато-тато", f"cat-{a}": cid_of("Клеми, дроти й термоусадка")})
    assert tuple(one("SELECT name,category_id FROM parts WHERE id=?", a)) == ("Перемички тато-тато", cid_of("Клеми, дроти й термоусадка"))
    assert one("SELECT category_id FROM parts WHERE id=?", b)[0] == other and not one("SELECT 1 FROM drafts")
    assert "Перемички" in cl.get("/?q=термоусадка").text
