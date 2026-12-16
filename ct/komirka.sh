#!/usr/bin/env bash
# Комірка: створює LXC у Proxmox VE і встановлює додаток.
# Запуск у shell хоста Proxmox:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/rostyslav-p-lviv/komirka/main/ct/komirka.sh)"
# Без запитань: var_auto=1 та, за потреби, var_ctid, var_hostname, var_cpu, var_ram, var_disk, var_storage,
# var_template_storage, var_bridge, var_ip (dhcp або 192.168.1.50/24), var_gateway, var_port, var_backup_dir.
# License: MIT

set -Eeuo pipefail

REPO="${KOMIRKA_REPO:-rostyslav-p-lviv/komirka}"
BRANCH="${KOMIRKA_BRANCH:-main}"
TITLE="Комірка"
CREATED=""
WORK=""

info() { printf '\033[36m  …  %s\033[0m\n' "$*"; }
ok() { printf '\033[32m  ✓  %s\033[0m\n' "$*"; }
warn() { printf '\033[33m  !  %s\033[0m\n' "$*"; }
die() { printf '\033[31m  ✗  %s\033[0m\n' "$*" >&2; exit 1; }

finish() {
  local rc=$?
  if [ "$rc" != 0 ] && [ -n "$WORK" ] && [ -s "$WORK/log" ]; then
    echo; echo "Останні рядки журналу:"; tail -n 15 "$WORK/log"
  fi
  [ -z "$WORK" ] || rm -rf "$WORK"
  if [ "$rc" != 0 ] && [ -n "$CREATED" ]; then
    echo; warn "Контейнер $CREATED створено, але встановлення не завершено."
    echo "     Видалити його: pct stop $CREATED; pct destroy $CREATED"
  fi
}

# Запускає команду, вивід пише в журнал
run() { "$@" >>"$WORK/log" 2>&1 </dev/null; }

ask() { # ask "питання" "типове" -> відповідь
  whiptail --title "$TITLE" --inputbox "$1" 11 68 "$2" 3>&1 1>&2 2>&3 || { echo "Скасовано." >&2; exit 1; }
}

pick_storage() { # pick_storage rootdir|vztmpl "питання"
  local -a list=() menu=()
  mapfile -t list < <(pvesm status -content "$1" | awk 'NR>1 && $3=="active" {print $1}')
  [ "${#list[@]}" -gt 0 ] || die "Немає активного сховища з типом вмісту «$1». Увімкни його: Datacenter → Storage."
  if [ "${#list[@]}" = 1 ] || [ "$INTERACTIVE" = 0 ]; then echo "${list[0]}"; return; fi
  local s
  for s in "${list[@]}"; do
    menu+=("$s" "вільно $(pvesm status -storage "$s" | awk 'NR==2 {printf "%.0f ГБ", $6/1048576}')")
  done
  whiptail --title "$TITLE" --menu "$2" 18 68 8 "${menu[@]}" 3>&1 1>&2 2>&3 || { echo "Скасовано." >&2; exit 1; }
}

is_num() { [[ "$1" =~ ^[0-9]+$ ]] && (($1 >= $2 && $1 <= $3)); }

main() {
  # Запущено в самому контейнері, де Комірка вже є: оновлюємо
  if ! command -v pct >/dev/null && [ -x /usr/local/bin/komirka-update ]; then exec /usr/local/bin/komirka-update "$@"; fi

  [ "$(id -u)" = 0 ] || die "Запусти від root у shell хоста Proxmox."
  { command -v pct && command -v pveversion; } >/dev/null || die "Це не хост Proxmox VE."
  [ "$(dpkg --print-architecture)" = amd64 ] || die "Підтримується лише amd64."
  local pve; pve="$(pveversion | sed -n 's#^pve-manager/\([0-9]*\).*#\1#p')"
  is_num "$pve" 8 99 || die "Потрібен Proxmox VE 8 або новіший."
  local debian=12; [ "$pve" -lt 9 ] || debian=13

  INTERACTIVE=1
  if [ "${var_auto:-0}" = 1 ] || [ ! -t 0 ] || ! command -v whiptail >/dev/null; then INTERACTIVE=0; fi
  WORK="$(mktemp -d)"; trap finish EXIT; trap 'exit 130' INT TERM

  local ctid="${var_ctid:-$(pvesh get /cluster/nextid)}" hostname="${var_hostname:-komirka}"
  local cpu="${var_cpu:-1}" ram="${var_ram:-512}" disk="${var_disk:-6}" port="${var_port:-8080}"
  local ip="${var_ip:-dhcp}" gw="${var_gateway:-}" backup="${var_backup_dir:-}" bridge="${var_bridge:-}"
  local store="${var_storage:-}" tstore="${var_template_storage:-}" password="${var_password:-}" mode=default b
  if [ -z "$bridge" ]; then
    for b in /sys/class/net/vmbr*; do [ ! -e "$b" ] || { bridge="${b##*/}"; break; }; done
  fi

  if [ "$INTERACTIVE" = 1 ]; then
    mode="$(whiptail --title "$TITLE" --menu "Встановити Комірку в новий LXC-контейнер?" 13 68 2 \
      default "Типово: Debian $debian, $cpu ядро, $ram МБ, $disk ГБ, DHCP" \
      custom "Вибрати ID, ресурси, IP, папку NAS" 3>&1 1>&2 2>&3)" || { echo "Скасовано."; exit 1; }
    if [ "$mode" = custom ]; then
      ctid="$(ask "ID контейнера" "$ctid")"
      hostname="$(ask "Ім'я контейнера" "$hostname")"
      cpu="$(ask "Ядер процесора" "$cpu")"
      ram="$(ask "Пам'ять, МБ (не менше 256)" "$ram")"
      disk="$(ask "Диск, ГБ (фото й datasheet лежать тут)" "$disk")"
      bridge="$(ask "Мережевий міст" "$bridge")"
      ip="$(ask "IP-адреса: dhcp або з маскою, наприклад 192.168.1.50/24. Адреса має бути постійною, її закодовано в QR." "$ip")"
      [ "$ip" = dhcp ] || gw="$(ask "Шлюз (зазвичай адреса роутера)" "${gw:-${ip%.*}.1}")"
      port="$(ask "Порт додатка" "$port")"
      backup="$(ask "Папка на цьому хості для резервних копій, наприклад підключений NAS /mnt/komirka-backup. Порожньо: налаштую пізніше." "$backup")"
    fi
    while [ -z "$password" ]; do
      password="$(whiptail --title "$TITLE" --passwordbox "Пароль для входу в додаток, мінімум 8 символів. Порожньо: створю сам і покажу наприкінці." 11 68 3>&1 1>&2 2>&3)" || { echo "Скасовано."; exit 1; }
      [ -n "$password" ] || break
      if [ "${#password}" -lt 8 ]; then
        whiptail --title "$TITLE" --msgbox "Пароль закороткий: потрібно щонайменше 8 символів." 8 60; password=""; continue
      fi
      if [ "$password" != "$(whiptail --title "$TITLE" --passwordbox "Повтори пароль" 9 68 3>&1 1>&2 2>&3)" ]; then
        whiptail --title "$TITLE" --msgbox "Паролі не збігаються." 8 60; password=""
      fi
    done
  fi

  is_num "$ctid" 100 999999999 || die "Неправильний ID контейнера: $ctid"
  if pct status "$ctid" >/dev/null 2>&1 || { command -v qm >/dev/null && qm status "$ctid" >/dev/null 2>&1; }; then die "ID $ctid уже зайнятий."; fi
  [[ "$hostname" =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]] || die "Ім'я контейнера: лише латинські літери, цифри й дефіс."
  is_num "$cpu" 1 128 || die "Неправильна кількість ядер: $cpu"
  is_num "$ram" 256 1048576 || die "Пам'ять має бути щонайменше 256 МБ."
  is_num "$disk" 3 8192 || die "Диск має бути щонайменше 3 ГБ."
  is_num "$port" 1024 65535 || die "Порт має бути від 1024 до 65535."
  [ -n "$bridge" ] && [ -e "/sys/class/net/$bridge" ] || die "Мережевого мосту «$bridge» немає."
  if [ "$ip" != dhcp ]; then
    [[ "$ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$ ]] || die "IP потрібна з маскою, наприклад 192.168.1.50/24."
    [[ "$gw" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "Неправильний шлюз: $gw"
  fi
  [ -z "$backup" ] || { [[ "$backup" =~ ^/[A-Za-z0-9._/-]+$ ]] && [ -d "$backup" ]; } || die "Папки $backup на хості немає, або в шляху є пробіли чи інші особливі знаки."
  [ -z "$password" ] || [ "${#password}" -ge 8 ] || die "Пароль має бути не коротший за 8 символів."
  [ -n "$store" ] || store="$(pick_storage rootdir "Сховище для контейнера")"
  [ -n "$tstore" ] || tstore="$(pick_storage vztmpl "Сховище для шаблону Debian")"
  local generated=0
  [ -n "$password" ] || { password="$(tr -dc 'a-km-zA-HJ-NP-Z2-9' < <(head -c 4096 /dev/urandom) | cut -c1-14)"; generated=1; }

  info "Завантажую Комірку з GitHub"
  curl -fsSL --retry 3 "https://github.com/$REPO/archive/refs/heads/$BRANCH.tar.gz" -o "$WORK/komirka.tgz" || die "Не вдалося завантажити https://github.com/$REPO. Репозиторій має бути публічним."
  ok "Комірку завантажено"

  info "Шукаю шаблон Debian $debian"
  run pveam update || warn "Список шаблонів не оновився, беру наявний"
  local tpl
  tpl="$(pveam available --section system | awk '{print $2}' | grep "^debian-$debian-standard_.*amd64" | sort -V | tail -n 1 || true)"
  # Немає зв'язку з каталогом: беремо вже завантажений шаблон
  [ -n "$tpl" ] || tpl="$(pveam list "$tstore" | awk '{print $1}' | sed 's#.*/##' | grep "^debian-$debian-standard_.*amd64" | sort -V | tail -n 1 || true)"
  [ -n "$tpl" ] || die "Шаблон Debian $debian не знайдено."
  if ! grep -qF "$tstore:vztmpl/$tpl " <<<"$(pveam list "$tstore")"; then
    run pveam download "$tstore" "$tpl" || die "Не вдалося завантажити шаблон $tpl."
  fi
  ok "Шаблон: $tpl"

  info "Створюю контейнер $ctid"
  local net="name=eth0,bridge=$bridge,ip=$ip"
  [ "$ip" = dhcp ] || net+=",gw=$gw"
  local -a opts=(--hostname "$hostname" --ostype debian --unprivileged 1 --features nesting=1 --cores "$cpu"
    --memory "$ram" --swap 512 --rootfs "$store:$disk" --net0 "$net" --timezone host --onboot 1
    --description "Комірка, облік радіодеталей. https://github.com/$REPO")
  [ -z "$backup" ] || opts+=(--mp0 "$backup,mp=/mnt/backup")
  run pct create "$ctid" "$tstore:vztmpl/$tpl" "${opts[@]}" || die "Proxmox не створив контейнер."
  CREATED="$ctid"
  run pct start "$ctid" || die "Контейнер не запустився."
  ok "Контейнер $ctid запущено"

  info "Чекаю на мережу в контейнері"
  local n online=0
  for ((n = 0; n < 40; n++)); do
    if run pct exec "$ctid" -- getent ahostsv4 deb.debian.org; then online=1; break; fi
    sleep 2
  done
  [ "$online" = 1 ] || die "У контейнері немає інтернету або DNS. Перевір міст, IP і шлюз."
  ok "Мережа працює"

  info "Встановлюю додаток, це кілька хвилин"
  run pct push "$ctid" "$WORK/komirka.tgz" /root/komirka.tgz || die "Не вдалося передати архів у контейнер."
  run pct exec "$ctid" -- bash -c 'rm -rf /root/komirka-src && mkdir /root/komirka-src && tar xzf /root/komirka.tgz -C /root/komirka-src --strip-components=1' || die "Не вдалося розпакувати архів."
  # Пароль передаємо через stdin, щоб його не було видно в списку процесів
  # shellcheck disable=SC2016
  printf '%s\n' "$password" | pct exec "$ctid" -- env LC_ALL=C.UTF-8 PORT="$port" KOMIRKA_REPO="$REPO" \
    bash -c 'IFS= read -r KOMIRKA_PASSWORD; export KOMIRKA_PASSWORD; bash /root/komirka-src/install.sh' >>"$WORK/log" 2>&1 || die "Встановлення в контейнері не вдалося."
  run pct exec "$ctid" -- rm -rf /root/komirka.tgz /root/komirka-src
  ok "Додаток встановлено"

  local addr mac
  addr="$(pct exec "$ctid" -- hostname -I </dev/null | awk '{print $1}')"
  echo; ok "Готово. Відкрий http://$addr:$port"
  [ "$generated" = 0 ] || echo "     Пароль: $password"
  if [ "$ip" = dhcp ]; then
    mac="$(pct config "$ctid" | sed -n 's/^net0:.*hwaddr=\([0-9A-Fa-f:]*\).*/\1/p')"
    warn "До друку QR-етикеток закріпи на роутері адресу $addr за MAC $mac"
  fi
  [ -z "$backup" ] || echo "     Папка для копій у додатку: /mnt/backup. Увімкни їх: Налаштування → Резервні копії"
  echo "     Оновлення: pct exec $ctid -- komirka-update"
  echo "     Новий пароль: pct exec $ctid -- komirka-password"
}

main "$@"
