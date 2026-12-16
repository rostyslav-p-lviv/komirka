"""Резервні копії: zip з базою, фото та PDF. Ключі ШІ, пароль і сеанси в архів не потрапляють."""
import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from . import config, db, files, quota, search, web

router = APIRouter()
MARKER = ".komirka"
NAME_RE = re.compile(r"^komirka-\d{8}-\d{6}\.zip$")
PRIVATE = ("password", "cloudflare_account", "custom_base", *(f"{p}_key" for p in db.AI))
LOCAL_KEYS = PRIVATE + ("base_url", "backup_dir", "backup_enabled", "backup_time", "backup_keep", "backup_last_ok",
                        "backup_last_error", "backup_last_try")
lock = threading.Lock()


class BackupError(Exception):
    pass


def make_zip(dest: Path):
    """Створює архів у тимчасовому файлі поруч, тоді перейменовує — недописаної копії не буде."""
    snap = config.TMP / f"{uuid.uuid4().hex}.db"
    part = dest.with_name(dest.name + ".part")
    try:
        src, dst = db.connect(), sqlite3.connect(snap)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.execute("PRAGMA secure_delete=ON")
            dst.execute("DELETE FROM sessions")
            dst.execute(f"DELETE FROM settings WHERE key IN ({','.join('?' * len(PRIVATE))})", PRIVATE)
            dst.commit()
            dst.execute("VACUUM")
            dst.row_factory = sqlite3.Row
            names = {r[0] for r in dst.execute("SELECT stored FROM files")} | {
                x for r in dst.execute("SELECT photo,data FROM drafts") for x in files.of_draft(r)}
            count = dst.execute("SELECT count(*) FROM parts").fetchone()[0]
        finally:
            src.close()
            dst.close()
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", json.dumps({"app": "komirka", "version": config.VERSION,
                       "created": datetime.now().isoformat(timespec="seconds"), "parts": count}))
            z.write(snap, "komirka.db")
            for n in sorted(names):
                for x in {n} if n.endswith(".pdf") else {n, files.thumb(n)}:
                    if (config.FILES / x).is_file():
                        z.write(config.FILES / x, f"files/{x}", zipfile.ZIP_STORED)
        with open(part, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(part, dest)
    finally:
        snap.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
    return dest


def target(st):
    return Path(st["backup_dir"]) if st["backup_dir"] else config.LOCAL_BACKUPS


def prepare_dir(path):
    """Перевіряє папку на запис і ставить мітку. Без мітки копія не пишеться: так видно, що NAS відключився."""
    p = Path(path)
    if not p.is_absolute():
        raise BackupError("Вкажи повний шлях, наприклад /mnt/backup.")
    if not p.is_dir():
        raise BackupError(f"Папки {p} немає в контейнері. Перевір підключення NAS за інструкцією.")
    try:
        t = p / f".test-{uuid.uuid4().hex}"
        t.write_bytes(b"ok")
        t.unlink()
        (p / MARKER).write_text("Папка резервних копій Комірки. Не видаляй цей файл.\n")
    except OSError as e:
        raise BackupError(f"Немає права запису в {p} ({e.strerror}). Перевір uid=101500 у параметрах підключення.")


def run(st):
    d = target(st)
    if st["backup_dir"]:
        if not d.is_dir() or not (d / MARKER).is_file():
            raise BackupError(f"Папка {d} недоступна: схоже, NAS не підключено.")
    with lock:
        try:
            p = make_zip(d / f"komirka-{datetime.now():%Y%m%d-%H%M%S}.zip")
        except OSError as e:
            raise BackupError(f"Не вдалося записати копію: {e.strerror or e}")
        keep = web.i(st["backup_keep"], 14, 1, 365)
        for old in sorted((x for x in d.iterdir() if NAME_RE.match(x.name)), reverse=True)[keep:]:
            old.unlink(missing_ok=True)
    return p


def run_logged():
    with db.tx() as c:
        st = db.settings(c)
        db.set_settings(c, backup_last_try=datetime.now().isoformat(timespec="seconds"))
    try:
        p = run(st)
    except Exception as e:
        msg = str(e) if isinstance(e, BackupError) else f"Помилка копіювання: {type(e).__name__}: {e}"
        with db.tx() as c:
            db.set_settings(c, backup_last_error=msg)
        raise BackupError(msg)
    with db.tx() as c:
        db.set_settings(c, backup_last_ok=datetime.now().isoformat(timespec="seconds"), backup_last_error="")
    return p


def due(st, now):
    if st["backup_enabled"] != "1":
        return False
    h, m = map(int, st["backup_time"].split(":"))
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    parse = lambda v: datetime.fromisoformat(v) if v else datetime.min
    if parse(st["backup_last_ok"]) >= slot:
        return False
    return now - parse(st["backup_last_try"]) >= timedelta(hours=1) or parse(st["backup_last_try"]) < slot


def scheduled():
    with db.tx() as c:
        st = db.settings(c)
    if due(st, datetime.now()):
        try:
            run_logged()
        except BackupError:
            pass


def restore(path: Path):
    """Відновлює дані з архіву. Поточний пароль, ключі ШІ та налаштування копій лишаються."""
    work = config.TMP / uuid.uuid4().hex
    work.mkdir()
    try:
        try:
            z = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError):
            raise BackupError("Це не архів Комірки або файл пошкоджено.")
        with z:
            names = z.namelist()
            if "komirka.db" not in names or "manifest.json" not in names:
                raise BackupError("Це не архів Комірки.")
            if sum(i.file_size for i in z.infolist()) > shutil.disk_usage(config.DATA).free:
                raise BackupError("Замало місця на диску, щоб відновити цю копію.")
            (work / "files").mkdir()
            try:
                with z.open("komirka.db") as a, open(work / "k.db", "wb") as b:
                    shutil.copyfileobj(a, b)
                for n in names:
                    if n.startswith("files/") and files.STORED_RE.match(n[6:]):
                        with z.open(n) as a, open(work / "files" / n[6:], "wb") as b:
                            shutil.copyfileobj(a, b)
            except (zipfile.BadZipFile, OSError, EOFError) as e:
                raise BackupError(f"Архів пошкоджено: {e}")
        try:
            new = db.connect(work / "k.db")
            try:
                if new.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise BackupError("База в архіві пошкоджена.")
                if new.execute("PRAGMA user_version").fetchone()[0] < 1:
                    raise BackupError("База в архіві не від Комірки.")
                db.migrate(new)
                new.execute("SELECT count(*) FROM parts").fetchone()
                with lock:
                    make_zip(config.LOCAL_BACKUPS / f"before-restore-{datetime.now():%Y%m%d-%H%M%S}.zip")
                    with db.tx() as c:
                        keep = {r[0]: r[1] for r in c.execute("SELECT key,value FROM settings") if r[0] in LOCAL_KEYS}
                        sess = [tuple(r) for r in c.execute("SELECT token_hash,expires,flash FROM sessions")]
                    new.execute(f"DELETE FROM settings WHERE key IN ({','.join('?' * len(LOCAL_KEYS))})", LOCAL_KEYS)
                    db.set_settings(new, **keep)
                    new.execute("DELETE FROM sessions")
                    new.executemany("INSERT INTO sessions VALUES(?,?,?)", sess)
                    new.execute("UPDATE drafts SET status='queued' WHERE status='working'")
                    for r in new.execute("SELECT id FROM parts").fetchall():
                        search.reindex(new, r[0])
                    new.commit()
                    # нові файли кладемо до підміни бази: імена унікальні, старі картки не постраждають
                    for x in (work / "files").iterdir():
                        os.replace(x, config.FILES / x.name)
                    live = sqlite3.connect(config.DB_PATH, timeout=30)
                    try:
                        new.backup(live)
                    finally:
                        live.close()
                    quota.forget()
                    used = {r[0] for r in new.execute("SELECT stored FROM files")}
                    used |= {x for r in new.execute("SELECT photo,data FROM drafts") for x in files.of_draft(r)}
                    used |= {files.thumb(x) for x in used if x and not x.endswith(".pdf")}
                    for x in config.FILES.iterdir():
                        if files.STORED_RE.match(x.name) and x.name not in used:
                            x.unlink()
                    for old in sorted(config.LOCAL_BACKUPS.glob("before-restore-*.zip"), reverse=True)[3:]:
                        old.unlink()
            finally:
                new.close()
        except sqlite3.Error as e:
            raise BackupError(f"Не вдалося прочитати базу з архіву: {e}")
        except RuntimeError as e:
            raise BackupError(str(e))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def listing(st):
    d, out = target(st), []
    try:
        for x in sorted(d.iterdir(), reverse=True):
            if NAME_RE.match(x.name):
                out.append({"name": x.name, "mb": x.stat().st_size / 1e6,
                            "when": datetime.strptime(x.name[8:23], "%Y%m%d-%H%M%S").strftime("%d.%m.%Y %H:%M")})
    except OSError:
        pass
    return out


@router.get("/backup")
def page(request: Request):
    with db.tx() as c:
        st = db.settings(c)
    fmt = lambda v: datetime.fromisoformat(v).strftime("%d.%m.%Y %H:%M") if v else ""
    return web.render(request, "backup.html", st=st, items=listing(st), last_ok=fmt(st["backup_last_ok"]),
                      now=datetime.now().strftime("%H:%M"), local=str(config.LOCAL_BACKUPS), nav="settings")


@router.post("/backup/settings")
def save(request: Request, f=Depends(web.form)):
    d, t = web.s(f, "backup_dir", 300), web.s(f, "backup_time", 5)
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        return web.go(request, "/backup", "Час має бути у вигляді 03:30.", "err")
    if d:
        try:
            prepare_dir(d)
        except BackupError as e:
            return web.go(request, "/backup", str(e), "err")
    with db.tx() as c:
        db.set_settings(c, backup_dir=d, backup_time=t, backup_keep=web.i(f.get("backup_keep"), 14, 1, 365),
                        backup_enabled="1" if f.get("backup_enabled") else "0", backup_last_error="")
    return web.go(request, "/backup", "Налаштування копій збережено.")


@router.post("/backup/run")
def run_now(request: Request):
    try:
        p = run_logged()
    except BackupError as e:
        return web.go(request, "/backup", str(e), "err")
    return web.go(request, "/backup", f"Копію створено: {p.name}")


@router.post("/backup/download")
def download():
    tmp = config.TMP / f"dl-{uuid.uuid4().hex}.zip"
    with lock:
        make_zip(tmp)
    return FileResponse(tmp, filename=f"komirka-{datetime.now():%Y%m%d-%H%M%S}.zip", media_type="application/zip",
                        background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)))


def existing(name):
    with db.tx() as c:
        st = db.settings(c)
    p = target(st) / name
    if not NAME_RE.match(name) or not p.is_file():
        raise HTTPException(404)
    return p


@router.get("/backup/file/{name}")
def get_file(name: str):
    return FileResponse(existing(name), filename=name, media_type="application/zip")


@router.post("/backup/restore")
def do_restore(request: Request, f=Depends(web.form)):
    up, tmp = web.uploads(f, "archive"), None
    try:
        if up:
            tmp = config.TMP / f"up-{uuid.uuid4().hex}.zip"
            with open(tmp, "wb") as b:
                shutil.copyfileobj(up[0].file, b)
            restore(tmp)
        elif web.s(f, "name"):
            restore(existing(web.s(f, "name")))
        else:
            raise BackupError("Вибери файл архіву.")
    except BackupError as e:
        return web.go(request, "/backup", str(e), "err")
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)
    return web.go(request, "/", "Дані відновлено. Стан до відновлення збережено в контейнері.")
