#!/usr/bin/env bash
# Встановлення або оновлення Комірки в Debian 12/13 (LXC). Запускати від root у розпакованій теці.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/komirka
DATA=/var/lib/komirka
REPO="${KOMIRKA_REPO:-rostyslav-p-lviv/komirka}"
UNIT=/etc/systemd/system/komirka.service
# Під час оновлення зберігаємо порт, вибраний раніше
PORT="${PORT:-$(sed -n 's/^ExecStart=.* --port \([0-9]*\).*/\1/p' "$UNIT" 2>/dev/null || true)}"
PORT="${PORT:-8080}"
if ! [[ "$PORT" =~ ^[0-9]{4,5}$ ]] || ((PORT < 1024 || PORT > 65535)); then echo "Порт має бути від 1024 до 65535."; exit 1; fi
[ "$(id -u)" = 0 ] || { echo "Запусти від root."; exit 1; }
[ "$SRC" != "$APP" ] || { echo "Розпакуй архів не в $APP, а в іншу теку, наприклад /root/komirka."; exit 1; }

echo "1/5 Системні пакунки"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv ca-certificates >/dev/null
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Потрібен Python 3.11 або новіший (Debian 12 чи 13)."; exit 1; }

echo "2/5 Користувач і теки"
# Сталий uid 1500: на хості Proxmox він відповідає 101500, це потрібно для прав на папку NAS
if ! id komirka >/dev/null 2>&1; then
  getent group komirka >/dev/null || groupadd --gid 1500 komirka
  useradd --uid 1500 --gid komirka --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin komirka
fi
install -d -o komirka -g komirka -m 700 "$DATA"
as_app() { (cd "$APP" && setpriv --reuid=komirka --regid=komirka --clear-groups env HOME="$DATA" KOMIRKA_DATA="$DATA" "$@"); }

if [ -f "$DATA/komirka.db" ] && [ -x "$APP/venv/bin/python" ]; then
  echo "    Знайдено наявні дані, роблю копію перед оновленням"
  as_app venv/bin/python -m app.cli backup
  find "$DATA/backups" -name 'before-update-*.zip' | sort -r | tail -n +6 | xargs -r rm -f
  # Якщо оновлення зірветься, стара версія знову запуститься
  # shellcheck disable=SC2154
  trap 'rc=$?; if [ "$rc" != 0 ]; then echo "Оновлення не вдалося, запускаю службу знову."; systemctl start komirka || true; fi' EXIT
  systemctl stop komirka || true
fi

echo "3/5 Додаток і бібліотеки"
install -d -m 755 "$APP"
rm -rf "$APP/app.new"
cp -R "$SRC/app" "$APP/app.new"
cp "$SRC/requirements.txt" "$APP/"
python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --disable-pip-version-check -r "$APP/requirements.txt"
rm -rf "$APP/app"
mv "$APP/app.new" "$APP/app"
chmod -R a+rX "$APP"

echo "4/5 Пароль"
cat > /usr/local/bin/komirka-password <<EOF
#!/bin/sh
# Задати новий пароль для входу в Комірку
cd $APP && exec setpriv --reuid=komirka --regid=komirka --clear-groups env HOME=$DATA KOMIRKA_DATA=$DATA venv/bin/python -m app.cli set-password
EOF
chmod 755 /usr/local/bin/komirka-password
if ! as_app venv/bin/python -m app.cli has-password; then
  if [ -n "${KOMIRKA_PASSWORD:-}" ]; then
    KOMIRKA_PASSWORD="$KOMIRKA_PASSWORD" as_app venv/bin/python -m app.cli set-password
  elif [ -t 0 ]; then
    until as_app venv/bin/python -m app.cli set-password; do :; done
  else
    GEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
    KOMIRKA_PASSWORD="$GEN" as_app venv/bin/python -m app.cli set-password
    echo "    Створено пароль: $GEN"
  fi
fi

cat > /usr/local/bin/komirka-update <<EOF
#!/usr/bin/env bash
# Оновити Комірку з GitHub. --force перевстановлює навіть ту саму версію.
set -euo pipefail
[ "\$(id -u)" = 0 ] || { echo "Запусти від root."; exit 1; }
URL="\${KOMIRKA_URL:-https://github.com/$REPO/archive/refs/heads/main.tar.gz}"
T="\$(mktemp -d)"; trap 'rm -rf "\$T"' EXIT
echo "Перевіряю нову версію"
python3 -c 'import shutil,sys,urllib.request as u; shutil.copyfileobj(u.urlopen(sys.argv[1], timeout=60), open(sys.argv[2], "wb"))' "\$URL" "\$T/k.tgz" \\
  || { echo "Не вдалося завантажити \$URL"; exit 1; }
mkdir "\$T/src"; tar xzf "\$T/k.tgz" -C "\$T/src" --strip-components=1
ver() { sed -n 's/^VERSION = "\(.*\)"/\1/p' "\$1/app/config.py"; }
NEW="\$(ver "\$T/src")"; OLD="\$(ver $APP)"
[ -n "\$NEW" ] || { echo "В архіві немає Комірки."; exit 1; }
if [ "\$NEW" = "\$OLD" ] && [ "\${1:-}" != "--force" ]; then echo "Уже встановлено останню версію: \$OLD"; exit 0; fi
echo "Оновлюю \$OLD -> \$NEW"
KOMIRKA_REPO="$REPO" bash "\$T/src/install.sh"
EOF
chmod 755 /usr/local/bin/komirka-update
# Посилання в /usr/bin: у сеансі pct enter теки /usr/local/bin може не бути в PATH
ln -sfn /usr/local/bin/komirka-update /usr/bin/komirka-update
ln -sfn /usr/local/bin/komirka-password /usr/bin/komirka-password
# Коротка команда update, як у Helper-Scripts, якщо її не зайняв інший додаток
if [ ! -e /usr/bin/update ]; then ln -sfn /usr/local/bin/komirka-update /usr/bin/update; fi

echo "5/5 Служба"
cat > "$UNIT" <<EOF
[Unit]
Description=Komirka, облік радіодеталей
After=network-online.target
Wants=network-online.target

[Service]
User=komirka
Group=komirka
WorkingDirectory=$APP
Environment=KOMIRKA_DATA=$DATA TMPDIR=$DATA/tmp PYTHONDONTWRITEBYTECODE=1
ExecStart=$APP/venv/bin/uvicorn app.main:app --host 0.0.0.0 --port $PORT --no-access-log --timeout-graceful-shutdown 10
Restart=always
RestartSec=3
NoNewPrivileges=yes
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q komirka
systemctl restart komirka
for _ in $(seq 20); do
  if python3 -c "import urllib.request as u; u.urlopen('http://127.0.0.1:$PORT/healthz', timeout=2)" 2>/dev/null; then
    IP="$(hostname -I | awk '{print $1}')"
    echo; echo "Готово. Відкрий http://$IP:$PORT"; exit 0
  fi
  sleep 1
done
echo "Служба не відповідає. Подивись журнал: journalctl -u komirka -n 50"; exit 1
