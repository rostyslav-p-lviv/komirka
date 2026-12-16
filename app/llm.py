"""Безкоштовні сервіси ШІ: список моделей, автоматичний вибір, ліміти, паралельна робота.

Кожен сервіс одночасно виконує один запит, а різні сервіси працюють паралельно. Модель, яка вичерпала ліміт,
зникла або не відповідає, тимчасово відкладається, і запит іде до наступної."""
import base64
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

import httpx

from . import quota

log = logging.getLogger("komirka")


@dataclass(frozen=True)
class P:
    name: str
    base: str
    key_url: str
    limits: str
    seeds: tuple = ()        # поки список моделей ще не завантажено
    gap: float = 2           # секунд між запитами
    images: int = 5          # найбільше зображень в одному запиті
    shared: bool = False     # ліміт спільний для всіх моделей сервісу
    max_tokens: int = 0      # 0 — не передавати
    bonus: int = 0


PROVIDERS = {
    "gemini": P("Gemini", "https://generativelanguage.googleapis.com/v1beta", "https://aistudio.google.com/apikey",
                "Найкраще читає фото й замовлення. Ліміт для кожної моделі окремий.",
                ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"), 12, 30, bonus=20),
    "groq": P("Groq", "https://api.groq.com/openai/v1", "https://console.groq.com/keys",
              "Дуже швидкий. Близько 100 запитів на день, великі сторінки може не прийняти.",
              ("qwen/qwen3.8-27b", "openai/gpt-oss-120b"), 6, 3),
    "cloudflare": P("Cloudflare Workers AI", "https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1",
                    "https://dash.cloudflare.com/profile/api-tokens",
                    "10 000 «нейронів» на добу: орієнтовно 10–20 карток. Потрібні ID акаунта й токен із правом Workers AI.",
                    ("@cf/qwen/qwen3.8-27b", "@cf/openai/gpt-oss-120b"), 2, 5, True, 6000),
    "openrouter": P("OpenRouter", "https://openrouter.ai/api/v1", "https://openrouter.ai/keys",
                    "Багато моделей за одним ключем, до 50 запитів на день. Беремо лише моделі з нульовою ціною.",
                    ("openrouter/free",), 4, 8, True),
    "nvidia": P("NVIDIA NIM", "https://integrate.api.nvidia.com/v1", "https://build.nvidia.com/settings/api-keys",
                "Великий каталог, приблизно до 40 запитів на хвилину. Не всі моделі безкоштовні, зайві відсіються самі.",
                ("google/gemma-4-31b-it", "openai/gpt-oss-120b"), 2, 4, max_tokens=8192),
    "sambanova": P("SambaNova", "https://api.sambanova.ai/v1", "https://cloud.sambanova.ai/apis",
                   "Швидкий, але лише 20 запитів на день.", ("gemma-4-31B-it", "gpt-oss-120b"), 4, 2),
    "cohere": P("Cohere", "https://api.cohere.ai/compatibility/v1", "https://dashboard.cohere.com/api-keys",
                "Пробний ключ: 1000 запитів на місяць.", ("command-a-vision-07-2025", "command-a-03-2025"), 4, 4, True),
    "mistral": P("Mistral", "https://api.mistral.ai/v1", "https://console.mistral.ai/api-keys",
                 "Безкоштовний доступ то є, то немає: джерела розходяться. Якщо ключ не працює, сервіс просто пропускається.",
                 ("mistral-medium-latest", "mistral-small-latest"), 2, 8, True),
    "custom": P("Свій сервіс", "", "", "Будь-який сервіс, сумісний з OpenAI, зокрема Ollama у домашній мережі.", (), 0, 8),
}
TIMEOUT = httpx.Timeout(120, connect=15)


class AIError(Exception):
    pass


class RateLimited(AIError):
    def __init__(self, msg, wait=60):
        super().__init__(msg)
        self.wait = wait


class CallError(AIError):
    """kind: rate, daily, auth, pay, gone, large, image, server, net, other"""
    def __init__(self, kind, msg, wait=0.0):
        super().__init__(msg)
        self.kind, self.wait = kind, wait


def client(timeout=TIMEOUT):
    return httpx.Client(timeout=timeout)


def base_of(st, pid):
    return (st["custom_base"] if pid == "custom" else PROVIDERS[pid].base.replace("{account}", st["cloudflare_account"])).rstrip("/")


def configured(st, pid=None):
    """Сервіс увімкнено й має все потрібне. Без pid — список таких сервісів."""
    if pid is None:
        return [p for p in PROVIDERS if configured(st, p)]
    if st[f"{pid}_on"] != "1":
        return False
    if pid == "custom":
        return bool(st["custom_base"])
    return bool(st[f"{pid}_key"]) and (pid != "cloudflare" or bool(st["cloudflare_account"]))


# ---------- вибір моделей ----------

NOT_CHAT = re.compile(r"embed|whisper|tts|guard|moderat|rerank|image|imagen|veo|lyria|audio|live|ocr|speech|robotic|safety|safeguard|"
                      r"reward|coder|codestral|devstral|leanstral|voxtral|math|nano-banana|computer-use|decision|clef|transcri|"
                      r"parakeet|orpheus|compound|translat|retriev|parse|detect|bge|lora|sql|aya|r7b|-base$|roleplay|medical|"
                      r"antigravity|deep-research|fugu", re.I)
SEES = re.compile(r"gemini|gemma-?[34]|qwen-?3\.[5-9]|[-_]vl|vl[-_]|vision|pixtral|mistral-(small|medium|large)|ministral|llama-4|"
                  r"kimi-k(2\.[5-9]|3)|llava|minicpm-v|muse-spark|internvl|phi-4-multimodal|omni|openrouter/free", re.I)
FAMILIES = [(re.compile(rx, re.I), s) for rx, s in (
    (r"kimi-k3", 88), (r"mistral-large", 85), (r"deepseek-v", 84), (r"glm-5", 84), (r"kimi-k2", 82), (r"mistral-medium", 82),
    (r"qwen-?3\.[5-9].*(max|plus|397b|235b|122b)", 85), (r"qwen-?3\.[5-9]", 80), (r"muse-spark", 80), (r"gpt-oss-120b", 74),
    (r"gemma-?4-(31|26)b", 76), (r"nemotron.*(ultra|super)", 74), (r"llama-4-maverick", 70), (r"minimax", 74),
    (r"command-a-vision", 66), (r"command-a", 70), (r"mistral-small", 68), (r"qwen-?3", 66), (r"llama-4", 64), (r"gemma-?3-27b", 62),
    (r"llama-3\.3-70b", 60), (r"hunyuan|hy3|step-|ling-|mimo", 62), (r"nemotron", 55), (r"gpt-oss-20b", 50), (r"openrouter/free", 45))]


def grade(pid, mid):
    """Оцінка придатності моделі для карток; None — не брати автоматично."""
    if NOT_CHAT.search(mid):
        return None
    low = mid.lower()
    if pid == "gemini":
        # лише сімейства з безкоштовним рівнем: Flash, Flash-Lite, Hydrogen, Gemma
        m = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-(flash-lite|flash|hydrogen)(-preview.*|-\d+)?", low)
        if m:
            return 100 + 3 * float(m[1]) - (25 if m[2] == "flash-lite" else 0) - (2 if m[3] else 0)
        m = re.match(r"gemma-(\d+)-(\d+)b", low)
        return 60 + 2 * int(m[1]) if m and int(m[2]) >= 20 else None
    score = next((s for rx, s in FAMILIES if rx.search(low)), 30)
    size = [int(x) for x in re.findall(r"(?<![\d.a-z])(\d+)b(?![a-z])", low)]
    if size and max(size) < 12:
        return 20 if pid == "custom" else None
    v = re.search(r"[a-z-](\d\.\d)", low)
    return score + (float(v[1]) / 2 if v else 0)


def parse_models(pid, data):
    """Відповідь сервісу зі списком моделей → [{id, vision, score}], найкращі першими."""
    out = []
    items = data.get("data") or data.get("models") or data.get("result") or []
    for m in items if isinstance(items, list) else []:
        if not isinstance(m, dict):
            continue
        mid, vision = str(m.get("id") or m.get("name") or ""), None
        if pid == "gemini":
            mid = mid.removeprefix("models/")
            if "generateContent" not in (m.get("supportedGenerationMethods") or []):
                continue
        elif pid == "openrouter":
            pr = m.get("pricing") or {}
            try:
                if float(pr.get("prompt", 1)) or float(pr.get("completion", 1)):
                    continue
            except (TypeError, ValueError):
                continue
            arch = m.get("architecture") or {}
            vision = "image" in (arch.get("input_modalities") or [])
            if "text" not in (arch.get("output_modalities") or ["text"]):
                continue
        elif pid == "cloudflare":
            mid = str(m.get("name") or "")
            task = (m.get("task") or {}).get("name", "")
            if task not in ("Text Generation", "Image-Text-to-Text", "Image-to-Text"):
                continue
            props = {str(x.get("property_id")): str(x.get("value")).lower() for x in m.get("properties") or [] if isinstance(x, dict)}
            price = next((x.get("value") for x in m.get("properties") or [] if isinstance(x, dict) and x.get("property_id") == "price"), None)
            if props.get("vision") == "true" or task == "Image-Text-to-Text":
                vision = True
        elif pid == "mistral":
            cap = m.get("capabilities") or {}
            if cap.get("completion_chat") is False:
                continue
            vision = cap.get("vision")
        elif pid == "cohere":
            mid = str(m.get("name") or "")
            if m.get("endpoints") and "chat" not in m["endpoints"]:
                continue
            vision = True if "vision" in (m.get("features") or []) else None
        elif pid == "groq" and m.get("active") is False:
            continue
        s = grade(pid, mid) if mid else None
        if s is not None:
            out.append({"id": mid, "vision": bool(SEES.search(mid)) if vision is None else bool(vision), "score": round(s, 2)})
            if pid == "cloudflare" and isinstance(price, list):
                by = {str(x.get("unit", "")).lower(): x.get("price") for x in price if isinstance(x, dict)}
                io = [next((v for k, v in by.items() if w in k and "cache" not in k and isinstance(v, (int, float))), None)
                      for w in ("input", "output")]
                if None not in io:
                    out[-1]["price"] = io
    uniq = {m["id"]: m for m in out}
    return sorted(uniq.values(), key=lambda m: (-m["score"], m["id"]))[:80]


def fetch_models(st, pid):
    key = st[f"{pid}_key"]
    auth = {"Authorization": f"Bearer {key}"} if key else {}
    b = base_of(st, pid)
    url, params, head = f"{b}/models", {}, auth
    if pid == "gemini":
        params, head = {"pageSize": 1000}, {"x-goog-api-key": key}
    elif pid == "cloudflare":
        url, params = b.removesuffix("/v1") + "/models/search", {"per_page": 100}
    elif pid == "cohere":
        url, params = "https://api.cohere.com/v1/models", {"endpoint": "chat", "page_size": 100}
    with client(httpx.Timeout(40, connect=10)) as h:
        r = h.get(url, params=params, headers=head)
    check_status(r, PROVIDERS[pid].name, False)
    try:
        models = parse_models(pid, r.json())
    except (ValueError, AttributeError, TypeError):
        models = []
    if not models:
        raise AIError(f"{PROVIDERS[pid].name}: сервіс не показав жодної придатної моделі.")
    return models


def models_of(st, pid):
    """Моделі, які можна пробувати: закріплена або чотири найкращі."""
    lst = (json.loads(st[f"{pid}_list"] or "{}").get("models") or
           [{"id": x, "vision": bool(SEES.search(x)), "score": grade(pid, x) or 30} for x in PROVIDERS[pid].seeds])
    pin = st[f"{pid}_pin"]
    if pin:
        return [next((m for m in lst if m["id"] == pin), {"id": pin, "vision": True, "score": 90})]
    best = lst[:4]
    if not any(m["vision"] for m in best):
        best += [m for m in lst if m["vision"]][:2]
    if pid == "gemini" and not any("lite" in m["id"] for m in best):  # у Flash-Lite денний ліміт значно більший
        best += [m for m in lst if "lite" in m["id"]][:1]
    return best


# ---------- запит ----------

def _text_of_error(r):
    try:
        j = r.json()
        e = j.get("error") or (j.get("errors") or [None])[0] or j.get("message") or j.get("detail") or j
        if isinstance(e, dict):
            meta = e.get("metadata") if isinstance(e.get("metadata"), dict) else {}
            e = f"{e.get('message') or e.get('msg') or e} {meta.get('raw') or ''}"
        return " ".join(str(e).split())[:400]
    except (ValueError, AttributeError, IndexError, KeyError, TypeError):
        return " ".join(r.text.split())[:200]


def check_status(r, who, images, code=None):
    code = code or r.status_code
    if code == 200:
        return
    m = _text_of_error(r)
    low = (m + " " + r.text[:3000]).lower()
    has = lambda rx: re.search(rx, low) is not None
    if code in (400, 413, 422, 429) and has(r"request too large|context.{0,20}(length|window)|maximum context|too many tokens|payload too large"):
        raise CallError("large", f"{who}: запит завеликий для цієї моделі.")
    if code == 413:
        raise CallError("large", f"{who}: запит завеликий для цієї моделі.")
    if code == 429 and r.headers.get("x-ratelimit-limit-req-minute") == "0":
        raise CallError("pay", f"{who}: на безкоштовному рівні запити не дозволено.")
    if code == 429:
        w = 0.0
        if re.fullmatch(r"\d+(\.\d+)?", r.headers.get("retry-after", "")):
            w = float(r.headers["retry-after"])
        else:
            g = re.search(r"(?:retry|try again) in (?:(\d+)m)?([\d.]+)\s*s", low) or re.search(r'"retrydelay":\s*"()([\d.]+)s"', low)
            if g:
                w = int(g[1] or 0) * 60 + float(g[2]) + 1
        if has(r"limit: 0\b"):
            raise CallError("gone", f"{who}: модель недоступна на безкоштовному рівні.")
        if has(r"per[- ]?day|daily|\brpd\b|\btpd\b|per[- ]?month|monthly"):
            raise CallError("daily", f"{who}: денний ліміт вичерпано.", w)
        raise CallError("rate", f"{who}: забагато запитів.", w)
    if code == 402:
        raise CallError("pay", f"{who}: сервіс просить оплату.")
    if has(r"daily free allocation"):
        raise CallError("daily", f"{who}: денний ліміт вичерпано.")
    if code == 401 or has(r"api key not valid|invalid api key|api_key_invalid|authentication error"):
        raise CallError("auth", f"{who}: ключ не прийнято.")
    if images and code in (400, 404, 415, 422) and has(r"image|vision|multimodal|modalit|content must be a string|content.{0,20}str"):
        raise CallError("image", f"{who}: модель не приймає ці зображення.")
    if code in (404, 410) or code in (400, 403) and has(
            r"model.{0,60}(not |decommission|deprecat|no longer|retired|unavailable)|does not exist|paid plan|workers paid"):
        raise CallError("gone", f"{who}: модель більше недоступна.")
    if code == 403:
        raise CallError("auth", f"{who}: доступ заборонено. {m[:150]}")
    if code >= 500 or code == 408:
        raise CallError("server", f"{who}: сервіс тимчасово не працює (код {code}).")
    raise CallError("other", f"{who}: помилка {code}. {m[:200]}")


def label(pid, mid):
    return f"{PROVIDERS[pid].name}, {mid.split('/')[-1]}"


def call(st, pid, mid, prompt, images, timeout=TIMEOUT):
    who, key = label(pid, mid), st[f"{pid}_key"]
    b64 = [base64.b64encode(x).decode() for x in images]
    try:
        with client(timeout) as h:
            if pid == "gemini":
                ps = [{"inline_data": {"mime_type": "image/jpeg", "data": x}} for x in b64] + [{"text": prompt}]
                body = {"contents": [{"role": "user", "parts": ps}]}
                if not mid.startswith("gemma"):
                    body["generationConfig"] = {"responseMimeType": "application/json"}
                r = h.post(f"{base_of(st, pid)}/models/{mid}:generateContent", headers={"x-goog-api-key": key}, json=body)
            else:
                content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + x}} for x in b64]
                content = content + [{"type": "text", "text": prompt}] if b64 else prompt
                body = {"model": mid, "messages": [{"role": "user", "content": content}]}
                if PROVIDERS[pid].max_tokens:
                    body["max_tokens"] = PROVIDERS[pid].max_tokens
                head = {"Authorization": f"Bearer {key}"} if key else {}
                r = h.post(f"{base_of(st, pid)}/chat/completions", headers={**head, "X-Title": "Komirka"}, json=body)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise CallError("net", f"{who}: " + ("не відповів вчасно." if isinstance(e, httpx.TimeoutException) else "немає зв'язку."))
    quota.note(pid, mid, r, tokens(r) if r.status_code == 200 else None,
               next((m.get("price") for m in models_of(st, pid) if m["id"] == mid), None) if pid == "cloudflare" else None)
    check_status(r, who, bool(images))
    try:
        j = r.json()
        if pid == "gemini":
            c = j["candidates"][0]
            cut = c.get("finishReason") == "MAX_TOKENS"
            t = "".join(p.get("text", "") for p in c["content"]["parts"] if not p.get("thought"))
        else:
            if j.get("error") and not j.get("choices"):  # OpenRouter інколи віддає помилку з кодом 200
                code = j["error"].get("code") if isinstance(j["error"], dict) else None
                check_status(r, who, bool(images), code if isinstance(code, int) and code >= 400 else 500)
            c = j["choices"][0]
            cut = c.get("finish_reason") == "length"
            t = c["message"]["content"]
            if isinstance(t, list):
                t = "".join(x.get("text", "") for x in t if isinstance(x, dict))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise CallError("other", f"{who}: незрозуміла відповідь.")
    if cut:
        raise CallError("large", f"{who}: відповідь обірвалася.")
    if not isinstance(t, str) or not t.strip():
        raise CallError("other", f"{who}: порожня відповідь.")
    return t


def tokens(r):
    try:
        j = r.json()
        u = j.get("usage") or j.get("usageMetadata") or {}
        return (int(u.get("prompt_tokens") or u.get("promptTokenCount") or 0),
                int(u.get("completion_tokens") or (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0)))
    except (ValueError, TypeError, AttributeError):
        return 0, 0


def parse_json(t):
    """Дістає JSON навіть із тексту з ```-огорожею або поясненнями."""
    t = re.sub(r"<think>.*?</think>", "", t, flags=re.S)
    dec = json.JSONDecoder()
    best = None
    i = 0
    while i < len(t):
        if t[i] in "{[":
            try:
                v, end = dec.raw_decode(t, i)
                if best is None or end - i > best[0]:
                    best = (end - i, v)
                i = end
                continue
            except ValueError:
                pass
        i += 1
    if best is None:
        raise AIError("ШІ повернув відповідь не у форматі JSON.")
    return best[1]


# ---------- розподіл запитів ----------

def day_reset(pid):
    """Коли приблизно поновиться денний ліміт."""
    if pid in ("gemini", "cloudflare", "openrouter"):
        return quota.day_reset(pid) + 120
    return time.time() + 3600


class Pool:
    def __init__(self):
        self.cond = threading.Condition()
        self.clear()

    def clear(self):
        self.busy, self.last, self.cool = set(), {}, {}
        self.blind, self.error = set(), {}

    def reset(self, pid):
        """Ключ або налаштування змінено: забуваємо старі помилки."""
        with self.cond:
            for d in (self.cool,):
                for k in [k for k in d if k[0] == pid]:
                    del d[k]
            self.blind = {k for k in self.blind if k[0] != pid}
            self.error.pop(pid, None)
            self.cond.notify_all()

    def until(self, pid, mid):
        return max(self.cool.get((pid, "*"), (0,))[0], self.cool.get((pid, mid), (0,))[0], quota.blocked_until(pid, mid))

    def dead(self, pid, mid):
        return any(len(x := self.cool.get((pid, k), ())) == 4 and x[3] in ("auth", "pay", "gone") and x[0] > time.time()
                   for k in ("*", mid))

    def options(self, st, images, skip=()):
        """Усе, що в принципі може виконати запит, найкраще першим."""
        out = []
        for pid in configured(st):
            p = PROVIDERS[pid]
            if images > p.images:
                continue
            for m in models_of(st, pid):
                if self.dead(pid, m["id"]):  # ключ не прийнято, модель зникла: чекати нема чого
                    continue
                if (pid, m["id"]) in skip or images and (not m["vision"] or (pid, m["id"]) in self.blind):
                    continue
                # рештки дефіцитних моделей лишаємо для фото й замовлень, а звичайні картки віддаємо іншим
                out.append((m["score"] + p.bonus - (60 if not images and quota.scarce(pid, m["id"]) else 0), pid, m["id"]))
        return sorted(out, key=lambda x: -x[0])

    def reserve(self, st, images=0, best=False, skip=()):
        """Займає вільний сервіс. best — чекати найкращий, а не брати перший-ліпший."""
        with self.cond:
            now = time.time()
            for _, pid, mid in self.options(st, images, skip):
                if self.until(pid, mid) > now:
                    continue
                if pid in self.busy or now - self.last.get(pid, 0) < PROVIDERS[pid].gap:
                    if best:
                        return None
                    continue
                self.busy.add(pid)
                return pid, mid
        return None

    def release(self, pid):
        with self.cond:
            self.busy.discard(pid)
            self.cond.notify_all()

    def wait_left(self, st, images=0, skip=()):
        """None — нікому виконати; 0 — є кому; інакше секунд до поновлення лімітів."""
        with self.cond:
            ts = [self.until(pid, mid) for _, pid, mid in self.options(st, images, skip)]
        return max(0, min(ts) - time.time()) if ts else None

    def cooling(self, st, images):
        """Скільки чекати на найближчу модель, що тимчасово відкладена; 0 — таких немає."""
        with self.cond:
            left = [self.until(pid, mid) - time.time() for _, pid, mid in self.options(st, images)]
        return min((x for x in left if x > 0), default=0)

    def broken(self, st):
        with self.cond:
            return list(dict.fromkeys(v[1] for k, v in self.cool.items() if k[0] in configured(st) and self.dead(*k)))

    def ok(self, pid, mid):
        with self.cond:
            self.cool.pop((pid, mid), None)
            self.cool.pop((pid, "*"), None)
            self.error.pop(pid, None)

    def fail(self, pid, mid, e):
        """Відкладає модель або весь сервіс залежно від причини. True — варто оновити список моделей."""
        p, now = PROVIDERS[pid], time.time()
        with self.cond:
            self.error[pid] = str(e)
            if e.kind == "image":
                self.blind.add((pid, mid))
                return False
            wide = e.kind in ("auth", "pay", "net") or p.shared and e.kind in ("rate", "daily")
            k = (pid, "*" if wide else mid)
            strikes = self.cool.get(k, (0, "", 0))[2]
            back = 2 ** min(strikes, 6)
            t = {"rate": max(e.wait, 20 * back if not e.wait else 0), "daily": max(e.wait, day_reset(pid) - now),
                 "auth": 6 * 3600, "pay": 24 * 3600, "gone": 24 * 3600, "server": 45 * back, "net": 45 * back}.get(e.kind)
            if t:
                self.cool[k] = (now + min(t, 24 * 3600), str(e), strikes + 1, e.kind)
        return e.kind == "gone"

    def status(self, st, pid):
        """Стан для сторінки налаштувань."""
        with self.cond:
            now, ms = time.time(), models_of(st, pid)
            free = [m["id"] for m in ms if self.until(pid, m["id"]) <= now]
            view = []
            for m in ms:
                till = self.until(pid, m["id"])
                u = quota.used(pid, m["id"])
                view.append({"id": m["id"], "vision": m["vision"], "ok": till <= now, "till": till, "rows": quota.rows(pid, m["id"]),
                             "req": u[0], "tok": u[1] + u[2]})
            back = min((self.until(pid, m["id"]) for m in ms), default=0)
            return {"model": (free or [m["id"] for m in ms] or [""])[0], "free": bool(free), "busy": pid in self.busy,
                    "models": view, "shared": quota.rows(pid, "*"), "used": quota.used(pid)[0],
                    "main": quota.main_row(pid, (free or [ms[0]["id"]])[0]) if ms else None, "error": self.error.get(pid, ""),
                    "back": datetime.fromtimestamp(back).strftime("%d.%m %H:%M") if back > now else ""}


pool = Pool()
stale = set()  # сервіси, чий список моделей варто оновити раніше терміну


class Job:
    """Одна чернетка: тримає зайнятий сервіс і пам'ятає, хто вже не впорався."""
    def __init__(self, st, slot=None):
        self.st, self.slot, self.skip = st, slot, set()

    def close(self):
        if self.slot:
            pool.release(self.slot[0])
            self.slot = None

    def _take(self, images, errs, best, idle=None):
        end = time.time() + 90
        while True:
            s = pool.reserve(self.st, images, best, self.skip)
            if s:
                return s
            left = pool.wait_left(self.st, images, self.skip)
            if left is None:
                if not configured(self.st):
                    raise AIError("Не задано ключ ШІ. Додай його в налаштуваннях.")
                cooling = pool.cooling(self.st, images)
                if cooling:  # хтось просто вичерпав ліміт: чернетка почекає в черзі
                    raise RateLimited(" ".join(errs), cooling)
                broken = pool.broken(self.st)
                raise AIError(" ".join(errs or broken) or "Жоден підключений ШІ не приймає стільки зображень. Додай ключ Gemini або менше скріншотів.")
            if left > 5 or time.time() > end:
                raise RateLimited(" ".join(errs) or "Ліміти безкоштовних ШІ вичерпано.", max(left, 5))
            if idle:
                idle(errs[-1] if errs else "")
            with pool.cond:
                pool.cond.wait(1)

    def ask(self, prompt, images=(), check=None, tell=None, best=False):
        """Питає зайнятий сервіс, а в разі невдачі наступні. Повертає (дані, назва моделі)."""
        errs, n = [], len(images)
        if self.slot and not any((p, m) == self.slot for _, p, m in pool.options(self.st, n, self.skip)):
            self.close()
        while len(errs) < 8:
            if not self.slot:
                self.slot = self._take(n, errs, best, getattr(tell, "idle", None))
            pid, mid = self.slot
            pause = PROVIDERS[pid].gap - (time.time() - pool.last.get(pid, 0))
            if pause > 0:
                time.sleep(pause)
            if tell:
                tell(label(pid, mid), errs[-1] if errs else "")
            pool.last[pid] = time.time()
            try:
                data = parse_json(call(self.st, pid, mid, prompt, images))
                data = check(data) if check else data
                pool.ok(pid, mid)
                return data, label(pid, mid)
            except CallError as e:
                if pool.fail(pid, mid, e):
                    stale.add(pid)
                errs.append(str(e))
            except AIError as e:  # відповів, але не тим, що треба
                errs.append(f"{label(pid, mid)}: {e}")
            self.skip.add((pid, mid))
            self.close()
        raise AIError(" ".join(errs))


# ---------- обслуговування ----------

def refresh(st, pids):
    """Оновлює списки моделей паралельно. Повертає {pid: (список або None, помилка)}."""
    def one(pid):
        try:
            return pid, (fetch_models(st, pid), "")
        except AIError as e:
            return pid, (None, str(e))
        except Exception as e:
            log.warning("Список моделей %s: %s", pid, e)
            return pid, (None, f"{PROVIDERS[pid].name}: список моделей не отримано ({type(e).__name__}).")
    if not pids:
        return {}
    with ThreadPoolExecutor(len(pids)) as ex:
        return dict(ex.map(one, pids))


def store_lists(c, res):
    from . import db
    for pid, (models, err) in res.items():
        old = json.loads(db.settings(c)[f"{pid}_list"] or "{}")
        new = {"at": int(time.time()), "models": models or old.get("models") or [], "err": err}
        db.set_settings(c, **{f"{pid}_list": json.dumps(new, ensure_ascii=False)})
        stale.discard(pid)


def check_quota(st):
    """OpenRouter повідомляє залишок окремим запитом."""
    if not configured(st, "openrouter"):
        return
    try:
        with client(httpx.Timeout(15, connect=5)) as h:
            r = h.get(f"{PROVIDERS['openrouter'].base}/key", headers={"Authorization": f"Bearer {st['openrouter_key']}"})
        if r.status_code == 200:
            quota.openrouter(r.json())
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.warning("Залишок OpenRouter: %s", type(e).__name__)


def left_today(st):
    """Скільки карток орієнтовно ще можна заповнити сьогодні: (число, чи є сервіси без відомого ліміту)."""
    xs = [quota.cards_left(p, [m["id"] for m in models_of(st, p)]) for p in configured(st)]
    return sum(x for x in xs if x is not None), None in xs


_checked = 0.0


def refresh_due():
    """Раз на добу, після помилки раз на годину; якщо модель зникла — не частіше ніж раз на 10 хвилин."""
    from . import db
    with db.tx() as c:
        st = db.settings(c)
    global _checked
    if time.time() - _checked > 600:
        _checked = time.time()
        check_quota(st)
    due = []
    for pid in configured(st):
        x = json.loads(st[f"{pid}_list"] or "{}")
        age = time.time() - x.get("at", 0)
        if age > 24 * 3600 or x.get("err") and age > 3600 or pid in stale and age > 600:
            due.append(pid)
    if due:
        res = refresh(st, due)
        with db.tx() as c:
            store_lists(c, res)


def probe(st, pid):
    """Перевіряє сервіс коротким запитом. Повертає текст помилки або порожньо."""
    err = "немає моделей"
    for m in models_of(st, pid)[:3]:
        try:
            parse_json(call(st, pid, m["id"], 'Поверни лише JSON {"ok": true}', (), httpx.Timeout(45, connect=10)))
            pool.ok(pid, m["id"])
            return ""
        except CallError as e:
            pool.fail(pid, m["id"], e)
            err = str(e)
            if e.kind in ("auth", "pay", "net"):
                break
        except AIError as e:
            err = f"{label(pid, m['id'])}: {e}"
    return err
