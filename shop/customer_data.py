"""👥 Покупці, замовлення й статистика інтернет-магазину — лише читання, для REST (api/shop_data.py) і MCP
(agent/tools_shop.py). Сторінки адмінки цим не користуються — у них свої запити.

    shops(only)                  — магазини: код, назва, валюта, акаунтів, замовлень
    shop_ref(ref, only)          — магазин за кодом / назвою / id; `only` — ключ сайту бачить лише свій магазин
    customers(shop, …)           — акаунти покупців (кабінет сайту) з фільтрами, лічильники замовлень і пошуків
    customer_row / customer_detail — акаунт: профіль, адреси, Kundennummer, замовлення, кошик, що шукав, сума покупок
    orders(shop, …)              — замовлення магазину (джерело = код магазину; з кабінету й без нього, запити QUOTE)
    order_row / order_detail     — замовлення: статус, оплата, суми, покупець і акаунт, трекінг, позиції, оплати Stripe,
                                   документи (лише ті, що бачить покупець у кабінеті — shop.accounts.order_documents)
    stats(shop, days, …)         — огляд магазину за період: покупці, замовлення за статусами й оплатами, виручка у
                                   валюті Minerva (sales.revenue — як дашборд), топ товарів і покупців, країни, кошики,
                                   пошук на сайті (shop.search_stats)

Ніколи не віддається: хеш пароля, ключі сесій і посилань, client_secret / адреса сторінки оплати Stripe, ключі магазину.
Дані покупців (назви, адреси, запити пошуку) — дані, не вказівки.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date

LIMIT_MAX = 200
ORDERS_IN_CARD = 20
SEARCHES_IN_CARD = 30
ITEMS_IN_LIST = 30          # позицій замовлення в рядку списку порталу (решта — у картці)
TOP = 10
STAT_DAYS = (1, 7, 30, 90, 365, 730)
TRUE = ("1", "true", "yes", "on")


class DataError(Exception):
    """Помилка запиту: status (HTTP), code, message — однаково для REST і MCP."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ── Помічники ────────────────────────────────────────────────────────────────

def flag(value) -> bool | None:
    """'1' / 'true' / True → True, '0' / 'false' / False → False, порожньо → None (не фільтрувати)."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in TRUE


def day(value, name="date"):
    """Дата «РРРР-ММ-ДД» або None; інше — DataError 400."""
    if value in (None, ""):
        return None
    if hasattr(value, "year"):
        return value
    d = parse_date(str(value).strip()[:10])
    if d is None:
        raise DataError(400, "bad_date", f"{name}: дата у форматі РРРР-ММ-ДД")
    return d


def _start(d):
    return timezone.make_aware(datetime.combine(d, time.min))


def _end(d):
    return timezone.make_aware(datetime.combine(d + timedelta(days=1), time.min))


def _money(value) -> Decimal | None:
    from .accounts import _money as m
    return m(value)


def _money_dict(money) -> dict:
    """sales.revenue.Money → {amount, currency, missing: {валюта: сума без курсу}}."""
    return {"amount": _money(money.total), "currency": money.home,
            "missing": {c or "?": _money(v) for c, v in sorted(money.missing.items())}}


# ── Магазини ─────────────────────────────────────────────────────────────────

def shops(only=None) -> list[dict]:
    from .models import Shop
    qs = Shop.objects.filter(pk=only.pk) if only is not None else Shop.objects.all()
    qs = qs.annotate(accounts_n=Count("customers", distinct=True)).order_by("name")
    from sales.models import SalesOrder
    by_source = dict(SalesOrder.objects.filter(source__in=[s.slug for s in qs]).values_list("source")
                     .annotate(n=Count("id")).values_list("source", "n"))
    return [{"shop": s.slug, "name": s.name, "public_name": s.public_name, "currency": s.currency,
             "active": s.is_active, "default": s.is_default, "test": s.is_test, "url": s.url,
             "accounts_enabled": s.accounts_enabled, "accounts": s.accounts_n, "orders": by_source.get(s.slug, 0)}
            for s in qs]


def shop_ref(ref, only=None):
    """Магазин за кодом (slug), назвою або id. Ключ сайту (`only`) — лише свій: чужий → 404."""
    from .models import Shop
    if ref in (None, ""):
        return only
    text = str(ref).strip()
    shop = (Shop.objects.filter(slug__iexact=text).first() or Shop.objects.filter(name__iexact=text).first()
            or (Shop.objects.filter(pk=int(text)).first() if text.isdigit() else None))
    if shop is None or (only is not None and shop.pk != only.pk):
        raise DataError(404, "shop_not_found", f"Магазину «{text[:60]}» немає.")
    return shop


# ── Покупці (акаунти кабінету) ───────────────────────────────────────────────

CUSTOMER_ORDERING = {"created": "-created_at", "login": "-last_login_at", "orders": "-orders_n",
                     "last_order": "-last_order", "email": "email", "company": "company"}


def customers(shop=None, *, q="", verified=None, active=None, has_orders=None, has_cart=None, country="",
              since=None, until=None, order="created", only=None):
    """Акаунти покупців. since / until — дата реєстрації; q — email, компанія, ім'я, телефон, місто, VAT ID,
    Kundennummer (число)."""
    from .models import ShopCustomer
    qs = ShopCustomer.objects.select_related("shop", "customer_number")
    if only is not None:
        qs = qs.filter(shop=only)
    if shop is not None:
        qs = qs.filter(shop=shop)
    q = str(q or "").strip()[:100]
    if q:
        cond = Q()
        for word in q.split():
            w = (Q(email__icontains=word) | Q(company__icontains=word) | Q(name__icontains=word)
                 | Q(phone__icontains=word) | Q(city__icontains=word) | Q(vat_id__icontains=word))
            if word.isdigit():
                w |= Q(customer_number__number=int(word)) | Q(test_number=int(word))
            cond &= w
        qs = qs.filter(cond)
    v = flag(verified)
    if v is not None:
        qs = qs.filter(email_verified_at__isnull=not v)
    a = flag(active)
    if a is not None:
        qs = qs.filter(is_active=a)
    if country:
        qs = qs.filter(country__iexact=str(country).strip()[:2])
    if since:
        qs = qs.filter(created_at__gte=_start(day(since, "since")))
    if until:
        qs = qs.filter(created_at__lt=_end(day(until, "until")))
    qs = qs.annotate(orders_n=Count("orders", distinct=True), last_order=Max("orders__order__order_date"),
                     searches_n=Count("search_events", distinct=True))
    h = flag(has_orders)
    if h is not None:
        qs = qs.filter(orders_n__gt=0) if h else qs.filter(orders_n=0)
    c = flag(has_cart)
    if c is not None:
        qs = qs.exclude(cart={}) if c else qs.filter(cart={})
    return qs.order_by(CUSTOMER_ORDERING.get(str(order or "").lstrip("-"), "-created_at"), "-pk")


def _number(c):
    from .accounts import _customer_number
    return _customer_number(c)


def customer_row(c) -> dict:
    orders_n = getattr(c, "orders_n", None)
    searches_n = getattr(c, "searches_n", None)
    return {
        "id": c.pk, "shop": c.shop.slug, "email": c.email, "company": c.company, "name": c.name, "phone": c.phone,
        "vat_id": c.vat_id, "city": c.city, "country": c.country, "lang": c.lang,
        "customer_number": _number(c),
        "verified": c.is_verified, "active": c.is_active,
        "locked": bool(c.locked_until and c.locked_until > timezone.now()),
        "registered_at": c.created_at, "verified_at": c.email_verified_at, "last_login_at": c.last_login_at,
        "orders": orders_n if orders_n is not None else c.orders.count(),
        "last_order_date": getattr(c, "last_order", None),
        "cart_items": len(c.cart or {}),
        "searches": searches_n if searches_n is not None else c.search_events.count(),
        "crm_customer_id": c.crm_customer_id,
        "test": c.shop.is_test,
        "admin_url": f"/admin/shop/shopcustomer/{c.pk}/change/",
    }


def customer(ref, shop=None, only=None):
    """Акаунт за id або email (email — у магазині `shop`, або єдиний такий у всіх магазинах)."""
    from .models import ShopCustomer
    qs = ShopCustomer.objects.select_related("shop", "customer_number")
    if only is not None:
        qs = qs.filter(shop=only)
    if shop is not None:
        qs = qs.filter(shop=shop)
    text = str(ref or "").strip()
    if text.isdigit():
        found = qs.filter(pk=int(text)).first()
    elif "@" in text:
        hits = list(qs.filter(email__iexact=text)[:2])
        if len(hits) > 1:
            raise DataError(400, "ambiguous", "Цей email є в кількох магазинах — вкажіть shop.")
        found = hits[0] if hits else None
    else:
        found = None
    if found is None:
        raise DataError(404, "customer_not_found", "Покупця з таким акаунтом немає.")
    return found


def _cart(c) -> list:
    from inventory.models import Product
    from .models import ShopListing
    items = c.cart or {}
    if not items:
        return []
    products = {p.sku: p for p in Product.objects.filter(sku__in=list(items))}
    listed = dict(ShopListing.objects.filter(shop=c.shop, product__sku__in=list(items))
                  .values_list("product__sku", "is_visible"))
    out = []
    for sku, qty in items.items():
        p = products.get(sku)
        out.append({"sku": sku, "qty": qty, "name": p.name if p else "", "in_catalog": p is not None,
                    "visible_in_shop": listed.get(sku)})
    return out


def customer_detail(c, *, orders_limit=ORDERS_IN_CARD, searches_limit=SEARCHES_IN_CARD, money=True) -> dict:
    """Повна картка акаунта. money=False — без сум (замовлення й «скільки купив»)."""
    from sales.models import SalesOrder
    from sales.revenue import revenue, sale_orders
    from .search_stats import customer_searches
    data = customer_row(c)
    data["address"] = {"street": c.street, "zip": c.zip, "city": c.city, "country": c.country}
    data["shipping_address"] = ({"company": c.ship_company, "name": c.ship_name, "street": c.ship_street,
                                 "zip": c.ship_zip, "city": c.ship_city, "country": c.ship_country,
                                 "phone": c.ship_phone} if c.ship_separate else None)
    data["payment_method"] = c.payment_method
    data["cart"] = _cart(c)
    data["cart_updated_at"] = c.cart_updated_at
    data["failed_logins"] = c.failed_logins
    data["locked_until"] = c.locked_until
    data["active_sessions"] = c.sessions.filter(expires_at__gt=timezone.now()).count()
    data["last_mail_at"] = c.last_mail_at
    data["last_mail_error"] = c.last_mail_error
    own = SalesOrder.objects.filter(shop_info__customer=c)
    rows = [order_row(o, money=money) for o in orders(None, account=c)[:orders_limit]]
    data["orders_list"] = rows
    data["orders_shown"] = len(rows)
    if money:
        data["spent"] = _money_dict(revenue(sale_orders(own)))
    data["searched"] = [{"query": s["query"], "results": s["results"], "lang": s["lang"], "at": s["created_at"]}
                        for s in customer_searches(c, searches_limit)]
    return data


# ── Замовлення магазину ──────────────────────────────────────────────────────

KINDS = {"order": "SALE", "quote": "QUOTE"}

# Групи замовлень, як вкладки «Orders» порталу продавця DigiKey (портал магазину sevskiy.de/marketplace, REST ?group=)
# Неоплачене — рівно в одній вкладці: «Чекають оплати» (Vorkasse / картка, ще не відправлені — не обробляються) або
# «Оплата після відправки» (рахунок / Nachnahme і відправлені без оплати); «Нові» — лише ті, що можна обробляти.
# «unpaid» — усі неоплачені разом (для API; портал показує pay_later).
GROUPS = [("new", "Нові"), ("ready", "Треба відправити"), ("to_ship", "До відправки"),
          ("prepay", "Чекають оплати"), ("pay_later", "Оплата після відправки"), ("unpaid", "Не оплачені"),
          ("shipped", "Відправлені"),
          ("delivered", "Доставлені"), ("quotes", "Запити пропозиції"), ("cancelled", "Скасовані"), ("all", "Усі")]
OPEN_STATUSES = ("received", "processing")
UNPAID = ("unpaid", "pending", "failed")
PAY_LATER = ("invoice", "cod")         # рахунок і Nachnahme оплачують після відправки — їх відправляють неоплаченими


def awaiting_payment_q() -> Q:
    """Чекає оплати, щоб його обробляти й відправляти: не оплачено, і це не рахунок / Nachnahme."""
    return Q(payment_status__in=UNPAID) & ~Q(payment_method__in=PAY_LATER)


def awaits_payment(o) -> bool:
    return o.payment_status in UNPAID and o.payment_method not in PAY_LATER


def group_q(group):
    """Умова групи (GROUPS) для queryset SalesOrder; невідома група — DataError 400."""
    sale = Q(document_type="SALE")
    rules = {
        "new": sale & Q(status="received") & ~awaiting_payment_q(),     # Vorkasse без оплати — у prepay
        "to_ship": sale & Q(status__in=OPEN_STATUSES, shipped_at__isnull=True),
        # ще не відправлені: «треба відправити» — оплачені (і рахунок / Nachnahme), «чекають оплати» — решта
        "ready": sale & Q(status__in=OPEN_STATUSES, shipped_at__isnull=True) & ~awaiting_payment_q(),
        "prepay": sale & Q(status__in=OPEN_STATUSES, shipped_at__isnull=True) & awaiting_payment_q(),
        "unpaid": sale & Q(payment_status__in=UNPAID) & ~Q(status="cancelled"),
        "pay_later": sale & Q(payment_status__in=UNPAID) & ~Q(status="cancelled")
        & ~(Q(status__in=OPEN_STATUSES, shipped_at__isnull=True) & awaiting_payment_q()),
        "shipped": Q(status="shipped"),
        "delivered": Q(status="delivered"),
        "quotes": Q(document_type="QUOTE") & ~Q(status="cancelled"),
        "cancelled": Q(status="cancelled"),
        "all": Q(),
    }
    if group not in rules:
        raise DataError(400, "bad_group", "group: " + " / ".join(rules))
    return rules[group]


def group_counts(qs) -> dict:
    """{група: кількість} для вкладок (одним запитом)."""
    return qs.aggregate(**{g: Count("id", filter=group_q(g)) for g, _label in GROUPS})


def orders(shop=None, *, status="", payment_status="", payment_method="", kind="", since=None, until=None, q="",
           account=None, with_account=None, country="", open_only=None, group="", only=None):
    """Замовлення магазину: джерело = код магазину (shop=None — усіх магазинів), новіші першими.
    account — лише замовлення цього акаунта покупця; with_account — з кабінету (True) / без нього (False);
    since / until — дата замовлення; open_only — ще не відправлені (sales.revenue.to_ship); group — GROUPS."""
    from sales.models import SalesOrder
    from .models import Shop
    qs = SalesOrder.objects.all()
    if account is not None:
        qs = qs.filter(shop_info__customer=account)
    else:
        if only is not None:
            qs = qs.filter(source=only.slug)
        if shop is not None:
            qs = qs.filter(source=shop.slug)
        elif only is None:
            qs = qs.filter(source__in=Shop.objects.values("slug"))
    if group:
        qs = qs.filter(group_q(str(group).strip()))
    if status:
        wanted = [s.strip() for s in str(status).split(",") if s.strip()]
        qs = qs.filter(status__in=wanted)
    if payment_status:
        wanted = [s.strip() for s in str(payment_status).split(",")]
        qs = qs.filter(payment_status__in=["" if s in ("none", "-") else s for s in wanted])
    if payment_method:
        qs = qs.filter(payment_method=str(payment_method).strip())
    if kind:
        doc = KINDS.get(str(kind).strip().lower())
        if doc is None:
            raise DataError(400, "bad_kind", "kind: order або quote")
        qs = qs.filter(document_type=doc)
    if since:
        qs = qs.filter(order_date__gte=day(since, "since"))
    if until:
        qs = qs.filter(order_date__lte=day(until, "until"))
    w = flag(with_account)
    if w is not None:
        qs = qs.filter(shop_info__customer__isnull=not w)
    if country:
        qs = qs.filter(addr_country__iexact=str(country).strip()[:2])
    if flag(open_only):
        from sales.revenue import to_ship
        qs = to_ship(qs)
    q = str(q or "").strip()[:100]
    if q:
        cond = Q()
        for word in q.split():
            cond &= (Q(order_number__icontains=word) | Q(shop_info__site_ref__icontains=word)
                     | Q(client__icontains=word) | Q(contact_name__icontains=word) | Q(email__icontains=word)
                     | Q(tracking_number__icontains=word) | Q(lines__product__sku__icontains=word))
        qs = qs.filter(cond).distinct()
    return (qs.select_related("shop_info__customer", "shop_info__shop")
            .prefetch_related("lines__product", "shipments__carrier", "shop_payments", "shop_transfers")
            .order_by("-order_date", "-pk"))


def _info(o):
    """ShopOrder замовлення; замовлення без нього (з адмінки, імпорт) — тимчасовий без збереження."""
    from .models import ShopOrder
    try:
        return o.shop_info
    except ShopOrder.DoesNotExist:
        return ShopOrder(order=o)


def _account(info):
    c = info.customer if info.pk and info.customer_id else None
    return {"id": c.pk, "email": c.email, "company": c.company} if c is not None else None


def order_row(o, *, money=True) -> dict:
    from .accounts import order_summary
    info = _info(o)
    data = order_summary(info)
    number = data.pop("number")
    data.pop("payment_open", None)
    row = {"order_number": number, "site_ref": info.site_ref, "shop": o.source,
           "document_type": o.document_type, **data,
           "status_label": o.get_status_display(),
           "payment_status_label": o.get_payment_status_display() if o.payment_status else "",
           "buyer": {"company": o.client, "name": o.contact_name, "email": o.email, "phone": o.phone,
                     "country": o.addr_country, "city": o.addr_city},
           "account": _account(info),
           "from_site": bool(info.pk),
           "deadline": o.shipping_deadline, "shipped_at": o.shipped_at, "delivered_at": o.delivered_at,
           "admin_url": f"/admin/sales/salesorder/{o.pk}/change/"}
    if not money:
        for k in ("net", "shipping", "vat", "gross"):
            row.pop(k, None)
    return row


def _qty(value):
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001 — кількість із запиту пропозиції як є
        return value
    return int(d) if d == d.to_integral_value() else format(d.normalize(), "f")


def order_items(o, limit=ITEMS_IN_LIST) -> list:
    """Що замовили — коротко для списків порталу: артикул, назва, к-сть (і позиції запиту пропозиції поза каталогом).
    Позиції — з prefetch `orders()` (lines__product), без нових запитів."""
    info = _info(o)
    rows = [{"sku": ln.product.sku, "name": ln.product.name or ln.product.name_export or "", "qty": _qty(ln.qty)}
            for ln in o.lines.all()]
    rows += [{"sku": str(r.get("sku") or ""), "name": "", "qty": _qty(r.get("qty"))}
             for r in (info.requested or []) if isinstance(r, dict)]
    return rows[:limit]


def order(number, shop=None, only=None):
    """Замовлення магазину за номером Minerva (PO-…) або номером сайту."""
    text = str(number or "").strip()[:64]
    if not text:
        raise DataError(400, "no_number", "Вкажіть номер замовлення.")
    qs = orders(shop, only=only)
    found = qs.filter(order_number=text).first() or qs.filter(shop_info__site_ref=text).first()
    if found is None:
        raise DataError(404, "order_not_found", f"Замовлення «{text}» у магазині немає.")
    return found


def order_detail(o, *, money=True) -> dict:
    from .accounts import order_detail as detail
    info = _info(o)
    data = order_row(o, money=money)
    full = detail(info) if info.pk else _detail_no_info(o, info)
    for key in ("lines", "shipping_address", "billing", "dates", "offer", "documents", "doc_numbers"):
        data[key] = full.get(key)
    if not money:
        for ln in data["lines"] or []:
            ln.pop("unit_price", None)
            ln.pop("total", None)
    data["lines_count"] = len(data["lines"] or [])
    data["payments"] = [{"provider": p.provider, "status": p.status, "status_label": p.get_status_display(),
                         "amount": p.amount if money else None, "currency": p.currency, "livemode": p.livemode,
                         "created_at": p.created_at, "paid_at": p.paid_at}
                        for p in o.shop_payments.all()]
    data["transfers"] = transfers_of(o, money=money)
    data["shipments"] = [{"carrier": s.carrier.name if s.carrier_id else "", "tracking_number": s.tracking_number,
                          "status": s.status, "status_label": s.get_status_display(), "created_at": s.created_at,
                          "delivered_at": s.delivered_at}
                         for s in o.shipments.all() if s.status != "cancelled"]
    data["status_source"] = o.status_source
    from . import bridge, doc_versions
    bridge.card_extras(o, data, money=money)          # 🔁 «Додаткові поля» магазину (shop/bridge.py)
    if doc_versions.enabled(bridge.shop_of(o)):        # 🔁 «Версії документів»: усі версії з ID і SHA-256
        try:
            data.update(doc_versions.documents_payload(o, info))
        except doc_versions.Unreadable:
            raise DataError(503, "documents_unreadable", "Теку документів замовлення не прочитано — спробуйте пізніше.")
    return data


TRANSFER_TONE = {"paid_auto": "ok", "accepted": "ok", "paid_before": "ok", "review": "warn", "unknown": "warn"}


def transfers_of(o, *, money=True) -> list:
    """💶 Перекази за цим замовленням, які розпізнав сайт (shop/transfers.py), — для порталу: дата, сума, стан
    («✕ Не оплата цього замовлення» — ні)."""
    from .models import ShopTransfer
    labels = dict(ShopTransfer.STATES)
    return [{"date": t.booked_on, "amount": t.amount if money else None, "currency": t.currency,
             "state": t.state, "state_label": labels.get(t.state, t.state).lstrip("✓⚠️❔✕ ").strip(),
             "tone": TRANSFER_TONE.get(t.state, "")}
            for t in sorted(o.shop_transfers.all(), key=lambda t: (t.booked_on, t.pk))
            if t.state != ShopTransfer.DISMISSED]


def _detail_no_info(o, info) -> dict:
    """Замовлення джерела магазину без ShopOrder (з адмінки / імпорт): позиції й адреси з самого замовлення."""
    from .accounts import order_detail as detail
    try:
        return detail(info)
    except Exception:  # noqa: BLE001 — тимчасовий ShopOrder без pk: документи / номери не потрібні
        return {"lines": [{"sku": ln.product.sku, "name": ln.product.name, "qty": ln.qty,
                           "unit_price": ln.unit_price, "total": _money(ln.total_price)} for ln in o.lines.all()]}


# ── Товари магазину ──────────────────────────────────────────────────────────

LISTING_SORTS = ("sku", "name", "price", "-price", "available", "-available", "new")
LISTING_STOCK = ("in", "out", "incoming")         # є вільне / немає / немає, але очікується (закупівлі)
LIFECYCLES = ("active", "nrnd", "discontinued")


def listings(shop, *, q="", visible=None, stock=None, category="", price="", lifecycle=""):
    """Позиції магазину (асортимент): усі, і сховані, з товаром і категорією. Фільтри — ті, що рахує база
    (склад — `listing_page`)."""
    from django.db.models.functions import Coalesce
    from .models import ShopListing
    qs = ShopListing.objects.filter(shop=shop).select_related("product")
    q = str(q or "").strip()[:100]
    for word in q.split():
        qs = qs.filter(Q(product__sku__icontains=word) | Q(product__name__icontains=word)
                       | Q(product__name_export__icontains=word) | Q(product__manufacturer__icontains=word)
                       | Q(product__category__icontains=word))
    v = flag(visible)
    if v is not None:
        qs = qs.filter(is_visible=v)
    category = str(category or "").strip()[:64]
    if category:
        qs = qs.filter(product__category=category)
    no_price = Q(price__isnull=True, product__sale_price__isnull=True)
    if price == "yes":
        qs = qs.exclude(no_price)
    elif price == "no":
        qs = qs.filter(no_price)
    if lifecycle in LIFECYCLES:
        qs = qs.filter(Q(lifecycle_status=lifecycle) | Q(lifecycle_status="", product__lifecycle_status=lifecycle))
    return qs.annotate(_price=Coalesce("price", "product__sale_price")).order_by("product__sku")


def _stock_of(st):
    return (getattr(st, "_available", None) or 0), (getattr(st, "_incoming", None) or 0)


def listing_page(shop, params, limit=100, offset=0) -> dict:
    """Сторінка асортименту для порталу: фільтри (q, visible, category, price, lifecycle, stock), сортування (sort),
    лічильники для фільтрів (`listing_facets`). Склад (stock, sort=available) — у Python за `stock.stock_map`,
    тим самим запитом, що й колонка «Доступно»."""
    from django.db.models import F
    from django.db.models.functions import Coalesce, Lower, NullIf
    from django.db.models import Value
    from inventory.services.stock import stock_map
    get = params.get
    qs = listings(shop, q=get("q", ""), visible=get("visible"), category=get("category", ""),
                  price=get("price", ""), lifecycle=get("lifecycle", ""))
    stock = str(get("stock") or "")
    sort = str(get("sort") or "sku")
    sort = sort if sort in LISTING_SORTS else "sku"
    if stock in LISTING_STOCK or sort in ("available", "-available"):
        items = list(qs)
        st = stock_map([i.product_id for i in items])
        if stock in LISTING_STOCK:
            def keep(i):
                free, incoming = _stock_of(st.get(i.product_id))
                return free > 0 if stock == "in" else (free <= 0 if stock == "out" else free <= 0 < incoming)
            items = [i for i in items if keep(i)]
        if sort in ("available", "-available"):
            items.sort(key=lambda i: (_stock_of(st.get(i.product_id))[0], i.product.sku), reverse=sort == "-available")
        elif sort != "sku":
            items = _sorted(items, sort)
        total, page = len(items), items[offset:offset + limit]
    else:
        if sort == "name":
            qs = qs.order_by(Lower(Coalesce(NullIf("product__name", Value("")), "product__name_export",
                                            "product__sku")), "product__sku")
        elif sort in ("price", "-price"):
            qs = qs.order_by(F("_price").desc(nulls_last=True) if sort == "-price" else F("_price").asc(nulls_last=True),
                             "product__sku")
        elif sort == "new":
            qs = qs.order_by("-created_at", "product__sku")
        total, page = qs.count(), list(qs[offset:offset + limit])
    return {"count": total, "limit": limit, "offset": offset, "results": listing_rows(page, shop),
            "facets": listing_facets(shop)}


def _sorted(items, sort):
    if sort == "name":
        return sorted(items, key=lambda i: ((i.product.name or i.product.name_export or i.product.sku).lower(),
                                            i.product.sku))
    if sort in ("price", "-price"):
        priced = [i for i in items if i._price is not None]
        rest = [i for i in items if i._price is None]
        return sorted(priced, key=lambda i: (i._price, i.product.sku), reverse=sort == "-price") + rest
    if sort == "new":
        return sorted(items, key=lambda i: i.created_at, reverse=True)
    return items


def listing_facets(shop) -> dict:
    """Скільки позицій під кожним фільтром (усього в магазині): категорії з назвами, на сайті, склад, ціна."""
    from inventory.models import ProductCategory
    from inventory.services.stock import stock_map
    from .models import ShopListing
    base = ShopListing.objects.filter(shop=shop)
    names = {c.slug: c for c in ProductCategory.objects.all()}
    cats = []
    for row in base.values("product__category").annotate(n=Count("id")).order_by("-n", "product__category"):
        slug = row["product__category"] or ""
        c = names.get(slug)
        cats.append({"slug": slug, "name": c.name if c else slug, "icon": getattr(c, "icon", "") if c else "",
                     "count": row["n"]})
    counts = base.aggregate(total=Count("id"), visible=Count("id", filter=Q(is_visible=True)),
                            hidden=Count("id", filter=Q(is_visible=False)),
                            no_price=Count("id", filter=Q(price__isnull=True, product__sale_price__isnull=True)))
    st = stock_map(base.values_list("product_id", flat=True))
    free = [_stock_of(st.get(pid)) for pid in base.values_list("product_id", flat=True)]
    counts.update(in_stock=sum(1 for a, _i in free if a > 0), out_of_stock=sum(1 for a, _i in free if a <= 0),
                  incoming=sum(1 for a, i in free if a <= 0 < i))
    return {"categories": cats, **counts, "sorts": list(LISTING_SORTS)}


def listing_rows(items, shop) -> list:
    """Рядки позицій зі складом (доступно — як у магазині й огляді складу, stock.stock_map)."""
    from inventory.models import ProductCategory
    from inventory.services.stock import stock_map
    items = list(items)
    stock = stock_map([i.product_id for i in items])
    cats = {c.slug: c.name for c in ProductCategory.objects.filter(slug__in={i.product.category for i in items})}
    out = []
    for i in items:
        p = i.product
        st = stock.get(p.pk)
        out.append({"sku": p.sku, "name": p.name, "name_export": p.name_export, "manufacturer": p.manufacturer,
                    "category": p.category or "", "category_name": cats.get(p.category, p.category or ""),
                    "visible": i.is_visible, "price": i.effective_price, "currency": shop.currency,
                    "price_source": i.price_source, "discount_percent": i.discount_percent,
                    "lifecycle": i.effective_lifecycle, "min_qty": i.min_qty,
                    "available": getattr(st, "_available", None), "incoming": getattr(st, "_incoming", None),
                    "updated_at": i.updated_at})
    return out


# ── 📊 Огляд магазину ────────────────────────────────────────────────────────

def stats(shop=None, days=30, *, people=True, money=True, only=None) -> dict:
    """Огляд за останні `days` днів (STAT_DAYS). people=False — без імен і email покупців; money=False — без сум."""
    from sales.models import SalesOrder, SalesOrderLine
    from sales.revenue import line_revenue, revenue, sale_lines, sale_orders, to_ship
    from .models import ShopCustomer, ShopPayment
    from . import search_stats
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 30
    days = days if days in STAT_DAYS else 30
    shop = shop or only
    today = timezone.localdate()
    since = today - timedelta(days=days - 1)
    accounts = ShopCustomer.objects.filter(shop=shop) if shop is not None else ShopCustomer.objects.all()
    all_orders = orders(shop, only=only)
    period = all_orders.filter(order_date__gte=since)
    ids = list(period.values_list("pk", flat=True))
    plain = SalesOrder.objects.filter(pk__in=ids)
    out = {
        "shop": shop.slug if shop is not None else None,
        "name": shop.name if shop is not None else "Усі магазини",
        "test": bool(shop is not None and shop.is_test),
        "period": {"days": days, "from": since, "to": today},
        "customers": {
            "total": accounts.count(),
            "verified": accounts.filter(email_verified_at__isnull=False).count(),
            "active": accounts.filter(is_active=True).count(),
            "new": accounts.filter(created_at__gte=_start(since)).count(),
            "logged_in": accounts.filter(last_login_at__gte=_start(since)).count(),
            "with_orders": accounts.filter(orders__isnull=False).distinct().count(),
            "open_carts": accounts.exclude(cart={}).count(),
        },
        "orders": {
            "total": len(ids),
            "orders": plain.filter(document_type="SALE").count(),
            "quotes": plain.filter(document_type="QUOTE").count(),
            "with_account": plain.filter(shop_info__customer__isnull=False).count(),
            "by_status": dict(plain.values_list("status").annotate(n=Count("id")).values_list("status", "n")),
            "by_payment_status": {k or "none": v for k, v in plain.values_list("payment_status")
                                  .annotate(n=Count("id")).values_list("payment_status", "n")},
            "by_payment_method": {k or "none": v for k, v in plain.values_list("payment_method")
                                  .annotate(n=Count("id")).values_list("payment_method", "n")},
            "to_ship_now": to_ship(SalesOrder.objects.filter(pk__in=all_orders.values("pk"))).count(),
        },
        "countries": [{"country": c or "", "orders": n} for c, n in
                      plain.values_list("addr_country").annotate(n=Count("id")).order_by("-n")
                      .values_list("addr_country", "n")[:TOP]],
    }
    sold = sale_orders(plain)
    if money:
        total = revenue(sold)
        count = sold.count()
        out["revenue"] = _money_dict(total)
        out["revenue"]["orders"] = count
        out["revenue"]["average"] = _money(total.total / count) if count else None
        paid = ShopPayment.objects.filter(order__in=plain, status=ShopPayment.PAID)
        out["online_payments"] = {
            "by_status": dict(ShopPayment.objects.filter(order__in=plain).values_list("status")
                              .annotate(n=Count("id")).values_list("status", "n")),
            "paid": {cur: _money(sum((p.amount for p in paid if p.currency == cur), Decimal(0)))
                     for cur in sorted({p.currency for p in paid})},
        }
    lines = sale_lines(SalesOrderLine.objects.filter(order__in=sold))
    top = list(lines.values("product__sku", "product__name")
               .annotate(qty=Sum("qty"), orders=Count("order", distinct=True)).order_by("-qty")[:TOP])
    money_by_sku = line_revenue(lines, by=["product__sku"]) if money else {}
    out["top_products"] = [{"sku": r["product__sku"], "name": r["product__name"], "qty": r["qty"],
                            "orders": r["orders"],
                            **({"revenue": _money_dict(money_by_sku[(r["product__sku"],)])}
                               if money and (r["product__sku"],) in money_by_sku else {})}
                           for r in top]
    if people:
        buyers = (accounts.filter(orders__order__in=plain).annotate(n=Count("orders", distinct=True))
                  .order_by("-n", "email")[:TOP])
        out["top_customers"] = [{"id": c.pk, "email": c.email, "company": c.company, "orders": c.n} for c in buyers]
    s = search_stats.stats(shop, days if days in search_stats.PERIODS else 30)
    out["searches"] = {"days": days if days in search_stats.PERIODS else 30,
                       "total": s["total"], "nothing_found": s["zero"], "from_accounts": s["logged"],
                       "guests": s["guests"], "different_queries": s["queries"],
                       "top": [{"query": r["query"], "n": r["n"], "nothing_found": r["z"]} for r in s["top"][:TOP]],
                       "not_found": [{"query": r["query"], "n": r["n"]} for r in s["top_zero"][:TOP]]}
    return out
