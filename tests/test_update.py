"""Команда update: вибір версії, повернення бази назад, відкат. GitHub, служба й install.sh імітовані."""
import importlib.util
import io
import json
import sqlite3
import sys
import tarfile
import types
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from app import db  # noqa: E402

ROOT = Path(__file__).parent.parent


def commit(sha, parent, day):
    return {"sha": sha, "parents": [{"sha": parent}], "commit": {"committer": {"date": f"2026-12-{day}T10:00:00Z"}}}


def code(version, schema, updater=True):
    f = {"app/config.py": f'VERSION = "{version}"\n', "app/db.py": f"SCHEMA_VERSION = {schema}\n", "install.sh": "", "requirements.txt": version}
    return f | ({"update.py": ""} if updater else {})


# три версії; у c15 версія та сама, що й у c16 (виправлення після випуску), p20 — код 1.8.1 безпосередньо перед 1.9.0
CODE = {"refs/heads/main": code("1.10.0", 4), "c30": code("1.10.0", 4), "p30": code("1.9.0", 4), "c20": code("1.9.0", 4),
        "p20": code("1.8.1", 3, False), "c16": code("1.8.1", 3, False), "p16": code("1.8.1", 3, False), "c15": code("1.8.1", 3, False)}
COMMITS = [commit("c30", "p30", 30), commit("c20", "p20", 20), commit("c16", "p16", 16), commit("c15", "p15", 15), commit("bad", "x", 10)]


@pytest.fixture
def up(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("komirka_update", ROOT / "update.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.APP, m.DATA, m.SELF = tmp_path / "opt", tmp_path / "data", tmp_path / "bin"
    (m.APP / "app").mkdir(parents=True)
    (m.DATA / "backups").mkdir(parents=True)
    m.calls, m.answers, m.ok, m.tty = [], [], True, True
    setup(m, "1.9.0")

    def get(url):
        m.calls.append(url)
        if "/commits?" in url:
            return json.dumps(COMMITS).encode()
        if "/archive/" in url:
            files = CODE[url.split("/archive/")[1].removesuffix(".tar.gz")]
            b = io.BytesIO()
            with tarfile.open(fileobj=b, mode="w:gz") as t:
                for n, s in files.items():
                    i = tarfile.TarInfo("komirka-x/" + n)
                    i.size = len(s.encode())
                    t.addfile(i, io.BytesIO(s.encode()))
            return b.getvalue()
        sha = url.split("/")[-3]
        if sha not in CODE:
            raise urllib.error.HTTPError(url, 404, "", {}, None)
        return CODE[sha]["app/config.py"].encode()

    def install(src):
        m.calls.append(("install", m.version_in((src / "app/config.py").read_text("utf-8")), m.db_schema(m.DATA / "komirka.db")))
        m.SELF.write_text("команда зі старої версії", "utf-8")
        return m.ok

    real = m.subprocess.run

    def run(a, **kw):
        if "app.cli" in a:
            z = m.DATA / "backups/before-update-20261216-100000.zip"
            z.write_text("копія")
            return types.SimpleNamespace(returncode=0, stdout=f"{z}\n")
        if str(a[0]).endswith("pip"):
            return m.calls.append("pip")
        return real(a, **kw)

    monkeypatch.setattr(m, "get", get)
    monkeypatch.setattr(m, "install", install)
    monkeypatch.setattr(m, "systemctl", lambda act: m.calls.append(act) or True)
    monkeypatch.setattr(m, "own_db", lambda: None)
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(run=run, PIPE=-1))
    monkeypatch.setattr("builtins.input", lambda q="": m.answers.pop(0))
    monkeypatch.setattr(m.sys, "stdin", types.SimpleNamespace(isatty=lambda: m.tty))
    monkeypatch.delenv("KOMIRKA_URL", raising=False)

    def go(version=None, **kw):
        m.run(types.SimpleNamespace(**{"version": version, "list": False, "force": False, "yes": False, **kw}))
    m.go = go
    m.installs = lambda: [c for c in m.calls if c[0] == "install"]
    return m


def setup(m, version):
    (m.APP / "app/config.py").write_text(f'VERSION = "{version}"\n')
    (m.APP / "requirements.txt").write_text(version)
    c = sqlite3.connect(m.DATA / "komirka.db")
    c.execute("PRAGMA journal_mode=WAL")
    db.migrate(c)
    c.execute("INSERT INTO parts(name,deleted) VALUES('У кошику','2026-12-01T00:00:00')")
    c.execute("INSERT INTO drafts(kind) VALUES('tidy')")
    c.commit()
    c.close()


def test_versions_and_menu(up, capsys):
    vs = up.versions()
    assert [(x["v"], x["date"], x["refs"][0]) for x in vs] == [
        ("1.10.0", "30.12.2026", "refs/heads/main"), ("1.9.0", "20.12.2026", "p30"), ("1.8.1", "16.12.2026", "p20")]
    up.go(list=True)
    t = capsys.readouterr().out
    assert "1.10.0" in t and "остання" in t and "встановлено" in t and not up.installs()
    for answers, want in (([""], "1.10.0"), (["1"], "1.10.0"), (["9", "v1.10.0"], "1.10.0")):
        up.calls.clear()
        up.answers[:] = answers
        up.go()
        assert up.installs() == [("install", want, 4)]
    up.answers[:] = ["q"]
    with pytest.raises(up.Stop, match="не змінено"):
        up.go()
    up.calls.clear()
    up.answers[:] = ["2"]
    up.go()  # вибрано встановлену
    assert not up.installs() and "--force 1.9.0" in capsys.readouterr().out
    up.go("1.9.0", force=True)
    assert up.installs() == [("install", "1.9.0", 4)]
    with pytest.raises(up.Stop, match="1.0.5 немає"):
        up.go("1.0.5")


def test_latest_without_questions(up, monkeypatch, capsys):
    up.tty = False
    up.go()
    assert up.installs() == [("install", "1.10.0", 4)] and not any("/commits" in c for c in up.calls)
    up.tty = True
    up.go("latest")
    assert len(up.installs()) == 2
    get = up.get

    def broken(url):
        if "/commits" in url:
            raise urllib.error.HTTPError(url, 403, "rate limit", {}, None)
        return get(url)
    monkeypatch.setattr(up, "get", broken)
    up.go()  # GitHub не віддав список: остання версія однаково ставиться
    assert len(up.installs()) == 3 and "беру останню" in capsys.readouterr().out
    with pytest.raises(up.Stop, match="Спробуй пізніше"):
        up.go("1.8.1")


def test_downgrade(up, capsys):
    base = up.DATA / "komirka.db"
    up.answers[:] = ["н"]
    with pytest.raises(up.Stop, match="не змінено"):
        up.go("1.8.1")
    assert "історія кількості" in capsys.readouterr().out and up.db_schema(base) == 4 and "stop" not in up.calls
    up.tty = False
    with pytest.raises(up.Stop, match="--yes"):
        up.go("1.8.1")
    up.go("v1.8.1", yes=True)
    assert up.installs() == [("install", "1.8.1", 3)]  # стара версія бачить уже стару базу
    assert up.installed() == "1.8.1" and not (up.APP / "app.old").exists()
    assert up.SELF.read_text("utf-8") == (ROOT / "update.py").read_text("utf-8")  # вибір версії лишився
    assert [x.name for x in (up.DATA / "backups").iterdir()] == ["before-downgrade-1.9.0-20261216-100000.zip"]
    c = sqlite3.connect(base)
    assert c.execute("SELECT name FROM parts").fetchall() == [("У кошику",)] and not c.execute("SELECT 1 FROM drafts").fetchone()
    c.row_factory = sqlite3.Row
    db.migrate(c)  # і знову вперед
    assert c.execute("SELECT deleted FROM parts").fetchone()[0] == "" and c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_failed_downgrade_rolls_back(up):
    up.ok = False
    with pytest.raises(up.Stop, match="не вдалося"):
        up.go("1.8.1", yes=True)
    c = sqlite3.connect(up.DATA / "komirka.db")
    assert up.installed() == "1.9.0" and c.execute("SELECT deleted FROM parts").fetchone()[0].startswith("2026")
    assert c.execute("PRAGMA user_version").fetchone()[0] == 4 and (up.APP / "requirements.txt").read_text() == "1.9.0"
    assert up.calls[-1] == "start" and not (up.APP / "app.old").exists()


def test_every_schema_can_go_back(tmp_path, up):
    assert set(up.DOWN) == set(range(2, db.SCHEMA_VERSION + 1))  # нова схема без кроку назад зламає update
    shape = lambda c: sorted((t, tuple(sorted(r[1] for r in c.execute(f"PRAGMA table_info({t})"))))
                             for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    p = tmp_path / "x.db"
    c = sqlite3.connect(p)
    db.migrate(c)
    c.close()
    want = sqlite3.connect(":memory:")
    want.executescript(db.SCHEMA)
    up.convert(p, 1)
    assert shape(sqlite3.connect(p)) == shape(want) and up.db_schema(p) == 1


def test_installer_replaces_updater_atomically():
    s = (ROOT / "install.sh").read_text("utf-8")
    assert "> /usr/local/bin/komirka-update\n" not in s and "mv -f /usr/local/bin/komirka-update.new /usr/local/bin/komirka-update" in s
