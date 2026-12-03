"""⬆️ Публікація товарів з порталу магазину (/marketplace/, крок 3) — як «Products» на порталі продавця DigiKey: команда
магазину пропонує новий товар, товар Minerva в магазин або зміну позиції (назва, параметри, фото й даташит, ціна й
ступені, лот, видимість), Minerva записує це в товар і асортимент магазину — після перевірки або одразу.

Хто: роль із `products.edit` (адміністратор, менеджер сайту) пропонує, `products.publish` (адміністратор сайту)
публікує / відхиляє в порталі; у Minerva — «⬆️ Товари з порталу» (shop/admin_portal_products.py). Запис — від імені
людини, що опублікувала, і лише з її правами в Minerva (`minerva_problem`): новий товар — inventory.add_product,
поля товару — inventory.change_product, позиція магазину — shop.add_shoplisting / shop.change_shoplisting.
`Shop.publish_mode`: review — кожна пропозиція чекає перевірки; direct — адміністратор сайту публікує одразу.

Пропозиція (`ShopProductRequest`) зберігає лише змінене (`data`) і яким воно було в Minerva тоді (`before`): хтось
змінив те саме поле в Minerva після подання — «✓ Опублікувати» зупиняється (409 `stale`, що змінилось), переписати
можна лише свідомо (`force`). Кожен запис — AuditLog (товар: створення / «було → стало»; позиція магазину),
повідомлення — `agent.notify.deliver` (лист + Telegram): на перевірку — `Shop.publish_notify` (порожньо —
адміністраторам сайту), рішення — автору. API — api/shop_portal.py (`shop/portal/publish/…`).
(Не плутати з shop/publish.py — «🏪 Опублікувати в інтернет-магазині» товарів складу з Minerva.)
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from .portal import PortalError

logger = logging.getLogger(__name__)

EDIT, PUBLISH = "products.edit", "products.publish"
NOTE_MAX = REASON_MAX = 1000
TEXT_MAX = 255
TIERS_MAX = 9
PARAMS_MAX = 40
QTY_MAX = 10_000_000
PRICE_MAX = Decimal("1000000000")
SKU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/+#]{1,63}$")

# поле → (назва, товар / позиція магазину, вид)
FIELDS = {
    "name": ("Назва", "product", "text"),
    "name_export": ("Назва EN / DE", "product", "text"),
    "manufacturer": ("Виробник", "product", "text"),
    "category": ("Категорія", "product", "category"),
    "image_url": ("Фото (посилання)", "product", "url"),
    "datasheet_url": ("Даташит (посилання)", "product", "url"),
    "params": ("Технічні параметри", "product", "params"),
    "hs_code": ("HS-код", "product", "hs"),
    "country_of_origin": ("Країна виробника", "product", "country"),
    "net_weight_g": ("Вага нетто, г/шт", "product", "grams"),
    "visible": ("Показувати на сайті", "listing", "bool"),
    "price": ("Ціна нетто за 1 шт.", "listing", "price"),
    "tiers": ("Ступені цін", "listing", "tiers"),
    "min_qty": ("Мін. замовлення, шт.", "listing", "qty"),
    "qty_step": ("Крок, шт.", "listing", "qty"),
}
PRODUCT_FIELDS = [k for k, v in FIELDS.items() if v[1] == "product"]
LISTING_FIELDS = [k for k, v in FIELDS.items() if v[1] == "listing"]
DEFAULTS = {"name": "", "name_export": "", "manufacturer": "", "category": "", "image_url": "", "datasheet_url": "",
            "params": {}, "hs_code": "", "country_of_origin": "", "net_weight_g": "", "visible": True, "price": "",
            "tiers": [], "min_qty": None, "qty_step": None}
STALE = "Після подання це змінили в Minerva — перевірте й опублікуйте свідомо («Опублікувати все одно») або відхиліть."
NO_EDIT = "Пропонувати товари може адміністратор чи менеджер сайту з правом бачити асортимент магазину в Minerva."
NO_PUBLISH = "Опублікувати може адміністратор сайту."
CLOSED = "Пропозиція не чекає перевірки."


class PublishError(PortalError):
    def __init__(self, status: int, code: str, message: str, fields: dict | None = None):
        super().__init__(status, code, message)
        self.fields = fields or {}


# ── Хто може ───────────────────────────────────────────────────────────────────────────────────────────────────

def can_see(staff) -> bool:
    return bool(staff is not None and staff.user.has_perm("shop.view_shoplisting"))


def can_edit(staff) -> bool:
    return bool(staff is not None and staff.is_active and EDIT in staff.permissions and can_see(staff))


def can_publish(staff) -> bool:
    return bool(staff is not None and staff.is_active and PUBLISH in staff.permissions and can_see(staff))


def minerva_problem(user, req, product=None, listing=None) -> str:
    """Чого бракує людині в Minerva, щоб записати цю пропозицію ('' — усе є)."""
    data = req.data or {}
    need = []
    if product is None:
        need.append(("inventory.add_product", "додавати товари"))
    elif any(f in data for f in PRODUCT_FIELDS):
        need.append(("inventory.change_product", "змінювати товари"))
    if listing is None:
        need.append(("shop.add_shoplisting", "додавати товари в магазин"))
    elif any(f in data for f in LISTING_FIELDS):
        need.append(("shop.change_shoplisting", "змінювати асортимент магазину"))
    missing = [text for perm, text in need if not user.has_perm(perm)]
    return ("У Minerva немає права " + ", ".join(missing) + ".") if missing else ""


def _name(user) -> str:
    return (user.get_full_name() or user.get_username()) if user is not None else ""


# ── Значення ───────────────────────────────────────────────────────────────────────────────────────────────────

def _dec(value) -> str:
    if value in (None, ""):
        return ""
    d = Decimal(str(value))
    return format(d.normalize(), "f") if d else "0"


def _human(attrs) -> dict:
    """Технічні параметри людськими назвами (без службових кодів DigiKey і числових кодів) → {назва: текст}."""
    from api.serializers import split_attributes
    out = {}
    for key, value in split_attributes(attrs)[0].items():
        if str(key).isdigit():
            continue
        out[str(key)] = ", ".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value)
    return dict(sorted(out.items()))


def _num(value, what: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{what} — ціле число")
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{what} — ціле число") from None
    if not lo <= n <= hi:
        raise ValueError(f"{what} — від {lo} до {hi}")
    return n


def _price(value) -> str:
    raw = str(value if value is not None else "").strip().replace(",", ".")
    if raw == "":
        return ""
    try:
        d = Decimal(raw)
    except InvalidOperation:
        raise ValueError("ціна — число, напр. 12.50") from None
    if not d.is_finite() or d < 0 or d >= PRICE_MAX:
        raise ValueError("ціна — від 0")
    return _dec(d.quantize(Decimal("0.0001")))


def _pairs(value, what):
    pairs = list(value.items()) if isinstance(value, dict) else value
    if not isinstance(pairs, list):
        raise ValueError(what)
    out = []
    for item in pairs:
        if isinstance(item, dict):
            out.append((item.get("name", item.get("qty")), item.get("value", item.get("price"))))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            out.append(tuple(item))
        else:
            raise ValueError(what)
    return out


def _blank(v) -> bool:
    return str(v if v is not None else "").strip() == ""


def _same(field: str, value, current) -> bool:
    """Значення з форми — те саме, що зараз у Minerva: лишається як є, навіть якщо старе значення не пройшло б
    теперішньої перевірки (HS-код з пробілами, параметр малою літерою…), — інакше форма не зберегла б жодної зміни."""
    kind = FIELDS[field][2]
    if kind == "bool":
        return value is current
    if kind == "qty":
        return (current is None and _blank(value)) or (current is not None and str(value).strip() == str(current))
    if kind in ("params", "tiers"):
        try:
            pairs = [(" ".join(str(a if a is not None else "").split()), " ".join(str(b if b is not None else "").split()))
                     for a, b in _pairs(value, "") if not (_blank(a) and _blank(b))]
        except ValueError:
            return False
        if kind == "params":
            return dict(pairs) == (current or {}) and len(dict(pairs)) == len(pairs)
        return pairs == [(str(q), str(p)) for q, p in (current or [])]
    return " ".join(str(value if value is not None else "").split()) == " ".join(str(current or "").split())


def _clean(field: str, value, current=None):
    from agent.products import ValueError_, clean, clean_attribute
    kind = FIELDS[field][2]
    if kind == "text":
        s = " ".join(str(value or "").split())
        if len(s) > TEXT_MAX:
            raise ValueError(f"до {TEXT_MAX} знаків")
        return s
    if kind == "category":
        from inventory.models import ProductCategory
        s = str(value or "").strip()
        if s and not ProductCategory.objects.filter(slug=s).exists():
            raise ValueError("такої категорії немає в Minerva")
        return s
    if kind in ("url", "hs", "country", "grams"):
        s = str(value if value is not None else "").strip()
        if not s:
            return ""
        try:
            return clean(field, s)
        except ValueError_ as e:
            raise ValueError(str(e)) from None
    if kind == "params":
        out = {}
        for name, val in _pairs(value, "параметри — список «назва: значення»"):
            if _blank(name) and _blank(val):
                continue
            if (current or {}).get(name) == val:            # уже є в Minerva — як є
                out[name] = val
                continue
            try:
                name, val = clean_attribute(name, val)
            except ValueError_ as e:
                raise ValueError(str(e)) from None
            if name.isdigit():
                raise ValueError("назва параметра — словами, як у даташиті")
            out[name] = val
        if len(out) > PARAMS_MAX:
            raise ValueError(f"до {PARAMS_MAX} параметрів")
        return dict(sorted(out.items()))
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("так або ні")
        return value
    if kind == "price":
        return _price(value)
    if kind == "tiers":
        out = {}
        for qty, price in _pairs(value, "ступені — список «від N шт. — ціна»"):
            if _blank(qty) and _blank(price):
                continue
            q = _num(qty, "кількість ступеня", 2, QTY_MAX)
            p = _price(price)
            if p == "":
                raise ValueError(f"ціна для {q} шт.?")
            if q in out:
                raise ValueError(f"кількість {q} — двічі")
            out[q] = p
        if len(out) > TIERS_MAX:
            raise ValueError(f"до {TIERS_MAX} ступенів")
        return [[q, out[q]] for q in sorted(out)]
    if kind == "qty":
        if _blank(value):
            return None
        return _num(value, "кількість", 1, QTY_MAX)
    raise ValueError("невідоме поле")


def clean_values(raw, cur: dict | None = None) -> dict:
    """Значення з порталу → {поле: нормалізоване}; лише відомі поля; не змінене проти `cur` (що зараз у Minerva) —
    як є. Помилки — PublishError 400 з `fields`."""
    if not isinstance(raw, dict):
        raise PublishError(400, "invalid", "Дані товару?")
    out, errors = {}, {}
    for key, value in raw.items():
        if key not in FIELDS:
            continue
        if cur is not None and _same(key, value, cur.get(key)):
            out[key] = cur.get(key)
            continue
        try:
            out[key] = _clean(key, value, (cur or {}).get(key))
        except ValueError as e:
            errors[key] = str(e)
    if errors:
        raise PublishError(400, "invalid", "Перевірте: " + ", ".join(FIELDS[k][0] for k in errors) + ".", errors)
    if out.get("category") == "":
        out.pop("category")                     # категорію товару не стирають — лише вибирають іншу
    return out


def clean_sku(value) -> str:
    sku = str(value or "").strip()
    if not SKU_RE.match(sku):
        raise PublishError(400, "sku", "Артикул — 2…64 знаки: латиниця, цифри, . _ - / + #, без пробілів.",
                           {"sku": "латиниця, цифри, . _ - / + #"})
    return sku


def current_values(product, listing) -> dict:
    """Що зараз у Minerva для полів порталу (немає товару / позиції — значення за замовчуванням)."""
    v = dict(DEFAULTS, params={}, tiers=[])
    if product is not None:
        v.update(name=product.name or "", name_export=product.name_export or "",
                 manufacturer=product.manufacturer or "", category=product.category or "",
                 image_url=product.image_url or "", datasheet_url=product.datasheet_url or "",
                 params=_human(product.tech_attributes), hs_code=product.hs_code or "",
                 country_of_origin=product.country_of_origin or "", net_weight_g=_dec(product.net_weight_g))
    if listing is not None:
        v.update(visible=listing.is_visible, price=_dec(listing.price),
                 tiers=[[t.min_qty, _dec(t.unit_price)] for t in sorted(listing.tiers.all(), key=lambda t: t.min_qty)],
                 min_qty=listing.min_qty, qty_step=listing.qty_step)
    return v


def target(shop, sku: str):
    """(вид, товар, позиція магазину) для артикула: позиція є — зміна, товар є — у магазин, немає — новий."""
    from inventory.models import Product
    from .models import ShopListing, ShopProductRequest as R
    product = Product.objects.filter(sku__iexact=sku).order_by("pk").first()
    listing = (ShopListing.objects.filter(shop=shop, product=product).prefetch_related("tiers").first()
               if product is not None else None)
    kind = R.CHANGE if listing is not None else R.ADD if product is not None else R.NEW
    return kind, product, listing


def _diff(values: dict, cur: dict) -> tuple[dict, dict]:
    data, before = {}, {}
    for k, v in values.items():
        if v != cur.get(k):
            data[k], before[k] = v, cur.get(k)
    return data, before


# ── Подання ────────────────────────────────────────────────────────────────────────────────────────────────────

def _open_request(shop, sku, exclude=None):
    from .models import ShopProductRequest as R
    qs = R.objects.filter(shop=shop, sku__iexact=sku, status__in=R.OPEN)
    if exclude is not None:
        qs = qs.exclude(pk=exclude)
    return qs.order_by("pk").first()


def get(shop, pk):
    from .models import ShopProductRequest as R
    try:
        pk = int(pk)
    except (TypeError, ValueError):
        pk = 0
    req = R.objects.filter(shop=shop, pk=pk).select_related("shop", "product").first()
    if req is None:
        raise PublishError(404, "not_found", "Пропозицію не знайдено.")
    return req


def save(staff, shop, body: dict) -> tuple:
    """Нова пропозиція або правка (чернетка / на перевірці): {id?, sku, values, note, action draft | submit}.
    → (пропозиція, повідомлення). Надіслано, режим direct і людина може публікувати — одразу `approve`."""
    from .models import ShopProductRequest as R
    if not can_edit(staff):
        raise PublishError(403, "forbidden", NO_EDIT)
    body = body if isinstance(body, dict) else {}
    action = body.get("action") or "submit"
    if action not in ("draft", "submit"):
        raise PublishError(400, "bad_action", "Зберегти чернетку чи надіслати?")
    note = str(body.get("note") or "").strip()[:NOTE_MAX]
    raw = body.get("values") or {}
    if not isinstance(raw, dict):
        raise PublishError(400, "invalid", "Дані товару?")
    user = staff.user
    req = None
    if body.get("id"):
        req = get(shop, body.get("id"))
        if req.status not in R.OPEN:
            raise PublishError(409, "closed", "Пропозицію вже закрито — створіть нову.")
        if req.created_by_id != user.pk and not can_publish(staff):
            raise PublishError(403, "forbidden", "Змінити може автор пропозиції або адміністратор сайту.")
        sku = req.sku
    else:
        sku = clean_sku(body.get("sku"))
        other = _open_request(shop, sku)
        if other is not None:
            raise PublishError(409, "exists", f"Для артикула {other.sku} уже є пропозиція №{other.pk} "
                                              f"({other.get_status_display()}) — змініть її.", {"id": other.pk})
    kind, product, listing = target(shop, sku)
    cur = current_values(product, listing)
    values = clean_values(raw, cur)
    data, before = _diff(values, cur)
    if kind == R.NEW:
        final = dict(cur, **values)
        if not (final.get("name") or final.get("name_export")):
            raise PublishError(400, "invalid", "Новому товару потрібна назва.", {"name": "назва або назва EN / DE"})
        before = {}
    elif not data:
        raise PublishError(400, "nothing", "Нічого не змінено — у Minerva вже так.")
    with transaction.atomic():
        if req is None:
            req = R(shop=shop, sku=sku if product is None else product.sku, created_by=user,
                    created_by_name=_name(user)[:150])
        else:
            req = R.objects.select_for_update().get(pk=req.pk)
            if req.status not in R.OPEN:
                raise PublishError(409, "closed", "Пропозицію вже закрито — створіть нову.")
        req.kind, req.product, req.data, req.before, req.note = kind, product, data, before, note
        if action == "submit":
            req.status, req.submitted_at = R.PENDING, timezone.now()
        else:
            req.status = R.DRAFT
        req.save()
    if action == "draft":
        return req, "Чернетку збережено."
    return _after_submit(staff, shop, req)


def _after_submit(staff, shop, req) -> tuple:
    if shop.publish_mode == shop.PUBLISH_DIRECT and can_publish(staff):
        _kind, product, listing = target(shop, req.sku)
        problem = minerva_problem(staff.user, req, product, listing)
        if not problem:
            approve(req, staff.user, where="portal")
            req.refresh_from_db()
            return req, "Опубліковано."
        _later(lambda: notify_review(req.pk))
        return req, "Надіслано на перевірку: " + problem
    _later(lambda: notify_review(req.pk))
    return req, "Надіслано на перевірку."


def submit(staff, shop, pk) -> tuple:
    from .models import ShopProductRequest as R
    req = get(shop, pk)
    if req.created_by_id != staff.user_id and not can_publish(staff):
        raise PublishError(403, "forbidden", "Надіслати може автор пропозиції.")
    with transaction.atomic():
        req = R.objects.select_for_update().get(pk=req.pk)
        if req.status != R.DRAFT:
            raise PublishError(409, "closed", "Це вже не чернетка.")
        req.status, req.submitted_at = R.PENDING, timezone.now()
        req.save(update_fields=["status", "submitted_at", "updated_at"])
    return _after_submit(staff, shop, req)


def withdraw(staff, shop, pk) -> str:
    from .models import ShopProductRequest as R
    req = get(shop, pk)
    if req.created_by_id != staff.user_id and not can_publish(staff):
        raise PublishError(403, "forbidden", "Відкликати може автор пропозиції або адміністратор сайту.")
    with transaction.atomic():
        req = R.objects.select_for_update().get(pk=req.pk)
        if req.status not in R.OPEN:
            raise PublishError(409, "closed", "Пропозицію вже закрито.")
        req.status = R.WITHDRAWN
        req.save(update_fields=["status", "updated_at"])
    return "Пропозицію відкликано."


# ── Рішення ────────────────────────────────────────────────────────────────────────────────────────────────────

def conflicts(req, product, listing) -> list[str]:
    """Поля, які змінили в Minerva після подання (поточне ≠ `before`)."""
    if req.kind == req.NEW:
        return []
    cur = current_values(product, listing)
    return [f for f in (req.data or {}) if f in FIELDS and cur.get(f) != (req.before or {}).get(f)]


def _set_product(product, data: dict) -> list[str]:
    """Поля товару з пропозиції → список змінених полів моделі."""
    from api.serializers import split_attributes
    changed = []
    for f in PRODUCT_FIELDS:
        if f not in data:
            continue
        value = data[f]
        if f == "params":
            attrs = dict(product.tech_attributes or {})
            human = split_attributes(attrs)[0]
            keep = {k: v for k, v in attrs.items() if k not in human or str(k).isdigit()}
            new = dict(keep, **value)
            if new != (product.tech_attributes or {}):
                product.tech_attributes = new
                changed.append("tech_attributes")
            continue
        if f == "category" and not value:
            continue
        if f == "net_weight_g":
            value = Decimal(value) if value != "" else None
        if getattr(product, f) != value:
            setattr(product, f, value)
            changed.append(f)
            if f == "net_weight_g":
                product.net_weight_source, product.net_weight_note = "manual", "⬆️ Портал магазину"
                changed += ["net_weight_source", "net_weight_note"]
    return changed


def _set_listing(listing, data: dict) -> list[str]:
    from .models import ShopListing, ShopPriceTier
    update = []
    if "visible" in data and listing.is_visible != data["visible"]:
        listing.is_visible = data["visible"]
        update.append("is_visible")
    if "price" in data:
        listing.price = Decimal(data["price"]) if data["price"] != "" else None
        update.append("price")
    for f in ("min_qty", "qty_step"):
        if f in data:
            setattr(listing, f, data[f])
            update.append(f)
    if ("price" in data or "tiers" in data) and listing.price_source != ShopListing.PRICE_MANUAL:
        listing.price_source = ShopListing.PRICE_MANUAL        # ціна з порталу — своя, не з базових цін
        update.append("price_source")
    if update:
        listing.save(update_fields=update + ["updated_at"])
    if "tiers" in data:
        wanted = {int(q): Decimal(p) for q, p in data["tiers"]}
        have = {t.min_qty: t for t in listing.tiers.all()}
        for q, t in have.items():
            if q not in wanted:
                t.delete()
            elif t.unit_price != wanted[q]:
                t.unit_price = wanted[q]
                t.save(update_fields=["unit_price"])
        for q, price in wanted.items():
            if q not in have:
                ShopPriceTier.objects.create(listing=listing, min_qty=q, unit_price=price)
    return update


def approve(req, user, *, where: str, force: bool = False) -> dict:
    """✓ Опублікувати: записати товар і позицію магазину від імені людини (її права в Minerva). → result."""
    from core.models import AuditLog
    from inventory.models import Product
    from .models import ShopListing, ShopProductRequest as R
    with transaction.atomic():
        req = R.objects.select_for_update().get(pk=req.pk)
        if req.status != R.PENDING:
            raise PublishError(409, "closed", CLOSED)
        shop = req.shop
        _kind, product, listing = target(shop, req.sku)
        if req.kind == R.NEW and product is not None:
            raise PublishError(409, "sku_taken", f"Товар {product.sku} уже з'явився в Minerva — відхиліть і "
                                                 "запропонуйте зміну.")
        if req.kind != R.NEW and product is None:
            raise PublishError(409, "gone", "Товару вже немає в Minerva.")
        problem = minerva_problem(user, req, product, listing)
        if problem:
            raise PublishError(403, "forbidden", problem)
        stale = conflicts(req, product, listing)
        if stale and not force:
            raise PublishError(409, "stale", STALE, {f: "змінено в Minerva" for f in stale})
        data = dict(req.data or {})
        who = {"via": "shop_portal", "request": req.pk, "shop": shop.slug}
        p_fields = [f for f in PRODUCT_FIELDS if f in data]
        if product is None:
            product = Product(sku=req.sku, category=data.get("category") or "other")
            _set_product(product, data)
            product.save()
            AuditLog.log(AuditLog.Action.CREATE, module="inventory", model_name="Product", object_id=product.pk,
                         object_repr=product.sku, user=user, extra=dict(who, fields=p_fields))
        elif p_fields:
            old = current_values(product, None)
            changed = _set_product(product, data)
            if changed:
                product.save(update_fields=changed + ["updated_at"])
            AuditLog.log(AuditLog.Action.UPDATE, module="inventory", model_name="Product", object_id=product.pk,
                         object_repr=product.sku, user=user,
                         extra=dict(who, changes={f: [old.get(f), data[f]] for f in p_fields}))
        created = listing is None
        old_l = current_values(None, listing)
        if created:
            listing = ShopListing.objects.create(shop=shop, product=product, is_visible=data.get("visible", True))
        l_fields = [f for f in LISTING_FIELDS if f in data]
        _set_listing(listing, data)
        if created or l_fields:
            AuditLog.log(AuditLog.Action.CREATE if created else AuditLog.Action.UPDATE, module="shop",
                         model_name="ShopListing", object_id=listing.pk, object_repr=f"{shop.slug}: {product.sku}",
                         user=user, extra=dict(who, changes={f: [old_l.get(f), data[f]] for f in l_fields}))
        result = {"product_created": req.kind == R.NEW, "listing_created": created, "fields": p_fields + l_fields,
                  "forced": stale if force else []}
        req.status, req.product, req.result = R.PUBLISHED, product, result
        req.decided_by, req.decided_by_name, req.decided_at, req.decided_in = (user, _name(user)[:150],
                                                                              timezone.now(), where)
        req.save()
    if req.created_by_id and req.created_by_id != user.pk:
        _later(lambda: notify_author(req.pk))
    return result


def reject(req, user, reason: str, *, where: str) -> str:
    from .models import ShopProductRequest as R
    reason = " ".join(str(reason or "").split())[:REASON_MAX]
    if len(reason) < 3:
        raise PublishError(400, "reason", "Напишіть, чому відхилено.", {"reason": "причина"})
    with transaction.atomic():
        req = R.objects.select_for_update().get(pk=req.pk)
        if req.status != R.PENDING:
            raise PublishError(409, "closed", CLOSED)
        req.status, req.decision_note = R.REJECTED, reason
        req.decided_by, req.decided_by_name, req.decided_at, req.decided_in = (user, _name(user)[:150],
                                                                              timezone.now(), where)
        req.save()
    if req.created_by_id and req.created_by_id != user.pk:
        _later(lambda: notify_author(req.pk))
    return "Відхилено — автор отримає повідомлення."


def act(staff, shop, pk, do: str, body: dict) -> str:
    """Дія порталу з пропозицією: submit / withdraw / approve (force) / reject (reason)."""
    body = body if isinstance(body, dict) else {}
    if do == "submit":
        return submit(staff, shop, pk)[1]
    if do == "withdraw":
        return withdraw(staff, shop, pk)
    if do not in ("approve", "reject"):
        raise PublishError(400, "bad_action", "Невідома дія.")
    if not can_publish(staff):
        raise PublishError(403, "forbidden", NO_PUBLISH)
    req = get(shop, pk)
    if do == "reject":
        return reject(req, staff.user, body.get("reason"), where="portal")
    approve(req, staff.user, where="portal", force=body.get("force") is True)
    return "Опубліковано — товар уже в Minerva й на сайті."


# ── Що показати ────────────────────────────────────────────────────────────────────────────────────────────────

def diff_rows(req) -> list[dict]:
    """«Поле: було → пропонують, зараз у Minerva» (параметри — кожен окремо); stale — змінили після подання."""
    from .models import ShopProductRequest as R
    data, before = req.data or {}, req.before or {}
    cur = None
    if req.status in R.OPEN:
        _kind, product, listing = target(req.shop, req.sku)
        cur = current_values(product, listing)
    rows = []
    for f in FIELDS:
        if f not in data:
            continue
        old = before.get(f, DEFAULTS[f]) if req.kind != R.NEW else DEFAULTS[f]
        now = cur.get(f) if cur is not None else None
        stale = cur is not None and req.kind != R.NEW and now != before.get(f)
        if f == "params":
            new, prev = data[f] or {}, old or {}
            for name in sorted(set(new) | set(prev)):
                if new.get(name, "") == prev.get(name, ""):
                    continue
                rows.append({"field": f, "param": name, "label": FIELDS[f][0], "kind": "text",
                             "before": prev.get(name, ""), "after": new.get(name, ""),
                             "now": (now or {}).get(name, "") if cur is not None else None,
                             "stale": bool(stale and (now or {}).get(name, "") != prev.get(name, ""))})
            continue
        rows.append({"field": f, "label": FIELDS[f][0], "kind": FIELDS[f][2], "before": old, "after": data[f],
                     "now": now, "stale": stale})
    return rows


def actions(staff, req) -> dict:
    from .models import ShopProductRequest as R
    out = {}

    def put(key, ok, why=""):
        out[key] = {"ok": bool(ok), "why": "" if ok else why}

    mine = staff is not None and req.created_by_id == staff.user_id
    pub = can_publish(staff)
    put("edit", req.status in R.OPEN and can_edit(staff) and (mine or pub),
        "Змінити може автор пропозиції." if req.status in R.OPEN else "Пропозицію закрито.")
    put("submit", req.status == R.DRAFT and (mine or pub), "Надіслати може автор чернетки.")
    put("withdraw", req.status in R.OPEN and (mine or pub), "Відкликати може автор або адміністратор сайту.")
    problem = ""
    if req.status == R.PENDING and pub:
        _kind, product, listing = target(req.shop, req.sku)
        problem = minerva_problem(staff.user, req, product, listing)
    put("approve", req.status == R.PENDING and pub and not problem,
        problem or (NO_PUBLISH if req.status == R.PENDING else CLOSED))
    put("reject", req.status == R.PENDING and pub, NO_PUBLISH if req.status == R.PENDING else CLOSED)
    return out


def row(req) -> dict:
    data = req.data or {}
    product = req.product if req.product_id else None
    return {"id": req.pk, "sku": req.sku, "kind": req.kind, "status": req.status,
            "author": req.created_by_name, "created_at": req.created_at, "submitted_at": req.submitted_at,
            "decided_at": req.decided_at, "decided_by": req.decided_by_name,
            "name": data.get("name") or data.get("name_export")
            or ((product.name or product.name_export) if product is not None else ""),
            "changes": [f for f in FIELDS if f in data]}


def detail(req, staff) -> dict:
    from .models import ShopProductRequest as R
    d = row(req)
    d.update(note=req.note, decision_note=req.decision_note, decided_in=req.decided_in, result=req.result or {},
             diff=diff_rows(req), actions=actions(staff, req))
    if req.product_id:
        d["product_url"] = f"/admin/inventory/product/{req.product_id}/change/"
    d["stale"] = sorted({r["field"] for r in d["diff"] if r.get("stale")})
    slugs = {r[k] for r in d["diff"] if r["kind"] == "category" for k in ("before", "after", "now") if r.get(k)}
    if slugs:
        from inventory.models import ProductCategory
        d["category_names"] = dict(ProductCategory.objects.filter(slug__in=slugs).values_list("slug", "name"))
    if req.status in R.OPEN:                    # для «✏️ Змінити»: що зараз у Minerva + запропоноване
        _kind, product, listing = target(req.shop, req.sku)
        d["values"] = dict(current_values(product, listing), **(req.data or {}))
    return d


def requests_for(shop, staff, params) -> tuple:
    """Пропозиції магазину для порталу: ?status (open / draft / pending / published / rejected / withdrawn / all),
    mine, q (артикул); чужих чернеток не видно. → (queryset, лічильники за станом)."""
    from django.db.models import Count, Q
    from .models import ShopProductRequest as R
    base = R.objects.filter(shop=shop).filter(~Q(status=R.DRAFT) | Q(created_by=staff.user))
    counts = dict(base.order_by().values_list("status").annotate(n=Count("id")))
    qs = base.select_related("product")
    status = str(params.get("status") or "open")
    if status == "open":
        qs = qs.filter(status__in=R.OPEN)
    elif status in dict(R.STATUSES):
        qs = qs.filter(status=status)
    if str(params.get("mine") or "") == "1":
        qs = qs.filter(created_by=staff.user)
    q = str(params.get("q") or "").strip()[:64]
    if q:
        qs = qs.filter(sku__icontains=q)
    return qs, {s: counts.get(s, 0) for s, _ in R.STATUSES}


def overview(shop, staff) -> dict:
    return {"mode": shop.publish_mode, "can_edit": can_edit(staff), "can_publish": can_publish(staff),
            "can_see": can_see(staff)}


def form(shop, staff, sku: str = "") -> dict:
    """Дані для форми порталу: артикул є — що зараз у Minerva (зміна / у магазин), немає — порожньо (новий)."""
    from inventory.models import ProductCategory
    from .models import ShopListing, ShopProductRequest as R
    out = {"kind": R.NEW, "sku": "", "values": dict(DEFAULTS, params={}, tiers=[]), "product": None,
           "listing": None, "open_request": None}
    if sku:
        kind, product, listing = target(shop, clean_sku(sku))
        out.update(kind=kind, sku=product.sku if product is not None else sku,
                   values=current_values(product, listing))
        if product is not None:
            out["product"] = {"sku": product.sku, "name": product.name, "sale_price": _dec(product.sale_price),
                              "active": product.is_active}
        if listing is not None:
            out["listing"] = {"price_from_base": listing.price_source == ShopListing.PRICE_BASE,
                              "qty_choices": list(listing.qty_choices or [])}
        other = _open_request(shop, out["sku"])
        if other is not None:
            out["open_request"] = {"id": other.pk, "status": other.status, "author": other.created_by_name}
    out["categories"] = [{"slug": c.slug, "name": c.name, "icon": c.icon}
                         for c in ProductCategory.objects.order_by("order", "name")]
    out["fields"] = {k: {"label": v[0], "kind": v[2], "where": v[1]} for k, v in FIELDS.items()}
    out.update(overview(shop, staff))
    out["limits"] = {"tiers": TIERS_MAX, "params": PARAMS_MAX, "note": NOTE_MAX}
    return out


# ── Налаштування в порталі ─────────────────────────────────────────────────────────────────────────────────────

def _people(shop) -> list:
    from django.contrib.auth import get_user_model
    from .intake import _people as intake_people
    ids = {u.pk for u in intake_people(shop)} | set(shop.publish_notify.values_list("pk", flat=True))
    return list(get_user_model().objects.filter(pk__in=ids).order_by("first_name", "last_name", "username"))


def settings_of(shop, staff) -> dict:
    from .intake import can_settings
    return {"mode": shop.publish_mode, "notify": sorted(shop.publish_notify.values_list("pk", flat=True)),
            "choices": {"mode": [{"value": v, "label": str(lbl)}
                                 for v, lbl in shop._meta.get_field("publish_mode").choices]},
            "people": [{"id": u.pk, "name": _name(u)} for u in _people(shop)], "can_edit": can_settings(staff)}


def save_settings(shop, staff, data: dict) -> list[str]:
    from .intake import can_settings
    from .models import Shop
    from .site_admin import record_event
    if not can_settings(staff):
        raise PublishError(403, "forbidden", "Змінювати налаштування може адміністратор чи менеджер сайту з правом "
                                             "змінювати магазин у Minerva.")
    data = data if isinstance(data, dict) else {}
    changed = []
    with transaction.atomic():
        s = Shop.objects.select_for_update().get(pk=shop.pk)
        if "mode" in data:
            if data["mode"] not in {v for v, _ in s._meta.get_field("publish_mode").choices}:
                raise PublishError(400, "bad_value", "Такого варіанта немає.")
            if s.publish_mode != data["mode"]:
                s.publish_mode = data["mode"]
                s.save(update_fields=["publish_mode"])
                changed.append("publish_mode")
        if "notify" in data:
            ids = data["notify"]
            if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
                raise PublishError(400, "bad_value", "Список людей?")
            if set(ids) - {u.pk for u in _people(s)}:
                raise PublishError(400, "bad_value", "Вибрати можна лише людей з доступом до сайту.")
            if set(ids) != set(s.publish_notify.values_list("pk", flat=True)):
                s.publish_notify.set(ids)
                changed.append("publish_notify")
    if changed:
        record_event(shop, "", staff.user.get_username(), "portal_publish", {"fields": changed})
    return changed


# ── Повідомлення ───────────────────────────────────────────────────────────────────────────────────────────────

def _later(fn):
    from .intake import _after
    _after(fn)


def portal_url(shop, pk) -> str:
    base = (shop.url or "").rstrip("/")
    return f"{base}/marketplace/#publish/{pk}" if base.startswith("https://") else ""


def minerva_url(pk) -> str:
    path = f"/admin/shop/shopproductrequest/{pk}/change/"
    try:
        from config.models import SystemSettings
        s = SystemSettings.objects.filter(pk=1).first()
        if s is not None and s.site_domain:
            return s.site_url.rstrip("/") + path
    except Exception:  # noqa: BLE001
        pass
    return path


def _reviewers(shop) -> list:
    from django.contrib.auth import get_user_model
    people = list(shop.publish_notify.filter(is_active=True))
    if people:
        return people
    ids = [s.user_id for s in shop.staff.filter(is_active=True, user__is_active=True) if PUBLISH in s.permissions]
    return list(get_user_model().objects.filter(pk__in=ids))


def notify_review(pk) -> list[str]:
    from agent.notify import deliver
    from .models import ShopProductRequest as R
    req = R.objects.filter(pk=pk).select_related("shop").first()
    if req is None or req.status != R.PENDING:
        return []
    shop = req.shop
    labels = [FIELDS[f][0] for f in FIELDS if f in (req.data or {})]
    lines = [f"{req.get_kind_display()}: {req.sku}",
             f"Запропонував: {req.created_by_name}" if req.created_by_name else "",
             ("Що: " + ", ".join(labels[:10])) if labels else "",
             f"Коментар: {req.note[:300]}" if req.note else "",
             f"Minerva: {minerva_url(req.pk)}"]
    url = portal_url(shop, req.pk) or minerva_url(req.pk)
    m = {"subject": f"⬆️ Товар на перевірку: {req.sku} — {shop.public_name or shop.name}"[:200],
         "head": f"⬆️ Товар на перевірку: {req.sku}", "lines": [x for x in lines if x], "summary": "", "link": url}
    out = []
    for user in _reviewers(shop):
        if user.pk == req.created_by_id:
            continue
        out.append(f"{user.get_username()}: " + deliver(user, m, "Відкрити в порталі" if "/marketplace/" in url
                                                        else "Відкрити в Minerva"))
    return out


def notify_author(pk) -> str:
    from agent.notify import deliver
    from .models import ShopProductRequest as R
    req = R.objects.filter(pk=pk).select_related("shop", "created_by").first()
    if req is None or req.created_by is None or not req.created_by.is_active:
        return ""
    ok = req.status == R.PUBLISHED
    head = f"✅ Опубліковано: {req.sku}" if ok else f"✕ Відхилено: {req.sku}"
    lines = [f"Вирішив: {req.decided_by_name}" if req.decided_by_name else "",
             f"Причина: {req.decision_note}" if req.decision_note and not ok else ""]
    m = {"subject": f"{head} — {req.shop.public_name or req.shop.name}"[:200], "head": head,
         "lines": [x for x in lines if x], "summary": "", "link": portal_url(req.shop, req.pk) or minerva_url(req.pk)}
    return deliver(req.created_by, m, "Відкрити")
