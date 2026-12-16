"""Завантажені файли: зображення перекодовуються, PDF перевіряється за сигнатурою."""
import io
import json
import re
import uuid

from PIL import Image, ImageOps

from . import config

Image.MAX_IMAGE_PIXELS = 80_000_000
STORED_RE = re.compile(r"^(t_)?[0-9a-f]{32}\.(jpg|png|pdf)$")


class BadFile(ValueError):
    pass


def read_upload(up):
    data = up.file.read(config.MAX_UPLOAD + 1)
    if len(data) > config.MAX_UPLOAD:
        raise BadFile("Файл завеликий: максимум 25 МБ.")
    return data


def save_image(data, max_side=2000):
    try:
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im)
        im.load()
    except Exception:
        raise BadFile("Не вдалося прочитати зображення. Підходять JPG, PNG і WebP.")
    im.thumbnail((max_side, max_side))
    png = im.mode in ("RGBA", "LA", "P")
    ext = "png" if png else "jpg"
    stored = f"{uuid.uuid4().hex}.{ext}"
    im = im.convert("RGBA" if png else "RGB")
    im.save(config.FILES / stored, **({} if png else {"quality": 88}))
    th = im.copy()
    th.thumbnail((480, 480))
    if png:
        bg = Image.new("RGB", th.size, "white")
        bg.paste(th, mask=th.getchannel("A"))
        th = bg
    th.save(config.FILES / f"t_{stored.rsplit('.', 1)[0]}.jpg", quality=82)
    return stored


SHOT_W, TILE_H, OVERLAP = 1600, 1600, 160


def save_shot(data):
    """Скріншот замовлення. Висоту не зменшуємо: на довгих скріншотах інакше не прочитати текст.
    Повертає (ім'я файлу, скільки частин піде до ШІ)."""
    try:
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        im.load()
    except Exception:
        raise BadFile("Не вдалося прочитати скріншот. Підходять JPG, PNG і WebP.")
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, "white")
        bg.paste(im, mask=im.getchannel("A"))
        im = bg
    im = im.convert("RGB")
    if im.width > SHOT_W:
        im = im.resize((SHOT_W, max(1, round(im.height * SHOT_W / im.width))), Image.LANCZOS)
    if im.height > 30000:
        raise BadFile("Скріншот задовгий. Розділи його на кілька.")
    stored = f"{uuid.uuid4().hex}.jpg"
    im.save(config.FILES / stored, quality=90)
    return stored, len(tile_tops(im.height))


def tile_tops(h):
    tops = [0]
    while tops[-1] + TILE_H < h:
        tops.append(tops[-1] + TILE_H - OVERLAP)
    return tops


def shot_count(stored):
    try:
        with Image.open(config.FILES / stored) as im:
            return len(tile_tops(im.height))
    except OSError:
        return 1


def shot_tiles(stored):
    """Частини скріншота згори вниз, із перекриттям, щоб рядок на межі не загубився."""
    with Image.open(config.FILES / stored) as im:
        out = []
        for y in tile_tops(im.height):
            b = io.BytesIO()
            im.crop((0, y, im.width, min(im.height, y + TILE_H))).save(b, "JPEG", quality=88)
            out.append(b.getvalue())
    return out


def of_draft(row):
    """Усі файли чернетки: фото деталі та скріншоти замовлення."""
    shots = json.loads(row["data"] or "{}").get("shots") or []
    return [x for x in [row["photo"], *shots] if x]


def save_pdf(data):
    if b"%PDF-" not in data[:1024]:
        raise BadFile("Datasheet має бути у форматі PDF.")
    stored = f"{uuid.uuid4().hex}.pdf"
    (config.FILES / stored).write_bytes(data)
    return stored


def thumb(stored):
    return f"t_{stored.rsplit('.', 1)[0]}.jpg"


def remove(stored):
    if stored and STORED_RE.match(stored):
        (config.FILES / stored).unlink(missing_ok=True)
        if not stored.endswith(".pdf"):
            (config.FILES / thumb(stored)).unlink(missing_ok=True)
