"""
jlcpcb/services/reorder.py — 🔁 повторне замовлення JLCPCB (repeatOrder), ✏️ «Замовити зі змінами» і ✖ скасування.

За документацією JLCPCB (локально API_marketplace/JLCAPI, коротко — jlcpcb/JLCPCB_API.md):
  repeatOrder — номер вихідної партії, до 10 позицій {orderType PCB / PCB_STEEL, orderAccessId — шифр з деталей
  V2, передається без змін, pcbStencilCount}, адреса доставки, спосіб доставки, податковий номер (для фірм з ЄС
  обов'язковий) → newBatchNum і результат кожної позиції. Нове замовлення не оплачується: оплата — на сайті JLCPCB.
  cancelOrder — партія скасовується вся або ніяк; лише замовлення «на перевірці», «чекає оплати», «оплачено».

  plan(order, client)     → що можна замовити знову: позиції партії з V2, адреса й доставка минулого разу;
  place(order, user, …)   → нове замовлення в JLCPCB + JLCOrder у Minerva (з тими самими товарами й картинками);
  draft_with_changes(order, user, code) → чернетка «🧭 по кроках» з Gerber цього замовлення (gerberFileUrl з V2,
                             інакше orderFileUrl з V1) і параметрами минулого разу — змінити й замовити;
  can_cancel(raw) / cancel(order, user, confirm) — ✖ скасувати в JLCPCB.
"""
from __future__ import annotations

import logging
import os
import urllib.parse
from datetime import datetime, timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from jlcpcb.services import jlc_errors, pcb_options, wizard
from jlcpcb.services.api import JLCAPIError, access_ids, fetch_order_raw, v2_orders

logger = logging.getLogger(__name__)

MAX_ITEMS = 10                       # repeatOrder — до 10 позицій
LOCK_MINUTES = 3                     # друге натискання, поки JLCPCB відповідає, — відмова
V2_STATUS = {-2: "Видалено", 0: "Скасовано", 1: "На перевірці / чекає оплати", 2: "Перевірено, чекає оплати",
             3: "Підтверджено", 4: "У виробництві", 5: "Відправлено"}
CANCELLABLE = {1, 2, 3}               # cancelOrder: лише ці стани, і всі замовлення партії разом
GERBER_MAX = 50 * 1024 * 1024


class ReorderError(Exception):
    pass


def _batch(order) -> str:
    return order.jlc_order_number or order.jlc_order_id or ""


def _status(x) -> int | None:
    try:
        return int(x.get("orderStatus"))
    except (TypeError, ValueError):
        return None


def _order_type(item: dict) -> str:
    rel = str(item.get("relationOrderType") or "").upper()
    return "PCB_STEEL" if "STEEL" in rel or "STENCIL" in rel else "PCB"


def _fresh(order, client=None) -> tuple:
    """(raw з V2, проблема). Нічого не зберігає."""
    raw = order.raw_data if isinstance(order.raw_data, dict) else {}
    client = client or wizard.client_or_none()
    if client is None:
        return raw, "Немає ключів JLCPCB API — впишіть їх у «⚙️ Налаштування JLCPCB»."
    try:
        raw = fetch_order_raw(client, _batch(order), raw)
    except JLCAPIError as e:
        return raw, jlc_errors.text(e)
    except Exception as e:  # noqa: BLE001 — незвична відповідь JLCPCB: сторінка показує причину, а не 500
        logger.exception("JLC %s: order details not read", _batch(order))
        return raw, f"Не вдалося прочитати деталі замовлення з JLCPCB: {e}"[:300]
    if raw.get("v2_error") and not v2_orders(raw):
        return raw, "JLCPCB не віддав деталі замовлення V2 (без них повторити не можна): " + raw["v2_error"]
    return raw, ""


def methods_seen(limit=200) -> list:
    """Способи доставки з минулих замовлень (JLCPCB приймає лише ті, що діють для країни адреси)."""
    from jlcpcb.models import JLCOrder
    seen = []
    for raw in JLCOrder.objects.order_by("-order_date").values_list("raw_data", flat=True)[:limit]:
        if not isinstance(raw, dict):
            continue
        for m in ((raw.get("v2") or {}).get("shippingMethod") if isinstance(raw.get("v2"), dict) else None,
                  raw.get("shippingMethod")):
            if m and m not in seen:
                seen.append(str(m)[:60])
    return seen


def _address_from(raw) -> dict:
    v2 = raw.get("v2") if isinstance(raw.get("v2"), dict) else {}
    old = v2.get("orderAddress") if isinstance(v2.get("orderAddress"), dict) else {}
    base = wizard.default_address()
    return {k: (old.get(k) or base.get(k) or "") for k in wizard.ADDRESS_FIELDS}


def plan(order, client=None) -> dict:
    """Що можна замовити знову. Незвична відповідь JLCPCB не ламає сторінку: причина — у problem."""
    try:
        return _plan(order, client)
    except Exception as e:  # noqa: BLE001 — остання межа: сторінка відкривається з причиною, а не 500
        logger.exception("JLC %s: reorder plan failed", _batch(order))
        return _plan_dict([], {}, f"Не вдалося прочитати замовлення з JLCPCB: {e}"[:300])


def _plan(order, client=None) -> dict:
    raw, problem = _fresh(order, client)
    items = []
    for x in v2_orders(raw):
        st = _status(x)
        qty = pcb_options.qty_at_least(x.get("stencilCounts") or 5)
        try:
            params = pcb_options.describe(pcb_options.from_order(raw, {"produceCode": x.get("orderCode")}))
        except Exception:  # noqa: BLE001 — незвичні параметри однієї плати не ламають сторінку
            logger.warning("JLC %s: parameters of %s not read", _batch(order), x.get("orderCode"), exc_info=True)
            params = ""
        items.append({
            "access_id": str(x.get("orderAccessId") or ""), "code": str(x.get("orderCode") or ""),
            "name": str(x.get("gerberName") or x.get("orderCode") or ""), "qty": qty,
            "status": V2_STATUS.get(st, str(st if st is not None else "?")),
            "params": params, "type": _order_type(x),
            "pick": bool(x.get("orderAccessId")) and st not in (-2,),
        })
    return _plan_dict(items, raw, problem)


def _plan_dict(items: list, raw: dict, problem: str) -> dict:
    v2 = raw.get("v2") if isinstance(raw.get("v2"), dict) else {}
    method = str(v2.get("shippingMethod") or raw.get("shippingMethod") or "")[:60]
    methods = methods_seen()
    if method and method not in methods:
        methods.insert(0, method)
    return {"items": items, "address": _address_from(raw), "shipping_method": method, "methods": methods,
            "vat": wizard.company_vat(), "problem": problem, "qty_choices": pcb_options.QTY_CHOICES,
            "address_fields": [{"key": k, "label": wizard.ADDRESS_LABELS[k],
                                "required": k in wizard.ADDRESS_REQUIRED, "max": wizard.ADDRESS_LIMITS.get(k)}
                               for k in wizard.ADDRESS_FIELDS],
            "can_cancel": bool(items) and can_cancel(raw), "raw": raw}


def _lock(order, user) -> None:
    from jlcpcb.models import JLCOrder
    with transaction.atomic():
        locked = JLCOrder.objects.select_for_update().get(pk=order.pk)
        raw = locked.raw_data if isinstance(locked.raw_data, dict) else {}
        log = raw.get("reordered") if isinstance(raw.get("reordered"), list) else []
        last = log[-1] if log else {}
        if last.get("pending"):
            try:
                at = datetime.fromisoformat(last["at"])
            except (KeyError, TypeError, ValueError):
                at = None
            if at and timezone.now() - at < timedelta(minutes=LOCK_MINUTES):
                raise ReorderError("Повторне замовлення вже надсилається — зачекайте хвилину й оновіть сторінку.")
        log.append({"at": timezone.now().isoformat(timespec="seconds"), "by": getattr(user, "pk", None),
                    "pending": True})
        raw["reordered"] = log[-20:]
        locked.raw_data = raw
        locked.save(update_fields=["raw_data", "updated_at"])


def _unlock(order, **result) -> None:
    from jlcpcb.models import JLCOrder
    with transaction.atomic():
        locked = JLCOrder.objects.select_for_update().get(pk=order.pk)
        raw = locked.raw_data if isinstance(locked.raw_data, dict) else {}
        log = raw.get("reordered") if isinstance(raw.get("reordered"), list) else []
        if log:
            log[-1] = {**log[-1], "pending": False, **result}
        raw["reordered"] = log
        locked.raw_data = raw
        locked.save(update_fields=["raw_data", "updated_at"])


def place(order, user, picks: dict, address: dict, shipping_method: str, vat: str = "", confirm: bool = False,
          client=None) -> dict:
    """picks {orderAccessId: кількість}. → {new_batch, order, results, failed, message}."""
    if not confirm:
        raise ReorderError("Підтвердьте галочкою, що створюєте справжнє замовлення в JLCPCB (оплата — на сайті).")
    addr, errors = wizard.clean_address(address)
    method = " ".join(str(shipping_method or "").split())[:60]
    if not method:
        errors.append("Виберіть спосіб доставки.")
    vat = "".join(str(vat or "").split())[:32]
    if errors:
        raise ReorderError(" ".join(errors))
    client = wizard.need_client(client)
    raw, problem = _fresh(order, client)
    if problem:
        raise ReorderError(problem)
    known = {str(x.get("orderAccessId")): x for x in v2_orders(raw) if x.get("orderAccessId")}
    items, qty_total = [], 0
    for aid, qty in (picks or {}).items():
        x = known.get(str(aid))
        if x is None:
            raise ReorderError("Позиції з таким ID у замовленні вже немає — оновіть сторінку.")
        try:
            q = int(str(qty).strip())
        except (TypeError, ValueError):
            raise ReorderError(f"{x.get('gerberName') or x.get('orderCode')}: кількість — ціле число.")
        if q not in pcb_options.QTY_CHOICES:
            raise ReorderError(f"{x.get('gerberName') or x.get('orderCode')}: кількість — лише зі списку JLCPCB "
                               f"(найближча — {pcb_options.qty_at_least(q)} шт.).")
        items.append({"orderType": _order_type(x), "orderAccessId": x.get("orderAccessId"), "pcbStencilCount": q})
        qty_total += q
    if not items:
        raise ReorderError("Виберіть хоча б одну плату.")
    if len(items) > MAX_ITEMS:
        raise ReorderError(f"JLCPCB приймає до {MAX_ITEMS} позицій за раз.")
    batch = _batch(order)
    _lock(order, user)
    try:
        res = client.repeat_order(batch, items, {k: v for k, v in addr.items() if v}, method,
                                  tax_vat_number=vat)
    except JLCAPIError as e:
        _unlock(order, error=str(e)[:300])
        raise ReorderError("JLCPCB не прийняв повторне замовлення: " + jlc_errors.text(e)) from e
    except Exception as e:  # noqa: BLE001 — невідомо, чи створено: бронь лишається, повтор наосліп заборонено
        logger.exception("JLC reorder %s: no answer", batch)
        raise ReorderError("Немає відповіді JLCPCB — невідомо, чи замовлення створено. Перевірте My Orders на "
                           "jlcpcb.com; нове замовлення з'явиться в Minerva після синхронізації.") from e
    res = res if isinstance(res, dict) else {}
    new_batch = str(res.get("newBatchNum") or "").strip()
    results = [r for r in (res.get("resultList") or []) if isinstance(r, dict)]
    failed = [{"name": str((known.get(str(r.get("originalOrderAccessId"))) or {}).get("gerberName") or ""),
               "error": str(r.get("errorMessage") or r.get("status") or "")}
              for r in results if not r.get("successFlag")]
    _unlock(order, new_batch=new_batch, ok=pcb_options._int(res.get("successCount")), failed=len(failed),
            errors=[f["error"][:200] for f in failed][:10])
    if not new_batch:
        raise ReorderError("JLCPCB нічого не замовив: " + ("; ".join(f"{f['name']}: {f['error']}" for f in failed)
                                                           or "без пояснення"))
    msg = f"🔁 Нове замовлення {new_batch} створено в JLCPCB. Оплатіть його на сайті JLCPCB (My Orders)."
    try:
        new = _new_order(order, new_batch, qty_total, raw, client)
    except Exception:  # noqa: BLE001 — у JLCPCB замовлення вже є: не 500 (повтор створив би ще одне)
        logger.exception("JLC reorder %s → %s: not saved in Minerva", batch, new_batch)
        new = None
        msg += " У Minerva воно з'явиться після синхронізації з JLCPCB."
    if failed:
        msg += " Не замовлено: " + "; ".join(f"{f['name']} — {f['error']}" for f in failed)
    return {"new_batch": new_batch, "order": new or order, "results": results, "failed": failed, "message": msg}


def _new_order(order, new_batch: str, qty: int, old_raw: dict, client):
    """JLCOrder для нової партії: деталі з JLCPCB (якщо вже є), ті самі товари, картинки Gerber і параметри."""
    from jlcpcb.management.commands.sync_jlc_orders import _sync_order_lines
    from jlcpcb.models import JLCOrder
    from jlcpcb.services.api import find_product_for_jlc_name, map_jlc_status
    seed = {"reorder_of": _batch(order), "created_in_minerva": True}
    for k in ("gerber_top", "gerber_bottom", "previews", "pcb_values", "pcb_param"):
        if old_raw.get(k):
            seed[k] = old_raw[k]
    try:
        raw = fetch_order_raw(client, new_batch, seed)
    except JLCAPIError:
        raw = seed                                     # ще не видно в API — добере синхронізація
    new, _ = JLCOrder.objects.get_or_create(jlc_order_number=new_batch, defaults={
        "jlc_order_id": new_batch, "order_type": order.order_type, "quantity": qty or order.quantity,
        "local_status": JLCOrder.LocalStatus.ORDERED, "order_date": timezone.localdate(), "raw_data": raw,
        "description": order.description, "file_names": order.file_names, "product": order.product,
        "mapping_status": order.mapping_status, "auto_matched_sku": order.auto_matched_sku,
        "tracking_carrier": order.tracking_carrier,
        "notes": f"🔁 Повторне замовлення {_batch(order)} · {timezone.localtime():%d.%m.%Y %H:%M}"})
    if raw.get("orderItem"):
        _sync_order_lines(new, raw, find_product_for_jlc_name, map_jlc_status)
        bound = {ln.file_name: ln.product_id for ln in order.lines.all() if ln.product_id}
        for ln in new.lines.filter(product__isnull=True):
            if bound.get(ln.file_name):
                ln.product_id = bound[ln.file_name]
                ln.save(update_fields=["product"])
    wizard._after_order(new)
    return new


# ── ✏️ Замовити зі змінами ───────────────────────────────────────────────────

def gerber_urls(raw: dict, code: str = "") -> list:
    """[(адреса Gerber, назва файлу)] потрібної позиції, у порядку спроб: спершу повні https-посилання (V1
    orderFileUrl — підписане посилання, діє кілька годин після запиту деталей; потім V2 gerberFileUrl), коротка
    адреса сайту («/file/…») — останньою: Open API JLCPCB таких часто не знає («API not exists»)."""
    found = []
    v2_name = ""
    for x in v2_orders(raw):
        if code and x.get("orderCode") != code:
            continue
        v2_name = v2_name or str(x.get("gerberName") or x.get("orderCode") or "")
        if isinstance(x.get("gerberFileUrl"), str) and x["gerberFileUrl"].strip():
            found.append((x["gerberFileUrl"].strip(), str(x.get("gerberName") or x.get("orderCode") or "gerber")))
    for item in raw.get("orderItem") or []:
        pcb = item.get("pcbItem") if isinstance(item, dict) else None
        pcb = pcb if isinstance(pcb, dict) else {}
        if code and pcb.get("produceCode") and pcb.get("produceCode") != code:
            continue
        if isinstance(pcb.get("orderFileUrl"), str) and pcb["orderFileUrl"].strip():
            found.insert(0, (pcb["orderFileUrl"].strip(), str(pcb.get("fileName") or v2_name or "gerber")))
    full = [x for x in found if not x[0].startswith("/") or x[0].startswith("//")]
    short = [x for x in found if x not in full]
    out, seen = [], set()
    for url, name in full + short:
        if url not in seen:
            seen.add(url)
            out.append((url, name))
    return out


def _gerber_url(raw: dict, code: str = "") -> tuple:
    """(адреса Gerber, назва файлу) — перша з gerber_urls."""
    urls = gerber_urls(raw, code)
    return urls[0] if urls else ("", "")


NOT_VIA_API = ("JLCPCB віддав лише коротке посилання на файл (/file/…), а через API такі файли не віддає. "
               "Завантажте Gerber на jlcpcb.com → My Orders і додайте його в картці замовлення («📤 Свій Gerber») — "
               "далі Minerva братиме його сама.")


def download_gerber(client, urls: list) -> tuple:
    """(вміст архіву, назва файлу): перше посилання, що дало ZIP / RAR. Не вдалося жодне — ReorderError з
    причиною першої невдачі (повне посилання важливіше за коротку адресу сайту)."""
    errors = []
    for url, name in urls:
        try:
            data = download(client, url)
        except ReorderError as e:
            errors.append((url, str(e)))
            continue
        if data[:2] in (b"PK", b"Ra"):
            return data, name
        errors.append((url, "JLCPCB віддав не архів Gerber (.zip / .rar)."))
    if not errors:
        raise ReorderError("JLCPCB не віддав файл Gerber цього замовлення.")
    url, text = errors[0]
    if url.startswith("/") and not url.startswith("//") and "not exist" in text.lower():
        raise ReorderError(NOT_VIA_API + " (" + text + ")")
    raise ReorderError(text)


def download(client, url: str) -> bytes:
    """Файл з JLCPCB: відносна адреса — з підписом API, повна https — як є (підписане посилання діє кілька годин).
    Будь-який збій — ReorderError з причиною (сторінка показує її, а не 500)."""
    url = str(url or "").strip()
    if url.startswith("//"):               # адреса без схеми — https
        url = "https:" + url
    if url.startswith("/"):
        try:
            data, _ctype, _name = client.download_file(url, timeout=90)
        except JLCAPIError as e:
            raise ReorderError("Не вдалося завантажити Gerber з JLCPCB: " + jlc_errors.text(e)) from e
        return data
    import requests
    from jlcpcb.services.previews import _public
    for _ in range(4):                     # переадресації — кожна теж лише на публічний https
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or not _public(parsed.hostname):
            raise ReorderError("JLCPCB віддав незрозуміле посилання на файл.")
        try:
            with requests.get(url, timeout=90, allow_redirects=False, stream=True,
                              headers={"Accept": "*/*"}) as resp:
                if resp.is_redirect:
                    url = urllib.parse.urljoin(url, resp.headers.get("Location", ""))
                    continue
                if resp.status_code != 200:
                    raise ReorderError(f"Не вдалося завантажити Gerber з JLCPCB: HTTP {resp.status_code}")
                data = b""
                for chunk in resp.iter_content(65536):
                    data += chunk
                    if len(data) > GERBER_MAX:
                        raise ReorderError("Файл Gerber більший за 50 МБ.")
                return data
        except (requests.RequestException, OSError) as e:   # обрив, тайм-аут під час читання
            raise ReorderError(f"Не вдалося завантажити Gerber з JLCPCB: {e}") from e
    raise ReorderError("Не вдалося завантажити Gerber з JLCPCB: забагато переадресацій.")


def draft_with_changes(order, user, code: str = "", client=None):
    """Чернетка майстра з Gerber і параметрами цього замовлення → людина змінює й замовляє як нове."""
    client = wizard.need_client(client)
    raw, problem = _fresh(order, client)
    from jlcpcb.services import own_gerber
    own = own_gerber.stored(order, code)          # свій файл з jlcpcb.com — першим (Open API файлів не віддає)
    if own:
        data, name = own
    else:
        urls = gerber_urls(raw, code)
        if not urls:
            raise ReorderError(problem or "JLCPCB не віддав файл Gerber цього замовлення — додайте його в картці "
                                          "замовлення («📤 Свій Gerber») або в «🧭 Нове замовлення по кроках».")
        data, name = download_gerber(client, urls)
    base = os.path.basename(urllib.parse.urlparse(name).path) or "gerber"
    if not base.lower().endswith((".zip", ".rar")):
        base += ".rar" if data[:2] == b"Ra" else ".zip"
    pcb = None
    if code:
        pcbs = [it.get("pcbItem") for it in raw.get("orderItem") or [] if isinstance(it, dict)]
        pcb = next((p for p in pcbs if isinstance(p, dict) and p.get("produceCode") == code), None)
    try:
        values = pcb_options.from_order(raw, pcb or ({"produceCode": code} if code else None))
    except Exception:  # noqa: BLE001 — незвичні параметри: форма відкриється з типовими, Gerber — той самий
        logger.warning("JLC %s: parameters of %s not read", _batch(order), code, exc_info=True)
        values = pcb_options.defaults()
    d = wizard.new(user, name=os.path.splitext(base)[0][:200], product=order.product)
    upload = ContentFile(data, name=base)
    try:
        wizard.set_gerber(d, upload, client=client)
    except wizard.WizardError as e:
        d.error = str(e)[:500]
        d.save(update_fields=["error", "updated_at"])
    d.refresh_from_db()
    found = pcb_options.from_audit(d.audit) if isinstance(d.audit, dict) else {}
    d.pcb_param, _ = pcb_options.parse({**values, **found})
    if d.step == "gerber" and d.gerber_file:
        d.step = "pcb"
    d.save()
    if not v2_orders(raw) and not raw.get("orderItem"):
        logger.info("JLC %s: draft with changes without order details", _batch(order))
    return d


# ── ✖ Скасування ─────────────────────────────────────────────────────────────

def can_cancel(raw) -> bool:
    items = v2_orders(raw)
    return bool(items) and all(_status(x) in CANCELLABLE for x in items) and bool(access_ids(raw))


def cancel(order, user, confirm: bool = False, client=None) -> str:
    from jlcpcb.models import JLCOrder
    if not confirm:
        raise ReorderError("Підтвердьте скасування галочкою.")
    client = wizard.need_client(client)
    raw, problem = _fresh(order, client)
    if problem:
        raise ReorderError(problem)
    if not can_cancel(raw):
        raise ReorderError("JLCPCB дозволяє скасувати лише замовлення, які ще на перевірці, чекають оплати або щойно "
                           "оплачені, — і лише всю партію разом.")
    try:
        ok = client.cancel_order(_batch(order), access_ids(raw))
    except JLCAPIError as e:
        raise ReorderError("JLCPCB не скасував: " + jlc_errors.text(e)) from e
    if not ok:
        raise ReorderError("JLCPCB відповів, що не скасував замовлення.")
    old = order.local_status
    order.local_status = JLCOrder.LocalStatus.CANCELLED
    order.notes = ((order.notes + "\n") if order.notes else "") + \
        f"✖ Скасовано в JLCPCB з Minerva ({getattr(user, 'username', '')}) · {timezone.localtime():%d.%m.%Y %H:%M}"
    order.save(update_fields=["local_status", "notes", "updated_at"])
    try:
        from jlcpcb.services import purchase
        purchase.sync(order)
    except Exception:  # noqa: BLE001
        logger.warning("JLC %s: purchase sync after cancel failed", order.jlc_order_id, exc_info=True)
    return f"✖ Замовлення {_batch(order)} скасовано в JLCPCB (було: {old})."
