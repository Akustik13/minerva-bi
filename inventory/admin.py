from __future__ import annotations

from core.admin_actions import GroupedActionsMixin
from core.mixins import AuditableMixin
from decimal import Decimal, InvalidOperation
import re
import uuid
import json
import os
import tempfile

from django import forms
from django.contrib import admin, messages
from projects.panels import ProjectsBlockMixin
from suppliers.admin_supplier import CategoryFilter, EventFilter, SourceFilter, SupplierCardMixin
from django.db import transaction
from django.db.models import Sum, Window
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse

from . import category_badges, param_filters, thumbs
from .admin_category import ProductCategoryAdminForm
from .admin_currency import BaseCurrencyFilter
from .admin_locations import LocationAdminForm
from .po_suppliers import SupplierFilter, card_url as supplier_card_url, cell as supplier_cell
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from datetime import timedelta

from .forms import ExcelUploadForm, InventoryTransactionForm, SetStockForm
from .models import (
    Product, ProductAlias, Location,
    InventoryTransaction, ProductComponent,
    Supplier, PurchaseOrder, PurchaseOrderDocument, PurchaseOrderLine, PurchaseReceipt,
    ProductCategory, InventorySettings, IncomingShipment,
    RFQEmailTemplate,
)
from shipping.models import ProductPackaging
import logging

logger = logging.getLogger(__name__)


# ── Утиліти ────────────────────────────────────────────────────────────────────

def _qty_text(q):
    """Кількість без зайвих нулів: 4 → «4», 0.5 → «0.5»."""
    q = Decimal(str(q or 0))
    return f"{q.normalize():f}" if q != q.to_integral() else str(int(q))


def _get_stock(product, for_sale=True):
    """
    Physical on-hand stock — excludes RESERVED transactions.

    Args:
        product: Product instance
        for_sale: True = готові товари (FINISHED склад),
                 False = всі товари (незалежно від типу складу)
    """
    from inventory.models import Location

    query = InventoryTransaction.objects.filter(
        product=product,
    ).exclude(
        tx_type=InventoryTransaction.TxType.RESERVED,
    )

    # Розділення: готові товари тільки з FINISHED або OTHER складів
    if for_sale and product.kind == product.Kind.FINISHED:
        query = query.filter(
            location__location_type__in=[
                Location.LocationType.FINISHED,
                *Location.MIXED_TYPES
            ]
        )
    elif for_sale and product.kind == product.Kind.COMPONENT:
        # Компоненти тільки з COMPONENTS або OTHER складів
        query = query.filter(
            location__location_type__in=[
                Location.LocationType.COMPONENTS,
                *Location.MIXED_TYPES
            ]
        )

    result = query.aggregate(total=Sum('qty'))
    return float(result['total'] or 0)


def _get_monthly_sales(product, months=3):
    """Середні продажі за місяць: замовлення, що впливають на склад, без скасованих."""
    try:
        from inventory.services.stock import monthly_sales_qs
        since = (timezone.now() - timedelta(days=30 * months)).date()
        result = monthly_sales_qs(since).filter(product=product).aggregate(total=Sum('qty'))
        return float(result['total'] or 0) / months
    except Exception:
        return 0


def _confirmed_incoming(product):
    """Уже замовлено в постачальників і ще не отримано (закупівлі Ordered / Partial, без чернеток-кошика);
    кожна позиція — не менше 0 (stock.po_open_qty)."""
    from inventory.services.stock import CONFIRMED_PO_STATUSES, incoming_qty
    return float(incoming_qty(product, CONFIRMED_PO_STATUSES))


def _reorder(product, stock=None, sales_period_total=None, period_days=90, reserved=None, incoming=None):
    """Аналіз «що замовити» для товару — формула в inventory/services/stock.reorder_advice.

    stock / reserved / incoming — готові числа з анотацій queryset (інакше рахуються тут):
      stock    — на складі (on_hand), reserved — резерв (stock service), incoming — уже замовлено
    sales_period_total — продано за period_days днів (90 = 3 міс).
    Повертає reorder_advice + stock (на складі), reserved, available.
    """
    from inventory.services import stock as stock_service
    if stock is None or reserved is None:
        row = stock_service.annotate_stock(Product.objects.filter(pk=product.pk)).first()
        if stock is None:
            stock = row._on_hand if row else 0
        if reserved is None:
            reserved = row._reserved if row else 0
    stock, reserved = float(stock), float(reserved)
    if incoming is None:
        incoming = _confirmed_incoming(product)

    if sales_period_total is not None:
        months = max(1, period_days) / 30.0
        monthly = float(sales_period_total) / months
    else:
        monthly = _get_monthly_sales(product, months=3)
    if monthly <= 0:
        # не було продажів за період — продажі за 2 роки з меншою вагою
        monthly = _get_monthly_sales(product, months=24) / 6

    d = stock_service.reorder_advice(available=stock - reserved, monthly=monthly,
                                     reorder_point=product.reorder_point, incoming=incoming)
    d.update(stock=stock, reserved=reserved, available=stock - reserved, incoming=float(incoming or 0))
    return d


def _reorder_from_annotations(obj, period_days=90, sales_attr='_sales_period'):
    """_reorder з анотацій списку (ReorderProxy / Product) — без запитів на кожен рядок."""
    s = getattr(obj, '_stock_total', None)
    s_per = getattr(obj, sales_attr, None)
    return _reorder(
        obj,
        stock=float(s) if s is not None else None,
        sales_period_total=float(s_per) if s_per is not None else None,
        period_days=period_days,
        reserved=getattr(obj, '_reserved_total', None),
        incoming=getattr(obj, '_confirmed_incoming', None),
    )


def _annotate_reorder(qs, since, source_slug=''):
    """Анотації для аналізу запасів: _stock_total (на складі), _reserved_total (резерв), _available,
    _sales_period (продано з since, без скасованих), _confirmed_incoming (уже замовлено), кошик і замовлене."""
    from django.db.models import F, OuterRef, Subquery, Value
    from django.db.models.functions import Coalesce
    from inventory.services.stock import (
        CONFIRMED_PO_STATUSES, annotate_stock, incoming_subquery, monthly_sales_qs,
    )

    sales_qs = monthly_sales_qs(since).filter(product=OuterRef('pk'))
    if source_slug and source_slug != 'all':
        sales_qs = sales_qs.filter(order__source=source_slug)
    sales_subq = sales_qs.values('product').annotate(t=Sum('qty')).values('t')
    confirmed_subq = incoming_subquery(CONFIRMED_PO_STATUSES)   # кожна позиція — не менше 0
    cart_subq = (
        PurchaseOrderLine.objects.filter(product=OuterRef('pk'), purchase_order__status='draft')
        .values('product').annotate(t=Sum('qty_ordered')).values('t')
    )
    ordered_subq = (
        PurchaseOrderLine.objects.filter(product=OuterRef('pk'), purchase_order__status__in=CONFIRMED_PO_STATUSES)
        .values('product').annotate(t=Sum('qty_ordered')).values('t')
    )
    return annotate_stock(qs).annotate(
        _stock_total=F('_on_hand'),
        _reserved_total=F('_reserved'),
        _sales_period=Coalesce(Subquery(sales_subq), Value(Decimal('0'))),
        _confirmed_incoming=Coalesce(Subquery(confirmed_subq), Value(Decimal('0'))),
        _in_cart_qty=Coalesce(Subquery(cart_subq), Value(Decimal('0'))),
        _ordered_qty=Coalesce(Subquery(ordered_subq), Value(Decimal('0'))),
    )


# ── Фільтри аналізу ───────────────────────────────────────────────────────────

class SalesPeriodFilter(admin.SimpleListFilter):
    title = _("Період аналізу продажів")
    parameter_name = "analysis_period"

    def lookups(self, request, model_admin):
        return [
            ("30",  _("30 днів (1 міс)")),
            ("60",  _("60 днів (2 міс)")),
            ("90",  _("90 днів / 3 міс")),
            ("180", _("180 днів / 6 міс")),
            ("365", _("365 днів / рік")),
        ]

    def queryset(self, request, queryset):
        return queryset  # handled in get_queryset via request.GET


class SalesSourceFilter(admin.SimpleListFilter):
    title = _("Джерело продажів")
    parameter_name = "sales_source"

    def lookups(self, request, model_admin):
        try:
            from sales.models import SalesSource
            result = [("all", _("— всі джерела —"))]
            result += [(s.slug, s.name) for s in SalesSource.objects.order_by("name")]
            return result
        except Exception:
            return []

    def queryset(self, request, queryset):
        return queryset  # handled in get_queryset via request.GET


class ReorderStatusFilter(admin.SimpleListFilter):
    title = _("Статус запасів")
    parameter_name = "reorder_status"

    def lookups(self, request, model_admin):
        return [
            ("critical", _("🔥 Критично (< 2 тижні)")),
            ("warning",  _("⚠️ Мало (< 1.5 міс)")),
            ("low",      _("📉 Низько (< 3 міс)")),
            ("ok",       _("✅ OK")),
            ("no_sales", _("💤 Нема продажів")),
        ]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        days = max(7, min(365, int(request.GET.get('analysis_period') or 90)))
        if '_stock_total' not in queryset.query.annotations:
            since = (timezone.now() - timedelta(days=days)).date()
            queryset = _annotate_reorder(queryset, since, (request.GET.get('sales_source') or '').strip())
        pks = [p.pk for p in queryset if _reorder_from_annotations(p, days)['status'] == self.value()]
        return queryset.filter(pk__in=pks)


# ── Proxy модель — окрема сторінка аналізу ────────────────────────────────────

class ReorderProxy(Product):
    class Meta:
        proxy = True
        verbose_name        = _("Аналіз запасів")
        verbose_name_plural = _("📊 Аналіз запасів")


@admin.register(ReorderProxy)
class ReorderAnalysisAdmin(admin.ModelAdmin):

    change_list_template = "admin/inventory/reorderproxy/change_list.html"

    list_display = (
        "sku", "name_col", "category_col",
        "stock_col", "reserved_col", "available_col",
        "monthly_col", "months_left_col",
        "reorder_col", "status_col",
        "cart_col", "quick_add_btn",
    )
    list_filter  = (("category", category_badges.CategoryValuesFilter), "kind", SalesPeriodFilter, SalesSourceFilter,
                    ReorderStatusFilter)
    search_fields = ("sku", "name")
    ordering     = ("sku",)
    actions      = ["bulk_create_po", "add_to_cart"]

    def has_add_permission(self, request):    return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False

    def get_urls(self):
        from django.urls import path
        return [
            path('supply/', self.admin_site.admin_view(self.supply_view),
                 name='inventory_reorderproxy_supply'),
            path('supply/history/<int:product_pk>/',
                 self.admin_site.admin_view(self.supply_history_view),
                 name='inventory_reorderproxy_supply_history'),
            path('supply/receive/',
                 self.admin_site.admin_view(self.supply_receive_view),
                 name='inventory_reorderproxy_supply_receive'),
            path('cart/', self.admin_site.admin_view(self.cart_view),
                 name='inventory_reorderproxy_cart'),
            path('cart/action/', self.admin_site.admin_view(self.cart_action_view),
                 name='inventory_reorderproxy_cart_action'),
            path('cart/email/', self.admin_site.admin_view(self.cart_email_view),
                 name='inventory_reorderproxy_cart_email'),
            path('cart/count/', self.admin_site.admin_view(self.cart_count_view),
                 name='inventory_reorderproxy_cart_count'),
            path('cart/add-one/', self.admin_site.admin_view(self.cart_add_one_view),
                 name='inventory_reorderproxy_cart_add_one'),
            path('cart/send-email/', self.admin_site.admin_view(self.cart_send_email_view),
                 name='inventory_reorderproxy_cart_send_email'),
        ] + super().get_urls()

    def supply_view(self, request):
        """Повний огляд складу: залишки, резерви, прихід, остання операція."""
        from django.shortcuts import render
        from django.db.models import Sum, Max
        from collections import defaultdict

        from . import thumbs
        from shop.badges import badges as shop_badges, dk_listing as shop_dk_listing

        PO_ACTIVE = ['draft', 'ordered', 'partial']

        # All active products (+ магазини — бейджі під назвою)
        products = list(
            Product.objects.filter(is_active=True)
            .prefetch_related('shop_listings__shop')
            .select_related('dk_listing')
            .order_by('sku')
        )
        if not products:
            return render(request, 'admin/inventory/reorderproxy/supply.html', {
                **self.admin_site.each_context(request),
                'title': _('Склад — огляд залишків та руху'),
                'subtitle': None,
                'rows': [],
                'opts': ReorderProxy._meta,
            })

        product_pks = [p.pk for p in products]


        # Резерв і «Доступно» — inventory/services/stock.py (ті самі числа, що в API й аналізі запасів):
        # резерви + ще не списані відкриті замовлення; уже списані замовлення в «Резерв» не входять
        from inventory.services import stock as stock_service
        stock_rows = stock_service.stock_map(product_pks)
        reserved_map = defaultdict(float, {pk: float(p._reserved) for pk, p in stock_rows.items()})
        reservations_detail = defaultdict(list)
        STATE_LABELS = {'reserved': _('🔒 резерв'), 'pending': _('⏳ ще не списано'),
                        'deducted': _('✓ уже списано')}
        for l, state in stock_service.open_order_lines(product_pks):
            o = l.order
            reservations_detail[l.product_id].append({
                'line_pk':          l.pk,
                'order_number':     o.order_number,
                'order_pk':         o.pk,
                'qty':              float(getattr(l, '_open_qty', l.qty)),
                'client':           o.client or o.ship_name or o.email or f'#{o.order_number}',
                'status':           o.get_status_display(),
                'shipping_deadline': o.shipping_deadline,
                'status_raw':   o.status,
                'order_date':   o.order_date,
                'state':        state,
                'state_label':  STATE_LABELS[state],
                'in_reserved':  state != 'deducted',
            })
        # 🔧 компонент для ще не списаних виробів з BOM (кабель для антен, які чекають відправки) — теж у «Резерв»
        for e in stock_service.bom_open_lines(product_pks):
            o = e['order']
            reservations_detail[e['component_id']].append({
                'line_pk':          e['line'].pk,
                'bom':              True,
                'order_number':     o.order_number,
                'order_pk':         o.pk,
                'qty':              float(e['need']),
                'client':           o.client or o.ship_name or o.email or f'#{o.order_number}',
                'status':           o.get_status_display(),
                'shipping_deadline': o.shipping_deadline,
                'status_raw':   o.status,
                'order_date':   o.order_date,
                'state':        'bom',
                'state_label':  _('🔧 у BOM %(sku)s × %(open)s') % {'sku': e['kit_sku'], 'open': _qty_text(e['open'])},
                'in_reserved':  True,
            })

        # 🔢 Черга: товару на всі незакриті замовлення не вистачає (доступно < 0) — рядки в порядку черги
        # (stock.queue_key) і кому товар уже є, а кому чекати (stock.stock_queue — те саме, що картка замовлення)
        queue_short = set()
        short_pks = [pk for pk, p in stock_rows.items() if p._available < 0]
        for pid, q in (stock_service.stock_queue(short_pks).items() if short_pks else ()):
            if not q['short']:
                continue
            queue_short.add(pid)
            for res in reservations_detail[pid]:
                entry = q['by_bom' if res.get('bom') else 'by_line'].get(res['line_pk'])
                res['queue'] = stock_service.queue_place(entry, q) if entry else None
                if res['queue']:
                    res['queue']['short_txt'] = _qty_text(res['queue']['short'])
                    res['queue']['wait_txt'] = _qty_text(res['queue']['wait'])
            reservations_detail[pid].sort(key=lambda r: (r['queue'] is None, r['queue']['rank'] if r['queue'] else 0))
        for rows_ in reservations_detail.values():     # 0,5 кабелю на одну антену — без округлення до 1
            for res in rows_:
                res['qty_txt'] = _qty_text(res['qty'])

        # Incoming PO qty + details (split: draft=cart, ordered/partial=confirmed)
        incoming_map = defaultdict(float)
        draft_incoming_map = defaultdict(float)
        ordered_incoming_map = defaultdict(float)
        incoming_detail = defaultdict(list)
        for l in (PurchaseOrderLine.objects
                  .filter(product_id__in=product_pks,
                          purchase_order__status__in=PO_ACTIVE)
                  .select_related('purchase_order', 'purchase_order__supplier')
                  .order_by('product_id', 'purchase_order__expected_date')):
            remaining = float(l.qty_ordered) - float(l.qty_received)
            if remaining <= 0:
                continue
            pk = l.product_id
            po = l.purchase_order
            incoming_map[pk] += remaining
            if po.status == 'draft':
                draft_incoming_map[pk] += remaining
            else:
                ordered_incoming_map[pk] += remaining
            incoming_detail[pk].append({
                'line_pk':       l.pk,
                'po_pk':         po.pk,
                'po_str':        str(po),
                'supplier':      str(po.supplier) if po.supplier_id else '—',
                'qty':           remaining,
                'seen':          str(l.qty_received),   # «✓ Отримати» — лише якщо ніхто не прийняв тим часом
                'expected_date': po.expected_date,
                'is_draft':      po.status == 'draft',
            })

        # Last transaction per product (by max id = most recently recorded)
        last_id_map = dict(
            InventoryTransaction.objects.filter(product_id__in=product_pks)
            .values('product_id').annotate(lid=Max('id'))
            .values_list('product_id', 'lid')
        )
        last_tx_map = {}
        if last_id_map:
            for tx in InventoryTransaction.objects.filter(
                id__in=last_id_map.values()
            ).values('product_id', 'tx_type', 'qty', 'tx_date', 'ref_doc'):
                last_tx_map[tx['product_id']] = tx

        # 📍 BOM: з якого складу піде кожен компонент — одним запитом для всіх виробів сторінки
        comp_ids = (ProductComponent.objects
                    .filter(parent_id__in=[p.pk for p in products if p.bom_type != Product.BomType.NONE])
                    .values_list("component_id", flat=True))
        comp_where = stock_service.on_hand_by_location(set(comp_ids))

        def _where_text(cid):
            return " · ".join(f"{w['code']} {w['qty'].normalize():f}" for w in comp_where.get(cid, []))

        # Build rows (all products)
        rows = []
        for p in products:
            pk = p.pk
            stock    = float(stock_rows[pk]._on_hand) if pk in stock_rows else 0.0
            reserved = reserved_map[pk]
            incoming = incoming_map[pk]
            po_items = incoming_detail[pk]
            # Earliest expected date across open PO lines
            earliest_date = None
            for inc in po_items:
                d = inc['expected_date']
                if d and (earliest_date is None or d < earliest_date):
                    earliest_date = d

            # BOM деталі (якщо товар має BOM)
            bom_info = None
            if p.bom_type != Product.BomType.NONE:
                try:
                    from inventory.utils import get_bom_analysis
                    analysis = get_bom_analysis(p)
                    if analysis.get('has_bom') and analysis.get('components'):
                        bom_components = []
                        for comp in analysis['components']:
                            try:
                                bom_components.append({
                                    'id': comp['product'].pk,
                                    'sku': comp['product'].sku,
                                    'name': comp['product'].name,
                                    'qty_per': float(comp.get('qty_per', 1)),
                                    'stock': float(comp.get('stock', 0)),
                                    'buildable': int(float(comp.get('stock', 0)) / float(comp.get('qty_per', 1))) if comp.get('qty_per') else 0,
                                    'optional': comp.get('optional', False),
                                    'alt_group': comp.get('alt_group', ''),
                                    'alt_order': comp.get('alt_order', 1),
                                    'where': _where_text(comp['product'].pk),
                                })
                            except (KeyError, ValueError, TypeError):
                                continue

                        if bom_components:
                            bottleneck_sku = '—'
                            if analysis.get('bottleneck'):
                                try:
                                    bottleneck_sku = analysis['bottleneck'].component.sku
                                except:
                                    bottleneck_sku = '—'
                            bom_info = {
                                'has_bom': True,
                                'buildable_qty': int(analysis.get('buildable_qty', 0)),
                                'bottleneck': bottleneck_sku,
                                'components': bom_components,
                            }
                except Exception as e:
                    import logging
                    logging.error(f"BOM analysis error for {p.sku}: {e}")
                    pass

            rows.append({
                'product':               p,
                'thumb_url':             thumbs.thumb_url(p),
                'image_href':            thumbs.image_href(p) if thumbs.has_image(p) else '',
                'ds_href':               thumbs.datasheet_href(p),
                'shops':                 shop_badges(p.shop_listings.all(), empty='',
                                                     dk=shop_dk_listing(p)),
                'stock':                 stock,
                'reserved':              reserved,
                'net_avail':             stock - reserved,
                'incoming':              incoming,
                'draft_incoming':        draft_incoming_map[pk],
                'ordered_incoming':      ordered_incoming_map[pk],
                'earliest_expected_date': earliest_date,
                'last_tx':               last_tx_map.get(pk),
                'reservations':          reservations_detail[pk],
                'queue_short':           pk in queue_short,
                'po_detail':             po_items,
                'bom_info':              bom_info,
                'buildable_qty':         bom_info.get('buildable_qty', 0) if bom_info else 0,
            })

        context = {
            **self.admin_site.each_context(request),
            'title':    _('Склад — огляд залишків та руху'),
            'subtitle': None,
            'rows':     rows,
            'can_pin':  request.user.has_perm('sales.change_salesorder'),   # 📌 у черзі «Резервацій»
            'params':   param_filters.params_map(products),   # пошук за параметрами на сторінці
            'cats':     category_badges.info(),               # кнопки категорій: значок, назва, колір
            'opts':     ReorderProxy._meta,
        }
        return render(request, 'admin/inventory/reorderproxy/supply.html', context)

    def supply_history_view(self, request, product_pk):
        """AJAX: return HTML fragment with last 30 transactions for a product."""
        from django.http import HttpResponse
        from django.utils.html import escape
        from django.db.models import Sum as _Sum
        try:
            # Fetch newest 30 (desc), then reverse to oldest-first for balance computation
            txs = list(
                InventoryTransaction.objects
                .filter(product_id=product_pk)
                .select_related('performed_by', 'location')
                .order_by('-tx_date', '-pk')[:30]
            )
            txs.reverse()  # oldest-first for running-balance pass

            # Balance before this window (all transactions NOT in this window, excl. Reserved)
            tx_pks = [t.pk for t in txs]
            older = (
                InventoryTransaction.objects
                .filter(product_id=product_pk)
                .exclude(pk__in=tx_pks)
                .exclude(tx_type=InventoryTransaction.TxType.RESERVED)
                .aggregate(s=_Sum('qty'))['s'] or Decimal('0')
            )

            # Running balance forward through the window
            balance = Decimal(str(older))
            for tx in txs:
                raw = tx.qty if tx.tx_type != InventoryTransaction.TxType.RESERVED else Decimal('0')
                balance += raw
                tx._raw = raw
                tx._balance = balance

            txs.reverse()  # newest first for display

            TYPE_ICON = {
                'Incoming':   ('⬇️', '#66bb6a'),
                'Outgoing':   ('⬆️', '#ef5350'),
                'Adjustment': ('🔧', '#ff9800'),
                'Reserved':   ('📌', '#9c27b0'),
            }
            rows_html = []
            for tx in txs:
                icon, color = TYPE_ICON.get(tx.tx_type, ('•', '#607d8b'))
                bal   = tx._balance
                # Qty: semantic display like history_view (Incoming=+abs, Outgoing=−abs)
                qty   = tx.qty
                if tx.tx_type == InventoryTransaction.TxType.INCOMING:
                    qty_disp = f'+{abs(qty):g}'
                    qty_color = '#66bb6a'
                elif tx.tx_type == InventoryTransaction.TxType.OUTGOING:
                    qty_disp = f'−{abs(qty):g}'
                    qty_color = '#ef5350'
                else:
                    qty_disp = f'{qty:+g}'
                    qty_color = '#66bb6a' if qty > 0 else ('#ef5350' if qty < 0 else 'var(--text-dim)')
                # Warn if Outgoing has positive stored qty (corrupted data)
                warn = (' <span title="Outgoing з позитивним qty — дані пошкоджені" '
                        'style="color:#ff9800;cursor:help">⚠️</span>'
                        if tx.tx_type == InventoryTransaction.TxType.OUTGOING and qty > 0 else '')
                bal_color = '#66bb6a' if bal > 0 else ('#ef5350' if bal < 0 else 'var(--text-dim)')
                performer = (tx.performed_by.get_full_name() or tx.performed_by.username
                             if tx.performed_by_id else '—')
                rows_html.append(
                    f'<tr>'
                    f'<td style="color:var(--text-dim);font-size:11px;white-space:nowrap;padding:4px 8px">'
                    f'{tx.tx_date.strftime("%d.%m.%Y %H:%M")}</td>'
                    f'<td style="padding:4px 8px">'
                    f'<span style="color:{color}">{icon} {escape(tx.tx_type)}</span></td>'
                    f'<td style="text-align:right;font-weight:700;padding:4px 8px">'
                    f'<span style="color:{qty_color}">{qty_disp}</span>{warn}</td>'
                    f'<td style="text-align:right;font-weight:800;color:{bal_color};'
                    f'padding:4px 8px;font-family:monospace">{int(bal):g}</td>'
                    f'<td style="font-size:11px;padding:4px 8px">{escape(performer)}</td>'
                    f'<td style="font-size:11px;color:var(--text-dim);padding:4px 8px">'
                    f'{escape(tx.ref_doc or "—")}</td>'
                    f'<td style="font-size:11px;color:var(--text-dim);padding:4px 8px">'
                    f'{escape(tx.location.code if tx.location_id else "—")}</td>'
                    f'</tr>'
                )
            if not rows_html:
                body = '<tr><td colspan="7" style="color:var(--text-dim);padding:8px">' + str(_('Рухів немає')) + '</td></tr>'
            else:
                body = ''.join(rows_html)
            TH = ('text-align:{};color:var(--text-dim);font-size:10px;'
                  'padding:4px 8px;border-bottom:1px solid var(--border-strong)')
            html = (
                '<table style="width:100%;border-collapse:collapse;font-size:12px">'
                '<thead><tr>'
                f'<th style="{TH.format("left")}">' + str(_('ДАТА')) + '</th>'
                f'<th style="{TH.format("left")}">' + str(_('ТИП')) + '</th>'
                f'<th style="{TH.format("right")}">' + str(_('К-СТЬ')) + '</th>'
                f'<th style="{TH.format("right")}">' + str(_('ЗАЛИШОК')) + '</th>'
                f'<th style="{TH.format("left")}">' + str(_('ВИКОНАВЕЦЬ')) + '</th>'
                f'<th style="{TH.format("left")}">' + str(_('ДОКУМЕНТ')) + '</th>'
                f'<th style="{TH.format("left")}">' + str(_('МІСЦЕ')) + '</th>'
                '</tr></thead>'
                f'<tbody>{body}</tbody>'
                '</table>'
            )
            # ── Sales history section ─────────────────────────────────────────
            sales_html = ''
            try:
                from sales.models import SalesOrderLine as _SOL
                from django.utils import timezone as _tz
                from datetime import timedelta as _td

                # Full-history aggregates (2 queries)
                agg_all = (
                    _SOL.objects.filter(product_id=product_pk)
                    .aggregate(total_qty=_Sum('qty'), total_orders=_Sum('order_id'))
                )
                total_qty    = float(agg_all.get('total_qty') or 0)
                total_orders = _SOL.objects.filter(product_id=product_pk).values('order_id').distinct().count()

                since_90 = (_tz.now() - _td(days=90)).date()
                qty_90 = float(
                    _SOL.objects.filter(product_id=product_pk, order__order_date__gte=since_90)
                    .aggregate(s=_Sum('qty'))['s'] or 0
                )

                since_30 = (_tz.now() - _td(days=30)).date()
                qty_30 = float(
                    _SOL.objects.filter(product_id=product_pk, order__order_date__gte=since_30)
                    .aggregate(s=_Sum('qty'))['s'] or 0
                )

                uniq_customers = (
                    _SOL.objects.filter(product_id=product_pk)
                    .exclude(order__client='').values('order__client').distinct().count()
                )

                # Demand rating based on last-90-days sales per month
                monthly_rate = qty_90 / 3.0
                if monthly_rate >= 50:
                    demand = '🔥 Топ'
                elif monthly_rate >= 10:
                    demand = '📈 Активний'
                elif monthly_rate >= 1:
                    demand = '📦 Помірний'
                elif total_qty > 0:
                    demand = '💤 Рідко'
                else:
                    demand = '⚪ Немає продажів'

                # Last 30 rows for the table
                sold_lines = list(
                    _SOL.objects.filter(product_id=product_pk)
                    .select_related('order')
                    .order_by('-order__order_date', '-pk')[:30]
                )

                if sold_lines or total_qty > 0:
                    _SOURCE_ICONS = {
                        'digikey': '🔵 DigiKey',
                        'dk':      '🔵 DigiKey',
                        'amazon':  '🟠 Amazon',
                        'ebay':    '🟡 eBay',
                        'manual':  '✏️ Вручну',
                    }

                    # ── Stats chips ───────────────────────────────────────────
                    def _chip(bg, border, label, value, sub=''):
                        sub_html = (f'<span style="font-size:10px;opacity:.55;margin-left:1px">'
                                    f'{sub}</span>') if sub else ''
                        return (
                            f'<span style="display:inline-flex;flex-direction:column;'
                            f'align-items:center;justify-content:center;'
                            f'background:{bg};border:1px solid {border};'
                            f'border-radius:10px;padding:5px 12px;font-size:10px;'
                            f'color:var(--text-muted);white-space:nowrap;min-width:70px;'
                            f'text-align:center;gap:1px">'
                            f'<b style="font-size:15px;font-weight:800;color:var(--text);'
                            f'line-height:1.1">{value}</b>'
                            f'<span style="font-size:10px;letter-spacing:.3px">{label}</span>'
                            f'{sub_html}'
                            f'</span>'
                        )

                    demand_colors = {
                        '🔥 Топ':           ('#2e7d32', '#388e3c', '#4caf50'),
                        '📈 Активний':      ('#1565c0', '#1976d2', '#64b5f6'),
                        '📦 Помірний':      ('#4a148c', '#6a1b9a', '#ce93d8'),
                        '💤 Рідко':         ('#37474f', '#455a64', '#90a4ae'),
                        '⚪ Немає продажів': ('#263238', '#37474f', '#78909c'),
                    }
                    d_bg, d_border, d_text = demand_colors.get(demand, ('#37474f', '#455a64', '#90a4ae'))
                    demand_chip = (
                        f'<span style="display:inline-flex;align-items:center;'
                        f'background:{d_bg}22;border:1px solid {d_border};'
                        f'border-radius:10px;padding:5px 14px;font-size:12px;'
                        f'color:{d_text};font-weight:700;white-space:nowrap">'
                        f'{demand}</span>'
                    )
                    dim = 'за весь період'
                    chips_html = (
                        f'<div style="display:flex;flex-wrap:wrap;gap:7px;margin-bottom:10px">'
                        + demand_chip
                        + _chip('rgba(33,150,243,.10)', '#1565c0', str(_('замовлень')),        total_orders,        dim)
                        + _chip('rgba(156,39,176,.10)', '#6a1b9a', str(_('продано шт.')),      f'{int(total_qty):g}', dim)
                        + _chip('rgba(255,152,0,.10)',  '#e65100', str(_('за 30 днів')),       f'{int(qty_30):g} шт.', '')
                        + _chip('rgba(255,193,7,.10)',  '#f57f17', str(_('за 90 днів')),       f'{int(qty_90):g} шт.', '')
                        + _chip('rgba(0,150,136,.10)',  '#00695c', str(_('👥 клієнтів')),      uniq_customers,      dim)
                        + f'</div>'
                    )

                    # ── Table rows ────────────────────────────────────────────
                    TH2 = ('color:var(--text-dim);font-size:10px;font-weight:700;'
                           'padding:4px 8px;border-bottom:1px solid var(--border-strong)')
                    srows = []
                    for sl in sold_lines:
                        o = sl.order
                        date_str = o.order_date.strftime('%d.%m.%Y') if o.order_date else '—'
                        customer = (o.contact_name or o.client or '').strip()[:35] or '—'
                        src_slug = (o.source or '').lower()
                        src_label = _SOURCE_ICONS.get(src_slug, f'📦 {o.source}')
                        qty_v = abs(float(sl.qty))
                        order_url = f'/admin/sales/salesorder/{o.pk}/change/'
                        srows.append(
                            f'<tr>'
                            f'<td style="color:var(--text-dim);font-size:11px;white-space:nowrap;padding:4px 8px">{escape(date_str)}</td>'
                            f'<td style="padding:4px 8px;font-weight:600">'
                            f'<a href="{order_url}" target="_blank" style="color:var(--link-fg);text-decoration:none">'
                            f'{escape(customer)}</a></td>'
                            f'<td style="text-align:right;font-weight:700;color:#ef5350;padding:4px 8px;font-family:monospace">'
                            f'−{qty_v:g}</td>'
                            f'<td style="font-size:11px;color:var(--text-dim);padding:4px 8px">'
                            f'<a href="{order_url}" target="_blank" style="color:var(--text-dim);text-decoration:none">'
                            f'{escape(o.order_number)}</a></td>'
                            f'<td style="font-size:11px;padding:4px 8px">{src_label}</td>'
                            f'</tr>'
                        )

                    if srows:
                        scroll_style = 'max-height:180px;overflow-y:auto' if len(srows) > 6 else ''
                        TH_row = (
                            f'<th style="{TH2};text-align:left">' + str(_('ДАТА')) + '</th>'
                            f'<th style="{TH2};text-align:left">' + str(_('ЗАМОВНИК')) + '</th>'
                            f'<th style="{TH2};text-align:right">' + str(_('К-СТЬ')) + '</th>'
                            f'<th style="{TH2};text-align:left">№</th>'
                            f'<th style="{TH2};text-align:left">' + str(_('ДЖЕРЕЛО')) + '</th>'
                        )
                        inner_table = (
                            f'<table style="width:100%;border-collapse:collapse;font-size:12px">'
                            f'<thead><tr>{TH_row}</tr></thead>'
                            f'<tbody>{"".join(srows)}</tbody>'
                            f'</table>'
                        )
                        n_label = str(_('рядків')) if len(srows) != 1 else str(_('рядок'))
                        table_block = (
                            f'<details style="margin-top:4px">'
                            f'<summary style="cursor:pointer;font-size:11px;color:var(--link-fg);'
                            f'font-weight:600;user-select:none;list-style:none;'
                            f'display:inline-flex;align-items:center;gap:4px">'
                            f'▶ ' + str(_('Показати деталі')) + f' ({len(srows)} {n_label})'
                            f'</summary>'
                            f'<div style="{scroll_style};margin-top:6px">{inner_table}</div>'
                            f'</details>'
                        )
                    else:
                        table_block = f'<p style="color:var(--text-dim);font-size:12px;margin:0">' + str(_('Продажів немає')) + '</p>'

                    sales_html = (
                        f'<div style="margin-top:14px;border-top:1px solid var(--border-strong);padding-top:10px">'
                        f'<div style="font-size:11px;font-weight:700;text-transform:uppercase;'
                        f'letter-spacing:.5px;color:var(--text-muted);margin-bottom:8px">'
                        f'🛒 ' + str(_('Історія продажів')) + f'</div>'
                        f'{chips_html}'
                        f'{table_block}'
                        f'</div>'
                    )
            except Exception:
                pass
            html = html + sales_html

        except Exception as exc:
            html = f'<p style="color:#ef5350">' + str(_('Помилка:')) + f' {escape(str(exc))}</p>'
        return HttpResponse(html)

    def supply_receive_view(self, request):
        """AJAX POST: позначити отримання товару по рядку PO."""
        import json
        from django.http import JsonResponse

        from django.db import transaction

        if request.method != 'POST':
            return JsonResponse({'ok': False, 'error': 'POST required'}, status=405)
        if not request.user.has_perm('inventory.change_purchaseorder'):
            return JsonResponse({'ok': False, 'error': 'Немає права змінювати закупівлі.'}, status=403)
        try:
            data = json.loads(request.body)
            line_pk  = int(data['line_pk'])
            qty_recv = Decimal(str(data['qty']))
            if qty_recv <= 0:
                raise ValueError('qty must be > 0')
            # «Отримано» позиції, яке бачила сторінка; старі сторінки його не шлють — як раніше, без перевірки
            seen = Decimal(str(data['seen'])) if data.get('seen') not in (None, '') else None
        except (KeyError, ValueError, Exception) as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=400)

        with transaction.atomic():
            line = get_object_or_404(PurchaseOrderLine.objects.select_for_update(), pk=line_pk)
            po   = line.purchase_order
            # Поки сторінка була відкрита, позицію вже прийняли (авто-прийом JLC, інша людина, друга вкладка) —
            # не додаємо ще раз: кнопка дозволяє «більше, ніж замовлено», тож інакше товар порахувався б двічі
            if seen is not None and line.qty_received != seen:
                return JsonResponse({
                    'ok': False, 'code': 'changed',
                    'error': f'Поки сторінка була відкрита, цю позицію вже прийняли: отримано '
                             f'{line.qty_received.normalize():f} з {line.qty_ordered.normalize():f}. Нічого не '
                             f'додано — оновіть сторінку.',
                    'received': float(line.qty_received)}, status=409)

            # Add to qty_received (allow over-delivery — real count takes priority over PO qty)
            new_received = line.qty_received + qty_recv
            line.qty_received = new_received
            line.save()  # triggers update_inventory_on_purchase_receipt signal

        # Стан закупівлі — з позицій, кожна не більше замовленого: переотримана позиція не закриває решту
        from inventory.services.purchases import refresh_status
        refresh_status(po)

        return JsonResponse({
            'ok':          True,
            'new_received': float(new_received),
            'po_status':   po.status,
        })

    def changelist_view(self, request, extra_context=None):
        # Cache analysis params so display methods can access them per-request
        try:
            self._analysis_days = int(request.GET.get('analysis_period') or 90)
            self._analysis_days = max(7, min(365, self._analysis_days))
        except (ValueError, TypeError):
            self._analysis_days = 90
        self._sales_source = request.GET.get('sales_source') or ''

        cart_url = reverse('admin:inventory_reorderproxy_cart')
        cart_count = PurchaseOrderLine.objects.filter(purchase_order__status='draft').count()
        extra = extra_context or {}
        extra.update({
            'cart_url': cart_url,
            'cart_count': cart_count,
            'analysis_days': self._analysis_days,
        })
        return super().changelist_view(request, extra)

    def get_queryset(self, request):
        try:
            days = max(7, min(365, int(request.GET.get('analysis_period') or 90)))
        except (TypeError, ValueError):
            days = 90
        since = (timezone.now() - timedelta(days=days)).date()
        source_slug = (request.GET.get('sales_source') or '').strip()
        qs = _annotate_reorder(super().get_queryset(request).filter(is_active=True), since, source_slug)
        return category_badges.annotate(qs)

    @admin.display(description=_("Категорія"), ordering="category")
    def category_col(self, obj):
        return category_badges.column(obj)

    def name_col(self, obj):
        n = obj.name
        return (n[:45] + "…") if len(n) > 45 else n
    name_col.short_description = _("Назва")

    def _get_reorder_cached(self, obj):
        if not hasattr(obj, '_reorder_cache'):
            obj._reorder_cache = _reorder_from_annotations(obj, getattr(self, '_analysis_days', 90))
        return obj._reorder_cache

    def stock_col(self, obj):
        s = float(getattr(obj, '_stock_total', None) or _get_stock(obj))
        if s <= 0:
            return format_html('<b style="color:#f44336">🚫 0</b>')
        elif s < 5:
            return format_html('<b style="color:#ff9800">⚠️ {}</b>', int(s))
        return format_html('<b style="color:#4caf50">{}</b>', int(s))
    stock_col.short_description = _("На складі")
    stock_col.admin_order_field = '_stock_total'

    def reserved_col(self, obj):
        r = float(getattr(obj, '_reserved_total', None) or 0)
        if r <= 0:
            return format_html('<span style="opacity:.4">—</span>')
        return format_html('<span style="color:#9c27b0;font-weight:700">📌 {}</span>', int(r))
    reserved_col.short_description = _("Резерв")
    reserved_col.admin_order_field = '_reserved_total'

    def available_col(self, obj):
        avail = float(getattr(obj, '_available', None) or 0)
        if avail <= 0:
            return format_html('<b style="color:#f44336">{}</b>', int(avail))
        elif avail < 5:
            return format_html('<span style="color:#ff9800">{}</span>', int(avail))
        return format_html('<span style="color:#4caf50">{}</span>', int(avail))
    available_col.short_description = _("Доступно")
    available_col.admin_order_field = '_available'

    def history_toggle_btn(self, obj):
        return format_html(
            '<button type="button" class="mv-hist-btn" data-pk="{}" '
            'style="background:transparent;border:1px solid var(--border-strong);'
            'border-radius:4px;padding:2px 8px;cursor:pointer;font-size:12px;'
            'color:var(--text-muted)" title="Показати/сховати рух товару">📋</button>',
            obj.pk
        )
    history_toggle_btn.short_description = _("Рух")

    def monthly_col(self, obj):
        d = self._get_reorder_cached(obj)
        if not d['monthly']:
            return format_html('<span style="opacity:.4">—</span>')
        return format_html('{}/міс', d['monthly'])
    monthly_col.short_description = _("Прод./міс")
    monthly_col.admin_order_field = '_sales_period'

    def months_left_col(self, obj):
        d = self._get_reorder_cached(obj)
        ml = d['months_left']
        if ml is None:
            return format_html('<span style="opacity:.4">—</span>')
        ml_str = f"{ml:.1f}"
        if ml <= 0.5:
            return format_html('<b style="color:#f44336">🔥 {} міс</b>', ml_str)
        elif ml <= 1.5:
            return format_html('<b style="color:#ff9800">⚡ {} міс</b>', ml_str)
        elif ml <= 3:
            return format_html('<span style="color:#ffb300">{} міс</span>', ml_str)
        return format_html('<span style="color:#4caf50">{} міс</span>', ml_str)
    months_left_col.short_description = _("Вистачить")

    def reorder_col(self, obj):
        d = self._get_reorder_cached(obj)
        if not d['reorder_qty']:
            return format_html('<span style="opacity:.4">—</span>')
        return format_html('<b style="color:#2196f3">📦 {} шт.</b>', d['reorder_qty'])
    reorder_col.short_description = _("Замовити")

    def status_col(self, obj):
        d = self._get_reorder_cached(obj)
        cfg = {
            'critical': ('#f44336', _('🔥 КРИТИЧНО')),
            'warning':  ('#ff9800', _('⚠️ Мало')),
            'low':      ('#ffb300', _('📉 Низько')),
            'ok':       ('#4caf50', _('✅ OK')),
            'no_sales': ('#607d8b', _('💤 Нема продажів')),
        }
        color, label = cfg.get(d['status'], ('#607d8b', d['status']))
        return format_html(
            '<span style="background:{};color:#fff;padding:3px 10px;border-radius:12px;'
            'font-size:11px;font-weight:bold;white-space:nowrap">{}</span>',
            color, label)
    status_col.short_description = _("Статус")

    def po_btn(self, obj):
        d = self._get_reorder_cached(obj)
        if not d['reorder_qty']:
            return "—"
        url = f"/admin/inventory/purchaseorder/add/?product={obj.pk}&qty={d['reorder_qty']}"
        return format_html(
            '<a href="{}" style="background:#1976d2;color:#fff;padding:4px 12px;'
            'border-radius:6px;text-decoration:none;font-size:11px;white-space:nowrap">'
            '+ PO</a>', url)
    po_btn.short_description = _("Дія")

    def bulk_create_po(self, request, queryset):
        """Масово додати всі відібрані товари до одного draft PO."""
        po = PurchaseOrder.objects.filter(status='draft').first()
        if not po:
            supplier = Supplier.objects.first()
            if not supplier:
                self.message_user(request,
                    _("❌ Спочатку створіть хоча б одного постачальника."), messages.ERROR)
                return
            po = PurchaseOrder.objects.create(
                supplier=supplier,
                status='draft',
                order_date=timezone.now().date(),
                notes="Auto-created by Reorder Analysis",
            )

        added, skipped = 0, 0
        for product in queryset:
            d = _reorder_from_annotations(product, getattr(self, '_analysis_days', 90))
            if not d['reorder_qty']:
                skipped += 1
                continue
            line, created = PurchaseOrderLine.objects.get_or_create(
                purchase_order=po,
                product=product,
                defaults={
                    'qty_ordered': d['reorder_qty'],
                    'description': f"Reorder: {product.sku}",
                }
            )
            if not created:
                line.qty_ordered = d['reorder_qty']
                line.save()
            added += 1

        po_url = reverse('admin:inventory_purchaseorder_change', args=[po.pk])
        self.message_user(
            request,
            _("✅ Додано %(n)d позицій до PO %(po)s (пропущено: %(skipped)d). "
              "Відкрийте: /admin/inventory/purchaseorder/%(pk)d/change/") % {
                "n": added, "po": po, "skipped": skipped, "pk": po.pk},
            messages.SUCCESS,
        )
    bulk_create_po.short_description = _("📦 Додати до PO (чернетка)")

    def add_to_cart(self, request, queryset):
        """Add selected products to the procurement cart (draft PO)."""
        import json as _json

        po = PurchaseOrder.objects.filter(status='draft').order_by('pk').first()
        if not po:
            po = PurchaseOrder.objects.create(
                supplier=Supplier.objects.first(),  # None is fine — nullable now
                status='draft',
                order_date=timezone.now().date(),
                notes="Кошик замовлень",
            )

        added = 0
        for product in queryset:
            d = _reorder_from_annotations(product, getattr(self, '_analysis_days', 90))
            qty = d['reorder_qty'] or 1
            line, created = PurchaseOrderLine.objects.get_or_create(
                purchase_order=po,
                product=product,
                defaults={
                    'qty_ordered': qty,
                    'description': product.sku,
                    'unit_price': product.purchase_price,
                },
            )
            if not created:
                line.qty_ordered = qty
                line.save(update_fields=['qty_ordered'])
            added += 1

        cart_url = reverse('admin:inventory_reorderproxy_cart')
        self.message_user(
            request,
            mark_safe(
                f'✅ Додано {added} позицій до кошика. '
                f'<a href="{cart_url}" style="font-weight:700">🛒 Відкрити кошик →</a>'
            ),
            messages.SUCCESS,
        )
    add_to_cart.short_description = _("🛒 Додати до кошика")

    # ── Inline cart columns ───────────────────────────────────────────────────

    def cart_col(self, obj):
        in_cart = int(getattr(obj, '_in_cart_qty', 0) or 0)
        ordered = int(getattr(obj, '_ordered_qty', 0) or 0)
        inner = ''
        if ordered:
            inner += (
                f'<span style="color:#fff;background:#2e7d32;border-radius:8px;'
                f'padding:1px 7px;font-size:11px;font-weight:700;cursor:default" '
                f'title="Вже замовлено (ordered/partial)">📦 {ordered}</span>'
            )
        if in_cart:
            inner += (
                f'<span style="color:var(--text);background:var(--bg-hover);border:1px solid var(--border-strong);'
                f'border-radius:8px;padding:1px 7px;font-size:11px;font-weight:700;cursor:default" '
                f'title="У кошику, але ще не замовлено">🛒 {in_cart}</span>'
            )
        if not inner:
            inner = '<span style="opacity:.35">—</span>'
        return mark_safe(f'<span id="mv-cart-cell-{obj.pk}" style="display:inline-flex;gap:4px;align-items:center">{inner}</span>')
    cart_col.short_description = _("Кошик / Замов.")
    cart_col.admin_order_field = '_in_cart_qty'

    def quick_add_btn(self, obj):
        default_qty = self._get_reorder_cached(obj).get('reorder_qty') or 1
        return format_html(
            '<button type="button" class="mv-qadd-btn" '
            'data-pk="{}" data-default="{}" '
            'style="background:#0d47a1;color:#fff;border:none;border-radius:6px;'
            'padding:3px 10px;cursor:pointer;font-size:12px;white-space:nowrap;'
            'font-weight:600" title="Швидко додати в кошик">🛒+</button>',
            obj.pk, default_qty,
        )
    quick_add_btn.short_description = _("Додати")

    # ── Cart views ────────────────────────────────────────────────────────────

    def cart_view(self, request):
        """Show procurement cart: all draft POs with their lines."""
        draft_pos = list(
            PurchaseOrder.objects
            .filter(status='draft')
            .prefetch_related('lines__product')
            .select_related('supplier')
            .order_by('pk')
        )
        suppliers = list(Supplier.objects.order_by('name'))
        settings = InventorySettings.get()

        # Build category name map (slug → display name)
        from .models import ProductCategory
        cat_map = {c.slug: c.name for c in ProductCategory.objects.all()}

        # Pre-fetch all RFQ templates once for template-matching per PO
        all_rfq_templates = list(
            RFQEmailTemplate.objects.select_related('category').order_by('pk')
        )
        _cat_slug_tmpl = {t.category.slug: t for t in all_rfq_templates if t.category_id}
        _cable_tmpl = next((t for t in all_rfq_templates if t.use_cable_columns), None)
        _default_tmpl = next((t for t in all_rfq_templates if not t.category_id), None)

        def _match_template(po_lines):
            cat_slugs_set = set()
            has_cable = False
            for ln in po_lines:
                if not ln.product_id:
                    continue
                cat = (ln.product.category or '').strip()
                if cat:
                    cat_slugs_set.add(cat)
                if self._CABLE_SKU_RE.match(ln.product.sku or ''):
                    has_cable = True
            for slug in cat_slugs_set:
                if slug in _cat_slug_tmpl:
                    return _cat_slug_tmpl[slug]
            if has_cable and _cable_tmpl:
                return _cable_tmpl
            return _default_tmpl

        # Flat list of all lines across all draft POs for the unified table
        po_template_map = {}  # po.pk → template name or None
        all_lines = []
        for po in draft_pos:
            po_lines = list(po.lines.all())
            matched = _match_template(po_lines)
            tmpl_name = matched.name if matched else None
            po_template_map[po.pk] = tmpl_name
            po.rfq_tmpl_name = tmpl_name  # annotate for template access
            for line in po_lines:
                if not line.product_id:
                    continue
                cat_slug = line.product.category or 'other'
                all_lines.append({
                    'pk': line.pk,
                    'product': line.product,
                    'qty_ordered': line.qty_ordered,
                    'unit_price': line.unit_price,
                    'po': po,
                    'po_currency': po.currency,
                    'supplier_pk': po.supplier_id or '',
                    'supplier_name': po.supplier.name if po.supplier_id else '—',
                    'category_slug': cat_slug,
                    'category_name': cat_map.get(cat_slug, cat_slug),
                })

        context = {
            **self.admin_site.each_context(request),
            'title': _('🛒 Кошик замовлень'),
            'subtitle': None,
            'opts': ReorderProxy._meta,
            'draft_pos': draft_pos,
            'all_lines': all_lines,
            'suppliers': suppliers,
            'settings': settings,
            'cart_action_url': reverse('admin:inventory_reorderproxy_cart_action'),
            'cart_email_url': reverse('admin:inventory_reorderproxy_cart_email'),
            'analysis_url': reverse('admin:inventory_reorderproxy_changelist'),
            'po_template_map': po_template_map,
        }
        return render(request, 'admin/inventory/reorderproxy/cart.html', context)

    def cart_action_view(self, request):
        """POST: handle cart mutations (remove line, change supplier, update qty, confirm, clear)."""
        from django.http import JsonResponse

        if request.method != 'POST':
            return redirect(reverse('admin:inventory_reorderproxy_cart'))

        action = request.POST.get('action', '')

        if action == 'remove_line':
            line_pk = request.POST.get('line_pk')
            PurchaseOrderLine.objects.filter(pk=line_pk).delete()

        elif action == 'update_qty':
            line_pk = request.POST.get('line_pk')
            try:
                qty = Decimal(str(request.POST.get('qty', '0')))
                if qty > 0:
                    PurchaseOrderLine.objects.filter(pk=line_pk).update(qty_ordered=qty)
            except Exception:
                pass

        elif action == 'change_supplier':
            po_pk = request.POST.get('po_pk')
            supplier_pk = request.POST.get('supplier_pk') or ''
            try:
                sid = int(supplier_pk) if supplier_pk.strip() else None
                PurchaseOrder.objects.filter(pk=po_pk, status='draft').update(supplier_id=sid)
            except Exception:
                pass

        elif action == 'confirm_po':
            po_pk = request.POST.get('po_pk')
            PurchaseOrder.objects.filter(pk=po_pk, status='draft').update(status='ordered')
            messages.success(request, _("✅ Замовлення підтверджено і переведено в статус «Ordered»."))

        elif action == 'clear_po':
            po_pk = request.POST.get('po_pk')
            PurchaseOrderLine.objects.filter(purchase_order_id=po_pk).delete()
            PurchaseOrder.objects.filter(pk=po_pk, status='draft').delete()
            messages.success(request, _("🗑️ Кошик очищено."))

        elif action == 'bulk_delete':
            line_pks = request.POST.getlist('line_pks')
            if line_pks:
                affected_po_pks = list(
                    PurchaseOrderLine.objects.filter(pk__in=line_pks)
                    .values_list('purchase_order_id', flat=True).distinct()
                )
                PurchaseOrderLine.objects.filter(pk__in=line_pks).delete()
                for po in PurchaseOrder.objects.filter(pk__in=affected_po_pks, status='draft'):
                    if not po.lines.exists():
                        po.delete()
                messages.success(request, _(f"🗑️ Видалено {len(line_pks)} позицій."))

        elif action == 'bulk_set_qty':
            line_pks = request.POST.getlist('line_pks')
            try:
                qty = Decimal(str(request.POST.get('qty', '0')))
                if qty > 0 and line_pks:
                    PurchaseOrderLine.objects.filter(pk__in=line_pks).update(qty_ordered=qty)
                    messages.success(request, _(f"✅ Кількість {qty:g} встановлено для {len(line_pks)} позицій."))
            except Exception:
                pass

        elif action == 'bulk_assign_supplier':
            line_pks = request.POST.getlist('line_pks')
            supplier_pk = request.POST.get('supplier_pk') or ''
            if line_pks:
                sid = int(supplier_pk) if supplier_pk.strip() else None
                target_po = PurchaseOrder.objects.filter(status='draft', supplier_id=sid).first()
                if not target_po:
                    target_po = PurchaseOrder.objects.create(
                        supplier_id=sid,
                        status='draft',
                        order_date=timezone.now().date(),
                        notes="Кошик замовлень",
                    )
                moved = 0
                for line in PurchaseOrderLine.objects.filter(pk__in=line_pks).select_related('product'):
                    if line.purchase_order_id == target_po.pk:
                        continue
                    existing = target_po.lines.filter(product_id=line.product_id).first()
                    if existing:
                        existing.qty_ordered += line.qty_ordered
                        existing.save(update_fields=['qty_ordered'])
                        line.delete()
                    else:
                        line.purchase_order = target_po
                        line.save(update_fields=['purchase_order'])
                    moved += 1
                for po in PurchaseOrder.objects.filter(status='draft').exclude(pk=target_po.pk):
                    if not po.lines.exists():
                        po.delete()
                sup_name = target_po.supplier.name if target_po.supplier_id else '—'
                messages.success(request, _(f"✅ Переміщено {moved} позицій до «{sup_name}»."))

        return redirect(reverse('admin:inventory_reorderproxy_cart'))

    # Keys from tech_attributes that are internal/non-display (skipped in email columns)
    # Regex for cable SKU: CA-{end1}-MC{thickness}-{length_mm}-{end2}
    _CABLE_SKU_RE = re.compile(
        r'^CA-(?P<end1>[^-]+)-MC(?P<thick>[0-9.]+)-(?P<len>[0-9]+)-(?P<end2>[^-]+)$',
        re.IGNORECASE,
    )

    _RFQ_ATTR_SKIP = frozenset({
        'datasheetUrl', 'packaging', 'productLifecycleStatus',
        'productLifecycleStatusCode', 'ean', 'manufacturerPartNumber',
        'marketPlaceStatus', 'exportControlClassNumber', 'unitPrice',
        'minimumOrderQuantity', 'factoryStockAvailable', 'tariffDescription',
    })

    # Human-friendly short column headers for common DigiKey attribute keys
    _RFQ_ATTR_LABELS = {
        'Cable Length':           'Length',
        'Cable Diameter':         'Thickness',
        'Cable Assembly':         'Assembly',
        'Cable Type':             'Cable Type',
        'Connector 1 Type':       'End 1',
        'Connector 2 Type':       'End 2',
        'Connector Type':         'Connector',
        'Contact Finish':         'Finish',
        'Color':                  'Color',
        'Frequency':              'Freq.',
        'Frequency Range':        'Freq. Range',
        'Center Frequency':       'Ctr Freq.',
        'Bandwidth':              'BW',
        'Filter Type':            'Filter Type',
        'Ripple':                 'Ripple',
        'Insertion Loss':         'Ins. Loss',
        'Antenna Type':           'Ant. Type',
        'Gain':                   'Gain',
        'VSWR':                   'VSWR',
        'Mounting Type':          'Mount',
        'Package / Case':         'Package',
        'Size / Dimension':       'Size',
        'Height - Max':           'Height',
        'Number of Positions':    'Positions',
        'Shield Type':            'Shield',
        'Features':               'Features',
        'Impedance':              'Impedance',
    }

    @staticmethod
    def _parse_cable_sku(sku, regex):
        m = regex.match(sku or '')
        if not m:
            return None
        return {
            'end1': m.group('end1').upper(),
            'end2': m.group('end2').upper(),
            'thick': m.group('thick'),
            'length_mm': int(m.group('len')),
        }

    @staticmethod
    def _make_table(header, rows):
        if not rows:
            return '(no items)'
        col_widths = [max(len(header[c]), max(len(r[c]) for r in rows))
                      for c in range(len(header))]
        sep = '+' + '+'.join('-' * (w + 2) for w in col_widths) + '+'

        def _row_str(cells):
            return '|' + '|'.join(f' {c:<{col_widths[i]}} ' for i, c in enumerate(cells)) + '|'

        lines = [sep, _row_str(header), sep]
        for row in rows:
            lines.append(_row_str(row))
        lines.append(sep)
        return '\n'.join(lines)

    @staticmethod
    def _make_html_table(header, rows):
        """Return a styled HTML table suitable for email."""
        if not rows:
            return ''
        cell_style = (
            'border:1px solid #bdc3c7;padding:6px 10px;'
            'font-family:Arial,sans-serif;font-size:13px;'
            'white-space:nowrap;color:#222'
        )
        th_style = (
            'border:1px solid #bdc3c7;padding:6px 10px;'
            'font-family:Arial,sans-serif;font-size:13px;'
            'background:#2d6fa6;color:#fff;font-weight:600;'
            'white-space:nowrap'
        )
        ths = ''.join(f'<th style="{th_style}">{h}</th>' for h in header)
        trs = ''
        for i, row in enumerate(rows):
            bg = '#f0f4f8' if i % 2 == 0 else '#ffffff'
            tds = ''.join(
                f'<td style="{cell_style};background:{bg}">{c}</td>'
                for c in row
            )
            trs += f'<tr>{tds}</tr>'
        return (
            f'<table style="border-collapse:collapse;margin:8px 0">'
            f'<thead><tr>{ths}</tr></thead>'
            f'<tbody>{trs}</tbody>'
            f'</table>'
        )

    def cart_email_view(self, request):
        """GET/POST: generate RFQ email text for a draft PO."""
        from django.http import JsonResponse

        po_pk = request.GET.get('po') or request.POST.get('po')
        try:
            po = PurchaseOrder.objects.prefetch_related('lines__product').select_related('supplier').get(
                pk=po_pk, status='draft',
            )
        except PurchaseOrder.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'PO not found'}, status=404)

        s = InventorySettings.get()
        lines = [l for l in po.lines.all() if l.product_id]
        supplier = po.supplier if po.supplier_id else None

        # ── Find best matching RFQ email template ─────────────────────────────
        # 1. Collect category slugs of products in this PO
        cat_slugs = set()
        has_cable_sku = False
        for line in lines:
            cat = (line.product.category or '').strip()
            if cat:
                cat_slugs.add(cat)
            if self._CABLE_SKU_RE.match(line.product.sku or ''):
                has_cable_sku = True

        # 2. Try template matching any product category slug
        tmpl = None
        if cat_slugs:
            tmpl = (RFQEmailTemplate.objects
                    .filter(category__slug__in=cat_slugs)
                    .select_related('category')
                    .first())

        # 2b. If category slug didn't match but cable SKUs detected → use cable template
        if tmpl is None and has_cable_sku:
            tmpl = (RFQEmailTemplate.objects
                    .filter(use_cable_columns=True)
                    .select_related('category')
                    .first())

        # 3. Fall back to default template (category=None)
        if tmpl is None:
            tmpl = RFQEmailTemplate.objects.filter(category__isnull=True).first()

        # ── Resolve template fields ───────────────────────────────────────────
        contact = (supplier.contact_person or '').strip() if supplier else ''

        if tmpl:
            subject_text = tmpl.subject
            if contact:
                greeting = tmpl.greeting.replace('{contact_person}', contact)
            else:
                greeting = (tmpl.greeting
                            .replace(', {contact_person}', '')
                            .replace('{contact_person}', 'Sir/Madam'))
            intro_text = tmpl.intro
            signature_text = tmpl.signature
            footer_note = tmpl.footer_note
            use_cable = tmpl.use_cable_columns
        else:
            # Legacy fallback — use InventorySettings fields
            subject_text = s.rfq_email_subject
            greeting = f"Hi {contact}," if contact else s.rfq_email_greeting
            intro_text = "I have a new urgent RFQ:"
            signature_text = s.rfq_email_signature
            footer_note = ("Please note that the cable length L is measured "
                           "between the centers of the connectors.")
            use_cable = True

        # ── Detect cable lines ────────────────────────────────────────────────
        cable_lines = []
        other_lines = []
        for line in lines:
            parsed = self._parse_cable_sku(line.product.sku, self._CABLE_SKU_RE)
            if parsed is not None and use_cable:
                cable_lines.append((line, parsed))
            else:
                other_lines.append(line)

        parts = []
        html_parts = []  # parallel HTML table parts for rich email

        # ── Cable table ───────────────────────────────────────────────────────
        if cable_lines:
            cable_header = ['Item No.', 'Cable length', 'Cable thickness',
                            '1st cable end', '2nd cable end', 'Color', 'Quantity, pcs']
            cable_rows = []
            for i, (line, parsed) in enumerate(cable_lines, 1):
                attrs = line.product.tech_attributes or {}
                color = attrs.get('Color') or 'Black'
                cable_rows.append([
                    str(i),
                    f"{parsed['length_mm']} mm",
                    f"{parsed['thick']} mm",
                    parsed['end1'],
                    parsed['end2'],
                    color,
                    str(int(line.qty_ordered)),
                ])
            parts.append(self._make_table(cable_header, cable_rows))
            html_parts.append(self._make_html_table(cable_header, cable_rows))
            if footer_note:
                parts.append(footer_note)
                html_parts.append(f'<p style="font-family:Arial,sans-serif;font-size:13px;color:#444">{footer_note}</p>')

        # ── Non-cable table ───────────────────────────────────────────────────
        if other_lines:
            # Collect dynamic attribute columns from tech_attributes
            attr_keys = []
            if s.rfq_show_cable_params:
                seen: dict = {}
                for line in other_lines:
                    for k in (line.product.tech_attributes or {}):
                        if k not in seen and k not in self._RFQ_ATTR_SKIP and not k.isdigit():
                            seen[k] = True
                            attr_keys.append(k)

            header = []
            if s.rfq_show_item_no:
                header.append('No.')
            if s.rfq_show_sku:
                header.append('SKU / Art.-Nr.')
            header.append('Bezeichnung / Description')
            for k in attr_keys:
                header.append(self._RFQ_ATTR_LABELS.get(k, k))
            header.append('Menge / Qty')

            offset = len(cable_lines) + 1
            rows = []
            for i, line in enumerate(other_lines, offset):
                p = line.product
                attrs = p.tech_attributes or {}
                cols = []
                if s.rfq_show_item_no:
                    cols.append(str(i))
                if s.rfq_show_sku:
                    cols.append(p.sku)
                cols.append(p.name or p.sku)
                for k in attr_keys:
                    cols.append(str(attrs.get(k, '')))
                cols.append(str(int(line.qty_ordered)))
                rows.append(cols)
            parts.append(self._make_table(header, rows))
            html_parts.append(self._make_html_table(header, rows))

        table_block = '\n\n'.join(parts) if parts else '(no items)'
        html_table_block = ''.join(html_parts)  # ready-made HTML tables for send view

        body = (
            f"{greeting}\n\n"
            f"{intro_text}\n\n"
            f"{table_block}\n\n"
            f"{signature_text}"
        )

        # ── Diagram image (base64) ────────────────────────────────────────────
        import base64
        image_b64 = ''
        if tmpl and tmpl.diagram:
            try:
                with open(tmpl.diagram.path, 'rb') as f:
                    raw = f.read()
                ext = tmpl.diagram.name.rsplit('.', 1)[-1].lower()
                mime = 'image/jpeg' if ext in ('jpg', 'jpeg') else 'image/png'
                image_b64 = f'data:{mime};base64,{base64.b64encode(raw).decode()}'
            except Exception:
                pass
        elif cable_lines:
            from django.conf import settings as django_settings
            for candidate in [
                os.path.join(django_settings.BASE_DIR, 'static', 'images', 'cable_diagram.png'),
                os.path.join(django_settings.BASE_DIR, 'static', 'images', 'cable_diagram.jpg'),
            ]:
                if os.path.isfile(candidate):
                    ext = os.path.splitext(candidate)[1].lstrip('.').lower()
                    mime = 'image/jpeg' if ext in ('jpg', 'jpeg') else 'image/png'
                    with open(candidate, 'rb') as f:
                        image_b64 = f'data:{mime};base64,{base64.b64encode(f.read()).decode()}'
                    break

        supplier_email = (supplier.email if supplier else '') or ''

        diagram_in_body = tmpl.diagram_in_body if tmpl and tmpl.diagram else True

        return JsonResponse({
            'ok': True,
            'to': supplier_email,
            'subject': subject_text,
            'body': body,
            'signature': signature_text,
            'image_b64': image_b64,
            'diagram_in_body': diagram_in_body,
            'html_table': html_table_block,
        })

    def cart_send_email_view(self, request):
        """POST: send RFQ email via SMTP (NotificationSettings)."""
        from django.http import JsonResponse
        import json as _json
        if request.method != 'POST':
            return JsonResponse({'ok': False, 'error': 'POST required'}, status=405)
        try:
            data = _json.loads(request.body or b'{}')
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)

        to_addr         = (data.get('to') or '').strip()
        subject         = (data.get('subject') or '').strip()
        body_text       = (data.get('body') or '').strip()
        signature_text  = (data.get('signature') or '').strip()
        image_b64       = (data.get('image_b64') or '').strip()
        diagram_in_body = bool(data.get('diagram_in_body', True))
        html_table      = (data.get('html_table') or '').strip()

        if not to_addr:
            return JsonResponse({'ok': False, 'error': 'Не вказано адресу отримувача'})
        if not body_text:
            return JsonResponse({'ok': False, 'error': 'Тіло листа порожнє'})

        try:
            from config.models import NotificationSettings as _NS
            ns = _NS.get()
            if not ns.email_host_user:
                return JsonResponse({'ok': False, 'error': 'SMTP не налаштований — заповніть Налаштування повідомлень'})

            from django.core.mail import get_connection, EmailMultiAlternatives
            conn = get_connection(
                backend='core.smtp_utf8.EmailBackend',
                host=ns.email_host,
                port=ns.email_port,
                username=ns.email_host_user,
                password=ns.email_host_password,
                use_tls=ns.email_use_tls,
                use_ssl=ns.email_use_ssl,
                fail_silently=False,
            )
            from_email = (ns.email_from or ns.email_host_user).strip()

            # Build HTML body: split at signature to insert image before it
            pre_style = (
                'font-family:monospace;font-size:13px;white-space:pre-wrap;'
                'line-height:1.5;color:#222'
            )
            img_html = ''
            if image_b64 and diagram_in_body:
                img_html = (
                    f'<div style="margin:16px 0">'
                    f'<img src="{image_b64}" alt="Cable diagram" '
                    f'style="max-width:480px;border-radius:4px">'
                    f'</div>'
                )

            # Build HTML body: if we have an HTML table, replace the ASCII table block
            # with proper HTML, keeping greeting/intro/signature as <pre> blocks
            if html_table and signature_text and body_text.endswith(signature_text):
                body_pre = body_text[: -len(signature_text)].rstrip('\n')
                # Split off greeting+intro (everything before the first '+---') from body_pre
                table_sep = '+'
                table_start = body_pre.find('\n' + table_sep)
                if table_start != -1:
                    pre_part = body_pre[:table_start].strip()
                    html_body = (
                        f'<pre style="{pre_style}">{pre_part}</pre>'
                        + html_table
                        + img_html
                        + f'<pre style="{pre_style}">{signature_text}</pre>'
                    )
                else:
                    html_body = (
                        f'<pre style="{pre_style}">{body_pre}</pre>'
                        + html_table
                        + img_html
                        + f'<pre style="{pre_style}">{signature_text}</pre>'
                    )
            elif signature_text and body_text.endswith(signature_text):
                body_pre = body_text[: -len(signature_text)].rstrip('\n')
                html_body = (
                    f'<pre style="{pre_style}">{body_pre}</pre>'
                    + img_html
                    + f'<pre style="{pre_style}">{signature_text}</pre>'
                )
            else:
                html_body = f'<pre style="{pre_style}">{body_text}</pre>' + img_html

            msg = EmailMultiAlternatives(
                subject=subject or 'Order Request',
                body=body_text,
                from_email=from_email,
                to=[a.strip() for a in to_addr.split(',') if a.strip()],
                connection=conn,
            )
            msg.attach_alternative(html_body, 'text/html')
            msg.send()
        except Exception as exc:
            return JsonResponse({'ok': False, 'error': str(exc)})

        return JsonResponse({'ok': True})

    def cart_count_view(self, request):
        """GET: return JSON with cart item count (for persistent header badge)."""
        from django.http import JsonResponse
        count = PurchaseOrderLine.objects.filter(purchase_order__status='draft').count()
        return JsonResponse({'count': count})

    def cart_add_one_view(self, request):
        """POST: add a single product to the draft cart with specified qty."""
        from django.http import JsonResponse
        if request.method != 'POST':
            return JsonResponse({'ok': False, 'error': 'POST required'}, status=405)
        try:
            product_pk = int(request.POST.get('product_pk', 0))
            qty = Decimal(str(request.POST.get('qty', '1')))
            if qty <= 0:
                raise ValueError('qty must be > 0')
        except (ValueError, Exception) as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=400)

        product = get_object_or_404(Product, pk=product_pk)

        po = PurchaseOrder.objects.filter(status='draft').order_by('pk').first()
        if not po:
            po = PurchaseOrder.objects.create(
                supplier=Supplier.objects.first(),
                status='draft',
                order_date=timezone.now().date(),
                notes="Кошик замовлень",
            )

        line, created = PurchaseOrderLine.objects.get_or_create(
            purchase_order=po,
            product=product,
            defaults={
                'qty_ordered': qty,
                'description': product.sku,
                'unit_price': product.purchase_price,
            },
        )
        if not created:
            line.qty_ordered += qty
            line.save(update_fields=['qty_ordered'])

        in_cart = int(
            PurchaseOrderLine.objects.filter(
                product=product, purchase_order__status='draft'
            ).aggregate(t=Sum('qty_ordered'))['t'] or 0
        )
        cart_total = PurchaseOrderLine.objects.filter(purchase_order__status='draft').count()
        return JsonResponse({'ok': True, 'in_cart': in_cart, 'cart_total': cart_total})


# ── Стандартні admin класи (без змін) ─────────────────────────────────────────

_CATEGORY_TIPS = {
    "slug": (
        "Код (slug) — внутрішній ідентифікатор категорії",
        "Це короткий технічний код, який система зберігає\n"
        "всередині кожного товару замість повної назви.\n\n"
        "Правила:\n"
        "• тільки латинські літери та цифри\n"
        "• замість пробілу — підкреслення _\n"
        "• Приклади: antenna, cable, rf_filter\n\n"
        "Структуру бази даних НЕ змінює — це просто\n"
        "текстове значення, яке зберігається в товарах.\n\n"
        "❗ Якщо після збереження категорії ви вирішите\n"
        "змінити цей код — товари що вже мають старий код\n"
        "перестануть відображатися в цій категорії.\n"
        "Назву і колір змінювати можна вільно."
    ),
    "name": (
        "Назва — відображається в інтерфейсі",
        "Це те, що бачать користувачі в списках та фільтрах.\n"
        "Можна писати будь-якою мовою, з пробілами.\n\n"
        "Змінювати можна вільно — на базу даних не впливає."
    ),
    "icon": (
        "Значок бейджу — емодзі перед назвою",
        "Показується перед назвою категорії в списках,\n"
        "фільтрах і виборі категорії: «📡 Антени».\n\n"
        "Клікніть значок у палітрі або впишіть свій емодзі\n"
        "(Win + . — усі емодзі Windows).\n"
        "«✕ Без значка» — лише назва.\n\n"
        "Змінювати можна вільно — лише зовнішній вигляд."
    ),
    "color": (
        "Колір бейджу (мітки) у форматі HEX",
        "Визначає колір кольорової мітки категорії.\n"
        "Клікніть колір у палітрі або «🎨 Свій колір…».\n"
        "Колір тексту (білий чи чорний) Minerva вибирає сама.\n\n"
        "Формат: # і 6 символів (цифри 0-9 та літери a-f)\n"
        "Приклади:\n"
        "• #e91e63 — рожевий\n"
        "• #2196f3 — синій\n"
        "• #4caf50 — зелений\n"
        "• #607d8b — сірий\n\n"
        "Змінювати можна вільно — лише зовнішній вигляд."
    ),
    "order": (
        "Порядок відображення в списках та дропдаунах",
        "Менше число — вище в списку.\n\n"
        "Приклади: 1, 2, 3 … або 10, 20, 30\n"
        "(числа з запасом зручніші — легше вставити між ними).\n\n"
        "Змінювати можна вільно — на дані не впливає."
    ),
}


def _mtip(field_key, tips_dict):
    """Повертає mark_safe рядок з tooltip-іконкою (?) для поля."""
    title, body = tips_dict.get(field_key, ("", ""))
    body_html = body.replace("\n", "<br>")
    return mark_safe(
        f'<i class="mtip" aria-label="{title}">'
        f'?<span class="mtip-body"><b>{title}</b><br>{body_html}</span>'
        f'</i>'
    )


@admin.register(ProductCategory)
class ProductCategoryAdmin(admin.ModelAdmin):
    form = ProductCategoryAdminForm            # палітри значка й кольору (admin_category.py)
    change_form_template = "admin/inventory/productcategory/change_form.html"
    list_display       = ("order", "slug", "name", "color_badge", "customs_hs_code", "customs_description_de", "customs_country_of_origin")
    list_display_links = ("slug",)
    list_editable      = ("order",)
    search_fields      = ("slug", "name")
    ordering           = ("order", "name")
    readonly_fields    = ("badge_preview",)

    fieldsets = (
        ("🏷️ Категорія", {
            "fields": (("slug", "name"), "badge_preview", "icon", "color", "order"),
        }),
        ("🛃 Митне оформлення (CN23)", {
            "fields": (("customs_hs_code", "customs_country_of_origin"), "customs_description_de"),
            "description": "Використовується в CN23 для всіх товарів категорії. "
                           "Власні значення товару мають пріоритет над значеннями категорії.",
        }),
    )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        for field_key in ("slug", "name", "icon", "color", "order"):
            if field_key in form.base_fields:
                form.base_fields[field_key].help_text = _mtip(field_key, _CATEGORY_TIPS)
        return form

    @admin.display(description=_("Як виглядатиме"))
    def badge_preview(self, obj):
        from .admin_category import preview
        return preview(obj)

    @admin.display(description=_("Вигляд бейджу"), ordering="name")
    def color_badge(self, obj):
        return obj.badge_html


@admin.register(ProductAlias)
class ProductAliasAdmin(admin.ModelAdmin):
    list_display  = ("alias", "product")
    search_fields = ("alias", "product__sku")


@admin.register(Location)
class LocationAdmin(admin.ModelAdmin):
    # код сам з назви, значок і колір мітки — admin_locations.LocationAdminForm, location_look
    form = LocationAdminForm
    change_form_template = "admin/inventory/location/change_form.html"
    list_display  = ("code_badge", "name", "type_col", "stock_col", "is_active")
    list_display_links = ("code_badge", "name")
    list_filter   = ("location_type", "is_active")
    search_fields = ("code", "name")
    readonly_fields = ("stock_col",)
    fieldsets = (
        (None, {"fields": ("name", "code", "location_type", "is_active", "stock_col")}),
        ("🎨 Мітка складу в списках", {
            "fields": ("icon", "color"),
            "description": "Значок і колір, з якими склад видно в рухах складу, картці товару, «🔀 Перемістити», "
                           "BOM. Порожньо — як у типу складу: 🏭 готова продукція, 🔧 компоненти, 🟩 плати, "
                           "📦 інше.",
        }),
    )

    @admin.display(description="Код", ordering="code")
    def code_badge(self, obj):
        from .location_look import badge
        return badge(obj)

    @admin.display(description="Тип складу", ordering="location_type")
    def type_col(self, obj):
        from .location_look import TYPE_LOOK
        icon, _c = TYPE_LOOK.get(obj.location_type, TYPE_LOOK["other"])
        label = obj.get_location_type_display()
        return label if label.endswith(icon) else f"{label} {icon}"

    def changelist_view(self, request, extra_context=None):
        self._totals = None          # підсумки — раз на сторінку списку (admin_locations.location_totals)
        return super().changelist_view(request, extra_context)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        from .admin_locations import type_looks
        from .location_look import TRANSLIT, CODE_MAX
        self._totals = None          # картка — свіжі підсумки, не з попереднього списку
        extra_context = {**(extra_context or {}),
                         "loc_look": {"types": type_looks(), "translit": TRANSLIT, "max": CODE_MAX}}
        return super().changeform_view(request, object_id, form_url, extra_context)

    @admin.display(description="📦 На складі")
    def stock_col(self, obj):
        """Скільки товарів і одиниць лежить на складі → сторінка «що на ньому лежить»."""
        from .admin_locations import location_totals, totals_html
        if obj is None or not obj.pk:
            return "—"
        if getattr(self, "_totals", None) is None:
            self._totals = location_totals()
        return totals_html(obj, self._totals)

    def get_urls(self):
        from django.urls import path
        return [path("<int:pk>/stock/", self.admin_site.admin_view(self._stock_view),
                     name="inventory_location_stock")] + super().get_urls()

    def _stock_view(self, request, pk):
        from .admin_locations import location_stock_view
        return location_stock_view(self, request, pk)


@admin.register(InventoryTransaction)
class InventoryTransactionAdmin(AuditableMixin, admin.ModelAdmin):
    form = InventoryTransactionForm   # знак qty за типом руху (Outgoing / Резерв — мінус, Incoming — плюс)
    list_display  = ("date_col", "tx_type_badge", "product_link", "qty_col",
                     "balance_col", "ref_doc_link", "location_col", "performer_col")
    search_fields = ("product__sku", "ref_doc", "external_key")
    list_filter   = ("tx_type", "location__code", "product__category")
    date_hierarchy = "created_at"
    autocomplete_fields = ("product", "location")
    # усі змінюють рухи складу (queryset.update) — лише з правом змінювати (permissions=["change"] біля кожної):
    # хто склад лише переглядає (бухгалтер), їх не бачить і не запустить
    actions = [
        "mark_as_reserved",
        "release_reservations",
        "mark_as_incoming",
        "mark_as_adjustment",
        "fix_outgoing_sign",
    ]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        """Розумна фільтрація локацій залежно від типу товару."""
        if db_field.name == "location":
            product_id = request.GET.get('product_id')
            if product_id:
                try:
                    product = Product.objects.get(pk=product_id)
                    if product.kind == Product.Kind.COMPONENT:
                        kwargs['queryset'] = Location.objects.filter(
                            location_type__in=[
                                Location.LocationType.COMPONENTS,
                                *Location.MIXED_TYPES
                            ],
                            is_active=True,
                        ).order_by('location_type', 'code')
                    elif product.kind == Product.Kind.FINISHED:
                        kwargs['queryset'] = Location.objects.filter(
                            location_type__in=[
                                Location.LocationType.FINISHED,
                                *Location.MIXED_TYPES
                            ],
                            is_active=True,
                        ).order_by('location_type', 'code')
                except Product.DoesNotExist:
                    pass
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.action(description=_("🔒 Змінити тип → Резерв"), permissions=["change"])
    def mark_as_reserved(self, request, queryset):
        from django.db.models import F
        from django.db.models.functions import Abs
        updated = queryset.update(tx_type=InventoryTransaction.TxType.RESERVED, qty=-Abs(F("qty")))
        self.message_user(request,
                          _("Змінено %(n)d транзакцій → Резерв.") % {"n": updated},
                          messages.SUCCESS if updated else messages.WARNING)

    @admin.action(description=_("🔓 Змінити тип → Списання (Outgoing)"), permissions=["change"])
    def release_reservations(self, request, queryset):
        from django.db.models import F
        from django.db.models.functions import Abs
        updated = queryset.update(tx_type=InventoryTransaction.TxType.OUTGOING, qty=-Abs(F("qty")))
        self.message_user(request,
                          _("Змінено %(n)d транзакцій → Списання.") % {"n": updated},
                          messages.SUCCESS if updated else messages.WARNING)

    @admin.action(description=_("▲ Змінити тип → Прихід (Incoming)"), permissions=["change"])
    def mark_as_incoming(self, request, queryset):
        from django.db.models import F
        from django.db.models.functions import Abs
        updated = queryset.update(tx_type=InventoryTransaction.TxType.INCOMING, qty=Abs(F("qty")))
        self.message_user(request,
                          _("Змінено %(n)d транзакцій → Прихід.") % {"n": updated},
                          messages.SUCCESS if updated else messages.WARNING)

    @admin.action(description=_("⇄ Змінити тип → Коригування (Adjustment)"), permissions=["change"])
    def mark_as_adjustment(self, request, queryset):
        updated = queryset.update(tx_type=InventoryTransaction.TxType.ADJUSTMENT)
        self.message_user(request,
                          _("Змінено %(n)d транзакцій → Коригування.") % {"n": updated},
                          messages.SUCCESS if updated else messages.WARNING)

    @admin.action(description=_("🔧 Виправити знак qty для Outgoing з позитивним qty (пошкоджені дані)"),
                  permissions=["change"])
    def fix_outgoing_sign(self, request, queryset):
        from django.db.models import F
        corrupted = queryset.filter(
            tx_type=InventoryTransaction.TxType.OUTGOING,
            qty__gt=0,
        )
        count = corrupted.count()
        if count == 0:
            self.message_user(request,
                              _("Не знайдено пошкоджених рядків (Outgoing з qty > 0)."),
                              messages.WARNING)
            return
        corrupted.update(qty=F('qty') * -1)
        self.message_user(request,
                          _("Виправлено %(n)d транзакцій: qty змінено на від'ємне значення.") % {"n": count},
                          messages.SUCCESS)

    _TX_META = {
        'Incoming':   ('▲', 'var(--ok,#3fb950)',  'rgba(63,185,80,.13)',   _('Прихід')),
        'Outgoing':   ('▼', 'var(--err,#f85149)', 'rgba(248,81,73,.13)',   _('Відвантаження')),
        'Adjustment': ('⇄', '#78909c',            'rgba(120,144,156,.13)', _('Коригування')),
        'Reserved':   ('🔒', '#FFB300',           'rgba(255,179,0,.13)',   _('Резерв')),
    }

    @admin.display(description=_("Дата"), ordering="tx_date")
    def date_col(self, obj):
        from django.utils.formats import date_format
        d = obj.tx_date
        if not d:
            return '—'
        return format_html(
            '<span style="font-size:12px;white-space:nowrap;color:var(--text)">{}</span>',
            date_format(d, 'd.m.Y'),
        )

    @admin.display(description=_("Тип"), ordering="tx_type")
    def tx_type_badge(self, obj):
        icon, color, bg, label = self._TX_META.get(obj.tx_type, ('•', 'var(--text-dim)', 'transparent', obj.tx_type))
        return format_html(
            '<span style="display:inline-flex;align-items:center;gap:5px;'
            'padding:3px 9px;border-radius:12px;font-size:11px;font-weight:700;white-space:nowrap;'
            'background:{};color:{}">{} {}</span>',
            bg, color, icon, label,
        )

    @admin.display(description=_("К-сть"), ordering="qty")
    def qty_col(self, obj):
        try:
            q = Decimal(str(obj.qty))
        except Exception:
            return obj.qty
        n = int(q) if q == int(q) else float(q)
        is_reserved = obj.tx_type == InventoryTransaction.TxType.RESERVED
        is_incoming = obj.tx_type == InventoryTransaction.TxType.INCOMING
        if is_reserved:
            sign, color = '−', '#FFB300'
        elif is_incoming:
            sign, color = '+', 'var(--ok,#3fb950)'
        else:
            sign, color = ('−' if q < 0 else '+'), ('var(--err,#f85149)' if q < 0 else 'var(--ok,#3fb950)')
        return format_html(
            '<span style="font-family:monospace;font-weight:700;font-size:13px;color:{}">{}{}</span>',
            color, sign, abs(n),
        )

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        try:
            initial.setdefault('performed_by', request.user.pk)
            initial.setdefault('external_key', f'manual:{uuid.uuid4()}')
            initial.setdefault('tx_date', timezone.now())
            product_pk = request.GET.get('product') or initial.get('product')
            if product_pk:
                last_tx = (
                    InventoryTransaction.objects
                    .filter(product_id=product_pk)
                    .order_by('-id')
                    .values('location_id')
                    .first()
                )
                if last_tx and last_tx['location_id']:
                    initial.setdefault('location', last_tx['location_id'])
            if 'location' not in initial:
                first_loc = Location.objects.values_list('pk', flat=True).first()
                if first_loc:
                    initial['location'] = first_loc
        except Exception:
            pass
        return initial

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj))
        for f in ('performed_by', 'external_key'):
            if f not in ro:
                ro.append(f)
        return ro

    def add_view(self, request, form_url='', extra_context=None):
        product_pk = request.GET.get('product')
        if product_pk:
            try:
                product = Product.objects.get(pk=product_pk)
                url = reverse('admin:inventory_product_set_stock', args=[product_pk])
                messages.info(request, format_html(
                    '⚡ Швидка дія: <a href="{}" style="font-weight:bold">'
                    '📦 Встановити поточний залишок для {}</a>',
                    url, product.sku,
                ))
            except Exception:
                pass
        return super().add_view(request, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.performed_by = request.user
        if not getattr(obj, "external_key", None):
            obj.external_key = f"manual:{uuid.uuid4()}"
        super().save_model(request, obj, form, change)

    def changelist_view(self, request, extra_context=None):
        self._ref_link_cache = None
        return super().changelist_view(request, extra_context)

    @admin.display(description=_("📄 Документ"), ordering="ref_doc")
    def ref_doc_link(self, obj):
        ref = obj.ref_doc
        if not ref:
            return '—'

        if self._ref_link_cache is None:
            from sales.models import SalesOrder
            so_map = {
                f"SO-{o.source}:{o.order_number}": o.pk
                for o in SalesOrder.objects.only('pk', 'source', 'order_number')
            }
            po_map = {
                f"PO-{o.code}": o.pk
                for o in PurchaseOrder.objects.filter(code__isnull=False).only('pk', 'code')
            }
            self._ref_link_cache = {'so': so_map, 'po': po_map}

        if ref.startswith('SO-') and ref in self._ref_link_cache['so']:
            pk = self._ref_link_cache['so'][ref]
            url = reverse('admin:sales_salesorder_change', args=[pk])
            return format_html(
                '<a href="{}" style="color:var(--link-fg);font-size:11px">{}</a>',
                url, ref[3:],
            )

        if ref.startswith('PO-') and ref in self._ref_link_cache['po']:
            pk = self._ref_link_cache['po'][ref]
            url = reverse('admin:inventory_purchaseorder_change', args=[pk])
            return format_html(
                '<a href="{}" style="color:var(--link-fg);font-size:11px">{}</a>',
                url, ref[3:],
            )

        return format_html('<span style="font-size:11px;opacity:.75">{}</span>', ref)

    def get_queryset(self, request):
        from django.db.models import Case, When, Value, DecimalField as _DF
        return (
            super().get_queryset(request)
            .select_related('product', 'performed_by', 'location')
            .annotate(running_balance=Window(
                expression=Sum(Case(
                    When(tx_type=InventoryTransaction.TxType.RESERVED,
                         then=Value(Decimal('0'))),
                    default='qty',
                    output_field=_DF(max_digits=18, decimal_places=3),
                )),
                partition_by=['product_id'],
                order_by=['tx_date', 'pk'],
            ))
        )

    @admin.display(description=_("Залишок після"))
    def balance_col(self, obj):
        val = getattr(obj, 'running_balance', None)
        if val is None:
            return '—'
        n = int(val)
        color = 'var(--ok,#3fb950)' if n > 0 else ('var(--err,#f85149)' if n < 0 else 'var(--text-dim)')
        balance_html = format_html(
            '<span style="font-weight:700;color:{};font-family:monospace">{}</span>',
            color, n,
        )
        if obj.tx_type == InventoryTransaction.TxType.RESERVED:
            try:
                r = int(abs(Decimal(str(obj.qty))))
            except Exception:
                r = 0
            return format_html(
                '{} <span style="font-size:10px;color:#FFB300;font-weight:600" '
                'title="Фізично не змінилось — товар зарезервований">🔒 −{}</span>',
                balance_html, r,
            )
        return balance_html

    @admin.display(description=_("Товар"))
    def product_link(self, obj):
        url = reverse("admin:inventory_product_change", args=[obj.product_id])
        return format_html(
            '<a href="{}" style="font-weight:600;color:var(--link-fg)">{}</a>',
            url, obj.product.sku,
        )

    @admin.display(description=_("Локація"), ordering="location__code")
    def location_col(self, obj):
        """Мітка складу «🟩 PCB» кольором складу (inventory/location_look.py)."""
        from .location_look import badge
        return badge(obj.location) if obj.location_id else "—"

    @admin.display(description=_("Виконавець"))
    def performer_col(self, obj):
        u = obj.performed_by
        if u:
            name = (f"{u.first_name} {u.last_name}".strip()) or u.username
            return format_html('<span style="color:#42a5f5;font-weight:600">👤 {}</span>', name)
        return format_html('<span style="color:var(--text-dim,#607d8b);font-size:11px">⚙️ {}</span>',
                           _("Система"))


class ProductComponentInline(admin.TabularInline):
    model = ProductComponent
    fk_name = "parent"
    extra = 0
    autocomplete_fields = ("component",)
    # 🔁 Заміна (група) + Черговість — компоненти, що замінюють один одного (stock.kit_slots)
    fields = ("component", "where", "qty_per", "alt_group", "alt_order", "optional", "note")
    readonly_fields = ("where",)
    verbose_name_plural = "Components (BOM)"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        ff = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "alt_group" and ff is not None:
            ff.widget.attrs.update({"placeholder": "напр. Кабель", "style": "width:9em", "list": "bom-alt-groups"})
        elif db_field.name == "alt_order" and ff is not None:
            ff.widget.attrs.update({"style": "width:4em", "min": "1"})
        return ff

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("component")

    @admin.display(description="📍 Звідки")
    def where(self, obj):
        """З якого складу піде компонент, коли продадуть виріб (stock.home_location — де його найбільше)."""
        from .admin_locations import where_html
        return where_html(obj.component if obj and obj.component_id else None)


class ProductPackagingInline(admin.TabularInline):
    model = ProductPackaging
    extra = 0
    fields = ('packaging', 'qty_per_box', 'estimated_weight_g', 'is_default', 'notes')
    verbose_name        = 'Рекомендована упаковка'
    verbose_name_plural = '📦 Рекомендована упаковка'


class ProductAdminForm(forms.ModelForm):
    """Форма товару + редагування базових цін (ступенів) з записом в історію."""
    base_prices_text = forms.CharField(
        label="Базові ціни (ступені)", required=False,
        widget=forms.Textarea(attrs={"rows": 7, "cols": 28, "style": "font-family:monospace"}),
        help_text="Перший ступінь — від 1 шт. Рядки без ціни не зберігаються. "
                  "(Без JavaScript — по рядку «кількість: ціна», напр. «10: 4.52».)",
    )
    base_currency = forms.RegexField(label="Валюта", regex=r"^[A-Za-z]{3}$", max_length=3, initial="EUR",
                                     widget=forms.TextInput(attrs={"size": 4}),
                                     error_messages={"invalid": "Код валюти з 3 літер, напр. EUR або USD"})
    base_note = forms.CharField(label="Примітка до зміни", required=False, max_length=200,
                                help_text="Необов'язково — потрапить в історію змін базових цін.")
    # «💱 Перевести» в редакторі цін пише сюди «USD>EUR:0.86:ЄЦБ на 30.10.2026» — курс іде в історію
    base_fx = forms.CharField(required=False, max_length=120, widget=forms.HiddenInput)

    class Meta:
        model = Product
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .services.base_prices import format_text
        inst = self.instance
        if inst and inst.pk:
            self.initial["base_prices_text"] = format_text(inst.base_prices)
            self.initial["base_currency"] = inst.base_price_currency
        if "shop_qty_choices" in self.fields:    # лот у магазинах: «1000; 5000; 10000» замість JSON
            from shop.admin_lots import ChoicesField
            old = self.fields["shop_qty_choices"]
            self.fields["shop_qty_choices"] = ChoicesField(label=old.label, help_text=old.help_text)

    def clean(self):
        data = super().clean()
        if "shop_min_qty" in self.fields and "shop_qty_step" in self.fields:
            from shop.admin_lots import clean_rule
            clean_rule(self, "shop_min_qty", "shop_qty_step")
        return data

    def clean_base_prices_text(self):
        from .services.base_prices import parse_text
        try:
            return parse_text(self.cleaned_data.get("base_prices_text", ""))
        except ValueError as e:
            raise forms.ValidationError(str(e))

    def clean_base_currency(self):
        return (self.cleaned_data.get("base_currency") or "EUR").upper()


class ProductShopFilter(admin.SimpleListFilter):
    """У якому інтернет-магазині товар."""
    title = "Магазин"
    parameter_name = "in_shop"

    def lookups(self, request, model_admin):
        from shop.models import Shop
        return [(str(s.pk), s.name) for s in Shop.objects.all()] + [("none", "Не в жодному магазині")]

    def queryset(self, request, qs):
        v = self.value()
        if v == "none":
            return qs.filter(shop_listings__isnull=True)
        if v:
            return qs.filter(shop_listings__shop_id=v).distinct()
        return qs


class BaseFromDigiKeyForm(forms.Form):
    refresh = forms.BooleanField(label="Спершу стягнути актуальні ціни офера з DigiKey API", required=False, initial=True)
    confirm = forms.BooleanField(label="Так, перезаписати базові ціни вибраних товарів цінами DigiKey", required=True,
                                 help_text="Поточні базові ціни збережуться в історії змін.")


class LifecycleForm(forms.Form):
    status = forms.ChoiceField(label="Статус", choices=Product.Lifecycle.choices, widget=forms.RadioSelect)
    set_successor = forms.BooleanField(label="Змінити рекомендовану заміну", required=False, initial=True)
    successor = forms.ModelChoiceField(label="Заміна (нова версія)", required=False,
                                       queryset=Product.objects.filter(is_active=True).order_by("sku"),
                                       help_text="Порожньо — без заміни")


class ProductCategoryForm(forms.Form):
    category = forms.ChoiceField(label="Нова категорія")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        known = category_badges.choices()   # [(код, «📡 Антени»)]
        slugs = {k for k, _ in known}
        used = (Product.objects.exclude(category__in=slugs).exclude(category="")
                .values_list("category", flat=True).distinct().order_by("category"))
        self.fields["category"].choices = [(k, f"{n} ({k})") for k, n in known] + \
                                          [(c, f"{c} (немає в довіднику)") for c in used]


@admin.register(Product)
class ProductAdmin(GroupedActionsMixin, ProjectsBlockMixin, AuditableMixin, admin.ModelAdmin):
    projects_block_kind = "product"            # «📁 Проєкти» (projects/panels.py)
    projects_block_after = "📦 Availability"
    change_list_template = "admin/inventory/product/change_list.html"
    list_display = (
        "sku", "media_col", "sku_short", "category_col", "shops_col", "kind", "bom_type", "is_active",
        "stock_qty", "location_col", "reserved_qty", "stock_badge", "incoming_qty", "buildable_qty",
        "reorder_badge", "label_btn", "set_stock_link",
    )
    search_fields = ("sku", "sku_short", "name")
    list_filter   = (("category", category_badges.CategoryValuesFilter), ProductShopFilter, thumbs.MediaFilter, "lifecycle_status", "kind", "bom_type",
                     "is_active", BaseCurrencyFilter,
                     param_filters.ParamFilter)   # параметри — останнім (решта фільтрів уже застосована)
    list_per_page = 50
    autocomplete_fields = ("successor",)
    form          = ProductAdminForm
    actions       = ["action_set_category", "action_set_lifecycle", "action_archive", "action_unarchive", "action_base_editor", "action_base_from_dk",
                     "action_base_to_home", "action_sale_price_from_base", "action_media_links", "action_shared_media",
                     "bulk_sync_digikey_attrs", "action_dk_prices", "action_dk_from_stock", "action_agent_task",
                     "action_publish_shop", "action_move_stock", "action_copy_product"]

    @admin.display(description=_("Категорія"), ordering="category")
    def category_col(self, obj):
        """Бейдж «📡 Антени» на кольорі категорії (inventory/category_badges.py)."""
        return category_badges.column(obj)

    @admin.display(description="⚖️ Вага з даташита")
    def weight_panel(self, obj):
        from .admin_weight import panel
        return panel(obj, self._weight_can_change)

    _weight_can_change = False

    def save_model(self, request, obj, form, change):
        changed = getattr(form, "changed_data", []) if form is not None else []
        if "net_weight_g" in changed and "net_weight_source" not in changed:
            obj.net_weight_source = "manual" if obj.net_weight_g else ""   # людина змінила вагу в картці
        super().save_model(request, obj, form, change)
        if request.POST.get("_ai_fill_job"):   # «🤖 AI: заповнити…» на «Додати» → історія цього товару
            from .services.ai_fill import link
            link(request.POST["_ai_fill_job"], request.user, product=obj)
        if form is not None and "base_prices_text" in getattr(form, "cleaned_data", {}):
            from .services.base_prices import set_base_prices
            d = form.cleaned_data
            from .services.base_prices import parse_fx
            if set_base_prices(obj, d["base_prices_text"], source="manual", user=request.user,
                               currency=d.get("base_currency"), note=d.get("base_note", ""),
                               details=parse_fx(d.get("base_fx", ""))):
                self.message_user(request, f"{obj.sku}: базові ціни змінено (записано в історію).")
        from .admin_prices import apply_shop_choices   # галочки «Базові ціни → магазин» (🏪 Інтернет-магазини)
        apply_shop_choices(request, obj)
        from bots.admin_prices import apply_after_save  # «Після «Зберегти» — одразу на DigiKey» (💲 DigiKey)
        apply_after_save(request, obj)

    @admin.action(description="💲 Ціни на DigiKey з Minerva (порівняти й оновити)…")
    def action_dk_prices(self, request, queryset):
        url = reverse("admin:bots_digikeypricerun_compare")
        return redirect(f"{url}?products=" + ",".join(str(pk) for pk in queryset.values_list("pk", flat=True)))

    @admin.action(description="🔷 Опублікувати на DigiKey (картка зі складу)…")
    def action_dk_from_stock(self, request, queryset):
        url = reverse("admin:bots_digikeylisting_from_stock")
        return redirect(f"{url}?ids=" + ",".join(str(pk) for pk in queryset.values_list("pk", flat=True)[:30]))

    @admin.action(description="🤖 Завдання агенту для вибраних…")
    def action_agent_task(self, request, queryset):
        """Сторінка нового завдання агенту (agent/admin.py) з цими товарами; право — у самій сторінці."""
        url = reverse("admin:agent_agenttask_add")
        return redirect(f"{url}?ids=" + ",".join(str(pk) for pk in queryset.values_list("pk", flat=True)[:1000]))

    @admin.action(description="🏪 Опублікувати в інтернет-магазині…", permissions=["shop"])
    def action_publish_shop(self, request, queryset):
        """Позиції магазину (ціна, ступені, видимість) + фото й даташити одразу на сайт — shop/publish.py."""
        from shop.admin import publish_action
        return publish_action(self, request, queryset)

    def has_shop_permission(self, request):
        return request.user.has_perm("shop.add_shoplisting") and request.user.has_perm("shop.change_shoplisting")

    # Меню «Дія» — групами (core/admin_actions.py)
    ACTION_GROUPS = [
        ("📦 Товар", ["action_set_category", "action_set_lifecycle", "action_archive", "action_unarchive",
                     "action_move_stock", "action_copy_product"]),
        ("🏪 Інтернет-магазин", ["action_publish_shop"]),
        ("💰 Ціни", ["action_base_editor", "action_base_to_home", "action_sale_price_from_base"]),
        ("🖼 Фото й даташити", ["action_media_links", "action_shared_media"]),
        ("🛒 DigiKey", ["action_dk_from_stock", "action_dk_prices", "action_base_from_dk", "bulk_sync_digikey_attrs"]),
        ("🤖 Агент", ["action_agent_task"]),
    ]

    # ── Масові дії: категорія, ціни DigiKey ──────────────────────────────────
    # Дії, що змінюють товари, — permissions=["change"] (хто товари лише переглядає, їх не бачить і не запустить);
    # дії-переходи на сторінки (редактор цін, переведення в EUR, посилання, DigiKey) — без нього: сторінки
    # перевіряють право самі
    @admin.action(description="🏷️ Змінити категорію…", permissions=["change"])
    def action_set_category(self, request, queryset):
        from shop.admin import FormActionMixin

        def apply(qs, d):
            n = 0
            for p in qs:
                if p.category != d["category"]:
                    p.category = d["category"]
                    p.save(update_fields=["category"])  # по одному — сигнали (вебхук каталогу магазину)
                    n += 1
            return f"Категорію «{d['category']}» встановлено: {n} товарів"
        return FormActionMixin._form_action(self, request, queryset, ProductCategoryForm,
                                            "Змінити категорію товарів", apply)

    @admin.action(description="♻️ Життєвий цикл (NRND / EOL / активний)…", permissions=["change"])
    def action_set_lifecycle(self, request, queryset):
        from shop.admin import FormActionMixin

        def apply(qs, d):
            n = 0
            for p in qs:
                succ = d["successor"] if d["successor"] and d["successor"].pk != p.pk else None
                if p.lifecycle_status != d["status"] or (d["set_successor"] and p.successor_id != getattr(succ, "pk", None)):
                    p.lifecycle_status = d["status"]
                    fields = ["lifecycle_status"]
                    if d["set_successor"]:
                        p.successor = succ
                        fields.append("successor")
                    p.save(update_fields=fields)
                    n += 1
            return f"Життєвий цикл «{Product.Lifecycle(d['status']).label}»: {n} товарів"
        return FormActionMixin._form_action(self, request, queryset, LifecycleForm, "Життєвий цикл товарів", apply)

    @admin.action(description="🗄 Архівувати вибрані (вимкнути «Активний»)")
    def action_archive(self, request, queryset):
        return self._set_active(request, queryset, False, "Архівовано товарів")

    @admin.action(description="♻️ Відновити вибрані (увімкнути «Активний»)")
    def action_unarchive(self, request, queryset):
        return self._set_active(request, queryset, True, "Відновлено товарів")

    def _set_active(self, request, queryset, value, label):
        n = 0
        for p in queryset.exclude(is_active=value):
            p.is_active = value
            p.save(update_fields=["is_active"])
            n += 1
        self.message_user(request, f"{label}: {n}")

    @admin.action(description="📋 Копіювати товар…", permissions=["add"])
    def action_copy_product(self, request, queryset):
        """Новий товар з картки вибраного (inventory/admin_copy.py) — лише один товар за раз."""
        pks = list(queryset.values_list("pk", flat=True)[:2])
        if len(pks) != 1:
            self.message_user(request, "📋 Виберіть один товар, з якого зробити копію.", messages.WARNING)
            return None
        return redirect(reverse("admin:inventory_product_copy", args=[pks[0]]))

    @admin.action(description="🔀 Перемістити на склад…", permissions=["change"])
    def action_move_stock(self, request, queryset):
        """Сторінка переміщення (inventory/admin_locations.py): усе, що лежить, — на вибраний склад."""
        ids = ",".join(str(pk) for pk in queryset.values_list("pk", flat=True)[:500])
        return redirect(reverse("admin:inventory_product_move_stock_bulk") + "?ids=" + ids)

    @admin.action(description="💰 Редактор базових цін для вибраних…")
    def action_base_editor(self, request, queryset):
        """Сторінка-таблиця: інструменти як у картці, правка кожного товару, застосування в магазинах."""
        ids = ",".join(str(pk) for pk in queryset.values_list("pk", flat=True)[:1000])
        return redirect(reverse("admin:inventory_product_base_prices") + "?ids=" + ids)

    @admin.action(description="💱 Базові ціни → EUR (валюта Minerva)…")
    def action_base_to_home(self, request, queryset):
        """Сторінка переведення: курс для кожної валюти (як для DigiKey), «було → стане», історія."""
        from .admin_currency import page_url
        return redirect(page_url(list(queryset.values_list("pk", flat=True)[:5000])))

    @admin.action(description="🔗 Посилання на фото й даташити за правилом…")
    def action_media_links(self, request, queryset):
        from .admin_media_links import page_url
        return redirect(page_url(list(queryset.values_list("pk", flat=True)[:2000])))

    @admin.action(description="🔗 Спільне фото / даташит (посилання або файл) для вибраних…", permissions=["change"])
    def action_shared_media(self, request, queryset):
        from shop.admin import FormActionMixin
        from .admin_media_links import link_result_text, shared_form_class, shared_result_text
        from .services.media_links import set_link, set_shared
        products = list(queryset.order_by("sku"))

        def apply(qs, d):
            for kind, url in d["links"].items():   # готове посилання — однакове для всіх вибраних
                url, error, by_rule = set_link(products, kind, url)
                messages.add_message(request, *link_result_text(kind, len(products), url, error, by_rule))
            if d["key_kinds"]:
                result = set_shared(products, d["key_kinds"], d["final"])
                for level, text in shared_result_text(d["final"], len(products), result):
                    messages.add_message(request, level, text)
            return f"Спільне фото / даташит: {len(products)} товарів."
        return FormActionMixin._form_action(self, request, queryset, shared_form_class(products),
                                            "Спільне фото / даташит для вибраних товарів", apply)

    @admin.action(description="⬇️ Базові ціни ← DigiKey (перезаписати)…", permissions=["change"])
    def action_base_from_dk(self, request, queryset):
        from shop.admin import FormActionMixin
        from .services.base_prices import import_from_digikey

        def apply(qs, d):
            if d["refresh"]:
                try:
                    from bots.services.dk_marketplace import refresh_offer_prices
                    refresh_offer_prices(qs)
                except Exception as e:
                    messages.warning(request, f"DigiKey API: {e} — використано останні збережені ціни DigiKey.")
            changed, same, missing = 0, 0, []
            for p in qs:
                r = import_from_digikey(p, user=request.user)
                if r is None:
                    missing.append(p.sku)
                elif r:
                    changed += 1
                else:
                    same += 1
            if missing:
                messages.warning(request, "Немає цін DigiKey (не змінено): " + ", ".join(missing[:20]))
            return f"Базові ціни з DigiKey: змінено {changed}, без змін {same}. Записано в історію."
        return FormActionMixin._form_action(self, request, queryset, BaseFromDigiKeyForm,
                                            "Базові ціни ← DigiKey", apply)

    @admin.action(description="💲 Ціна продажу = базова ціна за 1 шт.", permissions=["change"])
    def action_sale_price_from_base(self, request, queryset):
        from shop.models import Shop
        from shop.services import fx_rate
        from .services.base_prices import tiers
        target = getattr(Shop.objects.filter(is_default=True).first(), "currency", None) or "EUR"
        n, missing, no_rate = 0, [], []
        for p in queryset:
            t = tiers(p)
            if not t:
                missing.append(p.sku)
                continue
            rate = fx_rate(p.base_price_currency, target)
            if rate is None:
                no_rate.append(f"{p.sku} ({p.base_price_currency})")
                continue
            price = (t[0][1] * rate).quantize(Decimal("0.01"))
            if p.sale_price != price:
                p.sale_price = price
                p.save(update_fields=["sale_price"])
                n += 1
        self.message_user(request, f"Ціна продажу = базова ціна ({target}): {n} товарів")
        if missing:
            self.message_user(request, "Без базових цін: " + ", ".join(missing[:20]), messages.WARNING)
        if no_rate:
            self.message_user(request, f"Немає курсу до {target} («Інтернет-магазин → Налаштування цін → Курси валют»): "
                              + ", ".join(no_rate[:20]), messages.WARNING)

    @admin.display(description="Джерело та історія")
    def base_prices_info(self, obj):
        """Звідки базові ціни + останні зміни: що сталося (зчитано з DigiKey у USD / переведено з USD в EUR за
        курсом …) і таблиця «від, шт. | було, USD | стало, EUR» — `base_prices.history`."""
        if not obj or not obj.pk:
            return "—"
        from django.template.loader import render_to_string
        from .services.base_prices import history
        label = obj.base_prices_source or "Базових цін ще немає"
        if obj.base_prices_updated_at and label.startswith("Змінено"):
            label += " · " + timezone.localtime(obj.base_prices_updated_at).strftime("%d.%m.%Y %H:%M")
        return mark_safe(render_to_string("admin/inventory/product/_price_history.html",
                                          {"head": label, "items": history(obj)}))

    @admin.display(description="Магазини")
    def shops_col(self, obj):
        """У яких магазинах товар і чи є на DigiKey Marketplace (shop/badges.py): зелений — показується, сірий —
        сховано, пунктир — магазин вимкнено; «DigiKey» червоний — виставлено."""
        from shop.badges import badges, dk_listing
        return badges(obj.shop_listings.all(), dk=dk_listing(obj))

    @admin.display(description="🖼")
    def media_col(self, obj):
        """Мініатюра фото й 📄 даташит (inventory/thumbs.py); бліді — немає."""
        from .thumbs import cell
        return cell(obj)

    def shop_listings_info(self, obj):
        """Магазини: стан, ціна, «Базові ціни → магазин» (виконується при «Зберегти», admin_prices.py)."""
        from .admin_prices import shop_prices_panel
        return shop_prices_panel(obj)
    shop_listings_info.short_description = "Магазини"

    @admin.display(description="Що може замовити покупець")
    def shop_lot_info(self, obj):
        """Лот у магазинах за замовчуванням, свої лоти магазинів, MOQ DigiKey (shop/admin_lots.py)."""
        from shop.admin_lots import product_panel
        return product_panel(obj)

    @admin.display(description="DigiKey")
    def dk_price_panel(self, obj):
        """Зараз на DigiKey → стане з цін Minerva, «✓ Оновити на DigiKey зараз» (bots/admin_prices.py)."""
        from bots.admin_prices import product_panel
        return product_panel(obj)

    inlines       = (ProductComponentInline, ProductPackagingInline)
    readonly_fields = ("stock_qty", "reserved_qty", "incoming_qty", "stock_locations", "buildable_qty",
                       "set_stock_link", "reorder_info", "label_detail", "bom_availability",
                       "image_preview", "datasheet_link", "movement_history", "shop_listings_info",
                       "shop_lot_info", "base_prices_info", "shop_media_panel", "dk_price_panel", "weight_panel")
    fieldsets = (
        (None, {"fields": ("sku", "sku_short", "name", "category",
                            "kind", "bom_type", "unit_type", "is_active")}),
        ("♻️ Життєвий цикл", {"fields": ("lifecycle_status", "successor"),
                             "description": "Діє в усіх інтернет-магазинах (NRND і EOL — наліпки та посилання на заміну). "
                                            "Лише для одного магазину — «Асортимент і ціни» → позиція → «Життєвий цикл у цьому магазині»."}),
        ("📦 Availability", {"fields": ("stock_qty", "reserved_qty", "incoming_qty", "stock_locations",
                                        "buildable_qty", "bom_availability", "reorder_info")}),
        ("💰 Ціни та закупівля", {
            "fields": (
                "manufacturer",
                ("purchase_price", "sale_price"),
                ("reorder_point", "lead_time_days"),
            )
        }),
        ("💰 Базові ціни (ступені)", {
            "fields": (("base_prices_text", "base_currency"), ("base_note", "base_fx"), "base_prices_info"),
            "description": "Власні ціни за кількістю. Можна один раз взяти з DigiKey (дія «⬇️ Базові ціни ← DigiKey» "
                           "у списку товарів), далі змінювати тут — кожна зміна записується в історію. "
                           "Магазини з джерелом ціни «базові» оновлюються автоматично.",
        }),
        ("🏪 Інтернет-магазини", {
            "fields": ("shop_listings_info", ("shop_min_qty", "shop_qty_step", "shop_qty_choices"), "shop_lot_info"),
            "description": "Асортимент, ціни і ступені цін кожного магазину — розділ «🏪 Інтернет-магазин». "
                           "Мінімальне замовлення, крок і «лише ці кількості» діють у всіх магазинах; позиція "
                           "магазину може задати свій лот.",
        }),
        ("💲 Ціна на DigiKey", {
            "fields": ("dk_price_panel",),
            "description": "Ціни офера DigiKey з базових цін Minerva за правилами «💲 Налаштувань цін DigiKey». "
                           "Масово — дія «💲 Ціни на DigiKey з Minerva» у списку товарів.",
        }),
        ("🔗 Медіа та документи", {
            "fields": ("datasheet_url", "datasheet_file", "datasheet_link", "datasheet_key",
                       "image_url", "image", "image_preview", "image_key", "shop_media_panel"),
            "classes": ("collapse",),
        }),
        ("🛃 Митне оформлення", {
            "fields": ("name_export", ("hs_code", "country_of_origin"), ("net_weight_g", "net_weight_source"),
                       "net_weight_note", "weight_panel"),
            "classes": ("collapse",),
            "description": "Використовується для автоматичної митної декларації CN23. Вага нетто — за 1 шт; "
                           "«🔎 Знайти вагу в даташиті» читає даташит товару й пропонує значення з цитатою.",
        }),
        ("📦 Рекомендована упаковка", {
            "fields": (),
            "classes": ("collapse",),
            "description": "Прив'яжи упаковку нижче (inline) — буде відображатись як рекомендація на замовленні",
        }),
        ("📋 Рух товару", {
            "fields": ("movement_history",),
            "classes": ("collapse",),
        }),
        ("🏷️ Етикетка DYMO", {"fields": ("label_detail",)}),
        ("⚙️ Quick actions", {"fields": ("set_stock_link",)}),
        ("📝 Notes",          {"fields": ("notes",)}),
        ("📡 Технічні атрибути", {
            "fields": ("tech_attributes",),
        }),
    )

    DK_SYNC_TASK = 'product_dk_attr_sync'

    def _dk_sync_status_view(self, request):
        import json as _json
        from django.http import JsonResponse
        try:
            from bots.models import BotTask
            t = BotTask.objects.get(name=self.DK_SYNC_TASK)
            try:
                prog = _json.loads(t.progress) if t.progress else {}
            except Exception:
                prog = {'text': t.progress}
            return JsonResponse({
                'status':   t.status,
                'progress': prog,
                'message':  t.message or '',
                'started':  t.started_at.strftime('%H:%M:%S') if t.started_at else '',
                'finished': t.finished_at.strftime('%H:%M:%S') if t.finished_at else '',
            })
        except Exception:
            return JsonResponse({'status': 'idle', 'progress': {}, 'message': '', 'started': '', 'finished': ''})

    def _dk_sync_cancel_view(self, request):
        from django.http import JsonResponse
        try:
            from bots.models import BotTask
            updated = BotTask.objects.filter(
                name=self.DK_SYNC_TASK, status=BotTask.RUNNING
            ).update(cancel_requested=True)
            return JsonResponse({'ok': bool(updated)})
        except Exception:
            return JsonResponse({'ok': False})

    def bulk_sync_digikey_attrs(self, request, queryset):
        """Pull tech_attributes from DigiKey API in a background thread (non-blocking)."""
        import threading, json as _json
        try:
            from bots.models import BotTask, DigiKeyListing
            from bots.services.dk_marketplace import pull_product_fields, DKMarketplaceError
        except ImportError:
            self.message_user(request, "❌ Модуль bots недоступний.", messages.ERROR)
            return

        if BotTask.objects.filter(name=self.DK_SYNC_TASK, status=BotTask.RUNNING).exists():
            self.message_user(request, "⚠️ Синхронізація вже виконується у фоні.", messages.WARNING)
            return

        product_pks = list(queryset.values_list('pk', flat=True))
        total = len(product_pks)
        task = BotTask.start(self.DK_SYNC_TASK)
        task.set_progress(_json.dumps({'done': 0, 'total': total, 'sku': '', 'err': 0}))

        def _run():
            done = err = 0
            try:
                listing_map = {
                    l.product_id: l
                    for l in DigiKeyListing.objects.filter(product_id__in=product_pks).select_related('product')
                }
                for pk in product_pks:
                    if task.is_cancelled():
                        raise InterruptedError(f"⛔ Скасовано після {done}/{total}")
                    try:
                        product = Product.objects.get(pk=pk)
                        sku = product.sku
                        task.set_progress(_json.dumps({'done': done, 'total': total, 'sku': sku, 'err': err}))
                        listing = listing_map.get(pk)
                        if not listing:
                            err += 1
                        else:
                            pull_product_fields(listing)
                            attrs = dict(listing.dk_attributes or {})
                            if attrs:
                                product.tech_attributes = attrs
                                product.save(update_fields=['tech_attributes'])
                                done += 1
                            else:
                                err += 1
                    except InterruptedError:
                        raise
                    except Exception:
                        err += 1
                    task.set_progress(_json.dumps({'done': done, 'total': total, 'sku': '', 'err': err}))
                msg = f"✅ Готово: {done}/{total} оновлено"
                if err:
                    msg += f", ⚠️ {err} пропущено/помилок"
                task.finish(msg)
            except InterruptedError as e:
                task.finish(str(e))
            except Exception as exc:
                task.finish(f"❌ {exc}", error=True)
            finally:
                from django.db import connection as _conn
                _conn.close()

        threading.Thread(target=_run, daemon=True).start()
        self.message_user(
            request,
            mark_safe(
                f'⏳ Синхронізація {total} товарів запущена у фоні. '
                f'Прогрес відображається у верхній панелі сторінки.'
            ),
            messages.INFO,
        )

    bulk_sync_digikey_attrs.short_description = "🔄 Синх технічних атрибутів з DigiKey"
    bulk_sync_digikey_attrs.allowed_permissions = ("change",)    # перезаписує tech_attributes товарів

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        extra_context = extra_context or {}
        from .admin_currency import card_config
        from .admin_prices import editor_config
        extra_context["bp_config"] = {**editor_config(), **card_config(object_id)}
        from .admin_bom_pick import config as bom_pick_config     # 📍 склад над таблицею BOM
        extra_context["bom_pick"] = bom_pick_config()
        if self._ai_fill_can(request):          # «🤖 AI: заповнити з даташита…» (і після помилки форми)
            from .services.ai_fill import config as ai_fill_config
            obj = Product.objects.filter(pk=object_id).first() if str(object_id or "").isdigit() else None
            extra_context["ai_fill"] = ai_fill_config(
                "product", start_url=reverse("admin:inventory_product_ai_fill"),
                status_url=reverse("admin:inventory_product_ai_fill_status", args=["JOB"]), product=obj,
                user=request.user)
        if object_id:
            try:
                from bots.models import DigiKeyListing
                listing = DigiKeyListing.objects.filter(product_id=object_id).first()
                if listing:
                    extra_context['sync_attrs_url'] = reverse(
                        'admin:bots_digikeylisting_sync_attrs', args=[listing.pk]
                    )
            except Exception:
                pass
            if request.method == "GET":     # «📈 Ціни й продажі» — графіки над формою (admin_report.py)
                product = Product.objects.filter(pk=object_id).first() if str(object_id).isdigit() else None
                if product is not None and self.has_view_permission(request, product):
                    from .admin_report import card_context
                    extra_context["product_report"] = card_context(product)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def get_form(self, request, obj=None, **kwargs):
        self._weight_can_change = request.user.has_perm("inventory.change_product")   # «🔎 Знайти вагу»
        form = super().get_form(request, obj, **kwargs)
        cats = category_badges.choices()   # «📡 Антени»
        if cats:
            form.base_fields["category"].widget = forms.Select(
                choices=[("", "— оберіть категорію —")] + cats,
                attrs={"style": "max-width:300px"},
            )
        return form

    def get_queryset(self, request):
        """Залишок, резерв, очікуване й продажі за 3 міс — анотаціями (без N+1), ті самі, що в аналізі запасів."""
        from django.db.models import F
        since_3m = (timezone.now() - timedelta(days=90)).date()
        qs = super().get_queryset(request).prefetch_related("shop_listings__shop").select_related("dk_listing")
        qs = _annotate_reorder(qs, since_3m).annotate(_incoming_total=F('_incoming'), _sales_3m=F('_sales_period'))
        return category_badges.annotate(qs)   # бейдж «Категорія» — без запиту на рядок

    def changelist_view(self, request, extra_context=None):
        """Pre-load labels dir listing once per request to avoid per-row filesystem scans."""
        from pathlib import Path
        from django.conf import settings
        labels_dir = Path(getattr(settings, 'LABELS_DIR', Path(settings.BASE_DIR) / 'labels'))
        try:
            self._cached_labels = {f.stem.upper() for f in labels_dir.glob('*.dymo')}
        except Exception:
            self._cached_labels = set()
        extra = extra_context or {}
        from labels_app.views import label_context
        extra['label_ctx'] = label_context()      # кнопки 🖨️ у колонці «🏷️ Друк» (labels/_label_actions.html)
        try:
            extra['dk_sync_status_url'] = reverse('admin:inventory_product_dk_sync_status')
            extra['dk_sync_cancel_url'] = reverse('admin:inventory_product_dk_sync_cancel')
        except Exception:
            extra['dk_sync_status_url'] = ''
            extra['dk_sync_cancel_url'] = ''
        response = super().changelist_view(request, extra)
        if getattr(response, "context_data", None) and response.context_data.get("cl") is not None:
            response.context_data.update(param_filters.panel_context(request, response.context_data["cl"], "category"))
        return response

    def get_changelist_instance(self, request):
        """«📍 Склад» — де лежить кожен товар сторінки, одним запитом (stock.on_hand_by_location)."""
        from inventory.services.stock import on_hand_by_location
        cl = super().get_changelist_instance(request)
        self._where_page = on_hand_by_location([o.pk for o in cl.result_list])
        return cl

    # ── Computed columns ──────────────────────────────────────────────────────

    @admin.display(description="📍 Склад")
    def location_col(self, obj):
        """«COMPONENTS 14 · MAIN 3»: де лежить товар; перший — де його найбільше (звідси списується компонент),
        код — посилання на сторінку складу."""
        from .admin_locations import where_list_html
        page = getattr(self, "_where_page", None)
        return where_list_html(obj, page.get(obj.pk, []) if page is not None else None)

    def stock_qty(self, obj):
        if hasattr(obj, '_stock_total'):
            val = obj._stock_total
        else:
            val = Decimal(str(_get_stock(obj)))
        if obj.unit_type == Product.UnitType.PIECE:
            return int(val)
        return val
    stock_qty.short_description = _("На складі (точно)")

    def reserved_qty(self, obj):
        if hasattr(obj, '_reserved_total'):
            r = obj._reserved_total
        else:
            from inventory.services.stock import annotate_stock
            row = annotate_stock(Product.objects.filter(pk=obj.pk)).first()
            r = row._reserved if row else Decimal("0")
        if r and r > 0:
            val = r
            if obj.unit_type == Product.UnitType.PIECE:
                val = int(val)
            return format_html(
                '<span style="color:#FFB300;font-weight:700" title="{}">🔒 {}</span>',
                _("Обіцяно відкритим замовленням і ще не списано (резерви, незаписані замовлення й компонент "
                  "для ще не списаних виробів з BOM)"), val,
            )
        return format_html('<span style="color:var(--text-dim);font-size:11px">—</span>')
    reserved_qty.short_description = _("🔒 Резерв")

    def _get_reorder_cached(self, obj):
        """Return _reorder() result, cached on obj to avoid duplicate calls per row."""
        if not hasattr(obj, '_reorder_cache'):
            obj._reorder_cache = _reorder_from_annotations(obj, 90, sales_attr='_sales_3m')
        return obj._reorder_cache

    def stock_badge(self, obj):
        """Візуальний індикатор залишку."""
        d = self._get_reorder_cached(obj)
        s = d['stock']
        status = d['status']
        if s <= 0:
            return format_html('<span style="color:#f44336;font-weight:bold">🚫</span>')
        if status == 'critical':
            return format_html('<span style="color:#f44336">🔥</span>')
        if status == 'warning':
            return format_html('<span style="color:#ff9800">⚠️</span>')
        if status == 'low':
            return format_html('<span style="color:#ffb300">📉</span>')
        return format_html('<span style="color:#4caf50">✅</span>')
    stock_badge.short_description = "⚡"

    def reorder_badge(self, obj):
        d = self._get_reorder_cached(obj)
        if d['status'] in ('ok', 'no_sales'):
            return format_html('<span style="opacity:.4">—</span>')
        colors = {'critical': '#f44336', 'warning': '#ff9800', 'low': '#ffb300'}
        color = colors.get(d['status'], '#607d8b')
        return format_html(
            '<span style="color:{};font-weight:bold">📦 {}</span>',
            color, d['reorder_qty'])
    reorder_badge.short_description = "Reorder"

    def reorder_info(self, obj):
        """Детальна аналітика в картці товару."""
        d = _reorder(obj)
        status_cfg = {
            'critical': ('#f44336', _('🔥 КРИТИЧНО — замовляйте ЗАРАЗ!')),
            'warning':  ('#ff9800', _('⚠️ Мало — треба замовити')),
            'low':      ('#ffb300', _('📉 Низько — скоро потрібно замовити')),
            'ok':       ('#4caf50', _('✅ Запасів достатньо')),
            'no_sales': ('#607d8b', _('💤 Продажів не було (немає даних)')),
        }
        color, msg = status_cfg.get(d['status'], ('#607d8b', '—'))

        on_hand = int(d['stock'])
        reserved = int(d['reserved'])
        available = int(d['available'])
        avail_color = '#f44336' if available <= 0 else ('#ff9800' if available < 5 else '#4caf50')
        pcs = str(_("шт."))
        avail_html = f"<b style='color:{avail_color}'>{available} {pcs}</b>"
        rows = [
            (str(_("На руках (фізично)")), f"<b>{on_hand} {pcs}</b>"),
        ]
        if reserved:
            rows.append((str(_("🔒 Зарезервовано")), f"<span style='color:#FFB300;font-weight:700'>−{reserved} {pcs}</span>"))
        rows += [
            (str(_("✅ Доступно до продажу")), avail_html),
            (str(_("Середні продажі")),
             f"{d['monthly']}/{str(_('міс'))} ({str(_('останні 3 міс'))})" if d['monthly'] else "—"),
            (str(_("Вистачить на")),
             f"{d['months_left']} {str(_('міс'))}" if d['months_left'] is not None else "—"),
            (str(_("Точка дозамовлення")),
             (f"{obj.reorder_point} {pcs}" + (f" — <b style='color:#ff9800'>{str(_('доступно не більше'))}</b>"
                                              if d.get('below_reorder_point') else ""))
             if obj.reorder_point else "—"),
            (str(_("Уже замовлено (закупівлі)")),
             f"{int(d['incoming'])} {pcs}" if d.get('incoming') else "—"),
            (str(_("Рекомендовано замовити")),
             f"<b style='color:#2196f3'>{d['reorder_qty']} {pcs}</b>" if d['reorder_qty'] else str(_("Не потрібно"))),
        ]
        from .services import assembly
        if obj.pk and assembly.is_assembled(obj):
            # 🏭 збирається заздалегідь: «замовити» = зібрати з компонентів, чого не вистачить — компоненти
            can = int(assembly.can_build(obj) or 0)
            want = int(d['reorder_qty'] or 0)
            build, more = min(want, can), max(want - can, 0)
            rows[-1] = (str(_("Рекомендовано")), (
                (f"<b style='color:#1e88e5'>🔧 зібрати {build} {pcs}</b>" if build else "")
                + (f" · <b style='color:#f44336'>компонентів бракує ще на {more} {pcs}</b>" if more else "")
            ) if want else str(_("Не потрібно")))
            rows.insert(len(rows) - 1, ("🔧 Можна зібрати з компонентів", f"<b>{can} {pcs}</b>"))
            if want and not more:
                color, msg = "#1e88e5", f"🔧 Мало готових — зберіть {build} {pcs} (компонентів вистачає)"
            elif want and build:
                msg = f"{msg} · 🔧 зберіть {build} {pcs}, на решту {more} {pcs} бракує компонентів"
        table_rows = "".join(
            f"<tr><td style='padding:6px 12px;opacity:.7;white-space:nowrap'>{k}</td>"
            f"<td style='padding:6px 12px'>{v}</td></tr>"
            for k, v in rows
        )
        return mark_safe(
            f'<div style="border-left:4px solid {color};padding:8px 14px;'
            f'margin-bottom:10px;font-weight:bold;color:{color}">{msg}</div>'
            f'<table style="border-collapse:collapse;border:1px solid rgba(128,128,128,.2);'
            f'border-radius:6px">{table_rows}</table>'
        )
    reorder_info.short_description = _("📊 Аналіз запасів")

    def incoming_qty(self, obj):
        if hasattr(obj, '_incoming_total'):
            val = obj._incoming_total
        else:
            from inventory.services.stock import incoming_qty   # позиції draft / ordered / partial, кожна ≥ 0
            val = incoming_qty(obj)
        if obj.unit_type == Product.UnitType.PIECE:
            return int(val)
        return val
    incoming_qty.short_description = "Incoming"

    @admin.display(description="📍 Склади")
    def stock_locations(self, obj):
        """Де скільки лежить + «🔀 Перемістити між складами» (inventory/admin_locations.py)."""
        from .admin_locations import locations_panel
        return locations_panel(obj)

    def buildable_qty(self, obj):
        """Скільки можна зібрати; заміни (🔁) — разом (inventory.utils.get_bom_analysis)."""
        if obj.bom_type == Product.BomType.NONE:
            return "-"
        from inventory.utils import get_bom_analysis
        a = get_bom_analysis(obj)
        if not a.get("components"):
            return "0"
        return int(a["buildable_qty"] or 0)
    buildable_qty.short_description = "Buildable"

    def bom_availability(self, obj):
        """Розширена картка БОМ: компоненти, залишки, скільки можна зібрати."""
        from .services import assembly
        sold = assembly.sold_moves(obj) if obj.pk and obj.bom_type != Product.BomType.NONE else []
        if obj.bom_type == Product.BomType.NONE:
            return mark_safe('<em style="color:#607d8b">Товар не має БОМ</em>')

        from inventory.utils import get_bom_analysis
        analysis = get_bom_analysis(obj)

        if not analysis['has_bom']:
            return mark_safe('<em style="color:#607d8b">БОМ пусто</em>')

        # 🏭 «Збирається заздалегідь»: готові · можна зібрати · бракує + «🔧 Зібрати…»; компоненти, які списали
        # продажі, поки виріб був «Ключові компоненти» (подвійне списання) — «↩ повернути»
        asm_top = ""
        if obj.pk and assembly.is_assembled(obj):
            url = reverse("admin:inventory_product_assemble", args=[obj.pk])
            asm_top = format_html(
                '<div style="margin-bottom:12px">{}<a href="{}" style="display:inline-block;margin-top:8px;padding:6px '
                '14px;border-radius:6px;background:#1565c0;color:#fff;font-weight:600;text-decoration:none">{}</a> '
                '<span style="font-size:12px;color:var(--text-muted,#9aafbe);margin-left:8px">{}</span></div>',
                assembly.product_bar(obj), url, "🔧 Зібрати…",
                "Продаж списує лише готовий виріб; компоненти списуються, коли ви збираєте.")
        if sold and obj.pk:
            asm_top += format_html(
                '<div style="margin-bottom:12px;border-left:3px solid #f9a825;padding:6px 10px;border-radius:4px;'
                'background:rgba(249,168,37,.08);font-size:12px">⚠️ {} <a href="{}#sold">{}</a></div>',
                f"Продажі списали компоненти цього виробу ({len(sold)} рух.)"
                + ("" if assembly.is_assembled(obj) else " — це правильно для «Ключових компонентів»; якщо виріб "
                   "збирають заздалегідь, поміняйте тип BOM"),
                reverse("admin:inventory_product_assemble", args=[obj.pk]), "↩ переглянути й повернути")

        # Функція форматування залежно від типу одиниці
        def format_qty(value, is_whole=False):
            """Формат числа: якщо цілі - без дробної частини"""
            if is_whole:
                return str(int(float(value)))
            else:
                v = float(value)
                return str(int(v)) if v == int(v) else f"{v:.3f}".rstrip('0').rstrip('.')

        is_whole = obj.unit_type == Product.UnitType.PIECE

        # Таблиця компонентів; 📍 — з якого складу піде компонент (stock.home_location)
        from .admin_locations import where_html
        from .services.stock import on_hand_by_location
        where = on_hand_by_location([c['product'].pk for c in analysis['components']])
        rows = []
        for comp_info in analysis['components']:
            comp_sku = escape(comp_info['product'].sku)
            stock = comp_info['stock']
            qty_per = comp_info['qty_per']
            buildable = int(Decimal(str(stock)) / Decimal(str(qty_per))) if qty_per else 0

            # Форматування чисел: кількість на виріб і залишок — як є (кабель 0,5 на антену, залишок 13,5)
            qty_per_fmt = format_qty(qty_per)
            stock_fmt = format_qty(stock)
            buildable_fmt = format_qty(buildable, True)
            where_fmt = where_html(comp_info['product'], where.get(comp_info['product'].pk, []))

            # Колір залежно від статусу
            if stock <= 0:
                status_color = '#f44336'  # red
                status_icon = '🚫'
            elif buildable < 1:
                status_color = '#ff9800'  # orange
                status_icon = '⚠️'
            else:
                status_color = '#4caf50'  # green
                status_icon = '✅'

            if comp_info.get('alt_group'):
                # 🔁 заміна: «Кабель · 1-й» — береться за черговістю
                comp_sku += (f' <span style="font-weight:400;font-size:11px;color:var(--text-muted,#9aafbe)" '
                             f'title="Заміна: компоненти групи замінюють один одного, беруться за черговістю">'
                             f'🔁 {escape(comp_info["alt_group"])} · {comp_info["alt_order"]}</span>')
            rows.append(
                f'<tr style="border-bottom:1px solid var(--border-strong,#243347)">'
                f'<td style="padding:8px;font-weight:bold">{comp_sku}</td>'
                f'<td style="padding:8px;text-align:center">{qty_per_fmt}</td>'
                f'<td style="padding:8px;text-align:center">{stock_fmt}</td>'
                f'<td style="padding:8px;text-align:center;color:{status_color};font-weight:bold">'
                f'{status_icon} {buildable_fmt}</td>'
                f'<td style="padding:8px;font-size:12px">{where_fmt}</td>'
                f'</tr>'
            )

        # Визначити загальний статус
        if analysis['buildable_qty'] <= 0:
            summary_icon = '🚫'
            summary_color = '#f44336'
            summary_text = 'Не можна зібрати'
        elif analysis['buildable_qty'] < 5:
            summary_icon = '⚠️'
            summary_color = '#ff9800'
            summary_text = f'Можна зібрати: {analysis["buildable_qty"]} шт. (мало)'
        else:
            summary_icon = '✅'
            summary_color = '#4caf50'
            summary_text = f'Можна зібрати: {analysis["buildable_qty"]} шт.'

        bottleneck = ''
        if analysis['bottleneck']:
            bottleneck = f'<div style="margin-top:8px;font-size:12px;color:var(--text-muted,#9aafbe)">Обмежено: {escape(analysis["bottleneck"].sku)}</div>'
        for g in analysis.get('groups') or ():
            bottleneck += (f'<div style="margin-top:4px;font-size:12px;font-weight:400;color:var(--text-muted,#9aafbe)">'
                           f'🔁 {escape(g["name"] or "Заміна")}: {escape(" / ".join(g["skus"]))} — разом на {g["buildable"]} шт.</div>')

        return mark_safe(
            asm_top +
            f'<div style="border-left:4px solid {summary_color};padding:10px 14px;'
            f'margin-bottom:12px;border-radius:4px;font-weight:bold;color:{summary_color}">'
            f'{summary_icon} {summary_text}{bottleneck}</div>'
            '<table style="border-collapse:collapse;width:100%;border:1px solid rgba(128,128,128,.2);border-radius:6px">'
            '<thead><tr style="background:rgba(55,71,79,0.9);color:#eceff1">'
            '<th style="padding:8px;text-align:left">Компонент</th>'
            '<th style="padding:8px;text-align:center">Кількість/одиниця</th>'
            '<th style="padding:8px;text-align:center">На складі</th>'
            '<th style="padding:8px;text-align:center">Можна зібрати</th>'
            '<th style="padding:8px;text-align:left">📍 Звідки</th>'
            '</tr></thead>'
            '<tbody style="background:transparent">'
            + "".join(rows) +
            '</tbody></table>'
        )
    bom_availability.short_description = "🔧 БОМ: статус компонентів"

    def label_detail(self, obj):
        from pathlib import Path
        from django.conf import settings
        sku = (obj.sku or "").strip()
        if not sku:
            return format_html('<p style="color:#607d8b">{}</p>', _("SKU не вказано"))
        labels_dir = Path(getattr(settings, 'LABELS_DIR', Path(settings.BASE_DIR) / 'labels'))
        sku_up = sku.upper()
        label_path = None
        for f in labels_dir.glob('*.dymo'):
            s = f.stem.upper()
            if s == sku_up:
                label_path = f
                break
            if label_path is None and s.startswith(sku_up) and len(s) > len(sku_up) and s[len(sku_up)] in (' ', '_'):
                label_path = f
        upload_js = f"""(function(f){{
  var fd=new FormData(); fd.append('labels',f);
  fetch('/labels/upload/',{{method:'POST',body:fd,
    headers:{{'X-CSRFToken':document.cookie.match(/csrftoken=([^;]+)/)[1]}}}})
  .then(r=>r.json()).then(d=>{{
    if(d.results&&d.results[0]&&d.results[0].status!='error') location.reload();
    else alert('Помилка: '+(d.results?d.results[0].msg:d.error));
  }});
}})(this.files[0])"""
        _replace_lbl = str(_("Замінити файл"))
        _upload_lbl = str(_("Завантажити %(sku)s.dymo") % {"sku": sku})
        upload_btn = f'''<label style="display:inline-block;padding:6px 14px;background:#1a2e4a;
    border:1px solid #2a4a6a;border-radius:7px;font-size:12px;color:#58a6ff;
    cursor:pointer;white-space:nowrap">
  <input type="file" accept=".dymo" style="display:none" onchange="{upload_js}">
  📤 {_replace_lbl if label_path else _upload_lbl}
</label>'''

        from django.template.loader import render_to_string
        from labels_app.views import KIND_TITLES, label_context, label_kinds, uses_template
        kind = label_kinds([sku])[sku]   # шаблон етикетки: антена / фільтр / кабель / інший товар
        if label_path or kind:
            url_base = f"/labels/serve/{sku}/"
            _qty_lbl = str(_("К-сть:"))
            _print_lbl = str(_("Друкувати"))
            label_ctx = label_context()
            notes = []
            if uses_template(kind, bool(label_path), label_ctx['label_source']):
                notes.append(str(_("🧩 з шаблону")) + ' ' + KIND_TITLES.get(kind, ''))
            if label_path:
                notes.append(f'📄 {label_path.name}')
            notes.append(str(_("правий клік — меню")))
            # клік / правий клік (друк одразу на DYMO або файл) — labels/_label_actions.html
            svl_attrs = format_html(' data-svl="{}" data-sku="{}" data-qty-input="lbl-qty-{}" data-file="{}" data-svl-act="print"',
                                    kind, sku, sku, '1' if label_path else '')
            svl_js = render_to_string('labels/_label_actions.html', label_ctx)
            return mark_safe(f'''
<div style="display:flex;flex-direction:column;gap:12px;padding:4px 0">
  <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap">
    <span style="color:#4caf50;font-size:13px">✅ {" · ".join(notes)}</span>
    <div style="display:flex;align-items:center;gap:8px">
      <label style="font-size:12px;color:#9aafbe">{_qty_lbl}</label>
      <input id="lbl-qty-{sku}" type="number" value="1" min="1" max="999"
             style="width:60px;padding:4px 6px;background:#111c26;border:1px solid #2a3f52;
                    border-radius:5px;color:#c9d8e4;font-size:13px;text-align:center">
      <a id="lbl-btn-{sku}" href="{url_base}?qty=1" target="_blank"{svl_attrs}
         style="background:#1976d2;color:#fff;padding:7px 18px;border-radius:7px;
                font-size:13px;font-weight:600;text-decoration:none;white-space:nowrap">
        🖨️ {_print_lbl}
      </a>
    </div>
  </div>
  <div>{upload_btn}</div>
</div>
<script>
(function(){{
  var inp = document.getElementById('lbl-qty-{sku}');
  var btn = document.getElementById('lbl-btn-{sku}');
  inp.addEventListener('input', function(){{
    btn.href = '{url_base}?qty=' + (parseInt(inp.value) || 1);
  }});
}})();
</script>{svl_js}''')

        _not_found = str(_("Файл %(sku)s.dymo не знайдено") % {"sku": sku})
        return mark_safe(f'''
<div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap;padding:4px 0">
  <span style="color:#f44336;font-size:13px">❌ {_not_found}</span>
  {upload_btn}
</div>''')
    label_detail.short_description = _("Друк етикетки")

    def label_btn(self, obj):
        """🖨️ — як усі кнопки етикеток (labels/_label_actions.html, підключено в change_list.html):
        файл з бази або, якщо його немає, етикетка з шаблону."""
        from labels_app.product_label import kind_of
        sku = (obj.sku or "").strip()
        if not sku:
            return format_html('<span style="color:#607d8b">—</span>')
        labels = getattr(self, '_cached_labels', None)
        if labels is None:
            from pathlib import Path
            from django.conf import settings
            labels_dir = Path(getattr(settings, 'LABELS_DIR', Path(settings.BASE_DIR) / 'labels'))
            try:
                labels = {f.stem.upper() for f in labels_dir.glob('*.dymo')}
            except Exception:
                labels = set()
        sku_up = sku.upper()
        found = any(
            s == sku_up or (s.startswith(sku_up) and len(s) > len(sku_up) and s[len(sku_up)] in (' ', '_'))
            for s in labels
        )
        title = f'{_("файл з бази") if found else _("з шаблону — файлу немає")} · {_("правий клік — меню")}'
        return format_html(
            '<button type="button" data-svl="{}" data-sku="{}" data-qty="1" data-file="{}" data-svl-act="print" '
            'title="{}" style="display:inline-block;background:{};color:#fff;border:none;cursor:pointer;'
            'padding:3px 10px;border-radius:6px;font-size:11px;white-space:nowrap">🖨️ {}</button>',
            kind_of(sku, obj.category), sku, '1' if found else '', title,
            '#1976d2' if found else '#455a64', _("Друк"))
    label_btn.short_description = _("🏷️ Друк")

    def movement_history(self, obj):
        """Рух товару: всі InventoryTransaction з посиланнями на замовлення/PO."""
        if not obj.pk:
            return format_html('<span style="color:var(--text-dim,#607d8b)">{}</span>',
                               _("Збережіть товар спочатку"))
        try:
            return self._movement_history_inner(obj)
        except Exception as exc:
            import traceback
            tb = traceback.format_exc()
            return mark_safe(
                f'<details style="color:#ef5350;font-size:12px">'
                f'<summary>⚠️ Помилка відображення руху товару: {exc}</summary>'
                f'<pre style="font-size:10px;overflow:auto;max-height:200px">{tb}</pre>'
                f'</details>'
            )

    def _movement_history_inner(self, obj):
        from django.utils.timezone import localtime as _localtime
        txs = list(
            InventoryTransaction.objects.filter(product=obj)
            .select_related('location')
            .order_by('-tx_date', '-pk')[:150]
        )
        if not txs:
            return format_html('<span style="color:var(--text-dim,#607d8b)">{}</span>',
                               _("Транзакцій немає"))

        # ── Batch-fetch AuditLog performer ─────────────────────────────────────
        audit_user_map: dict = {}
        try:
            from core.models import AuditLog
            from django.contrib.contenttypes.models import ContentType
            inv_ct = ContentType.objects.get_for_model(InventoryTransaction)
            for entry in AuditLog.objects.filter(
                content_type=inv_ct,
                object_id__in=[str(tx.pk) for tx in txs],
                action='create',
            ).values('object_id', 'user__username', 'user__first_name', 'user__last_name'):
                uname = (
                    f"{entry['user__first_name']} {entry['user__last_name']}".strip()
                    or entry['user__username'] or ''
                )
                audit_user_map[int(entry['object_id'])] = uname
        except Exception:
            pass

        # ── Batch-fetch related SalesOrders ────────────────────────────────────
        so_keys = set()
        po_codes = set()
        for tx in txs:
            ek = tx.external_key
            if ek.startswith('so:'):
                parts = ek.split(':')
                if len(parts) >= 3:
                    so_keys.add((parts[1], parts[2]))
            elif ek.startswith('po:'):
                parts = ek.split(':')
                if len(parts) >= 2:
                    po_codes.add(parts[1])

        orders_map = {}
        if so_keys:
            from sales.models import SalesOrder
            from django.db.models import Q as _Q
            q = _Q()
            for source, order_num in so_keys:
                q |= _Q(source=source, order_number=order_num)
            for o in SalesOrder.objects.filter(q).values(
                'source', 'order_number', 'pk', 'client', 'contact_name'
            ):
                orders_map[(o['source'], o['order_number'])] = o

        po_map = {}
        if po_codes:
            for po in PurchaseOrder.objects.filter(code__in=po_codes).values(
                'code', 'pk', 'supplier__name'
            ):
                po_map[po['code']] = po

        # ── Render ─────────────────────────────────────────────────────────────
        TYPE_CFG = {
            'Incoming':   ('▲', '#4caf50', _('Прихід')),
            'Outgoing':   ('▼', '#ef5350', _('Відвантаження')),
            'Adjustment': ('⇄', '#2196f3', _('Коригування')),
            'Reserved':   ('🔒', '#FFB300', _('Резерв')),
        }

        rows = []
        for tx in txs:
            icon, color, label = TYPE_CFG.get(tx.tx_type, ('?', '#607d8b', tx.tx_type))
            qty = float(tx.qty)
            if tx.tx_type == 'Incoming':
                qty_str = f'+{abs(qty):g}'
            elif tx.tx_type == 'Outgoing':
                qty_str = f'−{abs(qty):g}'
            else:
                qty_str = f'{qty:+g}'

            doc_html = who_html = ''
            ek = tx.external_key

            if ek.startswith('so:'):
                parts = ek.split(':')
                source = parts[1] if len(parts) > 1 else ''
                order_num = parts[2] if len(parts) > 2 else ''
                order = orders_map.get((source, order_num))
                if order:
                    url = f'/admin/sales/salesorder/{order["pk"]}/change/'
                    doc_html = (
                        f'<a href="{url}" style="color:#58a6ff;text-decoration:none">'
                        f'#{order_num}</a>'
                        + (f' <span style="font-size:10px;opacity:.55">[{source}]</span>' if source else '')
                    )
                    client = (order['contact_name'] or order['client'] or '').strip()
                    who_html = f'<span style="font-size:11px">{client[:35]}</span>' if client else ''
                else:
                    doc_html = f'<span style="font-size:11px">{tx.ref_doc}</span>'

            elif ek.startswith('po:'):
                parts = ek.split(':')
                po_code = parts[1] if len(parts) > 1 else ''
                po = po_map.get(po_code)
                if po:
                    url = f'/admin/inventory/purchaseorder/{po["pk"]}/change/'
                    doc_html = f'<a href="{url}" style="color:#58a6ff;text-decoration:none">{po_code}</a>'
                    supplier = (po.get('supplier__name') or '').strip()
                    who_html = f'<span style="font-size:11px">{supplier[:35]}</span>' if supplier else ''
                else:
                    doc_html = f'<span style="font-size:11px">{tx.ref_doc}</span>'

            else:
                doc_html = f'<span style="font-size:11px;opacity:.65">{tx.ref_doc or ek[:40]}</span>'

            date_str = _localtime(tx.tx_date).strftime('%d.%m.%Y %H:%M') if tx.tx_date else '—'
            loc = tx.location.code if tx.location_id else '—'
            _op = audit_user_map.get(tx.pk, '')
            if _op:
                op_html = f'<span style="font-size:11px;color:#42a5f5;font-weight:600">{_op}</span>'
            else:
                op_html = '<span style="font-size:10px;color:var(--text-dim,#607d8b)">⚙️ Система</span>'

            rows.append(
                f'<tr style="border-bottom:1px solid rgba(128,128,128,.1)">'
                f'<td style="padding:5px 10px;white-space:nowrap;font-size:12px;color:var(--text-muted,#9aafbe)">{date_str}</td>'
                f'<td style="padding:5px 10px">'
                f'<span style="background:{color}22;color:{color};padding:2px 8px;border-radius:8px;'
                f'font-size:11px;font-weight:700;white-space:nowrap">{icon} {label}</span></td>'
                f'<td style="padding:5px 10px;text-align:right">'
                f'<b style="color:{color};font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap">{qty_str}</b></td>'
                f'<td style="padding:5px 10px">{doc_html}</td>'
                f'<td style="padding:5px 10px">{who_html}</td>'
                f'<td style="padding:5px 10px">{op_html}</td>'
                f'<td style="padding:5px 10px;font-size:11px;color:var(--text-muted,#9aafbe)">{loc}</td>'
                f'</tr>'
            )

        total = InventoryTransaction.objects.filter(product=obj).count()
        note = (
            f' <span style="opacity:.5">({str(_("показано %(n)d з %(total)d") % {"n": len(txs), "total": total})})</span>'
            if total > len(txs) else ''
        )

        th_style = 'padding:5px 10px;text-align:{align};font-size:11px;font-weight:600;white-space:nowrap;color:var(--text-muted,#9aafbe)'
        return mark_safe(
            f'<div style="overflow-x:auto">'
            f'<div style="font-size:12px;color:var(--text-muted,#9aafbe);margin-bottom:8px">'
            + str(_('Всього записів:')) + f' <b>{total}</b>{note}</div>'
            f'<table style="width:100%;border-collapse:collapse">'
            f'<thead><tr style="border-bottom:2px solid rgba(128,128,128,.2)">'
            f'<th style="{th_style.format(align="left")}">' + str(_('Дата')) + '</th>'
            f'<th style="{th_style.format(align="left")}">' + str(_('Тип')) + '</th>'
            f'<th style="{th_style.format(align="right")}">' + str(_('К-сть')) + '</th>'
            f'<th style="{th_style.format(align="left")}">' + str(_('Документ')) + '</th>'
            f'<th style="{th_style.format(align="left")}">' + str(_('Клієнт / Постачальник')) + '</th>'
            f'<th style="{th_style.format(align="left")}">' + str(_('Виконавець')) + '</th>'
            f'<th style="{th_style.format(align="left")}">' + str(_('Локація')) + '</th>'
            f'</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody>'
            f'</table></div>'
        )
    movement_history.short_description = _("📋 Рух товару")

    def datasheet_link(self, obj):
        url = obj.datasheet_display_url
        if not url:
            return format_html('<span style="color:var(--text-dim,#607d8b);font-size:12px">{}</span>',
                               _("— не вказано —"))
        label = ('📎 ' + str(_("Відкрити (файл)"))) if (obj.datasheet_file and obj.datasheet_file.name) else ('📄 ' + str(_("Відкрити Datasheet")))
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer" '
            'style="display:inline-flex;align-items:center;gap:6px;'
            'background:#1a2e4a;border:1px solid #2a4a6a;border-radius:7px;'
            'padding:6px 14px;font-size:12px;color:#58a6ff;text-decoration:none">'
            '{}</a>',
            url, label,
        )
    datasheet_link.short_description = "Datasheet"

    def image_preview(self, obj):
        url = obj.image.url if obj.image else obj.image_url
        if not url:
            return format_html('<span style="color:var(--text-dim,#607d8b);font-size:12px">{}</span>',
                               _("— немає зображення —"))
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">'
            '<img src="{}" style="max-height:160px;max-width:320px;border-radius:8px;'
            'border:1px solid rgba(128,128,128,.25);object-fit:contain">'
            '</a>',
            url, url,
        )
    image_preview.short_description = _("Попередній перегляд")

    def shop_media_panel(self, obj):
        from shop.admin_media import product_panel  # що з фото й даташита отримує сайт (shop/media.py)
        return product_panel(obj)
    shop_media_panel.short_description = "🖼 Для сайту"

    def set_stock_link(self, obj):
        url = reverse("admin:inventory_product_set_stock", args=[obj.pk])
        return format_html('<a class="button" href="{}">Set stock…</a>', url)
    set_stock_link.short_description = _("⚙️ Дії")

    def history_view(self, request, object_id, extra_context=None):
        """Рух товару замість стандартного Django LogEntry history."""
        from django.template.response import TemplateResponse
        from django.core.exceptions import PermissionDenied
        from django.db.models import Q as _Q
        from django.utils.timezone import localtime

        obj = get_object_or_404(Product, pk=object_id)
        if not self.has_view_or_change_permission(request, obj):
            raise PermissionDenied

        txs = list(
            InventoryTransaction.objects.filter(product=obj)
            .select_related('location', 'performed_by')
            .order_by('-tx_date', '-pk')[:500]
        )

        # ── Batch-fetch SalesOrders and POs ────────────────────────────────────
        so_keys, po_codes = set(), set()
        for tx in txs:
            ek = tx.external_key
            if ek.startswith('so:'):
                parts = ek.split(':')
                if len(parts) >= 3:
                    so_keys.add((parts[1], parts[2]))
            elif ek.startswith('po:'):
                parts = ek.split(':')
                if len(parts) >= 2:
                    po_codes.add(parts[1])

        orders_map = {}
        if so_keys:
            from sales.models import SalesOrder
            q = _Q()
            for source, order_num in so_keys:
                q |= _Q(source=source, order_number=order_num)
            for o in SalesOrder.objects.filter(q).values(
                'source', 'order_number', 'pk', 'client', 'contact_name'
            ):
                orders_map[(o['source'], o['order_number'])] = o

        po_map = {}
        if po_codes:
            for po in PurchaseOrder.objects.filter(code__in=po_codes).values(
                'code', 'pk', 'supplier__name'
            ):
                po_map[po['code']] = po

        # ── Fetch AuditLog creators for manual transactions ─────────────────────
        tx_pk_list = [tx.pk for tx in txs]
        audit_user_map: dict = {}   # tx.pk → username string
        try:
            from core.models import AuditLog
            from django.contrib.contenttypes.models import ContentType
            inv_ct = ContentType.objects.get_for_model(InventoryTransaction)
            for entry in AuditLog.objects.filter(
                content_type=inv_ct,
                object_id__in=[str(pk) for pk in tx_pk_list],
                action='create',
            ).select_related('user').values('object_id', 'user__username', 'user__first_name', 'user__last_name'):
                uid = entry['object_id']
                uname = (
                    f"{entry['user__first_name']} {entry['user__last_name']}".strip()
                    or entry['user__username'] or 'Адмін'
                )
                audit_user_map[int(uid)] = uname
        except Exception:
            pass

        def _operator(tx):
            """Return display name for who performed the transaction."""
            if tx.performed_by_id:
                u = tx.performed_by
                return (f"{u.first_name} {u.last_name}".strip() or u.username or 'Адмін')
            return audit_user_map.get(tx.pk, '⚙️ Система')

        # ── Build rows ─────────────────────────────────────────────────────────
        TYPE_CFG = {
            'Incoming':   ('▲', 'green',  'Прихід'),
            'Outgoing':   ('▼', 'red',    'Відвантаження'),
            'Adjustment': ('⇄', 'blue',   'Коригування'),
            'Reserved':   ('🔒', 'orange', 'Резерв'),
        }
        rows = []
        # Actual current stock = sum of ALL transactions for this product
        # (not just the displayed 500 — avoids wrong balance when older txs exist)
        from django.db.models import Sum as _SumQty
        _actual = (InventoryTransaction.objects
                   .filter(product=obj)
                   .aggregate(s=_SumQty('qty'))['s'])
        running_total = float(_actual or 0)

        # Re-iterate in display order (newest first) with running balance
        balance = running_total
        for tx in txs:
            kind, color, label = TYPE_CFG.get(tx.tx_type, ('?', 'gray', tx.tx_type))
            qty = float(tx.qty)
            qty_str = (f'+{abs(qty):g}' if tx.tx_type == 'Incoming'
                       else f'−{abs(qty):g}' if tx.tx_type == 'Outgoing'
                       else f'{qty:+g}')
            balance_str = f'{balance:g}'

            doc_url = doc_label = who = ''
            operator = ''   # хто виконав операцію
            ek = tx.external_key
            if ek.startswith('so:'):
                parts = ek.split(':')
                source, order_num = (parts[1] if len(parts) > 1 else ''), (parts[2] if len(parts) > 2 else '')
                order = orders_map.get((source, order_num))
                if order:
                    doc_url   = f'/admin/sales/salesorder/{order["pk"]}/change/'
                    doc_label = f'#{order_num}' + (f' [{source}]' if source else '')
                    who = (order['contact_name'] or order['client'] or '').strip()[:45]
                else:
                    doc_label = tx.ref_doc or ek
                operator = _operator(tx)
            elif ek.startswith('po:'):
                parts = ek.split(':')
                po_code = parts[1] if len(parts) > 1 else ''
                po = po_map.get(po_code)
                if po:
                    doc_url   = f'/admin/inventory/purchaseorder/{po["pk"]}/change/'
                    doc_label = po_code
                    who = (po.get('supplier__name') or '').strip()[:45]
                else:
                    doc_label = tx.ref_doc or ek
                operator = _operator(tx)
            elif ek.startswith('ai:'):
                doc_label = tx.ref_doc or ek[:55]
                operator = '🤖 AI'
            else:
                doc_label = tx.ref_doc or ek[:55]
                operator = _operator(tx)

            rows.append({
                'date':      localtime(tx.tx_date).strftime('%d.%m.%Y %H:%M') if tx.tx_date else '—',
                'label':     label,
                'color':     color,
                'qty_str':   qty_str,
                'balance':   balance_str,
                'doc_url':   doc_url,
                'doc_label': doc_label,
                'who':       who,
                'operator':  operator,
                'loc':       tx.location.code if tx.location_id else '—',
            })
            balance -= qty  # go back in time

        total = InventoryTransaction.objects.filter(product=obj).count()
        ctx = {
            **self.admin_site.each_context(request),
            'title': f'Рух товару — {obj.sku}',
            'object': obj,
            'opts': self.model._meta,
            'rows': rows,
            'total': total,
            'shown': len(txs),
            'current_stock': f'{running_total:g}',
            'has_change_permission': self.has_change_permission(request),
            'preserved_filters': self.get_preserved_filters(request),
        }
        if extra_context:
            ctx.update(extra_context)
        return TemplateResponse(
            request, 'admin/inventory/product/object_history.html', ctx
        )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path("<path:object_id>/set-stock/",
                 self.admin_site.admin_view(self.set_stock_view),
                 name="inventory_product_set_stock"),
            path("import-excel/",
                 self.admin_site.admin_view(self.import_excel_view),
                 name="inventory_product_import_excel"),
            # 🔀 Перемістити між складами (inventory/admin_locations.py, stock.move_stock)
            # 📋 Копіювати товар (inventory/admin_copy.py, services/product_copy.py)
            path("<int:pk>/copy/", self.admin_site.admin_view(self._copy_view),
                 name="inventory_product_copy"),
            # 📍 пошук компонента для BOM з вибраного складу (inventory/admin_bom_pick.py)
            path("bom-components/", self.admin_site.admin_view(self._bom_components_view),
                 name="inventory_product_bom_components"),
            path("move-stock/", self.admin_site.admin_view(self._move_stock_bulk_view),
                 name="inventory_product_move_stock_bulk"),
            path("<int:pk>/move-stock/", self.admin_site.admin_view(self._move_stock_view),
                 name="inventory_product_move_stock"),
            # 🔧 Зібрати виріб «Збирається заздалегідь» (inventory/admin_assembly.py, services/assembly.py)
            path("<int:pk>/assemble/", self.admin_site.admin_view(self._assemble_view),
                 name="inventory_product_assemble"),
            path("<int:pk>/datasheet/",
                 self.admin_site.admin_view(self.serve_datasheet_view),
                 name="inventory_product_serve_datasheet"),
            path("<int:pk>/thumb/", self.admin_site.admin_view(self._thumb_view),
                 name="inventory_product_thumb"),
            path("<int:pk>/report/", self.admin_site.admin_view(self._report_view),
                 name="inventory_product_report"),
            path("<int:pk>/report/csv/", self.admin_site.admin_view(self._report_csv_view),
                 name="inventory_product_report_csv"),
            path("base-prices/", self.admin_site.admin_view(self._base_prices_editor_view),
                 name="inventory_product_base_prices"),
            path("base-prices/template/", self.admin_site.admin_view(self._base_prices_template_view),
                 name="inventory_product_base_prices_template"),
            path("base-currency/", self.admin_site.admin_view(self._base_currency_view),
                 name="inventory_product_base_currency"),
            path("base-currency/status/", self.admin_site.admin_view(self._base_currency_status_view),
                 name="inventory_product_base_currency_status"),
            path('dk-sync-status/', self.admin_site.admin_view(self._dk_sync_status_view),
                 name='inventory_product_dk_sync_status'),
            path('dk-sync-cancel/', self.admin_site.admin_view(self._dk_sync_cancel_view),
                 name='inventory_product_dk_sync_cancel'),
        ]
        from .admin_weight import urls as weight_urls
        from .admin_ai_fill import urls as ai_fill_urls     # «🤖 AI: заповнити з даташита…» (services/ai_fill.py)
        return (weight_urls(self.admin_site) + ai_fill_urls(self.admin_site, "inventory_product", "product",
                                                            self._ai_fill_can) + custom + urls)

    @staticmethod
    def _ai_fill_can(request):
        return request.user.has_perm("inventory.add_product") or request.user.has_perm("inventory.change_product")

    def _thumb_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponse
        from .thumbs import get
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        data = get(get_object_or_404(Product, pk=pk))
        if data is None:
            return HttpResponse(status=404)
        resp = HttpResponse(data, content_type="image/jpeg")
        resp["Cache-Control"] = "private, max-age=604800"   # адреса з ?v= змінюється разом з фото
        return resp

    def _report_view(self, request, pk):
        from .admin_report import report_view   # «📄 Звіт по товару»: ціни й продажі (services/product_report.py)
        return report_view(self, request, pk)

    def _copy_view(self, request, pk):
        from .admin_copy import copy_view
        return copy_view(self, request, pk)

    def _bom_components_view(self, request):
        from .admin_bom_pick import view
        return view(self, request)

    def _move_stock_view(self, request, pk):
        from .admin_locations import move_view
        return move_view(self, request, pk)

    def _assemble_view(self, request, pk):
        from .admin_assembly import assemble_view
        return assemble_view(self, request, pk)

    def _move_stock_bulk_view(self, request):
        from .admin_locations import bulk_move_view
        return bulk_move_view(self, request)

    def _report_csv_view(self, request, pk):
        from .admin_report import report_csv_view
        return report_csv_view(self, request, pk)

    def _base_prices_editor_view(self, request):
        from .admin_prices import editor_view
        return editor_view(self, request)

    def _base_prices_template_view(self, request):
        from .admin_prices import template_view
        return template_view(self, request)

    def _base_currency_view(self, request):
        from .admin_currency import currency_view
        return currency_view(self, request)

    def _base_currency_status_view(self, request):
        from .admin_currency import currency_status_view
        return currency_status_view(self, request)

    def serve_datasheet_view(self, request, pk):
        """Serve product datasheet file via Django (bypasses Synology/nginx media routing)."""
        from django.http import FileResponse, Http404
        product = get_object_or_404(Product, pk=pk)
        if not product.datasheet_file or not product.datasheet_file.name:
            raise Http404('No datasheet file')
        try:
            fname = product.datasheet_file.name.split('/')[-1]
            resp = FileResponse(
                product.datasheet_file.open('rb'),
                content_type='application/pdf',
            )
            resp['Content-Disposition'] = f'inline; filename="{fname}"'
            # Allow embedding in same-origin iframes (admin_view wrapper sets DENY by default)
            resp['X-Frame-Options'] = 'SAMEORIGIN'
            return resp
        except Exception:
            raise Http404('File not found')

    def set_stock_view(self, request, object_id):
        from django.core.exceptions import PermissionDenied
        product = get_object_or_404(Product, pk=object_id)
        if not self.has_change_permission(request, product):   # «лише перегляд» — ні форми, ні коригування
            raise PermissionDenied
        current = Decimal(str(self.stock_qty(product)))
        if request.method == "POST":
            form = SetStockForm(request.POST)
            if form.is_valid():
                target = Decimal(str(form.cleaned_data["target_stock"]))
                delta = target - current
                if delta == 0:
                    messages.info(request, _("Залишок вже такий — нічого не змінюю."))
                    return redirect(reverse("admin:inventory_product_change", args=[product.pk]))
                if product.kind == Product.Kind.COMPONENT:
                    # компонент — там, де він лежить (так само списують продаж і BOM)
                    from inventory.services.stock import home_location
                    location = home_location(product.pk)
                else:
                    location = Location.objects.filter(code="MAIN").first()
                if not location:
                    messages.error(request, _("Нема локації MAIN."))
                    return redirect(reverse("admin:inventory_product_change", args=[product.pk]))
                InventoryTransaction.objects.create(
                    external_key=f"manual:setstock:{uuid.uuid4()}",
                    tx_type=InventoryTransaction.TxType.ADJUSTMENT,
                    qty=delta, product=product, location=location,
                    ref_doc="manual:set_stock", tx_date=timezone.now(),
                    performed_by=request.user,
                )
                sign = '+' if delta > 0 else ''
                messages.success(request,
                    _("✅ Залишок оновлено: %(cur)s → %(tgt)s (коригування %(sign)s%(delta)s).") % {
                        "cur": current, "tgt": target, "sign": sign, "delta": delta})
                return redirect(reverse("admin:inventory_product_change", args=[product.pk]))
        else:
            form = SetStockForm(initial={"target_stock": current})
        ctx = dict(self.admin_site.each_context(request),
                   title=f"Set stock: {product.sku}", product=product,
                   current_stock=current, form=form,
                   opts=self.model._meta, original=product)
        return render(request, "admin/inventory/product/set_stock.html", ctx)

    # ── Excel Import ───────────────────────────────────────────────────────────

    # Поля БД доступні для маппінгу
    _IMPORT_DB_FIELDS = [
        ("sku",            "SKU (унікальний ключ) *"),
        ("sku_short",      "Короткий SKU"),
        ("name",           "Назва"),
        ("category",       "Категорія (slug з довідника)"),
        ("kind",           "Тип (finished/component)"),
        ("unit_type",      "Одиниця (piece/meter/kilogram/liter/set)"),
        ("manufacturer",   "Виробник"),
        ("purchase_price", "Ціна закупівлі"),
        ("sale_price",     "Ціна продажу"),
        ("reorder_point",  "Поріг reorder"),
        ("lead_time_days", "Термін постачання (днів)"),
        ("datasheet_url",  "Посилання на Datasheet (URL)"),
        ("image_url",      "Посилання на зображення (URL)"),
        ("notes",          "Нотатки"),
        ("is_active",      "Активний (1/0/true/false)"),
        ("initial_stock",  "Початковий залишок (ADJUSTMENT)"),
    ]

    _DECIMAL_FIELDS = {"purchase_price", "sale_price"}
    _INT_FIELDS = {"reorder_point", "lead_time_days"}

    def import_excel_view(self, request):
        """3-крокова форма імпорту товарів з Excel."""
        import openpyxl

        opts = Product._meta
        ctx_base = dict(
            self.admin_site.each_context(request),
            title="📥 Імпорт товарів з Excel",
            opts=opts,
            db_fields=self._IMPORT_DB_FIELDS,
        )

        # ── STEP 1: завантаження файлу ────────────────────────────────────────
        if request.method == "GET" or (request.method == "POST" and request.POST.get("step") not in ("1", "2")):
            form = ExcelUploadForm()
            return render(request, "admin/inventory/import_excel.html",
                          {**ctx_base, "step": 1, "form": form})

        # ── STEP 1 POST: аналіз файлу ─────────────────────────────────────────
        if request.POST.get("step") == "1":
            form = ExcelUploadForm(request.POST, request.FILES)
            if not form.is_valid():
                return render(request, "admin/inventory/import_excel.html",
                              {**ctx_base, "step": 1, "form": form})

            uploaded = request.FILES["excel_file"]
            if not uploaded.name.lower().endswith(".xlsx"):
                form.add_error("excel_file", "Підтримується лише формат .xlsx")
                return render(request, "admin/inventory/import_excel.html",
                              {**ctx_base, "step": 1, "form": form})

            # Зберігаємо тимчасовий файл
            tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
            for chunk in uploaded.chunks():
                tmp.write(chunk)
            tmp.close()
            request.session["excel_import_tmp"] = tmp.name
            request.session["excel_import_name"] = uploaded.name

            # Аналізуємо структуру Excel
            try:
                wb = openpyxl.load_workbook(tmp.name, read_only=True, data_only=True)
            except Exception as e:
                os.unlink(tmp.name)
                form.add_error("excel_file", f"Не вдалося відкрити файл: {e}")
                return render(request, "admin/inventory/import_excel.html",
                              {**ctx_base, "step": 1, "form": form})

            # Збираємо назви листів та колонок (перший непустий рядок = заголовок)
            sheet_data = {}
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                header_cols = []
                for row in ws.iter_rows(max_row=10, values_only=True):
                    non_empty = [str(c).strip() for c in row if c is not None and str(c).strip()]
                    if non_empty:
                        header_cols = [str(c).strip() if c is not None else "" for c in row]
                        break
                sheet_data[sheet_name] = header_cols
            wb.close()

            return render(request, "admin/inventory/import_excel.html", {
                **ctx_base,
                "step": 2,
                "sheet_names": wb.sheetnames,
                "sheet_data_json": json.dumps(sheet_data, ensure_ascii=False),
                "first_sheet": wb.sheetnames[0] if wb.sheetnames else "",
                "first_cols": sheet_data.get(wb.sheetnames[0], []) if wb.sheetnames else [],
                "file_name": uploaded.name,
            })

        # ── STEP 2 POST: виконання імпорту ───────────────────────────────────
        if request.POST.get("step") == "2":
            tmp_path = request.session.get("excel_import_tmp")
            if not tmp_path or not os.path.exists(tmp_path):
                messages.error(request, _("Сесія застаріла — завантажте файл знову."))
                return redirect(reverse("admin:inventory_product_import_excel"))

            sheet_name   = request.POST.get("sheet_name", "")
            conflict_mode = request.POST.get("conflict_mode", "skip")
            dry_run      = bool(request.POST.get("dry_run"))

            # Збираємо маппінг: col_idx → db_field
            mappings = {}
            for key, val in request.POST.items():
                if key.startswith("col_") and val and val != "--":
                    try:
                        idx = int(key[4:])
                        mappings[idx] = val
                    except ValueError:
                        pass

            if not any(v == "sku" for v in mappings.values()):
                messages.error(request, _("Необхідно вибрати колонку для поля SKU."))
                return redirect(reverse("admin:inventory_product_import_excel"))

            # Завантажуємо Excel і запускаємо імпорт
            wb = openpyxl.load_workbook(tmp_path, read_only=True, data_only=True)
            if sheet_name not in wb.sheetnames:
                sheet_name = wb.sheetnames[0]
            ws = wb[sheet_name]

            stats = {"created": 0, "updated": 0, "skipped": 0, "errors": []}
            location = Location.objects.filter(code="MAIN").first()

            # Пропускаємо рядок заголовка (перший непустий)
            rows_iter = ws.iter_rows(values_only=True)
            header_skipped = False

            with transaction.atomic():
                for row_num, row in enumerate(rows_iter, start=1):
                    # Пропустити порожні рядки
                    if all(c is None or str(c).strip() == "" for c in row):
                        continue
                    # Перший непустий рядок — заголовок, пропускаємо
                    if not header_skipped:
                        header_skipped = True
                        continue

                    # Беремо значення по індексах з маппінгу
                    row_data = {}
                    for idx, field in mappings.items():
                        val = row[idx] if idx < len(row) else None
                        row_data[field] = val

                    sku_raw = row_data.get("sku")
                    if not sku_raw or str(sku_raw).strip() == "":
                        continue
                    sku = str(sku_raw).strip()

                    try:
                        # Готуємо дані для Product
                        product_data = {}
                        for field, val in row_data.items():
                            if field in ("sku", "initial_stock"):
                                continue
                            if val is None:
                                continue
                            sval = str(val).strip()
                            if not sval:
                                continue
                            if field == "is_active":
                                product_data[field] = sval.lower() not in ("0", "false", "ні", "no", "")
                            elif field in self._DECIMAL_FIELDS:
                                try:
                                    product_data[field] = Decimal(sval.replace(",", "."))
                                except InvalidOperation:
                                    pass
                            elif field in self._INT_FIELDS:
                                try:
                                    product_data[field] = int(float(sval.replace(",", ".")))
                                except (ValueError, TypeError):
                                    pass
                            else:
                                product_data[field] = sval

                        exists = Product.objects.filter(sku=sku).exists()

                        if exists and conflict_mode == "skip":
                            stats["skipped"] += 1
                            continue

                        if exists and conflict_mode == "update":
                            Product.objects.filter(sku=sku).update(**product_data)
                            stats["updated"] += 1
                            product = Product.objects.get(sku=sku)
                        else:
                            product, _ = Product.objects.get_or_create(
                                sku=sku, defaults=product_data)
                            stats["created"] += 1

                        # Початковий залишок — записуємо ДЕЛЬТУ, а не сирий залишок
                        stock_raw = row_data.get("initial_stock")
                        if stock_raw is not None and str(stock_raw).strip() not in ("", "None"):
                            try:
                                new_qty = Decimal(str(stock_raw).replace(",", "."))
                                if location:
                                    current = (
                                        InventoryTransaction.objects
                                        .filter(product=product, location=location)
                                        .exclude(tx_type=InventoryTransaction.TxType.RESERVED)
                                        .aggregate(total=Sum('qty'))['total']
                                        or Decimal('0')
                                    )
                                    delta = new_qty - current
                                    if delta != 0:
                                        InventoryTransaction.objects.create(
                                            external_key=f"excel:adjust:{sku}:{timezone.now().strftime('%Y%m%d%H%M%S')}",
                                            tx_type=InventoryTransaction.TxType.ADJUSTMENT,
                                            qty=delta,
                                            product=product,
                                            location=location,
                                            ref_doc="excel_import",
                                            tx_date=timezone.now(),
                                            performed_by=request.user,
                                        )
                            except (InvalidOperation, ValueError):
                                stats["errors"].append(
                                    f"Рядок {row_num}: некоректний залишок '{stock_raw}' для SKU {sku}")

                    except Exception as e:
                        stats["errors"].append(f"Рядок {row_num} (SKU: {sku}): {e}")

                if dry_run:
                    transaction.set_rollback(True)

            wb.close()

            return render(request, "admin/inventory/import_excel.html", {
                **ctx_base,
                "step": 3,
                "stats": stats,
                "dry_run": dry_run,
                "sheet_name": sheet_name,
            })

        # Fallback
        return redirect(reverse("admin:inventory_product_import_excel"))


# ── RFQ Email Templates ────────────────────────────────────────────────────────

@admin.register(RFQEmailTemplate)
class RFQEmailTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'category', 'subject', 'use_cable_columns', 'has_diagram')
    list_display_links = ('name',)
    list_select_related = ('category',)
    fields = ('name', 'category', 'subject', 'greeting', 'intro',
              'signature', 'footer_note', 'use_cable_columns', 'diagram', 'diagram_in_body')

    def has_diagram(self, obj):
        return bool(obj.diagram)
    has_diagram.boolean = True
    has_diagram.short_description = 'Схема'


# ── Inventory Settings ─────────────────────────────────────────────────────────

@admin.register(InventorySettings)
class InventorySettingsAdmin(admin.ModelAdmin):
    fieldsets = (
        ("📤 Списання зі складу (при продажах)", {
            "fields": ("deduct_on", "use_reservation", "allow_negative_stock"),
            "description": (
                "<b>Коли списувати:</b><br>"
                "• <b>При створенні</b> — одразу при додаванні замовлення.<br>"
                "• <b>При відправці</b> — коли статус змінюється на «Відправлено».<br>"
                "• <b>При доставці</b> — коли статус змінюється на «Доставлено».<br><br>"
                "<b>Бронювання (🔒 Резерв):</b> якщо увімкнено — при надходженні замовлення "
                "створюється м'яке бронювання (товар ще на складі, але позначений як зарезервований). "
                "При переведенні замовлення у «Відправлено» — резерв автоматично стає фактичним списанням. "
                "Це дозволяє бачити: <em>Доступно = Склад − Резерв</em>."
            ),
        }),
        ("📥 Надходження на склад (закупівлі)", {
            "fields": ("add_on_po_receive", "api_delivery_mode", "incoming_delivered", "incoming_notify_email",
                       "incoming_notify_telegram", "incoming_pending_panel"),
            "description": "Контролює чи автоматично зараховувати товар при зміні qty_received у PO. "
                           "Закупівлі, які зробила зовнішня CRM, приходять через REST API "
                           "(/api/v1/purchase-orders/, права purchases:read / purchases:write): "
                           "повідомлення «доставлено» оприбутковується один раз — повтор не дублює прихід.",
        }),
        ("📍 Загальні параметри", {
            "fields": ("default_location", "low_stock_alert_enabled"),
        }),
        ("📧 RFQ Email — шаблони листів замовлення", {
            "fields": (
                "rfq_show_item_no",
                "rfq_show_sku",
                "rfq_email_templates_panel",
            ),
            "description": (
                "Налаштування шаблонів листів для замовлення товарів постачальнику. "
                "Використовується в <b>🛒 Кошику замовлень</b> при натисканні «📧 Сформувати Email». "
                "Кожна категорія може мати власний шаблон."
            ),
        }),
        ("🖼️ Кешування медіа (Datasheet / Фото)", {
            "fields": ("datasheet_url_template", "image_url_template", "media_links_panel", "media_cache_panel"),
            "description": (
                "<b>Правило посилань</b>: досить початку адреси, напр. <code>https://docs.sevskiy.com/datasheets/download.php?file=</code> "
                "— при збереженні Minerva допише <code>{key}.pdf</code> (для фото — <code>{key}.jpg</code>); {key} = артикул товару "
                "(або його «спільний файл», якщо кілька товарів мають одне фото чи даташит). Фото бувають .jpg і .png: якщо "
                "файлу з розширенням правила немає, Minerva під час перевірки пробує .png, .jpeg, .webp і бере те, що є; "
                "спільний файл, вписаний з розширенням (X.png), береться як є. Артикул у середині адреси — впишіть {key} "
                "самі. Порожнє поле — посилання цього типу не формуються. "
                "<b>Кешування</b>: завантажує PDF-датащити та фото з вказаних URL на сервер — файли відкриваються швидше і "
                "доступні, навіть якщо зовнішній сервер недоступний."
            ),
        }),
    )

    readonly_fields = ("media_cache_panel", "rfq_email_templates_panel", "media_links_panel", "incoming_pending_panel")

    def incoming_pending_panel(self, obj):
        """Доставлені посилки з неоприбуткованою закупівлею (доставили до того, як увімкнули налаштування) + кнопка."""
        from shipping.services.incoming import pending_delivered
        pending = pending_delivered()
        if not pending:
            return format_html('<span style="opacity:.75">{}</span>', _("Доставлених посилок з неоприбуткованою "
                                                                         "закупівлею немає. Трекінг — кожні 5 хв."))
        rows = format_html_join("", '<li><a href="{}">{}</a> · {} · 📥 #{} {} — доставлено {}</li>', (
            (reverse("admin:inventory_purchaseorder_change", args=[s.purchase_order_id]), s.purchase_order.code,
             s.purchase_order.supplier or "—", s.pk, s.tracking_number,
             timezone.localtime(s.delivered_at).strftime("%d.%m %H:%M") if s.delivered_at else "—") for s in pending))
        mode = (obj.incoming_delivered if obj else InventorySettings.INCOMING_NOTIFY)
        can = mode in (InventorySettings.INCOMING_ARRIVED, InventorySettings.INCOMING_RECEIVE)
        button = format_html(
            '<button type="submit" class="button" formaction="{}" formmethod="post" formnovalidate '
            'onclick="return confirm(\'{}\')">📥 Застосувати до цих посилок зараз</button>',
            reverse("admin:inventory_inventorysettings_incoming_catch_up"),
            _("Застосувати збережене налаштування до доставлених посилок? Оприбуткування — один раз на закупівлю.")) \
            if can else format_html('<div style="opacity:.8">{}</div>', _(
                "Щоб оприбуткувати їх автоматично, виберіть «📦 … «прибуло»» або «✅ … одразу оприбуткувати», "
                "«Зберегти» — і тут з'явиться кнопка."))
        return format_html('<div>{}</div><ul style="margin:4px 0">{}</ul>{}',
                           _("Уже доставлені, а закупівлю не оприбутковано (налаштування діє, коли статус стає "
                             "«Доставлено», — ці доставили раніше):"), rows, button)
    incoming_pending_panel.short_description = _("Доставлені, не оприбутковані")

    def _incoming_catch_up_view(self, request):
        """«📥 Застосувати до цих посилок зараз» (POST, право change налаштувань)."""
        from django.contrib import messages as _msg
        from django.shortcuts import redirect
        from shipping.services import incoming
        back = reverse("admin:inventory_inventorysettings_changelist")
        if request.method != "POST" or not self.has_change_permission(request):
            self.message_user(request, _("Немає права змінювати налаштування складу"), _msg.ERROR)
            return redirect(back)
        result = incoming.catch_up()
        for _parcel, out in result["done"]:
            self.message_user(request, incoming.outcome_text(out), _msg.SUCCESS)
        if not result["done"]:
            self.message_user(request, _("Нічого не застосовано — збережіть «📦 … «прибуло»» або «✅ … одразу "
                                         "оприбуткувати» і спробуйте знову."), _msg.INFO)
        return redirect(back)

    def media_links_panel(self, obj):
        from .admin_media_links import settings_panel
        return settings_panel(obj)
    media_links_panel.short_description = "Посилання за правилом"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        examples = {"datasheet_url_template": "https://docs.sevskiy.com/datasheets/download.php?file=",
                    "image_url_template": "https://docs.sevskiy.com/pictures/download.php?file="}
        if db_field.name in examples:   # довгі адреси — на всю ширину
            field.widget.attrs.update({"style": "width:100%;max-width:640px", "placeholder": examples[db_field.name]})
        return field

    def rfq_email_templates_panel(self, obj):
        from django.urls import reverse as _rev
        templates = RFQEmailTemplate.objects.select_related('category').order_by('category__order', 'name')
        add_url = _rev('admin:inventory_rfqemailtemplate_add')
        rows = ''
        for t in templates:
            edit_url = _rev('admin:inventory_rfqemailtemplate_change', args=[t.pk])
            cat_name = t.category.name if t.category_id else '<i>За замовчуванням</i>'
            cable_badge = ('<span style="background:#1565c0;color:#fff;border-radius:3px;'
                           'padding:1px 5px;font-size:10px">кабель</span>'
                           if t.use_cable_columns else '')
            diagram_badge = '📎' if t.diagram else ''
            rows += (
                f'<tr>'
                f'<td style="padding:4px 8px;color:var(--text)">'
                f'  <a href="{edit_url}" style="color:var(--link-fg);font-weight:600">{t.name}</a>'
                f'</td>'
                f'<td style="padding:4px 8px;color:var(--text-muted)">{cat_name}</td>'
                f'<td style="padding:4px 8px">{cable_badge} {diagram_badge}</td>'
                f'<td style="padding:4px 8px;font-family:monospace;font-size:11px;'
                f'    color:var(--text-dim);max-width:180px;overflow:hidden;'
                f'    text-overflow:ellipsis;white-space:nowrap">{t.subject}</td>'
                f'</tr>'
            )
        if not rows:
            rows = '<tr><td colspan="4" style="padding:8px;color:var(--text-dim)">Немає шаблонів</td></tr>'
        return mark_safe(
            f'<table style="width:100%;border-collapse:collapse;font-size:12px;'
            f'             border:1px solid var(--border-strong);border-radius:6px;overflow:hidden">'
            f'<thead><tr style="background:var(--bg-input)">'
            f'<th style="padding:6px 8px;text-align:left;color:var(--text-dim);font-size:11px">Назва</th>'
            f'<th style="padding:6px 8px;text-align:left;color:var(--text-dim);font-size:11px">Категорія</th>'
            f'<th style="padding:6px 8px;text-align:left;color:var(--text-dim);font-size:11px">Тип</th>'
            f'<th style="padding:6px 8px;text-align:left;color:var(--text-dim);font-size:11px">Тема</th>'
            f'</tr></thead>'
            f'<tbody>{rows}</tbody>'
            f'</table>'
            f'<div style="margin-top:8px">'
            f'<a href="{add_url}" style="display:inline-block;padding:5px 14px;'
            f'   background:#1565c0;color:#fff;border-radius:5px;text-decoration:none;'
            f'   font-size:12px;font-weight:600">+ Додати шаблон</a>'
            f'</div>'
        )
    rfq_email_templates_panel.short_description = "Шаблони листів (по категоріях)"

    def _media_sources(self, st):
        """«Звідки качається»: сайти посилань і товари, що ще чекають копії (з посиланням, яке відкрити)."""
        from inventory.services.media_files import DATASHEET, IMAGE
        blocks = []
        for kind, icon, field in ((DATASHEET, "📄", "Посилання на Datasheet"), (IMAGE, "🖼️", "Зображення (URL)")):
            s = st[kind]
            hosts = format_html_join(" · ", "<b>{}</b> — {}", s["hosts"]) if s["hosts"] else "посилань немає"
            rows = format_html_join("", '<tr><td style="padding:2px 10px 2px 0;white-space:nowrap"><a href="{}">{}</a></td>'
                                        '<td style="padding:2px 0;word-break:break-all"><a href="{}" target="_blank" '
                                        'rel="noopener noreferrer">{}</a></td></tr>',
                                    ((reverse("admin:inventory_product_change", args=[pk]), sku, url, url)
                                     for pk, sku, url in s["missing"]))
            missing = format_html(
                '<details style="margin-top:3px"><summary style="cursor:pointer">Ще не завантажено ({}) — '
                'артикул і посилання, з якого качатиметься</summary><table style="font-size:12px;margin-top:4px">{}</table>'
                '{}</details>', s["need"], rows,
                format_html('<div style="color:var(--text-muted)">… показано перші {}</div>', len(s["missing"]))
                if s["need"] > len(s["missing"]) else "") if s["need"] else ""
            inactive = format_html(' <span style="color:var(--text-muted)">· неактивних товарів з посиланням без копії: '
                                   '{} — лише з галочкою нижче</span>', s["inactive_need"]) if s["inactive_need"] else ""
            blocks.append(format_html(
                '<div style="margin-top:6px">{} Звідки: поле товару «{}» — {}{}{}</div>', icon, field, hosts, inactive,
                missing))
        return format_html(
            '<div style="max-width:760px;margin:0 0 12px;line-height:1.55"><b>🔗 Звідки качається.</b> '
            '<span style="color:var(--text-muted)">Кожен файл — з посилання в картці свого товару. Посилання за '
            'правилом вище записує «🔗 Сформувати й перевірити посилання →»; у картці товару його можна змінити.</span>{}</div>',
            format_html_join("", "{}", ((b,) for b in blocks)))

    def media_cache_panel(self, obj):
        from inventory.services.media_files import DATASHEET, IMAGE, cache_status
        st = cache_status()
        ds, img = st[DATASHEET], st[IMAGE]
        ds_url, ds_file, ds_need = ds["url"], ds["local"], ds["need"]
        img_url, img_file, img_need = img["url"], img["local"], img["need"]
        inactive = ds["inactive_need"] + img["inactive_need"]

        cache_url = reverse('admin:inventory_inventorysettings_media_cache')

        return format_html('''
<div id="inv-mc-panel" style="font-size:13px">
  <div style="max-width:760px;margin:0 0 10px;color:var(--text-muted);line-height:1.55">
    <b style="color:var(--text)">Що це:</b> Minerva тримає <b style="color:var(--text)">копію</b> даташитів і фото
    товарів на своєму сервері (media/products/…), щоб картки товарів, огляд складу, Angebote й листи відкривали їх
    швидко — і тоді, коли сайт з оригіналами (напр. docs.sevskiy.com) недоступний.<br>
    <b style="color:var(--text)">URL вказано</b> — у скількох активних товарів заповнене посилання («Посилання на
    Datasheet» / «Зображення (URL)»); <b style="color:var(--text)">Локально</b> — у скількох уже є копія файлу на
    сервері; <b style="color:var(--text)">Потрібно завантажити</b> — посилання є, а копії ще немає.<br>
    Кнопка нижче завантажує ці файли (перевіряє, що це справді PDF / фото, а не сторінка з помилкою) і виправляє
    старі копії з розширенням «.php». Посилання в товарах вона не змінює; DigiKey отримує посилання, а не копію.
  </div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:14px;max-width:480px">
    <div style="background:var(--bg-card-2,#1e2d40);border:1px solid var(--border-strong);border-radius:6px;padding:10px 14px">
      <div style="font-size:11px;color:var(--text-muted);text-transform:uppercase;letter-spacing:.04em;margin-bottom:6px">📄 Datasheet PDF</div>
      <div style="color:var(--text)">URL вказано: <b>{}</b></div>
      <div style="color:#4caf50">Локально: <b>{}</b></div>
      <div style="color:{};font-weight:700">Потрібно завантажити: {}</div>
    </div>
    <div style="background:var(--bg-card-2,#1e2d40);border:1px solid var(--border-strong);border-radius:6px;padding:10px 14px">
      <div style="font-size:11px;color:var(--text-muted);text-transform:uppercase;letter-spacing:.04em;margin-bottom:6px">🖼️ Фото товару</div>
      <div style="color:var(--text)">URL вказано: <b>{}</b></div>
      <div style="color:#4caf50">Локально: <b>{}</b></div>
      <div style="color:{};font-weight:700">Потрібно завантажити: {}</div>
    </div>
  </div>
  {}
  {}
  <button type="button" id="inv-mc-btn"
          onclick="invMediaCache()"
          style="background:#1565c0;color:#fff;border:none;border-radius:6px;padding:9px 20px;
                 font-size:13px;font-weight:600;cursor:pointer;display:inline-flex;align-items:center;gap:8px">
    📥 Завантажити відсутні файли на сервер
  </button>
  <div id="inv-mc-result" style="margin-top:10px;display:none"></div>
</div>
<script>
function invMediaCache() {{
  var btn = document.getElementById('inv-mc-btn');
  var res = document.getElementById('inv-mc-result');
  btn.disabled = true;
  btn.innerHTML = '⏳ Завантажується… (може зайняти кілька хвилин)';
  res.style.display = 'none';
  var csrf = document.cookie.match(/csrftoken=([^;]+)/);
  var body = new FormData(), inact = document.getElementById('inv-mc-inactive');
  if (inact && inact.checked) body.append('inactive', '1');
  fetch('{}', {{
    method: 'POST', body: body,
    headers: {{'X-CSRFToken': csrf ? csrf[1] : '', 'X-Requested-With': 'XMLHttpRequest'}},
  }}).then(function(r){{ return r.json(); }}).then(function(d) {{
    btn.disabled = false;
    btn.innerHTML = '📥 Завантажити відсутні файли на сервер';
    if (!d.ok) {{ res.innerHTML = '<span style="color:var(--err)">❌ Помилка: ' + (d.error||'невідома') + '</span>'; res.style.display='block'; return; }}
    var s = d.stats;
    res.innerHTML =
      '<div style="background:var(--bg-card-2,#1e2d40);border:1px solid var(--border-strong);border-radius:6px;padding:10px 14px;max-width:460px">' +
      '<div style="font-weight:700;margin-bottom:6px;color:var(--text)">✅ Готово!</div>' +
      '<div>📄 Datasheet: <span style="color:#4caf50">+' + s.datasheets.done + ' завантажено</span>' +
           (s.datasheets.skipped ? ', ' + s.datasheets.skipped + ' вже є' : '') +
           (s.datasheets.fixed ? ', виправлено розширень: ' + s.datasheets.fixed : '') +
           (s.datasheets.failed  ? ', <span style="color:var(--err)">' + s.datasheets.failed + ' помилок</span>' : '') + '</div>' +
      '<div>🖼️ Фото: <span style="color:#4caf50">+' + s.images.done + ' завантажено</span>' +
           (s.images.skipped ? ', ' + s.images.skipped + ' вже є' : '') +
           (s.images.fixed ? ', виправлено розширень: ' + s.images.fixed : '') +
           (s.images.failed  ? ', <span style="color:var(--err)">' + s.images.failed + ' помилок</span>' : '') + '</div>' +
      (d.errors && d.errors.length ? '<details style="margin-top:6px"><summary style="font-size:11px;cursor:pointer;color:var(--text-muted)">' + d.errors.length + ' помилок — деталі</summary>' +
           '<pre style="font-size:10px;color:var(--err);margin:4px 0 0;overflow:auto;max-height:120px">' + d.errors.join('\\n') + '</pre></details>' : '') +
      '</div>';
    res.style.display = 'block';
  }}).catch(function(e) {{
    btn.disabled = false;
    btn.innerHTML = '📥 Завантажити відсутні файли на сервер';
    res.innerHTML = '<span style="color:var(--err)">❌ Мережева помилка: ' + e + '</span>';
    res.style.display = 'block';
  }});
}}
</script>
''',
            ds_url, ds_file,
            '#ff9800' if ds_need else '#4caf50', ds_need,
            img_url, img_file,
            '#ff9800' if img_need else '#4caf50', img_need,
            self._media_sources(st),
            format_html('<label style="display:block;margin:0 0 8px;float:none;width:auto;padding:0">'
                        '<input type="checkbox" id="inv-mc-inactive"> разом з неактивними товарами ({})</label>',
                        inactive) if inactive else "",
            cache_url,
        )
    media_cache_panel.short_description = _("Статус медіафайлів")

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path("media-cache/",
                 self.admin_site.admin_view(self.media_cache_view),
                 name="inventory_inventorysettings_media_cache"),
            path("media-links/", self.admin_site.admin_view(self._media_links_view),
                 name="inventory_inventorysettings_media_links"),
            path("media-links/status/", self.admin_site.admin_view(self._media_links_status_view),
                 name="inventory_inventorysettings_media_links_status"),
            path("incoming/catch-up/", self.admin_site.admin_view(self._incoming_catch_up_view),
                 name="inventory_inventorysettings_incoming_catch_up"),
        ]
        return custom + urls

    def _media_links_view(self, request):
        from .admin_media_links import page_view
        return page_view(self, request)

    def _media_links_status_view(self, request):
        from .admin_media_links import status_view
        return status_view(self, request)

    def media_cache_view(self, request):
        from django.http import JsonResponse
        from django.core.files.base import ContentFile
        import os as _os
        from inventory.services.media_files import DATASHEET, IMAGE, MediaError, check, fetch, read_field

        stats  = {'datasheets': {'done': 0, 'skipped': 0, 'failed': 0, 'fixed': 0},
                  'images':     {'done': 0, 'skipped': 0, 'failed': 0, 'fixed': 0}}
        errors = []

        def fix_extension(field, kind):
            """Раніше розширення бралося з адреси (…/download.php?file=X.pdf → «.php») — перейменувати за вмістом."""
            try:
                data = read_field(field, kind)
            except MediaError:
                return False
            ext = check(data, kind)[0]
            root, old_ext = _os.path.splitext(field.name)
            if old_ext.lower().lstrip('.') in (ext, 'jpeg' if ext == 'jpg' else ext):
                return False
            old = field.name
            field.save(_os.path.basename(root) + '.' + ext, ContentFile(data), save=True)
            field.storage.delete(old)
            return True

        products = Product.objects.all() if request.POST.get('inactive') == '1' else Product.objects.filter(is_active=True)
        base = lambda p: p.sku.replace('/', '_').replace(' ', '_')  # noqa: E731

        for p in products:
            for key, kind, url, field, suffix, tag in (
                    ('datasheets', DATASHEET, p.datasheet_url, p.datasheet_file, '_datasheet', 'DS'),
                    ('images', IMAGE, p.image_url, p.image, '', 'IMG')):
                if field and field.name:
                    stats[key]['skipped'] += 1
                    try:
                        if fix_extension(field, kind):
                            stats[key]['fixed'] += 1
                    except Exception as e:  # noqa: BLE001
                        errors.append(f'{tag} {p.sku}: {e}')
                    continue
                if not url:
                    stats[key]['skipped'] += 1
                    continue
                try:
                    data = fetch(url, kind)
                    field.save(base(p) + suffix + '.' + check(data, kind)[0], ContentFile(data), save=True)
                    stats[key]['done'] += 1
                except Exception as e:  # noqa: BLE001 — MediaError з поясненням або помилка сховища
                    stats[key]['failed'] += 1
                    errors.append(f'{tag} {p.sku}: {e}')

        return JsonResponse({'ok': True, 'stats': stats, 'errors': errors[:50]})

    def has_add_permission(self, request):
        return not InventorySettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj, _ = InventorySettings.objects.get_or_create(pk=1)
        return redirect(reverse("admin:inventory_inventorysettings_change", args=[obj.pk]))


# ── Purchase Orders ────────────────────────────────────────────────────────────

class PurchaseOrderLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    extra = 0
    autocomplete_fields = ("product",)
    fields = ("product", "description", "qty_ordered",
              "qty_received", "unit_price", "currency", "notes")

    def get_extra(self, request, obj=None, **kwargs):
        if obj is None and request.GET.get('product'):
            return 1
        return 0

    def get_formset(self, request, obj=None, **kwargs):
        from django import forms as _forms
        from decimal import Decimal as _D

        class POLineForm(_forms.ModelForm):
            qty_received = _forms.DecimalField(
                max_digits=18, decimal_places=3,
                required=False, initial=_D('0'), min_value=_D('0'),
                label='Qty received',
            )

            def clean_qty_received(self):
                v = self.cleaned_data.get('qty_received')
                return _D('0') if v is None else v

            class Meta:
                model = PurchaseOrderLine
                fields = '__all__'

        kwargs.setdefault('form', POLineForm)
        FormSet = super().get_formset(request, obj, **kwargs)
        if obj is not None:
            return FormSet
        try:
            product_pk = int(request.GET.get('product', ''))
        except (ValueError, TypeError):
            return FormSet
        try:
            product_obj = Product.objects.get(pk=product_pk)
            desc = product_obj.name or ''
        except Product.DoesNotExist:
            desc = ''

        class PrefillFormSet(FormSet):
            def __init__(self, *args, _pk=product_pk, _desc=desc, **kw):
                if 'initial' not in kw:
                    kw['initial'] = [{'product': _pk, 'description': _desc, 'qty_received': _D('0')}]
                super().__init__(*args, **kw)
        PrefillFormSet.__name__ = FormSet.__name__
        return PrefillFormSet


class PurchaseReceiptInline(admin.TabularInline):
    """Доставки, про які повідомила зовнішня система (API): одна на ключ — повтор не оприбутковує вдруге."""
    model = PurchaseReceipt
    extra = 0
    can_delete = False
    fields = ("delivered_at", "delivery_key", "tracking_number", "booked", "lines_text", "source", "created_at")
    readonly_fields = fields
    verbose_name_plural = _("📦 Доставки: зовнішня система (API) і вхідні посилки 📥")

    def has_add_permission(self, request, obj=None):
        return False

    def lines_text(self, obj):
        return ", ".join(f"{l.get('sku') or '?'} × {l.get('qty')}" for l in (obj.lines or [])) or "—"
    lines_text.short_description = _("Позиції")


class PurchaseOrderDocumentForm(forms.ModelForm):
    class Meta:
        model = PurchaseOrderDocument
        fields = ("category", "file", "title", "doc_date", "amount", "currency", "note")

    def clean_file(self):
        from inventory.services import po_documents
        f = self.cleaned_data.get("file")
        if f is not None and "file" in self.changed_data:
            if not po_documents.allowed(f.name):
                raise forms.ValidationError(_("Такий тип файлу не приймаємо: PDF, Word, Excel, картинки, CSV, TXT, ZIP, EML."))
            if (getattr(f, "size", 0) or 0) > po_documents.FILE_MAX_MB * 1024 * 1024:
                raise forms.ValidationError(_("Файл більший за %(n)d МБ.") % {"n": po_documents.FILE_MAX_MB})
        return f


class PurchaseOrderDocumentInline(admin.TabularInline):
    """📎 Документи закупівлі за категоріями (inventory/services/po_documents.py): завантажити тут або «📥 Додати з
    пошти…» у блоці «📎 Документи» вище."""
    model = PurchaseOrderDocument
    form = PurchaseOrderDocumentForm
    extra = 1
    fields = ("category", "file", "title", "doc_date", "amount", "currency", "note", "source_col")
    readonly_fields = ("source_col",)
    verbose_name = _("Документ")
    verbose_name_plural = _("📎 Документи: рахунки, оплати, підтвердження, пропозиції … (додати файл)")

    def source_col(self, obj):
        if not obj or not obj.pk:
            return "—"
        who = obj.uploaded_by.get_username() if obj.uploaded_by_id else ""
        return format_html('<span style="white-space:nowrap">{}</span><div style="opacity:.7;font-size:11px">{}{}</div>',
                           obj.get_source_display(), timezone.localtime(obj.created_at).strftime("%d.%m.%Y"),
                           f" · {who}" if who else "")
    source_col.short_description = _("Звідки")


class PODocsFilter(admin.SimpleListFilter):
    """📎 Документи закупівлі: рахунок без оплати, оплачено, без рахунку, без документів."""
    title = _("📎 Документи")
    parameter_name = "docs"

    def lookups(self, request, model_admin):
        return (("unpaid", _("🧾 Рахунок є, 💳 оплати немає")), ("paid", _("💳 Оплата є")),
                ("no_invoice", _("Рахунку немає")), ("none", _("Без документів")))

    def queryset(self, request, queryset):
        from django.db.models import Exists, OuterRef

        def has(cat):
            return Exists(PurchaseOrderDocument.objects.filter(purchase_order=OuterRef("pk"), category=cat))
        value = self.value()
        if value == "unpaid":
            return queryset.filter(has(PurchaseOrderDocument.INVOICE)).exclude(has(PurchaseOrderDocument.PAYMENT))
        if value == "paid":
            return queryset.filter(has(PurchaseOrderDocument.PAYMENT))
        if value == "no_invoice":
            return queryset.exclude(has(PurchaseOrderDocument.INVOICE))
        if value == "none":
            return queryset.exclude(Exists(PurchaseOrderDocument.objects.filter(purchase_order=OuterRef("pk"))))
        return queryset


@admin.register(Supplier)
class SupplierAdmin(SupplierCardMixin, ProjectsBlockMixin, admin.ModelAdmin):
    # 🏭 категорії, контактні особи, огляд, візитки, запити (RFQ), AI, історія — suppliers/admin_supplier.py
    projects_block_kind = "supplier"           # «📁 Проєкти» (projects/panels.py)
    projects_block_after = "📊 Огляд"
    list_display  = ("name", "categories_col", "status_col", "source_col", "event_col", "contact_person", "email",
                     "addr_country", "po_col", "rating_col")
    # 🚦 етап — чипами над списком (suppliers/sup_views.py: «✅ Працюємо», «🌱 Нові», «🔎 У пошуку»… і вибір людини)
    list_filter   = (CategoryFilter, SourceFilter, EventFilter, "addr_country")
    search_fields = ("name", "contact_person", "email", "website", "domains", "description",
                     "contacts__name", "contacts__email")
    change_list_template = "admin/inventory/supplier/change_list.html"
    fieldsets = (
        ("🏢 Постачальник", {
            "fields": ("name", "categories", "website", "description", "rating", "notes")
        }),
        ("🚦 Етап", {
            "fields": ("status", "stage_reason", ("next_step", "next_date"), "sup_stage"),
            "description": "Один етап на постачальника: 🌱 Нові → 🔍 Перевірити → ✉️ Написати → ⏳ Чекаємо відповідь → "
                           "💬 Відповіли → 🧪 Тестуємо → ✅ Працюємо; осторонь — ⏸ Не зараз, ✖ Не підходить (з причиною), "
                           "⛔ Не працювати. Надіслали запит (RFQ) чи відповіли — Minerva переводить сама.",
        }),
        ("📊 Огляд", {
            "fields": ("sup_overview",),
            "description": "З закупівель і запитів Minerva; швидкість відповіді й проблеми — «✉️ Аналіз пошти».",
        }),
        ("🧵 Листування й файли", {
            "fields": ("sup_mail",),
            "description": "Теми листування з вашої пошти: запити, пропозиції, PI / рахунки й файли — кожен бачить свою пошту.",
        }),
        ("📞 Контакти", {
            "fields": ("contact_person", "email", "phone"),
            "description": "Основний контакт фірми; інші люди — «👥 Контактні особи» внизу картки.",
        }),
        ("📍 Адреса", {
            "fields": ("addr_street", ("addr_city", "addr_zip", "addr_country"), "vat_id")
        }),
        ("💼 Комерційні умови", {
            "fields": ("payment_terms", "currency")
        }),
        ("✉️ Пошта", {
            "fields": ("domains",)
        }),
        ("📷 Візитки й флаєри", {
            "fields": ("sup_media",)
        }),
        ("📨 Запити (RFQ)", {
            "fields": ("sup_requests",)
        }),
        ("🧠 AI та інтернет", {
            "fields": ("sup_ai",)
        }),
        ("🕘 Історія", {
            "fields": ("sup_history", ("source", "created_at"))
        }),
    )


def _received_mark(ordered, received):
    """Позначка біля артикула в «Що замовляли»: ✓ — усе отримано, «10/30» — частково, нічого — ще не отримано."""
    def n(d):
        return f"{Decimal(d).normalize():f}"
    if not received or received <= 0:
        return ""
    if ordered and received >= ordered:
        return format_html('<span class="po-got po-got-all" title="{}" aria-label="{}">✓</span> ',
                           _("Отримано {0} з {1} шт.").format(n(received), n(ordered)),
                           _("Отримано повністю"))
    return format_html('<span class="po-got po-got-part" title="{}">{}/{}</span> ',
                       _("Отримано {0} з {1} шт.").format(n(received), n(ordered)), n(received), n(ordered))


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(ProjectsBlockMixin, admin.ModelAdmin):
    projects_block_kind = "purchase"           # «📁 Проєкти» (projects/panels.py)
    list_display  = ("code", "supplier_col", "status_badge", "ordered_col", "order_date",
                     "expected_date", "received_date", "lines_count",
                     "total_price", "tracking_number", "docs_col", "external_col")
    list_select_related = ("supplier",)
    # статус — чипами над списком (inventory/po_views.py: «🔄 В роботі», «🛒 Замовлено»… і вибір людини);
    # постачальник — лише ті, у кого є закупівлі в цьому виборі, з кількістю й пошуком (inventory/po_suppliers.py)
    list_filter   = (SupplierFilter, PODocsFilter, "order_date", "external_source")
    search_fields = ("code", "tracking_number", "supplier__name", "notes", "external_id", "supplier_order_no",
                     "ordered_skus", "lines__product__sku", "lines__external_sku")
    change_list_template = "admin/inventory/purchaseorder/change_list.html"
    actions       = ["detect_ordered"]
    date_hierarchy = "order_date"
    inlines       = (PurchaseOrderLineInline, PurchaseOrderDocumentInline, PurchaseReceiptInline)
    readonly_fields = ("code", "created_at", "updated_at", "external_source", "external_id", "delivered_reported_at",
                       "jlc_view", "parcels_view", "documents_view")
    preserve_filters = True

    def jlc_view(self, obj):
        """🔧 Замовлення JLCPCB цієї закупівлі (jlcpcb/services/purchase.py веде її саму з JLC)."""
        if not obj or not obj.pk:
            return "—"
        orders = list(obj.jlc_orders.all()[:10])
        if not orders:
            return "—"
        return format_html_join(
            "", '<div><a href="{}">🔧 {}</a> · {}{}</div>',
            ((reverse("admin:jlcpcb_jlcorder_change", args=[o.pk]), o.jlc_order_number or o.jlc_order_id,
              o.get_local_status_display(), f" · 📦 {o.tracking_number}" if o.tracking_number else "")
             for o in orders))
    jlc_view.short_description = _("🔧 Замовлення JLCPCB")

    def parcels_view(self, obj):
        """📥 Посилки цієї закупівлі на сторінці «Відправлення» (напрямок «До нас»): трек-номер і стан."""
        if not obj or not obj.pk:
            return "—"
        add = reverse("admin:shipping_shipment_add_tracking") + f"?direction=in&po={obj.pk}"
        parcels = list(obj.parcels.select_related("carrier").order_by("-pk")[:20])
        rows = format_html_join(
            "", '<div><a href="{}">📥 #{} · {} · {}</a> — {}</div>',
            ((reverse("admin:shipping_shipment_detail", args=[s.pk]), s.pk, s.carrier.name, s.tracking_number,
              s.get_status_display()) for s in parcels))
        check = ""
        if parcels:
            from shipping.services.incoming import pending_delivered
            pending = pending_delivered(obj)
            hint = format_html('<div style="margin-top:4px">✅ Посилку доставлено — закупівлю ще не оприбутковано.</div>') \
                if pending else ""
            check = format_html(
                '{}<div style="margin-top:6px"><button type="submit" class="button" formaction="{}" formmethod="post" '
                'formnovalidate title="Оновити трекінг посилок зараз і застосувати налаштування складу «📥 Вхідну посилку '
                'доставлено» (повідомити / «прибуло» / оприбуткувати)">🔄 Перевірити посилки зараз</button></div>',
                hint, reverse("admin:inventory_purchaseorder_parcels_check", args=[obj.pk]))
        return format_html('{}{}<div style="margin-top:4px"><a href="{}">＋ Додати трек-номер посилки</a></div>',
                           rows or "—", check, add)
    parcels_view.short_description = _("📦 Посилки (трекінг)")

    class Media:
        js = ('admin/js/po_qty_received.js',)

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial.setdefault('order_date', timezone.now().date())
        initial.setdefault('status', 'draft')
        return initial

    def get_urls(self):
        return [path('<int:pk>/parcels/check/', self.admin_site.admin_view(self.parcels_check_view),
                     name='inventory_purchaseorder_parcels_check'),
                path('<int:pk>/mail-docs/', self.admin_site.admin_view(self.mail_docs_view),
                     name='inventory_purchaseorder_mail_docs'),
                path('<int:pk>/ordered-detect/', self.admin_site.admin_view(self.ordered_detect_view),
                     name='inventory_purchaseorder_ordered_detect'),
                # 📷 перетягнути фото й файли на сторінку закупівлі (static/admin/js/po_drop.js)
                path('<int:pk>/docs/upload/', self.admin_site.admin_view(self.docs_upload_view),
                     name='inventory_purchaseorder_docs_upload'),
                path('<int:pk>/docs/<int:doc>/delete/', self.admin_site.admin_view(self.docs_delete_view),
                     name='inventory_purchaseorder_docs_delete'),
                path('<int:pk>/docs/<int:doc>/thumb/', self.admin_site.admin_view(self.docs_thumb_view),
                     name='inventory_purchaseorder_docs_thumb')] + super().get_urls()

    # ── 📷 Перетягнути фото й файли (inventory/services/po_documents.py) ──

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """Зона «📷 Перетягніть сюди фото й файли» — лише тим, хто може змінювати закупівлю."""
        from inventory.services import po_documents
        extra_context = dict(extra_context or {})
        po = self.get_queryset(request).filter(pk=object_id).first() if str(object_id).isdigit() else None
        if po is not None and self.has_change_permission(request, po):
            extra_context["po_drop"] = po_documents.drop_config(po)
        return super().change_view(request, object_id, form_url, extra_context)

    def _doc_po(self, request, pk, change=True):
        """(закупівля, None) або (None, JSON-відмова): лише POST для змін, право — як у картці."""
        from django.http import JsonResponse
        if change and request.method != "POST":
            return None, JsonResponse({"ok": False, "error": _("Лише POST")}, status=405, headers={"Allow": "POST"})
        po = self.get_queryset(request).filter(pk=pk).first()
        if po is None:
            return None, JsonResponse({"ok": False, "error": _("Закупівлю не знайдено")}, status=404)
        allowed = self.has_change_permission(request, po) if change else self.has_view_or_change_permission(request, po)
        if not allowed:
            return None, JsonResponse({"ok": False, "error": _("Немає права змінювати закупівлю")}, status=403)
        return po, None

    def docs_upload_view(self, request, pk):
        """POST {file, category: auto | категорія} → документ закупівлі (той самий вміст — наявний, created: false)."""
        from django.http import JsonResponse
        from inventory.services import po_documents
        po, refused = self._doc_po(request, pk)
        if refused:
            return refused
        f = request.FILES.get("file")
        if f is None:
            return JsonResponse({"ok": False, "error": _("Файл не отримано")}, status=400)
        if f.size > po_documents.FILE_MAX_MB * 1024 * 1024:
            return JsonResponse({"ok": False, "error": _("Файл більший за %(n)d МБ.") % {"n": po_documents.FILE_MAX_MB}},
                                status=400)
        try:
            category = po_documents.upload_category(f.name, request.POST.get("category") or "auto")
            doc, created = po_documents.add(po, f.name, f.read(), category, user=request.user,
                                            source=PurchaseOrderDocument.UPLOAD)
        except ValueError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, "created": created, "doc": po_documents.doc_info(doc)})

    def docs_delete_view(self, request, pk, doc):
        """POST — прибрати документ закупівлі (кнопка «✕» біля щойно доданого файлу); файл — сигнал post_delete."""
        from django.http import JsonResponse
        po, refused = self._doc_po(request, pk)
        if refused:
            return refused
        deleted, _rows = po.documents.filter(pk=doc).delete()
        if not deleted:
            return JsonResponse({"ok": False, "error": _("Документ не знайдено")}, status=404)
        return JsonResponse({"ok": True})

    def docs_thumb_view(self, request, pk, doc):
        """Мініатюра фото документа (96 px) для блоку «📎 Документи»."""
        from django.http import Http404, HttpResponse
        from inventory.services import po_documents
        po, refused = self._doc_po(request, pk, change=False)
        if refused:
            raise Http404
        d = po.documents.filter(pk=doc).first()
        data = po_documents.thumb(d) if d else None
        if data is None:
            raise Http404
        response = HttpResponse(data, content_type="image/jpeg")
        response["Cache-Control"] = "private, max-age=86400"
        return response

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("documents", "lines__product")

    # ── 🔎 Що замовляли (po_documents.detect / update_ordered) ──

    # ── 🔄 Швидкі вигляди над списком (inventory/po_views.py) ──

    def get_changelist(self, request, **kwargs):
        from inventory.po_views import POChangeList
        return POChangeList

    def changelist_view(self, request, extra_context=None):
        """Без параметрів — останній вибраний вигляд людини; явний `?view=` — запам'ятати."""
        from inventory import po_views
        start = po_views.start_url(request)
        if start:
            return redirect(start)
        if request.method == "GET" and request.GET.get(po_views.PARAM) in po_views.KEYS:
            po_views.remember(request.user, request.GET[po_views.PARAM])
        return super().changelist_view(request, extra_context)

    def get_changelist_instance(self, request):
        """Товари для колонки «Що замовляли» — одним запитом на сторінку; чипи виглядів з лічильниками."""
        cl = super().get_changelist_instance(request)
        from inventory import po_views
        cl.po_chips = po_views.chips(cl, request)
        cl.po_sup_card = supplier_card_url(request.user)   # «Відкрити постачальника» в меню правого кліку
        from inventory.services.po_documents import ordered_codes
        codes = {c.upper() for po in cl.result_list for c in ordered_codes(po.ordered_skus)}
        self._ordered_products = {sku.upper(): pk for sku, pk in Product.objects.filter(
            sku__in=codes | {c.lower() for c in codes}).values_list("sku", "pk")} if codes else {}
        return cl

    @admin.display(description=PurchaseOrder._meta.get_field("supplier").verbose_name, ordering="supplier__name")
    def supplier_col(self, obj):
        """Постачальник — правий клік: «Показати лише цього постачальника» (inventory/po_suppliers.py)."""
        return supplier_cell(obj)

    def ordered_col(self, obj):
        """Що замовляли: товари позицій і артикули з поля (з документів чи вписані) — кожен «× скільки замовили»
        (сума позицій з цим товаром / артикулом); товар каталогу — посилання; позиція без товару — її артикул
        постачальника чи опис. Перед артикулом — скільки отримано (`_received_mark`)."""
        from inventory.services.po_documents import ordered_codes
        links = getattr(self, "_ordered_products", {})
        items, seen, qty = [], set(), {}          # [(текст, pk товару | None, ключ)], ключ → (замовлено, отримано)

        def put(key, line):
            o, r = qty.get(key, (Decimal("0"), Decimal("0")))
            qty[key] = (o + (line.qty_ordered or 0), r + (line.qty_received or 0))

        for line in obj.lines.all():
            if line.product_id:
                key = line.product.sku.upper()
                put(key, line)
                if key not in seen:
                    seen.add(key)
                    items.append((line.product.sku, line.product_id, key))
        free = []
        for line in obj.lines.all():
            text = "" if line.product_id else (line.external_sku or line.description or "").strip()
            if text:
                put(text.upper(), line)
                free.append((text if len(text) <= 40 else text[:39].rstrip() + "…", text.upper()))
        for code, key in [(c, c.upper()) for c in ordered_codes(obj.ordered_skus)] + free:
            if key not in seen:
                seen.add(key)
                items.append((code, links.get(key), key))
        if not items:
            return "—"

        def amount(d):
            return f"{Decimal(d).normalize():f}"

        def one(code, pk, key):
            name = format_html('<a href="{}" translate="no">{}</a>', reverse("admin:inventory_product_change", args=[pk]),
                               code) if pk else format_html('<span translate="no">{}</span>', code)
            if key not in qty or not qty[key][0]:
                return name
            return format_html('{}{}<span class="po-qty" title="{}"> × {}</span>', _received_mark(*qty[key]), name,
                               _("Замовлено, шт."), amount(qty[key][0]))

        shown = format_html_join(", ", "{}", ((one(*it),) for it in items[:4]))
        more = format_html(' <span style="opacity:.65" title="{}">+{}</span>', ", ".join(
            ("✓ " if key in qty and qty[key][1] >= qty[key][0] > 0 else "") + code
            + (f" × {amount(qty[key][0])}" if key in qty and qty[key][0] else "") for code, _pk, key in items[4:]),
                           len(items) - 4) if len(items) > 4 else ""
        return format_html("{}{}", shown, more)
    ordered_col.short_description = _("Що замовляли")
    ordered_col.admin_order_field = "ordered_skus"

    def _ordered_message(self, request, po, found):
        if found:
            self.message_user(request, format_html(
                "🔎 {} — {}: {}", po.code, _("що замовляли"),
                format_html_join(", ", '<b translate="no">{}</b> <span style="opacity:.7">← {}</span>',
                                 ((c, w) for c, w in found[:10]))), messages.SUCCESS)

    @admin.action(description=_("🔎 Визначити, що замовляли (з документів)"), permissions=["change"])
    def detect_ordered(self, request, queryset):
        from inventory.services import po_documents
        catalog = po_documents.Catalog()
        done = 0
        for po in queryset.prefetch_related("documents__email_message")[:300]:
            found = po_documents.update_ordered(po, list(po.documents.all()), catalog)
            if found:
                done += 1
                if done <= 15:
                    self._ordered_message(request, po, found)
        if not done:
            self.message_user(request, _("🔎 У документах вибраних закупівель нових артикулів не знайдено. Назвіть "
                                         "Gerber-архів артикулом (TR240401-01.zip) або впишіть «Що замовляли» вручну."),
                              messages.INFO)
        elif done > 15:
            self.message_user(request, _("🔎 Доповнено закупівель: %(n)d") % {"n": done}, messages.SUCCESS)

    def ordered_detect_view(self, request, pk):
        """«🔎 Визначити з документів» на сторінці закупівлі (POST, право change)."""
        from inventory.services import po_documents
        po = self.get_queryset(request).filter(pk=pk).first()
        back = reverse("admin:inventory_purchaseorder_change", args=[pk])
        if po is None or request.method != "POST" or not self.has_change_permission(request, po):
            self.message_user(request, _("Немає права змінювати закупівлю"), messages.ERROR)
            return redirect(back)
        found = po_documents.update_ordered(po)
        if found:
            self._ordered_message(request, po, found)
        else:
            self.message_user(request, _("🔎 Нових артикулів у документах не знайдено."), messages.INFO)
        return redirect(back)

    # ── 📎 Документи закупівлі (inventory/services/po_documents.py) ──

    def documents_view(self, obj):
        """📎 Документи за категоріями: посилання, дата, сума, звідки; стан «рахунок є — оплати немає»;
        «📥 Додати з пошти…» — вкладення листів про цю закупівлю."""
        from inventory.services import po_documents
        if not obj or not obj.pk:
            return _("Спершу збережіть закупівлю — тоді можна додавати документи.")
        s = po_documents.summary(obj)
        mail = format_html('<a class="button" href="{}">📥 Додати з пошти…</a> <button type="submit" class="button" '
                           'formaction="{}" formmethod="post" formnovalidate title="{}">🔎 Визначити, що замовляли'
                           '</button>',
                           reverse("admin:inventory_purchaseorder_mail_docs", args=[obj.pk]),
                           reverse("admin:inventory_purchaseorder_ordered_detect", args=[obj.pk]),
                           _("Артикули з назв документів, файлів у ZIP-архіві (Gerber), теми листа й тексту рахунку "
                             "→ поле «Що замовляли». Лише дописує."))
        if not s["groups"]:
            return format_html('<div>{}</div><div style="margin-top:6px">{} <span style="opacity:.75">{}</span></div>',
                               _("Документів ще немає."), mail,
                               _("або перетягніть фото й файли в «📎 Документи» нижче — додаються одразу."))
        if s["unpaid"]:
            state = format_html('<div style="color:var(--warn,#d97706)">{}</div>',
                                _("⚠️ Рахунок є — документа про оплату ще немає"))
        elif PurchaseOrderDocument.PAYMENT in s["has"]:
            state = format_html('<div style="color:var(--ok,#16a34a)">{}</div>', _("✓ Оплату додано"))
        else:
            state = ""
        def pictures(docs):
            pics = [d for d in docs if po_documents.is_image(d)]
            if not pics:
                return ""
            return format_html('<div class="po-pics">{}</div>', format_html_join("", (
                '<a href="{}" target="_blank" title="{}"><img src="{}" alt="{}" loading="lazy" width="72" '
                'height="72" translate="no"></a>'), (
                (d.file.url if d.file else "#", d.title or d.file_name,
                 reverse("admin:inventory_purchaseorder_docs_thumb", args=[obj.pk, d.pk]), d.title or d.file_name)
                for d in pics)))

        groups = format_html_join("", '<div style="margin-top:6px"><b>{}</b>{}{}</div>', (
            (label, pictures(docs), format_html_join(
                "", '<div style="margin-left:12px">• <a href="{}" target="_blank" '
                    'translate="no">{}</a>{}{}{} <span style="opacity:.65">{}</span></div>', (
                    (d.file.url if d.file else "#", d.title or d.file_name,
                     f" · {d.doc_date:%d.%m.%Y}" if d.doc_date else "",
                     f" · {d.amount} {d.currency}".rstrip() if d.amount is not None else "",
                     f" — {d.note}" if d.note else "", d.get_source_display())
                    for d in docs if not po_documents.is_image(d))))
            for _cat, label, docs in s["groups"]))
        return format_html('{}{}<div style="margin-top:8px">{}</div>', state, groups, mail)
    documents_view.short_description = _("📎 Документи")

    def docs_col(self, obj):
        docs = list(obj.documents.all())
        if not docs:
            return "—"
        icons = {cat: label.split(" ", 1)[0] for cat, label in PurchaseOrderDocument.CATEGORIES}
        cats = [c for c, _l in PurchaseOrderDocument.CATEGORIES if any(d.category == c for d in docs)]
        tip = ", ".join(str(dict(PurchaseOrderDocument.CATEGORIES)[c]) for c in cats)
        unpaid = PurchaseOrderDocument.INVOICE in cats and PurchaseOrderDocument.PAYMENT not in cats
        warn = format_html(' <b title="{}">⚠️</b>', _("Рахунок є — оплати немає")) if unpaid else ""
        return format_html('<span title="{}">{}</span>{}', tip, " ".join(icons[c] for c in cats), warn)
    docs_col.short_description = _("📎")

    def mail_docs_view(self, request, pk):
        """«📥 Додати з пошти…»: листи своїх скриньок з вкладеннями про цю закупівлю → вибрані — документи."""
        from django.template.response import TemplateResponse
        from inventory.services import po_documents
        po = self.get_queryset(request).filter(pk=pk).select_related("supplier").first()
        back = reverse("admin:inventory_purchaseorder_change", args=[pk])
        if po is None or not self.has_change_permission(request, po):
            self.message_user(request, _("Немає права змінювати закупівлю"), messages.ERROR)
            return redirect(back)
        if request.method == "POST":
            picks = {key: request.POST.get("cat_" + key.replace(":", "_"), "") for key in request.POST.getlist("pick")}
            if not picks:
                self.message_user(request, _("Позначте вкладення, які додати."), messages.WARNING)
                return redirect(request.get_full_path())
            out = po_documents.add_from_mail(po, request.user, picks)
            if out["added"]:
                self.message_user(request, _("📎 Додано документів: %(n)d") % {"n": out["added"]}, messages.SUCCESS)
            if out["same"]:
                self.message_user(request, _("Уже були в закупівлі: %(n)d") % {"n": out["same"]}, messages.INFO)
            for line in out["failed"][:10]:
                self.message_user(request, f"⚠️ {line}", messages.ERROR)
            return redirect(back)
        q = request.GET.get("q", "")
        context = {**self.admin_site.each_context(request), "title": f"📥 {po.code}",
                   "po": po, "q": q, "rows": po_documents.mail_candidates(po, request.user, q),
                   "categories": PurchaseOrderDocument.CATEGORIES, "days": po_documents.MAIL_DAYS,
                   "back_url": back, "opts": self.model._meta}
        return TemplateResponse(request, "admin/inventory/purchaseorder/mail_docs.html", context)

    def save_formset(self, request, form, formset, change):
        if formset.model is PurchaseOrderDocument:          # хто додав документ
            for f in formset.forms:
                if f.has_changed() and not f.instance.pk:
                    f.instance.uploaded_by = request.user
        super().save_formset(request, form, formset, change)
        if formset.model is PurchaseOrderDocument:          # 🔎 що замовляли — з нових / замінених файлів
            docs = list(formset.new_objects) + [o for o, fields in formset.changed_objects
                                                if {"file", "title"} & set(fields)]
            if docs:
                from inventory.services import po_documents
                try:
                    self._ordered_message(request, form.instance,
                                          po_documents.update_ordered(form.instance, docs))
                except Exception as e:  # noqa: BLE001 — документи збережено, артикули — додатково
                    logger.warning("po %s: ordered skus: %s", form.instance.pk, e)

    def parcels_check_view(self, request, pk):
        """«🔄 Перевірити посилки зараз» (POST): трекінг вхідних посилок закупівлі зараз, потім — налаштування
        «📥 Вхідну посилку доставлено» і для вже доставлених (shipping/services/incoming.py)."""
        from django.contrib import messages as _msg
        from django.shortcuts import redirect
        from shipping.services import incoming
        po = self.get_queryset(request).filter(pk=pk).first()
        back = reverse('admin:inventory_purchaseorder_change', args=[pk])
        if po is None or request.method != 'POST' or not self.has_change_permission(request, po):
            self.message_user(request, _("Немає права змінювати закупівлю"), _msg.ERROR)
            return redirect(back)
        for parcel, before, after, error in incoming.refresh(po):
            if error:
                self.message_user(request, f'⚠️ #{parcel.pk} {parcel.tracking_number}: {error}', _msg.WARNING)
            else:
                self.message_user(request, f'🔄 #{parcel.pk} {parcel.tracking_number}: {parcel.get_status_display()}'
                                           + ('' if before == after else ' (оновлено)'), _msg.INFO)
        po.refresh_from_db()
        result = incoming.catch_up(po)
        for _parcel, out in result['done']:
            self.message_user(request, incoming.outcome_text(out), _msg.SUCCESS)
        if result['pending'] and not result['done']:
            self.message_user(request, _("✅ Посилку доставлено. Налаштування складу — «Лише повідомити», тож оприбуткуйте "
                                         "вручну: «Status» → Received → «Зберегти» (або виберіть «✅ … одразу "
                                         "оприбуткувати» в налаштуваннях складу)."), _msg.INFO)
        elif not result['pending'] and not result['done']:
            po.refresh_from_db()
            if po.status not in ('received', 'cancelled') and not po.parcels.filter(status='delivered').exists():
                self.message_user(request, _("ℹ️ Посилка ще не доставлена — перевірю знову за розкладом (кожні 5 хв)."),
                                  _msg.INFO)
        return redirect(back)

    def save_model(self, request, obj, form, change):
        if change and obj.pk:
            try:
                obj._old_status = PurchaseOrder.objects.values_list('status', flat=True).get(pk=obj.pk)
            except PurchaseOrder.DoesNotExist:
                obj._old_status = None
        else:
            obj._old_status = None
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if (change
                and obj.status == PurchaseOrder.Status.RECEIVED
                and getattr(obj, '_old_status', None) != PurchaseOrder.Status.RECEIVED):
            auto_received = 0
            for line in obj.lines.all():
                if line.qty_received < line.qty_ordered:
                    line.qty_received = line.qty_ordered
                    line.save()
                    auto_received += 1
            if auto_received:
                if not obj.received_date:
                    obj.received_date = timezone.now().date()
                    obj.save(update_fields=['received_date'])
                from django.contrib import messages as _msg
                self.message_user(
                    request,
                    _("✅ Автоматично зараховано %(n)d позицій на склад.") % {"n": auto_received},
                    _msg.SUCCESS,
                )

    def status_badge(self, obj):
        colors = {
            'draft': '#607d8b', 'ordered': '#2196f3',
            'partial': '#ff9800', 'received': '#4caf50', 'cancelled': '#f44336',
        }
        color = colors.get(obj.status, '#607d8b')
        return format_html(
            '<span style="background:{};color:#fff;padding:3px 10px;border-radius:12px;'
            'font-size:11px;font-weight:bold;white-space:nowrap">{}</span>',
            color, obj.get_status_display())
    status_badge.short_description = _("Статус")
    status_badge.admin_order_field = "status"

    def lines_count(self, obj):
        c = obj.lines.count()
        return format_html('<b>{}</b> {}', c, _("поз."))
    lines_count.short_description = _("Позицій")

    def external_col(self, obj):
        if not obj.external_source:
            return format_html('<span style="opacity:.45">{}</span>', "Minerva")
        if obj.external_source == "jlcpcb":
            return format_html('<span title="{}">🔧 JLCPCB · {}</span>',
                               "Веде Minerva сама із замовлення JLCPCB", obj.external_id)
        return format_html('<span title="{}">🔗 {} · {}</span>',
                           "Передала зовнішня система через REST API", obj.external_source, obj.external_id)
    external_col.short_description = _("Звідки")
    external_col.admin_order_field = "external_source"


@admin.register(PurchaseOrderLine)
class PurchaseOrderLineAdmin(admin.ModelAdmin):
    list_display  = ("purchase_order", "product", "description",
                     "qty_ordered", "qty_received", "unit_price")
    list_filter   = ("purchase_order__supplier", "purchase_order__status")
    search_fields = ("purchase_order__code", "product__sku", "description")


# ── Incoming Shipments ─────────────────────────────────────────────────────────

@admin.register(IncomingShipment)
class IncomingShipmentAdmin(admin.ModelAdmin):
    list_display  = ('tracking_col', 'carrier_col', 'status_badge', 'po_link',
                     'origin_col', 'expected_date', 'last_tracked_at', 'refresh_btn')
    list_filter   = ('status',)
    search_fields = ('tracking_number', 'carrier_name', 'purchase_order__code',
                     'carrier__name')
    readonly_fields = ('last_tracked_at', 'updated_at', 'created_at',
                       'events_panel', 'refresh_inline_btn')
    autocomplete_fields = ('purchase_order', 'carrier')
    fieldsets = (
        ('📦 Відправлення', {
            'fields': (('purchase_order', 'carrier'),
                       ('carrier_name', 'tracking_number', 'tracking_url'),
                       ('status', 'carrier_status_label')),
        }),
        ('🌍 Маршрут', {
            'fields': (('origin_country', 'origin_city'),
                       ('shipped_date', 'expected_date', 'received_date')),
        }),
        ('🔄 Трекінг', {
            'fields': ('refresh_inline_btn', 'events_panel', 'last_tracked_at'),
        }),
        ('📝 Інше', {
            'fields': ('notes', 'created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    _STATUS_META = {
        'pending':    ('🕐', '#607d8b', _('Очікує відправлення')),
        'in_transit': ('🚚', '#ff9800', _('В дорозі')),
        'customs':    ('🏛️', '#9c27b0', _('На митниці')),
        'arrived':    ('📦', '#2196f3', _('Прибув на склад')),
        'delivered':  ('✅', '#4caf50', _('Отримано')),
        'exception':  ('❌', '#f44336', _('Проблема')),
    }

    def get_urls(self):
        from django.urls import path
        return [
            path('<int:pk>/refresh/',
                 self.admin_site.admin_view(self.refresh_view),
                 name='inventory_incomingshipment_refresh'),
        ] + super().get_urls()

    def refresh_view(self, request, pk):
        from django.shortcuts import redirect
        from django.contrib import messages as msg
        try:
            ship = IncomingShipment.objects.get(pk=pk)
            from inventory.services.incoming_tracking import refresh_tracking
            changed, log = refresh_tracking(ship)
            level = msg.SUCCESS if not log.startswith('Помилка') else msg.WARNING
            status_str = _("✅ Оновлено") if changed else _("ℹ️ Без змін")
            msg.add_message(request, level, f'{status_str}: {log}')
        except IncomingShipment.DoesNotExist:
            msg.add_message(request, msg.ERROR, _('Відправлення не знайдено'))
        except Exception as e:
            msg.add_message(request, msg.ERROR, _('Помилка: %(err)s') % {'err': e})
        return redirect(request.META.get('HTTP_REFERER',
                        f'/admin/inventory/incomingshipment/{pk}/change/'))

    @admin.action(description=_('🔄 Оновити трекінг'))
    def refresh_selected(self, request, queryset):
        from inventory.services.incoming_tracking import refresh_tracking
        updated = 0
        for ship in queryset:
            try:
                changed, _ = refresh_tracking(ship)
                if changed:
                    updated += 1
            except Exception:
                pass
        self.message_user(request,
                          _("Оновлено: %(n)d з %(total)d.") % {"n": updated, "total": queryset.count()})

    actions = ['refresh_selected']

    @admin.display(description=_('Відстеження'))
    def tracking_col(self, obj):
        num = obj.tracking_number or '—'
        if obj.tracking_url:
            return format_html(
                '<a href="{}" target="_blank" style="font-family:monospace;font-weight:700;'
                'color:var(--link-fg)">{}</a>', obj.tracking_url, num)
        return format_html('<span style="font-family:monospace;font-weight:700">{}</span>', num)

    @admin.display(description=_('Перевізник'))
    def carrier_col(self, obj):
        name = obj.carrier_name or (obj.carrier.name if obj.carrier_id else '—')
        return format_html('<span style="font-weight:600">{}</span>', name)

    @admin.display(description=_('Статус'))
    def status_badge(self, obj):
        icon, color, label = self._STATUS_META.get(
            obj.status, ('•', '#607d8b', obj.get_status_display()))
        sublabel = obj.carrier_status_label
        html = format_html(
            '<span style="display:inline-flex;align-items:center;gap:5px;padding:3px 10px;'
            'border-radius:12px;font-size:11px;font-weight:700;white-space:nowrap;'
            'background:{}22;color:{};border:1px solid {}44">{} {}</span>',
            color, color, color, icon, label)
        if sublabel:
            html = html + format_html(
                '<br><span style="font-size:10px;color:var(--text-dim)">{}</span>', sublabel)
        return html

    @admin.display(description='PO')
    def po_link(self, obj):
        if not obj.purchase_order_id:
            return '—'
        url = reverse('admin:inventory_purchaseorder_change', args=[obj.purchase_order_id])
        return format_html(
            '<a href="{}" style="color:var(--link-fg);font-weight:600">{}</a>',
            url, obj.purchase_order)

    @admin.display(description=_('Звідки'))
    def origin_col(self, obj):
        parts = [obj.origin_city, obj.origin_country]
        return ', '.join(p for p in parts if p) or '—'

    @admin.display(description='')
    def refresh_btn(self, obj):
        url = reverse('admin:inventory_incomingshipment_refresh', args=[obj.pk])
        return format_html(
            '<a href="{}" style="display:inline-block;padding:3px 9px;border-radius:5px;'
            'font-size:11px;font-weight:600;background:#1565c0;color:#fff !important;'
            'text-decoration:none;white-space:nowrap">🔄 Трекінг</a>', url)

    @admin.display(description='')
    def refresh_inline_btn(self, obj):
        if not obj.pk:
            return '—'
        url = reverse('admin:inventory_incomingshipment_refresh', args=[obj.pk])
        lbl = f'Оновлено: {obj.last_tracked_at.strftime("%d.m.%Y %H:%M")}' \
              if obj.last_tracked_at else 'Ще не оновлювався'
        return format_html(
            '<a href="{}" style="display:inline-block;padding:5px 16px;border-radius:6px;'
            'background:#1565c0;color:#fff !important;font-weight:700;text-decoration:none">'
            '🔄 Оновити трекінг</a> '
            '<span style="color:var(--text-dim);font-size:12px;margin-left:10px">{}</span>',
            url, lbl)
    refresh_inline_btn.short_description = ''

    @admin.display(description=_('Трекінг події'))
    def events_panel(self, obj):
        events = obj.tracking_events
        if not events:
            return format_html(
                '<p style="color:var(--text-dim);font-size:13px">'
                'Ще немає даних. Натисніть «Оновити трекінг».</p>')
        rows = []
        for ev in events[:40]:
            ts   = ev.get('ts') or ev.get('timestamp') or ev.get('datetime', '')
            desc = ev.get('desc') or ev.get('description') or ev.get('status', '')
            loc  = ev.get('location', '')
            sc   = ev.get('status_code', '')
            icon, color, _ = self._STATUS_META.get(
                {'transit': 'in_transit', 'delivered': 'delivered',
                 'pre-transit': 'pending', 'failure': 'exception'}.get(sc, ''),
                ('📍', '#607d8b', ''))
            rows.append(format_html(
                '<tr>'
                '<td style="color:var(--text-dim);font-size:11px;white-space:nowrap;'
                'padding:4px 8px">{}</td>'
                '<td style="padding:4px 8px">{} {}</td>'
                '<td style="color:var(--text-dim);font-size:11px;padding:4px 8px">{}</td>'
                '</tr>',
                ts[:16] if len(ts) > 10 else ts, icon, desc, loc))
        return format_html(
            '<table style="width:100%;border-collapse:collapse;font-size:12px">'
            '<thead><tr>'
            '<th style="text-align:left;color:var(--text-dim);font-size:10px;'
            'padding:4px 8px;border-bottom:1px solid var(--border)">{}</th>'
            '<th style="text-align:left;color:var(--text-dim);font-size:10px;'
            'padding:4px 8px;border-bottom:1px solid var(--border)">{}</th>'
            '<th style="text-align:left;color:var(--text-dim);font-size:10px;'
            'padding:4px 8px;border-bottom:1px solid var(--border)">{}</th>'
            '</tr></thead><tbody>{}</tbody></table>',
            _("Час"), _("Подія"), _("Локація"),
            mark_safe(''.join(str(r) for r in rows)))


# ── Inject inventory stats into inventory app_index context ────────────────────

def _get_inventory_stats():
    try:
        from datetime import date
        from django.db.models import Sum, OuterRef, Subquery, F, Value
        from django.db.models.functions import Coalesce
        from decimal import Decimal

        from inventory.services.stock import annotate_stock

        today = date.today()

        # Доступно ≤ точки дозамовлення — як low_stock в API й фільтр «Критичні» огляду складу
        active = annotate_stock(Product.objects.filter(is_active=True))
        critical = active.filter(reorder_point__gt=0, _available__lte=F("reorder_point")).count()

        # Active purchase orders (not yet fully received)
        active_po = PurchaseOrder.objects.filter(
            status__in=["draft", "ordered", "partial"]
        ).count()

        # Transactions today
        tx_today = InventoryTransaction.objects.filter(
            tx_date__date=today
        ).count()

        # Total active products
        active_products = Product.objects.filter(is_active=True).count()

        # Немає на складі: фізичний залишок (без резервів) <= 0
        out_of_stock = active.filter(_on_hand__lte=0).count()

        # In-stock OK: active products that are neither critical nor out of stock
        in_stock_ok = max(0, active_products - critical - out_of_stock)

        return {
            "critical":        critical,
            "active_po":       active_po,
            "tx_today":        tx_today,
            "active_products": active_products,
            "out_of_stock":    out_of_stock,
            "in_stock_ok":     in_stock_ok,
        }
    except Exception:
        return {
            "critical": "—", "active_po": "—", "tx_today": "—",
            "active_products": "—", "out_of_stock": "—", "in_stock_ok": "—",
        }


_orig_inventory_app_index = admin.site.app_index


def _inventory_app_index(request, app_label, extra_context=None):
    if app_label == "inventory":
        extra_context = extra_context or {}
        extra_context["inventory_stats"] = _get_inventory_stats()
    return _orig_inventory_app_index(request, app_label, extra_context)


admin.site.app_index = _inventory_app_index
