import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sessions(token_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL, flash TEXT NOT NULL DEFAULT '');
CREATE TABLE categories(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, qty_mode TEXT NOT NULL DEFAULT 'exact',
  device INTEGER NOT NULL DEFAULT 0, sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE category_params(
  id INTEGER PRIMARY KEY, category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  name TEXT NOT NULL, sort INTEGER NOT NULL DEFAULT 0, UNIQUE(category_id, name));
CREATE TABLE locations(
  id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES locations(id) ON DELETE RESTRICT,
  kind TEXT NOT NULL, name TEXT NOT NULL, code TEXT NOT NULL UNIQUE, notes TEXT NOT NULL DEFAULT '',
  rows INTEGER, cols INTEGER, r INTEGER, c INTEGER);
CREATE INDEX loc_parent ON locations(parent_id);
CREATE TABLE parts(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, marking TEXT NOT NULL DEFAULT '',
  category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  package TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
  qty_mode TEXT NOT NULL DEFAULT 'exact', protocol TEXT NOT NULL DEFAULT '', firmware TEXT NOT NULL DEFAULT '',
  condition TEXT NOT NULL DEFAULT '', installed_at TEXT NOT NULL DEFAULT '', links TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '', created TEXT NOT NULL DEFAULT (datetime('now')),
  updated TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE part_params(id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
  name TEXT NOT NULL, value TEXT NOT NULL DEFAULT '', sort INTEGER NOT NULL DEFAULT 0);
CREATE INDEX pp_part ON part_params(part_id);
CREATE TABLE pins(id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
  pin TEXT NOT NULL, func TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', sort INTEGER NOT NULL DEFAULT 0);
CREATE INDEX pins_part ON pins(part_id);
CREATE TABLE part_tags(part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE, tag TEXT NOT NULL,
  PRIMARY KEY(part_id, tag));
CREATE TABLE stock(id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
  location_id INTEGER REFERENCES locations(id) ON DELETE SET NULL, qty INTEGER NOT NULL DEFAULT 0,
  level TEXT NOT NULL DEFAULT 'many');
CREATE INDEX stock_part ON stock(part_id);
CREATE INDEX stock_loc ON stock(location_id);
CREATE TABLE files(id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, stored TEXT NOT NULL UNIQUE, original TEXT NOT NULL DEFAULT '', sort INTEGER NOT NULL DEFAULT 0);
CREATE INDEX files_part ON files(part_id);
CREATE TABLE purchases(id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
  date TEXT NOT NULL DEFAULT '', seller TEXT NOT NULL DEFAULT '', qty INTEGER, total REAL,
  unit REAL, currency TEXT NOT NULL DEFAULT 'UAH', url TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '');
CREATE INDEX purch_part ON purchases(part_id);
CREATE TABLE drafts(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
  input TEXT NOT NULL DEFAULT '', photo TEXT NOT NULL DEFAULT '', part_id INTEGER REFERENCES parts(id) ON DELETE CASCADE,
  location_id INTEGER REFERENCES locations(id) ON DELETE SET NULL, data TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
  created TEXT NOT NULL DEFAULT (datetime('now')));
"""

SCHEMA_2 = """
CREATE TABLE ai_usage(day TEXT NOT NULL, pid TEXT NOT NULL, mid TEXT NOT NULL, req INTEGER NOT NULL, tin INTEGER NOT NULL,
  tout INTEGER NOT NULL, units REAL NOT NULL, PRIMARY KEY(day, pid, mid));
CREATE TABLE ai_quota(pid TEXT NOT NULL, mid TEXT NOT NULL, kind TEXT NOT NULL, lim REAL NOT NULL, rest REAL NOT NULL,
  reset INTEGER NOT NULL, at INTEGER NOT NULL, exact INTEGER NOT NULL, PRIMARY KEY(pid, mid, kind));
"""

# Кольори — ключі палітри з web.COLORS. parts.tint: порожньо — як у категорії, none — без фону
SCHEMA_3 = """
ALTER TABLE categories ADD COLUMN color TEXT NOT NULL DEFAULT '';
ALTER TABLE categories ADD COLUMN tint TEXT NOT NULL DEFAULT '';
ALTER TABLE parts ADD COLUMN tint TEXT NOT NULL DEFAULT '';
"""

# parts.deleted — коли перенесено в кошик. stock_log.diff — залишок до і після в кожному місці
SCHEMA_4 = """
ALTER TABLE parts ADD COLUMN deleted TEXT NOT NULL DEFAULT '';
CREATE TABLE stock_log(id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
  at TEXT NOT NULL, reason TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL, diff TEXT NOT NULL,
  undone INTEGER NOT NULL DEFAULT 0);
CREATE INDEX log_part ON stock_log(part_id);
"""

# назва, режим кількості, чи це пристрій (протокол/прошивка/де встановлено), параметри
CATEGORIES = [
    ("Плати Arduino", "exact", 1, ["Мікроконтролер", "Напруга живлення", "Логічні рівні", "Flash", "RAM", "USB", "Інтерфейси"]),
    ("Плати ESP", "exact", 1, ["Чип", "Напруга живлення", "Логічні рівні", "Flash", "PSRAM", "USB", "Антена"]),
    ("Модулі", "exact", 0, ["Мікросхема", "Напруга живлення", "Логічні рівні", "Інтерфейс", "Адреса I2C"]),
    ("Датчики", "exact", 0, ["Вимірює", "Діапазон", "Точність", "Напруга живлення", "Логічні рівні", "Інтерфейс", "Адреса I2C"]),
    ("Дисплеї", "exact", 0, ["Розмір", "Роздільність", "Контролер", "Інтерфейс", "Напруга живлення", "Адреса I2C"]),
    ("DC-DC перетворювачі", "exact", 0, ["Тип", "Мікросхема", "Вхідна напруга", "Вихідна напруга", "Струм", "Регулювання"]),
    ("Розумні реле й вимикачі", "exact", 1, ["Модель", "Чип", "Напруга живлення", "Макс. струм", "Каналів", "Потрібен нуль"]),
    ("Розумні датчики", "exact", 1, ["Модель", "Вимірює", "Живлення", "Чип"]),
    ("Реле", "exact", 0, ["Напруга котушки", "Струм контактів", "Контакти"]),
    ("Резистори", "approx", 0, ["Опір", "Потужність", "Допуск"]),
    ("Конденсатори", "approx", 0, ["Ємність", "Напруга", "Тип"]),
    ("Індуктивності", "approx", 0, ["Індуктивність", "Струм"]),
    ("MOSFET", "approx", 0, ["Тип каналу", "Vds", "Id", "Rds(on)", "Vgs(th)", "Логічний рівень"]),
    ("Транзистори", "approx", 0, ["Тип", "Vce", "Ic"]),
    ("Діоди й світлодіоди", "approx", 0, ["Тип", "Напруга", "Струм", "Колір"]),
    ("Мікросхеми", "exact", 0, ["Призначення", "Напруга живлення", "Інтерфейс"]),
    ("Роз'єми й штекери", "approx", 0, ["Тип", "Контактів", "Крок", "Стать"]),
    ("Перехідники й кабелі", "exact", 0, ["З", "На", "Довжина"]),
    ("Кнопки й перемикачі", "approx", 0, ["Тип", "Розмір", "Фіксація", "Контактів"]),
    ("Живлення й акумулятори", "exact", 0, ["Тип", "Напруга", "Струм", "Ємність"]),
    ("Клеми, дроти й термоусадка", "approx", 0, ["Тип", "Контактів", "Переріз", "Довжина"]),
    ("Корпуси й кріплення", "approx", 0, ["Тип", "Розмір", "Матеріал"]),
    ("Мотори й механіка", "exact", 0, ["Тип", "Напруга", "Струм", "Момент", "Розмір"]),
    ("Інструменти", "exact", 0, []),
    ("Інше", "exact", 0, []),
]


def connect(path=None):
    c = sqlite3.connect(path or config.DB_PATH, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA trusted_schema=OFF")
    return c


@contextmanager
def tx():
    c = connect()
    try:
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def new_categories(c, names):
    """Додає категорії до вже наявної бази, перед «Інше». Однойменні не чіпає."""
    have = {r[0].lower() for r in c.execute("SELECT name FROM categories")}
    last = c.execute("SELECT id,sort FROM categories WHERE name='Інше'").fetchone()
    at = last["sort"] if last else c.execute("SELECT coalesce(max(sort),0)+1 FROM categories").fetchone()[0]
    for name, mode, dev, params in CATEGORIES:
        if name in names and name.lower() not in have:
            cid = c.execute("INSERT INTO categories(name,qty_mode,device,sort) VALUES(?,?,?,?)", (name, mode, dev, at)).lastrowid
            c.executemany("INSERT INTO category_params(category_id,name,sort) VALUES(?,?,?)", [(cid, p, j) for j, p in enumerate(params)])
            at += 1
    if last:
        c.execute("UPDATE categories SET sort=? WHERE id=?", (at, last["id"]))
    c.commit()


def migrate(c):
    v = c.execute("PRAGMA user_version").fetchone()[0]
    if v > SCHEMA_VERSION:
        raise RuntimeError("База створена новішою версією додатка. Онови додаток.")
    if v == 0:
        c.executescript("BEGIN;" + SCHEMA + SCHEMA_2 + SCHEMA_3 + SCHEMA_4 + f"PRAGMA user_version={SCHEMA_VERSION};COMMIT;")
        for i, (name, mode, dev, params) in enumerate(CATEGORIES):
            cid = c.execute("INSERT INTO categories(name,qty_mode,device,sort) VALUES(?,?,?,?)",
                            (name, mode, dev, i)).lastrowid
            c.executemany("INSERT INTO category_params(category_id,name,sort) VALUES(?,?,?)",
                          [(cid, p, j) for j, p in enumerate(params)])
        c.commit()
    else:
        for n, sql in ((2, SCHEMA_2), (3, SCHEMA_3), (4, SCHEMA_4)):
            if v < n:
                c.executescript(f"BEGIN;{sql}PRAGMA user_version={n};COMMIT;")
        if v < 4:
            new_categories(c, ("Клеми, дроти й термоусадка", "Корпуси й кріплення", "Мотори й механіка"))


def init():
    config.ensure_dirs()
    c = connect()
    try:
        c.execute("PRAGMA journal_mode=WAL")
        migrate(c)
        c.execute("UPDATE drafts SET status='queued' WHERE status='working'")
        c.commit()
    finally:
        c.close()
    try:
        config.DB_PATH.chmod(0o600)
    except OSError:
        pass


DEFAULTS = {
    "base_url": "", "label_w": "40", "label_h": "26",
    "sites": "[]", "cloudflare_account": "", "custom_base": "",
    "backup_enabled": "0", "backup_time": "03:30", "backup_dir": "", "backup_keep": "14",
    "backup_last_ok": "", "backup_last_error": "", "backup_last_try": "",
}

AI = ("gemini", "groq", "cloudflare", "openrouter", "nvidia", "sambanova", "cohere", "mistral", "custom")
for _p in AI:  # ключ, закріплена модель (порожньо = автоматично), увімкнено, список моделей
    DEFAULTS.update({f"{_p}_key": "", f"{_p}_pin": "", f"{_p}_on": "1", f"{_p}_list": ""})


def settings(c):
    d = dict(DEFAULTS)
    d.update({r["key"]: r["value"] for r in c.execute("SELECT key,value FROM settings")})
    return d


def set_settings(c, **kv):
    c.executemany("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  [(k, str(v)) for k, v in kv.items()])
