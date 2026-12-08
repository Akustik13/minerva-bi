"""
jlcpcb/services/part_images.py — 🖼 фото деталей JLCPCB у Minerva (оцінка BOM 🟩 JLCPCB і майстер нового замовлення).

Пошук сайту jlcpcb.com віддає фото деталі лише ПІДПИСАНИМ посиланням сховища JLCPCB (Alibaba OSS:
minImageAccessIdUrl — 96 px, productBigImageAccessIdUrl — 900 px; `x-oss-expires=1800` — 30 хв, без підпису — 403),
тож саме посилання зберігати не можна. parts_api.normalize кладе його в p["image_src"] + "image_at" (коли прочитано),
а тут фото копіюється в MEDIA_ROOT/thumbs/jlc/<C-номер>.jpg|png (тека thumbs/ публічна, як мініатюри товарів —
tabele/media.PUBLIC), зменшене до SIZE px, і далі завжди відкривається з Minerva.

  existing(code)            — /media/thumbs/jlc/<код>.<ext>, якщо фото вже є, інакше '';
  fill(items, report=None)  — для деталей (normalize / compact майстра / деталь оцінки jlc_parts.part — код у "code"
                              або "mouser_pn"): є файл → item["image"]; немає, а посилання ще свіже (FRESH_SECONDS) →
                              завантажити (WORKERS потоків), item["image"]; "image_src" / "image_at" прибираються
                              (підписаного посилання в базі не лишається);
  backfill(items, client)   — деталям без фото (знайдені за C-номером через Open API JLCPCB — там фото немає) —
                              пошук сайту за C-номером (раз на секунду, до LOOKUP_MAX), потім fill.

Завантажується лише https з хостів *.aliyuncs.com (сховище JLCPCB), без переадресацій, ≤ MAX_BYTES, формат — за
першими байтами (JPEG / PNG / GIF / WEBP), не вийшло — пауза FAIL_TTL для цього коду.
"""
from __future__ import annotations

import io
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings

logger = logging.getLogger(__name__)

DIR = "thumbs/jlc"
SIZE = 240                     # px — мініатюра в таблиці і збільшене при наведенні
FRESH_SECONDS = 25 * 60        # підписане посилання діє 30 хв
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT = 10
WORKERS = 6
FAIL_TTL = 3600
LOOKUP_MAX = 60                # пошуків сайту за C-номером за один запуск
EXTS = ("jpg", "png")
HOST_RE = re.compile(r"(?:^|\.)aliyuncs\.com$")
CODE_RE = re.compile(r"^C\d{1,12}$")
USER_AGENT = "Mozilla/5.0 (Minerva ERP; JLCPCB part image)"


def _code(item) -> str:
    code = str((item or {}).get("code") or (item or {}).get("mouser_pn") or "").strip().upper()
    return code if CODE_RE.match(code) else ""


def _folder() -> str:
    return os.path.join(str(settings.MEDIA_ROOT), *DIR.split("/"))


def existing(code) -> str:
    code = str(code or "").strip().upper()
    if not CODE_RE.match(code):
        return ""
    for ext in EXTS:
        path = os.path.join(_folder(), f"{code}.{ext}")
        if os.path.isfile(path):
            return f"{settings.MEDIA_URL}{DIR}/{code}.{ext}?v={int(os.path.getmtime(path))}"
    return ""


def _src_ok(src) -> bool:
    try:
        u = urllib.parse.urlsplit(str(src or ""))
    except ValueError:
        return False
    return u.scheme == "https" and bool(HOST_RE.search((u.hostname or "").lower()))


def _fresh(item) -> bool:
    try:
        return time.time() - float(item.get("image_at") or 0) < FRESH_SECONDS
    except (TypeError, ValueError):
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D102 — переадресацій не виконуємо
        return None


def _download(src) -> bytes:
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(src, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
    with opener.open(req, timeout=TIMEOUT) as resp:
        data = resp.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("too big")
    return data


def _kind(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"GIF8" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return "other"
    return ""


def _shrink(data: bytes) -> tuple:
    """(байти, розширення): зменшено до SIZE px; прозорість — PNG, інакше JPEG."""
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.width * img.height > 40_000_000:
        raise ValueError("too many pixels")
    img.thumbnail((SIZE, SIZE))
    out = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P") and ("transparency" in img.info or img.mode in ("RGBA", "LA")):
        img.convert("RGBA").save(out, "PNG", optimize=True)
        return out.getvalue(), "png"
    img.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue(), "jpg"


def _save(code, src) -> str:
    """Завантажити фото деталі → URL у Minerva або '' (невдача — пауза FAIL_TTL для коду)."""
    from core.shared_cache import cache
    fail_key = f"jlc-img-fail:{code}"
    if cache.get(fail_key):
        return ""
    try:
        data = _download(src)
        if not _kind(data):
            raise ValueError("not an image")
        body, ext = _shrink(data)
        os.makedirs(_folder(), exist_ok=True)
        path = os.path.join(_folder(), f"{code}.{ext}")
        tmp = f"{path}.{os.getpid()}.part"
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, path)
        for other in EXTS:                       # той самий код в іншому форматі — прибрати
            if other != ext:
                try:
                    os.remove(os.path.join(_folder(), f"{code}.{other}"))
                except OSError:
                    pass
        return existing(code)
    except Exception as e:  # noqa: BLE001 — фото лише прикраса: без нього оцінка працює
        logger.info("jlc image %s: %s", code, e)
        cache.set(fail_key, 1, FAIL_TTL)
        return ""


def fill(items, report=None) -> list:
    """Поставити item["image"] (файл у Minerva) усім деталям, для яких фото є або його ще можна завантажити."""
    items = [it for it in (items or []) if isinstance(it, dict)]
    todo = {}
    for it in items:
        code = _code(it)
        if code and not existing(code) and code not in todo and _fresh(it):
            src = it.get("image_src") or ""
            if _src_ok(src):
                todo[code] = src
    if todo:
        if report and len(todo) > 5:
            report(f"🖼 Фото деталей JLCPCB: {len(todo)}")
        with ThreadPoolExecutor(max_workers=min(WORKERS, len(todo))) as pool:
            list(pool.map(lambda kv: _save(*kv), todo.items()))
    for it in items:
        code = _code(it)
        url = existing(code) if code else ""
        if url:
            it["image"] = url
        elif str(it.get("image") or "").startswith(f"{settings.MEDIA_URL}{DIR}/"):
            it["image"] = ""                     # файл прибрали
        it.pop("image_src", None)
        it.pop("image_at", None)
    return items


def backfill(items, client=None, report=None, limit=LOOKUP_MAX) -> int:
    """Деталям без фото (Open API JLCPCB фото не віддає) — пошук сайту за C-номером і fill. → скільки знайдено."""
    from jlcpcb.services import parts_api
    want = []
    for it in items or []:
        code = _code(it)
        if code and not it.get("image") and code not in want:
            url = existing(code)
            if url:
                it["image"] = url
            else:
                want.append(code)
    if not want:
        return 0
    client = client or parts_api.Client()
    if not getattr(client, "site_enabled", False):
        return 0
    found = {}
    for i, code in enumerate(want[:limit], 1):
        if report and i % 10 == 1:
            report(f"🖼 Фото деталей JLCPCB: {i} / {min(len(want), limit)}")
        try:
            for p in client.site_part(code):
                found[code] = p
        except parts_api.PartsAPIError:
            break
    fill(list(found.values()))
    got = 0
    for it in items:
        code = _code(it)
        url = existing(code) if code in found else ""
        if url:
            it["image"] = url
            got += 1
    return got
