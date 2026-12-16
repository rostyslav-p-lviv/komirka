"""python -m app.cli set-password | has-password | backup"""
import getpass
import os
import sys

from . import auth, db


def main():
    if sys.argv[1:] not in (["set-password"], ["has-password"], ["backup"]):
        print("Команди: set-password, has-password, backup")
        return 2
    db.init()
    if sys.argv[1] == "backup":
        from datetime import datetime
        from . import backup, config
        print(backup.make_zip(config.LOCAL_BACKUPS / f"before-update-{datetime.now():%Y%m%d-%H%M%S}.zip"))
        return 0
    with db.tx() as c:
        if sys.argv[1] == "has-password":
            return 0 if db.settings(c).get("password") else 1
        pw = os.environ.get("KOMIRKA_PASSWORD")
        if pw is None:
            pw = getpass.getpass("Новий пароль (мінімум 8 символів): ")
            if getpass.getpass("Повтори пароль: ") != pw:
                print("Паролі не збігаються.")
                return 1
        try:
            auth.set_password(c, pw)
        except ValueError as e:
            print(e)
            return 1
    print("Пароль збережено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
