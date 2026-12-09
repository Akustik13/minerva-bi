"""
jlcpcb/services/previews.py — 🖼 картинки плати (верх / низ) з JLCPCB — копія в Minerva.

JLCPCB віддає їх посиланнями (gerberTop / gerberBottom у перевірці Gerber audit/get і в calculate:
https://jlcpcb.com/quote/downImg?…&uuid=…&type=top), а ще посилання на свій переглядач Gerber (url в audit/get).
Посилання з часом перестають діяти, а в замовленнях, оформлених на сайті JLCPCB, їх немає зовсім — тому картинки
в Minerva й не було видно. Тепер Minerva одразу зберігає копію в MEDIA/jlcpcb/previews/<order|draft>/<pk>/
(тека jlcpcb/ — лише людям з розділом JLCPCB, tabele/media.py), а для замовлень із сайту бере Gerber замовлення
з JLCPCB (V2 gerberFileUrl / V1 orderFileUrl), завантажує на перевірку і так отримує картинки.

  fetch(src)                 → (bytes, ext) | None: https-адреса з публічного інтернету (переадресації теж) або
                               data:image; лише PNG / JPEG / GIF / WEBP за першими байтами, ≤ 5 МБ;
  save(kind, pk, top, bottom, viewer) → {top, bottom, viewer, at}: шляхи в MEDIA (порожньо — не вдалося);
  for_order(order) / for_draft(d) → {top, bottom, viewer}: адреси /media/… з ?v= (або порожньо);
  attach_to_order(order, info) — у raw_data['previews'];
  from_gerber(order, client)  → info: Gerber замовлення → uploadGerber → audit/get → save (кнопка «🖼 Отримати
                               картинки плати» в картці й ліниво для нових замовлень).
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import urllib.parse

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = 20
FOLDER = "jlcpcb/previews"
SIGNATURES = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))


def _kind_of(data: bytes) -> str | None:
    for sig, ext in SIGNATURES:
        if data.startswith(sig):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _public(host: str) -> bool:
    try:
        from email_assistant.logos import _public as public
    except Exception:  # noqa: BLE001
        return bool(host)
    return public(host)


def fetch(src: str):
    """Картинка за адресою JLCPCB або data:image → (bytes, ext) | None."""
    src = (src or "").strip()
    if not src:
        return None
    if src.startswith("data:image"):
        try:
            data = base64.b64decode(src.split(",", 1)[1], validate=False)
        except (IndexError, binascii.Error, ValueError):
            return None
        ext = _kind_of(data[:16])
        return (data, ext) if ext and len(data) <= MAX_BYTES else None
    import requests
    url = src
    for _ in range(4):
        parts = urllib.parse.urlparse(url)
        if parts.scheme != "https" or not parts.hostname or not _public(parts.hostname):
            return None
        try:
            r = requests.get(url, timeout=TIMEOUT, allow_redirects=False, stream=True,
                             headers={"User-Agent": "Mozilla/5.0 (Minerva; JLCPCB preview)",
                                      "Referer": "https://jlcpcb.com/"})
        except requests.RequestException as e:
            logger.info("JLC preview %s: %s", url[:120], e)
            return None
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            url = urllib.parse.urljoin(url, r.headers.get("Location", ""))
            r.close()
            continue
        if r.status_code != 200:
            r.close()
            return None
        data = b""
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) > MAX_BYTES:
                r.close()
                return None
        ext = _kind_of(data[:16])
        return (data, ext) if ext else None
    return None


def _write(rel: str, data: bytes) -> None:
    path = os.path.join(settings.MEDIA_ROOT, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def save(kind: str, pk, top: str = "", bottom: str = "", viewer: str = "") -> dict:
    """Завантажити картинки й записати в MEDIA/jlcpcb/previews/<kind>/<pk>/. → {top, bottom, viewer, at}."""
    out = {"top": "", "bottom": "", "viewer": "", "at": timezone.now().isoformat(timespec="seconds")}
    for side, src in (("top", top), ("bottom", bottom)):
        got = fetch(src)
        if not got:
            continue
        data, ext = got
        rel = f"{FOLDER}/{kind}/{int(pk)}/{side}.{ext}"
        try:
            _write(rel, data)
        except OSError:
            logger.warning("JLC preview %s/%s: write failed", kind, pk, exc_info=True)
            continue
        out[side] = rel
    v = (viewer or "").strip()
    if v.startswith("https://") or v.startswith("http://"):
        out["viewer"] = v[:500]
    return out


def _url(rel: str, at: str = "") -> str:
    if not rel:
        return ""
    path = os.path.join(settings.MEDIA_ROOT, *rel.split("/"))
    if not os.path.exists(path):
        return ""
    stamp = int(os.path.getmtime(path))
    return f"{settings.MEDIA_URL}{rel}?v={stamp}"


def view(info) -> dict:
    info = info if isinstance(info, dict) else {}
    return {"top": _url(info.get("top", "")), "bottom": _url(info.get("bottom", "")),
            "viewer": info.get("viewer") or ""}


def for_order(order) -> dict:
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    out = view(raw.get("previews"))
    if not out["top"] and not out["bottom"]:
        # Старі замовлення: лише посилання JLCPCB (можуть уже не діяти) — показуємо як є
        out["top"] = raw.get("gerber_top") or ""
        out["bottom"] = raw.get("gerber_bottom") or ""
        out["remote"] = bool(out["top"] or out["bottom"])
    return out


def for_draft(d) -> dict:
    audit = d.audit if isinstance(d.audit, dict) else {}
    return view(audit.get("previews"))


def attach_to_order(order, info: dict) -> None:
    """Картинки чернетки → замовлення: файли копіюються в MEDIA/jlcpcb/previews/order/<pk>/ (чернетку можна
    видалити, а картинки замовлення лишаються)."""
    if not isinstance(info, dict) or not (info.get("top") or info.get("bottom")):
        return
    from jlcpcb.models import JLCOrder
    own = f"{FOLDER}/order/{int(order.pk)}/"
    out = {**info}
    for side in ("top", "bottom"):
        rel = str(info.get(side) or "")
        if not rel or rel.startswith(own):
            continue
        ext = rel.rsplit(".", 1)[-1].lower()
        if not rel.startswith(FOLDER + "/") or ".." in rel.split("/") or ext not in ("png", "jpg", "gif", "webp"):
            out[side] = ""
            continue
        try:
            with open(os.path.join(settings.MEDIA_ROOT, *rel.split("/")), "rb") as f:
                data = f.read()
            new = f"{own}{side}.{ext}"
            _write(new, data)
            out[side] = new
        except OSError:
            logger.warning("JLC order %s: preview copy failed", order.pk, exc_info=True)
            out[side] = ""
    if not (out["top"] or out["bottom"]):
        return
    raw = JLCOrder.objects.filter(pk=order.pk).values_list("raw_data", flat=True).first()
    raw = raw if isinstance(raw, dict) else {}
    raw["previews"] = out
    JLCOrder.objects.filter(pk=order.pk).update(raw_data=raw)
    order.raw_data = raw


def from_gerber(order, client) -> dict:
    """Картинки для замовлення з сайту JLCPCB: Gerber замовлення → перевірка JLCPCB → копія картинок."""
    from jlcpcb.services import reorder
    from jlcpcb.services.api import JLCAPIError, fetch_order_raw
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    url, name = reorder._gerber_url(raw)
    if not url:
        raw = fetch_order_raw(client, order.jlc_order_number or order.jlc_order_id, raw)
        url, name = reorder._gerber_url(raw)
    if not url:
        raise reorder.ReorderError("JLCPCB не віддав файл Gerber цього замовлення.")
    data = reorder.download(client, url)
    base = os.path.basename(urllib.parse.urlparse(name).path) or "gerber"
    if not base.lower().endswith((".zip", ".rar")):
        base += ".rar" if data[:2] == b"Ra" else ".zip"
    from jlcpcb.services import wizard
    try:
        key = client.upload_gerber_bytes(data, base)
    except JLCAPIError as e:
        from jlcpcb.services import jlc_errors
        raise reorder.ReorderError("JLCPCB не прийняв Gerber: " + jlc_errors.text(e)) from e
    audit = wizard.audit(client, key)              # 2501 «ще перевіряє» — чекає й питає ще
    if audit.get("error"):
        raise reorder.ReorderError("JLCPCB не перевірив Gerber: " + audit["error"])
    info = save("order", order.pk, audit.get("gerberTop") or "", audit.get("gerberBottom") or "",
                audit.get("url") or "")
    if not (info["top"] or info["bottom"]):
        raise reorder.ReorderError("JLCPCB не віддав картинки плати (або їх не вдалося завантажити).")
    attach_to_order(order, info)
    return info
