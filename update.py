#!/usr/bin/python3 -I
"""Оновити Комірку з GitHub або перейти на іншу версію. install.sh ставить цей файл як команду update.

Список версій береться з історії app/config.py у гілці main, тому теги чи релізи на GitHub не потрібні.
Файл самодостатній: після повернення на стару версію він лишається на місці й уміє повернути все назад.
"""
import argparse
import json
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = "rostyslav-p-lviv/komirka"
API, RAW, WEB = "https://api.github.com", "https://raw.githubusercontent.com", "https://github.com"
APP, DATA = Path("/opt/komirka"), Path("/var/lib/komirka")
SELF = Path("/usr/local/bin/komirka-update")

# Як повернути базу на одну схему назад: {схема: (що зміниться для людини, SQL)}. Доповнюється разом із db.SCHEMA_N
DOWN = {
    4: ("зникне історія кількості, деталі з кошика повернуться в список",
        "DELETE FROM drafts WHERE kind='tidy'; DROP TABLE stock_log; ALTER TABLE parts DROP COLUMN deleted;"),
    3: ("зникнуть кольори категорій і фон деталей",
        "ALTER TABLE categories DROP COLUMN color; ALTER TABLE categories DROP COLUMN tint; ALTER TABLE parts DROP COLUMN tint;"),
    2: ("зникне статистика лімітів ШІ", "DROP TABLE ai_usage; DROP TABLE ai_quota;"),
}


class Stop(Exception):
    pass


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "komirka-update"}), timeout=60) as r:
        return r.read()


def version_in(text):
    m = re.search(r'^VERSION = "(\d+(?:\.\d+)+)"', text, re.M)
    return m[1] if m else ""


def key(v):
    return tuple(int(x) for x in v.split("."))


def installed():
    try:
        return version_in((APP / "app/config.py").read_text("utf-8"))
    except OSError:
        return ""


def versions():
    """[{v, date, refs}] від найновішої. Код версії — останній коміт перед тим, де з'явилася наступна."""
    commits = json.loads(get(f"{API}/repos/{REPO}/commits?sha=main&path=app/config.py&per_page=100"))

    def read(c):
        try:
            return version_in(get(f"{RAW}/{REPO}/{c['sha']}/app/config.py").decode("utf-8", "replace"))
        except urllib.error.HTTPError:
            return ""  # у цьому коміті файл видалено
    with ThreadPoolExecutor(8) as ex:
        found = list(ex.map(read, commits))
    out, seen = [], set()
    for n, (c, v) in enumerate(zip(commits, found)):
        if not v or v in seen:
            continue
        seen.add(v)
        before = commits[n - 1]["parents"] if n else []
        refs = ["refs/heads/main"] if not n else [p["sha"] for p in before[:1]] + [c["sha"]]
        y, m, d = c["commit"]["committer"]["date"][:10].split("-")
        out.append({"v": v, "date": f"{d}.{m}.{y}", "refs": refs})
    return out


def show(vs, now, numbers=False):
    for n, x in enumerate(vs, 1):
        marks = [t for t, on in (("остання", n == 1), ("встановлено", x["v"] == now)) if on]
        print((f"{n:>4}) " if numbers else "  ") + f"{x['v']:<9} {x['date']}  {', '.join(marks)}".rstrip())


def choose(vs, now):
    print(f"Встановлено: {now or 'невідомо'}\n")
    show(vs, now, True)
    print()
    while True:
        a = input("Номер або версія (Enter — остання, q — вийти): ").strip().lower()
        if a == "q":
            raise Stop("Нічого не змінено.")
        if not a:
            return vs[0]
        if a.isdigit() and 1 <= int(a) <= len(vs):
            return vs[int(a) - 1]
        hit = [x for x in vs if x["v"] == a.removeprefix("v")]
        if hit:
            return hit[0]
        print("Такої версії в списку немає.")


def download(refs, want, tmp):
    """Розпаковує першу з адрес, де справді лежить потрібна версія."""
    for n, ref in enumerate(refs):
        url = ref if "://" in ref else f"{WEB}/{REPO}/archive/{ref}.tar.gz"
        try:
            (tmp / "k.tgz").write_bytes(get(url))
        except OSError as e:
            raise Stop(f"Не вдалося завантажити {url}: {e}")
        src = tmp / f"src{n}"
        src.mkdir()
        subprocess.run(["tar", "xzf", tmp / "k.tgz", "-C", src, "--strip-components=1"], check=True)
        cfg = src / "app/config.py"
        v = version_in(cfg.read_text("utf-8")) if cfg.is_file() else ""
        if v and (not want or v == want):
            return src, v
    raise Stop("В архіві немає Комірки." if not want else f"Не вдалося знайти код версії {want}.")


def schema_of(src):
    m = re.search(r"^SCHEMA_VERSION = (\d+)", (src / "app/db.py").read_text("utf-8"), re.M)
    if not m:
        raise Stop("Не вдалося визначити, яка база потрібна цій версії.")
    return int(m[1])


def db_schema(path):
    if not path.is_file():
        return 0
    c = sqlite3.connect(path, timeout=30)
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


def convert(path, want):
    """Повертає базу до старішої схеми: або повністю, або ніяк."""
    c = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        have = c.execute("PRAGMA user_version").fetchone()[0]
        sql = "".join(DOWN[n][1] for n in range(have, want, -1))
        try:
            c.executescript(f"BEGIN IMMEDIATE;{sql}PRAGMA user_version={want};COMMIT;")
        except sqlite3.Error:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        c.close()


def systemctl(act):
    return subprocess.run(["systemctl", act, "komirka"]).returncode == 0


def own_db():
    """Файли бази, які торкнувся root, мають лишитися за службою."""
    u = pwd.getpwnam("komirka")
    for f in DATA.glob("komirka.db*"):
        os.chown(f, u.pw_uid, u.pw_gid)


def put_self(text):
    new = SELF.with_name(SELF.name + ".new")
    new.write_text(text, "utf-8")
    new.chmod(0o755)
    os.replace(new, SELF)


def install(src):
    env = {**os.environ, "KOMIRKA_REPO": REPO}
    return subprocess.run(["bash", src / "install.sh"], env=env).returncode == 0


def install_older(src, want, tmp):
    """Стара версія не відкриє нову базу, тому спершу копія, перетворення бази й старий код, тоді її install.sh."""
    base, old, req = DATA / "komirka.db", APP / "app.old", APP / "requirements.txt"
    r = subprocess.run(["setpriv", "--reuid=komirka", "--regid=komirka", "--clear-groups", "env", f"HOME={DATA}",
                        f"KOMIRKA_DATA={DATA}", "venv/bin/python", "-m", "app.cli", "backup"],
                       cwd=APP, stdout=subprocess.PIPE, text=True)
    made = Path(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 and r.stdout.strip() else None
    if not made or not made.is_file():
        raise Stop("Не вдалося зробити резервну копію. Нічого не змінено.")
    copy = made.with_name(made.name.replace("before-update-", f"before-downgrade-{installed()}-"))
    made.rename(copy)
    for x in sorted(copy.parent.glob("before-downgrade-*.zip"), key=lambda p: p.stat().st_mtime)[:-3]:
        x.unlink()
    print(f"Копія даних: {copy}")
    if not systemctl("stop"):
        raise Stop("Не вдалося зупинити службу. Нічого не змінено.")
    ok = False
    try:
        c = sqlite3.connect(base, timeout=30)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        shutil.copy2(base, tmp / "komirka.db")
        shutil.copy2(req, tmp / "requirements.txt")
        convert(base, want)
        own_db()
        shutil.rmtree(old, ignore_errors=True)
        (APP / "app").rename(old)
        shutil.copytree(src / "app", APP / "app")
        subprocess.run(["chmod", "-R", "a+rX", APP / "app"], check=True)
        ok = install(src)
    finally:
        if not ok and (tmp / "requirements.txt").is_file():
            print("Повертаю попередню версію й базу.")
            systemctl("stop")
            for x in DATA.glob("komirka.db-*"):
                x.unlink()
            shutil.copy2(tmp / "komirka.db", base)
            own_db()
            if old.is_dir():
                shutil.rmtree(APP / "app", ignore_errors=True)
                old.rename(APP / "app")
            shutil.copy2(tmp / "requirements.txt", req)
            subprocess.run([APP / "venv/bin/pip", "install", "-q", "--disable-pip-version-check", "-r", req])
        if not ok:
            systemctl("start")
        shutil.rmtree(old, ignore_errors=True)
    return ok


def run(a):
    now, tty = installed(), sys.stdin.isatty()
    pick = {"v": "", "refs": [os.environ.get("KOMIRKA_URL") or "refs/heads/main"]}  # остання версія
    want = (a.version or "").lower().removeprefix("v")
    if want == "latest":
        want, tty = "", False
    if a.list or want or (tty and not a.force):
        print("Дивлюся, які версії є")
        try:
            vs = versions()
            if not vs:
                raise ValueError("у репозиторії немає версій")
        except (OSError, ValueError) as e:
            if a.list or want:
                raise Stop(f"Не вдалося отримати список версій з GitHub: {e}. Спробуй пізніше.")
            print(f"Список версій недоступний ({e}), беру останню.")
            vs = []
        if a.list:
            return show(vs, now)
        if want:
            hit = [x for x in vs if x["v"] == want]
            if not hit:
                raise Stop(f"Версії {want} немає на GitHub. Список: update --list")
            pick = hit[0]
        elif vs:
            pick = choose(vs, now)
    elif a.force and now and not want:
        print("Перевстановлюю останню версію")
    if pick["v"] and pick["v"] == now and not a.force:
        print(f"Версію {now} вже встановлено. Встановити ще раз: update --force {now}")
        return
    with tempfile.TemporaryDirectory(prefix="komirka-") as t:
        tmp = Path(t)
        src, new = download(pick["refs"], pick["v"], tmp)
        if new == now and not a.force:
            print(f"Уже встановлено останню версію: {now}")
            return
        older = bool(now) and key(new) < key(now)
        have, need = db_schema(DATA / "komirka.db"), schema_of(src)
        lower = have > need
        if older or lower:
            print(f"\nПовернення з {now} на {new}.")
            if lower:
                if any(n not in DOWN for n in range(have, need, -1)):
                    raise Stop("Ця команда не вміє повернути базу так далеко. Спершу онови Комірку до останньої версії.")
                print("У старішій версії:")
                for n in range(have, need, -1):
                    print(f"  - {DOWN[n][0]}")
            print("Деталі, місця, фото й покупки залишаться. Перед зміною буде зроблено копію даних.")
            if not a.yes:
                if not sys.stdin.isatty():
                    raise Stop("Щоб підтвердити без запитань, додай --yes.")
                if input("Продовжити? [т/Н]: ").strip().lower() not in ("т", "так", "y", "yes"):
                    raise Stop("Нічого не змінено.")
        print(f"Встановлюю {new}" + (f", зараз {now}" if now else ""))
        me = Path(__file__).read_text("utf-8")
        try:
            ok = install_older(src, need, tmp) if lower else install(src)
        finally:
            if older or lower:
                put_self(me)  # стара версія поставила б свою команду без вибору версій
        if not ok:
            raise Stop("Встановлення не вдалося. Журнал: journalctl -u komirka -n 50")
        if older or lower:
            print("Повернутися на новішу: update")


def main():
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", line_buffering=True)
    p = argparse.ArgumentParser(prog="update", description="Оновити Комірку або перейти на іншу версію.")
    p.add_argument("version", nargs="?", help="наприклад 1.8.1; latest — остання без запитань")
    p.add_argument("--list", action="store_true", help="показати версії й вийти")
    p.add_argument("--force", action="store_true", help="встановити ще раз ту саму версію")
    p.add_argument("--yes", action="store_true", help="не питати підтвердження, коли повертаєшся на старішу")
    a = p.parse_args()
    if os.geteuid() != 0:
        raise Stop("Запусти від root.")
    run(a)


if __name__ == "__main__":
    try:
        main()
    except Stop as e:
        sys.exit(str(e))
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nПерервано.")
