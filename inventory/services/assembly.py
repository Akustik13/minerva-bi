"""🏭 Вироби, що збираються заздалегідь (BOM «Збирається заздалегідь»): LNA = плата + чіп + корпус.

«Ключові компоненти» — комплект при відправці (антена + кабель): продаж списує виріб і його компоненти
(stock.sync_order / _bom_plan). Тут інакше: готові вироби вже зібрані — у них компоненти вже стоять, тож продаж
списує лише готовий виріб, а компоненти списуються, коли виріб справді зібрали — «🔧 Зібрати N» (assemble): +N
виробу і −N × кожен компонент одним записом (ключ asm:<uuid>:…). Чого не вистачає замовленням і чого не покриють
закупівлі, можна зібрати з компонентів (capacity) — у черзі на товар це «🔧 зібрати», а не «дозамовити»
(stock.stock_queue).

Компоненти рахуються за «Доступно» (на складі − резерв): заброньоване іншими замовленнями не береться. Замовлення
виробу компонентів не бронюють — їх займає лише «🔧 Зібрати».

sold_moves / return_moves — компоненти, які списали продажі, поки виріб був «Ключові компоненти» (подвійне
списання: зібраний виріб уже з ними): людина вибирає й повертає на склад.
"""
import uuid
from collections import OrderedDict
from decimal import ROUND_FLOOR, Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from inventory.models import InventoryTransaction, Location, Product

TX = InventoryTransaction.TxType
ASSEMBLED = Product.BomType.ASSEMBLED
KEY_PREFIX = "asm:"
MAX_QTY = 10000
HISTORY = 10


class AssemblyError(Exception):
    pass


def is_assembled(product) -> bool:
    return getattr(product, "bom_type", "") == ASSEMBLED


def _num(q):
    q = Decimal(str(q or 0))
    return f"{q.normalize():f}" if q != q.to_integral() else str(int(q))


def _floor(q):
    return q.to_integral_value(rounding=ROUND_FLOOR)


def _free(comp_ids):
    from . import stock
    out = {}
    for p in stock.annotate_stock(Product.objects.filter(pk__in=list(comp_ids))):
        out[p.pk] = p
    return out


def capacity(product_ids) -> dict:
    """{pk виробу: скільки ще можна зібрати з доступних компонентів} — лише вироби «Збирається заздалегідь» з
    компонентами. Місце із замінами (🔁) — сума того, що дає кожен варіант (як «Можна зібрати»)."""
    from . import stock
    ids = [pk for pk in product_ids if pk]
    slots = stock.kit_slots(ids, bom_type=ASSEMBLED)
    if not slots:
        return {}
    comps = _free({a[0] for sl in slots.values() for s in sl for a in s["alts"]})
    whole = {p.pk: not p.is_fractional_unit() for p in Product.objects.filter(pk__in=list(slots))}
    out = {}
    for kit, sl in slots.items():
        cap = None
        for s in sl:
            total = Decimal("0")
            for comp, per, _sku in s["alts"]:
                p = comps.get(comp)
                free = max(p._available, Decimal("0")) if p is not None else Decimal("0")
                n = free / per if per > 0 else Decimal("0")
                total += _floor(n) if whole.get(kit, True) else n
            cap = total if cap is None else min(cap, total)
        out[kit] = max(cap or Decimal("0"), Decimal("0"))
    return out


def can_build(product) -> Decimal | None:
    return capacity([product.pk]).get(product.pk) if is_assembled(product) else None


def plan(product, qty) -> dict:
    """Що забере збірка qty виробів: {qty, ok, capacity, rows: [{product, per, need, on_hand, available, after,
    group}], short: [текст]} — компоненти за «Доступно», заміни — за черговістю (stock._fill)."""
    from . import stock
    qty = Decimal(str(qty or 0))
    slots = stock.kit_slots([product.pk], bom_type=ASSEMBLED).get(product.pk, [])
    comps = _free({a[0] for s in slots for a in s["alts"]})
    free = {pk: max(p._available, Decimal("0")) for pk, p in comps.items()}
    need, short, groups = OrderedDict(), [], {}
    for s in slots:
        for comp, _per, _sku in s["alts"]:
            need.setdefault(comp, Decimal("0"))
            if s["group"]:
                groups[comp] = s["group"]
        if qty <= 0:
            continue
        alloc, rest = stock._fill(qty, s["alts"], free)
        for comp, per, _sku, take in alloc:
            need[comp] += per * take
        if rest > 0:
            label = s["group"] or s["alts"][0][2]
            short.append(f"{label}: вистачає на {_num(qty - rest)} з {_num(qty)}")
    per_of = {a[0]: a[1] for s in slots for a in s["alts"]}
    rows = []
    for comp, n in need.items():
        p = comps.get(comp) or Product.objects.get(pk=comp)
        on_hand = getattr(p, "_on_hand", Decimal("0"))
        rows.append({"product": p, "per": per_of[comp], "need": n, "on_hand": on_hand,
                     "available": getattr(p, "_available", Decimal("0")), "after": on_hand - n,
                     "group": groups.get(comp, "")})
    return {"qty": qty, "ok": bool(slots) and qty > 0 and not short, "short": short, "rows": rows,
            "capacity": capacity([product.pk]).get(product.pk, Decimal("0")), "has_bom": bool(slots)}


def target_locations(product):
    """Куди можна прийняти зібрані вироби: активні склади, що приймають цей тип товару (як «🔀 Перемістити»)."""
    from . import stock
    out = []
    for loc in Location.objects.filter(is_active=True).order_by("code"):
        try:
            stock._check_location_kind(product, loc)
        except stock.StockError:
            continue
        out.append(loc)
    return out


def default_location(product):
    """Готовий виріб — туди, звідки його списують продажі (локація за замовчуванням); компонент — де лежить."""
    from . import stock
    if product.kind == Product.Kind.COMPONENT:
        return stock.home_location(product.pk)
    return stock.order_location()


def _takes(comp, need):
    """[(локація, скільки)] — компонент береться там, де лежить: спершу де його найбільше; решта — з
    stock.home_location (там і так найбільше)."""
    from . import stock
    out, left = [], need
    rows = (InventoryTransaction.objects
            .filter(product_id=comp, location__is_active=True).exclude(tx_type=TX.RESERVED)
            .order_by().values("location_id").annotate(t=Sum("qty")).filter(t__gt=0)
            .order_by("-t", "location_id"))
    locs = {loc.pk: loc for loc in Location.objects.filter(pk__in=[r["location_id"] for r in rows])}
    for r in rows:
        if left <= 0:
            break
        take = min(left, r["t"])
        out.append((locs[r["location_id"]], take))
        left -= take
    if left > 0:
        home = stock.home_location(comp)
        for i, (loc, n) in enumerate(out):
            if loc.pk == home.pk:
                out[i] = (loc, n + left)
                break
        else:
            out.append((home, left))
    return out


def assemble(product, qty, *, location=None, user=None, note="") -> dict:
    """🔧 Зібрати qty виробів: +qty виробу на location, −кожен компонент (з тих складів, де лежить). Усе разом
    або нічого; компонентів не вистачає — AssemblyError. Повертає {key, qty, location, rows}."""
    from core.models import AuditLog
    from . import stock
    if not is_assembled(product):
        raise AssemblyError(f"{product.sku}: тип BOM — не «Збирається заздалегідь».")
    try:
        qty = Decimal(str(qty))
    except Exception:  # noqa: BLE001
        raise AssemblyError("Кількість — число.")
    if qty <= 0 or qty > MAX_QTY:
        raise AssemblyError(f"Кількість — від 1 до {MAX_QTY}.")
    if not product.is_fractional_unit() and qty != qty.to_integral_value():
        raise AssemblyError(f"{product.sku} вимірюється в штуках — ціла кількість.")
    location = location or default_location(product)
    try:
        stock._check_location_kind(product, location)
    except stock.StockError as e:
        raise AssemblyError(str(e))
    key = uuid.uuid4().hex
    ref = f"🔧 Збірка {product.sku} × {_num(qty)}" + (f" · {note.strip()[:120]}" if (note or "").strip() else "")
    now = timezone.now()
    with transaction.atomic():
        # той самий виріб і ті самі компоненти — по черзі: друга збірка бачить, що забрала перша
        comp_ids = sorted({a[0] for s in stock.kit_slots([product.pk], bom_type=ASSEMBLED).get(product.pk, [])
                           for a in s["alts"]})
        list(Product.objects.select_for_update().filter(pk__in=[product.pk] + comp_ids).order_by("pk")
             .values_list("pk", flat=True))
        p = plan(product, qty)
        if not p["has_bom"]:
            raise AssemblyError(f"{product.sku}: у BOM немає компонентів.")
        if not p["ok"]:
            raise AssemblyError("Компонентів не вистачає — " + "; ".join(p["short"]))
        InventoryTransaction.objects.create(
            tx_type=TX.INCOMING, qty=qty, product=product, location=location, ref_doc=ref,
            external_key=f"{KEY_PREFIX}{key}:kit", tx_date=now, performed_by=user)
        for row in p["rows"]:
            if row["need"] <= 0:
                continue
            for i, (loc, n) in enumerate(_takes(row["product"].pk, row["need"])):
                InventoryTransaction.objects.create(
                    tx_type=TX.OUTGOING, qty=-n, product=row["product"], location=loc, ref_doc=ref,
                    external_key=f"{KEY_PREFIX}{key}:c:{row['product'].pk}:{i}", tx_date=now, performed_by=user)
        AuditLog.log(AuditLog.Action.CREATE, module="inventory", model_name="InventoryTransaction",
                     object_id=product.pk, object_repr=ref, user=user,
                     extra={"assembly": key, "qty": str(qty), "location": location.code,
                            "components": {r["product"].sku: str(r["need"]) for r in p["rows"] if r["need"] > 0}})
    return {"key": key, "qty": qty, "location": location, "rows": [r for r in p["rows"] if r["need"] > 0]}


def history(product, limit=HISTORY) -> list:
    """Останні збірки виробу: [{key, date, qty, location, user, ref, comps: [(артикул, скільки)]}]."""
    kits = list(InventoryTransaction.objects
                .filter(product=product, external_key__startswith=KEY_PREFIX, external_key__endswith=":kit")
                .select_related("location", "performed_by").order_by("-tx_date", "-pk")[:limit])
    if not kits:
        return []
    keys = {tx.external_key.split(":")[1]: tx for tx in kits}
    comps = {}
    q = Q()
    for k in keys:
        q |= Q(external_key__startswith=f"{KEY_PREFIX}{k}:c:")
    for tx in InventoryTransaction.objects.filter(q).select_related("product").order_by("pk"):
        k = tx.external_key.split(":")[1]
        d = comps.setdefault(k, OrderedDict())
        d[tx.product.sku] = d.get(tx.product.sku, Decimal("0")) - tx.qty
    return [{"key": k, "date": tx.tx_date, "qty": tx.qty, "location": tx.location, "user": tx.performed_by,
             "ref": tx.ref_doc, "comps": list(comps.get(k, {}).items())} for k, tx in keys.items()]


def undo(product, key, user=None) -> dict:
    """↩ Скасувати збірку: прибрати її рухи (виріб назад у компоненти). Зібрані вже продано / переміщено (на
    складі менше) — AssemblyError."""
    from core.models import AuditLog
    from . import stock
    key = (key or "").strip()
    if not key or ":" in key:
        raise AssemblyError("Збірку не знайдено.")
    with transaction.atomic():
        list(Product.objects.select_for_update().filter(pk=product.pk).values_list("pk", flat=True))
        txs = list(InventoryTransaction.objects.filter(external_key__startswith=f"{KEY_PREFIX}{key}:")
                   .select_related("product"))
        kit = next((tx for tx in txs if tx.external_key.endswith(":kit") and tx.product_id == product.pk), None)
        if kit is None:
            raise AssemblyError("Збірку не знайдено.")
        on_loc = stock.annotate_stock(Product.objects.filter(pk=product.pk), location=kit.location).get()._on_hand
        if on_loc < kit.qty:
            raise AssemblyError(f"На «{kit.location.code}» лише {_num(on_loc)} {product.sku} — зібрані вже продано "
                                f"чи переміщено. Скасувати збірку {_num(kit.qty)} шт. не можна: виправте "
                                f"«Коригуванням».")
        comps = {}
        for tx in txs:
            if tx is not kit:
                comps[tx.product.sku] = comps.get(tx.product.sku, Decimal("0")) - tx.qty
            tx.delete()
        AuditLog.log(AuditLog.Action.DELETE, module="inventory", model_name="InventoryTransaction",
                     object_id=product.pk, object_repr=f"↩ {kit.ref_doc}", user=user,
                     extra={"assembly": key, "qty": str(kit.qty),
                            "components": {k: str(v) for k, v in comps.items()}})
    return {"qty": kit.qty, "comps": list(comps.items())}


# ── Компоненти, які списали продажі (поки виріб був «Ключові компоненти») ───────────

def _bom_kit(tx):
    """(pk замовлення, pk виробу) з ключа списання BOM або None."""
    k = tx.external_key or ""
    if k.startswith("so-bom:"):
        parts = k.split(":")
        if len(parts) >= 6 and parts[1].isdigit() and parts[4].isdigit():
            return int(parts[1]), int(parts[4])
        return None
    if k.startswith("bom_deduction_"):
        parts = k[len("bom_deduction_"):].split("_")
        if len(parts) == 3 and all(x.isdigit() for x in parts):
            return int(parts[1]), int(parts[0])
    return None


def sold_moves(product) -> list:
    """[{tx, order, component, qty, date}] — списання компонентів BOM цього виробу продажами, ще не повернуті
    (скасування замовлення повертає їх саме — такі не показуються). Найновіші першими."""
    from sales.models import SalesOrder
    from . import stock
    qs = (InventoryTransaction.objects
          .filter(tx_type=TX.OUTGOING)
          .filter(Q(external_key__startswith="so-bom:", external_key__contains=f":{product.pk}:")
                  | Q(external_key__startswith=f"bom_deduction_{product.pk}_"))
          .select_related("product").order_by("-tx_date", "-pk"))
    txs = [(tx, _bom_kit(tx)) for tx in qs]
    txs = [(tx, k) for tx, k in txs if k is not None and k[1] == product.pk]
    if not txs:
        return []
    settled = stock._settled([tx.pk for tx, _k in txs])
    orders = SalesOrder.objects.in_bulk({k[0] for _tx, k in txs})
    return [{"tx": tx, "order": orders.get(k[0]), "component": tx.product, "qty": -tx.qty, "date": tx.tx_date}
            for tx, k in txs if tx.pk not in settled]


def return_moves(product, tx_ids, user=None) -> list:
    """↩ Повернути на склад вибрані списання компонентів (sold_moves): рух прибирається (як «компонент BOM
    повернуто» в sync_order), у нотатці замовлення — рядок. Лише для виробу «Збирається заздалегідь»: у
    «Ключових компонентах» ці списання правильні. Повертає [(замовлення, [(артикул, скільки)])]."""
    from core.models import AuditLog
    from . import stock
    if not is_assembled(product):
        raise AssemblyError(f"{product.sku}: компоненти, списані продажами, повертаються лише для виробу "
                            f"«Збирається заздалегідь».")
    wanted = {int(x) for x in tx_ids if str(x).isdigit()}
    rows = [r for r in sold_moves(product) if r["tx"].pk in wanted]
    by_order = OrderedDict()
    for r in rows:
        by_order.setdefault(r["order"].pk if r["order"] else None, (r["order"], []))[1].append(r)
    out = []
    for _pk, (order, group) in by_order.items():
        with transaction.atomic():
            fresh = stock._locked(order) if order is not None else None
            comps = stock._cancel_comps([r["tx"].pk for r in group])
            done = []
            for r in group:
                tx = InventoryTransaction.objects.filter(pk=r["tx"].pk).first()
                if tx is None:
                    continue
                stock._drop(tx, comps)
                done.append((r["component"].sku, r["qty"]))
            if done and fresh is not None:
                stock._note(fresh, f"↩ БОМ {product.sku}: компоненти повернуто на склад ("
                            + ", ".join(f"{sku} {_num(n)}" for sku, n in done)
                            + f") — {product.sku} збирається заздалегідь")
            if done:
                AuditLog.log(AuditLog.Action.DELETE, module="inventory", model_name="InventoryTransaction",
                             object_id=product.pk, object_repr=f"↩ БОМ {product.sku}", user=user,
                             extra={"order": getattr(order, "order_number", ""),
                                    "components": {sku: str(n) for sku, n in done}})
        if done:
            out.append((order, done))
    return out


# ── Стан виробу й смужка «готові / можна зібрати / бракує» ─────────────────────────

def state(product) -> dict:
    """{on_hand, available, demand, incoming, can, inc, build, missing} — для картки товару: скільки готових,
    скільки потрібно незакритим замовленням (резерв), скільки можна зібрати й чого бракує навіть так."""
    from . import stock
    p = stock.annotate_stock(Product.objects.filter(pk=product.pk)).get()
    can = can_build(product) or Decimal("0")
    short = max(-p._available, Decimal("0"))
    inc = min(short, max(p._incoming or Decimal("0"), Decimal("0")))
    build = min(short - inc, can)
    return {"on_hand": p._on_hand, "available": p._available, "demand": p._reserved,
            "incoming": p._incoming or Decimal("0"), "can": can, "inc": inc, "build": build,
            "missing": short - inc - build}


_BAR = {
    "ready": ("#43a047", "готові"),
    "build": ("repeating-linear-gradient(45deg,#1e88e5 0 4px,#64b5f6 4px 8px)", "зібрати"),
    "can": ("repeating-linear-gradient(45deg,rgba(30,136,229,.55) 0 4px,rgba(30,136,229,.22) 4px 8px)", "можна зібрати"),
    "inc": ("#8e24aa", "очікується"),
    "missing": ("#e53935", "бракує"),
}


def _segments(parts, total):
    return format_html_join(
        "", '<span style="flex:{} 0 0;background:{}" title="{} {}"></span>',
        ((f"{float(q) / float(total):.4f}", _BAR[kind][0], _BAR[kind][1], _num(q))
         for kind, q in parts if q > 0))


def _bar(parts, marker=None, caption=""):
    total = sum((q for _k, q in parts if q > 0), Decimal("0"))
    if marker is not None and marker[0] > total:
        total = marker[0]
    if total <= 0:
        return ""
    mark = ""
    if marker is not None and 0 < marker[0] <= total:
        mark = format_html('<span style="position:absolute;top:-3px;bottom:-3px;left:calc({}% - 1px);width:2px;'
                           'background:var(--body-fg,#e0e0e0)" title="{}"></span>',
                           f"{float(marker[0]) / float(total) * 100:.2f}", marker[1])
    gap = total - sum((q for _k, q in parts if q > 0), Decimal("0"))
    rest = format_html('<span style="flex:{} 0 0"></span>', f"{float(gap) / float(total):.4f}") if gap > 0 else ""
    return format_html(
        '<div class="mv-asm" style="margin-top:4px;min-width:150px;max-width:340px">'
        '<div style="position:relative;display:flex;height:10px;border-radius:5px;overflow:visible;'
        'background:rgba(128,128,128,.18)"><div style="display:flex;flex:1;border-radius:5px;overflow:hidden">'
        '{}{}</div>{}</div><div style="font-size:11px;margin-top:3px;color:var(--body-quiet-color,#9aafbe)">{}</div>'
        '</div>', _segments(parts, total), rest, mark, caption)


def _bits(items):
    return format_html_join(" · ", "{}", ((b,) for b in items if b))


def order_bar(q) -> str:
    """Смужка позиції замовлення (місце в черзі stock.queue_place виробу «Збирається заздалегідь»): готові для
    неї · зібрати · очікується · бракує (дозамовити)."""
    if not q or q.get("can") is None:
        return ""
    ready, build, inc, wait = q["give"], q.get("build") or Decimal("0"), q["inc"], q["wait"]
    caption = _bits([
        format_html('<b style="color:#43a047">✅ {} готові</b>', _num(ready)) if ready > 0 else "",
        format_html('<b style="color:#1e88e5">🔧 {} зібрати</b>', _num(build)) if build > 0 else "",
        format_html('<span style="color:#1e88e5">можна зібрати {}</span>', _num(q["can"])),
        format_html('<span style="color:#8e24aa">📥 {} очікується</span>', _num(inc)) if inc > 0 else "",
        format_html('<b style="color:#e53935">⚠️ бракує {}</b>', _num(wait)) if wait > 0 else "",
    ])
    return _bar([("ready", ready), ("build", build), ("inc", inc), ("missing", wait)], caption=caption)


def product_bar(product, st=None) -> str:
    """Смужка картки товару: 🟩 готові · 🔧 можна зібрати · ⚠️ бракує, риска — скільки потрібно замовленням."""
    st = st or state(product)
    on_hand, can, demand = max(st["on_hand"], Decimal("0")), st["can"], max(st["demand"], Decimal("0"))
    caption = _bits([
        format_html('<b style="color:#43a047">🟩 Готові {}</b>', _num(on_hand)),
        format_html('<b style="color:#1e88e5">🔧 Можна зібрати {}</b>', _num(can)),
        format_html('<span>📋 Потрібно замовленням {}</span>', _num(demand)),
        format_html('<span style="color:#8e24aa">📥 Очікується {}</span>', _num(st["inc"])) if st["inc"] > 0 else "",
        format_html('<b style="color:#e53935">⚠️ Бракує {}</b>', _num(st["missing"])) if st["missing"] > 0
        else (format_html('<b style="color:#1e88e5">🔧 Зібрати {} для замовлень</b>', _num(st["build"]))
              if st["build"] > 0 else format_html('<span style="color:#43a047">{}</span>', "✅ замовленням вистачає")),
    ])
    return _bar([("ready", on_hand), ("can", can), ("inc", st["inc"]), ("missing", st["missing"])],
                marker=(demand, f"Потрібно замовленням: {_num(demand)}") if demand > 0 else None, caption=caption)
