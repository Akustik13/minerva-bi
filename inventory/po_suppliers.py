"""🏭 Фільтр «Постачальник» у списку закупівель `/admin/inventory/purchaseorder/`.

• Лише постачальники, у яких є закупівлі в поточному виборі: вигляд (`?view=`, inventory/po_views.py), рік, пошук і
  інші фільтри — усе, крім самого постачальника (`SupplierFilter.choices` → `counts`). Біля назви — кількість.
• Порядок — за кількістю (більше — вище, далі за назвою); «А–Я» — за назвою (браузер, static/admin/js/po_suppliers.js,
  вибір людини — localStorage `po-sup-sort`). Вибраний постачальник лишається в списку й з 0 закупівель.
• Над списком — поле пошуку назви (коли постачальників більше за `SEARCH_FROM`).
• Правий клік на назві постачальника — у рядку списку (`supplier_col` → `.po-sup[data-po-sup]`) і у фільтрі —
  меню `window.MVMenu`: «Показати лише цього постачальника», «Відкрити постачальника» (лише з правом бачити
  постачальників — `card_url`), «Усі постачальники». Shift + правий клік — меню браузера.

Параметр адреси — той самий `supplier__id__exact`, що був у Django (посилання з картки постачальника, чипи
виглядів, закладки); `none` — закупівлі без постачальника. Лише читання.
"""
from django.contrib import admin
from django.contrib.admin.options import IncorrectLookupParameters
from django.db.models import Count
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

PARAM = "supplier__id__exact"
NONE = "none"
SEARCH_FROM = 6
_NAMES = "_po_supplier_names"            # кеш на запит: Django створює фільтр знову для кожного підрахунку


def card_url(user):
    """Адреса картки постачальника з «{pk}» замість номера або '' — без права бачити постачальників."""
    if not user.has_perm("inventory.view_supplier"):
        return ""
    return reverse("admin:inventory_supplier_change", args=[0]).replace("/0/", "/{pk}/", 1)


def supplier_names(request):
    """[(pk, назва)] постачальників, у яких є хоч одна закупівля — один запит на сторінку."""
    names = getattr(request, _NAMES, None)
    if names is None:
        from inventory.models import Supplier
        names = list(Supplier.objects.filter(purchase_orders__isnull=False).distinct()
                     .order_by("name").values_list("pk", "name"))
        setattr(request, _NAMES, names)
    return names


def counts(changelist, request):
    """({'<pk>' | 'none': закупівель}, усього) — з тими самими виглядом, пошуком і фільтрами, без постачальника."""
    qs = changelist.get_queryset(request, exclude_parameters=[PARAM])
    rows = qs.prefetch_related(None).order_by().values("supplier_id").annotate(n=Count("pk", distinct=True))
    out, total = {}, 0
    for row in rows:
        out[NONE if row["supplier_id"] is None else str(row["supplier_id"])] = row["n"]
        total += row["n"]
    return out, total


def cell(obj):
    """Колонка «Постачальник» у рядку списку: назва з data-po-sup — для меню правого кліку."""
    if not obj.supplier_id:
        return "—"
    return format_html(
        '<span class="po-sup" data-po-sup="{}" data-own-menu title="{}"><span class="po-sup-name" translate="no">{}'
        '</span></span>', obj.supplier_id, _("Правий клік — показати лише цього постачальника"), obj.supplier.name)


class SupplierFilter(admin.SimpleListFilter):
    title = _("Постачальник")
    parameter_name = PARAM
    template = "admin/inventory/purchaseorder/supplier_filter.html"

    def lookups(self, request, model_admin):
        return [(str(pk), name) for pk, name in supplier_names(request)]

    def has_output(self):
        return bool(self.lookup_choices) or self.value() is not None

    def queryset(self, request, queryset):
        value = self.value()
        if value is None:
            return queryset
        if value == NONE:
            return queryset.filter(supplier__isnull=True)
        if not value.isascii() or not value.isdigit():
            raise IncorrectLookupParameters(f"{PARAM}={value!r}")
        return queryset.filter(supplier_id=int(value))

    def _name(self, value):
        from inventory.models import Supplier
        name = Supplier.objects.filter(pk=value).values_list("name", flat=True).first() if value.isdigit() else None
        return name or f"#{value}"

    def choices(self, changelist):
        """«Всі» (усього в виборі) → постачальники з закупівлями в виборі (більше — вище) → «— Без постачальника».
        Кількість — завжди (не лише з «Показати кількість»), одним згрупованим запитом."""
        by_pk, total = counts(changelist, self.request)
        value = self.value()
        names = dict(self.lookup_choices)
        rows = [(pk, names.get(pk) or self._name(pk), n) for pk, n in by_pk.items() if pk != NONE]
        if value and value != NONE and value not in by_pk:
            rows.append((value, names.get(value) or self._name(value), 0))
        rows.sort(key=lambda r: (-r[2], r[1].casefold()))
        self.search = len(rows) > SEARCH_FROM
        yield {"selected": value is None, "query_string": changelist.get_query_string(remove=[PARAM]),
               "display": _("All"), "count": total}
        for pk, name, n in rows:
            yield {"selected": value == pk, "query_string": changelist.get_query_string({PARAM: pk}),
                   "display": name, "pk": pk, "count": n, "data": True}
        if by_pk.get(NONE) or value == NONE:
            yield {"selected": value == NONE, "query_string": changelist.get_query_string({PARAM: NONE}),
                   "display": _("— Без постачальника"), "pk": NONE, "count": by_pk.get(NONE, 0)}
