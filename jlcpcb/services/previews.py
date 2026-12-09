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
  for_order(order) / for_draft(d) → {top, bottom, viewer}: адреси /media/… з ?v= (або порожньо); файли на диску
                               показуються, навіть коли raw_data їх уже не пам'ятає (`_files`);
  attach_to_order(order, info) — у raw_data['previews'];
  from_gerber(order, client)  → info: Gerber замовлення → uploadGerber → audit/get → save (кнопка «🖼 Отримати
                               картинки плати» в картці).

Замовлення без картинок (старі, з сайту JLCPCB):
  missing(qs)                 — PCB / PCBA без збережених файлів, крім «Ігнорувати»;
  fill_one(order, client)     — спершу збережені колись посилання JLCPCB (якщо ще діють), інакше from_gerber;
                               спроба — у raw_data['previews_try'] {at, n, error};
  auto(client)                — після синхронізації (sync_jlc_orders): до AUTO_PER_RUN замовлень, найновіші першими,
                               невдалі — не частіше RETRY_DAYS і не більше MAX_TRIES разів;
  start(user, ids) / stop() / state() — «🖼 Картинки плат» над списком і дія для вибраних: у фоні по черзі,
                               стан — core.shared_cache (бачать усі процеси), одна черга одночасно (LOCK_KEY).
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import threading
import time
import urllib.parse
import uuid
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = 20
FOLDER = "jlcpcb/previews"
EXTS = ("png", "jpg", "gif", "webp")
SIGNATURES = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))

WITH_PICTURES = ("pcb", "pcba")    # JLCOrder.OrderType: у трафарету, 3D-друку й «Інше» картинки плати немає
AUTO_PER_RUN = 3                    # синхронізація: стільки замовлень без картинок за раз
RETRY_DAYS = 7                      # не вдалося — автоматично знову не раніше
MAX_TRIES = 3                       # після стількох невдач автоматично більше не пробує (лише кнопкою)
PAUSE = 1.0                         # секунд між замовленнями — не навантажувати JLCPCB
AUDIT_WAITS = (3, 5, 8, 12, 15, 20)  # картинки: JLCPCB інколи перевіряє Gerber до хвилини (2501 — ще не готово)
BACKGROUND = True                   # тести — False: одразу в тому самому потоці
STATE_KEY, LOCK_KEY = "jlc-previews", "jlc-previews-lock"
STALE_SECONDS = 600                 # без руху довше — черга зупинилась (перезапуск сервера), можна знову
ERRORS_SHOWN = 40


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


def _files(kind: str, pk) -> dict:
    """Збережені картинки на диску → {top, bottom} (шляхи в MEDIA). Так видно й ті, про які raw_data уже не
    пам'ятає (синхронізація записала відповідь JLCPCB саме тоді, коли черга зберігала картинку)."""
    out = {"top": "", "bottom": ""}
    try:
        names = sorted(os.listdir(os.path.join(settings.MEDIA_ROOT, *FOLDER.split("/"), kind, str(int(pk)))))
    except (OSError, TypeError, ValueError):
        return out
    for name in names:
        side, _, ext = name.partition(".")
        if side in out and not out[side] and ext.lower() in EXTS:
            out[side] = f"{FOLDER}/{kind}/{int(pk)}/{name}"
    return out


def for_order(order) -> dict:
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    out = view(raw.get("previews"))
    if not out["top"] and not out["bottom"]:
        out = {**view(_files("order", order.pk)), "viewer": out["viewer"]}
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
    """Картинки для замовлення з сайту JLCPCB: Gerber замовлення → перевірка JLCPCB → копія картинок.
    Свій файл, який людина дала Minerva (own_gerber), — першим: Open API файлів замовлень не віддає."""
    from jlcpcb.services import own_gerber, reorder
    from jlcpcb.services.api import JLCAPIError, fetch_order_raw
    own = own_gerber.stored(order)
    if own:
        data, name = own
    else:
        raw = order.raw_data if isinstance(order.raw_data, dict) else {}
        # Завжди свіжі деталі: повне посилання V1 на Gerber підписане й діє лише кілька годин після запиту
        try:
            raw = fetch_order_raw(client, order.jlc_order_number or order.jlc_order_id, raw)
        except JLCAPIError:
            if not reorder.gerber_urls(raw):
                raise
            logger.info("JLC order %s: fresh details not read, trying the stored Gerber links", order.pk)
        urls = reorder.gerber_urls(raw)
        if not urls:
            raise reorder.ReorderError("JLCPCB не віддав файл Gerber цього замовлення.")
        data, name = reorder.download_gerber(client, urls)
    base = os.path.basename(urllib.parse.urlparse(name).path) or "gerber"
    if not base.lower().endswith((".zip", ".rar")):
        base += ".rar" if data[:2] == b"Ra" else ".zip"
    from jlcpcb.services import wizard
    try:
        key = client.upload_gerber_bytes(data, base)
    except JLCAPIError as e:
        from jlcpcb.services import jlc_errors
        raise reorder.ReorderError("JLCPCB не прийняв Gerber: " + jlc_errors.text(e)) from e
    audit = wizard.audit(client, key, AUDIT_WAITS)  # 2501 «ще перевіряє» — чекає й питає ще
    if audit.get("error"):
        raise reorder.ReorderError("JLCPCB не перевірив Gerber: " + audit["error"])
    info = save("order", order.pk, audit.get("gerberTop") or "", audit.get("gerberBottom") or "",
                audit.get("url") or "")
    if not (info["top"] or info["bottom"]):
        raise reorder.ReorderError("JLCPCB не віддав картинки плати (або їх не вдалося завантажити).")
    attach_to_order(order, info)
    return info


# ── Замовлення без картинок: по одному, автоматично після синхронізації, усі разом у фоні ─────────────────────

def saved_pks() -> set:
    """pk замовлень, картинки яких уже лежать у MEDIA/jlcpcb/previews/order/<pk>/."""
    root = os.path.join(settings.MEDIA_ROOT, *FOLDER.split("/"), "order")
    try:
        names = os.listdir(root)
    except OSError:
        return set()
    return {int(n) for n in names if n.isdigit() and any(_files("order", n).values())}


def missing(qs=None):
    """Замовлення PCB / PCBA без збережених картинок (крім «Ігнорувати»), найновіші першими."""
    from jlcpcb.models import JLCOrder
    qs = JLCOrder.objects.all() if qs is None else qs
    return (qs.filter(order_type__in=WITH_PICTURES)
              .exclude(mapping_status=JLCOrder.MappingStatus.IGNORED)
              .exclude(pk__in=saved_pks())
              .order_by("-order_date", "-pk"))


def why(err) -> str:
    """Причина невдачі людською мовою (коди JLCPCB — jlc_errors)."""
    from jlcpcb.services import jlc_errors
    from jlcpcb.services.api import JLCAPIError
    if isinstance(err, JLCAPIError):
        return jlc_errors.text(err)[:300]
    return (str(err) or type(err).__name__)[:300]


def _note(order, error: str = "") -> None:
    """Спроба → raw_data['previews_try'] {at, n, error}; вдалося — запис прибирається. raw_data — свіжий з бази."""
    from jlcpcb.models import JLCOrder
    raw = JLCOrder.objects.filter(pk=order.pk).values_list("raw_data", flat=True).first()
    raw = raw if isinstance(raw, dict) else {}
    if error:
        prev = raw.get("previews_try") if isinstance(raw.get("previews_try"), dict) else {}
        raw["previews_try"] = {"at": timezone.now().isoformat(timespec="seconds"),
                               "n": int(prev.get("n") or 0) + 1, "error": error[:300]}
    elif "previews_try" in raw:
        raw.pop("previews_try")
    else:
        order.raw_data = raw
        return
    JLCOrder.objects.filter(pk=order.pk).update(raw_data=raw)
    order.raw_data = raw


def fill_one(order, client) -> dict:
    """Картинки одного замовлення: спершу посилання JLCPCB, які Minerva колись зберегла (поки ще діють), інакше
    Gerber замовлення на перевірку JLCPCB (from_gerber). Помилка — далі вгору, причина — у previews_try."""
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    top, bottom = str(raw.get("gerber_top") or ""), str(raw.get("gerber_bottom") or "")
    try:
        info = save("order", order.pk, top, bottom) if (top or bottom) else {}
        if info.get("top") or info.get("bottom"):
            attach_to_order(order, info)
        else:
            info = from_gerber(order, client)
    except Exception as e:  # noqa: BLE001 — записати причину й віддати далі
        _note(order, why(e))
        raise
    _note(order)
    return info


def _due(order, now) -> bool:
    t = (order.raw_data or {}).get("previews_try") if isinstance(order.raw_data, dict) else None
    if not isinstance(t, dict):
        return True
    if int(t.get("n") or 0) >= MAX_TRIES:
        return False
    at = parse_datetime(str(t.get("at") or ""))
    return at is None or now - at >= timedelta(days=RETRY_DAYS)


def auto(client, limit: int = AUTO_PER_RUN) -> dict:
    """Після синхронізації (sync_jlc_orders): до `limit` замовлень без картинок — нові одразу, старі поступово.
    Поки йде черга «🖼 Картинки плат» — нічого."""
    if _cache().get(LOCK_KEY):
        return {"ok": 0, "failed": 0, "busy": True}
    now, ok, failed = timezone.now(), 0, 0
    for order in missing().iterator():
        if ok + failed >= max(0, int(limit)):
            break
        if not _due(order, now):
            continue
        if ok + failed and PAUSE:
            time.sleep(PAUSE)
        try:
            fill_one(order, client)
            ok += 1
        except Exception:  # noqa: BLE001 — причина вже в previews_try
            logger.info("JLC order %s: no board pictures", order.pk, exc_info=True)
            failed += 1
    return {"ok": ok, "failed": failed, "busy": False}


def _cache():
    from core.shared_cache import cache
    return cache


def _save_state(st: dict) -> None:
    _cache().set(STATE_KEY, st, 7 * 24 * 3600)


def state() -> dict:
    """Стан черги «🖼 Картинки плат» для сторінки: running, total, done, ok, failed, current, errors, by, started,
    finished, stalled (черга без руху понад STALE_SECONDS — сервер перезапускали)."""
    st = dict(_cache().get(STATE_KEY) or {})
    if st.get("running") and time.time() - float(st.get("beat") or 0) > STALE_SECONDS:
        st["running"], st["stalled"] = False, True
    return st


def stop() -> bool:
    """«⏹ Зупинити»: черга закінчить поточне замовлення й зупиниться."""
    st = dict(_cache().get(STATE_KEY) or {})
    if not st.get("running"):
        return False
    st["stop"] = True
    _save_state(st)
    return True


def start(user, ids=None) -> bool:
    """«🖼 Картинки плат»: у фоні по черзі вибрані замовлення (ids) або всі без картинок. False — черга вже йде або
    немає ключів JLCPCB API. Нічого не замовляє: JLCPCB лише перевіряє Gerber і малює плату."""
    from jlcpcb.services import wizard
    client = wizard.client_or_none()
    if client is None:
        return False
    pks = [int(x) for x in ids] if ids else list(missing().values_list("pk", flat=True))
    if not pks:
        return False
    token = uuid.uuid4().hex
    old = _cache().get(LOCK_KEY)
    if old and state().get("running"):
        return False
    if old:                                   # черга зупинилась без прибирання (перезапуск) — знімаємо замок
        _cache().delete(LOCK_KEY)
    if not _cache().add(LOCK_KEY, token, STALE_SECONDS):
        return False
    who = (user.get_full_name() or user.get_username()) if getattr(user, "pk", None) else ""
    _save_state({"running": True, "token": token, "total": len(pks), "done": 0, "ok": 0, "failed": 0,
                 "current": "", "errors": [], "by": who, "stop": False, "beat": time.time(),
                 "started": timezone.now().isoformat(timespec="seconds"), "finished": ""})
    if BACKGROUND:
        threading.Thread(target=_run, args=(client, pks, token), daemon=True,
                         name="jlc-previews").start()
    else:
        _run(client, pks, token)
    return True


def _put(st: dict, token: str) -> bool:
    """Хід черги → стан; «⏹ Зупинити», натиснуте тим часом, не губиться. False — стан уже іншої черги."""
    cur = dict(_cache().get(STATE_KEY) or {})
    if cur.get("token") != token:
        return False
    if cur.get("stop"):
        st["stop"] = True
    st["beat"] = time.time()
    _save_state(st)
    _cache().set(LOCK_KEY, token, STALE_SECONDS)
    return True


def _run(client, pks, token) -> None:
    from django.db import close_old_connections
    from jlcpcb.models import JLCOrder
    st = dict(_cache().get(STATE_KEY) or {})
    try:
        for i, pk in enumerate(pks):
            if not _put(st, token):
                return                            # стан перезаписала інша черга
            if st.get("stop"):
                st["stopped"] = True
                break
            order = JLCOrder.objects.filter(pk=pk).first()
            if order is not None:
                st["current"] = order.jlc_order_number or order.jlc_order_id
                if not _put(st, token):
                    return
                try:
                    fill_one(order, client)
                    st["ok"] += 1
                except Exception as e:  # noqa: BLE001 — одне замовлення не зупиняє решту
                    logger.info("JLC order %s: no board pictures", pk, exc_info=True)
                    st["failed"] += 1
                    st["errors"] = (st.get("errors") or [])[-(ERRORS_SHOWN - 1):] + [
                        {"pk": pk, "number": order.jlc_order_number or order.jlc_order_id, "error": why(e)}]
            st["done"] = i + 1
            if PAUSE and i + 1 < len(pks):
                time.sleep(PAUSE)
    except Exception as e:  # noqa: BLE001 — показати людині, а не впасти мовчки
        logger.exception("JLC board pictures queue")
        st["error"] = why(e)
    finally:
        st.update(running=False, current="", finished=timezone.now().isoformat(timespec="seconds"))
        _put(st, token)
        if _cache().get(LOCK_KEY) == token:
            _cache().delete(LOCK_KEY)
        if BACKGROUND:
            close_old_connections()
