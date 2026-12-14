"""📥 Прийом замовлень магазину — портал сайту /marketplace/, крок 2 (як портал продавця DigiKey: спершу підтвердити
замовлення, потім відправити з трек-номером).

Хто приймає — `Shop.intake_mode`: команда в порталі (і як завжди в Minerva) / лише Minerva (портал показує) / ніхто
(нове замовлення з сайту одразу «В обробці»). Хто відправляє — `Shop.intake_ship`: команда в порталі («🚚 Відправлено»
з трек-номером) або лише склад у Minerva. Кому повідомляти — `intake_notify` (нове замовлення), `intake_handover`
(прийняте — відправити до …): лист і Telegram (`agent.notify.deliver`).

Дії в порталі — `act(staff, shop, number, do, data)`: accept (Отримано → В обробці, строк відправки), reject
(→ Скасовано з причиною), ship (трек-номер, перевізник → Відправлено + відправлення для трекінгу + лист покупцю),
paid (Статус оплати → Оплачено; далі — shop/paid_status.py), note (Нотатка замовлення). Хто може — роль із
`orders.edit` («👥 Доступ до адмінки сайту»: адміністратор, менеджер) і право змінювати замовлення в Minerva; кожна
зміна — тим самим шляхом, що картка замовлення (форма поля → save_model адмінки: склад, CRM, сповіщення, історія).
Що доступно для замовлення зараз — `actions(...)` (портал показує лише ці кнопки). Журнал — ShopPortalAction.
"""
from __future__ import annotations

import functools
import logging
import threading
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .portal import PortalError

logger = logging.getLogger(__name__)

BACKGROUND = True                       # повідомлення й лист покупцю — у фоні (тести — False)
EDIT = "orders.edit"
ACTIONS = ("accept", "reject", "ship", "paid", "note")
OPEN = ("received", "processing")
OFFLINE_PAY = ("invoice", "prepayment", "cod", "paypal", "other", "")
CARRIERS = ["UPS", "DHL", "DHL Express", "DPD", "GLS", "FedEx", "Deutsche Post", "Hermes", "TNT"]
NOTE_MAX = 500                          # SalesOrder.internal_note
NEW_DAYS = 2                            # ShopOrder до давнішого замовлення (кабінет покупця) — не «нове»
TEXT_MAX = 1000
SOURCE = "Портал сайту"
STALE = "Замовлення вже змінилось — оновіть сторінку."
READ_ONLY = "Лише перегляд: роль «Перегляд» або в Minerva немає права змінювати замовлення."


# ── Хто може ───────────────────────────────────────────────────────────────────────────────────────────────────

def can_edit(staff) -> bool:
    return bool(staff is not None and staff.is_active and EDIT in staff.permissions
                and staff.user.is_active and staff.user.has_perm("sales.change_salesorder"))


def _name(user) -> str:
    return (user.get_full_name() or user.get_username()) if user is not None else ""


# ── Скільки чекає прийняття ────────────────────────────────────────────────────────────────────────────────────

def arrived(o) -> datetime:
    """Коли замовлення надійшло: ShopOrder.created_at (замовлення з сайту), інакше початок дня замовлення."""
    info = getattr(o, "shop_info", None) if _has_info(o) else None
    if info is not None and info.created_at:
        return info.created_at
    day = o.order_date or timezone.localdate()
    return timezone.make_aware(datetime.combine(day, time.min))


def _has_info(o) -> bool:
    from .models import ShopOrder
    try:
        return o.shop_info is not None
    except ShopOrder.DoesNotExist:
        return False


def paid_at(o) -> datetime | None:
    """Коли оплатили: оплата Stripe (paid_at), «💶 Оплачено» в порталі або переказ, за яким Minerva позначила
    «Оплачено» (shop/transfers.py — коли позначила); позначку в картці Minerva без часу не видно — тоді строк
    рахується від надходження."""
    from .models import ShopPayment, ShopTransfer
    times = [p.paid_at for p in o.shop_payments.all() if p.status == ShopPayment.PAID and p.paid_at]
    times += [a.at for a in o.portal_actions.all() if a.action == "paid"]
    times += [t.decided_at or t.updated_at for t in o.shop_transfers.all()
              if t.state in (ShopTransfer.PAID_AUTO, ShopTransfer.ACCEPTED)]
    return max(times) if times else None


def waiting(o, shop, now=None) -> dict | None:
    """Нове (Отримано) замовлення: {since, hours, limit, overdue, awaiting_payment}; інше — None.
    Чекає оплати (Vorkasse, картка…) — його не обробляють, тож не «прострочено»; після оплати строк — від оплати."""
    from .customer_data import awaits_payment
    if o.document_type != "SALE" or o.status != "received":
        return None
    now = now or timezone.now()
    since = arrived(o)
    limit = int(shop.intake_hours or 0)
    unpaid = awaits_payment(o)
    if not unpaid:
        paid = paid_at(o)
        since = max(since, paid) if paid else since
    hours = max(0, int((now - since).total_seconds() // 3600))
    return {"since": since, "hours": hours, "limit": limit, "awaiting_payment": unpaid,
            "overdue": bool(limit and not unpaid and hours >= limit)}


def overdue_q(shop, now=None) -> Q:
    """Нові замовлення, що чекають прийняття довше `intake_hours` (0 — жодне); ті, що чекають оплати, — ні,
    оплачені — від часу оплати (`waiting`)."""
    from sales.models import SalesOrder
    from .customer_data import awaiting_payment_q
    limit = int(shop.intake_hours or 0)
    if not limit or shop.intake_mode == shop.INTAKE_AUTO:
        return Q(pk__in=[])
    now = now or timezone.now()
    cutoff = now - timedelta(hours=limit)
    candidates = (SalesOrder.objects.filter(source=shop.slug, document_type="SALE", status="received")
                  .exclude(awaiting_payment_q())
                  .filter(Q(shop_info__created_at__lte=cutoff)
                          | Q(shop_info__isnull=True, order_date__lt=timezone.localdate(cutoff)))
                  .select_related("shop_info").prefetch_related("shop_payments", "portal_actions", "shop_transfers"))
    return Q(pk__in=[o.pk for o in candidates if (waiting(o, shop, now) or {}).get("overdue")])


# ── Що можна зробити із замовленням ────────────────────────────────────────────────────────────────────────────

def actions(staff, shop, o) -> dict:
    """{дія: {ok, why}} для порталу — кнопки лише там, де ok. Те саме перевіряє act()."""
    edit = can_edit(staff)
    sale = o.document_type == "SALE"
    mode_ok = shop.intake_mode == shop.INTAKE_PORTAL
    out = {}

    def put(key, ok, why):
        out[key] = {"ok": bool(edit and ok), "why": "" if (edit and ok) else (READ_ONLY if not edit else why)}

    not_portal = ("Замовлення приймають лише в Minerva (налаштування магазину «Хто приймає нові замовлення»)."
                  if shop.intake_mode == shop.INTAKE_MINERVA else "Нові замовлення з сайту приймаються самі.")
    put("accept", mode_ok and sale and o.status == "received",
        not_portal if not mode_ok else ("Це запит пропозиції — Angebot готують у Minerva." if not sale
                                        else "Уже прийнято або закрито."))
    put("reject", mode_ok and sale and o.status in OPEN and not o.shipped_at,
        not_portal if not mode_ok else ("Це запит пропозиції — Angebot готують у Minerva." if not sale
                                        else "Відправлене чи закрите замовлення тут не відхиляється."))
    ship_ok = shop.intake_ship == shop.INTAKE_SHIP_PORTAL
    put("ship", ship_ok and sale and o.status in OPEN,
        "Відправляє склад у Minerva (налаштування «Хто відправляє прийняте»)." if not ship_ok
        else ("Це запит пропозиції." if not sale else "Уже відправлено або закрито."))
    put("paid", sale and o.payment_method in OFFLINE_PAY and o.payment_status != "paid" and o.status != "cancelled",
        "Оплату Stripe позначає Stripe сам." if o.payment_method == "stripe"
        else ("Уже оплачено." if o.payment_status == "paid" else "Скасоване замовлення."))
    put("note", True, "")
    return out


def _check(staff, shop, o, do):
    a = actions(staff, shop, o).get(do)
    if a is None:
        raise PortalError(400, "bad_action", "Невідома дія.")
    if not a["ok"]:
        raise PortalError(403 if a["why"] == READ_ONLY else 409, "not_allowed", a["why"])


# ── Збереження — тим самим шляхом, що картка замовлення ───────────────────────────────────────────────────────

def _request(user):
    from django.contrib.messages.storage.cookie import CookieStorage
    from django.test import RequestFactory
    request = RequestFactory().post("/shop/portal/")
    request.user = user
    request._messages = CookieStorage(request)
    return request


def _form_value(value):
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _save(staff, shop, pk, values: dict, *, do: str, expect: str = ""):
    """Дія порталу: `save_order` від імені людини порталу + повторна перевірка дії й статусу під блокуванням."""
    return save_order(staff.user, pk, values, check=lambda obj: _check(staff, shop, obj, do),
                      stale=(lambda obj: obj.status != expect) if expect else None)


def save_order(user, pk, values: dict, *, request=None, check=None, stale=None):
    """Змінює поля замовлення від імені людини: блокування рядка, `stale(obj)` → 409, `check(obj)` (може кинути
    PortalError), одна форма полів → save_form / save_model / save_related / log_change адмінки замовлення (сигнали
    складу, CRM, сповіщення, правило «після оплати»). `request` — справжній запит адмінки (повідомлення — людині),
    без нього — запит-заглушка. → (замовлення, `_parcels_held`)."""
    from django.contrib import admin
    from django.forms import modelform_factory
    from django.forms.models import model_to_dict
    from sales.models import SalesOrder
    ma = admin.site._registry.get(SalesOrder)
    request = request or _request(user)
    if ma is None or not ma.get_queryset(request).filter(pk=pk).exists():
        raise PortalError(404, "order_not_found", "Замовлення не знайдено.")
    with transaction.atomic():
        obj = SalesOrder.objects.select_for_update(of=("self",)).get(pk=pk)
        if not (user.has_perm("sales.change_salesorder") and ma.has_change_permission(request, obj)):
            raise PortalError(403, "forbidden", READ_ONLY)
        if stale is not None and stale(obj):
            raise PortalError(409, "stale", STALE)
        if check is not None:
            check(obj)
        fields = list(values)
        form_cls = modelform_factory(SalesOrder, fields=fields,
                                     formfield_callback=functools.partial(ma.formfield_for_dbfield, request=request))
        data = {k: _form_value(v) for k, v in model_to_dict(obj, fields=fields).items()}
        data.update({k: _form_value(v) for k, v in values.items()})
        form = form_cls(data, instance=obj)
        if not form.is_valid():
            parts = [str(e) for errs in form.errors.values() for e in errs]
            raise PortalError(400, "invalid", " ".join(parts) or "Значення не підходить.")
        if form.has_changed():
            new = ma.save_form(request, form, change=True)
            ma.save_model(request, new, form, True)
            ma.save_related(request, form, [], True)
            ma.log_change(request, new, ma.construct_change_message(request, form, []))
            obj = new
    obj.refresh_from_db()
    return obj, getattr(obj, "_parcels_held", None)


def _log(shop, order, user, action, text="", details=None):
    from .models import ShopPortalAction
    return ShopPortalAction.objects.create(shop=shop, order=order, user=user, user_name=_name(user)[:150],
                                           action=action, text=(text or "")[:TEXT_MAX], details=details or {})


def _note_with(old: str, line: str) -> str:
    """Рядок «✕ …» перед нотаткою замовлення, не обрізаючи вже написане (довга нотатка — рядок коротшає або ні)."""
    old = (old or "").strip()
    room = NOTE_MAX - (len(old) + 1 if old else 0)
    if room < 12:
        return old
    line = line if len(line) <= room else line[:room - 1] + "…"
    return line + ("\n" + old if old else "")


def _day(text) -> date | None:
    text = str(text or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        raise PortalError(400, "bad_date", "Дата — у форматі РРРР-ММ-ДД.")


def act(staff, shop, number: str, do: str, data: dict) -> dict:
    """Дія порталу із замовленням. → {ok, message}; помилка — PortalError (400 / 403 / 404 / 409)."""
    from . import customer_data
    if do not in ACTIONS:
        raise PortalError(400, "bad_action", "Невідома дія.")
    data = data if isinstance(data, dict) else {}
    try:
        o = customer_data.order(number, shop)
    except customer_data.DataError as e:
        raise PortalError(e.status, e.code, e.message)
    _check(staff, shop, o, do)
    user = staff.user
    who = _name(user)
    source = f"{SOURCE} · {who}"[:100]
    expect = str(data.get("expect") or "")[:20]
    today = timezone.localdate()

    if do == "accept":
        ship_by = _day(data.get("ship_by"))
        if ship_by is not None and ship_by == o.shipping_deadline:
            ship_by = None                                       # той самий строк (і давній) — без змін
        if ship_by is not None and ship_by < today:
            raise PortalError(400, "bad_date", "Строк відправки — сьогодні або пізніше.")
        values = {"status": "processing", "status_source": source}
        if ship_by is not None:
            values["shipping_deadline"] = ship_by
        o, _held = _save(staff, shop, o.pk, values, do=do, expect=expect or "received")
        _log(shop, o, user, "accept", ship_by.isoformat() if ship_by else "",
             {"ship_by": ship_by.isoformat() if ship_by else None})
        _after(lambda: notify_handover(o.pk, shop.pk, who))
        return {"ok": True, "message": "Прийнято — замовлення «В обробці»."}

    if do == "reject":
        reason = str(data.get("reason") or "").strip()[:TEXT_MAX]
        if len(reason) < 3:
            raise PortalError(400, "reason", "Напишіть причину відхилення.")
        line = f"✕ {today:%d.%m.%Y} {who} (портал): {reason}"
        o, _held = _save(staff, shop, o.pk, {"status": "cancelled", "status_source": source,
                                             "internal_note": _note_with(o.internal_note, line)}, do=do, expect=expect)
        _log(shop, o, user, "reject", reason)
        return {"ok": True, "message": "Відхилено — замовлення «Скасовано», товар повернувся на склад."}

    if do == "ship":
        carrier = str(data.get("carrier") or "").strip()[:64]
        tracking = "".join(str(data.get("tracking") or "").split())[:128]
        if not carrier:
            raise PortalError(400, "carrier", "Вкажіть перевізника.")
        if len(tracking) < 4:
            raise PortalError(400, "tracking", "Вкажіть трек-номер.")
        values = {"tracking_number": tracking, "shipping_courier": carrier, "status": "shipped",
                  "status_source": source}
        if not o.shipped_at:
            values["shipped_at"] = today
        o, held = _save(staff, shop, o.pk, values, do=do, expect=expect)
        try:
            from shipping.services.import_tracking import ensure_shipment_for_order
            ensure_shipment_for_order(o, tracking, carrier)
        except Exception as e:  # noqa: BLE001 — замовлення вже відправлене; трекінг можна додати в Minerva
            logger.warning("portal ship %s: shipment for tracking failed: %s", o.order_number, e)
        mail = data.get("notify")
        mail = shop.intake_ship_mail if not isinstance(mail, bool) else mail
        _log(shop, o, user, "ship", f"{carrier} {tracking}", {"mail": bool(mail)})
        if mail:
            _after(lambda: ship_mail(o.pk))
        msg = "Відправлено" + (" — покупцю йде лист з трек-номером." if mail else ".")
        if held:
            msg = "Трек-номер записано, але замовлення лишилось відкритим: частину вже відправлено посилками, " \
                  "решта ще чекає."
        return {"ok": True, "message": msg}

    if do == "paid":
        o, _held = _save(staff, shop, o.pk, {"payment_status": "paid"}, do=do, expect=expect)
        _log(shop, o, user, "paid", o.get_payment_method_display() if o.payment_method else "")
        return {"ok": True, "message": "Позначено «Оплачено»."}

    text = str(data.get("text") or "").strip()
    if len(text) > NOTE_MAX:
        raise PortalError(400, "too_long", f"Нотатка — до {NOTE_MAX} знаків.")
    o, _held = _save(staff, shop, o.pk, {"internal_note": text}, do=do)
    _log(shop, o, user, "note", text)
    return {"ok": True, "message": "Нотатку збережено." if text else "Нотатку прибрано."}


def history(o) -> list[dict]:
    return [{"at": a.at, "user": a.user_name, "action": a.action, "label": a.get_action_display(), "text": a.text}
            for a in o.portal_actions.all()[:50]]


# ── Нове замовлення з сайту: прийняти само, повідомити ─────────────────────────────────────────────────────────

def _after(fn):
    """Після commit — у фоні (лист / Telegram не тримають відповідь порталу)."""
    def run():
        if BACKGROUND:
            threading.Thread(target=_safe, args=(fn,), daemon=True).start()
        else:
            _safe(fn)
    transaction.on_commit(run)


def _safe(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        logger.warning("shop intake background: %s", e)
    finally:
        from django.db import connection
        if BACKGROUND:
            connection.close()


def on_new_order(order_pk: int):
    """ShopOrder створено (замовлення з сайту): режим «само» — одразу «В обробці»; повідомити `intake_notify`."""
    from .models import ShopOrder
    info = ShopOrder.objects.select_related("shop", "order").filter(order_id=order_pk).first()
    if info is None or info.shop is None:
        return
    shop, o = info.shop, info.order
    if o.status != "received" or (o.order_date and o.order_date < timezone.localdate() - timedelta(days=NEW_DAYS)):
        return                                  # давнє замовлення, яке лише прив'язали до кабінету покупця
    if shop.intake_mode == shop.INTAKE_AUTO and o.document_type == "SALE":
        if auto_accept(o.pk):
            _log(shop, o, None, "auto", "", {})
            _after(lambda: notify_handover(o.pk, shop.pk, ""))
    if shop.intake_notify.exists():
        _after(lambda: notify_new(o.pk, shop.pk))


def new_order_safe(order_pk: int):
    """Сигнал нового ShopOrder: збій прийому чи повідомлення не ламає оформлення замовлення."""
    try:
        on_new_order(order_pk)
    except Exception as e:  # noqa: BLE001
        logger.warning("shop intake new order %s: %s", order_pk, e)


def auto_accept(order_pk: int) -> bool:
    """Отримано → В обробці без людини (як shop/paid_status.py): лише нове SALE-замовлення."""
    from sales.models import SalesOrder
    with transaction.atomic():
        o = SalesOrder.objects.select_for_update().filter(pk=order_pk).first()
        if o is None or o.status != "received" or o.document_type != "SALE":
            return False
        o.status = "processing"
        o.status_source = "Прийом замовлень: само"
        o.save(update_fields=["status", "status_source"])
    return True


# ── Повідомлення команді ────────────────────────────────────────────────────────────────────────────────────────

def portal_url(shop, number: str) -> str:
    from urllib.parse import quote
    base = (shop.url or "").rstrip("/")
    return f"{base}/marketplace/#order/{quote(number)}" if base.startswith("https://") else ""


def minerva_url(o) -> str:
    path = f"/admin/sales/salesorder/{o.pk}/change/"
    try:
        from config.models import SystemSettings
        s = SystemSettings.objects.filter(pk=1).first()
        if s is not None and s.site_domain:
            return s.site_url.rstrip("/") + path
    except Exception:  # noqa: BLE001
        pass
    return path


def _items(o, limit=8) -> list[str]:
    def sku(ln):
        return getattr(ln.product, "sku", "") or getattr(ln, "sku_raw", "") or "?"
    lines = [f"• {sku(ln)} × {float(ln.qty or 0):g}" for ln in o.lines.select_related("product")[:limit]]
    more = o.lines.count() - len(lines)
    return lines + ([f"… ще {more}"] if more > 0 else [])


def _money(o) -> str:
    from . import customer_data
    row = customer_data.order_row(o)
    gross = row.get("gross") if row.get("gross") is not None else row.get("net")
    return f"{gross} {row.get('currency') or ''}".strip() if gross is not None else ""


def notify_new(order_pk: int, shop_pk: int) -> list[str]:
    from agent.notify import deliver
    from sales.models import SalesOrder
    from .models import Shop
    o = SalesOrder.objects.filter(pk=order_pk).first()
    shop = Shop.objects.filter(pk=shop_pk).first()
    if o is None or shop is None:
        return []
    w = waiting(o, shop)
    lines = [f"Покупець: {o.client or o.contact_name or o.email}" + (f" ({o.addr_country})" if o.addr_country else ""),
             f"Сума: {_money(o)}" if _money(o) else "",
             f"Оплата: {o.get_payment_method_display()}" if o.payment_method else "",
             *_items(o),
             (f"Прийняти до: {timezone.localtime(w['since'] + timedelta(hours=w['limit'])):%d.%m.%Y %H:%M}"
              if w and w["limit"] and shop.intake_mode == shop.INTAKE_PORTAL else ""),
             f"Minerva: {minerva_url(o)}"]
    url = portal_url(shop, o.order_number) or minerva_url(o)
    m = {"subject": f"🆕 Нове замовлення {o.order_number} — {shop.public_name or shop.name}"[:200],
         "head": f"🆕 Нове замовлення {o.order_number}", "lines": [x for x in lines if x], "summary": "", "link": url}
    out = []
    for user in shop.intake_notify.filter(is_active=True):
        out.append(f"{user.get_username()}: " + deliver(user, m, "Відкрити в порталі" if "/marketplace/" in url
                                                        else "Відкрити в Minerva"))
    return out


def notify_handover(order_pk: int, shop_pk: int, by: str) -> list[str]:
    from agent.notify import deliver
    from sales.models import SalesOrder
    from .models import Shop
    o = SalesOrder.objects.filter(pk=order_pk).first()
    shop = Shop.objects.filter(pk=shop_pk).first()
    if o is None or shop is None or not shop.intake_handover.exists():
        return []
    till = f" — відправити до {o.shipping_deadline:%d.%m.%Y}" if o.shipping_deadline else ""
    portal = portal_url(shop, o.order_number)
    in_minerva = shop.intake_ship == shop.INTAKE_SHIP_MINERVA or not portal
    lines = [f"Прийняв: {by}" if by else "Прийнято само (налаштування магазину)",
             f"Покупець: {o.client or o.contact_name or o.email}" + (f" ({o.addr_country})" if o.addr_country else ""),
             *_items(o),
             f"Оплата: {o.get_payment_status_display()}" if o.payment_status else "",
             f"Портал: {portal}" if portal and in_minerva else "",
             f"Minerva: {minerva_url(o)}" if not in_minerva else ""]
    m = {"subject": f"✅ Прийнято: {o.order_number}{till}"[:200], "head": f"✅ Замовлення {o.order_number} прийнято{till}",
         "lines": [x for x in lines if x], "summary": "", "link": minerva_url(o) if in_minerva else portal}
    out = []
    for user in shop.intake_handover.filter(is_active=True):
        out.append(f"{user.get_username()}: " + deliver(user, m, "Відкрити в Minerva" if in_minerva
                                                        else "Відкрити в порталі"))
    return out


def ship_mail(order_pk: int) -> bool:
    """Лист покупцю з трек-номером — той самий, що «Надіслати клієнту»; не вдруге, і лише коли листи покупцям
    увімкнено («Налаштування → Сповіщення»)."""
    from config.models import NotificationSettings
    from dashboard.notifications import send_ship_notification
    from sales.models import SalesOrder
    o = SalesOrder.objects.filter(pk=order_pk).first()
    ns = NotificationSettings.get()
    if o is None or o.ship_notify_sent_at or not o.tracking_number or not ns.customer_notify_enabled:
        return False
    return bool(send_ship_notification(o))


# ── Налаштування для порталу ────────────────────────────────────────────────────────────────────────────────────

FIELDS = {"mode": "intake_mode", "hours": "intake_hours", "ship": "intake_ship", "ship_mail": "intake_ship_mail"}


def can_settings(staff) -> bool:
    return bool(staff is not None and staff.is_active and "settings.edit" in staff.permissions
                and staff.user.has_perm("shop.change_shop"))


def _people(shop) -> list:
    """Кого можна вибрати в порталі: люди з доступом до сайту цього магазину + уже вибрані (без переліку всієї
    Minerva)."""
    from django.contrib.auth import get_user_model
    ids = set(shop.staff.filter(is_active=True, user__is_active=True).values_list("user_id", flat=True))
    ids |= set(shop.intake_notify.values_list("pk", flat=True)) | set(shop.intake_handover.values_list("pk", flat=True))
    return list(get_user_model().objects.filter(pk__in=ids).order_by("first_name", "last_name", "username"))


def settings_of(shop, staff) -> dict:
    field = shop._meta.get_field
    return {
        "mode": shop.intake_mode, "hours": shop.intake_hours, "ship": shop.intake_ship,
        "ship_mail": shop.intake_ship_mail,
        "notify": sorted(shop.intake_notify.values_list("pk", flat=True)),
        "handover": sorted(shop.intake_handover.values_list("pk", flat=True)),
        "choices": {"mode": [{"value": v, "label": str(lbl)} for v, lbl in field("intake_mode").choices],
                    "ship": [{"value": v, "label": str(lbl)} for v, lbl in field("intake_ship").choices]},
        "people": [{"id": u.pk, "name": _name(u)} for u in _people(shop)],
        "can_edit": can_settings(staff),
        "carriers": CARRIERS,
    }


def save_settings(shop, staff, data: dict) -> list[str]:
    """Зміна налаштувань прийому з порталу (роль із settings.edit + право змінювати магазин у Minerva)."""
    from .models import Shop
    from .site_admin import record_event
    if not can_settings(staff):
        raise PortalError(403, "forbidden", "Змінювати налаштування може адміністратор чи менеджер сайту з правом "
                                            "змінювати магазин у Minerva.")
    data = data if isinstance(data, dict) else {}
    changed = []
    with transaction.atomic():
        s = Shop.objects.select_for_update().get(pk=shop.pk)
        for key, name in FIELDS.items():
            if key not in data:
                continue
            value = data[key]
            if key in ("mode", "ship"):
                allowed = {v for v, _ in s._meta.get_field(name).choices}
                if value not in allowed:
                    raise PortalError(400, "bad_value", "Такого варіанта немає.")
            elif key == "hours":
                if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 720:
                    raise PortalError(400, "bad_value", "Години — від 0 до 720.")
            elif not isinstance(value, bool):
                raise PortalError(400, "bad_value", "Так або ні.")
            if getattr(s, name) != value:
                setattr(s, name, value)
                changed.append(name)
        if changed:
            s.save(update_fields=changed)
        allowed_people = {u.pk for u in _people(s)}
        for key, rel in (("notify", s.intake_notify), ("handover", s.intake_handover)):
            if key not in data:
                continue
            ids = data[key]
            if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
                raise PortalError(400, "bad_value", "Список людей?")
            if set(ids) - allowed_people:
                raise PortalError(400, "bad_value", "Вибрати можна лише людей з доступом до сайту.")
            if set(ids) != set(rel.values_list("pk", flat=True)):
                rel.set(ids)
                changed.append("intake_" + key)
    if changed:
        record_event(shop, "", staff.user.get_username(), "portal_intake", {"fields": changed})
    return changed
