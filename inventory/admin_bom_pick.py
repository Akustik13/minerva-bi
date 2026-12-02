"""📍 Компонент для BOM з потрібного складу — вибір складу над таблицею «Components (BOM)» картки товару.

Поле «Component» рядка BOM — стандартний автокомпліт адмінки (select2). Скрипт картки (change_form.html,
bomPicker) перенаправляє саме його запити сюди (`…/product/bom-components/`) і додає ?loc=<pk локації>:
- без пошуку — лише товари, що лежать на вибраному складі (залишок > 0, без резервів);
- з пошуком — на всіх складах (пошук нічого не губить), спершу ті, що лежать на вибраному;
- кожен результат — де лежить: «where» = «COMPONENTS 7 · MAIN 3» (stock.on_hand_by_location), «here» — є на
  вибраному складі. Без loc — як звичайний автокомпліт, лише ще й «where».
Права й перевірки — як у стандартного автокомпліта Django (перегляд товарів), лише поле component рядка BOM.
"""
from django.contrib.admin.views.autocomplete import AutocompleteJsonView
from django.core.exceptions import PermissionDenied
from django.db.models import Case, IntegerField, Value, When
from django.urls import reverse

from .admin_locations import _num
from . import location_look
from .models import Location, ProductComponent
from .services import stock

WHERE_MAX = 3       # скільки складів показати біля результату (решта — «…»)


class BomComponentsView(AutocompleteJsonView):
    location = None
    where = None

    def process_request(self, request):
        out = super().process_request(request)
        source = out[2]
        if source.model is not ProductComponent or source.name != "component":
            raise PermissionDenied          # лише поле «Component» рядка BOM
        raw = request.GET.get("loc", "")
        self.location = Location.objects.filter(pk=raw, is_active=True).first() if raw.isdigit() else None
        return out

    def get_queryset(self):
        qs = super().get_queryset()
        if self.location is None:
            return qs
        qs = qs.annotate(_at_loc=stock.at_location(self.location.pk))
        if self.term.strip():               # пошук — на всіх складах, спершу вибраний
            first = Case(When(_at_loc__gt=0, then=Value(0)), default=Value(1), output_field=IntegerField())
            return qs.order_by(first, "sku", "pk")
        return qs.filter(_at_loc__gt=0).order_by("sku", "pk")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        self.where = stock.on_hand_by_location([o.pk for o in ctx["object_list"]])
        return ctx

    def serialize_result(self, obj, to_field_name):
        out = super().serialize_result(obj, to_field_name)
        rows = (self.where or {}).get(obj.pk) or []
        icons = location_look.info()
        out["where"] = " · ".join(f"{icons.get(r['code'], {}).get('icon', '')} {r['code']} {_num(r['qty'])}".strip()
                                  for r in rows[:WHERE_MAX]) + (
            " …" if len(rows) > WHERE_MAX else "")
        if self.location is not None:
            out["here"] = any(r["location_id"] == self.location.pk for r in rows)
        return out


def view(ma, request):
    return BomComponentsView.as_view(admin_site=ma.admin_site)(request)


def config():
    """Для скрипту картки: адреса пошуку й склади з кількістю товарів на кожному (лише активні)."""
    counts = stock.location_counts()
    return {
        "url": reverse("admin:inventory_product_bom_components"),
        "locations": [{"id": loc.pk, "code": loc.code, "name": loc.name, "type": loc.get_location_type_display(),
                       "count": counts.get(loc.pk, 0), "icon": location_look.look(loc)[0]}
                      for loc in Location.objects.filter(is_active=True).order_by("code")],
    }
