"""Завантажені файли: зображення перекодовуються, PDF перевіряється за сигнатурою."""
import io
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
