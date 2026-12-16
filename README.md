# Комірка

Домашній облік радіодеталей, плат і модулів: картки, місця зберігання, історія покупок, QR-етикетки 40×26 мм, заповнення карток через ШІ, резервні копії.

![Список деталей і сітка органайзера](docs/screenshot.png)

## 1. Встановлення у Proxmox VE

У shell **хоста Proxmox** (Datacenter → вузол → Shell) виконай:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/rostyslav-p-lviv/komirka/main/ct/komirka.sh)"
```

Скрипт створить непривілейований LXC з Debian, встановить додаток і покаже адресу. Потрібен Proxmox VE 8 або 9, amd64.

- **Типово:** 1 ядро, 512 МБ пам'яті, диск 6 ГБ, DHCP, порт 8080.
- **Свої налаштування:** ID, ресурси, постійна IP, порт, папка для резервних копій.

**Постійна IP важлива:** її закодовано в QR на етикетках. Вибери її у своїх налаштуваннях або закріпи адресу на роутері.

Без запитань, зі значеннями зі змінних:

```bash
var_auto=1 var_ip=192.168.1.50/24 var_gateway=192.168.1.1 var_disk=10 \
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/rostyslav-p-lviv/komirka/main/ct/komirka.sh)"
```

Інші змінні: `var_ctid`, `var_hostname`, `var_cpu`, `var_ram`, `var_storage`, `var_template_storage`, `var_bridge`, `var_port`, `var_password`, `var_backup_dir`.

## 2. Оновлення

У контейнері виконай `update`, а з хоста: `pct exec ID -- komirka-update`. Перед оновленням скрипт робить копію даних. Якщо нові бібліотеки не встановляться, запуститься попередня версія.

<details><summary>Встановлення без Proxmox або в наявний контейнер</summary>

Потрібен Debian 12 чи 13, команди виконуй від root:

```bash
apt install -y curl
mkdir komirka && curl -fsSL https://github.com/rostyslav-p-lviv/komirka/archive/refs/heads/main.tar.gz | tar xz -C komirka --strip-components=1
bash komirka/install.sh
```

Інший порт: `PORT=8090 bash komirka/install.sh` (від 1024).

</details>

## 3. Перші кроки

1. **Налаштування → Етикетки:** збережи постійну адресу, наприклад `http://192.168.1.50:8080`.
2. **Налаштування → ШІ:** встав ключ Gemini з aistudio.google.com і натисни «Зберегти й перевірити». За бажанням додай запасний ключ з openrouter.ai.
3. **Місця:** створи кімнати, полиці, ящички, органайзери.
4. **Додати:** за назвою, за фото або зі скріншота чи тексту замовлення.

Поле **«Сайт, де замовляв»**: впиши `arduino.ua` або встав посилання на сторінку товару. Додаток знайде товар через пошук магазину, прочитає сторінку й передасть її ШІ як головне джерело. Магазини із захистом від роботів або сторінками лише на JavaScript (зокрема, зазвичай AliExpress) прочитати не вийде: тоді ШІ заповнить картку зі своїх знань і додаток про це скаже.

Якщо модель зникне або зміниться, натисни «Оновити список моделей» і вибери іншу.

## 4. Резервні копії на NAS

Папку підключає хост і передає в контейнер. У прикладах `210` — це ID контейнера, заміни на свій. Користувач додатка має uid 1500, на хості це **101500**.

**SMB.** На хості Proxmox:

```bash
apt install cifs-utils
mkdir -p /mnt/komirka-backup
printf 'username=КОРИСТУВАЧ\npassword=ПАРОЛЬ\n' > /root/.smb-komirka
chmod 600 /root/.smb-komirka
echo '//192.168.1.10/backup/komirka /mnt/komirka-backup cifs credentials=/root/.smb-komirka,uid=101500,gid=101500,file_mode=0660,dir_mode=0770,_netdev,nofail 0 0' >> /etc/fstab
systemctl daemon-reload
mount /mnt/komirka-backup
pct set 210 -mp0 /mnt/komirka-backup,mp=/mnt/backup
pct reboot 210
```

**NFS.** Замість рядка `cifs`: `192.168.1.10:/backup/komirka /mnt/komirka-backup nfs _netdev,nofail 0 0` (пакунок `nfs-common`). На NAS дозволь запис для uid 101500 або переведи всіх на одного користувача (all squash).

Тоді в додатку: **Налаштування → Резервні копії**, папка `/mnt/backup`, увімкни щоденне копіювання, збережи. Додаток одразу перевірить запис.

У папці з'явиться файл `.komirka`. Якщо його немає, додаток вважає, що NAS відключився, нічого не пише і показує червоне попередження. Після перезавантаження NAS може знадобитися `mount -a` на хості та `pct reboot 210`.

В архіві **немає** пароля й ключів ШІ. Після відновлення на новому контейнері ключі треба ввести знову. Завантажену копію можна відкрити як звичайний zip: база в ній у форматі SQLite.

## 5. Друк етикеток на Zebra GC420d

1. **Етикетки:** познач місця, завантаж PDF, запиши на флешку.
2. На комп'ютері з принтером у налаштуваннях драйвера задай папір **40×26 мм**.
3. Відкрий PDF, вибери масштаб **100% / «Фактичний розмір»** (не «За розміром сторінки»), орієнтація книжкова або альбомна така, щоб етикетка лягла без повороту.
4. Спершу надрукуй одну й перевір QR телефоном. Телефон має бути в домашньому Wi-Fi.

GC420d друкує термоспособом: етикетки тьмяніють від тепла й сонця.

## Обслуговування

| Що | Команда в контейнері |
|---|---|
| Новий пароль, якщо забув | `komirka-password` |
| Журнал | `journalctl -u komirka -n 100` |
| Перезапуск | `systemctl restart komirka` |
| Оновлення | `update` або `komirka-update` |

Дані лежать у `/var/lib/komirka`, програма в `/opt/komirka`.

Додаток працює через звичайний HTTP і розрахований на домашню мережу. Не відкривай його порт в інтернет; для доступу ззовні бери VPN (WireGuard, Tailscale).

## Для розробки

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt pytest
venv/bin/python -m pytest tests
KOMIRKA_DATA=./data venv/bin/python -m app.cli set-password
KOMIRKA_DATA=./data venv/bin/uvicorn app.main:app --reload
```

Щоб оновлення дійшло до встановлених копій, зміни `VERSION` в `app/config.py` і залий у гілку `main`.

Зробив форк? Заміни `rostyslav-p-lviv/komirka` у `ct/komirka.sh`, `install.sh` та `README.md`.

## Ліцензія

[MIT](LICENSE). Шрифти мають власні вільні ліцензії, вони лежать поруч із файлами шрифтів.
