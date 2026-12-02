"""🟩 Плати JLCPCB на складі: товар для плати, якої ще немає в Minerva, і склад, куди плати приймаються.

  location()               — склад для плат: JLCConfig.default_location (код активного складу); порожньо —
                             перший активний склад типу «Плати (PCB)»; None — як звичайна закупівля (готовий товар —
                             склад за замовчуванням, компонент — де він уже лежить);
  location_for(product)    — той склад, якщо товар туди можна (тип складу: «Компоненти» — лише компоненти,
                             «Готова продукція» — лише готові), інакше None;
  groups(order, only_line) — позиції замовлення без товару, зведені за артикулом з назви файлу Gerber
                             («AN110206-01_2L_FR4…» і «…(Reorder)_P17» — один товар): підказки артикула, назви,
                             типу й категорії (як у товарів з тим самим початком артикула), наявний товар з цим
                             артикулом, ті самі плати без товару в інших замовленнях JLC;
  create(order, rows, …)   — створити товари (або взяти наявні з тим самим артикулом) і прив'язати позиції
                             (+ інших замовлень, якщо вибрано) → purchase.sync кожного замовлення; плати вже
                             доставлено, а позицію закупівлі закрито без товару («прибуло», на склад нічого) —
                             receive_now оприбутковує їх на location_for (ключ той самий, що в purchase.receive);
  rebind_group(order, line)— плата прив'язана до товару з тим самим артикулом (виріб LA220102-01A, а файл
                             «LA220102-01A_Rev002_…» — його плата): окремий товар «LA220102-01A-PCB», ті самі
                             позиції ще не прийнятих замовлень, «запам'ятати» → JLCProductMapping (артикул з назви
                             файлу → плата; прив'язка завжди перемагає авто-матч за артикулом);
  bind / unlink(line)      — змінити / зняти товар позиції («🔗 Прив'язати»): уже прийняту на склад — ні
                             (received), позиція закупівлі й товар замовлення — услід (_refresh_order_product).
Minerva сама товарів не створює — лише людина на сторінці «🟩 Товари для плат» (JLCOrderAdmin.boards_view).
"""
from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

PREFIX_LEN = 4            # «AN11» — товари з тим самим початком артикула підказують тип і категорію
_JLC_CODE = re.compile(r"^[A-Z]{1,2}\d{1,4}$")          # код JLCPCB у кінці назви файлу: Y449, P17
_REORDER = re.compile(r"\((?:re-?order|copy)\)", re.I)


class BoardsError(Exception):
    pass


# ── Склад для плат ───────────────────────────────────────────────────────────

def location():
    """Склад для плат JLCPCB або None (як звичайна закупівля)."""
    from inventory.models import Location
    from jlcpcb.models import JLCConfig
    code = (JLCConfig.get().default_location or "").strip()
    if code:
        return Location.objects.filter(code=code, is_active=True).first()
    return (Location.objects.filter(location_type=Location.LocationType.PCB, is_active=True)
            .order_by("code").first())


def location_for(product, loc=None):
    """Склад для плат, якщо цей товар туди можна; інакше None (тоді — як звичайна закупівля)."""
    from inventory.admin_locations import fit_kind
    loc = loc if loc is not None else location()
    if loc is None or product is None or fit_kind(product, loc):
        return None
    return loc


def standard_location(product):
    """Куди йде звичайна закупівля (як сигнал складу): компонент — де він лежить, решта — склад за замовчуванням."""
    from inventory.models import InventorySettings, Location
    from inventory.services.stock import home_location
    settings = InventorySettings.get()
    if product.kind == product.Kind.COMPONENT:
        return home_location(product.pk, settings)
    code = (settings.default_location or "MAIN").strip()
    loc, _ = Location.objects.get_or_create(
        code=code, defaults={"name": "Основний склад", "location_type": Location.LocationType.FINISHED})
    return loc


# ── Позиції без товару ───────────────────────────────────────────────────────

def _sku(file_name):
    from jlcpcb import contents
    return contents._guess_sku(file_name)


def spec_text(file_name, sku=""):
    """«AN110206-01_2L_FR4_1.6x55x22.5(Reorder)_P17» → «2L FR4 1.6x55x22.5» (без артикула й коду JLCPCB)."""
    text = _REORDER.sub("", file_name or "")
    tokens = [t for t in re.split(r"[_\s]+", text) if t]
    if tokens and sku and tokens[0].lower() == sku.lower():
        tokens = tokens[1:]
    while tokens and _JLC_CODE.match(tokens[-1]):
        tokens = tokens[:-1]
    return " ".join(tokens)


def _similar(sku):
    """(тип, категорія) найчастіші серед товарів з тим самим початком артикула; немає — (None, None)."""
    from inventory.models import Product
    head = re.match(r"[A-Za-z]+\d{0,2}", sku or "")
    if not head:
        return None, None
    prefix = head.group(0)[:PREFIX_LEN]
    rows = list(Product.objects.filter(sku__istartswith=prefix).values_list("kind", "category")[:300])
    if not rows and len(prefix) > 2:
        rows = list(Product.objects.filter(sku__istartswith=prefix[:2]).values_list("kind", "category")[:300])
    if not rows:
        return None, None
    kind = Counter(k for k, _c in rows).most_common(1)[0][0]
    cats = Counter(c for _k, c in rows if c and c != "other")
    return kind, (cats.most_common(1)[0][0] if cats else None)


def _key(line):
    return (_sku(line.file_name) or line.file_name).upper()


def groups(order, only_line=None) -> list:
    """Позиції замовлення без товару, зведені за артикулом з назви файлу (порядок — як у замовленні)."""
    from inventory.models import Product
    from jlcpcb.models import JLCOrderLine
    lines = [ln for ln in order.lines.order_by("pk") if not ln.product_id]
    out, by_key = [], {}
    for ln in lines:
        k = _key(ln)
        g = by_key.get(k)
        if g is None:
            sku = _sku(ln.file_name)
            g = by_key[k] = {"key": k, "sku": sku, "lines": [], "qty": 0, "spec": "", "files": []}
            out.append(g)
        g["lines"].append(ln)
        g["files"].append(ln.file_name)
        if ln.status_key != "cancelled":
            g["qty"] += int(ln.quantity or 0)
            if not g["spec"]:
                g["spec"] = spec_text(ln.file_name, g["sku"])
    if only_line:                         # позиція з товаром — окремий товар для плати (rebind_group)
        target = order.lines.filter(pk=only_line, product__isnull=False).select_related("product", "order").first()
        rg = rebind_group(order, target)
        if rg is not None:
            out.insert(0, rg)
    for i, g in enumerate(out):
        if g.get("rebind") is not None:
            g["index"] = i
            continue
        if not g["spec"]:
            g["spec"] = spec_text(g["lines"][0].file_name, g["sku"])
        sku = g["sku"]
        kind, cat = _similar(sku)
        g["index"] = i
        g["existing"] = Product.objects.filter(sku__iexact=sku).first() if sku else None
        g["kind"] = kind or Product.Kind.FINISHED
        g["category"] = cat or "other"
        g["name"] = f"PCB {sku} {g['spec']}".strip() if sku else f"PCB {g['spec']}".strip()
        g["name"] = g["name"][:255]
        g["checked"] = only_line is None or any(ln.pk == only_line for ln in g["lines"])
        g["others"] = (list(JLCOrderLine.objects.filter(product__isnull=True, file_name__istartswith=sku)
                            .exclude(order=order).select_related("order").order_by("-order__order_date", "pk"))
                       if sku else [])
        g["others"] = [ln for ln in g["others"] if _key(ln) == g["key"]]
        g["other_orders"] = list(dict.fromkeys(ln.order.jlc_order_number or ln.order.jlc_order_id
                                               for ln in g["others"]))
    return out


def unbound_count(order) -> int:
    return order.lines.filter(product__isnull=True).count()


# ── Плата з тим самим артикулом, що й виріб: окремий товар ───────────────────

PCB_SUFFIX = "-PCB"
_PCB_WORDS = ("pcb", "плат", "board", "leiterplatte")


def received(line) -> bool:
    """Позицію вже прийнято на склад — товар не змінюємо (рух складу вже на тому товарі)."""
    from inventory.models import PurchaseOrderLine
    if Decimal(line.received_qty or 0) > 0:
        return True
    po_id = line.order.purchase_order_id
    return bool(po_id) and PurchaseOrderLine.objects.filter(
        purchase_order_id=po_id, external_line_id=f"jlc:{line.pk}", product__isnull=False,
        qty_received__gt=0).exists()


def same_sku(line) -> bool:
    """Позиція прив'язана до товару з тим самим артикулом, що й початок назви файлу (плата «LA220102-01A_Rev002…»
    → виріб LA220102-01A) — у картці замовлення пропонується «🟩 Окремий товар»."""
    if not line.product_id:
        return False
    head = _sku(line.file_name)
    return bool(head) and (line.product.sku or "").strip().lower() == head.strip().lower()


def _pcb_category():
    """Категорія для плат: з «pcb» / «плат» / «board» у коді чи назві, інакше як у товарів «…-PCB»; None — немає."""
    from django.db.models import Q as _Q
    from inventory.models import Product, ProductCategory
    q = _Q()
    for w in _PCB_WORDS:
        q |= _Q(slug__icontains=w) | _Q(name__icontains=w)
    cat = ProductCategory.objects.filter(q).order_by("order", "name").values_list("slug", flat=True).first()
    if cat:
        return cat
    cats = Counter(Product.objects.filter(sku__iendswith=PCB_SUFFIX).exclude(category="other")
                   .values_list("category", flat=True)[:200])
    return cats.most_common(1)[0][0] if cats else None


def rebind_group(order, line) -> dict | None:
    """Група «окремий товар для плати» для позиції з товаром (None — позиція без товару або вже прийнята)."""
    from inventory.models import Product
    from jlcpcb.models import JLCOrderLine
    if line is None or not line.product_id or received(line):
        return None
    old = line.product
    head = _sku(line.file_name) or old.sku
    sku = f"{head}{PCB_SUFFIX}"[:255]
    if (old.sku or "").strip().lower() == sku.lower():
        return None  # уже окремий товар для плати
    key = _key(line)
    lines = [ln for ln in order.lines.filter(product=old).select_related("order").order_by("pk")
             if _key(ln) == key and not received(ln)]
    spec = next((spec_text(ln.file_name, head) for ln in lines if ln.status_key != "cancelled"), "") or \
        spec_text(line.file_name, head)
    others = [ln for ln in JLCOrderLine.objects.filter(product=old).exclude(order=order)
              .select_related("order").order_by("-order__order_date", "pk")
              if _key(ln) == key and not received(ln)]
    return {
        "key": f"rebind:{line.pk}", "rebind": old, "sku": sku, "head": head, "lines": lines,
        "files": [ln.file_name for ln in lines], "spec": spec,
        "qty": sum(int(ln.quantity or 0) for ln in lines if ln.status_key != "cancelled"),
        "existing": Product.objects.filter(sku__iexact=sku).first(),
        "kind": Product.Kind.COMPONENT, "category": _pcb_category() or "other",
        "name": f"PCB {head} {spec}".strip()[:255], "checked": True, "remember": True,
        "others": others, "other_orders": list(dict.fromkeys(ln.order.jlc_order_number or ln.order.jlc_order_id
                                                             for ln in others)),
    }


def _refresh_order_product(order, old_id=None):
    """Товар замовлення JLC (картка, списки, авто-прийом старих версій) — серед товарів його позицій: інакше перший
    з них; позицій з товаром не лишилось, а був old_id — порожньо («не прив'язано»)."""
    from inventory.models import Product
    from jlcpcb.models import JLCOrder
    order = JLCOrder.objects.get(pk=order.pk)
    ids = list(order.lines.filter(product__isnull=False).order_by("pk").values_list("product_id", flat=True))
    if ids:
        if order.product_id not in ids:
            sku = Product.objects.filter(pk=ids[0]).values_list("sku", flat=True).first() or ""
            JLCOrder.objects.filter(pk=order.pk).update(product_id=ids[0], auto_matched_sku=sku,
                                                        mapping_status=JLCOrder.MappingStatus.MATCHED)
    elif old_id and order.product_id == old_id and order.lines.exists():
        JLCOrder.objects.filter(pk=order.pk).update(product=None, auto_matched_sku="",
                                                    mapping_status=JLCOrder.MappingStatus.UNMATCHED)


def bind(line, product):
    """Позиція → інший товар («🔗 Прив'язати»): прийняту на склад — ні; закупівля й товар замовлення — услід."""
    from jlcpcb.models import JLCOrderLine
    from jlcpcb.services import purchase
    if line.product_id == product.pk:
        return
    if line.product_id and received(line):
        raise BoardsError(f"Позицію вже прийнято на склад як {line.product.sku} — товар не змінюється. "
                          f"Щоб перенести плати, виправте склад («🔀 Перемістити» або коригування).")
    old = line.product_id
    JLCOrderLine.objects.filter(pk=line.pk).update(product=product)
    _po_line_product(line, product)
    _refresh_order_product(line.order, old)
    purchase.sync(line.order)


def unlink(line):
    """Зняти товар з позиції: прийняту на склад — ні; позиція закупівлі — теж без товару."""
    from jlcpcb.models import JLCOrderLine
    from jlcpcb.services import purchase
    if not line.product_id:
        return
    if received(line):
        raise BoardsError(f"Позицію вже прийнято на склад як {line.product.sku} — відв'язати не можна.")
    old = line.product_id
    JLCOrderLine.objects.filter(pk=line.pk).update(product=None)
    _po_line_product(line, None)
    _refresh_order_product(line.order, old)
    purchase.sync(line.order)


def _po_line_product(line, product):
    """Позиція закупівлі цієї позиції JLC (ще нічого не отримано) — той самий товар (purchase.sync сам не знімає)."""
    from inventory.models import PurchaseOrderLine
    po_id = line.order.purchase_order_id
    if po_id:
        PurchaseOrderLine.objects.filter(purchase_order_id=po_id, external_line_id=f"jlc:{line.pk}",
                                         qty_received=0).update(product=product)


def remember(head, product, order=None):
    """Файли «<head>_…» з JLCPCB — цей товар (JLCProductMapping перемагає авто-матч за артикулом)."""
    from jlcpcb.models import JLCProductMapping
    note = f"🟩 Плата — окремий товар (замовлення {order.jlc_order_number or order.jlc_order_id})" if order else ""
    JLCProductMapping.objects.update_or_create(
        jlc_reference=head[:500], defaults={"product": product, "match_type": "manual", "notes": note[:255]})


# ── Створити й прив'язати ────────────────────────────────────────────────────

def _unit_price(lines, currency):
    """Ціна закупки за 1 шт у валюті Minerva (живі позиції: сума ÷ штуки); курсу немає — None."""
    from offers.pricing import fx, home_currency
    total, qty = Decimal("0"), 0
    for ln in lines:
        if ln.status_key == "cancelled" or ln.price is None or not ln.quantity:
            continue
        total += Decimal(ln.price)
        qty += int(ln.quantity)
    if not qty or not total:
        return None
    rate = fx(currency or "USD", home_currency())
    if rate is None:
        return None
    return (total / qty * rate).quantize(Decimal("0.0001"))


def create(order, rows, user=None, receive_now=False, can_add=True) -> dict:
    """rows: [{key, sku, name, kind, category, others: bool}] → {created: [sku], bound: [sku], lines: N,
    orders: [номер JLC], received: [(sku, к-сть, склад)], errors: [текст]}.
    can_add — чи може людина створювати товари (без права — лише прив'язка до наявних)."""
    from inventory.models import Product
    from jlcpcb.models import JLCOrder, JLCOrderLine
    from jlcpcb.services import purchase
    by_key = {g["key"]: g for g in groups(order)}
    res = {"created": [], "bound": [], "lines": 0, "orders": [], "received": [], "errors": [], "remembered": []}
    touched = {order.pk: order}
    new_lines = {}                        # pk позиції JLC → товар (щойно прив'язані)
    kinds = dict(Product.Kind.choices)
    for row in rows:
        key = row.get("key") or ""
        if key.startswith("rebind:") and key[7:].isdigit():
            g = rebind_group(order, order.lines.filter(pk=int(key[7:])).select_related("product").first())
        else:
            g = by_key.get(key)
        if g is None:
            res["errors"].append(f"«{row.get('key')}» — уже прив'язано або позиції немає")
            continue
        sku = (row.get("sku") or "").strip()
        if not sku:
            res["errors"].append(f"{g['files'][0][:50]} — не вказано артикул")
            continue
        with transaction.atomic():
            product = Product.objects.filter(sku__iexact=sku).first()
            if product is None:
                if not can_add:
                    res["errors"].append(f"{sku} — немає права створювати товари")
                    continue
                kind = row.get("kind") if row.get("kind") in kinds else Product.Kind.FINISHED
                product = Product.objects.create(
                    sku=sku[:255], name=(row.get("name") or "").strip()[:255] or sku[:255], kind=kind,
                    category=(row.get("category") or "other").strip()[:64] or "other",
                    purchase_price=_unit_price(g["lines"], order.currency),
                    notes=f"🟩 Створено з замовлення JLCPCB {order.jlc_order_number or order.jlc_order_id} "
                          f"(файл {g['files'][0][:120]}).")
                res["created"].append(product.sku)
            else:
                res["bound"].append(product.sku)
            old = g.get("rebind")
            if old is not None and product.pk == old.pk:
                res["errors"].append(f"{product.sku} — це той самий товар; для плати потрібен окремий артикул")
                continue
            lines = list(g["lines"]) + (list(g["others"]) if row.get("others") else [])
            ids = [ln.pk for ln in lines]
            free = JLCOrderLine.objects.filter(pk__in=ids)
            free = free.filter(product=old) if old is not None else free.filter(product__isnull=True)
            n = free.update(product=product)
            res["lines"] += n
            for ln in lines:
                new_lines[ln.pk] = product
                touched.setdefault(ln.order_id, ln.order)
                if old is not None:
                    _po_line_product(ln, product)
            if old is not None and row.get("remember"):
                remember(g["head"], product, order)
                res["remembered"].append(g["head"])
    for o in touched.values():
        # товар замовлення (картка, списки) — серед товарів позицій: перший прив'язаний
        _refresh_order_product(o)
        o = JLCOrder.objects.get(pk=o.pk)
        purchase.sync(o)
        res["orders"].append(o.jlc_order_number or o.jlc_order_id)
        if receive_now:
            res["received"] += receive_closed(o, new_lines, user)
    return res


def closed_without_stock(order) -> list:
    """Позиції закупівлі без товару, які вже закрито «прибуло» (замовлення доставлено) — [(позиція JLC, к-сть)]."""
    po = order.purchase_order
    if po is None:
        return []
    out = []
    lines = {f"jlc:{ln.pk}": ln for ln in order.lines.filter(product__isnull=True)}
    for pl in po.lines.filter(product__isnull=True, qty_received__gt=0):
        ln = lines.get(pl.external_line_id)
        if ln is not None:
            out.append((ln, pl.qty_received))
    return out


def receive_closed(order, new_lines, user=None) -> list:
    """Щойно прив'язані позиції доставленого замовлення, закупівлю яких закрили без товару, — на склад зараз
    (location_for, інакше standard_location). Ключ руху — той самий, що в purchase.receive (повтор нічого не додає).
    → [(артикул, к-сть, код складу)]."""
    from inventory.models import InventoryTransaction, PurchaseOrderLine
    from jlcpcb.models import JLCOrder, JLCOrderLine
    order = JLCOrder.objects.select_related("purchase_order").get(pk=order.pk)
    po = order.purchase_order
    if po is None or order.local_status != JLCOrder.LocalStatus.DELIVERED:
        return []
    out = []
    for pl in PurchaseOrderLine.objects.filter(purchase_order=po, product__isnull=False,
                                               qty_received__gt=0).select_related("product"):
        if not pl.external_line_id.startswith("jlc:") or not pl.external_line_id[4:].isdigit():
            continue
        line_pk = int(pl.external_line_id[4:])
        if line_pk not in new_lines:
            continue
        key = f"jlc-{order.jlc_order_id}-po-{pl.pk}"
        # уже є рух цього товару з цього замовлення (давній прийом «усього замовлення», цей ключ, сигнал PO) — ні
        if InventoryTransaction.objects.filter(product=pl.product).filter(
                Q(external_key=key) | Q(external_key__startswith=f"po:{po.code}:line:{pl.pk}:")
                | Q(ref_doc=f"JLC-{order.jlc_order_id}")).exists():
            continue
        loc = location_for(pl.product) or standard_location(pl.product)
        InventoryTransaction.objects.create(
            tx_type=InventoryTransaction.TxType.INCOMING, product=pl.product, location=loc, qty=pl.qty_received,
            ref_doc=f"JLC-{order.jlc_order_id}", external_key=key, performed_by=user)
        JLCOrderLine.objects.filter(pk=line_pk).update(received_qty=pl.qty_received)
        out.append((pl.product.sku, pl.qty_received, loc.code))
    return out
