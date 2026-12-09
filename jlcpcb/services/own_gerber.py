"""
jlcpcb/services/own_gerber.py — свій Gerber старого замовлення, який людина взяла на jlcpcb.com → My Orders.

JLCPCB Open API файлів замовлень не віддає: у деталях замовлення лише адреса сайту «/file/download?uuid=…», яка
відкривається тільки після входу на jlcpcb.com (у консолі api.jlcpcb.com серед дозволених методів завантаження
файлу немає, «Requestable APIs» — 0). На сторінці замовлення сайту файл плати названо «<назва Gerber>_<код плати>»
(напр. «AN110206-01_2L_FR4_1.6x55x22.5_Y449»), той самий код — orderCode у V2 / produceCode у V1.

  boards(order)              — плати партії [{code, name}]: V2 orderCode / gerberName, інакше V1 produceCode / fileName
  check(data, name)          — ZIP / RAR за першими байтами, ≤ 50 МБ → безпечна назва файлу; інакше OwnGerberError
  match(name, orders=None)   — до яких замовлень підходить файл: код плати в назві («…_Y449») — саме те замовлення;
                               інакше та сама назва Gerber (без регістру, розділових знаків, «(replacefile)», коду)
                               — кожне таке замовлення (повторні замовлення тієї самої плати), найновіші першими
  store(order, data, name, code, user) — MEDIA/jlcpcb/gerbers/order/<pk>/<назва> + raw_data['own_gerbers']
                               [{code, name, file, size, sha256, at, by}] (той самий код — замінює, у файлі — вміст)
  stored(order, code="")     — (байти, назва) збереженого файлу плати, інакше None: ним користуються
                               previews.from_gerber (🖼 картинки) і reorder.draft_with_changes (✏️ зі змінами)
  inbox_put / inbox_take     — файли, кинуті на список замовлень, чекають, доки людина вибере замовлення
                               (MEDIA/jlcpcb/gerbers/inbox/<ref>/, старші за INBOX_HOURS прибираються)
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import time
import uuid

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

MAX_BYTES = 50 * 1024 * 1024
FOLDER = "jlcpcb/gerbers"               # MEDIA: розділ jlcpcb (tabele/media.MODULES) — лише з доступом до JLCPCB
INBOX_HOURS = 24
EXTS = (".zip", ".rar")
# Код плати JLCPCB: Y449, P17, а в давніх повторних замовленнях — і однією цифрою (P6); «_P1.6x…» (товщина) — не код
CODE_RE = re.compile(r"(?:^|[_\-\s(])([YP]\d+)(?=$|[_\-\s()]|\.(?!\d))", re.I)
NOISE_RE = re.compile(r"\((?:replace\s*file|reorder|re-?order)\)", re.I)


class OwnGerberError(Exception):
    """Файл не підходить (не архів, завеликий, порожній) — текст для людини."""


# ── Плати й назви ─────────────────────────────────────────────────────────────

def boards(order) -> list:
    """[{code, name}] плат партії: V2 (orderCode, gerberName), інакше V1 (produceCode, fileName)."""
    from jlcpcb.services.api import v2_orders
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    out = []
    for x in v2_orders(raw):
        code = str(x.get("orderCode") or "").strip()
        if code:
            out.append({"code": code, "name": str(x.get("gerberName") or "").strip()})
    if out:
        return out
    for item in raw.get("orderItem") or []:
        pcb = item.get("pcbItem") if isinstance(item, dict) else None
        if isinstance(pcb, dict):
            code = str(pcb.get("produceCode") or "").strip()
            name = os.path.splitext(str(pcb.get("fileName") or "").strip())[0]
            if code or name:
                out.append({"code": code, "name": name})
    return out


def _stem(name: str) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    root, ext = os.path.splitext(base)
    return root if ext.lower() in EXTS + (".7z",) else base


def codes_in(name: str) -> list:
    """Коди плат JLCPCB у назві файлу: «AN110206-01_2L_Y449.zip» → ['Y449']."""
    return [c.upper() for c in CODE_RE.findall(NOISE_RE.sub("", _stem(name)))]


def norm(name: str) -> str:
    """Назва для порівняння: без розширення, коду плати, «(replacefile)», регістру й розділових знаків."""
    s = NOISE_RE.sub("", _stem(name))
    s = CODE_RE.sub("", s)
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def safe_name(name: str) -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip() or "gerber.zip"
    base = re.sub(r"[^\w.\-()+ ]+", "_", base).strip(" .") or "gerber.zip"
    root, ext = os.path.splitext(base)
    return root[:110] + ext[:8]


def check(data: bytes, name: str) -> str:
    """ZIP / RAR (за першими байтами), не порожній, ≤ 50 МБ → безпечна назва з розширенням."""
    if not data:
        raise OwnGerberError("Файл порожній.")
    if len(data) > MAX_BYTES:
        raise OwnGerberError("Файл більший за 50 МБ.")
    if data[:2] == b"PK":
        ext = ".zip"
    elif data[:4] == b"Rar!":
        ext = ".rar"
    else:
        raise OwnGerberError("Це не архів Gerber (.zip / .rar) — візьміть файл плати на jlcpcb.com → My Orders.")
    name = safe_name(name)
    root, old = os.path.splitext(name)
    return name if old.lower() == ext else root + ext


# ── До якого замовлення ───────────────────────────────────────────────────────

def _orders():
    from jlcpcb.models import JLCOrder
    return (JLCOrder.objects.filter(order_type__in=(JLCOrder.OrderType.PCB, JLCOrder.OrderType.PCBA))
            .order_by("-order_date", "-pk"))


def match(name: str, orders=None) -> list:
    """Замовлення, до яких підходить файл: [{pk, number, code, board, date, how}] — найкраще першим.
    Код плати в назві — лише те замовлення (how='code'); інакше та сама назва Gerber (how='name')."""
    orders = list(_orders() if orders is None else orders)
    codes, key = set(codes_in(name)), norm(name)
    by_code, by_name = [], []
    for o in orders:
        for b in boards(o):
            row = {"pk": o.pk, "number": o.jlc_order_number or o.jlc_order_id or str(o.pk), "code": b["code"],
                   "board": b["name"], "date": str(o.order_date or "")[:10]}
            if codes and b["code"].upper() in codes:
                by_code.append(dict(row, how="code"))
            elif key and norm(b["name"]) == key:
                by_name.append(dict(row, how="name"))
    if by_code:
        return by_code
    seen, out = set(), []
    for r in by_name:                         # одна плата на замовлення
        if r["pk"] not in seen:
            seen.add(r["pk"])
            out.append(r)
    return out


# ── Збережений файл замовлення ────────────────────────────────────────────────

def _root(*parts) -> str:
    return os.path.join(settings.MEDIA_ROOT, *FOLDER.split("/"), *parts)


def own_list(order) -> list:
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    return [x for x in (raw.get("own_gerbers") or []) if isinstance(x, dict) and x.get("file")]


def store(order, data: bytes, name: str, code: str = "", user=None) -> dict:
    """Зберегти файл плати при замовленні; той самий код (або замовлення з однією платою) — замінює старий."""
    from jlcpcb.models import JLCOrder
    name = check(data, name)
    code = str(code or "").strip().upper()
    folder = _root("order", str(order.pk))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    if os.path.exists(path):
        root, ext = os.path.splitext(name)
        path = os.path.join(folder, f"{root}-{uuid.uuid4().hex[:6]}{ext}")
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    rel = os.path.relpath(path, settings.MEDIA_ROOT).replace("\\", "/")
    who = ""
    if user is not None and getattr(user, "pk", None):
        who = user.get_full_name() or user.get_username()
    entry = {"code": code, "name": name, "file": rel, "size": len(data),
             "sha256": hashlib.sha256(data).hexdigest(), "at": timezone.now().isoformat(timespec="seconds"),
             "by": who}
    raw = JLCOrder.objects.filter(pk=order.pk).values_list("raw_data", flat=True).first()
    raw = raw if isinstance(raw, dict) else {}
    one_board = len(boards(order)) <= 1
    keep, old_files = [], []
    for x in raw.get("own_gerbers") or []:
        if not isinstance(x, dict):
            continue
        if one_board or str(x.get("code") or "").upper() == code:
            old_files.append(x.get("file"))
        else:
            keep.append(x)
    raw["own_gerbers"] = keep + [entry]
    JLCOrder.objects.filter(pk=order.pk).update(raw_data=raw)
    order.raw_data = raw
    for f in old_files:
        _remove(f, keep_path=rel)
    return entry


def _remove(rel, keep_path="") -> None:
    if not rel or rel == keep_path:
        return
    path = os.path.realpath(os.path.join(settings.MEDIA_ROOT, rel))
    if path.startswith(os.path.realpath(_root("order")) + os.sep):
        try:
            os.remove(path)
        except OSError:
            pass


def stored(order, code: str = ""):
    """(байти, назва) свого файлу плати: потрібний код, інакше файл без коду або єдиний. Немає — None."""
    items = own_list(order)
    if not items:
        return None
    code = str(code or "").strip().upper()
    pick = None
    if code:
        pick = next((x for x in reversed(items) if str(x.get("code") or "").upper() == code), None)
        pick = pick or next((x for x in reversed(items) if not x.get("code")), None)
    if pick is None and (not code or len(items) == 1 or len(boards(order)) <= 1):
        pick = items[-1]
    if pick is None:
        return None
    path = os.path.realpath(os.path.join(settings.MEDIA_ROOT, pick["file"]))
    if not path.startswith(os.path.realpath(_root()) + os.sep):
        return None
    try:
        with open(path, "rb") as f:
            return f.read(), pick.get("name") or os.path.basename(path)
    except OSError:
        logger.warning("JLC order %s: own Gerber %s is missing on disk", order.pk, pick.get("file"))
        return None


# ── Файли, кинуті на список: чекають вибору замовлення ────────────────────────

def _clean_inbox() -> None:
    root = _root("inbox")
    try:
        names = os.listdir(root)
    except OSError:
        return
    old = time.time() - INBOX_HOURS * 3600
    for n in names:
        p = os.path.join(root, n)
        try:
            if os.path.getmtime(p) < old:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def inbox_put(data: bytes, name: str) -> str:
    """Покласти перевірений файл у «вхідні» → ref (його потім передає браузер)."""
    name = check(data, name)
    _clean_inbox()
    ref = uuid.uuid4().hex
    folder = _root("inbox", ref)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "wb") as f:
        f.write(data)
    return ref


def inbox_take(ref: str):
    """(байти, назва) файлу з «вхідних» за ref; невідомий / прострочений ref — None. Файл лишається, доки
    його не прибере inbox_drop (той самий файл можна віддати кільком замовленням)."""
    if not re.fullmatch(r"[0-9a-f]{32}", str(ref or "")):
        return None
    folder = _root("inbox", ref)
    try:
        names = [n for n in os.listdir(folder) if not n.endswith(".part")]
    except OSError:
        return None
    if len(names) != 1:
        return None
    with open(os.path.join(folder, names[0]), "rb") as f:
        return f.read(), names[0]


def inbox_drop(ref: str) -> None:
    if re.fullmatch(r"[0-9a-f]{32}", str(ref or "")):
        shutil.rmtree(_root("inbox", ref), ignore_errors=True)
