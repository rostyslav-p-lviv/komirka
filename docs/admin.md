# Адміністрування

[← README](../README.md)

## Встановлення без запитань

Значення беруться зі змінних:

```bash
var_auto=1 var_ip=192.168.1.50/24 var_gateway=192.168.1.1 var_disk=10 \
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/rostyslav-p-lviv/komirka/main/ct/komirka.sh)"
```

| Змінна | Типово | Опис |
|---|---|---|
| `var_auto` | `0` | `1` — не питати нічого |
| `var_ctid` | наступний вільний | ID контейнера |
| `var_hostname` | `komirka` | ім'я |
| `var_cpu` / `var_ram` / `var_disk` | `1` / `512` / `6` | ядра, МБ, ГБ |
| `var_ip` | `dhcp` | або з маскою: `192.168.1.50/24` |
| `var_gateway` | — | обов'язково для постійної IP |
| `var_bridge` | перший `vmbr*` | мережевий міст |
| `var_storage` / `var_template_storage` | перше придатне | сховища контейнера й шаблону |
| `var_port` | `8080` | від 1024 |
| `var_password` | створюється | щонайменше 8 символів |
| `var_backup_dir` | — | папка хоста, у контейнері буде `/mnt/backup` |

На Proxmox VE 9 береться Debian 13, на VE 8 — Debian 12.

## Без Proxmox або в наявний контейнер

Debian 12 чи 13, від root:

```bash
apt install -y curl
mkdir komirka && curl -fsSL https://github.com/rostyslav-p-lviv/komirka/archive/refs/heads/main.tar.gz | tar xz -C komirka --strip-components=1
bash komirka/install.sh
```

Інший порт: `PORT=8090 bash komirka/install.sh`.

## Оновлення

У контейнері `update`, з хоста `pct exec ID -- komirka-update`. Скрипт бере гілку `main`, порівнює версію й:

1. робить копію даних у `/var/lib/komirka/backups/before-update-*.zip` (зберігаються п'ять останніх);
2. встановлює бібліотеки й новий код;
3. оновлює базу під час запуску.

Пароль, порт і дані зберігаються. Якщо встановлення зірветься, знову запуститься попередня служба. `komirka-update --force` перевстановлює ту саму версію.

## Команди в контейнері

| Дія | Команда |
|---|---|
| Новий пароль | `komirka-password` |
| Журнал | `journalctl -u komirka -n 100` |
| Стан | `systemctl status komirka` |
| Перезапуск | `systemctl restart komirka` |
| Перевірка роботи | `curl http://127.0.0.1:8080/healthz` → `ok` |

| Шлях | Що там |
|---|---|
| `/opt/komirka` | програма |
| `/var/lib/komirka/komirka.db` | база |
| `/var/lib/komirka/files` | фото, схеми, datasheet |
| `/var/lib/komirka/backups` | локальні копії |
| `/etc/systemd/system/komirka.service` | служба, тут і порт |

## Якщо щось не працює

| Проблема | Рішення |
|---|---|
| `update: command not found` | `/usr/local/bin/komirka-update`. Якщо файла немає, виконай команди з розділу «Без Proxmox або в наявний контейнер» |
| `update` каже, що версія остання | зміни ще не в гілці `main` або не змінено `VERSION` в `app/config.py` |
| Сторінка не відкривається | `systemctl status komirka`, потім журнал. Перевір IP: `hostname -I` |
| QR не відкривається | телефон має бути в домашньому Wi-Fi, а адреса в QR — збігатися з адресою контейнера |
| Забагато спроб входу | зачекай 15 хвилин або перезапусти службу |
| Червоне попередження про копії | [підключення NAS](backup.md#підключення-nas) |
| ШІ не заповнює картки | [довідка про ШІ](ai.md#якщо-щось-не-працює) |
| Після оновлення старий вигляд | онови сторінку в браузері без кешу (Ctrl+F5) |

## Безпека

- Один пароль, зберігається як хеш scrypt. Після 5 невдалих спроб за 15 хвилин вхід з цієї адреси блокується. Вхід діє 90 днів.
- Служба працює від окремого користувача без прав root.
- Ключі ШІ зберігаються в базі контейнера відкритим текстом, але не показуються в інтерфейсі й не потрапляють у резервні копії. Копії самого контейнера (vzdump) їх містять.
- Сторінки магазинів не можуть спрямувати додаток на адреси домашньої мережі.
- Трафік іде через HTTP без шифрування. **Не відкривай порт в інтернет:** для доступу ззовні використовуй WireGuard або Tailscale.
