"""🔁 Обмін даними із сайтом магазину (Datenaustausch mit Minerva) — замовлення, Kundenreferenz, суми, оплата,
склад і повна відправка. Документи й їхні версії — shop/doc_versions.py.

Кожна частина вмикається в картці магазину окремо (за замовчуванням вимкнено — відповіді API як раніше):
  Shop.bridge_fields     — додаткові поля в GET /orders/{id}/, у списку /orders/, у відповіді POST і в картці
                           /shop/orders/{PO}/; той самий номер сайту з іншим вмістом — 409 site_ref_conflict;
                           PATCH оплати з чужою / суперечливою оплатою — 409; account_linked — лише за сесією
  Shop.bridge_documents  — версії документів (doc_versions.py)
  Shop.bridge_backchannel— POST /orders/{id}/shop-documents/ (doc_versions.record_shop_send)
  Shop.bridge_events     — вебхуки order.payment_changed, order.documents_changed (api/webhooks.py)

Дані замовлення беруться так, як вони є в Minerva (одна основа для обох відповідей): суми — accounts.order_summary,
оплата — ShopPayment (Stripe) і ShopOrder.payment_date (переказ), відправка — Shipment.handed_over_at (фактична
передача перевізнику) і ShipmentLine (що в посилці). Нічого не вгадується: невідоме лишається null.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.utils import timezone

CUSTOMER_REF_MAX = 60
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
NOTE_MARK = "Bestell-Nr. Kunde:"       # Kompatibilitätsmodus: Kundenreferenz у note, у структурованому заголовку
NOTE_HEAD_END = " | Kunde: "
NOTE_MAX = 500
HS_RE = re.compile(r"^(\d{6}|\d{8}|\d{10})$")
ISO2_RE = re.compile(r"^[A-Z]{2}$")
HANDED_STATUSES = ("in_transit", "delivered")   # посилка вже в перевізника (кількість відома, час — handed_over_at)
SKIP_STATUSES = ("cancelled", "error", "draft")
REVIEW_MAX = 30


class BridgeError(Exception):
    """Помилка обміну: HTTP-статус, стабільний код і текст."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def body(self) -> dict:
        return {"detail": self.message, "code": self.code, **self.extra}


# ── Перемикачі ───────────────────────────────────────────────────────────────

def shop_of(order):
    """Магазин замовлення: ShopOrder, інакше магазин з кодом = джерело замовлення; None — не замовлення магазину."""
    from .models import Shop, ShopOrder
    try:
        info = order.shop_info
    except ShopOrder.DoesNotExist:
        info = None
    if info is not None and info.shop_id:
        return info.shop
    return Shop.objects.filter(slug=order.source).first() if order.source else None


def info_of(order):
    from .models import ShopOrder
    try:
        return order.shop_info
    except ShopOrder.DoesNotExist:
        return None


def fields_on(shop) -> bool:
    return bool(shop is not None and shop.bridge_fields)


# ── Kundenreferenz ───────────────────────────────────────────────────────────

def clean_customer_ref(value) -> str:
    """Номер замовлення клієнта: текст до 60 знаків; пробіли по краях прибираються, усередині й провідні нулі — як є;
    керуючі символи — ValueError. None / "" → ""."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("customer_ref — текст.")
    text = str(value).strip()
    if _CTRL_RE.search(text):
        raise ValueError("customer_ref: керуючі символи (перенос рядка, табуляція…) не дозволені.")
    if len(text) > CUSTOMER_REF_MAX:
        raise ValueError(f"customer_ref: не довше {CUSTOMER_REF_MAX} знаків.")
    return text


def ref_from_note(note) -> tuple[str, str]:
    """(значення, причина відмови) з note у Kompatibilitätsmodus: лише один розділ «Bestell-Nr. Kunde: …» у
    структурованому заголовку — перед « | Kunde: » (коментар покупця); без коментаря покупця заголовок — увесь note.
    Обрізаний note (розділ останній у note довжиною NOTE_MAX), кілька розділів, задовге / керуючі символи —
    ("", причина): жодного вгадування."""
    text = note if isinstance(note, str) else ""
    if NOTE_MARK not in text:
        return "", ""
    head = text.split(NOTE_HEAD_END, 1)[0]
    parts = [p.strip() for p in head.split(" | ")]
    hits = [p for p in parts if p.startswith(NOTE_MARK)]
    if len(hits) != 1:
        return "", ("кілька «Bestell-Nr. Kunde:» у note" if hits
                    else "«Bestell-Nr. Kunde:» не в заголовку note — номер клієнта не взято")
    if NOTE_HEAD_END not in text and len(text) >= NOTE_MAX and parts[-1] == hits[0]:
        return "", "note обрізано на розділі «Bestell-Nr. Kunde:» — номер клієнта не взято"
    try:
        value = clean_customer_ref(hits[0][len(NOTE_MARK):])
    except ValueError as e:
        return "", f"номер клієнта з note: {e}"
    return value, ""


def resolve_customer_ref(explicit, note) -> tuple[str, list[dict]]:
    """(customer_ref, зауваження на перевірку). Явне поле має пріоритет; розбіжність з note — на перевірку."""
    review = []
    from_note, problem = ref_from_note(note)
    if problem:
        review.append(note_item("customer_ref_note", problem))
    if explicit:
        if from_note and from_note != explicit:
            review.append(note_item("customer_ref_conflict",
                                    f"customer_ref «{explicit}» ≠ «{from_note}» з note — взято customer_ref"))
        return explicit, review
    return from_note, review


def note_item(code: str, text: str) -> dict:
    return {"code": code, "text": str(text)[:300], "at": timezone.now().isoformat()}


def add_review(info, *items) -> None:
    """Зауваження на перевірку в ShopOrder.review (без повторів того самого коду й тексту)."""
    from .models import ShopOrder
    items = [i for i in items if i]
    if info is None or not info.pk or not items:
        return
    current = list(info.review or [])
    seen = {(r.get("code"), r.get("text")) for r in current if isinstance(r, dict)}
    for item in items:
        if (item["code"], item["text"]) not in seen:
            current.append(item)
            seen.add((item["code"], item["text"]))
    info.review = current[-REVIEW_MAX:]
    ShopOrder.objects.filter(pk=info.pk).update(review=info.review)


# ── Повтор з тим самим номером сайту ─────────────────────────────────────────

FINGERPRINT_FIELDS = (
    "document_type", "currency", "payment_method", "client", "contact_name", "email", "phone", "buyer_vat_id",
    "addr_street", "addr_city", "addr_zip", "addr_state", "addr_country", "ship_name", "ship_company",
    "ship_phone", "ship_email", "ship_vat_id", "shipping_address", "customer_ref",
)


def _qty_text(v) -> str:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return str(v)
    return format(d.normalize(), "f") if d == d else str(v)


def _norm(v):
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return _qty_text(v)
    if isinstance(v, dict):
        return {str(k): _norm(x) for k, x in sorted(v.items()) if _norm(x) not in ("", {}, [])}
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    return str(v).strip()


def line_key(ln) -> str:
    """Позиція запиту для порівняння: артикул (або ID товару) у верхньому регістрі."""
    sku = ln.get("sku") if isinstance(ln, dict) else None
    if sku:
        return str(sku).strip().upper()
    return f"#{ln.get('product')}" if isinstance(ln, dict) else ""


def fingerprint(data: dict, kind: str = "order") -> str:
    """SHA-256 фахового вмісту запиту сайту: позиції (артикул × к-сть), адреси, оплата, ПДВ, Kundenreferenz.
    Без сесії покупця, дати, мови, note, check_stock і стану оплати — їх повтор може надіслати інакше."""
    lines = sorted((line_key(ln), _qty_text(ln.get("qty"))) for ln in data.get("lines") or [])
    body = {"kind": kind, "lines": lines, "vat_rate": _norm(data.get("vat_rate")),
            "billing": _norm(data.get("billing") or {}),
            **{f: _norm(data.get(f)) for f in FINGERPRINT_FIELDS}}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def repeat_conflict(order, fp: str, lines_in) -> bool:
    """Повтор із тим самим номером сайту: True — вміст інший (409). Замовлення до цієї версії Minerva (без відбитка)
    — порівнюються лише позиції (артикул × к-сть)."""
    info = info_of(order)
    if info is not None and info.request_hash:
        return info.request_hash != fp
    stored = sorted((ln.product.sku.upper(), _qty_text(ln.qty)) for ln in order.lines.select_related("product"))
    sent = sorted((line_key(ln), _qty_text(ln.get("qty"))) for ln in lines_in or [])
    return stored != sent if stored else False


# ── Митні дані позиції ───────────────────────────────────────────────────────

def customs_snapshot(product) -> dict:
    """Митні дані товару на момент замовлення — лише власні поля картки товару (без значень категорії «за
    замовчуванням», схожих артикулів і compliance.hts). Порожнє лишається порожнім."""
    hs = re.sub(r"\D", "", product.hs_code or "")
    origin = (product.country_of_origin or "").strip().upper()
    weight = product.net_weight_g
    return {
        "hs_code": hs if HS_RE.match(hs) else None,
        "origin": origin if ISO2_RE.match(origin) else None,
        "net_weight_g": float(weight) if weight is not None else None,
        "unit_type": product.unit_type or None,
        "source": f"product:{product.pk}:{product.sku}"[:120],
        "product_updated_at": product.updated_at.isoformat() if getattr(product, "updated_at", None) else None,
        "at": timezone.now().isoformat(),
    }


def line_customs(line) -> dict:
    """{hs_code, origin, net_weight_g, unit_type} позиції — зі знімка замовлення; без знімка (старі замовлення) —
    null: нові дані товару для старих документів лише пропонуються, не підставляються."""
    c = line.customs if isinstance(line.customs, dict) else {}
    return {"hs_code": c.get("hs_code"), "origin": c.get("origin"), "net_weight_g": c.get("net_weight_g"),
            "unit_type": c.get("unit_type") or (line.product.unit_type if not c else None)}


# ── Суми ─────────────────────────────────────────────────────────────────────

def _cents(v) -> str | None:
    return None if v is None else f"{Decimal(v):.2f}"


def totals(order, info) -> dict | None:
    """{net, shipping, vat_rate, vat, gross, currency} — рядками з центами, з тих самих даних, що картка магазину
    (accounts.order_summary): net — сума позицій, gross = net + shipping + vat. Запит пропозиції — None."""
    from .accounts import order_summary
    from .models import ShopOrder
    s = order_summary(info if info is not None else ShopOrder(order=order))
    if s["kind"] == "quote":
        return None
    return {"net": _cents(s["net"]), "shipping": _cents(s["shipping"]),
            "vat_rate": _cents(s["vat_rate"]) if s["vat_rate"] is not None else None,
            "vat": _cents(s["vat"]), "gross": _cents(s["gross"]), "currency": s["currency"]}


# ── Оплата ───────────────────────────────────────────────────────────────────

def payment_state(order, info) -> dict:
    """paid_at (Stripe — лише підтверджена оплата, сума й валюта = брутто замовлення), payment_date (банківський
    день переказу — з доказу), payment_processing і що перевірити. Без доказу — null, жодних дат з імпорту чи PATCH."""
    from .models import ShopPayment
    pays = list(order.shop_payments.all())
    review = []
    processing = any(p.status == ShopPayment.PROCESSING for p in pays)
    paid = [p for p in pays if p.status == ShopPayment.PAID]
    refunded = [p for p in pays if p.status == ShopPayment.REFUNDED]
    if refunded:
        review.append("refund")
    paid_at = payment_date = None
    if order.payment_status == "paid":
        if len(paid) == 1:
            p = paid[0]
            t = totals(order, info) or {}
            gross = t.get("gross")
            if (gross is not None and _cents(p.amount) == gross
                    and (p.currency or "").upper() == (order.currency or "").upper() and p.paid_at):
                paid_at = p.paid_at
            else:
                review.append("stripe_amount")
        elif len(paid) > 1:
            review.append("double_payment")
        elif info is not None and info.payment_date:
            payment_date = info.payment_date
        else:
            review.append("no_payment_proof")
    return {"paid_at": paid_at, "payment_date": payment_date, "payment_processing": processing,
            "payment_review": review}


def check_payment_patch(order, data: dict) -> dict:
    """PATCH сайту (Vorkasse): перевірити й повернути, що записати. BridgeError — 400 / 409.
    Той самий переказ двічі — без змін (200); чужа / інша оплата, скасоване замовлення, Stripe-оплата —
    409; payment_date — день у форматі РРРР-ММ-ДД, не в майбутньому."""
    from sales.models import SalesOrder
    from .models import ShopPayment
    out = {}
    raw_date = data.get("payment_date")
    pay_date = None
    if raw_date not in (None, ""):
        if not isinstance(raw_date, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_date):
            raise BridgeError(400, "bad_payment_date", "payment_date: дата у форматі РРРР-ММ-ДД.")
        try:
            pay_date = date.fromisoformat(raw_date)
        except ValueError:
            raise BridgeError(400, "bad_payment_date", "payment_date: такої дати немає.")
        if pay_date > timezone.localdate() + timedelta(days=1):
            raise BridgeError(400, "bad_payment_date", "payment_date у майбутньому.")
        if order.order_date and pay_date < order.order_date - timedelta(days=31):
            raise BridgeError(409, "payment_date_conflict", "payment_date набагато раніше за дату замовлення.")
    new_status = data.get("payment_status")
    ref = str(data.get("payment_reference") or "").strip()
    info = info_of(order)
    if new_status is None and pay_date is not None and order.payment_status != "paid":
        raise BridgeError(409, "payment_not_paid", "payment_date — лише для оплаченого замовлення.")
    if new_status == "paid" or (new_status is None and pay_date is not None):
        if order.status == "cancelled":
            raise BridgeError(409, "order_cancelled", "Замовлення скасовано — оплату не записано.")
        stripe_paid = order.shop_payments.filter(status=ShopPayment.PAID).exists()
        if stripe_paid and ref and ref != order.payment_reference:
            raise BridgeError(409, "double_payment", "Замовлення вже оплачене онлайн (Stripe) — переказ не записано.")
        if order.shop_payments.filter(status=ShopPayment.PROCESSING).exists() and order.payment_status != "paid":
            raise BridgeError(409, "payment_processing", "Онлайн-оплата ще обробляється — переказ не записано.")
        if ref:
            other = (SalesOrder.objects.filter(payment_reference=ref, source=order.source)
                     .exclude(pk=order.pk).values_list("order_number", flat=True).first())
            if other:
                raise BridgeError(409, "reference_used", f"Цей переказ уже записано до іншого замовлення ({other}).",
                                  order_number=other)
        if order.payment_status == "paid":
            if ref and order.payment_reference and ref != order.payment_reference:
                raise BridgeError(409, "payment_conflict", "Замовлення вже оплачене іншим платежем.",
                                  payment_reference=order.payment_reference)
        if pay_date is not None and info is not None and info.payment_date and info.payment_date != pay_date:
            raise BridgeError(409, "payment_date_conflict",
                              f"День оплати вже записано інший ({info.payment_date.isoformat()}).",
                              payment_date=info.payment_date.isoformat())
    elif new_status is not None and new_status != "paid" and order.payment_status == "paid":
        raise BridgeError(409, "payment_conflict", "Замовлення оплачене — сайт не може зняти оплату. Повернення "
                                                   "коштів веде Minerva.")
    if pay_date is not None:
        out["payment_date"] = pay_date
    return out


def save_payment_date(order, pay_date, source: str) -> bool:
    """День оплати в ShopOrder (лише якщо ще порожній). → чи записано."""
    from .models import ShopOrder
    if pay_date is None:
        return False
    n = (ShopOrder.objects.filter(order=order, payment_date__isnull=True)
         .update(payment_date=pay_date, payment_date_source=source[:12]))
    if n and fields_on(shop_of(order)):
        from api.webhooks import payment_changed
        payment_changed(order.pk)
    return bool(n)


def transfer_paid(order, rows) -> None:
    """💶 Оплата переказом підтверджена (сама чи людиною): день оплати — день зарахування, лише коли переказ
    один (кілька частин — на перевірку: котрий день вважати днем оплати, вирішує людина)."""
    days = sorted({r.booked_on for r in rows if r.booked_on})
    if len(rows) == 1 and days:
        save_payment_date(order, days[0], "transfer")
    elif len(rows) > 1:
        info = info_of(order)
        if info is not None:
            add_review(info, {"code": "transfer_split",
                              "text": "Оплата кількома переказами — день оплати не записано сам."})


# ── Склад ────────────────────────────────────────────────────────────────────

def stock_status(order) -> str | None:
    """reserved — товар узято під замовлення / є; backorder — бракує; released — скасовано (повернуто);
    shipped — відправлено. Без впливу на склад / запит пропозиції — None."""
    if (order.document_type or "SALE") != "SALE" or not order.affects_stock:
        return None
    if order.status == "cancelled":
        return "released"
    if order.status in ("shipped", "delivered"):
        return "shipped"
    from inventory.services.stock import order_lines_cover
    try:
        cover = order_lines_cover(order)
    except Exception:  # noqa: BLE001 — склад недоступний: краще «невідомо», ніж вигадка
        return None
    for c in cover.values():
        if c.get("free", Decimal("0")) < c.get("need", Decimal("0")):
            return "backorder"
    return "reserved"


# ── Відправка ────────────────────────────────────────────────────────────────

def _qty_out(v: Decimal):
    return float(v) if v is not None else None


def shipping_state(order) -> dict:
    """Повна відправка з фактичних передач перевізнику.

    Посилка рахується, коли вона в перевізника (статус «В дорозі» / «Доставлено» або є час передачі) і не
    скасована; її вміст — ShipmentLine, без рядків — усе замовлення. lines: {pk позиції: передано} (None —
    невідомо: замовлення «Відправлено» без жодної такої посилки). shipment_complete: True — кожна позиція рівно
    передана й у кожної посилки є час передачі; False — ще не все; None — невідомо / більше, ніж замовлено.
    last_handover — найпізніша передача (лише коли complete)."""
    lines = list(order.lines.all())
    shipments = [s for s in order.shipments.all()
                 if s.status not in SKIP_STATUSES and (s.status in HANDED_STATUSES or s.handed_over_at)]
    review = []
    items_of = {}
    for s in shipments:
        rows = list(s.lines.all())
        items_of[s.pk] = ({r.order_line_id: Decimal(r.qty) for r in rows} if rows
                          else {ln.pk: Decimal(ln.qty) for ln in lines})
    shipped = {ln.pk: Decimal("0") for ln in lines}
    for items in items_of.values():
        for lid, q in items.items():
            if lid in shipped:
                shipped[lid] += q
    if not shipments and order.status in ("shipped", "delivered"):
        return {"lines": {ln.pk: None for ln in lines}, "complete": None, "last_handover": None,
                "items": {}, "review": ["no_handover_proof"]}
    over = any(shipped[ln.pk] > Decimal(ln.qty) for ln in lines)
    exact = bool(lines) and all(shipped[ln.pk] == Decimal(ln.qty) for ln in lines)
    times_known = all(s.handed_over_at for s in shipments)
    if over:
        complete = None
        review.append("over_shipped")
    elif exact:
        complete = True if times_known else None
        if not times_known:
            review.append("handover_time_missing")
    else:
        complete = False
    last = max((s.handed_over_at for s in shipments if s.handed_over_at), default=None) if complete else None
    return {"lines": shipped, "complete": complete, "last_handover": last, "items": items_of, "review": review}


# ── Відповіді API ────────────────────────────────────────────────────────────

def _iso(dt):
    """ISO 8601 з поясом Europe/Berlin (TIME_ZONE): календарний день той самий, що бачить людина."""
    if not dt:
        return None
    return (timezone.localtime(dt) if timezone.is_aware(dt) else dt).isoformat()


def order_extras(order) -> dict:
    """Додаткові поля для GET /orders/{id}/ (і відповіді POST / PATCH), якщо в магазині ввімкнено bridge_fields.
    {} — вимкнено або не замовлення магазину."""
    shop = shop_of(order)
    if not fields_on(shop):
        return {}
    info = info_of(order)
    pay = payment_state(order, info)
    ship = shipping_state(order)
    review = list(pay.pop("payment_review")) + list(ship["review"])
    return {
        "site_ref": (info.site_ref or None) if info is not None else None,
        "customer_ref": order.customer_ref or None,
        "kind": "quote" if order.document_type == "QUOTE" else "order",
        "totals": totals(order, info),
        "paid_at": _iso(pay["paid_at"]),
        "payment_date": pay["payment_date"].isoformat() if pay["payment_date"] else None,
        "payment_processing": pay["payment_processing"],
        "stock_status": stock_status(order),
        "shipment_complete": ship["complete"],
        "_ship": ship,
        "review": [r.get("code") for r in (info.review or []) if isinstance(r, dict)] + review if info else review,
    }


def apply_order_extras(order, data: dict) -> dict:
    """Дописати додаткові поля у відповідь SalesOrderDetailSerializer (на місці). Вимкнено — без customer_ref,
    щоб відповідь лишилась як раніше."""
    extras = order_extras(order)
    if not extras:
        data.pop("customer_ref", None)
        return data
    ship = extras.pop("_ship")
    data.update(extras)
    if ship["complete"] and ship["last_handover"]:
        data["shipped_at"] = _iso(ship["last_handover"])     # день відправки = остання фактична передача
    by_line = {ln.pk: ln for ln in order.lines.all()}
    for row in data.get("lines") or []:
        ln = by_line.get(row.get("id"))
        if ln is None:
            continue
        row["shipped_qty"] = _qty_out(ship["lines"].get(ln.pk))
        row.update(line_customs(ln))
    shipments = {s.pk: s for s in order.shipments.all()}
    for row in data.get("shipments") or []:
        s = shipments.get(row.get("id"))
        if s is None:
            continue
        row["shipped_at"] = _iso(s.handed_over_at)
        items = ship["items"].get(s.pk)
        row["items"] = ([{"line_id": lid, "qty": _qty_out(q)} for lid, q in sorted(items.items())]
                        if items is not None else [])
    return data


def list_extras(orders) -> dict:
    """{pk: {site_ref, customer_ref, kind}} для списку /orders/ — лише замовлення магазинів з bridge_fields."""
    from .models import Shop, ShopOrder
    orders = list(orders)
    on = set(Shop.objects.filter(bridge_fields=True).values_list("slug", flat=True))
    pks = [o.pk for o in orders if o.source in on]
    if not pks:
        return {}
    refs = dict(ShopOrder.objects.filter(order_id__in=pks).values_list("order_id", "site_ref"))
    return {o.pk: {"site_ref": refs.get(o.pk) or None, "customer_ref": o.customer_ref or None,
                   "kind": "quote" if o.document_type == "QUOTE" else "order"}
            for o in orders if o.pk in set(pks)}


TRANSFER_STATES = {"paid_auto": "paid_auto", "paid_before": "paid_auto", "accepted": "paid_manual"}


def card_extras(o, data: dict, *, money=True) -> dict:
    """Картка магазину /shop/orders/{PO}/ з bridge_fields: customer_ref, ID і митні дані позицій, ID оплат,
    переказів (стан paid_auto / paid_manual, решта — review), дата передачі посилок, оплата й повна відправка."""
    shop = shop_of(o)
    if not fields_on(shop):
        return data
    info = info_of(o)
    data["customer_ref"] = o.customer_ref or None
    lines = list(o.lines.all())
    ship = shipping_state(o)
    pay = payment_state(o, info)
    rows = data.get("lines") or []
    for row, ln in zip(rows, lines):          # позиції з order_detail — у тому самому порядку, що o.lines.all()
        row["id"] = ln.pk
        row.update(line_customs(ln))
        row["shipped_qty"] = _qty_out(ship["lines"].get(ln.pk))
    pays = list(o.shop_payments.all())
    for row, p in zip(data.get("payments") or [], pays):
        row["id"] = f"stripe-{p.pk}"
        row["livemode"] = bool(p.livemode)
        if not money:
            row.pop("amount", None)
    transfers = [t for t in sorted(o.shop_transfers.all(), key=lambda t: (t.booked_on, t.pk)) if t.state != "dismissed"]
    for row, t in zip(data.get("transfers") or [], transfers):
        row["id"] = f"transfer-{t.pk}"
        row["minerva_state"] = t.state
        row["state"] = TRANSFER_STATES.get(t.state, "review")
    visible = [s for s in o.shipments.all() if s.status != "cancelled"]
    for row, s in zip(data.get("shipments") or [], visible):
        row["id"] = s.pk
        row["shipped_at"] = _iso(s.handed_over_at)
        items = ship["items"].get(s.pk)
        row["items"] = [{"line_id": lid, "qty": _qty_out(q)} for lid, q in sorted((items or {}).items())]
    data["paid_at"] = _iso(pay["paid_at"])
    data["payment_date"] = pay["payment_date"].isoformat() if pay["payment_date"] else None
    data["payment_processing"] = pay["payment_processing"]
    data["shipment_complete"] = ship["complete"]
    data["shipped_handover_at"] = _iso(ship["last_handover"])
    if ship["complete"] and ship["last_handover"]:   # день відправки = день останньої передачі (Europe/Berlin)
        data["shipped_at"] = timezone.localtime(ship["last_handover"]).date().isoformat()
    return data


# ── Хто відповідає за документи ──────────────────────────────────────────────

def duty_of(order, kind: str) -> str:
    """"webshop" / "minerva" / "" (як було) — лише зі знімка замовлення (ShopOrder.duty, записується при
    створенні замовлення сайтом). Зміна в магазині діє на нові замовлення; давні — як були, доки людина
    не змінить відповідальність саме цього замовлення (set_duty, з журналом)."""
    info = info_of(order)
    if info is not None and isinstance(info.duty, dict):
        return str(info.duty.get(kind) or "")
    return ""


def webshop_duty(order, kind: str) -> bool:
    from .models import Shop
    return duty_of(order, kind) == Shop.DUTY_WEBSHOP


def clean_duty(raw) -> dict:
    from .models import Shop
    kinds = {k for k, _ in Shop.DUTY_KINDS}
    out = {}
    for k, v in (raw or {}).items() if isinstance(raw, dict) else []:
        if k in kinds and v in (Shop.DUTY_MINERVA, Shop.DUTY_WEBSHOP):
            out[k] = v
    return out


def set_duty(info, kind: str, value: str, user=None) -> dict:
    """Змінити відповідальність за документ уже прийнятого замовлення — лише явно, із записом у журнал аудиту."""
    from .models import Shop, ShopOrder
    if kind not in {k for k, _ in Shop.DUTY_KINDS} or value not in ("", Shop.DUTY_MINERVA, Shop.DUTY_WEBSHOP):
        raise BridgeError(400, "bad_duty", "Невідомий вид документа або значення.")
    before = dict(info.duty or {})
    after = dict(before)
    if value:
        after[kind] = value
    else:
        after.pop(kind, None)
    if after == before:
        return after
    ShopOrder.objects.filter(pk=info.pk).update(duty=after)
    info.duty = after
    try:
        from core.models import AuditLog
        from django.contrib.contenttypes.models import ContentType
        AuditLog.objects.create(user=user, action=AuditLog.Action.UPDATE,
                                content_type=ContentType.objects.get_for_model(ShopOrder),
                                object_id=str(info.pk), object_repr=str(info.order)[:200],
                                extra={"duty": {"before": before, "after": after}})
    except Exception:  # noqa: BLE001 — журнал не повинен ламати зміну
        import logging
        logging.getLogger(__name__).warning("duty audit failed for %s", info.pk)
    return after
