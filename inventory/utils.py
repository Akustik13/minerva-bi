"""Утиліти для роботи з БОМ та складом."""
from decimal import Decimal
from django.db.models import Sum
from .models import Product, ProductComponent, InventoryTransaction


def get_product_stock(product, location=None):
    """Отримати залишок товару на складі (або на всіх, якщо location не вказана)."""
    query = InventoryTransaction.objects.filter(product=product).exclude(
        tx_type=InventoryTransaction.TxType.RESERVED
    )
    if location:
        query = query.filter(location=location)

    result = query.aggregate(total=Sum('qty'))
    return Decimal(str(result['total'] or 0))


def get_buildable_qty(product):
    """Скільки одиниць товару можна зібрати на основі наявних компонентів (заміни — разом, get_bom_analysis)."""
    if product.bom_type == Product.BomType.NONE:
        return None
    if not ProductComponent.objects.filter(parent=product, optional=False).exists():
        return None
    return get_bom_analysis(product)['buildable_qty'] or 0


def get_bom_analysis(product):
    """Детальний аналіз БОМ: які компоненти потрібні, скільки є, скільки можна зібрати.

    Заміни (однакова «🔁 Заміна (група)»): місце у виробі покривають усі варіанти разом — «Можна зібрати» для
    місця = сума того, що дає кожен варіант (готовий кабель 0,5 м на 5 антен + 1 м на 28 = 33); groups —
    [{name, buildable, skus}] для показу. Компоненти — за черговістю (alt_order, pk)."""
    if product.bom_type == Product.BomType.NONE:
        return {'has_bom': False}

    components = ProductComponent.objects.filter(
        parent=product
    ).select_related('component').order_by('alt_order', 'pk')

    analysis = {
        'has_bom': True,
        'components': [],
        'groups': [],
        'buildable_qty': 0,
        'bottleneck': None,  # компонент який обмежує кількість (у групі заміни — перший варіант)
    }

    slots = {}
    for comp in components:
        stock = get_product_stock(comp.component)
        possible = int(stock / Decimal(str(comp.qty_per or 1)))
        group = " ".join((comp.alt_group or "").split())
        info = {
            'product': comp.component,
            'qty_per': comp.qty_per,
            'stock': float(stock),
            'buildable': possible,
            'optional': comp.optional,
            'alt_group': group,
            'alt_order': comp.alt_order,
        }
        analysis['components'].append(info)
        if not comp.optional:
            slots.setdefault(group.casefold() or f"#{comp.pk}", []).append(info)

    buildable = None
    for infos in slots.values():
        cap = sum(i['buildable'] for i in infos)
        if len(infos) > 1 or infos[0]['alt_group']:
            analysis['groups'].append({'name': infos[0]['alt_group'], 'buildable': cap,
                                       'skus': [i['product'].sku for i in infos]})
        if buildable is None or cap < buildable:
            buildable = cap
            analysis['bottleneck'] = infos[0]['product']

    analysis['buildable_qty'] = buildable or 0
    return analysis


# Списання компонентів BOM під замовлення — лише inventory/services/stock.py (sync_order: разом із позицією,
# за order_target; скасування / видалення повертають). Окремої функції списання тут більше немає.


def get_assembly_status(product, qty):
    """Отримати статус: чи можна зібрати задану кількість."""
    analysis = get_bom_analysis(product)

    if not analysis['has_bom']:
        return {'can_assemble': False, 'reason': 'Товар не має BOM'}

    if analysis['buildable_qty'] < qty:
        comp = analysis['bottleneck']
        return {
            'can_assemble': False,
            'reason': f'Обмежено компонентом {comp.sku if comp else "?"}: можна зібрати тільки {analysis["buildable_qty"]}',
            'buildable': analysis['buildable_qty']
        }

    # Розрахувати залишок компонентів після збирання; група заміни — за черговістю (stock._fill)
    from inventory.services.stock import _fill
    stocks = {i['product'].pk: Decimal(str(i['stock'])) for i in analysis['components']}
    used = {}
    slots = {}
    for i in analysis['components']:
        if not i['optional']:
            slots.setdefault(i['alt_group'].casefold() or f"#{i['product'].pk}", []).append(i)
    free = dict(stocks)
    for infos in slots.values():
        alts = [(i['product'].pk, Decimal(str(i['qty_per'])), i['product'].sku) for i in infos]
        alloc, _rest = _fill(Decimal(str(qty)), alts, free)
        for c, per, _sku, take in alloc:
            used[c] = used.get(c, Decimal('0')) + per * take
    leftover = {}
    for comp_info in analysis['components']:
        pk = comp_info['product'].pk
        u = used.get(pk, Decimal('0'))
        after = stocks[pk] - u
        leftover[comp_info['product'].sku] = {
            'before': int(comp_info['stock']),
            'after': int(after) if after > 0 else 0,
            'used': int(u) if u == int(u) else float(u),
        }

    return {
        'can_assemble': True,
        'buildable': analysis['buildable_qty'],
        'after_assembly': leftover
    }
