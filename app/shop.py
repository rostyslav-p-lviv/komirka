"""Сторінка товару з магазину: пошук на сайті, де замовляли, і витяг тексту для ШІ."""
import html
import ipaddress
import json
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from . import config

UA = f"Mozilla/5.0 (compatible; Komirka/{config.VERSION}; +https://github.com/rostyslav-p-lviv/komirka)"
MAX_BYTES, MAX_TEXT = 4_000_000, 12_000
FIELDS = ("q", "s", "search", "query", "search_query", "keyword", "keywords", "text", "term", "find", "search_term", "w")
GUESSES = ("/search?q={}", "/index.php?route=product/search&search={}", "/?s={}")
_searches: dict[str, tuple[float, list[str], tuple[set[str], set[str]]]] = {}


class ShopError(Exception):
    pass


def client():
    return httpx.Client(timeout=httpx.Timeout(20, connect=10), headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Accept-Language": "uk,en;q=0.7"})


def clean_site(v):
    """arduino.ua, www.arduino.ua/… або повна адреса → https://…; порожньо, якщо не вказано."""
    v = (v or "").strip()[:1000]
    if not v:
        return ""
    if "://" not in v:
        v = "https://" + v
    try:
        u = urlsplit(v)
        host, port = u.hostname or "", u.port
    except ValueError:
        host, port, u = "", None, None
    if not u or u.scheme not in ("http", "https") or port not in (None, 80, 443) or u.username or not re.fullmatch(
            r"(?:[\w-]+\.)+[^\W\d_][\w-]+", host):
        raise ShopError("Сайт вкажи як arduino.ua або встав посилання на сторінку товару.")
    return urlunsplit((u.scheme, u.netloc.lower(), u.path or "/", u.query, ""))


def host(u):
    return (urlsplit(u).hostname or "").removeprefix("www.")


def is_page(site):
    """Це адреса конкретної сторінки, а не головна чи мовна версія на кшталт /ua/."""
    u = urlsplit(site)
    return bool(u.query) or len(u.path.strip("/")) > 3


def only_host(site):
    u = urlsplit(site)
    return urlunsplit((u.scheme, u.netloc, "/", "", "")) if site else ""


def check_public(name):
    """Не даємо сторінкам магазинів спрямувати додаток на пристрої домашньої мережі."""
    try:
        ips = {i[4][0] for i in socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise ShopError(f"Сайт {name} не знайдено. Перевір адресу.")
    if not all(ipaddress.ip_address(i.split("%")[0]).is_global for i in ips):
        raise ShopError("Адреси домашньої мережі тут не підходять.")


def fetch(h, url):
    name = host(url)
    for _ in range(6):
        u = urlsplit(url)
        try:
            port = u.port
        except ValueError:
            port = -1
        if u.scheme not in ("http", "https") or port not in (None, 80, 443) or not u.hostname:
            raise ShopError(f"Сайт {name} переспрямовує на непідтримувану адресу.")
        check_public(u.hostname)
        try:
            with h.stream("GET", url, follow_redirects=False) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                if r.status_code in (401, 403, 429, 503):
                    raise ShopError(f"Сайт {name} не пускає автоматичні запити (код {r.status_code}).")
                if r.status_code != 200:
                    raise ShopError(f"Сайт {name} відповів помилкою {r.status_code}.")
                if "html" not in r.headers.get("content-type", "text/html"):
                    raise ShopError("За цим посиланням не вебсторінка.")
                data = b""
                for chunk in r.iter_bytes():
                    data += chunk
                    if len(data) > MAX_BYTES:
                        break
                enc = r.charset_encoding
        except (httpx.HTTPError, httpx.InvalidURL, httpx.CookieConflict) as e:
            raise ShopError(f"Сайт {name} не відповідає ({type(e).__name__}).")
        if not enc:
            m = re.search(rb"charset=[\"']?([\w-]+)", data[:4096])
            enc = m[1].decode() if m else "utf-8"
        try:
            return url, data.decode(enc, "replace")
        except LookupError:
            return url, data.decode("utf-8", "replace")
    raise ShopError(f"Сайт {name} переспрямовує по колу.")


SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "template", "select", "button", "iframe"}
BLOCK = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "section", "dt", "dd", "table", "ul"}
VOID = {"br", "img", "input", "meta", "link", "hr", "source", "area", "base", "col", "embed", "track", "wbr"}


class Doc(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.title, self.meta, self.ld, self.links, self.forms = "", {}, [], {}, []
        self._out, self._skip, self._a, self._form, self._mode = [], [], None, None, ""
        self._buf = ""
        self.menu = set()  # посилання з меню, шапки й підвалу
        try:
            self.feed(text)
            self.close()
        except (AssertionError, ValueError):
            pass
        t = "".join(self._out)
        t = re.sub(r"[ \t\r\f\v ]+", " ", t)
        self.text = re.sub(r"\s*\n\s*", "\n", t).strip()

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "title" and not self.title:
            self._mode, self._buf = "title", ""
        elif tag == "script" and "ld+json" in a.get("type", ""):
            self._mode, self._buf = "ld", ""
        elif tag == "meta":
            k = a.get("name") or a.get("property")
            if k:
                self.meta.setdefault(k.lower(), a.get("content", ""))
        elif tag == "a" and a.get("href"):
            self._a = a["href"]
            self.links.setdefault(self._a, "")
            if set(self._skip) & {"nav", "header", "footer"}:
                self.menu.add(self._a)
            if a.get("title"):
                self.links[self._a] += " " + a["title"]
        elif tag == "img" and self._a and a.get("alt"):
            self.links[self._a] += " " + a["alt"]
        elif tag == "form":
            self._form = {"action": a.get("action", ""), "method": a.get("method", "get").lower(), "inputs": []}
            self.forms.append(self._form)
        elif tag == "input" and self._form:
            self._form["inputs"].append(a)
        if tag in SKIP and tag not in VOID:
            self._skip.append(tag)
        if tag in BLOCK:
            self._out.append("\n")
        elif tag in ("td", "th"):
            self._out.append(" | ")

    def handle_endtag(self, tag):
        if self._mode == "title" and tag == "title":
            self.title, self._mode = " ".join(self._buf.split()), ""
        elif self._mode == "ld" and tag == "script":
            try:
                self.ld.append(json.loads(self._buf))
            except ValueError:
                pass
            self._mode = ""
        if tag == "a":
            self._a = None
        elif tag == "form":
            self._form = None
        if tag in self._skip:
            while self._skip.pop() != tag:
                pass
        if tag in BLOCK:
            self._out.append("\n")

    def handle_data(self, d):
        if self._mode:
            self._buf += d
            return
        if self._a:
            self.links[self._a] += " " + d
        if not self._skip:
            self._out.append(d)

    def ld_items(self):
        stack, out = list(self.ld), []
        while stack and len(out) < 300:
            x = stack.pop(0)
            if isinstance(x, list):
                stack += x
            elif isinstance(x, dict):
                out.append(x)
                stack += [v for v in x.values() if isinstance(v, (dict, list))]
        return out


def _is(x, t):
    v = x.get("@type")
    return v == t or isinstance(v, list) and t in v


def tokens(s):
    return list(dict.fromkeys(t for t in re.findall(r"[a-z0-9]+|[а-яіїєґ']+", unquote(s).lower()) if len(t) > 1 or t.isdigit()))


def models(s):
    """Слова, схожі на маркування: MT3608, ESP32-C3, LM2596."""
    out = [w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9+/-]*[A-Za-z0-9]", s or "")
           if len(w) >= 4 and re.search(r"\d", w) and re.search(r"[A-Za-z]", w)
           and not re.fullmatch(r"(?i)\d+(pcs|pc|lot|set|sets|mm|cm|pin|way|ch|mah|ohm|mhz|ghz|bit)", w)]
    return list(dict.fromkeys(out))


def score(query, text):
    """0…1; 0, якщо на сторінці немає маркування з запиту."""
    hay = " ".join(re.findall(r"[a-z0-9]+|[а-яіїєґ']+", unquote(text).lower()))
    squeezed = hay.replace(" ", "")
    has = lambda t: re.search(r"(?<![a-z0-9])" + re.escape(t), hay) is not None
    ms = models(query)
    if ms:
        main = re.sub(r"[^a-z0-9]", "", ms[0].lower())
        if main not in squeezed:
            return 0
    ts = tokens(query)
    if not ts:
        return 0
    w = {t: 3 if re.search(r"\d", t) else 1 for t in ts}
    s = sum(w[t] for t in ts if has(t)) / sum(w.values())
    return s if ms or s >= 0.6 else 0


def same_site(a, b):
    a, b = host(a), host(b)
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def search_urls(h, site):
    """Шаблони адреси пошуку з {} і посилання з меню, які не є товарами."""
    key = site
    hit = _searches.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1], hit[2]
    base, page = fetch(h, site)
    doc = Doc(page)
    out = []
    for x in doc.ld_items():
        if _is(x, "SearchAction"):
            t = x.get("target")
            for v in t if isinstance(t, list) else [t]:
                v = v.get("urlTemplate") if isinstance(v, dict) else v
                if isinstance(v, str) and re.search(r"\{[^}]+\}", v):
                    u = urljoin(base, v)
                    if same_site(u, base):
                        out.append(re.sub(r"\{[^}]+\}", "{}", u, count=1))
    for f in doc.forms:
        act = urljoin(base, f["action"])
        if f["method"] != "get" or not same_site(act, base):
            continue
        fld = next((i for i in f["inputs"] if i.get("name") and i.get("type", "text").lower() in ("search", "text", "")
                    and (i.get("type", "").lower() == "search" or i["name"].lower() in FIELDS or "search" in i["name"].lower())), None)
        if fld:
            extra = [(i["name"], i.get("value", "")) for i in f["inputs"] if i.get("type", "").lower() == "hidden" and i.get("name")]
            u = urlsplit(act)
            qs = urlencode(extra)
            out.append(f"{u.scheme}://{u.netloc}{u.path or '/'}?" + (qs.replace("{", "").replace("}", "") + "&" if qs else "")
                       + quote(fld["name"], safe="") + "={}")
    if not out:
        o = only_host(base)[:-1]
        out = [o + g for g in GUESSES]
    absolute = lambda xs: {urljoin(base, a).split("#")[0] for a in xs}
    nav = absolute(doc.menu), absolute(doc.links)
    out = list(dict.fromkeys(out))[:3]
    if len(_searches) > 200:
        _searches.clear()
    _searches[key] = (time.time(), out, nav)
    return out, nav


BAD = re.compile(r"(?i)(cart|basket|login|logout|register|account|compare|wishlist|checkout|review|/blog|/news|/tag/|\.(jpe?g|png|webp|pdf|zip)$)")


def pick(doc, base, query, nav):
    """До трьох найкращих посилань на товар зі сторінки результатів."""
    menu, front = nav
    menu = menu | {urljoin(base, a).split("#")[0] for a in doc.menu}
    best = {}
    for a, text in doc.links.items():
        u = urljoin(base, html.unescape(a)).split("#")[0]
        p = urlsplit(u)
        if p.scheme not in ("http", "https") or not same_site(u, base) or u in menu or BAD.search(p.path + "?" + p.query):
            continue
        if p.path == urlsplit(base).path and not set(parse_qsl(p.query)) - set(parse_qsl(urlsplit(base).query)):
            continue
        if any(k.lower() in ("page", "sort", "order", "limit") for k, _ in parse_qsl(p.query)):
            continue
        s = score(query, text + " " + p.path + " " + p.query.replace(quote_plus(query), ""))
        if s:
            words = len(tokens(text)) or 99
            best[u] = (s, u not in front, -words)  # посилання з головної — радше категорія
    return sorted(best, key=best.get, reverse=True)[:3]


def queries(q):
    ms = models(q)
    short = " ".join(q.split()[:6])
    return list(dict.fromkeys(([ms[0]] if ms else []) + ([short] if short else [])))


def extract(url, page):
    doc = Doc(page)
    prod = []
    for x in doc.ld_items():
        if _is(x, "Product") or _is(x, "ProductGroup"):
            prod.append({k: x[k] for k in ("name", "sku", "mpn", "brand", "model", "description", "additionalProperty") if k in x})
    title = doc.meta.get("og:title") or doc.title
    bits = ["Заголовок: " + title]
    d = doc.meta.get("og:description") or doc.meta.get("description")
    if d:
        bits.append("Опис: " + d)
    if prod:
        bits.append("Дані товару: " + json.dumps(prod[:2], ensure_ascii=False)[:4000])
    bits.append(doc.text)
    text = html.unescape("\n".join(bits))[:MAX_TEXT]
    if len(text) < 200:
        raise ShopError(f"Сторінка на {host(url)} порожня без JavaScript, прочитати її не вдалося.")
    return {"url": url, "title": " ".join(title.split())[:200] or host(url), "text": text}


def find(site, query):
    """Повертає {url, title, text}. site — головна магазину або сторінка товару."""
    with client() as h:
        if is_page(site):
            return extract(*fetch(h, site))
        if not query.strip():
            raise ShopError("Немає назви, за якою шукати на сайті.")
        urls, nav = search_urls(h, site)
        err = None
        for q in queries(query):
            for t in urls:
                try:
                    base, page = fetch(h, t.replace("{}", quote_plus(q)))
                except ShopError as e:
                    err = e
                    continue
                doc = Doc(page)
                # деякі магазини з єдиним результатом одразу відкривають товар
                if any(_is(x, "Product") for x in doc.ld_items()) and urlsplit(base).path not in ("", "/", urlsplit(t).path) \
                        and score(query, doc.title):
                    return extract(base, page)
                for u in pick(doc, base, query, nav):
                    try:
                        return extract(*fetch(h, u))
                    except ShopError as e:
                        err = e
        if err and "не пускає" in str(err):
            raise err
        raise ShopError(f"На сайті {host(site)} цю деталь не знайдено.")
