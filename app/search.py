"""Пошук: нормалізація одиниць (10 кОм = 10k), діапазони напруг, відмінки слів."""
import re

_UNITS = [
    (r"мком|мкω", "uohm"), (r"кілоом|ком|kohm|kω|k|к", "k"), (r"мегаом|мом|mohm|mω", "mohm"), (r"ом|ohm|ω|r", "r"),
    (r"мкф|uf", "uf"), (r"нф|nf", "nf"), (r"пф|pf", "pf"), (r"мкгн|uh", "uh"), (r"мгн|mh", "mh"),
    (r"мв|mv", "mv"), (r"ма|ma", "ma"), (r"мгц|mhz", "mhz"), (r"кгц|khz", "khz"), (r"ггц|ghz", "ghz"),
    (r"вольт|в|v", "v"), (r"ампер|а|a", "a"), (r"вт|w", "w"), (r"мм|mm", "mm"), (r"мб|mb", "mb"), (r"кб|kb", "kb"),
]
_UNITS = [(re.compile(r"(?<=\d)\s*(?:" + p + r")(?![0-9a-zа-яіїєґ])"), u) for p, u in _UNITS]
_ENDINGS = ("ами", "ями", "ого", "ові", "ів", "їв", "ої", "ий", "ах", "ях", "ам", "ям", "ою", "ею")


def norm(s):
    s = (s or "").lower().replace("µ", "u").replace("μ", "u").replace("’", "'").replace("ʼ", "'")
    s = re.sub(r"[‐‑‒–—−]", "-", s)
    s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    s = s.replace("±", " ±")
    for rx, u in _UNITS:
        s = rx.sub(u, s)
    s = re.sub(r"(\d)\s*v?\s*(?:-|\.\.\.?|…)\s*(\d+(?:\.\d+)?v)\b", r"\1-\2", s)
    return re.sub(r"\s+", " ", s).strip()


def stem(t):
    if len(t) >= 5 and re.fullmatch(r"[а-яіїєґ']+", t):
        for e in _ENDINGS:
            if t.endswith(e) and len(t) - len(e) >= 4:
                return t[: -len(e)]
        return re.sub(r"[аеєиіїоуюяйь]$", "", t)
    return t


_V = re.compile(r"(\d+(?:\.\d+)?)v")
_RANGE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)v")


def matcher(query):
    tests = []
    for t in norm(query).split()[:12]:
        t = t.strip(",;()\"")
        if not t:
            continue
        mv = _V.fullmatch(t)
        if t[0].isdigit():
            tail = r"(?![a-zа-яіїєґ])" if t[-1].isalpha() else ""
            rx = re.compile(r"(?<![\d.])" + re.escape(t) + tail)
            if mv:
                x = float(mv[1])
                tests.append(lambda s, rx=rx, x=x: bool(rx.search(s)) or any(
                    float(a) <= x <= float(b) for a, b in _RANGE.findall(s)))
            else:
                tests.append(lambda s, rx=rx: bool(rx.search(s)))
        else:
            st = stem(t)
            tests.append(lambda s, st=st: st in s)
    return lambda s: all(f(s) for f in tests)


def reindex(c, part_id):
    p = c.execute("SELECT p.*, k.name cat FROM parts p LEFT JOIN categories k ON k.id=p.category_id WHERE p.id=?",
                  (part_id,)).fetchone()
    bits = [p[k] or "" for k in ("name", "marking", "cat", "package", "description", "protocol", "firmware",
                                 "installed_at", "notes")]
    bits += [f"{r['name']} {r['value']}" for r in
             c.execute("SELECT name,value FROM part_params WHERE part_id=? AND value<>''", (part_id,))]
    bits += [r[0] for r in c.execute("SELECT tag FROM part_tags WHERE part_id=?", (part_id,))]
    bits += [r[0] for r in c.execute("SELECT DISTINCT seller FROM purchases WHERE part_id=?", (part_id,))]
    c.execute("UPDATE parts SET search_text=? WHERE id=?", (norm(" | ".join(bits)), part_id))


_HOMO = str.maketrans("АВЕКМНОРСТХІ", "ABEKMHOPCTXI")


def as_code(q):
    return q.strip().upper().translate(_HOMO)
